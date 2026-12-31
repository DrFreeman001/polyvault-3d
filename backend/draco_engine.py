"""Headless Draco (.drc) estimation, verification, and batch compression engine.

Algorithmically aligned with DracoConv (Apache-2.0): calibrated compression ratios,
bit-exact canonical triangle verification, bidirectional cKDTree quantization error
bounds, keep_topology slicer protection, atomic .part disk writes with read-back
verification, and safe Recycle Bin / quarantine original retirement.
"""

from __future__ import annotations

import ctypes
import hashlib
import math
import os
import shutil
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import DracoPy
import numpy as np
import trimesh

from backend.archive_vfs import is_virtual_archive_path
from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.parsers import parse_3d_file
from backend.thumbnails import generate_model_thumbnail

# Calibrated Draco compression ratios (aligned with DracoConv v0.4.0)
CALIBRATED_RATIOS: dict[str, dict[str, float]] = {
    ".stl": {"lossless": 0.2215, "q14": 0.1464, "q16": 0.1516, "q20": 0.1721, "q25": 0.1884},
    ".obj": {"lossless": 0.1685, "q14": 0.0960, "q16": 0.0993, "q20": 0.1086, "q25": 0.1211},
    ".ply": {"lossless": 0.1647, "q14": 0.0329, "q16": 0.0407, "q20": 0.0593, "q25": 0.0840},
    ".off": {"lossless": 0.2000, "q14": 0.1100, "q16": 0.1200, "q20": 0.1400, "q25": 0.1650},
    ".3mf": {"lossless": 0.8496, "q14": 0.6248, "q16": 0.6310, "q20": 0.6512, "q25": 0.6784},
    ".glb": {"lossless": 0.5500, "q14": 0.3500, "q16": 0.3700, "q20": 0.4200, "q25": 0.4800},
    ".gltf": {"lossless": 0.2800, "q14": 0.1600, "q16": 0.1800, "q20": 0.2100, "q25": 0.2400},
    ".step": {"lossless": 0.3400, "q14": 0.1800, "q16": 0.2000, "q20": 0.2400, "q25": 0.2800},
    ".stp": {"lossless": 0.3400, "q14": 0.1800, "q16": 0.2000, "q20": 0.2400, "q25": 0.2800},
    ".iges": {"lossless": 0.3200, "q14": 0.1700, "q16": 0.1900, "q20": 0.2300, "q25": 0.2700},
    ".igs": {"lossless": 0.3200, "q14": 0.1700, "q16": 0.1900, "q20": 0.2300, "q25": 0.2700},
    ".brep": {"lossless": 0.3400, "q14": 0.1800, "q16": 0.2000, "q20": 0.2400, "q25": 0.2800},
}

ELIGIBLE_DRACO_EXTS: frozenset[str] = frozenset(CALIBRATED_RATIOS.keys())
# Pure mesh formats that can be safely replaced in-place (original sent to Recycle Bin / Quarantine)
REPLACEABLE_EXTS: frozenset[str] = frozenset({".stl", ".obj", ".ply", ".off"})
# Container / B-Rep / multi-plate formats whose originals are NEVER replaced automatically
NEVER_REPLACED_EXTS: frozenset[str] = ELIGIBLE_DRACO_EXTS - REPLACEABLE_EXTS

MAX_DRACOPY_BITS = 29
_FLOAT_STEPS = 8
_UNMEASURED_MARGIN = 0.28
_FORBIDDEN_MIRROR_PREFIXES = (
    "c:\\windows",
    "c:\\program files",
    "c:\\program files (x86)",
    "c:\\programdata",
)


@dataclass(frozen=True)
class DracoEncodeSettings:
    profile: str = "lossless"  # lossless | orca | tolerance | fixed_bits
    compression_level: int = 10
    position_bits: int = 0
    tolerance_mm: float | None = None
    keep_topology: bool = True
    skip_if_no_gain: bool = True

    @classmethod
    def from_dict(cls, raw: dict[str, Any] | None) -> "DracoEncodeSettings":
        data = raw or {}
        profile = str(data.get("profile") or "lossless").strip().lower()
        if profile not in ("lossless", "orca", "tolerance", "fixed_bits"):
            profile = "lossless"
        level = max(0, min(10, int(data.get("compression_level", 10))))
        keep_topo = bool(data.get("keep_topology", True))
        skip_no_gain = bool(data.get("skip_if_no_gain", True))

        if profile in ("lossless", "orca"):
            bits = 0
            tol = None
        elif profile == "tolerance":
            raw_tol = data.get("tolerance_mm")
            tol = float(raw_tol) if raw_tol is not None and str(raw_tol) != "" else 0.001
            tol = max(1e-6, min(10.0, tol))
            bits = 0
        else:
            raw_bits = data.get("position_bits")
            bits = int(raw_bits) if raw_bits is not None and str(raw_bits) != "" else 16
            bits = max(8, min(MAX_DRACOPY_BITS, bits))
            tol = None

        return cls(
            profile=profile,
            compression_level=level,
            position_bits=bits,
            tolerance_mm=tol,
            keep_topology=keep_topo,
            skip_if_no_gain=skip_no_gain,
        )


