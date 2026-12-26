"""Regression tests for PolyVault 3D memory guards and bounded Phase-2 scanner threads."""

from __future__ import annotations

import inspect
import io
import time
import zipfile
from pathlib import Path

from PIL import Image

from backend.parsers import (
    MAX_3MF_UNCOMPRESSED_MODEL_BYTES,
    _parse_3mf_xml_fallback,
    parse_3d_file,
)
from backend.scanner import ScanManager


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (16, 16), (48, 128, 220)).save(buf, format="PNG")
    return buf.getvalue()


def test_oversized_uncompressed_3mf_skips_full_xml_dom_and_keeps_thumbnail(tmp_path: Path) -> None:
    """A .3mf whose uncompressed .model XML exceeds 48 MB must defer mesh parsing yet keep thumbnail & metadata."""
    big_3mf = tmp_path / "bambu_huge_plate.3mf"
    header = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        '  <metadata name="Title">TestPlate</metadata>\n'
        '  <resources>\n'
        '    <object id="1" name="BigPart" type="model">\n'
        '      <mesh>\n'
    )
    footer = "      </mesh>\n    </object>\n  </resources>\n</model>\n"
    pad_target = MAX_3MF_UNCOMPRESSED_MODEL_BYTES + 2 * 1024 * 1024  # 50 MB uncompressed
    pad_chunk = "<!-- " + (" " * 1000) + " -->\n"
    repeats = (pad_target // len(pad_chunk)) + 1
    big_xml_bytes = (header + (pad_chunk * repeats) + footer).encode("utf-8")

    slice_info = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<config><plate><metadata key="prediction" value="3600"/>'
        '<metadata key="printer_model_id" value="Bambu X1C"/></plate></config>'
    )

    with zipfile.ZipFile(big_3mf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("Metadata/plate_1.png", _make_png_bytes())
        zf.writestr("Metadata/slice_info.config", slice_info)
        zf.writestr("3D/3dmodel.model", big_xml_bytes)

    t0 = time.monotonic()
    parsed = parse_3d_file(big_3mf)
    elapsed = time.monotonic() - t0

    assert elapsed < 1.5, f"Oversized 3MF took too long ({elapsed:.2f}s)"
    assert parsed.extra_meta.get("large_file_deferred") is True
    assert float(parsed.extra_meta.get("uncompressed_model_mb", 0.0)) >= 48.0
    assert parsed.embedded_thumb_png is not None and len(parsed.embedded_thumb_png) > 20
    assert parsed.extra_meta.get("Title") == "TestPlate"
    assert "BigPart" in parsed.extra_meta.get("object_names", [])
    assert parsed.extra_meta.get("slicer_3mf", {}).get("printer_model") == "Bambu X1C"
    assert parsed.scene is None


def test_normal_3mf_xml_fallback_streaming_parses_cleanly(tmp_path: Path) -> None:
    """Streaming iterparse fallback on a small valid .3mf produces a valid trimesh.Scene."""
    small_3mf = tmp_path / "tetra.3mf"
    xml_model = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<model unit="millimeter" xmlns="http://schemas.microsoft.com/3dmanufacturing/core/2015/02">\n'
        '  <resources>\n'
        '    <object id="1" name="Tetra" type="model">\n'
        '      <mesh>\n'
        '        <vertices>\n'
        '          <vertex x="0" y="0" z="0"/>\n'
        '          <vertex x="10" y="0" z="0"/>\n'
        '          <vertex x="0" y="10" z="0"/>\n'
        '          <vertex x="0" y="0" z="10"/>\n'
        '        </vertices>\n'
        '        <triangles>\n'
        '          <triangle v1="0" v2="1" v3="2"/>\n'
        '          <triangle v1="0" v2="1" v3="3"/>\n'
        '          <triangle v1="1" v2="2" v3="3"/>\n'
        '          <triangle v1="2" v2="0" v3="3"/>\n'
        '        </triangles>\n'
        '      </mesh>\n'
        '    </object>\n'
        '  </resources>\n'
        '</model>\n'
    )
    with zipfile.ZipFile(small_3mf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("3D/3dmodel.model", xml_model)

    scene = _parse_3mf_xml_fallback(small_3mf)
    assert scene is not None
    assert len(scene.geometry) == 1
    mesh = next(iter(scene.geometry.values()))
    assert len(mesh.vertices) == 4
    assert len(mesh.faces) == 4


def test_scanner_phase2_never_respawns_duplicate_thread_pools() -> None:
    """Phase 2 must use a single bounded ThreadPoolExecutor and never respawn pools over live threads."""
    src = inspect.getsource(ScanManager._run_scan)
    assert "pool.shutdown(wait=False, cancel_futures=True)" not in src
    assert "parsed.scene = None" in src
    assert "gc.collect()" in src
