"""Tests for Vulkan wgpu PBR thumbnailer, DirectML GPU runtime, and Gemini AI Studio."""

from __future__ import annotations

import base64
import io
import json
import urllib.request
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
import trimesh
from PIL import Image

from backend.ai_studio import (
    DEFAULT_GEMINI_IMAGE_MODEL,
    STUDIO_PRESETS,
    encode_image_data_url,
    enhance_studio_image,
)
from backend.gpu_runtime import (
    detect_gpu_inventory,
    find_ffdnet_model_path,
    get_ort_providers,
    load_gpu_config,
    run_ffdnet_denoise_image,
    save_gpu_config,
)
from backend.gpu_thumbnailer import render_triangles_wgpu
from backend.thumbnails import _render_triangles_view


def test_gpu_config_roundtrip_and_inventory(tmp_path: Path) -> None:
    cfg_path = tmp_path / "gpu_config.json"
    cfg = load_gpu_config(cfg_path)
    assert cfg["renderer_backend"] == "auto"
    assert cfg["ai_device"] == "auto"

    saved = save_gpu_config(
        cfg_path,
        {"renderer_backend": "wgpu", "preferred_adapter": "Intel", "ai_device": "directml", "directml_device_id": 0},
    )
    assert saved["renderer_backend"] == "wgpu"
    assert saved["preferred_adapter"] == "Intel"
    assert saved["ai_device"] == "directml"

    inv = detect_gpu_inventory(saved, refresh=True)
    assert "active_renderer" in inv
    assert "active_ai" in inv
    assert "cuda_note" in inv["active_ai"]

    provs_cpu, mode_cpu, _ = get_ort_providers({"ai_device": "cpu"})
    assert mode_cpu in ("cpu", "unavailable")
    if mode_cpu == "cpu":
        assert provs_cpu == ["CPUExecutionProvider"]


def test_wgpu_pbr_thumbnail_and_cpu_fallback() -> None:
    mesh = trimesh.creation.torus(major_radius=20.0, minor_radius=6.0, major_sections=32, minor_sections=16)
    verts = np.asarray(mesh.vertices, dtype=np.float32)
    faces = np.asarray(mesh.faces, dtype=np.int64)
    fcols = np.tile(np.array([98.0, 174.0, 246.0], dtype=np.float32), (len(faces), 1))

    gpu_img = render_triangles_wgpu(verts, faces, fcols, 256)
    if gpu_img is not None:
        arr = np.asarray(gpu_img)
        assert arr.shape == (256, 256, 4)
        assert int(arr[0, 0, 3]) == 0
        opaque = arr[arr[:, :, 3] > 200]
        assert len(opaque) > 2000
        assert float(opaque[:, :3].std()) > 10.0

    cpu_img = _render_triangles_view(verts, faces, fcols, "maker_mesh", 256, force_cpu=True)
    assert cpu_img.size == (256, 256)


def test_ffdnet_local_gpu_or_graceful_missing(tmp_path: Path) -> None:
    img = Image.fromarray(np.full((64, 64, 3), 140, dtype=np.uint8), mode="RGB")
    if find_ffdnet_model_path() is not None:
        out, meta = run_ffdnet_denoise_image(img, sigma=14.0)
        assert out.size == (64, 64)
        assert meta["engine"] == "ffdnet_gray_onnx"
        assert meta["elapsed_ms"] >= 0.0
    else:
        with pytest.raises(FileNotFoundError):
            run_ffdnet_denoise_image(img, sigma=14.0, extra_model_dirs=[tmp_path])


