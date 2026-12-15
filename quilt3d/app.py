import hmac
import json
import logging
import math
import os
import re
import secrets
import tempfile
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Body, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.middleware.sessions import SessionMiddleware

from . import auth, db, limits, model_preview, notify, slice_tasks, threemf
from .bambu import probe
from .config import (
    ADMIN_PASSWORD,
    MAX_UPLOAD_MB,
    ORCA_PROFILES_DIR,
    ORCA_SLICER,
    SECRET_KEY,
    THUMB_DIR,
    UPLOAD_DIR,
)
from .manager import compatible, manager, spool_matches
from .orca_catalog import (
    load_official_printers,
    official_profile_files,
    official_profile_id,
)
from .slicer import OrcaSlicer, ProfileError, SlicerUnavailable, SlicingError, load_profiles
from .threemf import MODELS

log = logging.getLogger(__name__)
HERE = Path(__file__).parent


@asynccontextmanager
async def lifespan(app: FastAPI):
    manager.start()
    slice_tasks.start(_enqueue_sliced_result)
    yield
    slice_tasks.shutdown()
    manager.shutdown()


app = FastAPI(title="quilt3d", lifespan=lifespan, docs_url=None, redoc_url=None)
app.add_middleware(SessionMiddleware, secret_key=SECRET_KEY, session_cookie="quilt3d",
                   same_site="strict", max_age=7 * 24 * 3600)
app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
templates = Jinja2Templates(directory=HERE / "templates")

# The session cookie is SameSite=strict, so it isn't sent when GitHub redirects the browser
# back to our callback. This separate signed, short-lived Lax cookie carries the OAuth
# transaction (state, what we're doing, and which account to link to) across that hop.
_oauth = URLSafeTimedSerializer(SECRET_KEY, salt="github-oauth")
OAUTH_COOKIE = "quilt3d_gh"
OAUTH_PATH = "/auth/github"
OAUTH_MAX_AGE = 600


def _strftime(fmt: str, t: time.struct_time) -> str:
    # %-d (no leading zero) is glibc-only; drop the day in by hand so this works on Windows too.
    return time.strftime(fmt, t).replace("{d}", str(t.tm_mday))


def _when(ts: float | None) -> str:
    if not ts:
        return ""
    t = time.localtime(ts)
    return _strftime("{d} %b, %H:%M" if t.tm_year == time.localtime().tm_year else "{d} %b %Y", t)


templates.env.filters["when"] = _when
templates.env.filters["day"] = lambda ts: _strftime("{d} %B %Y", time.localtime(ts)) if ts else ""


def current_user(request: Request) -> dict | None:
    uid = request.session.get("user_id")
    return db.get_user(uid) if uid else None


def is_admin(request: Request) -> bool:
    if request.session.get("admin"):
        return True
    u = current_user(request)
    return bool(u and u["is_admin"])


def _signin_providers() -> list[dict]:
    """Enabled, fully-configured generic OAuth providers, for the sign-in buttons."""
    return [{"slug": p["slug"], "name": p["name"]} for p in db.list_oauth_providers(enabled_only=True)
            if auth.oauth_provider_ready(p)]


def tmpl(request: Request, name: str, status_code: int = 200, **ctx):
    return templates.TemplateResponse(
        request, name,
        {"user": current_user(request), "github_enabled": auth.github_enabled(),
         "oauth_providers": _signin_providers(), **ctx},
        status_code=status_code)


def require_admin(request: Request):
    if not is_admin(request):
        raise HTTPException(status_code=303, headers={"Location": "/admin/login"})


def flash(request: Request, msg: str, kind: str = "ok"):
    request.session["flash"] = {"msg": msg, "kind": kind}


def _actor(request: Request) -> str:
    """A human label for whoever is making an admin request, for the audit log."""
    u = current_user(request)
    if u:
        return f"{u['display_name']} (admin)" if u["is_admin"] else u["display_name"]
    return "admin code" if request.session.get("admin") else "unknown"


def audit(request: Request, action: str, detail: str = ""):
    db.add_audit(_actor(request), action, detail)


def back(url: str = "/admin") -> RedirectResponse:
    return RedirectResponse(url, status_code=303)


# ---- public ---------------------------------------------------------------

@app.get("/")
def index(request: Request):
    printers = [{"id": p["id"], "name": p["name"]} for p in db.list_printers() if p["enabled"]]
    return tmpl(request, "index.html", printers=printers, is_admin=is_admin(request))


@app.get("/service-worker.js")
def notification_service_worker():
    return FileResponse(
        HERE / "static" / "notify-sw.js",
        media_type="application/javascript",
        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"},
    )


@app.get("/upload")
def upload_page(request: Request):
    printers = [{"id": p["id"], "name": p["name"]} for p in db.list_printers() if p["enabled"]]
    require_login = db.get_setting("require_login_to_print", "0") == "1"
    try:
        orca_profiles = _orca_profile_options(request)
        orca_error = "" if orca_profiles else "No configured Orca profiles match an available printer."
    except SlicingError as e:
        orca_profiles, orca_error = [], str(e)
    return tmpl(request, "upload.html", printers=printers, max_mb=MAX_UPLOAD_MB,
                require_login=require_login, orca_profiles=orca_profiles, orca_error=orca_error,
                is_admin=is_admin(request))


def _orca_bed_shape(profile) -> list[list[float]]:
    try:
        settings = json.loads(profile.machine_settings.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ProfileError(f"Could not read machine profile '{profile.machine_settings.name}': {e}") from e
    if not isinstance(settings, dict):
        raise ProfileError(f"Machine profile '{profile.machine_settings.name}' must be a JSON object")
    raw_shape = settings.get("printable_area") or settings.get("bed_shape")
    if not isinstance(raw_shape, list):
        raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has no printable bed shape")
    points = []
    for point in raw_shape:
        if isinstance(point, str):
            match = re.fullmatch(r"\s*(-?\d+(?:\.\d+)?)x(-?\d+(?:\.\d+)?)\s*", point)
            if not match:
                raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has an invalid printable bed shape")
            try:
                x, y = float(match[1]), float(match[2])
            except (ValueError, OverflowError) as e:
                raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has an invalid printable bed shape") from e
        elif isinstance(point, list) and len(point) >= 2:
            try:
                x, y = float(point[0]), float(point[1])
            except (TypeError, ValueError, OverflowError) as e:
                raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has an invalid printable bed shape") from e
        else:
            raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has an invalid printable bed shape")
        if not math.isfinite(x) or not math.isfinite(y):
            raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has an invalid printable bed shape")
        points.append([x, y])
    if len(points) < 3:
        raise ProfileError(f"Machine profile '{profile.machine_settings.name}' has an invalid printable bed shape")
    return points


_preview_slots = threading.BoundedSemaphore(2)
MAX_ACTIVE_SLICES_PER_USER = 3
MAX_ACTIVE_SLICES_ANONYMOUS = 5
MAX_ACTIVE_SLICES_TOTAL = 50


@app.post("/api/model-preview")
def api_model_preview(
    request: Request,
    file: UploadFile = File(...),
    profile_id: str = Form(...),
):
    _require_print_access(request)
    name = Path(file.filename or "model.stl").name
    suffix = Path(name).suffix.lower()
    if suffix not in (".stl", ".3mf"):
        raise HTTPException(400, "Preview an STL or 3MF model")
    try:
        options = {option["id"]: option for option in _orca_profile_options(request)}
    except SlicerUnavailable as e:
        raise HTTPException(503, str(e)) from e
    except SlicingError as e:
        raise HTTPException(400, str(e)) from e
    if profile_id not in options:
        raise HTTPException(400, "Choose an Orca profile compatible with an enabled printer")
    if not _preview_slots.acquire(blocking=False):
        raise HTTPException(429, "Too many previews are being generated. Try again in a moment.")
    try:
        return _build_preview(file, suffix, options[profile_id]["bed"])
    finally:
        _preview_slots.release()


def _build_preview(file: UploadFile, suffix: str, bed: list) -> dict:
    max_preview_bytes = min(MAX_UPLOAD_MB * 1024 * 1024, 128 * 1024 * 1024)
    preview_path = None
    try:
        with tempfile.NamedTemporaryFile(
            prefix=".preview-", suffix=suffix, dir=UPLOAD_DIR, delete=False
        ) as preview_file:
            preview_path = Path(preview_file.name)
            size = 0
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > max_preview_bytes:
                    raise HTTPException(
                        413,
                        "This model is too large to preview here; you can still submit it for slicing.",
                    )
                preview_file.write(chunk)
        mesh = model_preview.preview_mesh(preview_path)
    except model_preview.ModelPreviewError as e:
        raise HTTPException(400, str(e)) from e
    finally:
        if preview_path:
            preview_path.unlink(missing_ok=True)
    return {**mesh, "bed": bed}


@app.get("/api/state")
def api_state(request: Request):
    snap = manager.snapshot()
    admin = is_admin(request)
    user = current_user(request)
    cancel_only_own = db.get_setting("users_cancel_own_only", "1") == "1"
    snap["is_admin"] = admin
    snap["require_login"] = db.get_setting("require_login_to_print", "0") == "1"
    snap["user_id"] = user["id"] if user else None
    snap["allow_cancel_any"] = bool(user and not cancel_only_own)
    snap["allowed_printer_ids"] = db.get_user_allowed_printers(user["id"]) if user else None
    if not admin:
        for p in snap["printers"]:
            p["hms"] = []  # public gets the descriptions (p["issues"]) but not codes/links
    return snap


@app.post("/api/printers/{pid}/clear-bed")
def api_clear_bed(pid: int):
    if err := manager.clear_bed(pid):
        raise HTTPException(409, err)
    return {"ok": True}


_SAFE = re.compile(r"[^A-Za-z0-9._ -]+")


def _require_print_access(request: Request) -> dict | None:
    user = current_user(request)
    if db.get_setting("require_login_to_print", "0") == "1" and not user and not request.session.get("admin"):
        raise HTTPException(403, "You need to log in to add prints")
    if user and not user["can_print"]:
        raise HTTPException(403, "Your printing privileges have been revoked")
    if user and not is_admin(request) and db.get_user_allowed_printers(user["id"]) == []:
        raise HTTPException(403, "Your account doesn't have access to any printers yet. Ask an admin.")
    return user


def _save_upload(file: UploadFile, stored_name: str) -> Path:
    dest = UPLOAD_DIR / stored_name
    limit = MAX_UPLOAD_MB * 1024 * 1024
    size = 0
    try:
        with open(dest, "wb") as out:
            while chunk := file.file.read(1024 * 1024):
                size += len(chunk)
                if size > limit:
                    raise HTTPException(413, f"File larger than {MAX_UPLOAD_MB} MB")
                out.write(chunk)
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return dest


def _queue_sliced_file(
    dest: Path,
    name: str,
    uploader: str,
    target: int | None,
    user_id: int | None,
    *,
    draft: bool,
    skip_limits: bool = False,
    complete_slice_task: str | None = None,
) -> dict:
    try:
        plates = threemf.parse(dest)
    except threemf.InvalidFile as e:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, str(e))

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

    jobs, token = [], secrets.token_urlsafe(16)
    for pl in plates:
        jobs.append({
            "original_name": name if len(plates) == 1 else f"{name} (plate {pl.index})",
            "stored_name": dest.name,
            "uploader": uploader[:120],
            "user_id": user_id,
            "target_printer": target,
            "plate": pl.index,
            "printer_model": pl.printer_model,
            "est_seconds": pl.est_seconds,
            "weight_g": pl.weight_g,
            "filaments": json.dumps(pl.filaments),
            "has_thumb": int(pl.thumbnail is not None),
            "edit_token": token,
            "status": "draft" if draft else "queued",
        })
    try:
        with db.tx() as conn:
            if user_id is not None and not skip_limits:
                items = [{
                    "est_seconds": pl.est_seconds,
                    "weight_g": pl.weight_g,
                    "filaments": pl.filaments,
                } for pl in plates]
                if error := limits.check_upload(user_id, items, draft=draft):
                    raise HTTPException(429, error)
            ids = db.add_jobs(jobs, conn=conn)
            if complete_slice_task:
                db.update_slice_task(
                    complete_slice_task,
                    conn=conn,
                    status="completed",
                    result_job_ids=json.dumps(ids),
                    result_token=token,
                    error="",
                )
    except HTTPException:
        dest.unlink(missing_ok=True)
        raise
    for pl, jid in zip(plates, ids):
        if pl.thumbnail:
            (THUMB_DIR / f"{jid}.png").write_bytes(pl.thumbnail)
    manager.poke()
    return {"job_ids": ids, "token": token,
            "jobs": [manager.job_view(db.get_job(i)) for i in ids]}


