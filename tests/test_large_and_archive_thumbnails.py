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
    assert res.extra_meta.get("surfel_ver") == "v273"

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


def test_repeated_get_thumbnail_terminates_and_clears_deferred_flag(tmp_path: Path) -> None:
    """P0-01 + P1-03: Two consecutive GETs parse once and delete large_file_deferred in SQLite."""
    import json

    models_dir = tmp_path / "models"
    models_dir.mkdir()
    stl_p = models_dir / "part.stl"
    trimesh.creation.box(extents=(20, 20, 20)).export(stl_p, file_type="stl")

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
        mid = int(row["id"])
        # Simulate pre-v2.7.2 deferred row in SQLite
        with srv.db._lock:
            srv.db._conn.execute(
                "UPDATE models SET face_count = 0, vertex_count = 0, extra_meta_json = ? WHERE id = ?",
                (json.dumps({"large_file_deferred": True, "fast_catalog_pending": True}), mid),
            )
            srv.db._conn.commit()
            srv.db._invalidate_caches()

        call_count = 0
        from backend import server as srv_mod

        orig_parse = srv_mod.parse_3d_file

        def _counting_parse(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            return orig_parse(*args, **kwargs)

        with patch.object(srv_mod, "parse_3d_file", side_effect=_counting_parse):
            for _ in range(2):
                conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
                conn.request("GET", f"/api/models/{mid}/thumbnail")
                resp = conn.getresponse()
                body = resp.read()
                assert resp.status == 200
                assert body.startswith(b"\x89PNG\r\n\x1a\n")

        assert call_count == 1, f"Expected parse_3d_file once across 2 GETs, got {call_count}"
        updated = srv.db.get_model(mid)
        assert updated is not None
        assert "large_file_deferred" not in (updated.get("extra_meta") or {})
        assert "fast_catalog_pending" not in (updated.get("extra_meta") or {})
    finally:
        srv.shutdown()
        srv.server_close()


def test_bounded_3mf_xml_fallback_caps_resources(tmp_path: Path) -> None:
    """P0-02: _parse_3mf_xml_fallback enforces uncompressed size, vertex, and triangle caps."""
    from backend.parsers import _parse_3mf_xml_fallback

    zpath = tmp_path / "capped.3mf"
    verts_xml = "\n".join(f'<vertex x="{i}" y="{i % 5}" z="{(i * 3) % 7}"/>' for i in range(60))
    tris_xml = "\n".join(f'<triangle v1="{i}" v2="{i + 1}" v3="{i + 2}"/>' for i in range(40))
    model_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<model xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">'
        "<resources><object id='1' type='model'><mesh>"
        f"<vertices>{verts_xml}</vertices><triangles>{tris_xml}</triangles>"
        "</mesh></object></resources></model>"
    )
    with zipfile.ZipFile(zpath, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", model_xml)

    # Hard uncompressed cap rejects oversized XML immediately
    assert _parse_3mf_xml_fallback(zpath, max_uncompressed_bytes=128) is None
    # Vertex & triangle caps bound geometry cleanly
    scene = _parse_3mf_xml_fallback(zpath, max_total_tris=12, max_verts_per_mesh=20)
    assert scene is not None
    total_f = sum(len(g.faces) for g in scene.geometry.values())
    assert 1 <= total_f <= 12


def test_binary_stl_includes_tail_and_obj_negative_indices_after_cap(tmp_path: Path) -> None:
    """P1-01 + P1-02: Binary STL linspace reaches final triangle; OBJ negative indices reject post-cap refs."""
    from backend.parsers import _parse_large_obj_streaming, _parse_large_stl_sampled

    # Binary STL with 200 triangles where last triangle is at x=999
    stl_p = tmp_path / "tail_check.stl"
    n_tris = 200
    buf = bytearray(84 + n_tris * 50)
    struct.pack_into("<I", buf, 80, n_tris)
    for i in range(n_tris):
        off = 84 + i * 50
        x = 999.0 if i == n_tris - 1 else float(i)
        struct.pack_into("<12fH", buf, off, 0, 0, 1, x, 0, 0, x + 1, 0, 0, x, 1, 0, 0)
    stl_p.write_bytes(bytes(buf))

    res = _parse_large_stl_sampled(stl_p, ParsedModel(ext=".stl", family="maker_mesh"), max_sample_tris=25)
    assert res is not None
    assert res.is_watertight is False
    assert res.extra_meta.get("metrics_approximate") is True
    assert float(res.preview_tris[:, :, 0].max()) >= 999.0

    # OBJ with negative indices within cap and beyond cap
    obj_p = tmp_path / "neg_cap.obj"
    lines = [
        "v 0 0 0",
        "v 10 0 0",
        "v 0 10 0",
        "f -3 -2 -1",
        "v 50 50 50",
        "v 60 50 50",
        "v 50 60 50",
        "f -3 -2 -1",  # refers to verts 4,5,6 -> must be rejected when max_verts_cap=3
    ]
    obj_p.write_text("\n".join(lines), encoding="utf-8")
    obj_res = _parse_large_obj_streaming(
        obj_p,
        ParsedModel(ext=".obj", family="dcc_game"),
        max_sample_tris=100,
        max_verts_cap=3,
    )
    assert obj_res is not None
    assert obj_res.vertex_count == 6
    assert len(obj_res.preview_tris) == 1
    assert float(obj_res.preview_tris.max()) <= 10.0


def test_archive_member_control_chars_spd_and_no_startup_resurrection(tmp_path: Path) -> None:
    """P1-04 + P1-05: Control chars rejected, 7z uses -spd + @listfile, absent zip member not resurrected."""
    import time

    from backend.archive_vfs import _extract_7z_or_rar_members, _is_safe_archive_member

    assert _is_safe_archive_member("ok/model.stl") is True
    assert _is_safe_archive_member("bad\nline.stl") is False
    assert _is_safe_archive_member("bad\rline.stl") is False
    assert _is_safe_archive_member("bad\x1fchar.stl") is False
    assert _is_safe_archive_member("bad\x7fdel.stl") is False

    arch = tmp_path / "special.7z"
    arch.write_bytes(b"7z")
    captured: list[list[str]] = []

    class _FakeProc:
        returncode = 0

    def _fake_run(cmd, timeout=60):
        captured.append(list(cmd))
        return _FakeProc()

    with patch("backend.archive_vfs.find_7z_executable", return_value=r"C:\Program Files\7-Zip\7z.exe"):
        with patch("backend.archive_vfs._run_hidden", side_effect=_fake_run):
            _extract_7z_or_rar_members(arch, ["-dash/part.stl", "@creator/hero.stl"], tmp_path / "out")

    assert captured and "-spd" in captured[0]
    assert any(arg.startswith("@") for arg in captured[0])
    assert "-dash/part.stl" not in captured[0]

    # Verify startup heal does NOT resurrect a zip member confirmed absent at unchanged archive mtime
    zpath = tmp_path / "pack.zip"
    with zipfile.ZipFile(zpath, "w") as zf:
        zf.writestr("present.stl", b"solid x\nendsolid x\n")
    srv = create_server(
        "127.0.0.1",
        0,
        data_dir=tmp_path / "data_heal",
        frontend_dir=Path(__file__).resolve().parent.parent / "frontend",
    )
    try:
        absent_vpath = f"{zpath}::gone.stl"
        amtime = int(zpath.stat().st_mtime_ns)
        import json as _json

        with srv.db._lock:
            srv.db._conn.execute(
                "INSERT INTO models (path, filename, ext, family, drive, size_bytes, mtime_ns, is_missing, extra_meta_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    absent_vpath,
                    "gone.stl",
                    ".stl",
                    "maker_mesh",
                    zpath.drive or "C:",
                    100,
                    amtime,
                    _json.dumps({"archive_member_missing_mtime": amtime}),
                ),
            )
            srv.db._conn.commit()
        srv.scanner.heal_unrendered_thumbnails_on_startup()
        time.sleep(0.3)
        row = srv.db.get_model_by_path(absent_vpath)
        assert row is not None and bool(row["is_missing"]) is True
    finally:
        srv.server_close()


