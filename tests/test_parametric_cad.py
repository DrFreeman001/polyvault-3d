"""Comprehensive TDD tests for OpenSCAD & Python OCP parametric B-Rep compilation and export."""

from __future__ import annotations

import io
import math
from pathlib import Path

import pytest
import trimesh

from backend.parametric import (
    ScadCompileError,
    compile_scad_to_ocp_shape,
    evaluate_parametric_file,
    export_parametric_bytes,
    extract_pycad_parameters,
    extract_scad_parameters,
)
from backend.parsers import _tessellate_ocp_shape, parse_3d_file


def _shape_volume_cm3(shape) -> float:
    _, vol_cm3, _, _ = _tessellate_ocp_shape(shape)
    return vol_cm3


def test_extract_scad_parameters_types_comments_and_cap() -> None:
    scad = """
    // Top-level tunable parameters
    $fn = 64;
    $fa = 5;
    $fs = 0.5;
    width = 40;
    wall_thickness = 2.5;
    /* hidden_param = 999; */
    centered = true;
    add_lip = false;
    label = "M4_BRACKET";
    derived_half = width / 2;
    vec_ignored = [10, 20, 30];

    module housing(inner_x = 123) {
        local_var = 77;
        cube([inner_x, local_var, 10]);
    }
    housing(width);
    """
    params = extract_scad_parameters(scad)
    by_name = {p["name"]: p for p in params}

    assert "$fn" not in by_name
    assert "$fa" not in by_name
    assert "$fs" not in by_name
    assert "hidden_param" not in by_name
    assert "local_var" not in by_name
    assert "vec_ignored" not in by_name

    assert by_name["width"] == {"name": "width", "value": 40, "type": "number"}
    assert by_name["wall_thickness"] == {"name": "wall_thickness", "value": 2.5, "type": "number"}
    assert by_name["centered"] == {"name": "centered", "value": True, "type": "boolean"}
    assert by_name["add_lip"] == {"name": "add_lip", "value": False, "type": "boolean"}
    assert by_name["label"] == {"name": "label", "value": "M4_BRACKET", "type": "string"}
    assert by_name["derived_half"] == {"name": "derived_half", "value": 20.0, "type": "number"}

    many_scad = "\n".join(f"p_{i} = {i};" for i in range(45))
    capped = extract_scad_parameters(many_scad)
    assert len(capped) == 30
    assert capped[0]["name"] == "p_0"
    assert capped[-1]["name"] == "p_29"


def test_extract_pycad_parameters_types_unary_minus_and_exclusions() -> None:
    pycad = """
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

_INTERNAL_TOL = 0.05
 outer_w = 50
""".lstrip()
    pycad = """
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox

_INTERNAL_TOL = 0.05
WIDTH = 50
HEIGHT = 18.5
OFFSET_Z = -4.25
HOLLOW = True
PART_CODE = "PV-100"
COMPUTED = WIDTH * 2

def _helper():
    INNER = 99
    return INNER

result = BRepPrimAPI_MakeBox(WIDTH, 20.0, HEIGHT).Shape()
"""
    params = extract_pycad_parameters(pycad)
    assert params == [
        {"name": "WIDTH", "value": 50, "type": "number"},
        {"name": "HEIGHT", "value": 18.5, "type": "number"},
        {"name": "OFFSET_Z", "value": -4.25, "type": "number"},
        {"name": "HOLLOW", "value": True, "type": "boolean"},
        {"name": "PART_CODE", "value": "PV-100", "type": "string"},
    ]

    many_py = "\n".join(f"P_{i} = {i}" for i in range(40))
    assert len(extract_pycad_parameters(many_py)) == 30


def test_scad_primitives_booleans_and_overrides() -> None:
    # 20x20x10 block (4000 mm3 = 4.0 cm3) minus r=4 through-hole (pi * 16 * 10 = 502.6548 mm3)
    scad = """
    size_xy = 20;
    thickness = 10;
    bore_d = 8;

    difference() {
        cube([size_xy, size_xy, thickness], center = true);
        cylinder(h = thickness + 4, d = bore_d, center = true);
    }
    """
    shape_default = compile_scad_to_ocp_shape(scad)
    expected_default_cm3 = (20.0 * 20.0 * 10.0 - math.pi * 4.0**2 * 10.0) / 1000.0
    assert math.isclose(_shape_volume_cm3(shape_default), expected_default_cm3, rel_tol=1e-3)

    # Apply live overrides: 30x30x12 minus d=10 (r=5)
    shape_over = compile_scad_to_ocp_shape(
        scad,
        overrides={"size_xy": 30, "thickness": 12, "bore_d": 10},
    )
    expected_over_cm3 = (30.0 * 30.0 * 12.0 - math.pi * 5.0**2 * 12.0) / 1000.0
    assert math.isclose(_shape_volume_cm3(shape_over), expected_over_cm3, rel_tol=1e-3)


