"""Universal 3D geometry, CAD B-Rep, Draco, voxel, G-code & metadata parser."""

from __future__ import annotations

import base64
import gzip
import io
import json
import re
import struct
import tempfile
import xml.etree.ElementTree as ET
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import DracoPy
import numpy as np
import trimesh
from PIL import Image

from backend.formats import get_format_spec, resolve_3d_extension

CAD_SOLID_PALETTE: list[tuple[int, int, int, int]] = [
    (214, 174, 84, 255),   # Anodized gold
    (112, 168, 224, 255),  # Brushed steel-blue
    (184, 194, 208, 255),  # Titanium silver
    (96, 198, 166, 255),   # Teal alloy
    (224, 128, 92, 255),   # Copper
    (168, 140, 224, 255),  # Slate violet
]

# Standard MagicaVoxel fallback palette (first 16 vivid entries + algorithmic ramp)
def _default_vox_palette() -> np.ndarray:
    pal = np.zeros((256, 4), dtype=np.uint8)
    pal[:, 3] = 255
    for i in range(1, 256):
        pal[i, 0] = (i * 53) % 256
        pal[i, 1] = (i * 97 + 60) % 256
        pal[i, 2] = (i * 149 + 120) % 256
    return pal


@dataclass
class ParsedModel:
    ext: str
    family: str
    can_render_3d: bool = False
    is_point_cloud: bool = False
    vertex_count: int = 0
    face_count: int = 0
    body_count: int = 0
    is_watertight: bool = False
    dim_x: float = 0.0
    dim_y: float = 0.0
    dim_z: float = 0.0
    volume_cm3: float = 0.0
    area_cm2: float = 0.0
    embedded_thumb_png: bytes | None = None
    extra_meta: dict[str, Any] = field(default_factory=dict)
    scene: trimesh.Scene | None = None
    point_cloud: dict[str, Any] | None = None


def _finalize_scene_metrics(parsed: ParsedModel, scene: trimesh.Scene, override_vol_cm3: float | None = None, override_area_cm2: float | None = None) -> ParsedModel:
    meshes = [g for g in scene.geometry.values() if isinstance(g, trimesh.Trimesh) and len(g.vertices) > 0]
    if not meshes:
        return parsed

    parsed.scene = scene
    parsed.can_render_3d = True
    parsed.body_count = len(meshes)
    parsed.vertex_count = int(sum(len(m.vertices) for m in meshes))
    parsed.face_count = int(sum(len(m.faces) for m in meshes))
    parsed.is_watertight = all(bool(m.is_watertight) for m in meshes)

    try:
        extents = scene.extents
        if extents is not None and len(extents) == 3 and np.all(np.isfinite(extents)):
            parsed.dim_x = round(float(extents[0]), 2)
            parsed.dim_y = round(float(extents[1]), 2)
            parsed.dim_z = round(float(extents[2]), 2)
    except Exception:
        pass

    if override_vol_cm3 is not None:
        parsed.volume_cm3 = round(float(max(0.0, override_vol_cm3)), 3)
    else:
        vol_mm3 = 0.0
        for m in meshes:
            try:
                if m.is_watertight:
                    vol_mm3 += abs(float(m.volume))
            except Exception:
                pass
        parsed.volume_cm3 = round(vol_mm3 / 1000.0, 3)

    if override_area_cm2 is not None:
        parsed.area_cm2 = round(float(max(0.0, override_area_cm2)), 3)
    else:
        area_mm2 = sum(float(m.area) for m in meshes if np.isfinite(m.area))
        parsed.area_cm2 = round(area_mm2 / 100.0, 3)

    return parsed


def _finalize_point_cloud_metrics(parsed: ParsedModel, positions: np.ndarray, colors: np.ndarray | None, total_points: int | None = None) -> ParsedModel:
    if positions is None or len(positions) == 0:
        return parsed
    pos = np.asarray(positions, dtype=np.float32)
    if pos.ndim != 2 or pos.shape[1] != 3:
        return parsed

    parsed.can_render_3d = True
    parsed.is_point_cloud = True
    parsed.vertex_count = int(total_points if total_points is not None else len(pos))
    parsed.face_count = 0
    parsed.body_count = 1
    mins = np.min(pos, axis=0)
    maxs = np.max(pos, axis=0)
    extents = maxs - mins
    parsed.dim_x = round(float(extents[0]), 2)
    parsed.dim_y = round(float(extents[1]), 2)
    parsed.dim_z = round(float(extents[2]), 2)

    max_pts = 80_000
    if len(pos) > max_pts:
        idx = np.linspace(0, len(pos) - 1, max_pts, dtype=np.int64)
        pos = pos[idx]
        if colors is not None:
            colors = np.asarray(colors, dtype=np.uint8)[idx]

    parsed.point_cloud = {
        "positions": pos,
        "colors": np.asarray(colors, dtype=np.uint8) if colors is not None else None,
    }
    return parsed


