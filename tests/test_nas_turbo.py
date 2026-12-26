"""Unit & integration tests for PolyVault 3D v2.4 NAS Turbo 3-Phase Scanner Pipeline."""

from __future__ import annotations

import hashlib
import time
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
import trimesh

import backend.scanner as scanner_mod
from backend.archive_vfs import list_archive_3d_entries_with_crc
from backend.database import LibraryDatabase
from backend.formats import SUPPORTED_EXTENSIONS
from backend.scanner import ScanManager


def _box_stl_bytes(extents: tuple[float, float, float] = (20.0, 20.0, 20.0)) -> bytes:
    raw = trimesh.creation.box(extents=extents).export(file_type="stl")
    assert isinstance(raw, bytes)
    return raw


def test_nas_zero_file_open_walk_and_deferred_coff_obj_rejection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 1 NAS walk must never call is_valid_3d_file; Phase 2 rejects COFF .obj silently."""
    nas_root = tmp_path / "nas_share"
    (nas_root / "sub").mkdir(parents=True)

    valid_stl = nas_root / "sub" / "bracket.stl"
    valid_stl.write_bytes(_box_stl_bytes((30.0, 20.0, 10.0)))

    # MSVC COFF x86 object file (.obj false positive)
    coff_obj = nas_root / "sub" / "msvc_object.obj"
    coff_obj.write_bytes(b"\x4c\x01\x00\x00" + b"\x00" * 128)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    db.set_storage_override(str(nas_root), "nas", "Synology SMB")
    scanner = ScanManager(db=db, data_dir=data_dir)

    orig_valid = scanner_mod.is_valid_3d_file
    calls_by_phase: list[tuple[str, str]] = []

    def spy_valid(p: Path) -> bool:
        calls_by_phase.append((str(scanner._state.get("phase")), str(p)))
        return orig_valid(p)

    monkeypatch.setattr(scanner_mod, "is_valid_3d_file", spy_valid)

    try:
        status = scanner.scan_sync([str(nas_root)])
        assert status["status"] == "completed"
        assert status["phase"] == "completed"
        assert status["phase_index"] == 3
        assert status["phase_total"] == 3
        assert status["matched_3d"] == 1
        assert status["indexed_new"] == 1
        assert status["errors_count"] == 0

        # Zero calls to is_valid_3d_file during Phase 1 walking!
        walk_calls = [c for c in calls_by_phase if c[0] == "walking"]
        index_calls = [c for c in calls_by_phase if c[0] == "indexing"]
        assert walk_calls == []
        assert len(index_calls) == 2

        # Only the valid STL is stored in SQLite; COFF .obj was silently rejected
        q = db.query_models({})
        assert q["total"] == 1
        assert q["items"][0]["filename"] == "bracket.stl"
    finally:
        scanner._thumb_stop.set()
        db.close()


def test_archive_crc_listing_and_zero_reopen_on_unchanged_zip_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """list_archive_3d_entries_with_crc reads central-directory CRC; unchanged zip does 0 re-opens."""
    nas_root = tmp_path / "nas_archives"
    nas_root.mkdir(parents=True)

    stl_a = _box_stl_bytes((15.0, 15.0, 15.0))
    stl_b = _box_stl_bytes((25.0, 10.0, 10.0))
    zip_path = nas_root / "kit_pack.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("parts/part_a.stl", stl_a)
        zf.writestr("parts/part_b.stl", stl_b)
        zf.writestr("readme.txt", "ignore me")

    entries = list_archive_3d_entries_with_crc(zip_path, SUPPORTED_EXTENSIONS)
    by_name = {name: (sz, crc) for name, sz, crc in entries}
    assert set(by_name.keys()) == {"parts/part_a.stl", "parts/part_b.stl"}
    assert by_name["parts/part_a.stl"] == (len(stl_a), zlib.crc32(stl_a) & 0xFFFFFFFF)
    assert by_name["parts/part_b.stl"] == (len(stl_b), zlib.crc32(stl_b) & 0xFFFFFFFF)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    db.set_storage_override(str(nas_root), "nas", "NAS Archive")
    scanner = ScanManager(db=db, data_dir=data_dir)

    orig_list_crc = scanner_mod.list_archive_3d_entries_with_crc
    list_calls = 0

    def spy_list_crc(archive_path: Path, supported_exts: Any, max_entry_bytes: int = 262_144_000) -> list[tuple[str, int, int]]:
        nonlocal list_calls
        list_calls += 1
        return orig_list_crc(archive_path, supported_exts, max_entry_bytes=max_entry_bytes)

    monkeypatch.setattr(scanner_mod, "list_archive_3d_entries_with_crc", spy_list_crc)

    try:
        st1 = scanner.scan_sync([str(nas_root)])
        assert st1["status"] == "completed"
        assert st1["indexed_new"] == 2
        assert list_calls == 1

        # Second scan: archive mtime & size unchanged -> 0 archive re-opens!
        st2 = scanner.scan_sync([str(nas_root)])
        assert st2["status"] == "completed"
        assert st2["skipped_unchanged"] == 2
        assert st2["indexed_new"] == 0
        assert list_calls == 1
    finally:
        scanner._thumb_stop.set()
        db.close()


def test_single_pass_smb_read_and_per_root_storage_tier_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """NAS files <= 64 MB are streamed once with on-the-fly BLAKE2b-256; storage tier is cached per root."""
    nas_root = tmp_path / "smb_models"
    nas_root.mkdir(parents=True)

    raw_bytes = _box_stl_bytes((40.0, 20.0, 15.0))
    expected_hash = hashlib.blake2b(raw_bytes, digest_size=32).hexdigest()
    for i in range(5):
        (nas_root / f"part_{i}.stl").write_bytes(raw_bytes)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    db.set_storage_override(str(nas_root), "nas", "SMB NAS")
    scanner = ScanManager(db=db, data_dir=data_dir)

    orig_stream = scanner_mod._stream_copy_and_hash
    orig_full_hash = scanner_mod._compute_file_blake2b_full
    orig_detect = scanner_mod.detect_storage_info

    stream_calls = 0
    full_hash_calls = 0
    detect_calls = 0

    def spy_stream(src: Path, dst: Path, cancel_event: Any = None) -> str | None:
        nonlocal stream_calls
        stream_calls += 1
        return orig_stream(src, dst, cancel_event=cancel_event)

    def spy_full_hash(p: Path, cancel_event: Any = None) -> str | None:
        nonlocal full_hash_calls
        full_hash_calls += 1
        return orig_full_hash(p, cancel_event=cancel_event)

    def spy_detect(path_str: str, overrides: Any = None) -> dict[str, str]:
        nonlocal detect_calls
        detect_calls += 1
        return orig_detect(path_str, overrides=overrides)

    monkeypatch.setattr(scanner_mod, "_stream_copy_and_hash", spy_stream)
    monkeypatch.setattr(scanner_mod, "_compute_file_blake2b_full", spy_full_hash)
    monkeypatch.setattr(scanner_mod, "detect_storage_info", spy_detect)

    try:
        status = scanner.scan_sync([str(nas_root)])
        assert status["status"] == "completed"
        assert status["indexed_new"] == 5

        # Each of the 5 NAS files was streamed once with on-the-fly BLAKE2b-256 (0 separate full hash passes!)
        assert stream_calls == 5
        assert full_hash_calls == 0

        # detect_storage_info called only at root init/scan level, NOT per file (5 files -> <= 2 calls)
        assert detect_calls <= 2

        # All 5 models carry exact BLAKE2b-256 hash and are grouped as duplicates in Phase 3
        q = db.query_models({})
        assert q["total"] == 5
        for item in q["items"]:
            assert item["content_hash"] == expected_hash
            assert item["storage_tier"] == "nas"
        dups = db.get_duplicates_summary()
        assert dups["total_groups"] == 1
        assert dups["groups"][0]["count"] == 5
    finally:
        scanner._thumb_stop.set()
        db.close()


def test_scan_pause_resume_and_cancel_from_paused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """pause() suspends scan, resume() continues, and cancel() aborts a paused scan instantly."""
    root = tmp_path / "pause_test"
    root.mkdir(parents=True)
    raw = _box_stl_bytes((12.0, 12.0, 12.0))
    for i in range(16):
        (root / f"model_{i:02d}.stl").write_bytes(raw)

    orig_parse = scanner_mod.parse_3d_file

    def slow_parse(p: Path, cache_glb_path: Path | None = None) -> Any:
        time.sleep(0.06)
        return orig_parse(p, cache_glb_path=cache_glb_path)

    monkeypatch.setattr(scanner_mod, "parse_3d_file", slow_parse)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    scanner = ScanManager(db=db, data_dir=data_dir)

    try:
        scanner.start_scan([str(root)])
        deadline = time.time() + 3.0
        while time.time() < deadline and scanner.get_status()["phase"] != "indexing":
            time.sleep(0.01)

        paused_snap = scanner.pause()
        assert paused_snap["status"] == "paused"
        assert paused_snap["phase"] == "paused"
        assert paused_snap["paused"] is True

        resumed_snap = scanner.resume()
        assert resumed_snap["status"] == "scanning"
        assert resumed_snap["paused"] is False

        time.sleep(0.08)
        scanner.pause()
        assert scanner.get_status()["status"] == "paused"

        t0 = time.time()
        scanner.cancel()
        cancel_deadline = time.time() + 1.5
        while time.time() < cancel_deadline and scanner.get_status()["status"] != "cancelled":
            time.sleep(0.02)

        final_snap = scanner.get_status()
        assert final_snap["status"] == "cancelled"
        assert final_snap["phase"] == "cancelled"
        assert final_snap["paused"] is False
        assert (time.time() - t0) < 1.5
    finally:
        if scanner._thread is not None and scanner._thread.is_alive():
            scanner._thread.join(timeout=2.0)
        scanner._thumb_stop.set()
        db.close()


def test_fast_catalog_mode_and_lazy_thumbnail_completion(tmp_path: Path) -> None:
    """fast_catalog=True indexes metadata immediately and background worker completes thumbnails."""
    nas_root = tmp_path / "fast_nas"
    nas_root.mkdir(parents=True)
    for i in range(3):
        (nas_root / f"gear_{i}.stl").write_bytes(_box_stl_bytes((22.0 + i * 5.0, 18.0, 8.0)))

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    db.set_storage_override(str(nas_root), "nas", "Fast NAS")
    scanner = ScanManager(db=db, data_dir=data_dir)

    try:
        st = scanner.scan_sync([str(nas_root)], fast_catalog=True)
        assert st["status"] == "completed"
        assert st["fast_catalog"] is True
        assert st["indexed_new"] == 3
        assert st["matched_3d"] == 3

        models = db.query_models({})["items"]
        assert len(models) == 3
        prio_res = scanner.prioritize_thumbnails([models[0]["id"]])
        assert prio_res["ok"] is True
        assert prio_res["prioritized"] == 1

        # Wait for background lazy-thumbnail daemon worker to render thumbnails & geometry
        deadline = time.time() + 8.0
        while time.time() < deadline:
            refreshed = db.query_models({})["items"]
            if all(m["thumb_path"] and Path(m["thumb_path"]).is_file() and m["dim_x"] > 0 for m in refreshed):
                break
            time.sleep(0.05)

        final_models = db.query_models({})["items"]
        assert len(final_models) == 3
        for m in final_models:
            assert m["thumb_path"] and Path(m["thumb_path"]).is_file()
            assert m["dim_x"] > 0
            assert m["face_count"] > 0
        assert scanner.get_status()["thumb_queue_pending"] == 0
    finally:
        scanner._thumb_stop.set()
        scanner._thumb_wake.set()
        if scanner._thumb_thread is not None and scanner._thumb_thread.is_alive():
            scanner._thumb_thread.join(timeout=2.0)
        db.close()
