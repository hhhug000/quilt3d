"""Matching the filaments in a sliced file to the slots loaded in a printer's AMS."""


class PlanError(ValueError):
    pass


def trays(state: dict) -> list[dict]:
    """Every AMS slot the printer reports, loaded or not.

    `index` is what the printer expects in ams_mapping: unit * 4 + slot for normal
    AMS / AMS lite units, and the unit id itself for single-slot AMS HT units (128+).
    """
    out = []
    for unit in (state.get("ams") or {}).get("ams") or []:
        try:
            uid = int(unit.get("id", 0))
        except (TypeError, ValueError):
            continue
        for t in unit.get("tray") or []:
            try:
                slot = int(t.get("id", 0))
            except (TypeError, ValueError):
                continue
            ttype = (t.get("tray_type") or "").strip()
            color = t.get("tray_color") or ""
            out.append({
                "index": uid * 4 + slot if uid < 128 else uid,
                "label": f"{chr(65 + uid)}{slot + 1}" if uid < 26 else f"HT{uid - 127}",
                "type": ttype,
                "color": f"#{color[:6]}" if ttype and color else "",
                "loaded": bool(ttype),
                # Bambu RFID spools report what's left; -1 means unknown (third-party spools).
                "remain": _int(t.get("remain"), -1),
                "spool_g": _int(t.get("tray_weight"), 0),
            })
    return out


def _int(v, default: int) -> int:
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _rgb(c: str) -> tuple[int, int, int]:
    c = (c or "").lstrip("#")
    try:
        return int(c[0:2], 16), int(c[2:4], 16), int(c[4:6], 16)
    except (ValueError, IndexError):
        return 128, 128, 128


def colour_distance(a: str, b: str) -> float:
    (r1, g1, b1), (r2, g2, b2) = _rgb(a), _rgb(b)
    rm = (r1 + r2) / 2  # "redmean" approximation of perceived difference
    return ((2 + rm / 256) * (r1 - r2) ** 2 + 4 * (g1 - g2) ** 2
            + (2 + (255 - rm) / 256) * (b1 - b2) ** 2) ** 0.5


def base_type(t: str) -> str:
    """'PLA Basic' / 'PLA-CF' -> 'PLA', so close variants still match."""
    return (t or "").upper().replace("-", " ").split(" ")[0]


def plan(filaments: list[dict], loaded_trays: list[dict], use_ams: bool,
         chosen: dict | None = None) -> dict:
    """Decide how a job's filaments map onto a printer.

    `chosen` is the uploader's override: {filament id (str): tray index or "ext"}.
    Anything not chosen is matched automatically: same material, closest colour.

    Returns {"use_ams", "mapping", "slots": [...]} or raises PlanError with a
    message people can act on.
    """
    chosen = chosen or {}
    loaded = [t for t in loaded_trays if t["loaded"]]
    by_index = {t["index"]: t for t in loaded}

    ams_ready = use_ams and bool(loaded_trays)
    if not ams_ready or any(v == "ext" for v in chosen.values()):
        if len(filaments) > 1:
            raise PlanError("A multi-colour print can't use the external spool" if ams_ready else
                            f"Uses {len(filaments)} filaments, but this printer isn't set to print from an AMS")
        return {"use_ams": False, "mapping": [], "slots": [
            {"filament": f["id"], "type": f.get("type", ""), "want": f.get("color", ""),
             "slot": "Ext", "have": "", "close": True} for f in filaments]}

    if not filaments:
        # Files without filament metadata: let the printer use slot 1.
        return {"use_ams": True, "mapping": [], "slots": []}

    mapping: list[int] = []
    slots = []
    for f in filaments:
        fid = int(f.get("id") or len(mapping) + 1)
        want = chosen.get(str(fid))
        if want is not None and want != "auto":
            tray = by_index.get(int(want))
            if not tray:
                raise PlanError(f"The slot chosen for {f.get('type', 'filament')} is now empty")
        else:
            same = [t for t in loaded if base_type(t["type"]) == base_type(f.get("type", ""))]
            if not same:
                raise PlanError(f"Needs {f.get('type') or 'filament'}, which isn't loaded in the AMS")
            tray = min(same, key=lambda t: colour_distance(t["color"], f.get("color", "")))
        while len(mapping) < fid:
            mapping.append(-1)
        mapping[fid - 1] = tray["index"]
        slots.append({
            "filament": fid, "type": f.get("type", ""), "want": f.get("color", ""),
            "slot": tray["label"], "have": tray["color"], "auto": want in (None, "auto"),
            "close": colour_distance(tray["color"], f.get("color", "")) < 120,
        })
    return {"use_ams": True, "mapping": mapping, "slots": slots}