def quantization_step_mm(max_extent: float, bits: int) -> float:
    if bits <= 0 or max_extent <= 0.0:
        return 0.0
    return float(max_extent) / float((1 << bits) - 1)


def theoretical_error_mm(max_extent: float, bits: int) -> float:
    return quantization_step_mm(max_extent, bits) * math.sqrt(3.0) / 2.0


def bits_for_tolerance(max_extent: float, tolerance_mm: float) -> int:
    if max_extent <= 0.0 or tolerance_mm <= 0.0:
        return 0
    for bits in range(8, MAX_DRACOPY_BITS + 1):
        if theoretical_error_mm(max_extent, bits) <= tolerance_mm:
            return bits
    return 0


def float_floor_mm(positions: np.ndarray) -> float:
    if len(positions) == 0:
        return 0.0
    largest = np.float32(np.abs(positions).max())
    return float(np.spacing(largest)) * _FLOAT_STEPS


def error_bound_mm(positions: np.ndarray, max_extent: float, bits: int) -> float:
    if bits <= 0:
        return float_floor_mm(positions)
    return theoretical_error_mm(max_extent, bits) + float_floor_mm(positions)


def resolve_effective_bits(settings: DracoEncodeSettings, max_extent: float) -> int:
    if settings.tolerance_mm is not None:
        return bits_for_tolerance(max_extent, settings.tolerance_mm)
    return settings.position_bits


def ratio_for_ext(ext: str, settings: DracoEncodeSettings, typical_extent_mm: float = 100.0) -> float:
    table = CALIBRATED_RATIOS.get(ext.lower())
    if not table:
        return 1.0
    eff_bits = resolve_effective_bits(settings, typical_extent_mm)
    if eff_bits == 0:
        return float(table["lossless"])
    key = f"q{eff_bits}"
    if key in table:
        return float(table[key])
    known = sorted((int(k[1:]), float(v)) for k, v in table.items() if k.startswith("q") and k[1:].isdigit())
    if not known:
        return float(table["lossless"])
    if eff_bits <= known[0][0]:
        return known[0][1] * eff_bits / known[0][0]
    xs = [b for b, _ in known] + [32]
    ys = [r for _, r in known] + [max(float(table["lossless"]), known[-1][1])]
    return float(np.interp(eff_bits, xs, ys))


