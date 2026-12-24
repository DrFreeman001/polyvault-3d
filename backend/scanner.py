"""Multi-drive Windows disk discovery, incremental 3D scanner & safe organizer."""

from __future__ import annotations

import ctypes
import hashlib
import os
import re
import shutil
import string
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any

import psutil

from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.formats import SUPPORTED_EXTENSIONS, is_valid_3d_file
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
})


def list_system_drives() -> list[dict[str, Any]]:
    """Enumerate all Windows drives (C:, D:, E:, F:, ...) safely even if restricted."""
    drives_by_root: dict[str, dict[str, Any]] = {}

    # 1. psutil partitions
    try:
        for part in psutil.disk_partitions(all=False):
            root = part.mountpoint
            if not root:
                continue
            key = root.upper()
            info: dict[str, Any] = {
                "drive": root[:2] if len(root) >= 2 and root[1] == ":" else root,
                "root": root,
                "fstype": part.fstype or "NTFS",
                "opts": part.opts or "",
                "total_bytes": 0,
                "used_bytes": 0,
                "free_bytes": 0,
                "accessible": False,
            }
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

    # 2. Windows GetLogicalDrives bitmask fallback
    if os.name == "nt":
        try:
            bitmask = ctypes.windll.kernel32.GetLogicalDrives()
            for idx, letter in enumerate(string.ascii_uppercase):
                if bitmask & (1 << idx):
                    root = f"{letter}:\\"
                    key = root.upper()
                    if key not in drives_by_root:
                        info = {
                            "drive": f"{letter}:",
                            "root": root,
                            "fstype": "Local",
                            "opts": "",
                            "total_bytes": 0,
                            "used_bytes": 0,
                            "free_bytes": 0,
                            "accessible": False,
                        }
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
                    "name": f"Disque {d['drive']} ({d['fstype']})",
                    "path": d["root"],
                    "accessible": d["accessible"],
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
                        if entry.name.startswith("$"):
                            continue
                        dirs.append({
                            "name": entry.name,
                            "path": entry.path,
                            "accessible": True,
                        })
                    elif entry.is_file(follow_symlinks=False):
                        if Path(entry.name).suffix.lower() in SUPPORTED_EXTENSIONS:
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


