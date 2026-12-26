"""Tests for v2.5 AI Ollama discovery, rule learning, NAS Draco campaign planner, and GitHub auto-updater."""

from __future__ import annotations

import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from backend.ai_classifier import probe_ollama_local, suggest_rules_from_locked_models
from backend.auto_updater import check_github_update, parse_semver
from backend.draco_engine import plan_nas_cold_draco_campaign


def _start_json_server(payload: Any, status: int = 200) -> tuple[ThreadingHTTPServer, str]:
    body = json.dumps(payload).encode("utf-8")

    class _Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, f"http://127.0.0.1:{port}"


# --- 3a: Ollama discovery & locked-model rule learning ---


def test_probe_ollama_local_online_identifies_vision_models() -> None:
    payload = {
        "models": [
            {"name": "llama3.1:8b"},
            {"name": "llava:13b"},
            {"name": "qwen2.5vl:7b"},
            {"name": "nomic-embed-text:latest"},
            {"name": "moondream:latest"},
        ]
    }
    server, url = _start_json_server(payload)
    try:
        res = probe_ollama_local(base_url=url + "/", timeout_sec=2.0)
    finally:
        server.shutdown()
        server.server_close()

    assert res["online"] is True
    assert res["base_url"] == url
    assert "llama3.1:8b" in res["models"]
    assert res["vision_models"] == ["llava:13b", "qwen2.5vl:7b", "moondream:latest"]
    assert res["recommended_model"] == "qwen2.5vl:7b"


def test_probe_ollama_local_online_without_vision_models() -> None:
    server, url = _start_json_server({"models": [{"name": "mistral:7b"}]})
    try:
        res = probe_ollama_local(base_url=url, timeout_sec=2.0)
    finally:
        server.shutdown()
        server.server_close()

    assert res["online"] is True
    assert res["models"] == ["mistral:7b"]
    assert res["vision_models"] == []
    assert res["recommended_model"] == ""


def test_probe_ollama_local_offline_returns_clean_dict() -> None:
    res = probe_ollama_local(base_url="http://127.0.0.1:1", timeout_sec=0.2)
    assert res == {
        "online": False,
        "base_url": "http://127.0.0.1:1",
        "models": [],
        "vision_models": [],
        "recommended_model": "",
    }


def test_suggest_rules_from_locked_models_filters_and_ranks() -> None:
    models = [
        # High-support locked models for "voron" (3/3 = 1.0) and "stealthburner" (2/2 = 1.0)
        {
            "path": r"D:\STL\Voron_Parts\voron_stealthburner_final_v1.stl",
            "filename": "voron_stealthburner_final_v1.stl",
            "theme": "Imprimantes 3D & Accessoires",
            "theme_locked": 1,
        },
        {
            "path": r"D:\STL\Voron\stealthburner_body_print_v2.stl",
            "filename": "stealthburner_body_print_v2.stl",
            "theme": "Imprimantes 3D & Accessoires",
            "theme_locked": 1,
        },
        {
            "path": r"D:\STL\Voron\voron_gantry_part.stl",
            "filename": "voron_gantry_part.stl",
            "theme": "Imprimantes 3D & Accessoires",
            "theme_locked": 1,
        },
        # Ambiguous token "bracket" (1/2 = 0.5 < 0.85) -> excluded
        {
            "path": r"D:\STL\Misc\bracket_alpha.stl",
            "filename": "bracket_alpha.stl",
            "theme": "Mécanique & Ingénierie CAO",
            "theme_locked": 1,
        },
        {
            "path": r"D:\STL\Misc\bracket_beta.stl",
            "filename": "bracket_beta.stl",
            "theme": "Maison, Rangement & Atelier",
            "theme_locked": 1,
        },
        # Unlocked models -> must be ignored completely
        {
            "path": r"D:\STL\Dragon\dragon_wing.stl",
            "filename": "dragon_wing.stl",
            "theme": "Figurines, Personnages & Cosplay",
            "theme_locked": 0,
        },
        {
            "path": r"D:\STL\Dragon\dragon_tail.stl",
            "filename": "dragon_tail.stl",
            "theme": "Figurines, Personnages & Cosplay",
            "theme_locked": 0,
        },
        # Single-model duplicate token in folder + filename -> only 1 model occurrence, not 2
        {
            "path": r"D:\STL\Unicorn\unicorn_horn.stl",
            "filename": "unicorn_horn.stl",
            "theme": "Figurines, Personnages & Cosplay",
            "theme_locked": 1,
        },
    ]

    suggestions = suggest_rules_from_locked_models(models, existing_patterns={"StealthBurner"})
    patterns = [s["pattern"] for s in suggestions]

    assert "voron" in patterns
    assert "stealthburner" not in patterns  # excluded by existing_patterns (case-insensitive)
    assert "bracket" not in patterns  # low precision (0.5)
    assert "dragon" not in patterns  # unlocked models ignored
    assert "unicorn" not in patterns  # only 1 model occurrence
    # Stopwords must never appear
    for sw in ("stl", "models", "files", "print", "part", "final", "v1", "v2"):
        assert sw not in patterns

    voron_rule = next(s for s in suggestions if s["pattern"] == "voron")
    assert voron_rule == {
        "pattern": "voron",
        "theme": "Imprimantes 3D & Accessoires",
        "support_count": 3,
        "precision": 1.0,
    }


