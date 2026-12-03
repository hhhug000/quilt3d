"""Resolve user/group print limits and check a user's print submissions."""

import json
import time
from datetime import datetime, time as datetime_time, timedelta

from . import db

PERIODS = {"day", "week", "month"}
CANCEL_MODES = {"full", "progress", "elapsed", "exclude"}


def _policy(raw: str) -> dict:
    return json.loads(raw or "{}")


def effective_for_user(user_id: int) -> dict:
    user = db.get_user(user_id)
    if not user:
        return {
            "prints_per_day": None,
            "print_hours": [],
            "max_grams_per_print": None,
            "max_queued_jobs": None,
            "filament_allow": None,
            "filament_deny": set(),
        }
    own = _policy(user["limits"])
    groups = [_policy(g["limits"]) for g in db.get_user_groups(user_id)]

    def numeric(key):
        if key in own:
            return None if own[key] == "unlimited" else own[key]
        values = [policy[key] for policy in groups
                  if key in policy and policy[key] not in (None, "unlimited")]
        return min(values) if values else None

    if "print_hours" in own:
        own_hours = own["print_hours"]
        hours = [] if own_hours == "unlimited" else [own_hours]
    else:
        hours = [p["print_hours"] for p in groups
                 if p.get("print_hours") not in (None, "unlimited")]

    if "filament" in own:
        rules = [] if own["filament"].get("mode") == "none" else [own["filament"]]
    else:
        rules = [p["filament"] for p in groups if p.get("filament")]
    allowlists = [set(rule["types"]) for rule in rules if rule["mode"] == "allow"]
    allowed = set.intersection(*allowlists) if allowlists else None
    denied = set().union(*(set(rule["types"]) for rule in rules if rule["mode"] == "deny"))

    return {
        "prints_per_day": numeric("prints_per_day"),
        "print_hours": hours,
        "max_grams_per_print": numeric("max_grams_per_print"),
        "max_queued_jobs": numeric("max_queued_jobs"),
        "filament_allow": allowed,
        "filament_deny": denied,
    }


def period_start(timestamp: float, period: str) -> float:
    date = datetime.fromtimestamp(timestamp).date()
    if period == "week":
        date -= timedelta(days=date.weekday())
    elif period == "month":
        date = date.replace(day=1)
    elif period != "day":
        raise ValueError(f"Unknown quota period: {period}")
    return datetime.combine(date, datetime_time.min).timestamp()


def _cancelled_usage(event: dict, mode: str) -> tuple[float, float, float]:
    estimated = max(0.0, float(event["est_seconds"] or 0))
    grams = max(0.0, float(event["weight_g"] or 0))
    if mode == "exclude":
        return 0.0, 0.0, 0.0
    if mode == "progress":
        percent = min(100.0, max(0.0, float(event["cancel_percent"] or 0)))
        fraction = percent / 100
        return (1.0 if fraction else 0.0), estimated * fraction / 3600, grams * fraction
    if mode == "elapsed":
        started, finished = event["started_at"], event["finished_at"]
        elapsed = max(0.0, float(finished - started)) if started and finished else 0.0
        fraction = min(1.0, elapsed / estimated) if estimated else 0.0
        return (1.0 if elapsed else 0.0), elapsed / 3600, grams * fraction
    if mode == "full":
        return 1.0, estimated / 3600, grams
    raise ValueError(f"Unknown cancelled-job limit mode: {mode}")


def _event_usage(event: dict, cancelled_mode: str) -> tuple[float, float, float]:
    if event["status"] == "cancelled":
        return _cancelled_usage(event, cancelled_mode)
    return (
        1.0,
        max(0.0, float(event["est_seconds"] or 0)) / 3600,
        max(0.0, float(event["weight_g"] or 0)),
    )


def _check_items(effective: dict, items: list[dict]) -> str | None:
    max_grams = effective["max_grams_per_print"]
    allowed = effective["filament_allow"]
    denied = effective["filament_deny"]
    for item in items:
        grams = float(item["weight_g"] or 0)
        if max_grams is not None:
            if grams <= 0:
                return "This file doesn't include filament weight, so its per-print limit can't be checked."
            if grams > max_grams:
                return f"This print uses {grams:g} g, above your {max_grams:g} g per-print limit."
        types = [str(f.get("type") or "").strip().upper() for f in item["filaments"]]
        if allowed is not None and (not types or any(not t for t in types)):
            return "This file doesn't include filament types needed to check your allowlist."
        for filament_type in types:
            if allowed is not None and filament_type not in allowed:
                return f"{filament_type or 'Unknown'} filament isn't allowed for your account."
            if filament_type and filament_type in denied:
                return f"{filament_type} filament is blocked for your account."
    return None


