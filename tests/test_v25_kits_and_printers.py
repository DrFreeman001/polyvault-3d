"""Tests for v2.5: 45-degree diagonal build-plate fit, keep-out zones, BOM estimator, sliced telemetry & production kits."""

from __future__ import annotations

import json
import zipfile
from pathlib import Path

from backend.printers import (
    OWNER_PRINTERS,
    check_printer_compatibility,
    fits_build_plate,
    fits_build_plate_any,
    fits_build_plate_diagonal_xy,
    list_printer_presets,
)
from backend.production_kits import (
    MATERIAL_PROFILES,
    build_production_kits_summary,
    estimate_filament_and_cost,
    extract_sliced_telemetry,
)


def test_diagonal_45_fit_voron_350_and_orthogonal_compat() -> None:
    # 380x40x30 mm does NOT fit Voron 2.4 R2 350 orthogonally, but DOES fit via diagonal_45
    assert fits_build_plate(380, 40, 30, 350, 350, 350) is False
    assert fits_build_plate_diagonal_xy(380, 40, 350, 350) is True
    assert fits_build_plate_any(380, 40, 30, 350, 350, 350) == (True, "diagonal_45")

    # Axis-as-height check: 30x380x40 and 40x30x380 also fit diagonally on 350x350x350
    assert fits_build_plate_any(30, 380, 40, 350, 350, 350) == (True, "diagonal_45")
    assert fits_build_plate_any(40, 30, 380, 350, 350, 350) == (True, "diagonal_45")

    # Too large even diagonally on 350x350x350
    assert fits_build_plate_any(480, 120, 30, 350, 350, 350) == (False, "none")

    compat = {c["id"]: c for c in check_printer_compatibility(380, 40, 30, OWNER_PRINTERS)}
    voron = compat["voron_24_r2_350"]
    assert voron["fits"] is False
    assert voron["fits_orthogonal"] is False
    assert voron["fits_diagonal"] is True
    assert voron["fits_any"] is True
    assert voron["fit_mode"] == "diagonal_45"
    assert voron["fits_dual_material"] is True

    # RatRig 500 fits 380x40x30 orthogonally
    ratrig = compat["ratrig_vcore41_500"]
    assert ratrig["fits"] is True
    assert ratrig["fits_orthogonal"] is True
    assert ratrig["fits_diagonal"] is False
    assert ratrig["fits_any"] is True
    assert ratrig["fit_mode"] == "orthogonal"


def test_bambu_x1c_and_h2d_x2d_keepout_and_dual_material() -> None:
    presets = {p["id"]: p for p in list_printer_presets()["owner"]}
    assert presets["bambu_x1c"]["keepout_note_en"] == "Front-left filament cutter zone (18x28 mm)"
    assert presets["bambu_x1c"]["keepout_note_fr"] == "Zone coupe-filament avant-gauche (18x28 mm)"
    assert presets["bambu_h2d_x2d"]["dual_nozzle_x_mm"] == 300.0
    assert "300 mm" in presets["bambu_h2d_x2d"]["keepout_note_en"]
    assert "300 mm" in presets["bambu_h2d_x2d"]["keepout_note_fr"]

    # 340x310x310 fits H2D/X2D single-nozzle (350x320x325) orthogonally,
    # but exceeds dual-nozzle zone (300x320x325) in every orientation (orthogonal & diagonal)
    compat = {c["id"]: c for c in check_printer_compatibility(340, 310, 310, OWNER_PRINTERS)}
    h2d = compat["bambu_h2d_x2d"]
    assert h2d["fits"] is True
    assert h2d["fits_any"] is True
    assert h2d["fit_mode"] == "orthogonal"
    assert h2d["fits_dual_material"] is False
    assert h2d["keepout_note_en"] == presets["bambu_h2d_x2d"]["keepout_note_en"]

    # 280x200x50 fits H2D/X2D both single-nozzle and dual-nozzle
    compat_small = {c["id"]: c for c in check_printer_compatibility(280, 200, 50, OWNER_PRINTERS)}
    assert compat_small["bambu_h2d_x2d"]["fits_dual_material"] is True


