"""Tiny SQLite layer. All access is serialised through one lock, which is plenty
for a print farm (a handful of printers, a few writes a minute)."""

import json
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

CREATE TABLE IF NOT EXISTS slice_tasks (
    id              TEXT PRIMARY KEY,
    token           TEXT NOT NULL,
    user_id         INTEGER,
    source_name     TEXT NOT NULL,
    source_stored   TEXT NOT NULL,
    uploader        TEXT NOT NULL DEFAULT '',
    profile_id      TEXT NOT NULL,
    filament        TEXT NOT NULL,
    settings        TEXT NOT NULL DEFAULT '{}',
    quantity        INTEGER NOT NULL DEFAULT 1,
    skip_limits     INTEGER NOT NULL DEFAULT 0,
    download_gcode  INTEGER NOT NULL DEFAULT 0,
    status          TEXT NOT NULL DEFAULT 'pending',
    error           TEXT NOT NULL DEFAULT '',
    result_job_ids  TEXT NOT NULL DEFAULT '[]',
    result_token    TEXT NOT NULL DEFAULT '',
    created_at      REAL NOT NULL,
    updated_at      REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS slice_tasks_status ON slice_tasks(status, created_at);

CREATE TABLE IF NOT EXISTS quota_usage (
    id            INTEGER PRIMARY KEY,
    job_id        INTEGER NOT NULL,
    user_id       INTEGER NOT NULL,
    submitted_at  REAL NOT NULL,
    status        TEXT NOT NULL,
    est_seconds   REAL NOT NULL DEFAULT 0,
    weight_g      REAL NOT NULL DEFAULT 0,
    filaments     TEXT NOT NULL DEFAULT '[]',
    started_at    REAL,
    finished_at   REAL,
    cancel_percent REAL
);
CREATE INDEX IF NOT EXISTS quota_usage_user_time ON quota_usage(user_id, submitted_at);

CREATE TABLE IF NOT EXISTS users (
    id           INTEGER PRIMARY KEY,
    display_name TEXT NOT NULL,
    email        TEXT,
    is_admin     INTEGER NOT NULL DEFAULT 0,
    can_print    INTEGER NOT NULL DEFAULT 1,
    limits       TEXT NOT NULL DEFAULT '{}',
    created_at   REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS groups (
    id      INTEGER PRIMARY KEY,
    name    TEXT NOT NULL UNIQUE,
    limits  TEXT NOT NULL DEFAULT '{}'
);
CREATE UNIQUE INDEX IF NOT EXISTS groups_name_ci ON groups(name COLLATE NOCASE);

CREATE TABLE IF NOT EXISTS user_groups (
    user_id  INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    group_id INTEGER NOT NULL REFERENCES groups(id) ON DELETE CASCADE,
    PRIMARY KEY(user_id, group_id)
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

-- Filament left on each spool, per printer slot ("A1", "HT1", "Ext"). type/color are the
-- spool's when the amount was set, so a swapped spool isn't shown with the old amount.
CREATE TABLE IF NOT EXISTS spools (
    printer_id INTEGER NOT NULL REFERENCES printers(id) ON DELETE CASCADE,
    slot       TEXT NOT NULL,
    grams      REAL NOT NULL,
    type       TEXT NOT NULL DEFAULT '',
    color      TEXT NOT NULL DEFAULT '',
    updated_at REAL NOT NULL,
    PRIMARY KEY(printer_id, slot)
);

CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

-- Admin-configured OAuth2 / OpenID providers. Each one logs in via credentials with
-- provider = "oauth:<slug>". *_field name the keys to read out of the userinfo response.
CREATE TABLE IF NOT EXISTS oauth_providers (
    id             INTEGER PRIMARY KEY,
    slug           TEXT NOT NULL UNIQUE,
    name           TEXT NOT NULL,
    authorize_url  TEXT NOT NULL,
    token_url      TEXT NOT NULL,
    userinfo_url   TEXT NOT NULL,
    client_id      TEXT NOT NULL DEFAULT '',
    client_secret  TEXT NOT NULL DEFAULT '',
    scopes         TEXT NOT NULL DEFAULT '',
    id_field       TEXT NOT NULL DEFAULT 'sub',
    name_field     TEXT NOT NULL DEFAULT 'name',
    login_field    TEXT NOT NULL DEFAULT 'email',
    enabled        INTEGER NOT NULL DEFAULT 1,
    created_at     REAL NOT NULL
);

-- A record of who did what in the admin panel.
CREATE TABLE IF NOT EXISTS audit_log (
    id      INTEGER PRIMARY KEY,
    ts      REAL NOT NULL,
    actor   TEXT NOT NULL DEFAULT '',
    action  TEXT NOT NULL,
    detail  TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS audit_log_ts ON audit_log(ts DESC);

-- Browser push subscriptions (one per browser/device a user has opted in from).
CREATE TABLE IF NOT EXISTS push_subscriptions (
    id         INTEGER PRIMARY KEY,
    user_id    INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    endpoint   TEXT NOT NULL UNIQUE,
    p256dh     TEXT NOT NULL,
    auth       TEXT NOT NULL,
    created_at REAL NOT NULL
);

-- What a user wants to be told about. scope: 'mine' (their own prints), 'printer'
-- (everything on printer_id), or 'all'. events is a JSON list; channel is 'push' or 'webhook'.
CREATE TABLE IF NOT EXISTS notification_rules (
    id          INTEGER PRIMARY KEY,
    user_id     INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope       TEXT NOT NULL DEFAULT 'mine',
    printer_id  INTEGER REFERENCES printers(id) ON DELETE CASCADE,
    events      TEXT NOT NULL DEFAULT '[]',
    channel     TEXT NOT NULL DEFAULT 'push',
    webhook_url TEXT NOT NULL DEFAULT '',
    enabled     INTEGER NOT NULL DEFAULT 1,
    created_at  REAL NOT NULL
);
"""

# Columns added after the first release; added to existing databases on startup.
MIGRATIONS = {
    "printers": {"camera": "INTEGER NOT NULL DEFAULT 1"},
    "jobs": {"ams_mapping": "TEXT", "edit_token": "TEXT NOT NULL DEFAULT ''",
             "user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
             "slot_usage": "TEXT"},
    "slice_tasks": {
        "skip_limits": "INTEGER NOT NULL DEFAULT 0",
        "download_gcode": "INTEGER NOT NULL DEFAULT 0",
    },
    "users": {"can_print": "INTEGER NOT NULL DEFAULT 1", "limits": "TEXT NOT NULL DEFAULT '{}'"},
}

with _lock:
    _conn.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r[1] for r in _conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                _conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    _conn.execute(
        "INSERT INTO quota_usage(job_id,user_id,submitted_at,status,est_seconds,weight_g,filaments,started_at,finished_at) "
        "SELECT j.id,j.user_id,j.created_at,j.status,j.est_seconds,j.weight_g,j.filaments,j.started_at,j.finished_at "
        "FROM jobs j WHERE j.user_id IS NOT NULL AND j.status!='draft' "
        "AND NOT EXISTS (SELECT 1 FROM quota_usage q WHERE q.job_id=j.id)"
    )


def quota_usage_since(user_id: int, since: float) -> list[dict]:
    return query("SELECT * FROM quota_usage WHERE user_id=? AND submitted_at>=? ORDER BY submitted_at",
                 (user_id, since))


def count_user_open_jobs(user_id: int) -> int:
    row = one("SELECT COUNT(*) AS n FROM jobs WHERE user_id=? "
              "AND status IN ('queued','draft','uploading','printing')", (user_id,))
    return row["n"]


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


def _insert_quota_usage(c, job_id: int, fields: dict, submitted_at: float):
    if fields.get("user_id") is None:
        return
    c.execute(
        "INSERT INTO quota_usage(job_id,user_id,submitted_at,status,est_seconds,weight_g,filaments,started_at,finished_at) "
        "VALUES (?,?,?,?,?,?,?,?,?)",
        (job_id, fields["user_id"], submitted_at, fields.get("status", "queued"),
         fields.get("est_seconds", 0), fields.get("weight_g", 0), fields.get("filaments", "[]"),
         fields.get("started_at"), fields.get("finished_at")),
    )


def _insert_job(c, fields: dict) -> int:
    pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM jobs").fetchone()[0]
    fields = {"position": pos, "created_at": time.time(), **fields}
    cols = ", ".join(fields)
    marks = ",".join("?" * len(fields))
    jid = c.execute(f"INSERT INTO jobs({cols}) VALUES ({marks})", tuple(fields.values())).lastrowid
    if fields.get("status") != "draft":
        _insert_quota_usage(c, jid, fields, fields["created_at"])
    return jid


def add_jobs(jobs: list[dict], conn=None) -> list[int]:
    if conn is not None:
        return [_insert_job(conn, fields) for fields in jobs]
    with tx() as c:
        return [_insert_job(c, fields) for fields in jobs]


def add_job(**fields) -> int:
    return add_jobs([fields])[0]


def create_slice_task(fields: dict) -> str:
    now = time.time()
    fields = {"created_at": now, "updated_at": now, **fields}
    cols = ", ".join(fields)
    marks = ",".join("?" * len(fields))
    with tx() as c:
        c.execute(f"INSERT INTO slice_tasks({cols}) VALUES ({marks})", tuple(fields.values()))
    return fields["id"]


def get_slice_task(task_id: str) -> dict | None:
    return one("SELECT * FROM slice_tasks WHERE id=?", (task_id,))


def claim_slice_task() -> dict | None:
    with tx() as c:
        row = c.execute(
            "SELECT * FROM slice_tasks WHERE status='pending' ORDER BY created_at LIMIT 1"
        ).fetchone()
        if not row:
            return None
        c.execute(
            "UPDATE slice_tasks SET status='processing', updated_at=? WHERE id=? AND status='pending'",
            (time.time(), row["id"]),
        )
        return dict(c.execute("SELECT * FROM slice_tasks WHERE id=?", (row["id"],)).fetchone())


def update_slice_task(task_id: str, conn=None, **fields):
    fields["updated_at"] = time.time()
    cols = ", ".join(f"{key}=?" for key in fields)
    if conn is not None:
        conn.execute(f"UPDATE slice_tasks SET {cols} WHERE id=?", (*fields.values(), task_id))
    else:
        execute(f"UPDATE slice_tasks SET {cols} WHERE id=?", (*fields.values(), task_id))


def count_active_slice_tasks(user_id: int | None) -> int:
    """Pending/processing tasks for one account, or for all anonymous submitters."""
    if user_id is None:
        row = one("SELECT COUNT(*) AS n FROM slice_tasks WHERE user_id IS NULL "
                  "AND status IN ('pending','processing')")
    else:
        row = one("SELECT COUNT(*) AS n FROM slice_tasks WHERE user_id=? "
                  "AND status IN ('pending','processing')", (user_id,))
    return row["n"] if row else 0


def count_all_active_slice_tasks() -> int:
    row = one("SELECT COUNT(*) AS n FROM slice_tasks WHERE status IN ('pending','processing')")
    return row["n"] if row else 0


def prune_slice_tasks(older_than: float) -> list[dict]:
    """Delete finished task rows last touched before `older_than`; return them for file cleanup."""
    with tx() as c:
        rows = [dict(r) for r in c.execute(
            "SELECT id, download_gcode FROM slice_tasks "
            "WHERE status IN ('completed','failed') AND updated_at < ?", (older_than,))]
        c.execute("DELETE FROM slice_tasks WHERE status IN ('completed','failed') "
                  "AND updated_at < ?", (older_than,))
    return rows


def recover_slice_tasks():
    with tx() as c:
        interrupted = [dict(row) for row in c.execute(
            "SELECT id, source_stored FROM slice_tasks WHERE status='processing'"
        )]
        c.execute(
            "UPDATE slice_tasks SET status='failed', error=?, updated_at=? WHERE status='processing'",
            ("Slicing was interrupted by an application restart. Please submit it again.", time.time()),
        )
    return interrupted


def update_job(jid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with tx() as c:
        c.execute(f"UPDATE jobs SET {cols} WHERE id=?", (*fields.values(), jid))
        quota_fields = {k: v for k, v in fields.items() if k in ("status", "started_at", "finished_at")}
        if quota_fields:
            row = c.execute(
                "SELECT id FROM quota_usage WHERE job_id=? ORDER BY id DESC LIMIT 1", (jid,)
            ).fetchone()
            if row:
                quota_cols = ", ".join(f"{k}=?" for k in quota_fields)
                c.execute(f"UPDATE quota_usage SET {quota_cols} WHERE id=?",
                          (*quota_fields.values(), row["id"]))


def update_quota_usage(jid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    with tx() as c:
        c.execute(
            f"UPDATE quota_usage SET {cols} WHERE id=("
            "SELECT id FROM quota_usage WHERE job_id=? ORDER BY id DESC LIMIT 1)",
            (*fields.values(), jid),
        )


def delete_job(jid: int):
    execute("DELETE FROM jobs WHERE id=?", (jid,))


def remove_job(job: dict):
    """Delete a job with its thumbnail, and its file if no other job (plate) uses it."""
    with tx() as c:
        if job["status"] in ("queued", "uploading", "printing"):
            c.execute(
                "UPDATE quota_usage SET status='cancelled', finished_at=? WHERE id=("
                "SELECT id FROM quota_usage WHERE job_id=? ORDER BY id DESC LIMIT 1)",
                (time.time(), job["id"]),
            )
        c.execute("DELETE FROM jobs WHERE id=?", (job["id"],))
    (THUMB_DIR / f"{job['id']}.png").unlink(missing_ok=True)
    if not one("SELECT 1 FROM jobs WHERE stored_name=?", (job["stored_name"],)):
        (UPLOAD_DIR / job["stored_name"]).unlink(missing_ok=True)


def _submit_draft(c, jid: int):
    job = c.execute("SELECT * FROM jobs WHERE id=? AND status='draft'", (jid,)).fetchone()
    if not job:
        return
    pos = c.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM jobs").fetchone()[0]
    submitted_at = time.time()
    c.execute("UPDATE jobs SET status='queued', position=?, created_at=? WHERE id=?",
              (pos, submitted_at, jid))
    quota_fields = dict(job)
    quota_fields["status"] = "queued"
    _insert_quota_usage(c, jid, quota_fields, submitted_at)


def submit_draft(jid: int, conn=None):
    """A draft (uploaded but not confirmed) joins the end of the queue."""
    if conn is not None:
        _submit_draft(conn, jid)
    else:
        with tx() as c:
            _submit_draft(c, jid)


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
    with tx() as c:
        c.execute("DELETE FROM quota_usage WHERE user_id=?", (uid,))
        c.execute("DELETE FROM users WHERE id=?", (uid,))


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


# ---- groups ----------------------------------------------------------------

def create_group(name: str, limits: str) -> int:
    return execute("INSERT INTO groups(name, limits) VALUES (?,?)", (name, limits))


def get_group(gid: int) -> dict | None:
    return one("SELECT * FROM groups WHERE id=?", (gid,))


def get_group_by_name(name: str) -> dict | None:
    return one("SELECT * FROM groups WHERE name=? COLLATE NOCASE", (name,))


def list_groups() -> list[dict]:
    return query("SELECT * FROM groups ORDER BY name COLLATE NOCASE")


def update_group(gid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE groups SET {cols} WHERE id=?", (*fields.values(), gid))


def delete_group(gid: int):
    execute("DELETE FROM groups WHERE id=?", (gid,))


def get_user_groups(user_id: int) -> list[dict]:
    return query(
        "SELECT g.* FROM groups g JOIN user_groups ug ON ug.group_id=g.id "
        "WHERE ug.user_id=? ORDER BY g.name COLLATE NOCASE", (user_id,)
    )


def set_user_groups(user_id: int, group_ids: list[int]):
    with tx() as c:
        c.execute("DELETE FROM user_groups WHERE user_id=?", (user_id,))
        for gid in set(group_ids):
            c.execute("INSERT INTO user_groups(user_id, group_id) VALUES (?,?)", (user_id, gid))


def list_user_group_ids() -> dict[int, list[int]]:
    result: dict[int, list[int]] = {}
    for row in query("SELECT user_id, group_id FROM user_groups"):
        result.setdefault(row["user_id"], []).append(row["group_id"])
    return result


def group_member_counts() -> dict[int, int]:
    return {row["id"]: row["members"] for row in query(
        "SELECT g.id, COUNT(ug.user_id) AS members FROM groups g "
        "LEFT JOIN user_groups ug ON ug.group_id=g.id GROUP BY g.id"
    )}


# ---- settings -------------------------------------------------------------

def get_setting(key: str, default: str = "") -> str:
    row = one("SELECT value FROM settings WHERE key=?", (key,))
    return row["value"] if row else default


def set_setting(key: str, value: str):
    execute("INSERT INTO settings(key, value) VALUES (?,?)"
            " ON CONFLICT(key) DO UPDATE SET value=excluded.value", (key, value))


def clear_setting(key: str):
    execute("DELETE FROM settings WHERE key=?", (key,))


# ---- quiet hours ----------------------------------------------------------

def _parse_hhmm(s: str) -> int | None:
    """"HH:MM" -> minutes since midnight, or None if malformed."""
    try:
        h, m = (int(x) for x in s.split(":"))
    except (ValueError, AttributeError):
        return None
    return h * 60 + m if 0 <= h < 24 and 0 <= m < 60 else None


def in_quiet_hours(now: float | None = None) -> bool:
    """Whether new prints should be held right now. Running prints are unaffected."""
    if get_setting("quiet_hours_enabled", "0") != "1":
        return False
    start = _parse_hhmm(get_setting("quiet_start", "22:00"))
    end = _parse_hhmm(get_setting("quiet_end", "07:00"))
    if start is None or end is None or start == end:
        return False
    lt = time.localtime(now if now is not None else time.time())
    mins = lt.tm_hour * 60 + lt.tm_min
    return start <= mins < end if start < end else (mins >= start or mins < end)


# ---- audit log ------------------------------------------------------------

def add_audit(actor: str, action: str, detail: str = ""):
    execute("INSERT INTO audit_log(ts, actor, action, detail) VALUES (?,?,?,?)",
            (time.time(), actor, action, detail))


def list_audit(limit: int = 200) -> list[dict]:
    return query("SELECT * FROM audit_log ORDER BY ts DESC, id DESC LIMIT ?", (limit,))


def clear_audit() -> int:
    n = one("SELECT COUNT(*) AS n FROM audit_log")["n"]
    execute("DELETE FROM audit_log")
    return n


# ---- push subscriptions ---------------------------------------------------

def add_push_subscription(user_id: int, endpoint: str, p256dh: str, auth: str):
    """Store (or move to this user) a browser push subscription, keyed on its endpoint."""
    execute(
        "INSERT INTO push_subscriptions(user_id, endpoint, p256dh, auth, created_at) VALUES (?,?,?,?,?) "
        "ON CONFLICT(endpoint) DO UPDATE SET user_id=excluded.user_id, p256dh=excluded.p256dh, auth=excluded.auth",
        (user_id, endpoint, p256dh, auth, time.time()),
    )


def list_push_subscriptions(user_id: int | None = None) -> list[dict]:
    if user_id is None:
        return query("SELECT * FROM push_subscriptions")
    return query("SELECT * FROM push_subscriptions WHERE user_id=?", (user_id,))


def delete_push_subscription(endpoint: str):
    execute("DELETE FROM push_subscriptions WHERE endpoint=?", (endpoint,))


def delete_user_push_subscription(user_id: int, endpoint: str):
    execute("DELETE FROM push_subscriptions WHERE user_id=? AND endpoint=?", (user_id, endpoint))


def count_push_subscriptions(user_id: int) -> int:
    return one("SELECT COUNT(*) AS n FROM push_subscriptions WHERE user_id=?", (user_id,))["n"]


# ---- notification rules ---------------------------------------------------

def list_notification_rules(user_id: int | None = None, enabled_only: bool = False) -> list[dict]:
    sql, args = "SELECT * FROM notification_rules", []
    where = []
    if user_id is not None:
        where.append("user_id=?"); args.append(user_id)
    if enabled_only:
        where.append("enabled=1")
    if where:
        sql += " WHERE " + " AND ".join(where)
    return query(sql + " ORDER BY id", tuple(args))


def get_notification_rule(rid: int) -> dict | None:
    return one("SELECT * FROM notification_rules WHERE id=?", (rid,))


def add_notification_rule(**fields) -> int:
    fields = {"created_at": time.time(), **fields}
    cols = ", ".join(fields)
    marks = ",".join("?" * len(fields))
    return execute(f"INSERT INTO notification_rules({cols}) VALUES ({marks})", tuple(fields.values()))


def update_notification_rule(rid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE notification_rules SET {cols} WHERE id=?", (*fields.values(), rid))


def delete_notification_rule(rid: int):
    execute("DELETE FROM notification_rules WHERE id=?", (rid,))


# ---- oauth providers ------------------------------------------------------

def list_oauth_providers(enabled_only: bool = False) -> list[dict]:
    sql = "SELECT * FROM oauth_providers"
    if enabled_only:
        sql += " WHERE enabled=1"
    return query(sql + " ORDER BY name COLLATE NOCASE")


def get_oauth_provider(pid: int) -> dict | None:
    return one("SELECT * FROM oauth_providers WHERE id=?", (pid,))


def get_oauth_provider_by_slug(slug: str) -> dict | None:
    return one("SELECT * FROM oauth_providers WHERE slug=?", (slug,))


def add_oauth_provider(**fields) -> int:
    fields = {"created_at": time.time(), **fields}
    cols = ", ".join(fields)
    marks = ",".join("?" * len(fields))
    return execute(f"INSERT INTO oauth_providers({cols}) VALUES ({marks})", tuple(fields.values()))


def update_oauth_provider(pid: int, **fields):
    if not fields:
        return
    cols = ", ".join(f"{k}=?" for k in fields)
    execute(f"UPDATE oauth_providers SET {cols} WHERE id=?", (*fields.values(), pid))


def delete_oauth_provider(pid: int):
    """Remove a provider and the sign-in credentials that used it (they'd be inert anyway)."""
    p = get_oauth_provider(pid)
    with tx() as c:
        if p:
            c.execute("DELETE FROM credentials WHERE provider=?", (f"oauth:{p['slug']}",))
        c.execute("DELETE FROM oauth_providers WHERE id=?", (pid,))


# ---- user printer access --------------------------------------------------

def get_user_allowed_printers(user_id: int) -> list[int] | None:
    """Printer IDs the user may print on (only the ticked ones; none ticked = none).
    None for admins, who can use every printer."""
    user = get_user(user_id)
    if user and user["is_admin"]:
        return None
    return [r["printer_id"] for r in query("SELECT printer_id FROM user_printer_access WHERE user_id=?", (user_id,))]


def grant_printer_to_all(printer_id: int):
    """Give every account (and new sign-ups) access to a printer."""
    with tx() as c:
        c.execute("INSERT OR IGNORE INTO user_printer_access(user_id, printer_id) SELECT id, ? FROM users", (printer_id,))
    ids = set(json.loads(get_setting("registration_default_printer_ids", "[]")))
    set_setting("registration_default_printer_ids", json.dumps(sorted(ids | {printer_id})))


def _migrate_printer_access():
    """Printer access used to treat "nothing ticked" as "every printer". It now means no
    printers, so turn the old "nothing ticked" into explicit ticks for every printer, once,
    so nobody loses access in the upgrade."""
    if get_setting("printer_access_explicit") == "1":
        return
    pids = [p["id"] for p in list_printers()]
    with tx() as c:
        for u in c.execute("SELECT id FROM users WHERE id NOT IN (SELECT user_id FROM user_printer_access)").fetchall():
            for pid in pids:
                c.execute("INSERT OR IGNORE INTO user_printer_access(user_id, printer_id) VALUES (?,?)", (u[0], pid))
    if json.loads(get_setting("registration_default_printer_ids", "[]") or "[]") == []:
        set_setting("registration_default_printer_ids", json.dumps(pids))
    set_setting("printer_access_explicit", "1")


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
        submitted_at = time.time()
        c.execute(
            "UPDATE jobs SET status='queued', printer_id=NULL, error='', started_at=NULL,"
            " finished_at=NULL, position=? WHERE id=?", (pos, jid))
        job = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
        if job:
            _insert_quota_usage(c, jid, dict(job), submitted_at)


# ---- spools -------------------------------------------------------------------

def get_spools(printer_id: int) -> dict[str, dict]:
    return {r["slot"]: r for r in query("SELECT * FROM spools WHERE printer_id=?", (printer_id,))}


def set_spool(printer_id: int, slot: str, grams: float | None, type_: str = "", color: str = ""):
    if grams is None:
        execute("DELETE FROM spools WHERE printer_id=? AND slot=?", (printer_id, slot))
        return
    execute("INSERT INTO spools(printer_id,slot,grams,type,color,updated_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(printer_id,slot) DO UPDATE SET grams=excluded.grams, type=excluded.type, "
            "color=excluded.color, updated_at=excluded.updated_at",
            (printer_id, slot, max(0.0, grams), type_, color, time.time()))


def use_spool(printer_id: int, slot: str, grams: float):
    execute("UPDATE spools SET grams=MAX(0, grams-?), updated_at=? WHERE printer_id=? AND slot=?",
            (grams, time.time(), printer_id, slot))


_migrate_printer_access()