def _lex_less(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    return (a[:, 0] < b[:, 0]) | (
        (a[:, 0] == b[:, 0]) & ((a[:, 1] < b[:, 1]) | ((a[:, 1] == b[:, 1]) & (a[:, 2] < b[:, 2])))
    )


def _canonical_triangles(positions: np.ndarray, faces: np.ndarray) -> np.ndarray:
    if len(faces) == 0 or len(positions) == 0:
        return np.empty((0, 3, 3), dtype=np.float32)
    tris = positions[faces] + np.float32(0.0)
    v0, v1, v2 = tris[:, 0], tris[:, 1], tris[:, 2]
    deg = (v0 == v1).all(axis=1) | (v1 == v2).all(axis=1) | (v0 == v2).all(axis=1)
    tris = tris[~deg]
    if len(tris) == 0:
        return np.empty((0, 3, 3), dtype=np.float32)
    v0, v1, v2 = tris[:, 0], tris[:, 1], tris[:, 2]
    first = np.zeros(len(tris), dtype=np.intp)
    smallest = v0.copy()
    better = _lex_less(v1, smallest)
    first[better] = 1
    smallest[better] = v1[better]
    better = _lex_less(v2, smallest)
    first[better] = 2
    order = (first[:, None] + np.arange(3)[None, :]) % 3
    tris = np.take_along_axis(tris, order[:, :, None], axis=1)
    flat = tris.reshape(-1, 9)
    return np.ascontiguousarray(tris[np.lexsort(flat.T[::-1])])


def _extract_mesh_arrays(src_path: Path, *, include_colors: bool) -> tuple[np.ndarray, np.ndarray, np.ndarray | None]:
    parsed = parse_3d_file(src_path)
    if parsed.scene is None:
        raise ValueError("Model cannot be parsed into a triangle mesh")
    meshes: list[trimesh.Trimesh] = []
    for node_name in parsed.scene.graph.nodes_geometry:
        transform, geom_name = parsed.scene.graph[node_name]
        geom = parsed.scene.geometry.get(geom_name)
        if not isinstance(geom, trimesh.Trimesh) or len(geom.vertices) == 0 or len(geom.faces) == 0:
            continue
        m_copy = geom.copy()
        if transform is not None:
            m_copy.apply_transform(transform)
        meshes.append(m_copy)
    if not meshes:
        for geom in parsed.scene.geometry.values():
            if isinstance(geom, trimesh.Trimesh) and len(geom.vertices) > 0 and len(geom.faces) > 0:
                meshes.append(geom)
    if not meshes:
        raise ValueError("Model contains no triangles")
    combined = meshes[0] if len(meshes) == 1 else trimesh.util.concatenate(meshes)
    positions = np.ascontiguousarray(combined.vertices, dtype=np.float32).reshape(-1, 3)
    faces = np.ascontiguousarray(combined.faces, dtype=np.uint32).reshape(-1, 3)
    if not np.isfinite(positions).all():
        raise ValueError("Model contains non-finite vertex coordinates")

    colors: np.ndarray | None = None
    if include_colors:
        try:
            vis = combined.visual
            if getattr(vis, "kind", None) == "vertex" and vis.vertex_colors is not None and len(vis.vertex_colors) == len(positions):
                colors = np.ascontiguousarray(vis.vertex_colors[:, :3], dtype=np.uint8)
        except Exception:
            colors = None
    return positions, faces, colors


def _verify_encoded_drc(
    positions: np.ndarray,
    faces: np.ndarray,
    encoded: bytes,
    eff_bits: int,
    max_extent: float,
) -> dict[str, Any]:
    from scipy.spatial import cKDTree

    decoded = DracoPy.decode(encoded)
    dec_pts = np.asarray(decoded.points, dtype=np.float32).reshape(-1, 3)
    dec_faces_raw = getattr(decoded, "faces", None)
    dec_faces = np.zeros((0, 3), dtype=np.uint32) if dec_faces_raw is None else np.asarray(dec_faces_raw, dtype=np.uint32).reshape(-1, 3)

    if len(dec_pts) == 0 or (len(faces) > 0 and len(dec_faces) == 0):
        raise ValueError("verify_failed: decoded mesh is empty")

    if len(faces) > 0 and len(dec_faces) < (len(faces) * 0.95):
        raise ValueError(
            f"verify_failed: decoded face count {len(dec_faces)} < 95% floor of {len(faces)}"
        )

    if eff_bits == 0:
        canon_before = _canonical_triangles(positions, faces)
        canon_after = _canonical_triangles(dec_pts, dec_faces)
        identical = canon_before.shape == canon_after.shape and bool(np.array_equal(canon_before, canon_after))
        if identical:
            max_err = 0.0
            rms_err = 0.0
        else:
            floor = float_floor_mm(positions)
            fwd, _ = cKDTree(dec_pts).query(positions)
            bwd, _ = cKDTree(positions).query(dec_pts)
            max_err = float(max(fwd.max(), bwd.max()))
            rms_err = float(np.sqrt(np.mean(fwd.astype(np.float64) ** 2)))
            if max_err > floor or len(canon_after) != len(canon_before):
                raise ValueError(f"verify_failed: lossless mismatch ({max_err:.6g} mm)")
    else:
        bound = error_bound_mm(positions, max_extent, eff_bits)
        fwd, _ = cKDTree(dec_pts).query(positions)
        bwd, _ = cKDTree(positions).query(dec_pts)
        max_err = float(max(fwd.max(), bwd.max()))
        rms_err = float(np.sqrt(np.mean(fwd.astype(np.float64) ** 2)))
        identical = max_err == 0.0 and len(dec_faces) == len(faces)
        if max_err > bound or len(dec_faces) > len(faces):
            raise ValueError(f"verify_failed: max error {max_err:.6g} mm > bound {bound:.6g} mm")

    return {
        "max_error_mm": round(max_err, 6),
        "rms_error_mm": round(rms_err, 6),
        "identical": bool(identical),
        "triangles_before": int(len(faces)),
        "triangles_after": int(len(dec_faces)),
        "vertices_split": max(0, int(len(dec_pts) - len(positions))),
        "effective_bits": int(eff_bits),
    }


def _detect_stripped_mesh_attributes(src_path: Path) -> list[str]:
    """Detect UVs, materials, or vertex normals in .obj/.ply files that Draco mesh encoding strips."""
    ext = src_path.suffix.lower()
    if ext not in (".obj", ".ply"):
        return []
    stripped: list[str] = []
    try:
        head = src_path.read_bytes()[:262_144]
        if ext == ".obj":
            text = head.decode("utf-8", errors="ignore")
            has_uv = False
            has_mat = False
            has_norm = False
            for raw_line in text.splitlines():
                line = raw_line.lstrip()
                if line.startswith("vt "):
                    has_uv = True
                elif line.startswith(("mtllib ", "usemtl ")):
                    has_mat = True
                elif line.startswith("vn "):
                    has_norm = True
                if has_uv and has_mat and has_norm:
                    break
            if has_uv:
                stripped.append("uvs")
            if has_mat:
                stripped.append("materials")
            if has_norm:
                stripped.append("normals")
        elif ext == ".ply":
            end_idx = head.find(b"end_header")
            hdr = head[: end_idx if end_idx != -1 else 8192].decode("ascii", errors="ignore").lower()
            if "property float nx" in hdr or "property double nx" in hdr:
                stripped.append("normals")
            if "texcoord" in hdr or "property float s" in hdr or "property float u" in hdr or "texturefile" in hdr:
                stripped.append("uvs")
            if "material" in hdr:
                stripped.append("materials")
    except OSError:
        pass
    return stripped


def encode_and_verify_file(src_path: Path, settings: DracoEncodeSettings) -> tuple[bytes, dict[str, Any]]:
    """Load, Draco-encode, verify, and protect slicer topology for a single 3D model file."""
    positions, faces, colors = _extract_mesh_arrays(src_path, include_colors=(settings.profile != "orca"))
    stripped_attrs = _detect_stripped_mesh_attributes(src_path)
    extents = positions.max(axis=0) - positions.min(axis=0)
    max_extent = float(extents.max()) if len(extents) == 3 else 0.0
    eff_bits = resolve_effective_bits(settings, max_extent)

    def _run_encode(preserve_order: bool) -> tuple[bytes, dict[str, Any]]:
        opts: dict[str, Any] = {
            "quantization_bits": eff_bits,
            "compression_level": settings.compression_level,
            "preserve_order": preserve_order,
        }
        if colors is not None:
            opts["colors"] = colors
        encoded = bytes(DracoPy.encode(positions, faces, **opts))
        report = _verify_encoded_drc(positions, faces, encoded, eff_bits, max_extent)
        report["preserve_order"] = preserve_order
        if stripped_attrs:
            report["stripped_attributes"] = list(stripped_attrs)
            report["stripped_attributes_warning"] = True
        else:
            report["stripped_attributes"] = []
            report["stripped_attributes_warning"] = False
        return encoded, report

    data, report = _run_encode(preserve_order=False)
    if settings.keep_topology and report["vertices_split"] > 0:
        try:
            safer_data, safer_report = _run_encode(preserve_order=True)
            if safer_report["vertices_split"] == 0:
                return safer_data, safer_report
        except Exception:
            pass
    return data, report


def encode_mesh_bytes_to_drc(src_path: Path, settings: DracoEncodeSettings | None = None) -> bytes:
    """Convenience helper for 1-click 3D Studio conversion to verified lossless .drc."""
    data, _ = encode_and_verify_file(src_path, settings or DracoEncodeSettings())
    return data


def _choose_output_drc_path(src_path: Path, dest_dir: Path) -> Path:
    dest_dir.mkdir(parents=True, exist_ok=True)
    candidates = [dest_dir / f"{src_path.stem}.drc", dest_dir / f"{src_path.name}.drc"]
    counter = 1
    while True:
        for cand in candidates:
            if not cand.exists():
                return cand
        candidates = [dest_dir / f"{src_path.stem} ({counter}).drc"]
        counter += 1


def write_drc_atomic(dst_path: Path, data: bytes, mtime_ns: int | None = None) -> None:
    """Write .drc via .part temp file, fsync, read-back verify, and atomic rename."""
    dst_path = Path(dst_path)
    if dst_path.exists():
        raise FileExistsError(str(dst_path))
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    part_path = dst_path.with_name(dst_path.name + ".part")
    try:
        with open(part_path, "wb") as f:
            f.write(data)
            try:
                f.flush()
                os.fsync(f.fileno())
            except (AttributeError, OSError, ValueError):
                pass
        if part_path.read_bytes() != data:
            raise ValueError("verify_failed: disk read-back mismatch")
        if mtime_ns is not None and mtime_ns > 0:
            os.utime(part_path, ns=(mtime_ns, mtime_ns))
        os.rename(part_path, dst_path)
    except BaseException:
        try:
            if part_path.exists():
                part_path.unlink()
        except OSError:
            pass
        raise


def _stage_original_for_replace(src_path: Path, quarantine_dir: Path) -> Path:
    """Move original to a unique reversible staging path in quarantine_dir before DB commit."""
    src_path = Path(src_path)
    quarantine_dir.mkdir(parents=True, exist_ok=True)
    ts = int(time.time())
    dest = quarantine_dir / f"{ts}_{src_path.name}"
    idx = 1
    while dest.exists():
        dest = quarantine_dir / f"{ts}_{idx}_{src_path.name}"
        idx += 1
    shutil.move(str(src_path), str(dest))
    return dest


def _is_remote_or_mapped_network_path(path: Path) -> bool:
    """Return True for UNC shares or Windows mapped network drives (DRIVE_REMOTE == 4)."""
    raw = str(path)
    if raw.startswith("\\\\") or raw.startswith("//"):
        return True
    if os.name == "nt" and len(raw) >= 2 and raw[1] == ":":
        drive_root = f"{raw[0].upper()}:\\"
        try:
            return int(ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive_root))) == 4
        except Exception:
            return False
    return False


