"""Dental CBCT & General Medical Radiology DICOM 3D Volume, MPR & Isosurface Engine."""

from __future__ import annotations

import hashlib
import io
import math
import os
import re
import struct
import sys
import threading
from collections import OrderedDict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# Ensure frozen PyInstaller executables locate bundled GDCM XML dictionaries before importing pydicom/gdcm
if getattr(sys, "frozen", False):
    _gdcm_xml = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent)) / "_gdcm" / "XML"
    if _gdcm_xml.is_dir():
        os.environ.setdefault("GDCM_RESOURCES_PATH", str(_gdcm_xml))

import numpy as np
import pydicom
import trimesh
from PIL import Image, ImageDraw, ImageFont
from scipy import ndimage
from skimage.measure import marching_cubes

from backend.nifti_nrrd_loader import is_nifti_nrrd_path, load_nifti_or_nrrd

RADIOLOGY_DICOM_EXTS: tuple[str, ...] = (".dcm", ".dicom", ".pano", ".rvg")
RADIOLOGY_VOLUME_EXTS: tuple[str, ...] = (".nii", ".nii.gz", ".nrrd")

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


def group_dicom_dir_fast(dcm_files: list[Path], anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Fast homogeneous CBCT folder grouper using 4-slice header sampling, with automatic full fallback on mixed folders."""
    files_sorted = sorted(
        (fp for fp in dcm_files if fp.is_file() and fp.suffix.lower() in (".dcm", ".dicom")),
        key=lambda p: p.name.lower(),
    )
    if not files_sorted:
        return []
    if len(files_sorted) < 12:
        return _build_series_from_files(files_sorted, anonymize=anonymize)

    probe_idxs = [0, 1, len(files_sorted) // 2, len(files_sorted) - 1]
    probes: list[tuple[int, Path, pydicom.Dataset, str, str, int, int, float, int]] = []
    for idx in probe_idxs:
        fp = files_sorted[idx]
        try:
            ds = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
        except Exception:
            return _build_series_from_files(files_sorted, anonymize=anonymize)
        suid = str(getattr(ds, "SeriesInstanceUID", "") or "")
        mod = str(getattr(ds, "Modality", "CT") or "CT").upper()
        rows = int(_safe_float(getattr(ds, "Rows", 0), 0))
        cols = int(_safe_float(getattr(ds, "Columns", 0), 0))
        ipp = getattr(ds, "ImagePositionPatient", None)
        z_pos = _safe_float(ipp[2], 0.0) if (ipp is not None and len(ipp) >= 3) else 0.0
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        probes.append((idx, fp, ds, suid, mod, rows, cols, z_pos, inst_num))

    ref_suid = probes[0][3]
    ref_sig = (probes[0][4], probes[0][5], probes[0][6])
    if not ref_suid or any(p[3] != ref_suid or (p[4], p[5], p[6]) != ref_sig for p in probes[1:]):
        return _build_series_from_files(files_sorted, anonymize=anonymize)

    # Order ascending by physical Z (or InstanceNumber)
    z0, z1, z_last = probes[0][7], probes[1][7], probes[-1][7]
    inst0, inst_last = probes[0][8], probes[-1][8]
    ordered_paths = list(files_sorted)
    if (abs(z_last - z0) > 1e-4 and z_last < z0) or (abs(z_last - z0) <= 1e-4 and inst_last < inst0):
        ordered_paths.reverse()

    ref_ds = probes[0][2]
    study_uid = str(getattr(ref_ds, "StudyInstanceUID", ""))
    modality = ref_sig[0]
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
    dy = _safe_float(ps[0], 1.0) if (ps is not None and len(ps) >= 2) else 1.0
    dx = _safe_float(ps[1], 1.0) if (ps is not None and len(ps) >= 2) else 1.0
    if abs(z1 - z0) > 1e-4:
        dz = abs(z1 - z0)
    elif abs(z_last - z0) > 1e-4 and len(ordered_paths) > 1:
        dz = abs(z_last - z0) / (len(ordered_paths) - 1)
    else:
        dz = _safe_float(getattr(ref_ds, "SliceThickness", 1.0), 1.0)

    return [
        DicomSeriesInfo(
            series_uid=ref_suid,
            study_uid=study_uid,
            modality=modality,
            series_description=desc,
            patient_label=patient_label,
            anonymized=anonymize,
            slice_paths=ordered_paths,
            spacing_mm=(round(dz, 4), round(dy, 4), round(dx, 4)),
            shape_zyx=(len(ordered_paths), ref_sig[1], ref_sig[2]),
        )
    ]


def group_dicom_dir_shallow(dir_path: Path, anonymize: bool = True) -> list[DicomSeriesInfo]:
    """Group direct DICOM (.dcm/.dicom/.pano/.rvg) files inside a single directory (non-recursive)."""
    folder = Path(dir_path)
    if not folder.is_dir():
        return []
    files = [fp for fp in folder.iterdir() if fp.is_file() and fp.suffix.lower() in RADIOLOGY_DICOM_EXTS]
    return _build_series_from_files(files, anonymize=anonymize)


def load_hu_volume(series: DicomSeriesInfo) -> np.ndarray:
    """Stack sorted DICOM slices (or load NIfTI/NRRD 3D volume) into a calibrated float32 volume (Z, Y, X)."""
    if len(series.slice_paths) == 1 and is_nifti_nrrd_path(series.slice_paths[0]):
        vol, _, _ = load_nifti_or_nrrd(series.slice_paths[0])
        return vol
    loaded: list[tuple[float, int, str, np.ndarray]] = []
    for sp in series.slice_paths:
        ds = pydicom.dcmread(str(sp), force=True)
        arr = ds.pixel_array.astype(np.float32)
        slope = _safe_float(getattr(ds, "RescaleSlope", 1.0), 1.0)
        intercept = _safe_float(getattr(ds, "RescaleIntercept", 0.0), 0.0)
        ipp = getattr(ds, "ImagePositionPatient", None)
        z_pos = _safe_float(ipp[2], 0.0) if (ipp is not None and len(ipp) >= 3) else 0.0
        inst_num = int(_safe_float(getattr(ds, "InstanceNumber", 0), 0.0))
        loaded.append((z_pos, inst_num, sp.name, arr * slope + intercept))
    if not loaded:
        raise ValueError("DICOM series contains no readable pixel slices")
    loaded.sort(key=lambda item: (item[0], item[1], item[2]))
    return np.stack([item[3] for item in loaded], axis=0)


def normalize_dicom_roi(roi: dict[str, Any] | None) -> dict[str, float] | None:
    """Validate normalized [0..1] 3D ROI bounds; returns None when full-volume or unset."""
    if not roi or not isinstance(roi, dict):
        return None
    try:
        x0 = max(0.0, min(0.95, float(roi.get("x0", 0.0))))
        x1 = max(x0 + 0.05, min(1.0, float(roi.get("x1", 1.0))))
        y0 = max(0.0, min(0.95, float(roi.get("y0", 0.0))))
        y1 = max(y0 + 0.05, min(1.0, float(roi.get("y1", 1.0))))
        z0 = max(0.0, min(0.95, float(roi.get("z0", 0.0))))
        z1 = max(z0 + 0.05, min(1.0, float(roi.get("z1", 1.0))))
    except Exception:
        return None
    if x0 <= 0.001 and x1 >= 0.999 and y0 <= 0.001 and y1 >= 0.999 and z0 <= 0.001 and z1 >= 0.999:
        return None
    return {"x0": round(x0, 4), "x1": round(x1, 4), "y0": round(y0, 4), "y1": round(y1, 4), "z0": round(z0, 4), "z1": round(z1, 4)}


def crop_volume_to_roi(vol: np.ndarray, roi: dict[str, Any] | None) -> tuple[np.ndarray, tuple[int, int, int]]:
    """Crop a (Z, Y, X) volume using normalized [0..1] ROI bounds and return (sub_vol, (iz0, iy0, ix0))."""
    norm = normalize_dicom_roi(roi)
    if norm is None:
        return vol, (0, 0, 0)
    nz, ny, nx = vol.shape

    def _span(n: int, lo: float, hi: float) -> tuple[int, int]:
        if n <= 1:
            return 0, n
        min_vox = min(4, n)
        a = max(0, min(n - min_vox, int(round(lo * n))))
        b = max(a + min_vox, min(n, int(round(hi * n))))
        return a, b

    iz0, iz1 = _span(nz, norm["z0"], norm["z1"])
    iy0, iy1 = _span(ny, norm["y0"], norm["y1"])
    ix0, ix1 = _span(nx, norm["x0"], norm["x1"])
    return vol[iz0:iz1, iy0:iy1, ix0:ix1], (iz0, iy0, ix0)


def suppress_dental_metal_streaks(
    vol: np.ndarray,
    spacing_mm: tuple[float, float, float],
) -> np.ndarray:
    """Attenuate high-density dental CBCT metal starburst streaks (crowns/implants/amalgams) while preserving cortical bone."""
    if vol.size == 0 or float(vol.max()) < 1800.0:
        return vol
    p95, p992, p9985 = [float(x) for x in np.percentile(vol, [95.0, 99.2, 99.85])]
    v_max = float(vol.max())
    if v_max >= 3000.0 and p95 < 1600.0:
        metal_thresh = max(2400.0, min(p9985, p95 + 0.55 * (v_max - p95)))
    else:
        metal_thresh = max(2500.0, p9985)

    if not np.any(vol >= metal_thresh):
        return vol

    cleaned = vol.astype(np.float32, copy=True)
    min_xy = max(min(float(spacing_mm[1]), float(spacing_mm[2])), 0.1)
    halo_px = max(3, min(14, int(round(3.5 / min_xy))))
    cap_val = max(p992, 1600.0)
    open_struct = np.ones((2, 2), dtype=bool)

    for z in range(cleaned.shape[0]):
        sl = cleaned[z]
        raw_metal = sl >= metal_thresh
        if not np.any(raw_metal):
            continue
        metal_core = ndimage.binary_opening(raw_metal, structure=open_struct)
        if not np.any(metal_core):
            metal_core = raw_metal
        halo = ndimage.binary_dilation(metal_core, iterations=halo_px) & (~metal_core)
        local_med = ndimage.median_filter(np.minimum(sl, cap_val), size=5)
        streak_ceil = np.maximum(local_med + 250.0, p95 * 1.15)
        streak_mask = halo & (sl > streak_ceil)
        if np.any(streak_mask):
            sl[streak_mask] = local_med[streak_mask]
        sl[metal_core] = np.minimum(sl[metal_core], cap_val)
    return cleaned


def get_cached_series_from_file(
    slice_file: Path,
    *,
    anonymize: bool = True,
) -> tuple[DicomSeriesInfo, np.ndarray]:
    """Resolve the full DICOM series (or NIfTI/NRRD 3D volume) and return (DicomSeriesInfo, volume) via 2-entry LRU cache."""
    fp = Path(slice_file).resolve()
    if not fp.is_file():
        raise FileNotFoundError(f"Fichier radiologique introuvable : {fp}")

    if is_nifti_nrrd_path(fp):
        st = fp.stat()
        cache_key = (str(fp.parent), fp.name, int(st.st_size))
        with _VOLUME_CACHE_LOCK:
            cached = _VOLUME_LRU_CACHE.get(cache_key)
            if cached is not None:
                _VOLUME_LRU_CACHE.move_to_end(cache_key)
                return cached
        vol, spacing_mm, meta = load_nifti_or_nrrd(fp)
        nz, ny, nx = (int(vol.shape[0]), int(vol.shape[1]), int(vol.shape[2]))
        anon_id = str(meta["anon_id"])
        modality = str(meta.get("modality", "NIFTI"))
        matched = DicomSeriesInfo(
            series_uid=anon_id,
            study_uid=anon_id,
            modality=modality,
            series_description=f"{modality} 3D Volume ({nx}x{ny}x{nz})",
            patient_label=anon_id,
            anonymized=True,
            slice_paths=[fp],
            spacing_mm=spacing_mm,
            shape_zyx=(nz, ny, nx),
        )
        with _VOLUME_CACHE_LOCK:
            _VOLUME_LRU_CACHE[cache_key] = (matched, vol)
            _VOLUME_LRU_CACHE.move_to_end(cache_key)
            while len(_VOLUME_LRU_CACHE) > _VOLUME_CACHE_MAX:
                _VOLUME_LRU_CACHE.popitem(last=False)
        return matched, vol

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
    roi: dict[str, Any] | None = None,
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

    # Draw live 3D ROI crop box overlay when active
    norm_roi = normalize_dicom_roi(roi)
    if norm_roi is not None:
        if p == "coronal":
            rx0, rx1 = ox + int(round(norm_roi["x0"] * tw)), ox + int(round(norm_roi["x1"] * tw))
            ry0, ry1 = oy + int(round((1.0 - norm_roi["z1"]) * th)), oy + int(round((1.0 - norm_roi["z0"]) * th))
        elif p == "sagittal":
            rx0, rx1 = ox + int(round(norm_roi["y0"] * tw)), ox + int(round(norm_roi["y1"] * tw))
            ry0, ry1 = oy + int(round((1.0 - norm_roi["z1"]) * th)), oy + int(round((1.0 - norm_roi["z0"]) * th))
        else:
            rx0, rx1 = ox + int(round(norm_roi["x0"] * tw)), ox + int(round(norm_roi["x1"] * tw))
            ry0, ry1 = oy + int(round(norm_roi["y0"] * th)), oy + int(round(norm_roi["y1"] * th))
        draw.rectangle((rx0, ry0, rx1, ry1), outline=(16, 185, 129), width=2)

    draw.text((8, 6), f"{label} · WL {int(wl)} / WW {int(ww)}", fill=(56, 189, 248), font=font)

    buf = io.BytesIO()
    canvas.save(buf, format="PNG")
    return buf.getvalue()


def render_volume_raycast_png(
    file_path: Path,
    *,
    mode: str = "composite",
    azimuth_deg: float = 35.0,
    elevation_deg: float = 20.0,
    wl: float = 300.0,
    ww: float = 1500.0,
    roi: dict[str, Any] | None = None,
    suppress_metal: bool = False,
    max_dim: int = 192,
) -> bytes:
    """Fast orthographic 3D volume raycaster supporting 'mip' and translucent 'composite' PNG previews (<250 ms)."""
    series, vol = get_cached_series_from_file(Path(file_path), anonymize=True)
    vol, _ = crop_volume_to_roi(vol, roi)
    if suppress_metal:
        vol = suppress_dental_metal_streaks(vol, series.spacing_mm)

    out_dim = max(64, min(512, int(max_dim)))
    mode_norm = str(mode or "composite").strip().lower()
    if mode_norm not in ("mip", "composite"):
        mode_norm = "composite"

    nz, ny, nx = vol.shape
    low = float(wl) - float(ww) * 0.5
    inv_span = 1.0 / max(float(ww), 1e-4)

    # Graceful fallback for single-slice 2D radiographs (.pano / .rvg)
    if nz <= 1:
        im2d = _apply_hu_window(vol[0, :, :], wl, ww)
        im_fit = im2d.resize((out_dim, out_dim), Image.Resampling.BILINEAR)
        draw = ImageDraw.Draw(im_fit)
        draw.rectangle((0, 0, out_dim - 1, out_dim - 1), outline=(56, 189, 248))
        buf = io.BytesIO()
        im_fit.save(buf, format="PNG")
        return buf.getvalue()

    dz, dy, dx = (max(float(s), 1e-3) for s in series.spacing_mm)
    work_hw = min(out_dim, 128)
    work_d = min(out_dim, 96)

    # Stride-subsample very large volumes so affine_transform stays well under 100 ms
    sz = max(1, nz // (work_hw * 2))
    sy = max(1, ny // (work_hw * 2))
    sx = max(1, nx // (work_hw * 2))
    vol_sub = np.ascontiguousarray(vol[::sz, ::sy, ::sx], dtype=np.float32)
    dz_s, dy_s, dx_s = dz * sz, dy * sy, dx * sx
    snz, sny, snx = vol_sub.shape

    az = math.radians(float(azimuth_deg))
    el = math.radians(float(elevation_deg))
    cos_az, sin_az = math.cos(az), math.sin(az)
    cos_el, sin_el = math.cos(el), math.sin(el)

    # Orthonormal camera basis in physical (x, y, z) space
    ux, uy, uz = -sin_az, cos_az, 0.0
    vx, vy, vz = -sin_el * cos_az, -sin_el * sin_az, cos_el
    wx, wy, wz = -cos_el * cos_az, -cos_el * sin_az, -sin_el

    diag = math.sqrt((snx * dx_s) ** 2 + (sny * dy_s) ** 2 + (snz * dz_s) ** 2)
    extent = max(diag, 1e-3)
    step_xy = extent / max(work_hw - 1, 1)
    step_d = extent / max(work_d - 1, 1)

    mat = np.array(
        [
            [wz * step_d / dz_s, -vz * step_xy / dz_s, uz * step_xy / dz_s],
            [wy * step_d / dy_s, -vy * step_xy / dy_s, uy * step_xy / dy_s],
            [wx * step_d / dx_s, -vx * step_xy / dx_s, ux * step_xy / dx_s],
        ],
        dtype=np.float64,
    )
    center_in = np.array([(snz - 1) * 0.5, (sny - 1) * 0.5, (snx - 1) * 0.5], dtype=np.float64)
    center_out = np.array([(work_d - 1) * 0.5, (work_hw - 1) * 0.5, (work_hw - 1) * 0.5], dtype=np.float64)
    offset = center_in - mat @ center_out

    cval = float(low - 500.0)
    sampled = ndimage.affine_transform(
        vol_sub,
        matrix=mat,
        offset=offset,
        output_shape=(work_d, work_hw, work_hw),
        order=1,
        mode="constant",
        cval=cval,
    )

    if mode_norm == "mip":
        proj = np.max(sampled, axis=0)
        t = np.clip((proj - low) * inv_span, 0.0, 1.0)
        bg = np.array([10.0, 13.0, 22.0], dtype=np.float32)
        rgb = np.empty((work_hw, work_hw, 3), dtype=np.uint8)
        rgb[..., 0] = np.clip(bg[0] + t * (245.0 - bg[0]), 0, 255).astype(np.uint8)
        rgb[..., 1] = np.clip(bg[1] + t * (248.0 - bg[1]), 0, 255).astype(np.uint8)
        rgb[..., 2] = np.clip(bg[2] + np.minimum(1.0, t * 1.06) * (255.0 - bg[2]), 0, 255).astype(np.uint8)
    else:
        acc_r = np.zeros((work_hw, work_hw), dtype=np.float32)
        acc_g = np.zeros((work_hw, work_hw), dtype=np.float32)
        acc_b = np.zeros((work_hw, work_hw), dtype=np.float32)
        trans = np.ones((work_hw, work_hw), dtype=np.float32)
        step_scale = 96.0 / max(float(work_d), 1.0)

        for k in range(work_d):
            if float(trans.max()) < 0.015:
                break
            t = np.clip((sampled[k] - low) * inv_span, 0.0, 1.0)
            active = t > 0.06
            if not np.any(active):
                continue

            # Soft-tissue (0.06..0.44) -> translucent warm amber/coral; bone (>=0.44) -> ivory/enamel
            soft_w = np.clip((t - 0.06) / 0.38, 0.0, 1.0)
            bone_w = np.clip((t - 0.44) / 0.56, 0.0, 1.0)
            alpha = np.where(
                bone_w > 0.0,
                0.08 + 0.52 * (bone_w ** 1.35),
                0.055 * (soft_w ** 1.2),
            )
            alpha = np.clip(alpha * step_scale, 0.0, 0.92)
            alpha = np.where(active, alpha, 0.0)

            # Subtle front-to-back depth cue for 3D legibility
            depth_shade = 1.0 - 0.28 * (k / max(work_d - 1, 1))
            cr = (0.76 * (1.0 - bone_w) + 0.96 * bone_w) * depth_shade
            cg = (0.39 * (1.0 - bone_w) + 0.91 * bone_w) * depth_shade
            cb = (0.33 * (1.0 - bone_w) + 0.80 * bone_w) * depth_shade

            w = trans * alpha
            acc_r += w * cr
            acc_g += w * cg
            acc_b += w * cb
            trans *= 1.0 - alpha

        rgb = np.empty((work_hw, work_hw, 3), dtype=np.uint8)
        rgb[..., 0] = np.clip(acc_r * 255.0 + trans * 10.0, 0, 255).astype(np.uint8)
        rgb[..., 1] = np.clip(acc_g * 255.0 + trans * 13.0, 0, 255).astype(np.uint8)
        rgb[..., 2] = np.clip(acc_b * 255.0 + trans * 22.0, 0, 255).astype(np.uint8)

    im = Image.fromarray(rgb, mode="RGB")
    if work_hw != out_dim:
        im = im.resize((out_dim, out_dim), Image.Resampling.BILINEAR)

    draw = ImageDraw.Draw(im)
    try:
        font = ImageFont.truetype("segoeui.ttf", 11)
    except Exception:
        font = ImageFont.load_default()
    draw.rectangle((0, 0, out_dim - 1, out_dim - 1), outline=(56, 189, 248))
    tag = "3D MIP" if mode_norm == "mip" else "3D Composite"
    draw.text((6, 5), f"{tag} · Az {int(round(azimuth_deg))}° El {int(round(elevation_deg))}°", fill=(56, 189, 248), font=font)

    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return buf.getvalue()


def extract_dicom_isosurface_glb(
    series: DicomSeriesInfo,
    out_glb: Path,
    threshold_hu: float = 350.0,
    vol: np.ndarray | None = None,
    *,
    roi: dict[str, Any] | None = None,
    reduce_metal: bool = False,
) -> dict[str, Any]:
    """Reconstruct a 3D bone/dental anatomical surface mesh via Marching Cubes and export binary GLB."""
    volume = vol if vol is not None else load_hu_volume(series)
    volume, _ = crop_volume_to_roi(volume, roi)
    if reduce_metal:
        volume = suppress_dental_metal_streaks(volume, series.spacing_mm)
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


def export_webgl_volume_brick(
    file_path: Path,
    *,
    max_dim: int = 128,
    wl: float | None = None,
    ww: float | None = None,
    roi: dict[str, float] | None = None,
    suppress_metal: bool = False,
) -> tuple[bytes, dict[str, Any]]:
    """Export a compact WebGL2 3D texture brick (28-byte LE PV3V header + uint8 (nz, ny, nx) voxels <= 2.1 MB)."""
    series, vol = get_cached_series_from_file(Path(file_path), anonymize=True)
    vol, _ = crop_volume_to_roi(vol, roi)
    if suppress_metal:
        vol = suppress_dental_metal_streaks(vol, series.spacing_mm)

    if wl is None or ww is None:
        presets, rec_key = compute_dynamic_window_presets(series, vol)
        if wl is None:
            wl = float(presets[rec_key]["wl"])
        if ww is None:
            ww = float(presets[rec_key]["ww"])

    cap_dim = max(4, min(128, int(max_dim)))
    nz, ny, nx = (int(vol.shape[0]), int(vol.shape[1]), int(vol.shape[2]))
    dz, dy, dx = (max(float(s), 1e-4) for s in series.spacing_mm)

    longest = max(nz, ny, nx, 1)
    if longest > cap_dim:
        scale = cap_dim / float(longest)
        tz = max(1, min(cap_dim, int(round(nz * scale))))
        ty = max(1, min(cap_dim, int(round(ny * scale))))
        tx = max(1, min(cap_dim, int(round(nx * scale))))
        vol_res = ndimage.zoom(
            np.asarray(vol, dtype=np.float32),
            (tz / float(nz), ty / float(ny), tx / float(nx)),
            order=1,
        )
        sz_mm = dz * (nz / float(vol_res.shape[0]))
        sy_mm = dy * (ny / float(vol_res.shape[1]))
        sx_mm = dx * (nx / float(vol_res.shape[2]))
    else:
        vol_res = np.asarray(vol, dtype=np.float32)
        sz_mm, sy_mm, sx_mm = dz, dy, dx

    nz_out, ny_out, nx_out = (int(vol_res.shape[0]), int(vol_res.shape[1]), int(vol_res.shape[2]))
    low = float(wl) - float(ww) * 0.5
    high = float(wl) + float(ww) * 0.5
    norm = np.clip((vol_res - low) / max(high - low, 1e-4), 0.0, 1.0)
    u8 = np.ascontiguousarray((norm * 255.0).astype(np.uint8))

    header = b"PV3V" + struct.pack(
        "<IIIfff",
        nx_out,
        ny_out,
        nz_out,
        float(sx_mm),
        float(sy_mm),
        float(sz_mm),
    )
    payload = header + u8.tobytes(order="C")

    meta: dict[str, Any] = {
        "magic": "PV3V",
        "dims_xyz": [nx_out, ny_out, nz_out],
        "shape_zyx": [nz_out, ny_out, nx_out],
        "spacing_mm_xyz": [round(float(sx_mm), 4), round(float(sy_mm), 4), round(float(sz_mm), 4)],
        "wl": round(float(wl), 1),
        "ww": round(float(ww), 1),
        "byte_length": len(payload),
        "modality": series.modality,
        "patient_label": series.patient_label,
    }
    return payload, meta