def test_scad_sphere_cone_intersection_and_transforms() -> None:
    # Cone frustum + non-uniform scale + mirror + translate + rotate + color
    cone_scad = "cylinder(h = 12, r1 = 6, r2 = 3, center = true);"
    cone_vol = _shape_volume_cm3(compile_scad_to_ocp_shape(cone_scad))
    expected_cone_cm3 = ((math.pi * 12.0 / 3.0) * (6.0**2 + 6.0 * 3.0 + 3.0**2)) / 1000.0
    assert math.isclose(cone_vol, expected_cone_cm3, rel_tol=1e-3)

    # Sphere intersected with cube smaller than diameter, plus scaled/mirrored block
    inter_scad = """
    intersection() {
        sphere(d = 20);
        cube([10, 10, 10], center = true);
    }
    """
    # Cube [-5,5]^3 maximum corner radius is sqrt(75) = 8.66 < r=10, so cube is strictly inside sphere!
    inter_vol = _shape_volume_cm3(compile_scad_to_ocp_shape(inter_scad))
    assert math.isclose(inter_vol, 1.0, rel_tol=1e-3)

    xform_scad = """
    color("steelblue")
    mirror([1, 0, 0])
    translate([15, -5, 2])
    rotate([30, 45, 60])
    scale([2, 3, 4])
        cube(5, center = true);
    """
    # 5^3 = 125 mm3 * (2*3*4 = 24) = 3000 mm3 = 3.0 cm3
    xform_vol = _shape_volume_cm3(compile_scad_to_ocp_shape(xform_scad))
    assert math.isclose(xform_vol, 3.0, rel_tol=1e-3)


def test_scad_linear_extrude_2d_profiles() -> None:
    # Extruded square with circular hole + extruded right-triangle polygon
    scad = """
    union() {
        linear_extrude(height = 10, center = true) {
            difference() {
                square([20, 20], center = true);
                circle(d = 8);
            }
        }
        translate([30, 0, 0])
            linear_extrude(height = 10)
                polygon(points = [[0, 0], [10, 0], [0, 10]]);
    }
    """
    vol_cm3 = _shape_volume_cm3(compile_scad_to_ocp_shape(scad))
    plate_mm3 = (400.0 - math.pi * 16.0) * 10.0
    tri_prism_mm3 = (0.5 * 10.0 * 10.0) * 10.0
    assert math.isclose(vol_cm3, (plate_mm3 + tri_prism_mm3) / 1000.0, rel_tol=1e-3)


def test_scad_modules_loops_conditionals_and_trig_math() -> None:
    scad = """
    bolt_count = 4;
    pitch_r = 15;
    add_center_boss = true;
    boss_h = add_center_boss ? 8 : 2;

    flange(bolt_count, pitch_r);

    module flange(n = 4, r = 15) {
        for (i = [0 : 1 : n - 1]) {
            ang = i * (360 / n);
            px = r * cos(ang);
            py = r * sin(ang);
            translate([px, py, 0])
                cube([4, 4, sqrt(16) + pow(2, 1)], center = true);
        }
        if (add_center_boss) {
            cylinder(h = boss_h, r = max(2, min([3, 5])));
        } else {
            cube(2);
        }
    }
    """
    # 4 outer posts of 4*4*6 = 96 mm3 each (384 mm3) + center cylinder pi * 9 * 8 = 226.195 mm3
    shape_with_boss = compile_scad_to_ocp_shape(scad)
    expected_1 = (4 * (4.0 * 4.0 * 6.0) + math.pi * 3.0**2 * 8.0) / 1000.0
    assert math.isclose(_shape_volume_cm3(shape_with_boss), expected_1, rel_tol=1e-3)

    # Override add_center_boss=False and bolt_count=6
    shape_no_boss = compile_scad_to_ocp_shape(scad, overrides={"add_center_boss": False, "bolt_count": 6})
    expected_2 = (6 * (4.0 * 4.0 * 6.0) + 2.0**3) / 1000.0
    assert math.isclose(_shape_volume_cm3(shape_no_boss), expected_2, rel_tol=1e-3)


