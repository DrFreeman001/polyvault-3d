"""Comprehensive unit & integration tests for PolyVault 3D v2.2 features."""

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
import trimesh

from backend.archive_vfs import (
    _is_safe_archive_member,
    find_7z_executable,
    list_archive_3d_entries,
    materialize_model_path,
)
from backend.database import LibraryDatabase
from backend.mesh_doctor import audit_mesh_printability, repair_model_mesh
from backend.organizer import (
    execute_physical_organize,
    list_organize_journals,
    preview_physical_organize,
    undo_physical_organize,
)
from backend.printer_bridge import (
    probe_moonraker_printer,
    save_network_printer,
    upload_gcode_to_moonraker,
    validate_moonraker_url,
)
from backend.scanner import ScanManager
from backend.server import create_server
from backend.watcher import FolderWatchManager
from backend.windows_thumbnails import (
    get_thumbnail_provider_status,
    install_thumbnail_provider,
    uninstall_thumbnail_provider,
)
from polyvault import render_explorer_thumbnail_cli


def _make_stl(path: Path, *, open_hole: bool = False) -> Path:
    mesh = trimesh.creation.box(extents=[24.0, 24.0, 24.0])
    if open_hole:
        # Remove 1 face to create a clean open hole (3 open edges)
        mesh = trimesh.Trimesh(vertices=mesh.vertices.copy(), faces=mesh.faces[1:].copy(), process=False)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(mesh.export(file_type="stl"))
    return path