def test_filament_bom_math() -> None:
    assert set(MATERIAL_PROFILES.keys()) == {"PLA", "PETG", "ASA", "TPU", "ABS"}
    assert MATERIAL_PROFILES["PLA"] == {"density": 1.24, "eur_kg": 22.0}
    assert MATERIAL_PROFILES["TPU"] == {"density": 1.21, "eur_kg": 34.0}

    # 100 cm^3 cube (approx 4.64 cm side -> area ~129.3 cm^2), 1.2 mm wall = 0.12 cm
    # shell = 129.3 * 0.12 = 15.516 cm^3, interior = 84.484 cm^3 * 0.15 = 12.6726 -> effective = 28.1886 cm^3
    est_pla = estimate_filament_and_cost(100.0, 129.3, material="PLA", infill_pct=15.0, wall_thickness_mm=1.2)
    assert est_pla["material"] == "PLA"
    assert est_pla["infill_pct"] == 15.0
    assert 28.0 <= est_pla["effective_cm3"] <= 28.4
    assert abs(est_pla["grams"] - round(est_pla["effective_cm3"] * 1.24, 2)) <= 0.05
    assert est_pla["meters_175mm"] > 10.0
    assert est_pla["estimated_cost_eur"] > 0.0
    assert est_pla["estimated_print_minutes"] > 0.0

    # Higher infill and custom cost_per_kg increase mass & cost monotonically
    est_tpu_100 = estimate_filament_and_cost(
        100.0, 129.3, material="TPU", infill_pct=100.0, cost_per_kg=50.0
    )
    assert est_tpu_100["effective_cm3"] == 100.0
    assert est_tpu_100["grams"] == 121.0
    assert est_tpu_100["estimated_cost_eur"] == 6.05

    # Zero volume returns clean zeros
    est_zero = estimate_filament_and_cost(0.0, 0.0, material="PETG")
    assert est_zero["grams"] == 0.0
    assert est_zero["meters_175mm"] == 0.0
    assert est_zero["estimated_cost_eur"] == 0.0
    assert est_zero["estimated_print_minutes"] == 0.0


def test_extract_sliced_telemetry_gcode_and_3mf(tmp_path: Path) -> None:
    # 1. Plain source STL
    stl_fp = tmp_path / "bracket.stl"
    stl_fp.write_bytes(b"solid test\nendsolid test\n")
    t_stl = extract_sliced_telemetry(stl_fp)
    assert t_stl["file_role"] == "source_model"
    assert t_stl["is_sliced"] is False

    # 2. Bambu/Orca .gcode with header + footer comments
    gcode_fp = tmp_path / "plate_1.gcode"
    gcode_fp.write_text(
        "; HEADER_BLOCK_START\n"
        "; generated by OrcaSlicer 2.2.0\n"
        "; total estimated time: 2h 15m 30s\n"
        "; total filament weight [g] : 64.8\n"
        "; filament_type = PETG\n"
        "; nozzle_diameter = 0.4\n"
        "; layer_height = 0.2\n"
        "G28\nG1 X10 Y10 E1.0\n",
        encoding="utf-8",
    )
    t_gc = extract_sliced_telemetry(gcode_fp)
    assert t_gc["file_role"] == "sliced_plate"
    assert t_gc["is_sliced"] is True
    assert t_gc["print_time_minutes"] == 135.5
    assert t_gc["filament_grams"] == 64.8
    assert t_gc["filament_type"] == "PETG"
    assert t_gc["nozzle_mm"] == 0.4
    assert t_gc["layer_height_mm"] == 0.2
    assert "OrcaSlicer" in t_gc["slicer"]

    # 3. Bambu *.gcode.3mf with Metadata/slice_info.config & Metadata/project_settings.config
    gcode_3mf = tmp_path / "stealthburner.gcode.3mf"
    slice_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<config><plate>"
        '<metadata key="prediction" value="5400"/>'
        '<metadata key="weight" value="48.2"/>'
        '<metadata key="nozzle_diameters" value="0.4"/>'
        '<filament id="1" type="ASA" used_g="48.2"/>'
        "</plate></config>"
    )
    proj_json = json.dumps({"layer_height": "0.2", "nozzle_diameter": ["0.4"], "filament_type": ["ASA"]})
    with zipfile.ZipFile(gcode_3mf, "w") as zf:
        zf.writestr("Metadata/slice_info.config", slice_xml)
        zf.writestr("Metadata/project_settings.config", proj_json)

    t_3mf = extract_sliced_telemetry(gcode_3mf)
    assert t_3mf["file_role"] == "sliced_plate"
    assert t_3mf["is_sliced"] is True
    assert t_3mf["print_time_minutes"] == 90.0
    assert t_3mf["filament_grams"] == 48.2
    assert t_3mf["filament_type"] == "ASA"
    assert t_3mf["nozzle_mm"] == 0.4
    assert t_3mf["layer_height_mm"] == 0.2

    # 4. Un-sliced source .3mf (no slice_info.config, no .gcode)
    raw_3mf = tmp_path / "assembly.3mf"
    with zipfile.ZipFile(raw_3mf, "w") as zf:
        zf.writestr("3D/3dmodel.model", "<model/>")
    t_raw = extract_sliced_telemetry(raw_3mf)
    assert t_raw["file_role"] == "source_model"
    assert t_raw["is_sliced"] is False


