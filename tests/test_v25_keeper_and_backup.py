"""TDD tests for PolyVault 3D v2.5: smart exclusions, duplicate keeper, quarantine restore, and WAL catalog backup."""

from __future__ import annotations

import gzip
import hashlib
import json
import sqlite3
from pathlib import Path

import trimesh

from backend.backup_sync import create_catalog_backup, list_catalog_backups
from backend.database import LibraryDatabase
from backend.scanner import DEFAULT_EXCLUDED_DIRS, UNRAID_NAS_SYSTEM_SHARES, ScanManager


def test_default_exclusions_and_unraid_nas_depth1_shares(tmp_path: Path) -> None:
    expected_new = {
        ".recycle.bin",
        "program files",
        "program files (x86)",
        "steamlibrary",
        "steamapps",
        "epic games",
        "xboxgames",
        "site-packages",
        ".cargo",
        ".rustup",
        ".cache",
    }
    assert expected_new.issubset(DEFAULT_EXCLUDED_DIRS)
    assert UNRAID_NAS_SYSTEM_SHARES == frozenset({"appdata", "domains", "isos", "system"})

    mesh = trimesh.creation.box((20.0, 20.0, 20.0))

    # NAS root with depth-1 Unraid system shares + nested "system" under a real 3D share
    nas_root = tmp_path / "nas_share"
    (nas_root / "domains").mkdir(parents=True)
    (nas_root / "isos").mkdir(parents=True)
    (nas_root / "system").mkdir(parents=True)
    (nas_root / "3D_Models" / "system").mkdir(parents=True)
    (nas_root / "3D_Models" / "SteamLibrary").mkdir(parents=True)

    mesh.export(nas_root / "domains" / "vm_skip.stl")
    mesh.export(nas_root / "isos" / "iso_skip.stl")
    mesh.export(nas_root / "system" / "sys_skip.stl")
    mesh.export(nas_root / "3D_Models" / "SteamLibrary" / "game_skip.stl")
    kept_nested = nas_root / "3D_Models" / "system" / "bracket.stl"
    mesh.export(kept_nested)

    # Local root: depth-1 "system" and "isos" MUST still be scanned on local tier
    local_root = tmp_path / "local_share"
    (local_root / "system").mkdir(parents=True)
    (local_root / "Program Files").mkdir(parents=True)
    local_kept = local_root / "system" / "gear.stl"
    mesh.export(local_kept)
    mesh.export(local_root / "Program Files" / "app_skip.stl")

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    db.set_storage_override(str(nas_root), "nas", "Unraid NAS")
    scanner = ScanManager(db=db, data_dir=data_dir)

    status = scanner.scan_sync([str(nas_root), str(local_root)])
    assert status["status"] == "completed"

    models = db.query_models({"limit": 100})["items"]
    indexed_names = {m["filename"] for m in models}
    assert indexed_names == {"bracket.stl", "gear.stl"}
    db.close()