def test_suggest_rules_sorting_order() -> None:
    models = [
        {"path": r"C:\A\cranial_a.stl", "filename": "cranial_a.stl", "theme": "Médical", "theme_locked": 1},
        {"path": r"C:\A\cranial_b.stl", "filename": "cranial_b.stl", "theme": "Médical", "theme_locked": 1},
        {"path": r"C:\A\cranial_c.stl", "filename": "cranial_c.stl", "theme": "Médical", "theme_locked": 1},
        {"path": r"C:\B\dental_a.stl", "filename": "dental_a.stl", "theme": "Médical", "theme_locked": 1},
        {"path": r"C:\B\dental_b.stl", "filename": "dental_b.stl", "theme": "Médical", "theme_locked": 1},
    ]
    res = suggest_rules_from_locked_models(models)
    assert [r["pattern"] for r in res] == ["cranial", "dental"]
    assert res[0]["support_count"] == 3
    assert res[1]["support_count"] == 2


# --- 3b: NAS cold-archive Draco campaign planner ---


def test_plan_nas_cold_draco_campaign_filtering_and_aggregation() -> None:
    now_ns = time.time_ns()
    old_ns = now_ns - int(60 * 86400 * 1_000_000_000)
    recent_ns = now_ns - int(5 * 86400 * 1_000_000_000)
    mb = 1048576

    models = [
        # Eligible NAS STL, 20 MB, 60 days old
        {
            "id": 1,
            "path": r"Z:\Archive\big_hull.stl",
            "filename": "big_hull.stl",
            "drive": "Z:",
            "storage_tier": "nas",
            "ext": ".stl",
            "size_bytes": 20 * mb,
            "mtime_ns": old_ns,
            "is_missing": 0,
        },
        # Eligible NAS OBJ, 50 MB, mtime_ns=0 (unknown mtime allowed)
        {
            "id": 2,
            "path": r"Y:\Cold\giant_statue.obj",
            "filename": "giant_statue.obj",
            "drive": "Y:",
            "storage_tier": "nas",
            "ext": ".obj",
            "size_bytes": 50 * mb,
            "mtime_ns": 0,
            "is_missing": 0,
        },
        # Excluded: too recent (5 days < 30)
        {
            "id": 3,
            "path": r"Z:\Archive\fresh.stl",
            "filename": "fresh.stl",
            "drive": "Z:",
            "storage_tier": "nas",
            "ext": ".stl",
            "size_bytes": 15 * mb,
            "mtime_ns": recent_ns,
            "is_missing": 0,
        },
        # Excluded: too small (2 MB < 5 MB)
        {
            "id": 4,
            "path": r"Z:\Archive\tiny.stl",
            "filename": "tiny.stl",
            "drive": "Z:",
            "storage_tier": "nas",
            "ext": ".stl",
            "size_bytes": 2 * mb,
            "mtime_ns": old_ns,
            "is_missing": 0,
        },
        # Excluded: non-replaceable format (.3mf)
        {
            "id": 5,
            "path": r"Z:\Archive\plate.3mf",
            "filename": "plate.3mf",
            "drive": "Z:",
            "storage_tier": "nas",
            "ext": ".3mf",
            "size_bytes": 30 * mb,
            "mtime_ns": old_ns,
            "is_missing": 0,
        },
        # Excluded: virtual archive path
        {
            "id": 6,
            "path": r"Z:\Archive\pack.zip::inner.stl",
            "filename": "inner.stl",
            "drive": "Z:",
            "storage_tier": "nas",
            "ext": ".stl",
            "size_bytes": 25 * mb,
            "mtime_ns": old_ns,
            "is_missing": 0,
        },
        # Excluded: missing file
        {
            "id": 7,
            "path": r"Z:\Archive\gone.stl",
            "filename": "gone.stl",
            "drive": "Z:",
            "storage_tier": "nas",
            "ext": ".stl",
            "size_bytes": 25 * mb,
            "mtime_ns": old_ns,
            "is_missing": 1,
        },
        # Excluded for tier_filter='nas', included for tier_filter='all'
        {
            "id": 8,
            "path": r"D:\Local\local_mesh.ply",
            "filename": "local_mesh.ply",
            "drive": "D:",
            "storage_tier": "local",
            "ext": ".ply",
            "size_bytes": 10 * mb,
            "mtime_ns": old_ns,
            "is_missing": 0,
        },
    ]

    nas_plan = plan_nas_cold_draco_campaign(models, min_size_mb=5.0, min_age_days=30, tier_filter="nas")
    assert nas_plan["eligible_count"] == 2
    assert nas_plan["model_ids"] == [2, 1]  # sorted by estimated_saved_bytes DESC
    assert nas_plan["current_bytes"] == 70 * mb
    assert nas_plan["estimated_after_bytes"] < nas_plan["current_bytes"]
    assert nas_plan["estimated_saved_bytes"] == nas_plan["current_bytes"] - nas_plan["estimated_after_bytes"]
    assert nas_plan["estimated_saved_gb"] == round(nas_plan["estimated_saved_bytes"] / float(1024**3), 3)
    assert set(nas_plan["by_drive"].keys()) == {"Y:", "Z:"}
    assert nas_plan["by_drive"]["Y:"]["count"] == 1
    assert nas_plan["by_drive"]["Z:"]["count"] == 1
    assert len(nas_plan["candidates"]) == 2
    assert nas_plan["candidates"][0]["id"] == 2

    all_plan = plan_nas_cold_draco_campaign(models, min_size_mb=5.0, min_age_days=30, tier_filter="all")
    assert all_plan["eligible_count"] == 3
    assert set(all_plan["model_ids"]) == {1, 2, 8}
    assert "D:" in all_plan["by_drive"]


