"""Tests for PolyVault 3D Radiology v2.5: NIfTI/NRRD loader, WebGL2 volume brick, osteotomy connectors & DentaVault bridge."""

from __future__ import annotations

import gzip
import json
import struct
from pathlib import Path

import manifold3d
import numpy as np
import pydicom
from pydicom.dataset import FileDataset, FileMetaDataset
from pydicom.uid import ExplicitVRLittleEndian, generate_uid

from backend.database import LibraryDatabase
from backend.dentavault_bridge import export_anonymized_to_dentavault
from backend.dicom_anatomy_printer import (
    apply_osteotomy_with_connectors,
    build_anatomical_print_model,
    normalize_osteotomy_cut,
)
from backend.dicom_engine import (
    export_webgl_volume_brick,
    get_cached_series_from_file,
    render_single_mpr_slice_png_bytes,
    render_volume_raycast_png,
)
from backend.formats import FORMAT_REGISTRY, resolve_3d_extension
from backend.nifti_nrrd_loader import (
    load_nifti_volume,
    load_nrrd_volume,
    write_stripped_nifti_gz,
    write_stripped_nrrd,
)
from backend.parsers import parse_3d_file


def _make_synthetic_bone_volume(shape_zyx: tuple[int, int, int] = (28, 32, 32)) -> np.ndarray:
    """Create a 100% synthetic HU volume containing two stacked bone blocks separated by a 3 mm joint gap."""
    vol = np.full(shape_zyx, -1000.0, dtype=np.float32)
    # Two bone blocks along Z for biomechanical PLA+TPU and osteotomy tests
    vol[4:12, 8:24, 8:24] = 950.0
    vol[15:24, 8:24, 8:24] = 950.0
    return vol


def _make_synthetic_dicom_series(folder: Path, *, slices: int = 8) -> Path:
    """Create a synthetic DICOM CT series with fake placeholder PHI tags to verify Zero-PHI scrubbing."""
    folder.mkdir(parents=True, exist_ok=True)
    study_uid = generate_uid()
    series_uid = generate_uid()
    first_path: Path | None = None
    for idx in range(slices):
        fp = folder / f"slice_{idx:03d}.dcm"
        meta = FileMetaDataset()
        meta.MediaStorageSOPClassUID = pydicom.uid.CTImageStorage
        meta.MediaStorageSOPInstanceUID = generate_uid()
        meta.TransferSyntaxUID = ExplicitVRLittleEndian
        ds = FileDataset(str(fp), {}, file_meta=meta, preamble=b"\x00" * 128)
        ds.PatientName = "SYNTHETIC^TESTPATIENT"
        ds.PatientID = "SYN-998877"
        ds.PatientBirthDate = "19850101"
        ds.InstitutionName = "Synthetic Test Clinic"
        ds.SeriesDescription = "SYNTHETIC TESTPATIENT CBCT"
        ds.Modality = "CT"
        ds.StudyInstanceUID = study_uid
        ds.SeriesInstanceUID = series_uid
        ds.SOPInstanceUID = meta.MediaStorageSOPInstanceUID
        ds.SOPClassUID = meta.MediaStorageSOPClassUID
        ds.InstanceNumber = idx + 1
        ds.ImagePositionPatient = [0.0, 0.0, float(idx) * 1.0]
        ds.PixelSpacing = [1.0, 1.0]
        ds.SliceThickness = 1.0
        ds.Rows = 24
        ds.Columns = 24
        ds.SamplesPerPixel = 1
        ds.PhotometricInterpretation = "MONOCHROME2"
        ds.BitsAllocated = 16
        ds.BitsStored = 16
        ds.HighBit = 15
        ds.PixelRepresentation = 1
        ds.RescaleSlope = 1.0
        ds.RescaleIntercept = 0.0
        img = np.full((24, 24), -1000, dtype=np.int16)
        if 2 <= idx <= slices - 3:
            img[6:18, 6:18] = 900
        ds.PixelData = img.tobytes()
        ds.save_as(str(fp), enforce_file_format=True)
        if first_path is None:
            first_path = fp
    assert first_path is not None
    return first_path