def _tessellate_ocp_shape(shape: Any) -> tuple[trimesh.Scene, float, float, dict[str, Any]]:
    """Tessellate an OpenCASCADE TopoDS_Shape using verified OCP 8.0.1 APIs."""
    from OCP.Bnd import Bnd_Box
    from OCP.BRep import BRep_Tool
    from OCP.BRepBndLib import BRepBndLib
    from OCP.BRepGProp import BRepGProp
    from OCP.BRepMesh import BRepMesh_IncrementalMesh
    from OCP.GProp import GProp_GProps
    from OCP.TopAbs import TopAbs_EDGE, TopAbs_FACE, TopAbs_REVERSED, TopAbs_SOLID
    from OCP.TopExp import TopExp_Explorer
    from OCP.TopLoc import TopLoc_Location
    from OCP.TopoDS import TopoDS

    bbox = Bnd_Box()
    BRepBndLib.Add_s(shape, bbox)
    if bbox.IsVoid():
        return trimesh.Scene(), 0.0, 0.0, {"solids": 0, "faces": 0, "edges": 0}

    cmin = bbox.CornerMin()
    cmax = bbox.CornerMax()
    max_dim = max(cmax.X() - cmin.X(), cmax.Y() - cmin.Y(), cmax.Z() - cmin.Z(), 1.0)
    deflection = min(2.0, max(0.02, max_dim * 0.004))

    BRepMesh_IncrementalMesh(shape, deflection, False, 0.35, True)

    vol_props = GProp_GProps()
    surf_props = GProp_GProps()
    BRepGProp.VolumeProperties_s(shape, vol_props)
    BRepGProp.SurfaceProperties_s(shape, surf_props)
    volume_cm3 = abs(float(vol_props.Mass())) / 1000.0
    area_cm2 = abs(float(surf_props.Mass())) / 100.0

    def extract_faces_mesh(subshape: Any, rgba: tuple[int, int, int, int]) -> trimesh.Trimesh | None:
        verts: list[tuple[float, float, float]] = []
        faces: list[tuple[int, int, int]] = []
        offset = 0
        fexp = TopExp_Explorer(subshape, TopAbs_FACE)
        while fexp.More():
            face = TopoDS.Face(fexp.Current())
            loc = TopLoc_Location()
            tri = BRep_Tool.Triangulation_s(face, loc)
            if tri is not None and tri.NbNodes() > 0 and tri.NbTriangles() > 0:
                trsf = loc.Transformation()
                nb_nodes = tri.NbNodes()
                for i in range(1, nb_nodes + 1):
                    pt = tri.Node(i).Transformed(trsf)
                    verts.append((pt.X(), pt.Y(), pt.Z()))
                is_rev = face.Orientation() == TopAbs_REVERSED
                nb_tris = tri.NbTriangles()
                for i in range(1, nb_tris + 1):
                    n1, n2, n3 = tri.Triangle(i).Get()
                    if is_rev:
                        faces.append((offset + n1 - 1, offset + n3 - 1, offset + n2 - 1))
                    else:
                        faces.append((offset + n1 - 1, offset + n2 - 1, offset + n3 - 1))
                offset += nb_nodes
            fexp.Next()
        if not verts or not faces:
            return None
        mesh = trimesh.Trimesh(vertices=np.array(verts, dtype=np.float64), faces=np.array(faces, dtype=np.int64), process=False)
        mesh.visual.face_colors = np.tile(np.array(rgba, dtype=np.uint8), (len(faces), 1))
        return mesh

    scene = trimesh.Scene()
    solid_exp = TopExp_Explorer(shape, TopAbs_SOLID)
    solid_count = 0
    while solid_exp.More():
        solid = solid_exp.Current()
        color = CAD_SOLID_PALETTE[solid_count % len(CAD_SOLID_PALETTE)]
        m = extract_faces_mesh(solid, color)
        if m is not None:
            scene.add_geometry(m, node_name=f"solid_{solid_count + 1}")
        solid_count += 1
        solid_exp.Next()

    if len(scene.geometry) == 0:
        m = extract_faces_mesh(shape, CAD_SOLID_PALETTE[0])
        if m is not None:
            scene.add_geometry(m, node_name="cad_surface")

    # Count CAD topological faces and edges
    face_count_cad = 0
    fexp2 = TopExp_Explorer(shape, TopAbs_FACE)
    while fexp2.More():
        face_count_cad += 1
        fexp2.Next()

    edge_count_cad = 0
    eexp = TopExp_Explorer(shape, TopAbs_EDGE)
    while eexp.More():
        edge_count_cad += 1
        eexp.Next()

    return scene, volume_cm3, area_cm2, {
        "cad_solids": solid_count,
        "cad_faces": face_count_cad,
        "cad_edges": edge_count_cad,
    }


def _parse_ocp_file(path: Path, parsed: ParsedModel) -> ParsedModel:
    from OCP.BRep import BRep_Builder
    from OCP.BRepTools import BRepTools
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.IGESControl import IGESControl_Reader
    from OCP.STEPControl import STEPControl_Reader
    from OCP.TopoDS import TopoDS_Shape

    ext = path.suffix.lower()
    shape: Any = None
    if ext in (".step", ".stp"):
        reader = STEPControl_Reader()
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            return parsed
        reader.TransferRoots()
        shape = reader.OneShape()
    elif ext in (".iges", ".igs"):
        reader = IGESControl_Reader()
        if reader.ReadFile(str(path)) != IFSelect_RetDone:
            return parsed
        reader.TransferRoots()
        shape = reader.OneShape()
    elif ext in (".brep", ".brp"):
        shape = TopoDS_Shape()
        if not BRepTools.Read_s(shape, str(path), BRep_Builder()):
            return parsed

    if shape is None or shape.IsNull():
        return parsed

    scene, vol_cm3, area_cm2, cad_meta = _tessellate_ocp_shape(shape)
    parsed.extra_meta.update(cad_meta)
    return _finalize_scene_metrics(parsed, scene, override_vol_cm3=vol_cm3, override_area_cm2=area_cm2)


def _parse_fcstd(path: Path, parsed: ParsedModel) -> ParsedModel:
    from OCP.BRep import BRep_Builder
    from OCP.BRepTools import BRepTools
    from OCP.TopoDS import TopoDS_Shape

    combined_scene = trimesh.Scene()
    total_vol = 0.0
    total_area = 0.0
    brp_count = 0
    with zipfile.ZipFile(path, "r") as zf:
        names = zf.namelist()
        for thumb_name in ("thumbnails/Thumbnail.png", "Thumbnail.png"):
            if thumb_name in names:
                parsed.embedded_thumb_png = zf.read(thumb_name)
                break
        if "Document.xml" in names:
            try:
                root = ET.fromstring(zf.read("Document.xml"))
                objs = root.find("Objects")
                if objs is not None:
                    parsed.extra_meta["freecad_objects"] = objs.attrib.get("Count", str(len(list(objs))))
            except Exception:
                pass
        brp_entries = [n for n in names if n.lower().endswith(".brp")]
        if brp_entries:
            with tempfile.TemporaryDirectory() as tmpd:
                for idx, entry in enumerate(brp_entries[:24]):
                    tmp_brp = Path(tmpd) / f"shape_{idx}.brp"
                    tmp_brp.write_bytes(zf.read(entry))
                    shape = TopoDS_Shape()
                    if BRepTools.Read_s(shape, str(tmp_brp), BRep_Builder()) and not shape.IsNull():
                        sub_scene, v, a, _ = _tessellate_ocp_shape(shape)
                        total_vol += v
                        total_area += a
                        for gname, geom in sub_scene.geometry.items():
                            combined_scene.add_geometry(geom, node_name=f"fc_{idx}_{gname}")
                        brp_count += 1
    parsed.extra_meta["freecad_brep_shapes"] = brp_count
    if len(combined_scene.geometry) > 0:
        return _finalize_scene_metrics(parsed, combined_scene, override_vol_cm3=total_vol, override_area_cm2=total_area)
    return parsed