def _enqueue_sliced_result(dest: Path, task: dict) -> dict:
    if task.get("download_gcode"):
        db.update_slice_task(
            task["id"],
            status="completed",
            result_job_ids="[]",
            result_token="",
            error="",
        )
        return {}
    user_id = task["user_id"]
    if user_id is not None and not db.get_user(user_id):
        user_id = None
    return _queue_sliced_file(
        dest, task["source_name"], task["uploader"], None, user_id,
        draft=True, skip_limits=bool(task["skip_limits"]),
        complete_slice_task=task["id"],
    )


def _orca_profile_options(request: Request) -> list[dict]:
    slicer = OrcaSlicer()
    slicer.executable_path()
    user = current_user(request)
    allowed = db.get_user_allowed_printers(user["id"]) if user and not is_admin(request) else None
    printers = [p for p in db.list_printers()
                if p["enabled"] and (allowed is None or p["id"] in allowed)]
    options = []
    for profile in slicer.profiles().values():
        if not any(compatible(profile.printer_model_id, p["model"]) for p in printers):
            continue
        try:
            bed = _orca_bed_shape(profile)
        except ProfileError as e:
            log.warning("Skipping Orca profile %s: %s", profile.id, e)
            continue
        options.append({
            "id": profile.id,
            "model": MODELS.get(profile.printer_model_id, profile.printer_model_id),
            "filaments": sorted(profile.filaments),
            "bed": bed,
        })
    return options


def _orca_printer_setup_options(printers: list[dict], existing_profile_ids: set[str]) -> list[dict]:
    official_printers = load_official_printers()
    options = []
    for printer in printers:
        if not printer["enabled"]:
            continue
        model_name = MODELS.get(printer["model"])
        if not model_name:
            continue
        official_model_name = f"Bambu Lab {model_name}"
        variants = [
            preset for preset in official_printers
            if preset.model == official_model_name
        ]
        if not variants:
            continue
        selected = next(
            (preset for preset in variants if official_profile_id(preset) in existing_profile_ids),
            None,
        )
        variants.sort(key=lambda preset: (preset.variant != "0.4", preset.variant))
        options.append({
            "id": printer["id"],
            "name": printer["name"],
            "model": model_name,
            "variants": [{
                "name": preset.name,
                "nozzle": preset.variant,
                "selected": bool(selected and preset.name == selected.name)
                    or (selected is None and preset.variant == "0.4"),
            } for preset in variants],
            "configured": selected is not None,
        })
    return options


@app.post("/api/jobs")
def api_upload(
    request: Request,
    file: UploadFile = File(...),
    uploader: str = Form(""),
    target_printer: str = Form(""),
    draft: str = Form(""),
):
    """Add a sliced file. Draft jobs wait for printer and filament confirmation."""
    user = _require_print_access(request)
    name = Path(file.filename or "upload.gcode.3mf").name
    if not name.lower().endswith(".3mf"):
        raise HTTPException(400, "Upload a sliced .gcode.3mf file")
    name = _SAFE.sub("_", name)[:120]
    stored = f"{uuid.uuid4().hex}.gcode.3mf"
    dest = _save_upload(file, stored)
    target = int(target_printer) if target_printer.strip().isdigit() else None
    try:
        result = _queue_sliced_file(
            dest, name, uploader.strip(), target, user["id"] if user else None,
            draft=bool(draft), skip_limits=is_admin(request),
        )
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    return {"ok": True, **result}


@app.post("/api/slice-jobs")
def api_create_slice_job(
    request: Request,
    file: UploadFile = File(...),
    uploader: str = Form(""),
    profile_id: str = Form(...),
    filament: str = Form(...),
    quantity: int = Form(1),
    settings: str = Form("{}"),
    download_gcode: str = Form("0"),
):
    user = _require_print_access(request)
    if download_gcode not in ("0", "1"):
        raise HTTPException(400, "Invalid G-code download option")
    download_only = download_gcode == "1"
    if download_only and not is_admin(request):
        raise HTTPException(403, "Only admins can download sliced G-code")
    name = Path(file.filename or "model.stl").name
    suffix = Path(name).suffix.lower()
    if suffix not in (".stl", ".3mf"):
        raise HTTPException(400, "Upload an STL or 3MF model")
    name = _SAFE.sub("_", name)[:120]
    if not 1 <= quantity <= 100:
        raise HTTPException(400, "Quantity must be between 1 and 100")
    try:
        setting_values = json.loads(settings)
    except json.JSONDecodeError as e:
        raise HTTPException(400, "Slice settings must be valid JSON") from e
    if not isinstance(setting_values, dict):
        raise HTTPException(400, "Slice settings must be an object")

    if not is_admin(request):
        user_cap = MAX_ACTIVE_SLICES_PER_USER if user else MAX_ACTIVE_SLICES_ANONYMOUS
        if (db.count_active_slice_tasks(user["id"] if user else None) >= user_cap
                or db.count_all_active_slice_tasks() >= MAX_ACTIVE_SLICES_TOTAL):
            raise HTTPException(429, "Too many models are already waiting to be sliced. Try again shortly.")

    slicer = OrcaSlicer()
    try:
        profiles = slicer.profiles()
    except SlicerUnavailable as e:
        raise HTTPException(503, str(e)) from e
    except SlicingError as e:
        raise HTTPException(400, str(e)) from e
    profile = profiles.get(profile_id)
    if not profile:
        raise HTTPException(400, "Choose a configured OrcaSlicer profile")
    source: Path | None = None
    try:
        visible_ids = {option["id"] for option in _orca_profile_options(request)}
        if profile_id not in visible_ids:
            raise HTTPException(400, "This profile has no compatible printer available to your account")
        task_id = uuid.uuid4().hex
        source_stored = f"{task_id}{suffix}"
        source = _save_upload(file, source_stored)
        slicer.command(
            source, UPLOAD_DIR / f"{task_id}.gcode.3mf", profile, filament,
            setting_values, quantity,
        )
    except HTTPException:
        if source:
            source.unlink(missing_ok=True)
        raise
    except SlicerUnavailable as e:
        if source:
            source.unlink(missing_ok=True)
        raise HTTPException(503, str(e)) from e
    except SlicingError as e:
        if source:
            source.unlink(missing_ok=True)
        raise HTTPException(400, str(e)) from e

    token = secrets.token_urlsafe(24)
    try:
        db.create_slice_task({
            "id": task_id,
            "token": token,
            "user_id": user["id"] if user else None,
            "source_name": name,
            "source_stored": source_stored,
            "uploader": uploader.strip()[:120],
            "profile_id": profile_id,
            "filament": filament,
            "settings": json.dumps(setting_values),
            "quantity": quantity,
            "skip_limits": int(is_admin(request)),
            "download_gcode": int(download_only),
        })
    except Exception:
        source.unlink(missing_ok=True)
        raise
    slice_tasks.wake()
    return {"ok": True, "slice_job_id": task_id, "token": token}


@app.get("/api/slice-jobs/{task_id}")
def api_get_slice_job(request: Request, task_id: str):
    task = db.get_slice_task(task_id)
    if not task:
        raise HTTPException(404, "No such slicing job")
    user = current_user(request)
    token = request.headers.get("X-Job-Token", "")
    if not (is_admin(request) or (user and user["id"] == task["user_id"])
            or _token_matches(token, task["token"])):
        raise HTTPException(403, "Only the person who submitted this slice can view it")
    result = {
        "status": task["status"],
        "error": task["error"],
    }
    if task["status"] == "completed":
        if task.get("download_gcode"):
            result["download_gcode"] = True
        else:
            ids = json.loads(task["result_job_ids"])
            result.update(
                job_ids=ids,
                token=task["result_token"],
                jobs=[manager.job_view(db.get_job(jid)) for jid in ids],
            )
    return result


