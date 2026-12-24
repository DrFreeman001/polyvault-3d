"""Dental CBCT & General Medical Radiology DICOM 3D Volume, MPR & Isosurface Engine."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pydicom
import trimesh
from PIL import Image, ImageDraw, ImageFont
from skimage.measure import marching_cubes

WINDOW_PRESETS: dict[str, dict[str, Any]] = {
    "dental_bone": {"label_en": "Dental Enamel / Cortical Bone", "label_fr": "Émail Dentaire / Os Cortical", "wl": 800.0, "ww": 2500.0},
    "cbct_trabecular": {"label_en": "CBCT Trabecular Bone", "label_fr": "Os Trabéculaire / CBCT", "wl": 300.0, "ww": 1500.0},
    "soft_tissue": {"label_en": "Soft Tissue", "label_fr": "Tissus Mous", "wl": 40.0, "ww": 400.0},
    "lung": {"label_en": "Lung", "label_fr": "Poumons", "wl": -600.0, "ww": 1500.0},
    "brain": {"label_en": "Brain", "label_fr": "Cerveau", "wl": 40.0, "ww": 80.0},
}


@dataclass
class DicomSeriesInfo:
    series_uid: str
    study_uid: str
    modality: str
    series_description: str
    patient_label: str
    anonymized: bool
    slice_paths: list[Path] = field(default_factory=list)
    spacing_mm: tuple[float, float, float] = (1.0, 1.0, 1.0)  # (dz, dy, dx)
    shape_zyx: tuple[int, int, int] = (0, 0, 0)


def _safe_float(val: Any, default: float) -> float:
    try:
        return float(val)
    except Exception:
        return default


def scan_dicom_series(root_dir: Path, anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Scan a directory for DICOM (.dcm / .dicom) slices and group them into 3D Series volumes."""
    root = Path(root_dir)
    grouped: dict[str, list[tuple[float, int, Path, pydicom.Dataset]]] = {}

    for fp in root.rglob("*"):
        if not fp.is_file():
            continue
        if fp.suffix.lower() not in (".dcm", ".dicom"):
            continue
        try:
            ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
        except Exception:
            continue
        suid = str(getattr(ds, "SeriesInstanceUID", "") or fp.parent.name)
        ipp = getattr(ds, "ImagePositionPatient", None)
        z_pos = _safe_float(ipp[2], 0.0) if (ipp is not None and len(ipp) >= 3) else 0.0
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        grouped.setdefault(suid, []).append((z_pos, inst_num, fp, ds))

    series_list: list[DicomSeriesInfo] = []
    for suid, entries in grouped.items():
        # Sort by physical Z position first, then InstanceNumber
        entries.sort(key=lambda x: (x[0], x[1], x[2].name))
        ref_ds = entries[0][3]
        study_uid = str(getattr(ref_ds, "StudyInstanceUID", ""))
        modality = str(getattr(ref_ds, "Modality", "CT"))
        desc = str(getattr(ref_ds, "SeriesDescription", "") or f"{modality} Series")

        if anonymize:
            patient_label = f"ANON-{suid[-8:]}"
        else:
            patient_label = str(getattr(ref_ds, "PatientName", "Unknown"))

        ps = getattr(ref_ds, "PixelSpacing", None)
        dy = _safe_float(ps[0], 1.0) if (ps is not None and len(ps) >= 2) else 1.0
        dx = _safe_float(ps[1], 1.0) if (ps is not None and len(ps) >= 2) else 1.0
        if len(entries) >= 2 and abs(entries[1][0] - entries[0][0]) > 1e-4:
            dz = abs(entries[1][0] - entries[0][0])
        else:
            dz = _safe_float(getattr(ref_ds, "SliceThickness", 1.0), 1.0)

        rows = int(_safe_float(getattr(ref_ds, "Rows", 0), 0))
        cols = int(_safe_float(getattr(ref_ds, "Columns", 0), 0))
        series_list.append(
            DicomSeriesInfo(
                series_uid=suid,
                study_uid=study_uid,
                modality=modality,
                series_description=desc,
                patient_label=patient_label,
                anonymized=anonymize,
                slice_paths=[e[2] for e in entries],
                spacing_mm=(round(dz, 4), round(dy, 4), round(dx, 4)),
                shape_zyx=(len(entries), rows, cols),
            )
        )
    return series_list