def _parse_draco(path: Path, parsed: ParsedModel) -> ParsedModel:
    raw = path.read_bytes()
    decoded = DracoPy.decode(raw)
    pts = np.asarray(decoded.points, dtype=np.float64)
    if len(pts) == 0:
        return parsed

    colors = getattr(decoded, "colors", None)
    if colors is not None:
        colors_arr = np.asarray(colors)
        if colors_arr.ndim == 2 and len(colors_arr) == len(pts):
            if colors_arr.dtype.kind == "f":
                colors_arr = np.clip(colors_arr * 255.0, 0, 255).astype(np.uint8)
            else:
                colors_arr = colors_arr.astype(np.uint8)
            if colors_arr.shape[1] == 3:
                alpha = np.full((len(colors_arr), 1), 255, dtype=np.uint8)
                colors_rgba = np.hstack([colors_arr, alpha])
            else:
                colors_rgba = colors_arr[:, :4]
        else:
            colors_rgba = None
    else:
        colors_rgba = None

    faces = getattr(decoded, "faces", None)
    if faces is not None and len(faces) > 0:
        mesh = trimesh.Trimesh(vertices=pts, faces=np.asarray(faces, dtype=np.int64), process=False)
        if colors_rgba is not None:
            mesh.visual.vertex_colors = colors_rgba
        scene = trimesh.Scene(mesh)
        parsed.extra_meta["draco_type"] = "mesh"
        return _finalize_scene_metrics(parsed, scene)

    parsed.extra_meta["draco_type"] = "point_cloud"
    rgb = colors_rgba[:, :3] if colors_rgba is not None else None
    return _finalize_point_cloud_metrics(parsed, pts.astype(np.float32), rgb)


def _extract_3mf_extras(path: Path) -> tuple[bytes | None, dict[str, Any]]:
    thumb: bytes | None = None
    meta: dict[str, Any] = {}
    try:
        with zipfile.ZipFile(path, "r") as zf:
            names = zf.namelist()
            plate_png_count = 0
            slice_info_name: str | None = None
            proj_settings_name: str | None = None

            for candidate in names:
                norm = candidate.replace("\\", "/")
                low = norm.lower()
                if thumb is None and low.endswith(".png") and ("thumbnail" in low or "plate_" in low):
                    thumb = zf.read(candidate)
                if re.match(r"^metadata/plate_\d+\.png$", low):
                    plate_png_count += 1
                elif low == "metadata/slice_info.config":
                    slice_info_name = candidate
                elif low == "metadata/project_settings.config":
                    proj_settings_name = candidate

            model_xml = next((n for n in names if n.lower().endswith(".model")), None)
            if model_xml:
                try:
                    root = ET.fromstring(zf.read(model_xml))
                    obj_names = []
                    for elem in root.iter():
                        tag = elem.tag.split("}")[-1].lower()
                        if tag == "metadata" and elem.attrib.get("name") and elem.text:
                            meta[elem.attrib["name"]] = elem.text.strip()[:120]
                        elif tag == "object" and elem.attrib.get("name"):
                            obj_names.append(elem.attrib["name"])
                    if obj_names:
                        meta["object_names"] = obj_names[:20]
                except Exception:
                    pass

            xml_plate_count = 0
            print_time_sec = 0
            printer_model = ""
            nozzle_diameter = ""
            layer_height = ""
            filaments: list[dict[str, Any]] = []

            if slice_info_name:
                try:
                    sroot = ET.fromstring(zf.read(slice_info_name))
                    for elem in sroot.iter():
                        tag = elem.tag.split("}")[-1].lower()
                        if tag == "plate":
                            xml_plate_count += 1
                        elif tag == "metadata":
                            mkey = (elem.attrib.get("key") or "").strip().lower()
                            mval = (elem.attrib.get("value") or "").strip()
                            if mkey == "prediction" and mval:
                                try:
                                    print_time_sec += int(round(float(mval)))
                                except ValueError:
                                    pass
                            elif mkey == "printer_model_id" and mval and not printer_model:
                                printer_model = mval
                            elif mkey == "nozzle_diameters" and mval and not nozzle_diameter:
                                nozzle_diameter = mval.split(",")[0].strip()
                        elif tag == "filament":
                            ftype = (elem.attrib.get("type") or "").strip()
                            fcol = (elem.attrib.get("color") or "").strip()
                            raw_g = (elem.attrib.get("used_g") or "0").strip()
                            try:
                                used_g = round(float(raw_g), 2)
                            except ValueError:
                                used_g = 0.0
                            if ftype or fcol or used_g > 0:
                                filaments.append({"type": ftype, "color": fcol, "used_g": used_g})
                except Exception:
                    pass

            if proj_settings_name:
                try:
                    pjson = json.loads(zf.read(proj_settings_name).decode("utf-8", errors="ignore"))
                    if isinstance(pjson, dict):
                        pm = pjson.get("printer_model") or pjson.get("printer_settings_id") or ""
                        if isinstance(pm, list):
                            pm = pm[0] if pm else ""
                        if pm:
                            printer_model = str(pm).strip()

                        nd = pjson.get("nozzle_diameter")
                        if isinstance(nd, list):
                            nd = nd[0] if nd else ""
                        if nd is not None and str(nd).strip():
                            nozzle_diameter = str(nd).strip()

                        lh = pjson.get("layer_height")
                        if isinstance(lh, list):
                            lh = lh[0] if lh else ""
                        if lh is not None and str(lh).strip():
                            layer_height = str(lh).strip()

                        if not filaments:
                            ft_raw = pjson.get("filament_type") or []
                            fc_raw = pjson.get("filament_colour") or []
                            ft_list = ft_raw if isinstance(ft_raw, list) else [ft_raw]
                            fc_list = fc_raw if isinstance(fc_raw, list) else [fc_raw]
                            max_len = max(len(ft_list), len(fc_list))
                            for i in range(min(max_len, 16)):
                                ftype = str(ft_list[i]).strip() if i < len(ft_list) and ft_list[i] is not None else ""
                                fcol = str(fc_list[i]).strip() if i < len(fc_list) and fc_list[i] is not None else ""
                                if ftype or fcol:
                                    filaments.append({"type": ftype, "color": fcol, "used_g": 0.0})
                except Exception:
                    pass

            plate_count = max(plate_png_count, xml_plate_count)
            if (
                plate_count > 0
                or print_time_sec > 0
                or printer_model
                or nozzle_diameter
                or layer_height
                or filaments
            ):
                meta["slicer_3mf"] = {
                    "plate_count": int(plate_count),
                    "print_time_sec": int(print_time_sec),
                    "printer_model": str(printer_model),
                    "nozzle_diameter": str(nozzle_diameter),
                    "layer_height": str(layer_height),
                    "filaments": filaments,
                }
    except Exception:
        pass
    return thumb, meta


