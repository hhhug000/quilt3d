"""Printer connections, queue dispatch and schedule estimation."""

import json
import logging
import math
import re
import threading
import time
import zipfile

from . import ams, errors, db, notify
from .camera import Camera, ffmpeg_available, kind_for
from .bambu import BambuPrinter, download_job_file
from .config import THUMB_DIR, UPLOAD_DIR
from .threemf import MODELS

log = logging.getLogger(__name__)

ACTIVE_STATES = {"RUNNING", "PREPARE", "PAUSE", "SLICING", "INIT"}
READY_STATES = {"IDLE", "FINISH", "FAILED"}
MAX_ATTEMPTS = 3
TICK_SECONDS = 2.0
# After sending a print we wait this long for the printer to report it started
# before deciding what happened from the reported state.
START_GRACE_SECONDS = 180

STAGES = {
    1: "Auto bed levelling", 2: "Heatbed preheating", 3: "Vibration compensation",
    4: "Changing filament", 5: "M400 pause", 6: "Paused: filament runout",
    7: "Heating hotend", 8: "Calibrating extrusion", 9: "Scanning bed surface",
    10: "Inspecting first layer", 11: "Identifying build plate", 12: "Calibrating micro lidar",
    13: "Homing toolhead", 14: "Cleaning nozzle tip", 15: "Checking extruder temperature",
    16: "Paused by user", 17: "Paused: front cover fell", 18: "Calibrating micro lidar",
    19: "Calibrating extrusion flow", 20: "Paused: nozzle temperature malfunction",
    21: "Paused: heatbed temperature malfunction", 22: "Unloading filament",
    23: "Paused: skipped step", 24: "Loading filament", 25: "Calibrating motor noise",
    26: "Paused: AMS lost", 27: "Paused: low heat-break fan speed",
    28: "Paused: chamber temperature control error", 29: "Cooling chamber",
    30: "Paused by user G-code", 31: "Motor noise showoff",
    32: "Paused: nozzle filament covered", 33: "Paused: cutter error",
    34: "Paused: first layer error", 35: "Paused: nozzle clog",
}
STATE_LABELS = {
    "IDLE": "Idle", "PREPARE": "Preparing", "RUNNING": "Printing", "PAUSE": "Paused",
    "FINISH": "Finished", "FAILED": "Failed", "SLICING": "Slicing", "INIT": "Starting",
}
SPEEDS = {1: "Silent", 2: "Standard", 3: "Sport", 4: "Ludicrous"}
HMS_SEVERITY = {1: "Fatal", 2: "Serious", 3: "Warning", 4: "Info"}
# States in which the printer has a job loaded worth showing a preview for.
JOB_STATES = ACTIVE_STATES | {"FINISH", "FAILED"}


def task_name(job: dict) -> str:
    """The subtask name we send with a job, which the printer echoes back."""
    return job["original_name"].removesuffix(".3mf").removesuffix(".gcode")


def hms_entries(entries: list, serial: str) -> list[dict]:
    out = []
    for e in entries or []:
        try:
            attr, code = int(e.get("attr", 0)), int(e.get("code", 0))
        except (TypeError, ValueError, AttributeError):
            continue
        full = f"{attr >> 16:04X}{attr & 0xFFFF:04X}{code >> 16:04X}{code & 0xFFFF:04X}"
        out.append({
            "code": "_".join(full[i:i + 4] for i in range(0, 16, 4)),
            "severity": HMS_SEVERITY.get(code >> 16, "Notice"),
            "text": errors.describe_hms(full),
            "url": f"https://e.bambulab.com/index.php?e={full}&d={serial}&s=device_hms&lang=en",
        })
    return out

def slot_usage(job: dict, plan: dict) -> list[dict]:
    """Grams the job takes from each slot, from the plan the print was started with."""
    grams = {int(f.get("id") or i + 1): float(f.get("used_g") or 0)
             for i, f in enumerate(json.loads(job["filaments"] or "[]"))}
    return [{"slot": s["slot"], "type": s.get("type", ""), "grams": grams.get(int(s["filament"]), 0.0)}
            for s in plan.get("slots", []) if grams.get(int(s["filament"]))]


