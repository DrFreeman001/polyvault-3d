"""Unit tests for backend.archive_vfs, backend.integrations, and backend.watcher."""

from __future__ import annotations

import time
import zipfile
from pathlib import Path

import DracoPy
import pytest
import trimesh

from backend.archive_vfs import (
    ARCHIVE_SEP,
    is_virtual_archive_path,
    list_zip_3d_entries,
    materialize_model_path,
    split_archive_path,
    virtual_display_filename,
)
from backend.formats import SUPPORTED_EXTENSIONS
from backend.integrations import (
    convert_model_to_bytes,
    list_external_apps,
    open_models_in_app,
    save_external_apps_config,
)
from backend.watcher import FolderWatchManager


def _make_box_stl_bytes() -> bytes:
    mesh = trimesh.creation.box(extents=(10.0, 10.0, 10.0))
    return bytes(mesh.export(file_type="stl"))


def _make_box_drc_bytes() -> bytes:
    mesh = trimesh.creation.box(extents=(8.0, 8.0, 8.0))
    return bytes(DracoPy.encode(mesh.vertices, mesh.faces))


# ---------------------------------------------------------------------------
# Archive VFS tests
# ---------------------------------------------------------------------------


def test_virtual_path_helpers() -> None:
    assert ARCHIVE_SEP == "::"
    assert not is_virtual_archive_path("C:/models/gear.stl")
    assert not is_virtual_archive_path("archive.zip::")
    assert not is_virtual_archive_path("::member.stl")
    assert is_virtual_archive_path("C:/packs/pack.zip::sub/gear.stl")

    zp, member = split_archive_path("C:/packs/pack.zip::/sub/gear.stl")
    assert zp == Path("C:/packs/pack.zip")
    assert member == "sub/gear.stl"
    assert virtual_display_filename("C:/packs/pack.zip::sub/gear.stl") == "gear.stl"
    assert virtual_display_filename("C:/models/gear.stl") == "gear.stl"

    with pytest.raises(ValueError):
        split_archive_path("C:/models/gear.stl")


def test_list_zip_3d_entries_filters_and_errors(tmp_path: Path) -> None:
    zip_path = tmp_path / "bundle.zip"
    stl_bytes = _make_box_stl_bytes()

    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("models/", "")
        zf.writestr("models/part.stl", stl_bytes)
        zf.writestr("scripts/bracket.cad.py", "from build123d import *\n")
        zf.writestr("scripts/flange.ocp.py", "# ocp\n")
        zf.writestr("scripts/plate.cq.py", "# cq\n")
        zf.writestr("scripts/spacer.b123d.py", "# b123d\n")
        zf.writestr("__MACOSX/models/._part.stl", stl_bytes)
        zf.writestr("models/._hidden.stl", stl_bytes)
        zf.writestr("models/empty.stl", b"")
        zf.writestr("docs/readme.txt", "hello")
        zf.writestr("models/huge.stl", b"x" * 1024)

    entries = list_zip_3d_entries(zip_path, SUPPORTED_EXTENSIONS, max_entry_bytes=900)
    names = {name for name, _ in entries}
    assert names == {
        "models/part.stl",
        "scripts/bracket.cad.py",
        "scripts/flange.ocp.py",
        "scripts/plate.cq.py",
        "scripts/spacer.b123d.py",
    }
    for _, sz in entries:
        assert 0 < sz <= 900

    # Bad zip and missing zip return [] cleanly
    bad_zip = tmp_path / "corrupt.zip"
    bad_zip.write_bytes(b"not a zip archive")
    assert list_zip_3d_entries(bad_zip, SUPPORTED_EXTENSIONS) == []
    assert list_zip_3d_entries(tmp_path / "missing.zip", SUPPORTED_EXTENSIONS) == []


def test_materialize_model_path_regular_and_zip_with_sidecars(tmp_path: Path) -> None:
    disk_file = tmp_path / "cube.stl"
    disk_file.write_bytes(_make_box_stl_bytes())

    with materialize_model_path(str(disk_file)) as resolved:
        assert resolved == disk_file

    zip_path = tmp_path / "scene_pack.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("asset/hero.obj", "mtllib hero.mtl\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n")
        zf.writestr("asset/hero.mtl", "newmtl mat\nmap_Kd albedo.png\n")
        zf.writestr("asset/albedo.png", b"\x89PNG\r\n\x1a\n")
        zf.writestr("other/unrelated.png", b"ignore")

    vpath = f"{zip_path}{ARCHIVE_SEP}asset/hero.obj"
    extracted_dir: Path
    with materialize_model_path(vpath) as extracted_obj:
        extracted_dir = extracted_obj.parent
        assert extracted_obj.is_file()
        assert extracted_obj.name == "hero.obj"
        assert (extracted_dir / "hero.mtl").is_file()
        assert (extracted_dir / "albedo.png").is_file()
        assert not (extracted_dir / "unrelated.png").exists()

    assert not extracted_dir.exists()


# ---------------------------------------------------------------------------
# Integrations & conversion tests
# ---------------------------------------------------------------------------


