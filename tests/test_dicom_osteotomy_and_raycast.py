"""Tests for Radiology 3D v2.4: 3D Volume Raycast (MIP & Composite), Planar Osteotomy Cut, and ANON 1:1 Base Plinth."""

from __future__ import annotations

import io
import json
import threading
import time
import urllib.request
from pathlib import Path

import manifold3d
import numpy as np
import pydicom
import trimesh
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from backend.database import LibraryDatabase
from backend.dicom_anatomy_printer import (
    build_anatomical_print_model,
    sanitize_anon_label,
)
from backend.dicom_engine import render_volume_raycast_png
from backend.scanner import ScanManager
from backend.server import create_server


def _write_synthetic_dcm(
    out_path: Path,
    pixels_u16: np.ndarray,
    *,
    series_uid: str,
    study_uid: str,
    instance_num: int,
    z_mm: float,
    spacing_xy: tuple[float, float] = (1.0, 1.0),
) -> None:
    fm = FileMetaDataset()
    fm.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
    fm.MediaStorageSOPInstanceUID = generate_uid()
    fm.TransferSyntaxUID = ExplicitVRLittleEndian
    ds = FileDataset(str(out_path), {}, file_meta=fm, preamble=b"\0" * 128)
    ds.SOPClassUID = fm.MediaStorageSOPClassUID
    ds.SOPInstanceUID = fm.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID = study_uid
    ds.SeriesInstanceUID = series_uid
    ds.Modality = "CT"
    ds.PatientName = "SYNTHETIC^PHANTOM"
    ds.PatientID = "SYN-V24"
    ds.SeriesDescription = "Synthetic CT Phantom"
    ds.Rows, ds.Columns = int(pixels_u16.shape[0]), int(pixels_u16.shape[1])
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.RescaleSlope = 1.0
    ds.RescaleIntercept = -1000.0
    ds.PixelSpacing = [spacing_xy[0], spacing_xy[1]]
    ds.SliceThickness = 1.0
    ds.ImagePositionPatient = [0.0, 0.0, float(z_mm)]
    ds.InstanceNumber = instance_num
    ds.PixelData = pixels_u16.astype(np.uint16).tobytes()
    ds.save_as(str(out_path), enforce_file_format=True)


def _create_synthetic_ct_phantom(folder: Path, *, two_vertebrae: bool = False) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    study_uid = generate_uid()
    series_uid = generate_uid()
    nz, ny, nx = 36, 32, 32
    vol = np.full((nz, ny, nx), 0, dtype=np.uint16)  # -1000 HU air
    # Soft-tissue envelope (~40 HU)
    vol[3:33, 5:27, 5:27] = 1040
    if two_vertebrae:
        vol[5:15, 9:23, 9:23] = 1900   # 900 HU vertebra 1
        vol[20:30, 9:23, 9:23] = 1900  # 900 HU vertebra 2
    else:
        vol[6:30, 8:24, 8:24] = 1850   # 850 HU bone block (24x16x16 mm)

    first_slice = folder / "slice_000.dcm"
    for z in range(nz):
        _write_synthetic_dcm(
            folder / f"slice_{z:03d}.dcm",
            vol[z],
            series_uid=series_uid,
            study_uid=study_uid,
            instance_num=z + 1,
            z_mm=float(z),
        )
    return first_slice


