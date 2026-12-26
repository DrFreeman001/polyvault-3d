"""Multi-drive Windows/NAS/SMB/Cloud disk discovery, optimized incremental 3D scanner & safe organizer."""

from __future__ import annotations

import ctypes
import datetime
import hashlib
import os
import re
import shutil
import string
import threading
import time
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path
from typing import Any

import psutil

from backend.archive_vfs import (
    is_supported_archive_name,
    is_virtual_archive_path,
    list_archive_3d_entries,
    materialize_model_path,
    split_archive_path,
    virtual_display_filename,
)
from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.formats import SUPPORTED_EXTENSIONS, is_valid_3d_file, resolve_3d_extension
from backend.parsers import ParsedModel, parse_3d_file
from backend.thumbnails import generate_model_thumbnail

DEFAULT_EXCLUDED_DIRS: frozenset[str] = frozenset({
    "$recycle.bin",
    "system volume information",
    "windows",
    "programdata",
    "node_modules",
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
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = self._empty_state()

    @staticmethod
    def _empty_state() -> dict[str, Any]:
        return {
            "status": "idle",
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
            "indexed_new": 0,
            "updated": 0,
            "skipped_unchanged": 0,
            "errors_count": 0,
            "files_per_sec": 0.0,
            "current_path": "",
            "format_counts": {},
            "recent_discoveries": [],
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            snap = dict(self._state)
            if snap["status"] in ("scanning", "cancelling") and snap["started_at"] > 0:
                snap["elapsed_sec"] = round(max(0.0, time.time() - snap["started_at"]), 1)
            snap["per_drive"] = [dict(d) for d in self._state["per_drive"]]
            return snap

    def cancel(self) -> dict[str, Any]:
        self._cancel_event.set()
        with self._lock:
            if self._state["status"] == "scanning":
                self._state["status"] = "cancelling"
                for d in self._state["per_drive"]:
                    if d.get("status") in ("queued", "scanning"):
                        d["status"] = "cancelled"
        return self.get_status()

    def start_scan(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
        hydrate_cloud: bool = False,
        dicom_filter_mode: str = "all",
    ) -> dict[str, Any]:
        prev_thread = self._thread
        if prev_thread is not None and prev_thread.is_alive() and self._state.get("status") == "cancelling":
            prev_thread.join(timeout=1.5)
        with self._lock:
            if (
                self._state["status"] in ("scanning", "cancelling")
                and self._thread is not None
                and self._thread.is_alive()
            ):
                return dict(self._state)
            self._cancel_event.clear()
            self._init_scan_state(paths)
            self._thread = threading.Thread(
                target=self._run_scan,
                args=(list(paths), force_reindex, list(extra_exclusions or []), hydrate_cloud, dicom_filter_mode),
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
    ) -> dict[str, Any]:
        self._cancel_event.clear()
        with self._lock:
            self._init_scan_state(paths)
        self._run_scan(list(paths), force_reindex, list(extra_exclusions or []), hydrate_cloud, dicom_filter_mode)
        return self.get_status()

    def scan_folder_quick(self, folder_path: str) -> dict[str, Any]:
        """Trigger an incremental rescan for a watched folder when the scanner is idle."""
        clean = str(folder_path or "").strip()
        if not clean:
            return self.get_status()
        self.db.record_watch_event(clean)
        return self.start_scan([clean], force_reindex=False)

    def _init_scan_state(self, paths: list[str]) -> None:
        now = time.time()
        overrides = self.db.list_storage_overrides()
        per_drive = []
        for raw in paths:
            sinfo = detect_storage_info(raw, overrides=overrides)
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
        self._state = self._empty_state()
        self._state.update({
            "status": "scanning",
            "roots": list(paths),
            "started_at": now,
            "started_at_iso": datetime.datetime.fromtimestamp(now).strftime("%Y-%m-%d %H:%M:%S"),
            "total_roots": len(paths),
            "per_drive": per_drive,
        })

    def _walk_root_concurrent(
        self,
        root_path: Path,
        excluded: set[str],
        existing_idx: dict[str, tuple[int, int, int, str]],
        force_reindex: bool,
        max_workers: int,
        dicom_filter_mode: str = "all",
    ) -> tuple[list[tuple[Path, Path, int, int, bool, bool]], int, int, int]:
        """Fast multi-worker scandir traversal overlapping SMB/NAS directory RTT."""
        candidates: list[tuple[Path, Path, int, int, bool, bool]] = []
        scanned_dirs = 0
        scanned_files = 0
        errors_count = 0
        pending_dirs: list[Path] = [root_path]
        lock = threading.Lock()
        d_filter = str(dicom_filter_mode or "all").strip().lower()

        def scan_one_dir(cur_dir: Path) -> tuple[list[Path], list[tuple[Path, Path, int, int, bool, bool]], int, int]:
            sub_dirs: list[Path] = []
            local_cands: list[tuple[Path, Path, int, int, bool, bool]] = []
            dcm_stats: list[tuple[Path, int, int]] = []
            f_cnt = 0
            e_cnt = 0
            if self._cancel_event.is_set():
                return sub_dirs, local_cands, f_cnt, e_cnt
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        if self._cancel_event.is_set():
                            break
                        try:
                            if entry.is_dir(follow_symlinks=False):
                                if entry.name.lower() in excluded:
                                    continue
                                sub_dirs.append(Path(entry.path))
                            elif entry.is_file(follow_symlinks=False):
                                f_cnt += 1
                                low_name = entry.name.lower()
                                if is_supported_archive_name(low_name):
                                    st = entry.stat(follow_symlinks=False)
                                    if int(st.st_size) <= 0 or _is_cloud_placeholder(st):
                                        continue
                                    zip_mtime_ns = int(st.st_mtime_ns)
                                    for member, u_size in list_archive_3d_entries(Path(entry.path), SUPPORTED_EXTENSIONS):
                                        if self._cancel_event.is_set():
                                            break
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
                                        local_cands.append((vpath, root_path, u_size, zip_mtime_ns, unchanged, False))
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
                                if ext in (".pano", ".rvg"):
                                    local_cands.append((fpath, root_path, sz, mtime_ns, False, is_stub))
                                elif is_stub or is_valid_3d_file(fpath):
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

            return sub_dirs, local_cands, f_cnt, e_cnt

        pool = ThreadPoolExecutor(max_workers=max(1, max_workers))
        try:
            in_flight: set[Future[Any]] = set()
            batch_limit = max(2, max_workers * 2)
            while (pending_dirs or in_flight) and not self._cancel_event.is_set():
                while pending_dirs and len(in_flight) < batch_limit and not self._cancel_event.is_set():
                    nxt = pending_dirs.pop(0)
                    in_flight.add(pool.submit(scan_one_dir, nxt))
                if not in_flight:
                    break
                done, in_flight = wait(in_flight, timeout=0.1, return_when=FIRST_COMPLETED)
                for fut in done:
                    if self._cancel_event.is_set():
                        break
                    try:
                        sub_dirs, local_cands, f_cnt, e_cnt = fut.result()
                    except Exception:
                        sub_dirs, local_cands, f_cnt, e_cnt = [], [], 0, 1
                    with lock:
                        scanned_dirs += 1
                        scanned_files += f_cnt
                        errors_count += e_cnt
                        candidates.extend(local_cands)
                        pending_dirs.extend(sub_dirs)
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
    ) -> None:
        started = self._state["started_at"] or time.time()
        excluded = set(DEFAULT_EXCLUDED_DIRS) | {e.strip().lower() for e in extra_exclusions if e.strip()}
        existing_idx = self.db.get_existing_file_index()
        custom_rules = self.db.list_rules()
        overrides = self.db.list_storage_overrides()

        all_candidates: list[tuple[Path, Path, int, int, bool, bool, str]] = []
        total_dirs = 0
        total_files = 0
        total_errors = 0

        for idx, raw_root in enumerate(paths):
            if self._cancel_event.is_set():
                break
            root_path = Path(raw_root)
            sinfo = detect_storage_info(raw_root, overrides=overrides)
            drive_label = _drive_label_for_root(raw_root)
            drv_start = time.time()

            with self._lock:
                self._state["current_drive"] = drive_label
                self._state["current_drive_tier"] = sinfo["tier"]
                self._state["current_drive_index"] = idx + 1
                self._state["current_path"] = raw_root
                if idx < len(self._state["per_drive"]):
                    self._state["per_drive"][idx]["status"] = "scanning"

            if not root_path.exists():
                with self._lock:
                    if idx < len(self._state["per_drive"]):
                        self._state["per_drive"][idx]["status"] = "completed"
                continue

            # Overlap SMB/NAS RTT using 6 workers on network shares vs 2 on local disks
            workers = 6 if sinfo["tier"] == "nas" else 2
            cands, d_cnt, f_cnt, e_cnt = self._walk_root_concurrent(
                root_path,
                excluded,
                existing_idx,
                force_reindex,
                max_workers=workers,
                dicom_filter_mode=dicom_filter_mode,
            )
            total_dirs += d_cnt
            total_files += f_cnt
            total_errors += e_cnt

            for fpath, sroot, sz, mtime_ns, is_unchanged, is_stub in cands:
                real_check_str = str(split_archive_path(str(fpath))[0]) if is_virtual_archive_path(str(fpath)) else str(fpath)
                file_tier = detect_storage_info(real_check_str, overrides=overrides)["tier"]
                all_candidates.append((fpath, sroot, sz, mtime_ns, is_unchanged, is_stub, file_tier))

            # Mark vanished files under this online scan root as missing before upserting so moved files auto-relink
            if not self._cancel_event.is_set() and root_path.exists():
                seen_in_root = {str(fp).lower() for fp, _, _, _, _, _ in cands}
                root_prefix_low = str(root_path).rstrip("\\/").lower()
                for old_p, (_, _, old_mid, _) in list(existing_idx.items()):
                    old_low = old_p.lower()
                    if (
                        (old_low == root_prefix_low or old_low.startswith(root_prefix_low + "\\") or old_low.startswith(root_prefix_low + "/"))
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

        # 3-Stage Cryptographic Duplicate Hashing + Moved-File BLAKE2b-256 Relink Hashing
        full_hashes: dict[str, str] = {}
        if not self._cancel_event.is_set():
            size_counts: Counter[int] = self.db.get_all_size_counts()
            missing_sizes: set[int] = self.db.get_missing_sizes()
            seen_paths = set(existing_idx.keys())
            for fpath, _, sz, _, _, _, _ in all_candidates:
                if str(fpath) not in seen_paths and sz > 0:
                    size_counts[sz] += 1
            colliding_sizes = {sz for sz, cnt in size_counts.items() if cnt >= 2}

            # Collect all paths sharing a colliding size (new + pre-existing unhashed DB rows)
            prehash_groups: dict[str, list[tuple[str, int | None]]] = {}
            for old_id, old_path_str in self.db.get_paths_by_sizes(colliding_sizes):
                if self._cancel_event.is_set():
                    break
                try:
                    with materialize_model_path(old_path_str) as op:
                        if op.is_file():
                            ph = _compute_partial_prehash(op, op.stat().st_size, cancel_event=self._cancel_event)
                            if ph:
                                prehash_groups.setdefault(ph, []).append((old_path_str, old_id))
                except (OSError, ValueError):
                    continue

            for fpath, _, sz, _, _, is_stub, _ in all_candidates:
                if self._cancel_event.is_set():
                    break
                p_str = str(fpath)
                if not is_stub or hydrate_cloud:
                    if sz in missing_sizes and p_str not in seen_paths:
                        try:
                            with materialize_model_path(p_str) as mp:
                                if mp.is_file():
                                    fh_relink = _compute_file_blake2b_full(mp, cancel_event=self._cancel_event)
                                    if fh_relink:
                                        full_hashes[p_str] = fh_relink
                        except (OSError, ValueError):
                            pass
                    if sz in colliding_sizes:
                        try:
                            with materialize_model_path(p_str) as mp:
                                if mp.is_file():
                                    ph = _compute_partial_prehash(mp, sz, cancel_event=self._cancel_event)
                                    if ph:
                                        prehash_groups.setdefault(ph, []).append((p_str, None))
                        except (OSError, ValueError):
                            pass

            # Run Stage-3 full BLAKE2b-256 hash when >= 2 files share BOTH exact size AND Stage-2 pre-hash
            for _ph, entries in prehash_groups.items():
                if self._cancel_event.is_set():
                    break
                if len(entries) < 2:
                    continue
                for p_str, old_id in entries:
                    if self._cancel_event.is_set():
                        break
                    if p_str in full_hashes and old_id is None:
                        continue
                    try:
                        with materialize_model_path(p_str) as mp:
                            if mp.is_file():
                                fh_digest = _compute_file_blake2b_full(mp, cancel_event=self._cancel_event)
                                if fh_digest:
                                    full_hashes[p_str] = fh_digest
                                    if old_id is not None:
                                        self.db.set_content_hash(old_id, fh_digest)
                    except (OSError, ValueError):
                        continue

        indexed_new = 0
        updated = 0
        skipped_unchanged = 0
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
                if path_str in full_hashes and path_str in existing_idx:
                    self.db.set_content_hash(existing_idx[path_str][2], full_hashes[path_str])
                skipped_unchanged += 1
            else:
                to_parse.append((fpath, scan_root, sz, mtime_ns, is_stub, file_tier))

        def _parse_and_thumb_worker(item: tuple[Path, Path, int, int, bool, str]) -> dict[str, Any] | None:
            fpath, scan_root, sz, mtime_ns, is_stub, file_tier = item
            if self._cancel_event.is_set():
                return None
            path_str = str(fpath)
            disp_name = virtual_display_filename(path_str)
            ext = resolve_3d_extension(disp_name) or Path(disp_name).suffix.lower()
            cache_key = _path_cache_key(fpath)
            thumb_path = self.thumbs_dir / f"{cache_key}.png"
            glb_path = self.cache_dir / f"{cache_key}.glb"
            c_hash = full_hashes.get(path_str)

            if is_stub and not hydrate_cloud:
                parsed = ParsedModel(ext=ext, family="unknown", extra_meta={"cloud_placeholder": True})
            else:
                with materialize_model_path(path_str) as real_src:
                    parsed = parse_3d_file(real_src, cache_glb_path=glb_path)
                    if c_hash is None and sz <= 32 * 1024 * 1024 and not self._cancel_event.is_set():
                        c_hash = _compute_file_blake2b_full(real_src, cancel_event=self._cancel_event)

            if self._cancel_event.is_set():
                return None
            generate_model_thumbnail(parsed, thumb_path, size=512)
            if ext in (".dcm", ".dicom", ".pano", ".rvg") and parsed.extra_meta.get("dicom_title"):
                disp_name = str(parsed.extra_meta["dicom_title"])

            if is_virtual_archive_path(path_str):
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
                "thumb_path": str(thumb_path),
                "preview_glb_path": str(glb_path.with_suffix(".pc.json") if parsed.is_point_cloud else glb_path),
                "extra_meta": parsed.extra_meta,
            }
            return {
                "record": record,
                "auto_tags": classified.auto_tags,
                "path_str": path_str,
                "filename": disp_name,
                "ext": ext,
                "theme": classified.theme,
                "project": classified.project_name,
            }

        if to_parse and not self._cancel_event.is_set():
            parse_workers = min(6, max(2, os.cpu_count() or 4))
            pool = ThreadPoolExecutor(max_workers=parse_workers)
            try:
                in_flight: set[Future[dict[str, Any] | None]] = set()
                batch_limit = parse_workers * 2
                cursor = 0
                last_progress_ts = time.monotonic()
                while (cursor < len(to_parse) or in_flight) and not self._cancel_event.is_set():
                    while cursor < len(to_parse) and len(in_flight) < batch_limit and not self._cancel_event.is_set():
                        in_flight.add(pool.submit(_parse_and_thumb_worker, to_parse[cursor]))
                        cursor += 1
                    if not in_flight:
                        break
                    done, in_flight = wait(in_flight, timeout=0.25, return_when=FIRST_COMPLETED)
                    if done:
                        last_progress_ts = time.monotonic()
                    elif (time.monotonic() - last_progress_ts) > 30.0:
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
                            continue
                        if res_item is None:
                            continue
                        p_str = res_item["path_str"]
                        self.db.upsert_model(res_item["record"], auto_tags=res_item["auto_tags"])
                        if p_str not in existing_idx:
                            indexed_new += 1
                        else:
                            updated += 1
                        recent_disc.append({
                            "filename": res_item["filename"],
                            "ext": res_item["ext"],
                            "theme": res_item["theme"],
                            "project": res_item["project"],
                        })
                        recent_disc = recent_disc[-10:]

                        elapsed = max(time.time() - started, 0.01)
                        with self._lock:
                            self._state.update({
                                "indexed_new": indexed_new,
                                "updated": updated,
                                "skipped_unchanged": skipped_unchanged,
                                "errors_count": total_errors,
                                "elapsed_sec": round(elapsed, 1),
                                "files_per_sec": round(total_files / elapsed, 1),
                                "current_path": p_str,
                                "format_counts": dict(fmt_counts),
                                "recent_discoveries": list(recent_disc),
                            })
                if self._cancel_event.is_set():
                    for fut in in_flight:
                        fut.cancel()
            finally:
                pool.shutdown(wait=not self._cancel_event.is_set(), cancel_futures=True)

        if not self._cancel_event.is_set() or indexed_new > 0 or updated > 0:
            self.db.recompute_duplicates()
        finished = time.time()
        final_status = "cancelled" if self._cancel_event.is_set() else "completed"
        self.db.record_scan_history(paths, started, finished, len(all_candidates), indexed_new, skipped_unchanged, final_status)

        with self._lock:
            self._state.update({
                "status": final_status,
                "finished_at": finished,
                "finished_at_iso": datetime.datetime.fromtimestamp(finished).strftime("%Y-%m-%d %H:%M:%S"),
                "elapsed_sec": round(max(0.0, finished - started), 2),
                "scanned_dirs": total_dirs,
                "scanned_files": total_files,
                "matched_3d": len(all_candidates),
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
