"""Multi-drive Windows/NAS/SMB/Cloud disk discovery, optimized incremental 3D scanner & safe organizer."""

from __future__ import annotations

import ctypes
import datetime
import gc
import hashlib
import json
import logging
import multiprocessing
import os
import posixpath
import re
import shutil
import sqlite3
import string
import struct
import tempfile
import threading
import time
import zipfile
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, Future, ProcessPoolExecutor, ThreadPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path, PurePosixPath
from typing import Any

import psutil

from backend.archive_vfs import (
    batch_extract_archive_members,
    is_supported_archive_name,
    is_virtual_archive_path,
    list_archive_3d_entries_with_crc,
    materialize_model_path,
    probe_archive_member_names_lower,
    split_archive_path,
    stream_zip_members_blake2b,
    virtual_display_filename,
)
from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.formats import SUPPORTED_EXTENSIONS, get_format_spec, is_valid_3d_file, resolve_3d_extension
from backend.parsers import ParsedModel, parse_3d_bytes, parse_3d_file
from backend.thumbnails import generate_model_thumbnail

_SCANNER_LOG = logging.getLogger("polyvault.scanner")
THUMB_RENDER_VER = "v273"


def model_needs_thumbnail_regen(
    m_row: dict[str, Any],
    thumb_exists: bool,
    render_ver: str = THUMB_RENDER_VER,
) -> bool:
    """Single shared terminal-state predicate used by both GET /thumbnail and startup heal."""
    if m_row.get("is_missing"):
        return False
    em = m_row.get("extra_meta")
    if not isinstance(em, dict):
        try:
            em = json.loads(m_row.get("extra_meta_json") or "{}")
            if not isinstance(em, dict):
                em = {}
        except Exception:
            em = {}
    if em.get("large_archive_deferred"):
        return False
    mtime_ns = int(m_row.get("mtime_ns") or 0)
    expected_sig = f"{render_ver}:{mtime_ns}"
    has_real = (
        int(m_row.get("face_count") or 0) > 0
        or int(m_row.get("vertex_count") or 0) > 0
        or bool(em.get("has_embedded_thumb"))
    )
    if em.get("thumb_attempt_sig") == expected_sig:
        return bool(has_real and not thumb_exists)
    if not thumb_exists:
        return True
    ext_l = str(m_row.get("ext") or "").lower()
    if not has_real and ext_l in (".stl", ".obj", ".3mf", ".ply", ".glb", ".drc", ".off"):
        return True
    if bool(em.get("sampled_large_mesh")) and em.get("surfel_ver") != render_ver:
        return True
    if bool(em.get("large_file_deferred")):
        return True
    return False

DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset({
    "$recycle.bin",
    ".recycle.bin",
    "system volume information",
    "windows",
    "programdata",
    "program files",
    "program files (x86)",
    "steamlibrary",
    "steamapps",
    "epic games",
    "xboxgames",
    "node_modules",
    "site-packages",
    ".cargo",
    ".rustup",
    ".cache",
    ".git",
    ".hg",
    ".svn",
    "__pycache__",
    ".venv",
    "venv",
    ".pytest_cache",
    ".ruff_cache",
    "npm-cache",
    "temp",
    "tmp",
    "appdata",
    "windowsapps",
    # NAS (Synology, QNAP, TrueNAS, macOS Samba) metadata & snapshot traps
    "@eadir",
    "#recycle",
    "#snapshot",
    ".@__thumb",
    ".zfs",
    ".streams",
    ".ds_store",
    ".spotlight-v100",
    ".trashes",
})

UNRAID_NAS_SYSTEM_SHARES: frozenset[str] = frozenset({"appdata", "domains", "isos", "system"})

CLOUD_PATH_MARKERS: tuple[str, ...] = (
    "onedrive",
    "google drive",
    "googledrive",
    "dropbox",
    "iclouddrive",
    "nextcloud",
    "synologydrive",
    "pcloud",
    "mega",
)

# Windows cloud placeholder attributes: FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
WIN_CLOUD_PLACEHOLDER_MASK = 0x00401000


def _win32_drive_type(root: str) -> int:
    if os.name != "nt":
        return 3
    try:
        return int(ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(root)))
    except Exception:
        return 3


def _win32_remote_unc(drive_letter: str) -> str:
    if os.name != "nt" or not drive_letter or len(drive_letter) < 2:
        return ""
    try:
        local = drive_letter[:2]
        buf_len = ctypes.c_ulong(512)
        buf = ctypes.create_unicode_buffer(512)
        res = ctypes.windll.mpr.WNetGetConnectionW(ctypes.c_wchar_p(local), buf, ctypes.byref(buf_len))
        if res == 0:
            return buf.value
    except Exception:
        pass
    return ""


def _normalize_prefix_match(path_str: str, prefix: str) -> bool:
    """Component-aware prefix check with normalized separators and OS-appropriate case handling."""
    sep = "\\" if os.name == "nt" else "/"
    raw_p = str(path_str or "").strip().replace("/", sep).replace("\\", sep)
    raw_pref = str(prefix or "").strip().replace("/", sep).replace("\\", sep)
    if not raw_p or not raw_pref:
        return False
    if os.name == "nt":
        raw_p = raw_p.lower()
        raw_pref = raw_pref.lower()
    if raw_pref.endswith(sep):
        return raw_p.startswith(raw_pref) or raw_p == raw_pref.rstrip(sep)
    return raw_p == raw_pref or raw_p.startswith(raw_pref + sep)


def _strip_extended_win_prefix(raw: str) -> tuple[str, bool]:
    """Return (normalized_path, is_unc) distinguishing \\\\?\\C:\\... local paths from \\\\?\\UNC\\... shares."""
    s = str(raw or "").strip()
    low = s.lower()
    if low.startswith("\\\\?\\unc\\") or low.startswith("//?/unc/"):
        return ("\\\\" + s[8:], True)
    if low.startswith("\\\\?\\") or low.startswith("//?/"):
        stripped = s[4:]
        return (stripped, stripped.startswith("\\\\") or stripped.startswith("//"))
    return (s, s.startswith("\\\\") or s.startswith("//"))


def detect_storage_info(path_str: str, overrides: list[dict[str, str]] | None = None) -> dict[str, str]:
    """Classify a path or drive into storage tier (nas | cloud | local | removable) and protocol."""
    raw = str(path_str or "").strip()
    norm_raw, is_unc = _strip_extended_win_prefix(raw)
    low = norm_raw.lower()

    # 1. Explicit user overrides (sorted longest-prefix first, component-aware)
    if overrides:
        for ov in overrides:
            pref = str(ov.get("prefix") or "").strip()
            if pref and (_normalize_prefix_match(raw, pref) or _normalize_prefix_match(norm_raw, pref)):
                tier = str(ov.get("tier") or "local")
                return {
                    "tier": tier,
                    "protocol": str(ov.get("label") or tier.upper()),
                    "remote_share": "",
                }

    # 2. Direct UNC network share (\\NAS\Share, //NAS/Share, or \\?\UNC\NAS\Share)
    if is_unc:
        return {"tier": "nas", "protocol": "SMB / UNC", "remote_share": norm_raw}

    # 3. Cloud sync folders (OneDrive, Google Drive, Dropbox, Nextcloud, etc.)
    if any(marker in low for marker in CLOUD_PATH_MARKERS):
        return {"tier": "cloud", "protocol": "Cloud Sync", "remote_share": ""}

    # 4. Windows mapped drive type (DRIVE_REMOTE=4 -> SMB/NFS/WebDAV NAS; DRIVE_REMOVABLE=2 -> USB)
    if len(norm_raw) >= 2 and norm_raw[1] == ":":
        root = f"{norm_raw[0].upper()}:\\"
        dtype = _win32_drive_type(root)
        if dtype == 4:  # DRIVE_REMOTE
            unc = _win32_remote_unc(norm_raw[:2])
            proto = "WebDAV" if "davwwwroot" in unc.lower() else "SMB / NAS"
            return {"tier": "nas", "protocol": proto, "remote_share": unc}
        if dtype == 2:  # DRIVE_REMOVABLE
            return {"tier": "removable", "protocol": "USB / Externe", "remote_share": ""}

    return {"tier": "local", "protocol": "Local", "remote_share": ""}


def _safe_disk_usage(root: str, timeout_sec: float = 0.4) -> tuple[int, int, int] | None:
    """Query disk_usage with a short timeout so offline SMB/NAS mapped drives never stall HTTP threads."""
    result: list[tuple[int, int, int]] = []

    def _probe() -> None:
        try:
            u = shutil.disk_usage(root)
            result.append((int(u.total), int(u.used), int(u.free)))
        except OSError:
            pass

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout=timeout_sec)
    return result[0] if result else None


def list_system_drives(overrides: list[dict[str, str]] | None = None) -> list[dict[str, Any]]:
    """Enumerate all Windows drives (C:, D:, E:, F:, mapped SMB NAS drives, etc.) with storage tier."""
    drives_by_root: dict[str, dict[str, Any]] = {}

    try:
        for part in psutil.disk_partitions(all=False):
            root = part.mountpoint
            if not root:
                continue
            key = root.upper()
            sinfo = detect_storage_info(root, overrides=overrides)
            info: dict[str, Any] = {
                "drive": root[:2] if len(root) >= 2 and root[1] == ":" else root,
                "root": root,
                "fstype": part.fstype or sinfo["protocol"],
                "opts": part.opts or "",
                "tier": sinfo["tier"],
                "protocol": sinfo["protocol"] if sinfo["tier"] != "local" else (part.fstype or "NTFS"),
                "remote_share": sinfo["remote_share"],
                "total_bytes": 0,
                "used_bytes": 0,
                "free_bytes": 0,
                "accessible": False,
            }
            if sinfo["tier"] == "nas":
                du = _safe_disk_usage(root, timeout_sec=0.35)
                if du is not None:
                    info["total_bytes"], info["used_bytes"], info["free_bytes"] = du
                    info["accessible"] = True
            else:
                try:
                    usage = shutil.disk_usage(root)
                    info["total_bytes"] = int(usage.total)
                    info["used_bytes"] = int(usage.used)
                    info["free_bytes"] = int(usage.free)
                    info["accessible"] = True
                except OSError:
                    pass
            drives_by_root[key] = info
    except Exception:
        pass

    if os.name == "nt":
        try:
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for idx, letter in enumerate(string.ascii_uppercase):
                if bitmask & (1 << idx):
                    root = f"{letter}:\\"
                    key = root.upper()
                    if key not in drives_by_root:
                        sinfo = detect_storage_info(root, overrides=overrides)
                        info = {
                            "drive": f"{letter}:",
                            "root": root,
                            "fstype": sinfo["protocol"],
                            "opts": "",
                            "tier": sinfo["tier"],
                            "protocol": sinfo["protocol"],
                            "remote_share": sinfo["remote_share"],
                            "total_bytes": 0,
                            "used_bytes": 0,
                            "free_bytes": 0,
                            "accessible": False,
                        }
                        du = _safe_disk_usage(root, timeout_sec=0.35)
                        if du is not None:
                            info["total_bytes"], info["used_bytes"], info["free_bytes"] = du
                            info["accessible"] = True
                        drives_by_root[key] = info
        except Exception:
            pass

    return sorted(drives_by_root.values(), key=lambda d: d["drive"])


def browse_directory(path_str: str | None) -> dict[str, Any]:
    """Safe folder browser for the UI scan picker."""
    if not path_str or not path_str.strip():
        drives = list_system_drives()
        return {
            "path": "",
            "parent": None,
            "directories": [
                {
                    "name": f"{d['drive']} ({d['protocol']})",
                    "path": d["root"],
                    "accessible": d["accessible"],
                    "tier": d["tier"],
                    "direct_3d_count": 0,
                }
                for d in drives
            ],
            "direct_3d_count": 0,
        }

    target = Path(path_str)
    dirs: list[dict[str, Any]] = []
    direct_3d = 0
    try:
        with os.scandir(target) as it:
            for entry in it:
                try:
                    if entry.is_dir(follow_symlinks=False):
                        if entry.name.startswith("$") or entry.name.lower() in ("@eadir", "#recycle"):
                            continue
                        dirs.append({
                            "name": entry.name,
                            "path": entry.path,
                            "accessible": True,
                        })
                    elif entry.is_file(follow_symlinks=False):
                        if resolve_3d_extension(entry.name) or is_supported_archive_name(entry.name):
                            direct_3d += 1
                except OSError:
                    continue
    except OSError as exc:
        return {"path": str(target), "parent": str(target.parent) if target.parent != target else "", "directories": [], "direct_3d_count": 0, "error": str(exc)}

    dirs.sort(key=lambda d: d["name"].lower())
    parent_str = "" if target.parent == target else str(target.parent)
    return {
        "path": str(target),
        "parent": parent_str,
        "directories": dirs[:250],
        "direct_3d_count": direct_3d,
    }


def _compute_partial_prehash(path: Path, size: int, cancel_event: threading.Event | None = None) -> str | None:
    """Stage-2 fast SMB-friendly pre-hash (64KB head + 64KB middle + 64KB tail + size)."""
    if cancel_event is not None and cancel_event.is_set():
        return None
    try:
        h = hashlib.blake2b(digest_size=16)
        h.update(str(size).encode("ascii"))
        chunk_sz = 65536
        with path.open("rb") as fh:
            if size <= chunk_sz * 3:
                h.update(fh.read())
            else:
                h.update(fh.read(chunk_sz))
                if cancel_event is not None and cancel_event.is_set():
                    return None
                fh.seek(size // 2 - chunk_sz // 2)
                h.update(fh.read(chunk_sz))
                if cancel_event is not None and cancel_event.is_set():
                    return None
                fh.seek(max(0, size - chunk_sz))
                h.update(fh.read(chunk_sz))
        return h.hexdigest()
    except OSError:
        return None


def _compute_file_blake2b_full(path: Path, cancel_event: threading.Event | None = None) -> str | None:
    """Stage-3 full cryptographic BLAKE2b-256 hash using 1 MB SMB3-optimized sequential buffer."""
    if cancel_event is not None and cancel_event.is_set():
        return None
    try:
        h = hashlib.blake2b(digest_size=32)
        with path.open("rb") as fh:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                chunk = fh.read(1048576)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _path_cache_key(path: Path) -> str:
    raw = str(path)
    norm = raw.lower() if os.name == "nt" else raw
    return hashlib.sha1(norm.encode("utf-8")).hexdigest()[:20]


def _invalidate_derived_previews(
    thumbs_dir: Path,
    cache_dir: Path,
    thumb_path_str: str,
    model_id: int | None = None,
) -> None:
    """Remove stale derived hover sprite, multiview sheet, and GLB/pointcloud cache on reindex."""
    if thumb_path_str:
        tpath = Path(thumb_path_str)
        for derived in (
            thumbs_dir / f"{tpath.stem}_hover4.webp",
            tpath.parent / f"{tpath.stem}_mv.png",
        ):
            try:
                if derived.is_file():
                    derived.unlink()
            except OSError:
                pass
    if model_id is not None and int(model_id) > 0:
        for derived in (
            cache_dir / f"model_{int(model_id)}.glb",
            cache_dir / f"model_{int(model_id)}.pc.json",
            thumbs_dir / f"model_{int(model_id)}_hover4.webp",
            thumbs_dir / f"model_{int(model_id)}_mv.png",
        ):
            try:
                if derived.is_file():
                    derived.unlink()
            except OSError:
                pass


def _drive_label_for_root(root_str: str) -> str:
    p = Path(root_str)
    if p.drive:
        return p.drive.upper()
    return root_str[:42]


def _is_cloud_placeholder(st: os.stat_result) -> bool:
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & WIN_CLOUD_PLACEHOLDER_MASK)


_INSTANT_THUMB_EXTS: frozenset[str] = frozenset({".3mf", ".blend", ".fcstd"})
_NAS_SINGLE_PASS_MAX_BYTES = 64 * 1024 * 1024
_BATCH_UPSERT_SIZE = 250
_MULTIPROCESS_MIN_ITEMS = 48
_MAX_EAGER_SOLID_ARCHIVE_BYTES = 2 * 1024 * 1024 * 1024
_BULK_THUMB_SIZE = 384
_BULK_THUMB_MAX_TRIS = 10_000
_ZIP_NEED_DISK_EXTS: frozenset[str] = frozenset({".step", ".stp", ".iges", ".igs", ".brep", ".brp", ".fcstd", ".obj", ".gltf"})
_MESH_SIDECAR_EXTS: frozenset[str] = frozenset({".mtl", ".bin", ".png", ".jpg", ".jpeg"})

_ORIG_PARSE_3D_FILE = parse_3d_file
_ORIG_IS_VALID_3D_FILE = is_valid_3d_file
_ORIG_GENERATE_THUMB = generate_model_thumbnail
_ORIG_FULL_HASH = _compute_file_blake2b_full


def _can_use_multiprocess_pool() -> bool:
    return (
        parse_3d_file is _ORIG_PARSE_3D_FILE
        and is_valid_3d_file is _ORIG_IS_VALID_3D_FILE
        and generate_model_thumbnail is _ORIG_GENERATE_THUMB
        and _stream_copy_and_hash is _ORIG_STREAM_COPY
        and _compute_file_blake2b_full is _ORIG_FULL_HASH
    )


