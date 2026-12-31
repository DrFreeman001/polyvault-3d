"""Integration tests for PolyVault 3D Phases 2+3: Draco Studio, in-place SQLite replacement,
3D Before/After linking, 1-click DRC conversion, CLI bridge, and HKCU context menu.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import DracoPy
import trimesh

from backend.server import create_server
from backend.windows_context_menu import (
    get_context_menu_status,
    install_context_menu,
    uninstall_context_menu,
)
from polyvault import try_forward_to_running_server


def _http_json(
    url: str,
    method: str = "GET",
    payload: dict[str, Any] | None = None,
    token: str = "",
) -> tuple[int, Any]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    headers: dict[str, str] = {}
    if payload is not None:
        headers["Content-Type"] = "application/json"
    if token:
        headers["X-PolyVault-Token"] = token
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="ignore")
        try:
            body = json.loads(raw)
        except Exception:
            body = {"raw": raw}
        return exc.code, body


def _write_demo_models(root: Path) -> tuple[Path, Path]:
    root.mkdir(parents=True, exist_ok=True)
    # High-triangle sphere STL (compresses very well with Draco)
    sphere = trimesh.creation.icosphere(subdivisions=3, radius=30.0)
    stl_path = root / "precision_sphere.stl"
    sphere.export(str(stl_path))

    # 3MF model (NEVER_REPLACED container format)
    box = trimesh.creation.box(extents=[40.0, 30.0, 20.0])
    mf_path = root / "slicer_project.3mf"
    box.export(str(mf_path))
    return stl_path, mf_path


def test_draco_estimate_compress_keep_replace_and_cli_bridge(tmp_path: Path) -> None:
    models_dir = tmp_path / "models"
    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    stl_path, mf_path = _write_demo_models(models_dir)

    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    port = server.server_address[1]
    base = f"http://127.0.0.1:{port}"
    tok = server.api_token
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    try:
        server.scanner.scan_sync([str(models_dir)])
        st, listed = _http_json(f"{base}/api/models?limit=50", token=tok)
        assert st == 200 and listed["total"] == 2
        by_ext = {m["ext"]: m for m in listed["items"]}
        stl_m = by_ext[".stl"]
        mf_m = by_ext[".3mf"]

        # 1. Estimate savings (instant + sampled)
        st, est = _http_json(
            f"{base}/api/draco/estimate",
            method="POST",
            payload={"scope": "all", "profile": "lossless", "sample": True},
            token=tok,
        )
        assert st == 200
        assert est["eligible_count"] == 2
        assert est["current_bytes"] > 0
        assert est["saved_bytes"] > 0
        assert est["theoretical_max_error_mm"] == 0.0

        # 2. One-click Studio 3D conversion to .drc
        req = urllib.request.Request(f"{base}/api/models/{stl_m['id']}/convert?target=drc")
        with urllib.request.urlopen(req, timeout=20) as resp:
            assert resp.status == 200
            drc_bytes = resp.read()
        dec = DracoPy.decode(drc_bytes)
        assert len(dec.points) > 0 and len(dec.faces) > 0

        # 3. Compress in "keep" mode (creates .drc alongside, links Before/After 3D compare)
        st, res_keep = _http_json(
            f"{base}/api/draco/compress",
            method="POST",
            payload={
                "scope": "selection",
                "model_ids": [stl_m["id"]],
                "profile": "tolerance",
                "tolerance_mm": 0.01,
                "originals": "keep",
                "sync": True,
            },
            token=tok,
        )
        assert st == 200
        assert res_keep["done_count"] == 1
        assert res_keep["saved_bytes"] > 0
        item0 = res_keep["recent_results"][-1]
        assert item0["can_compare_3d"] is True
        assert item0["src_id"] == stl_m["id"]
        assert item0["dst_id"] != stl_m["id"]
        assert stl_path.is_file()

        # Verify cross-links on both models
        _, dst_model = _http_json(f"{base}/api/models/{item0['dst_id']}", token=tok)
        assert dst_model["ext"] == ".drc"
        assert dst_model["extra_meta"]["draco_source_id"] == stl_m["id"]

        # 4. Replace mode requires confirm_replace=True
        st_no_confirm, _ = _http_json(
            f"{base}/api/draco/compress",
            method="POST",
            payload={"scope": "selection", "model_ids": [stl_m["id"]], "originals": "replace_trash", "sync": True},
            token=tok,
        )
        assert st_no_confirm == 400

        # Attach user metadata (favorite, rating, notes, tag, collection) to STL before in-place replace
        col_st, col = _http_json(
            f"{base}/api/collections",
            method="POST",
            payload={"name": "Draco Keep Meta"},
            token=tok,
        )
        assert col_st in (200, 201)
        _http_json(
            f"{base}/api/collections/{col['id']}/items",
            method="POST",
            payload={"model_ids": [stl_m["id"]]},
            token=tok,
        )
        _http_json(
            f"{base}/api/models/{stl_m['id']}",
            method="PATCH",
            payload={"favorite": True, "rating": 5, "notes": "Keep my notes!", "add_tags": ["cnc-verified"]},
            token=tok,
        )

        # 5. Replace in-place on STL + 3MF: STL is replaced preserving ID & metadata; 3MF is NEVER deleted!
        st_rep, res_rep = _http_json(
            f"{base}/api/draco/compress",
            method="POST",
            payload={
                "scope": "selection",
                "model_ids": [stl_m["id"], mf_m["id"]],
                "profile": "lossless",
                "originals": "replace_trash",
                "confirm_replace": True,
                "sync": True,
            },
            token=tok,
        )
        assert st_rep == 200
        assert not stl_path.exists()  # Original STL safely moved to Recycle Bin or Quarantine
        assert mf_path.is_file()      # 3MF container is NEVER deleted!

        _, updated_stl = _http_json(f"{base}/api/models/{stl_m['id']}", token=tok)
        assert updated_stl["id"] == stl_m["id"]
        assert updated_stl["ext"] == ".drc"
        assert updated_stl["favorite"] == 1
        assert updated_stl["rating"] == 5
        assert updated_stl["notes"] == "Keep my notes!"
        assert any(t["name"] == "cnc-verified" for t in updated_stl["tags"])
        assert any(c["id"] == col["id"] for c in updated_stl["collections"])

        # 6. CLI session forwarding (--open-path & --compress-draco single-file fast path)
        fwd_url = try_forward_to_running_server(data_dir, mf_path, mode="open")
        assert fwd_url is not None and f"#model={mf_m['id']}" in fwd_url

        # New unindexed file in a folder with a sibling: --compress-draco indexes ONLY the clicked file
        solo_dir = tmp_path / "solo_click"
        solo_dir.mkdir()
        clicked_stl = solo_dir / "clicked.stl"
        unclicked_stl = solo_dir / "sibling_ignored.stl"
        trimesh.creation.box(extents=(12.0, 12.0, 12.0)).export(clicked_stl)
        trimesh.creation.box(extents=(18.0, 10.0, 10.0)).export(unclicked_stl)
        draco_fwd = try_forward_to_running_server(data_dir, clicked_stl, mode="draco")
        assert draco_fwd is not None and "#view=models&draco=1&select=" in draco_fwd
        assert server.db.get_model_by_path(str(clicked_stl.resolve())) is not None
        assert server.db.get_model_by_path(str(unclicked_stl.resolve())) is None
    finally:
        server.shutdown()
        server.server_close()


def test_windows_thumbnail_companion_coexistence_isolated(tmp_path: Path) -> None:
    if os.name != "nt":
        return
    import winreg

    from backend.windows_thumbnails import (
        EXPLORER_DRACO_PREVIEW_CLSID,
        ITHUMBNAILPROVIDER_IID,
        install_thumbnail_provider,
        uninstall_thumbnail_provider,
    )

    test_root = r"Software\PolyVault3DTest_ThumbCompanion_Isolated\Classes"
    test_cfg = r"Software\PolyVault3DTest_ThumbCompanion_Isolated\ThumbProvider"
    dummy_dll = tmp_path / "PolyVaultThumbProvider.dll"
    dummy_dll.write_bytes(b"MZ")
    try:
        # Simulate explorer-draco-step-preview registered on .step
        with winreg.CreateKey(
            winreg.HKEY_CURRENT_USER,
            f"{test_root}\\CLSID\\{EXPLORER_DRACO_PREVIEW_CLSID}\\InprocServer32",
        ) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, r"C:\Fake\DracoPreview.dll")
        step_sub = f"{test_root}\\SystemFileAssociations\\.step\\ShellEx\\{ITHUMBNAILPROVIDER_IID}"
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, step_sub) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, EXPLORER_DRACO_PREVIEW_CLSID)

        st = install_thumbnail_provider(
            registry_root=test_root,
            config_subkey=test_cfg,
            dll_path=dummy_dll,
        )
        assert st["companion_installed"] is True
        # .step ShellEx must remain owned by explorer-draco-step-preview!
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, step_sub, 0, winreg.KEY_READ) as k:
            val, _ = winreg.QueryValueEx(k, "")
        assert val.upper() == EXPLORER_DRACO_PREVIEW_CLSID.upper()
    finally:
        uninstall_thumbnail_provider(registry_root=test_root, config_subkey=test_cfg)
        from backend.windows_thumbnails import _delete_tree_hkcu

        _delete_tree_hkcu(winreg, r"Software\PolyVault3DTest_ThumbCompanion_Isolated")


def test_windows_hkcu_context_menu_isolated() -> None:
    if os.name != "nt":
        return
    test_root = r"Software\PolyVault3DTest_CtxMenu_Isolated\Classes"
    try:
        st0 = get_context_menu_status(registry_root=test_root)
        assert st0["supported"] is True and st0["installed"] is False

        st1 = install_context_menu(lang="en", registry_root=test_root)
        assert st1["installed"] is True and st1["registered_count"] == st1["total_expected"]

        st2 = uninstall_context_menu(registry_root=test_root)
        assert st2["installed"] is False and st2["registered_count"] == 0
    finally:
        uninstall_context_menu(registry_root=test_root)
        import winreg

        for sub in (
            r"Software\PolyVault3DTest_CtxMenu_Isolated\Classes\SystemFileAssociations",
            r"Software\PolyVault3DTest_CtxMenu_Isolated\Classes\Directory\shell",
            r"Software\PolyVault3DTest_CtxMenu_Isolated\Classes\Directory",
            r"Software\PolyVault3DTest_CtxMenu_Isolated\Classes",
            r"Software\PolyVault3DTest_CtxMenu_Isolated",
        ):
            try:
                winreg.DeleteKey(winreg.HKEY_CURRENT_USER, sub)
            except OSError:
                pass
