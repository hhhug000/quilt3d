"""Headless OrcaSlicer integration and profile loading."""

import json
import math
import os
import re
import shutil
import signal
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import db
from .config import ORCA_CONFIG_DIR, ORCA_PROFILES_DIR, ORCA_SLICER


class SlicingError(RuntimeError):
    pass


class SlicerUnavailable(SlicingError):
    pass


class ProfileError(SlicingError):
    pass


_G92_E0 = re.compile(r"(?m)^[ \t]*G92[ \t]*E(?:0(?:\.0*)?|\.0+)[ \t]*(?:;.*)?$")


@dataclass(frozen=True)
class OrcaProfile:
    id: str
    printer_model_id: str
    machine_settings: Path
    process_settings: Path
    filaments: dict[str, Path]


@dataclass(frozen=True)
class SliceResult:
    output: Path
    log: str


def _profile_file(root: Path, value: object, field: str) -> Path:
    if not isinstance(value, str) or not value:
        raise ProfileError(f"Profile field '{field}' must be a relative file path")
    path = (root / value).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise ProfileError(f"Profile file '{field}' is missing or outside the profile directory")
    return path


def _typed_preset_copy(path: Path, preset_type: str, destination: Path) -> Path:
    try:
        preset = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as e:
        raise ProfileError(f"Could not read Orca preset '{path.name}': {e}") from e
    if not isinstance(preset, dict):
        raise ProfileError(f"Orca preset '{path.name}' must contain a JSON object")
    actual_type = preset.get("type")
    if actual_type is None:
        preset["type"] = preset_type
    elif actual_type != preset_type:
        raise ProfileError(
            f"Orca preset '{path.name}' has type '{actual_type}', expected '{preset_type}'"
        )
    preset.setdefault("from", "User")
    gcode_flavor = preset.get("gcode_flavor")
    if (
        preset_type == "machine"
        and preset.get("use_relative_e_distances") in (True, 1, "1")
        and gcode_flavor in ("marlin", "marlin_legacy")
    ):
        before_layer_change = preset.get("before_layer_change_gcode", "")
        layer_change = preset.get("layer_change_gcode", "")
        if not isinstance(before_layer_change, str) or not isinstance(layer_change, str):
            raise ProfileError(
                f"Orca preset '{path.name}' has invalid layer-change G-code"
            )
        if not _G92_E0.search(before_layer_change) and not _G92_E0.search(layer_change):
            preset["layer_change_gcode"] = (
                f"G92 E0\n{layer_change}" if layer_change else "G92 E0"
            )
    try:
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(json.dumps(preset), encoding="utf-8")
    except OSError as e:
        raise SlicingError(f"Could not prepare Orca preset '{path.name}': {e}") from e
    return destination