@app.get("/api/slice-jobs/{task_id}/download")
def api_download_slice_job(request: Request, task_id: str):
    if not is_admin(request):
        raise HTTPException(403, "Only admins can download sliced G-code")
    task = db.get_slice_task(task_id)
    if not task or not task.get("download_gcode"):
        raise HTTPException(404, "No downloadable slicing job")
    if task["status"] != "completed":
        raise HTTPException(409, "Slicing has not completed")
    path = UPLOAD_DIR / f"{task['id']}.gcode.3mf"
    if not path.is_file():
        raise HTTPException(404, "The sliced G-code is no longer available")
    filename = f"{Path(task['source_name']).stem}.gcode.3mf"
    return FileResponse(
        path,
        media_type="application/octet-stream",
        filename=filename,
        headers={"Cache-Control": "no-store"},
    )


def _token_matches(supplied: str, expected: str) -> bool:
    return bool(supplied and expected) and hmac.compare_digest(
        supplied.encode("utf-8"), expected.encode("utf-8"))


def _own_job(request: Request, jid: int, token: str, statuses=("queued", "draft")) -> dict:
    job = db.get_job(jid)
    if not job:
        raise HTTPException(404, "No such job")
    if not is_admin(request) and not _token_matches(token, job["edit_token"] or ""):
        raise HTTPException(403, "Only the person who added this job (or an admin) can change it")
    if job["status"] not in statuses:
        raise HTTPException(409, "This job has already been sent to a printer"
                            if job["status"] in ("uploading", "printing") else "This job can't be changed any more")
    return job


@app.post("/api/jobs/{jid}/ams")
def api_set_ams(request: Request, jid: int, body: dict = Body(...)):
    """Choose the printer and AMS slots for a queued job.
    body: {token, printer_id, slots: {filament id: tray index | "auto" | "ext"} | null}"""
    job = _own_job(request, jid, str(body.get("token") or ""))
    user = current_user(request)

    def submit_draft():
        if not body.get("submit"):
            return
        with db.tx() as conn:
            if job["status"] == "draft" and user and not is_admin(request):
                if error := limits.check_draft_submission(user["id"], job):
                    raise HTTPException(429, error)
            db.submit_draft(jid, conn=conn)

    pid = body.get("printer_id")
    if pid in (None, ""):
        db.update_job(jid, target_printer=None, ams_mapping=None, error="")
        submit_draft()
        manager.poke()
        return {"ok": True}
    p = db.get_printer(int(pid))
    if not p:
        raise HTTPException(400, "Unknown printer")
    if not compatible(job["printer_model"], p["model"]):
        raise HTTPException(400, f"This file was sliced for {MODELS.get(job['printer_model'], job['printer_model'])}")
    if not is_admin(request):
        u = current_user(request)
        if u:
            allowed = db.get_user_allowed_printers(u["id"])
            if allowed is not None and p["id"] not in allowed:
                raise HTTPException(403, f"You don't have access to {p['name']}")
    slots = body.get("slots") or None
    if slots is not None:
        if not isinstance(slots, dict):
            raise HTTPException(400, "Bad slot choice")
        ids = {str(f["id"]) for f in json.loads(job["filaments"] or "[]")}
        clean = {}
        for k, v in slots.items():
            if str(k) not in ids:
                continue
            if v in ("auto", "ext") or (isinstance(v, int) and 0 <= v < 256):
                clean[str(k)] = v
            else:
                raise HTTPException(400, "Bad slot choice")
        slots = None if all(v == "auto" for v in clean.values()) else clean
    db.update_job(jid, target_printer=p["id"], ams_mapping=json.dumps(slots) if slots else None, error="")
    submit_draft()
    manager.poke()
    return {"ok": True}


@app.post("/api/jobs/{jid}/cancel")
def api_cancel(request: Request, jid: int, body: dict = Body(default={})):
    """Take a job out of the queue, or stop it if it's already being sent or printing."""
    job = db.get_job(jid)
    if not job:
        raise HTTPException(404, "No such job")
    user = current_user(request)
    token = str(body.get("token") or "")
    # A stored edit token only proves ownership of an anonymous upload. Jobs tied to an
    # account are owned by that account, so a shared browser's leftover token can't be used
    # to cancel someone else's print when "users can cancel only their own prints" is on.
    owns_job = bool(
        (user and job["user_id"] == user["id"])
        or (not job["user_id"] and _token_matches(token, job["edit_token"] or ""))
    )
    allow_cancel_any = bool(user and db.get_setting("users_cancel_own_only", "1") != "1")
    if not is_admin(request) and not owns_job and not allow_cancel_any:
        raise HTTPException(403, "Only the person who added this job (or an admin) can cancel it")
    if job["status"] not in ("queued", "draft", "uploading", "printing"):
        raise HTTPException(409, "This job can't be cancelled any more")
    if job["status"] == "draft":
        db.remove_job(job)  # never made it into the queue: no trace needed
    elif job["status"] == "queued":
        db.update_job(jid, status="cancelled", finished_at=time.time())
    elif err := manager.cancel_job(
        job, "an admin" if is_admin(request) else "the uploader" if owns_job else "a user"
    ):
        raise HTTPException(409, err)
    manager.poke()
    return {"ok": True}


@app.get("/api/printers/{pid}/camera.mjpg")
def camera_stream(pid: int):
    cam = manager.camera(pid)
    if not cam:
        raise HTTPException(404, "No camera for this printer")

    def frames():
        last = 0.0
        while True:
            cam.want()
            frame, t = cam.wait_frame(last, timeout=5)
            if frame and t > last:
                last = t
                yield (b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: "
                       + str(len(frame)).encode() + b"\r\n\r\n" + frame + b"\r\n")

    return StreamingResponse(frames(), media_type="multipart/x-mixed-replace; boundary=frame",
                             headers={"Cache-Control": "no-store"})


@app.get("/api/qr.svg")
def qr_code(u: str):
    """QR code for a Bambu Lab help page, so a kiosk screen can hand the link to a phone."""
    import io
    from urllib.parse import urlparse

    import segno
    host = urlparse(u).hostname or ""
    if not (host == "bambulab.com" or host.endswith(".bambulab.com")):
        raise HTTPException(400, "Only Bambu Lab links")
    out = io.BytesIO()
    segno.make(u, error="m").save(out, kind="svg", scale=6, border=2, dark="#000", light="#fff", xmldecl=False)
    return Response(out.getvalue(), media_type="image/svg+xml", headers={"Cache-Control": "max-age=86400"})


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

@app.get("/login")
def user_login_form(request: Request):
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return tmpl(request, "user_login.html", error=None,
                registration_enabled=db.get_setting("self_registration_enabled", "0") == "1")


def _safe_next(url: str) -> str:
    return url if url.startswith("/") and not url.startswith("//") else "/"


@app.post("/login")
def user_login(request: Request, username: str = Form(...), password: str = Form(...), next: str = Form("/")):
    user = auth.authenticate_password(username, password)
    if not user:
        return tmpl(request, "user_login.html", status_code=401, error="Wrong username or password", next=next,
                    registration_enabled=db.get_setting("self_registration_enabled", "0") == "1")
    request.session["user_id"] = user["id"]
    return RedirectResponse(_safe_next(next), status_code=303)


@app.get("/account")
def account(request: Request):
    """The user tab: log in when logged out, otherwise your printing stats."""
    user = current_user(request)
    if not user:
        return tmpl(request, "user_login.html", error=None, next="/account",
                    registration_enabled=db.get_setting("self_registration_enabled", "0") == "1")
    jobs = db.query("SELECT * FROM jobs WHERE user_id=? AND status!='draft' ORDER BY created_at DESC", (user["id"],))
    done = [j for j in jobs if j["status"] == "done"]
    ended = [j for j in jobs if j["status"] in ("done", "failed", "cancelled")]
    printer_names = {p["id"]: p["name"] for p in db.list_printers()}
    counts: dict[int, int] = {}
    for j in done:
        if j["printer_id"]:
            counts[j["printer_id"]] = counts.get(j["printer_id"], 0) + 1
    fav = max(counts, key=counts.get) if counts else None
    stats = {
        "total": len(jobs),
        "done": len(done),
        "failed": sum(j["status"] == "failed" for j in jobs),
        "cancelled": sum(j["status"] == "cancelled" for j in jobs),
        "waiting": sum(j["status"] in ("queued", "uploading") for j in jobs),
        "printing": sum(j["status"] == "printing" for j in jobs),
        "hours": sum((j["finished_at"] or 0) - (j["started_at"] or 0) for j in done
                     if j["finished_at"] and j["started_at"]) / 3600,
        "grams": sum(j["weight_g"] or 0 for j in done),
        "success": round(100 * len(done) / len(ended)) if ended else None,
        "favourite": printer_names.get(fav) if fav else None,
        "member_since": user["created_at"],
    }
    creds = db.get_user_credentials(user["id"])
    by_provider = {c["provider"]: c for c in creds}
    username = next((c["provider_uid"] for c in creds if c["provider"] == "password"), "")
    github = by_provider.get("github")
    oauth_links = [{"slug": p["slug"], "name": p["name"],
                    "connected": f"oauth:{p['slug']}" in by_provider,
                    "login": (by_provider.get(f"oauth:{p['slug']}") or {}).get("secret")}
                   for p in db.list_oauth_providers(enabled_only=True) if auth.oauth_provider_ready(p)]
    notification_rules = db.list_notification_rules(user["id"])
    event_names = dict(notify.EVENTS)
    for rule in notification_rules:
        try:
            selected = json.loads(rule["events"])
        except ValueError:
            selected = []
        rule["event_labels"] = [event_names[event] for event in selected if event in event_names]
    return tmpl(request, "account.html", stats=stats, recent=jobs[:12], printer_names=printer_names,
                limits=limits.summary(user["id"]), username=username, admin=is_admin(request),
                github_login=github["secret"] if github else None,
                oauth_links=oauth_links, can_disconnect=len(creds) > 1,
                notification_rules=notification_rules, notification_events=notify.EVENTS,
                notification_printers=db.list_printers(), push_public_key=notify.vapid_public_key(),
                push_available=notify.push_available(),
                push_subscription_count=db.count_push_subscriptions(user["id"]),
                flash=request.session.pop("flash", None))


def _notification_user(request: Request) -> dict:
    user = current_user(request)
    if not user:
        raise HTTPException(401, "Sign in to manage notifications")
    return user


