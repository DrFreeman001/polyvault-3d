"""Generate a rich multi-format 3D showcase library (18 models across 15 formats)."""

from __future__ import annotations

import base64
import io
import math
import struct
import zipfile
from pathlib import Path

import DracoPy
import numpy as np
import trimesh
from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse
from OCP.BRepPrimAPI import BRepPrimAPI_MakeBox, BRepPrimAPI_MakeCylinder
from OCP.BRepTools import BRepTools
from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt
from OCP.IGESControl import IGESControl_Writer
from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
from PIL import Image, ImageDraw


def _make_ocp_gear_shape():
    """Create a realistic planetary gear wheel with teeth, central bore & 4 lightening holes."""
    base = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 28.0, 10.0).Shape()
    # Add 16 gear teeth around perimeter
    shape = base
    for i in range(16):
        ang = 2.0 * math.pi * i / 16.0
        tx = 28.0 * math.cos(ang)
        ty = 28.0 * math.sin(ang)
        tooth = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(tx, ty, 0), gp_Dir(0, 0, 1)), 3.2, 10.0).Shape()
        shape = BRepAlgoAPI_Fuse(shape, tooth).Shape()
    # Central shaft bore
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1), gp_Dir(0, 0, 1)), 8.0, 12.0).Shape()
    shape = BRepAlgoAPI_Cut(shape, bore).Shape()
    # 4 lightening holes
    for i in range(4):
        ang = math.pi * 0.5 * i + math.pi * 0.25
        hx = 17.5 * math.cos(ang)
        hy = 17.5 * math.sin(ang)
        hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1), gp_Dir(0, 0, 1)), 4.0, 12.0).Shape()
        shape = BRepAlgoAPI_Cut(shape, hole).Shape()
    return shape


def _make_ocp_nema17_flange():
    plate = BRepPrimAPI_MakeBox(gp_Pnt(-21, -21, 0), 42.0, 42.0, 6.0).Shape()
    collar = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 6), gp_Dir(0, 0, 1)), 13.0, 14.0).Shape()
    shape = BRepAlgoAPI_Fuse(plate, collar).Shape()
    bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1), gp_Dir(0, 0, 1)), 11.0, 22.0).Shape()
    shape = BRepAlgoAPI_Cut(shape, bore).Shape()
    for sx in (-15.5, 15.5):
        for sy in (-15.5, 15.5):
            h = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(sx, sy, -1), gp_Dir(0, 0, 1)), 1.8, 8.0).Shape()
            shape = BRepAlgoAPI_Cut(shape, h).Shape()
    return shape


def _make_ocp_housing():
    outer = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), 24.0, 32.0).Shape()
    inner = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 4), gp_Dir(0, 0, 1)), 19.0, 30.0).Shape()
    return BRepAlgoAPI_Cut(outer, inner).Shape()


