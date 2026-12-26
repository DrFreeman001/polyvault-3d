"""Unit & integration tests for PolyVault 3D v2.5.1 NVMe & Multi-Core Turbo 3D Indexing."""

from __future__ import annotations

import io
import math
import struct
import time
import zipfile
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image

from backend.archive_vfs import batch_extract_archive_members
from backend.database import LibraryDatabase
from backend.parsers import parse_3d_bytes, parse_3d_file
from backend.scanner import ScanManager
from backend.thumbnails import generate_model_thumbnail


def _make_png_bytes(size: int = 32, rgb: tuple[int, int, int] = (40, 180, 240)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (size, size), rgb).save(buf, format="PNG")
    return buf.getvalue()


def test_binary_stl_zero_copy_fast_path_accuracy_and_thumbnail(tmp_path: Path) -> None:
    box = trimesh.creation.box(extents=(40.0, 25.0, 10.0))
    stl_path = tmp_path / "bracket_40x25x10.stl"
    box.export(stl_path)

    full = parse_3d_file(stl_path, bulk_scan=False)
    fast = parse_3d_file(stl_path, cache_glb_path=None, bulk_scan=True)

    assert fast.can_render_3d is True
    assert fast.scene is None  # zero trimesh.Scene allocated on bulk fast-path
    assert fast.preview_tris is not None and len(fast.preview_tris) == len(box.faces)
    assert fast.face_count == full.face_count
    assert math.isclose(fast.dim_x, 40.0, abs_tol=0.05)
    assert math.isclose(fast.dim_y, 25.0, abs_tol=0.05)
    assert math.isclose(fast.dim_z, 10.0, abs_tol=0.05)
    assert math.isclose(fast.volume_cm3, 10.0, rel_tol=1e-2)  # 40*25*10 mm3 = 10 cm3
    assert math.isclose(fast.area_cm2, full.area_cm2, rel_tol=1e-2)

    thumb_out = tmp_path / "fast_thumb.png"
    generate_model_thumbnail(fast, thumb_out, size=384, fast_save=True, max_tris=10_000)
    assert thumb_out.is_file()
    with Image.open(thumb_out) as im:
        assert im.size == (384, 384)
        assert float(np.std(np.asarray(im.convert("RGB"), dtype=np.float32))) > 10.0

    # In-memory bytes path matches file path
    mem_parsed = parse_3d_bytes(stl_path.read_bytes(), "bracket_40x25x10.stl", bulk_scan=True)
    assert mem_parsed.face_count == fast.face_count
    assert math.isclose(mem_parsed.volume_cm3, fast.volume_cm3, rel_tol=1e-3)


def test_large_3mf_fast_metadata_and_embedded_thumbnail(tmp_path: Path) -> None:
    box = trimesh.creation.box(extents=(20.0, 20.0, 15.0))
    tmf_path = tmp_path / "large_slicer_plate.3mf"
    box.export(tmf_path)

    # Pad 3D/3dmodel.model beyond 512 KB with XML comments after metadata so fast regex path triggers
    with zipfile.ZipFile(tmf_path, "r") as zin:
        orig_files = {name: zin.read(name) for name in zin.namelist()}

    model_key = next(k for k in orig_files if k.lower().endswith(".model"))
    xml_txt = orig_files[model_key].decode("utf-8", errors="ignore")
    inject = '<metadata name="Title">TurboPlate</metadata><!-- ' + ("x" * 600_000) + " -->"
    idx = xml_txt.find("<resources")
    assert idx > 0
    orig_files[model_key] = (xml_txt[:idx] + inject + xml_txt[idx:]).encode("utf-8")

    with zipfile.ZipFile(tmf_path, "w", compression=zipfile.ZIP_DEFLATED) as zout:
        for k, v in orig_files.items():
            zout.writestr(k, v)
        zout.writestr("Metadata/plate_1.png", _make_png_bytes(64, (220, 110, 40)))

    parsed = parse_3d_file(tmf_path, cache_glb_path=None, bulk_scan=True)
    assert parsed.can_render_3d is True
    assert parsed.embedded_thumb_png is not None
    assert parsed.extra_meta.get("Title") == "TurboPlate"
    assert math.isclose(parsed.dim_x, 20.0, abs_tol=0.1)

    thumb_p = tmp_path / "plate_thumb.png"
    generate_model_thumbnail(parsed, thumb_p, size=384, prefer_embedded=True, fast_save=True)
    assert thumb_p.is_file()


def test_streaming_blend_bhead_reader_large_file(tmp_path: Path) -> None:
    blend_path = tmp_path / "heavy_scene.blend"
    header = b"BLENDER-v402"
    w, h = 16, 16
    rgba = bytes([80, 200, 240, 255] * (w * h))
    payload = struct.pack("<II", w, h) + rgba
    bhead_test = struct.pack("<4sIQII", b"TEST", len(payload), 0, 0, 1)
    # Append 6 MB of dummy scene blocks after TEST to ensure streaming doesn't need full file read
    dummy_block = struct.pack("<4sIQII", b"DATA", 2 * 1024 * 1024, 0, 0, 1) + (b"\x00" * (2 * 1024 * 1024))
    bhead_end = struct.pack("<4sIQII", b"ENDB", 0, 0, 0, 0)
    blend_path.write_bytes(header + bhead_test + payload + dummy_block + dummy_block + bhead_end)

    parsed = parse_3d_file(blend_path, bulk_scan=True)
    assert parsed.embedded_thumb_png is not None
    assert parsed.extra_meta.get("blender_version") == "4.02"