def _kill_group(process: subprocess.Popen, wait: bool = True) -> None:
    try:
        os.killpg(process.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass
    if wait:
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def _orca_resource_profiles(executable: str) -> Path | None:
    executable_path = Path(executable).resolve()
    for root in (executable_path.parent, executable_path.parent.parent):
        candidate = root / "resources" / "profiles"
        if candidate.is_dir():
            return candidate
    return None


def _copy_system_profiles(source: Path, destination: Path) -> None:
    if not source.is_dir():
        return
    for cache in source.glob("*.opc"):
        shutil.copy2(cache, destination / cache.name)
    for manifest in source.glob("*.json"):
        vendor_dir = source / manifest.stem
        if not vendor_dir.is_dir():
            continue
        shutil.copy2(manifest, destination / manifest.name)
        shutil.copytree(vendor_dir, destination / vendor_dir.name, dirs_exist_ok=True)


def _prepare_datadir(datadir: Path, persistent_datadir: Path, resource_profiles: Path | None) -> None:
    try:
        for root in (persistent_datadir, datadir):
            for name in ("system", "user", "ota"):
                (root / name).mkdir(parents=True, exist_ok=True)
        for name in ("machine", "process", "filament"):
            (datadir / "user" / "default" / name).mkdir(parents=True, exist_ok=True)
        _copy_system_profiles(persistent_datadir / "system", datadir / "system")
        if resource_profiles is not None:
            _copy_system_profiles(resource_profiles, datadir / "system")
    except OSError as e:
        raise SlicingError(f"Could not initialize OrcaSlicer data directory '{datadir}': {e}") from e


def load_profiles(directory: Path = ORCA_PROFILES_DIR) -> dict[str, OrcaProfile]:
    root = directory.resolve()
    manifest = root / "profiles.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except FileNotFoundError as e:
        raise ProfileError(f"Profile manifest not found: {manifest}") from e
    except (OSError, json.JSONDecodeError) as e:
        raise ProfileError(f"Could not read profile manifest: {e}") from e
    if not isinstance(data, dict) or not isinstance(data.get("profiles"), list):
        raise ProfileError("Profile manifest must contain a 'profiles' list")

    profiles = {}
    for item in data["profiles"]:
        if not isinstance(item, dict):
            raise ProfileError("Each profile must be an object")
        profile_id = item.get("id")
        model_id = item.get("printer_model_id")
        if not isinstance(profile_id, str) or not profile_id or profile_id in profiles:
            raise ProfileError("Each profile must have a unique, non-empty id")
        if not isinstance(model_id, str) or not model_id:
            raise ProfileError(f"Profile '{profile_id}' needs a printer_model_id")
        filament_files = item.get("filaments")
        if not isinstance(filament_files, dict) or not filament_files:
            raise ProfileError(f"Profile '{profile_id}' needs at least one filament")
        filaments = {
            name: _profile_file(root, filename, f"filaments.{name}")
            for name, filename in filament_files.items()
            if isinstance(name, str) and name
        }
        if len(filaments) != len(filament_files):
            raise ProfileError(f"Profile '{profile_id}' has an invalid filament name")
        profiles[profile_id] = OrcaProfile(
            id=profile_id,
            printer_model_id=model_id,
            machine_settings=_profile_file(root, item.get("machine_settings"), "machine_settings"),
            process_settings=_profile_file(root, item.get("process_settings"), "process_settings"),
            filaments=filaments,
        )
    return profiles


_NUMBER_SETTINGS = {
    "layer_height": (0.05, 1.0),
    "initial_layer_print_height": (0.05, 1.0),
    "sparse_infill_density": (0.0, 100.0),
    "brim_width": (0.0, 20.0),
    "outer_wall_speed": (1.0, 500.0),
}
_INTEGER_SETTINGS = {"wall_loops": (1, 10)}
_BOOLEAN_SETTINGS = {"enable_support"}
_ENUM_SETTINGS = {
    "sparse_infill_pattern": {
        "grid", "gyroid", "cubic", "honeycomb", "rectilinear", "lightning",
    },
    "support_type": {"normal(auto)", "tree(auto)", "tree(manual)", "normal(manual)"},
    "curr_bed_type": {
        "Cool Plate",
        "Engineering Plate",
        "High Temp Plate",
        "SuperTack Plate",
        "Textured Cool Plate",
        "Textured PEI Plate",
    },
}
_ROTATION_SETTINGS = {
    "rotation_x": "--rotate-x",
    "rotation_y": "--rotate-y",
    "rotation_z": "--rotate",
}


def _setting_overrides(settings: dict | None) -> list[str]:
    if settings is not None and not isinstance(settings, dict):
        raise SlicingError("Slice settings must be an object")
    args = []
    effective_settings = {"curr_bed_type": "Textured PEI Plate", **(settings or {})}
    for key, value in effective_settings.items():
        flag = "--" + key.replace("_", "-")
        if key in _NUMBER_SETTINGS:
            bounds = _NUMBER_SETTINGS[key]
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError) as e:
                raise SlicingError(f"'{key}' must be a finite number") from e
            if isinstance(value, bool) or not math.isfinite(number):
                raise SlicingError(f"'{key}' must be a finite number")
            if not bounds[0] <= number <= bounds[1]:
                raise SlicingError(f"'{key}' must be between {bounds[0]} and {bounds[1]}")
            args.append(f"{flag}={number:g}")
        elif key in _INTEGER_SETTINGS:
            low, high = _INTEGER_SETTINGS[key]
            if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
                raise SlicingError(f"'{key}' must be an integer between {low} and {high}")
            args.append(f"{flag}={value}")
        elif key in _BOOLEAN_SETTINGS:
            if not isinstance(value, bool):
                raise SlicingError(f"'{key}' must be true or false")
            args.append(f"{flag}={int(value)}")
        elif key in _ENUM_SETTINGS:
            if not isinstance(value, str) or value not in _ENUM_SETTINGS[key]:
                raise SlicingError(f"Unsupported value for '{key}'")
            args.append(f"{flag}={value}")
        elif key in _ROTATION_SETTINGS:
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError) as e:
                raise SlicingError(f"'{key}' must be a finite angle") from e
            if isinstance(value, bool) or not math.isfinite(number) or not -360 <= number <= 360:
                raise SlicingError(f"'{key}' must be between -360 and 360 degrees")
            args.append(f"{_ROTATION_SETTINGS[key]}={number:g}")
        else:
            raise SlicingError(f"Unsupported slice setting '{key}'")
    return args


