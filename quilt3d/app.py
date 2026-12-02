import hmac
import json
import logging
import re
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.sessions import SessionMiddleware

from . import db, threemf
from .bambu import probe
from .config import ADMIN_PASSWORD, MAX_UPLOAD_MB, SECRET_KEY, THUMB_DIR, UPLOAD_DIR
from .manager import compatible, manager
from .threemf import MODELS

log = logging.getLogger(__name__)
HERE = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    manager.start()
    yield
    manager.shutdown()


app = FastAPI(title="quilt3d", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, session_cookie="quilt3d",
                   same_site="strict", max_age=7 * 24 * 3600)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")


def is_admin(request: Request) -> bool:
    return bool(request.session.get("admin"))


def require_admin(request: Request):
    if not is_admin(request):
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def back(url: str = "/admin") -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# ---- public ---------------------------------------------------------------

@app.get("/")
def index(request: Request):
    printers = [{"id": p["id"], "name": p["name"]} for p in db.list_printers() if p["enabled"]]
    return templates.TemplateResponse(request, "index.html", {
        "printers": printers, "is_admin": is_admin(request), "max_mb": MAX_UPLOAD_MB,
    })


@app.get("/api/state")
def api_state(request: Request):
    snap = manager.snapshot()
    admin = is_admin(request)
    snap["is_admin"] = admin
    if not admin:
        for p in snap["printers"]:
            p["hms"] = []  # public only sees the count
    return snap


@app.post("/api/printers/{pid}/clear-bed")
def api_clear_bed(pid: int):
    if err := manager.clear_bed(pid):
        raise HTTPException(409, err)
    return {"ok": True}


_SAFE = re.compile(r"[^A-Za-z0-9._ -]+")


@app.post("/api/jobs")
def api_upload(
    file: UploadFile = File(...),
    uploader: str = Form(""),
    target_printer: str = Form(""),
):
    name = Path(file.filename or "upload.gcode.3mf").name
    if not name.lower().endswith(".3mf"):
        raise HTTPException(400, "Upload a sliced .gcode.3mf file")
    name = _SAFE.sub("_", name)[:120]

    stored = f"{uuid.uuid4().hex}.gcode.3mf"
    dest = UPLOAD_DIR / stored
    limit = MAX_UPLOAD_MB * 1024 * 1024
    size = 0
    with open(dest, "wb") as out:
        while chunk := file.file.read(1024 * 1024):
            size += len(chunk)
            if size > limit:
                out.close()
                dest.unlink(missing_ok=True)
                raise HTTPException(413, f"File larger than {MAX_UPLOAD_MB} MB")
            out.write(chunk)

    try:
        plates = threemf.parse(dest)
    except threemf.InvalidFile as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, str(e))

    target = int(target_printer) if target_printer.strip().isdigit() else None
    if target is not None:
        p = db.get_printer(target)
        if not p:
            dest.unlink(missing_ok=True)
            raise HTTPException(400, "Unknown printer")
        bad = [pl for pl in plates if not compatible(pl.printer_model, p["model"])]
        if bad:
            dest.unlink(missing_ok=True)
            raise HTTPException(400, f"This file was sliced for {MODELS.get(bad[0].printer_model, bad[0].printer_model)},"
                                     f" but {p['name']} is {MODELS.get(p['model'], p['model'])}")

    ids = []
    for pl in plates:
        jid = db.add_job(
            original_name=name if len(plates) == 1 else f"{name} (plate {pl.index})",
            stored_name=stored,
            uploader=uploader.strip()[:60],
            target_printer=target,
            plate=pl.index,
            printer_model=pl.printer_model,
            est_seconds=pl.est_seconds,
            weight_g=pl.weight_g,
            filaments=json.dumps(pl.filaments),
            has_thumb=int(pl.thumbnail is not None),
        )
        if pl.thumbnail:
            (THUMB_DIR / f"{jid}.png").write_bytes(pl.thumbnail)
        ids.append(jid)
    manager.poke()
    return {"ok": True, "job_ids": ids}


@app.get("/thumbs/printer/{pid}.png")
def printer_thumb(pid: int):
    path = THUMB_DIR / f"printer-{pid}.png"
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "max-age=60"})


@app.get("/thumbs/{jid}.png")
def thumb(jid: int):
    path = THUMB_DIR / f"{jid}.png"
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="image/png", headers={"Cache-Control": "max-age=86400"})


# ---- admin ----------------------------------------------------------------

@app.get("/admin/login")
def login_form(request: Request):
    return templates.TemplateResponse(request, "login.html", {"error": None})


@app.post("/admin/login")
def login(request: Request, password: str = Form(...)):
    if hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode()):
        request.session["admin"] = True
        return back()
    return templates.TemplateResponse(request, "login.html", {"error": "Wrong password"}, status_code=401)


