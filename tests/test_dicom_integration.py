"""End-to-end integration tests for DICOM CBCT/CT/MRI/Panoramic (.pano/.rvg), Anonymizer & PLA+TPU Spine .3mf."""

from __future__ import annotations

import io
import json
import os
import threading
import urllib.request
from pathlib import Path

import manifold3d
import numpy as np
import pydicom
import pytest
import trimesh
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from backend.dicom_anatomy_printer import build_anatomical_print_model
from backend.dicom_anonymizer import anonymize_series_or_folder
from backend.server import create_server
from tests.test_dicom_engine import _write_synthetic_dental_cbct_series


def _write_synthetic_mri_series(out_dir: Path, n_slices: int = 12) -> None:
    """Create a synthetic MRI (Modality=MR, non-HU intensity 0..600) DICOM series."""
    out_dir.mkdir(parents=True, exist_ok=True)
    study_uid = generate_uid()
    series_uid = generate_uid()
    ny, nx = 40, 40
    yy, xx = np.mgrid[0:ny, 0:nx]
    r = np.sqrt((xx - nx / 2.0) ** 2 + (yy - ny / 2.0) ** 2)

    for z_idx in range(n_slices):
        sig = np.full((ny, nx), 20, dtype=np.uint16)
        sig[r <= 14.0] = 280
        sig[r <= 6.0] = 560  # Bright T2 fluid/disc core
        file_meta = FileMetaDataset()
        file_meta.MediaStorageSOPClassUID = pydicom.uid.MRImageStorage
        file_meta.MediaStorageSOPInstanceUID = generate_uid()
        file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

        ds = FileDataset(str(out_dir / f"mri_{z_idx:03d}.dcm"), {}, file_meta=file_meta, preamble=b"\0" * 128)
        ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
        ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.Modality = "MR"
        ds.SeriesDescription = "Lumbar T2 Sagittal"
        ds.PatientName = "MARTIN^ALICE"
        ds.PatientID = "MR-4410"
        ds.InstanceNumber = z_idx + 1
        ds.ImagePositionPatient = [0.0, 0.0, float(z_idx) * 1.0]
        ds.PixelSpacing = [0.8, 0.8]
        ds.SliceThickness = 1.0
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = 0.0
        ds.Rows = ny
        ds.Columns = nx
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.PixelData = sig.tobytes()
        ds.save_as(str(out_dir / f"mri_{z_idx:03d}.dcm"), enforce_file_format=True)


def _write_synthetic_pano_file(out_file: Path) -> None:
    """Create a synthetic Carestream-like 2D Panoramic DICOM (.pano, Modality=PX)."""
    out_file.parent.mkdir(parents=True, exist_ok=True)
    ny, nx = 96, 192
    yy, xx = np.mgrid[0:ny, 0:nx]
    img = np.full((ny, nx), 80, dtype=np.uint16)
    arch = (np.abs(yy - (ny * 0.52 + 12 * np.cos((xx - nx / 2) / 30.0))) < 14) & (xx > 20) & (xx < nx - 20)
    img[arch] = 1800

    file_meta = FileMetaDataset()
    file_meta.MediaStorageSOPClassUID = "1.2.840.10008.5.1.4.1.1.1.1.1"
    file_meta.MediaStorageSOPInstanceUID = generate_uid()
    file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

    ds = FileDataset(str(out_file), {}, file_meta=file_meta, preamble=b"\0" * 128)
    ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
    ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
    ds.StudyInstanceUID = generate_uid()
    ds.SeriesInstanceUID = generate_uid()
    ds.Modality = "PX"
    ds.SeriesDescription = "Panoramic X-Ray DUPONT"
    ds.PatientName = "DUPONT^JEAN"
    ds.PatientID = "PAT-7788"
    ds.PatientBirthDate = "19800514"
    ds.InstitutionName = "Cabinet Test"
    ds.ImagerPixelSpacing = [0.2, 0.2]
    ds.Rows = ny
    ds.Columns = nx
    ds.SamplesPerPixel = 1
    ds.PhotometricInterpretation = "MONOCHROME2"
    ds.BitsAllocated = 16
    ds.BitsStored = 16
    ds.HighBit = 15
    ds.PixelRepresentation = 0
    ds.PixelData = img.tobytes()
    ds.save_as(str(out_file), enforce_file_format=True)