@app.post("/account/notifications/rules")
def add_notification_rule(
    request: Request,
    scope: str = Form(...),
    events: list[str] | None = Form(None),
    channel: str = Form(...),
    printer_id: str = Form(""),
    webhook_url: str = Form(""),
):
    user = _notification_user(request)
    selected_events = list(dict.fromkeys(events or []))
    if scope not in notify.SCOPES or channel not in ("push", "webhook"):
        raise HTTPException(400, "Invalid notification scope or channel")
    if not selected_events or any(event not in notify.EVENT_KEYS for event in selected_events):
        raise HTTPException(400, "Choose at least one valid event")
    if scope == "mine" and any(event in notify.PRINTER_EVENTS for event in selected_events):
        flash(request, "Printer health events require a printer or all-printers scope.", "error")
        return back("/account")
    if len(db.list_notification_rules(user["id"])) >= 25:
        flash(request, "You can have up to 25 notification rules.", "error")
        return back("/account")

    selected_printer = None
    if scope == "printer":
        if not printer_id.isdigit() or not (selected_printer := db.get_printer(int(printer_id))):
            raise HTTPException(400, "Choose a printer for this rule")
    if channel == "push" and not notify.push_available():
        flash(request, "Browser push is unavailable because cryptography is not installed.", "error")
        return back("/account")

    webhook_url = webhook_url.strip()
    if channel == "webhook":
        if len(webhook_url) > 2048 or not notify.validate_webhook_url(webhook_url):
            flash(request, "Webhook URL must use HTTPS and resolve only to public IP addresses.", "error")
            return back("/account")
    else:
        webhook_url = ""
    db.add_notification_rule(
        user_id=user["id"], scope=scope,
        printer_id=selected_printer["id"] if selected_printer else None,
        events=json.dumps(selected_events), channel=channel, webhook_url=webhook_url,
    )
    flash(request, "Notification rule added.")
    return back("/account")


@app.post("/account/notifications/rules/{rid}/toggle")
def toggle_notification_rule(request: Request, rid: int):
    user = _notification_user(request)
    rule = db.get_notification_rule(rid)
    if not rule or rule["user_id"] != user["id"]:
        raise HTTPException(404)
    db.update_notification_rule(rid, enabled=0 if rule["enabled"] else 1)
    return back("/account")


@app.post("/account/notifications/rules/{rid}/delete")
def delete_notification_rule(request: Request, rid: int):
    user = _notification_user(request)
    rule = db.get_notification_rule(rid)
    if not rule or rule["user_id"] != user["id"]:
        raise HTTPException(404)
    db.delete_notification_rule(rid)
    flash(request, "Notification rule removed.")
    return back("/account")


@app.post("/api/notifications/push")
def register_push_subscription(request: Request, subscription: dict = Body(...)):
    user = _notification_user(request)
    endpoint = subscription.get("endpoint")
    keys = subscription.get("keys")
    if not notify.push_available():
        raise HTTPException(503, "Browser push is unavailable")
    if (not isinstance(endpoint, str) or len(endpoint) > 2048
            or not notify.valid_push_endpoint(endpoint)
            or not isinstance(keys, dict)
            or not isinstance(keys.get("p256dh"), str)
            or not isinstance(keys.get("auth"), str)
            or len(keys["p256dh"]) > 256 or len(keys["auth"]) > 256):
        raise HTTPException(400, "Invalid browser push subscription")
    subscriptions = db.list_push_subscriptions(user["id"])
    if endpoint not in {sub["endpoint"] for sub in subscriptions} and len(subscriptions) >= 10:
        raise HTTPException(400, "You can connect up to 10 browsers")
    db.add_push_subscription(user["id"], endpoint, keys["p256dh"], keys["auth"])
    return {"ok": True}


@app.post("/api/notifications/push/remove")
def remove_push_subscription(request: Request, endpoint: str = Body(embed=True)):
    user = _notification_user(request)
    db.delete_user_push_subscription(user["id"], endpoint)
    return {"ok": True}


@app.post("/api/notifications/push/test")
def test_push_notifications(request: Request):
    user = _notification_user(request)
    return {"sent": notify.send_test(user["id"])}


@app.get("/register")
def user_register_form(request: Request):
    if db.get_setting("self_registration_enabled", "0") != "1":
        raise HTTPException(404)
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    return tmpl(request, "user_register.html", error=None)


@app.post("/register")
def user_register(request: Request, display_name: str = Form(...), username: str = Form(...),
                  password: str = Form(...)):
    if db.get_setting("self_registration_enabled", "0") != "1":
        raise HTTPException(404)
    if current_user(request):
        return RedirectResponse("/", status_code=303)
    display_name, username = display_name.strip(), username.strip().lower()
    if not (display_name and username and password):
        return tmpl(request, "user_register.html", status_code=400, error="All fields are required")
    if len(password) < 8:
        return tmpl(request, "user_register.html", status_code=400,
                    error="Password must be at least 8 characters")
    if db.get_credential("password", username):
        return tmpl(request, "user_register.html", status_code=409,
                    error=f"Username '{username}' is already taken")

    can_print = db.get_setting("registration_default_can_print", "0") == "1"
    uid = db.create_user(display_name, can_print=can_print)
    db.add_credential(uid, "password", username, auth.hash_password(password))
    default_printers = json.loads(db.get_setting("registration_default_printer_ids", "[]"))
    db.set_user_printer_access(uid, default_printers)
    request.session["user_id"] = uid
    return RedirectResponse("/account", status_code=303)


@app.post("/user/logout")
def user_logout(request: Request):
    request.session.pop("user_id", None)
    return RedirectResponse("/", status_code=303)


# ---- GitHub sign-in -------------------------------------------------------