def _finalize_staged_retirement(staged_path: Path, *, source_path: Path | None = None) -> tuple[str, str]:
    """After DB commit succeeds, optionally send staged original to Recycle Bin, else keep in quarantine."""
    staged_path = Path(staged_path)
    if _is_remote_or_mapped_network_path(staged_path) or (
        source_path is not None and _is_remote_or_mapped_network_path(Path(source_path))
    ):
        return ("quarantine", str(staged_path))
    try:
        import send2trash  # type: ignore

        if len(str(staged_path)) < 250:
            send2trash.send2trash(str(staged_path))
            return ("recycle_bin", "")
    except Exception:
        pass
    return ("quarantine", str(staged_path))


def retire_original_safely(src_path: Path, quarantine_dir: Path) -> tuple[str, str]:
    """Send replaced original to Windows Recycle Bin if possible, else move to safe quarantine."""
    staged = _stage_original_for_replace(src_path, quarantine_dir)
    return _finalize_staged_retirement(staged, source_path=src_path)


def validate_mirror_dir(raw_dir: str) -> Path:
    cleaned = str(raw_dir or "").strip()
    if not cleaned:
        raise ValueError("Mirror destination directory is required")
    p = Path(cleaned).resolve()
    low = str(p).lower().rstrip("\\/")
    for pref in _FORBIDDEN_MIRROR_PREFIXES:
        if low == pref or low.startswith(pref + "\\"):
            raise ValueError("System directories cannot be used as Draco mirror target")
    return p