def _write_synthetic_3_vertebra_spine_ct(out_dir: Path) -> None:
    """Create a 36-slice CT phantom of 3 human vertebrae (with spinal canal, spinous & transverse processes) + scanner table."""
    out_dir.mkdir(parents=True, exist_ok=True)
    study_uid = generate_uid()
    series_uid = generate_uid()
    nz, ny, nx = 36, 48, 48
    spacing = 0.8

    yy, xx = np.mgrid[0:ny, 0:nx]
    cx = 24.0
    # 3 vertebrae along Z: [3..10], [14..21], [25..32] -> 3.2 mm gaps between vertebral bodies
    z_bands = [(3, 10), (14, 21), (25, 32)]

    for z_idx in range(nz):
        hu = np.full((ny, nx), -1000, dtype=np.int16)

        # Detached scanner table artifact near bottom Y=44..46 (must be removed when max_bones=1)
        if 2 <= z_idx <= 33:
            hu[44:46, 8:40] = 500

        for zb0, zb1 in z_bands:
            if zb0 <= z_idx <= zb1:
                # Anterior vertebral body (solid cylinder centered at y=18, x=24, radius=7)
                body_r = np.sqrt((xx - cx) ** 2 + (yy - 18.0) ** 2)
                hu[body_r <= 7.0] = 750
                # Hollow internal trabecular marrow pocket inside the body (should be filled by fill_cavities!)
                if zb0 + 2 <= z_idx <= zb1 - 2:
                    hu[body_r <= 3.0] = -200
                # Posterior neural arch ring surrounding open spinal canal (y=28, x=24)
                arch_r = np.sqrt((xx - cx) ** 2 + (yy - 28.0) ** 2)
                hu[(arch_r >= 3.5) & (arch_r <= 6.2)] = 750
                # Posterior spinous process (y=33..38, x=22..26)
                hu[33:39, 22:26] = 750
                # Left & Right transverse processes (y=26..30, x=11..19 and x=29..37)
                hu[26:30, 11:20] = 750
                hu[26:30, 29:38] = 750

        raw_u16 = (hu + 1024).astype(np.uint16)
        file_meta = FileMetaDataset()
        file_meta.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
        file_meta.MediaStorageSOPInstanceUID = generate_uid()
        file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

        ds = FileDataset(str(out_dir / f"spine_{z_idx:03d}.dcm"), {}, file_meta=file_meta, preamble=b"\0" * 128)
        ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
        ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.Modality = "CT"
        ds.SeriesDescription = "Lumbar Spine 3-Level CT"
        ds.PatientName = "PATIENT^SPINE"
        ds.PatientID = "SP-003"
        ds.InstanceNumber = z_idx + 1
        ds.ImagePositionPatient = [0.0, 0.0, float(z_idx) * spacing]
        ds.PixelSpacing = [spacing, spacing]
        ds.SliceThickness = spacing
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = -1024.0
        ds.Rows = ny
        ds.Columns = nx
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 0
        ds.PixelData = raw_u16.tobytes()
        ds.save_as(str(out_dir / f"spine_{z_idx:03d}.dcm"), enforce_file_format=True)