@app.get("/auth/github/start")
def github_start(request: Request, action: str = "login", next: str = "/"):
    """Kick off the OAuth dance. action=login signs in or registers; action=link attaches
    GitHub to the account you're already signed in as."""
    if not auth.github_enabled():
        raise HTTPException(404)
    user = current_user(request)
    if action == "link" and not user:
        return RedirectResponse("/login", status_code=303)
    state = secrets.token_urlsafe(16)
    redirect_uri = str(request.url_for("github_callback"))
    ticket = _oauth.dumps({
        "state": state,
        "action": "link" if action == "link" else "login",
        "next": _safe_next(next),
        "uid": user["id"] if user else None,
        "redirect_uri": redirect_uri,
    })
    resp = RedirectResponse(auth.github_authorize_url(state, redirect_uri), status_code=303)
    resp.set_cookie(OAUTH_COOKIE, ticket, max_age=OAUTH_MAX_AGE, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https", path=OAUTH_PATH)
    return resp


@app.get("/auth/github/callback", name="github_callback")
def github_callback(request: Request, code: str = "", state: str = "", error: str = ""):
    if not auth.github_enabled():
        raise HTTPException(404)

    def finish(resp: Response) -> Response:
        resp.delete_cookie(OAUTH_COOKIE, path=OAUTH_PATH)
        return resp

    def bail(msg: str) -> Response:
        return finish(tmpl(request, "user_login.html", status_code=400, error=msg,
                           registration_enabled=db.get_setting("self_registration_enabled", "0") == "1"))

    ticket = request.cookies.get(OAUTH_COOKIE)
    if error or not code or not ticket:
        return bail("GitHub sign-in was cancelled. Please try again.")
    try:
        ctx = _oauth.loads(ticket, max_age=OAUTH_MAX_AGE)
    except BadData:
        return bail("GitHub sign-in expired or couldn't be verified. Please try again.")
    if not state or not hmac.compare_digest(state, ctx.get("state", "")):
        return bail("GitHub sign-in couldn't be verified. Please try again.")

    required_org = auth.github_required_org()
    try:
        account = auth.github_fetch_account(code, ctx["redirect_uri"], required_org)
    except Exception:
        log.exception("GitHub OAuth token/user request failed")
        return bail("Couldn't reach GitHub just now. Please try again.")
    if not account:
        return bail("GitHub didn't grant access. Please try again.")
    if required_org and not account.get("in_org"):
        return bail(f"Your GitHub account (@{account['login']}) isn't a member of the "
                    f"{required_org} organization, which is required to sign in here.")

    return _complete_oauth(request, "github", "GitHub", account, ctx, finish, bail)


def _complete_oauth(request, provider_key, label, account, ctx, finish, bail):
    """Shared tail of every OAuth callback: log in a known account, attach to the signed-in
    account (action=link), or register a new one. provider_key is the credentials.provider
    value ("github" or "oauth:<slug>")."""
    existing = db.get_credential(provider_key, account["id"])
    who = f"{label} account" + (f" ({account['login']})" if account.get("login") else "")

    # Attaching to the account you're already signed in as.
    if ctx.get("action") == "link":
        user = db.get_user(ctx.get("uid")) if ctx.get("uid") else None
        if not user:
            return bail(f"Your session expired. Log in and try connecting {label} again.")
        if existing and existing["user_id"] != user["id"]:
            flash(request, f"That {who} is already linked to another account.", "error")
        elif existing:
            flash(request, f"That {who} is already connected.")
        else:
            db.add_credential(user["id"], provider_key, account["id"], account["login"])
            flash(request, f"Connected {who}.")
        request.session["user_id"] = user["id"]
        return finish(RedirectResponse("/account", status_code=303))

    # Signing in. A known account logs straight in.
    if existing:
        if account["login"] and existing["secret"] != account["login"]:
            db.update_credential(existing["id"], secret=account["login"])  # keep display fresh
        request.session["user_id"] = existing["user_id"]
        return finish(RedirectResponse(ctx.get("next", "/"), status_code=303))

    # Unknown account: register, if sign-ups are open.
    if db.get_setting("self_registration_enabled", "0") != "1":
        return bail(f"This {label} account isn't linked to anyone yet, and sign-ups are closed. "
                    f"Ask an admin to create your account, then connect {label} from your account page.")
    can_print = db.get_setting("registration_default_can_print", "0") == "1"
    uid = db.create_user(account["name"], can_print=can_print)
    db.add_credential(uid, provider_key, account["id"], account["login"])
    db.set_user_printer_access(uid, json.loads(db.get_setting("registration_default_printer_ids", "[]")))
    request.session["user_id"] = uid
    return finish(RedirectResponse("/account", status_code=303))


# ---- Generic OAuth providers ----------------------------------------------

@app.get("/auth/oauth/{slug}/start")
def oauth_start(request: Request, slug: str, action: str = "login", next: str = "/"):
    provider = db.get_oauth_provider_by_slug(slug)
    if not provider or not provider["enabled"] or not auth.oauth_provider_ready(provider):
        raise HTTPException(404)
    user = current_user(request)
    if action == "link" and not user:
        return RedirectResponse("/login", status_code=303)
    state = secrets.token_urlsafe(16)
    redirect_uri = str(request.url_for("oauth_callback", slug=slug))
    ticket = _oauth.dumps({
        "state": state,
        "action": "link" if action == "link" else "login",
        "next": _safe_next(next),
        "uid": user["id"] if user else None,
        "redirect_uri": redirect_uri,
    })
    resp = RedirectResponse(auth.oauth_authorize_url(provider, state, redirect_uri), status_code=303)
    resp.set_cookie(OAUTH_COOKIE, ticket, max_age=OAUTH_MAX_AGE, httponly=True, samesite="lax",
                    secure=request.url.scheme == "https", path=f"/auth/oauth/{slug}")
    return resp


@app.get("/auth/oauth/{slug}/callback", name="oauth_callback")
def oauth_callback(request: Request, slug: str, code: str = "", state: str = "", error: str = ""):
    provider = db.get_oauth_provider_by_slug(slug)
    if not provider or not provider["enabled"] or not auth.oauth_provider_ready(provider):
        raise HTTPException(404)
    cookie_path = f"/auth/oauth/{slug}"
    label = provider["name"]

    def finish(resp: Response) -> Response:
        resp.delete_cookie(OAUTH_COOKIE, path=cookie_path)
        return resp

    def bail(msg: str) -> Response:
        return finish(tmpl(request, "user_login.html", status_code=400, error=msg,
                           registration_enabled=db.get_setting("self_registration_enabled", "0") == "1"))

    ticket = request.cookies.get(OAUTH_COOKIE)
    if error or not code or not ticket:
        return bail(f"{label} sign-in was cancelled. Please try again.")
    try:
        ctx = _oauth.loads(ticket, max_age=OAUTH_MAX_AGE)
    except BadData:
        return bail(f"{label} sign-in expired or couldn't be verified. Please try again.")
    if not state or not hmac.compare_digest(state, ctx.get("state", "")):
        return bail(f"{label} sign-in couldn't be verified. Please try again.")

    try:
        account = auth.oauth_fetch_account(provider, code, ctx["redirect_uri"])
    except Exception:
        log.exception("OAuth token/userinfo request failed for provider %s", slug)
        return bail(f"Couldn't reach {label} just now. Please try again.")
    if not account:
        return bail(f"{label} didn't grant access. Please try again.")

    return _complete_oauth(request, f"oauth:{slug}", label, account, ctx, finish, bail)


@app.post("/account/oauth/{slug}/disconnect")
def oauth_disconnect(request: Request, slug: str):
    return _disconnect_provider(request, f"oauth:{slug}")


@app.post("/account/github/disconnect")
def github_disconnect(request: Request):
    return _disconnect_provider(request, "github")


def _disconnect_provider(request: Request, provider_key: str) -> RedirectResponse:
    user = current_user(request)
    if not user:
        raise HTTPException(303, headers={"Location": "/login"})
    creds = db.get_user_credentials(user["id"])
    cred = next((c for c in creds if c["provider"] == provider_key), None)
    label = _provider_label(provider_key)
    if not cred:
        flash(request, f"No {label} account is connected.", "error")
    elif len(creds) == 1:
        # It's their only way in — don't lock them out.
        flash(request, f"Set a password before disconnecting {label}, or you'd be locked out.", "error")
    else:
        db.remove_credential(cred["id"])
        flash(request, f"Disconnected your {label} account.")
    return RedirectResponse("/account", status_code=303)


def _provider_label(provider_key: str) -> str:
    """Human name for a credentials.provider value ('github' or 'oauth:<slug>')."""
    if provider_key == "github":
        return "GitHub"
    if provider_key.startswith("oauth:"):
        p = db.get_oauth_provider_by_slug(provider_key[len("oauth:"):])
        if p:
            return p["name"]
    return "account"


@app.get("/admin/login")
def login_form(request: Request):
    return tmpl(request, "login.html", error=None)


@app.post("/admin/login")
def login(request: Request, password: str = Form(...)):
    if hmac.compare_digest(password.encode(), ADMIN_PASSWORD.encode()):
        request.session["admin"] = True
        audit(request, "Logged in with the admin code")
        return back()
    return tmpl(request, "login.html", status_code=401, error="Wrong password")


@app.post("/admin/logout")
def logout(request: Request):
    request.session.clear()
    return back("/")


@app.get("/admin")
def admin(request: Request):
    require_admin(request)
    printers = db.list_printers()
    users = db.list_users()
    groups = [{**group, "policy": json.loads(group["limits"] or "{}")}
              for group in db.list_groups()]
    views = {v["id"]: v for v in manager.snapshot()["printers"]}
    # Each slot with the amount recorded for the spool that's in it now (blank if swapped).
    spool_slots = {}
    for p in printers:
        recs = db.get_spools(p["id"])
        slots = []
        for t in (views.get(p["id"]) or {}).get("trays", []):
            rec = recs.get(t["label"])
            ok = rec and t["loaded"] and spool_matches(rec, t["type"], t["color"])
            slots.append({**t, "grams": round(rec["grams"]) if ok else "",
                          "rfid": t["remain"] if t["loaded"] and t["remain"] >= 0 else None})
        ext = recs.get("Ext")
        slots.append({"label": "Ext", "type": ext["type"] if ext else "", "color": ext["color"] if ext else "",
                      "loaded": True, "grams": round(ext["grams"]) if ext else "", "rfid": None})
        spool_slots[p["id"]] = slots
    pw_usernames = {c["user_id"]: c["provider_uid"]
                    for c in db.query("SELECT user_id, provider_uid FROM credentials WHERE provider='password'")}
    gh_logins = {c["user_id"]: c["secret"]
                 for c in db.query("SELECT user_id, secret FROM credentials WHERE provider='github'")}
    orca_executable_override = db.get_setting("orca_slicer")
    orca_profiles_dir_override = db.get_setting("orca_profiles_dir")
    orca_profiles_dir = Path(orca_profiles_dir_override or ORCA_PROFILES_DIR).expanduser().resolve()
    orca_manifest_path = orca_profiles_dir / "profiles.json"
    orca_manifest = json.dumps({"profiles": []}, indent=2)
    orca_profile_files = []
    orca_status_parts = []
    profiles_ready = False
    executable_ready = False
    profiles = {}
    try:
        if orca_manifest_path.is_file():
            if orca_manifest_path.stat().st_size > 256 * 1024:
                raise ValueError("profiles.json is too large to edit in the dashboard.")
            orca_manifest = orca_manifest_path.read_text(encoding="utf-8")
        orca_profile_files = sorted(
            path.name for path in orca_profiles_dir.glob("*.json")
            if path.name != "profiles.json"
        )
        profiles = OrcaSlicer().profiles()
        profiles_ready = bool(profiles)
        orca_status_parts.append(
            f"{len(profiles)} profile(s) loaded" if profiles else "No Orca profiles configured"
        )
    except (OSError, UnicodeDecodeError, ValueError, SlicingError) as e:
        orca_status_parts.append(str(e))
    try:
        OrcaSlicer().executable_path()
        executable_ready = True
        orca_status_parts.append("executable found")
    except SlicingError as e:
        orca_status_parts.append(str(e))
    orca_status = ("Ready · " if profiles_ready and executable_ready else "") + " · ".join(orca_status_parts)
    orca_setup_printers = []
    orca_setup_error = ""
    try:
        orca_setup_printers = _orca_printer_setup_options(
            printers,
            {
                profile.id for profile in profiles.values()
                if profile.id.startswith("orca-official-")
            },
        )
    except ValueError as e:
        orca_setup_error = str(e)
    return tmpl(request, "admin.html",
        printers=printers,
        views=views,
        spool_slots=spool_slots,
        queue=db.list_jobs(("queued", "uploading", "printing")),
        history=db.recent_finished(50),
        models=MODELS,
        flash=request.session.pop("flash", None),
        users=users,
        user_limits={u["id"]: json.loads(u["limits"] or "{}") for u in users},
        user_group_ids=db.list_user_group_ids(),
        groups=groups,
        group_member_counts=db.group_member_counts(),
        pw_usernames=pw_usernames,
        gh_logins=gh_logins,
        github={
            "client_id": db.get_setting("github_client_id") or "",
            "secret_set": bool(db.get_setting("github_client_secret") or auth.GITHUB_CLIENT_SECRET),
            "from_env": bool(auth.GITHUB_CLIENT_ID or auth.GITHUB_CLIENT_SECRET),
            "callback_url": str(request.url_for("github_callback")),
            "required_org": auth.github_required_org(),
        },
        oauth_admin=[{**p, "ready": auth.oauth_provider_ready(p),
                      "callback_url": str(request.url_for("oauth_callback", slug=p["slug"]))}
                     for p in db.list_oauth_providers()],
        user_printer_access=db.list_user_printer_access(),
        settings={
            "require_login_to_print": db.get_setting("require_login_to_print", "0") == "1",
            "users_cancel_own_only": db.get_setting("users_cancel_own_only", "1") == "1",
            "self_registration_enabled": db.get_setting("self_registration_enabled", "0") == "1",
            "registration_default_can_print": db.get_setting("registration_default_can_print", "0") == "1",
            "cancelled_job_limits": db.get_setting("cancelled_job_limits", "full"),
            "registration_default_printer_ids": json.loads(
                db.get_setting("registration_default_printer_ids", "[]")
            ),
        },
        orca={
            "executable_override": orca_executable_override,
            "executable_default": ORCA_SLICER,
            "profiles_dir_override": orca_profiles_dir_override,
            "profiles_dir_default": str(ORCA_PROFILES_DIR),
            "profiles_dir": str(orca_profiles_dir),
            "manifest": orca_manifest,
            "profile_files": orca_profile_files,
            "status": orca_status,
            "setup_printers": orca_setup_printers,
            "setup_error": orca_setup_error,
        },
        quiet={
            "enabled": db.get_setting("quiet_hours_enabled", "0") == "1",
            "start": db.get_setting("quiet_start", "22:00"),
            "end": db.get_setting("quiet_end", "07:00"),
            "active_now": db.in_quiet_hours(),
        },
        audit_log=db.list_audit(200),
    )


def _printer_fields(name, ip, serial, access_code, model, use_ams, camera):
    name, ip, serial, access_code = name.strip(), ip.strip(), serial.strip().upper(), access_code.strip()
    if not (name and ip and serial and access_code):
        raise ValueError("Name, IP, serial and access code are all required")
    if model and model not in MODELS:
        raise ValueError("Unknown model")
    return dict(name=name, ip=ip, serial=serial, access_code=access_code, model=model,
                use_ams=int(bool(use_ams)), camera=int(bool(camera)))


def _parse_limit_form(values: dict[str, str], *, user_override: bool) -> dict:
    policy = {}
    numeric = {
        "prints_per_day": int,
        "max_grams_per_print": float,
        "max_queued_jobs": int,
    }
    for key, parse in numeric.items():
        raw = values.get(key, "").strip()
        unlimited = values.get(f"unlimited_{key}") == "1"
        if user_override and unlimited:
            if raw:
                raise ValueError(f"Clear {key.replace('_', ' ')} before selecting unlimited.")
            policy[key] = "unlimited"
        elif raw:
            try:
                value = parse(raw)
            except ValueError as e:
                raise ValueError(f"Enter a valid {key.replace('_', ' ')} limit.") from e
            if value < 0 or (isinstance(value, float) and not math.isfinite(value)):
                raise ValueError(f"{key.replace('_', ' ').capitalize()} must be 0 or greater.")
            policy[key] = value

    hours = values.get("print_hours", "").strip()
    if user_override and values.get("unlimited_print_hours") == "1":
        if hours:
            raise ValueError("Clear print hours before selecting unlimited.")
        policy["print_hours"] = "unlimited"
    elif hours:
        try:
            value = float(hours)
        except ValueError as e:
            raise ValueError("Enter a valid print hours limit.") from e
        period = values.get("hours_period", "")
        if not math.isfinite(value) or value < 0:
            raise ValueError("Print hours must be 0 or greater.")
        if period not in limits.PERIODS:
            raise ValueError("Choose day, week, or month for the print hours period.")
        policy["print_hours"] = {"hours": value, "period": period}

    mode = values.get("filament_mode", "").strip()
    if user_override and mode == "none":
        policy["filament"] = {"mode": "none", "types": []}
    elif mode:
        if mode not in ("allow", "deny"):
            raise ValueError("Choose allowlist or denylist for filament types.")
        types = sorted({item.strip().upper() for item in values.get("filament_types", "").split(",")
                        if item.strip()})
        if not types:
            raise ValueError("Enter at least one filament type for the allowlist or denylist.")
        policy["filament"] = {"mode": mode, "types": types}
    return policy


@app.post("/admin/printers")
def add_printer(request: Request, name: str = Form(...), ip: str = Form(...), serial: str = Form(...),
                access_code: str = Form(...), model: str = Form(""), use_ams: str = Form(""),
                camera: str = Form(""), grant_all: str = Form("")):
    require_admin(request)
    try:
        f = _printer_fields(name, ip, serial, access_code, model, use_ams, camera)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    pid = db.add_printer(**f)
    if grant_all:
        db.grant_printer_to_all(pid)
    manager.connect(pid)
    audit(request, "Added a printer", f"{f['name']} ({f['ip']})")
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
                 use_ams: str = Form(""), enabled: str = Form(""), camera: str = Form("")):
    require_admin(request)
    p = db.get_printer(pid)
    if not p:
        raise HTTPException(404)
    try:
        f = _printer_fields(name, ip, serial, access_code or p["access_code"], model, use_ams, camera)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    db.update_printer(pid, enabled=int(bool(enabled)), **f)
    manager.connect(pid)
    audit(request, "Edited a printer", f["name"])
    flash(request, f"Saved {f['name']}.")
    return back()