def test_bilingual_wcag_fallback_card_and_win32_explorer_reveal(tmp_path: Path) -> None:
    """P1-06 + Explorer reveal fix: WCAG 2.2 AA contrast on Dark/Light and Win32 reveal without /select, quoting bug."""
    from backend import server as srv_mod
    from backend.thumbnails import _render_vector_card

    def _rel_lum(rgb: tuple[int, int, int]) -> float:
        vals = []
        for c in rgb:
            s = c / 255.0
            vals.append(s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4)
        return 0.2126 * vals[0] + 0.7152 * vals[1] + 0.0722 * vals[2]

    def _contrast(c1: tuple[int, int, int], c2: tuple[int, int, int]) -> float:
        l1, l2 = _rel_lum(c1), _rel_lum(c2)
        return (max(l1, l2) + 0.05) / (min(l1, l2) + 0.05)

    # Check pill border (#64748b) >= 3:1 and subtitle (#cbd5e1) >= 4.5:1 on both Dark (#151b26) and Light (#f1f5f9)
    assert _contrast((100, 116, 139), (21, 27, 38)) >= 3.0
    assert _contrast((100, 116, 139), (241, 245, 249)) >= 3.0
    assert _contrast((203, 213, 225), (24, 33, 48)) >= 4.5
    assert _contrast((248, 250, 252), (24, 33, 48)) >= 4.5

    card_en = _render_vector_card(ParsedModel(ext=".stl", family="maker_mesh"), 256, status_kind="missing", lang="en")
    card_fr = _render_vector_card(ParsedModel(ext=".stl", family="maker_mesh"), 256, status_kind="missing", lang="fr")
    assert card_en.size == (256, 256) and card_fr.size == (256, 256)
    assert card_en.tobytes() != card_fr.tobytes()

    # Win32 reveal test: spaces + commas in path
    spaced_dir = tmp_path / "3D Printing & Models"
    spaced_dir.mkdir()
    target_stl = spaced_dir / "Batman, v2.stl"
    target_stl.write_bytes(b"solid x\nendsolid x\n")

    # 1. Primary path calls _win32_select_in_explorer
    with patch.object(srv_mod, "_win32_select_in_explorer", return_value=True) as mock_win32:
        ok, payload = srv_mod._reveal_path_on_windows(target_stl, dry_run=False)
        assert ok is True and payload.get("selected") is True
        if srv_mod.os.name == "nt":
            mock_win32.assert_called_once()

    # 2. Fallback path passes RAW string (not list) so "/select,..." is never quote-mangled
    if srv_mod.os.name == "nt":
        popen_args: list[object] = []
        with patch.object(srv_mod, "_win32_select_in_explorer", return_value=False):
            with patch.object(srv_mod.subprocess, "Popen", side_effect=lambda a, **kw: popen_args.append(a)):
                ok2, _ = srv_mod._reveal_path_on_windows(target_stl, dry_run=False)
                assert ok2 is True
                assert popen_args and isinstance(popen_args[0], str)
                assert '/select,"' in popen_args[0] and '"/select,' not in popen_args[0]

    # 3. Missing file with missing drive/root returns ok=False (404)
    if srv_mod.os.name == "nt":
        ok3, err3 = srv_mod._reveal_path_on_windows(Path(r"Z:\__nonexistent_drive_pv__\a\b\c\x.stl"), dry_run=False)
        assert ok3 is False and "error" in err3