def test_build_production_kits_summary() -> None:
    models = [
        # Kit A: 3 files (2 source STLs + 1 sliced plate), largest part 380x40x30 -> fits H2D/X2D diagonally!
        {
            "id": 1,
            "path": r"D:\Projects\RailKit\rail_main.stl",
            "drive": "D:",
            "project_name": "RailKit",
            "filename": "rail_main.stl",
            "ext": ".stl",
            "dim_x": 380.0,
            "dim_y": 40.0,
            "dim_z": 30.0,
            "volume_cm3": 120.0,
            "area_cm2": 220.0,
        },
        {
            "id": 2,
            "path": r"D:\Projects\RailKit\rail_cap.stl",
            "drive": "D:",
            "project_name": "RailKit",
            "filename": "rail_cap.stl",
            "ext": ".stl",
            "dim_x": 40.0,
            "dim_y": 30.0,
            "dim_z": 20.0,
            "volume_cm3": 18.0,
            "area_cm2": 50.0,
        },
        {
            "id": 3,
            "path": r"D:\Projects\RailKit\plate_1.gcode.3mf",
            "drive": "D:",
            "project_name": "RailKit",
            "filename": "plate_1.gcode.3mf",
            "ext": ".3mf",
            "file_role": "sliced_plate",
            "filament_grams": 55.0,
            "filament_type": "PETG",
        },
        # Kit B: 1 small file -> fits Bambu X1C
        {
            "id": 4,
            "path": r"D:\Projects\TinyClip\clip.stl",
            "drive": "D:",
            "project_name": "TinyClip",
            "filename": "clip.stl",
            "ext": ".stl",
            "dim_x": 45.0,
            "dim_y": 25.0,
            "dim_z": 12.0,
            "volume_cm3": 8.0,
            "area_cm2": 32.0,
        },
    ]

    kits = build_production_kits_summary(models, material="PLA", infill_pct=15.0)
    assert len(kits) == 2
    # Sorted by total_files DESC
    assert kits[0]["project_name"] == "RailKit"
    assert kits[0]["total_files"] == 3
    assert kits[0]["source_parts_count"] == 2
    assert kits[0]["sliced_plates_count"] == 1
    assert kits[0]["drive"] == "D:"
    assert kits[0]["part_ids"] == [1, 2, 3]
    assert kits[0]["total_grams"] > 55.0
    assert kits[0]["total_cost_eur"] > 0.0
    assert kits[0]["recommended_printer_id"] == "bambu_h2d_x2d"

    assert kits[1]["project_name"] == "TinyClip"
    assert kits[1]["total_files"] == 1
    assert kits[1]["source_parts_count"] == 1
    assert kits[1]["sliced_plates_count"] == 0
    assert kits[1]["recommended_printer_id"] == "bambu_x1c"