@app.post("/admin/printers/{pid}/delete")
def delete_printer(request: Request, pid: int):
    require_admin(request)
    p = db.get_printer(pid)
    manager.disconnect(pid)
    db.delete_printer(pid)
    audit(request, "Deleted a printer", p["name"] if p else f"#{pid}")
    default_printers = json.loads(db.get_setting("registration_default_printer_ids", "[]"))
    message = "Printer removed."
    if pid in default_printers:
        default_printers.remove(pid)
        db.set_setting("registration_default_printer_ids", json.dumps(default_printers))
        if not default_printers and db.get_setting("registration_default_can_print", "0") == "1":
            db.set_setting("registration_default_can_print", "0")
            message = "Printer removed. Default printing for new accounts was turned off because no default printers remain."
    flash(request, message)
    return back()


@app.post("/api/jobs/{jid}/delete")
def api_delete_job(request: Request, jid: int, body: dict = Body(default={})):
    """Remove a finished/failed/cancelled job (and its file) from the history."""
    job = _own_job(request, jid, str(body.get("token") or ""), ("done", "failed", "cancelled"))
    db.remove_job(job)
    return {"ok": True}


@app.post("/api/printers/{pid}/dismiss")
def api_dismiss(request: Request, pid: int, body: dict = Body(default={})):
    if not is_admin(request):
        raise HTTPException(403, "Only an admin can dismiss errors")
    if err := manager.dismiss_error(pid, str(body.get("code") or "all")):
        raise HTTPException(409, err)
    return {"ok": True}


@app.post("/admin/printers/{pid}/dismiss")
def admin_dismiss(request: Request, pid: int, code: str = Form("all")):
    require_admin(request)
    if err := manager.dismiss_error(pid, code):
        flash(request, err, "error")
    return back()


@app.post("/admin/printers/{pid}/spools")
async def admin_spools(request: Request, pid: int):
    """Record how much filament is left in each slot. Blank clears the record."""
    require_admin(request)
    if not db.get_printer(pid):
        raise HTTPException(404)
    form = await request.form()
    changed = 0
    for key, value in form.items():
        if not key.startswith("grams_"):
            continue
        slot = key[len("grams_"):]
        value = str(value).strip()
        try:
            grams = float(value) if value else None
        except ValueError:
            flash(request, f"{slot}: enter grams as a number", "error")
            return back()
        db.set_spool(pid, slot, grams, str(form.get(f"type_{slot}", "")), str(form.get(f"color_{slot}", "")))
        changed += 1
    flash(request, "Filament amounts saved." if changed else "Nothing to save.")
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
        p = db.get_printer(pid)
        audit(request, f"Sent {action} to a printer", p["name"] if p else f"#{pid}")
        flash(request, f"Sent {action}.")
    return back()


@app.post("/admin/users")
def admin_create_user(request: Request, display_name: str = Form(...), username: str = Form(...),
                      password: str = Form(...), is_admin_flag: str = Form("")):
    require_admin(request)
    display_name, username = display_name.strip(), username.strip().lower()
    if not (display_name and username and password):
        flash(request, "Display name, username and password are all required.", "error")
        return back()
    if len(password) < 8:
        flash(request, "Password must be at least 8 characters.", "error")
        return back()
    if db.get_credential("password", username):
        flash(request, f"Username '{username}' is already taken.", "error")
        return back()
    uid = db.create_user(display_name, is_admin=bool(is_admin_flag))
    db.add_credential(uid, "password", username, auth.hash_password(password))
    audit(request, "Created an account", f"{display_name} ({username})"
          + (", admin" if is_admin_flag else ""))
    flash(request, f"Created account for {display_name}.")
    return back()


@app.post("/admin/groups")
def admin_create_group(
    request: Request,
    name: str = Form(""),
    prints_per_day: str = Form(""),
    print_hours: str = Form(""),
    hours_period: str = Form("week"),
    max_grams_per_print: str = Form(""),
    max_queued_jobs: str = Form(""),
    filament_mode: str = Form(""),
    filament_types: str = Form(""),
):
    require_admin(request)
    name = name.strip()
    if not name:
        flash(request, "Group name is required.", "error")
        return back()
    if db.get_group_by_name(name):
        flash(request, f"A group named '{name}' already exists.", "error")
        return back()
    try:
        policy = _parse_limit_form({
            "prints_per_day": prints_per_day,
            "print_hours": print_hours,
            "hours_period": hours_period,
            "max_grams_per_print": max_grams_per_print,
            "max_queued_jobs": max_queued_jobs,
            "filament_mode": filament_mode,
            "filament_types": filament_types,
        }, user_override=False)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    db.create_group(name, json.dumps(policy))
    flash(request, f"Created group '{name}'.")
    return back()


@app.post("/admin/groups/{gid}")
def admin_update_group(
    request: Request,
    gid: int,
    name: str = Form(""),
    prints_per_day: str = Form(""),
    print_hours: str = Form(""),
    hours_period: str = Form("week"),
    max_grams_per_print: str = Form(""),
    max_queued_jobs: str = Form(""),
    filament_mode: str = Form(""),
    filament_types: str = Form(""),
):
    require_admin(request)
    group = db.get_group(gid)
    if not group:
        raise HTTPException(404)
    name = name.strip()
    if not name:
        flash(request, "Group name is required.", "error")
        return back()
    existing = db.get_group_by_name(name)
    if existing and existing["id"] != gid:
        flash(request, f"A group named '{name}' already exists.", "error")
        return back()
    try:
        policy = _parse_limit_form({
            "prints_per_day": prints_per_day,
            "print_hours": print_hours,
            "hours_period": hours_period,
            "max_grams_per_print": max_grams_per_print,
            "max_queued_jobs": max_queued_jobs,
            "filament_mode": filament_mode,
            "filament_types": filament_types,
        }, user_override=False)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    db.update_group(gid, name=name, limits=json.dumps(policy))
    flash(request, f"Saved group '{name}'.")
    return back()


@app.post("/admin/groups/{gid}/delete")
def admin_delete_group(request: Request, gid: int):
    require_admin(request)
    group = db.get_group(gid)
    if not group:
        raise HTTPException(404)
    db.delete_group(gid)
    flash(request, f"Deleted group '{group['name']}'.")
    return back()


@app.post("/admin/users/{uid}/groups")
def admin_set_user_groups(request: Request, uid: int, group_ids: list[int] = Form(default=[])):
    require_admin(request)
    user = db.get_user(uid)
    if not user:
        raise HTTPException(404)
    existing = {g["id"] for g in db.list_groups()}
    if any(gid not in existing for gid in group_ids):
        flash(request, "Choose only existing groups.", "error")
        return back()
    db.set_user_groups(uid, group_ids)
    flash(request, f"Saved groups for {user['display_name']}.")
    return back()


