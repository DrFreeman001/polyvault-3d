"""Background folder watch manager using fast shallow + 1-level os.scandir snapshots."""

from __future__ import annotations

import os
import threading
from collections.abc import Callable, Iterable
from pathlib import Path

from backend.scanner import DEFAULT_EXCLUDED_DIRS


class FolderWatchManager:
    """Monitors watched folders for changes and triggers incremental rescans when idle."""

    def __init__(
        self,
        get_folders_fn: Callable[[], Iterable[str | Path]],
        on_folder_changed_fn: Callable[[str], None],
        is_busy_fn: Callable[[], bool],
        poll_sleep: float = 2.0,
    ) -> None:
        self._get_folders_fn = get_folders_fn
        self._on_folder_changed_fn = on_folder_changed_fn
        self._is_busy_fn = is_busy_fn
        self._poll_sleep = float(poll_sleep)
        self._snapshots: dict[str, tuple[int, int]] = {}
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None

    @staticmethod
    def _compute_snapshot(folder: Path) -> tuple[int, int]:
        """Compute a fast (entry_count, max_mtime_ns) fingerprint across depth 0 and 1."""
        if not folder.is_dir():
            return (0, 0)

        count = 0
        max_mtime_ns = 0
        try:
            max_mtime_ns = folder.stat().st_mtime_ns
            with os.scandir(folder) as it:
                for entry in it:
                    if entry.name.lower() in DEFAULT_EXCLUDED_DIRS:
                        continue
                    count += 1
                    try:
                        st = entry.stat(follow_symlinks=False)
                        if st.st_mtime_ns > max_mtime_ns:
                            max_mtime_ns = st.st_mtime_ns
                    except OSError:
                        pass

                    if entry.is_dir(follow_symlinks=False):
                        try:
                            with os.scandir(entry.path) as sub_it:
                                for sub_entry in sub_it:
                                    if sub_entry.name.lower() in DEFAULT_EXCLUDED_DIRS:
                                        continue
                                    count += 1
                                    try:
                                        sub_st = sub_entry.stat(follow_symlinks=False)
                                        if sub_st.st_mtime_ns > max_mtime_ns:
                                            max_mtime_ns = sub_st.st_mtime_ns
                                    except OSError:
                                        pass
                        except OSError:
                            pass
        except OSError:
            return (0, 0)

        return (count, max_mtime_ns)

    def check_once(self) -> list[str]:
        """Check all watched folders once, firing callbacks for changed folders when not busy."""
        folders = [str(f) for f in self._get_folders_fn()]
        active_keys = set(folders)
        for stale in list(self._snapshots.keys()):
            if stale not in active_keys:
                self._snapshots.pop(stale, None)

        triggered: list[str] = []
        for folder_str in folders:
            snap = self._compute_snapshot(Path(folder_str))
            if folder_str not in self._snapshots:
                self._snapshots[folder_str] = snap
                continue

            if snap != self._snapshots[folder_str] and not self._is_busy_fn():
                self._snapshots[folder_str] = snap
                self._on_folder_changed_fn(folder_str)
                triggered.append(folder_str)

        return triggered

    def _run_loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                self.check_once()
            except Exception:
                pass
            self._stop_event.wait(self._poll_sleep)

    def start(self) -> None:
        """Start the background daemon watcher thread if not already running."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop,
            name="PolyVault-FolderWatcher",
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Signal the watcher thread to stop and wait briefly for exit."""
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            self._thread = None
