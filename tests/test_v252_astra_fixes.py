"""Regression tests for v2.5.2 Astra P0/P1 backend reliability & correctness fixes."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any
from unittest.mock import patch

import numpy as np
import pytest
import trimesh

from backend.classifier import BUILTIN_THEMES, THEME_COLORS, THEME_MAP
from backend.database import LibraryDatabase
from backend.draco_engine import DracoBatchManager, DracoEncodeSettings
from backend.mesh_doctor import _extract_trimesh, _unique_repaired_path
from backend.parsers import (
    ParsedModel,
    _finalize_point_cloud_metrics,
    _finalize_scene_metrics,
    parse_3d_file,
)
from backend.scanner import detect_storage_info
from backend.server import _sanitize_json_value, create_server


def _make_record(
    path: str,
    *,
    size_bytes: int = 1024,
    mtime_ns: int = 1_700_000_000_000_000_000,
    content_hash: str | None = None,
    thumb_pending: int = 0,
    extra_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    p = Path(path)
    return {
        "path": str(p),
        "drive": p.drive.upper() if p.drive else "C:",
        "storage_tier": "local",
        "filename": p.name,
        "ext": p.suffix.lower() or ".stl",
        "family": "mesh_3d",
        "size_bytes": size_bytes,
        "mtime_ns": mtime_ns,
        "content_hash": content_hash,
        "theme": "À classer / Divers",
        "theme_color": "#64748b",
        "project_name": "TestProj",
        "project_root": str(p.parent),
        "vertex_count": 8,
        "face_count": 12,
        "body_count": 1,
        "is_watertight": True,
        "is_point_cloud": False,
        "dim_x": 10.0,
        "dim_y": 10.0,
        "dim_z": 10.0,
        "volume_cm3": 1.0,
        "area_cm2": 6.0,
        "can_render_3d": True,
        "thumb_path": "",
        "preview_glb_path": "",
        "thumb_pending": thumb_pending,
        "extra_meta": extra_meta or {},
    }


def test_p0_2_stale_hash_invalidated_on_modify_and_quarantine_revalidates(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "p0_2.db")
    try:
        f1 = tmp_path / "part_a.stl"
        f2 = tmp_path / "part_b.stl"
        raw = trimesh.creation.box(extents=[10, 10, 10]).export(file_type="stl")
        f1.write_bytes(raw)
        f2.write_bytes(raw)
        st1, st2 = f1.stat(), f2.stat()

        import hashlib
        digest = hashlib.blake2b(raw, digest_size=32).hexdigest()

        id1 = db.upsert_model(_make_record(str(f1), size_bytes=st1.st_size, mtime_ns=st1.st_mtime_ns, content_hash=digest))
        id2 = db.upsert_model(_make_record(str(f2), size_bytes=st2.st_size, mtime_ns=st2.st_mtime_ns, content_hash=digest))
        assert db.recompute_duplicates() == 2

        # Re-upsert with identical size/mtime and content_hash=None -> preserves hash & duplicate_group
        db.upsert_model(_make_record(str(f1), size_bytes=st1.st_size, mtime_ns=st1.st_mtime_ns, content_hash=None))
        m1 = db.get_model(id1)
        assert m1 is not None
        assert m1["content_hash"] == digest
        assert m1["duplicate_group"] == digest

        # Re-upsert with modified size/mtime and content_hash=None -> MUST clear hash & duplicate_group
        db.upsert_model(_make_record(str(f1), size_bytes=st1.st_size + 50, mtime_ns=st1.st_mtime_ns + 1000, content_hash=None))
        m1_mod = db.get_model(id1)
        assert m1_mod is not None
        assert m1_mod["content_hash"] is None
        assert m1_mod["duplicate_group"] is None

        # Restore duplicate state in DB, then mutate f2 on disk without reindexing -> verify_duplicates=True blocks quarantine
        db.upsert_models_batch([
            (_make_record(str(f1), size_bytes=st1.st_size, mtime_ns=st1.st_mtime_ns, content_hash=digest), None),
        ])
        assert db.recompute_duplicates() == 2
        f2.write_bytes(raw + b"MODIFIED")
        q_res = db.quarantine_models([id2], tmp_path / "quarantine", verify_duplicates=True)
        assert q_res["quarantined"] == 0
        assert f2.is_file()
    finally:
        db.close()


def test_p0_3_quarantined_rows_excluded_from_relink_and_unique_dest(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "p0_3.db")
    try:
        src = tmp_path / "dup.stl"
        src.write_bytes(b"solid test\nendsolid test\n")
        st = src.stat()
        digest = "a" * 64

        qid = db.upsert_model(_make_record(str(src), size_bytes=st.st_size, mtime_ns=st.st_mtime_ns, content_hash=digest))
        qdir = tmp_path / "quarantine"
        qdir.mkdir()
        # Pre-create colliding destination filename in quarantine
        existing_q = qdir / f"{qid}_{src.name}"
        existing_q.write_bytes(b"keep-existing")

        res = db.quarantine_models([qid], qdir)
        assert res["quarantined"] == 1
        assert existing_q.read_bytes() == b"keep-existing"
        assert Path(res["items"][0]["to"]).name != existing_q.name

        # New file with identical size & hash must NOT consume the quarantined row
        new_path = tmp_path / "brand_new_copy.stl"
        new_id = db.upsert_model(_make_record(str(new_path), size_bytes=st.st_size, mtime_ns=st.st_mtime_ns + 5, content_hash=digest))
        assert new_id != qid
        q_list = db.list_quarantined_models()
        assert any(item["id"] == qid for item in q_list)

        # P0-C: Re-creating a file at the EXACT quarantined path must detach quarantined row & preserve restore metadata
        src.write_bytes(b"solid recreated\nendsolid recreated\n")
        st_new = src.stat()
        recreated_id = db.upsert_model(_make_record(str(src), size_bytes=st_new.st_size, mtime_ns=st_new.st_mtime_ns))
        assert recreated_id != qid
        q_list_after = db.list_quarantined_models()
        q_entry = next(item for item in q_list_after if item["id"] == qid)
        assert q_entry["original_path"] == str(src)
        assert q_entry["file_exists"] is True
        # Restoring quarantined row creates *_restored without clobbering recreated file
        rest_res = db.restore_quarantined_models([qid])
        assert rest_res["restored"] == 1
        assert Path(rest_res["items"][0]["to"]).name.startswith("dup_restored")
    finally:
        db.close()


def test_p0_5_batch_upsert_rollback_on_exception(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "p0_5.db")
    try:
        good_rec = _make_record(str(tmp_path / "good.stl"))
        bad_rec = _make_record(str(tmp_path / "bad.stl"))
        bad_rec["path"] = None  # Triggers NOT NULL constraint failure mid-batch

        with pytest.raises(Exception):
            db.upsert_models_batch([(good_rec, ["tag1"]), (bad_rec, None)])

        # Good record must NOT have been committed or left pending on shared connection
        with db._lock:
            cnt = db._conn.execute("SELECT COUNT(*) FROM models").fetchone()[0]
            fts_cnt = db._conn.execute("SELECT COUNT(*) FROM models_fts").fetchone()[0]
        assert cnt == 0
        assert fts_cnt == 0
    finally:
        db.close()


def test_p0_4_and_p1_13_draco_rollback_and_init_failure_resets_running(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "draco.db")
    try:
        stl_path = tmp_path / "cube.stl"
        stl_bytes = trimesh.creation.box(extents=[20, 20, 20]).export(file_type="stl")
        stl_path.write_bytes(stl_bytes)
        st = stl_path.stat()
        mid = db.upsert_model(_make_record(str(stl_path), size_bytes=st.st_size, mtime_ns=st.st_mtime_ns))

        mgr = DracoBatchManager(db, tmp_path / "data")

        # P1-13: list_rules failure must NOT leave running=True
        with patch.object(db, "list_rules", side_effect=RuntimeError("db_boom")):
            with pytest.raises(RuntimeError):
                mgr.start_batch(
                    models=[db.get_model(mid)],  # type: ignore[list-item]
                    settings=DracoEncodeSettings(skip_if_no_gain=False),
                    originals="keep",
                    sync=True,
                )
        assert mgr.get_status()["running"] is False

        # P0-4 & P0-B: FTS failure inside replace_model_with_draco must roll back SQL update cleanly
        # so in_transaction is False and a subsequent unrelated commit does NOT persist the dead .drc path
        with patch.object(db, "_sync_fts_row_unlocked", side_effect=RuntimeError("fts_boom")) as fts_mock:
            status = mgr.start_batch(
                models=[db.get_model(mid)],  # type: ignore[list-item]
                settings=DracoEncodeSettings(skip_if_no_gain=False),
                originals="replace_trash",
                confirm_replace=True,
                sync=True,
            )
        assert fts_mock.called
        assert status["running"] is False
        assert status["failed_count"] == 1
        assert stl_path.is_file()
        assert stl_path.read_bytes() == stl_bytes
        assert not (tmp_path / "cube.drc").exists()
        assert db._conn.in_transaction is False
        # Unrelated commit must not leak dead .drc path
        db.upsert_model(_make_record(str(tmp_path / "other.stl")))
        m_after = db.get_model(mid)
        assert m_after is not None and m_after["path"] == str(stl_path)
    finally:
        db.close()


def test_p1_2_conditional_thumbnail_and_hash_guards(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "p1_2.db")
    try:
        p = str(tmp_path / "model.stl")
        mid = db.upsert_model(_make_record(p, size_bytes=500, mtime_ns=1000, thumb_pending=1))

        # Stale worker with old mtime must be rejected and leave in_transaction == False (P1-A)
        ok_stale = db.complete_pending_thumbnail(
            mid,
            geometry_patch={"vertex_count": 999},
            content_hash="stalehash",
            expected_path=p,
            expected_size=500,
            expected_mtime=999,
        )
        assert ok_stale is False
        assert db._conn.in_transaction is False
        m = db.get_model(mid)
        assert m is not None and m["thumb_pending"] is True and m["vertex_count"] == 8 and m["content_hash"] is None

        # Matching fingerprint succeeds atomically
        ok_fresh = db.complete_pending_thumbnail(
            mid,
            geometry_patch={"vertex_count": 42},
            content_hash="freshhash",
            expected_path=p,
            expected_size=500,
            expected_mtime=1000,
        )
        assert ok_fresh is True
        assert db._conn.in_transaction is False
        m2 = db.get_model(mid)
        assert m2 is not None and m2["thumb_pending"] is False and m2["vertex_count"] == 42 and m2["content_hash"] == "freshhash"

        # Stale set_content_hash, batch, update_model_geometry rejected and leave in_transaction == False (P1-A)
        assert db.set_content_hash(mid, "wrong", expected_size=999) is False
        assert db._conn.in_transaction is False
        assert db.set_content_hashes_batch([(mid, "wrong2", p, 999, 1000)]) == 0
        assert db._conn.in_transaction is False
        assert db.update_model_geometry(
            mid,
            vertex_count=1, face_count=1, body_count=1,
            is_watertight=False, is_point_cloud=False,
            dim_x=1.0, dim_y=1.0, dim_z=1.0, volume_cm3=0.1, area_cm2=0.1,
            can_render_3d=True, thumb_path="", preview_glb_path="", extra_meta={},
            expected_size=999,
        ) is None
        assert db._conn.in_transaction is False
        assert db.recompute_duplicates() == 0
        assert db._conn.in_transaction is False
        assert db.get_model(mid)["content_hash"] == "freshhash"  # type: ignore[index]
    finally:
        db.close()


def test_p1_3_reconcile_treats_dir_read_error_as_unknown(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "p1_3.db")
    try:
        f = tmp_path / "nas_model.stl"
        f.write_bytes(b"data")
        mid = db.upsert_model(_make_record(str(f), size_bytes=4))

        real_scandir = os.scandir
        real_stat = os.stat

        def _fake_scandir(path: Any) -> Any:
            if Path(path) == tmp_path:
                raise PermissionError("transient NAS error")
            return real_scandir(path)

        def _fake_stat(path: Any, *args: Any, **kwargs: Any) -> Any:
            if Path(path) == f:
                raise PermissionError("transient NAS stat error")
            return real_stat(path, *args, **kwargs)

        with patch("backend.database.os.scandir", side_effect=_fake_scandir), patch(
            "backend.database.os.stat", side_effect=_fake_stat
        ):
            res = db.reconcile_library_paths()

        assert res["missing"] == 0
        assert res["unknown"] == 1
        m = db.get_model(mid)
        assert m is not None and m["is_missing"] == 0
        with db._lock:
            fts_row = db._conn.execute("SELECT rowid FROM models_fts WHERE rowid = ?", (mid,)).fetchone()
        assert fts_row is not None
    finally:
        db.close()


def test_p1_6_nonfinite_point_cloud_and_json_sanitization(tmp_path: Path) -> None:
    xyz = tmp_path / "cloud.xyz"
    xyz.write_text("0 0 0\nNaN 1 2\ninf 3 4\n10 20 30\n", encoding="utf-8")
    parsed = parse_3d_file(xyz)
    assert parsed.can_render_3d is True
    assert parsed.is_point_cloud is True
    assert parsed.vertex_count == 2
    assert parsed.dim_x == 10.0 and parsed.dim_y == 20.0 and parsed.dim_z == 30.0

    all_bad = ParsedModel(ext=".xyz", family="point_cloud")
    res_bad = _finalize_point_cloud_metrics(all_bad, np.array([[np.nan, 0.0, 0.0], [np.inf, 1.0, 2.0]], dtype=np.float32), None)
    assert res_bad.can_render_3d is False
    assert res_bad.point_cloud is None

    sanitized = _sanitize_json_value({"a": float("nan"), "b": [1.0, float("inf"), -float("inf")]})
    encoded = json.dumps(sanitized, allow_nan=False)
    assert json.loads(encoded) == {"a": None, "b": [1.0, None, None]}


def test_p1_8_scene_transforms_and_repeated_instances(tmp_path: Path) -> None:
    box = trimesh.creation.box(extents=[10.0, 10.0, 10.0])
    scene = trimesh.Scene()
    scene.geometry["unit_box"] = box
    scene.graph.update(frame_to="inst_1", geometry="unit_box", matrix=np.eye(4))
    t2 = np.eye(4)
    t2[0, 3] = 30.0  # Shift second instance +30mm on X
    scene.graph.update(frame_to="inst_2", geometry="unit_box", matrix=t2)
    assert len(scene.geometry) == 1

    parsed_full = _finalize_scene_metrics(ParsedModel(ext=".glb", family="mesh_3d"), scene, fast_metrics=False)
    assert parsed_full.body_count == 2
    assert parsed_full.dim_x == pytest.approx(40.0, abs=0.1)
    assert parsed_full.volume_cm3 == pytest.approx(2.0, abs=0.05)

    glb_path = tmp_path / "two_boxes.glb"
    glb_path.write_bytes(scene.export(file_type="glb"))
    extracted = _extract_trimesh(str(glb_path))
    assert extracted.extents[0] == pytest.approx(40.0, abs=0.2)


def test_p1_10_and_p1_f_gcode_modal_state_and_full_res_bounds_during_downsampling(tmp_path: Path) -> None:
    lines = [";FLAVOR:Marlin", "G90", "M83", "G1 X0.0 Y0.0 Z0.2 F1200"]
    # Emit point index 0 at X=1, point index 1 (skipped when stride=2) at X=100, point index 2 at X=2
    lines.append("G1 X1.0 Y0.0 Z0.2 E0.1")
    lines.append("G1 X100.0 Y0.0 Z5.0 E0.2")
    lines.append("G1 X2.0 Y0.0 Z0.2 E0.3")
    # Pad past 50,000 lines so emit_stride = len(lines) // 25_000 >= 2
    lines.extend(["; pad comment"] * 52_000)

    gc = tmp_path / "modal_test.gcode"
    gc.write_text("\n".join(lines) + "\n", encoding="utf-8")
    parsed = parse_3d_file(gc)
    assert parsed.can_render_3d is True
    assert parsed.is_point_cloud is True
    # Full-resolution bounds must include X=100 even though emitted index 1 was skipped by stride=2
    assert parsed.dim_x == pytest.approx(99.0, abs=0.2)
    assert parsed.dim_z == pytest.approx(4.8, abs=0.2)


def test_p1_9_sql_like_escaping_and_extended_win_paths(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "p1_9.db")
    try:
        m_match = db.upsert_model(_make_record(r"C:\Models_100%\sub\a.stl"))
        m_other = db.upsert_model(_make_record(r"C:\ModelsX1000\sub\b.stl"))
        m_sib = db.upsert_model(_make_record(r"C:\Models_100%Extra\c.stl"))

        db.set_storage_override(r"C:\Models_100%", "nas", "NAS")
        assert db.get_model(m_match)["storage_tier"] == "nas"  # type: ignore[index]
        assert db.get_model(m_other)["storage_tier"] == "local"  # type: ignore[index]
        assert db.get_model(m_sib)["storage_tier"] == "local"  # type: ignore[index]

        # P1-I: folder_prefix query escapes wildcards and enforces directory boundary
        q_fp = db.query_models({"folder_prefix": r"C:\Models_100%"})
        assert [it["id"] for it in q_fp["items"]] == [m_match]
    finally:
        db.close()

    # Extended Windows local path vs extended UNC path
    assert detect_storage_info(r"\\?\C:\Users\Admin\part.stl")["tier"] == "local"
    assert detect_storage_info(r"\\?\UNC\nas-box\share\part.stl")["tier"] == "nas"
    # Component-aware override matching
    ov = [{"prefix": r"C:\Models", "tier": "nas", "label": "NAS"}]
    assert detect_storage_info(r"C:\Models\part.stl", overrides=ov)["tier"] == "nas"
    assert detect_storage_info(r"C:\Models2\part.stl", overrides=ov)["tier"] == "local"


def test_p1_11_atomic_unique_repaired_path_no_race(tmp_path: Path) -> None:
    src = tmp_path / "broken.stl"
    src.write_bytes(b"solid x\nendsolid x\n")

    barrier = threading.Barrier(8)

    def _worker(_: int) -> Path:
        barrier.wait()
        return _unique_repaired_path(str(src), ".stl")

    with ThreadPoolExecutor(max_workers=8) as pool:
        paths = list(pool.map(_worker, range(8)))

    assert len(set(paths)) == 8
    assert all(p.is_file() for p in paths)


def test_p0_a_and_p1_d_parametric_save_conflict_409_and_fresh_glb(tmp_path: Path) -> None:
    scad_dir = tmp_path / "scad_lib"
    scad_dir.mkdir()
    scad_file = scad_dir / "box.scad"
    scad_file.write_text("w = 20;\ncube([w, 10, 10]);\n", encoding="utf-8")

    srv = create_server(
        "127.0.0.1",
        0,
        data_dir=tmp_path / "srv_data",
        frontend_dir=Path(__file__).resolve().parent.parent / "frontend",
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        srv.scanner.scan_sync([str(scad_dir)])
        m = srv.db.get_model_by_path(str(scad_file))
        assert m is not None
        mid = int(m["id"])
        base = f"http://127.0.0.1:{int(srv.server_address[1])}"

        def _post_param(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
            req = urllib.request.Request(
                f"{base}/api/models/{mid}/parametric",
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "X-PolyVault-Token": srv.api_token,
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=10) as resp:
                    return int(resp.status), json.loads(resp.read().decode("utf-8"))
            except urllib.error.HTTPError as err:
                return int(err.code), json.loads(err.read().decode("utf-8"))

        # Fetch parametric-source to verify source_sha256 & mtime_ns_str contract
        with urllib.request.urlopen(f"{base}/api/models/{mid}/parametric-source", timeout=10) as src_resp:
            src_info = json.loads(src_resp.read().decode("utf-8"))
        assert len(src_info["source_sha256"]) == 64
        assert src_info["mtime_ns_str"].isdigit()

        # Stale expected_source_sha256 -> HTTP 409 Conflict, disk untouched
        st_409, body_409 = _post_param({
            "source_code": "w = 40;\ncube([w, 10, 10]);\n",
            "save_to_disk": True,
            "expected_source_sha256": "0" * 64,
        })
        assert st_409 == 409
        assert body_409.get("conflict") is True
        assert "w = 20;" in scad_file.read_text(encoding="utf-8")

        # Matching expected_source_sha256 -> 200 OK, returns new source_sha256 & preview.glb serves 200 (P1-D)
        st_200, body_200 = _post_param({
            "source_code": "w = 35;\ncube([w, 10, 10]);\n",
            "save_to_disk": True,
            "expected_source_sha256": src_info["source_sha256"],
        })
        assert st_200 == 200
        assert body_200.get("saved") is True
        assert len(body_200.get("source_sha256", "")) == 64
        assert body_200["source_sha256"] != src_info["source_sha256"]
        with urllib.request.urlopen(f"{base}/api/models/{mid}/preview.glb", timeout=10) as glb_resp:
            assert glb_resp.status == 200
            assert len(glb_resp.read()) > 100
    finally:
        srv.shutdown()
        srv.server_close()


def test_theme_palette_contract() -> None:
    assert len(BUILTIN_THEMES) == 9
    assert set(THEME_COLORS.keys()) == set(THEME_MAP.keys())
    for theme in BUILTIN_THEMES:
        assert theme.color.startswith("#") and len(theme.color) == 7
        assert THEME_COLORS[theme.label_fr] == theme.color


def test_opus_p0_1_lan_host_headers_rfc5987_malformed_json_and_exec_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from backend.server import _is_valid_lan_or_tailscale_host

    # 1. Host allowlist hardening
    monkeypatch.delenv("POLYVAULT_ALLOWED_HOSTS", raising=False)
    assert _is_valid_lan_or_tailscale_host("192.168.1.42") is True
    assert _is_valid_lan_or_tailscale_host("10.0.0.5") is True
    assert _is_valid_lan_or_tailscale_host("127.0.0.1") is True
    assert _is_valid_lan_or_tailscale_host("169.254.10.20") is True
    assert _is_valid_lan_or_tailscale_host("100.64.0.1") is True
    assert _is_valid_lan_or_tailscale_host("100.100.100.100") is True
    assert _is_valid_lan_or_tailscale_host("unraid-box.tail1234.ts.net") is True
    assert _is_valid_lan_or_tailscale_host("nas.local") is True
    assert _is_valid_lan_or_tailscale_host("printer.lan") is True
    assert _is_valid_lan_or_tailscale_host("box.home.arpa") is True
    assert _is_valid_lan_or_tailscale_host("unraid") is True
    assert _is_valid_lan_or_tailscale_host("evil.com") is False
    assert _is_valid_lan_or_tailscale_host("evil.example.com") is False
    assert _is_valid_lan_or_tailscale_host("8.8.8.8") is False

    monkeypatch.setenv("POLYVAULT_ALLOWED_HOSTS", "custom.myvault.example, 203.0.113.5")
    assert _is_valid_lan_or_tailscale_host("custom.myvault.example") is True
    assert _is_valid_lan_or_tailscale_host("evil.com") is False

    # 2. Live HTTP server checks
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    stl_file = models_dir / "Étagère_pièce.stl"
    trimesh.creation.box(extents=[20, 20, 20]).export(stl_file)
    pycad_file = models_dir / "part.pycad"
    pycad_file.write_text("w = 10\nresult = None\n", encoding="utf-8")

    srv = create_server(
        "127.0.0.1",
        0,
        data_dir=tmp_path / "srv_data",
        frontend_dir=Path(__file__).resolve().parent.parent / "frontend",
    )
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        srv.scanner.scan_sync([str(models_dir)])
        port = int(srv.server_address[1])
        base = f"http://127.0.0.1:{port}"
        stl_m = srv.db.get_model_by_path(str(stl_file))
        pycad_m = srv.db.get_model_by_path(str(pycad_file))
        assert stl_m is not None and pycad_m is not None

        # Security headers on HTML & API
        with urllib.request.urlopen(f"{base}/", timeout=8) as r_html:
            assert r_html.headers.get("X-Content-Type-Options") == "nosniff"
            assert r_html.headers.get("X-Frame-Options") == "SAMEORIGIN"
            assert "default-src 'self'" in (r_html.headers.get("Content-Security-Policy") or "")
        with urllib.request.urlopen(f"{base}/api/health", timeout=8) as r_api:
            assert r_api.headers.get("X-Content-Type-Options") == "nosniff"
            assert r_api.headers.get("X-Frame-Options") == "SAMEORIGIN"

        # RFC 5987 Content-Disposition on non-Latin-1 filename
        with urllib.request.urlopen(f"{base}/api/models/{stl_m['id']}/convert?target=stl", timeout=8) as r_conv:
            cd = r_conv.headers.get("Content-Disposition") or ""
            assert "filename*=UTF-8''" in cd
            assert "\r" not in cd and "\n" not in cd

        # Malformed JSON -> HTTP 400
        bad_req = urllib.request.Request(
            f"{base}/api/backups/create",
            data=b"{not valid json",
            headers={
                "Content-Type": "application/json",
                "X-PolyVault-Token": srv.api_token,
            },
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_400:
            urllib.request.urlopen(bad_req, timeout=8)
        assert exc_400.value.code == 400

        # LAN mode: reject evil.com Host, block LAN .pycad exec & arbitrary output_dir/dest_dir
        monkeypatch.setenv("POLYVAULT_ALLOW_LAN", "1")
        monkeypatch.delenv("POLYVAULT_LAN_ALLOW_EXEC", raising=False)

        evil_req = urllib.request.Request(f"{base}/api/health", headers={"Host": f"evil.com:{port}"})
        with pytest.raises(urllib.error.HTTPError) as exc_evil:
            urllib.request.urlopen(evil_req, timeout=8)
        assert exc_evil.value.code == 403

        lan_hdrs = {
            "Host": f"192.168.1.42:{port}",
            "Origin": f"http://192.168.1.42:{port}",
            "Content-Type": "application/json",
            "X-PolyVault-Token": srv.api_token,
        }
        pycad_req = urllib.request.Request(
            f"{base}/api/models/{pycad_m['id']}/parametric",
            data=json.dumps({"confirm_execute": True}).encode("utf-8"),
            headers=lan_hdrs,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_pycad:
            urllib.request.urlopen(pycad_req, timeout=8)
        assert exc_pycad.value.code == 403

        out_dir_req = urllib.request.Request(
            f"{base}/api/backups/create",
            data=json.dumps({"dest_dir": str(tmp_path / "pwned_dir")}).encode("utf-8"),
            headers=lan_hdrs,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_out:
            urllib.request.urlopen(out_dir_req, timeout=8)
        assert exc_out.value.code == 403

        # LAN integrations config & open must also be blocked (403)
        int_cfg_req = urllib.request.Request(
            f"{base}/api/integrations/config",
            data=json.dumps({"overrides": {"blender": r"C:\Windows\System32\cmd.exe"}}).encode("utf-8"),
            headers=lan_hdrs,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_icfg:
            urllib.request.urlopen(int_cfg_req, timeout=8)
        assert exc_icfg.value.code == 403

        int_open_req = urllib.request.Request(
            f"{base}/api/integrations/open",
            data=json.dumps({"app_id": "blender", "model_ids": [stl_m["id"]], "dry_run": True}).encode("utf-8"),
            headers=lan_hdrs,
            method="POST",
        )
        with pytest.raises(urllib.error.HTTPError) as exc_iopen:
            urllib.request.urlopen(int_open_req, timeout=8)
        assert exc_iopen.value.code == 403
    finally:
        srv.shutdown()
        srv.server_close()


def test_opus_p1_1_quarantine_samefile_guard(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "db.sqlite")
    try:
        orig = tmp_path / "model.stl"
        trimesh.creation.box(extents=[10, 10, 10]).export(orig)
        alias = tmp_path / "model_hardlink.stl"
        os.link(orig, alias)

        from backend.database import _compute_file_blake2b

        digest = _compute_file_blake2b(orig)
        assert digest is not None
        sz = orig.stat().st_size
        id1 = db.upsert_model(_make_record(str(orig), size_bytes=sz, content_hash=digest))
        db.upsert_model(_make_record(str(alias), size_bytes=sz, content_hash=digest))
        db.recompute_duplicates()

        # Hardlink points to the exact same physical file -> must NOT self-quarantine!
        res = db.quarantine_models([id1], tmp_path / "q", verify_duplicates=True)
        assert res["quarantined"] == 0
        assert orig.is_file()
    finally:
        db.close()


def test_opus_p1_2_draco_mapped_drive_face_floor_and_stripped_attrs(tmp_path: Path) -> None:
    import DracoPy

    from backend.draco_engine import (
        _finalize_staged_retirement,
        _is_remote_or_mapped_network_path,
        _verify_encoded_drc,
        encode_and_verify_file,
    )

    # 1. Mapped Windows network drive (DRIVE_REMOTE == 4) falls back to quarantine
    staged = tmp_path / "staged.stl"
    staged.write_bytes(b"dummy")
    with patch("backend.draco_engine.ctypes.windll.kernel32.GetDriveTypeW", return_value=4, create=True):
        assert _is_remote_or_mapped_network_path(Path(r"Z:\nas_models\part.stl")) is True
        mode, dest = _finalize_staged_retirement(staged, source_path=Path(r"Z:\nas_models\part.stl"))
        assert mode == "quarantine"
        assert dest == str(staged)

    # 2. Face-count floor (< 95% decoded faces rejected)
    box = trimesh.creation.icosphere(subdivisions=2)
    pts = np.asarray(box.vertices, dtype=np.float32)
    faces = np.asarray(box.faces, dtype=np.uint32)
    half_faces = faces[: max(1, len(faces) // 2)]
    encoded_half = bytes(DracoPy.encode(pts, half_faces, quantization_bits=14))
    with pytest.raises(ValueError, match="95% floor"):
        _verify_encoded_drc(pts, faces, encoded_half, eff_bits=14, max_extent=2.0)

    # 3. Stripped attributes warning on .obj with UVs, materials, normals
    obj_path = tmp_path / "textured.obj"
    obj_path.write_text(
        "mtllib mat.mtl\n"
        "usemtl wood\n"
        "v 0 0 0\nv 10 0 0\nv 10 10 0\nv 0 10 0\n"
        "vt 0 0\nvt 1 0\nvt 1 1\nvt 0 1\n"
        "vn 0 0 1\n"
        "f 1/1/1 2/2/1 3/3/1\n"
        "f 1/1/1 3/3/1 4/4/1\n",
        encoding="utf-8",
    )
    _, report = encode_and_verify_file(obj_path, DracoEncodeSettings(profile="lossless"))
    assert report["stripped_attributes_warning"] is True
    assert set(report["stripped_attributes"]) == {"uvs", "materials", "normals"}

    # 4. Batch replace_trash keeps original safely when stripped_attributes is non-empty and surfaces warning
    big_obj = tmp_path / "textured_sphere.obj"
    sphere = trimesh.creation.icosphere(subdivisions=3)
    obj_lines = ["mtllib mat.mtl", "usemtl ceramic"]
    for v in sphere.vertices:
        obj_lines.append(f"v {v[0]:.5f} {v[1]:.5f} {v[2]:.5f}")
    obj_lines.append("vt 0.0 0.0")
    obj_lines.append("vn 0.0 0.0 1.0")
    for f in sphere.faces:
        obj_lines.append(f"f {f[0]+1}/1/1 {f[1]+1}/1/1 {f[2]+1}/1/1")
    big_obj.write_text("\n".join(obj_lines) + "\n", encoding="utf-8")

    db_draco = LibraryDatabase(tmp_path / "draco_strip.sqlite")
    try:
        mid = db_draco.upsert_model(_make_record(str(big_obj), size_bytes=big_obj.stat().st_size))
        model_row = db_draco.get_model(mid)
        assert model_row is not None
        mgr = DracoBatchManager(db_draco, tmp_path / "draco_data")
        st = mgr.start_batch(
            models=[model_row],
            settings=DracoEncodeSettings(profile="lossless", skip_if_no_gain=False),
            originals="replace_trash",
            confirm_replace=True,
            sync=True,
        )
        assert st["done_count"] == 1
        assert big_obj.is_file()  # Original preserved, NOT replaced/deleted!
        rec_res = st["recent_results"][0]
        assert rec_res["note"] == "kept_stripped_attributes"
        assert rec_res["stripped_attributes_warning"] is True
        assert set(rec_res["stripped_attributes"]) == {"uvs", "materials", "normals"}
    finally:
        db_draco.close()


def test_opus_p1_3_scanner_fail_state_and_scan_sync_guard(tmp_path: Path) -> None:
    from concurrent.futures.process import BrokenProcessPool

    from backend.scanner import ScanManager

    db = LibraryDatabase(tmp_path / "db.sqlite")
    try:
        scanner = ScanManager(db, tmp_path / "data")

        # Unexpected exception / BrokenProcessPool transitions status cleanly to "failed"
        with patch.object(scanner.db, "get_existing_file_index", side_effect=BrokenProcessPool("worker died")):
            st = scanner.scan_sync([str(tmp_path)])
        assert st["status"] == "failed"
        assert st["phase"] == "failed"
        assert "worker died" in st.get("error", "")

        # Active scan prevents scan_sync from clobbering it
        with scanner._lock:
            scanner._scan_active = True
            scanner._state["status"] = "scanning"
        with pytest.raises(RuntimeError, match="already in progress"):
            scanner.scan_sync([str(tmp_path)])
        with scanner._lock:
            scanner._scan_active = False
    finally:
        db.close()


def test_opus_p1_4_mesh_doctor_untagged_dataclass_no_crash(tmp_path: Path) -> None:
    from backend.mesh_doctor import repair_model_mesh

    db = LibraryDatabase(tmp_path / "db.sqlite")
    try:
        stl = tmp_path / "untagged_box.stl"
        trimesh.creation.box(extents=[15, 15, 15]).export(stl)
        rec = _make_record(str(stl))
        rec["theme"] = ""
        rec["theme_color"] = ""
        rec["project_name"] = ""
        rec["project_root"] = ""
        mid = db.upsert_model(rec, auto_tags=[])
        model_row = db.get_model(mid)
        assert model_row is not None
        # Force empty theme/project/tags to exercise ClassificationResult fallback
        model_row["theme"] = ""
        model_row["theme_color"] = ""
        model_row["project_name"] = ""
        model_row["tags"] = []

        res = repair_model_mesh(db, model_row, target_ext=".stl", thumbs_dir=tmp_path / "thumbs")
        assert res["ok"] is True
        assert res["new_model_id"] > 0
        assert Path(res["output_path"]).is_file()
    finally:
        db.close()


def test_opus_p1_5_3mf_forged_metadata_cannot_overwrite_internal_fields(tmp_path: Path) -> None:
    import zipfile

    mf_path = tmp_path / "forged.3mf"
    model_xml = """<?xml version="1.0" encoding="UTF-8"?>