def estimate_draco_savings(
    models: list[dict[str, Any]],
    settings: DracoEncodeSettings,
    *,
    sample: bool = False,
    sample_limit: int = 8,
    time_budget_s: float = 6.0,
) -> dict[str, Any]:
    """Estimate Draco storage savings and theoretical error for a set of indexed models."""
    eligible: list[dict[str, Any]] = []
    already_drc = 0
    skipped_archives = 0
    unsupported = 0

    for m in models:
        raw_path = str(m.get("path") or "")
        ext = str(m.get("ext") or "").lower()
        if ext == ".drc":
            already_drc += 1
            continue
        if is_virtual_archive_path(raw_path):
            skipped_archives += 1
            continue
        if ext not in ELIGIBLE_DRACO_EXTS:
            unsupported += 1
            continue
        eligible.append(m)

    by_ext: dict[str, dict[str, Any]] = {}
    max_extent_all = 0.0
    for m in eligible:
        ext = str(m["ext"]).lower()
        sz = int(m.get("size_bytes") or 0)
        dmax = max(float(m.get("dim_x") or 0.0), float(m.get("dim_y") or 0.0), float(m.get("dim_z") or 0.0))
        if dmax > max_extent_all:
            max_extent_all = dmax
        bucket = by_ext.setdefault(ext, {"ext": ext, "count": 0, "current_bytes": 0, "projected_bytes": 0, "ratio": 1.0})
        bucket["count"] += 1
        bucket["current_bytes"] += sz

    sampled_ratios: dict[str, tuple[int, int]] = {}
    sampled_files = 0
    method = "instant"
    if sample and eligible:
        started = time.perf_counter()
        # Sample largest files first across extensions
        candidates = sorted(eligible, key=lambda x: int(x.get("size_bytes") or 0), reverse=True)[:sample_limit]
        for m in candidates:
            if sampled_files > 0 and (time.perf_counter() - started) >= time_budget_s:
                break
            src = Path(str(m["path"]))
            if not src.is_file():
                continue
            try:
                enc, _ = encode_and_verify_file(src, settings)
                sz = int(m.get("size_bytes") or src.stat().st_size)
                eff_sz = min(sz, len(enc)) if settings.skip_if_no_gain else len(enc)
                ext = str(m["ext"]).lower()
                prev_s, prev_e = sampled_ratios.get(ext, (0, 0))
                sampled_ratios[ext] = (prev_s + sz, prev_e + eff_sz)
                sampled_files += 1
            except Exception:
                continue
        if sampled_files > 0:
            method = "sampled"

    current_total = 0
    projected_total = 0
    low_total = 0
    high_total = 0
    for ext, bucket in by_ext.items():
        if ext in sampled_ratios and sampled_ratios[ext][0] > 0:
            ratio = min(1.0, sampled_ratios[ext][1] / sampled_ratios[ext][0])
            margin = 0.12
        else:
            ratio = min(1.0, ratio_for_ext(ext, settings, typical_extent_mm=max_extent_all or 100.0))
            margin = _UNMEASURED_MARGIN
        cur_b = bucket["current_bytes"]
        proj_b = round(cur_b * ratio)
        bucket["ratio"] = round(ratio, 4)
        bucket["projected_bytes"] = proj_b
        bucket["saved_bytes"] = max(0, cur_b - proj_b)
        current_total += cur_b
        projected_total += proj_b
        low_total += max(0, round(proj_b * (1.0 - margin)))
        high_total += min(cur_b, max(proj_b, round(proj_b * (1.0 + margin))))

    saved_bytes = max(0, current_total - projected_total)
    saved_pct = round(100.0 * saved_bytes / current_total, 1) if current_total > 0 else 0.0
    ref_extent = max_extent_all if max_extent_all > 0 else 100.0
    eff_bits = resolve_effective_bits(settings, ref_extent)
    theo_err = 0.0 if eff_bits == 0 else round(theoretical_error_mm(ref_extent, eff_bits), 6)

    return {
        "method": method,
        "sampled_files": sampled_files,
        "profile": settings.profile,
        "effective_bits_example": eff_bits,
        "theoretical_max_error_mm": theo_err,
        "eligible_count": len(eligible),
        "already_drc_count": already_drc,
        "skipped_archive_count": skipped_archives,
        "unsupported_count": unsupported,
        "current_bytes": current_total,
        "projected_bytes": projected_total,
        "saved_bytes": saved_bytes,
        "saved_pct": saved_pct,
        "low_bytes": low_total,
        "high_bytes": high_total,
        "by_ext": sorted(by_ext.values(), key=lambda x: x["current_bytes"], reverse=True),
    }


def _compute_blake2b(path: Path) -> str:
    h = hashlib.blake2b(digest_size=32)
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1 << 20)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