def test_formats_register_nifti_and_nrrd() -> None:
    assert resolve_3d_extension("brain_scan.nii") == ".nii"
    assert resolve_3d_extension("BRAIN_SCAN.NII.GZ") == ".nii.gz"
    assert resolve_3d_extension("mandible_cbct.nrrd") == ".nrrd"
    for ext in (".nii", ".nii.gz", ".nrrd"):
        spec = FORMAT_REGISTRY[ext]
        assert spec.family == "radiology_dicom"
        assert spec.can_parse_3d is True
        assert spec.description_en and spec.description_fr


def test_nifti_loader_dtypes_scaling_and_zero_phi(tmp_path: Path) -> None:
    # Build a raw .nii with int16, scl_slope=2.0, scl_inter=-1000.0, and a synthetic PHI descrip string
    nx, ny, nz = 10, 12, 8
    raw_vox = np.arange(nx * ny * nz, dtype=np.int16).reshape((nz, ny, nx))
    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<8h", hdr, 40, 3, nx, ny, nz, 1, 1, 1, 1)
    struct.pack_into("<hh", hdr, 70, 4, 16)  # DT_INT16
    struct.pack_into("<8f", hdr, 76, 1.0, 0.5, 0.75, 1.25, 0.0, 0.0, 0.0, 0.0)
    struct.pack_into("<3f", hdr, 108, 352.0, 2.0, -1000.0)
    hdr[148:180] = b"FAKE_PATIENT_NAME_MUST_STRIP".ljust(32, b"\x00")
    hdr[344:348] = b"n+1\x00"

    nii_path = tmp_path / "synthetic_ct.nii"
    nii_path.write_bytes(bytes(hdr) + raw_vox.tobytes(order="C"))

    nii_gz_path = tmp_path / "synthetic_ct.nii.gz"
    nii_gz_path.write_bytes(gzip.compress(bytes(hdr) + raw_vox.tobytes(order="C")))

    vol1, sp1, meta1 = load_nifti_volume(nii_path)
    vol2, sp2, meta2 = load_nifti_volume(nii_gz_path)

    assert vol1.shape == (nz, ny, nx)
    assert sp1 == (1.25, 0.75, 0.5)
    assert np.allclose(vol1, raw_vox.astype(np.float32) * 2.0 - 1000.0)
    assert np.allclose(vol1, vol2)
    assert sp1 == sp2
    assert meta1["anon_id"].startswith("ANON-NII-")
    assert meta1["anon_id"] == meta2["anon_id"]
    assert "FAKE_PATIENT" not in json.dumps(meta1)

    # Verify other dtypes (uint8, uint16, int32, float32, float64) via write_stripped_nifti_gz
    base_vol = np.linspace(0, 200, 6 * 6 * 6, dtype=np.float32).reshape((6, 6, 6))
    for dt in (np.uint8, np.int16, np.uint16, np.int32, np.float32, np.float64):
        p = tmp_path / f"vol_{np.dtype(dt).name}.nii.gz"
        write_stripped_nifti_gz(base_vol.astype(dt), (1.0, 1.0, 1.0), p, dtype=dt)
        loaded_v, _, loaded_m = load_nifti_volume(p)
        assert loaded_v.shape == (6, 6, 6)
        assert np.allclose(loaded_v, base_vol.astype(dt).astype(np.float32))
        assert loaded_m["anon_id"].startswith("ANON-NII-")


