"""Security regression tests (C1, C2, M1, M2) and 50,000-model scalability benchmarks (H1, H2, M3)."""

from __future__ import annotations

import http.client
import json
import threading
import time
import zipfile
from pathlib import Path

from backend.database import LibraryDatabase
from backend.parametric import _is_pycad_file
from backend.server import create_server


def _raw_request(
    port: int,
    method: str,
    path: str,
    *,
    body: bytes | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict]:
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        hdrs = dict(headers or {})
        conn.request(method, path, body=body, headers=hdrs)
        resp = conn.getresponse()
        raw = resp.read().decode("utf-8", errors="ignore")
        try:
            data = json.loads(raw) if raw else {}
        except Exception:
            data = {"raw": raw}
        return resp.status, data
    finally:
        conn.close()


def test_c2_csrf_dns_rebinding_origin_and_unc_exe_blocked(tmp_path: Path) -> None:
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=tmp_path / "data", frontend_dir=frontend_dir)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # 1. DNS rebinding Host attack rejected on GET
        st, _ = _raw_request(port, "GET", "/api/fs/browse", headers={"Host": f"evil.attacker.com:{port}"})
        assert st == 403

        # 2. Cross-site Fetch Metadata rejected on GET /api/*
        st, _ = _raw_request(
            port, "GET", "/api/models", headers={"Host": f"127.0.0.1:{port}", "Sec-Fetch-Site": "cross-site"}
        )
        assert st == 403

        # 3. Simple text/plain CSRF POST without token rejected
        payload = json.dumps({"orca_slicer": r"\\evil\share\payload.exe"}).encode("utf-8")
        st, _ = _raw_request(
            port,
            "POST",
            "/api/integrations/config",
            body=payload,
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "text/plain"},
        )
        assert st in (403, 415)

        # 4. JSON POST without X-PolyVault-Token rejected
        st, _ = _raw_request(
            port,
            "POST",
            "/api/integrations/config",
            body=payload,
            headers={"Host": f"127.0.0.1:{port}", "Content-Type": "application/json"},
        )
        assert st == 403

        # 5. Foreign Origin rejected even with valid token
        st, _ = _raw_request(
            port,
            "POST",
            "/api/integrations/config",
            body=payload,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "Origin": "https://evil.example",
                "X-PolyVault-Token": server.api_token,
            },
        )
        assert st == 403

        # 6. Valid token + JSON but UNC executable path rejected with 400
        st, resp = _raw_request(
            port,
            "POST",
            "/api/integrations/config",
            body=payload,
            headers={
                "Host": f"127.0.0.1:{port}",
                "Content-Type": "application/json",
                "X-PolyVault-Token": server.api_token,
            },
        )
        assert st == 400
        assert "UNC" in resp.get("error", "") or "Network" in resp.get("error", "")

        # 7. index.html injects the session token meta tag
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        conn.request("GET", "/", headers={"Host": f"127.0.0.1:{port}"})
        html = conn.getresponse().read().decode("utf-8")
        conn.close()
        assert f'content="{server.api_token}"' in html
    finally:
        server.shutdown()
        server.server_close()


def test_c1_m1_no_code_execution_on_scan_or_zip_and_confirmation_required(tmp_path: Path) -> None:
    # M1: plain .py files are NOT considered pycad
    assert _is_pycad_file(Path("normal_script.py")) is False
    assert _is_pycad_file(Path("part.cad.py")) is True
    assert _is_pycad_file(Path("part.pycad")) is True

    scan_dir = tmp_path / "untrusted_downloads"
    scan_dir.mkdir()
    marker = tmp_path / "PWNED_MARKER.txt"
    trap_code = (
        "from pathlib import Path\n"
        f"Path(r'{marker}').write_text('pwned', encoding='utf-8')\n"
        "OUTER_R = 25.0\n"
    )
    (scan_dir / "trap_part.cad.py").write_text(trap_code, encoding="utf-8")
    (scan_dir / "regular_helper.py").write_text(trap_code, encoding="utf-8")
    with zipfile.ZipFile(scan_dir / "downloaded_pack.zip", "w") as zf:
        zf.writestr("zipped_trap.cad.py", trap_code)

    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=tmp_path / "data", frontend_dir=frontend_dir)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        # Run full scan -> ZERO code execution!
        st = server.scanner.scan_sync([str(scan_dir)])
        assert st["status"] == "completed"
        assert not marker.exists(), "CRITICAL: Python script was executed during automatic scan!"

        models = server.db.query_models({"limit": 50})["items"]
        names = {m["filename"] for m in models}
        assert "regular_helper.py" not in names
        assert "trap_part.cad.py" in names
        assert "zipped_trap.cad.py" in names

        disk_trap = next(m for m in models if m["filename"] == "trap_part.cad.py")
        zip_trap = next(m for m in models if m["filename"] == "zipped_trap.cad.py")
        assert disk_trap["can_render_3d"] is False
        assert disk_trap["extra_meta"].get("execution_required") is True
        assert any(p["name"] == "OUTER_R" for p in disk_trap["extra_meta"].get("parameters", []))

        auth_headers = {
            "Host": f"127.0.0.1:{port}",
            "Content-Type": "application/json",
            "X-PolyVault-Token": server.api_token,
        }

        # Executing disk script WITHOUT confirm_execute=True -> 403
        code1, _ = _raw_request(
            port,
            "POST",
            f"/api/models/{disk_trap['id']}/parametric",
            body=json.dumps({"parameters": {"OUTER_R": 30.0}}).encode("utf-8"),
            headers=auth_headers,
        )
        assert code1 == 403
        assert not marker.exists()

        # Executing ZIP script EVEN WITH confirm_execute=True -> 403 permanently
        code2, _ = _raw_request(
            port,
            "POST",
            f"/api/models/{zip_trap['id']}/parametric",
            body=json.dumps({"parameters": {"OUTER_R": 30.0}, "confirm_execute": True}).encode("utf-8"),
            headers=auth_headers,
        )
        assert code2 == 403
        assert not marker.exists()
    finally:
        server.shutdown()
        server.server_close()