@dataclass
class DracoBatchState:
    running: bool = False
    cancel_requested: bool = False
    phase: str = "idle"
    processed: int = 0
    total: int = 0
    done_count: int = 0
    skipped_count: int = 0
    failed_count: int = 0
    bytes_before: int = 0
    bytes_after: int = 0
    current_file: str = ""
    started_at: float = 0.0
    finished_at: float = 0.0
    recent_results: list[dict[str, Any]] = field(default_factory=list)


class DracoBatchManager:
    """Thread-safe cancellable Draco batch compression manager integrated with LibraryDatabase."""

    def __init__(self, db: LibraryDatabase, data_dir: Path) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self.thumbs_dir = self.data_dir / "thumbnails"
        self.cache_dir = self.data_dir / "preview_cache"
        self.quarantine_dir = self.data_dir / "quarantine" / "draco_originals"
        self._lock = threading.RLock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state = DracoBatchState()

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            s = self._state
            saved = max(0, s.bytes_before - s.bytes_after)
            pct = round(100.0 * saved / s.bytes_before, 1) if s.bytes_before > 0 else 0.0
            return {
                "running": s.running,
                "cancel_requested": s.cancel_requested,
                "phase": s.phase,
                "processed": s.processed,
                "total": s.total,
                "done_count": s.done_count,
                "skipped_count": s.skipped_count,
                "failed_count": s.failed_count,
                "bytes_before": s.bytes_before,
                "bytes_after": s.bytes_after,
                "saved_bytes": saved,
                "saved_pct": pct,
                "current_file": s.current_file,
                "started_at": s.started_at,
                "finished_at": s.finished_at,
                "recent_results": list(s.recent_results[-40:]),
            }

    def cancel(self) -> dict[str, Any]:
        self._cancel_event.set()
        with self._lock:
            if self._state.running:
                self._state.cancel_requested = True
                self._state.phase = "cancelling"
        return self.get_status()

    def start_batch(
        self,
        *,
        models: list[dict[str, Any]],
        settings: DracoEncodeSettings,
        originals: str = "keep",
        mirror_dir: str = "",
        confirm_replace: bool = False,
        sync: bool = False,
    ) -> dict[str, Any]:
        if originals not in ("keep", "mirror", "replace_trash"):
            raise ValueError("Invalid originals mode")
        if originals == "replace_trash" and not confirm_replace:
            raise ValueError("confirm_replace=true is required for replace_trash mode")
        resolved_mirror = validate_mirror_dir(mirror_dir) if originals == "mirror" else None

        with self._lock:
            if self._state.running:
                raise RuntimeError("A Draco compression batch is already running")
            self._cancel_event.clear()
            self._state = DracoBatchState(
                running=True,
                phase="running",
                total=len(models),
                started_at=time.time(),
            )

        if sync:
            self._run_worker(models, settings, originals, resolved_mirror)
            return self.get_status()

        self._thread = threading.Thread(
            target=self._run_worker,
            args=(models, settings, originals, resolved_mirror),
            name="PolyVault-DracoBatch",
            daemon=True,
        )
        try:
            self._thread.start()
        except Exception:
            with self._lock:
                self._state.running = False
                self._state.phase = "failed"
                self._state.finished_at = time.time()
            raise
        return self.get_status()

    def _record_result(self, entry: dict[str, Any], *, state_kind: str, b_before: int = 0, b_after: int = 0) -> None:
        with self._lock:
            self._state.processed += 1
            if state_kind == "done":
                self._state.done_count += 1
                self._state.bytes_before += b_before
                self._state.bytes_after += b_after
            elif state_kind == "skipped":
                self._state.skipped_count += 1
            else:
                self._state.failed_count += 1
            self._state.recent_results.append(entry)

    def _run_worker(
        self,
        models: list[dict[str, Any]],
        settings: DracoEncodeSettings,
        originals: str,
        mirror_dir: Path | None,
    ) -> None:
        try:
            rules = self.db.list_rules()
            for m in models:
                if self._cancel_event.is_set():
                    break
                mid = int(m["id"])
                raw_path = str(m.get("path") or "")
                filename = str(m.get("filename") or Path(raw_path).name)
                ext = str(m.get("ext") or "").lower()
                with self._lock:
                    self._state.current_file = filename

                if ext == ".drc":
                    self._record_result({"src_id": mid, "filename": filename, "state": "skipped", "reason": "already_drc"}, state_kind="skipped")
                    continue
                if is_virtual_archive_path(raw_path):
                    self._record_result({"src_id": mid, "filename": filename, "state": "skipped", "reason": "archive_entry"}, state_kind="skipped")
                    continue
                if ext not in ELIGIBLE_DRACO_EXTS:
                    self._record_result({"src_id": mid, "filename": filename, "state": "skipped", "reason": "unsupported_format"}, state_kind="skipped")
                    continue

                src_path = Path(raw_path)
                if not src_path.is_file():
                    self._record_result({"src_id": mid, "filename": filename, "state": "failed", "reason": "file_not_found"}, state_kind="failed")
                    continue

                try:
                    st = src_path.stat()
                    size_before = int(st.st_size)
                    drc_bytes, report = encode_and_verify_file(src_path, settings)
                    size_after = len(drc_bytes)
                    if settings.skip_if_no_gain and size_after >= size_before:
                        self._record_result(
                            {"src_id": mid, "filename": filename, "state": "skipped", "reason": "no_gain", "size_before": size_before, "size_after": size_after},
                            state_kind="skipped",
                        )
                        continue

                    if originals == "mirror" and mirror_dir is not None:
                        rel_parts = src_path.parent.parts[1:] if src_path.drive else src_path.parent.parts
                        dest_dir = mirror_dir.joinpath(*rel_parts) if rel_parts else mirror_dir
                    else:
                        dest_dir = src_path.parent
                    dst_path = _choose_output_drc_path(src_path, dest_dir)
                    write_drc_atomic(dst_path, drc_bytes, mtime_ns=st.st_mtime_ns)

                    dst_st = dst_path.stat()
                    parsed_drc = parse_3d_file(dst_path)
                    thumb_key = hashlib.sha1(str(dst_path).encode("utf-8", errors="ignore")).hexdigest()[:16]
                    thumb_path = self.thumbs_dir / f"drc_{thumb_key}.png"
                    generate_model_thumbnail(parsed_drc, thumb_path, size=512)
                    drc_hash = _compute_blake2b(dst_path)

                    stripped_attrs = list(report.get("stripped_attributes") or [])
                    has_stripped = bool(stripped_attrs)
                    can_replace = originals == "replace_trash" and ext in REPLACEABLE_EXTS and not has_stripped
                    note = ""
                    if originals == "replace_trash" and not can_replace:
                        note = "kept_stripped_attributes" if has_stripped else "kept_lossy_source"

                    drive_label = dst_path.drive.upper() if dst_path.drive else str(m.get("drive") or "")
                    base_record: dict[str, Any] = {
                        "path": str(dst_path),
                        "drive": drive_label,
                        "storage_tier": str(m.get("storage_tier") or "local"),
                        "filename": dst_path.name,
                        "ext": ".drc",
                        "family": "compression_web",
                        "size_bytes": int(dst_st.st_size),
                        "mtime_ns": int(dst_st.st_mtime_ns),
                        "content_hash": drc_hash,
                        "vertex_count": parsed_drc.vertex_count,
                        "face_count": parsed_drc.face_count,
                        "body_count": parsed_drc.body_count,
                        "is_watertight": parsed_drc.is_watertight,
                        "is_point_cloud": parsed_drc.is_point_cloud,
                        "dim_x": parsed_drc.dim_x,
                        "dim_y": parsed_drc.dim_y,
                        "dim_z": parsed_drc.dim_z,
                        "volume_cm3": parsed_drc.volume_cm3,
                        "area_cm2": parsed_drc.area_cm2,
                        "can_render_3d": parsed_drc.can_render_3d,
                        "thumb_path": str(thumb_path) if thumb_path.is_file() else "",
                        "preview_glb_path": "",
                        "extra_meta": {
                            **parsed_drc.extra_meta,
                            "draco_profile": settings.profile,
                            "draco_quality": report,
                            "draco_converted_from": filename,
                        },
                    }

                    if can_replace:
                        # Recheck source fingerprint before staging & replacing
                        st_now = src_path.stat()
                        if int(st_now.st_size) != size_before or int(st_now.st_mtime_ns) != int(st.st_mtime_ns):
                            try:
                                if dst_path.is_file():
                                    dst_path.unlink()
                            except OSError:
                                pass
                            raise RuntimeError("source_modified_during_draco_encode")

                        staged_path = _stage_original_for_replace(src_path, self.quarantine_dir)
                        base_record["extra_meta"]["draco_retired_via"] = "quarantine"
                        base_record["extra_meta"]["draco_quarantine_path"] = str(staged_path)
                        try:
                            replaced = self.db.replace_model_with_draco(
                                mid,
                                base_record,
                                expected_path=raw_path,
                                expected_size=size_before,
                                expected_mtime=int(st.st_mtime_ns),
                            )
                            if replaced is None:
                                raise RuntimeError("replace_model_with_draco_returned_none")
                        except Exception:
                            # Restore original cleanly and remove orphaned .drc on DB failure
                            try:
                                if staged_path.is_file() and not src_path.exists():
                                    shutil.move(str(staged_path), str(src_path))
                            except OSError:
                                pass
                            try:
                                if dst_path.is_file():
                                    dst_path.unlink()
                            except OSError:
                                pass
                            raise

                        retire_mode, retire_dest = _finalize_staged_retirement(staged_path, source_path=src_path)
                        if retire_mode == "recycle_bin":
                            self.db.patch_model_extra_meta(
                                mid,
                                {"draco_retired_via": "recycle_bin", "draco_quarantine_path": ""},
                            )
                        dst_id = mid
                        can_compare = False
                    else:
                        cls_res = classify_model(dst_path, parsed_drc, custom_rules=rules)
                        base_record["theme"] = str(m.get("theme") or cls_res.theme)
                        base_record["theme_color"] = str(m.get("theme_color") or cls_res.theme_color)
                        base_record["project_name"] = str(m.get("project_name") or "Fichiers indépendants")
                        base_record["project_root"] = str(m.get("project_root") or "")
                        base_record["extra_meta"]["draco_source_id"] = mid
                        dst_id = self.db.upsert_model(base_record, auto_tags=list(cls_res.auto_tags))
                        self.db.patch_model_extra_meta(mid, {"draco_compressed_id": dst_id})
                        can_compare = True

                    saved_pct = round(100.0 * (size_before - size_after) / size_before, 1) if size_before > 0 else 0.0
                    self._record_result(
                        {
                            "src_id": mid,
                            "dst_id": dst_id,
                            "filename": filename,
                            "dst_filename": dst_path.name,
                            "state": "done",
                            "note": note,
                            "size_before": size_before,
                            "size_after": size_after,
                            "saved_pct": saved_pct,
                            "max_error_mm": report["max_error_mm"],
                            "can_compare_3d": can_compare,
                            "stripped_attributes": stripped_attrs,
                            "stripped_attributes_warning": has_stripped,
                        },
                        state_kind="done",
                        b_before=size_before,
                        b_after=size_after,
                    )
                except Exception as exc:
                    self._record_result(
                        {"src_id": mid, "filename": filename, "state": "failed", "reason": str(exc)[:180]},
                        state_kind="failed",
                    )

            self.db.recompute_duplicates()
        finally:
            with self._lock:
                self._state.running = False
                self._state.finished_at = time.time()
                self._state.current_file = ""
                self._state.phase = "cancelled" if self._cancel_event.is_set() else "completed"