def _validate_bytes_3d(data: bytes, ext: str) -> bool:
    """In-memory equivalent of is_valid_3d_file for zero-temp-file .zip entries."""
    size = len(data)
    if size <= 0:
        return False
    if ext == ".stl":
        if size < 15 or data[:2] == b"\x30\x82":
            return False
        if size >= 84:
            tri_cnt = struct.unpack_from("<I", data, 80)[0]
            if tri_cnt >= 1 and abs((84 + tri_cnt * 50) - size) <= 2:
                return True
        low_head = data[:4096].lower()
        return b"solid" in low_head[:256] and (b"facet" in low_head or b"endsolid" in low_head)
    if ext == ".obj":
        head = data[:65536]
        if not head or b"\x00" in head:
            return False
        if head[:2] in (b"\x4c\x01", b"\x64\x86", b"\x64\xaa"):
            return False
        if head.startswith((b"\x7fELF", b"!<arch>", b"\x00\x00\xff\xff")):
            return False
        text = head.decode("utf-8", errors="ignore")
        has_v = False
        has_o = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith("v "):
                has_v = True
            elif line.startswith(("f ", "vn ", "vt ", "l ", "p ", "o ", "g ", "mtllib ", "usemtl ")):
                has_o = True
            if has_v and has_o:
                return True
        return has_v
    if ext in (".gco", ".gcode"):
        head = data[:4096]
        if not head or b"\x00" in head[:256]:
            return False
        text = head.decode("utf-8", errors="ignore")
        markers = ("G0 ", "G1 ", "G28", "G90", "G92", "M104", "M109", "M140", ";FLAVOR", "; generated by", "; thumbnail")
        return any(m in text for m in markers)
    return True


def _build_indexed_result(
    path_str: str,
    scan_root_str: str,
    sz: int,
    mtime_ns: int,
    file_tier: str,
    disp_name: str,
    ext: str,
    parsed: ParsedModel,
    c_hash: str | None,
    thumb_path_str: str,
    preview_glb_str: str,
    thumb_pending: int,
    custom_rules: list[dict[str, Any]],
) -> dict[str, Any]:
    scan_root = Path(scan_root_str)
    if is_virtual_archive_path(path_str):
        zip_disk = split_archive_path(path_str)[0]
        classify_target = zip_disk.parent / disp_name
        drive = zip_disk.drive.upper() if zip_disk.drive else _drive_label_for_root(scan_root_str)
    else:
        fpath = Path(path_str)
        classify_target = fpath
        drive = fpath.drive.upper() if fpath.drive else _drive_label_for_root(scan_root_str)

    classified = classify_model(classify_target, parsed, custom_rules=custom_rules, scan_root=scan_root)
    record = {
        "path": path_str,
        "drive": drive,
        "storage_tier": file_tier,
        "filename": disp_name,
        "ext": ext,
        "family": parsed.family,
        "size_bytes": sz,
        "mtime_ns": mtime_ns,
        "content_hash": c_hash,
        "theme": classified.theme,
        "theme_color": classified.theme_color,
        "project_name": classified.project_name,
        "project_root": classified.project_root,
        "vertex_count": parsed.vertex_count,
        "face_count": parsed.face_count,
        "body_count": parsed.body_count,
        "is_watertight": parsed.is_watertight,
        "is_point_cloud": parsed.is_point_cloud,
        "dim_x": parsed.dim_x,
        "dim_y": parsed.dim_y,
        "dim_z": parsed.dim_z,
        "volume_cm3": parsed.volume_cm3,
        "area_cm2": parsed.area_cm2,
        "can_render_3d": parsed.can_render_3d,
        "thumb_path": thumb_path_str,
        "preview_glb_path": preview_glb_str,
        "thumb_pending": thumb_pending,
        "extra_meta": parsed.extra_meta,
    }
    return {
        "invalid": False,
        "record": record,
        "auto_tags": classified.auto_tags,
        "path_str": path_str,
        "filename": disp_name,
        "ext": ext,
        "theme": classified.theme,
        "project": classified.project_name,
    }


def _turbo_process_disk_batch(
    items: list[tuple[str, str, int, int, str, str]],
    thumbs_dir_str: str,
    custom_rules: list[dict[str, Any]],
    needs_hash_sizes: set[int],
) -> list[dict[str, Any]]:
    """Top-level picklable worker for ProcessPoolExecutor: parse + thumb a batch of local/extracted files."""
    thumbs_dir = Path(thumbs_dir_str)
    results: list[dict[str, Any]] = []
    for path_str, scan_root_str, sz, mtime_ns, file_tier, real_src_str in items:
        disp_name = virtual_display_filename(path_str)
        ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
        real_src = Path(real_src_str)
        try:
            if not real_src.is_file() or not is_valid_3d_file(real_src):
                results.append({"invalid": True, "path_str": path_str, "ext": ext})
                continue
            parsed = parse_3d_file(real_src, cache_glb_path=None, bulk_scan=True)
            c_hash: str | None = None
            if (sz <= 1_048_576 or sz in needs_hash_sizes) and 0 < sz <= 64 * 1024 * 1024:
                c_hash = _compute_file_blake2b_full(real_src)
            cache_key = _path_cache_key(Path(path_str))
            thumb_path = thumbs_dir / f"{cache_key}.png"
            generate_model_thumbnail(
                parsed,
                thumb_path,
                size=_BULK_THUMB_SIZE,
                prefer_embedded=True,
                fast_save=True,
                max_tris=_BULK_THUMB_MAX_TRIS,
            )
            results.append(
                _build_indexed_result(
                    path_str=path_str,
                    scan_root_str=scan_root_str,
                    sz=sz,
                    mtime_ns=mtime_ns,
                    file_tier=file_tier,
                    disp_name=disp_name,
                    ext=ext,
                    parsed=parsed,
                    c_hash=c_hash,
                    thumb_path_str=str(thumb_path),
                    preview_glb_str="",
                    thumb_pending=0,
                    custom_rules=custom_rules,
                )
            )
        except Exception:
            results.append({"error": True, "path_str": path_str, "ext": ext})
    return results


def _turbo_process_zip_chunk(
    archive_path_str: str,
    items: list[tuple[str, str, str, int, int, str]],
    thumbs_dir_str: str,
    custom_rules: list[dict[str, Any]],
    needs_hash_sizes: set[int],
) -> list[dict[str, Any]]:
    """Top-level picklable worker: open a .zip archive ONCE and parse up to 32 members in memory."""
    thumbs_dir = Path(thumbs_dir_str)
    results: list[dict[str, Any]] = []
    try:
        with zipfile.ZipFile(archive_path_str, "r") as zf:
            names = zf.namelist()
            lower_map = {n.replace("\\", "/").lower(): n for n in names}
            for path_str, member_norm, scan_root_str, sz, mtime_ns, file_tier in items:
                disp_name = PurePosixPath(member_norm).name
                ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
                target_member = member_norm if member_norm in names else lower_map.get(member_norm.lower())
                if target_member is None:
                    results.append({"invalid": True, "path_str": path_str, "ext": ext})
                    continue
                try:
                    if ext in _ZIP_NEED_DISK_EXTS:
                        with tempfile.TemporaryDirectory(prefix="pv_zc_") as tmpd:
                            tmp_dir = Path(tmpd)
                            raw_bytes = zf.read(target_member)
                            if not _validate_bytes_3d(raw_bytes, ext):
                                results.append({"invalid": True, "path_str": path_str, "ext": ext})
                                continue
                            main_p = tmp_dir / disp_name
                            main_p.write_bytes(raw_bytes)
                            if ext in (".obj", ".gltf"):
                                parent_dir = posixpath.dirname(target_member.replace("\\", "/"))
                                for cand in names:
                                    cn = cand.replace("\\", "/")
                                    if cn == target_member.replace("\\", "/") or cand.endswith("/"):
                                        continue
                                    if posixpath.dirname(cn) == parent_dir and PurePosixPath(cn.lower()).suffix in _MESH_SIDECAR_EXTS:
                                        try:
                                            (tmp_dir / PurePosixPath(cn).name).write_bytes(zf.read(cand))
                                        except Exception:
                                            pass
                            parsed = parse_3d_file(main_p, cache_glb_path=None, bulk_scan=True)
                            c_hash = (
                                hashlib.blake2b(raw_bytes, digest_size=32).hexdigest()
                                if ((sz <= 1_048_576 or sz in needs_hash_sizes) and len(raw_bytes) <= 64 * 1024 * 1024)
                                else None
                            )
                    else:
                        raw_bytes = zf.read(target_member)
                        if not _validate_bytes_3d(raw_bytes, ext):
                            results.append({"invalid": True, "path_str": path_str, "ext": ext})
                            continue
                        parsed = parse_3d_bytes(raw_bytes, disp_name, bulk_scan=True)
                        c_hash = (
                            hashlib.blake2b(raw_bytes, digest_size=32).hexdigest()
                            if ((sz <= 1_048_576 or sz in needs_hash_sizes) and len(raw_bytes) <= 64 * 1024 * 1024)
                            else None
                        )

                    cache_key = _path_cache_key(Path(path_str))
                    thumb_path = thumbs_dir / f"{cache_key}.png"
                    generate_model_thumbnail(
                        parsed,
                        thumb_path,
                        size=_BULK_THUMB_SIZE,
                        prefer_embedded=True,
                        fast_save=True,
                        max_tris=_BULK_THUMB_MAX_TRIS,
                    )
                    results.append(
                        _build_indexed_result(
                            path_str=path_str,
                            scan_root_str=scan_root_str,
                            sz=sz,
                            mtime_ns=mtime_ns,
                            file_tier=file_tier,
                            disp_name=disp_name,
                            ext=ext,
                            parsed=parsed,
                            c_hash=c_hash,
                            thumb_path_str=str(thumb_path),
                            preview_glb_str="",
                            thumb_pending=0,
                            custom_rules=custom_rules,
                        )
                    )
                except Exception:
                    results.append({"error": True, "path_str": path_str, "ext": ext})
    except (OSError, zipfile.BadZipFile):
        for path_str, member_norm, _sr, _sz, _mt, _ft in items:
            disp_name = PurePosixPath(member_norm).name
            ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
            results.append({"error": True, "path_str": path_str, "ext": ext})
    return results


def _is_memory_pressured(
    max_percent: float = 78.0,
    min_avail_bytes: int = 6 * 1024 * 1024 * 1024,
) -> bool:
    """Return True when system RAM/commit usage is high so bulk parsing backs off safely."""
    try:
        vm = psutil.virtual_memory()
        return bool(vm.percent >= max_percent or vm.available < min_avail_bytes)
    except Exception:
        return False


def _stream_copy_and_hash(
    src: Path,
    dst: Path,
    cancel_event: threading.Event | None = None,
) -> str | None:
    """Stream src sequentially once in 1 MB chunks to dst while computing BLAKE2b-256."""
    if cancel_event is not None and cancel_event.is_set():
        return None
    try:
        h = hashlib.blake2b(digest_size=32)
        with src.open("rb") as fh_in, dst.open("wb") as fh_out:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    return None
                chunk = fh_in.read(1048576)
                if not chunk:
                    break
                h.update(chunk)
                fh_out.write(chunk)
        return h.hexdigest()
    except OSError:
        return None


_ORIG_STREAM_COPY = _stream_copy_and_hash


def _resolve_file_tier_cached(
    path_str: str,
    root_tier: str,
    overrides: list[dict[str, str]] | None = None,
) -> str:
    """Resolve storage tier for a file under a scanned root with zero Win32 API calls."""
    norm_raw, _ = _strip_extended_win_prefix(path_str)
    low = norm_raw.lower()
    if overrides:
        for ov in overrides:
            pref = str(ov.get("prefix") or "").strip()
            if pref and (_normalize_prefix_match(path_str, pref) or _normalize_prefix_match(norm_raw, pref)):
                return str(ov.get("tier") or "local")
    if any(marker in low for marker in CLOUD_PATH_MARKERS):
        return "cloud"
    return root_tier


