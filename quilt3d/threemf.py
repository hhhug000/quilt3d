"""Read metadata out of sliced Bambu Studio / OrcaSlicer project files (.gcode.3mf)."""

import re
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass, field
from pathlib import Path

PLATE_GCODE = re.compile(r"^Metadata/plate_(\d+)\.gcode$")

# printer_model_id values written by Bambu Studio into slice_info.config
MODELS = {
    "BL-P001": "X1 Carbon",
    "BL-P002": "X1",
    "C13": "X1E",
    "C11": "P1P",
    "C12": "P1S",
    "N1": "A1 mini",
    "N2S": "A1",
    "N7": "P2S",
    "O1D": "H2D",
}


class InvalidFile(ValueError):
    pass


@dataclass
class Plate:
    index: int
    printer_model: str = ""
    est_seconds: int = 0
    weight_g: float = 0.0
    filaments: list[dict] = field(default_factory=list)
    thumbnail: bytes | None = None


def parse(path: Path) -> list[Plate]:
    """Return every sliced plate in the file. Raises InvalidFile if there are none."""
    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile as e:
        raise InvalidFile("Not a 3MF file (not a zip archive)") from e

    with zf:
        names = set(zf.namelist())
        indices = sorted(int(m.group(1)) for n in names if (m := PLATE_GCODE.match(n)))
        if not indices:
            raise InvalidFile(
                "No sliced G-code found. Slice the plate in Bambu Studio / OrcaSlicer and "
                "use 'Export plate sliced file' (.gcode.3mf)."
            )

        info: dict[int, Plate] = {}
        if "Metadata/slice_info.config" in names:
            try:
                root = ET.fromstring(zf.read("Metadata/slice_info.config"))
                for plate_el in root.iter("plate"):
                    meta = {m.get("key"): m.get("value") for m in plate_el.findall("metadata")}
                    idx = int(meta.get("index", 0) or 0)
                    info[idx] = Plate(
                        index=idx,
                        printer_model=meta.get("printer_model_id", "") or "",
                        est_seconds=int(float(meta.get("prediction", 0) or 0)),
                        weight_g=float(meta.get("weight", 0) or 0),
                        filaments=[
                            {
                                "id": int(f.get("id", 0) or 0),
                                "type": f.get("type", ""),
                                "color": f.get("color", ""),
                                "used_g": float(f.get("used_g", 0) or 0),
                            }
                            for f in plate_el.findall("filament")
                        ],
                    )
            except (ET.ParseError, ValueError):
                pass  # metadata is a nice-to-have; the gcode is what matters

        plates = []
        for idx in indices:
            p = info.get(idx) or Plate(index=idx)
            thumb = f"Metadata/plate_{idx}.png"
            if thumb in names:
                p.thumbnail = zf.read(thumb)
            plates.append(p)
        return plates