def test_nrrd_loader_raw_gzip_and_zero_phi(tmp_path: Path) -> None:
    vol_in = _make_synthetic_bone_volume((12, 14, 16))
    raw_nrrd = tmp_path / "synthetic_raw.nrrd"
    gz_nrrd = tmp_path / "synthetic_gz.nrrd"

    # Manually craft raw NRRD0005 with comment & custom key:=value PHI that must be stripped
    header = (
        "NRRD0005\n"
        "# Synthetic PHI comment: DOE_JOHN_12345\n"
        "type: int16\n"
        "dimension: 3\n"
        "sizes: 16 14 12\n"
        "space directions: (0.4,0,0) (0,0.4,0) (0,0,0.8)\n"
        "endian: little\n"
        "encoding: raw\n"
        "patient_name:=DOE_JOHN_12345\n"
        "\n"
    ).encode("ascii")
    raw_nrrd.write_bytes(header + vol_in.astype("<i2").tobytes(order="C"))
    write_stripped_nrrd(vol_in.astype(np.int16), (0.8, 0.4, 0.4), gz_nrrd, compress=True, dtype=np.int16)

    v_raw, sp_raw, m_raw = load_nrrd_volume(raw_nrrd)
    v_gz, sp_gz, m_gz = load_nrrd_volume(gz_nrrd)

    assert v_raw.shape == (12, 14, 16)
    assert sp_raw == (0.8, 0.4, 0.4)
    assert np.allclose(v_raw, v_gz)
    assert sp_raw == sp_gz
    assert m_raw["anon_id"].startswith("ANON-NRRD-")
    assert m_raw["anon_id"] == m_gz["anon_id"]
    assert "DOE_JOHN" not in json.dumps(m_raw)


def test_nifti_and_nrrd_end_to_end_parse_slice_raycast_and_print(tmp_path: Path) -> None:
    vol = _make_synthetic_bone_volume((26, 28, 28))
    nii_gz = tmp_path / "spine_phantom.nii.gz"
    write_stripped_nifti_gz(vol, (1.0, 1.0, 1.0), nii_gz, dtype=np.float32)

    parsed = parse_3d_file(nii_gz)
    assert parsed.ext == ".nii.gz"
    assert parsed.family == "radiology_dicom"
    assert parsed.can_render_3d is True
    assert parsed.face_count > 0
    assert parsed.embedded_thumb_png is not None and parsed.embedded_thumb_png.startswith(b"\x89PNG")
    assert parsed.extra_meta["dicom"]["patient_label"].startswith("ANON-NII-")

    series, cached_vol = get_cached_series_from_file(nii_gz)
    assert cached_vol.shape == (26, 28, 28)
    mpr_png = render_single_mpr_slice_png_bytes(series, cached_vol, plane="axial")
    assert mpr_png.startswith(b"\x89PNG")
    ray_png = render_volume_raycast_png(nii_gz, mode="composite", max_dim=96)
    assert ray_png.startswith(b"\x89PNG")

    # End-to-end printable PLA+TPU .3mf build directly from .nii.gz!
    db = LibraryDatabase(tmp_path / "test.db")
    model_id = db.upsert_model(
        {
            "path": str(nii_gz.resolve()),
            "drive": "LOCAL",
            "storage_tier": "local",
            "filename": nii_gz.name,
            "ext": ".nii.gz",
            "family": "radiology_dicom",
            "size_bytes": nii_gz.stat().st_size,
            "mtime_ns": nii_gz.stat().st_mtime_ns,
            "content_hash": None,
            "theme": "Radiology",
            "theme_color": "#06b6d4",
            "project_name": "ANON",
            "project_root": str(tmp_path),
            "vertex_count": parsed.vertex_count,
            "face_count": parsed.face_count,
            "body_count": parsed.body_count,
            "is_watertight": parsed.is_watertight,
            "is_point_cloud": False,
            "dim_x": parsed.dim_x,
            "dim_y": parsed.dim_y,
            "dim_z": parsed.dim_z,
            "volume_cm3": parsed.volume_cm3,
            "area_cm2": parsed.area_cm2,
            "can_render_3d": True,
            "thumb_path": "",
            "preview_glb_path": "",
            "extra_meta": parsed.extra_meta,
        }
    )
    rec = db.get_model(model_id)
    assert rec is not None
    res = build_anatomical_print_model(
        db,
        rec,
        {
            "mode": "biomechanical_3mf",
            "threshold_mode": "hu",
            "threshold_hu": 300.0,
            "max_bones": 4,
            "include_discs": True,
            "include_tendons": True,
            "mechanical_anchors": True,
        },
        output_dir=tmp_path / "out",
    )
    assert res["ok"] is True
    assert res["dual_material"] is True
    assert res["is_watertight"] is True
    assert Path(res["output_path"]).suffix.lower() == ".3mf"