class OrcaSlicer:
    def __init__(
        self,
        executable: str | None = None,
        profiles_dir: Path | None = None,
        timeout: int = 3600,
    ):
        self.executable = executable if executable is not None else db.get_setting(
            "orca_slicer", ORCA_SLICER
        )
        configured_dir = profiles_dir if profiles_dir is not None else Path(
            db.get_setting("orca_profiles_dir", str(ORCA_PROFILES_DIR))
        )
        self.profiles_dir = configured_dir.expanduser().resolve()
        self.datadir = ORCA_CONFIG_DIR.resolve()
        self.timeout = timeout

    def executable_path(self) -> str:
        if self.executable:
            path = Path(self.executable).expanduser()
            if path.is_file():
                return str(path.resolve())
            if resolved := shutil.which(self.executable):
                return resolved
        raise SlicerUnavailable(
            "OrcaSlicer was not found. Set QUILT_ORCA_SLICER to its executable path."
        )

    def profiles(self) -> dict[str, OrcaProfile]:
        return load_profiles(self.profiles_dir)

    def command(
        self,
        source: Path,
        output: Path,
        profile: OrcaProfile,
        filament: str,
        settings: dict | None = None,
        quantity: int = 1,
        datadir: Path | None = None,
    ) -> list[str]:
        source = source.resolve(strict=True)
        output = output.resolve()
        if isinstance(quantity, bool) or not isinstance(quantity, int) or not 1 <= quantity <= 100:
            raise SlicingError("Quantity must be an integer between 1 and 100")
        if source.suffix.lower() not in (".stl", ".3mf"):
            raise SlicingError("Only STL and 3MF model files can be sliced")
        if source == output:
            raise SlicingError("Input and output paths must be different")
        if output.exists():
            raise SlicingError("Slice output already exists")
        try:
            filament_settings = profile.filaments[filament]
        except KeyError as e:
            raise ProfileError(f"Filament '{filament}' is not configured for '{profile.id}'") from e
        return [
            self.executable_path(),
            "--datadir",
            str(datadir.resolve() if datadir is not None else self.datadir),
            *([str(source)] * quantity),
            "--load-settings",
            f"{profile.process_settings};{profile.machine_settings}",
            "--load-filaments",
            str(filament_settings),
            *_setting_overrides(settings),
            "--arrange",
            "1",
            "--slice",
            "0",
            "--export-statistics",
            "--export-3mf",
            str(output),
        ]

    def slice(
        self,
        source: Path,
        output: Path,
        profile_id: str,
        filament: str,
        settings: dict | None = None,
        quantity: int = 1,
    ) -> SliceResult:
        try:
            profile = self.profiles()[profile_id]
        except KeyError as e:
            raise ProfileError(f"Unknown OrcaSlicer profile '{profile_id}'") from e
        output.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(prefix="quilt-orca-presets-") as preset_root:
            preset_root = Path(preset_root)
            datadir = preset_root / "config"
            _prepare_datadir(
                datadir,
                self.datadir,
                _orca_resource_profiles(self.executable_path()),
            )
            prepared_profile = OrcaProfile(
                id=profile.id,
                printer_model_id=profile.printer_model_id,
                machine_settings=_typed_preset_copy(
                    profile.machine_settings,
                    "machine",
                    datadir / "user" / "default" / "machine" / profile.machine_settings.name,
                ),
                process_settings=_typed_preset_copy(
                    profile.process_settings,
                    "process",
                    datadir / "user" / "default" / "process" / profile.process_settings.name,
                ),
                filaments={
                    name: _typed_preset_copy(
                        path,
                        "filament",
                        datadir / "user" / "default" / "filament" / f"{index}-{path.name}",
                    )
                    for index, (name, path) in enumerate(profile.filaments.items())
                },
            )
            command = self.command(
                source, output, prepared_profile, filament, settings, quantity, datadir
            )
            with tempfile.TemporaryFile() as logs:
                def tail() -> str:
                    logs.seek(0, 2)
                    logs.seek(max(0, logs.tell() - 4000))
                    return logs.read().decode("utf-8", "replace")

                try:
                    # Own process group, so a timeout also stops the AppImage's child processes.
                    process = subprocess.Popen(
                        command,
                        cwd=output.parent,
                        stdin=subprocess.DEVNULL,
                        stdout=logs,
                        stderr=subprocess.STDOUT,
                        start_new_session=True,
                    )
                except OSError as e:
                    output.unlink(missing_ok=True)
                    raise SlicerUnavailable(f"Could not start OrcaSlicer: {e}") from e
                try:
                    returncode = process.wait(timeout=self.timeout)
                except BaseException as e:
                    _kill_group(process)
                    output.unlink(missing_ok=True)
                    if isinstance(e, subprocess.TimeoutExpired):
                        details = tail().strip()
                        raise SlicingError(
                            f"OrcaSlicer exceeded the {self.timeout}s time limit"
                            + (f":\n{details}" if details else "")
                        ) from e
                    raise
                # Reap any helper processes left behind by a wrapper script.
                _kill_group(process, wait=False)
                log_output = tail()
        if returncode:
            output.unlink(missing_ok=True)
            details = log_output.strip()
            raise SlicingError(
                f"OrcaSlicer exited with status {returncode}"
                + (f":\n{details}" if details else "")
            )
        if not output.is_file():
            raise SlicingError("OrcaSlicer finished without creating a sliced 3MF")
        return SliceResult(output=output, log=log_output)