def _make_preview_png(color=(56, 189, 248)) -> bytes:
    img = Image.new("RGB", (128, 128), (16, 22, 34))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((22, 22, 106, 106), radius=16, fill=color, outline=(240, 245, 255), width=3)
    draw.ellipse((46, 46, 82, 82), fill=(16, 22, 34))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def _write_starfighter_vox(path: Path) -> None:
    """Create a vibrant multi-color 3D voxel starfighter (.vox)."""
    voxels: list[tuple[int, int, int, int]] = []
    # Fuselage (color 1 = cyan-white), cockpit (color 2 = amber), wings (color 3 = cobalt), thrusters (color 4 = orange)
    for y in range(2, 14):
        for x in (7, 8):
            for z in (3, 4):
                voxels.append((x, y, z, 1))
    # Nose cone
    for y in (14, 15):
        voxels.append((7, y, 3, 2))
        voxels.append((8, y, 3, 2))
    # Cockpit canopy
    for y in (8, 9, 10):
        voxels.append((7, y, 5, 2))
        voxels.append((8, y, 5, 2))
    # Swept wings
    for dx in range(1, 6):
        wy_start = max(2, 9 - dx)
        wy_end = max(wy_start + 2, 11 - dx)
        for y in range(wy_start, wy_end):
            voxels.append((7 - dx, y, 3, 3))
            voxels.append((8 + dx, y, 3, 3))
    # Wingtip blasters
    for y in (4, 5, 6, 7):
        voxels.append((2, y, 3, 4))
        voxels.append((13, y, 3, 4))
    # Twin thrusters
    for x in (6, 9):
        for z in (3, 4):
            voxels.append((x, 1, z, 4))

    size_content = struct.pack("<III", 16, 16, 8)
    size_chunk = b"SIZE" + struct.pack("<II", len(size_content), 0) + size_content

    xyzi_body = bytearray(struct.pack("<I", len(voxels)))
    for x, y, z, ci in voxels:
        xyzi_body += struct.pack("<BBBB", x, y, z, ci)
    xyzi_chunk = b"XYZI" + struct.pack("<II", len(xyzi_body), 0) + bytes(xyzi_body)

    pal = bytearray(256 * 4)
    colors = [
        (220, 234, 248, 255),  # 1 fuselage
        (250, 204, 21, 255),   # 2 cockpit amber
        (56, 130, 246, 255),   # 3 wings cobalt
        (249, 115, 22, 255),   # 4 thrusters orange
    ]
    for idx, rgba in enumerate(colors):
        pal[idx * 4 : idx * 4 + 4] = bytes(rgba)
    rgba_chunk = b"RGBA" + struct.pack("<II", len(pal), 0) + bytes(pal)

    children = size_chunk + xyzi_chunk + rgba_chunk
    main_chunk = b"MAIN" + struct.pack("<II", 0, len(children)) + children
    path.write_bytes(b"VOX " + struct.pack("<I", 150) + main_chunk)