@app.post("/admin/users/{uid}/limits")
def admin_set_user_limits(
    request: Request,
    uid: int,
    prints_per_day: str = Form(""),
    unlimited_prints_per_day: str = Form(""),
    print_hours: str = Form(""),
    unlimited_print_hours: str = Form(""),
    hours_period: str = Form("week"),
    max_grams_per_print: str = Form(""),
    unlimited_max_grams_per_print: str = Form(""),
    max_queued_jobs: str = Form(""),
    unlimited_max_queued_jobs: str = Form(""),
    filament_mode: str = Form(""),
    filament_types: str = Form(""),
):
    require_admin(request)
    user = db.get_user(uid)
    if not user:
        raise HTTPException(404)
    try:
        policy = _parse_limit_form({
            "prints_per_day": prints_per_day,
            "unlimited_prints_per_day": unlimited_prints_per_day,
            "print_hours": print_hours,
            "unlimited_print_hours": unlimited_print_hours,
            "hours_period": hours_period,
            "max_grams_per_print": max_grams_per_print,
            "unlimited_max_grams_per_print": unlimited_max_grams_per_print,
            "max_queued_jobs": max_queued_jobs,
            "unlimited_max_queued_jobs": unlimited_max_queued_jobs,
            "filament_mode": filament_mode,
            "filament_types": filament_types,
        }, user_override=True)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    db.update_user(uid, limits=json.dumps(policy))
    flash(request, f"Saved print limits for {user['display_name']}.")
    return back()


@app.post("/admin/users/{uid}/reset-password")
def admin_reset_password(request: Request, uid: int, password: str = Form(...)):
    require_admin(request)
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404)
    if len(password) < 8:
        flash(request, "Password must be at least 8 characters.", "error")
        return back()
    cred = db.one("SELECT * FROM credentials WHERE user_id=? AND provider='password'", (uid,))
    if not cred:
        raise HTTPException(404)
    db.update_credential(cred["id"], secret=auth.hash_password(password))
    audit(request, "Reset a password", u["display_name"])
    flash(request, f"Password reset for {u['display_name']}.")
    return back()


@app.post("/admin/users/{uid}/toggle-admin")
def admin_toggle_admin(request: Request, uid: int):
    require_admin(request)
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404)
    if u["is_admin"]:
        # No last-admin check: the admin password always works as a backup.
        db.update_user(uid, is_admin=0)
        audit(request, "Removed admin access", u["display_name"])
        flash(request, f"Removed admin access for {u['display_name']}.")
    else:
        db.update_user(uid, is_admin=1)
        audit(request, "Granted admin access", u["display_name"])
        flash(request, f"Granted admin access to {u['display_name']}.")
    return back()


@app.post("/admin/users/{uid}/delete")
def admin_delete_user(request: Request, uid: int):
    require_admin(request)
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404)
    db.delete_user(uid)
    audit(request, "Deleted an account", u["display_name"])
    flash(request, f"Deleted {u['display_name']}.")
    return back()


@app.post("/admin/users/{uid}/toggle-print")
def admin_toggle_print(request: Request, uid: int):
    require_admin(request)
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404)
    db.update_user(uid, can_print=int(not u["can_print"]))
    flash(request, f"Printing {'revoked' if u['can_print'] else 'restored'} for {u['display_name']}.")
    return back()


@app.post("/admin/users/{uid}/printers")
def admin_set_user_printers(request: Request, uid: int, printer_ids: list[int] = Form(default=[])):
    require_admin(request)
    u = db.get_user(uid)
    if not u:
        raise HTTPException(404)
    db.set_user_printer_access(uid, printer_ids)
    n = len(printer_ids)
    flash(request, f"{'No printers' if not n else f'{n} printer' + ('s' if n != 1 else '')} for {u['display_name']}.")
    return back()


@app.post("/admin/settings")
def admin_save_settings(request: Request, require_login_to_print: str = Form(""),
                        users_cancel_own_only: str = Form(""),
                        cancelled_job_limits: str = Form("full"),
                        self_registration_enabled: str = Form(""),
                        registration_default_can_print: str = Form(""),
                        registration_default_printer_ids: list[int] = Form(default=[]),
                        settings_section: str = Form("all")):
    require_admin(request)
    if settings_section not in {"all", "access", "registration"}:
        raise HTTPException(400, "Invalid settings section")
    if settings_section in {"all", "access"} and cancelled_job_limits not in limits.CANCEL_MODES:
        flash(request, "Choose a valid cancelled-job quota policy.", "error")
        return back()
    if settings_section in {"all", "registration"}:
        configured_printers = {p["id"] for p in db.list_printers()}
        if any(pid not in configured_printers for pid in registration_default_printer_ids):
            flash(request, "Choose only configured printers for new accounts.", "error")
            return back()
    if settings_section in {"all", "access"}:
        db.set_setting("require_login_to_print", "1" if require_login_to_print else "0")
        db.set_setting("users_cancel_own_only", "1" if users_cancel_own_only else "0")
        db.set_setting("cancelled_job_limits", cancelled_job_limits)
    if settings_section in {"all", "registration"}:
        db.set_setting("self_registration_enabled", "1" if self_registration_enabled else "0")
        db.set_setting("registration_default_can_print", "1" if registration_default_can_print else "0")
        db.set_setting("registration_default_printer_ids",
                       json.dumps(sorted(set(registration_default_printer_ids))))
    audit(request, "Saved settings")
    flash(request, "Settings saved.")
    return back()


def _atomic_write(path: Path, content: bytes):
    fd, temp_name = tempfile.mkstemp(prefix=".orca-", dir=path.parent)
    temp_path = Path(temp_name)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temp_path, path)
    finally:
        temp_path.unlink(missing_ok=True)