def _parse_trimesh_native(path: Path, parsed: ParsedModel) -> ParsedModel:
    ext = path.suffix.lower()
    if ext == ".3mf":
        thumb, meta_3mf = _extract_3mf_extras(path)
        parsed.embedded_thumb_png = thumb
        parsed.extra_meta.update(meta_3mf)

    loaded = trimesh.load(str(path), force="scene")
    if isinstance(loaded, trimesh.PointCloud):
        colors = loaded.colors[:, :3] if getattr(loaded, "colors", None) is not None and len(loaded.colors) == len(loaded.vertices) else None
        return _finalize_point_cloud_metrics(parsed, np.asarray(loaded.vertices, dtype=np.float32), colors)
    if isinstance(loaded, trimesh.Trimesh):
        loaded = trimesh.Scene(loaded)
    if isinstance(loaded, trimesh.Scene):
        if len(loaded.geometry) == 0 and ext == ".3mf":
            # Pure-Python 3MF XML fallback if trimesh missed custom namespaces
            fallback = _parse_3mf_xml_fallback(path)
            if fallback is not None:
                loaded = fallback
        return _finalize_scene_metrics(parsed, loaded)
    return parsed


def _parse_3mf_xml_fallback(path: Path) -> trimesh.Scene | None:
    scene = trimesh.Scene()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            for name in zf.namelist():
                if not name.lower().endswith(".model"):
                    continue
                root = ET.fromstring(zf.read(name))
                for idx, mesh_el in enumerate(root.iter()):
                    if mesh_el.tag.split("}")[-1].lower() != "mesh":
                        continue
                    verts = []
                    tris = []
                    for child in mesh_el:
                        ctag = child.tag.split("}")[-1].lower()
                        if ctag == "vertices":
                            for v in child:
                                verts.append((float(v.attrib["x"]), float(v.attrib["y"]), float(v.attrib["z"])))
                        elif ctag == "triangles":
                            for t in child:
                                tris.append((int(t.attrib["v1"]), int(t.attrib["v2"]), int(t.attrib["v3"])))
                    if verts and tris:
                        scene.add_geometry(trimesh.Trimesh(vertices=verts, faces=tris, process=False), node_name=f"obj_{idx}")
    except Exception:
        return None
    return scene if len(scene.geometry) > 0 else None


def _parse_vox(path: Path, parsed: ParsedModel) -> ParsedModel:
    data = path.read_bytes()
    if len(data) < 20 or data[:4] != b"VOX ":
        return parsed

    voxels: list[tuple[int, int, int, int]] = []
    palette = _default_vox_palette()
    pos = 8
    while pos + 12 <= len(data):
        cid = data[pos : pos + 4]
        content_len, children_len = struct.unpack("<II", data[pos + 4 : pos + 12])
        content_start = pos + 12
        content_end = content_start + content_len
        if cid == b"MAIN":
            pos = content_end
            continue
        if cid == b"XYZI" and content_len >= 4:
            n_vox = struct.unpack("<I", data[content_start : content_start + 4])[0]
            cursor = content_start + 4
            for _ in range(n_vox):
                if cursor + 4 > content_end:
                    break
                x, y, z, ci = struct.unpack("<BBBB", data[cursor : cursor + 4])
                voxels.append((x, y, z, ci))
                cursor += 4
        elif cid == b"RGBA" and content_len >= 256 * 4:
            raw_pal = np.frombuffer(data[content_start : content_start + 1024], dtype=np.uint8).reshape((256, 4))
            palette[1:256] = raw_pal[0:255]
            palette[:, 3] = 255
        pos = content_end + children_len

    if not voxels:
        return parsed

    occupied = {(x, y, z) for x, y, z, _ in voxels}
    face_defs = [
        ((1, 0, 0), ((1, 0, 0), (1, 1, 0), (1, 1, 1), (1, 0, 1))),
        ((-1, 0, 0), ((0, 0, 0), (0, 0, 1), (0, 1, 1), (0, 1, 0))),
        ((0, 1, 0), ((0, 1, 0), (0, 1, 1), (1, 1, 1), (1, 1, 0))),
        ((0, -1, 0), ((0, 0, 0), (1, 0, 0), (1, 0, 1), (0, 0, 1))),
        ((0, 0, 1), ((0, 0, 1), (1, 0, 1), (1, 1, 1), (0, 1, 1))),
        ((0, 0, -1), ((0, 0, 0), (0, 1, 0), (1, 1, 0), (1, 0, 0))),
    ]
    verts: list[tuple[float, float, float]] = []
    faces: list[tuple[int, int, int]] = []
    face_colors: list[np.ndarray] = []

    for x, y, z, ci in voxels:
        rgba = palette[ci]
        for (dx, dy, dz), corners in face_defs:
            if (x + dx, y + dy, z + dz) in occupied:
                continue
            base = len(verts)
            for cx, cy, cz in corners:
                verts.append((float(x + cx), float(y + cy), float(z + cz)))
            faces.append((base, base + 1, base + 2))
            faces.append((base, base + 2, base + 3))
            face_colors.append(rgba)
            face_colors.append(rgba)

    mesh = trimesh.Trimesh(vertices=np.array(verts, dtype=np.float64), faces=np.array(faces, dtype=np.int64), process=False)
    mesh.visual.face_colors = np.array(face_colors, dtype=np.uint8)
    parsed.extra_meta["voxel_count"] = len(voxels)
    return _finalize_scene_metrics(parsed, trimesh.Scene(mesh))