def test_smart_duplicate_keeper_wasted_by_drive_auto_quarantine_and_restore(tmp_path: Path) -> None:
    nas_root = tmp_path / "nas_vault"
    local_root = tmp_path / "local_downloads"
    nas_root.mkdir(parents=True)
    local_root.mkdir(parents=True)

    mesh = trimesh.creation.box((30.0, 40.0, 50.0))
    nas_file = nas_root / "dragon.stl"
    local_copy = local_root / "dragon_copy.stl"
    mesh.export(nas_file)
    local_copy.write_bytes(nas_file.read_bytes())
    file_size = nas_file.stat().st_size

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    db.set_storage_override(str(nas_root), "nas", "Unraid")
    scanner = ScanManager(db=db, data_dir=data_dir)
    scanner.scan_sync([str(nas_root), str(local_root)])

    # Check summary fields
    summary = db.get_duplicates_summary(strategy="nas_first")
    assert summary["total_groups"] == 1
    assert summary["total_wasted_bytes"] == file_size
    grp = summary["groups"][0]
    keeper = next(it for it in grp["items"] if it["recommended_keep"])
    redundant = next(it for it in grp["items"] if not it["recommended_keep"])

    assert Path(keeper["path"]) == nas_file
    assert Path(redundant["path"]) == local_copy
    assert summary["wasted_by_drive"] == {redundant["drive"]: file_size}
    assert summary["auto_quarantine_ids"] == [redundant["id"]]
    assert keeper["id"] not in summary["auto_quarantine_ids"]

    # If keeper is offline, auto_quarantine_ids must be empty (safety guard)
    with db._lock:
        db._conn.execute("UPDATE models SET is_offline = 1 WHERE id = ?", (keeper["id"],))
        db._conn.commit()
    summary_offline = db.get_duplicates_summary(strategy="nas_first")
    assert summary_offline["auto_quarantine_ids"] == []

    # Bring keeper back online and quarantine the redundant copy
    with db._lock:
        db._conn.execute("UPDATE models SET is_offline = 0 WHERE id = ?", (keeper["id"],))
        db._conn.commit()

    q_dir = tmp_path / "quarantine"
    q_res = db.quarantine_models([redundant["id"]], q_dir)
    assert q_res["quarantined"] == 1
    assert not local_copy.exists()

    quarantined = db.list_quarantined_models()
    assert len(quarantined) == 1
    assert quarantined[0]["id"] == redundant["id"]
    assert quarantined[0]["filename"] == "dragon_copy.stl"
    assert quarantined[0]["original_path"] == str(local_copy)
    assert quarantined[0]["file_exists"] is True
    assert quarantined[0]["size_bytes"] == file_size

    # Restore directly to original path
    r_res = db.restore_quarantined_models([redundant["id"]])
    assert r_res["restored"] == 1
    assert local_copy.is_file()
    assert db.list_quarantined_models() == []
    restored_model = db.get_model(redundant["id"])
    assert restored_model is not None
    assert restored_model["is_missing"] == 0
    assert "quarantined_to" not in restored_model["extra_meta"]
    assert db.get_duplicates_summary()["total_groups"] == 1

    # Quarantine again, create a collision file at original path, and verify *_restored suffix
    db.quarantine_models([redundant["id"]], q_dir)
    local_copy.write_bytes(b"placeholder_collision")
    r_res2 = db.restore_quarantined_models([redundant["id"]])
    assert r_res2["restored"] == 1
    expected_restored = local_root / "dragon_copy_restored.stl"
    assert expected_restored.is_file()
    reloaded2 = db.get_model(redundant["id"])
    assert reloaded2 is not None
    assert Path(reloaded2["path"]) == expected_restored
    assert reloaded2["filename"] == "dragon_copy_restored.stl"
    db.close()


def test_wal_safe_compressed_catalog_backup_and_retention(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    db_path = data_dir / "library.db"
    db = LibraryDatabase(db_path)

    # Seed two active models and one missing model while DB connection stays open (WAL active)
    src_dir = tmp_path / "models"
    src_dir.mkdir()
    mesh = trimesh.creation.box((15.0, 15.0, 15.0))
    f1 = src_dir / "part1.stl"
    f2 = src_dir / "part2.stl"
    mesh.export(f1)
    mesh.export(f2)

    scanner = ScanManager(db=db, data_dir=data_dir)
    scanner.scan_sync([str(src_dir)])

    backup_dir = tmp_path / "nas_backups"
    res1 = create_catalog_backup(db_path, backup_dir, max_keep=3)
    assert res1["ok"] is True
    assert res1["models_count"] == 2
    assert res1["size_bytes"] > 0
    assert len(res1["sha256"]) == 64

    gz_file = Path(res1["backup_path"])
    assert gz_file.is_file()
    assert hashlib.sha256(gz_file.read_bytes()).hexdigest() == res1["sha256"]

    # Decompress and verify the backed-up SQLite DB is readable and intact
    restored_db = tmp_path / "restored.db"
    with gzip.open(gz_file, "rb") as f_in:
        restored_db.write_bytes(f_in.read())
    conn = sqlite3.connect(str(restored_db))
    try:
        cnt = conn.execute("SELECT COUNT(*) FROM models WHERE is_missing = 0").fetchone()[0]
        assert cnt == 2
    finally:
        conn.close()

    # Create 3 more backups with max_keep=3 -> oldest pruned, 3 kept newest-first
    res2 = create_catalog_backup(db_path, backup_dir, max_keep=3)
    res3 = create_catalog_backup(db_path, backup_dir, max_keep=3)
    res4 = create_catalog_backup(db_path, backup_dir, max_keep=3)

    listed = list_catalog_backups(backup_dir)
    assert len(listed) == 3
    assert [it["filename"] for it in listed] == [res4["filename"], res3["filename"], res2["filename"]]
    assert not Path(res1["backup_path"]).exists()

    manifest = json.loads((backup_dir / "backup_manifest.json").read_text(encoding="utf-8"))
    assert manifest["count"] == 3
    assert len(manifest["backups"]) == 3
    db.close()
