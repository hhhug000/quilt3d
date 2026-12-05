import tempfile
import unittest
from pathlib import Path

import numpy as np
import trimesh

from quilt3d.model_preview import ModelPreviewError, preview_mesh


class ModelPreviewTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_preview_reads_stl_mesh_bounds_and_triangles(self):
        path = self.root / "box.stl"
        path.write_bytes(trimesh.creation.box().export(file_type="stl"))

        result = preview_mesh(path)

        self.assertEqual(len(result["triangles"]), 36)
        self.assertEqual(result["bounds"], [[-0.5, -0.5, -0.5], [0.5, 0.5, 0.5]])
        self.assertEqual(result["face_count"], 12)
        self.assertFalse(result["simplified"])

    def test_preview_reads_3mf_scene(self):
        path = self.root / "box.3mf"
        path.write_bytes(trimesh.creation.box().export(file_type="3mf"))

        result = preview_mesh(path)

        self.assertEqual(len(result["triangles"]), 36)
        self.assertEqual(result["bounds"], [[-0.5, -0.5, -0.5], [0.5, 0.5, 0.5]])

    def test_large_preview_keeps_a_closed_mesh_when_simplified(self):
        source = trimesh.creation.icosphere(subdivisions=5)
        path = self.root / "sphere.stl"
        path.write_bytes(source.export(file_type="stl"))

        result = preview_mesh(path)
        triangles = np.asarray(result["triangles"]).reshape((-1, 3, 3))
        preview = trimesh.Trimesh(
            vertices=triangles.reshape((-1, 3)),
            faces=np.arange(len(triangles) * 3).reshape((-1, 3)),
            process=True,
        )

        self.assertTrue(result["simplified"])
        self.assertEqual(result["source_face_count"], len(source.faces))
        self.assertEqual(result["face_count"], len(preview.faces))
        self.assertLess(result["face_count"], result["source_face_count"])
        self.assertTrue(preview.is_watertight)

    def test_preview_rejects_invalid_mesh(self):
        path = self.root / "broken.stl"
        path.write_bytes(b"not an stl")

        with self.assertRaises(ModelPreviewError):
            preview_mesh(path)


if __name__ == "__main__":
    unittest.main()
