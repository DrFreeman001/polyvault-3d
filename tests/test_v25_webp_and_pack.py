"""Tests for v2.5 WebP thumbnails, 4-angle hover sprite, single-pass rasterizer, and product visual pack."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path
from unittest.mock import patch

import numpy as np
import trimesh
from PIL import Image

from backend.parsers import ParsedModel, parse_3d_file
from backend.thumbnails import (
    generate_hover_sprite_webp,
    generate_model_thumbnail,
    render_multiview_sheet_png,
)
from backend.turntable_pack import export_product_visual_pack


def _make_torus_parsed(tmp_path: Path) -> ParsedModel:
    stl_path = tmp_path / "gear_torus.stl"
    trimesh.creation.torus(major_radius=22.0, minor_radius=6.5).export(stl_path)
    return parse_3d_file(stl_path)


def test_webp_thumbnail_smaller_than_png(tmp_path: Path) -> None:
    parsed = _make_torus_parsed(tmp_path)
    png_path = generate_model_thumbnail(parsed, tmp_path / "thumb.png", size=512)
    webp_path = generate_model_thumbnail(parsed, tmp_path / "thumb.webp", size=512)

    assert png_path.is_file()
    assert webp_path.is_file()

    with Image.open(webp_path) as img:
        assert img.format == "WEBP"
        assert img.size == (512, 512)
        arr = np.asarray(img.convert("RGB"), dtype=np.float32)
        assert float(np.std(arr)) > 12.0

    assert webp_path.stat().st_size < png_path.stat().st_size


def test_multiview_sheet_extracts_triangles_once(tmp_path: Path) -> None:
    parsed = _make_torus_parsed(tmp_path)
    with patch("backend.thumbnails._extract_scene_triangles", wraps=__import__("backend.thumbnails", fromlist=["_extract_scene_triangles"])._extract_scene_triangles) as spy:
        png_bytes = render_multiview_sheet_png(parsed, size=256)
        assert spy.call_count == 1
        assert len(png_bytes) > 500


def test_generate_hover_sprite_webp_mesh_and_fallbacks(tmp_path: Path) -> None:
    # 1. Mesh hover sprite: 1024x256
    parsed = _make_torus_parsed(tmp_path)
    sprite_path = generate_hover_sprite_webp(parsed, tmp_path / "hover.webp", tile_size=256)
    assert sprite_path.is_file()
    with Image.open(sprite_path) as img:
        assert img.format == "WEBP"
        assert img.size == (1024, 256)
        arr = np.asarray(img.convert("RGB"), dtype=np.float32)
        assert float(np.std(arr)) > 12.0

    # 2. Point cloud fallback
    rng = np.random.default_rng(11)
    pts = rng.uniform(-10.0, 10.0, size=(300, 3)).astype(np.float32)
    parsed_pc = ParsedModel(ext=".xyz", family="point_cloud", is_point_cloud=True, point_cloud={"positions": pts, "colors": None})
    pc_sprite = generate_hover_sprite_webp(parsed_pc, tmp_path / "hover_pc.webp", tile_size=128)
    with Image.open(pc_sprite) as img:
        assert img.format == "WEBP"
        assert img.size == (512, 128)

    # 3. Vector card fallback
    parsed_scad = ParsedModel(ext=".scad", family="cad_brep", extra_meta={"parameters": {"r": "10"}})
    scad_sprite = generate_hover_sprite_webp(parsed_scad, tmp_path / "hover_scad.webp", tile_size=128)
    with Image.open(scad_sprite) as img:
        assert img.format == "WEBP"
        assert img.size == (512, 128)


def test_export_product_visual_pack(tmp_path: Path) -> None:
    parsed = _make_torus_parsed(tmp_path)
    out_dir = tmp_path / "pack_out"
    record = {
        "filename": "gear_torus.stl",
        "ext": ".stl",
        "path": "C:/private/should_not_leak/gear_torus.stl",
        "drive": "C:",
    }

    result = export_product_visual_pack(parsed, record, out_dir, frames=12, size=256)

    assert result["ok"] is True
    assert result["frames"] == 12
    assert Path(result["output_dir"]) == out_dir

    hero_webp = Path(result["hero_path"])
    quad_webp = Path(result["quad_path"])
    turntable_webp = Path(result["turntable_path"])
    zip_path = Path(result["zip_path"])

    assert hero_webp.is_file()
    assert (out_dir / "hero_iso.png").is_file()
    assert quad_webp.is_file()
    assert turntable_webp.is_file()
    assert zip_path.is_file()

    # Verify animated WebP turntable has 12 frames
    with Image.open(turntable_webp) as anim:
        assert anim.format == "WEBP"
        assert getattr(anim, "is_animated", False) is True
        assert getattr(anim, "n_frames", 1) == 12
        assert anim.size == (256, 256)

    # Verify product_spec.json has only clean non-private metadata
    spec_data = json.loads((out_dir / "product_spec.json").read_text(encoding="utf-8"))
    assert set(spec_data.keys()) == {
        "filename",
        "ext",
        "dimensions_mm",
        "volume_cm3",
        "area_cm2",
        "face_count",
        "is_watertight",
    }
    assert spec_data["filename"] == "gear_torus.stl"
    assert spec_data["ext"] == ".stl"
    assert len(spec_data["dimensions_mm"]) == 3
    assert spec_data["face_count"] > 0

    # Verify ZIP contains all 5 expected files
    with zipfile.ZipFile(zip_path, "r") as zf:
        names = set(zf.namelist())
        assert names == {
            "hero_iso.webp",
            "hero_iso.png",
            "quad_views.webp",
            "turntable_360.webp",
            "product_spec.json",
        }
        assert zf.testzip() is None