# --- 3c: GitHub Releases auto-updater ---


def test_parse_semver() -> None:
    assert parse_semver("v2.5.0") == (2, 5, 0)
    assert parse_semver("2.4.1") == (2, 4, 1)
    assert parse_semver("2.5") == (2, 5, 0)
    assert parse_semver("v3.1.2-beta.1") == (3, 1, 2)
    assert parse_semver("invalid") == (0, 0, 0)
    assert parse_semver("") == (0, 0, 0)


def test_check_github_update_general_and_radiology_editions() -> None:
    gen_sha = "a" * 64
    rad_sha = "b" * 64
    release_payload = {
        "tag_name": "v2.5.0",
        "html_url": "https://github.com/DrFreeman001/polyvault-3d/releases/tag/v2.5.0",
        "body": f"Checksums:\n{rad_sha}  PolyVault3D-Radiology-2.5.0-setup.exe\n",
        "assets": [
            {
                "name": "PolyVault3D-2.5.0-setup.exe",
                "browser_download_url": "https://example.invalid/PolyVault3D-2.5.0-setup.exe",
                "digest": f"sha256:{gen_sha}",
            },
            {
                "name": "PolyVault3D-Radiology-2.5.0-setup.exe",
                "browser_download_url": "https://example.invalid/PolyVault3D-Radiology-2.5.0-setup.exe",
            },
        ],
    }
    server, url = _start_json_server(release_payload)
    try:
        gen = check_github_update("2.4.0", edition="general", api_url=url, timeout_sec=2.0)
        rad = check_github_update("2.4.0", edition="radiology", api_url=url, timeout_sec=2.0)
        same = check_github_update("2.5.0", edition="general", api_url=url, timeout_sec=2.0)
    finally:
        server.shutdown()
        server.server_close()

    assert gen["ok"] is True
    assert gen["update_available"] is True
    assert gen["current_version"] == "2.4.0"
    assert gen["latest_version"] == "2.5.0"
    assert gen["edition"] == "general"
    assert gen["asset_name"] == "PolyVault3D-2.5.0-setup.exe"
    assert gen["download_url"] == "https://example.invalid/PolyVault3D-2.5.0-setup.exe"
    assert gen["sha256"] == gen_sha
    assert gen["release_url"] == "https://github.com/DrFreeman001/polyvault-3d/releases/tag/v2.5.0"
    assert gen["error"] == ""

    assert rad["ok"] is True
    assert rad["update_available"] is True
    assert rad["edition"] == "radiology"
    assert rad["asset_name"] == "PolyVault3D-Radiology-2.5.0-setup.exe"
    assert rad["download_url"] == "https://example.invalid/PolyVault3D-Radiology-2.5.0-setup.exe"
    assert rad["sha256"] == rad_sha

    assert same["ok"] is True
    assert same["update_available"] is False


def test_check_github_update_offline_handles_error_cleanly() -> None:
    res = check_github_update(
        "2.4.0",
        edition="general",
        api_url="http://127.0.0.1:1/releases/latest",
        timeout_sec=0.2,
    )
    assert res["ok"] is False
    assert res["update_available"] is False
    assert res["current_version"] == "2.4.0"
    assert res["latest_version"] == ""
    assert res["asset_name"] == ""
    assert res["download_url"] == ""
    assert res["sha256"] == ""
    assert res["error"] != ""
