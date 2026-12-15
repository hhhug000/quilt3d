import contextlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from quilt3d.slicer import OrcaSlicer, ProfileError, SlicingError



@contextlib.contextmanager
def patch_run(side_effect=None):
    """Stand in for the Popen-based Orca launch; yields a mock recording (command, **kwargs)."""
    run = MagicMock(side_effect=side_effect)

    def popen(command, **kwargs):
        result = run(command, **kwargs)
        process = MagicMock()
        process.pid = 0
        process.wait.return_value = getattr(result, "returncode", 0)
        return process

    with patch("quilt3d.slicer.subprocess.Popen", side_effect=popen), \
            patch("quilt3d.slicer._kill_group"):
        yield run

class OrcaSlicerTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.source = self.root / "sample model.stl"
        self.source.write_bytes(b"stl")
        for name in ("machine.json", "process.json", "pla.json"):
            (self.root / name).write_text("{}", encoding="utf-8")
        (self.root / "profiles.json").write_text(json.dumps({
            "profiles": [{
                "id": "p1s-pla",
                "printer_model_id": "C12",
                "machine_settings": "machine.json",
                "process_settings": "process.json",
                "filaments": {"PLA": "pla.json"},
            }]
        }), encoding="utf-8")
        self.slicer = OrcaSlicer(sys.executable, self.root)
        self.slicer.datadir = self.root / "orca-config"

    def tearDown(self):
        self.temp.cleanup()

    def test_runs_arranged_slice_with_validated_settings(self):
        output = self.root / "output" / "plate.gcode.3mf"
        system_dir = self.slicer.datadir / "system"
        system_dir.mkdir(parents=True)
        (system_dir / "BBL.opc").write_bytes(b"system profiles")

        def fake_run(command, **kwargs):
            datadir = Path(command[command.index("--datadir") + 1])
            settings_files = command[command.index("--load-settings") + 1].split(";")
            filament_file = command[command.index("--load-filaments") + 1]
            settings_presets = [json.loads(Path(path).read_text()) for path in settings_files]
            self.assertEqual(
                [(preset["type"], preset["from"]) for preset in settings_presets],
                [("process", "User"), ("machine", "User")],
            )
            self.assertTrue(all(Path(path).is_relative_to(datadir) for path in settings_files))
            self.assertTrue(Path(filament_file).is_relative_to(datadir))
            self.assertEqual(
                (datadir / "system" / "BBL.opc").read_bytes(),
                b"system profiles",
            )
            self.assertTrue(
                (datadir / "user" / "default" / "process" / "process.json").is_file()
            )
            filament_preset = json.loads(Path(filament_file).read_text())
            self.assertEqual(
                (filament_preset["type"], filament_preset["from"]),
                ("filament", "User"),
            )
            output.write_bytes(b"sliced")
            return subprocess.CompletedProcess(command, 0)

        with patch_run(fake_run) as run:
            result = self.slicer.slice(
                self.source, output, "p1s-pla", "PLA",
                {"layer_height": 0.2, "enable_support": True},
            )

        command = run.call_args.args[0]
        self.assertIn("--arrange", command)
        self.assertIn("--slice", command)
        datadir_option = command.index("--datadir")
        self.assertNotEqual(command[datadir_option + 1], str(self.slicer.datadir))
        self.assertIn("--layer-height=0.2", command)
        self.assertIn("--enable-support=1", command)
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(
            all(
                (self.slicer.datadir / name).is_dir()
                for name in ("system", "user", "ota")
            )
        )
        self.assertEqual(json.loads((self.root / "process.json").read_text()), {})
        self.assertTrue(result.output.is_file())

    def test_relative_extrusion_copy_adds_layer_reset_without_modifying_source(self):
        machine = {
            "type": "machine",
            "from": "User",
            "use_relative_e_distances": "1",
            "gcode_flavor": "marlin",
            "layer_change_gcode": "; preserve this script",
        }
        (self.root / "machine.json").write_text(json.dumps(machine), encoding="utf-8")
        output = self.root / "relative.3mf"

        def fake_run(command, **kwargs):
            settings_files = command[command.index("--load-settings") + 1].split(";")
            prepared_machine = json.loads(Path(settings_files[1]).read_text())
            self.assertEqual(
                prepared_machine["layer_change_gcode"],
                "G92 E0\n; preserve this script",
            )
            output.write_bytes(b"sliced")
            return subprocess.CompletedProcess(command, 0)

        with patch_run(fake_run):
            self.slicer.slice(self.source, output, "p1s-pla", "PLA")

        self.assertEqual(json.loads((self.root / "machine.json").read_text()), machine)

    def test_relative_extrusion_copy_does_not_assume_missing_gcode_flavor(self):
        machine = {
            "type": "machine",
            "from": "User",
            "use_relative_e_distances": "1",
            "layer_change_gcode": "; preserve this script",
        }
        (self.root / "machine.json").write_text(json.dumps(machine), encoding="utf-8")
        output = self.root / "unknown-flavor.3mf"

        def fake_run(command, **kwargs):
            settings_files = command[command.index("--load-settings") + 1].split(";")
            prepared_machine = json.loads(Path(settings_files[1]).read_text())
            self.assertEqual(
                prepared_machine["layer_change_gcode"],
                "; preserve this script",
            )
            output.write_bytes(b"sliced")
            return subprocess.CompletedProcess(command, 0)

        with patch_run(fake_run):
            self.slicer.slice(self.source, output, "p1s-pla", "PLA")

        self.assertEqual(json.loads((self.root / "machine.json").read_text()), machine)

    def test_rejects_profile_type_that_conflicts_with_manifest_role(self):
        (self.root / "process.json").write_text('{"type":"machine"}', encoding="utf-8")
        output = self.root / "output.3mf"

        with patch_run() as run:
            with self.assertRaisesRegex(ProfileError, "expected 'process'"):
                self.slicer.slice(self.source, output, "p1s-pla", "PLA")

        run.assert_not_called()

    def test_command_applies_rotation_and_common_settings(self):
        output = self.root / "plate.gcode.3mf"
        command = self.slicer.command(
            self.source,
            output,
            self.slicer.profiles()["p1s-pla"],
            "PLA",
            {
                "rotation_x": 90,
                "rotation_y": -90,
                "rotation_z": 180,
                "initial_layer_print_height": 0.2,
                "sparse_infill_pattern": "gyroid",
                "support_type": "tree(auto)",
                "brim_width": 5,
                "outer_wall_speed": 100,
            },
        )

        self.assertIn("--rotate-x=90", command)
        self.assertIn("--rotate-y=-90", command)
        self.assertIn("--rotate=180", command)
        self.assertIn("--initial-layer-print-height=0.2", command)
        self.assertIn("--sparse-infill-pattern=gyroid", command)
        self.assertIn("--support-type=tree(auto)", command)
        self.assertIn("--brim-width=5", command)
        self.assertIn("--outer-wall-speed=100", command)
        self.assertIn("--curr-bed-type=Textured PEI Plate", command)

    def test_command_applies_selected_build_plate(self):
        output = self.root / "plate.gcode.3mf"
        command = self.slicer.command(
            self.source,
            output,
            self.slicer.profiles()["p1s-pla"],
            "PLA",
            {"curr_bed_type": "Cool Plate"},
        )

        self.assertIn("--curr-bed-type=Cool Plate", command)
        self.assertNotIn("--curr-bed-type=Textured PEI Plate", command)

    def test_quantity_repeats_model_input_for_orca_arrangement(self):
        output = self.root / "output" / "plate.gcode.3mf"
        command = self.slicer.command(
            self.source, output, self.slicer.profiles()["p1s-pla"], "PLA", quantity=3
        )
        input_index = command.index(str(self.source))
        self.assertEqual(command[input_index : input_index + 3], [str(self.source)] * 3)
        self.assertEqual(command[command.index("--slice") + 1], "0")

    def test_quantity_must_be_within_supported_range(self):
        output = self.root / "plate.gcode.3mf"
        profile = self.slicer.profiles()["p1s-pla"]
        for quantity in (0, 101, True, 1.5):
            with self.subTest(quantity=quantity), self.assertRaises(SlicingError):
                self.slicer.command(self.source, output, profile, "PLA", quantity=quantity)

    def test_rejects_profile_paths_outside_profile_directory(self):
        manifest = json.loads((self.root / "profiles.json").read_text(encoding="utf-8"))
        manifest["profiles"][0]["machine_settings"] = "../outside.json"
        (self.root / "profiles.json").write_text(json.dumps(manifest), encoding="utf-8")

        with self.assertRaises(ProfileError):
            self.slicer.profiles()

    def test_rejects_unsupported_or_out_of_range_settings(self):
        output = self.root / "plate.gcode.3mf"

        with self.assertRaises(SlicingError):
            self.slicer.slice(self.source, output, "p1s-pla", "PLA", {"unknown": "value"})
        with self.assertRaises(SlicingError):
            self.slicer.slice(self.source, output, "p1s-pla", "PLA", {"layer_height": 9})
        with self.assertRaises(SlicingError):
            self.slicer.slice(self.source, output, "p1s-pla", "PLA", {"support_type": "invalid"})
        with self.assertRaises(SlicingError):
            self.slicer.slice(self.source, output, "p1s-pla", "PLA", {"rotation_z": 361})
        with self.assertRaises(SlicingError):
            self.slicer.slice(
                self.source,
                output,
                "p1s-pla",
                "PLA",
                {"curr_bed_type": "Unrecognized plate"},
            )

    def test_failed_slice_removes_partial_output(self):
        output = self.root / "plate.gcode.3mf"

        def fake_run(command, **kwargs):
            output.write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 1)

        with patch_run(fake_run):
            with self.assertRaisesRegex(SlicingError, "status 1"):
                self.slicer.slice(self.source, output, "p1s-pla", "PLA")
        self.assertFalse(output.exists())

    def test_timeout_kills_whole_process_group(self):
        script = self.root / "fake-orca.sh"
        script.write_text("#!/bin/sh\nsleep 30 &\necho $! > child.pid\nwait\n")
        script.chmod(0o755)
        slicer = OrcaSlicer(str(script), self.root, timeout=1)
        output = self.root / "timeout.3mf"
        with self.assertRaisesRegex(SlicingError, "time limit"):
            slicer.slice(self.source, output, "p1s-pla", "PLA")
        import os, time
        pid = int((self.root / "child.pid").read_text())
        time.sleep(0.2)
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)


if __name__ == "__main__":
    unittest.main()
