"""Background deep folder watch manager (depth 0..16 + Win32 subtree notifications + SMB-safe throttling)."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from backend.scanner import DEFAULT_EXCLUDED_DIRS

_WIN_NOTIFY_MASK = 0x0000001B  # FILE_NAME | DIR_NAME | SIZE | LAST_WRITE
_INVALID_HANDLE_VALUE = -1


class FolderWatchManager:
    """Monitors watched folders recursively (depth 0..16) and triggers targeted incremental rescans when idle."""

    def __init__(
        self,
        get_folders_fn: Callable[[], Iterable[str | Path]],
        on_folder_changed_fn: Callable[[str], None],
        is_busy_fn: Callable[[], bool],
        poll_sleep: float = 2.0,
        max_depth: int = 16,
        max_entries: int = 150_000,
        target_subtrees: bool = False,
    ) -> None:
        self._get_folders_fn = get_folders_fn
        self._on_folder_changed_fn = on_folder_changed_fn
        self._is_busy_fn = is_busy_fn
        self._poll_sleep = float(poll_sleep)
        self._max_depth = max(1, int(max_depth))
        self._max_entries = max(1000, int(max_entries))
        self._target_subtrees = bool(target_subtrees)
        self._snapshots: dict[str, tuple[tuple[int, int, int], dict[str, tuple[int, int, int]]]] = {}
        self._win_handles: dict[str, int] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _compute_snapshot(
        folder: Path,
        *,
        max_depth: int = 16,
        max_entries: int = 150_000,
    ) -> tuple[int, int, int]:
        """Compute a deep recursive (entry_count, max_mtime_ns, rolling_hash) fingerprint across depth 0..max_depth."""
        agg, _ = FolderWatchManager._compute_deep_snapshot(
            folder,
            max_depth=max_depth,
            max_entries=max_entries,
        )
        return agg

    @staticmethod
    def _compute_deep_snapshot(
        folder: Path,
        *,
        max_depth: int = 16,
        max_entries: int = 150_000,
    ) -> tuple[tuple[int, int, int], dict[str, tuple[int, int, int]]]:
        """Compute recursive aggregate + per-top-child subtree fingerprints for targeted rescanning."""
        if not folder.is_dir():
            return ((0, 0, 0), {})

        root_count = 0
        root_max_mtime = 0
        root_hash = 0
        subtree_stats: dict[str, list[int]] = {}  # top_child_path -> [count, max_mtime, hash]

        try:
            root_max_mtime = int(folder.stat().st_mtime_ns)
        except OSError:
            return ((0, 0, 0), {})

        stack: list[tuple[str, int, str]] = [(str(folder), 0, "")]
        while stack and root_count < max_entries:
            cur_dir, depth, top_child = stack.pop()
            try:
                with os.scandir(cur_dir) as it:
                    for entry in it:
                        if root_count >= max_entries:
                            break
                        if entry.name.lower() in DEFAULT_EXCLUDED_DIRS:
                            continue
                        try:
                            st = entry.stat(follow_symlinks=False)
                            mtime = int(st.st_mtime_ns)
                            size = int(st.st_size)
                            is_dir = entry.is_dir(follow_symlinks=False)
                        except OSError:
                            continue

                        root_count += 1
                        if mtime > root_max_mtime:
                            root_max_mtime = mtime
                        item_sig = hash((entry.path, size, mtime, is_dir)) & 0xFFFFFFFFFFFFFFFF
                        root_hash ^= item_sig

                        branch_key = top_child
                        if depth == 0 and is_dir:
                            branch_key = entry.path
                        if branch_key:
                            b = subtree_stats.get(branch_key)
                            if b is None:
                                subtree_stats[branch_key] = [1, mtime, item_sig]
                            else:
                                b[0] += 1
                                if mtime > b[1]:
                                    b[1] = mtime
                                b[2] ^= item_sig

                        if is_dir and depth < max_depth:
                            stack.append((entry.path, depth + 1, branch_key))
            except OSError:
                continue

        subtrees_frozen = {k: (v[0], v[1], v[2]) for k, v in subtree_stats.items()}
        return ((root_count, root_max_mtime, root_hash), subtrees_frozen)

    def _ensure_win_handle(self, folder_str: str) -> bool:
        """Optionally create a Win32 subtree change-notification handle on local drives; returns True if signalled."""
        if os.name != "nt":
            return True
        if folder_str.startswith("\\\\") or folder_str.startswith("//"):
            # On UNC/SMB shares, rely on deep scandir snapshot to avoid dropped SMB change notifications.
            return True
        try:
            import ctypes

            kernel32 = ctypes.windll.kernel32
            h = self._win_handles.get(folder_str)
            if h is None:
                kernel32.FindFirstChangeNotificationW.restype = ctypes.c_void_p
                raw_h = kernel32.FindFirstChangeNotificationW(
                    ctypes.c_wchar_p(folder_str),
                    True,
                    _WIN_NOTIFY_MASK,
                )
                if raw_h and int(raw_h) != _INVALID_HANDLE_VALUE and int(raw_h) != 0xFFFFFFFFFFFFFFFF:
                    self._win_handles[folder_str] = int(raw_h)
                    return True
                return True
            wait_res = int(kernel32.WaitForSingleObject(ctypes.c_void_p(h), 0))
            if wait_res == 0:  # WAIT_OBJECT_0
                kernel32.FindNextChangeNotification(ctypes.c_void_p(h))
                return True
            return False
        except Exception:
            return True

    def _close_win_handle(self, folder_str: str) -> None:
        h = self._win_handles.pop(folder_str, None)
        if h is not None and os.name == "nt":
            try:
                import ctypes

                ctypes.windll.kernel32.FindCloseChangeNotification(ctypes.c_void_p(h))
            except Exception:
                pass

    def _close_all_win_handles(self) -> None:
        for key in list(self._win_handles.keys()):
            self._close_win_handle(key)

    def check_once(self) -> list[str]:
        """Check all watched folders once, firing targeted callbacks for changed subtrees when not busy."""
        folders = [str(f) for f in self._get_folders_fn()]
        active_keys = set(folders)
        for stale in list(self._snapshots.keys()):
            if stale not in active_keys:
                self._snapshots.pop(stale, None)
                self._close_win_handle(stale)

        changed_targets: list[str] = []
        for folder_str in folders:
            folder = Path(folder_str)
            if not folder.is_dir():
                continue

            prev = self._snapshots.get(folder_str)
            # Fast Win32 check: if already baseline-snapshotted and Win32 handle is silent, still verify periodically
            if prev is not None and not self._ensure_win_handle(folder_str):
                # Still do snapshot check so direct mtime updates in unit tests or remote mounts are never missed
                pass
            else:
                self._ensure_win_handle(folder_str)

            agg, subtrees = self._compute_deep_snapshot(
                folder,
                max_depth=self._max_depth,
                max_entries=self._max_entries,
            )

            if prev is None:
                self._snapshots[folder_str] = (agg, subtrees)
                continue

            prev_agg, prev_subtrees = prev
            if agg != prev_agg:
                if self._is_busy_fn():
                    continue
                self._snapshots[folder_str] = (agg, subtrees)
                # Identify specific changed top-level subtrees for fast targeted rescan
                changed_sub: list[str] = []
                all_sub_keys = set(subtrees.keys()) | set(prev_subtrees.keys())
                for sk in sorted(all_sub_keys):
                    if subtrees.get(sk) != prev_subtrees.get(sk) and Path(sk).is_dir():
                        changed_sub.append(sk)

                # If root-level files changed or multiple/deleted subtrees, scan the watched root
                root_direct_changed = (not self._target_subtrees) or len(changed_sub) == 0 or len(changed_sub) > 3
                scan_targets = [folder_str] if root_direct_changed else changed_sub
                changed_targets.append(folder_str)
                for tgt in scan_targets:
                    try:
                        self._on_folder_changed_fn(tgt)
                    except Exception:
                        pass

        return changed_targets

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="PolyVaultFolderWatcher", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=3.0)
        self._close_all_win_handles()

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_once()
            except Exception:
                pass
            self._stop_event.wait(self._poll_sleep)