def load_hu_volume(series: DicomSeriesInfo) -> np.ndarray:
    """Stack sorted DICOM slices into a calibrated 3D Hounsfield Unit (HU) float32 volume (Z, Y, X)."""
    slices: list[np.ndarray] = []
    for sp in series.slice_paths:
        ds = pydicom.dcmread(str(sp), force=True)
        arr = ds.pixel_array.astype(np.float32)
        slope = _safe_float(getattr(ds, "RescaleSlope", 1.0), 1.0)
        intercept = _safe_float(getattr(ds, "RescaleIntercept", 0.0), 0.0)
        slices.append(arr * slope + intercept)
    if not slices:
        raise ValueError("DICOM series contains no readable pixel slices")
    return np.stack(slices, axis=0)


def _apply_hu_window(slice_2d: np.ndarray, wl: float, ww: float) -> Image.Image:
    low = wl - ww * 0.5
    high = wl + ww * 0.5
    norm = np.clip((slice_2d - low) / max(high - low, 1e-4), 0.0, 1.0)
    u8 = (norm * 255.0).astype(np.uint8)
    return Image.fromarray(u8, mode="L").convert("RGB")


def render_mpr_orthoslices_png(
    series: DicomSeriesInfo,
    out_png: Path,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
) -> Path:
    """Render a 2x2 MPR (Axial, Coronal, Sagittal + HU metadata) PNG preview."""
    vol = load_hu_volume(series)
    nz, ny, nx = vol.shape
    axial = _apply_hu_window(vol[nz // 2, :, :], window_center, window_width)
    coronal = _apply_hu_window(vol[:, ny // 2, :][::-1, :], window_center, window_width)
    sagittal = _apply_hu_window(vol[:, :, nx // 2][::-1, :], window_center, window_width)

    half = size // 2
    canvas = Image.new("RGB", (size, size), (10, 13, 22))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("segoeui.ttf", 14)
    except Exception:
        font = ImageFont.load_default()

    panels = [("Axial", axial, (0, 0)), ("Coronal", coronal, (half, 0)), ("Sagittal", sagittal, (0, half))]
    for label, im, (ox, oy) in panels:
        im_fit = im.resize((half - 4, half - 4), Image.Resampling.BILINEAR)
        canvas.paste(im_fit, (ox + 2, oy + 2))
        draw.rectangle((ox + 2, oy + 2, ox + half - 2, oy + half - 2), outline=(56, 189, 248))
        draw.text((ox + 8, oy + 6), label, fill=(56, 189, 248), font=font)

    # Bottom-right clinical metadata card
    mx, my = half + 12, half + 14
    info_lines = [
        f"Modality: {series.modality}",
        f"Patient: {series.patient_label}",
        f"Volume: {nx}x{ny}x{nz}",
        f"Voxel: {series.spacing_mm[2]:.2f}x{series.spacing_mm[1]:.2f}x{series.spacing_mm[0]:.2f} mm",
        f"WL/WW: {int(window_center)} / {int(window_width)} HU",
        f"HU range: {int(vol.min())} .. {int(vol.max())}",
    ]
    for i, line in enumerate(info_lines):
        draw.text((mx, my + i * 24), line, fill=(226, 232, 240), font=font)

    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png, format="PNG", optimize=True)
    return out_png


def extract_dicom_isosurface_glb(
    series: DicomSeriesInfo,
    out_glb: Path,
    threshold_hu: float = 350.0,
) -> dict[str, Any]:
    """Reconstruct a 3D bone/dental anatomical surface mesh via Marching Cubes and export binary GLB."""
    vol = load_hu_volume(series)
    if vol.shape[0] < 2 or vol.shape[1] < 2 or vol.shape[2] < 2:
        raise ValueError("At least 2x2x2 voxels are required for 3D isosurface reconstruction")

    # Pad volume with air (-1000 HU) so open boundaries close cleanly
    padded = np.pad(vol, pad_width=1, mode="constant", constant_values=-1000.0)
    verts, faces, _, _ = marching_cubes(padded, level=float(threshold_hu), spacing=series.spacing_mm)
    # Reorder (z, y, x) -> (x, y, z)
    verts_xyz = verts[:, [2, 1, 0]]
    mesh = trimesh.Trimesh(vertices=verts_xyz, faces=faces, process=False)
    mesh.visual.face_colors = np.tile(np.array([235, 224, 200, 255], dtype=np.uint8), (len(faces), 1))

    out_glb.parent.mkdir(parents=True, exist_ok=True)
    glb_bytes = trimesh.Scene(mesh).export(file_type="glb")
    out_glb.write_bytes(glb_bytes)
    extents = mesh.extents
    return {
        "glb_path": str(out_glb),
        "threshold_hu": threshold_hu,
        "vertex_count": int(len(mesh.vertices)),
        "face_count": int(len(mesh.faces)),
        "dim_x": round(float(extents[0]), 2),
        "dim_y": round(float(extents[1]), 2),
        "dim_z": round(float(extents[2]), 2),
    }
