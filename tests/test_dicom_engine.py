"""TDD tests for Dental & General Radiology DICOM 3D volume, MPR & Marching Cubes GLB engine."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pydicom
from PIL import Image
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from backend.dicom_engine import extract_dicom_isosurface_glb, render_mpr_orthoslices_png, scan_dicom_series


def _write_synthetic_dental_cbct_series(out_dir: Path, n_slices: int = 24) -> None:
    """Create a 24-slice synthetic dental arch / jawbone CBCT DICOM series with HU calibration."""
    out_dir.mkdir(parents=True, exist_ok=True)
    study_uid = generate_uid()
    series_uid = generate_uid()
    ny, nx = 48, 48

    yy, xx = np.mgrid[0:ny, 0:nx]
    cy, cx = ny / 2.0, nx / 2.0
    r = np.sqrt((xx - cx) ** 2 + (yy - cy) ** 2)

    for z_idx in range(n_slices):
        # Background air = -1000 HU; jaw horseshoe arch (bone/enamel) = +1200 HU
        hu = np.full((ny, nx), -1000, dtype=np.int16)
        if 4 <= z_idx <= n_slices - 5:
            arch_mask = (r >= 9.0) & (r <= 15.0) & (yy <= cy + 4.0)
            hu[arch_mask] = 1200

        # Store raw uint16 with RescaleIntercept = -1024, RescaleSlope = 1
        raw_u16 = (hu + 1024).astype(np.uint16)

        file_meta = FileMetaDataset()
        file_meta.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
        file_meta.MediaStorageSOPInstanceUID = generate_uid()
        file_meta.TransferSyntaxUID = ExplicitVRLittleEndian

        ds = FileDataset(str(out_dir / f"slice_{z_idx:03d}.dcm"), {}, file_meta=file_meta, preamble=b"\0" * 128)
        ds.SOPClassUID = file_meta.MediaStorageSOPClassUID
        ds.SOPInstanceUID = file_meta.MediaStorageSOPInstanceUID
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.Modality = "CT"
        ds.SeriesDescription = "Dental CBCT Mandible Phantom"
        ds.PatientName = "DOE^JOHN"
        ds.PatientID = "PAT-99123"
        ds.InstanceNumber = z_idx + 1
        ds.ImagePositionPatient = [0.0, 0.0, float(z_idx) * 0.5]
        ds.PixelSpacing = [0.5, 0.5]
        ds.SliceThickness = 0.5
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
        ds.save_as(str(out_dir / f"slice_{z_idx:03d}.dcm"), enforce_file_format=True)


def test_dicom_series_scan_anonymization_mpr_and_3d_isosurface(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "cbct_dental"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=24)

    series_list = scan_dicom_series(cbct_dir, anonymize=True)
    assert len(series_list) == 1
    s = series_list[0]
    assert s.modality == "CT"
    assert s.shape_zyx == (24, 48, 48)
    assert s.spacing_mm == (0.5, 0.5, 0.5)
    # PHI must be stripped when anonymize=True
    assert s.anonymized is True
    assert "DOE" not in s.patient_label
    assert s.patient_label.startswith("ANON-")

    # MPR 2x2 Orthoslices PNG (Axial / Coronal / Sagittal)
    mpr_png = render_mpr_orthoslices_png(s, tmp_path / "mpr.png", window_center=800.0, window_width=2500.0)
    assert mpr_png.is_file()
    arr = np.asarray(Image.open(mpr_png).convert("RGB"), dtype=np.float32)
    assert arr.shape == (512, 512, 3)
    assert float(np.std(arr)) > 10.0

    # 3D Marching Cubes bone/enamel isosurface GLB reconstruction
    out_glb = tmp_path / "mandible_3d.glb"
    res = extract_dicom_isosurface_glb(s, out_glb, threshold_hu=350.0)
    assert out_glb.is_file() and out_glb.read_bytes()[:4] == b"glTF"
    assert res["face_count"] > 100
    assert res["dim_x"] > 5.0 and res["dim_z"] > 5.0
