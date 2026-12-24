"""TDD tests for backend.formats and backend.parsers."""

from __future__ import annotations

import base64
import io
import json
import struct
import zipfile
import zlib
from pathlib import Path

import DracoPy
import numpy as np
import trimesh
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox
from OCP.BRepTools import BRepTools
from OCP.IGESControl import IGESControl_Writer
from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
from PIL import Image

from backend.formats import FORMAT_REGISTRY, get_format_spec, is_valid_3d_file
from backend.parsers import parse_3d_file


def _make_sample_png_bytes(size: int = 32, color=(40, 180, 240, 255)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGBA", (size, size), color).save(buf, format="PNG")
    return buf.getvalue()


def _write_vox_file(path: Path) -> None:
    """Write a valid MagicaVoxel .vox file with 2 adjacent voxels (should cull shared face)."""
    size_content = struct.pack("<III", 4, 4, 4)
    size_chunk = b"SIZE" + struct.pack("<II", len(size_content), 0) + size_content

    # Two adjacent voxels at (0,0,0) color 1 and (1,0,0) color 2 -> 10 exposed faces = 20 tris
    xyzi_content = struct.pack("<I", 2) + struct.pack("<BBBB", 0, 0, 0, 1) + struct.pack("<BBBB", 1, 0, 0, 2)
    xyzi_chunk = b"XYZI" + struct.pack("<II", len(xyzi_content), 0) + xyzi_content

    palette = bytearray(256 * 4)
    palette[0:4] = bytes([255, 80, 40, 255])
    palette[4:8] = bytes([40, 200, 255, 255])
    rgba_chunk = b"RGBA" + struct.pack("<II", len(palette), 0) + bytes(palette)

    children = size_chunk + xyzi_chunk + rgba_chunk
    main_chunk = b"MAIN" + struct.pack("<II", 0, len(children)) + children
    path.write_bytes(b"VOX " + struct.pack("<I", 150) + main_chunk)


def _write_binary_fbx(path: Path) -> None:
    """Write a minimal valid Kaydara Binary FBX 7400 containing a single triangle."""
    header = b"Kaydara FBX Binary  \x00\x1a\x00" + struct.pack("<I", 7400)

    def make_array_prop(type_code: bytes, raw_bytes: bytes, count: int) -> bytes:
        comp = zlib.compress(raw_bytes)
        return type_code + struct.pack("<III", count, 1, len(comp)) + comp

    def make_node(name: bytes, props: list[bytes], children: list[bytes], start_offset: int) -> bytes:
        prop_blob = b"".join(props)
        # Header: end_offset (I), num_props (I), prop_list_len (I), name_len (B), name
        node_header_len = 13 + len(name)
        children_blob = b""
        if children:
            cursor = start_offset + node_header_len + len(prop_blob)
            built = []
            for child_builder in children:
                c_bytes = child_builder(cursor)
                built.append(c_bytes)
                cursor += len(c_bytes)
            children_blob = b"".join(built) + (b"\x00" * 13)
        end_offset = start_offset + node_header_len + len(prop_blob) + len(children_blob)
        return (
            struct.pack("<IIIB", end_offset, len(props), len(prop_blob), len(name))
            + name
            + prop_blob
            + children_blob
        )

    verts = struct.pack("<9d", 0.0, 0.0, 0.0, 10.0, 0.0, 0.0, 0.0, 10.0, 0.0)
    indices = struct.pack("<3i", 0, 1, ~2)

    def v_node(off: int) -> bytes:
        return make_node(b"Vertices", [make_array_prop(b"d", verts, 9)], [], off)

    def i_node(off: int) -> bytes:
        return make_node(b"PolygonVertexIndex", [make_array_prop(b"i", indices, 3)], [], off)

    def g_node(off: int) -> bytes:
        return make_node(b"Geometry", [], [v_node, i_node], off)

    objects_node = make_node(b"Objects", [], [g_node], len(header))
    path.write_bytes(header + objects_node + (b"\x00" * 13))


def _write_synthetic_blend(path: Path) -> None:
    """Write a minimal Blender file header + TEST 16x16 RGBA preview block."""
    header = b"BLENDER-v306"  # little-endian 64-bit ('-' = 8-byte ptr, 'v' = little-endian)
    w, h = 16, 16
    rgba = bytes([60, 190, 250, 255] * (w * h))
    payload = struct.pack("<II", w, h) + rgba
    # 64-bit BHead: code(4s), size(I), old(Q), sdna(I), nr(I) = 24 bytes
    bhead = struct.pack("<4sIQII", b"TEST", len(payload), 0, 0, 1)
    end_bhead = struct.pack("<4sIQII", b"ENDB", 0, 0, 0, 0)
    path.write_bytes(header + bhead + payload + end_bhead)


def test_format_registry_and_windows_collision_guards(tmp_path: Path) -> None:
    assert len(FORMAT_REGISTRY) >= 35
    assert get_format_spec(".drc") is not None
    assert get_format_spec(".step") is not None
    assert get_format_spec(".3mf") is not None

    # Empty file & macOS AppleDouble must be rejected
    empty_stl = tmp_path / "empty.stl"
    empty_stl.write_bytes(b"")
    assert is_valid_3d_file(empty_stl) is False

    apple_double = tmp_path / "._hidden.stl"
    apple_double.write_bytes(b"solid test\nfacet normal 0 0 1\nendsolid\n")
    assert is_valid_3d_file(apple_double) is False

    # MSVC COFF binary .obj must be rejected; Wavefront ASCII .obj accepted
    coff_obj = tmp_path / "main.obj"
    coff_obj.write_bytes(b"\x64\x86\x05\x00\x00\x00\x00\x00" + b"\x00" * 120)
    assert is_valid_3d_file(coff_obj) is False

    wavefront_obj = tmp_path / "cube.obj"
    wavefront_obj.write_text("# cube\nv 0 0 0\nv 1 0 0\nv 0 1 0\nf 1 2 3\n", encoding="utf-8")
    assert is_valid_3d_file(wavefront_obj) is True

    # Windows ASN.1 Certificate Trust List .stl must be rejected; binary STL accepted
    cert_stl = tmp_path / "authroot.stl"
    cert_stl.write_bytes(b"\x30\x82\x04\x12\x06\x09\x2a\x86" + b"\x00" * 200)
    assert is_valid_3d_file(cert_stl) is False

    valid_stl = tmp_path / "box.stl"
    trimesh.creation.box((10, 20, 30)).export(valid_stl)
    assert is_valid_3d_file(valid_stl) is True

    # Non-gcode .gco rejected, valid .gco accepted
    bad_gco = tmp_path / "random.gco"
    bad_gco.write_text("hello world not a gcode file", encoding="utf-8")
    assert is_valid_3d_file(bad_gco) is False

    good_gco = tmp_path / "print.gco"
    good_gco.write_text("; generated by PrusaSlicer\nG28\nG1 X10 Y10 Z0.2 E1.0\n", encoding="utf-8")
    assert is_valid_3d_file(good_gco) is True


def test_parse_opencascade_step_iges_brep_and_fcstd(tmp_path: Path) -> None:
    box = BRepPrimAPI_MakeBox(10.0, 20.0, 30.0).Shape()

    # STEP
    step_path = tmp_path / "part.step"
    writer = STEPControl_Writer()
    writer.Transfer(box, STEPControl_AsIs)
    writer.Write(str(step_path))
    glb_step = tmp_path / "part.glb"
    parsed_step = parse_3d_file(step_path, cache_glb_path=glb_step)
    assert parsed_step.can_render_3d is True
    assert parsed_step.face_count >= 12
    assert 5.8 <= parsed_step.volume_cm3 <= 6.2
    assert glb_step.is_file() and glb_step.read_bytes()[:4] == b"glTF"

    # IGES
    iges_path = tmp_path / "part.iges"
    iwriter = IGESControl_Writer()
    iwriter.AddShape(box)
    iwriter.Write(str(iges_path))
    parsed_iges = parse_3d_file(iges_path)
    assert parsed_iges.can_render_3d is True
    assert parsed_iges.face_count >= 12

    # BREP
    brep_path = tmp_path / "part.brep"
    BRepTools.Write_s(box, str(brep_path))
    parsed_brep = parse_3d_file(brep_path)
    assert parsed_brep.can_render_3d is True
    assert 5.8 <= parsed_brep.volume_cm3 <= 6.2

    # FreeCAD .fcstd archive containing internal .brp + thumbnail
    fcstd_path = tmp_path / "bracket.fcstd"
    with zipfile.ZipFile(fcstd_path, "w") as zf:
        zf.writestr("Document.xml", "<Document><Objects Count='1'/></Document>")
        zf.writestr("PartShape.brp", brep_path.read_bytes())
        zf.writestr("thumbnails/Thumbnail.png", _make_sample_png_bytes())
    parsed_fcstd = parse_3d_file(fcstd_path)
    assert parsed_fcstd.can_render_3d is True
    assert parsed_fcstd.face_count >= 12
    assert parsed_fcstd.embedded_thumb_png is not None


def test_parse_draco_mesh_and_point_cloud(tmp_path: Path) -> None:
    sphere = trimesh.creation.icosphere(subdivisions=2, radius=15.0)
    drc_mesh_path = tmp_path / "sculpt.drc"
    drc_mesh_path.write_bytes(DracoPy.encode(sphere.vertices, faces=sphere.faces))
    glb_out = tmp_path / "sculpt.glb"
    parsed_mesh = parse_3d_file(drc_mesh_path, cache_glb_path=glb_out)
    assert parsed_mesh.can_render_3d is True
    assert parsed_mesh.is_point_cloud is False
    assert parsed_mesh.face_count == len(sphere.faces)
    assert glb_out.is_file() and glb_out.read_bytes()[:4] == b"glTF"

    pts = np.random.default_rng(42).uniform(-10, 10, size=(200, 3)).astype(np.float32)
    drc_pc_path = tmp_path / "scan.drc"
    drc_pc_path.write_bytes(DracoPy.encode(pts))
    parsed_pc = parse_3d_file(drc_pc_path)
    assert parsed_pc.can_render_3d is True
    assert parsed_pc.is_point_cloud is True
    assert parsed_pc.vertex_count == 200


def test_parse_mesh_3mf_vox_gcode_fbx_wrl_usda_blend_scad_xyz(tmp_path: Path) -> None:
    # 3MF with embedded thumbnail
    box_mesh = trimesh.creation.box((20, 20, 10))
    tmf_path = tmp_path / "plate.3mf"
    box_mesh.export(tmf_path)
    with zipfile.ZipFile(tmf_path, "a") as zf:
        zf.writestr("Metadata/plate_1.png", _make_sample_png_bytes())
    parsed_3mf = parse_3d_file(tmf_path)
    assert parsed_3mf.can_render_3d is True
    assert parsed_3mf.face_count >= 12
    assert parsed_3mf.embedded_thumb_png is not None

    # VOX (2 adjacent voxels -> 10 exposed faces = 20 triangles)
    vox_path = tmp_path / "ship.vox"
    _write_vox_file(vox_path)
    parsed_vox = parse_3d_file(vox_path)
    assert parsed_vox.can_render_3d is True
    assert parsed_vox.face_count == 20

    # G-Code with embedded base64 thumbnail + toolpath
    png_b64 = base64.b64encode(_make_sample_png_bytes()).decode("ascii")
    gcode_text = (
        "; generated by PrusaSlicer 2.8\n"
        "; filament_type = PETG\n"
        "; estimated printing time (normal mode) = 1h 24m\n"
        "; filament used [g] = 42.5\n"
        "; layer_height = 0.2\n"
        f"; thumbnail begin 32x32 {len(png_b64)}\n"
        f"; {png_b64}\n"
        "; thumbnail end\n"
        "G28\n"
        "G1 Z0.2 F1200\n"
        "G1 X0 Y0 E0\n"
        "G1 X20 Y0 E2.0\n"
        "G1 X20 Y20 E4.0\n"
        "G1 X0 Y20 E6.0\n"
        "G1 Z0.4\n"
        "G1 X0 Y0 E8.0\n"
    )
    gcode_path = tmp_path / "arm.gcode"
    gcode_path.write_text(gcode_text, encoding="utf-8")
    parsed_gc = parse_3d_file(gcode_path)
    assert parsed_gc.can_render_3d is True
    assert parsed_gc.embedded_thumb_png is not None
    assert parsed_gc.extra_meta.get("filament_type") == "PETG"
    assert parsed_gc.point_cloud is not None and len(parsed_gc.point_cloud["positions"]) >= 4

    # Binary FBX + ASCII FBX
    bfbx = tmp_path / "bin.fbx"
    _write_binary_fbx(bfbx)
    parsed_bfbx = parse_3d_file(bfbx)
    assert parsed_bfbx.can_render_3d is True
    assert parsed_bfbx.face_count == 1

    afbx = tmp_path / "ascii.fbx"
    afbx.write_text(
        "Vertices: *9 { a: 0,0,0, 10,0,0, 0,10,0 }\n"
        "PolygonVertexIndex: *3 { a: 0,1,-3 }\n",
        encoding="utf-8",
    )
    parsed_afbx = parse_3d_file(afbx)
    assert parsed_afbx.can_render_3d is True
    assert parsed_afbx.face_count == 1

    # VRML .wrl
    wrl_path = tmp_path / "arch.wrl"
    wrl_path.write_text(
        "#VRML V2.0 utf8\nShape { geometry IndexedFaceSet { "
        "coord Coordinate { point [ 0 0 0, 5 0 0, 0 5 0 ] } "
        "coordIndex [ 0, 1, 2, -1 ] } }\n",
        encoding="utf-8",
    )
    parsed_wrl = parse_3d_file(wrl_path)
    assert parsed_wrl.can_render_3d is True
    assert parsed_wrl.face_count == 1

    # USDA
    usda_path = tmp_path / "pavilion.usda"
    usda_path.write_text(
        '#usda 1.0\ndef Mesh "Tri" {\n'
        "    int[] faceVertexCounts = [3]\n"
        "    int[] faceVertexIndices = [0, 1, 2]\n"
        "    point3f[] points = [(0, 0, 0), (10, 0, 0), (0, 10, 0)]\n"
        "}\n",
        encoding="utf-8",
    )
    parsed_usda = parse_3d_file(usda_path)
    assert parsed_usda.can_render_3d is True
    assert parsed_usda.face_count == 1

    # Blender .blend TEST preview block
    blend_path = tmp_path / "scene.blend"
    _write_synthetic_blend(blend_path)
    parsed_blend = parse_3d_file(blend_path)
    assert parsed_blend.embedded_thumb_png is not None
    assert "3.06" in str(parsed_blend.extra_meta.get("blender_version", ""))

    # OpenSCAD .scad
    scad_path = tmp_path / "box.scad"
    scad_path.write_text(
        "wall = 2.4; // Epaisseur paroi\nwidth = 80;\nmodule base_box(w) { cube(w); }\n",
        encoding="utf-8",
    )
    parsed_scad = parse_3d_file(scad_path)
    assert "wall" in parsed_scad.extra_meta.get("parameters", {})
    assert "base_box" in parsed_scad.extra_meta.get("modules", [])

    # XYZ Point Cloud + .pc.json cache export
    xyz_path = tmp_path / "scan.xyz"
    xyz_path.write_text("0 0 0 255 0 0\n10 0 0 0 255 0\n0 10 5 0 0 255\n", encoding="utf-8")
    glb_pc = tmp_path / "scan_pc.glb"
    parsed_xyz = parse_3d_file(xyz_path, cache_glb_path=glb_pc)
    assert parsed_xyz.is_point_cloud is True
    assert parsed_xyz.vertex_count == 3
    pc_json = glb_pc.with_suffix(".pc.json")
    assert pc_json.is_file()
    pc_data = json.loads(pc_json.read_text(encoding="utf-8"))
    assert len(pc_data["positions"]) == 9
