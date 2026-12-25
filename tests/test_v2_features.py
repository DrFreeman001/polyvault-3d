"""End-to-end integration tests for PolyVault 3D v2.0 features (T1-T5 & U1-U5 backend APIs)."""

from __future__ import annotations

import json
import shutil
import threading
import time
import urllib.request
from pathlib import Path

import trimesh

from backend.server import create_server
from tools.generate_showcase_library import generate_showcase_library

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _http_json(
    base_url: str, path: str, method: str = "GET", payload: dict | None = None, token: str = ""
) -> tuple[int, dict | list]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if data is not None or method in ("POST", "PATCH", "DELETE"):
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-PolyVault-Token"] = token
    req = urllib.request.Request(f"{base_url}{path}", data=data, headers=headers, method=method)
    with _OPENER.open(req, timeout=20) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_bytes(base_url: str, path: str) -> tuple[int, str, bytes]:
    with _OPENER.open(f"{base_url}{path}", timeout=20) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def test_v2_end_to_end_parametric_zip_fts5_compare_smartviews_reconcile_and_converter(
    tmp_path: Path,
) -> None:
    showcase_dir = tmp_path / "demo_v2"
    generate_showcase_library(showcase_dir)

    # Also drop a cross-format geometric near-duplicate (exact same box in .stl and .obj)
    geo_dir = showcase_dir / "GeoDup_Test"
    geo_dir.mkdir(parents=True, exist_ok=True)
    box = trimesh.creation.box((41.0, 29.0, 17.0))
    box.export(geo_dir / "block_ref.stl")
    box.export(geo_dir / "block_ref.obj")

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    port = server.server_address[1]
    tok = server.api_token
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        # 1. Full async scan (multi-core parallel parsing + zero-extraction ZIP + .pycad + .scad)
        code, _ = _http_json(base_url, "/api/scan/start", method="POST", payload={"paths": [str(showcase_dir)]}, token=tok)
        assert code == 200
        deadline = time.time() + 45
        st = {}
        while time.time() < deadline:
            _, st = _http_json(base_url, "/api/scan/status")
            if st["status"] in ("completed", "cancelled"):
                break
            time.sleep(0.15)
        assert st["status"] == "completed"

        # 2. Verify zero-extraction .zip virtual archive entries indexed & renderable
        _, all_res = _http_json(base_url, "/api/models?limit=200")
        zip_models = [m for m in all_res["items"] if m.get("is_archive_entry")]
        assert len(zip_models) >= 2
        zm = zip_models[0]
        g_code, _, g_bytes = _http_bytes(base_url, f"/api/models/{zm['id']}/preview.glb")
        assert g_code == 200 and g_bytes[:4] == b"glTF"

        # 3. Verify 4-angle multiview PNG sprite endpoint
        mv_code, mv_ct, mv_bytes = _http_bytes(base_url, f"/api/models/{zm['id']}/multiview.png")
        assert mv_code == 200 and "image/png" in mv_ct and len(mv_bytes) > 500

        # 4. Verify OpenCASCADE .pycad stays unexecuted during scan (C1 security), then builds on confirm_execute=True
        pycad_models = [m for m in all_res["items"] if m["ext"] == ".pycad"]
        assert len(pycad_models) >= 1
        pm = pycad_models[0]
        assert pm["can_render_3d"] is False
        assert pm["extra_meta"].get("execution_required") is True

        p_code, p_resp = _http_json(
            base_url,
            f"/api/models/{pm['id']}/parametric",
            method="POST",
            payload={"parameters": {"OUTER_R": 42.0}, "confirm_execute": True},
            token=tok,
        )
        assert p_code == 200 and p_resp["ok"] is True
        assert p_resp["model"]["can_render_3d"] is True
        assert p_resp["model"]["dim_x"] > 80.0

        # 5. Universal Converter: .pycad -> .step & .stl
        s_code, _, step_bytes = _http_bytes(base_url, f"/api/models/{pm['id']}/convert?target=step")
        assert s_code == 200 and b"ISO-10303-21" in step_bytes[:200]
        stl_code, _, stl_bytes = _http_bytes(base_url, f"/api/models/{pm['id']}/convert?target=stl")
        assert stl_code == 200 and len(stl_bytes) > 200

        # 6. FTS5 instant search & Geometric cross-format near-duplicates
        _, fts_res = _http_json(base_url, "/api/models?q=bride")
        assert fts_res["total"] >= 1
        _, dups = _http_json(base_url, "/api/duplicates?strategy=nas_first")
        assert dups["total_geometric_groups"] >= 1

        # 7. Folder tree explorer endpoint
        _, ftree = _http_json(base_url, "/api/folders")
        assert "folders" in ftree and "breadcrumbs" in ftree

        # 8. Smart Views CRUD
        _, sv_list = _http_json(base_url, "/api/smart-views")
        assert len(sv_list["smart_views"]) >= 3
        _, sv_new = _http_json(
            base_url,
            "/api/smart-views",
            method="POST",
            payload={"name": "Large RatRig Parts", "icon": "🖨️", "filters": {"min_max_dim_mm": 350}},
            token=tok,
        )
        assert sv_new["id"] > 0
        _, sv_del = _http_json(base_url, f"/api/smart-views/{sv_new['id']}", method="DELETE", token=tok)
        assert sv_del["ok"] is True

        # 9. External Slicer/CAD integrations list & dry_run launch
        _, integ = _http_json(base_url, "/api/integrations")
        assert len(integ["apps"]) >= 5
        _, open_res = _http_json(
            base_url,
            "/api/integrations/open",
            method="POST",
            payload={"app_id": "orca_slicer", "model_ids": [zm["id"]], "dry_run": True},
            token=tok,
        )
        assert open_res["ok"] is True and len(open_res["launched_files"]) == 1

        # 10. Watcher CRUD + Reconcile & moved-file BLAKE2b-256 auto-relinking
        _, w_add = _http_json(base_url, "/api/watcher", method="POST", payload={"path": str(geo_dir)}, token=tok)
        assert w_add["id"] > 0
        _, w_del = _http_json(base_url, f"/api/watcher/{w_add['id']}", method="DELETE", token=tok)
        assert w_del["ok"] is True

        stl_model = next(m for m in all_res["items"] if m["filename"] == "block_ref.stl")
        _http_json(
            base_url,
            f"/api/models/{stl_model['id']}",
            method="PATCH",
            payload={"favorite": True, "notes": "Keep my note after move"},
            token=tok,
        )
        # Move the file to a new folder, reconcile (marks missing), then rescan -> auto-relinks!
        moved_dir = showcase_dir / "Moved_Folder"
        moved_dir.mkdir(exist_ok=True)
        shutil.move(str(geo_dir / "block_ref.stl"), str(moved_dir / "block_ref_renamed.stl"))
        _, rec = _http_json(base_url, "/api/library/reconcile", method="POST", payload={}, token=tok)
        assert rec["missing"] >= 1

        _http_json(base_url, "/api/scan/start", method="POST", payload={"paths": [str(showcase_dir)]}, token=tok)
        deadline2 = time.time() + 30
        while time.time() < deadline2:
            _, st2 = _http_json(base_url, "/api/scan/status")
            if st2["status"] in ("completed", "cancelled"):
                break
            time.sleep(0.15)
        _, relinked = _http_json(base_url, f"/api/models/{stl_model['id']}")
        assert relinked["favorite"] == 1
        assert relinked["notes"] == "Keep my note after move"
        assert "block_ref_renamed.stl" in relinked["path"]
    finally:
        server.shutdown()
        server.server_close()