def _parse_gcode(path: Path, parsed: ParsedModel) -> ParsedModel:
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()

    # Extract embedded base64 PNG thumbnail
    thumb_lines: list[str] = []
    in_thumb = False
    for line in lines:
        s = line.strip()
        if s.startswith("; thumbnail begin"):
            in_thumb = True
            thumb_lines = []
            continue
        if s.startswith("; thumbnail end"):
            in_thumb = False
            if thumb_lines:
                try:
                    parsed.embedded_thumb_png = base64.b64decode("".join(thumb_lines))
                except Exception:
                    pass
                break
        elif in_thumb and s.startswith(";"):
            thumb_lines.append(s[1:].strip())

    # Slicer metadata
    meta_patterns = {
        "filament_type": re.compile(r";\s*filament_type\s*=\s*(.+)", re.I),
        "estimated_time": re.compile(r";\s*estimated printing time.*?=\s*(.+)", re.I),
        "filament_g": re.compile(r";\s*filament used \[g\]\s*=\s*([0-9.]+)", re.I),
        "layer_height": re.compile(r";\s*layer_height\s*=\s*([0-9.]+)", re.I),
    }
    for line in lines[:250] + lines[-150:]:
        for key, pat in meta_patterns.items():
            if key not in parsed.extra_meta:
                m = pat.search(line)
                if m:
                    parsed.extra_meta[key] = m.group(1).strip()

    # Parse extruding toolpath coordinates
    x = y = z = e = 0.0
    pts: list[tuple[float, float, float]] = []
    token_re = re.compile(r"([XYZE])([-+]?[0-9]*\.?[0-9]+)")
    for line in lines:
        if not line or line[0] == ";":
            continue
        code = line.split(";", 1)[0].strip()
        if not code.startswith(("G0 ", "G1 ")):
            continue
        nx, ny, nz, ne = x, y, z, e
        for axis, val_s in token_re.findall(code):
            val = float(val_s)
            if axis == "X":
                nx = val
            elif axis == "Y":
                ny = val
            elif axis == "Z":
                nz = val
            elif axis == "E":
                ne = val
        if ne > e and (nx != x or ny != y or nz != z):
            pts.append((nx, ny, nz))
        x, y, z, e = nx, ny, nz, ne

    if pts:
        arr = np.array(pts, dtype=np.float32)
        z_min, z_max = float(arr[:, 2].min()), float(arr[:, 2].max())
        z_norm = (arr[:, 2] - z_min) / max(z_max - z_min, 1e-4)
        # Warm orange -> cyan elevation gradient
        r = np.clip((1.0 - z_norm) * 245 + z_norm * 56, 0, 255).astype(np.uint8)
        g = np.clip((1.0 - z_norm) * 130 + z_norm * 205, 0, 255).astype(np.uint8)
        b = np.clip((1.0 - z_norm) * 40 + z_norm * 248, 0, 255).astype(np.uint8)
        colors = np.stack([r, g, b], axis=1)
        parsed.extra_meta["toolpath_points"] = len(pts)
        return _finalize_point_cloud_metrics(parsed, arr, colors, total_points=len(pts))
    return parsed


def _triangulate_fbx_polygon_indices(indices: list[int]) -> list[tuple[int, int, int]]:
    tris: list[tuple[int, int, int]] = []
    poly: list[int] = []
    for raw in indices:
        if raw < 0:
            poly.append(~raw)
            if len(poly) >= 3:
                for k in range(1, len(poly) - 1):
                    tris.append((poly[0], poly[k], poly[k + 1]))
            poly = []
        else:
            poly.append(raw)
    return tris


def _parse_binary_fbx(data: bytes) -> trimesh.Scene | None:
    if len(data) < 27:
        return None
    version = struct.unpack("<I", data[23:27])[0]
    is_64 = version >= 7500
    null_len = 25 if is_64 else 13
    scene = trimesh.Scene()
    geom_idx = 0

    def read_array(pos: int, tcode: bytes) -> tuple[Any, int]:
        arr_len, encoding, comp_len = struct.unpack("<III", data[pos : pos + 12])
        pos += 12
        blob = data[pos : pos + comp_len]
        pos += comp_len
        if encoding == 1:
            blob = zlib.decompress(blob)
        fmt_map = {b"d": "<d", b"f": "<f", b"i": "<i", b"l": "<q"}
        if tcode in fmt_map:
            dt = np.dtype(fmt_map[tcode])
            return np.frombuffer(blob, dtype=dt, count=arr_len), pos
        return None, pos

    def read_prop(pos: int) -> tuple[Any, int]:
        tcode = data[pos : pos + 1]
        pos += 1
        if tcode in (b"d", b"f", b"i", b"l"):
            return read_array(pos, tcode)
        fixed = {b"Y": 2, b"C": 1, b"I": 4, b"F": 4, b"D": 8, b"L": 8}
        if tcode in fixed:
            return None, pos + fixed[tcode]
        if tcode in (b"S", b"R"):
            slen = struct.unpack("<I", data[pos : pos + 4])[0]
            return None, pos + 4 + slen
        return None, pos

    def walk(pos: int, end_limit: int, current_geom: dict[str, Any] | None = None) -> None:
        nonlocal geom_idx
        while pos + null_len <= end_limit:
            if is_64:
                end_off, num_props, prop_len, name_len = struct.unpack("<QQQB", data[pos : pos + 25])
                hdr = 25
            else:
                end_off, num_props, prop_len, name_len = struct.unpack("<IIIB", data[pos : pos + 13])
                hdr = 13
            if end_off == 0 or end_off > len(data) or end_off <= pos:
                break
            name = data[pos + hdr : pos + hdr + name_len].decode("ascii", errors="ignore")
            p_pos = pos + hdr + name_len
            first_arr = None
            for _ in range(num_props):
                val, p_pos = read_prop(p_pos)
                if first_arr is None and isinstance(val, np.ndarray):
                    first_arr = val
            children_start = pos + hdr + name_len + prop_len
            if name == "Geometry":
                gdict: dict[str, Any] = {}
                if children_start < end_off:
                    walk(children_start, end_off, gdict)
                if "v" in gdict and "i" in gdict:
                    verts = np.asarray(gdict["v"], dtype=np.float64).reshape(-1, 3)
                    tris = _triangulate_fbx_polygon_indices(gdict["i"].tolist())
                    if len(verts) > 0 and tris:
                        geom_idx += 1
                        scene.add_geometry(trimesh.Trimesh(vertices=verts, faces=np.array(tris, dtype=np.int64), process=False), node_name=f"fbx_{geom_idx}")
            elif current_geom is not None and name == "Vertices" and first_arr is not None:
                current_geom["v"] = first_arr
            elif current_geom is not None and name == "PolygonVertexIndex" and first_arr is not None:
                current_geom["i"] = first_arr
            elif children_start < end_off:
                walk(children_start, end_off, current_geom)
            pos = end_off

    walk(27, len(data))
    return scene if len(scene.geometry) > 0 else None