def _write_demo_gcode(path: Path) -> None:
    png_b64 = base64.b64encode(_make_preview_png((249, 115, 22))).decode("ascii")
    lines = [
        "; generated by BambuStudio 1.10",
        "; filament_type = PETG-CF",
        "; estimated printing time (normal mode) = 2h 15m",
        "; filament used [g] = 68.4",
        "; layer_height = 0.20",
        f"; thumbnail begin 128x128 {len(png_b64)}",
        f"; {png_b64}",
        "; thumbnail end",
        "G28",
        "G90",
    ]
    e_val = 0.0
    for layer in range(1, 36):
        z = round(layer * 0.2, 2)
        lines.append(f"G1 Z{z} F1800")
        rad = 22.0 + 4.0 * math.sin(layer * 0.25)
        for seg in range(25):
            ang = 2.0 * math.pi * seg / 24.0
            x = round(rad * math.cos(ang), 2)
            y = round(rad * math.sin(ang), 2)
            e_val += 0.35
            lines.append(f"G1 X{x} Y{y} E{e_val:.2f}")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def generate_showcase_library(base_dir: Path) -> list[Path]:
    """Generate 18 realistic multi-format 3D models organized into 6 projects."""
    base_dir = Path(base_dir)
    created: list[Path] = []

    def p(rel: str) -> Path:
        fp = base_dir / rel
        fp.parent.mkdir(parents=True, exist_ok=True)
        return fp

    # 1. Project: Bras_Robotique_6Axes (STEP, BREP, IGES, FCStd)
    gear_shape = _make_ocp_gear_shape()
    step_fp = p("Bras_Robotique_6Axes/cad/engrenage_planetaire_24T.step")
    sw = STEPControl_Writer()
    sw.Transfer(gear_shape, STEPControl_AsIs)
    sw.Write(str(step_fp))
    created.append(step_fp)

    nema_shape = _make_ocp_nema17_flange()
    brep_fp = p("Bras_Robotique_6Axes/cad/bride_moteur_nema17.brep")
    BRepTools.Write_s(nema_shape, str(brep_fp))
    created.append(brep_fp)

    housing_shape = _make_ocp_housing()
    iges_fp = p("Bras_Robotique_6Axes/cad/carter_reducteur.iges")
    iw = IGESControl_Writer()
    iw.AddShape(housing_shape)
    iw.Write(str(iges_fp))
    created.append(iges_fp)

    fcstd_fp = p("Bras_Robotique_6Axes/cad/pince_prehension.fcstd")
    with zipfile.ZipFile(fcstd_fp, "w") as zf:
        zf.writestr("Document.xml", "<Document><Objects Count='2'/></Document>")
        zf.writestr("PartShape.brp", brep_fp.read_bytes())
        zf.writestr("thumbnails/Thumbnail.png", _make_preview_png((245, 158, 11)))
    created.append(fcstd_fp)

    pycad_fp = p("Bras_Robotique_6Axes/cad/bride_moteur_ocp.pycad")
    pycad_fp.write_text(
        '"""Parametric OpenCASCADE motor flange (.pycad)."""\n\n'
        "import math\n"
        "from OCP.BRepAlgoAPI import BRepAlgoAPI_Cut, BRepAlgoAPI_Fuse\n"
        "from OCP.BRepPrimAPI import BRepPrimAPI_MakeCylinder\n"
        "from OCP.gp import gp_Ax2, gp_Dir, gp_Pnt\n\n"
        "OUTER_R = 28.0\n"
        "INNER_R = 10.0\n"
        "THICKNESS = 8.0\n"
        "BOLT_HOLES = 4\n\n"
        "disc = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, 0), gp_Dir(0, 0, 1)), float(OUTER_R), float(THICKNESS)).Shape()\n"
        "boss = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, float(THICKNESS)), gp_Dir(0, 0, 1)), float(INNER_R) + 5.0, float(THICKNESS) * 0.75).Shape()\n"
        "shape = BRepAlgoAPI_Fuse(disc, boss).Shape()\n"
        "bore = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(0, 0, -1.0), gp_Dir(0, 0, 1)), float(INNER_R), float(THICKNESS) * 2.0 + 2.0).Shape()\n"
        "shape = BRepAlgoAPI_Cut(shape, bore).Shape()\n"
        "pitch_r = (float(OUTER_R) + float(INNER_R) + 5.0) * 0.5\n"
        "for idx in range(max(0, int(BOLT_HOLES))):\n"
        "    ang = 2.0 * math.pi * idx / max(1, int(BOLT_HOLES))\n"
        "    hx = pitch_r * math.cos(ang)\n"
        "    hy = pitch_r * math.sin(ang)\n"
        "    hole = BRepPrimAPI_MakeCylinder(gp_Ax2(gp_Pnt(hx, hy, -1.0), gp_Dir(0, 0, 1)), 2.2, float(THICKNESS) + 2.0).Shape()\n"
        "    shape = BRepAlgoAPI_Cut(shape, hole).Shape()\n"
        "result = shape\n",
        encoding="utf-8",
    )
    created.append(pycad_fp)

    # 2. Project: Figurines_Fantaisie (Draco .drc + vertex-colored .ply)
    torus_knot = trimesh.creation.torus(major_radius=24.0, minor_radius=8.5, major_sections=48, minor_sections=24)
    # Twist vertices to look like a sculpted crystal guardian
    v = torus_knot.vertices.copy()
    ang = v[:, 2] * 0.08
    v[:, 0], v[:, 1] = v[:, 0] * np.cos(ang) - v[:, 1] * np.sin(ang), v[:, 0] * np.sin(ang) + v[:, 1] * np.cos(ang)
    torus_knot.vertices = v
    drc_fp = p("Figurines_Fantaisie/sculpts/gardien_cristal_sculpt.drc")
    drc_fp.write_bytes(DracoPy.encode(torus_knot.vertices, faces=torus_knot.faces))
    created.append(drc_fp)

    pedestal = trimesh.creation.cylinder(radius=20.0, height=18.0, sections=8)
    z_norm = (pedestal.vertices[:, 2] - pedestal.vertices[:, 2].min()) / max(pedestal.extents[2], 1.0)
    vcols = np.zeros((len(pedestal.vertices), 4), dtype=np.uint8)
    vcols[:, 0] = (120 + 110 * z_norm).astype(np.uint8)
    vcols[:, 1] = (70 + 80 * (1.0 - z_norm)).astype(np.uint8)
    vcols[:, 2] = 240
    vcols[:, 3] = 255
    pedestal.visual.vertex_colors = vcols
    ply_fp = p("Figurines_Fantaisie/sculpts/socle_runique.ply")
    pedestal.export(ply_fp)
    created.append(ply_fp)

    # 3. Project: Drone_FPV_5Pouces (STL x2 + G-Code + Exact Duplicate in Sauvegarde_Ancien_Disque)
    arm_bar = trimesh.creation.box((130.0, 22.0, 6.0))
    motor_pod = trimesh.creation.cylinder(radius=16.0, height=10.0, sections=24)
    motor_pod.apply_translation((62.0, 0.0, 0.0))
    hub_pod = trimesh.creation.cylinder(radius=18.0, height=8.0, sections=24)
    hub_pod.apply_translation((-60.0, 0.0, 0.0))
    drone_arm = trimesh.util.concatenate([arm_bar, motor_pod, hub_pod])
    stl_arm_fp = p("Drone_FPV_5Pouces/stl/chassis_bras_avant.stl")
    drone_arm.export(stl_arm_fp)
    created.append(stl_arm_fp)

    # Exact duplicate for Doublons view
    dup_fp = p("Sauvegarde_Ancien_Disque/chassis_bras_avant_copie.stl")
    dup_fp.write_bytes(stl_arm_fp.read_bytes())
    created.append(dup_fp)

    # 3-blade propeller
    hub = trimesh.creation.cylinder(radius=7.0, height=9.0, sections=20)
    blades = [hub]
    for k in range(3):
        b = trimesh.creation.box((52.0, 11.0, 2.2))
        b.apply_translation((26.0, 0.0, 0.0))
        rot = trimesh.transformations.rotation_matrix(math.radians(120 * k), [0, 0, 1])
        tilt = trimesh.transformations.rotation_matrix(math.radians(16), [1, 0, 0])
        b.apply_transform(rot @ tilt)
        blades.append(b)
    prop_fp = p("Drone_FPV_5Pouces/stl/helice_toroidale_5045.stl")
    trimesh.util.concatenate(blades).export(prop_fp)
    created.append(prop_fp)

    gcode_fp = p("Drone_FPV_5Pouces/print/chassis_bras_0.2mm_PETG.gcode")
    _write_demo_gcode(gcode_fp)
    created.append(gcode_fp)

    zip_kit_fp = p("Drone_FPV_5Pouces/kit_entretoises_fpv.zip")
    spacer_20 = trimesh.creation.annulus(r_min=1.6, r_max=3.2, height=20.0, sections=20)
    spacer_28 = trimesh.creation.annulus(r_min=1.6, r_max=3.2, height=28.0, sections=20)
    with zipfile.ZipFile(zip_kit_fp, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("entretoises/entretoise_m3_20mm.stl", bytes(spacer_20.export(file_type="stl")))
        zf.writestr("entretoises/entretoise_m3_28mm.stl", bytes(spacer_28.export(file_type="stl")))
    created.append(zip_kit_fp)

    # 4. Project: Atelier_Gridfinity (Multi-body colored .3mf + Parametric .scad)
    bin_base = trimesh.creation.box((84.0, 126.0, 28.0))
    bin_base.visual.face_colors = [45, 196, 146, 255]
    divider = trimesh.creation.box((80.0, 3.0, 26.0))
    divider.apply_translation((0, 0, 2.0))
    divider.visual.face_colors = [245, 158, 11, 255]
    tray_scene = trimesh.Scene([bin_base, divider])
    tmf_fp = p("Atelier_Gridfinity/organiseur_atelier_2x3.3mf")
    tray_scene.export(tmf_fp)
    created.append(tmf_fp)

    scad_fp = p("Atelier_Gridfinity/boite_visserie_parametrique.scad")
    scad_fp.write_text(
        "// Organiseur paramétrique Gridfinity\n"
        "grid_x = 2; // Unités X (42mm)\n"
        "grid_y = 3; // Unités Y (42mm)\n"
        "height_mm = 35; // Hauteur totale\n"
        "wall_thickness = 1.6;\n"
        "module gridfinity_bin(gx, gy, h) {\n"
        "    cube([gx * 42, gy * 42, h]);\n"
        "}\n"
        "gridfinity_bin(grid_x, grid_y, height_mm);\n",
        encoding="utf-8",
    )
    created.append(scad_fp)

    # 5. Project: Boitier_IoT_ESP32 (PBR .glb + .obj)
    case_body = trimesh.creation.box((76.0, 52.0, 24.0))
    case_body.visual.face_colors = [42, 168, 224, 255]
    case_lid = trimesh.creation.box((78.0, 54.0, 4.0))
    case_lid.apply_translation((0, 0, 14.0))
    case_lid.visual.face_colors = [226, 232, 240, 255]
    antenna = trimesh.creation.cylinder(radius=3.0, height=28.0, sections=16)
    antenna.apply_translation((30.0, 18.0, 26.0))
    antenna.visual.face_colors = [249, 115, 22, 255]
    glb_fp = p("Boitier_IoT_ESP32/boitier_station_meteo.glb")
    trimesh.Scene([case_body, case_lid, antenna]).export(glb_fp)
    created.append(glb_fp)

    oled_mount = trimesh.creation.box((38.0, 32.0, 8.0))
    obj_fp = p("Boitier_IoT_ESP32/support_capteur_oled.obj")
    oled_mount.export(obj_fp)
    created.append(obj_fp)

    # 6. Project: Retro_Arcade_Voxel (.vox)
    vox_fp = p("Retro_Arcade_Voxel/vaisseau_spatial_arcade.vox")
    _write_starfighter_vox(vox_fp)
    created.append(vox_fp)

    # 7. Project: Architecture_Diorama (.usda + .wrl)
    usda_fp = p("Architecture_Diorama/pavillon_moderne.usda")
    pav = trimesh.creation.box((60.0, 40.0, 22.0))
    pts_str = ", ".join(f"({v[0]:.2f}, {v[1]:.2f}, {v[2]:.2f})" for v in pav.vertices)
    cnt_str = ", ".join("3" for _ in pav.faces)
    idx_str = ", ".join(str(int(i)) for f in pav.faces for i in f)
    usda_fp.write_text(
        '#usda 1.0\ndef Mesh "PavillonModerne" {\n'
        f"    int[] faceVertexCounts = [{cnt_str}]\n"
        f"    int[] faceVertexIndices = [{idx_str}]\n"
        f"    point3f[] points = [{pts_str}]\n"
        "}\n",
        encoding="utf-8",
    )
    created.append(usda_fp)

    wrl_fp = p("Architecture_Diorama/arche_modulaire.wrl")
    arch = trimesh.creation.cylinder(radius=18.0, height=34.0, sections=16)
    w_pts = ", ".join(f"{v[0]:.2f} {v[1]:.2f} {v[2]:.2f}" for v in arch.vertices)
    w_idx = ", ".join(f"{int(f[0])}, {int(f[1])}, {int(f[2])}, -1" for f in arch.faces)
    wrl_fp.write_text(
        "#VRML V2.0 utf8\nShape { geometry IndexedFaceSet {\n"
        f"  coord Coordinate {{ point [ {w_pts} ] }}\n"
        f"  coordIndex [ {w_idx} ]\n"
        "} }\n",
        encoding="utf-8",
    )
    created.append(wrl_fp)

    # 8. Project: Scan_Archeologie_LiDAR (.xyz colored amphora point cloud)
    rng = np.random.default_rng(2026)
    n_pts = 8000
    z = rng.uniform(0.0, 65.0, n_pts)
    theta = rng.uniform(0.0, 2.0 * math.pi, n_pts)
    r = 10.0 + 11.0 * np.sin((z / 65.0) * math.pi) + 2.5 * np.cos(z * 0.28)
    x = r * np.cos(theta)
    y = r * np.sin(theta)
    zn = z / 65.0
    cr = np.clip(60 + 185 * zn, 0, 255).astype(int)
    cg = np.clip(180 + 40 * (1.0 - np.abs(zn - 0.5) * 2), 0, 255).astype(int)
    cb = np.clip(240 - 150 * zn, 0, 255).astype(int)
    xyz_fp = p("Scan_Archeologie_LiDAR/amphore_antique_scan.xyz")
    xyz_lines = [f"{x[i]:.2f} {y[i]:.2f} {z[i]:.2f} {cr[i]} {cg[i]} {cb[i]}" for i in range(n_pts)]
    xyz_fp.write_text("\n".join(xyz_lines), encoding="utf-8")
    created.append(xyz_fp)

    return created


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent / "demo_models"
    files = generate_showcase_library(root)
    print(f"Generated {len(files)} showcase 3D models in {root}")