def test_grouped_zip_scan_and_batch_archive_extraction_collision_safety(tmp_path: Path) -> None:
    root = tmp_path / "archives"
    root.mkdir()
    stl_a = trimesh.creation.box((10.0, 10.0, 10.0)).export(file_type="stl")
    stl_b = trimesh.creation.box((25.0, 12.0, 8.0)).export(file_type="stl")
    assert isinstance(stl_a, bytes) and isinstance(stl_b, bytes)

    zip_p = root / "kit_nested.zip"
    with zipfile.ZipFile(zip_p, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("arm/part.stl", stl_a)
        zf.writestr("leg/part.stl", stl_b)
        zf.writestr("readme.txt", "ignore")

    # Verify batch_extract_archive_members preserves relative paths (arm/part.stl vs leg/part.stl)
    stage_dir = tmp_path / "stage_out"
    extracted = batch_extract_archive_members(zip_p, ["arm/part.stl", "leg/part.stl"], stage_dir)
    if extracted:
        assert "arm/part.stl" in extracted and "leg/part.stl" in extracted
        assert extracted["arm/part.stl"] != extracted["leg/part.stl"]
        assert extracted["arm/part.stl"].read_bytes() == stl_a
        assert extracted["leg/part.stl"].read_bytes() == stl_b

    # Verify ScanManager indexes both nested ZIP entries accurately
    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "lib.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        st = scanner.scan_sync([str(root)])
        assert st["status"] == "completed"
        assert st["indexed_new"] == 2
        models = db.query_models({"limit": 10})["items"]
        assert len(models) == 2
        dims = sorted(round(m["dim_x"], 1) for m in models)
        assert dims == [10.0, 25.0]
        assert all(m["thumb_path"] and Path(m["thumb_path"]).is_file() for m in models)
    finally:
        scanner._thumb_stop.set()
        db.close()


def test_multiprocess_turbo_scan_dedup_unique_hash_skip_and_fast_cancel(tmp_path: Path) -> None:
    scan_root = tmp_path / "nvme_60"
    scan_root.mkdir()

    # 2 identical boxes (exact duplicate pair) + 58 unique-size meshes (>= 48 triggers ProcessPoolExecutor)
    dup_bytes = trimesh.creation.box((30.0, 20.0, 10.0)).export(file_type="stl")
    assert isinstance(dup_bytes, bytes)
    (scan_root / "dup_a.stl").write_bytes(dup_bytes)
    (scan_root / "dup_b.stl").write_bytes(dup_bytes)

    # Create 57 distinct-size binary STLs + 1 large (> 1 MB) unique binary STL
    for i in range(57):
        sections = 8 + i
        m = trimesh.creation.cylinder(radius=5.0 + i * 0.2, height=12.0, sections=sections)
        m.export(scan_root / f"unique_part_{i:02d}.stl")
    s5 = trimesh.creation.icosphere(subdivisions=5, radius=18.0)  # 20,480 faces
    large_unique = trimesh.util.concatenate([s5, s5.copy().apply_translation([40.0, 0.0, 0.0])])  # ~2.05 MB
    large_unique_path = scan_root / "large_unique_sculpt.stl"
    large_unique.export(large_unique_path)
    assert large_unique_path.stat().st_size > 1_048_576

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "turbo.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        st = scanner.scan_sync([str(scan_root)])
        assert st["status"] == "completed"
        assert st["indexed_new"] == 60
        assert st["matched_3d"] == 60
        assert st["models_per_sec"] > 0

        # Exact duplicate pair MUST be detected & hashed
        dups = db.get_duplicates_summary()
        assert dups["total_groups"] == 1
        assert dups["groups"][0]["count"] == 2

        # Large (> 1 MB) unique-size file skipped redundant Phase 2 full-file hashing
        all_items = db.query_models({"limit": 100})["items"]
        large_rec = next(m for m in all_items if m["filename"] == "large_unique_sculpt.stl")
        assert not large_rec.get("content_hash")
        assert all(m["thumb_path"] and Path(m["thumb_path"]).is_file() for m in all_items)
        # Eager .glb preview cache is NOT written during bulk scan (lazy on-demand in 3D Studio)
        assert not any(scanner.cache_dir.glob("*.glb"))

        # Test clean fast cancel on a forced reindex
        scanner.start_scan([str(scan_root)], force_reindex=True)
        time.sleep(0.15)
        t0 = time.time()
        scanner.cancel()
        deadline = time.time() + 2.5
        while time.time() < deadline and scanner.get_status()["status"] not in ("cancelled", "completed"):
            time.sleep(0.03)
        assert (time.time() - t0) < 2.5
        assert scanner.get_status()["status"] in ("cancelled", "completed")
    finally:
        if scanner._thread is not None and scanner._thread.is_alive():
            scanner._thread.join(timeout=2.0)
        scanner._thumb_stop.set()
        db.close()