def _parse_fbx(path: Path, parsed: ParsedModel) -> ParsedModel:
    data = path.read_bytes()
    if data.startswith(b"Kaydara FBX Binary"):
        scene = _parse_binary_fbx(data)
        if scene is not None:
            return _finalize_scene_metrics(parsed, scene)
        return parsed

    text = data.decode("utf-8", errors="ignore")
    v_match = re.search(r"Vertices:\s*\*\d+\s*\{\s*a:\s*([^}]+)\}", text, re.S)
    i_match = re.search(r"PolygonVertexIndex:\s*\*\d+\s*\{\s*a:\s*([^}]+)\}", text, re.S)
    if v_match and i_match:
        v_nums = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", v_match.group(1))]
        i_nums = [int(x) for x in re.findall(r"-?\d+", i_match.group(1))]
        verts = np.array(v_nums, dtype=np.float64).reshape(-1, 3)
        tris = _triangulate_fbx_polygon_indices(i_nums)
        if len(verts) > 0 and tris:
            return _finalize_scene_metrics(parsed, trimesh.Scene(trimesh.Trimesh(vertices=verts, faces=np.array(tris, dtype=np.int64), process=False)))
    return parsed


def _parse_wrl_or_x3d(path: Path, parsed: ParsedModel) -> ParsedModel:
    text = path.read_text(encoding="utf-8", errors="ignore")
    if path.suffix.lower() == ".x3d":
        try:
            root = ET.fromstring(text)
            scene = trimesh.Scene()
            for idx, ifs in enumerate(root.iter()):
                if ifs.tag.split("}")[-1] != "IndexedFaceSet":
                    continue
                idx_nums = [int(x) for x in re.findall(r"-?\d+", ifs.attrib.get("coordIndex", ""))]
                coord = next((c for c in ifs.iter() if c.tag.split("}")[-1] == "Coordinate"), None)
                if coord is None:
                    continue
                pts = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", coord.attrib.get("point", ""))]
                tris = _triangulate_minus1_indices(idx_nums)
                if len(pts) >= 9 and tris:
                    verts = np.array(pts, dtype=np.float64).reshape(-1, 3)
                    scene.add_geometry(trimesh.Trimesh(vertices=verts, faces=np.array(tris, dtype=np.int64), process=False), node_name=f"x3d_{idx}")
            if len(scene.geometry) > 0:
                return _finalize_scene_metrics(parsed, scene)
        except Exception:
            return parsed
        return parsed

    p_match = re.search(r"point\s*\[([^\]]+)\]", text, re.S)
    c_match = re.search(r"coordIndex\s*\[([^\]]+)\]", text, re.S)
    if p_match and c_match:
        pts = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", p_match.group(1))]
        idx_nums = [int(x) for x in re.findall(r"-?\d+", c_match.group(1))]
        tris = _triangulate_minus1_indices(idx_nums)
        if len(pts) >= 9 and tris:
            verts = np.array(pts, dtype=np.float64).reshape(-1, 3)
            return _finalize_scene_metrics(parsed, trimesh.Scene(trimesh.Trimesh(vertices=verts, faces=np.array(tris, dtype=np.int64), process=False)))
    return parsed


def _triangulate_minus1_indices(idx_nums: list[int]) -> list[tuple[int, int, int]]:
    tris: list[tuple[int, int, int]] = []
    poly: list[int] = []
    for n in idx_nums:
        if n < 0:
            if len(poly) >= 3:
                for k in range(1, len(poly) - 1):
                    tris.append((poly[0], poly[k], poly[k + 1]))
            poly = []
        else:
            poly.append(n)
    if len(poly) >= 3:
        for k in range(1, len(poly) - 1):
            tris.append((poly[0], poly[k], poly[k + 1]))
    return tris


def _parse_usda_text(text: str) -> trimesh.Scene | None:
    p_match = re.search(r"point3f\[\]\s+points\s*=\s*\[([^\]]+)\]", text, re.S)
    c_match = re.search(r"int\[\]\s+faceVertexCounts\s*=\s*\[([^\]]+)\]", text, re.S)
    i_match = re.search(r"int\[\]\s+faceVertexIndices\s*=\s*\[([^\]]+)\]", text, re.S)
    if not (p_match and c_match and i_match):
        return None
    pts = [float(x) for x in re.findall(r"[-+]?\d*\.?\d+(?:[eE][-+]?\d+)?", p_match.group(1))]
    counts = [int(x) for x in re.findall(r"\d+", c_match.group(1))]
    indices = [int(x) for x in re.findall(r"\d+", i_match.group(1))]
    tris: list[tuple[int, int, int]] = []
    cur = 0
    for cnt in counts:
        poly = indices[cur : cur + cnt]
        cur += cnt
        if len(poly) >= 3:
            for k in range(1, len(poly) - 1):
                tris.append((poly[0], poly[k], poly[k + 1]))
    if len(pts) >= 9 and tris:
        verts = np.array(pts, dtype=np.float64).reshape(-1, 3)
        return trimesh.Scene(trimesh.Trimesh(vertices=verts, faces=np.array(tris, dtype=np.int64), process=False))
    return None


def _parse_usd(path: Path, parsed: ParsedModel) -> ParsedModel:
    ext = path.suffix.lower()
    if ext == ".usda":
        scene = _parse_usda_text(path.read_text(encoding="utf-8", errors="ignore"))
        if scene is not None:
            return _finalize_scene_metrics(parsed, scene)
    elif ext == ".usdz":
        try:
            with zipfile.ZipFile(path, "r") as zf:
                for name in zf.namelist():
                    if name.lower().endswith(".usda"):
                        scene = _parse_usda_text(zf.read(name).decode("utf-8", errors="ignore"))
                        if scene is not None:
                            return _finalize_scene_metrics(parsed, scene)
        except Exception:
            pass
    return parsed


def _parse_point_cloud(path: Path, parsed: ParsedModel) -> ParsedModel:
    lines = path.read_text(encoding="utf-8", errors="ignore").splitlines()
    pts: list[tuple[float, float, float]] = []
    cols: list[tuple[int, int, int]] = []
    has_colors = True
    in_pcd_data = path.suffix.lower() != ".pcd"

    for line in lines:
        s = line.strip()
        if not s or s.startswith("#"):
            continue
        if not in_pcd_data:
            if s.upper().startswith("DATA"):
                if "ASCII" not in s.upper():
                    return parsed
                in_pcd_data = True
            continue
        parts = s.replace(",", " ").split()
        if len(parts) < 3:
            continue
        try:
            x, y, z = float(parts[0]), float(parts[1]), float(parts[2])
        except ValueError:
            continue
        pts.append((x, y, z))
        if has_colors and len(parts) >= 6:
            try:
                r, g, b = float(parts[3]), float(parts[4]), float(parts[5])
                if max(r, g, b) <= 1.0:
                    r, g, b = r * 255.0, g * 255.0, b * 255.0
                cols.append((int(np.clip(r, 0, 255)), int(np.clip(g, 0, 255)), int(np.clip(b, 0, 255))))
            except ValueError:
                has_colors = False
        else:
            has_colors = False

    if not pts:
        return parsed
    arr = np.array(pts, dtype=np.float32)
    c_arr = np.array(cols, dtype=np.uint8) if (has_colors and len(cols) == len(pts)) else None
    return _finalize_point_cloud_metrics(parsed, arr, c_arr, total_points=len(pts))


