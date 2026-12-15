import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quilt3d import orca_catalog
from quilt3d import app as app_module


class OrcaCatalogTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        bundle = self.root / "BBL"
        (bundle / "machine").mkdir(parents=True)
        (bundle / "filament").mkdir()
        (bundle / "machine" / "a1.json").write_text(json.dumps({
            "type": "machine",
            "instantiation": "true",
            "inherits": "fdm_machine_common",
            "printer_model": "Bambu Lab A1 mini",
            "printer_variant": "0.4",
            "default_print_profile": "0.20mm Standard @BBL A1M",
            "default_filament_profile": "Bambu PLA Basic @BBL A1M",
            "include": ["A1 start template"],
        }), encoding="utf-8")
        (bundle / "machine" / "start.json").write_text(json.dumps({
            "type": "machine",
            "name": "A1 start template",
            "instantiation": "false",
            "machine_start_gcode": "M1002 real bambu start",
        }), encoding="utf-8")
        (bundle / "machine" / "common.json").write_text(json.dumps({
            "type": "machine",
            "machine_parent_setting": "preserved",
        }), encoding="utf-8")
        (bundle / "machine" / "template.json").write_text(json.dumps({
            "type": "machine",
            "instantiation": "false",
            "printer_model": "Bambu Lab A1 mini",
            "printer_variant": "0.4",
            "default_print_profile": "0.20mm Standard @BBL A1M",
            "default_filament_profile": "Bambu PLA Basic @BBL A1M",
        }), encoding="utf-8")
        for filename, compatible in (
            ("pla.json", ["Bambu Lab A1 mini 0.4 nozzle"]),
            ("pla-copy.json", ["Bambu Lab A1 mini 0.4 nozzle"]),
        ):
            (bundle / "filament" / filename).write_text(json.dumps({
                "type": "filament",
                "inherits": "fdm_filament_common",
                "compatible_printers": compatible,
            }), encoding="utf-8")
        (bundle / "filament" / "common.json").write_text(json.dumps({
            "type": "filament",
            "filament_parent_setting": "preserved",
        }), encoding="utf-8")
        (bundle / "process").mkdir()
        (bundle / "process" / "standard.json").write_text(json.dumps({
            "type": "process",
            "inherits": "fdm_process_common",
            "layer_height": "0.2",
        }), encoding="utf-8")
        (bundle / "process" / "common.json").write_text(json.dumps({
            "type": "process",
            "process_parent_setting": "preserved",
        }), encoding="utf-8")
        (self.root / "BBL.json").write_text(json.dumps({
            "machine_list": [
                {"name": "Bambu Lab A1 mini 0.4 nozzle", "sub_path": "machine/a1.json"},
                {"name": "Bambu Lab A1 mini template", "sub_path": "machine/template.json"},
                {"name": "fdm_machine_common", "sub_path": "machine/common.json"},
                {"name": "A1 start template", "sub_path": "machine/start.json"},
            ],
            "process_list": [
                {"name": "0.20mm Standard @BBL A1M", "sub_path": "process/standard.json"},
                {"name": "fdm_process_common", "sub_path": "process/common.json"},
            ],
            "filament_list": [
                {"name": "Bambu PLA Basic @BBL A1M", "sub_path": "filament/pla.json"},
                {"name": "Bambu PLA Basic @BBL A1M copy", "sub_path": "filament/pla-copy.json"},
                {"name": "fdm_filament_common", "sub_path": "filament/common.json"},
            ],
        }), encoding="utf-8")
        orca_catalog.load_official_printers.cache_clear()

    def tearDown(self):
        orca_catalog.load_official_printers.cache_clear()
        self.temp.cleanup()

    def test_loads_selectable_machine_and_disambiguates_filaments(self):
        printers = orca_catalog.load_official_printers(self.root)

        self.assertEqual(len(printers), 1)
        printer = printers[0]
        self.assertEqual(printer.name, "Bambu Lab A1 mini 0.4 nozzle")
        self.assertEqual(
            {filament.display_name for filament in printer.filaments},
            {filament.name for filament in printer.filaments},
        )
        self.assertEqual(printer.default_process, "0.20mm Standard @BBL A1M")

    def test_generates_inherited_profile_wrappers(self):
        printer = orca_catalog.load_official_printers(self.root)[0]

        manifest_profile, files = orca_catalog.official_profile_files(printer, "N1")

        self.assertEqual(manifest_profile["printer_model_id"], "N1")
        self.assertEqual(manifest_profile["quilt_source"], "official-orca")
        machine = json.loads(files["official/bambu-lab-a1-mini-0-4-nozzle/machine.json"])
        process = json.loads(files["official/bambu-lab-a1-mini-0-4-nozzle/process.json"])
        filament = json.loads(next(
            content.decode("utf-8")
            for path, content in files.items()
            if "/filaments/" in path
        ))
        self.assertEqual(machine["inherits"], "")
        self.assertEqual(machine["from"], "User")
        self.assertEqual(machine["machine_parent_setting"], "preserved")
        self.assertEqual(machine["machine_start_gcode"], "M1002 real bambu start")
        self.assertNotIn("include", machine)
        self.assertEqual(process["process_parent_setting"], "preserved")
        self.assertEqual(filament["filament_parent_setting"], "preserved")
        self.assertEqual(len(manifest_profile["filaments"]), 2)

    def test_setup_route_deduplicates_same_model_and_keeps_manual_profiles(self):
        profile_dir = self.root / "profiles"
        profile_dir.mkdir()
        manual = {
            "id": "manual",
            "printer_model_id": "N1",
            "machine_settings": "manual-machine.json",
            "process_settings": "manual-process.json",
            "filaments": {"PLA": "manual-pla.json"},
        }
        for filename in ("manual-machine.json", "manual-process.json", "manual-pla.json"):
            (profile_dir / filename).write_text("{}", encoding="utf-8")
        (profile_dir / "profiles.json").write_text(json.dumps({
            "metadata": "preserve",
            "profiles": [manual],
        }), encoding="utf-8")
        official = orca_catalog.load_official_printers(self.root)[0]
        printers = [
            {"id": 10, "name": "A1 mini one", "model": "N1", "enabled": 1},
            {"id": 11, "name": "A1 mini two", "model": "N1", "enabled": 1},
        ]
        slicer = type("Slicer", (), {"profiles_dir": profile_dir})()

        with (
            patch.object(app_module, "require_admin"),
            patch.object(app_module.db, "get_printer", side_effect=printers),
            patch.object(app_module, "load_official_printers", return_value=(official,)),
            patch.object(app_module, "OrcaSlicer", return_value=slicer),
            patch.object(app_module, "audit"),
            patch.object(app_module, "flash"),
            patch.object(app_module, "back", return_value="redirect"),
        ):
            result = app_module.admin_setup_official_orca(
                object(),
                ["10", "11"],
                [
                    f"10::{official.name}",
                    f"11::{official.name}",
                ],
            )

        self.assertEqual(result, "redirect")
        self.assertEqual(list(app_module.load_profiles(profile_dir)), [
            "manual",
            orca_catalog.official_profile_id(official),
        ])
        saved = json.loads((profile_dir / "profiles.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["metadata"], "preserve")


if __name__ == "__main__":
    unittest.main()


class SlugCollisionTest(unittest.TestCase):
    def test_plus_variants_get_distinct_files(self):
        from quilt3d.orca_catalog import OfficialFilament, OfficialPrinter, official_profile_files
        printer = OfficialPrinter(
            name="Bambu Lab A1 mini 0.4 nozzle", model="Bambu Lab A1 mini", variant="0.4",
            default_process="p", default_filament="Bambu PLA Silk @BBL A1M",
            machine_preset={"type": "machine", "name": "m"},
            process_preset={"type": "process", "name": "p", "compatible_printers": ["x"]},
            filaments=(
                OfficialFilament("Bambu PLA Silk @BBL A1M", "Bambu PLA Silk",
                                 {"type": "filament", "name": "a", "compatible_printers": ["x"]}),
                OfficialFilament("Bambu PLA Silk+ @BBL A1M", "Bambu PLA Silk+",
                                 {"type": "filament", "name": "b"}),
            ),
        )
        manifest, files = official_profile_files(printer, "N1")
        paths = manifest["filaments"]
        self.assertNotEqual(paths["Bambu PLA Silk"], paths["Bambu PLA Silk+"])
        self.assertEqual(len(files), 4)
        self.assertEqual(json.loads(files[paths["Bambu PLA Silk"]])["compatible_printers"], [])
