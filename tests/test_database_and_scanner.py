"""TDD tests for backend.database and backend.scanner."""

from __future__ import annotations

import os
from pathlib import Path

import trimesh

from backend.database import LibraryDatabase
from backend.scanner import ScanManager, browse_directory, export_organized_library, list_system_drives


def test_drives_and_directory_browser(tmp_path: Path) -> None:
    drives = list_system_drives()
    assert len(drives) >= 1
    if os.name == "nt":
        assert any(d["drive"].upper().startswith("C") for d in drives)
    else:
        assert any(d["root"].startswith("/") for d in drives)

    (tmp_path / "ProjA").mkdir()
    trimesh.creation.box((10, 10, 10)).export(tmp_path / "ProjA" / "cube.stl")
    browsed = browse_directory(str(tmp_path))
    assert browsed["path"] == str(tmp_path)
    assert any(d["name"] == "ProjA" for d in browsed["directories"])


def test_scanner_relative_exclusions_incremental_duplicates_and_locks(tmp_path: Path) -> None:
    # Nested inside AppData/Local/Temp on Windows -> ancestor MUST NOT be excluded
    scan_root = tmp_path / "workspace_scan"
    (scan_root / "Drone_FPV" / "stl").mkdir(parents=True)
    (scan_root / "Backup_Disk").mkdir(parents=True)
    (scan_root / "node_modules" / "ignored_pkg").mkdir(parents=True)

    mesh_a = trimesh.creation.box((180.0, 190.0, 50.0))
    mesh_b = trimesh.creation.box((250.0, 100.0, 80.0))

    file_a = scan_root / "Drone_FPV" / "stl" / "chassis_arm.stl"
    file_dup = scan_root / "Backup_Disk" / "chassis_arm_copy.stl"
    file_b = scan_root / "Drone_FPV" / "stl" / "wing_long.stl"
    file_ignored = scan_root / "node_modules" / "ignored_pkg" / "skip_me.stl"

    mesh_a.export(file_a)
    file_dup.write_bytes(file_a.read_bytes())  # exact duplicate
    mesh_b.export(file_b)
    mesh_a.export(file_ignored)

    data_dir = tmp_path / "data"
    db = LibraryDatabase(data_dir / "library.db")
    scanner = ScanManager(db=db, data_dir=data_dir)

    # 1. Initial scan
    status = scanner.scan_sync([str(scan_root)])
    assert status["status"] == "completed"
    assert status["matched_3d"] == 3  # node_modules excluded, 3 real files indexed
    assert status["indexed_new"] == 3

    # 2. Duplicate detection
    dups = db.get_duplicates_summary()
    assert len(dups["groups"]) == 1
    assert dups["groups"][0]["count"] == 2
    assert dups["total_wasted_bytes"] == file_a.stat().st_size

    # 3. Build-plate filter (sorted dims):
    # (180, 190, 50) fits 200x200x200; (250, 100, 80) does NOT fit 200x200x200
    res_200 = db.query_models({"max_dim_mm": (200.0, 200.0, 200.0)})
    assert res_200["total"] == 2  # file_a + file_dup
    res_260 = db.query_models({"max_dim_mm": (260.0, 260.0, 260.0)})
    assert res_260["total"] == 3

    # 4. Incremental rescan skips unchanged files
    status2 = scanner.scan_sync([str(scan_root)])
    assert status2["skipped_unchanged"] == 3
    assert status2["indexed_new"] == 0

    # 5. Manual theme lock survives force_reindex
    model_id = res_200["items"][0]["id"]
    db.update_model_user_fields(model_id, theme="Maison, Rangement & Atelier", favorite=True)
    scanner.scan_sync([str(scan_root)], force_reindex=True)
    reloaded = db.get_model(model_id)
    assert reloaded is not None
    assert reloaded["theme"] == "Maison, Rangement & Atelier"
    assert reloaded["theme_locked"] == 1
    assert reloaded["favorite"] == 1

    # 6. Safe organizer dry_run vs copy
    out_lib = tmp_path / "organized_copy"
    all_ids = [m["id"] for m in db.query_models({})["items"]]
    plan = export_organized_library(db, all_ids, out_lib, dry_run=True)
    assert plan["dry_run"] is True
    assert len(plan["items"]) == 3
    assert not out_lib.exists()

    executed = export_organized_library(db, all_ids, out_lib, dry_run=False)
    assert executed["dry_run"] is False
    assert executed["copied_count"] == 3
    assert all(Path(it["dest_path"]).is_file() for it in executed["items"])
    # Originals remain untouched
    assert file_a.is_file() and file_b.is_file() and file_dup.is_file()
