"""Dental CBCT & General Medical Radiology DICOM 3D Volume, MPR & Isosurface Engine."""

from __future__ import annotations

import hashlib
import io
import re
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pydicom
import trimesh
from PIL import Image, ImageDraw, ImageFont
from skimage.measure import marching_cubes

RADIOLOGY_DICOM_EXTS: tuple[str, ...] = (".dcm", ".dicom", ".pano", ".rvg")

WINDOW_PRESETS: dict[str, dict[str, Any]] = {
    "dental_bone": {"label_en": "Dental Enamel / Cortical Bone", "label_fr": "Émail Dentaire / Os Cortical", "wl": 800.0, "ww": 2500.0},
    "cbct_trabecular": {"label_en": "CBCT Trabecular Bone", "label_fr": "Os Trabéculaire / CBCT", "wl": 300.0, "ww": 1500.0},
    "soft_tissue": {"label_en": "Soft Tissue", "label_fr": "Tissus Mous", "wl": 40.0, "ww": 400.0},
    "lung": {"label_en": "Lung", "label_fr": "Poumons", "wl": -600.0, "ww": 1500.0},
    "brain": {"label_en": "Brain", "label_fr": "Cerveau", "wl": 40.0, "ww": 80.0},
}


def compute_dynamic_window_presets(
    series: DicomSeriesInfo,
    vol: np.ndarray,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Return (presets, recommended_key), auto-computing percentile WL/WW presets for MRI or non-HU CBCT."""
    mod = str(series.modality or "").strip().upper()
    v_min = float(vol.min())
    is_mri_or_non_hu = (mod in ("MR", "PX", "IO", "DX", "CR", "OT")) or (v_min >= -50.0)
    if is_mri_or_non_hu:
        p1, p50, p99 = [float(x) for x in np.percentile(vol, [1.0, 50.0, 99.5])]
        span = max(10.0, p99 - p1)
        dyn: dict[str, dict[str, Any]] = {
            "mri_auto": {
                "label_en": "MRI / Signal Auto-Contrast",
                "label_fr": "IRM / Signal Auto-Contraste",
                "wl": round((p1 + p99) * 0.5, 1),
                "ww": round(span, 1),
            },
            "mri_t2_fluid": {
                "label_en": "MRI T2 / Cartilage & Fluid",
                "label_fr": "IRM T2 / Cartilage & Liquide",
                "wl": round(p1 + 0.68 * span, 1),
                "ww": round(max(10.0, 0.55 * span), 1),
            },
            "mri_soft_detail": {
                "label_en": "MRI Soft-Tissue Detail",
                "label_fr": "IRM Détail Tissulaire",
                "wl": round(p50, 1),
                "ww": round(max(10.0, 0.75 * span), 1),
            },
        }
        dyn.update(WINDOW_PRESETS)
        return dyn, "mri_auto"
    return dict(WINDOW_PRESETS), "dental_bone"

_VOLUME_CACHE_LOCK = threading.Lock()
_VOLUME_LRU_CACHE: OrderedDict[tuple[str, str, int], tuple[DicomSeriesInfo, np.ndarray]] = OrderedDict()
_VOLUME_CACHE_MAX = 2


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


def _scrub_phi_desc(text: str, raw_name: str, raw_id: str) -> str:
    out = str(text or "")
    if not out:
        return out
    for raw in (raw_name, raw_id):
        for tok in re.split(r"[\s^_,;/\\\-]+", str(raw or "").strip()):
            if len(tok) >= 3:
                out = re.sub(re.escape(tok), "", out, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", out).strip(" -_/")


def _build_series_from_files(file_paths: list[Path], anonymize: bool = True) -> list[DicomSeriesInfo]:
    grouped: dict[str, list[tuple[float, int, Path, pydicom.Dataset]]] = {}
    for fp in file_paths:
        if not fp.is_file() or fp.suffix.lower() not in RADIOLOGY_DICOM_EXTS:
            continue
        try:
            ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
        except Exception:
            continue
        suid = str(getattr(ds, "SeriesInstanceUID", "") or fp.stem)
        # Single-frame 2D radiographs (.pano / .rvg) stay distinct per file
        if fp.suffix.lower() in (".pano", ".rvg"):
            suid = str(getattr(ds, "SOPInstanceUID", "") or suid or fp.name)
        ipp = getattr(ds, "ImagePositionPatient", None)
        z_pos = _safe_float(ipp[2], 0.0) if (ipp is not None and len(ipp) >= 3) else 0.0
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        grouped.setdefault(suid, []).append((z_pos, inst_num, fp, ds))

    series_list: list[DicomSeriesInfo] = []
    for suid, entries in grouped.items():
        entries.sort(key=lambda x: (x[0], x[1], x[2].name))
        ref_ds = entries[0][3]
        study_uid = str(getattr(ref_ds, "StudyInstanceUID", ""))
        modality = str(getattr(ref_ds, "Modality", "CT") or "CT").upper()
        raw_name = str(getattr(ref_ds, "PatientName", "") or "")
        raw_pid = str(getattr(ref_ds, "PatientID", "") or "")
        raw_desc = str(getattr(ref_ds, "SeriesDescription", "") or f"{modality} Series")
        desc = _scrub_phi_desc(raw_desc, raw_name, raw_pid) or f"{modality} Series"

        if anonymize:
            key = f"polyvault-anon|{raw_pid}|{raw_name}|{study_uid}".encode("utf-8", errors="ignore")
            patient_label = f"ANON-{hashlib.blake2b(key, digest_size=4).hexdigest().upper()}"
        else:
            patient_label = raw_name or "Unknown"

        ps = getattr(ref_ds, "PixelSpacing", None) or getattr(ref_ds, "ImagerPixelSpacing", None)
        dy = _safe_float(ps[0], 0.2 if modality in ("PX", "IO") else 1.0) if (ps is not None and len(ps) >= 2) else (0.2 if modality in ("PX", "IO") else 1.0)
        dx = _safe_float(ps[1], 0.2 if modality in ("PX", "IO") else 1.0) if (ps is not None and len(ps) >= 2) else (0.2 if modality in ("PX", "IO") else 1.0)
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


def scan_dicom_series(root_dir: Path, anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Recursively scan a directory for DICOM (.dcm/.dicom/.pano/.rvg) files and group into Series."""
    root = Path(root_dir)
    files = [fp for fp in root.rglob("*") if fp.is_file() and fp.suffix.lower() in RADIOLOGY_DICOM_EXTS]
    return _build_series_from_files(files, anonymize=anonymize)


def group_dicom_dir_shallow(dir_path: Path, anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Group direct DICOM (.dcm/.dicom/.pano/.rvg) files inside a single directory (non-recursive)."""
    folder = Path(dir_path)
    if not folder.is_dir():
        return []
    files = [fp for fp in folder.iterdir() if fp.is_file() and fp.suffix.lower() in RADIOLOGY_DICOM_EXTS]
    return _build_series_from_files(files, anonymize=anonymize)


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


def get_cached_series_from_file(
    slice_file: Path,
    *,
    anonymize: bool = True,
) -> tuple[DicomSeriesInfo, np.ndarray]:
    """Resolve the full DICOM series containing slice_file and return (DicomSeriesInfo, HU volume) via 2-entry LRU cache."""
    fp = Path(slice_file).resolve()
    if not fp.is_file():
        raise FileNotFoundError(f"Fichier DICOM introuvable : {fp}")
    ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
    if fp.suffix.lower() in (".pano", ".rvg"):
        target_uid = str(getattr(ds, "SOPInstanceUID", "") or getattr(ds, "SeriesInstanceUID", "") or fp.name)
        series_list = _build_series_from_files([fp], anonymize=anonymize)
    else:
        target_uid = str(getattr(ds, "SeriesInstanceUID", "") or fp.parent.name)
        series_list = group_dicom_dir_shallow(fp.parent, anonymize=anonymize)
    matched = next((s for s in series_list if s.series_uid == target_uid), None)
    if matched is None:
        if series_list:
            matched = series_list[0]
        else:
            raise ValueError(f"Aucune série DICOM lisible dans {fp.parent}")

    cache_key = (str(fp.parent), matched.series_uid, len(matched.slice_paths))
    with _VOLUME_CACHE_LOCK:
        cached = _VOLUME_LRU_CACHE.get(cache_key)
        if cached is not None:
            _VOLUME_LRU_CACHE.move_to_end(cache_key)
            return cached

    vol = load_hu_volume(matched)
    with _VOLUME_CACHE_LOCK:
        _VOLUME_LRU_CACHE[cache_key] = (matched, vol)
        _VOLUME_LRU_CACHE.move_to_end(cache_key)
        while len(_VOLUME_LRU_CACHE) > _VOLUME_CACHE_MAX:
            _VOLUME_LRU_CACHE.popitem(last=False)
    return matched, vol


def _apply_hu_window(slice_2d: np.ndarray, wl: float, ww: float) -> Image.Image:
    low = wl - ww * 0.5
    high = wl + ww * 0.5
    norm = np.clip((slice_2d - low) / max(high - low, 1e-4), 0.0, 1.0)
    u8 = (norm * 255.0).astype(np.uint8)
    return Image.fromarray(u8, mode="L").convert("RGB")


def _render_mpr_orthoslices_image(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
) -> Image.Image:
    nz, ny, nx = vol.shape
    canvas = Image.new("RGB", (size, size), (10, 13, 22))
    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("segoeui.ttf", 14)
    except Exception:
        font = ImageFont.load_default()

    # Dedicated widescreen clinical card for 2D Panoramic (.pano / PX) & Intra-Oral (.rvg / IO) radiographs
    if nz == 1:
        im2d = _apply_hu_window(vol[0, :, :], window_center, window_width)
        box_w = size - 16
        box_h = int(size * 0.74)
        aspect = max(nx, 1) / max(ny, 1)
        if (box_w / max(box_h, 1)) >= aspect:
            th = box_h
            tw = max(32, int(round(th * aspect)))
        else:
            tw = box_w
            th = max(32, int(round(tw / aspect)))
        im_fit = im2d.resize((tw, th), Image.Resampling.BILINEAR)
        ox = (size - tw) // 2
        oy = 8 + (box_h - th) // 2
        canvas.paste(im_fit, (ox, oy))
        draw.rectangle((ox, oy, ox + tw, oy + th), outline=(56, 189, 248))
        info_y = int(size * 0.78)
        draw.text((14, info_y), f"Modality: {series.modality} (2D) · Patient: {series.patient_label}", fill=(56, 189, 248), font=font)
        draw.text((14, info_y + 24), f"Resolution: {nx}x{ny} px · WL/WW: {int(window_center)} / {int(window_width)}", fill=(226, 232, 240), font=font)
        return canvas

    axial = _apply_hu_window(vol[nz // 2, :, :], window_center, window_width)
    coronal = _apply_hu_window(vol[:, ny // 2, :][::-1, :], window_center, window_width)
    sagittal = _apply_hu_window(vol[:, :, nx // 2][::-1, :], window_center, window_width)

    half = size // 2

    panels = [("Axial", axial, (0, 0)), ("Coronal", coronal, (half, 0)), ("Sagittal", sagittal, (0, half))]
    for label, im, (ox, oy) in panels:
        im_fit = im.resize((half - 4, half - 4), Image.Resampling.BILINEAR)
        canvas.paste(im_fit, (ox + 2, oy + 2))
        draw.rectangle((ox + 2, oy + 2, ox + half - 2, oy + half - 2), outline=(56, 189, 248))
        draw.text((ox + 8, oy + 6), label, fill=(56, 189, 248), font=font)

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
    return canvas


def render_mpr_orthoslices_png_bytes(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
) -> bytes:
    """Render a 2x2 MPR preview directly into PNG bytes."""
    im = _render_mpr_orthoslices_image(series, vol, window_center=window_center, window_width=window_width, size=size)
    buf = io.BytesIO()
    im.save(buf, format="PNG", optimize=True)
    return buf.getvalue()


def render_mpr_orthoslices_png(
    series: DicomSeriesInfo,
    out_png: Path,
    window_center: float = 800.0,
    window_width: float = 2500.0,
    size: int = 512,
) -> Path:
    """Render a 2x2 MPR (Axial, Coronal, Sagittal + HU metadata) PNG preview."""
    vol = load_hu_volume(series)
    canvas = _render_mpr_orthoslices_image(series, vol, window_center=window_center, window_width=window_width, size=size)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    canvas.save(out_png, format="PNG", optimize=True)
    return out_png


def render_single_mpr_slice_png_bytes(
    series: DicomSeriesInfo,
    vol: np.ndarray,
    *,
    plane: str = "axial",
    index: int | None = None,
    wl: float = 800.0,
    ww: float = 2500.0,
    size: int = 360,
) -> bytes:
    """Render a single calibrated Axial/Coronal/Sagittal MPR slice preserving physical mm aspect ratio."""
    nz, ny, nx = vol.shape
    dz, dy, dx = series.spacing_mm
    p = str(plane or "axial").strip().lower()

    if p == "coronal":
        idx = (ny // 2) if index is None else max(0, min(ny - 1, int(index)))
        sl = vol[:, idx, :][::-1, :]
        phys_w, phys_h = max(nx * dx, 1e-3), max(nz * dz, 1e-3)
        label = f"Coronal Y {idx + 1}/{ny}"
    elif p == "sagittal":
        idx = (nx // 2) if index is None else max(0, min(nx - 1, int(index)))
        sl = vol[:, :, idx][::-1, :]
        phys_w, phys_h = max(ny * dy, 1e-3), max(nz * dz, 1e-3)
        label = f"Sagittal X {idx + 1}/{nx}"
    else:
        idx = (nz // 2) if index is None else max(0, min(nz - 1, int(index)))
        sl = vol[idx, :, :]
        phys_w, phys_h = max(nx * dx, 1e-3), max(ny * dy, 1e-3)
        label = f"Axial Z {idx + 1}/{nz}"

    im = _apply_hu_window(sl, wl, ww)
    aspect = phys_w / phys_h
    pad = 8
    inner = max(64, int(size) - pad * 2)
    if aspect >= 1.0:
        tw, th = inner, max(16, int(round(inner / aspect)))
    else:
        th, tw = inner, max(16, int(round(inner * aspect)))

    im_fit = im.resize((tw, th), Image.Resampling.BILINEAR)
    canvas = Image.new("RGB", (size, size), (10, 13, 22))
    ox = (size - tw) // 2
    oy = (size - th) // 2
    canvas.paste(im_fit, (ox, oy))

    draw = ImageDraw.Draw(canvas)
    try:
        font = ImageFont.truetype("segoeui.ttf", 12)
    except Exception:
        font = ImageFont.load_default()
    draw.rectangle((1, 1, size - 2, size - 2), outline=(56, 189, 248))
    draw.text((8, 6), f"{label} · WL {int(wl)} / WW {int(ww)}", fill=(56, 189, 248), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def extract_dicom_isosurface_glb(
    series: DicomSeriesInfo,
    out_glb: Path,
    threshold_hu: float = 350.0,
    vol: np.ndarray | None = None,
) -> dict[str, Any]:
    """Reconstruct a 3D bone/dental anatomical surface mesh via Marching Cubes and export binary GLB."""
    volume = vol if vol is not None else load_hu_volume(series)
    if volume.shape[0] < 2 or volume.shape[1] < 2 or volume.shape[2] < 2:
        raise ValueError("At least 2x2x2 voxels are required for 3D isosurface reconstruction")

    padded = np.pad(volume, pad_width=1, mode="constant", constant_values=-1000.0)
    verts, faces, _, _ = marching_cubes(padded, level=float(threshold_hu), spacing=series.spacing_mm)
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
