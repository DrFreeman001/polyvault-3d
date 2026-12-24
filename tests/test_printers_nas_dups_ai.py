"""TDD tests for v1.1: printer fleet, NAS/SMB optimizations, smart duplicates, active-drive telemetry & AI shape classifier."""

from __future__ import annotations

import io
import time
from pathlib import Path

import pytest
import trimesh
from PIL import Image

import backend.scanner as scanner_mod
from backend.ai_classifier import AI_PROVIDERS, classify_shape_with_ai, load_ai_config, save_ai_config
from backend.database import LibraryDatabase
from backend.parsers import parse_3d_file
from backend.printers import OWNER_PRINTERS, check_printer_compatibility, list_printer_presets
from backend.scanner import ScanManager, detect_storage_info
from backend.thumbnails import render_multiview_sheet_png


def test_owner_printer_fleet_and_compatibility() -> None:
    presets = list_printer_presets()
    owner_ids = {p["id"] for p in presets["owner"]}
    assert {"bambu_x1c", "bambu_h2d_x2d", "voron_24_r2_350", "ratrig_vcore41_500"}.issubset(owner_ids)
    assert len(presets["market"]) >= 12

    # 310x310x200 fits H2D/X2D (350x320x325), Voron 350, RatRig 500 — NOT X1C (256^3)
    compat = {c["id"]: c["fits"] for c in check_printer_compatibility(310, 310, 200, OWNER_PRINTERS)}
    assert compat["bambu_x1c"] is False
    assert compat["bambu_h2d_x2d"] is True
    assert compat["voron_24_r2_350"] is True
    assert compat["ratrig_vcore41_500"] is True

    # 460x460x300 fits ONLY RatRig V-Core 4.1 500
    compat_big = {c["id"]: c["fits"] for c in check_printer_compatibility(460, 460, 300, OWNER_PRINTERS)}
    assert compat_big["voron_24_r2_350"] is False
    assert compat_big["ratrig_vcore41_500"] is True


def test_nas_cloud_storage_detection_and_smart_duplicate_recommendations(tmp_path: Path) -> None:
    # Auto-detect UNC SMB & Cloud folders
    assert detect_storage_info(r"\\SynologyNAS\Models3D\part.stl")["tier"] == "nas"
    assert detect_storage_info(r"C:\Users\Maker\OneDrive\Models3D\part.stl")["tier"] == "cloud"

    nas_dir = tmp_path / "nas_share" / "Drone_Project"
    local_dir = tmp_path / "local_pc" / "Downloads"
    cloud_dir = tmp_path / "OneDrive" / "Archive_3D"
    eadir = tmp_path / "nas_share" / "@eaDir"
    for d in (nas_dir, local_dir, cloud_dir, eadir):
        d.mkdir(parents=True)

    mesh = trimesh.creation.cylinder(radius=20.0, height=50.0, sections=24)
    f_nas = nas_dir / "motor_mount.stl"
    f_local = local_dir / "motor_mount_copy.stl"
    f_cloud = cloud_dir / "motor_mount_cloud.stl"
    f_ignored = eadir / "thumb_noise.stl"
    mesh.export(f_nas)
    raw = f_nas.read_bytes()
    f_local.write_bytes(raw)
    f_cloud.write_bytes(raw)
    f_ignored.write_bytes(raw)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    # Register storage tier overrides so tmp_path subdirs simulate NAS / Local / Cloud
    db.set_storage_override(str(tmp_path / "nas_share"), "nas", "Synology SMB")
    db.set_storage_override(str(tmp_path / "local_pc"), "local", "PC Local")
    db.set_storage_override(str(tmp_path / "OneDrive"), "cloud", "OneDrive")

    scanner = ScanManager(db=db, data_dir=data_dir)
    status = scanner.scan_sync([str(tmp_path / "nas_share"), str(tmp_path / "local_pc"), str(tmp_path / "OneDrive")])
    assert status["status"] == "completed"
    assert status["matched_3d"] == 3  # @eaDir excluded!
    assert status["started_at_iso"] != ""
    assert len(status["per_drive"]) == 3
    assert status["total_roots"] == 3

    # Strategy 1: nas_first -> NAS copy recommended, cloud offline notice present
    dups_nas = db.get_duplicates_summary(strategy="nas_first")
    assert dups_nas["total_groups"] == 1
    items = dups_nas["groups"][0]["items"]
    keeper = next(it for it in items if it["recommended_keep"])
    assert keeper["storage_tier"] == "nas"
    assert dups_nas["groups"][0]["has_cloud_copy"] is True

    # Strategy 2: local_first -> Local PC copy recommended
    dups_loc = db.get_duplicates_summary(strategy="local_first")
    keeper_loc = next(it for it in dups_loc["groups"][0]["items"] if it["recommended_keep"])
    assert keeper_loc["storage_tier"] == "local"

    # Safe quarantine moves redundant copy out of active index without losing file
    local_id = next(it["id"] for it in items if it["storage_tier"] == "local")
    q_res = db.quarantine_models([local_id], data_dir / "quarantine")
    assert q_res["quarantined"] == 1
    assert not f_local.exists()
    assert len(list((data_dir / "quarantine").glob("*motor_mount_copy.stl"))) == 1


