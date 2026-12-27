"""Unit & integration tests for PolyVault 3D v2.5.2 Turbo Phase 3 Archive-CRC & Streaming-ZIP Dedup."""

from __future__ import annotations

import hashlib
import json
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
import zlib
from pathlib import Path
from typing import Any

import pytest
import trimesh

import backend.scanner as scanner_mod
from backend.archive_vfs import (
    find_7z_executable,
    list_archive_3d_entries_with_crc,
    stream_zip_members_blake2b,
)
from backend.database import LibraryDatabase
from backend.formats import SUPPORTED_EXTENSIONS
from backend.scanner import ScanManager
from backend.server import create_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _box_stl_bytes(extents: tuple[float, float, float]) -> bytes:
    """Create a 12-triangle Binary STL (exact 84 + 50*12 = 684 bytes regardless of extents)."""
    raw = trimesh.creation.box(extents=extents).export(file_type="stl")
    assert isinstance(raw, bytes)
    assert len(raw) == 84 + 50 * 12
    return raw


def _create_solid_7z(exe_7z: str, archive_path: Path, src_files: list[Path]) -> None:
    cmd = [exe_7z, "a", "-t7z", "-ms=on", "-y", str(archive_path), *[str(p) for p in src_files]]
    res = subprocess.run(cmd, capture_output=True, text=True, timeout=30, check=False)
    assert res.returncode == 0, f"7z failed ({res.returncode}): {res.stdout}\n{res.stderr}"
    assert archive_path.is_file()


def _http_req(
    base_url: str,
    path: str,
    *,
    method: str = "GET",
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, str], bytes]:
    hdrs = dict(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=hdrs, method=method)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


def _make_db_record(
    idx: int,
    *,
    path: str,
    size_bytes: int,
    content_hash: str | None = None,
    drive: str = "C:",
    storage_tier: str = "local",
    is_offline: int = 0,
    is_missing: int = 0,
    preview_glb_path: str = "",
) -> dict[str, Any]:
    fname = Path(path.split("::")[-1]).name
    return {
        "path": path,
        "drive": drive,
        "storage_tier": storage_tier,
        "filename": fname,
        "ext": ".stl",
        "family": "maker_mesh",
        "size_bytes": size_bytes,
        "mtime_ns": 1_700_000_000_000_000_000 + idx,
        "content_hash": content_hash,
        "theme": "Mécanique & Ingénierie CAO",
        "theme_color": "#f59e0b",
        "project_name": "V252_Test",
        "project_root": str(Path(path.split("::")[0]).parent),
        "vertex_count": 8,
        "face_count": 12,
        "body_count": 1,
        "is_watertight": True,
        "is_point_cloud": False,
        "dim_x": 20.0,
        "dim_y": 20.0,
        "dim_z": 20.0,
        "volume_cm3": 8.0,
        "area_cm2": 24.0,
        "can_render_3d": True,
        "thumb_path": "",
        "preview_glb_path": preview_glb_path,
        "extra_meta": {},
        "is_offline": is_offline,
        "is_missing": is_missing,
    }


