"""End-to-end integration tests for DICOM series scanning, MPR slice API & 3D isosurface rebuild."""

from __future__ import annotations

import json
import threading
import urllib.request
from pathlib import Path

from backend.server import create_server
from tests.test_dicom_engine import _write_synthetic_dental_cbct_series


def test_dicom_end_to_end_scanner_mpr_and_isosurface_api(tmp_path: Path) -> None:
    cbct_dir = tmp_path / "dental_scans" / "mandible_cbct"
    _write_synthetic_dental_cbct_series(cbct_dir, n_slices=24)

    data_dir = tmp_path / "data"
    frontend_dir = Path(__file__).resolve().parent.parent / "frontend"
    server = create_server("127.0.0.1", 0, data_dir=data_dir, frontend_dir=frontend_dir)
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        base_url = f"http://127.0.0.1:{server.server_address[1]}"
        token = server.api_token

        # 1. Scan directory with 24 .dcm slices -> must index as 1 grouped DICOM 3D series
        scan_res = server.scanner.scan_sync([str(tmp_path / "dental_scans")])
        assert scan_res["matched_3d"] == 1

        models = server.db.query_models({"ext": ".dcm"})["items"]
        assert len(models) == 1
        mid = int(models[0]["id"])
        assert models[0]["family"] == "radiology_dicom"
        assert "DOE" not in models[0]["filename"]

        # 2. Verify /api/dicom/{id}/info
        with urllib.request.urlopen(f"{base_url}/api/dicom/{mid}/info", timeout=10) as r:
            assert r.status == 200
            info = json.loads(r.read().decode("utf-8"))
        assert info["modality"] == "CT"
        assert info["shape_zyx"] == [24, 48, 48]
        assert info["anonymized"] is True
        assert "DOE" not in info["patient_label"]
        assert "dental_bone" in info["presets"]

        # 3. Verify /api/dicom/{id}/slice for axial, coronal, sagittal
        for plane in ("axial", "coronal", "sagittal"):
            with urllib.request.urlopen(
                f"{base_url}/api/dicom/{mid}/slice?plane={plane}&index=12&wl=800&ww=2500",
                timeout=10,
            ) as r:
                assert r.status == 200
                png = r.read()
                assert png[:8] == b"\x89PNG\r\n\x1a\n"

        # 4. Verify POST /api/dicom/{id}/isosurface rebuilds binary GLB
        req = urllib.request.Request(
            f"{base_url}/api/dicom/{mid}/isosurface",
            data=json.dumps({"threshold_hu": 450.0}).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
        )
        with urllib.request.urlopen(req, timeout=15) as r:
            assert r.status == 200
            iso = json.loads(r.read().decode("utf-8"))
        assert iso["ok"] is True
        assert iso["face_count"] > 100

        with urllib.request.urlopen(f"{base_url}/api/models/{mid}/preview.glb", timeout=10) as r:
            assert r.status == 200
            glb = r.read()
            assert glb[:4] == b"glTF"
    finally:
        server.shutdown()
        server.server_close()
