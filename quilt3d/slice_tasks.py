"""Persistent background execution of OrcaSlicer jobs."""

import json
import logging
import threading
import time
import uuid
from pathlib import Path
from typing import Callable

from . import db
from .config import UPLOAD_DIR
from .slicer import OrcaSlicer

log = logging.getLogger(__name__)

RETENTION_SECONDS = 24 * 3600
_PRUNE_INTERVAL = 600

_stop = threading.Event()
_wake = threading.Event()
_thread: threading.Thread | None = None
_on_complete: Callable[[Path, dict], dict] | None = None


def start(on_complete: Callable[[Path, dict], dict]):
    global _thread, _on_complete
    if _thread and _thread.is_alive():
        return
    for task in db.recover_slice_tasks():
        (UPLOAD_DIR / task["source_stored"]).unlink(missing_ok=True)
        (UPLOAD_DIR / f"{task['id']}.gcode.3mf").unlink(missing_ok=True)
    _stop.clear()
    _wake.clear()
    _on_complete = on_complete
    _thread = threading.Thread(target=_run, name="orca-slicer", daemon=True)
    _thread.start()
    _wake.set()


def shutdown():
    _stop.set()
    _wake.set()
    if _thread:
        _thread.join(timeout=5)


def wake():
    _wake.set()


def _prune():
    try:
        for task in db.prune_slice_tasks(time.time() - RETENTION_SECONDS):
            if task["download_gcode"]:
                (UPLOAD_DIR / f"{task['id']}.gcode.3mf").unlink(missing_ok=True)
    except Exception:
        log.exception("Could not prune old slice tasks")


def _run():
    last_prune = 0.0
    while not _stop.is_set():
        if time.monotonic() - last_prune > _PRUNE_INTERVAL:
            last_prune = time.monotonic()
            _prune()
        task = db.claim_slice_task()
        if not task:
            _wake.wait(1)
            _wake.clear()
            continue
        _process(task)


def _process(task: dict):
    source = UPLOAD_DIR / task["source_stored"]
    output = UPLOAD_DIR / f"{task['id']}.gcode.3mf"
    try:
        slicer = OrcaSlicer()
        result = slicer.slice(
            source=source,
            output=output,
            profile_id=task["profile_id"],
            filament=task["filament"],
            settings=json.loads(task["settings"]),
            quantity=task["quantity"],
        )
        if _on_complete is None:
            raise RuntimeError("Slice completion handler is not configured")
        _on_complete(result.output, task)
    except Exception as e:
        log.exception("OrcaSlicer task %s failed", task["id"])
        latest = db.get_slice_task(task["id"])
        if not latest or latest["status"] != "completed":
            output.unlink(missing_ok=True)
            message = getattr(e, "detail", None) or str(e)
            db.update_slice_task(task["id"], status="failed", error=str(message)[:2000])
    finally:
        source.unlink(missing_ok=True)