def test_dicom_end_to_end_scanner_mpr_and_isosurface_api(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "dental_scans" / "mandible_cbct"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=24)

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        token = server.api_token

        scan_res = server.scanner.scan_sync([str(tmp_path / "dental_scans")])
        assert scan_res["matched_3d"] == 1

        models = server.db.query_models({"ext": ".dcm"})["items"]
        assert len(models) == 1
        mid = int(models[0]["id"])
        assert models[0]["family"] == "radiology_dicom"
        assert "DOE" not in models[0]["filename"]
        assert models[0]["project_name"].startswith("Patient ANON-")

        with urllib.request.urlopen(f"{base_url}/api/dicom/{mid}/info", timeout=10) as r:
            assert r.status == 200
            info = json.loads(r.read().decode("utf-8"))
        assert info["modality"] == "CT"
        assert info["shape_zyx"] == [24, 48, 48]
        assert info["anonymized"] is True
        assert "DOE" not in info["patient_label"]
        assert "dental_bone" in info["presets"]

        for plane in ("axial", "coronal", "sagittal"):
            with urllib.request.urlopen(
                f"{base_url}/api/dicom/{mid}/slice?plane={plane}&index=12&wl=800&ww=2500",
                timeout=10,
            ) as r:
                assert r.status == 200
                png = r.read()
                assert png[:8] == b"\x89PNG\r\n\x1a\n"

        req = urllib.request.Request(
            f"{base_url}/api/dicom/{mid}/isosurface",
            data=json.dumps({"threshold_hu": 450.0}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            assert r.status == 200
            iso = json.loads(r.read().decode("utf-8"))
        assert iso["ok"] is True
        assert iso["face_count"] > 100

        with urllib.request.urlopen(f"{base_url}/api/models/{mid}/preview.glb", timeout=10) as r:
            assert r.status == 200
            glb = r.read()
            assert glb[:4] == b"glTF"
    finally:
        server.shutdown()
        server.server_close()


def test_mri_and_panoramic_auto_windowing_and_anonymizer(tmp_path: Path) -> None:
    mri_dir = tmp_path / "exams" / "mri_lumbar"
    _write_synthetic_mri_series(mri_dir, n_slices=10)

    pano_dir = tmp_path / "exams" / "DU12345.0"
    pano_file = pano_dir / "P1.pano"
    _write_synthetic_pano_file(pano_file)
    # Companion Trophy patient text file (must NEVER be indexed or copied by anonymizer!)
    (pano_dir / "patient.txt").write_text("[Patient file]\nNOM=DUPONT\nPRENOM=JEAN\nSECU=1800575123456\n", encoding="latin-1")

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        server.scanner.scan_sync([str(tmp_path / "exams")])

        all_items = server.db.query_models({})["items"]
        assert len(all_items) == 2  # 1 MRI series + 1 Panoramic .pano

        # Check zero patient name leakage in SQLite titles/projects
        for it in all_items:
            assert "DUPONT" not in it["filename"].upper()
            assert "MARTIN" not in it["filename"].upper()
            assert "DU12345" not in it["project_name"].upper()
            assert it["project_name"].startswith("Patient ANON-")

        mri_item = next(it for it in all_items if it["ext"] == ".dcm")
        with urllib.request.urlopen(f"{base_url}/api/dicom/{mri_item['id']}/info", timeout=10) as r:
            mri_info = json.loads(r.read().decode("utf-8"))
        assert mri_info["recommended_preset"] == "mri_auto"
        with urllib.request.urlopen(
            f"{base_url}/api/dicom/{mri_item['id']}/slice?plane=axial&index=5&wl={mri_info['default_wl']}&ww={mri_info['default_ww']}",
            timeout=10,
        ) as r:
            arr = np.asarray(Image.open(io.BytesIO(r.read())).convert("RGB"), dtype=np.float32)
            assert float(np.std(arr)) > 15.0

        # Non-destructive batch anonymizer export
        anon_out = tmp_path / "clean_export"
        anon_res = anonymize_series_or_folder(tmp_path / "exams", anon_out)
        assert anon_res["ok"] is True
        assert anon_res["exported_files"] == 11  # 10 MRI slices + 1 .pano
        assert not list(anon_out.rglob("*.txt"))
        for dcm_fp in anon_out.rglob("*"):
            if dcm_fp.is_file():
                ds = pydicom.dcmread(str(dcm_fp), stop_before_pixels=True, force=True)
                assert str(getattr(ds, "PatientName", "")).startswith("ANON-")
                assert "DUPONT" not in str(getattr(ds, "SeriesDescription", "")).upper()
                assert str(getattr(ds, "PatientBirthDate", "")) == ""
                assert str(getattr(ds, "InstitutionName", "")) == ""
    finally:
        server.shutdown()
        server.server_close()


def test_skull_bone_only_and_monobloc_spine_pla_tpu_3mf(tmp_path: Path) -> None:
    spine_dir = tmp_path / "spine_ct"
    _write_synthetic_3_vertebra_spine_ct(spine_dir)

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        token = server.api_token
        server.scanner.scan_sync([str(spine_dir)])
        spine_item = server.db.query_models({"ext": ".dcm"})["items"][0]
        mid = int(spine_item["id"])

        # 1. Palier 1: Single clean printable bone (max_bones=1 removes table & other bones, fills internal marrow)
        req1 = urllib.request.Request(
            f"{base_url}/api/dicom/{mid}/print-build",
            data=json.dumps({"mode": "bone_only", "threshold_mode": "hu", "threshold_hu": 300.0, "max_bones": 1}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
        )
        with urllib.request.urlopen(req1, timeout=30) as r1:
            res1 = json.loads(r1.read().decode("utf-8"))
        assert res1["ok"] is True
        assert res1["bone_count"] == 1
        assert res1["is_watertight"] is True
        assert Path(res1["output_path"]).is_file()

        # 2. Palier 2+3: Monobloc PLA + TPU Spine (.3mf with procedural discs, tendons & internal mushroom anchors)
        req2 = urllib.request.Request(
            f"{base_url}/api/dicom/{mid}/print-build",
            data=json.dumps({
                "mode": "biomechanical_3mf",
                "threshold_mode": "hu",
                "threshold_hu": 600.0,  # Excludes 500 HU scanner table, keeps 750 HU 3 vertebrae
                "max_bones": 10,
                "include_discs": True,
                "include_tendons": True,
                "mechanical_anchors": True,
                "max_joint_gap_mm": 6.0,
            }).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
        )
        with urllib.request.urlopen(req2, timeout=45) as r2:
            res2 = json.loads(r2.read().decode("utf-8"))

        assert res2["ok"] is True
        assert res2["dual_material"] is True
        assert res2["bone_count"] == 3
        assert res2["disc_count"] >= 2
        assert res2["tendon_count"] >= 4
        assert res2["anchor_count"] >= 4
        assert res2["is_watertight"] is True

        out_3mf = Path(res2["output_path"])
        assert out_3mf.is_file() and out_3mf.suffix.lower() == ".3mf"

        # Verify Bambu/Orca dual-filament metadata & 2 named bodies in indexed SQLite model
        new_m = server.db.get_model(int(res2["new_model_id"]))
        assert new_m is not None
        assert new_m["body_count"] == 2
        filaments = (new_m.get("extra_meta", {}).get("slicer_3mf") or {}).get("filaments", [])
        assert len(filaments) == 2

        # Verify mathematical 0.000 mm overlap between Bone_Rigid_PLA and Cartilage_Tendons_TPU via manifold3d
        loaded_scene = trimesh.load(str(out_3mf), force="scene")
        assert "Bone_Rigid_PLA" in loaded_scene.geometry
        assert "Cartilage_Tendons_TPU" in loaded_scene.geometry

        def _to_mf(tm: trimesh.Trimesh) -> manifold3d.Manifold:
            m = manifold3d.Mesh(
                vert_properties=np.asarray(tm.vertices, dtype=np.float32),
                tri_verts=np.asarray(tm.faces, dtype=np.uint32),
            )
            m.merge()
            return manifold3d.Manifold(m)

        mf_bone = _to_mf(loaded_scene.geometry["Bone_Rigid_PLA"])
        mf_soft = _to_mf(loaded_scene.geometry["Cartilage_Tendons_TPU"])
        overlap = mf_bone ^ mf_soft
        assert overlap.volume() < 1e-2  # Zero double-extrusion overlap
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.skipif(not Path(r"e:\L.rvg").is_dir(), reason="Local Carestream sample drive e:\\L.rvg not mounted")
def test_real_carestream_pano_and_cbct_readonly_anonymized(tmp_path: Path) -> None:
    """Read-only smoke test on 1 real .pano and 1 real CBCT series from e:\\L.rvg (zero PHI printed or modified)."""
    root = Path(r"e:\L.rvg")
    sample_pano: Path | None = None
    sample_cbct_dir: Path | None = None
    for dirpath, _, filenames in os.walk(root):
        d = Path(dirpath)
        dcms = [d / f for f in filenames if f.lower().endswith(".dcm")]
        if sample_cbct_dir is None and 50 <= len(dcms) <= 220:
            sample_cbct_dir = d
        if sample_pano is None:
            for f in filenames:
                if f.lower().endswith(".pano"):
                    sample_pano = d / f
                    break
        if sample_pano and sample_cbct_dir:
            break

    if sample_pano is None or sample_cbct_dir is None:
        pytest.skip("Local Carestream .pano / CBCT samples not present inside e:\\L.rvg")

    # 1. Decode real JPEG-Lossless .pano via python-gdcm & verify anonymizer strips patient name completely
    raw_pano_ds = pydicom.dcmread(str(sample_pano), force=True)
    pano_arr = raw_pano_ds.pixel_array
    assert pano_arr.ndim == 2 and pano_arr.shape[0] > 200 and pano_arr.shape[1] > 400
    raw_name_tokens = [tok.lower() for tok in str(getattr(raw_pano_ds, "PatientName", "")).replace("^", " ").split() if len(tok) >= 3]

    anon_dir = tmp_path / "anon_real"
    res_pano = anonymize_series_or_folder(sample_pano, anon_dir)
    assert res_pano["ok"] is True and res_pano["exported_files"] == 1
    out_pano = next(anon_dir.rglob("*.pano"))
    clean_ds = pydicom.dcmread(str(out_pano), force=True)
    clean_pname = str(getattr(clean_ds, "PatientName", ""))
    assert clean_pname.startswith("ANON-")
    for tok in raw_name_tokens:
        assert tok not in clean_pname.lower()

    # 2. Decode real 0.2mm Carestream CBCT series (read-only) & generate watertight printable bone STL into tmp_path
    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    try:
        server.scanner.scan_sync([str(sample_cbct_dir)])
        cbct_items = server.db.query_models({"ext": ".dcm"})["items"]
        assert len(cbct_items) == 1
        cbct_m = server.db.get_model(int(cbct_items[0]["id"]))
        assert cbct_m is not None
        assert cbct_m["project_name"].startswith("Patient ANON-")

        built = build_anatomical_print_model(
            server.db,
            cbct_m,
            {"mode": "bone_only", "threshold_mode": "adaptive", "max_bones": 1, "fill_cavities": True},
            thumbs_dir=server.scanner.thumbs_dir,
            cache_dir=server.scanner.cache_dir,
            output_dir=tmp_path / "exports",
        )
        assert built["ok"] is True
        assert built["is_watertight"] is True
        assert Path(built["output_path"]).is_file()
    finally:
        server.server_close()
