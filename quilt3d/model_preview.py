"""Bounded mesh extraction for the in-browser slicer preview."""

import zipfile
from pathlib import Path

import numpy as np
import trimesh

MAX_PREVIEW_FACES = 30_000


class ModelPreviewError(ValueError):
    pass


def preview_mesh(path: Path) -> dict:
    try:
        loaded = trimesh.load(
            path,
            file_type=path.suffix.lstrip(".").lower(),
            force="scene",
            process=False,
        )
        mesh = loaded.to_geometry() if isinstance(loaded, trimesh.Scene) else loaded
    except (OSError, ValueError, TypeError, KeyError, IndexError, zipfile.BadZipFile) as e:
        raise ModelPreviewError(f"Could not read this model for preview: {e}") from e

    if not isinstance(mesh, trimesh.Trimesh) or mesh.is_empty or not len(mesh.faces):
        raise ModelPreviewError("This file contains no previewable triangle mesh")
    if not np.isfinite(mesh.bounds).all():
        raise ModelPreviewError("Model geometry contains invalid coordinates")

    face_count = len(mesh.faces)
    simplified = face_count > MAX_PREVIEW_FACES
    if simplified:
        try:
            mesh.merge_vertices()
            mesh = mesh.simplify_quadric_decimation(face_count=MAX_PREVIEW_FACES)
        except (ImportError, ValueError, RuntimeError) as e:
            raise ModelPreviewError(f"Could not simplify this model for preview: {e}") from e
        if mesh.is_empty or not len(mesh.faces):
            raise ModelPreviewError("Could not simplify this model for preview")

    vertices = np.asarray(mesh.vertices[mesh.faces], dtype=np.float32)
    if not np.isfinite(vertices).all():
        raise ModelPreviewError("Model geometry contains invalid coordinates")
    return {
        "triangles": np.round(vertices.reshape((-1, 3)), 3).tolist(),
        "bounds": np.round(mesh.bounds, 3).tolist(),
        "face_count": len(mesh.faces),
        "source_face_count": face_count,
        "simplified": simplified,
    }