def test_gemini_studio_rest_header_and_no_url_key_leak(tmp_path: Path) -> None:
    sample = Image.fromarray(np.full((64, 64, 3), 120, dtype=np.uint8), mode="RGB")
    data_url = encode_image_data_url(sample, "PNG")
    out_buf = io.BytesIO()
    Image.fromarray(np.full((64, 64, 3), 210, dtype=np.uint8), mode="RGB").save(out_buf, format="PNG")
    fake_resp_body = json.dumps(
        {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "inlineData": {
                                    "mimeType": "image/png",
                                    "data": base64.b64encode(out_buf.getvalue()).decode("ascii"),
                                }
                            }
                        ]
                    }
                }
            ]
        }
    ).encode("utf-8")

    ai_cfg = tmp_path / "ai_config.json"
    ai_cfg.write_text(
        json.dumps({"provider": "gemini", "api_key": "TEST_SECRET_KEY_123", "image_model": DEFAULT_GEMINI_IMAGE_MODEL}),
        encoding="utf-8",
    )

    captured: dict[str, object] = {}

    class _FakeResp:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self):
            return fake_resp_body

    def _fake_urlopen(req: urllib.request.Request, timeout: float = 90.0):
        captured["url"] = req.full_url
        captured["headers"] = dict(req.header_items())
        captured["payload"] = json.loads(req.data.decode("utf-8"))
        return _FakeResp()

    with patch("urllib.request.urlopen", side_effect=_fake_urlopen):
        res = enhance_studio_image(
            data_url,
            mode="gemini",
            preset="packshot_pla",
            ai_config_path=ai_cfg,
            gpu_config_path=tmp_path / "gpu_config.json",
        )

    assert "TEST_SECRET_KEY_123" not in str(captured["url"])
    headers_lower = {k.lower(): v for k, v in captured["headers"].items()}  # type: ignore[union-attr]
    assert headers_lower.get("x-goog-api-key") == "TEST_SECRET_KEY_123"
    assert captured["payload"]["generationConfig"]["responseModalities"] == ["IMAGE", "TEXT"]  # type: ignore[index]
    assert res["engine"] == "gemini_image"
    assert res["image_data"].startswith("data:image/png;base64,")
    assert "packshot_pla" in STUDIO_PRESETS


def test_local_gpu_studio_polish_without_api_key(tmp_path: Path) -> None:
    sample = Image.fromarray(np.full((64, 64, 3), 100, dtype=np.uint8), mode="RGB")
    res = enhance_studio_image(
        encode_image_data_url(sample, "PNG"),
        mode="local_gpu",
        preset="packshot_pla",
        gpu_config_path=tmp_path / "gpu_config.json",
    )
    assert res["image_data"].startswith("data:image/png;base64,")
    assert res["elapsed_ms"] >= 0.0


def test_gpu_and_ai_studio_http_endpoints_and_security(tmp_path: Path) -> None:
    import http.client
    import threading

    from backend.server import create_server

    srv = create_server(
        "127.0.0.1",
        0,
        data_dir=tmp_path / "data",
        frontend_dir=Path(__file__).resolve().parent.parent / "frontend",
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        # GET /api/system/gpu
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/api/system/gpu")
        r = conn.getresponse()
        body = json.loads(r.read().decode("utf-8"))
        assert r.status == 200
        assert "active_renderer" in body
        assert "studio_presets" in body

        # POST /api/system/gpu without token -> 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("POST", "/api/system/gpu", body=json.dumps({"ai_device": "cpu"}), headers={"Content-Type": "application/json"})
        r = conn.getresponse()
        r.read()
        assert r.status == 403

        # POST /api/system/gpu with untrusted Origin -> 403
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/api/system/gpu",
            body=json.dumps({"ai_device": "cpu"}),
            headers={
                "Content-Type": "application/json",
                "X-PolyVault-Token": srv.api_token,
                "Origin": "http://evil.example",
            },
        )
        r = conn.getresponse()
        r.read()
        assert r.status == 403

        # POST /api/system/gpu with valid token -> 200
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request(
            "POST",
            "/api/system/gpu",
            body=json.dumps({"ai_device": "auto", "renderer_backend": "auto"}),
            headers={"Content-Type": "application/json", "X-PolyVault-Token": srv.api_token},
        )
        r = conn.getresponse()
        data = json.loads(r.read().decode("utf-8"))
        assert r.status == 200
        assert data["config"]["ai_device"] == "auto"
    finally:
        srv.shutdown()
        srv.server_close()
