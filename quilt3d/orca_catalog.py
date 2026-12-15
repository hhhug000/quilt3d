"""Official OrcaSlicer printer presets used by Quilt's printer setup flow."""

import json
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from .config import ORCA_PROFILE_CATALOG_DIR


@dataclass(frozen=True)
class OfficialFilament:
    name: str
    display_name: str
    preset: dict


@dataclass(frozen=True)
class OfficialPrinter:
    name: str
    model: str
    variant: str
    default_process: str
    default_filament: str
    machine_preset: dict
    process_preset: dict
    filaments: tuple[OfficialFilament, ...]


_PRESET_IDENTITY_KEYS = {
    "name", "type", "inherits", "include", "instantiation", "from", "setting_id",
}


def _read_preset(root: Path, bundle: str, entry: dict) -> dict:
    sub_path = entry.get("sub_path")
    if not isinstance(sub_path, str) or not sub_path:
        raise ValueError("Orca preset index contains an invalid sub_path")
    path = (root / bundle / sub_path).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ValueError(f"Orca preset file is missing or outside its bundle: {sub_path}")
    try:
        preset = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"Could not read Orca preset '{sub_path}': {e}") from e
    if not isinstance(preset, dict):
        raise ValueError(f"Orca preset '{sub_path}' must contain a JSON object")
    return preset


def _resolve_preset(
    root: Path,
    entries: dict[str, dict],
    name: str,
    cache: dict[str, dict],
    parents: tuple[str, ...] = (),
) -> dict:
    if name in cache:
        return cache[name]
    if name in parents:
        raise ValueError(f"Orca preset inheritance cycle detected at '{name}'")
    entry = entries.get(name)
    if entry is None:
        raise ValueError(f"Orca preset '{name}' is missing from the bundled catalog")
    preset = _read_preset(root, "BBL", entry)
    inherited = preset.get("inherits", "")
    if inherited and not isinstance(inherited, str):
        raise ValueError(f"Orca preset '{name}' has an invalid inherits value")
    included = preset.get("include", [])
    if isinstance(included, str):
        included = [included]
    if not isinstance(included, list) or not all(isinstance(item, str) for item in included):
        raise ValueError(f"Orca preset '{name}' has an invalid include value")
    resolved = {}
    if inherited:
        resolved.update(_resolve_preset(
            root, entries, inherited, cache, (*parents, name)
        ))
    # Orca 2.5 keeps start/end/layer-change G-code in separate "template" presets that a
    # printer preset pulls in with "include"; without them the generic fallback G-code is used.
    for include_name in included:
        resolved.update({
            key: value
            for key, value in _resolve_preset(
                root, entries, include_name, cache, (*parents, name)
            ).items()
            if key not in _PRESET_IDENTITY_KEYS
        })
    resolved.update(preset)
    resolved.pop("include", None)
    cache[name] = resolved
    return resolved


