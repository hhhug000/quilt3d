"""Plain-English descriptions for Bambu printer errors and HMS (health) codes.

Bambu publishes these at e.bambulab.com (the list Bambu Studio uses). A copy ships with
quilt3d so it works offline; when the internet is reachable it's refreshed weekly into
the data folder, so new codes from firmware updates get descriptions too.
"""

import json
import logging
import threading
import time
import urllib.request
from pathlib import Path

from .config import DATA_DIR

log = logging.getLogger(__name__)

URL = "https://e.bambulab.com/query.php?lang=en"
BUNDLED = Path(__file__).with_name("bambu_errors.json")
CACHE = DATA_DIR / "bambu_errors.json"
MAX_AGE = 7 * 86400

_lock = threading.Lock()
_table: dict | None = None
_refreshing = False


def _load() -> dict:
    global _table
    with _lock:
        if _table is None:
            for path in (CACHE, BUNDLED):
                try:
                    _table = json.loads(path.read_text())
                    break
                except (OSError, ValueError):
                    continue
            else:
                _table = {"hms": {}, "error": {}}
        return _table


def _refresh():
    global _table, _refreshing
    try:
        req = urllib.request.Request(URL, headers={"User-Agent": "quilt3d"})
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.load(r)["data"]
        table = {
            "hms": {e["ecode"].upper(): e["intro"].strip() for e in data["device_hms"]["en"] if e["intro"].strip()},
            "error": {e["ecode"].upper(): e["intro"].strip() for e in data["device_error"]["en"] if e["intro"].strip()},
        }
        if len(table["error"]) < 50:
            raise ValueError("list looks incomplete")
        CACHE.write_text(json.dumps(table, separators=(",", ":"), ensure_ascii=False))
        with _lock:
            _table = table
        log.info("updated Bambu error descriptions (%d codes)", len(table["hms"]) + len(table["error"]))
    except Exception as e:  # offline (LAN-only setups) is normal: keep what we have
        log.debug("couldn't update Bambu error descriptions: %s", e)
    finally:
        _refreshing = False


def maybe_refresh():
    """Start a background refresh if the cached list is missing or over a week old."""
    global _refreshing
    try:
        fresh = time.time() - CACHE.stat().st_mtime < MAX_AGE
    except OSError:
        fresh = False
    if fresh or _refreshing:
        return
    _refreshing = True
    threading.Thread(target=_refresh, daemon=True, name="bambu-errors").start()


def describe_hms(code: str) -> str:
    """code like '0300_0100_0003_0007'."""
    return _load()["hms"].get(code.replace("_", "").upper(), "")


def describe_error(code: str) -> str:
    """print_error like '0300_8003'."""
    return _load()["error"].get(code.replace("_", "").upper(), "")