def test_evaluate_parametric_file_scad_and_pycad(tmp_path: Path) -> None:
    scad_path = tmp_path / "spacer.scad"
    scad_path.write_text(
        """
        outer_d = 20;
        inner_d = 10;
        h = 15;
        difference() {
            cylinder(h = h, d = outer_d);
            translate([0, 0, -1]) cylinder(h = h + 2, d = inner_d);
        }
        """,
        encoding="utf-8",
    )
    scad_res = evaluate_parametric_file(scad_path, overrides={"h": 20})
    assert scad_res["ok"] is True
    assert scad_res["engine"] == "ocp_scad"
    assert scad_res["shape"] is not None
    assert scad_res["scene"] is not None and len(scad_res["scene"].geometry) >= 1
    expected_scad_vol = (math.pi * (10.0**2 - 5.0**2) * 20.0) / 1000.0
    assert math.isclose(scad_res["volume_cm3"], expected_scad_vol, rel_tol=1e-3)
    h_param = next(p for p in scad_res["parameters"] if p["name"] == "h")
    assert h_param["value"] == 20

    pycad_path = tmp_path / "bushing.pycad"
    pycad_path.write_text(
        """
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt

BOX_W = 20.0
BOX_H = 10.0
HOLE_R = 3.0

base = BRepPrimAPI_MakeBox(gp_Pnt(-BOX_W / 2, -BOX_W / 2, 0.0), BOX_W, BOX_W, BOX_H).Shape()
hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1), gp_Dir(0, 0, 1)), HOLE_R, BOX_H + 2).Shape()
result = BRepAlgoAPI_Cut(base, hole).Shape()
""",
        encoding="utf-8",
    )
    py_res = evaluate_parametric_file(pycad_path, overrides={"BOX_W": 30.0, "HOLE_R": 5.0})
    assert py_res["ok"] is True
    assert py_res["engine"] == "ocp_python"
    assert py_res["shape"] is not None
    expected_py_vol = (30.0 * 30.0 * 10.0 - math.pi * 5.0**2 * 10.0) / 1000.0
    assert math.isclose(py_res["volume_cm3"], expected_py_vol, rel_tol=1e-3)
    assert py_res["cad_meta"]["cad_solids"] == 1
    assert py_res["cad_meta"]["cad_faces"] == 7


def test_pycad_subprocess_timeout_and_error_isolation(tmp_path: Path) -> None:
    slow_script = tmp_path / "hang.cad.py"
    slow_script.write_text(
        "import time\nDELAY = 5\ntime.sleep(DELAY)\n",
        encoding="utf-8",
    )
    res = evaluate_parametric_file(slow_script, timeout_sec=0.6)
    assert res["ok"] is False
    assert res["engine"] == "ocp_python"
    assert "timed out" in res["error"].lower()


def test_export_parametric_bytes_step_glb_stl_3mf(tmp_path: Path) -> None:
    scad_path = tmp_path / "block.scad"
    scad_path.write_text(
        "w = 10;\nd = 20;\nh = 30;\ncube([w, d, h]);\n",
        encoding="utf-8",
    )
    overrides = {"w": 15, "d": 20, "h": 10}  # 3000 mm3 = 3.0 cm3

    # 1. ISO 10303 STEP B-Rep export and exact OpenCASCADE round-trip verification
    step_bytes = export_parametric_bytes(scad_path, overrides, "step")
    assert b"ISO-10303-21" in step_bytes
    step_file = tmp_path / "roundtrip.step"
    step_file.write_bytes(step_bytes)
    parsed_step = parse_3d_file(step_file)
    assert parsed_step.can_render_3d is True
    assert math.isclose(parsed_step.volume_cm3, 3.0, rel_tol=1e-3)

    # 2. GLB export
    glb_bytes = export_parametric_bytes(scad_path, overrides, "glb")
    assert glb_bytes[:4] == b"glTF"
    glb_scene = trimesh.load(io.BytesIO(glb_bytes), file_type="glb", force="scene")
    assert len(glb_scene.geometry) >= 1

    # 3. Binary STL export
    stl_bytes = export_parametric_bytes(scad_path, overrides, "stl")
    assert len(stl_bytes) > 84
    stl_mesh = trimesh.load(io.BytesIO(stl_bytes), file_type="stl")
    assert len(stl_mesh.faces) == 12

    # 4. 3MF archive export
    threemf_bytes = export_parametric_bytes(scad_path, overrides, "3mf")
    assert threemf_bytes[:2] == b"PK"

    with pytest.raises(ScadCompileError):
        compile_scad_to_ocp_shape("cube([-5, 10, 10]);")