def _compute_file_blake2b(path: Path) -> str | None:
    try:
        h = hashlib.blake2b(digest_size=16)
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(262144)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def _path_cache_key(path: Path) -> str:
    return hashlib.sha1(str(path).lower().encode("utf-8")).hexdigest()[:20]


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
        self._state: dict[str, Any] = {
            "status": "idle",
            "roots": [],
            "started_at": 0.0,
            "finished_at": 0.0,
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
            return dict(self._state)

    def cancel(self) -> dict[str, Any]:
        self._cancel_event.set()
        return self.get_status()

    def start_scan(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            if self._state["status"] == "scanning":
                return dict(self._state)
            self._cancel_event.clear()
            self._thread = threading.Thread(
                target=self._run_scan,
                args=(list(paths), force_reindex, list(extra_exclusions or [])),
                daemon=True,
            )
            self._state.update({
                "status": "scanning",
                "roots": list(paths),
                "started_at": time.time(),
                "finished_at": 0.0,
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
            })
            self._thread.start()
            return dict(self._state)

    def scan_sync(
        self,
        paths: list[str],
        force_reindex: bool = False,
        extra_exclusions: list[str] | None = None,
    ) -> dict[str, Any]:
        self._cancel_event.clear()
        with self._lock:
            self._state.update({
                "status": "scanning",
                "roots": list(paths),
                "started_at": time.time(),
                "finished_at": 0.0,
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
            })
        self._run_scan(list(paths), force_reindex, list(extra_exclusions or []))
        return self.get_status()

    def _run_scan(self, paths: list[str], force_reindex: bool, extra_exclusions: list[str]) -> None:
        started = time.time()
        excluded = set(DEFAULT_EXCLUDED_DIRS) | {e.strip().lower() for e in extra_exclusions if e.strip()}
        existing_idx = self.db.get_existing_file_index()
        custom_rules = self.db.list_rules()

        candidates: list[tuple[Path, Path, int, int]] = []  # (file_path, scan_root, size, mtime_ns)
        scanned_dirs = 0
        scanned_files = 0
        errors_count = 0

        for raw_root in paths:
            if self._cancel_event.is_set():
                break
            root_path = Path(raw_root)
            if not root_path.exists():
                continue

            stack = [root_path]
            while stack:
                if self._cancel_event.is_set():
                    break
                cur_dir = stack.pop()
                scanned_dirs += 1
                try:
                    with os.scandir(cur_dir) as it:
                        for entry in it:
                            if self._cancel_event.is_set():
                                break
                            try:
                                if entry.is_dir(follow_symlinks=False):
                                    # Apply exclusions ONLY relative to scan root (never ancestor dirs)
                                    if entry.name.lower() in excluded:
                                        continue
                                    stack.append(Path(entry.path))
                                elif entry.is_file(follow_symlinks=False):
                                    scanned_files += 1
                                    ext = Path(entry.name).suffix.lower()
                                    if ext in SUPPORTED_EXTENSIONS:
                                        fpath = Path(entry.path)
                                        if is_valid_3d_file(fpath):
                                            st = entry.stat(follow_symlinks=False)
                                            candidates.append((fpath, root_path, int(st.st_size), int(st.st_mtime_ns)))
                            except OSError:
                                errors_count += 1
                except OSError:
                    errors_count += 1

                if scanned_dirs % 20 == 0:
                    elapsed = max(time.time() - started, 0.01)
                    with self._lock:
                        self._state["scanned_dirs"] = scanned_dirs
                        self._state["scanned_files"] = scanned_files
                        self._state["matched_3d"] = len(candidates)
                        self._state["current_path"] = str(cur_dir)
                        self._state["files_per_sec"] = round(scanned_files / elapsed, 1)

        # 2-stage duplicate size collision detection
        size_counts: Counter[int] = self.db.get_all_size_counts()
        seen_paths = set(existing_idx.keys())
        for fpath, _, sz, _ in candidates:
            if str(fpath) not in seen_paths and sz > 0:
                size_counts[sz] += 1
        colliding_sizes = {sz for sz, cnt in size_counts.items() if cnt >= 2}

        # Backfill hashes for pre-existing DB rows whose size now collides
        for old_id, old_path_str in self.db.get_paths_by_sizes(colliding_sizes):
            h = _compute_file_blake2b(Path(old_path_str))
            if h:
                self.db.set_content_hash(old_id, h)

        indexed_new = 0
        updated = 0
        skipped_unchanged = 0
        fmt_counts: Counter[str] = Counter()
        recent_disc: list[dict[str, str]] = []

        for fpath, scan_root, sz, mtime_ns in candidates:
            if self._cancel_event.is_set():
                break
            path_str = str(fpath)
            ext = fpath.suffix.lower()
            fmt_counts[ext] += 1

            prev = existing_idx.get(path_str)
            if (
                prev is not None
                and not force_reindex
                and prev[0] == sz
                and prev[1] == mtime_ns
                and prev[3]
                and Path(prev[3]).is_file()
            ):
                skipped_unchanged += 1
                continue

            cache_key = _path_cache_key(fpath)
            thumb_path = self.thumbs_dir / f"{cache_key}.png"
            glb_path = self.cache_dir / f"{cache_key}.glb"

            parsed = parse_3d_file(fpath, cache_glb_path=glb_path)
            generate_model_thumbnail(parsed, thumb_path, size=512)
            classified = classify_model(fpath, parsed, custom_rules=custom_rules, scan_root=scan_root)

            content_hash = _compute_file_blake2b(fpath) if sz in colliding_sizes else None
            drive = fpath.drive.upper() if fpath.drive else "LOCAL"

            record = {
                "path": path_str,
                "drive": drive,
                "filename": fpath.name,
                "ext": ext,
                "family": parsed.family,
                "size_bytes": sz,
                "mtime_ns": mtime_ns,
                "content_hash": content_hash,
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
                "thumb_path": str(thumb_path),
                "preview_glb_path": str(glb_path.with_suffix(".pc.json") if parsed.is_point_cloud else glb_path),
                "extra_meta": parsed.extra_meta,
            }
            self.db.upsert_model(record, auto_tags=classified.auto_tags)
            if prev is None:
                indexed_new += 1
            else:
                updated += 1

            recent_disc.append({"filename": fpath.name, "ext": ext, "theme": classified.theme, "project": classified.project_name})
            recent_disc = recent_disc[-10:]

            elapsed = max(time.time() - started, 0.01)
            with self._lock:
                self._state.update({
                    "scanned_dirs": scanned_dirs,
                    "scanned_files": scanned_files,
                    "matched_3d": len(candidates),
                    "indexed_new": indexed_new,
                    "updated": updated,
                    "skipped_unchanged": skipped_unchanged,
                    "errors_count": errors_count,
                    "files_per_sec": round(scanned_files / elapsed, 1),
                    "current_path": path_str,
                    "format_counts": dict(fmt_counts),
                    "recent_discoveries": list(recent_disc),
                })

        self.db.recompute_duplicates()
        finished = time.time()
        final_status = "cancelled" if self._cancel_event.is_set() else "completed"
        self.db.record_scan_history(paths, started, finished, len(candidates), indexed_new, skipped_unchanged, final_status)

        with self._lock:
            self._state.update({
                "status": final_status,
                "finished_at": finished,
                "scanned_dirs": scanned_dirs,
                "scanned_files": scanned_files,
                "matched_3d": len(candidates),
                "indexed_new": indexed_new,
                "updated": updated,
                "skipped_unchanged": skipped_unchanged,
                "errors_count": errors_count,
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
        src = Path(m["path"])
        if not src.is_file():
            continue
        theme_dir = _sanitize_folder_name(m["theme"])
        proj_dir = _sanitize_folder_name(m["project_name"])
        dest_dir = target / theme_dir / proj_dir
        dest_file = dest_dir / src.name
        suffix_idx = 2
        while str(dest_file).lower() in used_dests or (not dry_run and dest_file.exists()):
            dest_file = dest_dir / f"{src.stem}_{suffix_idx}{src.suffix}"
            suffix_idx += 1
        used_dests.add(str(dest_file).lower())
        sz = int(m["size_bytes"])
        total_bytes += sz

        if not dry_run:
            dest_dir.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest_file)
            copied_count += 1

        planned.append({
            "model_id": int(m["id"]),
            "filename": m["filename"],
            "source_path": str(src),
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
