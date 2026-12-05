import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from quilt3d.slicer import OrcaSlicer, ProfileError, SlicingError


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

    def tearDown(self):
        self.temp.cleanup()

    def test_runs_arranged_slice_with_validated_settings(self):
        output = self.root / "output" / "plate.gcode.3mf"

        def fake_run(command, **kwargs):
            output.write_bytes(b"sliced")
            return subprocess.CompletedProcess(command, 0)

        with patch("quilt3d.slicer.subprocess.run", side_effect=fake_run) as run:
            result = self.slicer.slice(
                self.source, output, "p1s-pla", "PLA",
                {"layer_height": 0.2, "enable_support": True},
            )

        command = run.call_args.args[0]
        self.assertIn("--arrange", command)
        self.assertIn("--slice", command)
        self.assertIn("--layer-height=0.2", command)
        self.assertIn("--enable-support=1", command)
        self.assertIs(run.call_args.kwargs["stdin"], subprocess.DEVNULL)
        self.assertTrue(result.output.is_file())

    def test_quantity_repeats_model_input_for_orca_arrangement(self):
        output = self.root / "output" / "plate.gcode.3mf"
        command = self.slicer.command(
            self.source, output, self.slicer.profiles()["p1s-pla"], "PLA", quantity=3
        )
        self.assertEqual(command[1:4], [str(self.source)] * 3)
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

    def test_failed_slice_removes_partial_output(self):
        output = self.root / "plate.gcode.3mf"

        def fake_run(command, **kwargs):
            output.write_bytes(b"partial")
            return subprocess.CompletedProcess(command, 1)

        with patch("quilt3d.slicer.subprocess.run", side_effect=fake_run):
            with self.assertRaisesRegex(SlicingError, "status 1"):
                self.slicer.slice(self.source, output, "p1s-pla", "PLA")
        self.assertFalse(output.exists())


if __name__ == "__main__":
    unittest.main()