def use_filament(job: dict, fraction: float):
    """Take what a print used off the recorded spools (all of it, or the share printed)."""
    fraction = min(1.0, max(0.0, fraction))
    if not job.get("printer_id") or not fraction:
        return
    try:
        usage = json.loads(job.get("slot_usage") or "[]")
    except ValueError:
        return
    for u in usage:
        db.use_spool(job["printer_id"], u["slot"], u["grams"] * fraction)


def spool_matches(spool: dict, tray_type: str, tray_color: str) -> bool:
    """Is the recorded spool still the one in the slot? (Same material, similar colour.)"""
    if spool["type"] and ams.base_type(spool["type"]) != ams.base_type(tray_type):
        return False
    return not (spool["color"] and tray_color) or ams.colour_distance(spool["color"], tray_color) < 60


# Sliced files are only safe on the model they were sliced for. X1 and X1C share profiles.
_MODEL_GROUPS = [{"BL-P001", "BL-P002"}]


def compatible(job_model: str, printer_model: str) -> bool:
    if not job_model or not printer_model or job_model == printer_model:
        return True
    return any(job_model in g and printer_model in g for g in _MODEL_GROUPS)


class _Cancelled(Exception):
    pass


class Manager:
    def __init__(self):
        self.clients: dict[int, BambuPrinter] = {}
        self.cameras: dict[int, Camera] = {}
        self.runtime: dict[int, dict] = {}
        self.cancelled: set[int] = set()  # jobs cancelled while their file was being sent
        self.attempts: dict[int, int] = {}
        self._lock = threading.RLock()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- lifecycle --------------------------------------------------------

    def start(self):
        # Anything mid-upload when we last stopped never reached the printer.
        for job in db.list_jobs(("uploading",)):
            db.update_job(job["id"], status="queued", printer_id=None,
                          error="Upload interrupted by restart")
        for p in db.list_printers():
            self.connect(p["id"])
        self._thread = threading.Thread(target=self._loop, name="dispatcher", daemon=True)
        self._thread.start()

    def shutdown(self):
        self._stop.set()
        self._wake.set()
        with self._lock:
            for c in self.clients.values():
                c.stop()
            self.clients.clear()

    def connect(self, pid: int):
        """(Re)connect a printer from its DB row. Call after adding or editing one."""
        self.disconnect(pid)
        p = db.get_printer(pid)
        if not p or not p["enabled"]:
            return
        client = BambuPrinter(p["ip"], p["serial"], p["access_code"],
                              on_update=lambda _c: self._wake.set())
        with self._lock:
            self.clients[pid] = client
            self.runtime.setdefault(pid, {})
        client.start()

    def disconnect(self, pid: int):
        with self._lock:
            client = self.clients.pop(pid, None)
            cam = self.cameras.pop(pid, None)
        if client:
            client.stop()
        if cam:
            cam.close()

    def camera(self, pid: int) -> Camera | None:
        """The printer's camera relay, if it has one we can show."""
        p = db.get_printer(pid)
        if not p or not p["enabled"] or not p["camera"]:
            return None
        kind = kind_for(p["model"])
        if not kind:
            return None
        with self._lock:
            cam = self.cameras.get(pid)
            if not cam:
                cam = self.cameras[pid] = Camera(p["ip"], p["access_code"], kind)
            return cam

    def client(self, pid: int) -> BambuPrinter | None:
        with self._lock:
            return self.clients.get(pid)

    def poke(self):
        self._wake.set()

    # ---- dispatcher loop --------------------------------------------------

    def _loop(self):
        last_pushall = last_purge = time.time()
        errors.maybe_refresh()
        while not self._stop.is_set():
            self._wake.wait(TICK_SECONDS)
            self._wake.clear()
            try:
                for p in db.list_printers():
                    self._tick(p)
                if time.time() - last_pushall > 300:
                    last_pushall = time.time()
                    for c in list(self.clients.values()):
                        if c.online:
                            try:
                                c.request_full_status()
                            except ConnectionError:
                                pass
                if time.time() - last_purge > 600:
                    last_purge = time.time()
                    errors.maybe_refresh()
                    if n := db.purge_drafts(time.time() - 3600):
                        log.info("removed %d unconfirmed upload(s)", n)
            except Exception:
                log.exception("dispatcher tick failed")

    def _tick(self, p: dict):
        pid = p["id"]
        client = self.client(pid)
        rt = self.runtime.setdefault(pid, {})
        online = bool(client and client.online and client.last_update)
        was_online = rt.get("notification_online")
        if was_online is True and not online:
            notify.emit("offline", printer=p)
            rt["notification_attention"] = False
        rt["notification_online"] = online
        if not online:
            return
        assert client is not None
        state = client.state.get("gcode_state", "")

        if state in ACTIVE_STATES and p["bed_clear"]:
            db.update_printer(pid, bed_clear=0)  # something is (about to be) on the bed
        self._maybe_fetch_preview(p, client, rt, state)

        current = db.one("SELECT * FROM jobs WHERE printer_id=? AND status IN ('uploading','printing')",
                         (pid,))
        attention = self._needs_attention(p, client, rt, state)
        if attention and not rt.get("notification_attention"):
            notify.emit("attention", printer=p)
        rt["notification_attention"] = attention
        if current and current["status"] == "printing":
            self._track(client, rt, current, state)
            return
        if current or rt.get("dispatching"):
            return

        if (p["enabled"] and p["bed_clear"] and state in READY_STATES
                and time.time() >= rt.get("cooldown_until", 0)
                and not db.in_quiet_hours()):
            found = self._next_job_for(p, client.snapshot())
            if found and self._claim(found[0]["id"], pid):
                job, plan = found
                rt["dispatching"] = True
                threading.Thread(target=self._dispatch, args=(p, job, plan, client),
                                 name=f"dispatch-{job['id']}", daemon=True).start()

    @staticmethod
    def _needs_attention(p: dict, client: BambuPrinter, rt: dict, state: str) -> bool:
        s = client.snapshot()
        active = state in ACTIVE_STATES
        err = s.get("print_error") or 0
        hms = hms_entries(s.get("hms"), p["serial"])
        hidden = rt.setdefault("hidden", set())
        hidden &= {h["code"] for h in hms} | {f"err:{err}"}
        hms = [h for h in hms if h["code"] not in hidden]
        if f"err:{err}" in hidden:
            err = 0
        serious = [h for h in hms if h["severity"] in ("Fatal", "Serious")]
        return bool((state == "PAUSE" and (err or hms)) or (active and err) or serious)

    def _track(self, client: BambuPrinter, rt: dict, job: dict, state: str):
        if state in ACTIVE_STATES:
            rt["seen_active"] = True
            return
        if not rt.get("seen_active") and time.time() - (job["started_at"] or 0) < START_GRACE_SECONDS:
            return  # printer hasn't picked the job up yet
        now = time.time()
        if state == "FINISH":
            db.update_job(job["id"], status="done", finished_at=now)
            use_filament(job, 1.0)
            notify.emit("done", job=job, printer=db.get_printer(job["printer_id"]))
        elif state == "FAILED":
            use_filament(job, (client.state.get("mc_percent") or 0) / 100)
            err = client.state.get("print_error") or 0
            db.update_job(job["id"], status="failed", finished_at=now,
                          error=f"Printer reported failure (error {err >> 16:04X}_{err & 0xFFFF:04X})"
                          if err else "Printer reported failure")
            notify.emit("failed", job=job, printer=db.get_printer(job["printer_id"]))
        else:
            db.update_job(job["id"], status="failed", finished_at=now,
                          error=f"Print did not run (printer went to {state or 'unknown'})")
            notify.emit("failed", job=job, printer=db.get_printer(job["printer_id"]))
        if state in ("FINISH", "FAILED"):
            db.update_printer(job["printer_id"], bed_clear=0)
        rt["seen_active"] = False
        log.info("job %s finished on printer with state %s", job["id"], state)

    # ---- previews ---------------------------------------------------------

    @staticmethod
    def _queue_thumb(pid: int, name: str) -> str | None:
        """Thumbnail of the queue job this printer is (or was last) printing, if names match."""
        job = db.one("SELECT * FROM jobs WHERE printer_id=? AND started_at IS NOT NULL"
                     " ORDER BY started_at DESC LIMIT 1", (pid,))
        if job and job["has_thumb"] and task_name(job) == name:
            return f"/thumbs/{job['id']}.png"
        return None

    def _maybe_fetch_preview(self, p: dict, client: BambuPrinter, rt: dict, state: str):
        name = client.state.get("subtask_name") or ""
        if state not in JOB_STATES or not name or rt.get("preview_key") == name:
            return
        rt["preview_key"], rt["preview_url"] = name, None  # one attempt per print
        if self._queue_thumb(p["id"], name):
            return
        gcode_file = client.state.get("gcode_file") or ""
        threading.Thread(target=self._fetch_preview, args=(p, rt, name, gcode_file),
                         name=f"preview-{p['id']}", daemon=True).start()

    def _fetch_preview(self, p: dict, rt: dict, name: str, gcode_file: str):
        """Prints started outside quilt3d (e.g. from Bambu Studio): pull the job file
        off the printer and take its plate thumbnail."""
        tmp = THUMB_DIR / f".printer-{p['id']}.3mf"
        try:
            remote = download_job_file(p["ip"], p["access_code"], name, gcode_file, tmp)
            if not remote:
                log.info("%s: no file on the printer matching '%s', no preview", p["name"], name)
                return
            m = re.search(r"plate_(\d+)", gcode_file)
            with zipfile.ZipFile(tmp) as z:
                names = z.namelist()
                want = f"Metadata/plate_{m.group(1)}.png" if m else ""
                pngs = sorted(n for n in names if re.fullmatch(r"Metadata/plate_\d+\.png", n))
                pick = want if want in names else (pngs[0] if pngs else None)
                if not pick:
                    return
                (THUMB_DIR / f"printer-{p['id']}.png").write_bytes(z.read(pick))
            if rt.get("preview_key") == name:
                rt["preview_url"] = f"/thumbs/printer/{p['id']}.png?v={int(time.time())}"
            log.info("%s: got preview for '%s' from %s", p["name"], name, remote)
        except Exception as e:
            log.warning("%s: couldn't fetch preview for '%s': %s", p["name"], name, e)
        finally:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def plan_for(p: dict, job: dict, state: dict) -> dict:
        """How this job's filaments map onto this printer right now. Raises ams.PlanError."""
        chosen = json.loads(job["ams_mapping"]) if job.get("ams_mapping") else None
        if chosen and job["target_printer"] != p["id"]:
            chosen = None  # slot choices were made for a different printer
        return ams.plan(json.loads(job["filaments"] or "[]"), ams.trays(state),
                        bool(p["use_ams"]), chosen)

    def _next_job_for(self, p: dict, state: dict) -> tuple[dict, dict] | None:
        for job in db.list_jobs(("queued",)):
            if job["target_printer"] not in (None, p["id"]):
                continue
            if not compatible(job["printer_model"], p["model"]):
                continue
            if job.get("user_id"):
                allowed = db.get_user_allowed_printers(job["user_id"])
                if allowed is not None and p["id"] not in allowed:
                    continue  # "any printer" still means one this person may use
            try:
                return job, self.plan_for(p, job, state)
            except ams.PlanError as e:
                note = f"{p['name']}: {e}"
                if job["error"] != note:
                    db.update_job(job["id"], error=note)
        return None

    def _claim(self, jid: int, pid: int) -> bool:
        with db.tx() as c:
            cur = c.execute("UPDATE jobs SET status='uploading', printer_id=?, error=''"
                            " WHERE id=? AND status='queued'", (pid, jid))
            return cur.rowcount == 1

    def _dispatch(self, p: dict, job: dict, plan: dict, client: BambuPrinter):
        pid, jid = p["id"], job["id"]
        rt = self.runtime[pid]
        # A fresh name each attempt: after a failed start the printer can keep the old
        # file locked, and overwriting it fails with "553 Could not create file".
        remote = f"quilt3d_{jid}_{int(time.time())}.gcode.3mf"
        try:
            rt["upload_progress"] = 0.0
            log.info("uploading job %s to %s", jid, p["name"])
            def progress(f):
                if jid in self.cancelled:
                    raise _Cancelled()
                rt["upload_progress"] = f
            remote = client.upload(UPLOAD_DIR / job["stored_name"], remote, progress=progress)
            if jid in self.cancelled:
                raise _Cancelled()
            client.start_print(remote, job["plate"], task_name(job), plan["use_ams"], plan["mapping"],
                               model=p.get("model") or "")
            db.update_job(jid, status="printing", started_at=time.time(), slot_usage=json.dumps(slot_usage(job, plan)))
            rt["seen_active"] = False
            self.attempts.pop(jid, None)
            notify.emit("started", job=job, printer=p)
            log.info("started job %s on %s", jid, p["name"])
        except _Cancelled:
            log.info("job %s was cancelled while being sent to %s", jid, p["name"])
            db.update_job(jid, status="cancelled", finished_at=time.time(), error="Cancelled before it started")
        except Exception as e:
            if jid in self.cancelled:  # upload aborted because of the cancel
                db.update_job(jid, status="cancelled", finished_at=time.time(), error="Cancelled before it started")
                return
            log.warning("dispatch of job %s to %s failed: %s", jid, p["name"], e)
            n = self.attempts[jid] = self.attempts.get(jid, 0) + 1
            if n >= MAX_ATTEMPTS:
                db.update_job(jid, status="failed", printer_id=None, finished_at=time.time(),
                              error=f"Could not send to printer: {e}")
                notify.emit("failed", job=job, printer=p)
            else:
                db.update_job(jid, status="queued", printer_id=None,
                              error=f"Send attempt {n} failed: {e}")
            rt["cooldown_until"] = time.time() + 60
        finally:
            self.cancelled.discard(jid)
            rt["dispatching"] = False
            rt.pop("upload_progress", None)
            self._wake.set()

    # ---- user actions -----------------------------------------------------

    def cancel_job(self, job: dict, by: str) -> str | None:
        """Cancel a job that has left the queue: abort the upload, or stop the print."""
        jid = job["id"]
        if job["status"] == "uploading":
            self.cancelled.add(jid)  # the dispatch thread stops before starting the print
            return None
        if job["status"] != "printing":
            return "This job isn't running"
        client = self.clients.get(job["printer_id"])
        if not client or not client.online:
            return "The printer is offline, so the print can't be stopped from here"
        progress = client.snapshot().get("mc_percent")
        try:
            client.stop_print()
        except ConnectionError as e:
            return str(e)
        db.update_job(jid, status="cancelled", finished_at=time.time(), error=f"Stopped by {by}")
        if isinstance(progress, (int, float)) and math.isfinite(progress):
            use_filament(job, progress / 100)
            db.update_quota_usage(jid, cancel_percent=min(100.0, max(0.0, float(progress))))
        db.update_printer(job["printer_id"], bed_clear=0)  # part of a print is probably on the bed
        self.runtime.setdefault(job["printer_id"], {})["seen_active"] = False
        log.info("job %s stopped by %s", jid, by)
        self.poke()
        return None

    def dismiss_error(self, pid: int, code: str) -> str | None:
        """Hide an error/warning from the dashboard. For a print error the printer is also
        told to clear it. code is an HMS code, "print_error", or "all"."""
        client = self.clients.get(pid)
        if not client:
            return "Printer isn't connected"
        s = client.snapshot()
        hidden = self.runtime.setdefault(pid, {}).setdefault("hidden", set())
        err = s.get("print_error") or 0
        if err and code in ("print_error", "all"):
            hidden.add(f"err:{err}")
            if client.online:
                try:
                    client.clean_print_error(err)
                except ConnectionError:
                    pass
        for h in hms_entries(s.get("hms"), "") if code != "print_error" else []:
            if code in (h["code"], "all"):
                hidden.add(h["code"])
        self.poke()
        return None

    def clear_bed(self, pid: int) -> str | None:
        """Mark a printer's bed as cleared. Returns an error message if refused."""
        p = db.get_printer(pid)
        if not p:
            return "Unknown printer"
        client = self.client(pid)
        if client and client.state.get("gcode_state") in ACTIVE_STATES:
            return "Printer is still printing"
        db.update_printer(pid, bed_clear=1)
        self._wake.set()
        return None

    # ---- views ------------------------------------------------------------

    def printer_view(self, p: dict, jobs_by_id: dict[int, dict]) -> dict:
        client = self.client(p["id"])
        rt = self.runtime.setdefault(p["id"], {})
        s = client.snapshot() if client else {}
        state = s.get("gcode_state", "")
        online = bool(client and client.online)
        current = next((j for j in jobs_by_id.values()
                        if j["printer_id"] == p["id"] and j["status"] in ("uploading", "printing")), None)
        active = state in ACTIVE_STATES
        stage = s.get("stg_cur")
        trays = ams.trays(s)
        # Filament left: the recorded amount, minus what the running print has used so far.
        spools = db.get_spools(p["id"])
        printing_now = {}
        if current and current["status"] == "printing" and active:
            try:
                done_frac = min(1.0, max(0.0, float(s.get("mc_percent") or 0) / 100))
                for u in json.loads(current.get("slot_usage") or "[]"):
                    printing_now[u["slot"]] = printing_now.get(u["slot"], 0) + u["grams"] * done_frac
            except (TypeError, ValueError):
                pass
        for t in trays:
            sp = spools.get(t["label"])
            t["grams_left"] = None
            if sp and t["loaded"] and spool_matches(sp, t["type"], t["color"]):
                t["grams_left"] = round(max(0.0, sp["grams"] - printing_now.get(t["label"], 0)))
            elif t["loaded"] and t["remain"] >= 0 and t["spool_g"]:
                t["grams_left"] = round(t["spool_g"] * t["remain"] / 100)
        kind = kind_for(p["model"]) if p["camera"] else None
        has_camera = bool(kind) and (kind == "jpeg" or ffmpeg_available())
        # Why the camera isn't showing, in words people can act on.
        camera_note = ""
        cam = self.cameras.get(p["id"])
        if kind == "rtsp" and not ffmpeg_available():
            camera_note = "ffmpeg isn't installed on the server, so this camera can't be shown"
        elif kind == "rtsp" and (s.get("ipcam") or {}).get("rtsp_url") == "disable":
            has_camera = False
            camera_note = "Turn on LAN Mode Liveview on the printer to see the camera"
        elif cam and cam.error and not cam.live():
            camera_note = cam.error
        name = s.get("subtask_name") or ""
        thumb = None
        if current and current["has_thumb"]:
            thumb = f"/thumbs/{current['id']}.png"
        elif state in JOB_STATES and name:
            thumb = self._queue_thumb(p["id"], name) or (
                rt.get("preview_url") if rt.get("preview_key") == name else None)
        err = s.get("print_error") or 0
        # Errors an admin dismissed stay hidden while the printer keeps reporting them;
        # once the printer stops, they're forgotten so a new occurrence shows again.
        hms = hms_entries(s.get("hms"), p["serial"])
        hidden = rt.setdefault("hidden", set())
        hidden &= {h["code"] for h in hms} | {f"err:{err}"}
        hms = [h for h in hms if h["code"] not in hidden]
        if f"err:{err}" in hidden:
            err = 0
        err_code = f"{err >> 16:04X}_{err & 0xFFFF:04X}" if err else ""
        # Red "needs attention": the printer stopped itself and is waiting for someone, or
        # something serious is wrong. A leftover code after a print ended (e.g. "The task
        # was canceled") doesn't count; it's shown as the reason the print ended instead.
        serious = [h for h in hms if h["severity"] in ("Fatal", "Serious")]
        attention = online and bool((state == "PAUSE" and (err or hms)) or (active and err) or serious)
        reason = ""
        if attention:
            # Explain whatever made it red: the error it stopped on, else the serious warning.
            err_counts = bool(err) and (state == "PAUSE" or active)
            reason = (errors.describe_error(err_code) if err_counts else "") or next(
                (h["text"] for h in serious + hms if h["text"]), "") or (
                f"Error {err_code}" if err_counts else f"Health warning {(serious + hms)[0]['code']}")
        if not p["enabled"]:
            label = "Disabled"
        elif not online:
            label = "Offline"
        elif current and current["status"] == "uploading":
            label = "Sending file"
        elif attention:
            label = "Paused – needs attention" if state == "PAUSE" else "Needs attention"
        else:
            label = STATE_LABELS.get(state, state.title() or "Connecting")
            if active and isinstance(stage, int) and stage in STAGES:
                label = STAGES[stage]
        return {
            "id": p["id"],
            "name": p["name"],
            "model": MODELS.get(p["model"], p["model"]),
            "enabled": bool(p["enabled"]),
            "online": online,
            "state": state,
            "label": label,
            "active": active,
            "bed_clear": bool(p["bed_clear"]),
            "needs_clear": online and not p["bed_clear"] and not active,
            "file": s.get("subtask_name") or s.get("gcode_file") or "",
            "progress": s.get("mc_percent") if active or state == "FINISH" else None,
            "remaining_min": s.get("mc_remaining_time") if active else None,
            "layer": s.get("layer_num"),
            "total_layers": s.get("total_layer_num"),
            "nozzle": [s.get("nozzle_temper"), s.get("nozzle_target_temper")],
            "bed": [s.get("bed_temper"), s.get("bed_target_temper")],
            "chamber": s.get("chamber_temper"),
            "speed": SPEEDS.get(s.get("spd_lvl")),
            "wifi": s.get("wifi_signal"),
            "thumb": thumb,
            "camera": f"/api/printers/{p['id']}/camera.mjpg" if has_camera and online else None,
            "camera_live": bool(has_camera and cam and cam.live()),
            "camera_note": camera_note if online and p["camera"] else "",
            "use_ams": bool(p["use_ams"]),
            "print_error": err_code,
            "print_error_text": errors.describe_error(err_code) if err else "",
            "attention": attention,
            # Plain-English list of what's wrong, shown to everyone (codes/links are admin-only).
            "issues": ([{"severity": "Error", "text": errors.describe_error(err_code) or f"Printer error {err_code}"}]
                       if err else []) + [{"severity": h["severity"], "text": h["text"] or f"Health warning {h['code']} (Bambu has no description for it)"}
                                          for h in hms],
            "attention_text": reason,
            "hms_count": len(hms),
            "hms": hms,
            "trays": trays,
            "upload_progress": rt.get("upload_progress"),
            "job_id": current["id"] if current else None,
            "error": client.last_error if client else "",
        }

    def snapshot(self) -> dict:
        now = time.time()
        printers = db.list_printers()
        live_jobs = db.list_jobs(("queued", "uploading", "printing"))
        finished = db.recent_finished(30)
        by_id = {j["id"]: j for j in live_jobs}
        views = [self.printer_view(p, by_id) for p in printers]
        timeline = self._schedule(now, printers, views, live_jobs, finished)
        planned = {seg["job_id"]: seg for seg in timeline if seg.get("job_id")}
        printer_by_id = {p["id"]: p for p in printers}
        queue = []
        for j in live_jobs:
            view = self.job_view(j, planned.get(j["id"]))
            pid = j["target_printer"] or view["planned_printer"]
            client = self.client(pid) if pid else None
            if j["status"] == "queued" and pid in printer_by_id and client and client.online:
                try:
                    view["ams"] = self.plan_for(printer_by_id[pid], j, client.snapshot())["slots"]
                except ams.PlanError as e:
                    view["ams_error"] = str(e)
            queue.append(view)
        history = [self.job_view(j) for j in finished]
        uids = {j["user_id"] for j in queue + history if j.get("user_id")}
        if uids:
            umap = db.get_users_by_ids(list(uids))
            for j in queue + history:
                if j.get("user_id") and j["user_id"] in umap:
                    j["user_name"] = umap[j["user_id"]]["display_name"]
        return {
            "now": now,
            "printers": views,
            "queue": queue,
            "history": history,
            "timeline": timeline,
        }

    @staticmethod
    def job_view(j: dict, plan: dict | None = None) -> dict:
        return {
            "id": j["id"],
            "name": j["original_name"],
            "plate": j["plate"],
            "uploader": j["uploader"],
            "user_id": j.get("user_id"),
            "user_name": None,  # resolved in snapshot()
            "status": j["status"],
            "printer_id": j["printer_id"],
            "target_printer": j["target_printer"],
            "model": MODELS.get(j["printer_model"], j["printer_model"]),
            "est_seconds": j["est_seconds"],
            "weight_g": j["weight_g"],
            "filaments": json.loads(j["filaments"] or "[]"),
            "thumb": f"/thumbs/{j['id']}.png" if j["has_thumb"] else None,
            "error": j["error"],
            "created_at": j["created_at"],
            "started_at": j["started_at"],
            "finished_at": j["finished_at"],
            "planned_printer": plan["printer_id"] if plan else None,
            "planned_start": plan["start"] if plan else None,
            "ams_choice": json.loads(j["ams_mapping"]) if j["ams_mapping"] else None,
            "ams": None,
            "ams_error": None,
        }

    def _schedule(self, now, printers, views, live_jobs, finished) -> list[dict]:
        """Greedy estimate of when everything will print. Ignores the time people take
        to clear beds, so treat it as 'earliest possible'."""
        segs: list[dict] = []
        free_at: dict[int, float] = {}
        view_by_id = {v["id"]: v for v in views}
        model_by_id = {p["id"]: p["model"] for p in printers}

        for j in finished:
            if j["printer_id"] in view_by_id and j["started_at"] and j["finished_at"] \
                    and now - j["finished_at"] < 12 * 3600:
                segs.append({"printer_id": j["printer_id"], "job_id": j["id"], "name": j["original_name"],
                             "start": j["started_at"], "end": j["finished_at"], "kind": j["status"]})

        for v in views:
            pid = v["id"]
            if not v["enabled"]:
                continue
            start = end = now
            if v["active"]:
                remaining = (v["remaining_min"] or 0) * 60
                end = now + remaining
                job = next((j for j in live_jobs if j["printer_id"] == pid and j["status"] == "printing"), None)
                pct = v["progress"] or 0
                if job and job["started_at"]:
                    start = job["started_at"]
                elif 0 < pct < 100:
                    start = now - remaining * pct / (100 - pct)
                segs.append({"printer_id": pid, "job_id": job["id"] if job else None,
                             "name": v["file"] or "Print", "start": start, "end": end, "kind": "printing"})
            if v["online"]:
                free_at[pid] = end

        for j in live_jobs:
            if j["status"] == "printing":
                continue
            if j["status"] == "uploading":
                pid = j["printer_id"]
                if pid in free_at:
                    end = free_at[pid] + (j["est_seconds"] or 0)
                    segs.append({"printer_id": pid, "job_id": j["id"], "name": j["original_name"],
                                 "start": free_at[pid], "end": end, "kind": "printing"})
                    free_at[pid] = end
                continue
            options = [pid for pid in free_at
                       if j["target_printer"] in (None, pid) and compatible(j["printer_model"], model_by_id[pid])]
            if not options:
                continue
            pid = min(options, key=free_at.__getitem__)
            start = free_at[pid]
            end = start + max(j["est_seconds"] or 0, 60)
            free_at[pid] = end
            segs.append({"printer_id": pid, "job_id": j["id"], "name": j["original_name"],
                         "start": start, "end": end, "kind": "queued"})
        return segs


manager = Manager()