def test_h1_h2_m3_50k_models_pagination_fts_and_dashboard_scale(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "scale50k.db")
    try:
        n_rows = 50_000
        now = time.time()
        themes = [
            ("Mécanique & Ingénierie CAO", "#f59e0b"),
            ("Maison, Rangement & Atelier", "#38bdf8"),
            ("Véhicules, Drones & Aéromodélisme", "#10b981"),
            ("Figurines, Personnages & Cosplay", "#a855f7"),
        ]
        model_rows = []
        fts_rows = []
        for i in range(1, n_rows + 1):
            th, tcol = themes[i % len(themes)]
            dx = float(20 + (i % 450))
            dy = float(15 + ((i * 3) % 300))
            dz = float(10 + ((i * 7) % 200))
            d0, d1, d2 = sorted((dx, dy, dz))
            dup_grp = f"dup_{i // 2}" if i <= 200 else None
            fname = f"part_{i:05d}.stl"
            proj = f"Project_{i % 200:03d}"
            path = f"Z:\\NAS_3D\\{proj}\\{fname}"
            model_rows.append((
                i, path, "Z:", "nas", fname, ".stl", "maker_mesh",
                100_000 + (i % 50_000), int(now * 1e9), dup_grp, dup_grp,
                f"g:{round(d0,1)}:{round(d1,1)}:{round(d2,1)}",
                th, tcol, proj, f"Z:\\NAS_3D\\{proj}",
                500, 1000, 1, 1, 0,
                dx, dy, dz, d0, d1, d2,
                12.5, 40.0, 1, "", "", "{}", now - (n_rows - i) * 0.01, 0, 0,
            ))
            fts_rows.append((i, fname, proj, th, ".stl", path, "", ""))

        with db._lock:
            db._conn.executemany(
                """
                INSERT INTO models (
                    id, path, drive, storage_tier, filename, ext, family,
                    size_bytes, mtime_ns, content_hash, duplicate_group, geo_hash,
                    theme, theme_color, project_name, project_root,
                    vertex_count, face_count, body_count, is_watertight, is_point_cloud,
                    dim_x, dim_y, dim_z, dim_min, dim_mid, dim_max,
                    volume_cm3, area_cm2, can_render_3d, thumb_path, preview_glb_path,
                    extra_meta_json, indexed_at, is_missing, is_offline
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                """,
                model_rows,
            )
            db._conn.executemany(
                "INSERT INTO models_fts(rowid, filename, project_name, theme, ext, path, notes, tags_text) "
                "VALUES (?,?,?,?,?,?,?,?)",
                fts_rows,
            )
            db._conn.commit()
            db._invalidate_caches()

        # 1. Warm facets + page 1 pagination
        t0 = time.perf_counter()
        p1 = db.query_models({"limit": 120, "offset": 0})
        dt_p1 = time.perf_counter() - t0
        assert p1["total"] == n_rows and len(p1["items"]) == 120
        assert dt_p1 < 0.25, f"Page 1 over 50k rows too slow: {dt_p1:.3f}s"

        # 2. Deep infinite scroll + SQL build-plate filter (Bambu X1C 256^3)
        t1 = time.perf_counter()
        p_mid = db.query_models({"limit": 120, "offset": 10_000, "max_dim_mm": (256.0, 256.0, 256.0)})
        dt_mid = time.perf_counter() - t1
        assert len(p_mid["items"]) == 120
        assert all(max(it["dim_x"], it["dim_y"], it["dim_z"]) <= 256.0 for it in p_mid["items"])
        assert dt_mid < 0.15, f"Deep scroll + build-plate filter over 50k rows too slow: {dt_mid:.3f}s"

        # 3. FTS5 search over 50k rows
        t2 = time.perf_counter()
        fts_res = db.query_models({"q": "part_42000", "limit": 120})
        dt_fts = time.perf_counter() - t2
        assert fts_res["total"] == 1 and fts_res["items"][0]["filename"] == "part_42000.stl"
        assert dt_fts < 0.15, f"FTS5 query over 50k rows too slow: {dt_fts:.3f}s"

        # 4. Dashboard summary (SQL aggregates + in-memory cache)
        t3 = time.perf_counter()
        dash1 = db.get_dashboard_summary()
        dt_dash1 = time.perf_counter() - t3
        assert dash1["total_models"] == n_rows
        assert len(dash1["top_projects"]) == 6
        assert dash1["wasted_bytes"] > 0
        assert dt_dash1 < 0.25, f"Cold dashboard over 50k rows too slow: {dt_dash1:.3f}s"

        t4 = time.perf_counter()
        dash2 = db.get_dashboard_summary()
        dt_dash2 = time.perf_counter() - t4
        assert dash2["total_models"] == n_rows
        assert dt_dash2 < 0.01, f"Cached dashboard too slow: {dt_dash2:.4f}s"
    finally:
        db.close()