def _parse_blend(path: Path, parsed: ParsedModel) -> ParsedModel:
    try:
        raw_head = path.read_bytes()
        if raw_head[:2] == b"\x1f\x8b":
            raw_head = gzip.decompress(raw_head)
    except Exception:
        return parsed

    if not raw_head.startswith(b"BLENDER"):
        return parsed

    ptr_size = 8 if raw_head[7:8] == b"-" else 4
    endian = "<" if raw_head[8:9] == b"v" else ">"
    ver_str = raw_head[9:12].decode("ascii", errors="ignore")
    if len(ver_str) == 3 and ver_str.isdigit():
        parsed.extra_meta["blender_version"] = f"{ver_str[0]}.{ver_str[1:]}"

    bhead_fmt = f"{endian}4sI{'Q' if ptr_size == 8 else 'I'}II"
    bhead_size = struct.calcsize(bhead_fmt)
    pos = 12
    # Scan first 64 BHead blocks for TEST preview thumbnail
    for _ in range(64):
        if pos + bhead_size > len(raw_head):
            break
        code, size, _, _, _ = struct.unpack(bhead_fmt, raw_head[pos : pos + bhead_size])
        data_start = pos + bhead_size
        data_end = data_start + size
        if code == b"TEST" and size >= 8 and data_end <= len(raw_head):
            w, h = struct.unpack(f"{endian}II", raw_head[data_start : data_start + 8])
            if 4 <= w <= 512 and 4 <= h <= 512 and size >= 8 + w * h * 4:
                rgba = raw_head[data_start + 8 : data_start + 8 + w * h * 4]
                img = Image.frombytes("RGBA", (w, h), rgba).transpose(Image.Transpose.FLIP_TOP_BOTTOM)
                buf = io.BytesIO()
                img.save(buf, format="PNG")
                parsed.embedded_thumb_png = buf.getvalue()
            break
        if code == b"ENDB":
            break
        pos = data_end
    return parsed


def _parse_scad(path: Path, parsed: ParsedModel) -> ParsedModel:
    from backend.parametric import evaluate_parametric_file

    text = path.read_text(encoding="utf-8", errors="ignore")
    modules = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", text)
    line_count = len(text.splitlines())

    res = evaluate_parametric_file(path, allow_subprocess=False)
    scene = res.get("scene")
    if res.get("ok") and scene is not None and len(scene.geometry) > 0:
        parsed.extra_meta["parameters"] = res.get("parameters", [])
        parsed.extra_meta["parametric_engine"] = res.get("engine", "ocp_scad")
        parsed.extra_meta["modules"] = modules[:30]
        parsed.extra_meta["line_count"] = line_count
        parsed.extra_meta.update(res.get("cad_meta", {}))
        return _finalize_scene_metrics(
            parsed,
            scene,
            override_vol_cm3=res.get("volume_cm3"),
            override_area_cm2=res.get("area_cm2"),
        )

    params: dict[str, str] = {}
    for m in re.finditer(r"^([A-Za-z_][A-Za-z0-9_]*)\s*=\s*([^;\n]+);", text, re.M):
        key = m.group(1)
        if not key.startswith("$") and len(params) < 30:
            params[key] = m.group(2).strip()
    parsed.extra_meta["parameters"] = params
    parsed.extra_meta["modules"] = modules[:30]
    parsed.extra_meta["line_count"] = line_count
    return parsed


def _parse_pycad(path: Path, parsed: ParsedModel) -> ParsedModel:
    from backend.parametric import extract_pycad_parameters

    code = path.read_text(encoding="utf-8", errors="ignore")
    parsed.extra_meta["parameters"] = extract_pycad_parameters(code)
    parsed.extra_meta["parametric_engine"] = "ocp_python"
    parsed.extra_meta["execution_required"] = True
    parsed.extra_meta["line_count"] = len(code.splitlines())
    return parsed