@lru_cache(maxsize=2)
def load_official_printers(directory: Path = ORCA_PROFILE_CATALOG_DIR) -> tuple[OfficialPrinter, ...]:
    root = directory.resolve()
    index_path = root / "BBL.json"
    try:
        index_data = json.loads(index_path.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ValueError(
            "The bundled OrcaSlicer Bambu profile catalog is unavailable. "
            "Use the manual profile importer or rebuild the image."
        ) from e
    except (OSError, json.JSONDecodeError) as e:
        raise ValueError(f"Could not read Orca profile catalog: {e}") from e

    if not isinstance(index_data, dict):
        raise ValueError("The Orca Bambu profile index must contain a JSON object")
    machine_entries = index_data.get("machine_list")
    filament_entries = index_data.get("filament_list")
    process_entries = index_data.get("process_list")
    if not all(isinstance(entries, list) for entries in (
        machine_entries, filament_entries, process_entries,
    )):
        raise ValueError("The Orca Bambu profile index is incomplete")

    entries_by_type = {
        "machine": {
            entry["name"]: entry for entry in machine_entries
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        },
        "process": {
            entry["name"]: entry for entry in process_entries
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        },
        "filament": {
            entry["name"]: entry for entry in filament_entries
            if isinstance(entry, dict) and isinstance(entry.get("name"), str)
        },
    }
    resolved_by_type = {preset_type: {} for preset_type in entries_by_type}
    filaments_by_machine: dict[str, list[OfficialFilament]] = {}
    for entry in filament_entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        preset = _read_preset(root, "BBL", entry)
        if preset.get("type") != "filament":
            continue
        compatible = preset.get("compatible_printers", [])
        if not isinstance(compatible, list):
            continue
        for machine_name in compatible:
            if not isinstance(machine_name, str):
                continue
            display_name = entry["name"].split(" @", 1)[0]
            filaments_by_machine.setdefault(machine_name, []).append(
                OfficialFilament(
                    name=entry["name"],
                    display_name=display_name,
                    preset=_resolve_preset(
                        root,
                        entries_by_type["filament"],
                        entry["name"],
                        resolved_by_type["filament"],
                    ),
                )
            )

    printers = []
    for entry in machine_entries:
        if not isinstance(entry, dict) or not isinstance(entry.get("name"), str):
            continue
        preset = _read_preset(root, "BBL", entry)
        if preset.get("type") != "machine" or str(preset.get("instantiation", "")).lower() != "true":
            continue
        model = preset.get("printer_model")
        variant = preset.get("printer_variant")
        default_process = preset.get("default_print_profile")
        default_filament = preset.get("default_filament_profile")
        if not all(isinstance(value, str) and value for value in (model, variant, default_process)):
            continue
        if default_process not in entries_by_type["process"]:
            continue
        if isinstance(default_filament, list):
            default_filament = next(
                (value for value in default_filament if isinstance(value, str) and value),
                None,
            )
        if not isinstance(default_filament, str) or not default_filament:
            continue

        filaments = filaments_by_machine.get(entry["name"], [])
        if default_filament not in {filament.name for filament in filaments}:
            if default_filament not in entries_by_type["filament"]:
                raise ValueError(
                    f"Default Orca filament preset '{default_filament}' is missing from the catalog"
                )
            default_preset = _resolve_preset(
                root,
                entries_by_type["filament"],
                default_filament,
                resolved_by_type["filament"],
            )
            if default_preset.get("type") == "filament":
                filaments = [
                    *filaments,
                    OfficialFilament(
                        name=default_filament,
                        display_name=default_filament.split(" @", 1)[0],
                        preset=default_preset,
                    ),
                ]
        if not filaments:
            continue

        unique_filaments = {filament.name: filament for filament in filaments}
        display_counts: dict[str, int] = {}
        for filament in unique_filaments.values():
            display_counts[filament.display_name] = display_counts.get(filament.display_name, 0) + 1
        unique_filaments = {
            name: (
                filament if display_counts[filament.display_name] == 1
                else OfficialFilament(name, name, filament.preset)
            )
            for name, filament in unique_filaments.items()
        }
        ordered_filaments = sorted(
            unique_filaments.values(),
            key=lambda filament: (
                filament.name != default_filament,
                filament.display_name.casefold(),
                filament.name.casefold(),
            ),
        )
        machine_preset = _resolve_preset(
            root,
            entries_by_type["machine"],
            entry["name"],
            resolved_by_type["machine"],
        )
        process_preset = _resolve_preset(
            root,
            entries_by_type["process"],
            default_process,
            resolved_by_type["process"],
        )
        printers.append(OfficialPrinter(
            name=entry["name"],
            model=model,
            variant=variant,
            default_process=default_process,
            default_filament=default_filament,
            machine_preset=machine_preset,
            process_preset=process_preset,
            filaments=tuple(ordered_filaments),
        ))

    return tuple(sorted(printers, key=lambda printer: printer.name.casefold()))


def _slug(value: str) -> str:
    value = value.casefold().replace("+", " plus ")
    return re.sub(r"[^a-z0-9]+", "-", value).strip("-")


def official_profile_id(printer: OfficialPrinter) -> str:
    return f"orca-official-{_slug(printer.name)}"


def official_profile_files(printer: OfficialPrinter, printer_model_id: str) -> tuple[dict, dict[str, bytes]]:
    slug = _slug(printer.name)
    profile_id = official_profile_id(printer)
    directory = Path("official") / slug
    machine_path = directory / "machine.json"
    process_path = directory / "process.json"
    filament_paths = {}
    def as_user_preset(preset: dict) -> dict:
        result = dict(preset)
        result["from"] = "User"
        result["inherits"] = ""
        result["name"] = f"{preset.get('name', 'Orca preset')} — Quilt"
        # The copy is renamed, so system compatibility lists would no longer match it.
        if result.get("type") in ("process", "filament"):
            result["compatible_printers"] = []
            result["compatible_printers_condition"] = ""
        return result

    files = {
        machine_path.as_posix(): as_user_preset(printer.machine_preset),
        process_path.as_posix(): as_user_preset(printer.process_preset),
    }
    for filament in printer.filaments:
        material_slug = _slug(filament.name)
        relative_path = directory / "filaments" / f"{material_slug}.json"
        suffix = 2
        while relative_path.as_posix() in files:
            relative_path = directory / "filaments" / f"{material_slug}-{suffix}.json"
            suffix += 1
        filament_paths[filament.display_name] = relative_path.as_posix()
        files[relative_path.as_posix()] = as_user_preset(filament.preset)

    manifest_profile = {
        "id": profile_id,
        "printer_model_id": printer_model_id,
        "machine_settings": machine_path.as_posix(),
        "process_settings": process_path.as_posix(),
        "filaments": filament_paths,
        "quilt_source": "official-orca",
    }
    encoded_files = {
        path: (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        for path, data in files.items()
    }
    return manifest_profile, encoded_files
