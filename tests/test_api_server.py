"""TDD end-to-end tests for the PolyVault 3D REST API HTTP server."""

from __future__ import annotations

import base64
import io
import json
import threading
import time
import urllib.request
from pathlib import Path

from PIL import Image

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
    with _OPENER.open(req, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))


def _http_bytes(base_url: str, path: str) -> tuple[int, str, bytes]:
    with _OPENER.open(f"{base_url}{path}", timeout=15) as resp:
        return resp.status, resp.headers.get("Content-Type", ""), resp.read()


def test_full_rest_api_workflow(tmp_path: Path) -> None:
    showcase_dir = tmp_path / "demo_models"
    created = generate_showcase_library(showcase_dir)
    assert len(created) >= 17

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    port = server.server_address[1]
    tok = server.api_token
    base_url = f"http://127.0.0.1:{port}"
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()

    try:
        code, health = _http_json(base_url, "/api/health")
        assert code == 200 and health["status"] == "ok"

        code, drives = _http_json(base_url, "/api/drives")
        assert code == 200 and len(drives["drives"]) >= 1

        code, fmts = _http_json(base_url, "/api/formats")
        assert code == 200 and len(fmts["groups"]) == 5

        # Start async scan on showcase corpus
        code, _ = _http_json(base_url, "/api/scan/start", method="POST", payload={"paths": [str(showcase_dir)]}, token=tok)
        assert code == 200

        deadline = time.time() + 45
        scan_state = {}
        while time.time() < deadline:
            _, scan_state = _http_json(base_url, "/api/scan/status")
            if scan_state["status"] in ("completed", "cancelled"):
                break
            time.sleep(0.15)
        assert scan_state["status"] == "completed"
        assert scan_state["matched_3d"] >= 17

        # Dashboard
        _, dash = _http_json(base_url, "/api/dashboard")
        assert dash["total_models"] >= 17
        assert dash["projects_count"] >= 5
        assert dash["wasted_bytes"] > 0

        # Query models + search
        _, models_resp = _http_json(base_url, "/api/models?q=engrenage")
        assert models_resp["total"] >= 1
        step_model = next(m for m in models_resp["items"] if m["ext"] == ".step")
        step_id = step_model["id"]

        # Thumbnail GET & custom snapshot POST
        t_code, t_ct, t_bytes = _http_bytes(base_url, f"/api/models/{step_id}/thumbnail")
        assert t_code == 200 and "image/png" in t_ct and len(t_bytes) > 500

        buf = io.BytesIO()
        Image.new("RGB", (128, 128), (30, 150, 220)).save(buf, format="PNG")
        b64_data = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
        p_code, p_resp = _http_json(base_url, f"/api/models/{step_id}/thumbnail", method="POST", payload={"image_data": b64_data}, token=tok)
        assert p_code == 200 and p_resp["ok"] is True

        # GLB preview stream for OpenCASCADE STEP model
        g_code, g_ct, g_bytes = _http_bytes(base_url, f"/api/models/{step_id}/preview.glb")
        assert g_code == 200 and "model/gltf-binary" in g_ct and g_bytes[:4] == b"glTF"

        # Point cloud JSON for .xyz model
        _, pc_models = _http_json(base_url, "/api/models?ext=.xyz")
        assert pc_models["total"] >= 1
        pc_id = pc_models["items"][0]["id"]
        pc_code, pc_json = _http_json(base_url, f"/api/models/{pc_id}/pointcloud.json")
        assert pc_code == 200 and len(pc_json["positions"]) > 100

        # Projects & Duplicates
        _, projects = _http_json(base_url, "/api/projects")
        assert len(projects["projects"]) >= 5
        assert all(len(p["preview_model_ids"]) >= 1 for p in projects["projects"])

        _, dups = _http_json(base_url, "/api/duplicates")
        assert dups["total_groups"] >= 1 and dups["total_wasted_bytes"] > 0

        # PATCH model + batch + collections + rules + organizer dry-run + reveal dry-run
        _, patched = _http_json(
            base_url,
            f"/api/models/{step_id}",
            method="PATCH",
            payload={"favorite": True, "notes": "Pièce critique", "add_tags": ["Prioritaire"]},
            token=tok,
        )
        assert patched["favorite"] == 1 and patched["notes"] == "Pièce critique"

        _, col = _http_json(base_url, "/api/collections", method="POST", payload={"name": "A Imprimer", "color": "#10b981"}, token=tok)
        cid = col["id"]
        _, batch_res = _http_json(
            base_url,
            "/api/models/batch",
            method="POST",
            payload={"model_ids": [step_id, pc_id], "action": "add_to_collection", "payload": {"collection_id": cid}},
            token=tok,
        )
        assert batch_res["updated"] == 2

        _, rule = _http_json(
            base_url,
            "/api/rules",
            method="POST",
            payload={"pattern_type": "keyword", "pattern": "amphore", "target_theme": "Scans 3D, Science & Médical"},
            token=tok,
        )
        assert rule["id"] > 0
        _, reclass = _http_json(base_url, "/api/rules/reclassify", method="POST", payload={}, token=tok)
        assert reclass["updated"] >= 1

        _, org = _http_json(
            base_url,
            "/api/organize/export",
            method="POST",
            payload={"model_ids": [step_id], "target_root": str(tmp_path / "export_lib"), "dry_run": True},
            token=tok,
        )
        assert org["dry_run"] is True and org["total_files"] == 1

        _, rev = _http_json(base_url, f"/api/models/{step_id}/reveal", method="POST", payload={"dry_run": True}, token=tok)
        assert rev["ok"] is True and "explorer.exe" in rev["command"]
    finally:
        server.shutdown()
        server.server_close()
