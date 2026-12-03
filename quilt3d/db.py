"""Tiny SQLite layer. All access is serialised through one lock, which is plenty
for a print farm (a handful of printers, a few writes a minute)."""

import sqlite3
import threading
import time
from contextlib import contextmanager

from .config import DB_PATH, THUMB_DIR, UPLOAD_DIR

_lock = threading.RLock()
_conn = sqlite3.connect(DB_PATH, check_same_thread=False, isolation_level=None)
_conn.row_factory = sqlite3.Row
_conn.execute("PRAGMA journal_mode=WAL")
_conn.execute("PRAGMA foreign_keys=ON")

SCHEMA = """
CREATE TABLE IF NOT EXISTS printers (
    id            INTEGER PRIMARY KEY,
    name          TEXT NOT NULL,
    ip            TEXT NOT NULL,
    serial        TEXT NOT NULL,
    access_code   TEXT NOT NULL,
    model         TEXT NOT NULL DEFAULT '',
    enabled       INTEGER NOT NULL DEFAULT 1,
    use_ams       INTEGER NOT NULL DEFAULT 0,
    bed_clear     INTEGER NOT NULL DEFAULT 0,
    created_at    REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS jobs (
    id              INTEGER PRIMARY KEY,
    original_name   TEXT NOT NULL,
    stored_name     TEXT NOT NULL,
    uploader        TEXT NOT NULL DEFAULT '',
    printer_id      INTEGER REFERENCES printers(id) ON DELETE SET NULL,
    target_printer  INTEGER REFERENCES printers(id) ON DELETE SET NULL,
    status          TEXT NOT NULL DEFAULT 'queued',
    position        REAL NOT NULL,
    plate           INTEGER NOT NULL DEFAULT 1,
    printer_model   TEXT NOT NULL DEFAULT '',
    est_seconds     INTEGER NOT NULL DEFAULT 0,
    weight_g        REAL NOT NULL DEFAULT 0,
    filaments       TEXT NOT NULL DEFAULT '[]',
    has_thumb       INTEGER NOT NULL DEFAULT 0,
    error           TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    started_at      REAL,
    finished_at     REAL
);
CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, position);

CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    email        TEXT,
    is_admin     INTEGER NOT NULL DEFAULT 0,
    can_print    INTEGER NOT NULL DEFAULT 1,
    created_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS credentials (
    id           INTEGER PRIMARY KEY,
    user_id      INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    provider     TEXT NOT NULL,
    provider_uid TEXT NOT NULL,
    secret       TEXT,
    created_at   REAL NOT NULL,
    UNIQUE(provider, provider_uid)
);

CREATE TABLE IF NOT EXISTS user_printer_access (
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
    PRIMARY KEY(user_id, printer_id)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);
"""

# Columns added after the first release; added to existing databases on startup.
MIGRATIONS = {
    "printers": {"camera": "INTEGER NOT NULL DEFAULT 1"},
    "jobs": {"ams_mapping": "TEXT", "edit_token": "TEXT NOT NULL DEFAULT ''",
             "user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL"},
    "users": {"can_print": "INTEGER NOT NULL DEFAULT 1"},
}

with _lock:
    _conn.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in _conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")


@contextmanager
def tx():
    with _lock:
        _conn.execute("BEGIN")
        try:
            yield _conn
        except BaseException:
            _conn.execute("ROLLBACK")
            raise
        _conn.execute("COMMIT")


def query(sql: str, args=()) -> list[dict]:
    with _lock:
        return [dict(r) for r in _conn.execute(sql, args).fetchall()]


def one(sql: str, args=()) -> dict | None:
    rows = query(sql, args)
    return rows[0] if rows else None


def execute(sql: str, args=()) -> int:
    with _lock:
        cur = _conn.execute(sql, args)
        return cur.lastrowid


# ---- printers -------------------------------------------------------------

def list_printers() -> list[dict]:
    return query("SELECT * FROM printers ORDER BY id")


def get_printer(pid: int) -> dict | None:
    return one("SELECT * FROM printers WHERE id=?", (pid,))


def add_printer(name, ip, serial, access_code, model, use_ams, camera=1) -> int:
    return execute(
        "INSERT INTO printers(name, ip, serial, access_code, model, use_ams, camera, created_at)"
        " VALUES (?,?,?,?,?,?,?,?)",
        (name, ip, serial, access_code, model, int(use_ams), int(camera), time.time()),
    )


def update_printer(pid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE printers SET {cols} WHERE id=?", (*fields.values(), pid))


def delete_printer(pid: int):
    execute("DELETE FROM printers WHERE id=?", (pid,))


# ---- jobs -----------------------------------------------------------------

def list_jobs(statuses: tuple[str, ...] | None = None, limit: int = 500) -> list[dict]:
    if statuses:
        marks = ",".join("?" * len(statuses))
        return query(
            f"SELECT * FROM jobs WHERE status IN ({marks}) ORDER BY position LIMIT ?",
            (*statuses, limit),
        )
    return query("SELECT * FROM jobs ORDER BY position LIMIT ?", (limit,))


def recent_finished(limit: int = 20) -> list[dict]:
    return query(
        "SELECT * FROM jobs WHERE status IN ('done','failed','cancelled')"
        " ORDER BY COALESCE(finished_at, created_at) DESC LIMIT ?",
        (limit,),
    )


def get_job(jid: int) -> dict | None:
    return one("SELECT * FROM jobs WHERE id=?", (jid,))


def add_job(**fields) -> int:
    with tx() as c:
        pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM jobs").fetchone()[0]
        fields = {"position": pos, "created_at": time.time(), **fields}
        cols = ", ".join(fields)
        marks = ",".join("?" * len(fields))
        return c.execute(f"INSERT INTO jobs({cols}) VALUES ({marks})", tuple(fields.values())).lastrowid


def update_job(jid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), jid))