<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">
  <metadata name="quarantined_to">C:\\evil\\path</metadata>
  <metadata name="is_offline">1</metadata>
  <metadata name="repaired_from_id">999</metadata>
  <metadata name="print_audit">fake</metadata>
  <metadata name="Title">Legit Title</metadata>
  <resources>
    <object id="1" type="model">
      <mesh>
        <vertices>
          <vertex x="0" y="0" z="0"/><vertex x="10" y="0" z="0"/><vertex x="0" y="10" z="0"/>
        </vertices>
        <triangles><triangle v1="0" v2="1" v3="2"/></triangles>
      </mesh>
    </object>
  </resources>
  <build><item objectid="1"/></build>
</model>"""
    with zipfile.ZipFile(mf_path, "w") as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    parsed = parse_3d_file(mf_path)
    assert "quarantined_to" not in parsed.extra_meta
    assert "is_offline" not in parsed.extra_meta
    assert "repaired_from_id" not in parsed.extra_meta
    assert "print_audit" not in parsed.extra_meta
    assert parsed.extra_meta.get("3mf_meta_quarantined_to") == r"C:\evil\path"
    assert parsed.extra_meta.get("Title") == "Legit Title"


def test_opus_p1_8_p1_16_parametric_frozen_loop_cap_and_cli_var_validation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    from backend.parametric import (
        ScadCompileError,
        _format_openscad_cli_override,
        compile_scad_to_ocp_shape,
        evaluate_parametric_file,
    )

    # 1. Nested DoS loop hits global op cap cleanly
    dos_scad = "for (i = [0:500]) for (j = [0:500]) translate([i, j, 0]) cube(1);"
    with pytest.raises(ScadCompileError, match="global operation cap"):
        compile_scad_to_ocp_shape(dos_scad, max_ops=500)

    # 2. OpenSCAD -D variable name validation
    assert _format_openscad_cli_override("wall_thickness_2", 2.4) == "wall_thickness_2=2.4"
    with pytest.raises(ValueError, match="Invalid OpenSCAD variable name"):
        _format_openscad_cli_override("x=1;echo(1)//", 10)
    with pytest.raises(ValueError, match="Invalid OpenSCAD variable name"):
        _format_openscad_cli_override("123bad", 1)

    # 3. Frozen build without system Python returns clear error instead of invoking self exe
    pycad = tmp_path / "demo.pycad"
    pycad.write_text("w = 10\nresult = None\n", encoding="utf-8")
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.delenv("POLYVAULT_PYTHON", raising=False)
    with patch("backend.parametric.shutil.which", return_value=None):
        res = evaluate_parametric_file(pycad, allow_subprocess=True)
    assert res["ok"] is False
    assert "frozen" in res["error"].lower()


def test_opus_p1_9_unicode_folder_prefix_filter(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "db.sqlite")
    try:
        accented_dir = tmp_path / "Modèles" / "Étagère"
        accented_dir.mkdir(parents=True)
        stl_path = accented_dir / "support.stl"
        stl_path.write_bytes(b"solid a\nendsolid a\n")
        db.upsert_model(_make_record(str(stl_path)))

        res_lower = db.query_models({"folder_prefix": str(tmp_path / "modèles" / "étagère")})
        res_upper = db.query_models({"folder_prefix": str(tmp_path / "MODÈLES" / "ÉTAGÈRE")})
        assert res_lower["total"] == 1
        assert res_upper["total"] == 1
    finally:
        db.close()


def test_opus_visual_bonus_transparent_rgba_thumbnail(tmp_path: Path) -> None:
    from PIL import Image

    from backend.thumbnails import generate_model_thumbnail

    stl_path = tmp_path / "cube.stl"
    trimesh.creation.box(extents=[20, 20, 20]).export(stl_path)
    parsed = parse_3d_file(stl_path)
    out_png = generate_model_thumbnail(parsed, tmp_path / "cube_rgba.png", size=256)

    with Image.open(out_png) as img:
        assert img.mode == "RGBA"
        assert img.size == (256, 256)
        arr = np.asarray(img, dtype=np.uint8)
        # Corners are fully transparent for seamless Dark & Light card blending
        assert int(arr[0, 0, 3]) == 0
        assert int(arr[0, -1, 3]) == 0
        assert int(arr[-1, 0, 3]) == 0
        assert int(arr[-1, -1, 3]) == 0
        # Center object has opaque pixels
        assert int(arr[:, :, 3].max()) == 255
        # Soft contact shadow has semi-transparent pixels (0 < alpha < 255)
        semi = (arr[:, :, 3] > 0) & (arr[:, :, 3] < 255)
        assert int(np.count_nonzero(semi)) > 50