def test_multiview_sheet_and_ai_shape_classifier(tmp_path: Path) -> None:
    assert {"free_geometry", "gemini", "openai", "anthropic", "openrouter_free", "ollama_local"}.issubset(
        set(AI_PROVIDERS.keys())
    )

    stl_fp = tmp_path / "unlabeled_99412.stl"
    trimesh.creation.cylinder(radius=18.0, height=110.0, sections=32).export(stl_fp)
    parsed = parse_3d_file(stl_fp)

    mv_png = render_multiview_sheet_png(parsed, size=512)
    img = Image.open(io.BytesIO(mv_png))
    assert img.size == (512, 512)

    # Config persistence & API key masking
    cfg_path = tmp_path / "ai_config.json"
    save_ai_config(cfg_path, {"provider": "gemini", "model": "gemini-2.5-flash", "api_key": "AIzaSecretKey1234"})
    masked = load_ai_config(cfg_path, mask_secret=True)
    assert masked["provider"] == "gemini"
    assert masked["api_key_masked"].endswith("1234")
    assert "AIzaSecret" not in masked["api_key_masked"]

    # Free offline geometric shape analysis works with zero API keys
    res = classify_shape_with_ai(
        model_record={
            "path": str(stl_fp),
            "filename": stl_fp.name,
            "ext": ".stl",
            "family": "maker_mesh",
            "dim_x": parsed.dim_x,
            "dim_y": parsed.dim_y,
            "dim_z": parsed.dim_z,
            "volume_cm3": parsed.volume_cm3,
            "face_count": parsed.face_count,
            "body_count": parsed.body_count,
            "is_watertight": parsed.is_watertight,
            "is_point_cloud": False,
        },
        parsed=parsed,
        config={"provider": "free_geometry"},
    )
    assert res["provider"] == "free_geometry"
    assert res["shape_en"] and res["shape_fr"]
    assert res["theme"]
    assert len(res["tags"]) >= 1


def test_engaged_scan_cancel_aborts_fast_and_allows_rescan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "slow_nas_share"
    sample_bytes = trimesh.creation.box((20.0, 20.0, 20.0)).export(file_type="stl")
    assert isinstance(sample_bytes, bytes)
    for i in range(30):
        sub = root / f"folder_{i:02d}"
        sub.mkdir(parents=True)
        (sub / f"part_{i:02d}.stl").write_bytes(sample_bytes)

    orig_valid = scanner_mod.is_valid_3d_file

    def slow_valid(p: Path) -> bool:
        time.sleep(0.08)
        return orig_valid(p)

    monkeypatch.setattr(scanner_mod, "is_valid_3d_file", slow_valid)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "polyvault.db")
    db.set_storage_override(str(root), "nas", "Slow SMB NAS")
    scanner = ScanManager(db=db, data_dir=data_dir)

    try:
        scanner.start_scan([str(root)])
        deadline = time.time() + 2.0
        while time.time() < deadline and scanner.get_status()["status"] != "scanning":
            time.sleep(0.01)

        t0 = time.time()
        cancel_snap = scanner.cancel()
        assert cancel_snap["status"] in ("cancelling", "cancelled")

        cancel_deadline = time.time() + 1.0
        while time.time() < cancel_deadline and scanner.get_status()["status"] != "cancelled":
            time.sleep(0.02)

        final_snap = scanner.get_status()
        assert final_snap["status"] == "cancelled"
        assert (time.time() - t0) < 1.0

        # Ensure a subsequent scan works cleanly after cancellation
        monkeypatch.setattr(scanner_mod, "is_valid_3d_file", orig_valid)
        res2 = scanner.scan_sync([str(root)])
        assert res2["status"] == "completed"
        assert res2["matched_3d"] == 30
    finally:
        if scanner._thread is not None and scanner._thread.is_alive():
            scanner._thread.join(timeout=2.0)
        db.close()