def _parse_dicom(path: Path, parsed: ParsedModel) -> ParsedModel:
    from skimage.measure import marching_cubes

    from backend.dicom_engine import (
        compute_dynamic_window_presets,
        get_cached_series_from_file,
        render_mpr_orthoslices_png_bytes,
    )

    series, vol = get_cached_series_from_file(path, anonymize=True)
    hu_min = float(vol.min())
    hu_max = float(vol.max())
    presets, rec_key = compute_dynamic_window_presets(series, vol)
    rec_wl = float(presets[rec_key]["wl"])
    rec_ww = float(presets[rec_key]["ww"])
    threshold = 350.0 if (hu_min < 350.0 < hu_max and rec_key != "mri_auto") else float((hu_min + hu_max) * 0.5)

    parsed.embedded_thumb_png = render_mpr_orthoslices_png_bytes(
        series,
        vol,
        window_center=rec_wl,
        window_width=rec_ww,
        size=512,
    )

    nz, ny, nx = vol.shape
    dz, dy, dx = series.spacing_mm
    parsed.extra_meta["dicom"] = {
        "series_uid": series.series_uid,
        "modality": series.modality,
        "series_description": series.series_description,
        "patient_label": series.patient_label,
        "anonymized": series.anonymized,
        "shape_zyx": [int(nz), int(ny), int(nx)],
        "spacing_mm": [float(dz), float(dy), float(dx)],
        "slice_count": int(nz),
        "hu_min": round(hu_min, 1),
        "hu_max": round(hu_max, 1),
        "threshold_hu": round(threshold, 1),
        "recommended_preset": rec_key,
    }
    parsed.extra_meta["dicom_title"] = f"{series.modality} — {series.patient_label} ({nz} {'slice' if nz == 1 else 'slices'})"

    if nz == 1:
        # 2D Panoramic (.pano / PX) or Intra-Oral (.rvg / IO): build a crisp 2.5D radiographic relief plate
        sl = vol[0, :, :]
        step_y = max(1, ny // 90)
        step_x = max(1, nx // 160)
        sub = sl[::step_y, ::step_x]
        gh, gw = sub.shape
        if gh >= 2 and gw >= 2:
            low = rec_wl - rec_ww * 0.5
            high = rec_wl + rec_ww * 0.5
            norm = np.clip((sub - low) / max(high - low, 1e-4), 0.0, 1.0)
            phys_w = max(nx * dx, 20.0)
            phys_h = max(ny * dy, 20.0)
            xs = np.linspace(-phys_w * 0.5, phys_w * 0.5, gw, dtype=np.float32)
            ys = np.linspace(phys_h * 0.5, -phys_h * 0.5, gh, dtype=np.float32)
            xx, yy = np.meshgrid(xs, ys)
            zz = (norm * 2.5).astype(np.float32)
            verts = np.stack([xx.ravel(), yy.ravel(), zz.ravel()], axis=-1)
            idx_grid = np.arange(gh * gw, dtype=np.int32).reshape(gh, gw)
            f1 = np.stack([idx_grid[:-1, :-1].ravel(), idx_grid[1:, :-1].ravel(), idx_grid[1:, 1:].ravel()], axis=-1)
            f2 = np.stack([idx_grid[:-1, :-1].ravel(), idx_grid[1:, 1:].ravel(), idx_grid[:-1, 1:].ravel()], axis=-1)
            faces = np.vstack([f1, f2])
            gray = (norm.ravel() * 255.0).astype(np.uint8)
            vcols = np.stack([gray, gray, gray, np.full_like(gray, 255)], axis=-1)
            plate = trimesh.Trimesh(vertices=verts, faces=faces, vertex_colors=vcols, process=False)
            return _finalize_scene_metrics(parsed, trimesh.Scene(plate))

    if nz >= 2 and ny >= 2 and nx >= 2 and hu_min < threshold < hu_max:
        padded = np.pad(vol, pad_width=1, mode="constant", constant_values=-1000.0)
        verts, faces, _, _ = marching_cubes(padded, level=float(threshold), spacing=series.spacing_mm)
        verts_xyz = verts[:, [2, 1, 0]]
        mesh = trimesh.Trimesh(vertices=verts_xyz, faces=faces, process=False)
        mesh.visual.face_colors = np.tile(np.array([235, 224, 200, 255], dtype=np.uint8), (len(faces), 1))
        return _finalize_scene_metrics(parsed, trimesh.Scene(mesh))

    parsed.dim_x = round(float(nx * dx), 2)
    parsed.dim_y = round(float(ny * dy), 2)
    parsed.dim_z = round(float(nz * dz), 2)
    return parsed


def export_preview_cache(parsed: ParsedModel, cache_glb_path: Path) -> Path | None:
    cache_glb_path.parent.mkdir(parents=True, exist_ok=True)
    if parsed.scene is not None and len(parsed.scene.geometry) > 0:
        glb_bytes = parsed.scene.export(file_type="glb")
        if glb_bytes:
            cache_glb_path.write_bytes(glb_bytes)
            return cache_glb_path
    if parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0:
        pc_path = cache_glb_path.with_suffix(".pc.json")
        pos = np.round(parsed.point_cloud["positions"].astype(np.float32), 3).flatten().tolist()
        cols = parsed.point_cloud["colors"]
        payload = {
            "positions": pos,
            "colors": cols.flatten().tolist() if cols is not None else None,
        }
        pc_path.write_text(json.dumps(payload, separators=(",", ":")), encoding="utf-8")
        return pc_path
    return None


def parse_3d_file(path: Path, cache_glb_path: Path | None = None) -> ParsedModel:
    """Parse any supported 3D file into a unified ParsedModel and optional GLB/PC cache."""
    ext = resolve_3d_extension(path.name) or path.suffix.lower()
    spec = get_format_spec(ext)
    family = spec.family if spec else "unknown"
    parsed = ParsedModel(ext=ext, family=family)

    # Guard against multi-hundred-MB CAD/mesh monsters freezing bulk scan worker threads
    try:
        st_size = path.stat().st_size
        cad_limit = 80 * 1024 * 1024
        general_limit = 250 * 1024 * 1024
        if (ext in (".step", ".stp", ".iges", ".igs", ".brep", ".brp", ".fcstd") and st_size > cad_limit) or (
            st_size > general_limit
        ):
            parsed.extra_meta["large_file_deferred"] = True
            parsed.extra_meta["size_mb"] = round(st_size / (1024 * 1024), 1)
            return parsed
    except OSError:
        pass

    try:
        if ext in (".step", ".stp", ".iges", ".igs", ".brep", ".brp"):
            parsed = _parse_ocp_file(path, parsed)
        elif ext == ".fcstd":
            parsed = _parse_fcstd(path, parsed)
        elif ext == ".drc":
            parsed = _parse_draco(path, parsed)
        elif ext in (".stl", ".3mf", ".obj", ".ply", ".glb", ".gltf", ".off", ".dae", ".amf"):
            parsed = _parse_trimesh_native(path, parsed)
        elif ext == ".vox":
            parsed = _parse_vox(path, parsed)
        elif ext in (".gcode", ".gco"):
            parsed = _parse_gcode(path, parsed)
        elif ext == ".fbx":
            parsed = _parse_fbx(path, parsed)
        elif ext in (".wrl", ".x3d"):
            parsed = _parse_wrl_or_x3d(path, parsed)
        elif ext in (".usda", ".usdz"):
            parsed = _parse_usd(path, parsed)
        elif ext in (".xyz", ".pts", ".pcd"):
            parsed = _parse_point_cloud(path, parsed)
        elif ext == ".blend":
            parsed = _parse_blend(path, parsed)
        elif ext == ".scad":
            parsed = _parse_scad(path, parsed)
        elif ext == ".pycad":
            parsed = _parse_pycad(path, parsed)
        elif ext in (".dcm", ".dicom", ".pano", ".rvg", ".nii", ".nii.gz", ".nrrd"):
            parsed = _parse_dicom(path, parsed)
    except Exception as exc:
        parsed.extra_meta["parse_error"] = str(exc)[:200]

    if cache_glb_path is not None and parsed.can_render_3d:
        try:
            export_preview_cache(parsed, cache_glb_path)
        except Exception as exc:
            parsed.extra_meta["export_error"] = str(exc)[:200]

    return parsed