def test_external_apps_config_and_overrides(tmp_path: Path) -> None:
    cfg = tmp_path / "integrations.json"
    fake_exe = tmp_path / "custom_blender.exe"
    fake_exe.write_bytes(b"MZ")

    apps = save_external_apps_config(cfg, {"blender": str(fake_exe)})
    by_id = {a["id"]: a for a in apps}
    assert set(by_id.keys()) >= {
        "bambu_studio",
        "orca_slicer",
        "prusa_slicer",
        "ultimaker_cura",
        "freecad",
        "blender",
        "openscad",
    }
    assert by_id["blender"]["exe_path"] == str(fake_exe)
    assert by_id["blender"]["installed"] is True

    # Reload from disk
    reloaded = {a["id"]: a for a in list_external_apps(cfg)}
    assert reloaded["blender"]["exe_path"] == str(fake_exe)
    assert reloaded["blender"]["installed"] is True


def test_convert_model_to_bytes_mesh_and_zip(tmp_path: Path) -> None:
    stl_path = tmp_path / "box.stl"
    stl_bytes = _make_box_stl_bytes()
    stl_path.write_bytes(stl_bytes)

    record = {"path": str(stl_path), "filename": "box.stl"}

    glb_bytes, glb_mime, glb_name = convert_model_to_bytes(record, "glb")
    assert glb_bytes[:4] == b"glTF"
    assert glb_mime == "model/gltf-binary"
    assert glb_name == "box.glb"

    threemf_bytes, threemf_mime, threemf_name = convert_model_to_bytes(record, ".3mf")
    assert len(threemf_bytes) > 50
    assert threemf_mime == "model/3mf"
    assert threemf_name == "box.3mf"

    obj_bytes, obj_mime, obj_name = convert_model_to_bytes(record, "obj")
    assert b"v " in obj_bytes
    assert "text/plain" in obj_mime
    assert obj_name == "box.obj"

    with pytest.raises(ValueError):
        convert_model_to_bytes(record, "step")

    # Virtual zip source -> glb
    zip_path = tmp_path / "archive.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("inner/widget.stl", stl_bytes)

    zrecord = {"path": f"{zip_path}::inner/widget.stl", "filename": "widget.stl"}
    z_glb, _, z_name = convert_model_to_bytes(zrecord, "glb")
    assert z_glb[:4] == b"glTF"
    assert z_name == "widget.glb"


def test_open_models_in_app_dry_run_zip_and_draco(tmp_path: Path) -> None:
    cfg = tmp_path / "integrations.json"
    staging = tmp_path / "staging"

    zip_path = tmp_path / "kit.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("parts/part.stl", _make_box_stl_bytes())

    drc_path = tmp_path / "compressed.drc"
    drc_path.write_bytes(_make_box_drc_bytes())

    records = [
        {"path": f"{zip_path}::parts/part.stl", "filename": "part.stl"},
        {"path": str(drc_path), "filename": "compressed.drc"},
    ]

    result = open_models_in_app(
        app_id="orca_slicer",
        model_records=records,
        config_path=cfg,
        staging_dir=staging,
        dry_run=True,
    )

    assert result["ok"] is True
    assert result["app_id"] == "orca_slicer"
    assert len(result["launched_files"]) == 2

    staged_stl = Path(result["launched_files"][0])
    staged_drc_as_stl = Path(result["launched_files"][1])
    assert staged_stl.is_file() and staged_stl.name == "part.stl"
    assert staged_drc_as_stl.is_file() and staged_drc_as_stl.name == "compressed.stl"
    assert result["command"][1:] == result["launched_files"]

    with pytest.raises(ValueError):
        open_models_in_app("unknown_app", records, cfg, staging, dry_run=True)


# ---------------------------------------------------------------------------
# FolderWatchManager tests
# ---------------------------------------------------------------------------


def test_folder_watch_manager_check_once(tmp_path: Path) -> None:
    watch_dir = tmp_path / "library"
    watch_dir.mkdir()
    (watch_dir / "initial.stl").write_bytes(b"solid a\nendsolid a\n")

    busy = False
    events: list[str] = []

    mgr = FolderWatchManager(
        get_folders_fn=lambda: [str(watch_dir)],
        on_folder_changed_fn=lambda p: events.append(p),
        is_busy_fn=lambda: busy,
        poll_sleep=0.1,
    )

    # First sighting records snapshot without firing
    assert mgr.check_once() == []
    assert events == []

    # No change -> no trigger
    assert mgr.check_once() == []

    # Excluded dir changes are ignored
    git_dir = watch_dir / ".git"
    git_dir.mkdir()
    (git_dir / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
    # Note: creating .git itself updates watch_dir's own mtime_ns, so let's reset baseline first
    mgr.check_once()
    events.clear()
    (git_dir / "index").write_bytes(b"123")
    assert mgr.check_once() == []

    # Busy suppresses trigger until idle
    busy = True
    time.sleep(0.02)
    (watch_dir / "new_part.stl").write_bytes(b"solid b\nendsolid b\n")
    assert mgr.check_once() == []
    assert events == []

    busy = False
    triggered = mgr.check_once()
    assert triggered == [str(watch_dir)]
    assert events == [str(watch_dir)]

    # 1-level subdirectory change triggers rescan
    sub = watch_dir / "mech"
    sub.mkdir()
    mgr.check_once()
    events.clear()
    time.sleep(0.02)
    (sub / "bolt.stl").write_bytes(b"solid c\nendsolid c\n")
    assert mgr.check_once() == [str(watch_dir)]
    assert events == [str(watch_dir)]
