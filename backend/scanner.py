"""Multi-drive Windows/NAS/SMB/Cloud disk discovery, optimized incremental 3D scanner & safe organizer."""

from __future__ import annotations

import ctypes
import datetime
import hashlib
import os
import re
import shutil
import sqlite3
import string
import tempfile
import threading
import time
from collections import Counter, deque
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

import psutil

from backend.archive_vfs import (
    is_supported_archive_name,
    is_virtual_archive_path,
    list_archive_3d_entries_with_crc,
    materialize_model_path,
    split_archive_path,
    virtual_display_filename,
)
from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.formats import SUPPORTED_EXTENSIONS, get_format_spec, is_valid_3d_file, resolve_3d_extension
from backend.parsers import ParsedModel, parse_3d_file
from backend.thumbnails import generate_model_thumbnail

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


def detect_storage_info(path_str: str, overrides: list[dict[str, str]] | None = None) -> dict[str, str]:
    """Classify a path or drive into storage tier (nas | cloud | local | removable) and protocol."""
    raw = str(path_str or "").strip()
    low = raw.lower()

    # 1. Explicit user overrides (sorted longest-prefix first)
    if overrides:
        for ov in overrides:
            pref = str(ov.get("prefix") or "").strip().lower()
            if pref and low.startswith(pref):
                tier = str(ov.get("tier") or "local")
                return {
                    "tier": tier,
                    "protocol": str(ov.get("label") or tier.upper()),
                    "remote_share": "",
                }

    # 2. Direct UNC network share (\\NAS\Share or //NAS/Share)
    if raw.startswith("\\\\") or raw.startswith("//"):
        return {"tier": "nas", "protocol": "SMB / UNC", "remote_share": raw}

    # 3. Cloud sync folders (OneDrive, Google Drive, Dropbox, Nextcloud, etc.)
    if any(marker in low for marker in CLOUD_PATH_MARKERS):
        return {"tier": "cloud", "protocol": "Cloud Sync", "remote_share": ""}

    # 4. Windows mapped drive type (DRIVE_REMOTE=4 -> SMB/NFS/WebDAV NAS; DRIVE_REMOVABLE=2 -> USB)
    if len(raw) >= 2 and raw[1] == ":":
        root = f"{raw[0].upper()}:\\"
        dtype = _win32_drive_type(root)
        if dtype == 4:  # DRIVE_REMOTE
            unc = _win32_remote_unc(raw[:2])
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
    return hashlib.sha1(str(path).lower().encode("utf-8")).hexdigest()[:20]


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