def test_volume_raycast_mip_and_composite_and_http_endpoint(tmp_path: Path) -> None:
    ct_dir = tmp_path / "ct_raycast"
    first_slice = _create_synthetic_ct_phantom(ct_dir)

    # Warm LRU cache and verify both MIP and Composite PNG rendering
    mip_png = render_volume_raycast_png(
        first_slice,
        mode="mip",
        azimuth_deg=35.0,
        elevation_deg=20.0,
        wl=300.0,
        ww=1500.0,
        max_dim=192,
    )
    t0 = time.perf_counter()
    comp_png = render_volume_raycast_png(
        first_slice,
        mode="composite",
        azimuth_deg=45.0,
        elevation_deg=15.0,
        wl=300.0,
        ww=1500.0,
        suppress_metal=True,
        max_dim=192,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert mip_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert comp_png.startswith(b"\x89PNG\r\n\x1a\n")
    assert mip_png != comp_png
    assert elapsed_ms < 1500.0  # generous CI bound; typically < 60 ms

    im_mip = Image.open(io.BytesIO(mip_png))
    im_comp = Image.open(io.BytesIO(comp_png))
    assert im_mip.size == (192, 192)
    assert im_comp.size == (192, 192)
    assert np.asarray(im_mip).std() > 10.0
    assert np.asarray(im_comp).std() > 10.0

    # Verify REST endpoint GET /api/dicom/{id}/raycast
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server(host="127.0.0.1", port=0, data_dir=tmp_path / "srv_data", frontend_dir=frontend_dir)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()
    try:
        server.scanner.scan_sync([str(ct_dir)])
        with urllib.request.urlopen(f"{base}/api/models?limit=10", timeout=10) as r:
            mid = json.loads(r.read().decode("utf-8"))["items"][0]["id"]

        for mode in ("composite", "mip"):
            url = (
                f"{base}/api/dicom/{mid}/raycast"
                f"?mode={mode}&azimuth=40&elevation=25&wl=300&ww=1500&suppress_metal=1"
                f"&roi=0.1,0.9,0.1,0.9,0.1,0.9"
            )
            with urllib.request.urlopen(url, timeout=10) as resp:
                assert resp.status == 200
                assert resp.headers.get("Content-Type", "").startswith("image/png")
                body = resp.read()
                assert body.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        server.shutdown()
        server.server_close()


def test_osteotomy_cut_and_anon_base_plinth_watertight(tmp_path: Path) -> None:
    assert sanitize_anon_label("anon-42a1! / john doe") == "ANON-42A1JOHND"
    assert len(sanitize_anon_label("ABCDEFGHIJKLMNOPQRST")) == 14
    assert sanitize_anon_label("!!!") == "ANON"

    ct_dir = tmp_path / "ct_bone"
    _create_synthetic_ct_phantom(ct_dir, two_vertebrae=False)

    db = LibraryDatabase(tmp_path / "bone.db")
    scanner = ScanManager(db, tmp_path / "bone_data")
    scanner.scan_sync([str(ct_dir)])
    rec = db.query_models({"limit": 10})["items"][0]

    # 1. Baseline full bone
    full_res = build_anatomical_print_model(
        db,
        rec,
        {"mode": "bone_only", "threshold_mode": "hu", "threshold_hu": 350.0, "max_bones": 1},
        thumbs_dir=tmp_path / "thumbs",
        cache_dir=tmp_path / "cache",
        output_dir=tmp_path / "exports",
    )
    assert full_res["ok"] is True
    assert full_res["is_watertight"] is True
    full_tm = trimesh.load(full_res["output_path"], force="mesh")
    assert full_tm.is_watertight
    full_dz = float(full_tm.extents[2])

    # 2. Planar osteotomy cut at Z = 50% (lower half) -> watertight & ~half Z extent
    cut_res = build_anatomical_print_model(
        db,
        rec,
        {
            "mode": "bone_only",
            "threshold_mode": "hu",
            "threshold_hu": 350.0,
            "max_bones": 1,
            "osteotomy_cut": {"enabled": True, "axis": "z", "position_pct": 50.0, "keep_side": "lower"},
        },
        thumbs_dir=tmp_path / "thumbs",
        cache_dir=tmp_path / "cache",
        output_dir=tmp_path / "exports",
    )
    assert cut_res["ok"] is True
    assert cut_res["is_watertight"] is True
    assert cut_res["osteotomy_cut"]["axis"] == "z"
    cut_tm = trimesh.load(cut_res["output_path"], force="mesh")
    assert cut_tm.is_watertight
    cut_dz = float(cut_tm.extents[2])
    assert cut_dz < full_dz * 0.65
    assert cut_dz > full_dz * 0.35

    # 3. Engraved ANON-XXXX 1:1 mm Base Plinth fused watertight beneath Z_min
    plinth_res = build_anatomical_print_model(
        db,
        rec,
        {
            "mode": "bone_only",
            "threshold_mode": "hu",
            "threshold_hu": 350.0,
            "max_bones": 1,
            "osteotomy_cut": {"enabled": True, "axis": "z", "position_pct": 50.0, "keep_side": "lower"},
            "add_anon_base": True,
            "anon_label": "ANON-99Z!",
        },
        thumbs_dir=tmp_path / "thumbs",
        cache_dir=tmp_path / "cache",
        output_dir=tmp_path / "exports",
    )
    assert plinth_res["ok"] is True
    assert plinth_res["is_watertight"] is True
    assert plinth_res["add_anon_base"] is True
    assert plinth_res["anon_label"] == "ANON-99Z"
    plinth_tm = trimesh.load(plinth_res["output_path"], force="mesh")
    assert plinth_tm.is_watertight
    # Base plinth adds 3.0 mm beneath Z_min
    assert float(plinth_tm.extents[2]) >= cut_dz + 2.5
    assert float(plinth_tm.bounds[0][2]) <= float(cut_tm.bounds[0][2]) - 2.5

    db.close()


def test_biomech_dual_material_osteotomy_and_plinth_zero_overlap(tmp_path: Path) -> None:
    spine_dir = tmp_path / "ct_spine"
    _create_synthetic_ct_phantom(spine_dir, two_vertebrae=True)

    db = LibraryDatabase(tmp_path / "spine.db")
    scanner = ScanManager(db, tmp_path / "spine_data")
    scanner.scan_sync([str(spine_dir)])
    rec = db.query_models({"limit": 10})["items"][0]

    res = build_anatomical_print_model(
        db,
        rec,
        {
            "mode": "biomechanical_3mf",
            "threshold_mode": "hu",
            "threshold_hu": 350.0,
            "max_bones": 4,
            "include_discs": True,
            "include_tendons": True,
            "mechanical_anchors": True,
            "osteotomy_cut": {"enabled": True, "axis": "x", "position_pct": 55.0, "keep_side": "lower"},
            "add_anon_base": True,
            "anon_label": "ANON-SPINE1",
        },
        thumbs_dir=tmp_path / "thumbs",
        cache_dir=tmp_path / "cache",
        output_dir=tmp_path / "exports",
    )
    assert res["ok"] is True
    assert res["dual_material"] is True
    assert res["is_watertight"] is True
    assert res["anon_label"] == "ANON-SPINE1"

    scene = trimesh.load(res["output_path"], force="scene")
    geoms = list(scene.geometry.values())
    assert len(geoms) == 2
    mf0 = manifold3d.Manifold(
        manifold3d.Mesh(
            vert_properties=np.asarray(geoms[0].vertices, dtype=np.float32),
            tri_verts=np.asarray(geoms[0].faces, dtype=np.uint32),
        )
    )
    mf1 = manifold3d.Manifold(
        manifold3d.Mesh(
            vert_properties=np.asarray(geoms[1].vertices, dtype=np.float32),
            tri_verts=np.asarray(geoms[1].faces, dtype=np.uint32),
        )
    )
    assert float((mf0 ^ mf1).volume()) < 0.01
    db.close()