def _api_call(
    base_url: str,
    token: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if method in ("POST", "PATCH", "DELETE"):
        headers["X-PolyVault-Token"] = token
    if data is not None:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(f"{base_url}{path}", data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"raw": body}
        return exc.code, parsed


def test_deep_watcher_detects_depth_4_changes(tmp_path: Path) -> None:
    root = tmp_path / "nas_share"
    deep_dir = root / "Projets" / "Voron" / "Extruder" / "v2"
    deep_dir.mkdir(parents=True)
    _make_stl(deep_dir / "body.stl")

    triggered: list[str] = []
    watcher = FolderWatchManager(
        get_folders_fn=lambda: [root],
        on_folder_changed_fn=lambda p: triggered.append(p),
        is_busy_fn=lambda: False,
        target_subtrees=True,
    )
    # Initial baseline snapshot
    assert watcher.check_once() == []
    assert triggered == []

    # Add a new model at depth 4
    time.sleep(0.02)
    _make_stl(deep_dir / "gear_rev2.stl")
    changed = watcher.check_once()
    watcher.stop()

    assert len(changed) == 1
    assert len(triggered) == 1
    assert Path(triggered[0]).name == "Projets"


def test_7z_virtual_archive_vfs_and_traversal_guard(tmp_path: Path) -> None:
    assert not _is_safe_archive_member("../escape.stl")
    assert not _is_safe_archive_member("C:/Windows/win.stl")
    assert not _is_safe_archive_member("/etc/passwd")
    assert _is_safe_archive_member("voron/stealthburner.stl")

    seven_z = find_7z_executable()
    if not seven_z:
        pytest.skip("7z.exe not installed on host")

    src_dir = tmp_path / "pack_src"
    _make_stl(src_dir / "voron" / "mount.stl")
    arc_path = tmp_path / "voron_pack.7z"
    proc = subprocess.run(
        [seven_z, "a", "-y", str(arc_path), "voron"],
        cwd=str(src_dir),
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0 and arc_path.is_file()

    entries = list_archive_3d_entries(arc_path, {".stl", ".3mf"})
    assert len(entries) == 1
    member_name, size = entries[0]
    assert member_name.endswith("voron/mount.stl")
    assert size > 0

    virtual_path = f"{arc_path}::{member_name}"
    with materialize_model_path(virtual_path) as real_stl:
        assert real_stl.is_file()
        assert real_stl.stat().st_size == size

    # End-to-end scan through ScanManager
    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        res = scanner.scan_sync([str(tmp_path)])
        assert res["matched_3d"] >= 1
        found = db.query_models({"q": "mount.stl"})
        assert any("::" in item["path"] and ".7z::" in item["path"] for item in found["items"])
    finally:
        db.close()


def test_mesh_doctor_audit_and_one_click_repair(tmp_path: Path) -> None:
    broken_stl = _make_stl(tmp_path / "models" / "bracket.stl", open_hole=True)
    audit_before = audit_mesh_printability(str(broken_stl))
    assert audit_before["is_watertight"] is False
    assert audit_before["open_edges_count"] > 0
    assert audit_before["status"] == "needs_repair"

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        scanner.scan_sync([str(tmp_path / "models")])
        items = db.query_models({})["items"]
        assert len(items) == 1
        orig = db.get_model(items[0]["id"])
        assert orig is not None

        res = repair_model_mesh(db, orig, target_ext=".stl", thumbs_dir=scanner.thumbs_dir)
        assert res["ok"] is True
        assert res["after"]["is_watertight"] is True
        assert res["after"]["open_edges_count"] == 0
        assert res["after"]["score"] >= res["before"]["score"]
        assert Path(res["output_path"]).is_file()
        assert res["new_model_id"] != orig["id"]
    finally:
        db.close()


def test_moonraker_bridge_ssrf_and_multipart_upload(tmp_path: Path) -> None:
    # SSRF validation checks
    with pytest.raises(ValueError):
        validate_moonraker_url("http://169.254.169.254/latest/meta-data")
    with pytest.raises(ValueError):
        validate_moonraker_url("file:///C:/Windows/win.ini")
    with pytest.raises(ValueError):
        validate_moonraker_url("http://127.0.0.1:8765", forbidden_local_port=8765)

    # Local mock Moonraker HTTP server
    received: dict[str, Any] = {}

    class MockMoonrakerHandler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:
            if self.path == "/printer/info":
                payload = {"result": {"state": "ready", "state_message": "Printer is ready", "hostname": "voron350"}}
            elif self.path.startswith("/printer/objects/query"):
                payload = {
                    "result": {
                        "status": {
                            "extruder": {"temperature": 215.2, "target": 220.0},
                            "heater_bed": {"temperature": 60.1, "target": 60.0},
                            "print_stats": {"state": "standby", "filename": ""},
                        }
                    }
                }
            else:
                self.send_response(404)
                self.end_headers()
                return
            body = json.dumps(payload).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self) -> None:
            length = int(self.headers.get("Content-Length", "0") or "0")
            raw = self.rfile.read(length)
            received["path"] = self.path
            received["api_key"] = self.headers.get("X-Api-Key")
            received["body"] = raw
            resp = json.dumps({"result": {"item": {"path": "benchy.gcode"}}}).encode("utf-8")
            self.send_response(201)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(resp)))
            self.end_headers()
            self.wfile.write(resp)

    srv = ThreadingHTTPServer(("127.0.0.1", 0), MockMoonrakerHandler)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        port = srv.server_address[1]
        cfg_file = tmp_path / "network_printers.json"
        saved = save_network_printer(
            cfg_file,
            {"name": "Voron 2.4 R2 350", "base_url": f"http://127.0.0.1:{port}", "api_key": "secret-key-1234"},
            forbidden_local_port=8765,
        )
        assert len(saved["printers"]) == 1
        assert saved["printers"][0]["api_key_masked"].endswith("1234")

        prt_raw = {"id": saved["printers"][0]["id"], "name": "Voron", "base_url": f"http://127.0.0.1:{port}", "api_key": "secret-key-1234"}
        status = probe_moonraker_printer(prt_raw)
        assert status["online"] is True
        assert status["state"] == "ready"
        assert status["extruder_temp"] == 215.2
        assert status["bed_temp"] == 60.1

        # Reject non-gcode file
        stl_path = _make_stl(tmp_path / "part.stl")
        with pytest.raises(ValueError, match="gcode_required"):
            upload_gcode_to_moonraker(prt_raw, stl_path, "part.stl")

        # Upload valid gcode
        gcode_path = tmp_path / "benchy.gcode"
        gcode_path.write_text("; FLAVOR:Klipper\nG28\n", encoding="utf-8")
        up = upload_gcode_to_moonraker(prt_raw, gcode_path, "benchy.gcode", start_print=False)
        assert up["ok"] is True
        assert received["path"] == "/server/files/upload"
        assert received["api_key"] == "secret-key-1234"
        assert b'name="print"\r\n\r\nfalse' in received["body"]
        assert b"G28" in received["body"]
    finally:
        srv.shutdown()
        srv.server_close()


