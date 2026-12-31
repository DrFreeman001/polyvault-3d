"""Regression tests for giant >120 MB STL/OBJ sampling, Deflate64 ZIP fallback, 7z arg order, and missing-file fallback."""

from __future__ import annotations

import http.client
import struct
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

import trimesh

from backend.archive_vfs import batch_extract_archive_members, materialize_model_path
from backend.parsers import ParsedModel, _parse_large_obj_streaming, _parse_large_stl_memmap
from backend.server import create_server
from backend.thumbnails import generate_model_thumbnail


def test_giant_binary_stl_memmap_sampler_and_pbr_thumb(tmp_path: Path) -> None:
    mesh = trimesh.creation.icosphere(subdivisions=3, radius=30.0)
    stl_path = tmp_path / "giant_helmet.stl"
    mesh.export(stl_path, file_type="stl")

    parsed = ParsedModel(ext=".stl", family="maker_mesh")
    res = _parse_large_stl_memmap(stl_path, parsed, max_sample_tris=500)
    assert res is not None
    assert res.can_render_3d is True
    assert res.face_count == len(mesh.faces)
    assert res.preview_tris is not None and 0 < len(res.preview_tris) <= 500
    assert res.extra_meta.get("sampled_large_mesh") is True
    assert not res.extra_meta.get("large_file_deferred")

    thumb_out = tmp_path / "thumb.png"
    generate_model_thumbnail(res, thumb_out, size=256)
    assert thumb_out.is_file() and thumb_out.stat().st_size > 1000


def test_giant_obj_streaming_sampler(tmp_path: Path) -> None:
    mesh = trimesh.creation.box(extents=(20.0, 30.0, 40.0))
    obj_path = tmp_path / "giant_armor.obj"
    mesh.export(obj_path, file_type="obj")

    parsed = ParsedModel(ext=".obj", family="dcc_game")
    res = _parse_large_obj_streaming(obj_path, parsed, max_sample_tris=500)
    assert res is not None
    assert res.can_render_3d is True
    assert res.face_count >= len(mesh.faces)
    assert res.dim_x == 20.0 and res.dim_y == 30.0 and res.dim_z == 40.0
    assert res.preview_tris is not None and len(res.preview_tris) > 0


def test_deflate64_zip_notimplemented_falls_back_to_7z(tmp_path: Path) -> None:
    zp = tmp_path / "deflate64_cosplay.zip"
    stl_bytes = b"hdr" + b"\x00" * 77 + struct.pack("<I", 1) + b"\x00" * 50
    with zipfile.ZipFile(zp, "w") as zf:
        zf.writestr("armor/part.stl", stl_bytes)

    def _fake_extract(archive_path: Path, members: list[str], tmp_dir: Path) -> None:
        (tmp_dir / "part.stl").write_bytes(stl_bytes)

    with patch("backend.archive_vfs._safe_extract_zip_member", side_effect=NotImplementedError("Deflate64")), patch(
        "backend.archive_vfs._extract_7z_or_rar_members", side_effect=_fake_extract
    ) as mock_7z:
        with materialize_model_path(f"{zp}::armor/part.stl") as extracted:
            assert extracted.is_file()
            assert extracted.read_bytes() == stl_bytes
    assert mock_7z.called


def test_7z_batch_extract_puts_archive_before_listfile(tmp_path: Path) -> None:
    arch = tmp_path / "bundle.rar"
    arch.write_bytes(b"Rar!")
    captured_cmds: list[list[str]] = []

    def _fake_run(cmd: list[str], timeout: int = 30):
        captured_cmds.append(list(cmd))

        class _P:
            returncode = 0
            stdout = ""
            stderr = ""

        return _P()

    with patch("backend.archive_vfs.find_7z_executable", return_value="7z.exe"), patch(
        "backend.archive_vfs._run_hidden", side_effect=_fake_run
    ):
        batch_extract_archive_members(arch, ["Folder/model.obj"], tmp_path / "out")

    assert captured_cmds, "Expected 7z command to be called"
    cmd = captured_cmds[0]
    arch_idx = cmd.index(str(arch.resolve()))
    list_idx = next(i for i, a in enumerate(cmd) if a.startswith("@"))
    assert arch_idx < list_idx, f"7z requires archive before @listfile, got: {cmd}"


def test_missing_file_thumbnail_returns_200_fallback_not_500(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    models_dir.mkdir()
    stl_p = models_dir / "ephemeral.stl"
    trimesh.creation.box(extents=(10, 10, 10)).export(stl_p, file_type="stl")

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
        srv.scanner.scan_sync([str(models_dir)])
        row = srv.db.query_models({"limit": 5})["items"][0]
        mid = row["id"]
        # Delete source file AND cached thumbnail to simulate vanished temp file
        stl_p.unlink()
        if row.get("thumb_path") and Path(row["thumb_path"]).is_file():
            Path(row["thumb_path"]).unlink()

        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", f"/api/models/{mid}/thumbnail")
        resp = conn.getresponse()
        body = resp.read()
        assert resp.status == 200
        assert body.startswith(b"\x89PNG\r\n\x1a\n")
    finally:
        srv.shutdown()
        srv.server_close()


def test_giant_ascii_stl_sampled_and_solid_surfel_coverage(tmp_path: Path) -> None:
    import numpy as np
    from PIL import Image

    from backend.parsers import _parse_large_stl_sampled

    mesh = trimesh.creation.icosphere(subdivisions=4, radius=40.0)
    ascii_stl = tmp_path / "giant_ascii.stl"
    exported = mesh.export(file_type="stl_ascii")
    ascii_stl.write_bytes(exported.encode("utf-8") if isinstance(exported, str) else exported)

    parsed = ParsedModel(ext=".stl", family="maker_mesh")
    res = _parse_large_stl_sampled(ascii_stl, parsed, max_sample_tris=5_120)
    assert res is not None
    assert res.can_render_3d is True
    assert res.face_count > 0
    assert res.extra_meta.get("sampled_large_mesh") is True
    assert res.extra_meta.get("surfel_v272") is True

    # Simulate a 500k-face giant sculpt where each sampled micro-triangle is shrunk 25x around its centroid
    tris = res.preview_tris.copy()
    centroids = tris.mean(axis=1, keepdims=True)
    res.preview_tris = centroids + (tris - centroids) * 0.04
    res.face_count = 500_000

    out_png = tmp_path / "solid_surfel.png"
    generate_model_thumbnail(res, out_png, size=256)
    img = Image.open(out_png).convert("RGBA")
    arr = np.asarray(img)
    # Upper 75% excludes ground contact shadow; surfel inflation must produce a solid shaded silhouette
    opaque_body_px = int((arr[:192, :, 3] > 180).sum())
    assert opaque_body_px > 3500, f"Expected solid surfel coverage > 3500 px, got {opaque_body_px}"