@app.post("/admin/orca/setup")
def admin_setup_official_orca(
    request: Request,
    printer_ids: list[str] = Form(default=[]),
    printer_variants: list[str] = Form(default=[]),
):
    require_admin(request)
    if not printer_ids:
        flash(request, "Select at least one printer to add Orca profiles for.", "error")
        return back()
    if len(set(printer_ids)) != len(printer_ids):
        flash(request, "A printer was selected more than once.", "error")
        return back()

    variant_by_printer = {}
    for selection in printer_variants:
        printer_id, separator, preset_name = selection.partition("::")
        if not separator or not printer_id or not preset_name or printer_id in variant_by_printer:
            flash(request, "The selected Orca printer variants are invalid.", "error")
            return back()
        variant_by_printer[printer_id] = preset_name

    try:
        official_printers = load_official_printers()
        selected_profiles_by_id = {}
        for printer_id in printer_ids:
            if not printer_id.isdigit():
                raise ValueError("The selected printer is invalid.")
            printer = db.get_printer(int(printer_id))
            if not printer or not printer["enabled"]:
                raise ValueError("Choose an enabled printer configured in Quilt.")
            model_name = MODELS.get(printer["model"])
            if not model_name:
                raise ValueError(f"No official Orca profiles are available for {printer['name']}.")
            requested_variant = variant_by_printer.get(printer_id)
            preset = next(
                (
                    candidate for candidate in official_printers
                    if candidate.model == f"Bambu Lab {model_name}"
                    and candidate.name == requested_variant
                ),
                None,
            )
            if not preset:
                raise ValueError(f"No matching official Orca preset is available for {printer['name']}.")
            generated_profile = official_profile_files(preset, printer["model"])
            selected_profiles_by_id[generated_profile[0]["id"]] = generated_profile
        selected_profiles = list(selected_profiles_by_id.values())

        profiles_dir = OrcaSlicer().profiles_dir
        profiles_dir.mkdir(parents=True, exist_ok=True)
        manifest_path = profiles_dir / "profiles.json"
        if manifest_path.is_file():
            manifest_data = json.loads(manifest_path.read_text(encoding="utf-8"))
        else:
            manifest_data = {"profiles": []}
        if not isinstance(manifest_data, dict) or not isinstance(manifest_data.get("profiles"), list):
            raise ProfileError("Profile manifest must contain a 'profiles' list")

        retained_profiles = [
            profile for profile in manifest_data["profiles"]
            if not (
                isinstance(profile, dict)
                and profile.get("quilt_source") == "official-orca"
            )
        ]
        generated_profiles = [profile for profile, _ in selected_profiles]
        retained_ids = {
            profile.get("id") for profile in retained_profiles
            if isinstance(profile, dict)
        }
        if any(profile["id"] in retained_ids for profile in generated_profiles):
            raise ProfileError("An existing profile uses an ID reserved by the official Orca setup.")
        new_manifest = {**manifest_data, "profiles": [*retained_profiles, *generated_profiles]}
        manifest_bytes = (json.dumps(new_manifest, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        if len(manifest_bytes) > 256 * 1024:
            raise ProfileError("The generated profiles.json would exceed 256 KB.")

        generated_files = {}
        for _, files in selected_profiles:
            for relative_path, content in files.items():
                path = (profiles_dir / relative_path).resolve()
                if not path.is_relative_to(profiles_dir):
                    raise ProfileError("Generated Orca profile path escapes the profile directory.")
                generated_files[path] = content
        original_manifest = manifest_path.read_bytes() if manifest_path.is_file() else None
        try:
            for path, content in generated_files.items():
                path.parent.mkdir(parents=True, exist_ok=True)
                _atomic_write(path, content)
            _atomic_write(manifest_path, manifest_bytes)
            load_profiles(profiles_dir)
        except (OSError, ProfileError, UnicodeDecodeError, json.JSONDecodeError):
            if original_manifest is None:
                manifest_path.unlink(missing_ok=True)
            else:
                _atomic_write(manifest_path, original_manifest)
            raise
    except (OSError, ValueError, ProfileError, UnicodeDecodeError, json.JSONDecodeError) as e:
        flash(request, f"Official Orca profiles were not added: {e}", "error")
        return back()

    audit(request, "Added official Orca printer profiles",
          f"{len(selected_profiles)} printer profile(s)")
    flash(request, f"Added official Orca profiles for {len(selected_profiles)} printer(s).")
    return back()


@app.post("/admin/orca")
def admin_save_orca(
    request: Request,
    slicer_executable: str = Form(""),
    profile_directory: str = Form(""),
    profiles_manifest: str = Form("{}"),
    profile_files: list[UploadFile] = File(default=[]),
):
    require_admin(request)
    executable_override = slicer_executable.strip()
    directory_override = profile_directory.strip()
    if directory_override:
        candidate = Path(directory_override).expanduser()
        if not candidate.is_absolute():
            flash(request, "The Orca profile directory must be an absolute server path.", "error")
            return back()
        profiles_dir = candidate.resolve()
    else:
        profiles_dir = ORCA_PROFILES_DIR

    try:
        manifest_data = json.loads(profiles_manifest)
    except json.JSONDecodeError as e:
        flash(request, f"Invalid profiles.json: {e.msg}.", "error")
        return back()
    if not isinstance(manifest_data, dict) or not isinstance(manifest_data.get("profiles"), list):
        flash(request, "profiles.json must contain a 'profiles' list.", "error")
        return back()
    if len(profiles_manifest.encode("utf-8")) > 256 * 1024:
        flash(request, "profiles.json must be smaller than 256 KB.", "error")
        return back()
    if len(profile_files) > 20:
        flash(request, "Upload no more than 20 profile JSON files at once.", "error")
        return back()

    uploaded: dict[str, bytes] = {}
    uploaded_names: set[str] = set()
    total_size = 0
    for profile_file in profile_files:
        filename = profile_file.filename or ""
        if (not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*\.json", filename, re.IGNORECASE)
                or filename.lower() == "profiles.json"):
            flash(request, "Profile uploads must use simple .json filenames (profiles.json is reserved).", "error")
            return back()
        if filename.casefold() in uploaded_names:
            flash(request, f"Duplicate profile filename: {filename}.", "error")
            return back()
        uploaded_names.add(filename.casefold())
        content = profile_file.file.read(5 * 1024 * 1024 + 1)
        total_size += len(content)
        if len(content) > 5 * 1024 * 1024 or total_size > 20 * 1024 * 1024:
            flash(request, "Profile JSON uploads are limited to 5 MB each and 20 MB total.", "error")
            return back()
        try:
            profile_json = json.loads(content.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            flash(request, f"{filename} must contain valid UTF-8 JSON: {e}.", "error")
            return back()
        if not isinstance(profile_json, dict):
            flash(request, f"{filename} must contain a JSON object.", "error")
            return back()
        uploaded[filename] = content

    try:
        if executable_override:
            executable_override = OrcaSlicer(
                executable_override, profiles_dir
            ).executable_path()
        profiles_dir.mkdir(parents=True, exist_ok=True)
        root = profiles_dir.resolve()
        manifest_path = root / "profiles.json"
        targets = {manifest_path: profiles_manifest.encode("utf-8")}
        targets.update({root / name: content for name, content in uploaded.items()})
        if any(path.resolve().parent != root for path in targets):
            raise ProfileError("Profile files must stay directly inside the configured profile directory.")
        backups = {
            path: path.read_bytes() if path.is_file() else None
            for path in targets
        }
        try:
            for path, content in targets.items():
                _atomic_write(path, content)
            load_profiles(root)
        except (OSError, ProfileError, UnicodeDecodeError, json.JSONDecodeError) as e:
            for path, original in backups.items():
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    _atomic_write(path, original)
            raise e
    except (OSError, ProfileError, SlicerUnavailable) as e:
        flash(request, f"Orca configuration was not saved: {e}", "error")
        return back()

    if executable_override:
        db.set_setting("orca_slicer", executable_override)
    else:
        db.clear_setting("orca_slicer")
    if directory_override:
        db.set_setting("orca_profiles_dir", str(root))
    else:
        db.clear_setting("orca_profiles_dir")
    audit(request, "Saved OrcaSlicer configuration",
          f"{len(manifest_data['profiles'])} profile(s), {len(uploaded)} uploaded file(s)")
    flash(request, "OrcaSlicer configuration saved.")
    return back()


@app.post("/admin/quiet-hours")
def admin_save_quiet_hours(request: Request, quiet_hours_enabled: str = Form(""),
                           quiet_start: str = Form("22:00"), quiet_end: str = Form("07:00")):
    require_admin(request)
    if db._parse_hhmm(quiet_start) is None or db._parse_hhmm(quiet_end) is None:
        flash(request, "Enter quiet-hours times as HH:MM (24-hour).", "error")
        return back()
    enabled = bool(quiet_hours_enabled)
    db.set_setting("quiet_hours_enabled", "1" if enabled else "0")
    db.set_setting("quiet_start", quiet_start)
    db.set_setting("quiet_end", quiet_end)
    audit(request, "Quiet hours " + ("enabled" if enabled else "disabled"),
          f"{quiet_start}–{quiet_end}" if enabled else "")
    flash(request, "Quiet hours saved." if enabled else "Quiet hours turned off.")
    return back()


@app.post("/admin/audit/clear")
def admin_clear_audit(request: Request):
    require_admin(request)
    n = db.clear_audit()
    audit(request, "Cleared the audit log", f"{n} entr{'y' if n == 1 else 'ies'} removed")
    flash(request, f"Cleared {n} audit entr{'y' if n == 1 else 'ies'}.")
    return back()


@app.post("/admin/github")
def admin_save_github(request: Request, github_client_id: str = Form(""),
                      github_client_secret: str = Form(""), github_required_org: str = Form(""),
                      clear: str = Form("")):
    require_admin(request)
    if clear:
        db.set_setting("github_client_id", "")
        db.set_setting("github_client_secret", "")
        db.set_setting("github_required_org", "")
        audit(request, "Turned off GitHub sign-in")
        flash(request, "GitHub sign-in turned off.")
        return back()
    client_id = github_client_id.strip()
    db.set_setting("github_client_id", client_id)
    db.set_setting("github_required_org", github_required_org.strip())
    # The secret field is left blank to keep the stored one; only overwrite when given.
    if github_client_secret.strip():
        db.set_setting("github_client_secret", github_client_secret.strip())
    audit(request, "Saved GitHub sign-in settings")
    if client_id and not (db.get_setting("github_client_secret") or auth.GITHUB_CLIENT_SECRET):
        flash(request, "Saved the Client ID. Add the Client Secret to finish enabling GitHub sign-in.", "warn")
    else:
        flash(request, "GitHub sign-in settings saved.")
    return back()


_SLUG = re.compile(r"[^a-z0-9]+")


def _slugify(name: str, taken: set[str]) -> str:
    base = _SLUG.sub("-", name.strip().lower()).strip("-") or "provider"
    slug, n = base, 2
    while slug in taken:
        slug, n = f"{base}-{n}", n + 1
    return slug


def _oauth_provider_form(name, authorize_url, token_url, userinfo_url, client_id, scopes,
                         id_field, name_field, login_field) -> dict:
    name = name.strip()
    urls = {"authorize_url": authorize_url.strip(), "token_url": token_url.strip(),
            "userinfo_url": userinfo_url.strip()}
    if not name:
        raise ValueError("Give the provider a name.")
    for key, val in urls.items():
        if val and not val.startswith(("http://", "https://")):
            raise ValueError(f"{key.replace('_', ' ').title()} must be a full http(s) URL.")
    return dict(name=name, client_id=client_id.strip(), scopes=scopes.strip(),
                id_field=id_field.strip() or "sub", name_field=name_field.strip() or "name",
                login_field=login_field.strip(), **urls)


@app.post("/admin/oauth")
def admin_create_oauth(request: Request, name: str = Form(""), authorize_url: str = Form(""),
                       token_url: str = Form(""), userinfo_url: str = Form(""),
                       client_id: str = Form(""), client_secret: str = Form(""),
                       scopes: str = Form(""), id_field: str = Form("sub"),
                       name_field: str = Form("name"), login_field: str = Form("email")):
    require_admin(request)
    try:
        fields = _oauth_provider_form(name, authorize_url, token_url, userinfo_url, client_id,
                                      scopes, id_field, name_field, login_field)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    taken = {p["slug"] for p in db.list_oauth_providers()}
    db.add_oauth_provider(slug=_slugify(name, taken), client_secret=client_secret.strip(),
                          enabled=1, **fields)
    audit(request, "Added an OAuth provider", fields["name"])
    flash(request, f"Added OAuth provider '{fields['name']}'.")
    return back()


@app.post("/admin/oauth/{pid}")
def admin_update_oauth(request: Request, pid: int, name: str = Form(""), authorize_url: str = Form(""),
                       token_url: str = Form(""), userinfo_url: str = Form(""),
                       client_id: str = Form(""), client_secret: str = Form(""),
                       scopes: str = Form(""), id_field: str = Form("sub"),
                       name_field: str = Form("name"), login_field: str = Form("email"),
                       enabled: str = Form("")):
    require_admin(request)
    provider = db.get_oauth_provider(pid)
    if not provider:
        raise HTTPException(404)
    try:
        fields = _oauth_provider_form(name, authorize_url, token_url, userinfo_url, client_id,
                                      scopes, id_field, name_field, login_field)
    except ValueError as e:
        flash(request, str(e), "error")
        return back()
    # Secret left blank keeps the stored one.
    if client_secret.strip():
        fields["client_secret"] = client_secret.strip()
    db.update_oauth_provider(pid, enabled=int(bool(enabled)), **fields)
    audit(request, "Edited an OAuth provider", fields["name"])
    flash(request, f"Saved OAuth provider '{fields['name']}'.")
    return back()


@app.post("/admin/oauth/{pid}/delete")
def admin_delete_oauth(request: Request, pid: int):
    require_admin(request)
    provider = db.get_oauth_provider(pid)
    if not provider:
        raise HTTPException(404)
    db.delete_oauth_provider(pid)
    audit(request, "Deleted an OAuth provider", provider["name"])
    flash(request, f"Deleted OAuth provider '{provider['name']}'.")
    return back()


@app.post("/admin/queue/clear")
def clear_queue(request: Request):
    require_admin(request)
    n = db.clear_queue()
    audit(request, "Cleared the queue", f"{n} job{'s' if n != 1 else ''}")
    flash(request, f"Removed {n} job{'s' if n != 1 else ''} from the queue.")
    return back()


@app.post("/admin/history/clear")
def clear_history(request: Request):
    require_admin(request)
    n = db.clear_history()
    audit(request, "Cleared print history", f"{n} job{'s' if n != 1 else ''}")
    flash(request, f"Deleted {n} finished job{'s' if n != 1 else ''}.")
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
            db.update_job(jid, status="cancelled", finished_at=time.time())
            audit(request, "Cancelled a job", job["original_name"])
    elif action == "target":
        db.update_job(jid, target_printer=int(target_printer) if target_printer.isdigit() else None)
    elif action == "delete":
        if job["status"] in ("uploading", "printing"):
            flash(request, "Can't delete a job that is printing.", "error")
            return back()
        db.remove_job(job)
        audit(request, "Deleted a job", job["original_name"])
    else:
        raise HTTPException(404)
    manager.poke()
    return back()


@app.exception_handler(HTTPException)
async def http_error(request: Request, exc: HTTPException):
    if exc.status_code == 303:
        return RedirectResponse(exc.headers["Location"], status_code=303)
    return JSONResponse({"detail": exc.detail}, status_code=exc.status_code)