def test_physical_organizer_dry_run_move_and_rollback(tmp_path: Path) -> None:
    inbox = tmp_path / "downloads"
    target = tmp_path / "organized"
    journals = tmp_path / "journals"
    src_file = _make_stl(inbox / "voron_fan_duct.stl")

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    try:
        scanner.scan_sync([str(inbox)])
        model = db.query_models({})["items"][0]
        mid = int(model["id"])
        db.update_model_user_fields(mid, favorite=True, notes="Keep this note", project_name="Voron24", add_tags=["extruder"])

        plan = preview_physical_organize(db, [mid], target, pattern="{project}/{theme}/{filename}")
        assert plan["planned_count"] == 1
        token = plan["preview_token"]
        assert src_file.is_file()

        # Stale/invalid token must be rejected
        with pytest.raises(RuntimeError):
            execute_physical_organize(db, [mid], target, pattern="{project}/{theme}/{filename}", preview_token="bad_token", journal_dir=journals)

        # Execute with valid preview_token
        res = execute_physical_organize(db, [mid], target, pattern="{project}/{theme}/{filename}", preview_token=token, journal_dir=journals)
        assert res["moved_count"] == 1
        assert not src_file.exists()
        new_path = Path(res["items"][0]["new_path"])
        assert new_path.is_file()

        # Verify SQLite metadata preserved on same ID
        after_move = db.get_model(mid)
        assert after_move is not None
        assert Path(after_move["path"]).resolve() == new_path.resolve()
        assert bool(after_move["favorite"]) is True
        assert after_move["notes"] == "Keep this note"
        assert any((t["name"] if isinstance(t, dict) else t) == "extruder" for t in after_move["tags"])

        # Verify journal history & 1-click Undo
        hist = list_organize_journals(journals)
        assert len(hist) == 1 and hist[0]["status"] == "applied"

        undone = undo_physical_organize(db, res["batch_id"], journals)
        assert undone["ok"] is True
        assert undone["restored_count"] == 1
        assert src_file.is_file()
        assert not new_path.exists()
        restored = db.get_model(mid)
        assert restored is not None and Path(restored["path"]).resolve() == src_file.resolve()
    finally:
        db.close()


def test_ai_batch_queue_lifecycle_and_thumb_provider_http(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    stl_a = _make_stl(models_dir / "part_a.stl")
    _make_stl(models_dir / "part_b.stl")

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        token = server.api_token
        server.scanner.scan_sync([str(models_dir)])

        # 1. Lifecycle heartbeat & dry-run shutdown
        st_hb, hb = _api_call(base_url, token, "POST", "/api/lifecycle/heartbeat", {"tab_id": "t1", "auto_exit_on_close": False})
        assert st_hb == 200 and hb["active_clients"] >= 1
        st_ls, ls = _api_call(base_url, token, "GET", "/api/lifecycle/status")
        assert st_ls == 200 and ls["active_clients"] >= 1
        st_sd, sd = _api_call(base_url, token, "POST", "/api/lifecycle/shutdown", {"dry_run": True})
        assert st_sd == 200 and sd["status"] == "shutting_down"

        # 2. Background AI batch queue (offline free_geometry)
        st_ai, ai_res = _api_call(
            base_url,
            token,
            "POST",
            "/api/ai/batch/start",
            {"scope": "unclassified", "delay_sec": 0.0, "sync": True},
        )
        assert st_ai == 200
        assert ai_res["status"] == "completed"
        assert ai_res["updated"] >= 2

        # 3. CLI --render-thumb fast thumbnail output
        out_png = tmp_path / "explorer_thumb.png"
        rc = render_explorer_thumbnail_cli(stl_a, out_png, data_dir=data_dir, size=192)
        assert rc == 0 and out_png.is_file() and out_png.stat().st_size > 200
    finally:
        server.shutdown()
        server.server_close()

    # 4. Isolated HKCU Explorer Thumbnail Provider registry test on Windows
    if os.name == "nt":
        test_root = r"Software\PolyVault3D_Tests\ThumbClasses"
        test_cfg = r"Software\PolyVault3D_Tests\ThumbCfg"
        fake_dll = tmp_path / "PolyVaultThumbProvider.dll"
        fake_dll.write_bytes(b"MZ")
        try:
            inst = install_thumbnail_provider(
                registry_root=test_root,
                config_subkey=test_cfg,
                dll_path=fake_dll,
            )
            assert inst["installed"] is True
            assert inst["registered_count"] == inst["total_expected"]
            uninst = uninstall_thumbnail_provider(registry_root=test_root, config_subkey=test_cfg)
            assert uninst["installed"] is False
            assert uninst["registered_count"] == 0
        finally:
            uninstall_thumbnail_provider(registry_root=test_root, config_subkey=test_cfg)
            st_check = get_thumbnail_provider_status(registry_root=test_root)
            assert st_check["installed"] is False