def test_export_webgl_volume_brick_header_and_size(tmp_path: Path) -> None:
    # Create a large-ish synthetic volume (40, 160, 160) to verify <= max_dim resampling and <= 2.1 MB cap
    vol = np.full((40, 160, 160), -1000.0, dtype=np.float32)
    vol[10:30, 40:120, 40:120] = 900.0
    nrrd_path = tmp_path / "brick_test.nrrd"
    write_stripped_nrrd(vol, (1.0, 0.5, 0.5), nrrd_path, compress=True)

    payload, meta = export_webgl_volume_brick(nrrd_path, max_dim=64, wl=300.0, ww=1500.0)
    assert len(payload) <= 2_100_000
    assert payload[:4] == b"PV3V"
    nx, ny, nz, sx, sy, sz = struct.unpack("<IIIfff", payload[4:28])
    assert nx <= 64 and ny <= 64 and nz <= 64
    assert len(payload) == 28 + nx * ny * nz
    assert meta["dims_xyz"] == [nx, ny, nz]
    # Physical extents preserved
    assert abs(nx * sx - 160 * 0.5) < 1.0
    assert abs(ny * sy - 160 * 0.5) < 1.0
    assert abs(nz * sz - 40 * 1.0) < 1.0

    # Check voxel range is [0..255] with bone clearly brighter than air
    voxels = np.frombuffer(payload[28:], dtype=np.uint8).reshape((nz, ny, nx))
    assert int(voxels.min()) == 0
    assert int(voxels.max()) > 200


def test_osteotomy_alignment_connectors_pins_magnets_and_both_watertight() -> None:
    # Solid 30x30x30 mm synthetic bone block centered at origin
    block = manifold3d.Manifold.cube([30.0, 30.0, 30.0], True)
    base_vol = float(block.volume())

    # 1. Dowel pins + sockets in 'both' mode
    cfg_pins = normalize_osteotomy_cut(
        {
            "enabled": True,
            "axis": "z",
            "position_pct": 50.0,
            "keep": "both",
            "connectors": "pins",
            "connector_diameter_mm": 4.0,
            "connector_depth_mm": 3.0,
            "clearance_mm": 0.2,
            "connector_count": 2,
        }
    )
    assert cfg_pins is not None
    assert cfg_pins["keep"] == "both"
    assert cfg_pins["connectors"] == "pins"

    halves_pins = apply_osteotomy_with_connectors(block, cfg_pins)
    assert set(halves_pins.keys()) == {"below", "above"}
    below_p, above_p = halves_pins["below"], halves_pins["above"]
    assert below_p.status() == manifold3d.Error.NoError
    assert above_p.status() == manifold3d.Error.NoError
    # Below has added male dowel pins (> half volume); above has carved female sockets (< half volume)
    assert float(below_p.volume()) > base_vol * 0.5 + 10.0
    assert float(above_p.volume()) < base_vol * 0.5 - 10.0
    # Print bed offset >= 6.0 mm and zero intersection
    b_bb = below_p.bounding_box()
    a_bb = above_p.bounding_box()
    assert (a_bb[0] - b_bb[3]) >= 5.99
    assert (below_p ^ above_p).is_empty()

    # 2. Mirrored magnet pockets in 'both' mode along X axis
    cfg_mag = normalize_osteotomy_cut(
        {
            "enabled": True,
            "axis": "x",
            "position_pct": 50.0,
            "keep": "both",
            "connectors": "magnets",
            "connector_diameter_mm": 5.0,
            "connector_depth_mm": 3.0,
            "clearance_mm": 0.2,
            "connector_count": 2,
        }
    )
    assert cfg_mag is not None
    halves_mag = apply_osteotomy_with_connectors(block, cfg_mag)
    assert set(halves_mag.keys()) == {"below", "above"}
    below_m, above_m = halves_mag["below"], halves_mag["above"]
    assert below_m.status() == manifold3d.Error.NoError
    assert above_m.status() == manifold3d.Error.NoError
    # Both halves have carved magnet pockets (< half volume)
    assert float(below_m.volume()) < base_vol * 0.5 - 20.0
    assert float(above_m.volume()) < base_vol * 0.5 - 20.0
    assert (above_m.bounding_box()[0] - below_m.bounding_box()[3]) >= 5.99

    # 3. Thin wall safety: a 4 mm thin bone slab must NOT get 4 mm diameter pins (inset >= 3.2 mm impossible)
    thin_wall = manifold3d.Manifold.cube([4.0, 30.0, 30.0], True)
    halves_thin = apply_osteotomy_with_connectors(thin_wall, cfg_pins)
    assert halves_thin["below"].status() == manifold3d.Error.NoError
    assert halves_thin["above"].status() == manifold3d.Error.NoError
    # No pins placed on thin wall so volumes stay ~equal to half
    assert abs(float(halves_thin["below"].volume()) - float(thin_wall.volume()) * 0.5) < 1.0