def _check_period_quotas(user_id: int, effective: dict, items: list[dict], now: float) -> str | None:
    periods = [p["period"] for p in effective["print_hours"]]
    starts = [period_start(now, "day")] if effective["prints_per_day"] is not None else []
    starts.extend(period_start(now, period) for period in periods)
    if not starts:
        return None

    usage = db.quota_usage_since(user_id, min(starts))
    cancel_mode = db.get_setting("cancelled_job_limits", "full")
    if cancel_mode not in CANCEL_MODES:
        raise ValueError(f"Unknown cancelled-job limit mode: {cancel_mode}")

    if effective["prints_per_day"] is not None:
        start = period_start(now, "day")
        used = sum(_event_usage(event, cancel_mode)[0]
                   for event in usage if event["submitted_at"] >= start)
        if used + len(items) > effective["prints_per_day"]:
            return f"You have reached your limit of {effective['prints_per_day']} prints today."

    requested_hours = sum(max(0.0, float(item["est_seconds"] or 0)) / 3600 for item in items)
    for constraint in effective["print_hours"]:
        start = period_start(now, constraint["period"])
        used = sum(_event_usage(event, cancel_mode)[1]
                   for event in usage if event["submitted_at"] >= start)
        if used + requested_hours > constraint["hours"]:
            return (f"You have reached your limit of {constraint['hours']:g} print hours "
                    f"per {constraint['period']}.")
    return None


def check_upload(user_id: int, items: list[dict], *, draft: bool = False) -> str | None:
    effective = effective_for_user(user_id)
    if effective["max_queued_jobs"] is not None:
        open_jobs = db.count_user_open_jobs(user_id)
        if open_jobs + len(items) > effective["max_queued_jobs"]:
            return f"You have reached your limit of {effective['max_queued_jobs']} queued prints."
    if error := _check_items(effective, items):
        return error
    if draft:
        return None
    return _check_period_quotas(user_id, effective, items, time.time())


def check_draft_submission(user_id: int, job: dict) -> str | None:
    effective = effective_for_user(user_id)
    if effective["max_queued_jobs"] is not None:
        if db.count_user_open_jobs(user_id) > effective["max_queued_jobs"]:
            return f"You have reached your limit of {effective['max_queued_jobs']} queued prints."
    item = {
        "est_seconds": job["est_seconds"],
        "weight_g": job["weight_g"],
        "filaments": json.loads(job["filaments"] or "[]"),
    }
    if error := _check_items(effective, [item]):
        return error
    return _check_period_quotas(user_id, effective, [item], time.time())


def summary(user_id: int, now: float | None = None) -> list[dict]:
    """A user's limits and how much of each they've used, for their account page."""
    now = time.time() if now is None else now
    eff = effective_for_user(user_id)
    cancel_mode = db.get_setting("cancelled_job_limits", "full")
    if cancel_mode not in CANCEL_MODES:
        cancel_mode = "full"
    starts = [period_start(now, "day")] + [period_start(now, c["period"]) for c in eff["print_hours"]]
    usage = db.quota_usage_since(user_id, min(starts))
    out = []
    if eff["prints_per_day"] is not None:
        start = period_start(now, "day")
        used = sum(_event_usage(e, cancel_mode)[0] for e in usage if e["submitted_at"] >= start)
        out.append({"label": "Prints today", "used": used, "limit": eff["prints_per_day"], "unit": ""})
    for c in eff["print_hours"]:
        start = period_start(now, c["period"])
        used = sum(_event_usage(e, cancel_mode)[1] for e in usage if e["submitted_at"] >= start)
        out.append({"label": f"Print hours this {c['period']}", "used": used, "limit": c["hours"], "unit": "h"})
    if eff["max_queued_jobs"] is not None:
        out.append({"label": "Prints waiting in the queue", "used": db.count_user_open_jobs(user_id),
                    "limit": eff["max_queued_jobs"], "unit": ""})
    if eff["max_grams_per_print"] is not None:
        out.append({"label": "Largest print allowed", "used": None, "limit": eff["max_grams_per_print"], "unit": "g"})
    return out