@app.post("/admin/logout")
def logout(request: Request):
    request.session.clear()
    return back("/")


@app.get("/admin")
def admin(request: Request):
    require_admin(request)
    printers = db.list_printers()
    views = {v["id"]: v for v in manager.snapshot()["printers"]}
    return templates.TemplateResponse(request, "admin.html", {
        "printers": printers,
        "views": views,
        "queue": db.list_jobs(("queued", "uploading", "printing")),
        "history": db.recent_finished(50),
        "models": MODELS,
        "flash": request.session.pop("flash", None),
    })


def _printer_fields(name, ip, serial, access_code, model, use_ams):
    name, ip, serial, access_code = name.strip(), ip.strip(), serial.strip().upper(), access_code.strip()
    if not (name and ip and serial and access_code):
        raise ValueError("Name, IP, serial and access code are all required")
    if model and model not in MODELS:
        raise ValueError("Unknown model")
    return dict(name=name, ip=ip, serial=serial, access_code=access_code, model=model, use_ams=int(bool(use_ams)))


@app.post("/admin/printers")
def add_printer(request: Request, name: str = Form(...), ip: str = Form(...), serial: str = Form(...),
                access_code: str = Form(...), model: str = Form(""), use_ams: str = Form("")):
    require_admin(request)
    try:
        f = _printer_fields(name, ip, serial, access_code, model, use_ams)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    pid = db.add_printer(**f)
    manager.connect(pid)
    msg = f"Added {f['name']}."
    if not probe(f["ip"]):
        msg += f" Warning: couldn't reach {f['ip']}:8883 - check the IP and that LAN mode is on."
        flash(request, msg, "warn")
    else:
        flash(request, msg)
    return back()


@app.post("/admin/printers/{pid}/edit")
def edit_printer(request: Request, pid: int, name: str = Form(...), ip: str = Form(...),
                 serial: str = Form(...), access_code: str = Form(""), model: str = Form(""),
                 use_ams: str = Form(""), enabled: str = Form("")):
    require_admin(request)
    p = db.get_printer(pid)
    if not p:
        raise HTTPException(404)
    try:
        f = _printer_fields(name, ip, serial, access_code or p["access_code"], model, use_ams)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    db.update_printer(pid, enabled=int(bool(enabled)), **f)
    manager.connect(pid)
    flash(request, f"Saved {f['name']}.")
    return back()


@app.post("/admin/printers/{pid}/delete")
def delete_printer(request: Request, pid: int):
    require_admin(request)
    manager.disconnect(pid)
    db.delete_printer(pid)
    flash(request, "Printer removed.")
    return back()


@app.post("/admin/printers/{pid}/{action}")
def printer_action(request: Request, pid: int, action: str):
    require_admin(request)
    if action == "mark-dirty":
        db.update_printer(pid, bed_clear=0)
        return back()
    if action == "clear-bed":
        if err := manager.clear_bed(pid):
            flash(request, err, "error")
        return back()
    client = manager.client(pid)
    if not client or not client.online:
        flash(request, "Printer is offline", "error")
        return back()
    try:
        {"pause": client.pause, "resume": client.resume, "stop": client.stop_print}[action]()
    except KeyError:
        raise HTTPException(404)
    except ConnectionError as e:
        flash(request, str(e), "error")
    else:
        flash(request, f"Sent {action}.")
    return back()


@app.post("/admin/jobs/{jid}/{action}")
def job_action(request: Request, jid: int, action: str, target_printer: str = Form("")):
    require_admin(request)
    job = db.get_job(jid)
    if not job:
        raise HTTPException(404)
    if action == "up":
        db.move_job(jid, -1)
    elif action == "down":
        db.move_job(jid, +1)
    elif action == "requeue":
        if job["status"] in ("uploading", "printing"):
            flash(request, "Job is already on a printer.", "error")
        else:
            db.requeue_job(jid)
    elif action == "cancel":
        if job["status"] in ("uploading", "printing"):
            flash(request, "Job is on a printer - stop it from the printer controls first.", "error")
        else:
            db.update_job(jid, status="cancelled")
    elif action == "target":
        db.update_job(jid, target_printer=int(target_printer) if target_printer.isdigit() else None)
    elif action == "delete":
        if job["status"] in ("uploading", "printing"):
            flash(request, "Can't delete a job that is printing.", "error")
            return back()
        db.delete_job(jid)
        (THUMB_DIR / f"{jid}.png").unlink(missing_ok=True)
        if not db.one("SELECT 1 FROM jobs WHERE stored_name=?", (job["stored_name"],)):
            (UPLOAD_DIR / job["stored_name"]).unlink(missing_ok=True)
    else:
        raise HTTPException(404)
    manager.poke()
    return back()


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        return RedirectResponse(exc.headers["Location"], status_code=303)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
