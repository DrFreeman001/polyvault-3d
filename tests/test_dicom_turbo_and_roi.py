"""Tests for Turbo DICOM scanner (zero-dcmread incremental + 4-slice sampling), 3D ROI crop, MAR & X2D anchor clearance."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path
from unittest import mock

import manifold3d
import numpy as np
import pydicom
import trimesh
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from backend.database import LibraryDatabase
from backend.dicom_anatomy_printer import build_anatomical_print_model
from backend.dicom_engine import (
    DicomSeriesInfo,
    extract_dicom_isosurface_glb,
    group_dicom_dir_fast,
    render_single_mpr_slice_png_bytes,
    suppress_dental_metal_streaks,
)
from backend.scanner import ScanManager
from backend.server import create_server


def _write_synthetic_dcm(
    out_path: Path,
    pixels_u16: np.ndarray,
    *,
    series_uid: str,
    study_uid: str,
    modality: str = "CT",
    instance_num: int = 1,
    z_mm: float = 0.0,
    spacing_xy: tuple[float, float] = (1.0, 1.0),
    intercept: float = -1000.0,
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
    ds.Modality = modality
    ds.PatientName = "TEST^SYNTHETIC"
    ds.PatientID = "SYN-001"
    ds.SeriesDescription = f"{modality} Synthetic Test"
    ds.Rows, ds.Columns = int(pixels_u16.shape[0]), int(pixels_u16.shape[1])
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.RescaleSlope = 1.0
    ds.RescaleIntercept = intercept
    ds.PixelSpacing = [spacing_xy[0], spacing_xy[1]]
    ds.SliceThickness = 1.0
    ds.ImagePositionPatient = [0.0, 0.0, float(z_mm)]
    ds.InstanceNumber = instance_num
    ds.PixelData = pixels_u16.astype(np.uint16).tobytes()
    ds.save_as(str(out_path), enforce_file_format=True)


def test_turbo_dicom_sampling_and_zero_dcmread_rescan(tmp_path: Path) -> None:
    archive = tmp_path / "clinic_archive"
    cbct_dir = archive / "cbct_exam"
    rad2d_dir = archive / "rad2d"
    cbct_dir.mkdir(parents=True)
    rad2d_dir.mkdir(parents=True)

    study_uid = generate_uid()
    series_uid = generate_uid()
    arr = np.full((24, 24), 100, dtype=np.uint16)
    arr[6:18, 6:18] = 1700  # ~700 HU bone block

    dcm_paths: list[Path] = []
    for i in range(16):
        fp = cbct_dir / f"slice_{i:03d}.dcm"
        _write_synthetic_dcm(fp, arr, series_uid=series_uid, study_uid=study_uid, instance_num=i + 1, z_mm=float(i))
        dcm_paths.append(fp)

    pano_fp = rad2d_dir / "panoramic_01.pano"
    rvg_fp = rad2d_dir / "tooth_01.rvg"
    _write_synthetic_dcm(pano_fp, arr, series_uid=generate_uid(), study_uid=study_uid, modality="PX", intercept=0.0)
    _write_synthetic_dcm(rvg_fp, arr, series_uid=generate_uid(), study_uid=study_uid, modality="IO", intercept=0.0)

    # 1. Verify group_dicom_dir_fast reads only 4 headers instead of all 16
    orig_dcmread = pydicom.dcmread
    read_count = 0

    def _counting_dcmread(*args, **kwargs):
        nonlocal read_count
        read_count += 1
        return orig_dcmread(*args, **kwargs)

    with mock.patch("pydicom.dcmread", side_effect=_counting_dcmread):
        grouped = group_dicom_dir_fast(dcm_paths, anonymize=True)
    assert len(grouped) == 1
    assert len(grouped[0].slice_paths) == 16
    assert read_count == 4

    # 2. Full initial scan -> 3 models (1 CBCT + 1 .pano + 1 .rvg)
    db = LibraryDatabase(tmp_path / "lib.db")
    scanner = ScanManager(db, tmp_path / "data1")
    st1 = scanner.scan_sync([str(archive)], force_reindex=False, dicom_filter_mode="all")
    assert st1["status"] == "completed"
    assert db.query_models({"limit": 20})["total"] == 3

    # 3. Incremental rescan MUST perform ZERO pydicom.dcmread calls!
    with mock.patch("pydicom.dcmread", side_effect=AssertionError("dcmread must not be called on unchanged rescan")):
        st2 = scanner.scan_sync([str(archive)], force_reindex=False, dicom_filter_mode="all")
    assert st2["status"] == "completed"
    assert st2["skipped_unchanged"] == 3
    assert st2["errors_count"] == 0

    # 4. Scan filter modes: no_rvg (2 models) and volumes_only (1 model)
    db_no_rvg = LibraryDatabase(tmp_path / "lib_no_rvg.db")
    sc_no_rvg = ScanManager(db_no_rvg, tmp_path / "data2")
    sc_no_rvg.scan_sync([str(archive)], dicom_filter_mode="no_rvg")
    assert db_no_rvg.query_models({"limit": 20})["total"] == 2

    db_3d = LibraryDatabase(tmp_path / "lib_3d.db")
    sc_3d = ScanManager(db_3d, tmp_path / "data3")
    sc_3d.scan_sync([str(archive)], dicom_filter_mode="volumes_only")
    assert db_3d.query_models({"limit": 20})["total"] == 1

    db.close()
    db_no_rvg.close()
    db_3d.close()


def test_dicom_roi_crop_and_mpr_overlay(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "cbct_roi"
    cbct_dir.mkdir()
    study_uid = generate_uid()
    series_uid = generate_uid()

    # 32x32x32 mm volume with a 24x24x24 mm bone block
    vol_u16 = np.full((32, 32, 32), 0, dtype=np.uint16)
    vol_u16[4:28, 4:28, 4:28] = 1800  # 800 HU bone
    for z in range(32):
        _write_synthetic_dcm(
            cbct_dir / f"s_{z:03d}.dcm",
            vol_u16[z],
            series_uid=series_uid,
            study_uid=study_uid,
            instance_num=z + 1,
            z_mm=float(z),
        )

    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server(host="127.0.0.1", port=0, data_dir=tmp_path / "data", frontend_dir=frontend_dir)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    th = threading.Thread(target=server.serve_forever, daemon=True)
    th.start()

    try:
        server.scanner.scan_sync([str(cbct_dir)])
        with urllib.request.urlopen(f"{base}/api/models?limit=10", timeout=10) as r:
            mid = json.loads(r.read().decode("utf-8"))["items"][0]["id"]

        # 1. MPR slice PNG with ROI overlay
        with urllib.request.urlopen(
            f"{base}/api/dicom/{mid}/slice?plane=axial&index=16&wl=400&ww=1800&roi=0.25,0.75,0.25,0.75,0.25,0.75",
            timeout=10,
        ) as r_png:
            png = r_png.read()
        assert png.startswith(b"\x89PNG\r\n\x1a\n")

        # 2. Full vs ROI-cropped isosurface physical extents
        series = DicomSeriesInfo(
            series_uid=series_uid,
            study_uid=study_uid,
            modality="CT",
            series_description="ROI Test",
            patient_label="ANON-TEST",
            anonymized=True,
            slice_paths=sorted(cbct_dir.glob("*.dcm")),
            spacing_mm=(1.0, 1.0, 1.0),
            shape_zyx=(32, 32, 32),
        )
        vol_hu = vol_u16.astype(np.float32) - 1000.0
        full_iso = extract_dicom_isosurface_glb(series, tmp_path / "full.glb", threshold_hu=350.0, vol=vol_hu)
        crop_roi = {"x0": 0.25, "x1": 0.75, "y0": 0.25, "y1": 0.75, "z0": 0.25, "z1": 0.75}
        crop_iso = extract_dicom_isosurface_glb(series, tmp_path / "crop.glb", threshold_hu=350.0, vol=vol_hu, roi=crop_roi)
        assert crop_iso["dim_x"] < full_iso["dim_x"] - 4.0
        assert crop_iso["dim_y"] < full_iso["dim_y"] - 4.0
        assert crop_iso["dim_z"] < full_iso["dim_z"] - 4.0

        # Verify render_single_mpr_slice_png_bytes works across all 3 planes with ROI
        for plane in ("axial", "coronal", "sagittal"):
            b = render_single_mpr_slice_png_bytes(series, vol_hu, plane=plane, roi=crop_roi)
            assert b.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        server.shutdown()
        server.server_close()


def test_dental_metal_artifact_reduction_and_anchor_clearance(tmp_path: Path) -> None:
    # 1. Dental Metal Artifact Reduction (MAR)
    vol = np.full((12, 48, 48), -900.0, dtype=np.float32)
    # Normal cortical jaw bone away from metal (950 HU)
    vol[2:10, 32:42, 10:38] = 950.0
    # Hyper-dense metallic crown (4500 HU)
    vol[4:8, 18:22, 22:26] = 4500.0
    # Starburst metal streak spikes (1900 HU) in peri-metallic halo
    vol[4:8, 19:21, 16:22] = 1900.0
    vol[4:8, 19:21, 26:32] = 1900.0

    cleaned = suppress_dental_metal_streaks(vol, (0.5, 0.5, 0.5))
    # Streak halo must be strongly attenuated while distant cortical bone stays intact
    assert float(cleaned[5, 19:21, 16:21].mean()) < 1300.0
    assert float(cleaned[5, 34:40, 14:34].mean()) == 950.0

    # 2. Dual-extruder PLA+TPU spine with 0.15 mm X2D mechanical anchor clearance -> watertight & <0.01 mm3 overlap
    spine_dir = tmp_path / "spine_x2d"
    spine_dir.mkdir()
    study_uid = generate_uid()
    series_uid = generate_uid()
    nz, ny, nx = 44, 34, 34
    spine_u16 = np.full((nz, ny, nx), 0, dtype=np.uint16)
    # Two separated vertebral bodies (5 mm disc gap)
    spine_u16[4:16, 8:26, 8:26] = 1900   # 900 HU vertebra 1
    spine_u16[21:33, 8:26, 8:26] = 1900  # 900 HU vertebra 2
    for z in range(nz):
        _write_synthetic_dcm(
            spine_dir / f"v_{z:03d}.dcm",
            spine_u16[z],
            series_uid=series_uid,
            study_uid=study_uid,
            instance_num=z + 1,
            z_mm=float(z),
        )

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
            "anchor_clearance_mm": 0.15,
            "reduce_metal_artifacts": True,
        },
        thumbs_dir=tmp_path / "thumbs",
        cache_dir=tmp_path / "cache",
        output_dir=tmp_path / "exports",
    )
    assert res["ok"] is True
    assert res["dual_material"] is True
    assert res["is_watertight"] is True
    assert res["bone_count"] == 2
    assert res["disc_count"] >= 1
    assert res["anchor_count"] >= 2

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
    overlap_vol = float((mf0 ^ mf1).volume())
    assert overlap_vol < 0.01
    db.close()
