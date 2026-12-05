"""Headless OrcaSlicer integration and profile loading."""

import json
import math
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from pathlib import Path

from . import db
from .config import ORCA_PROFILES_DIR, ORCA_SLICER


class SlicingError(RuntimeError):
    pass


class SlicerUnavailable(SlicingError):
    pass


class ProfileError(SlicingError):
    pass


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
    "sparse_infill_density": (0.0, 100.0),
}
_INTEGER_SETTINGS = {"wall_loops": (1, 10)}
_BOOLEAN_SETTINGS = {"enable_support"}


def _setting_overrides(settings: dict | None) -> list[str]:
    if settings is not None and not isinstance(settings, dict):
        raise SlicingError("Slice settings must be an object")
    args = []
    for key, value in (settings or {}).items():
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
        command = self.command(source, output, profile, filament, settings, quantity)
        with tempfile.TemporaryFile() as logs:
            try:
                result = subprocess.run(
                    command,
                    cwd=output.parent,
                    stdin=subprocess.DEVNULL,
                    stdout=logs,
                    stderr=subprocess.STDOUT,
                    timeout=self.timeout,
                    check=False,
                )
            except subprocess.TimeoutExpired as e:
                logs.seek(0, 2)
                logs.seek(max(0, logs.tell() - 4000))
                details = logs.read().decode("utf-8", "replace").strip()
                output.unlink(missing_ok=True)
                raise SlicingError(
                    f"OrcaSlicer exceeded the {self.timeout}s time limit"
                    + (f":\n{details}" if details else "")
                ) from e
            except OSError as e:
                output.unlink(missing_ok=True)
                raise SlicerUnavailable(f"Could not start OrcaSlicer: {e}") from e
            logs.seek(0, 2)
            logs.seek(max(0, logs.tell() - 4000))
            log_output = logs.read().decode("utf-8", "replace")
        if result.returncode:
            output.unlink(missing_ok=True)
            details = log_output.strip()
            raise SlicingError(
                f"OrcaSlicer exited with status {result.returncode}"
                + (f":\n{details}" if details else "")
            )
        if not output.is_file():
            raise SlicingError("OrcaSlicer finished without creating a sliced 3MF")
        return SliceResult(output=output, log=log_output)
