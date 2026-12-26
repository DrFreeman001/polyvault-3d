"""Tests for PolyVault 3D v2.5 REST API endpoints, LAN/Tailscale security, Docker config, and UI hooks."""

from __future__ import annotations

import gzip
import json
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import pytest
import trimesh

from backend import __version__
from backend.server import MIME_MAP, create_server

PROJECT_ROOT = Path(__file__).resolve().parent.parent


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
        with urllib.request.urlopen(req, timeout=8) as resp:
            return resp.status, dict(resp.headers.items()), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers.items()), err.read()


@pytest.fixture()
def v25_server(tmp_path: Path):
    models_dir = tmp_path / "models"
    proj_dir = models_dir / "cyber_kit"
    proj_dir.mkdir(parents=True)

    box = trimesh.creation.box(extents=[40.0, 30.0, 20.0])
    stl_a = proj_dir / "housing_a.stl"
    stl_b = proj_dir / "housing_b.stl"
    box.export(stl_a)
    box.export(stl_b)

    data_dir = tmp_path / "data"
    srv = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=PROJECT_ROOT / "frontend")
    srv.scanner.scan_sync([str(models_dir)])
    port = int(srv.server_address[1])
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield srv, f"http://127.0.0.1:{port}", port
    finally:
        srv.shutdown()
        srv.server_close()
        t.join(timeout=3)


