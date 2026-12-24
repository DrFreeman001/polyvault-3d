"""TDD tests for backend.thumbnails studio renderer."""

from __future__ import annotations

import io
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image

from backend.parsers import ParsedModel, parse_3d_file
from backend.thumbnails import generate_model_thumbnail


def _assert_valid_studio_png(path: Path, expected_size: int = 512) -> None:
    assert path.is_file()
    img = Image.open(path)
    assert img.size == (expected_size, expected_size)
    arr = np.asarray(img.convert("RGB"), dtype=np.float32)
    assert float(np.std(arr)) > 12.0


def test_thumbnail_mesh_pointcloud_embedded_and_fallback(tmp_path: Path) -> None:
    # 1. Mesh thumbnail (.stl)
    stl_path = tmp_path / "torus.stl"
    trimesh.creation.torus(major_radius=20.0, minor_radius=6.0).export(stl_path)
    parsed_stl = parse_3d_file(stl_path)
    out_stl = generate_model_thumbnail(parsed_stl, tmp_path / "torus.png", size=512)
    _assert_valid_studio_png(out_stl, 512)

    # 2. Point cloud thumbnail (.xyz)
    rng = np.random.default_rng(7)
    angles = rng.uniform(0, 2 * np.pi, 800)
    z = rng.uniform(0, 40, 800)
    r = 12 + 4 * np.sin(z * 0.2)
    lines = [f"{r[i]*np.cos(angles[i]):.2f} {r[i]*np.sin(angles[i]):.2f} {z[i]:.2f}" for i in range(800)]
    xyz_path = tmp_path / "vase.xyz"
    xyz_path.write_text("\n".join(lines), encoding="utf-8")
    parsed_xyz = parse_3d_file(xyz_path)
    out_xyz = generate_model_thumbnail(parsed_xyz, tmp_path / "vase.png", size=512)
    _assert_valid_studio_png(out_xyz, 512)

    # 3. Embedded thumbnail compositing (.blend style)
    buf = io.BytesIO()
    grad = np.zeros((64, 64, 3), dtype=np.uint8)
    grad[:, :, 0] = np.linspace(30, 240, 64, dtype=np.uint8)
    grad[:, :, 2] = np.linspace(220, 40, 64, dtype=np.uint8)
    Image.fromarray(grad).save(buf, format="PNG")
    parsed_emb = ParsedModel(ext=".blend", family="dcc_game", embedded_thumb_png=buf.getvalue())
    out_emb = generate_model_thumbnail(parsed_emb, tmp_path / "blend.png", size=512)
    _assert_valid_studio_png(out_emb, 512)

    # 4. Studio vector card fallback (.scad)
    parsed_scad = ParsedModel(
        ext=".scad",
        family="cad_brep",
        extra_meta={"parameters": {"wall": "2.4", "width": "80"}, "modules": ["box"]},
    )
    out_scad = generate_model_thumbnail(parsed_scad, tmp_path / "scad.png", size=512)
    _assert_valid_studio_png(out_scad, 512)