class ScanManager:
    def __init__(self, db: LibraryDatabase, data_dir: Path) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self.thumbs_dir = self.data_dir / "thumbnails"
        self.cache_dir = self.data_dir / "preview_cache"
        self.thumbs_dir.mkdir(parents=True, exist_ok=True)
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        self._lock = threading.Lock()
        self._scan_active = False
        self._cancel_event = threading.Event()
        self._resume_gate = threading.Event()
        self._resume_gate.set()
        self._pre_pause_phase = "walking"
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._empty_state()

        # Lazy thumbnail background worker state
        self._thumb_lock = threading.Lock()
        self._thumb_wake = threading.Event()
        self._thumb_stop = threading.Event()
        self._thumb_thread: threading.Thread | None = None
        self._priority_thumb_ids: list[int] = []
        self._inmem_pending_thumbs: list[dict[str, Any]] = []
        self._thumb_model_locks: dict[int, threading.Lock] = {}
        self._ensure_thumb_worker_started()

    def _get_thumb_model_lock(self, model_id: int) -> threading.Lock:
        with self._thumb_lock:
            lk = self._thumb_model_locks.get(model_id)
            if lk is None:
                lk = threading.Lock()
                self._thumb_model_locks[model_id] = lk
            return lk

    def _ensure_thumb_worker_started(self) -> None:
        with self._thumb_lock:
            if self._thumb_thread is None or not self._thumb_thread.is_alive():
                self._thumb_stop.clear()
                self._thumb_thread = threading.Thread(
                    target=self._thumb_worker_loop,
                    name="pv-lazy-thumbs",
                    daemon=True,
                )
                self._thumb_thread.start()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "status": "idle",
            "phase": "idle",
            "phase_index": 0,
            "phase_total": 3,
            "roots": [],
            "started_at": 0.0,
            "started_at_iso": "",
            "finished_at": 0.0,
            "finished_at_iso": "",
            "elapsed_sec": 0.0,
            "current_drive": "",
            "current_drive_tier": "local",
            "current_drive_index": 0,
            "total_roots": 0,
            "per_drive": [],
            "scanned_dirs": 0,
            "scanned_files": 0,
            "matched_3d": 0,
            "processed_3d": 0,
            "total_to_process": 0,
            "eta_sec": None,
            "paused": False,
            "fast_catalog": False,
            "dedup_only": False,
            "dedup_total": 0,
            "dedup_processed": 0,
            "dedup_stage": "",
            "dedup_groups_found": 0,
            "thumb_queue_pending": 0,
            "indexed_new": 0,
            "updated": 0,
            "skipped_unchanged": 0,
            "errors_count": 0,
            "files_per_sec": 0.0,
            "models_per_sec": 0.0,
            "current_path": "",
            "format_counts": {},
            "recent_discoveries": [],
        }

    def _count_pending_thumbs(self) -> int:
        count_fn = getattr(self.db, "count_pending_thumbnails", None)
        if count_fn is not None:
            try:
                return int(count_fn())
            except Exception:
                return 0
        with self._thumb_lock:
            return len(self._inmem_pending_thumbs)

    def get_status(self) -> dict[str, Any]:
        pending_thumbs = self._count_pending_thumbs()
        with self._lock:
            snap = dict(self._state)
            if snap["status"] in ("scanning", "cancelling") and snap["started_at"] > 0:
                snap["elapsed_sec"] = round(max(0.0, time.time() - snap["started_at"]), 1)
            snap["per_drive"] = [dict(d) for d in self._state["per_drive"]]
            snap["thumb_queue_pending"] = pending_thumbs
            return snap

    def pause(self) -> dict[str, Any]:
        """Pause an active scan cleanly without losing committed batches."""
        self._resume_gate.clear()
        with self._lock:
            if self._state["status"] == "scanning":
                cur_phase = str(self._state.get("phase") or "walking")
                if cur_phase != "paused":
                    self._pre_pause_phase = cur_phase
                self._state["paused"] = True
                self._state["status"] = "paused"
                self._state["phase"] = "paused"
        return self.get_status()

    def resume(self) -> dict[str, Any]:
        """Resume a paused scan."""
        with self._lock:
            if self._state["status"] == "paused" or self._state.get("paused"):
                self._state["paused"] = False
                self._state["status"] = "scanning"
                self._state["phase"] = self._pre_pause_phase or "walking"
        self._resume_gate.set()
        return self.get_status()

    def cancel(self) -> dict[str, Any]:
        self._cancel_event.set()
        self._resume_gate.set()
        with self._lock:
            self._state["paused"] = False
            if self._state["status"] in ("scanning", "paused"):
                self._state["status"] = "cancelling"
                for d in self._state["per_drive"]:
                    if d.get("status") in ("queued", "scanning"):
                        d["status"] = "cancelled"
        return self.get_status()

    def _wait_if_paused(self) -> bool:
        """Block while paused; returns False if cancelled, True if safe to proceed."""
        while not self._resume_gate.is_set() and not self._cancel_event.is_set():
            self._resume_gate.wait(timeout=0.05)
        return not self._cancel_event.is_set()

    def _set_phase(self, phase: str, phase_index: int) -> None:
        with self._lock:
            self._pre_pause_phase = phase
            self._state["phase_index"] = phase_index
            self._state["phase_total"] = 3
            if not self._state.get("paused"):
                self._state["phase"] = phase

    def prioritize_thumbnails(self, model_ids: list[int]) -> dict[str, Any]:
        """Prioritize visible viewport model IDs in the lazy-thumbnail queue."""
        clean_ids: list[int] = []
        seen: set[int] = set()
        for raw_id in model_ids or []:
            try:
                mid = int(raw_id)
            except (TypeError, ValueError):
                continue
            if mid > 0 and mid not in seen:
                seen.add(mid)
                clean_ids.append(mid)

        if clean_ids:
            with self._thumb_lock:
                merged = list(clean_ids)
                for existing_id in self._priority_thumb_ids:
                    if existing_id not in seen:
                        seen.add(existing_id)
                        merged.append(existing_id)
                self._priority_thumb_ids = merged[:200]
            self._wake_thumb_worker()

        pending = self._count_pending_thumbs()
        with self._lock:
            self._state["thumb_queue_pending"] = pending
        return {"ok": True, "pending": pending, "prioritized": len(clean_ids)}

    def _wake_thumb_worker(self) -> None:
        self._ensure_thumb_worker_started()
        self._thumb_wake.set()

    def _finalize_pending_thumb(
        self,
        row: dict[str, Any],
        parsed: ParsedModel,
        thumb_path: Path,
        c_hash: str | None,
    ) -> None:
        model_id = int(row["id"])
        expected_path = str(row["path"])
        expected_size = int(row.get("size_bytes") or 0)
        expected_mtime = int(row.get("mtime_ns") or 0)
        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
        tmp_thumb = thumb_path.with_name(f"{thumb_path.stem}.{os.getpid()}_{threading.get_ident()}.tmp.png")
        try:
            generate_model_thumbnail(
                parsed,
                tmp_thumb,
                size=_BULK_THUMB_SIZE,
                prefer_embedded=True,
                fast_save=True,
                max_tris=_BULK_THUMB_MAX_TRIS,
            )
            has_embedded = bool(parsed.embedded_thumb_png)
            parsed.scene = None
            parsed.point_cloud = None
            parsed.embedded_thumb_png = None
            parsed.preview_tris = None
            parsed.preview_face_rgb = None
            extra_meta = dict(parsed.extra_meta or {})
            extra_meta["fast_catalog_pending"] = None
            extra_meta["thumb_attempt_sig"] = f"{THUMB_RENDER_VER}:{expected_mtime}"
            has_real_render = bool(parsed.face_count > 0 or parsed.vertex_count > 0 or has_embedded)
            if has_real_render:
                extra_meta["large_file_deferred"] = None
                extra_meta["thumb_ver"] = THUMB_RENDER_VER
                extra_meta["has_embedded_thumb"] = True if has_embedded else None
                if extra_meta.get("sampled_large_mesh"):
                    extra_meta["surfel_ver"] = THUMB_RENDER_VER
            else:
                extra_meta["has_embedded_thumb"] = None

            geometry_patch = {
                "vertex_count": parsed.vertex_count,
                "face_count": parsed.face_count,
                "body_count": parsed.body_count,
                "is_watertight": parsed.is_watertight,
                "is_point_cloud": parsed.is_point_cloud,
                "dim_x": parsed.dim_x,
                "dim_y": parsed.dim_y,
                "dim_z": parsed.dim_z,
                "volume_cm3": parsed.volume_cm3,
                "area_cm2": parsed.area_cm2,
                "can_render_3d": parsed.can_render_3d,
                "thumb_path": str(thumb_path),
                "preview_glb_path": "",
                "extra_meta": extra_meta,
            }

            with self._get_thumb_model_lock(model_id):
                if complete_fn is not None:
                    accepted = bool(
                        complete_fn(
                            model_id,
                            geometry_patch=geometry_patch,
                            content_hash=(c_hash if (c_hash and not row.get("content_hash")) else None),
                            expected_path=expected_path,
                            expected_size=expected_size,
                            expected_mtime=expected_mtime,
                        )
                    )
                else:
                    res = self.db.update_model_geometry(
                        model_id,
                        expected_path=expected_path,
                        expected_size=expected_size,
                        expected_mtime=expected_mtime,
                        **geometry_patch,
                    )
                    accepted = res is not None
                    if accepted and c_hash and not row.get("content_hash"):
                        self.db.set_content_hash(
                            model_id,
                            c_hash,
                            expected_path=expected_path,
                            expected_size=expected_size,
                            expected_mtime=expected_mtime,
                        )
                if accepted and tmp_thumb.is_file():
                    os.replace(str(tmp_thumb), str(thumb_path))
        finally:
            try:
                if tmp_thumb.is_file():
                    tmp_thumb.unlink()
            except OSError:
                pass

    def _auto_heal_giant_solid_thumb(self, row: dict[str, Any]) -> None:
        """Render badge thumbnail for >2 GB solid .7z/.rar entry with zero 7z.exe calls."""
        model_id = int(row["id"])
        path_str = str(row["path"])
        expected_size = int(row.get("size_bytes") or 0)
        expected_mtime = int(row.get("mtime_ns") or 0)
        disp_name = str(row.get("filename") or virtual_display_filename(path_str))
        ext = str(row.get("ext") or resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower())
        spec = get_format_spec(ext)
        cache_key = _path_cache_key(Path(path_str))
        thumb_path = self.thumbs_dir / f"{cache_key}.png"
        tmp_thumb = thumb_path.with_name(f"{thumb_path.stem}.{os.getpid()}_{threading.get_ident()}.tmp.png")
        deferred_meta = {
            "large_archive_deferred": True,
            "fast_catalog_pending": None,
            "thumb_attempt_sig": f"{THUMB_RENDER_VER}:{expected_mtime}",
        }
        parsed = ParsedModel(
            ext=ext,
            family=spec.family if spec else "unknown",
            can_render_3d=bool(spec.can_parse_3d if spec else False),
            extra_meta=deferred_meta,
        )
        geometry_patch = {
            "can_render_3d": parsed.can_render_3d,
            "thumb_path": str(thumb_path),
            "preview_glb_path": "",
            "extra_meta": deferred_meta,
        }
        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
        try:
            generate_model_thumbnail(parsed, tmp_thumb, size=_BULK_THUMB_SIZE, fast_save=True)
            with self._get_thumb_model_lock(model_id):
                if complete_fn is not None:
                    accepted = bool(
                        complete_fn(
                            model_id,
                            geometry_patch=geometry_patch,
                            expected_path=path_str,
                            expected_size=expected_size,
                            expected_mtime=expected_mtime,
                        )
                    )
                else:
                    res = self.db.update_model_geometry(
                        model_id,
                        vertex_count=0,
                        face_count=0,
                        body_count=0,
                        is_watertight=False,
                        is_point_cloud=False,
                        dim_x=0.0,
                        dim_y=0.0,
                        dim_z=0.0,
                        volume_cm3=0.0,
                        area_cm2=0.0,
                        can_render_3d=parsed.can_render_3d,
                        thumb_path=str(thumb_path),
                        preview_glb_path="",
                        extra_meta={"large_archive_deferred": True},
                        expected_path=path_str,
                        expected_size=expected_size,
                        expected_mtime=expected_mtime,
                    )
                    accepted = res is not None
                if accepted and tmp_thumb.is_file():
                    os.replace(str(tmp_thumb), str(thumb_path))
        finally:
            try:
                if tmp_thumb.is_file():
                    tmp_thumb.unlink()
            except OSError:
                pass

    def _mark_archive_member_absent(self, model_id: int, arch_p: Path, complete_fn: Any) -> None:
        """Mark an archive member missing and stamp parent archive mtime_ns so startup heal avoids resurrection loops."""
        arch_mtime: int | None = None
        try:
            if arch_p.is_file():
                arch_mtime = int(arch_p.stat().st_mtime_ns)
        except OSError:
            arch_mtime = None
        if arch_mtime is not None and complete_fn is not None:
            try:
                complete_fn(
                    model_id,
                    geometry_patch={
                        "extra_meta": {
                            "archive_member_missing_mtime": arch_mtime,
                            "fast_catalog_pending": None,
                        }
                    },
                )
            except Exception:
                pass
        self.db.mark_missing_by_id(model_id)
        if complete_fn is not None:
            try:
                complete_fn(model_id)
            except Exception:
                pass

    def _process_zip_thumb_group(self, arch_str: str, rows: list[dict[str, Any]]) -> None:
        """Open a .zip archive ONCE and render thumbnails for all claimed rows inside it."""
        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
        try:
            with zipfile.ZipFile(arch_str, "r") as zf:
                names = zf.namelist()
                name_set = set(names)
                lower_map = {n.replace("\\", "/").lower(): n for n in names}
                for row in rows:
                    if self._thumb_stop.is_set():
                        return
                    model_id = int(row["id"])
                    path_str = str(row["path"])
                    disp_name = str(row.get("filename") or virtual_display_filename(path_str))
                    ext = str(row.get("ext") or resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower())
                    c_hash: str | None = row.get("content_hash") or None
                    cache_key = _path_cache_key(Path(path_str))
                    thumb_path = self.thumbs_dir / f"{cache_key}.png"
                    try:
                        _, member = split_archive_path(path_str)
                        member_norm = member.replace("\\", "/").lstrip("/")
                        target_member = (
                            member_norm
                            if member_norm in name_set
                            else (member if member in name_set else lower_map.get(member_norm.lower()))
                        )
                        if target_member is None:
                            self._mark_archive_member_absent(model_id, Path(arch_str), complete_fn)
                            continue
                        raw_bytes: bytes | None = None
                        parsed: ParsedModel | None = None
                        try:
                            raw_bytes = zf.read(target_member)
                        except (NotImplementedError, RuntimeError, zipfile.BadZipFile):
                            # Deflate64 / LZMA / Zstd .zip -> extract via 7z.exe / tar.exe
                            with tempfile.TemporaryDirectory(prefix="pv_z64_") as z64_dir:
                                ext_map = batch_extract_archive_members(
                                    Path(arch_str),
                                    [target_member],
                                    Path(z64_dir),
                                )
                                ext_p = ext_map.get(target_member.replace("\\", "/").lstrip("/"))
                                if ext_p is not None and ext_p.is_file() and is_valid_3d_file(ext_p):
                                    parsed = parse_3d_file(ext_p, cache_glb_path=None, bulk_scan=True)
                                    if c_hash is None and 0 < ext_p.stat().st_size <= 32 * 1024 * 1024:
                                        c_hash = _compute_file_blake2b_full(ext_p)

                        if parsed is None:
                            if raw_bytes is None:
                                if complete_fn is not None:
                                    complete_fn(model_id)
                                continue
                            if not _validate_bytes_3d(raw_bytes, ext):
                                self._mark_archive_member_absent(model_id, Path(arch_str), complete_fn)
                                continue
                            if ext in _ZIP_NEED_DISK_EXTS:
                                with tempfile.TemporaryDirectory(prefix="pv_zt_") as tmpd:
                                    tmp_dir = Path(tmpd)
                                    main_p = tmp_dir / disp_name
                                    main_p.write_bytes(raw_bytes)
                                    if ext in (".obj", ".gltf"):
                                        parent_dir = posixpath.dirname(target_member.replace("\\", "/"))
                                        for cand in names:
                                            cn = cand.replace("\\", "/")
                                            if cn == target_member.replace("\\", "/") or cand.endswith("/"):
                                                continue
                                            if (
                                                posixpath.dirname(cn) == parent_dir
                                                and PurePosixPath(cn.lower()).suffix in _MESH_SIDECAR_EXTS
                                            ):
                                                try:
                                                    (tmp_dir / PurePosixPath(cn).name).write_bytes(zf.read(cand))
                                                except Exception:
                                                    pass
                                    parsed = parse_3d_file(main_p, cache_glb_path=None, bulk_scan=True)
                            else:
                                parsed = parse_3d_bytes(raw_bytes, disp_name, bulk_scan=True)
                            if c_hash is None and 0 < len(raw_bytes) <= 32 * 1024 * 1024:
                                c_hash = hashlib.blake2b(raw_bytes, digest_size=32).hexdigest()
                        self._finalize_pending_thumb(row, parsed, thumb_path, c_hash)
                    except sqlite3.Error:
                        raise
                    except Exception:
                        if complete_fn is not None:
                            try:
                                complete_fn(model_id)
                            except Exception:
                                pass
        except (OSError, zipfile.BadZipFile):
            for row in rows:
                if complete_fn is not None:
                    try:
                        complete_fn(int(row["id"]))
                    except Exception:
                        pass

    def _process_solid_thumb_group(self, arch_str: str, rows: list[dict[str, Any]]) -> None:
        """Batch-extract <=2 GB .7z/.rar members once and render thumbnails for all claimed rows."""
        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
        arch_p = Path(arch_str)
        member_pairs: list[tuple[dict[str, Any], str]] = []
        for row in rows:
            try:
                _, member = split_archive_path(str(row["path"]))
                member_pairs.append((row, member.replace("\\", "/").lstrip("/")))
            except ValueError:
                if complete_fn is not None:
                    try:
                        complete_fn(int(row["id"]))
                    except Exception:
                        pass
        if not member_pairs:
            return
        solid_probe: tuple[bool, set[str]] | None = None
        with tempfile.TemporaryDirectory(prefix="pv_thumb_solid_") as stage_dir:
            extracted_map = batch_extract_archive_members(
                arch_p,
                [m for _, m in member_pairs],
                Path(stage_dir),
            )
            for row, member_norm in member_pairs:
                if self._thumb_stop.is_set():
                    return
                model_id = int(row["id"])
                path_str = str(row["path"])
                sz = int(row.get("size_bytes") or 0)
                c_hash: str | None = row.get("content_hash") or None
                cache_key = _path_cache_key(Path(path_str))
                thumb_path = self.thumbs_dir / f"{cache_key}.png"
                ext_path = extracted_map.get(member_norm)
                if ext_path is None or not ext_path.is_file() or not is_valid_3d_file(ext_path):
                    # Only mark missing if the parent archive is gone OR member is confirmed absent in archive listing
                    if not arch_p.is_file():
                        self.db.mark_missing_by_id(model_id)
                        if complete_fn is not None:
                            complete_fn(model_id)
                    else:
                        if solid_probe is None:
                            solid_probe = probe_archive_member_names_lower(arch_p)
                        probe_ok, members_lower = solid_probe
                        if probe_ok and member_norm.lower() not in members_lower:
                            self._mark_archive_member_absent(model_id, arch_p, complete_fn)
                        elif complete_fn is not None:
                            complete_fn(
                                model_id,
                                geometry_patch={
                                    "extra_meta": {
                                        "thumb_attempt_sig": f"{THUMB_RENDER_VER}:{int(row.get('mtime_ns') or 0)}",
                                        "fast_catalog_pending": None,
                                    }
                                },
                            )
                    continue
                try:
                    parsed = parse_3d_file(ext_path, cache_glb_path=None, bulk_scan=True)
                    if c_hash is None and 0 < sz <= 32 * 1024 * 1024:
                        c_hash = _compute_file_blake2b_full(ext_path)
                    self._finalize_pending_thumb(row, parsed, thumb_path, c_hash)
                except sqlite3.Error:
                    raise
                except Exception:
                    if complete_fn is not None:
                        try:
                            complete_fn(model_id)
                        except Exception:
                            pass

    def _process_one_pending_thumb(self, row: dict[str, Any]) -> None:
        model_id = int(row["id"])
        path_str = str(row["path"])
        disp_name = str(row.get("filename") or virtual_display_filename(path_str))
        sz = int(row.get("size_bytes") or 0)
        file_tier = str(row.get("storage_tier") or "local")

        cache_key = _path_cache_key(Path(path_str))
        thumb_path = self.thumbs_dir / f"{cache_key}.png"
        c_hash: str | None = row.get("content_hash") or None
        parsed: ParsedModel | None = None

        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)

        try:
            if (
                file_tier == "nas"
                and not is_virtual_archive_path(path_str)
                and 0 < sz <= _NAS_SINGLE_PASS_MAX_BYTES
            ):
                with tempfile.TemporaryDirectory(prefix="pv_nas_thumb_") as tmp_dir:
                    local_tmp = Path(tmp_dir) / disp_name
                    c_hash_new = _stream_copy_and_hash(Path(path_str), local_tmp)
                    if c_hash_new:
                        c_hash = c_hash or c_hash_new
                    if not local_tmp.is_file() or not is_valid_3d_file(local_tmp):
                        self.db.mark_missing_by_id(model_id)
                        if complete_fn is not None:
                            complete_fn(model_id)
                        return
                    parsed = parse_3d_file(local_tmp, cache_glb_path=None, bulk_scan=True)
            else:
                with materialize_model_path(path_str) as real_src:
                    if not real_src.is_file() or not is_valid_3d_file(real_src):
                        self.db.mark_missing_by_id(model_id)
                        if complete_fn is not None:
                            complete_fn(model_id)
                        return
                    parsed = parse_3d_file(real_src, cache_glb_path=None, bulk_scan=True)
                    if c_hash is None and 0 < sz <= 32 * 1024 * 1024:
                        c_hash = _compute_file_blake2b_full(real_src)
        except Exception:
            if complete_fn is not None:
                try:
                    complete_fn(model_id)
                except Exception:
                    pass
            return

        if parsed is None:
            if complete_fn is not None:
                complete_fn(model_id)
            return

        self._finalize_pending_thumb(row, parsed, thumb_path, c_hash)

    def heal_unrendered_thumbnails_on_startup(self) -> None:
        """Non-destructively rehabilitate falsely-missing archive rows & re-queue stale placeholders in short transactions."""
        def _bg_heal() -> None:
            try:
                with self.db._lock:
                    missing_rows = self.db._conn.execute(
                        "SELECT id, path, extra_meta_json FROM models WHERE is_missing = 1"
                    ).fetchall()

                rehab_ids: list[int] = []
                stamp_absent: list[tuple[int, int]] = []
                arch_mtime_cache: dict[str, int | None] = {}
                arch_members_cache: dict[str, tuple[bool, set[str]]] = {}

                for r in missing_rows:
                    mid = int(r["id"])
                    p_str = str(r["path"] or "")
                    if not p_str:
                        continue
                    if "::" not in p_str:
                        try:
                            if Path(p_str).is_file():
                                rehab_ids.append(mid)
                        except OSError:
                            continue
                        continue

                    try:
                        arch_p, member = split_archive_path(p_str)
                    except ValueError:
                        continue
                    arch_key = str(arch_p)
                    if arch_key not in arch_mtime_cache:
                        try:
                            arch_mtime_cache[arch_key] = int(arch_p.stat().st_mtime_ns) if arch_p.is_file() else None
                        except OSError:
                            arch_mtime_cache[arch_key] = None
                    arch_mtime = arch_mtime_cache[arch_key]
                    if arch_mtime is None:
                        continue

                    try:
                        meta = json.loads(r["extra_meta_json"] or "{}")
                        if not isinstance(meta, dict):
                            meta = {}
                    except Exception:
                        meta = {}
                    if meta.get("archive_member_missing_mtime") == arch_mtime:
                        continue

                    if arch_key not in arch_members_cache:
                        arch_members_cache[arch_key] = probe_archive_member_names_lower(arch_p)
                    probe_ok, members_set = arch_members_cache[arch_key]
                    if probe_ok:
                        m_norm = member.replace("\\", "/").lstrip("/").lower()
                        if m_norm not in members_set:
                            stamp_absent.append((mid, arch_mtime))
                            continue
                    rehab_ids.append(mid)

                # Apply rehabilitation in short 100-row transactions with rollback & logging
                for i in range(0, len(rehab_ids), 100):
                    chunk = rehab_ids[i : i + 100]
                    ph = ",".join("?" for _ in chunk)
                    with self.db._lock:
                        try:
                            self.db._conn.execute(
                                f"UPDATE models SET is_missing = 0, thumb_pending = 1 WHERE id IN ({ph})",
                                tuple(chunk),
                            )
                            for mid in chunk:
                                self.db._sync_fts_row_unlocked(mid)
                            self.db._conn.commit()
                            self.db._invalidate_caches()
                        except Exception as exc:
                            self.db._conn.rollback()
                            _SCANNER_LOG.warning("Startup heal rehab batch failed: %s", exc)
                    time.sleep(0.005)

                for i in range(0, len(stamp_absent), 100):
                    chunk_s = stamp_absent[i : i + 100]
                    with self.db._lock:
                        try:
                            for mid, amtime in chunk_s:
                                row_m = self.db._conn.execute(
                                    "SELECT extra_meta_json FROM models WHERE id = ?", (mid,)
                                ).fetchone()
                                if not row_m:
                                    continue
                                try:
                                    em = json.loads(row_m["extra_meta_json"] or "{}")
                                    if not isinstance(em, dict):
                                        em = {}
                                except Exception:
                                    em = {}
                                em["archive_member_missing_mtime"] = amtime
                                self.db._conn.execute(
                                    "UPDATE models SET extra_meta_json = ? WHERE id = ?",
                                    (json.dumps(em, ensure_ascii=False), mid),
                                )
                            self.db._conn.commit()
                        except Exception as exc:
                            self.db._conn.rollback()
                            _SCANNER_LOG.warning("Startup heal stamp-absent batch failed: %s", exc)
                    time.sleep(0.005)

                with self.db._lock:
                    cand_rows = self.db._conn.execute(
                        "SELECT id, ext, mtime_ns, face_count, vertex_count, thumb_path, extra_meta_json, is_missing "
                        "FROM models WHERE is_missing = 0 AND thumb_pending = 0 AND ("
                        "  (COALESCE(face_count, 0) = 0 AND COALESCE(vertex_count, 0) = 0) "
                        "  OR extra_meta_json LIKE '%sampled_large_mesh%' "
                        "  OR extra_meta_json LIKE '%large_file_deferred%'"
                        ")"
                    ).fetchall()

                requeue_ids: list[int] = []
                for cr in cand_rows:
                    tp_str = str(cr["thumb_path"] or "")
                    try:
                        tp_ok = bool(tp_str) and Path(tp_str).is_file()
                    except OSError:
                        tp_ok = False
                    if model_needs_thumbnail_regen(dict(cr), tp_ok, THUMB_RENDER_VER):
                        requeue_ids.append(int(cr["id"]))

                for i in range(0, len(requeue_ids), 100):
                    chunk_q = requeue_ids[i : i + 100]
                    ph = ",".join("?" for _ in chunk_q)
                    with self.db._lock:
                        try:
                            self.db._conn.execute(
                                f"UPDATE models SET thumb_pending = 1 WHERE id IN ({ph})",
                                tuple(chunk_q),
                            )
                            self.db._conn.commit()
                            self.db._invalidate_caches()
                        except Exception as exc:
                            self.db._conn.rollback()
                            _SCANNER_LOG.warning("Startup heal re-queue batch failed: %s", exc)
                    time.sleep(0.005)

                with self.db._lock:
                    pending_cnt = int(
                        self.db._conn.execute(
                            "SELECT COUNT(*) AS c FROM models WHERE thumb_pending = 1 AND is_missing = 0"
                        ).fetchone()["c"]
                    )

                if pending_cnt > 0:
                    self._wake_thumb_worker()
            except Exception as exc:
                _SCANNER_LOG.warning("Startup thumbnail heal aborted: %s", exc)

        threading.Thread(target=_bg_heal, name="pv-thumb-heal", daemon=True).start()

    def _thumb_worker_loop(self) -> None:
        while not self._thumb_stop.is_set():
            self._thumb_wake.wait(timeout=1.5)
            self._thumb_wake.clear()
            if self._thumb_stop.is_set():
                break

            while not self._thumb_stop.is_set():
                with self._thumb_lock:
                    prio_ids = list(self._priority_thumb_ids)
                with self._lock:
                    is_scanning = self._state.get("status") == "scanning"
                if is_scanning and not prio_ids:
                    break

                with self._thumb_lock:
                    prio_ids = list(self._priority_thumb_ids)
                    self._priority_thumb_ids.clear()

                claim_fn = getattr(self.db, "claim_pending_thumbnails", None)
                batch: list[dict[str, Any]] = []
                try:
                    if claim_fn is not None:
                        batch = list(claim_fn(prioritize_ids=prio_ids, limit=48))
                    else:
                        with self._thumb_lock:
                            if self._inmem_pending_thumbs:
                                if prio_ids:
                                    prio_order = {mid: idx for idx, mid in enumerate(prio_ids)}
                                    self._inmem_pending_thumbs.sort(
                                        key=lambda r: (
                                            0 if int(r["id"]) in prio_order else 1,
                                            prio_order.get(int(r["id"]), 0),
                                        )
                                    )
                                batch = self._inmem_pending_thumbs[:48]
                                self._inmem_pending_thumbs = self._inmem_pending_thumbs[48:]
                except (sqlite3.Error, RuntimeError):
                    return

                if not batch:
                    with self._lock:
                        self._state["thumb_queue_pending"] = 0
                    break

                giant_solid_rows: list[dict[str, Any]] = []
                zip_rows_by_arch: dict[str, list[dict[str, Any]]] = {}
                solid_rows_by_arch: dict[str, list[dict[str, Any]]] = {}
                disk_rows: list[dict[str, Any]] = []
                arch_size_cache: dict[str, int] = {}

                for row_item in batch:
                    p_str = str(row_item.get("path") or "")
                    if is_virtual_archive_path(p_str):
                        try:
                            arch_p, _ = split_archive_path(p_str)
                            arch_str = str(arch_p)
                            arch_ext = arch_p.suffix.lower()
                            if arch_ext in (".7z", ".rar"):
                                if arch_str not in arch_size_cache:
                                    try:
                                        arch_size_cache[arch_str] = int(arch_p.stat().st_size)
                                    except OSError:
                                        arch_size_cache[arch_str] = 0
                                if arch_size_cache[arch_str] > _MAX_EAGER_SOLID_ARCHIVE_BYTES:
                                    giant_solid_rows.append(row_item)
                                else:
                                    solid_rows_by_arch.setdefault(arch_str, []).append(row_item)
                            elif arch_ext == ".zip":
                                zip_rows_by_arch.setdefault(arch_str, []).append(row_item)
                            else:
                                disk_rows.append(row_item)
                        except ValueError:
                            disk_rows.append(row_item)
                    else:
                        disk_rows.append(row_item)

                # Auto-heal >2 GB solid .7z/.rar rows immediately with 0 7z.exe calls
                for g_row in giant_solid_rows:
                    if self._thumb_stop.is_set():
                        return
                    try:
                        self._auto_heal_giant_solid_thumb(g_row)
                    except (sqlite3.Error, RuntimeError):
                        return
                    except Exception:
                        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
                        if complete_fn is not None:
                            try:
                                complete_fn(int(g_row["id"]))
                            except Exception:
                                pass

                def _run_thumb_row(row_item: dict[str, Any]) -> None:
                    if self._thumb_stop.is_set():
                        return
                    try:
                        self._process_one_pending_thumb(row_item)
                    except (sqlite3.Error, RuntimeError):
                        raise
                    except Exception:
                        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
                        if complete_fn is not None:
                            try:
                                complete_fn(int(row_item["id"]))
                            except Exception:
                                pass

                work_callables: list[tuple[Any, tuple[Any, ...]]] = []
                for arch_str, z_rows in zip_rows_by_arch.items():
                    work_callables.append((self._process_zip_thumb_group, (arch_str, z_rows)))
                for arch_str, s_rows in solid_rows_by_arch.items():
                    work_callables.append((self._process_solid_thumb_group, (arch_str, s_rows)))
                for d_row in disk_rows:
                    work_callables.append((_run_thumb_row, (d_row,)))

                if work_callables:
                    if _is_memory_pressured():
                        gc.collect()
                        max_w = 1
                    else:
                        max_w = min(4, len(work_callables))
                    try:
                        with ThreadPoolExecutor(max_workers=max_w) as tpool:
                            futs = [tpool.submit(fn, *args) for fn, args in work_callables]
                            for fut in futs:
                                if self._thumb_stop.is_set():
                                    return
                                fut.result()
                    except (sqlite3.Error, RuntimeError):
                        return

                gc.collect()
                pending = self._count_pending_thumbs()
                with self._lock:
                    self._state["thumb_queue_pending"] = pending

    def start_scan(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
        hydrate_cloud: bool = False,
        fast_catalog: bool = False,
        dedup_only: bool = False,
    ) -> dict[str, Any]:
        prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive() and self._state.get("status") == "cancelling":
            prev_thread.join(timeout=1.5)
        with self._lock:
            if (
                self._scan_active
                or (
                    self._state["status"] in ("scanning", "cancelling", "paused")
                    and self._thread is not None
                    and self._thread.is_alive()
                )
            ):
                return dict(self._state)
            self._scan_active = True
            self._cancel_event.clear()
            self._resume_gate.set()
            self._init_scan_state(paths, fast_catalog=fast_catalog, dedup_only=dedup_only)
            self._thread = threading.Thread(
                target=self._run_scan,
                args=(
                    list(paths),
                    force_reindex,
                    list(extra_exclusions or []),
                    hydrate_cloud,
                    fast_catalog,
                    dedup_only,
                ),
                daemon=True,
            )
            try:
                self._thread.start()
            except Exception:
                self._scan_active = False
                self._state["status"] = "failed"
                self._state["phase"] = "failed"
                self._state["finished_at"] = time.time()
                raise
            return dict(self._state)

    def scan_sync(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
        hydrate_cloud: bool = False,
        fast_catalog: bool = False,
        dedup_only: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if (
                self._scan_active
                or (
                    self._state["status"] in ("scanning", "cancelling", "paused")
                    and self._thread is not None
                    and self._thread.is_alive()
                )
            ):
                raise RuntimeError("A scan is already in progress")
            self._scan_active = True
            self._cancel_event.clear()
            self._resume_gate.set()
            self._init_scan_state(paths, fast_catalog=fast_catalog, dedup_only=dedup_only)
        self._run_scan(
            list(paths),
            force_reindex,
            list(extra_exclusions or []),
            hydrate_cloud,
            fast_catalog,
            dedup_only,
        )
        return self.get_status()

    def index_single_file(self, file_path: Path | str) -> int | None:
        """Index a single 3D file immediately (< 50 ms) without scanning its parent directory."""
        try:
            target = Path(file_path).resolve()
            if not target.is_file():
                return None
            st = target.stat()
        except OSError:
            return None

        path_str = str(target)
        sz = int(st.st_size)
        mtime_ns = int(st.st_mtime_ns)

        existing = self.db.get_model_by_path(path_str)
        if (
            existing is not None
            and int(existing.get("size_bytes") or 0) == sz
            and int(existing.get("mtime_ns") or 0) == mtime_ns
            and not int(existing.get("is_missing") or 0)
        ):
            return int(existing["id"])

        ext = resolve_3d_extension(target.name) or target.suffix.lower()
        if ext not in SUPPORTED_EXTENSIONS or not is_valid_3d_file(target):
            return int(existing["id"]) if existing is not None else None

        try:
            parsed = parse_3d_file(target, cache_glb_path=None, bulk_scan=True)
            cache_key = _path_cache_key(target)
            thumb_path = self.thumbs_dir / f"{cache_key}.png"
            generate_model_thumbnail(
                parsed,
                thumb_path,
                size=_BULK_THUMB_SIZE,
                prefer_embedded=True,
                fast_save=True,
                max_tris=_BULK_THUMB_MAX_TRIS,
            )
            c_hash: str | None = None
            if 0 < sz <= 64 * 1024 * 1024:
                c_hash = _compute_file_blake2b_full(target)
            sinfo = detect_storage_info(path_str)
            custom_rules = self.db.list_classification_rules() if hasattr(self.db, "list_classification_rules") else []
            res = _build_indexed_result(
                path_str=path_str,
                scan_root_str=str(target.parent),
                sz=sz,
                mtime_ns=mtime_ns,
                file_tier=sinfo["tier"],
                disp_name=target.name,
                ext=ext,
                parsed=parsed,
                c_hash=c_hash,
                thumb_path_str=str(thumb_path),
                preview_glb_str="",
                thumb_pending=0,
                custom_rules=custom_rules,
            )
            self.db.upsert_models_batch([(res["record"], res["auto_tags"])])
            row = self.db.get_model_by_path(path_str)
            return int(row["id"]) if row is not None else None
        except Exception:
            return int(existing["id"]) if existing is not None else None

    def scan_folder_quick(self, folder_path: str) -> dict[str, Any]:
        """Trigger an incremental rescan for a watched folder when the scanner is idle."""
        clean = str(folder_path or "").strip()
        if not clean:
            return self.get_status()
        self.db.record_watch_event(clean)
        return self.start_scan([clean], force_reindex=False)

    def _init_scan_state(
        self,
        paths: list[str],
        fast_catalog: bool = False,
        dedup_only: bool = False,
    ) -> None:
        now = time.time()
        overrides = self.db.list_storage_overrides()
        root_cache: dict[str, dict[str, str]] = {}
        per_drive = []
        for raw in paths:
            cache_key = raw.strip().lower()
            sinfo = root_cache.get(cache_key)
            if sinfo is None:
                sinfo = detect_storage_info(raw, overrides=overrides)
                root_cache[cache_key] = sinfo
            per_drive.append({
                "root": raw,
                "drive_label": _drive_label_for_root(raw),
                "tier": sinfo["tier"],
                "protocol": sinfo["protocol"],
                "status": "queued",
                "scanned_files": 0,
                "matched_3d": 0,
                "elapsed_sec": 0.0,
            })
        initial_phase = "deduplicating" if dedup_only else "walking"
        self._pre_pause_phase = initial_phase
        self._state = self._empty_state()
        self._state.update({
            "status": "scanning",
            "phase": initial_phase,
            "phase_index": 3 if dedup_only else 1,
            "phase_total": 3,
            "fast_catalog": bool(fast_catalog),
            "dedup_only": bool(dedup_only),
            "roots": list(paths),
            "started_at": now,
            "started_at_iso": datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "total_roots": len(paths),
            "per_drive": per_drive,
        })

    def _walk_root_concurrent(
        self,
        root_path: Path,
        root_tier: str,
        root_idx: int,
        excluded: set[str],
        existing_idx: dict[str, tuple[int, int, int, str]],
        archive_cache: dict[str, tuple[int, int, list[tuple[str, int, int]]]],
        fallback_archive_entries: dict[tuple[str, int], list[tuple[str, int, int]]],
        archive_crc_map: dict[tuple[str, str], int],
        newly_listed_archives: list[tuple[str, int, int, list[tuple[str, int, int]]]],
        force_reindex: bool,
        max_workers: int,
        started_ts: float,
        drv_start: float,
        prior_dirs: int,
        prior_files: int,
        prior_matched: int,
        prior_errors: int,
        existing_thumb_names: set[str] | None = None,
    ) -> tuple[list[tuple[Path, Path, int, int, bool, bool]], int, int, int]:
        """Fast multi-worker scandir traversal overlapping NVMe/SMB directory RTT with 0 file opens."""
        candidates: list[tuple[Path, Path, int, int, bool, bool]] = []
        scanned_dirs = 0
        scanned_files = 0
        errors_count = 0
        pending_dirs: deque[Path] = deque([root_path])
        lock = threading.Lock()
        last_dir_path = str(root_path)

        def _thumb_exists_fast(tp: str) -> bool:
            if not tp:
                return False
            if existing_thumb_names is not None:
                return os.path.basename(tp) in existing_thumb_names
            return Path(tp).is_file()

        def scan_one_dir(
            cur_dir: Path,
        ) -> tuple[
            list[Path],
            list[tuple[Path, Path, int, int, bool, bool]],
            list[tuple[tuple[str, str], int]],
            list[tuple[str, int, int, list[tuple[str, int, int]]]],
            int,
            int,
            str,
        ]:
            sub_dirs: list[Path] = []
            local_cands: list[tuple[Path, Path, int, int, bool, bool]] = []
            local_crcs: list[tuple[tuple[str, str], int]] = []
            local_new_archives: list[tuple[str, int, int, list[tuple[str, int, int]]]] = []
            f_cnt = 0
            e_cnt = 0
            cur_str = str(cur_dir)
            if not self._wait_if_paused():
                return sub_dirs, local_cands, local_crcs, local_new_archives, f_cnt, e_cnt, cur_str
            is_root_dir = cur_dir == root_path
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        if self._cancel_event.is_set():
                            break
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                low_dir = entry.name.lower()
                                if low_dir in excluded:
                                    continue
                                if root_tier == "nas" and is_root_dir and low_dir in UNRAID_NAS_SYSTEM_SHARES:
                                    continue
                                sub_dirs.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                f_cnt += 1
                                low_name = entry.name.lower()
                                if is_supported_archive_name(low_name):
                                    st = entry.stat(follow_symlinks=False)
                                    arch_size = int(st.st_size)
                                    if arch_size <= 0 or _is_cloud_placeholder(st):
                                        continue
                                    zip_mtime_ns = int(st.st_mtime_ns)
                                    arch_key = entry.path

                                    cached = archive_cache.get(arch_key)
                                    if (
                                        not force_reindex
                                        and cached is not None
                                        and cached[0] == zip_mtime_ns
                                        and cached[1] == arch_size
                                    ):
                                        entries_with_crc = cached[2]
                                    elif (
                                        not force_reindex
                                        and (arch_key, zip_mtime_ns) in fallback_archive_entries
                                    ):
                                        entries_with_crc = fallback_archive_entries[(arch_key, zip_mtime_ns)]
                                    else:
                                        entries_with_crc = list_archive_3d_entries_with_crc(
                                            Path(entry.path), SUPPORTED_EXTENSIONS
                                        )
                                        local_new_archives.append(
                                            (arch_key, zip_mtime_ns, arch_size, entries_with_crc)
                                        )

                                    for member, u_size, crc32_int in entries_with_crc:
                                        if self._cancel_event.is_set():
                                            break
                                        if crc32_int > 0:
                                            local_crcs.append(((arch_key, member), crc32_int))
                                        vpath = Path(f"{entry.path}::{member}")
                                        vpath_key = str(vpath)
                                        prev_v = existing_idx.get(vpath_key)
                                        unchanged = (
                                            prev_v is not None
                                            and not force_reindex
                                            and prev_v[0] == u_size
                                            and prev_v[1] == zip_mtime_ns
                                            and _thumb_exists_fast(prev_v[3])
                                        )
                                        local_cands.append(
                                            (vpath, root_path, u_size, zip_mtime_ns, unchanged, False)
                                        )
                                    continue

                                ext = resolve_3d_extension(entry.name)
                                if not ext:
                                    continue
                                st = entry.stat(follow_symlinks=False)
                                sz = int(st.st_size)
                                if sz <= 0:
                                    continue
                                mtime_ns = int(st.st_mtime_ns)
                                fpath = Path(entry.path)
                                prev = existing_idx.get(entry.path)
                                # Opt 1: Zero extra file opens when unchanged!
                                if (
                                    prev is not None
                                    and not force_reindex
                                    and prev[0] == sz
                                    and prev[1] == mtime_ns
                                    and _thumb_exists_fast(prev[3])
                                ):
                                    local_cands.append((fpath, root_path, sz, mtime_ns, True, False))
                                    continue
                                if self._cancel_event.is_set():
                                    break
                                is_stub = _is_cloud_placeholder(st)
                                # Zero-File-Open Phase 1 on all drives: defer header validation to Phase 2!
                                local_cands.append((fpath, root_path, sz, mtime_ns, False, is_stub))
                        except OSError:
                            e_cnt += 1
            except OSError:
                e_cnt += 1
            return sub_dirs, local_cands, local_crcs, local_new_archives, f_cnt, e_cnt, cur_str

        pool = ThreadPoolExecutor(max_workers=max(1, max_workers))
        try:
            in_flight: set[Future[Any]] = set()
            batch_limit = 72 if root_tier == "nas" else max(4, max_workers * 3)
            last_pub_ts = time.monotonic()
            while (pending_dirs or in_flight) and not self._cancel_event.is_set():
                if not self._wait_if_paused():
                    break
                while pending_dirs and len(in_flight) < batch_limit and not self._cancel_event.is_set():
                    if not self._resume_gate.is_set():
                        break
                    nxt = pending_dirs.popleft()
                    in_flight.add(pool.submit(scan_one_dir, nxt))
                if not in_flight:
                    if pending_dirs and not self._resume_gate.is_set():
                        continue
                    break
                done, in_flight = wait(in_flight, timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in done:
                    if self._cancel_event.is_set():
                        break
                    try:
                        sub_dirs, local_cands, local_crcs, local_new_arch, f_cnt, e_cnt, d_path = fut.result()
                    except Exception:
                        sub_dirs, local_cands, local_crcs, local_new_arch, f_cnt, e_cnt, d_path = (
                            [],
                            [],
                            [],
                            [],
                            0,
                            1,
                            last_dir_path,
                        )
                    with lock:
                        scanned_dirs += 1
                        scanned_files += f_cnt
                        errors_count += e_cnt
                        last_dir_path = d_path
                        candidates.extend(local_cands)
                        pending_dirs.extend(sub_dirs)
                        for k_crc, v_crc in local_crcs:
                            archive_crc_map[k_crc] = v_crc
                        if local_new_arch:
                            newly_listed_archives.extend(local_new_arch)

                now_m = time.monotonic()
                if (now_m - last_pub_ts) >= 0.4:
                    last_pub_ts = now_m
                    cum_dirs = prior_dirs + scanned_dirs
                    cum_files = prior_files + scanned_files
                    cum_matched = prior_matched + len(candidates)
                    cum_errors = prior_errors + errors_count
                    elapsed = max(time.time() - started_ts, 0.01)
                    drv_elapsed = round(max(0.0, time.time() - drv_start), 2)
                    with self._lock:
                        self._state["scanned_dirs"] = cum_dirs
                        self._state["scanned_files"] = cum_files
                        self._state["matched_3d"] = cum_matched
                        self._state["errors_count"] = cum_errors
                        self._state["files_per_sec"] = round(cum_files / elapsed, 1)
                        self._state["current_path"] = last_dir_path
                        if root_idx < len(self._state["per_drive"]):
                            self._state["per_drive"][root_idx].update({
                                "scanned_files": scanned_files,
                                "matched_3d": len(candidates),
                                "elapsed_sec": drv_elapsed,
                            })
            if self._cancel_event.is_set():
                for fut in in_flight:
                    fut.cancel()
        finally:
            pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

        return candidates, scanned_dirs, scanned_files, errors_count

    def _run_scan(
        self,
        paths: list[str],
        force_reindex: bool,
        extra_exclusions: list[str],
        hydrate_cloud: bool,
        fast_catalog: bool = False,
        dedup_only: bool = False,
    ) -> None:
        started = self._state.get("started_at") or time.time()
        try:
            started = self._state["started_at"] or time.time()
            excluded = set(DEFAULT_EXCLUDED_DIRS) | {e.strip().lower() for e in extra_exclusions if e.strip()}
            existing_idx = self.db.get_existing_file_index()
            custom_rules = self.db.list_rules()
            overrides = self.db.list_storage_overrides()

            # Per-root storage tier cache (avoids calling Win32 APIs per file)
            storage_info_cache: dict[str, dict[str, str]] = {}

            def _get_root_storage_info(root_str: str) -> dict[str, str]:
                key = root_str.strip().lower()
                cached = storage_info_cache.get(key)
                if cached is None:
                    cached = detect_storage_info(root_str, overrides=overrides)
                    storage_info_cache[key] = cached
                return cached

            # Archive cache + fallback reconstruction from existing_idx for 0 SMB opens on unchanged archives
            get_arch_cache_fn = getattr(self.db, "get_archive_cache_map", None)
            archive_cache: dict[str, tuple[int, int, list[tuple[str, int, int]]]] = (
                get_arch_cache_fn() if get_arch_cache_fn is not None else {}
            )
            fallback_archive_entries: dict[tuple[str, int], list[tuple[str, int, int]]] = {}
            if not dedup_only:
                for vpath_str, (u_sz, v_mtime_ns, _mid, _tp) in existing_idx.items():
                    if is_virtual_archive_path(vpath_str):
                        try:
                            arch_p, member = split_archive_path(vpath_str)
                        except ValueError:
                            continue
                        fallback_archive_entries.setdefault((str(arch_p), v_mtime_ns), []).append((member, u_sz, 0))

            archive_crc_map: dict[tuple[str, str], int] = {}
            newly_listed_archives: list[tuple[str, int, int, list[tuple[str, int, int]]]] = []

            all_candidates: list[tuple[Path, Path, int, int, bool, bool, str]] = []
            total_dirs = 0
            total_files = 0
            total_errors = 0
            indexed_new = 0
            updated = 0
            skipped_unchanged = 0
            invalid_skipped = 0
            processed_3d = 0
            fmt_counts: Counter[str] = Counter()
            recent_disc: list[dict[str, str]] = []
            to_parse: list[tuple[Path, Path, int, int, bool, str]] = []

            if dedup_only:
                with self._lock:
                    self._state["matched_3d"] = len(existing_idx)
            else:
                # ====================================================================
                # PHASE 1: Zero-File-Open Multi-Worker Walk (NVMe + SMB/NAS)
                # ====================================================================
                self._set_phase("walking", 1)
                try:
                    existing_thumb_names: set[str] | None = {
                        e.name for e in os.scandir(self.thumbs_dir) if e.is_file()
                    }
                except OSError:
                    existing_thumb_names = None

                for idx, raw_root in enumerate(paths):
                    if not self._wait_if_paused():
                        break
                    root_path = Path(raw_root)
                    sinfo = _get_root_storage_info(raw_root)
                    root_tier = sinfo["tier"]
                    drive_label = _drive_label_for_root(raw_root)
                    drv_start = time.time()

                    with self._lock:
                        self._state["current_drive"] = drive_label
                        self._state["current_drive_tier"] = root_tier
                        self._state["current_drive_index"] = idx + 1
                        self._state["current_path"] = raw_root
                        if idx < len(self._state["per_drive"]):
                            self._state["per_drive"][idx]["status"] = "scanning"

                    if not root_path.exists():
                        with self._lock:
                            if idx < len(self._state["per_drive"]):
                                self._state["per_drive"][idx]["status"] = "completed"
                        continue

                    workers = 24 if root_tier == "nas" else min(16, max(4, (os.cpu_count() or 8) // 2))
                    cands, d_cnt, f_cnt, e_cnt = self._walk_root_concurrent(
                        root_path=root_path,
                        root_tier=root_tier,
                        root_idx=idx,
                        excluded=excluded,
                        existing_idx=existing_idx,
                        archive_cache=archive_cache,
                        fallback_archive_entries=fallback_archive_entries,
                        archive_crc_map=archive_crc_map,
                        newly_listed_archives=newly_listed_archives,
                        force_reindex=force_reindex,
                        max_workers=workers,
                        started_ts=started,
                        drv_start=drv_start,
                        prior_dirs=total_dirs,
                        prior_files=total_files,
                        prior_matched=len(all_candidates),
                        prior_errors=total_errors,
                        existing_thumb_names=existing_thumb_names,
                    )
                    total_dirs += d_cnt
                    total_files += f_cnt
                    total_errors += e_cnt

                    for fpath, sroot, sz, mtime_ns, is_unchanged, is_stub in cands:
                        real_check_str = (
                            str(split_archive_path(str(fpath))[0]) if is_virtual_archive_path(str(fpath)) else str(fpath)
                        )
                        file_tier = _resolve_file_tier_cached(real_check_str, root_tier, overrides=overrides)
                        all_candidates.append((fpath, sroot, sz, mtime_ns, is_unchanged, is_stub, file_tier))

                    # Mark vanished files under this online scan root as missing in one batch before upserting
                    if not self._cancel_event.is_set() and root_path.exists():
                        seen_in_root = {str(fp).lower() for fp, _, _, _, _, _ in cands}
                        root_prefix_low = str(root_path).rstrip("\\/").lower()
                        vanished_ids: list[int] = []
                        vanished_keys: list[str] = []
                        for old_p, (_, _, old_mid, _) in list(existing_idx.items()):
                            old_low = old_p.lower()
                            if (
                                (
                                    old_low == root_prefix_low
                                    or old_low.startswith(root_prefix_low + "\\")
                                    or old_low.startswith(root_prefix_low + "/")
                                )
                                and old_low not in seen_in_root
                            ):
                                disk_old = split_archive_path(old_p)[0] if is_virtual_archive_path(old_p) else Path(old_p)
                                if not disk_old.is_file() or is_virtual_archive_path(old_p):
                                    vanished_ids.append(int(old_mid))
                                    vanished_keys.append(old_p)
                        if vanished_ids:
                            mark_batch_fn = getattr(self.db, "mark_missing_batch", None)
                            if callable(mark_batch_fn):
                                mark_batch_fn(vanished_ids)
                            else:
                                for old_mid in vanished_ids:
                                    self.db.mark_missing_by_id(old_mid)
                            for old_p in vanished_keys:
                                existing_idx.pop(old_p, None)

                    drv_elapsed = round(max(0.0, time.time() - drv_start), 2)
                    elapsed = max(time.time() - started, 0.01)
                    drv_status = "cancelled" if self._cancel_event.is_set() else "completed"
                    with self._lock:
                        self._state["scanned_dirs"] = total_dirs
                        self._state["scanned_files"] = total_files
                        self._state["matched_3d"] = len(all_candidates)
                        self._state["errors_count"] = total_errors
                        self._state["files_per_sec"] = round(total_files / elapsed, 1)
                        if idx < len(self._state["per_drive"]):
                            self._state["per_drive"][idx].update({
                                "status": drv_status,
                                "scanned_files": f_cnt,
                                "matched_3d": len(cands),
                                "elapsed_sec": drv_elapsed,
                            })
                    if self._cancel_event.is_set():
                        break

                # Persist newly listed archives to archive_cache if supported by DB
                if newly_listed_archives:
                    upsert_arch_fn = getattr(self.db, "upsert_archive_cache_batch", None)
                    if upsert_arch_fn is not None:
                        try:
                            upsert_arch_fn(newly_listed_archives)
                        except Exception:
                            pass

                # ====================================================================
                # PHASE 2: Progressive Batch SQLite Upsert + Single-Pass SMB Read + fast_catalog
                # ====================================================================
                for fpath, scan_root, sz, mtime_ns, is_unchanged, is_stub, file_tier in all_candidates:
                    if self._cancel_event.is_set():
                        break
                    path_str = str(fpath)
                    disp_name = virtual_display_filename(path_str)
                    ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
                    fmt_counts[ext] += 1

                    if is_unchanged:
                        skipped_unchanged += 1
                    else:
                        prev_entry = existing_idx.get(path_str)
                        if prev_entry is not None:
                            _prev_sz, _prev_mt, prev_id, prev_tp = prev_entry
                            _invalidate_derived_previews(self.thumbs_dir, self.cache_dir, str(prev_tp or ""), int(prev_id))
                        to_parse.append((fpath, scan_root, sz, mtime_ns, is_stub, file_tier))

                missing_sizes: set[int] = self.db.get_missing_sizes() if not self._cancel_event.is_set() else set()
                # Only compute full BLAKE2b-256 on local/archive files whose size collides with another file or a missing file
                candidate_size_counts: Counter[int] = Counter()
                for _p, (e_sz, _e_mt, _e_id, _e_tp) in existing_idx.items():
                    if e_sz > 0:
                        candidate_size_counts[int(e_sz)] += 1
                for fpath, _sroot, sz, _mt, is_unchanged, _is_stub, _ft in all_candidates:
                    if not is_unchanged and sz > 0:
                        candidate_size_counts[int(sz)] += 1
                needs_hash_sizes: set[int] = {sz for sz, cnt in candidate_size_counts.items() if cnt >= 2} | missing_sizes

                self._set_phase("indexing", 2)
                with self._lock:
                    self._state.update({
                        "skipped_unchanged": skipped_unchanged,
                        "total_to_process": len(to_parse),
                        "processed_3d": 0,
                        "models_per_sec": 0.0,
                        "eta_sec": None,
                        "format_counts": dict(fmt_counts),
                    })

                def _parse_and_thumb_worker(item: tuple[Path, Path, int, int, bool, str]) -> dict[str, Any] | None:
                    fpath, scan_root, sz, mtime_ns, is_stub, file_tier = item
                    if not self._wait_if_paused():
                        return None
                    path_str = str(fpath)
                    disp_name = virtual_display_filename(path_str)
                    ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
                    cache_key = _path_cache_key(fpath)
                    thumb_path = self.thumbs_dir / f"{cache_key}.png"
                    c_hash: str | None = None
                    thumb_pending = 0
                    thumb_path_str = ""

                    is_virt = is_virtual_archive_path(path_str)
                    defer_fast = (
                        fast_catalog
                        and not (is_stub and not hydrate_cloud)
                        and (
                            file_tier == "nas"
                            or is_virt
                            or sz > 2 * 1024 * 1024
                            or ext not in _INSTANT_THUMB_EXTS
                        )
                    )

                    if is_stub and not hydrate_cloud:
                        parsed = ParsedModel(ext=ext, family="unknown", extra_meta={"cloud_placeholder": True})
                        if self._cancel_event.is_set():
                            return None
                        generate_model_thumbnail(parsed, thumb_path, size=_BULK_THUMB_SIZE, fast_save=True)
                        thumb_path_str = str(thumb_path)
                    elif defer_fast:
                        spec = get_format_spec(ext)
                        parsed = ParsedModel(
                            ext=ext,
                            family=spec.family if spec else "unknown",
                            can_render_3d=bool(spec.can_parse_3d if spec else False),
                            extra_meta={"fast_catalog_pending": True},
                        )
                        thumb_pending = 1
                    else:
                        mem_deferred = False
                        if sz > 4 * 1024 * 1024 and _is_memory_pressured():
                            gc.collect()
                            if _is_memory_pressured(max_percent=84.0, min_avail_bytes=4 * 1024 * 1024 * 1024):
                                mem_deferred = True

                        if mem_deferred:
                            spec = get_format_spec(ext)
                            parsed = ParsedModel(
                                ext=ext,
                                family=spec.family if spec else "unknown",
                                can_render_3d=bool(spec.can_parse_3d if spec else False),
                                extra_meta={"memory_guard_deferred": True},
                            )
                            thumb_pending = 1
                        else:
                            # Single-pass SMB sequential read for regular NAS files <= 64 MB
                            if file_tier == "nas" and not is_virt and sz <= _NAS_SINGLE_PASS_MAX_BYTES:
                                with tempfile.TemporaryDirectory(prefix="pv_nas_") as tmp_dir:
                                    local_tmp = Path(tmp_dir) / disp_name
                                    c_hash = _stream_copy_and_hash(fpath, local_tmp, cancel_event=self._cancel_event)
                                    if c_hash is None or self._cancel_event.is_set():
                                        return None
                                    if not is_valid_3d_file(local_tmp):
                                        return {"invalid": True, "path_str": path_str, "ext": ext}
                                    parsed = (
                                        parse_3d_file(local_tmp, cache_glb_path=None, bulk_scan=True)
                                        if parse_3d_file is _ORIG_PARSE_3D_FILE
                                        else parse_3d_file(local_tmp, cache_glb_path=None)
                                    )
                            else:
                                with materialize_model_path(path_str) as real_src:
                                    if not is_valid_3d_file(real_src):
                                        return {"invalid": True, "path_str": path_str, "ext": ext}
                                    parsed = (
                                        parse_3d_file(real_src, cache_glb_path=None, bulk_scan=True)
                                        if parse_3d_file is _ORIG_PARSE_3D_FILE
                                        else parse_3d_file(real_src, cache_glb_path=None)
                                    )
                                    if (
                                        c_hash is None
                                        and (sz <= 1_048_576 or sz in needs_hash_sizes)
                                        and sz <= 64 * 1024 * 1024
                                        and not self._cancel_event.is_set()
                                    ):
                                        c_hash = _compute_file_blake2b_full(real_src, cancel_event=self._cancel_event)

                            if self._cancel_event.is_set():
                                return None
                            generate_model_thumbnail(
                                parsed,
                                thumb_path,
                                size=_BULK_THUMB_SIZE,
                                prefer_embedded=True,
                                fast_save=True,
                                max_tris=_BULK_THUMB_MAX_TRIS,
                            )
                            parsed.scene = None
                            parsed.point_cloud = None
                            parsed.embedded_thumb_png = None
                            parsed.preview_tris = None
                            parsed.preview_face_rgb = None
                            thumb_path_str = str(thumb_path)

                    return _build_indexed_result(
                        path_str=path_str,
                        scan_root_str=str(scan_root),
                        sz=sz,
                        mtime_ns=mtime_ns,
                        file_tier=file_tier,
                        disp_name=disp_name,
                        ext=ext,
                        parsed=parsed,
                        c_hash=c_hash,
                        thumb_path_str=thumb_path_str,
                        preview_glb_str="",
                        thumb_pending=thumb_pending,
                        custom_rules=custom_rules,
                    )

                pending_batch: list[tuple[dict[str, Any], list[str] | None]] = []
                last_flush_ts = time.monotonic()
                phase2_started = time.monotonic()
                rate_window: deque[tuple[float, int]] = deque([(phase2_started, 0)])
                last_path_str = ""
                has_db_thumb_queue = getattr(self.db, "claim_pending_thumbnails", None) is not None

                def _flush_batch() -> None:
                    nonlocal indexed_new, updated, last_flush_ts
                    if not pending_batch:
                        return
                    batch_fn = getattr(self.db, "upsert_models_batch", None)
                    queued_any_thumb = False
                    if batch_fn is not None:
                        ins_cnt, upd_cnt, model_ids = batch_fn(pending_batch)
                        indexed_new += int(ins_cnt)
                        updated += int(upd_cnt)
                        for (rec, _tags), mid in zip(pending_batch, model_ids, strict=False):
                            if rec.get("thumb_pending"):
                                queued_any_thumb = True
                                if not has_db_thumb_queue:
                                    with self._thumb_lock:
                                        self._inmem_pending_thumbs.append({
                                            "id": int(mid),
                                            "path": rec["path"],
                                            "filename": rec["filename"],
                                            "ext": rec["ext"],
                                            "size_bytes": rec["size_bytes"],
                                            "storage_tier": rec["storage_tier"],
                                            "content_hash": rec.get("content_hash"),
                                        })
                    else:
                        for rec, tags in pending_batch:
                            p_str = rec["path"]
                            mid = self.db.upsert_model(rec, auto_tags=tags)
                            if p_str not in existing_idx:
                                indexed_new += 1
                            else:
                                updated += 1
                            if rec.get("thumb_pending"):
                                queued_any_thumb = True
                                if not has_db_thumb_queue:
                                    with self._thumb_lock:
                                        self._inmem_pending_thumbs.append({
                                            "id": int(mid),
                                            "path": rec["path"],
                                            "filename": rec["filename"],
                                            "ext": rec["ext"],
                                            "size_bytes": rec["size_bytes"],
                                            "storage_tier": rec["storage_tier"],
                                            "content_hash": rec.get("content_hash"),
                                        })
                    pending_batch.clear()
                    last_flush_ts = time.monotonic()
                    if queued_any_thumb:
                        self._wake_thumb_worker()

                    now_m = time.monotonic()
                    rate_window.append((now_m, processed_3d))
                    while len(rate_window) > 2 and (now_m - rate_window[0][0]) > 20.0:
                        rate_window.popleft()
                    win_dt = max(now_m - rate_window[0][0], 0.05)
                    win_dp = max(0, processed_3d - rate_window[0][1])
                    overall_dt = max(now_m - phase2_started, 0.05)
                    live_rate = (win_dp / win_dt) if (win_dt >= 1.5 and win_dp > 0) else (processed_3d / overall_dt)

                    elapsed = max(time.time() - started, 0.01)
                    eta_val: float | None = None
                    if processed_3d > 0 and len(to_parse) > processed_3d and live_rate > 0:
                        eta_val = round((len(to_parse) - processed_3d) / live_rate, 1)
                    elif len(to_parse) > 0 and processed_3d >= len(to_parse):
                        eta_val = 0.0

                    pending_thumbs = self._count_pending_thumbs()
                    with self._lock:
                        self._state.update({
                            "indexed_new": indexed_new,
                            "updated": updated,
                            "skipped_unchanged": skipped_unchanged,
                            "matched_3d": max(0, len(all_candidates) - invalid_skipped),
                            "processed_3d": processed_3d,
                            "total_to_process": len(to_parse),
                            "eta_sec": eta_val,
                            "models_per_sec": round(live_rate, 1),
                            "thumb_queue_pending": pending_thumbs,
                            "errors_count": total_errors,
                            "elapsed_sec": round(elapsed, 1),
                            "files_per_sec": round(total_files / elapsed, 1),
                            "current_path": last_path_str,
                            "format_counts": dict(fmt_counts),
                            "recent_discoveries": list(recent_disc),
                        })

                def _consume_result_item(res_item: dict[str, Any] | None) -> None:
                    nonlocal processed_3d, invalid_skipped, total_errors, last_path_str
                    if res_item is None:
                        return
                    processed_3d += 1
                    if res_item.get("error"):
                        total_errors += 1
                        return
                    if res_item.get("invalid"):
                        invalid_skipped += 1
                        inv_ext = res_item.get("ext", "")
                        if inv_ext and fmt_counts.get(inv_ext, 0) > 0:
                            fmt_counts[inv_ext] -= 1
                            if fmt_counts[inv_ext] <= 0:
                                del fmt_counts[inv_ext]
                        return
                    last_path_str = res_item["path_str"]
                    pending_batch.append((res_item["record"], res_item["auto_tags"]))
                    recent_disc.append({
                        "filename": res_item["filename"],
                        "ext": res_item["ext"],
                        "theme": res_item["theme"],
                        "project": res_item["project"],
                    })
                    if len(recent_disc) > 10:
                        del recent_disc[:-10]
                    if len(pending_batch) >= _BATCH_UPSERT_SIZE or (time.monotonic() - last_flush_ts) >= 1.0:
                        _flush_batch()

                if to_parse and not self._cancel_event.is_set():
                    use_mp = len(to_parse) >= _MULTIPROCESS_MIN_ITEMS and _can_use_multiprocess_pool()
                    can_group_archives = _can_use_multiprocess_pool()

                    deferred_items: list[tuple[Path, Path, int, int, bool, str, bool]] = []
                    local_disk_items: list[tuple[str, str, int, int, str, str]] = []
                    nas_thread_items: list[tuple[Path, Path, int, int, bool, str]] = []
                    zip_groups: dict[str, list[tuple[str, str, str, int, int, str]]] = {}
                    solid_groups: dict[str, list[tuple[str, str, str, int, int, str]]] = {}

                    archive_size_cache: dict[str, int] = {}

                    for item in to_parse:
                        fpath, scan_root, sz, mtime_ns, is_stub, file_tier = item
                        path_str = str(fpath)
                        disp_name = virtual_display_filename(path_str)
                        ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
                        is_virt = is_virtual_archive_path(path_str)

                        arch_str = ""
                        arch_ext = ""
                        member = ""
                        if is_virt:
                            arch_p, member = split_archive_path(path_str)
                            arch_str = str(arch_p)
                            arch_ext = arch_p.suffix.lower()
                            if arch_ext in (".7z", ".rar"):
                                if arch_str not in archive_size_cache:
                                    try:
                                        archive_size_cache[arch_str] = int(arch_p.stat().st_size)
                                    except OSError:
                                        archive_size_cache[arch_str] = 0
                                if archive_size_cache[arch_str] > _MAX_EAGER_SOLID_ARCHIVE_BYTES:
                                    deferred_items.append((*item, True))
                                    continue

                        defer_fast = (
                            fast_catalog
                            and not (is_stub and not hydrate_cloud)
                            and (
                                file_tier == "nas"
                                or is_virt
                                or sz > 2 * 1024 * 1024
                                or ext not in _INSTANT_THUMB_EXTS
                            )
                        )
                        if (is_stub and not hydrate_cloud) or defer_fast:
                            deferred_items.append((*item, False))
                            continue

                        if is_virt and can_group_archives:
                            if arch_ext in (".7z", ".rar"):
                                solid_groups.setdefault(arch_str, []).append(
                                    (path_str, member.replace("\\", "/"), str(scan_root), sz, mtime_ns, file_tier)
                                )
                                continue
                            if arch_ext == ".zip":
                                zip_groups.setdefault(arch_str, []).append(
                                    (path_str, member.replace("\\", "/"), str(scan_root), sz, mtime_ns, file_tier)
                                )
                                continue

                        if file_tier == "nas" or not use_mp:
                            nas_thread_items.append(item)
                        else:
                            local_disk_items.append((path_str, str(scan_root), sz, mtime_ns, file_tier, path_str))

                    # 1. Immediate deferred items (fast_catalog / cloud stubs / giant >2 GB solid archives)
                    for fpath, scan_root, sz, mtime_ns, is_stub, file_tier, is_giant_arch in deferred_items:
                        if not self._wait_if_paused():
                            break
                        path_str = str(fpath)
                        disp_name = virtual_display_filename(path_str)
                        ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
                        spec = get_format_spec(ext)
                        cache_key = _path_cache_key(fpath)
                        thumb_path = self.thumbs_dir / f"{cache_key}.png"
                        if is_stub and not hydrate_cloud:
                            parsed = ParsedModel(ext=ext, family="unknown", extra_meta={"cloud_placeholder": True})
                            generate_model_thumbnail(parsed, thumb_path, size=_BULK_THUMB_SIZE, fast_save=True)
                            tp_str = str(thumb_path)
                            tp_flag = 0
                        elif is_giant_arch:
                            parsed = ParsedModel(
                                ext=ext,
                                family=spec.family if spec else "unknown",
                                can_render_3d=bool(spec.can_parse_3d if spec else False),
                                extra_meta={"large_archive_deferred": True},
                            )
                            generate_model_thumbnail(parsed, thumb_path, size=_BULK_THUMB_SIZE, fast_save=True)
                            tp_str = str(thumb_path)
                            tp_flag = 0
                        else:
                            parsed = ParsedModel(
                                ext=ext,
                                family=spec.family if spec else "unknown",
                                can_render_3d=bool(spec.can_parse_3d if spec else False),
                                extra_meta={"fast_catalog_pending": True},
                            )
                            tp_str = ""
                            tp_flag = 1
                        _consume_result_item(
                            _build_indexed_result(
                                path_str=path_str,
                                scan_root_str=str(scan_root),
                                sz=sz,
                                mtime_ns=mtime_ns,
                                file_tier=file_tier,
                                disp_name=disp_name,
                                ext=ext,
                                parsed=parsed,
                                c_hash=None,
                                thumb_path_str=tp_str,
                                preview_glb_str="",
                                thumb_pending=tp_flag,
                                custom_rules=custom_rules,
                            )
                        )
                    _flush_batch()

                    # Helper to drain a ProcessPoolExecutor or ThreadPoolExecutor of chunked tasks cleanly
                    def _terminate_mp_pool(mp_pool: Any) -> None:
                        procs = getattr(mp_pool, "_processes", None)
                        if isinstance(procs, dict):
                            for proc in list(procs.values()):
                                try:
                                    if proc.is_alive():
                                        proc.terminate()
                                except Exception:
                                    pass

                    def _drain_chunk_pool(
                        pool_obj: Any,
                        tasks: list[tuple[Any, tuple[Any, ...]]],
                        *,
                        is_mp: bool,
                        max_inflight: int,
                    ) -> None:
                        nonlocal total_errors
                        in_flight: set[Future[list[dict[str, Any]]]] = set()
                        t_cursor = 0
                        last_elapsed_pub = time.monotonic()
                        while (t_cursor < len(tasks) or in_flight) and not self._cancel_event.is_set():
                            if not self._resume_gate.is_set():
                                _flush_batch()
                                if not self._wait_if_paused():
                                    break
                                last_elapsed_pub = time.monotonic()
                            while t_cursor < len(tasks) and len(in_flight) < max_inflight and not self._cancel_event.is_set():
                                if not self._resume_gate.is_set():
                                    break
                                fn, args = tasks[t_cursor]
                                try:
                                    in_flight.add(pool_obj.submit(fn, *args))
                                except (BrokenProcessPool, RuntimeError, OSError):
                                    total_errors += 1
                                    for fut in in_flight:
                                        fut.cancel()
                                    if is_mp:
                                        _terminate_mp_pool(pool_obj)
                                    raise
                                t_cursor += 1
                            if not in_flight:
                                if t_cursor < len(tasks) and not self._resume_gate.is_set():
                                    continue
                                break
                            done, in_flight = wait(in_flight, timeout=0.2, return_when=FIRST_COMPLETED)
                            if not done:
                                now_m = time.monotonic()
                                if (now_m - last_elapsed_pub) >= 1.5:
                                    last_elapsed_pub = now_m
                                    with self._lock:
                                        self._state["elapsed_sec"] = round(max(0.0, time.time() - started), 1)
                                continue
                            for fut in done:
                                if self._cancel_event.is_set():
                                    break
                                try:
                                    chunk_res = fut.result()
                                except BrokenProcessPool:
                                    total_errors += 1
                                    for rem_fut in in_flight:
                                        rem_fut.cancel()
                                    if is_mp:
                                        _terminate_mp_pool(pool_obj)
                                    raise
                                except Exception:
                                    total_errors += 1
                                    continue
                                for res_item in chunk_res:
                                    if self._cancel_event.is_set():
                                        break
                                    _consume_result_item(res_item)
                        if self._cancel_event.is_set():
                            for fut in in_flight:
                                fut.cancel()
                            if is_mp:
                                _terminate_mp_pool(pool_obj)

                    # 2. Multi-process (or bounded thread) turbo engine for local NVMe files + grouped .zip + single-pass .7z/.rar
                    thumbs_dir_str = str(self.thumbs_dir)
                    mp_tasks: list[tuple[Any, tuple[Any, ...]]] = []
                    for i in range(0, len(local_disk_items), 8):
                        mp_tasks.append(
                            (_turbo_process_disk_batch, (local_disk_items[i : i + 8], thumbs_dir_str, custom_rules, needs_hash_sizes))
                        )
                    for arch_str, z_items in zip_groups.items():
                        for i in range(0, len(z_items), 32):
                            mp_tasks.append(
                                (_turbo_process_zip_chunk, (arch_str, z_items[i : i + 32], thumbs_dir_str, custom_rules, needs_hash_sizes))
                            )

                    if (mp_tasks or solid_groups) and not self._cancel_event.is_set():
                        mp_workers = min(16, max(4, (os.cpu_count() or 8) - 2))
                        pool_obj: Any = None
                        is_mp_active = False
                        if use_mp:
                            try:
                                mp_ctx = multiprocessing.get_context("spawn")
                                pool_obj = ProcessPoolExecutor(
                                    max_workers=mp_workers,
                                    mp_context=mp_ctx,
                                    max_tasks_per_child=250,
                                )
                                is_mp_active = True
                            except Exception:
                                pool_obj = None
                        if pool_obj is None:
                            pool_obj = ThreadPoolExecutor(max_workers=min(8, max(2, os.cpu_count() or 4)))
                            is_mp_active = False

                        try:
                            if mp_tasks and not self._cancel_event.is_set():
                                _drain_chunk_pool(
                                    pool_obj,
                                    mp_tasks,
                                    is_mp=is_mp_active,
                                    max_inflight=mp_workers * 2 if is_mp_active else 8,
                                )

                            # Single-pass batch extraction for .7z / .rar archives (<= 2 GB), then fan out to worker pool
                            for arch_str, s_items in solid_groups.items():
                                if self._cancel_event.is_set() or not self._wait_if_paused():
                                    break
                                arch_p = Path(arch_str)
                                # Chunk by <= 128 members or <= 512 MB uncompressed per temp staging pass
                                cur_chunk: list[tuple[str, str, str, int, int, str]] = []
                                cur_bytes = 0
                                s_chunks: list[list[tuple[str, str, str, int, int, str]]] = []
                                for s_it in s_items:
                                    if cur_chunk and (len(cur_chunk) >= 128 or cur_bytes + s_it[3] > 512 * 1024 * 1024):
                                        s_chunks.append(cur_chunk)
                                        cur_chunk = []
                                        cur_bytes = 0
                                    cur_chunk.append(s_it)
                                    cur_bytes += s_it[3]
                                if cur_chunk:
                                    s_chunks.append(cur_chunk)

                                for chunk_items in s_chunks:
                                    if self._cancel_event.is_set() or not self._wait_if_paused():
                                        break
                                    with tempfile.TemporaryDirectory(prefix="pv_solid_") as stage_dir:
                                        member_names = [it[1] for it in chunk_items]
                                        extracted_map = batch_extract_archive_members(arch_p, member_names, Path(stage_dir))
                                        disk_work: list[tuple[str, str, int, int, str, str]] = []
                                        for path_str, member_norm, scan_root_str, sz, mtime_ns, file_tier in chunk_items:
                                            ext_path = extracted_map.get(member_norm)
                                            if ext_path is not None:
                                                disk_work.append((path_str, scan_root_str, sz, mtime_ns, file_tier, str(ext_path)))
                                            else:
                                                disp_name = PurePosixPath(member_norm).name
                                                ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
                                                _consume_result_item({"error": True, "path_str": path_str, "ext": ext})
                                        if disk_work and not self._cancel_event.is_set():
                                            s_tasks = [
                                                (
                                                    _turbo_process_disk_batch,
                                                    (disk_work[j : j + 8], thumbs_dir_str, custom_rules, needs_hash_sizes),
                                                )
                                                for j in range(0, len(disk_work), 8)
                                            ]
                                            _drain_chunk_pool(
                                                pool_obj,
                                                s_tasks,
                                                is_mp=is_mp_active,
                                                max_inflight=mp_workers * 2 if is_mp_active else 8,
                                            )
                        finally:
                            _flush_batch()
                            if self._cancel_event.is_set() and is_mp_active:
                                _terminate_mp_pool(pool_obj)
                            pool_obj.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

                    # 3. Bounded thread pool for NAS files & small/monkeypatched scans
                    if nas_thread_items and not self._cancel_event.is_set():
                        parse_workers = min(8, max(2, os.cpu_count() or 4))
                        pool = ThreadPoolExecutor(max_workers=parse_workers)
                        try:
                            in_flight: set[Future[dict[str, Any] | None]] = set()
                            batch_limit = parse_workers * 2
                            cursor = 0
                            last_elapsed_pub = time.monotonic()
                            while (cursor < len(nas_thread_items) or in_flight) and not self._cancel_event.is_set():
                                if not self._resume_gate.is_set():
                                    _flush_batch()
                                    if not self._wait_if_paused():
                                        break
                                    last_elapsed_pub = time.monotonic()
                                while cursor < len(nas_thread_items) and len(in_flight) < batch_limit and not self._cancel_event.is_set():
                                    if not self._resume_gate.is_set():
                                        break
                                    in_flight.add(pool.submit(_parse_and_thumb_worker, nas_thread_items[cursor]))
                                    cursor += 1
                                if not in_flight:
                                    if cursor < len(nas_thread_items) and not self._resume_gate.is_set():
                                        continue
                                    break
                                done, in_flight = wait(in_flight, timeout=0.2, return_when=FIRST_COMPLETED)
                                if not done:
                                    now_m = time.monotonic()
                                    if (now_m - last_elapsed_pub) >= 1.5:
                                        last_elapsed_pub = now_m
                                        with self._lock:
                                            self._state["elapsed_sec"] = round(max(0.0, time.time() - started), 1)
                                    continue
                                for fut in done:
                                    if self._cancel_event.is_set():
                                        break
                                    try:
                                        res_item = fut.result()
                                    except Exception:
                                        total_errors += 1
                                        processed_3d += 1
                                        continue
                                    _consume_result_item(res_item)
                            if self._cancel_event.is_set():
                                for fut in in_flight:
                                    fut.cancel()
                        finally:
                            _flush_batch()
                            pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

            # ====================================================================
            # PHASE 3: Turbo Stage-2/3 Cryptographic Deduplication (Zero per-member archive extract)
            # ====================================================================
            dup_cnt = 0
            any_hashes_written = False
            if not self._cancel_event.is_set() and self._wait_if_paused():
                self._set_phase("deduplicating", 3)
                with self._lock:
                    self._state.update({
                        "eta_sec": None,
                        "dedup_stage": "preparing",
                        "dedup_total": 0,
                        "dedup_processed": 0,
                    })
                    if dedup_only:
                        self._state["models_per_sec"] = 0.0

                known_size_by_path: dict[str, int] = {p: int(info[0]) for p, info in existing_idx.items()}
                for fpath, _, sz, _, _, _, _ in all_candidates:
                    known_size_by_path[str(fpath)] = int(sz)

                get_dedup_fn = getattr(self.db, "get_unhashed_models_for_dedup", None)
                get_coll_fn = getattr(self.db, "get_unhashed_size_collision_candidates", None)
                get_hashed_sz_fn = getattr(self.db, "get_hashed_sizes_set", None)
                dedup_candidates: list[tuple[int, str, int, str]] = []
                dedup_fp_map: dict[int, tuple[str, int, int]] = {}
                already_hashed_sizes: set[int] = set()

                if callable(get_dedup_fn):
                    for mid, p_str, sz, mt_ns, tier in get_dedup_fn():
                        mid_i = int(mid)
                        p_s = str(p_str)
                        sz_i = int(sz)
                        dedup_candidates.append((mid_i, p_s, sz_i, str(tier or "local")))
                        dedup_fp_map[mid_i] = (p_s, sz_i, int(mt_ns))
                    if callable(get_hashed_sz_fn):
                        already_hashed_sizes = {int(sz) for sz in get_hashed_sz_fn()}
                elif callable(get_coll_fn):
                    dedup_candidates = [
                        (int(mid), str(p_str), int(sz), str(tier or "local"))
                        for mid, p_str, sz, tier in get_coll_fn()
                    ]
                    if callable(get_hashed_sz_fn):
                        already_hashed_sizes = {int(sz) for sz in get_hashed_sz_fn()}
                else:
                    size_counts: Counter[int] = self.db.get_all_size_counts()
                    colliding_sizes = {sz for sz, cnt in size_counts.items() if cnt >= 2}
                    raw_rows: list[tuple[int, str]] = (
                        self.db.get_paths_by_sizes(colliding_sizes) if colliding_sizes else []
                    )
                    unhashed_sz_counts: Counter[int] = Counter()
                    for mid, p_str in raw_rows:
                        known_sz = known_size_by_path.get(p_str, 0)
                        if known_sz <= 0 and not is_virtual_archive_path(p_str):
                            try:
                                known_sz = int(Path(p_str).stat().st_size)
                            except OSError:
                                known_sz = 0
                        tier_str = detect_storage_info(
                            str(split_archive_path(p_str)[0]) if is_virtual_archive_path(p_str) else p_str,
                            overrides=overrides,
                        )["tier"]
                        dedup_candidates.append((int(mid), str(p_str), known_sz, tier_str))
                        if known_sz > 0:
                            unhashed_sz_counts[known_sz] += 1
                    if callable(get_hashed_sz_fn):
                        already_hashed_sizes = {int(sz) for sz in get_hashed_sz_fn()}
                    else:
                        already_hashed_sizes = {
                            sz for sz, cnt in size_counts.items() if cnt > unhashed_sz_counts.get(sz, 0)
                        }

                if dedup_candidates and not self._cancel_event.is_set():
                    # Normalize & seed archive_crc_map with both exact and lowercase keys
                    crc_lookup: dict[tuple[str, str], int] = {}

                    def _put_crc(arch_s: str, mem_s: str, crc_v: int) -> None:
                        if crc_v <= 0:
                            return
                        m_norm = mem_s.replace("\\", "/").lstrip("/")
                        crc_lookup[(arch_s, m_norm)] = crc_v
                        crc_lookup[(arch_s.lower(), m_norm.lower())] = crc_v

                    def _get_crc(arch_s: str, mem_s: str) -> int:
                        m_norm = mem_s.replace("\\", "/").lstrip("/")
                        v = crc_lookup.get((arch_s, m_norm), 0)
                        if v > 0:
                            return v
                        return crc_lookup.get((arch_s.lower(), m_norm.lower()), 0)

                    for (a_s, m_s), c_v in archive_crc_map.items():
                        _put_crc(a_s, m_s, c_v)

                    dedup_arch_size_cache: dict[str, int] = {}
                    for arch_s, (_mt, a_sz, entries) in archive_cache.items():
                        if a_sz > 0:
                            dedup_arch_size_cache[arch_s.lower()] = int(a_sz)
                        for m_name, _u_sz, c_v in entries:
                            if c_v > 0:
                                _put_crc(arch_s, m_name, c_v)

                    def _is_giant_solid(arch_s: str) -> bool:
                        ext = Path(arch_s).suffix.lower()
                        if ext not in (".7z", ".rar"):
                            return False
                        k = arch_s.lower()
                        if k not in dedup_arch_size_cache:
                            try:
                                dedup_arch_size_cache[k] = int(Path(arch_s).stat().st_size)
                            except OSError:
                                dedup_arch_size_cache[k] = 0
                        return dedup_arch_size_cache[k] > _MAX_EAGER_SOLID_ARCHIVE_BYTES

                    def _make_stage_publisher(stage_name: str, total_items: int):
                        stage_start = time.monotonic()
                        win: deque[tuple[float, int]] = deque([(stage_start, 0)])
                        last_pub = [0.0]

                        def _publish(processed: int, cur_path: str = "", force: bool = False) -> None:
                            now_m = time.monotonic()
                            if not force and (now_m - last_pub[0]) < 0.4:
                                return
                            last_pub[0] = now_m
                            win.append((now_m, processed))
                            while len(win) > 2 and (now_m - win[0][0]) > 20.0:
                                win.popleft()
                            w_dt = max(now_m - win[0][0], 0.05)
                            w_dp = max(0, processed - win[0][1])
                            o_dt = max(now_m - stage_start, 0.05)
                            rate = (w_dp / w_dt) if (w_dt >= 1.5 and w_dp > 0) else (processed / o_dt)
                            eta_v: float | None = None
                            if processed > 0 and total_items > processed and rate > 0:
                                eta_v = round((total_items - processed) / rate, 1)
                            elif total_items > 0 and processed >= total_items:
                                eta_v = 0.0
                            with self._lock:
                                self._state.update({
                                    "dedup_stage": stage_name,
                                    "dedup_total": total_items,
                                    "dedup_processed": processed,
                                    "models_per_sec": round(rate, 1),
                                    "eta_sec": eta_v,
                                    "current_path": cur_path or self._state.get("current_path", ""),
                                    "elapsed_sec": round(max(0.0, time.time() - started), 1),
                                })

                        return _publish

                    def _run_tiered_pool(
                        local_items: list[Any],
                        nas_items: list[Any],
                        worker_fn: Any,
                        on_result: Any,
                        *,
                        local_workers: int,
                        nas_workers: int,
                    ) -> None:
                        local_pool = (
                            ThreadPoolExecutor(max_workers=max(1, local_workers))
                            if local_items
                            else None
                        )
                        nas_pool = (
                            ThreadPoolExecutor(max_workers=max(1, nas_workers))
                            if nas_items
                            else None
                        )
                        try:
                            in_flight: dict[Future[Any], tuple[str, Any]] = {}
                            l_cur = 0
                            n_cur = 0
                            l_in = 0
                            n_in = 0
                            l_cap = local_workers * 2
                            n_cap = nas_workers * 2

                            while (
                                l_cur < len(local_items) or n_cur < len(nas_items) or in_flight
                            ) and not self._cancel_event.is_set():
                                if not self._wait_if_paused():
                                    break
                                while (
                                    local_pool is not None
                                    and l_cur < len(local_items)
                                    and l_in < l_cap
                                    and not self._cancel_event.is_set()
                                ):
                                    if not self._resume_gate.is_set():
                                        break
                                    it = local_items[l_cur]
                                    l_cur += 1
                                    in_flight[local_pool.submit(worker_fn, it)] = ("local", it)
                                    l_in += 1
                                while (
                                    nas_pool is not None
                                    and n_cur < len(nas_items)
                                    and n_in < n_cap
                                    and not self._cancel_event.is_set()
                                ):
                                    if not self._resume_gate.is_set():
                                        break
                                    it = nas_items[n_cur]
                                    n_cur += 1
                                    in_flight[nas_pool.submit(worker_fn, it)] = ("nas", it)
                                    n_in += 1

                                if not in_flight:
                                    if (l_cur < len(local_items) or n_cur < len(nas_items)) and not self._resume_gate.is_set():
                                        continue
                                    break

                                done, _ = wait(set(in_flight.keys()), timeout=0.2, return_when=FIRST_COMPLETED)
                                for fut in done:
                                    tag, it = in_flight.pop(fut)
                                    if tag == "local":
                                        l_in -= 1
                                    else:
                                        n_in -= 1
                                    if self._cancel_event.is_set():
                                        continue
                                    try:
                                        res = fut.result()
                                    except Exception:
                                        res = None
                                    on_result(it, res)

                            if self._cancel_event.is_set():
                                for fut in in_flight:
                                    fut.cancel()
                        finally:
                            if local_pool is not None:
                                local_pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)
                            if nas_pool is not None:
                                nas_pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

                    # --- Stage 1.5: Header-only CRC refresh for colliding virtual archives missing CRC ---
                    missing_crc_archives: list[str] = []
                    seen_missing_arch: set[str] = set()
                    for _mid, p_str, _sz, _tier in dedup_candidates:
                        if not is_virtual_archive_path(p_str):
                            continue
                        try:
                            arch_p, member = split_archive_path(p_str)
                        except ValueError:
                            continue
                        arch_str = str(arch_p)
                        if _get_crc(arch_str, member) <= 0:
                            arch_low = arch_str.lower()
                            if arch_low not in seen_missing_arch:
                                seen_missing_arch.add(arch_low)
                                missing_crc_archives.append(arch_str)

                    if missing_crc_archives and not self._cancel_event.is_set():
                        pub_crc = _make_stage_publisher("crc_headers", len(missing_crc_archives))
                        pub_crc(0, missing_crc_archives[0], force=True)
                        refreshed_cache_rows: list[tuple[str, int, int, list[tuple[str, int, int]]]] = []
                        crc_done_cnt = 0

                        def _inspect_header(arch_s: str) -> tuple[str, int, int, list[tuple[str, int, int]]]:
                            if not self._wait_if_paused():
                                return arch_s, 0, 0, []
                            ap = Path(arch_s)
                            try:
                                st = ap.stat()
                                mt_ns = int(st.st_mtime_ns)
                                a_sz = int(st.st_size)
                            except OSError:
                                return arch_s, 0, 0, []
                            entries = list_archive_3d_entries_with_crc(ap, SUPPORTED_EXTENSIONS)
                            return arch_s, mt_ns, a_sz, entries

                        hdr_pool = ThreadPoolExecutor(max_workers=min(8, len(missing_crc_archives)))
                        try:
                            hdr_inflight: set[Future[tuple[str, int, int, list[tuple[str, int, int]]]]] = set()
                            h_cur = 0
                            while (h_cur < len(missing_crc_archives) or hdr_inflight) and not self._cancel_event.is_set():
                                if not self._wait_if_paused():
                                    break
                                while h_cur < len(missing_crc_archives) and len(hdr_inflight) < 16 and not self._cancel_event.is_set():
                                    if not self._resume_gate.is_set():
                                        break
                                    hdr_inflight.add(hdr_pool.submit(_inspect_header, missing_crc_archives[h_cur]))
                                    h_cur += 1
                                if not hdr_inflight:
                                    if h_cur < len(missing_crc_archives) and not self._resume_gate.is_set():
                                        continue
                                    break
                                done, hdr_inflight = wait(hdr_inflight, timeout=0.2, return_when=FIRST_COMPLETED)
                                for fut in done:
                                    if self._cancel_event.is_set():
                                        break
                                    crc_done_cnt += 1
                                    try:
                                        a_s, mt_ns, a_sz, entries = fut.result()
                                    except Exception:
                                        pub_crc(crc_done_cnt)
                                        continue
                                    if a_sz > 0:
                                        dedup_arch_size_cache[a_s.lower()] = a_sz
                                    for m_name, _u_sz, c_v in entries:
                                        if c_v > 0:
                                            _put_crc(a_s, m_name, c_v)
                                    if entries and a_sz > 0:
                                        refreshed_cache_rows.append((a_s, mt_ns, a_sz, entries))
                                    pub_crc(crc_done_cnt, a_s)
                            if self._cancel_event.is_set():
                                for fut in hdr_inflight:
                                    fut.cancel()
                        finally:
                            hdr_pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

                        pub_crc(crc_done_cnt, force=True)
                        if refreshed_cache_rows:
                            upsert_arch_fn = getattr(self.db, "upsert_archive_cache_batch", None)
                            if upsert_arch_fn is not None:
                                try:
                                    upsert_arch_fn(refreshed_cache_rows)
                                except Exception:
                                    pass

                    # --- Stage 2: Prehash (0 file opens for archives; tiered Local/NAS for disk) ---
                    # Entry tuple: (mid, p_str, sz, tier, is_virt, is_giant, crc_val)
                    prehash_groups: dict[str, list[tuple[int, str, int, str, bool, bool, int]]] = {}
                    size_entries: dict[int, list[tuple[int, str, int, str, bool, bool, int]]] = {}
                    size_has_archive: dict[int, bool] = {}
                    size_has_disk: dict[int, bool] = {}

                    local_disk_s2: list[tuple[int, str, int, str]] = []
                    nas_disk_s2: list[tuple[int, str, int, str]] = []

                    pub_s2 = _make_stage_publisher("prehash", len(dedup_candidates))
                    pub_s2(0, force=True)
                    s2_processed = 0

                    for mid, p_str, sz, tier in dedup_candidates:
                        if self._cancel_event.is_set() or not self._wait_if_paused():
                            break
                        if is_virtual_archive_path(p_str):
                            try:
                                arch_p, member = split_archive_path(p_str)
                                arch_str = str(arch_p)
                            except ValueError:
                                s2_processed += 1
                                pub_s2(s2_processed, p_str)
                                continue
                            crc_val = _get_crc(arch_str, member)
                            is_giant = _is_giant_solid(arch_str)
                            entry_rec = (mid, p_str, sz, tier, True, is_giant, crc_val)
                            if sz > 0:
                                size_has_archive[sz] = True
                                size_entries.setdefault(sz, []).append(entry_rec)
                            if crc_val > 0 and sz > 0:
                                ph_key = f"archcrc:{sz}:{crc_val:08x}"
                                prehash_groups.setdefault(ph_key, []).append(entry_rec)
                            elif not is_giant and sz > 0:
                                # Fallback when archive CRC unavailable (e.g. bsdtar): group by size for Stage 3 batch
                                prehash_groups.setdefault(f"nocrc:{sz}", []).append(entry_rec)
                            s2_processed += 1
                            pub_s2(s2_processed, p_str)
                        else:
                            if tier == "nas":
                                nas_disk_s2.append((mid, p_str, sz, tier))
                            else:
                                local_disk_s2.append((mid, p_str, sz, tier))

                    def _disk_s2_worker(item: tuple[int, str, int, str]) -> tuple[int, str | None]:
                        _mid, p_str, sz, _tier = item
                        if not self._wait_if_paused():
                            return sz, None
                        p_obj = Path(p_str)
                        fsz = sz
                        if fsz <= 0:
                            try:
                                fsz = int(p_obj.stat().st_size)
                            except OSError:
                                return 0, None
                        ph = _compute_partial_prehash(p_obj, fsz, cancel_event=self._cancel_event)
                        return fsz, ph

                    def _on_disk_s2(item: tuple[int, str, int, str], res: tuple[int, str | None] | None) -> None:
                        nonlocal s2_processed
                        mid, p_str, sz, tier = item
                        fsz = res[0] if res is not None else sz
                        ph = res[1] if res is not None else None
                        entry_rec = (mid, p_str, fsz, tier, False, False, 0)
                        if fsz > 0:
                            size_has_disk[fsz] = True
                            size_entries.setdefault(fsz, []).append(entry_rec)
                        if ph:
                            prehash_groups.setdefault(f"disk:{ph}", []).append(entry_rec)
                        s2_processed += 1
                        pub_s2(s2_processed, p_str)

                    if (local_disk_s2 or nas_disk_s2) and not self._cancel_event.is_set():
                        _run_tiered_pool(
                            local_disk_s2,
                            nas_disk_s2,
                            _disk_s2_worker,
                            _on_disk_s2,
                            local_workers=12,
                            nas_workers=4,
                        )
                    pub_s2(s2_processed, force=True)

                    # --- Stage 3: Full BLAKE2b-256 (Cross-namespace safe; grouped ZIP / batch 7z / tiered disk) ---
                    if not self._cancel_event.is_set() and self._wait_if_paused():
                        direct_hash_pairs: list[tuple[int, str]] = []
                        stage3_targets: dict[int, tuple[str, int, str, bool]] = {}

                        for ph_key, entries in prehash_groups.items():
                            if len(entries) >= 2:
                                for mid, p_str, sz, tier, is_virt, is_giant, crc_val in entries:
                                    if is_giant:
                                        if ph_key.startswith("archcrc:") and sz >= 512 and crc_val > 0:
                                            direct_hash_pairs.append((mid, f"crc32:{sz}:{crc_val:08x}"))
                                    else:
                                        stage3_targets[mid] = (p_str, sz, tier, is_virt)

                        for sz, entries in size_entries.items():
                            cross_ns = size_has_archive.get(sz, False) and size_has_disk.get(sz, False)
                            if cross_ns or (sz in already_hashed_sizes):
                                for mid, p_str, e_sz, tier, is_virt, is_giant, _crc_val in entries:
                                    if not is_giant:
                                        stage3_targets[mid] = (p_str, e_sz, tier, is_virt)

                        s3_total = len(stage3_targets) + len(direct_hash_pairs)
                        pub_s3 = _make_stage_publisher("blake2b", s3_total)
                        pub_s3(0, force=True)
                        s3_processed = 0

                        fp_map: dict[int, tuple[str, int, int]] = dict(dedup_fp_map)
                        missing_fp_ids = [
                            mid for mid in (list(stage3_targets.keys()) + [mid for mid, _ in direct_hash_pairs])
                            if mid not in fp_map
                        ]
                        if missing_fp_ids:
                            fp_fn = getattr(self.db, "get_model_fingerprints", None)
                            if callable(fp_fn):
                                fp_map.update(fp_fn(missing_fp_ids))

                        def _make_hash_tuple(mid_val: int, digest_val: str) -> tuple[Any, ...] | None:
                            fp = fp_map.get(mid_val)
                            if fp is not None:
                                return (mid_val, digest_val, fp[0], fp[1], fp[2])
                            return None

                        pending_hashes: list[tuple[Any, ...]] = []
                        set_hashes_batch_fn = getattr(self.db, "set_content_hashes_batch", None)

                        def _flush_hashes(force: bool = False) -> None:
                            nonlocal any_hashes_written
                            if not pending_hashes:
                                return
                            if not force and len(pending_hashes) < 500:
                                return
                            if set_hashes_batch_fn is not None:
                                for i in range(0, len(pending_hashes), 500):
                                    written = set_hashes_batch_fn(pending_hashes[i : i + 500])
                                    if written is None or int(written) > 0:
                                        any_hashes_written = True
                            else:
                                for item_h in pending_hashes:
                                    ok = self.db.set_content_hash(
                                        int(item_h[0]),
                                        str(item_h[1]),
                                        expected_path=item_h[2],
                                        expected_size=item_h[3],
                                        expected_mtime=item_h[4],
                                    )
                                    if ok is not False:
                                        any_hashes_written = True
                            pending_hashes.clear()

                        if direct_hash_pairs:
                            for mid_d, dig_d in direct_hash_pairs:
                                tup = _make_hash_tuple(mid_d, dig_d)
                                if tup is not None:
                                    pending_hashes.append(tup)
                            s3_processed += len(direct_hash_pairs)
                            _flush_hashes()
                            pub_s3(s3_processed)

                        s3_zip_local_map: dict[str, list[tuple[int, str]]] = {}
                        s3_zip_nas_map: dict[str, list[tuple[int, str]]] = {}
                        s3_solid_groups: dict[str, list[tuple[int, str, int]]] = {}
                        s3_disk_local: list[tuple[int, str]] = []
                        s3_disk_nas: list[tuple[int, str]] = []

                        for mid, (p_str, sz, tier, is_virt) in stage3_targets.items():
                            if is_virt:
                                try:
                                    arch_p, member = split_archive_path(p_str)
                                except ValueError:
                                    s3_processed += 1
                                    continue
                                arch_str = str(arch_p)
                                arch_ext = arch_p.suffix.lower()
                                member_norm = member.replace("\\", "/").lstrip("/")
                                if arch_ext == ".zip":
                                    if tier == "nas":
                                        s3_zip_nas_map.setdefault(arch_str, []).append((mid, member_norm))
                                    else:
                                        s3_zip_local_map.setdefault(arch_str, []).append((mid, member_norm))
                                elif arch_ext in (".7z", ".rar") and not _is_giant_solid(arch_str):
                                    s3_solid_groups.setdefault(arch_str, []).append((mid, member_norm, sz))
                                else:
                                    s3_processed += 1
                            else:
                                if tier == "nas":
                                    s3_disk_nas.append((mid, p_str))
                                else:
                                    s3_disk_local.append((mid, p_str))

                        # (1) Grouped .zip streaming (8 local / 3 NAS workers, single ZipFile open per archive)
                        if (s3_zip_local_map or s3_zip_nas_map) and not self._cancel_event.is_set():
                            def _zip_s3_worker(item: tuple[str, list[tuple[int, str]]]) -> list[tuple[int, str]]:
                                arch_s, mems = item
                                if not self._wait_if_paused():
                                    return []
                                arch_p = Path(arch_s)
                                try:
                                    st_before = arch_p.stat()
                                except OSError:
                                    return []
                                res_pairs = stream_zip_members_blake2b(arch_p, mems, cancel_event=self._cancel_event)
                                try:
                                    st_after = arch_p.stat()
                                    if int(st_after.st_size) != int(st_before.st_size) or int(st_after.st_mtime_ns) != int(st_before.st_mtime_ns):
                                        return []
                                except OSError:
                                    return []
                                return res_pairs

                            def _on_zip_s3(
                                item: tuple[str, list[tuple[int, str]]],
                                res: list[tuple[int, str]] | None,
                            ) -> None:
                                nonlocal s3_processed
                                arch_s, mems = item
                                if res:
                                    for mid_z, dig_z in res:
                                        tup = _make_hash_tuple(mid_z, dig_z)
                                        if tup is not None:
                                            pending_hashes.append(tup)
                                    _flush_hashes()
                                s3_processed += len(mems)
                                pub_s3(s3_processed, arch_s)

                            _run_tiered_pool(
                                list(s3_zip_local_map.items()),
                                list(s3_zip_nas_map.items()),
                                _zip_s3_worker,
                                _on_zip_s3,
                                local_workers=8,
                                nas_workers=3,
                            )

                        # (2) Grouped <=2 GB .7z/.rar batch extraction (chunked <=128 members / <=512 MB)
                        for arch_str, s_mems in s3_solid_groups.items():
                            if self._cancel_event.is_set() or not self._wait_if_paused():
                                break
                            arch_p = Path(arch_str)
                            cur_chunk: list[tuple[int, str, int]] = []
                            cur_bytes = 0
                            chunks: list[list[tuple[int, str, int]]] = []
                            for it in s_mems:
                                if cur_chunk and (len(cur_chunk) >= 128 or cur_bytes + it[2] > 512 * 1024 * 1024):
                                    chunks.append(cur_chunk)
                                    cur_chunk = []
                                    cur_bytes = 0
                                cur_chunk.append(it)
                                cur_bytes += it[2]
                            if cur_chunk:
                                chunks.append(cur_chunk)

                            for chunk in chunks:
                                if self._cancel_event.is_set() or not self._wait_if_paused():
                                    break
                                try:
                                    st_arch_before = arch_p.stat()
                                except OSError:
                                    s3_processed += len(chunk)
                                    pub_s3(s3_processed, arch_str)
                                    continue
                                with tempfile.TemporaryDirectory(prefix="pv_dedup_solid_") as stage_dir:
                                    extracted_map = batch_extract_archive_members(
                                        arch_p,
                                        [m for _, m, _ in chunk],
                                        Path(stage_dir),
                                    )
                                    try:
                                        st_arch_after = arch_p.stat()
                                        arch_unchanged = (
                                            int(st_arch_after.st_size) == int(st_arch_before.st_size)
                                            and int(st_arch_after.st_mtime_ns) == int(st_arch_before.st_mtime_ns)
                                        )
                                    except OSError:
                                        arch_unchanged = False
                                    for mid, member_norm, _sz in chunk:
                                        if self._cancel_event.is_set() or not self._wait_if_paused():
                                            break
                                        if arch_unchanged:
                                            ext_p = extracted_map.get(member_norm)
                                            if ext_p is not None and ext_p.is_file():
                                                digest = _compute_file_blake2b_full(ext_p, cancel_event=self._cancel_event)
                                                if digest:
                                                    tup = _make_hash_tuple(mid, digest)
                                                    if tup is not None:
                                                        pending_hashes.append(tup)
                                                        _flush_hashes()
                                        s3_processed += 1
                                        pub_s3(s3_processed, f"{arch_str}::{member_norm}")

                        # (3) Disk files in tiered Local (12) / NAS (4) pools
                        if (s3_disk_local or s3_disk_nas) and not self._cancel_event.is_set():
                            def _disk_s3_worker(item: tuple[int, str]) -> str | None:
                                mid_w, p_str = item
                                if not self._wait_if_paused():
                                    return None
                                fp = fp_map.get(mid_w)
                                if fp is None or fp[0] != p_str:
                                    return None
                                p_obj = Path(p_str)
                                digest = _compute_file_blake2b_full(p_obj, cancel_event=self._cancel_event)
                                if not digest:
                                    return None
                                try:
                                    st_after = p_obj.stat()
                                    if int(st_after.st_size) != fp[1] or int(st_after.st_mtime_ns) != fp[2]:
                                        return None
                                except OSError:
                                    return None
                                return digest

                            def _on_disk_s3(item: tuple[int, str], digest: str | None) -> None:
                                nonlocal s3_processed
                                mid, p_str = item
                                if digest:
                                    tup = _make_hash_tuple(mid, digest)
                                    if tup is not None:
                                        pending_hashes.append(tup)
                                        _flush_hashes()
                                s3_processed += 1
                                pub_s3(s3_processed, p_str)

                            _run_tiered_pool(
                                s3_disk_local,
                                s3_disk_nas,
                                _disk_s3_worker,
                                _on_disk_s3,
                                local_workers=12,
                                nas_workers=4,
                            )

                        _flush_hashes(force=True)
                        pub_s3(s3_processed, force=True)

            if not self._cancel_event.is_set() or indexed_new > 0 or updated > 0 or any_hashes_written:
                with self._lock:
                    self._state["dedup_stage"] = "grouping"
                dup_models_cnt = int(self.db.recompute_duplicates() or 0)
                dup_cnt = dup_models_cnt
                db_conn = getattr(self.db, "_conn", None)
                db_lock = getattr(self.db, "_lock", None)
                if db_conn is not None and db_lock is not None:
                    try:
                        with db_lock:
                            row = db_conn.execute(
                                "SELECT COUNT(DISTINCT duplicate_group) AS c "
                                "FROM models WHERE is_missing = 0 AND duplicate_group IS NOT NULL"
                            ).fetchone()
                            if row is not None:
                                dup_cnt = int(row["c"])
                    except Exception:
                        dup_cnt = dup_models_cnt
                with self._lock:
                    self._state["dedup_groups_found"] = dup_cnt

            finished = time.time()
            final_status = "cancelled" if self._cancel_event.is_set() else "completed"
            final_matched = len(existing_idx) if dedup_only else max(0, len(all_candidates) - invalid_skipped)
            self.db.record_scan_history(paths, started, finished, final_matched, indexed_new, skipped_unchanged, final_status)
            pending_thumbs = self._count_pending_thumbs()

            with self._lock:
                self._state.update({
                    "status": final_status,
                    "phase": final_status,
                    "phase_index": 3 if final_status == "completed" else self._state.get("phase_index", 0),
                    "phase_total": 3,
                    "paused": False,
                    "eta_sec": 0.0 if final_status == "completed" else None,
                    "dedup_stage": "done" if final_status == "completed" else self._state.get("dedup_stage", ""),
                    "dedup_groups_found": dup_cnt,
                    "thumb_queue_pending": pending_thumbs,
                    "finished_at": finished,
                    "finished_at_iso": datetime.datetime.fromtimestamp(finished).strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_sec": round(max(0.0, finished - started), 2),
                    "scanned_dirs": total_dirs,
                    "scanned_files": total_files,
                    "matched_3d": final_matched,
                    "processed_3d": processed_3d,
                    "total_to_process": len(to_parse),
                    "indexed_new": indexed_new,
                    "updated": updated,
                    "skipped_unchanged": skipped_unchanged,
                    "errors_count": total_errors,
                    "format_counts": dict(fmt_counts),
                    "recent_discoveries": list(recent_disc),
                })

            if pending_thumbs > 0:
                self._wake_thumb_worker()
        except Exception as exc:
            finished = time.time()
            try:
                self.db.record_scan_history(paths, started, finished, 0, 0, 0, "failed")
            except Exception:
                pass
            with self._lock:
                self._state.update({
                    "status": "failed",
                    "phase": "failed",
                    "paused": False,
                    "error": str(exc)[:300],
                    "finished_at": finished,
                    "finished_at_iso": datetime.datetime.fromtimestamp(finished).strftime("%Y-%m-%d %H:%M:%S"),
                    "elapsed_sec": round(max(0.0, finished - started), 2),
                })
        finally:
            with self._lock:
                self._scan_active = False


def _sanitize_folder_name(name: str) -> str:
    clean = re.sub(r'[<>:"/\\|?*]+', "_", name).strip().strip(".")
    return clean or "Divers"


def export_organized_library(
    db: LibraryDatabase,
    model_ids: list[int],
    target_root: Path,
    dry_run: bool = True,
) -> dict[str, Any]:
    """Non-destructive library organizer: previews or copies models into <Target>/<Theme>/<Project>/<file>."""
    target = Path(target_root)
    planned: list[dict[str, Any]] = []
    used_dests: set[str] = set()
    total_bytes = 0
    copied_count = 0

    for mid in model_ids:
        m = db.get_model(int(mid))
        if not m:
            continue
        raw_path = str(m["path"])
        if is_virtual_archive_path(raw_path):
            zip_disk, _ = split_archive_path(raw_path)
            if not zip_disk.is_file():
                continue
            leaf_name = virtual_display_filename(raw_path)
        else:
            src_disk = Path(raw_path)
            if not src_disk.is_file():
                continue
            leaf_name = src_disk.name

        leaf_path = Path(leaf_name)
        theme_dir = _sanitize_folder_name(m["theme"])
        proj_dir = _sanitize_folder_name(m["project_name"])
        dest_dir = target / theme_dir / proj_dir
        dest_file = dest_dir / leaf_name
        suffix_idx = 2
        while str(dest_file).lower() in used_dests or (not dry_run and dest_file.exists()):
            dest_file = dest_dir / f"{leaf_path.stem}_{suffix_idx}{leaf_path.suffix}"
            suffix_idx += 1
        used_dests.add(str(dest_file).lower())
        sz = int(m["size_bytes"])
        total_bytes += sz

        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            with materialize_model_path(raw_path) as real_src:
                shutil.copy2(real_src, dest_file)
            copied_count += 1

        planned.append({
            "model_id": int(m["id"]),
            "filename": m["filename"],
            "source_path": raw_path,
            "dest_path": str(dest_file),
            "size_bytes": sz,
            "theme": m["theme"],
            "project_name": m["project_name"],
        })

    return {
        "dry_run": dry_run,
        "target_root": str(target),
        "total_files": len(planned),
        "copied_count": copied_count,
        "total_bytes": total_bytes,
        "items": planned,
    }


def build_classifier_adapter():
    """Adapter for db.reclassify_unlocked_models using stored metadata."""
    def _adapter(file_path: Path, row: dict[str, Any], rules: list[dict[str, Any]]):
        dummy_parsed = ParsedModel(
            ext=row["ext"],
            family=row["family"],
            can_render_3d=bool(row["can_render_3d"]),
            is_point_cloud=bool(row["is_point_cloud"]),
            vertex_count=int(row["vertex_count"]),
            face_count=int(row["face_count"]),
            body_count=int(row["body_count"]),
            is_watertight=bool(row["is_watertight"]),
            dim_x=float(row["dim_x"]),
            dim_y=float(row["dim_y"]),
            dim_z=float(row["dim_z"]),
            extra_meta=row.get("extra_meta", {}),
        )
        return classify_model(file_path, dummy_parsed, custom_rules=rules)
    return _adapter