def test_archive_crc_zip_and_solid_7z_and_streaming_zip_blake2b(tmp_path: Path) -> None:
    """list_archive_3d_entries_with_crc returns real CRC-32 for .zip & solid .7z; stream_zip_members_blake2b matches blake2b."""
    stl_a = _box_stl_bytes((10.0, 10.0, 10.0))
    stl_b = _box_stl_bytes((35.0, 14.0, 8.0))
    assert len(stl_a) == len(stl_b)
    crc_a = zlib.crc32(stl_a) & 0xFFFFFFFF
    crc_b = zlib.crc32(stl_b) & 0xFFFFFFFF
    assert crc_a != 0 and crc_b != 0 and crc_a != crc_b

    # 1. ZIP CRC-32 + in-memory streaming BLAKE2b
    zip_path = tmp_path / "parts.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("sub/box_a.stl", stl_a)
        zf.writestr("sub/box_b.stl", stl_b)
        zf.writestr("readme.txt", "ignored")

    zip_entries = list_archive_3d_entries_with_crc(zip_path, SUPPORTED_EXTENSIONS)
    zip_map = {name: (sz, crc) for name, sz, crc in zip_entries}
    assert set(zip_map.keys()) == {"sub/box_a.stl", "sub/box_b.stl"}
    assert zip_map["sub/box_a.stl"] == (len(stl_a), crc_a)
    assert zip_map["sub/box_b.stl"] == (len(stl_b), crc_b)

    expected_a = hashlib.blake2b(stl_a, digest_size=32).hexdigest()
    expected_b = hashlib.blake2b(stl_b, digest_size=32).hexdigest()
    streamed = stream_zip_members_blake2b(zip_path, [(101, "sub/box_a.stl"), (102, "sub/box_b.stl")])
    assert dict(streamed) == {101: expected_a, 102: expected_b}

    # Cancel event stops streaming early
    cancel_ev = threading.Event()
    cancel_ev.set()
    assert stream_zip_members_blake2b(zip_path, [(101, "sub/box_a.stl")], cancel_event=cancel_ev) == []

    # 2. Solid .7z (-ms=on) CRC-32 when 7z CLI is available
    exe_7z = find_7z_executable()
    if exe_7z:
        src_dir = tmp_path / "src_7z"
        src_dir.mkdir()
        fa = src_dir / "box_a.stl"
        fb = src_dir / "box_b.stl"
        fa.write_bytes(stl_a)
        fb.write_bytes(stl_b)

        sevenz_path = tmp_path / "solid_pack.7z"
        _create_solid_7z(exe_7z, sevenz_path, [fa, fb])

        sz_entries = list_archive_3d_entries_with_crc(sevenz_path, SUPPORTED_EXTENSIONS)
        sz_map = {Path(name).name: (sz, crc) for name, sz, crc in sz_entries}
        assert set(sz_map.keys()) == {"box_a.stl", "box_b.stl"}
        assert sz_map["box_a.stl"] == (len(stl_a), crc_a)
        assert sz_map["box_b.stl"] == (len(stl_b), crc_b)