def test_dentavault_bridge_zero_phi_dicom_and_nifti(tmp_path: Path) -> None:
    inbox = tmp_path / "dentavault_inbox"

    # 1. DICOM series handoff
    dcm_first = _make_synthetic_dicom_series(tmp_path / "raw_patient_folder", slices=6)
    res_dcm = export_anonymized_to_dentavault(dcm_first, dentavault_inbox_dir=inbox)
    assert res_dcm["ok"] is True
    assert res_dcm["anon_id"].startswith("ANON-")
    assert res_dcm["exported_files"] == 6
    handoff_dir = Path(res_dcm["handoff_dir"])
    assert handoff_dir.is_dir()
    assert handoff_dir.name.startswith(f"{res_dcm['anon_id']}_")

    manifest_text = (handoff_dir / "handoff_manifest.json").read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    assert manifest["phi_stripped"] is True
    assert manifest["exported_files"] == 6
    assert "TESTPATIENT" not in manifest_text
    assert "raw_patient_folder" not in manifest_text

    # Verify exported DICOM files have zero synthetic PHI
    exported_dcms = list(handoff_dir.rglob("*.dcm"))
    assert len(exported_dcms) == 6
    ds_out = pydicom.dcmread(str(exported_dcms[0]))
    assert str(ds_out.PatientName) == res_dcm["anon_id"]
    assert str(ds_out.PatientID) == res_dcm["anon_id"]
    assert "TESTPATIENT" not in str(getattr(ds_out, "SeriesDescription", ""))

    # 2. NIfTI handoff (with injected header comment that must be stripped in output)
    vol = _make_synthetic_bone_volume((10, 12, 12))
    raw_nii = tmp_path / "secret_patient_name.nii"
    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<8h", hdr, 40, 3, 12, 12, 10, 1, 1, 1, 1)
    struct.pack_into("<hh", hdr, 70, 16, 32)
    struct.pack_into("<8f", hdr, 76, 1.0, 1.0, 1.0, 1.0, 0.0, 0.0, 0.0, 0.0)
    struct.pack_into("<3f", hdr, 108, 352.0, 1.0, 0.0)
    hdr[148:180] = b"SECRET_PHI_HEADER_COMMENT".ljust(32, b"\x00")
    hdr[344:348] = b"n+1\x00"
    raw_nii.write_bytes(bytes(hdr) + vol.astype("<f4").tobytes(order="C"))

    res_nii = export_anonymized_to_dentavault(raw_nii, dentavault_inbox_dir=inbox)
    assert res_nii["ok"] is True
    assert res_nii["anon_id"].startswith("ANON-NII-")
    assert res_nii["exported_files"] == 1
    nii_handoff = Path(res_nii["handoff_dir"])
    out_nii_gz = nii_handoff / f"{res_nii['anon_id']}.nii.gz"
    assert out_nii_gz.is_file()
    raw_out_bytes = gzip.decompress(out_nii_gz.read_bytes())
    assert b"SECRET_PHI_HEADER_COMMENT" not in raw_out_bytes
    nii_manifest_text = (nii_handoff / "handoff_manifest.json").read_text(encoding="utf-8")
    assert "secret_patient_name" not in nii_manifest_text