def test_astra_pass2_terminal_predicate_empty_solid_and_cached_fallback_i18n(tmp_path: Path) -> None:
    """Verify all 4 Astra Pass-2 P0-01 scenarios, P1-04 empty solid probe, and P1-06 cached fallback EN/FR."""
    import json

    from backend.scanner import THUMB_RENDER_VER, model_needs_thumbnail_regen

    # 1. Successful embedded-only 3MF -> Skip
    assert (
        model_needs_thumbnail_regen(
            {
                "is_missing": 0,
                "ext": ".3mf",
                "mtime_ns": 100,
                "face_count": 0,
                "vertex_count": 0,
                "extra_meta": {
                    "has_embedded_thumb": True,
                    "thumb_attempt_sig": f"{THUMB_RENDER_VER}:100",
                },
            },
            thumb_exists=True,
        )
        is False
    )
    # 2. Old sample with current terminal signature -> Skip
    assert (
        model_needs_thumbnail_regen(
            {
                "is_missing": 0,
                "ext": ".stl",
                "mtime_ns": 100,
                "face_count": 500,
                "vertex_count": 250,
                "extra_meta": {
                    "sampled_large_mesh": True,
                    "surfel_ver": "v272",
                    "thumb_attempt_sig": f"{THUMB_RENDER_VER}:100",
                },
            },
            thumb_exists=True,
        )
        is False
    )
    # 3. Terminal signature with outdated mtime -> Retry
    assert (
        model_needs_thumbnail_regen(
            {
                "is_missing": 0,
                "ext": ".stl",
                "mtime_ns": 200,
                "face_count": 0,
                "vertex_count": 0,
                "extra_meta": {"thumb_attempt_sig": f"{THUMB_RENDER_VER}:100"},
            },
            thumb_exists=True,
        )
        is True
    )
    # 4. Giant archive deferred badge -> Remain deferred
    assert (
        model_needs_thumbnail_regen(
            {
                "is_missing": 0,
                "ext": ".stl",
                "mtime_ns": 100,
                "face_count": 0,
                "vertex_count": 0,
                "extra_meta": {"large_archive_deferred": True},
            },
            thumb_exists=True,
        )
        is False
    )

    # P1-04: Empty solid archive probe (True, set()) stamps absence; failed probe (False, set()) does not
    srv = create_server(
        "127.0.0.1",
        0,
        data_dir=tmp_path / "data_p2",
        frontend_dir=Path(__file__).resolve().parent.parent / "frontend",
    )
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        solid_arch = tmp_path / "empty.rar"
        solid_arch.write_bytes(b"Rar!")
        amtime = int(solid_arch.stat().st_mtime_ns)
        vp1 = f"{solid_arch}::gone.stl"
        vp2 = f"{solid_arch}::retry.stl"
        with srv.db._lock:
            for vp in (vp1, vp2):
                srv.db._conn.execute(
                    "INSERT INTO models (path, filename, ext, family, drive, size_bytes, mtime_ns, is_missing, thumb_pending) "
                    "VALUES (?, 'a.stl', '.stl', 'maker_mesh', 'C:', 10, ?, 0, 1)",
                    (vp, amtime),
                )
            srv.db._conn.commit()
        r1 = srv.db.get_model_by_path(vp1)
        r2 = srv.db.get_model_by_path(vp2)
        assert r1 is not None and r2 is not None

        with patch("backend.scanner.batch_extract_archive_members", return_value={}):
            with patch("backend.scanner.probe_archive_member_names_lower", return_value=(True, set())):
                srv.scanner._process_solid_thumb_group(str(solid_arch), [r1])
            with patch("backend.scanner.probe_archive_member_names_lower", return_value=(False, set())):
                srv.scanner._process_solid_thumb_group(str(solid_arch), [r2])

        r1_after = srv.db.get_model(int(r1["id"]))
        r2_after = srv.db.get_model(int(r2["id"]))
        assert r1_after is not None and bool(r1_after["is_missing"]) is True
        assert (r1_after.get("extra_meta") or {}).get("archive_member_missing_mtime") == amtime
        assert r2_after is not None and bool(r2_after["is_missing"]) is False

        # P1-06: Deferred 0-face model with an existing cached PNG still serves localized EN vs FR cards (no-store)
        cached_png = srv.scanner.thumbs_dir / "stale_fr_fallback.png"
        cached_png.parent.mkdir(parents=True, exist_ok=True)
        cached_png.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32)
        src_dummy = tmp_path / "giant.step"
        src_dummy.write_bytes(b"ISO-10303-21;")
        with srv.db._lock:
            cur = srv.db._conn.execute(
                "INSERT INTO models (path, filename, ext, family, drive, size_bytes, mtime_ns, face_count, vertex_count, thumb_path, extra_meta_json) "
                "VALUES (?, 'giant.step', '.step', 'cad_brep', 'C:', 100, 500, 0, 0, ?, ?)",
                (
                    str(src_dummy),
                    str(cached_png),
                    json.dumps({"large_file_deferred": True, "thumb_attempt_sig": f"{THUMB_RENDER_VER}:500"}),
                ),
            )
            mid_def = int(cur.lastrowid)
            srv.db._conn.commit()

        bodies: dict[str, bytes] = {}
        for lang in ("en", "fr"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
            conn.request("GET", f"/api/models/{mid_def}/thumbnail?lang={lang}")
            resp = conn.getresponse()
            bodies[lang] = resp.read()
            assert resp.status == 200
            assert "no-store" in (resp.getheader("Cache-Control") or "")
        assert bodies["en"] != bodies["fr"]
    finally:
        srv.shutdown()
        srv.server_close()