def _resolve_file_tier_cached(
    path_str: str,
    root_tier: str,
    overrides: list[dict[str, str]] | None = None,
) -> str:
    """Resolve storage tier for a file under a scanned root with zero Win32 API calls."""
    low = path_str.strip().lower()
    if overrides:
        for ov in overrides:
            pref = str(ov.get("prefix") or "").strip().lower()
            if pref and low.startswith(pref):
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
            "thumb_queue_pending": 0,
            "indexed_new": 0,
            "updated": 0,
            "skipped_unchanged": 0,
            "errors_count": 0,
            "files_per_sec": 0.0,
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
        self._thumb_wake.set()
        with self._thumb_lock:
            if self._thumb_thread is None or not self._thumb_thread.is_alive():
                self._thumb_stop.clear()
                self._thumb_thread = threading.Thread(
                    target=self._thumb_worker_loop,
                    name="pv-lazy-thumbs",
                    daemon=True,
                )
                self._thumb_thread.start()

    def _process_one_pending_thumb(self, row: dict[str, Any]) -> None:
        model_id = int(row["id"])
        path_str = str(row["path"])
        disp_name = str(row.get("filename") or virtual_display_filename(path_str))
        sz = int(row.get("size_bytes") or 0)
        file_tier = str(row.get("storage_tier") or "local")

        cache_key = _path_cache_key(Path(path_str))
        thumb_path = self.thumbs_dir / f"{cache_key}.png"
        glb_path = self.cache_dir / f"{cache_key}.glb"
        c_hash: str | None = row.get("content_hash") or None
        parsed: ParsedModel | None = None

        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)

        try:
            row_ext = str(row.get("ext") or Path(path_str).suffix).lower()
            if (
                file_tier == "nas"
                and not is_virtual_archive_path(path_str)
                and row_ext not in (".dcm", ".dicom", ".pano", ".rvg")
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
                    parsed = parse_3d_file(local_tmp, cache_glb_path=glb_path)
            else:
                with materialize_model_path(path_str) as real_src:
                    if not real_src.is_file() or not is_valid_3d_file(real_src):
                        self.db.mark_missing_by_id(model_id)
                        if complete_fn is not None:
                            complete_fn(model_id)
                        return
                    parsed = parse_3d_file(real_src, cache_glb_path=glb_path)
                    if c_hash is None and 0 < sz <= 32 * 1024 * 1024:
                        c_hash = _compute_file_blake2b_full(real_src)
        except (OSError, ValueError):
            if complete_fn is not None:
                complete_fn(model_id)
            return

        if parsed is None:
            if complete_fn is not None:
                complete_fn(model_id)
            return

        generate_model_thumbnail(parsed, thumb_path, size=512)
        preview_glb_str = str(glb_path.with_suffix(".pc.json") if parsed.is_point_cloud else glb_path)
        extra_meta = dict(parsed.extra_meta or {})
        extra_meta.pop("fast_catalog_pending", None)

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
            "preview_glb_path": preview_glb_str,
            "extra_meta": extra_meta,
        }

        if complete_fn is not None:
            complete_fn(model_id, geometry_patch=geometry_patch)
        else:
            self.db.update_model_geometry(model_id, **geometry_patch)

        if c_hash and not row.get("content_hash"):
            self.db.set_content_hash(model_id, c_hash)

    def _thumb_worker_loop(self) -> None:
        while not self._thumb_stop.is_set():
            self._thumb_wake.wait(timeout=1.5)
            self._thumb_wake.clear()
            if self._thumb_stop.is_set():
                break

            while not self._thumb_stop.is_set():
                with self._thumb_lock:
                    prio_ids = list(self._priority_thumb_ids)
                    self._priority_thumb_ids.clear()

                claim_fn = getattr(self.db, "claim_pending_thumbnails", None)
                batch: list[dict[str, Any]] = []
                try:
                    if claim_fn is not None:
                        batch = list(claim_fn(prioritize_ids=prio_ids, limit=16))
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
                                batch = self._inmem_pending_thumbs[:16]
                                self._inmem_pending_thumbs = self._inmem_pending_thumbs[16:]
                except (sqlite3.Error, RuntimeError):
                    return

                if not batch:
                    with self._lock:
                        self._state["thumb_queue_pending"] = 0
                    break

                for row in batch:
                    if self._thumb_stop.is_set():
                        return
                    try:
                        self._process_one_pending_thumb(row)
                    except (sqlite3.Error, RuntimeError):
                        return
                    except Exception:
                        complete_fn = getattr(self.db, "complete_pending_thumbnail", None)
                        if complete_fn is not None:
                            try:
                                complete_fn(int(row["id"]))
                            except Exception:
                                pass

                pending = self._count_pending_thumbs()
                with self._lock:
                    self._state["thumb_queue_pending"] = pending

    def start_scan(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
        hydrate_cloud: bool = False,
        dicom_filter_mode: str = "all",
        fast_catalog: bool = False,
    ) -> dict[str, Any]:
        prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive() and self._state.get("status") == "cancelling":
            prev_thread.join(timeout=1.5)
        with self._lock:
            if (
                self._state["status"] in ("scanning", "cancelling", "paused")
                and self._thread is not None
                and self._thread.is_alive()
            ):
                return dict(self._state)
            self._cancel_event.clear()
            self._resume_gate.set()
            self._init_scan_state(paths, fast_catalog=fast_catalog)
            self._thread = threading.Thread(
                target=self._run_scan,
                args=(list(paths), force_reindex, list(extra_exclusions or []), hydrate_cloud, dicom_filter_mode, fast_catalog),
                daemon=True,
            )
            self._thread.start()
            return dict(self._state)

    def scan_sync(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
        hydrate_cloud: bool = False,
        dicom_filter_mode: str = "all",
        fast_catalog: bool = False,
    ) -> dict[str, Any]:
        self._cancel_event.clear()
        self._resume_gate.set()
        with self._lock:
            self._init_scan_state(paths, fast_catalog=fast_catalog)
        self._run_scan(list(paths), force_reindex, list(extra_exclusions or []), hydrate_cloud, dicom_filter_mode, fast_catalog)
        return self.get_status()

    def scan_folder_quick(self, folder_path: str) -> dict[str, Any]:
        """Trigger an incremental rescan for a watched folder when the scanner is idle."""
        clean = str(folder_path or "").strip()
        if not clean:
            return self.get_status()
        self.db.record_watch_event(clean)
        return self.start_scan([clean], force_reindex=False)

    def _init_scan_state(self, paths: list[str], fast_catalog: bool = False) -> None:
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
        self._pre_pause_phase = "walking"
        self._state = self._empty_state()
        self._state.update({
            "status": "scanning",
            "phase": "walking",
            "phase_index": 1,
            "phase_total": 3,
            "fast_catalog": bool(fast_catalog),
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
        dicom_filter_mode: str = "all",
    ) -> tuple[list[tuple[Path, Path, int, int, bool, bool]], int, int, int]:
        """Fast multi-worker scandir traversal overlapping SMB/NAS directory RTT with 0 file opens on NAS."""
        candidates: list[tuple[Path, Path, int, int, bool, bool]] = []
        scanned_dirs = 0
        scanned_files = 0
        errors_count = 0
        pending_dirs: deque[Path] = deque([root_path])
        lock = threading.Lock()
        d_filter = str(dicom_filter_mode or "all").strip().lower()
        last_dir_path = str(root_path)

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
            dcm_stats: list[tuple[Path, int, int]] = []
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
                                            and bool(prev_v[3])
                                            and Path(prev_v[3]).is_file()
                                        )
                                        local_cands.append(
                                            (vpath, root_path, u_size, zip_mtime_ns, unchanged, False)
                                        )
                                    continue

                                ext = resolve_3d_extension(entry.name)
                                if not ext:
                                    continue
                                if ext == ".rvg" and d_filter in ("no_rvg", "volumes_only"):
                                    continue
                                if ext == ".pano" and d_filter == "volumes_only":
                                    continue
                                st = entry.stat(follow_symlinks=False)
                                sz = int(st.st_size)
                                if sz <= 0:
                                    continue
                                mtime_ns = int(st.st_mtime_ns)
                                fpath = Path(entry.path)
                                if ext in (".dcm", ".dicom"):
                                    dcm_stats.append((fpath, sz, mtime_ns))
                                    continue
                                prev = existing_idx.get(entry.path)
                                # Opt 1: Zero extra SMB/DICOM file opens when unchanged (also covers .pano / .rvg)!
                                if (
                                    prev is not None
                                    and not force_reindex
                                    and prev[0] == sz
                                    and prev[1] == mtime_ns
                                    and prev[3]
                                    and Path(prev[3]).is_file()
                                ):
                                    local_cands.append((fpath, root_path, sz, mtime_ns, True, False))
                                    continue
                                if self._cancel_event.is_set():
                                    break
                                is_stub = _is_cloud_placeholder(st)
                                # Zero-File-Open on NAS: defer header validation to Phase 2 parse!
                                if ext in (".pano", ".rvg") or root_tier == "nas" or is_stub or is_valid_3d_file(fpath):
                                    local_cands.append((fpath, root_path, sz, mtime_ns, False, is_stub))
                        except OSError:
                            e_cnt += 1
            except OSError:
                e_cnt += 1
            if dcm_stats and not self._cancel_event.is_set():
                # Turbo incremental directory fingerprint check: zero pydicom.dcmread calls when folder is unchanged!
                total_dcm_bytes = max(1, sum(s for _, s, _ in dcm_stats))
                max_dcm_mtime = max(m for _, _, m in dcm_stats)
                matched_existing: list[tuple[Path, tuple[int, int, int, str]]] = []
                if not force_reindex:
                    for fp, _, _ in dcm_stats:
                        prev_d = existing_idx.get(str(fp))
                        if prev_d is not None:
                            matched_existing.append((fp, prev_d))

                if (
                    matched_existing
                    and sum(p[0] for _, p in matched_existing) == total_dcm_bytes
                    and max(p[1] for _, p in matched_existing) == max_dcm_mtime
                    and all(bool(p[3]) and Path(p[3]).is_file() for _, p in matched_existing)
                ):
                    for rep_p, prev_d in matched_existing:
                        local_cands.append((rep_p, root_path, prev_d[0], prev_d[1], True, False))
                else:
                    try:
                        from backend.dicom_engine import group_dicom_dir_fast

                        stat_map = {fp: (sz, mt) for fp, sz, mt in dcm_stats}
                        for series in group_dicom_dir_fast([fp for fp, _, _ in dcm_stats], anonymize=True):
                            if not series.slice_paths:
                                continue
                            rep_path = series.slice_paths[len(series.slice_paths) // 2]
                            s_bytes = 0
                            s_mtime = 0
                            for sp in series.slice_paths:
                                pair = stat_map.get(sp)
                                if pair is not None:
                                    s_bytes += pair[0]
                                    if pair[1] > s_mtime:
                                        s_mtime = pair[1]
                                else:
                                    try:
                                        st_s = sp.stat()
                                        s_bytes += int(st_s.st_size)
                                        if int(st_s.st_mtime_ns) > s_mtime:
                                            s_mtime = int(st_s.st_mtime_ns)
                                    except OSError:
                                        pass
                            prev = existing_idx.get(str(rep_path))
                            unchanged = (
                                prev is not None
                                and not force_reindex
                                and prev[0] == s_bytes
                                and prev[1] == s_mtime
                                and bool(prev[3])
                                and Path(prev[3]).is_file()
                            )
                            local_cands.append((rep_path, root_path, max(1, s_bytes), s_mtime, unchanged, False))
                    except Exception:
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
        dicom_filter_mode: str = "all",
        fast_catalog: bool = False,
    ) -> None:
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
        for vpath_str, (u_sz, v_mtime_ns, _mid, _tp) in existing_idx.items():
            if is_virtual_archive_path(vpath_str):
                try:
                    arch_p, member = split_archive_path(vpath_str)
                except ValueError:
                    continue
                fallback_archive_entries.setdefault((str(arch_p), v_mtime_ns), []).append((member, u_sz, 0))

        archive_crc_map: dict[tuple[str, str], int] = {}
        newly_listed_archives: list[tuple[str, int, int, list[tuple[str, int, int]]]] = []

        # ====================================================================
        # PHASE 1: Zero-File-Open 24-Worker SMB Walk
        # ====================================================================
        self._set_phase("walking", 1)
        all_candidates: list[tuple[Path, Path, int, int, bool, bool, str]] = []
        total_dirs = 0
        total_files = 0
        total_errors = 0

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

            workers = 24 if root_tier == "nas" else 4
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
                dicom_filter_mode=dicom_filter_mode,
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

            # Mark vanished files under this online scan root as missing before upserting so moved files auto-relink
            if not self._cancel_event.is_set() and root_path.exists():
                seen_in_root = {str(fp).lower() for fp, _, _, _, _, _ in cands}
                root_prefix_low = str(root_path).rstrip("\\/").lower()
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
                            self.db.mark_missing_by_id(old_mid)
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
        indexed_new = 0
        updated = 0
        skipped_unchanged = 0
        invalid_skipped = 0
        processed_3d = 0
        fmt_counts: Counter[str] = Counter()
        recent_disc: list[dict[str, str]] = []
        to_parse: list[tuple[Path, Path, int, int, bool, str]] = []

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
                to_parse.append((fpath, scan_root, sz, mtime_ns, is_stub, file_tier))

        missing_sizes: set[int] = self.db.get_missing_sizes() if not self._cancel_event.is_set() else set()

        self._set_phase("indexing", 2)
        with self._lock:
            self._state.update({
                "skipped_unchanged": skipped_unchanged,
                "total_to_process": len(to_parse),
                "processed_3d": 0,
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
            glb_path = self.cache_dir / f"{cache_key}.glb"
            c_hash: str | None = None
            thumb_pending = 0
            thumb_path_str = ""
            preview_glb_str = ""

            is_virt = is_virtual_archive_path(path_str)
            defer_fast = (
                fast_catalog
                and ext not in (".dcm", ".dicom", ".pano", ".rvg")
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
                generate_model_thumbnail(parsed, thumb_path, size=512)
                thumb_path_str = str(thumb_path)
                preview_glb_str = str(glb_path)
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
                # Single-pass SMB sequential read for regular NAS files <= 64 MB (skip DICOM series which read sibling slices)
                if (
                    file_tier == "nas"
                    and not is_virt
                    and ext not in (".dcm", ".dicom", ".pano", ".rvg")
                    and sz <= _NAS_SINGLE_PASS_MAX_BYTES
                ):
                    with tempfile.TemporaryDirectory(prefix="pv_nas_") as tmp_dir:
                        local_tmp = Path(tmp_dir) / disp_name
                        c_hash = _stream_copy_and_hash(fpath, local_tmp, cancel_event=self._cancel_event)
                        if c_hash is None or self._cancel_event.is_set():
                            return None
                        if not is_valid_3d_file(local_tmp):
                            return {"invalid": True, "path_str": path_str, "ext": ext}
                        parsed = parse_3d_file(local_tmp, cache_glb_path=glb_path)
                else:
                    with materialize_model_path(path_str) as real_src:
                        if file_tier == "nas" or is_virt:
                            if not is_valid_3d_file(real_src):
                                return {"invalid": True, "path_str": path_str, "ext": ext}
                        parsed = parse_3d_file(real_src, cache_glb_path=glb_path)
                        if (
                            c_hash is None
                            and (sz <= 32 * 1024 * 1024 or sz in missing_sizes)
                            and not self._cancel_event.is_set()
                        ):
                            c_hash = _compute_file_blake2b_full(real_src, cancel_event=self._cancel_event)

                if self._cancel_event.is_set():
                    return None
                generate_model_thumbnail(parsed, thumb_path, size=512)
                if ext in (".dcm", ".dicom", ".pano", ".rvg") and parsed.extra_meta.get("dicom_title"):
                    disp_name = str(parsed.extra_meta["dicom_title"])
                thumb_path_str = str(thumb_path)
                preview_glb_str = str(glb_path.with_suffix(".pc.json") if parsed.is_point_cloud else glb_path)

            if is_virt:
                zip_disk = split_archive_path(path_str)[0]
                classify_target = zip_disk.parent / disp_name
                drive = zip_disk.drive.upper() if zip_disk.drive else _drive_label_for_root(str(scan_root))
            else:
                classify_target = fpath
                drive = fpath.drive.upper() if fpath.drive else _drive_label_for_root(str(scan_root))

            classified = classify_model(classify_target, parsed, custom_rules=custom_rules, scan_root=scan_root)
            proj_name = classified.project_name
            proj_root = classified.project_root
            if ext in (".dcm", ".dicom", ".pano", ".rvg"):
                anon_pat = str((parsed.extra_meta.get("dicom") or {}).get("patient_label") or "ANON")
                proj_name = f"Patient {anon_pat}"
                proj_root = "DICOM_ANONYMIZED"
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
                "project_name": proj_name,
                "project_root": proj_root,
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

        pending_batch: list[tuple[dict[str, Any], list[str] | None]] = []
        last_flush_ts = time.monotonic()
        phase2_started = time.monotonic()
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

            elapsed = max(time.time() - started, 0.01)
            p2_elapsed = max(time.monotonic() - phase2_started, 0.05)
            eta_val: float | None = None
            if processed_3d > 0 and len(to_parse) > processed_3d:
                rate = processed_3d / p2_elapsed
                eta_val = round((len(to_parse) - processed_3d) / rate, 1)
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
                    "thumb_queue_pending": pending_thumbs,
                    "errors_count": total_errors,
                    "elapsed_sec": round(elapsed, 1),
                    "files_per_sec": round(total_files / elapsed, 1),
                    "current_path": last_path_str,
                    "format_counts": dict(fmt_counts),
                    "recent_discoveries": list(recent_disc),
                })

        if to_parse and not self._cancel_event.is_set():
            parse_workers = min(6, max(2, os.cpu_count() or 4))
            pool = ThreadPoolExecutor(max_workers=parse_workers)
            try:
                in_flight: set[Future[dict[str, Any] | None]] = set()
                batch_limit = parse_workers * 2
                cursor = 0
                last_progress_ts = time.monotonic()
                while (cursor < len(to_parse) or in_flight) and not self._cancel_event.is_set():
                    if not self._resume_gate.is_set():
                        _flush_batch()
                        if not self._wait_if_paused():
                            break
                        last_progress_ts = time.monotonic()
                    while cursor < len(to_parse) and len(in_flight) < batch_limit and not self._cancel_event.is_set():
                        if not self._resume_gate.is_set():
                            break
                        in_flight.add(pool.submit(_parse_and_thumb_worker, to_parse[cursor]))
                        cursor += 1
                    if not in_flight:
                        if cursor < len(to_parse) and not self._resume_gate.is_set():
                            continue
                        break
                    done, in_flight = wait(in_flight, timeout=0.25, return_when=FIRST_COMPLETED)
                    if done:
                        last_progress_ts = time.monotonic()
                    elif (time.monotonic() - last_progress_ts) > 30.0 and self._resume_gate.is_set():
                        # Recover from hung C-extension or unresponsive SMB file handle instead of stalling forever
                        total_errors += len(in_flight)
                        for hung_fut in in_flight:
                            hung_fut.cancel()
                        pool.shutdown(wait=False, cancel_futures=True)
                        pool = ThreadPoolExecutor(max_workers=parse_workers)
                        in_flight = set()
                        last_progress_ts = time.monotonic()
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
                        if res_item is None:
                            continue
                        processed_3d += 1
                        if res_item.get("invalid"):
                            invalid_skipped += 1
                            inv_ext = res_item.get("ext", "")
                            if inv_ext and fmt_counts.get(inv_ext, 0) > 0:
                                fmt_counts[inv_ext] -= 1
                                if fmt_counts[inv_ext] <= 0:
                                    del fmt_counts[inv_ext]
                            continue
                        last_path_str = res_item["path_str"]
                        pending_batch.append((res_item["record"], res_item["auto_tags"]))
                        recent_disc.append({
                            "filename": res_item["filename"],
                            "ext": res_item["ext"],
                            "theme": res_item["theme"],
                            "project": res_item["project"],
                        })
                        recent_disc = recent_disc[-10:]

                        if (
                            len(pending_batch) >= _BATCH_UPSERT_SIZE
                            or (time.monotonic() - last_flush_ts) >= 1.0
                        ):
                            _flush_batch()
                if self._cancel_event.is_set():
                    for fut in in_flight:
                        fut.cancel()
            finally:
                _flush_batch()
                pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

        # ====================================================================
        # PHASE 3: 8-Worker Parallel Stage-2/3 Cryptographic Deduplication
        # ====================================================================
        if not self._cancel_event.is_set() and self._wait_if_paused():
            self._set_phase("deduplicating", 3)
            with self._lock:
                self._state["eta_sec"] = None

            size_counts: Counter[int] = self.db.get_all_size_counts()
            colliding_sizes = {sz for sz, cnt in size_counts.items() if cnt >= 2}
            unhashed_rows: list[tuple[int, str]] = (
                self.db.get_paths_by_sizes(colliding_sizes) if colliding_sizes else []
            )

            if unhashed_rows and not self._cancel_event.is_set():
                known_size_by_path: dict[str, int] = {p: info[0] for p, info in existing_idx.items()}
                for fpath, _, sz, _, _, _, _ in all_candidates:
                    known_size_by_path[str(fpath)] = sz

                def _stage2_worker(row_item: tuple[int, str]) -> tuple[int, str, int, str | None]:
                    mid, p_str = row_item
                    if not self._wait_if_paused():
                        return mid, p_str, 0, None
                    known_sz = known_size_by_path.get(p_str, 0)
                    if is_virtual_archive_path(p_str):
                        try:
                            arch_p, member = split_archive_path(p_str)
                            crc_val = archive_crc_map.get((str(arch_p), member), 0)
                            if crc_val > 0 and known_sz > 0:
                                return mid, p_str, known_sz, f"zipcrc:{known_sz}:{crc_val:08x}"
                        except ValueError:
                            pass
                    try:
                        with materialize_model_path(p_str) as mp:
                            if mp.is_file():
                                fsz = known_sz if known_sz > 0 else int(mp.stat().st_size)
                                ph = _compute_partial_prehash(mp, fsz, cancel_event=self._cancel_event)
                                return mid, p_str, fsz, ph
                    except (OSError, ValueError):
                        pass
                    return mid, p_str, known_sz, None

                prehash_groups: dict[str, list[tuple[int, str]]] = {}
                unhashed_by_size: dict[int, list[tuple[int, str]]] = {}

                with ThreadPoolExecutor(max_workers=8) as dedup_pool:
                    futs = [dedup_pool.submit(_stage2_worker, item) for item in unhashed_rows]
                    for fut in futs:
                        if self._cancel_event.is_set():
                            break
                        try:
                            mid, p_str, fsz, ph = fut.result()
                        except Exception:
                            continue
                        if fsz > 0:
                            unhashed_by_size.setdefault(fsz, []).append((mid, p_str))
                        if ph:
                            prehash_groups.setdefault(ph, []).append((mid, p_str))

                    # Stage-3 targets: prehash collisions OR lone unhashed file whose colliding twin is already hashed
                    stage3_map: dict[int, str] = {}
                    for entries in prehash_groups.values():
                        if len(entries) >= 2:
                            for mid, p_str in entries:
                                stage3_map[mid] = p_str
                    for fsz, entries in unhashed_by_size.items():
                        if len(entries) == 1 and size_counts.get(fsz, 0) >= 2:
                            mid, p_str = entries[0]
                            stage3_map[mid] = p_str

                    def _stage3_worker(pair: tuple[int, str]) -> tuple[int, str | None]:
                        mid, p_str = pair
                        if not self._wait_if_paused():
                            return mid, None
                        try:
                            with materialize_model_path(p_str) as mp:
                                if mp.is_file():
                                    digest = _compute_file_blake2b_full(mp, cancel_event=self._cancel_event)
                                    return mid, digest
                        except (OSError, ValueError):
                            pass
                        return mid, None

                    hash_pairs: list[tuple[int, str]] = []
                    if stage3_map and not self._cancel_event.is_set():
                        s3_futs = [dedup_pool.submit(_stage3_worker, item) for item in stage3_map.items()]
                        for fut in s3_futs:
                            if self._cancel_event.is_set():
                                break
                            try:
                                mid, digest = fut.result()
                            except Exception:
                                continue
                            if digest:
                                hash_pairs.append((mid, digest))

                if hash_pairs:
                    set_hashes_batch_fn = getattr(self.db, "set_content_hashes_batch", None)
                    if set_hashes_batch_fn is not None:
                        for i in range(0, len(hash_pairs), 500):
                            set_hashes_batch_fn(hash_pairs[i : i + 500])
                    else:
                        for mid, digest in hash_pairs:
                            self.db.set_content_hash(mid, digest)

        if not self._cancel_event.is_set() or indexed_new > 0 or updated > 0:
            self.db.recompute_duplicates()

        finished = time.time()
        final_status = "cancelled" if self._cancel_event.is_set() else "completed"
        final_matched = max(0, len(all_candidates) - invalid_skipped)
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
