import importlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

from fastapi import HTTPException
from starlette.datastructures import UploadFile

from quilt3d import threemf
from quilt3d.slicer import OrcaProfile

app = importlib.import_module("quilt3d.app")


class SliceApiTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.source = Path(self.temp.name) / "model.stl"
        self.profile = OrcaProfile(
            id="p1s-pla",
            printer_model_id="C12",
            machine_settings=self.source,
            process_settings=self.source,
            filaments={"PLA": self.source},
        )

    def tearDown(self):
        self.temp.cleanup()

    def test_submit_model_persists_validated_quantity_and_settings(self):
        request = object()
        upload = UploadFile(filename="part.stl", file=io.BytesIO(b"model"))
        with (
            patch.object(app, "_require_print_access", return_value=None),
            patch.object(app, "_orca_profile_options", return_value=[{"id": "p1s-pla"}]),
            patch.object(app, "is_admin", return_value=False),
            patch.object(app, "_save_upload", return_value=self.source),
            patch.object(app, "OrcaSlicer") as slicer_type,
            patch.object(app.db, "create_slice_task") as create_task,
            patch.object(app.slice_tasks, "wake") as wake,
        ):
            slicer_type.return_value.profiles.return_value = {"p1s-pla": self.profile}
            result = app.api_create_slice_job(
                request, upload, "Phone stand", "p1s-pla", "PLA", 3,
                '{"layer_height": 0.2}', "0",
            )

        task = create_task.call_args.args[0]
        self.assertEqual(task["quantity"], 3)
        self.assertEqual(task["settings"], '{"layer_height": 0.2}')
        self.assertEqual(task["source_name"], "part.stl")
        self.assertEqual(task["download_gcode"], 0)
        self.assertEqual(result["slice_job_id"], task["id"])
        slicer_type.return_value.command.assert_called_once()
        wake.assert_called_once()

    def test_non_admin_cannot_request_gcode_download(self):
        upload = UploadFile(filename="part.stl", file=io.BytesIO(b"model"))
        with (
            patch.object(app, "_require_print_access", return_value=None),
            patch.object(app, "is_admin", return_value=False),
        ):
            with self.assertRaises(HTTPException) as raised:
                app.api_create_slice_job(
                    object(), upload, "", "p1s-pla", "PLA", 1, "{}", "1"
                )

        self.assertEqual(raised.exception.status_code, 403)

    def test_admin_can_create_download_only_slice_task(self):
        upload = UploadFile(filename="part.stl", file=io.BytesIO(b"model"))
        with (
            patch.object(app, "_require_print_access", return_value=None),
            patch.object(app, "_orca_profile_options", return_value=[{"id": "p1s-pla"}]),
            patch.object(app, "is_admin", return_value=True),
            patch.object(app, "_save_upload", return_value=self.source),
            patch.object(app, "OrcaSlicer") as slicer_type,
            patch.object(app.db, "create_slice_task") as create_task,
            patch.object(app.slice_tasks, "wake"),
        ):
            slicer_type.return_value.profiles.return_value = {"p1s-pla": self.profile}
            app.api_create_slice_job(
                object(), upload, "", "p1s-pla", "PLA", 1, "{}", "1"
            )

        self.assertEqual(create_task.call_args.args[0]["download_gcode"], 1)

    def test_download_only_slice_completion_does_not_queue_job(self):
        with (
            patch.object(app.db, "update_slice_task") as update_task,
            patch.object(app, "_queue_sliced_file") as queue_file,
        ):
            result = app._enqueue_sliced_result(
                self.source, {"id": "slice-task", "download_gcode": 1}
            )

        self.assertEqual(result, {})
        update_task.assert_called_once_with(
            "slice-task",
            status="completed",
            result_job_ids="[]",
            result_token="",
            error="",
        )
        queue_file.assert_not_called()

    def test_download_endpoint_requires_admin(self):
        with (
            patch.object(app, "is_admin", return_value=False),
            patch.object(app.db, "get_slice_task") as get_task,
        ):
            with self.assertRaises(HTTPException) as raised:
                app.api_download_slice_job(object(), "slice-task")

        self.assertEqual(raised.exception.status_code, 403)
        get_task.assert_not_called()

    def test_download_endpoint_returns_sliced_file_as_attachment(self):
        task_id = "slice-task"
        output = Path(self.temp.name) / f"{task_id}.gcode.3mf"
        output.write_bytes(b"gcode")
        task = {
            "id": task_id,
            "download_gcode": 1,
            "status": "completed",
            "source_name": "benchy.stl",
        }
        with (
            patch.object(app, "is_admin", return_value=True),
            patch.object(app.db, "get_slice_task", return_value=task),
            patch.object(app, "UPLOAD_DIR", Path(self.temp.name)),
        ):
            response = app.api_download_slice_job(object(), task_id)

        self.assertEqual(response.path, output)
        self.assertIn('filename="benchy.gcode.3mf"', response.headers["content-disposition"])

    def test_model_preview_returns_mesh_and_selected_printer_bed(self):
        request = object()
        upload = UploadFile(filename="part.stl", file=io.BytesIO(b"mesh"))
        bed = [[0, 0], [200, 0], [200, 200], [0, 200]]
        preview = {"triangles": [[0, 0, 0]], "bounds": [[0, 0, 0], [1, 1, 1]]}
        with (
            patch.object(app, "_require_print_access"),
            patch.object(app, "_orca_profile_options", return_value=[{"id": "p1s-pla", "bed": bed}]),
            patch.object(app.model_preview, "preview_mesh", return_value=preview),
            patch.object(app, "UPLOAD_DIR", Path(self.temp.name)),
        ):
            result = app.api_model_preview(request, upload, "p1s-pla")

        self.assertEqual(result, {**preview, "bed": bed})
        self.assertEqual(list(Path(self.temp.name).glob(".preview-*")), [])

    def test_profile_bed_shape_reads_orca_machine_profile(self):
        machine = Path(self.temp.name) / "machine.json"
        machine.write_text(
            json.dumps({"printable_area": ["0x0", "180x0", "180x180", "0x180"]}),
            encoding="utf-8",
        )
        profile = OrcaProfile(
            id="p1s-pla",
            printer_model_id="C12",
            machine_settings=machine,
            process_settings=self.source,
            filaments={"PLA": self.source},
        )

        self.assertEqual(
            app._orca_bed_shape(profile),
            [[0, 0], [180, 0], [180, 180], [0, 180]],
        )

    def test_profile_bed_shape_rejects_non_finite_string_coordinates(self):
        machine = Path(self.temp.name) / "machine.json"
        machine.write_text(
            json.dumps({"printable_area": ["9" * 400 + "x0", "180x0", "180x180", "0x180"]}),
            encoding="utf-8",
        )
        profile = OrcaProfile(
            id="p1s-pla",
            printer_model_id="C12",
            machine_settings=machine,
            process_settings=self.source,
            filaments={"PLA": self.source},
        )

        with self.assertRaises(app.ProfileError):
            app._orca_bed_shape(profile)

    def test_submit_rejects_quantity_above_limit(self):
        request = object()
        upload = UploadFile(filename="part.stl", file=io.BytesIO(b"model"))
        with patch.object(app, "_require_print_access", return_value=None):
            with self.assertRaises(HTTPException) as raised:
                app.api_create_slice_job(
                    request, upload, "", "p1s-pla", "PLA", 101, "{}", "0"
                )
        self.assertEqual(raised.exception.status_code, 400)

    def test_sliced_plates_and_task_completion_commit_together(self):
        connection = MagicMock()
        plate = threemf.Plate(index=1, printer_model="C12", est_seconds=120)

        @contextmanager
        def transaction():
            yield connection

        with (
            patch.object(app.threemf, "parse", return_value=[plate]),
            patch.object(app.db, "tx", side_effect=transaction),
            patch.object(app.db, "add_jobs", return_value=[42]) as add_jobs,
            patch.object(app.db, "update_slice_task") as complete_task,
            patch.object(app.db, "get_job", return_value={"id": 42}),
            patch.object(app.manager, "job_view", return_value={"id": 42}),
            patch.object(app.manager, "poke"),
        ):
            result = app._queue_sliced_file(
                self.source, "part.stl", "Uploader", None, None,
                draft=True, complete_slice_task="slice-task",
            )

        self.assertEqual(result["job_ids"], [42])
        self.assertEqual(add_jobs.call_args.kwargs["conn"], connection)
        self.assertEqual(complete_task.call_args.args[0], "slice-task")
        self.assertEqual(complete_task.call_args.kwargs["conn"], connection)
        self.assertEqual(complete_task.call_args.kwargs["result_job_ids"], "[42]")

    def test_admin_saves_runtime_override_manifest_and_uploaded_profiles(self):
        profile_dir = Path(self.temp.name) / "profiles"
        manifest = {
            "profiles": [{
                "id": "p1s-pla",
                "printer_model_id": "C12",
                "machine_settings": "machine.json",
                "process_settings": "process.json",
                "filaments": {"PLA": "pla.json"},
            }]
        }
        uploads = [
            UploadFile(filename=name, file=io.BytesIO(b"{}"))
            for name in ("machine.json", "process.json", "pla.json")
        ]
        with (
            patch.object(app, "require_admin"),
            patch.object(app.db, "set_setting") as set_setting,
            patch.object(app.db, "clear_setting"),
            patch.object(app, "audit"),
            patch.object(app, "flash"),
            patch.object(app, "back", return_value="redirect"),
        ):
            result = app.admin_save_orca(
                object(), sys.executable, str(profile_dir), json.dumps(manifest), uploads
            )

        self.assertEqual(result, "redirect")
        self.assertEqual(
            set_setting.call_args_list[0].args,
            ("orca_slicer", str(Path(sys.executable).resolve())),
        )
        self.assertEqual(
            set_setting.call_args_list[1].args,
            ("orca_profiles_dir", str(profile_dir.resolve())),
        )
        self.assertEqual(list(app.load_profiles(profile_dir)), ["p1s-pla"])

    def test_admin_access_settings_save_does_not_change_signup_defaults(self):
        with (
            patch.object(app, "require_admin"),
            patch.object(app.db, "list_printers") as list_printers,
            patch.object(app.db, "set_setting") as set_setting,
            patch.object(app, "audit"),
            patch.object(app, "flash"),
            patch.object(app, "back", return_value="redirect"),
        ):
            result = app.admin_save_settings(
                object(),
                require_login_to_print="1",
                cancelled_job_limits="exclude",
                settings_section="access",
            )

        self.assertEqual(result, "redirect")
        list_printers.assert_not_called()
        self.assertEqual(
            [call.args[0] for call in set_setting.call_args_list],
            ["require_login_to_print", "users_cancel_own_only", "cancelled_job_limits"],
        )

    def test_admin_registration_settings_save_does_not_change_access_rules(self):
        with (
            patch.object(app, "require_admin"),
            patch.object(app.db, "list_printers", return_value=[{"id": 7}]),
            patch.object(app.db, "set_setting") as set_setting,
            patch.object(app, "audit"),
            patch.object(app, "flash"),
            patch.object(app, "back", return_value="redirect"),
        ):
            result = app.admin_save_settings(
                object(),
                self_registration_enabled="1",
                registration_default_printer_ids=[7],
                settings_section="registration",
            )

        self.assertEqual(result, "redirect")
        self.assertEqual(
            [call.args[0] for call in set_setting.call_args_list],
            [
                "self_registration_enabled",
                "registration_default_can_print",
                "registration_default_printer_ids",
            ],
        )


if __name__ == "__main__":
    unittest.main()