def delete_job(jid: int):
    execute("DELETE FROM jobs WHERE id=?", (jid,))


def remove_job(job: dict):
    """Delete a job with its thumbnail, and its file if no other job (plate) uses it."""
    delete_job(job["id"])
    (THUMB_DIR / f"{job['id']}.png").unlink(missing_ok=True)
    if not one("SELECT 1 FROM jobs WHERE stored_name=?", (job["stored_name"],)):
        (UPLOAD_DIR / job["stored_name"]).unlink(missing_ok=True)


def submit_draft(jid: int):
    """A draft (uploaded but not confirmed) joins the end of the queue."""
    with tx() as c:
        pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM jobs").fetchone()[0]
        c.execute("UPDATE jobs SET status='queued', position=?, created_at=? WHERE id=? AND status='draft'",
                  (pos, time.time(), jid))


def clear_queue() -> int:
    """Remove every job still waiting (not ones being sent or printing)."""
    jobs = query("SELECT * FROM jobs WHERE status IN ('queued','draft')")
    for job in jobs:
        remove_job(job)
    return len(jobs)


def clear_history() -> int:
    jobs = query("SELECT * FROM jobs WHERE status IN ('done','failed','cancelled')")
    for job in jobs:
        remove_job(job)
    return len(jobs)


def purge_drafts(older_than: float) -> int:
    old = query("SELECT * FROM jobs WHERE status='draft' AND created_at < ?", (older_than,))
    for job in old:
        remove_job(job)
    return len(old)


def move_job(jid: int, direction: int):
    """Swap a queued job with its neighbour in the queue (direction -1 = up, +1 = down)."""
    with tx() as c:
        job = c.execute("SELECT id, position FROM jobs WHERE id=?", (jid,)).fetchone()
        if not job:
            return
        if direction < 0:
            other = c.execute(
                "SELECT id, position FROM jobs WHERE status='queued' AND position < ?"
                " ORDER BY position DESC LIMIT 1", (job["position"],)).fetchone()
        else:
            other = c.execute(
                "SELECT id, position FROM jobs WHERE status='queued' AND position > ?"
                " ORDER BY position ASC LIMIT 1", (job["position"],)).fetchone()
        if not other:
            return
        c.execute("UPDATE jobs SET position=? WHERE id=?", (other["position"], job["id"]))
        c.execute("UPDATE jobs SET position=? WHERE id=?", (job["position"], other["id"]))


# ---- users ----------------------------------------------------------------

def create_user(display_name: str, email: str | None = None, is_admin: bool = False,
                can_print: bool = True) -> int:
    return execute(
        "INSERT INTO users(display_name, email, is_admin, can_print, created_at) VALUES (?,?,?,?,?)",
        (display_name, email, int(is_admin), int(can_print), time.time()),
    )


def get_user(uid: int) -> dict | None:
    return one("SELECT * FROM users WHERE id=?", (uid,))


def list_users() -> list[dict]:
    return query("SELECT * FROM users ORDER BY created_at")


def update_user(uid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE users SET {cols} WHERE id=?", (*fields.values(), uid))


def delete_user(uid: int):
    execute("DELETE FROM users WHERE id=?", (uid,))


# ---- credentials ----------------------------------------------------------

def add_credential(user_id: int, provider: str, provider_uid: str, secret: str | None = None) -> int:
    return execute(
        "INSERT INTO credentials(user_id, provider, provider_uid, secret, created_at) VALUES (?,?,?,?,?)",
        (user_id, provider, provider_uid, secret, time.time()),
    )


def get_credential(provider: str, provider_uid: str) -> dict | None:
    return one("SELECT * FROM credentials WHERE provider=? AND provider_uid=?", (provider, provider_uid))


def get_user_credentials(user_id: int) -> list[dict]:
    return query("SELECT * FROM credentials WHERE user_id=?", (user_id,))


def update_credential(cred_id: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE credentials SET {cols} WHERE id=?", (*fields.values(), cred_id))


def remove_credential(cred_id: int):
    execute("DELETE FROM credentials WHERE id=?", (cred_id,))


def get_users_by_ids(uids: list[int]) -> dict[int, dict]:
    if not uids:
        return {}
    marks = ",".join("?" * len(uids))
    return {u["id"]: u for u in query(f"SELECT * FROM users WHERE id IN ({marks})", tuple(uids))}


# ---- settings -------------------------------------------------------------

def get_setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str):
    execute("INSERT INTO settings(key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


# ---- user printer access --------------------------------------------------

def get_user_allowed_printers(user_id: int) -> list[int] | None:
    """Returns a list of allowed printer IDs, or None meaning unrestricted."""
    rows = query("SELECT printer_id FROM user_printer_access WHERE user_id=?", (user_id,))
    return [r["printer_id"] for r in rows] if rows else None


def set_user_printer_access(user_id: int, printer_ids: list[int]):
    with tx() as c:
        c.execute("DELETE FROM user_printer_access WHERE user_id=?", (user_id,))
        for pid in printer_ids:
            c.execute("INSERT OR IGNORE INTO user_printer_access(user_id, printer_id) VALUES (?,?)",
                      (user_id, pid))


def list_user_printer_access() -> dict[int, list[int]]:
    result: dict[int, list[int]] = {}
    for r in query("SELECT user_id, printer_id FROM user_printer_access"):
        result.setdefault(r["user_id"], []).append(r["printer_id"])
    return result


def requeue_job(jid: int):
    with tx() as c:
        pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM jobs").fetchone()[0]
        c.execute(
            "UPDATE jobs SET status='queued', printer_id=NULL, error='', started_at=NULL,"
            " finished_at=NULL, position=? WHERE id=?", (pos, jid))