def test_phase3_false_size_collision_elimination_zero_materialize(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distinct same-size Binary STLs in .zip and solid .7z are eliminated in Phase 3 with ZERO materialize_model_path calls."""
    root = tmp_path / "collisions"
    root.mkdir()

    stl_1 = _box_stl_bytes((10.0, 10.0, 10.0))
    stl_2 = _box_stl_bytes((22.0, 11.0, 7.0))
    stl_3 = _box_stl_bytes((33.0, 17.0, 9.0))
    stl_4 = _box_stl_bytes((44.0, 19.0, 13.0))
    assert len({len(stl_1), len(stl_2), len(stl_3), len(stl_4)}) == 1

    zip_path = root / "distinct_boxes.zip"
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("a/m1.stl", stl_1)
        zf.writestr("b/m2.stl", stl_2)

    expected_count = 2
    exe_7z = find_7z_executable()
    if exe_7z:
        stage = tmp_path / "stage_7z"
        stage.mkdir()
        f3 = stage / "m3.stl"
        f4 = stage / "m4.stl"
        f3.write_bytes(stl_3)
        f4.write_bytes(stl_4)
        _create_solid_7z(exe_7z, root / "distinct_solid.7z", [f3, f4])
        expected_count = 4

    def _forbid_materialize(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"materialize_model_path must NOT be called during Phase 3: args={args}")

    monkeypatch.setattr(scanner_mod, "materialize_model_path", _forbid_materialize)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        st = scanner.scan_sync([str(root)], fast_catalog=True)
        assert st["status"] == "completed"
        assert st["indexed_new"] == expected_count
        assert st["dedup_groups_found"] == 0
        assert db.get_duplicates_summary()["total_groups"] == 0
    finally:
        scanner._thumb_stop.set()
        db.close()


def test_phase3_true_duplicates_cross_zip_disk_and_dedup_only(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Phase 3 detects .zip<->.zip and .zip<->disk duplicates without materialize_model_path, including standalone dedup_only=True."""
    root = tmp_path / "true_dups"
    root.mkdir()

    dup_stl = _box_stl_bytes((24.0, 18.0, 12.0))
    unique_same_size = _box_stl_bytes((60.0, 15.0, 5.0))
    assert len(dup_stl) == len(unique_same_size)
    expected_digest = hashlib.blake2b(dup_stl, digest_size=32).hexdigest()

    (root / "disk_copy.stl").write_bytes(dup_stl)
    with zipfile.ZipFile(root / "pack_one.zip", "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("set1/zip_copy_a.stl", dup_stl)
        zf.writestr("set1/distinct_same_size.stl", unique_same_size)
    with zipfile.ZipFile(root / "pack_two.zip", "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("set2/zip_copy_b.stl", dup_stl)

    def _forbid_materialize(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"materialize_model_path must NOT be called: args={args}")

    monkeypatch.setattr(scanner_mod, "materialize_model_path", _forbid_materialize)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        # 1. Full fast_catalog scan detects cross-namespace duplicates without materialize_model_path
        st1 = scanner.scan_sync([str(root)], fast_catalog=True)
        assert st1["status"] == "completed"
        assert st1["indexed_new"] == 4
        assert st1["dedup_groups_found"] == 1

        summary1 = db.get_duplicates_summary()
        assert summary1["total_groups"] == 1
        grp_items = summary1["groups"][0]["items"]
        assert len(grp_items) == 3
        assert {Path(it["path"].split("::")[-1]).name for it in grp_items} == {
            "disk_copy.stl",
            "zip_copy_a.stl",
            "zip_copy_b.stl",
        }
        assert all(it["content_hash"] == expected_digest for it in grp_items)

        # 2. Reset hashes & run standalone Phase 3 dedup_only=True
        with db._lock:
            db._conn.execute("UPDATE models SET content_hash = NULL, duplicate_group = NULL")
            db._conn.commit()
            db._invalidate_caches()

        st2 = scanner.scan_sync([], dedup_only=True)
        assert st2["status"] == "completed"
        assert st2["dedup_only"] is True
        assert st2["dedup_total"] >= 4
        assert st2["dedup_processed"] >= 1
        assert st2["dedup_groups_found"] == 1

        summary2 = db.get_duplicates_summary()
        assert summary2["total_groups"] == 1
        assert len(summary2["groups"][0]["items"]) == 3
    finally:
        scanner._thumb_stop.set()
        db.close()


def test_fast_catalog_giant_solid_7z_protection_and_thumb_worker_autoheal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """fast_catalog=True defers giant .7z without thumb_pending=1, and _thumb_worker_loop auto-heals legacy rows with 0 extraction."""
    exe_7z = find_7z_executable()
    if not exe_7z:
        pytest.skip("7z executable not available on this host")

    root = tmp_path / "giant_7z_lib"
    root.mkdir()
    src = tmp_path / "giant_src"
    src.mkdir()
    f1 = src / "part_alpha.stl"
    f2 = src / "part_beta.stl"
    f1.write_bytes(_box_stl_bytes((12.0, 12.0, 12.0)))
    f2.write_bytes(_box_stl_bytes((28.0, 14.0, 9.0)))

    giant_7z = root / "giant_solid.7z"
    _create_solid_7z(exe_7z, giant_7z, [f1, f2])
    assert giant_7z.stat().st_size > 100

    # Treat any >100 byte solid archive as giant
    monkeypatch.setattr(scanner_mod, "_MAX_EAGER_SOLID_ARCHIVE_BYTES", 100)

    def _forbid_extract(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError(f"7z extraction must NOT be called for giant solid archive: {args}")

    monkeypatch.setattr(scanner_mod, "materialize_model_path", _forbid_extract)
    monkeypatch.setattr(scanner_mod, "batch_extract_archive_members", _forbid_extract)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        st = scanner.scan_sync([str(root)], fast_catalog=True)
        assert st["status"] == "completed"
        assert st["indexed_new"] == 2
        assert db.count_pending_thumbnails() == 0

        items = db.query_models({"limit": 10})["items"]
        assert len(items) == 2
        for it in items:
            assert int(it.get("thumb_pending", 0)) == 0
            assert it.get("extra_meta", {}).get("large_archive_deferred") is True
            assert it.get("thumb_path") and Path(it["thumb_path"]).is_file()

        # Simulate a legacy pre-v2.5.2 database row with thumb_pending=1 on the giant .7z
        target_id = int(items[0]["id"])
        with db._lock:
            db._conn.execute(
                "UPDATE models SET thumb_pending = 1, thumb_path = '', extra_meta_json = '{}' WHERE id = ?",
                (target_id,),
            )
            db._conn.commit()
            db._invalidate_caches()
        assert db.count_pending_thumbnails() == 1

        # Wake _thumb_worker_loop and verify it auto-heals with 0 extraction calls
        scanner._thumb_wake.set()
        deadline = time.monotonic() + 8.0
        while time.monotonic() < deadline and db.count_pending_thumbnails() > 0:
            time.sleep(0.05)

        assert db.count_pending_thumbnails() == 0
        healed = db.get_model(target_id)
        assert healed is not None
        assert int(healed.get("thumb_pending", 0)) == 0
        assert healed.get("extra_meta", {}).get("large_archive_deferred") is True
        assert healed.get("thumb_path") and Path(healed["thumb_path"]).is_file()
    finally:
        scanner._thumb_stop.set()
        scanner._thumb_wake.set()
        db.close()


def test_database_150k_scale_methods_and_v252_http_api(tmp_path: Path) -> None:
    """Verify differential recompute_duplicates, 0-stat get_duplicates_summary, reconcile_library_paths, and v2.5.2 HTTP APIs."""
    # Part 1: LibraryDatabase 150k scale methods
    db_dir = tmp_path / "db_unit"
    db_dir.mkdir()
    db = LibraryDatabase(db_dir / "scale.db")
    try:
        # 3 exact duplicate groups (none of these paths exist on disk -> proves 0-stat get_duplicates_summary)
        h1 = "a" * 64
        h2 = "b" * 64
        h3 = "c" * 64
        records = [
            _make_db_record(1, path=r"C:\fake_lib\g1_local.stl", size_bytes=1000, content_hash=h1),
            _make_db_record(2, path=r"C:\fake_lib\pack.zip::g1_arch.stl", size_bytes=1000, content_hash=h1),
            _make_db_record(3, path=r"C:\fake_lib\g2_a.stl", size_bytes=2000, content_hash=h2),
            _make_db_record(4, path=r"C:\fake_lib\g2_b.stl", size_bytes=2000, content_hash=h2),
            _make_db_record(5, path=r"C:\fake_lib\g3_a.stl", size_bytes=3000, content_hash=h3),
            _make_db_record(6, path=r"C:\fake_lib\g3_b.stl", size_bytes=3000, content_hash=h3),
            _make_db_record(7, path=r"C:\fake_lib\unique.stl", size_bytes=4000, content_hash="d" * 64),
        ]
        db.upsert_models_batch([(rec, None) for rec in records])

        assert db.recompute_duplicates() == 6

        # Truncated summary keeps accurate total_wasted_bytes across ALL 3 groups (1000 + 2000 + 3000)
        trunc = db.get_duplicates_summary(limit_groups=2)
        assert trunc["total_groups"] == 3
        assert trunc["shown_groups"] == 2
        assert trunc["truncated_groups"] is True
        assert len(trunc["groups"]) == 2
        assert trunc["total_wasted_bytes"] == 6000

        # Archive entries have can_quarantine == False; online disk entries have can_quarantine == True
        full = db.get_duplicates_summary(limit_groups=10)
        by_path = {it["path"]: it for grp in full["groups"] for it in grp["items"]}
        assert by_path[r"C:\fake_lib\pack.zip::g1_arch.stl"]["can_quarantine"] is False
        assert by_path[r"C:\fake_lib\g1_local.stl"]["can_quarantine"] is True

        # Differential recompute_duplicates clears only stale group when one member becomes missing
        with db._lock:
            db._conn.execute("UPDATE models SET is_missing = 1 WHERE path = ?", (r"C:\fake_lib\g3_b.stl",))
            db._conn.commit()
            db._invalidate_caches()
        assert db.recompute_duplicates() == 4
        with db._lock:
            row_g3a = db._conn.execute(
                "SELECT duplicate_group FROM models WHERE path = ?", (r"C:\fake_lib\g3_a.stl",)
            ).fetchone()
            row_g1 = db._conn.execute(
                "SELECT duplicate_group FROM models WHERE path = ?", (r"C:\fake_lib\g1_local.stl",)
            ).fetchone()
        assert row_g3a is not None and row_g3a[0] is None
        assert row_g1 is not None and row_g1[0] == h1

        # Directory-cached reconcile_library_paths
        real_dir = tmp_path / "real_lib"
        real_dir.mkdir()
        present_stl = real_dir / "present.stl"
        present_stl.write_bytes(_box_stl_bytes((10.0, 10.0, 10.0)))
        present_zip = real_dir / "bundle.zip"
        with zipfile.ZipFile(present_zip, "w") as zf:
            zf.writestr("inner.stl", _box_stl_bytes((15.0, 15.0, 15.0)))
        missing_stl = real_dir / "deleted.stl"

        db2 = LibraryDatabase(db_dir / "reconcile.db")
        try:
            db2.upsert_models_batch([
                (_make_db_record(10, path=str(present_stl), size_bytes=684), None),
                (_make_db_record(11, path=f"{present_zip}::inner.stl", size_bytes=684), None),
                (_make_db_record(12, path=str(missing_stl), size_bytes=684), None),
            ])
            db2.reconcile_library_paths()
            with db2._lock:
                states = {
                    str(r["path"]): int(r["is_missing"])
                    for r in db2._conn.execute("SELECT path, is_missing FROM models").fetchall()
                }
            assert states[str(present_stl)] == 0
            assert states[f"{present_zip}::inner.stl"] == 0
            assert states[str(missing_stl)] == 1
        finally:
            db2.close()
    finally:
        db.close()

    # Part 2: HTTP API endpoints (cache-stats, purge-preview-cache, scan/start with dedup_only=True)
    srv_models = tmp_path / "srv_models"
    srv_models.mkdir()
    dup_bytes = _box_stl_bytes((20.0, 20.0, 20.0))
    (srv_models / "a.stl").write_bytes(dup_bytes)
    (srv_models / "b.stl").write_bytes(dup_bytes)

    srv_data = tmp_path / "srv_data"
    srv = create_server("127.0.0.1", 0, data_dir=srv_data, frontend_dir=PROJECT_ROOT / "frontend")
    srv.scanner.scan_sync([str(srv_models)])
    port = int(srv.server_address[1])
    base_url = f"http://127.0.0.1:{port}"
    token = srv.api_token

    # Seed preview cache files (.glb + .pc.json) and a preview_glb_path DB reference
    glb_dummy = srv.scanner.cache_dir / "dummy_preview.glb"
    pc_dummy = srv.scanner.cache_dir / "dummy_cloud.pc.json"
    glb_dummy.write_bytes(b"glTF" + b"\x00" * 512)
    pc_dummy.write_text('{"points": []}', encoding="utf-8")
    with srv.db._lock:
        srv.db._conn.execute("UPDATE models SET preview_glb_path = ?", (str(glb_dummy),))
        srv.db._conn.commit()
        srv.db._invalidate_caches()

    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # GET /api/system/cache-stats
        st_code, _, raw = _http_req(base_url, "/api/system/cache-stats")
        assert st_code == 200
        stats = json.loads(raw)
        assert stats["ok"] is True
        assert stats["preview_cache_files"] >= 2
        assert stats["preview_cache_bytes"] >= 516
        assert stats["thumbnails_files"] >= 1
        assert stats["db_size_bytes"] > 0

        # POST /api/system/purge-preview-cache
        st_code, _, raw = _http_req(
            base_url,
            "/api/system/purge-preview-cache",
            method="POST",
            body={},
            headers={"X-PolyVault-Token": token},
        )
        assert st_code == 200
        purged = json.loads(raw)
        assert purged["ok"] is True
        assert purged["deleted_files"] >= 2
        assert purged["freed_bytes"] >= 516
        assert not glb_dummy.exists()
        assert not pc_dummy.exists()

        with srv.db._lock:
            remaining_glb = srv.db._conn.execute(
                "SELECT COUNT(*) FROM models WHERE preview_glb_path != ''"
            ).fetchone()[0]
        assert int(remaining_glb) == 0

        # POST /api/scan/start with {"dedup_only": True} (no paths required)
        with srv.db._lock:
            srv.db._conn.execute("UPDATE models SET content_hash = NULL, duplicate_group = NULL")
            srv.db._conn.commit()
            srv.db._invalidate_caches()

        st_code, _, raw = _http_req(
            base_url,
            "/api/scan/start",
            method="POST",
            body={"dedup_only": True},
            headers={"X-PolyVault-Token": token},
        )
        assert st_code == 200
        start_resp = json.loads(raw)
        assert start_resp.get("status") in ("scanning", "completed")

        deadline = time.monotonic() + 10.0
        final_st: dict[str, Any] = {}
        while time.monotonic() < deadline:
            _, _, sraw = _http_req(base_url, "/api/scan/status")
            final_st = json.loads(sraw)
            if final_st.get("status") in ("completed", "cancelled", "error"):
                break
            time.sleep(0.05)

        assert final_st.get("status") == "completed"
        assert final_st.get("dedup_only") is True
        assert int(final_st.get("dedup_groups_found", 0)) == 1
    finally:
        srv.scanner._thumb_stop.set()
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)