def test_version_ci_and_docker_packaging() -> None:
    assert __version__ == "2.5.0"
    assert MIME_MAP.get(".webp") == "image/webp"

    ci_txt = (PROJECT_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    assert "radiology-dicom" in ci_txt
    assert "main" in ci_txt

    dockerfile = (PROJECT_ROOT / "Dockerfile").read_text(encoding="utf-8")
    assert "python:3.12-slim" in dockerfile
    assert "POLYVAULT_ALLOW_LAN=1" in dockerfile
    assert "8765" in dockerfile
    assert "/data" in dockerfile and "/models" in dockerfile

    dockerignore = (PROJECT_ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert ".git" in dockerignore

    compose = (PROJECT_ROOT / "docker-compose.unraid.yml").read_text(encoding="utf-8")
    assert "POLYVAULT_ALLOW_LAN=1" in compose
    assert "8765:8765" in compose
    assert "/data" in compose and "/models" in compose


def test_lan_and_tailscale_security_with_strict_csrf(v25_server, monkeypatch: pytest.MonkeyPatch) -> None:
    srv, base_url, port = v25_server
    token = srv.api_token

    # Default mode: strict loopback rejects LAN Host
    monkeypatch.delenv("POLYVAULT_ALLOW_LAN", raising=False)
    status, _, _ = _http_req(base_url, "/api/health", headers={"Host": f"192.168.1.42:{port}"})
    assert status == 403

    # LAN/Tailscale mode enabled via POLYVAULT_ALLOW_LAN=1
    monkeypatch.setenv("POLYVAULT_ALLOW_LAN", "1")
    status, _, raw = _http_req(
        base_url,
        "/api/health",
        headers={
            "Host": f"192.168.1.42:{port}",
            "Origin": f"http://192.168.1.42:{port}",
        },
    )
    assert status == 200
    assert json.loads(raw)["version"] == "2.5.0"

    # Tailscale *.ts.net Host + same-host HTTPS Origin
    status, _, _ = _http_req(
        base_url,
        "/api/health",
        headers={
            "Host": "unraid-box.tail1234.ts.net",
            "Origin": "https://unraid-box.tail1234.ts.net",
        },
    )
    assert status == 200

    # Cross-origin mismatch MUST still be rejected in LAN mode
    status, _, _ = _http_req(
        base_url,
        "/api/health",
        headers={
            "Host": f"192.168.1.42:{port}",
            "Origin": "https://evil.example.com",
        },
    )
    assert status == 403

    # Mutating POST without CSRF token MUST still be rejected in LAN mode
    status, _, _ = _http_req(
        base_url,
        "/api/backups/create",
        method="POST",
        body={},
        headers={
            "Host": f"192.168.1.42:{port}",
            "Origin": f"http://192.168.1.42:{port}",
        },
    )
    assert status == 403

    # Mutating POST WITH valid CSRF token succeeds in LAN mode
    status, _, raw = _http_req(
        base_url,
        "/api/backups/create",
        method="POST",
        body={},
        headers={
            "Host": f"192.168.1.42:{port}",
            "Origin": f"http://192.168.1.42:{port}",
            "X-PolyVault-Token": token,
        },
    )
    assert status == 200
    assert json.loads(raw)["ok"] is True


def test_v25_rest_endpoints_and_webp_serving(v25_server) -> None:
    srv, base_url, _ = v25_server
    auth = {"X-PolyVault-Token": srv.api_token}

    # Fetch models
    st, _, raw = _http_req(base_url, "/api/models")
    assert st == 200
    items = json.loads(raw)["items"]
    assert len(items) >= 2
    mid = int(items[0]["id"])

    # Cost estimate
    st, _, raw = _http_req(base_url, f"/api/models/{mid}/cost-estimate?material=PETG&infill_pct=20")
    assert st == 200
    est_payload = json.loads(raw)
    assert est_payload["ok"] is True
    assert est_payload["estimate"]["material"] == "PETG"
    assert est_payload["estimate"]["grams"] > 0

    # Production kits
    st, _, raw = _http_req(base_url, "/api/kits?material=PLA&infill_pct=15")
    assert st == 200
    kits_payload = json.loads(raw)
    assert kits_payload["total"] >= 1
    assert isinstance(kits_payload["kits"], list)

    # Hover sprite WebP serving (pre-seeded cache file verifies endpoint + Content-Type)
    cache_key = Path(items[0]["thumb_path"]).stem if items[0].get("thumb_path") else f"model_{mid}"
    sprite_file = srv.scanner.thumbs_dir / f"{cache_key}_hover4.webp"
    sprite_file.parent.mkdir(parents=True, exist_ok=True)
    sprite_file.write_bytes(b"RIFF\x18\x00\x00\x00WEBPVP8 \x0c\x00\x00\x00\x00\x00\x00\x00")
    st, hdrs, body = _http_req(base_url, f"/api/models/{mid}/hover-sprite.webp")
    assert st == 200
    assert hdrs.get("Content-Type") == "image/webp"
    assert body.startswith(b"RIFF")

    # Duplicates quarantine / auto-quarantine / restore endpoints
    st, _, raw = _http_req(base_url, "/api/duplicates/quarantine")
    assert st == 200
    assert "items" in json.loads(raw)

    st, _, raw = _http_req(base_url, "/api/duplicates/auto-quarantine", method="POST", body={"strategy": "nas_first"}, headers=auth)
    assert st == 200
    assert json.loads(raw)["ok"] is True

    st, _, raw = _http_req(base_url, "/api/duplicates/restore", method="POST", body={"model_ids": []}, headers=auth)
    assert st == 200
    assert "restored" in json.loads(raw)

    # Backups create & list (.db.gz)
    st, _, raw = _http_req(base_url, "/api/backups/create", method="POST", body={"max_keep": 3}, headers=auth)
    assert st == 200
    b_res = json.loads(raw)
    assert b_res["ok"] is True
    b_path = Path(b_res["backup_path"])
    assert b_path.is_file() and b_path.name.endswith(".db.gz")
    with gzip.open(b_path, "rb") as gz:
        assert gz.read(16).startswith(b"SQLite format 3")

    st, _, raw = _http_req(base_url, "/api/backups")
    assert st == 200
    assert len(json.loads(raw)["backups"]) >= 1

    # AI Ollama status & suggest-rules
    st, _, raw = _http_req(base_url, "/api/ai/ollama/status?base_url=http://127.0.0.1:1")
    assert st == 200
    assert "online" in json.loads(raw)

    st, _, raw = _http_req(base_url, "/api/ai/suggest-rules")
    assert st == 200
    assert "suggestions" in json.loads(raw)

    # Draco cold campaign
    st, _, raw = _http_req(base_url, "/api/draco/cold-campaign?min_size_mb=5&min_age_days=30")
    assert st == 200
    assert "eligible_count" in json.loads(raw)

    # System update check
    st, _, raw = _http_req(base_url, "/api/system/update-check?edition=general")
    assert st == 200
    upd = json.loads(raw)
    assert upd["current_version"] == "2.5.0"


def test_v25_frontend_controls_present() -> None:
    html = (PROJECT_ROOT / "frontend" / "index.html").read_text(encoding="utf-8")
    app_js = (PROJECT_ROOT / "frontend" / "js" / "app.js").read_text(encoding="utf-8")
    api_js = (PROJECT_ROOT / "frontend" / "js" / "api.js").read_text(encoding="utf-8")

    for dom_id in (
        "inspector-bom-section",
        "insp-bom-material",
        "btn-insp-visual-pack",
        "ai-ollama-status-bar",
        "btn-ai-suggest-rules",
        "draco-cold-campaign-chip",
        "btn-sys-backup",
        "btn-sys-update-check",
    ):
        assert f'id="{dom_id}"' in html, f"Missing DOM id {dom_id} in index.html"

    assert "btn-group-stacks" in app_js
    assert "hover-sprite.webp" in app_js
    assert "btn-dup-auto-quarantine" in app_js
    assert "dup-quarantine-details" in app_js
    assert "/api/models/${id}/cost-estimate" in api_js
    assert "/api/models/${id}/visual-pack" in api_js
    assert "/api/system/update-check" in api_js