def plan_nas_cold_draco_campaign(
    models: list[dict[str, Any]],
    *,
    min_size_mb: float = 5.0,
    min_age_days: int = 30,
    tier_filter: str = "nas",
    profile: str = "lossless",
) -> dict[str, Any]:
    """Plan a cold-archive Draco compression campaign targeting large, older replaceable meshes."""
    min_size_bytes = int(max(0.0, float(min_size_mb)) * 1048576)
    min_age = max(0, int(min_age_days))
    tier_norm = str(tier_filter or "nas").strip().lower()
    settings = DracoEncodeSettings.from_dict({"profile": profile})
    now_ns = time.time_ns()

    candidates: list[dict[str, Any]] = []
    by_drive: dict[str, dict[str, int]] = {}

    for m in models:
        if int(m.get("is_missing") or 0) != 0:
            continue
        raw_path = str(m.get("path") or "")
        if is_virtual_archive_path(raw_path):
            continue
        ext = str(m.get("ext") or "").lower()
        if ext not in REPLACEABLE_EXTS:
            continue

        size_bytes = int(m.get("size_bytes") or 0)
        if size_bytes < min_size_bytes:
            continue

        tier = str(m.get("storage_tier") or "local").strip().lower()
        if tier_norm != "all" and tier != tier_norm:
            continue

        mtime_ns = int(m.get("mtime_ns") or 0)
        age_days = 0.0
        if mtime_ns > 0:
            age_days = max(0.0, (now_ns - mtime_ns) / (86400.0 * 1_000_000_000.0))
            if age_days < min_age:
                continue

        dmax = max(
            float(m.get("dim_x") or 0.0),
            float(m.get("dim_y") or 0.0),
            float(m.get("dim_z") or 0.0),
        )
        ratio = min(1.0, ratio_for_ext(ext, settings, typical_extent_mm=dmax if dmax > 0 else 100.0))
        est_after = round(size_bytes * ratio)
        est_saved = max(0, size_bytes - est_after)

        drive = str(m.get("drive") or Path(raw_path).drive or "UNKNOWN").strip().upper() or "UNKNOWN"
        bucket = by_drive.setdefault(
            drive,
            {
                "count": 0,
                "current_bytes": 0,
                "estimated_after_bytes": 0,
                "estimated_saved_bytes": 0,
            },
        )
        bucket["count"] += 1
        bucket["current_bytes"] += size_bytes
        bucket["estimated_after_bytes"] += est_after
        bucket["estimated_saved_bytes"] += est_saved

        candidates.append(
            {
                "id": int(m["id"]),
                "filename": str(m.get("filename") or Path(raw_path).name),
                "path": raw_path,
                "drive": drive,
                "storage_tier": tier,
                "ext": ext,
                "size_bytes": size_bytes,
                "estimated_after_bytes": est_after,
                "estimated_saved_bytes": est_saved,
                "age_days": round(age_days, 1),
            }
        )

    candidates.sort(key=lambda c: (-c["estimated_saved_bytes"], -c["size_bytes"], c["id"]))

    current_bytes = sum(c["size_bytes"] for c in candidates)
    estimated_after_bytes = sum(c["estimated_after_bytes"] for c in candidates)
    estimated_saved_bytes = max(0, current_bytes - estimated_after_bytes)
    estimated_saved_gb = round(estimated_saved_bytes / float(1024**3), 3)

    return {
        "eligible_count": len(candidates),
        "current_bytes": current_bytes,
        "estimated_after_bytes": estimated_after_bytes,
        "estimated_saved_bytes": estimated_saved_bytes,
        "estimated_saved_gb": estimated_saved_gb,
        "by_drive": by_drive,
        "model_ids": [c["id"] for c in candidates],
        "candidates": candidates,
    }
