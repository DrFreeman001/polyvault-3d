"""Universal 3D geometry, CAD B-Rep, Draco, voxel, G-code & metadata parser."""

from __future__ import annotations

import base64
import gzip
import io
import json
import math
import os
import re
import secrets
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

MAX_3MF_UNCOMPRESSED_MODEL_BYTES = 48 * 1024 * 1024  # 48 MB uncompressed .model XML cap during scans
MAX_PREVIEW_GLB_FACES = 500_000  # Avoid multi-hundred-MB GLB export buffers on dense meshes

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
    preview_tris: np.ndarray | None = field(default=None, repr=False)
    preview_face_rgb: np.ndarray | None = field(default=None, repr=False)


_STL_BINARY_DTYPE = np.dtype([("n", "<f4", (3,)), ("v", "<f4", (3, 3)), ("attr", "<u2")])
_XML_META_RE = re.compile(r'<metadata\b[^>]*\bname\s*=\s*"([^"]+)"[^>]*>([^<]*)</metadata>', re.I)
_XML_OBJ_NAME_RE = re.compile(r'<object\b[^>]*\bname\s*=\s*"([^"]+)"', re.I)
_RESERVED_EXTRA_META_KEYS: frozenset[str] = frozenset({
    "quarantined_to",
    "quarantined_original_path",
    "is_offline",
    "repaired_from_id",
    "print_audit",
    "draco_retired_via",
    "draco_quarantine_path",
    "draco_profile",
    "draco_quality",
    "draco_converted_from",
    "draco_source_id",
    "draco_compressed_id",
    "ai_classification",
    "ai_description",
    "ai_tags",
    "execution_required",
    "large_file_deferred",
    "slicer_3mf",
    "object_names",
})


def _safe_3mf_meta_key(raw_key: str) -> str:
    cleaned = str(raw_key or "").strip()
    low = cleaned.lower()
    if low in _RESERVED_EXTRA_META_KEYS or low.startswith(("quarantined_", "draco_", "repaired_", "print_audit")):
        return f"3mf_meta_{cleaned}"
    return cleaned


def _compute_tris_metrics_fast(tris: np.ndarray) -> tuple[tuple[float, float, float], float, float]:
    """Vectorized float32 bbox, surface area (mm^2), and signed volume (mm^3) on (F, 3, 3) triangles."""
    pts = tris.reshape(-1, 3)
    mins = pts.min(axis=0)
    maxs = pts.max(axis=0)
    extents = maxs - mins
    v0 = tris[:, 0]
    e1 = tris[:, 1] - v0
    e2 = tris[:, 2] - v0
    cx = e1[:, 1] * e2[:, 2] - e1[:, 2] * e2[:, 1]
    cy = e1[:, 2] * e2[:, 0] - e1[:, 0] * e2[:, 2]
    cz = e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]
    area_mm2 = float(0.5 * np.sqrt(cx * cx + cy * cy + cz * cz).sum())
    vol_mm3 = abs(float((v0[:, 0] * cx + v0[:, 1] * cy + v0[:, 2] * cz).sum()) / 6.0)
    return (float(extents[0]), float(extents[1]), float(extents[2])), area_mm2, vol_mm3


def _parse_stl_bulk_fast(raw: bytes, parsed: ParsedModel) -> ParsedModel | None:
    """Zero-copy NumPy float32 Binary STL fast-path (skips trimesh vertex welding & edge graphs)."""
    size = len(raw)
    if size < 84 or raw[:2] == b"\x30\x82":
        return None
    tri_cnt = struct.unpack_from("<I", raw, 80)[0]
    if tri_cnt < 1 or abs((84 + tri_cnt * 50) - size) > 2:
        return None
    if raw[:5].lower() == b"solid" and (84 + tri_cnt * 50 != size or b"facet" in raw[84:340].lower()):
        return None

    recs = np.frombuffer(raw, dtype=_STL_BINARY_DTYPE, offset=84, count=tri_cnt)
    tris = recs["v"]  # zero-copy view (tri_cnt, 3, 3) float32
    pts = tris.reshape(-1, 3)
    mins = pts.min(axis=0)
    maxs = pts.max(axis=0)
    if not (np.all(np.isfinite(mins)) and np.all(np.isfinite(maxs))):
        valid = np.all(np.isfinite(tris.reshape(tri_cnt, 9)), axis=1)
        if not np.any(valid):
            return parsed
        tris = tris[valid]

    (dx, dy, dz), area_mm2, vol_mm3 = _compute_tris_metrics_fast(tris)
    n_faces = int(len(tris))
    parsed.can_render_3d = True
    parsed.body_count = 1
    parsed.face_count = n_faces
    parsed.vertex_count = max(3, n_faces // 2 + 2)
    parsed.is_watertight = vol_mm3 > 1e-3
    parsed.dim_x = round(dx, 2)
    parsed.dim_y = round(dy, 2)
    parsed.dim_z = round(dz, 2)
    parsed.area_cm2 = round(max(0.0, area_mm2) / 100.0, 3)
    parsed.volume_cm3 = round(max(0.0, vol_mm3) / 1000.0, 3)

    max_preview = 10_000
    step = max(1, n_faces // max_preview)
    parsed.preview_tris = np.ascontiguousarray(tris[::step][:max_preview], dtype=np.float32)
    return parsed


def _extract_scene_transformed_meshes(scene: trimesh.Scene) -> list[trimesh.Trimesh]:
    """Traverse scene.graph.nodes_geometry applying node transforms; require non-empty finite faces."""
    meshes: list[trimesh.Trimesh] = []
    nodes = list(scene.graph.nodes_geometry)
    if nodes:
        for node_name in nodes:
            transform, geom_name = scene.graph[node_name]
            geom = scene.geometry.get(geom_name)
            if not isinstance(geom, trimesh.Trimesh) or len(geom.vertices) == 0 or len(geom.faces) == 0:
                continue
            m_copy = geom.copy()
            if transform is not None and not np.allclose(transform, np.eye(4)):
                m_copy.apply_transform(transform)
            verts = np.asarray(m_copy.vertices, dtype=np.float64)
            if len(verts) == 0 or not np.all(np.isfinite(verts)):
                continue
            meshes.append(m_copy)
    else:
        for geom in scene.geometry.values():
            if not isinstance(geom, trimesh.Trimesh) or len(geom.vertices) == 0 or len(geom.faces) == 0:
                continue
            verts = np.asarray(geom.vertices, dtype=np.float64)
            if len(verts) == 0 or not np.all(np.isfinite(verts)):
                continue
            meshes.append(geom)
    return meshes


def _finalize_scene_metrics(
    parsed: ParsedModel,
    scene: trimesh.Scene,
    override_vol_cm3: float | None = None,
    override_area_cm2: float | None = None,
    *,
    fast_metrics: bool = False,
    drop_scene: bool = False,
) -> ParsedModel:
    if fast_metrics:
        nodes = list(scene.graph.nodes_geometry)
        node_items: list[tuple[Any, trimesh.Trimesh]] = []
        if nodes:
            for node_name in nodes:
                transform, geom_name = scene.graph[node_name]
                geom = scene.geometry.get(geom_name)
                if isinstance(geom, trimesh.Trimesh) and len(geom.vertices) > 0 and len(geom.faces) > 0:
                    node_items.append((transform, geom))
        else:
            for geom in scene.geometry.values():
                if isinstance(geom, trimesh.Trimesh) and len(geom.vertices) > 0 and len(geom.faces) > 0:
                    node_items.append((None, geom))

        if not node_items:
            return parsed

        gmin = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
        gmax = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)
        total_area_mm2 = 0.0
        total_vol_mm3 = 0.0
        total_verts = 0
        total_faces_cnt = 0
        valid_bodies = 0
        preview_chunks: list[np.ndarray] = []
        preview_colors: list[np.ndarray] = []
        max_preview = 10_000
        est_faces = max(1, int(sum(len(g.faces) for _, g in node_items)))
        stride = max(1, est_faces // max_preview)

        for transform, geom in node_items:
            verts = np.asarray(geom.vertices, dtype=np.float32)
            if transform is not None and not np.allclose(transform, np.eye(4)):
                verts = np.asarray(trimesh.transformations.transform_points(verts, transform), dtype=np.float32)
            if not np.all(np.isfinite(verts)):
                continue
            faces = np.asarray(geom.faces, dtype=np.int64)
            if len(faces) == 0:
                continue
            tris = verts[faces]
            pts = tris.reshape(-1, 3).astype(np.float64)
            m_min = pts.min(axis=0)
            m_max = pts.max(axis=0)
            if not (np.all(np.isfinite(m_min)) and np.all(np.isfinite(m_max))):
                continue
            gmin = np.minimum(gmin, m_min)
            gmax = np.maximum(gmax, m_max)
            valid_bodies += 1
            total_verts += len(verts)
            total_faces_cnt += len(faces)
            _, a_mm2, v_mm3 = _compute_tris_metrics_fast(tris)
            total_area_mm2 += a_mm2
            total_vol_mm3 += v_mm3

            sub_idx = np.arange(0, len(faces), stride, dtype=np.int64)
            sub_tris = np.ascontiguousarray(tris[sub_idx], dtype=np.float32)
            preview_chunks.append(sub_tris)
            fcol: np.ndarray | None = None
            try:
                vis = geom.visual
                if getattr(vis, "kind", None) == "face" and len(vis.face_colors) == len(faces):
                    fcol = np.asarray(vis.face_colors[sub_idx, :3], dtype=np.float32)
                elif getattr(vis, "kind", None) == "vertex" and len(vis.vertex_colors) == len(verts):
                    vcols = np.asarray(vis.vertex_colors[:, :3], dtype=np.float32)
                    fcol = vcols[faces[sub_idx]].mean(axis=1)
                elif hasattr(vis, "material") and hasattr(vis.material, "main_color") and vis.material.main_color is not None:
                    mc = np.asarray(vis.material.main_color[:3], dtype=np.float32)
                    fcol = np.tile(mc, (len(sub_idx), 1))
            except Exception:
                fcol = None
            if fcol is not None and not np.all(fcol == 0):
                preview_colors.append(fcol)

        if valid_bodies == 0 or not (np.all(np.isfinite(gmin)) and np.all(np.isfinite(gmax))):
            return parsed

        extents = gmax - gmin
        if not np.all(np.isfinite(extents)):
            return parsed

        parsed.can_render_3d = True
        parsed.body_count = valid_bodies
        parsed.vertex_count = int(total_verts)
        parsed.face_count = int(total_faces_cnt)
        parsed.dim_x = round(float(extents[0]), 2)
        parsed.dim_y = round(float(extents[1]), 2)
        parsed.dim_z = round(float(extents[2]), 2)

        parsed.is_watertight = total_vol_mm3 > 1e-3
        parsed.volume_cm3 = (
            round(float(max(0.0, override_vol_cm3)), 3)
            if override_vol_cm3 is not None and math.isfinite(override_vol_cm3)
            else round(max(0.0, total_vol_mm3) / 1000.0, 3)
        )
        parsed.area_cm2 = (
            round(float(max(0.0, override_area_cm2)), 3)
            if override_area_cm2 is not None and math.isfinite(override_area_cm2)
            else round(max(0.0, total_area_mm2) / 100.0, 3)
        )
        if preview_chunks:
            merged_tris = np.vstack(preview_chunks)[:max_preview]
            parsed.preview_tris = np.ascontiguousarray(merged_tris, dtype=np.float32)
            if len(preview_colors) == len(preview_chunks):
                parsed.preview_face_rgb = np.ascontiguousarray(np.vstack(preview_colors)[: len(parsed.preview_tris)], dtype=np.float32)
        parsed.scene = None if drop_scene else scene
        return parsed

    meshes = _extract_scene_transformed_meshes(scene)
    if not meshes:
        return parsed

    gmin = np.array([np.inf, np.inf, np.inf], dtype=np.float64)
    gmax = np.array([-np.inf, -np.inf, -np.inf], dtype=np.float64)
    for m in meshes:
        b = m.bounds
        if b is not None and b.shape == (2, 3) and np.all(np.isfinite(b)):
            gmin = np.minimum(gmin, b[0])
            gmax = np.maximum(gmax, b[1])
    if not (np.all(np.isfinite(gmin)) and np.all(np.isfinite(gmax))):
        return parsed
    extents = gmax - gmin
    if not np.all(np.isfinite(extents)):
        return parsed

    parsed.can_render_3d = True
    parsed.body_count = len(meshes)
    parsed.vertex_count = int(sum(len(m.vertices) for m in meshes))
    parsed.face_count = int(sum(len(m.faces) for m in meshes))
    parsed.scene = scene
    parsed.is_watertight = all(bool(m.is_watertight) for m in meshes)
    parsed.dim_x = round(float(extents[0]), 2)
    parsed.dim_y = round(float(extents[1]), 2)
    parsed.dim_z = round(float(extents[2]), 2)

    if override_vol_cm3 is not None and math.isfinite(override_vol_cm3):
        parsed.volume_cm3 = round(float(max(0.0, override_vol_cm3)), 3)
    else:
        vol_mm3 = 0.0
        for m in meshes:
            try:
                if m.is_watertight:
                    v = abs(float(m.volume))
                    if math.isfinite(v):
                        vol_mm3 += v
            except Exception:
                pass
        parsed.volume_cm3 = round(vol_mm3 / 1000.0, 3)

    if override_area_cm2 is not None and math.isfinite(override_area_cm2):
        parsed.area_cm2 = round(float(max(0.0, override_area_cm2)), 3)
    else:
        area_mm2 = sum(float(m.area) for m in meshes if np.isfinite(m.area))
        parsed.area_cm2 = round(area_mm2 / 100.0, 3)

    return parsed


def _finalize_point_cloud_metrics(
    parsed: ParsedModel,
    positions: np.ndarray,
    colors: np.ndarray | None,
    total_points: int | None = None,
    *,
    override_extents: tuple[float, float, float] | None = None,
) -> ParsedModel:
    if positions is None or len(positions) == 0:
        return parsed
    pos = np.asarray(positions, dtype=np.float32)
    if pos.ndim != 2 or pos.shape[1] != 3:
        return parsed

    finite_mask = np.isfinite(pos).all(axis=1)
    if not np.any(finite_mask):
        return parsed
    if not np.all(finite_mask):
        pos = pos[finite_mask]
        if colors is not None:
            c_arr = np.asarray(colors, dtype=np.uint8)
            colors = c_arr[finite_mask] if len(c_arr) == len(finite_mask) else None

    if len(pos) == 0:
        return parsed

    if override_extents is not None and all(math.isfinite(v) for v in override_extents):
        extents = np.array(override_extents, dtype=np.float64)
    else:
        pos64 = pos.astype(np.float64)
        mins = np.min(pos64, axis=0)
        maxs = np.max(pos64, axis=0)
        extents = maxs - mins
        if not np.all(np.isfinite(extents)):
            return parsed

    parsed.can_render_3d = True
    parsed.is_point_cloud = True
    eff_total = len(pos) if not np.all(finite_mask) else int(total_points if total_points is not None else len(pos))
    parsed.vertex_count = eff_total
    parsed.face_count = 0
    parsed.body_count = 1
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


def _extract_3mf_extras(source: Path | io.BytesIO) -> tuple[bytes | None, dict[str, Any]]:
    thumb: bytes | None = None
    meta: dict[str, Any] = {}
    try:
        with zipfile.ZipFile(source, "r") as zf:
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
                    info = zf.getinfo(model_xml)
                    if info.file_size <= 524_288:
                        root = ET.fromstring(zf.read(model_xml))
                        obj_names = []
                        for elem in root.iter():
                            tag = elem.tag.split("}")[-1].lower()
                            if tag == "metadata" and elem.attrib.get("name") and elem.text:
                                meta[_safe_3mf_meta_key(elem.attrib["name"])] = elem.text.strip()[:120]
                            elif tag == "object" and elem.attrib.get("name"):
                                obj_names.append(elem.attrib["name"])
                        if obj_names:
                            meta["object_names"] = obj_names[:20]
                    else:
                        # Avoid building a multi-GB ElementTree DOM for huge .model XML meshes
                        with zf.open(model_xml, "r") as mfh:
                            head_xml = mfh.read(262_144).decode("utf-8", errors="ignore")
                        for m_name, m_val in _XML_META_RE.findall(head_xml):
                            if m_name and m_val.strip():
                                meta[_safe_3mf_meta_key(m_name)] = m_val.strip()[:120]
                        obj_names = _XML_OBJ_NAME_RE.findall(head_xml)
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


def _parse_trimesh_native(
    path: Path,
    parsed: ParsedModel,
    *,
    bulk_scan: bool = False,
    drop_scene: bool = False,
) -> ParsedModel:
    ext = path.suffix.lower()
    if ext == ".stl" and bulk_scan and drop_scene:
        try:
            raw = path.read_bytes()
            fast = _parse_stl_bulk_fast(raw, parsed)
            if fast is not None:
                return fast
        except OSError:
            return parsed

    if ext == ".3mf":
        thumb, meta_3mf = _extract_3mf_extras(path)
        parsed.embedded_thumb_png = thumb
        parsed.extra_meta.update(meta_3mf)

        total_model_uncomp = 0
        try:
            with zipfile.ZipFile(path, "r") as zf_chk:
                total_model_uncomp = sum(
                    int(zi.file_size)
                    for zi in zf_chk.infolist()
                    if zi.filename.lower().endswith(".model")
                )
        except Exception:
            total_model_uncomp = 0
        if total_model_uncomp > MAX_3MF_UNCOMPRESSED_MODEL_BYTES:
            fallback = _parse_3mf_xml_fallback(path, max_total_tris=150_000)
            if fallback is not None and len(fallback.geometry) > 0:
                parsed.extra_meta["sampled_large_mesh"] = True
                parsed.extra_meta["surfel_ver"] = "v273"
                parsed.extra_meta["metrics_approximate"] = True
                parsed.extra_meta["uncompressed_model_mb"] = round(total_model_uncomp / (1024 * 1024), 1)
                return _finalize_scene_metrics(parsed, fallback, fast_metrics=True, drop_scene=drop_scene)
            parsed.extra_meta["large_file_deferred"] = True
            parsed.extra_meta["uncompressed_model_mb"] = round(total_model_uncomp / (1024 * 1024), 1)
            return parsed

    loaded = trimesh.load(str(path), force="scene", process=not bulk_scan)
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
        return _finalize_scene_metrics(parsed, loaded, fast_metrics=bulk_scan, drop_scene=drop_scene)
    return parsed


def _parse_3mf_xml_fallback(
    path: Path,
    max_total_tris: int = 150_000,
    *,
    max_uncompressed_bytes: int = 192 * 1024 * 1024,
    max_verts_per_mesh: int = 600_000,
    max_total_verts: int = 1_200_000,
    max_xml_elements: int = 2_500_000,
) -> trimesh.Scene | None:
    from array import array

    scene = trimesh.Scene()
    try:
        with zipfile.ZipFile(path, "r") as zf:
            model_infos = [zi for zi in zf.infolist() if zi.filename.lower().endswith(".model")]
            total_uncomp = sum(int(zi.file_size) for zi in model_infos)
            if total_uncomp > max_uncompressed_bytes:
                return None

            mesh_idx = 0
            total_tris = 0
            total_verts = 0
            xml_elems = 0
            for zi in model_infos:
                if total_tris >= max_total_tris or xml_elems >= max_xml_elements:
                    break
                in_mesh = False
                verts_buf = array("f")
                tris_buf = array("i")

                def _flush_mesh() -> None:
                    nonlocal mesh_idx, total_tris, verts_buf, tris_buf
                    if len(verts_buf) >= 9 and len(tris_buf) >= 3:
                        v_arr = np.frombuffer(verts_buf, dtype=np.float32).reshape(-1, 3).copy()
                        f_arr = np.frombuffer(tris_buf, dtype=np.int32).reshape(-1, 3).copy()
                        scene.add_geometry(
                            trimesh.Trimesh(vertices=v_arr, faces=f_arr, process=False),
                            node_name=f"obj_{mesh_idx}",
                        )
                        mesh_idx += 1
                        total_tris += len(f_arr)
                    verts_buf = array("f")
                    tris_buf = array("i")

                with zf.open(zi, "r") as fh:
                    for event, elem in ET.iterparse(fh, events=("start", "end")):
                        xml_elems += 1
                        tag = elem.tag.split("}")[-1].lower()
                        if event == "start":
                            if tag == "mesh":
                                in_mesh = True
                                verts_buf = array("f")
                                tris_buf = array("i")
                        else:
                            if in_mesh:
                                if tag == "vertex":
                                    if (len(verts_buf) // 3) < max_verts_per_mesh and total_verts < max_total_verts:
                                        verts_buf.append(float(elem.attrib["x"]))
                                        verts_buf.append(float(elem.attrib["y"]))
                                        verts_buf.append(float(elem.attrib["z"]))
                                        total_verts += 1
                                    elem.clear()
                                elif tag == "triangle":
                                    nv_curr = len(verts_buf) // 3
                                    if total_tris + (len(tris_buf) // 3) < max_total_tris:
                                        v1 = int(elem.attrib["v1"])
                                        v2 = int(elem.attrib["v2"])
                                        v3 = int(elem.attrib["v3"])
                                        if 0 <= v1 < nv_curr and 0 <= v2 < nv_curr and 0 <= v3 < nv_curr:
                                            tris_buf.append(v1)
                                            tris_buf.append(v2)
                                            tris_buf.append(v3)
                                    elem.clear()
                                elif tag in ("vertices", "triangles"):
                                    elem.clear()
                                elif tag == "mesh":
                                    _flush_mesh()
                                    in_mesh = False
                                    elem.clear()
                            else:
                                elem.clear()
                        if xml_elems >= max_xml_elements or total_tris + (len(tris_buf) // 3) >= max_total_tris:
                            if in_mesh:
                                _flush_mesh()
                                in_mesh = False
                            break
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


def _parse_gcode(path: Path, parsed: ParsedModel, *, bulk_scan: bool = False) -> ParsedModel:
    try:
        fsize = path.stat().st_size
    except OSError:
        return parsed

    if bulk_scan and fsize > 2 * 1024 * 1024:
        with path.open("rb") as fh:
            head_raw = fh.read(393_216)
            fh.seek(max(0, fsize - 65_536))
            tail_raw = fh.read(65_536)
        head_lines = head_raw.decode("utf-8", errors="ignore").splitlines()
        tail_lines = tail_raw.decode("utf-8", errors="ignore").splitlines()
        return _parse_gcode_lines(head_lines + tail_lines, parsed, parse_toolpath=False)

    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    return _parse_gcode_lines(lines, parsed, parse_toolpath=True)


def _parse_gcode_lines(lines: list[str], parsed: ParsedModel, *, parse_toolpath: bool = True) -> ParsedModel:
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

    if not parse_toolpath:
        return parsed

    # Parse extruding toolpath coordinates while tracking modal G90/G91/M82/M83/G92 state & full-res bounds on EVERY line
    x = y = z = e = 0.0
    abs_xyz = True
    abs_e = True
    pts: list[tuple[float, float, float]] = []
    emitted_count = 0
    min_x = min_y = min_z = math.inf
    max_x = max_y = max_z = -math.inf
    token_re = re.compile(r"([XYZE])([-+]?(?:\d+\.?\d*|\.\d+))")
    emit_stride = max(1, len(lines) // 25_000) if len(lines) > 40_000 else 1

    for line in lines:
        if not line or line[0] == ";":
            continue
        code = line.split(";", 1)[0].strip()
        if not code:
            continue
        cmd = code.split(None, 1)[0].upper()
        if cmd == "G90":
            abs_xyz = True
            abs_e = True
            continue
        if cmd == "G91":
            abs_xyz = False
            abs_e = False
            continue
        if cmd == "M82":
            abs_e = True
            continue
        if cmd == "M83":
            abs_e = False
            continue
        if cmd == "G92":
            for axis, val_s in token_re.findall(code):
                val = float(val_s)
                if not math.isfinite(val):
                    continue
                if axis == "X":
                    x = val
                elif axis == "Y":
                    y = val
                elif axis == "Z":
                    z = val
                elif axis == "E":
                    e = val
            continue
        if cmd not in ("G0", "G1", "G00", "G01"):
            continue

        nx, ny, nz, ne = x, y, z, e
        de = 0.0
        has_e = False
        for axis, val_s in token_re.findall(code):
            val = float(val_s)
            if not math.isfinite(val):
                continue
            if axis == "X":
                nx = val if abs_xyz else (x + val)
            elif axis == "Y":
                ny = val if abs_xyz else (y + val)
            elif axis == "Z":
                nz = val if abs_xyz else (z + val)
            elif axis == "E":
                has_e = True
                if abs_e:
                    de = val - e
                    ne = val
                else:
                    de = val
                    ne = e + val

        if has_e and de > 0.0 and (nx != x or ny != y or nz != z):
            if nx < min_x:
                min_x = nx
            if nx > max_x:
                max_x = nx
            if ny < min_y:
                min_y = ny
            if ny > max_y:
                max_y = ny
            if nz < min_z:
                min_z = nz
            if nz > max_z:
                max_z = nz
            if emit_stride == 1 or (emitted_count % emit_stride) == 0:
                pts.append((nx, ny, nz))
            emitted_count += 1
        x, y, z, e = nx, ny, nz, ne

    if pts:
        arr = np.array(pts, dtype=np.float32)
        z_min = min_z if math.isfinite(min_z) else float(arr[:, 2].min())
        z_max = max_z if math.isfinite(max_z) else float(arr[:, 2].max())
        z_norm = (arr[:, 2] - z_min) / max(z_max - z_min, 1e-4)
        # Warm orange -> cyan elevation gradient
        r = np.clip((1.0 - z_norm) * 245 + z_norm * 56, 0, 255).astype(np.uint8)
        g = np.clip((1.0 - z_norm) * 130 + z_norm * 205, 0, 255).astype(np.uint8)
        b = np.clip((1.0 - z_norm) * 40 + z_norm * 248, 0, 255).astype(np.uint8)
        colors = np.stack([r, g, b], axis=1)
        parsed.extra_meta["toolpath_points"] = emitted_count
        full_extents = (
            (max_x - min_x, max_y - min_y, max_z - min_z)
            if (math.isfinite(min_x) and math.isfinite(max_x))
            else None
        )
        return _finalize_point_cloud_metrics(
            parsed, arr, colors, total_points=emitted_count, override_extents=full_extents
        )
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
        if not (math.isfinite(x) and math.isfinite(y) and math.isfinite(z)):
            continue
        pts.append((x, y, z))
        if has_colors and len(parts) >= 6:
            try:
                r, g, b = float(parts[3]), float(parts[4]), float(parts[5])
                if not (math.isfinite(r) and math.isfinite(g) and math.isfinite(b)):
                    has_colors = False
                else:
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


def _parse_blend_stream(fh: Any, parsed: ParsedModel, *, seekable: bool) -> ParsedModel:
    header = fh.read(12)
    if len(header) < 12 or not header.startswith(b"BLENDER"):
        return parsed

    ptr_size = 8 if header[7:8] == b"-" else 4
    endian = "<" if header[8:9] == b"v" else ">"
    ver_str = header[9:12].decode("ascii", errors="ignore")
    if len(ver_str) == 3 and ver_str.isdigit():
        parsed.extra_meta["blender_version"] = f"{ver_str[0]}.{ver_str[1:]}"

    bhead_fmt = f"{endian}4sI{'Q' if ptr_size == 8 else 'I'}II"
    bhead_size = struct.calcsize(bhead_fmt)
    scanned_bytes = 12
    max_stream_bytes = 16 * 1024 * 1024

    for _ in range(64):
        raw_bh = fh.read(bhead_size)
        if len(raw_bh) < bhead_size:
            break
        scanned_bytes += bhead_size
        code, size, _, _, _ = struct.unpack(bhead_fmt, raw_bh)
        if code == b"ENDB":
            break
        if code == b"TEST" and 8 <= size <= 4 * 1024 * 1024:
            payload = fh.read(size)
            if len(payload) >= 8:
                w, h = struct.unpack(f"{endian}II", payload[:8])
                if 4 <= w <= 512 and 4 <= h <= 512 and len(payload) >= 8 + w * h * 4:
                    rgba = payload[8 : 8 + w * h * 4]
                    img = Image.frombytes("RGBA", (w, h), rgba).transpose(Image.Transpose.FLIP_TOP_BOTTOM)
                    buf = io.BytesIO()
                    img.save(buf, format="PNG")
                    parsed.embedded_thumb_png = buf.getvalue()
            break
        if size <= 0:
            continue
        if seekable:
            try:
                fh.seek(size, io.SEEK_CUR)
            except OSError:
                break
        else:
            if scanned_bytes + size > max_stream_bytes:
                break
            rem = size
            while rem > 0:
                chunk = fh.read(min(rem, 65536))
                if not chunk:
                    return parsed
                rem -= len(chunk)
                scanned_bytes += len(chunk)
    return parsed


def _parse_blend(path: Path, parsed: ParsedModel) -> ParsedModel:
    try:
        with path.open("rb") as raw_fh:
            magic = raw_fh.read(2)
            raw_fh.seek(0)
            if magic == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=raw_fh, mode="rb") as gz_fh:
                    return _parse_blend_stream(gz_fh, parsed, seekable=False)
            return _parse_blend_stream(raw_fh, parsed, seekable=True)
    except Exception:
        return parsed


def _parse_scad(path: Path, parsed: ParsedModel, *, bulk_scan: bool = False) -> ParsedModel:
    text = path.read_text(encoding="utf-8", errors="ignore")
    return _parse_scad_text(text, path, parsed, bulk_scan=bulk_scan)


def _parse_scad_text(text: str, path: Path | None, parsed: ParsedModel, *, bulk_scan: bool = False) -> ParsedModel:
    modules = re.findall(r"\bmodule\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", text)
    line_count = len(text.splitlines())

    if not bulk_scan and path is not None:
        from backend.parametric import evaluate_parametric_file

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


def export_preview_cache(parsed: ParsedModel, cache_glb_path: Path) -> Path | None:
    cache_glb_path.parent.mkdir(parents=True, exist_ok=True)
    if parsed.scene is not None and len(parsed.scene.geometry) > 0:
        if parsed.face_count > MAX_PREVIEW_GLB_FACES:
            return None
        glb_bytes = parsed.scene.export(file_type="glb")
        if glb_bytes:
            tmp_path = cache_glb_path.with_name(f"{cache_glb_path.name}.{secrets.token_hex(6)}.tmp")
            try:
                tmp_path.write_bytes(glb_bytes)
                os.replace(str(tmp_path), str(cache_glb_path))
            finally:
                try:
                    if tmp_path.is_file():
                        tmp_path.unlink()
                except OSError:
                    pass
            return cache_glb_path
    if parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0:
        pc_path = cache_glb_path.with_suffix(".pc.json")
        pos_arr = np.asarray(parsed.point_cloud["positions"], dtype=np.float32)
        finite_mask = np.isfinite(pos_arr).all(axis=1)
        if not np.any(finite_mask):
            return None
        pos_arr = pos_arr[finite_mask]
        cols = parsed.point_cloud["colors"]
        if cols is not None:
            c_arr = np.asarray(cols, dtype=np.uint8)
            cols = c_arr[finite_mask] if len(c_arr) == len(finite_mask) else None
        payload = {
            "positions": np.round(pos_arr, 3).flatten().tolist(),
            "colors": cols.flatten().tolist() if cols is not None else None,
        }
        tmp_pc = pc_path.with_name(f"{pc_path.name}.{secrets.token_hex(6)}.tmp")
        try:
            tmp_pc.write_text(json.dumps(payload, separators=(",", ":"), allow_nan=False), encoding="utf-8")
            os.replace(str(tmp_pc), str(pc_path))
        finally:
            try:
                if tmp_pc.is_file():
                    tmp_pc.unlink()
            except OSError:
                pass
        return pc_path
    return None


def parse_3d_bytes(data: bytes, filename: str, *, bulk_scan: bool = True) -> ParsedModel:
    """Parse supported 3D bytes in memory (zero temp-file overhead for .zip archive entries)."""
    ext = resolve_3d_extension(filename) or Path(filename).suffix.lower()
    spec = get_format_spec(ext)
    family = spec.family if spec else "unknown"
    parsed = ParsedModel(ext=ext, family=family)
    st_size = len(data)
    if ext == ".stl" and st_size <= 1536 * 1024 * 1024:
        fast = _parse_stl_bulk_fast(data, parsed)
        if fast is not None:
            return fast
    if st_size > 250 * 1024 * 1024:
        parsed.extra_meta["large_file_deferred"] = True
        parsed.extra_meta["size_mb"] = round(st_size / (1024 * 1024), 1)
        return parsed

    try:
        if ext == ".stl":
            fast = _parse_stl_bulk_fast(data, parsed) if bulk_scan else None
            if fast is not None:
                return fast
            loaded = trimesh.load(io.BytesIO(data), file_type="stl", force="scene", process=not bulk_scan)
            if isinstance(loaded, trimesh.Trimesh):
                loaded = trimesh.Scene(loaded)
            if isinstance(loaded, trimesh.Scene):
                return _finalize_scene_metrics(parsed, loaded, fast_metrics=bulk_scan, drop_scene=bulk_scan)
            return parsed
        if ext == ".drc":
            decoded = DracoPy.decode(data)
            pts = np.asarray(decoded.points, dtype=np.float64)
            if len(pts) == 0:
                return parsed
            faces = getattr(decoded, "faces", None)
            if faces is not None and len(faces) > 0:
                mesh = trimesh.Trimesh(vertices=pts, faces=np.asarray(faces, dtype=np.int64), process=False)
                parsed.extra_meta["draco_type"] = "mesh"
                return _finalize_scene_metrics(parsed, trimesh.Scene(mesh), fast_metrics=bulk_scan, drop_scene=bulk_scan)
            parsed.extra_meta["draco_type"] = "point_cloud"
            return _finalize_point_cloud_metrics(parsed, pts.astype(np.float32), None)
        if ext == ".3mf":
            thumb, meta_3mf = _extract_3mf_extras(io.BytesIO(data))
            parsed.embedded_thumb_png = thumb
            parsed.extra_meta.update(meta_3mf)
            total_model_uncomp = 0
            try:
                with zipfile.ZipFile(io.BytesIO(data), "r") as zf_chk:
                    total_model_uncomp = sum(
                        int(zi.file_size)
                        for zi in zf_chk.infolist()
                        if zi.filename.lower().endswith(".model")
                    )
            except Exception:
                total_model_uncomp = 0
            if total_model_uncomp > MAX_3MF_UNCOMPRESSED_MODEL_BYTES:
                parsed.extra_meta["large_file_deferred"] = True
                parsed.extra_meta["uncompressed_model_mb"] = round(total_model_uncomp / (1024 * 1024), 1)
                return parsed
            loaded = trimesh.load(io.BytesIO(data), file_type="3mf", force="scene", process=not bulk_scan)
            if isinstance(loaded, trimesh.Trimesh):
                loaded = trimesh.Scene(loaded)
            if isinstance(loaded, trimesh.Scene):
                return _finalize_scene_metrics(parsed, loaded, fast_metrics=bulk_scan, drop_scene=bulk_scan)
            return parsed
        if ext in (".glb", ".ply", ".off", ".dae", ".amf"):
            loaded = trimesh.load(io.BytesIO(data), file_type=ext.lstrip("."), force="scene", process=not bulk_scan)
            if isinstance(loaded, trimesh.PointCloud):
                colors = loaded.colors[:, :3] if getattr(loaded, "colors", None) is not None and len(loaded.colors) == len(loaded.vertices) else None
                return _finalize_point_cloud_metrics(parsed, np.asarray(loaded.vertices, dtype=np.float32), colors)
            if isinstance(loaded, trimesh.Trimesh):
                loaded = trimesh.Scene(loaded)
            if isinstance(loaded, trimesh.Scene):
                return _finalize_scene_metrics(parsed, loaded, fast_metrics=bulk_scan, drop_scene=bulk_scan)
            return parsed
        if ext == ".blend":
            bio = io.BytesIO(data)
            if data[:2] == b"\x1f\x8b":
                with gzip.GzipFile(fileobj=bio, mode="rb") as gz_fh:
                    return _parse_blend_stream(gz_fh, parsed, seekable=False)
            return _parse_blend_stream(bio, parsed, seekable=True)
        if ext == ".scad":
            return _parse_scad_text(data.decode("utf-8", errors="ignore"), None, parsed, bulk_scan=bulk_scan)
        if ext == ".pycad":
            from backend.parametric import extract_pycad_parameters

            code = data.decode("utf-8", errors="ignore")
            parsed.extra_meta["parameters"] = extract_pycad_parameters(code)
            parsed.extra_meta["parametric_engine"] = "ocp_python"
            parsed.extra_meta["execution_required"] = True
            parsed.extra_meta["line_count"] = len(code.splitlines())
            return parsed
        if ext in (".gcode", ".gco"):
            if bulk_scan and st_size > 2 * 1024 * 1024:
                head_lines = data[:393_216].decode("utf-8", errors="ignore").splitlines()
                tail_lines = data[-65_536:].decode("utf-8", errors="ignore").splitlines()
                return _parse_gcode_lines(head_lines + tail_lines, parsed, parse_toolpath=False)
            return _parse_gcode_lines(data.decode("utf-8", errors="ignore").splitlines(), parsed, parse_toolpath=True)
    except Exception as exc:
        parsed.extra_meta["parse_error"] = str(exc)[:200]
        return parsed

    # Fallback to temp file for CAD B-Rep / FBX / VOX / WRL / X3D / USD / OBJ / GLTF
    with tempfile.TemporaryDirectory(prefix="pv_mem_") as tmpd:
        tmp_p = Path(tmpd) / Path(filename).name
        tmp_p.write_bytes(data)
        return parse_3d_file(tmp_p, cache_glb_path=None, bulk_scan=bulk_scan)


_ASCII_NUM_B = rb"[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?"
_ASCII_3VERTS_RE = re.compile(
    rb"outer\s+loop\s+"
    rb"vertex\s+(" + _ASCII_NUM_B + rb")\s+(" + _ASCII_NUM_B + rb")\s+(" + _ASCII_NUM_B + rb")\s+"
    rb"vertex\s+(" + _ASCII_NUM_B + rb")\s+(" + _ASCII_NUM_B + rb")\s+(" + _ASCII_NUM_B + rb")\s+"
    rb"vertex\s+(" + _ASCII_NUM_B + rb")\s+(" + _ASCII_NUM_B + rb")\s+(" + _ASCII_NUM_B + rb")",
    re.IGNORECASE,
)


def _parse_large_ascii_stl_sampled(path: Path, parsed: ParsedModel, max_sample_tris: int = 160_000) -> ParsedModel | None:
    """Full-stream spatially distributed parser for giant (>120 MB) ASCII STL files."""
    try:
        st_size = path.stat().st_size
        if st_size < 64 or st_size > 1536 * 1024 * 1024:
            return None

        stride = max(1, int(st_size // 240) // max(1, max_sample_tris * 2))
        facets_seen = 0
        raw_candidates: list[bytes] = []
        tail = b""

        with path.open("rb") as fh:
            while True:
                block = fh.read(4 * 1024 * 1024)
                if not block:
                    break
                buf = tail + block
                parts = buf.split(b"endloop")
                tail = parts.pop()[-4096:]
                n_parts = len(parts)
                if n_parts > 0:
                    offset_mod = (-facets_seen) % stride
                    if offset_mod < n_parts:
                        raw_candidates.extend(parts[offset_mod::stride])
                    facets_seen += n_parts
                    if len(raw_candidates) > max_sample_tris * 3:
                        raw_candidates = raw_candidates[::2]
                        stride *= 2

        if not raw_candidates:
            return None

        matches: list[tuple[bytes, ...]] = []
        for cand in raw_candidates:
            m = _ASCII_3VERTS_RE.search(cand)
            if m is not None:
                matches.append(m.groups())

        if not matches:
            return None

        if len(matches) > max_sample_tris:
            idx = np.linspace(0, len(matches) - 1, max_sample_tris, dtype=np.int64)
            matches = [matches[int(j)] for j in idx]

        sub_tris = np.asarray(matches, dtype=np.float32).reshape(-1, 3, 3)
        valid = np.all(np.isfinite(sub_tris.reshape(len(sub_tris), 9)), axis=1)
        if not np.any(valid):
            return None
        if not np.all(valid):
            sub_tris = sub_tris[valid]

        total_faces = max(len(sub_tris), facets_seen)
        (dx, dy, dz), area_mm2, vol_mm3 = _compute_tris_metrics_fast(sub_tris)
        scale_factor = float(total_faces) / max(1.0, float(len(sub_tris)))
        parsed.can_render_3d = True
        parsed.body_count = 1
        parsed.face_count = int(total_faces)
        parsed.vertex_count = max(3, int(total_faces) // 2 + 2)
        parsed.is_watertight = False
        parsed.dim_x = round(dx, 2)
        parsed.dim_y = round(dy, 2)
        parsed.dim_z = round(dz, 2)
        parsed.area_cm2 = round(max(0.0, area_mm2 * scale_factor) / 100.0, 3)
        parsed.volume_cm3 = round(max(0.0, vol_mm3 * scale_factor) / 1000.0, 3)
        parsed.preview_tris = np.ascontiguousarray(sub_tris, dtype=np.float32)
        parsed.extra_meta["sampled_large_mesh"] = True
        parsed.extra_meta["surfel_ver"] = "v273"
        parsed.extra_meta["metrics_approximate"] = True
        parsed.extra_meta["size_mb"] = round(st_size / (1024 * 1024), 1)
        return parsed
    except Exception:
        return None


def _parse_large_stl_sampled(path: Path, parsed: ParsedModel, max_sample_tris: int = 160_000) -> ParsedModel | None:
    """Zero-RAM buffered Binary STL & full-stream ASCII STL parser for multi-hundred-MB / GB figurines."""
    try:
        st_size = path.stat().st_size
        if st_size < 64:
            return None
        with path.open("rb") as fh:
            hdr = fh.read(min(st_size, 2048))
        if len(hdr) < 64 or hdr[:2] == b"\x30\x82":
            return None

        is_binary = False
        tri_cnt = 0
        if len(hdr) >= 84:
            tri_cnt = struct.unpack_from("<I", hdr, 80)[0]
            if tri_cnt >= 1 and abs((84 + tri_cnt * 50) - st_size) <= 64:
                if not (hdr[:5].lower() == b"solid" and (84 + tri_cnt * 50 != st_size or b"facet" in hdr[84:512].lower())):
                    is_binary = True

        if not is_binary:
            if hdr.lstrip()[:5].lower() == b"solid" and b"facet" in hdr.lower():
                return _parse_large_ascii_stl_sampled(path, parsed, max_sample_tris=max_sample_tris)
            return None

        # Sequential 8 MB buffered reads + exact global linspace indices covering 0 .. tri_cnt-1
        n_target = min(tri_cnt, max_sample_tris)
        target_idx = np.linspace(0, tri_cnt - 1, n_target, dtype=np.int64)
        chunk_tris = 160_000  # 8,000,000 bytes per sequential read
        collected: list[np.ndarray] = []
        tris_seen = 0

        with path.open("rb") as fh:
            fh.seek(84)
            rem_tris = tri_cnt
            while rem_tris > 0:
                to_read = min(chunk_tris, rem_tris) * 50
                buf = fh.read(to_read)
                usable = (len(buf) // 50) * 50
                if usable < 50:
                    break
                n_in_buf = usable // 50
                lo = int(np.searchsorted(target_idx, tris_seen, side="left"))
                hi = int(np.searchsorted(target_idx, tris_seen + n_in_buf, side="left"))
                if hi > lo:
                    arr = np.frombuffer(buf[:usable], dtype=_STL_BINARY_DTYPE)
                    local_idx = target_idx[lo:hi] - tris_seen
                    collected.append(np.array(arr[local_idx]["v"], dtype=np.float32, copy=True))
                tris_seen += n_in_buf
                rem_tris -= n_in_buf

        if not collected:
            return None
        sub_tris = np.concatenate(collected, axis=0)

        valid = np.all(np.isfinite(sub_tris.reshape(len(sub_tris), 9)), axis=1)
        if not np.any(valid):
            return None
        if not np.all(valid):
            sub_tris = sub_tris[valid]

        (dx, dy, dz), area_mm2, vol_mm3 = _compute_tris_metrics_fast(sub_tris)
        scale_factor = float(tri_cnt) / max(1.0, float(len(sub_tris)))
        parsed.can_render_3d = True
        parsed.body_count = 1
        parsed.face_count = int(tri_cnt)
        parsed.vertex_count = max(3, int(tri_cnt) // 2 + 2)
        parsed.is_watertight = False
        parsed.dim_x = round(dx, 2)
        parsed.dim_y = round(dy, 2)
        parsed.dim_z = round(dz, 2)
        parsed.area_cm2 = round(max(0.0, area_mm2 * scale_factor) / 100.0, 3)
        parsed.volume_cm3 = round(max(0.0, vol_mm3 * scale_factor) / 1000.0, 3)
        parsed.preview_tris = np.ascontiguousarray(sub_tris, dtype=np.float32)
        parsed.extra_meta["sampled_large_mesh"] = True
        parsed.extra_meta["surfel_ver"] = "v273"
        parsed.extra_meta["metrics_approximate"] = True
        parsed.extra_meta["size_mb"] = round(st_size / (1024 * 1024), 1)
        return parsed
    except Exception:
        return None


_parse_large_stl_memmap = _parse_large_stl_sampled


def _parse_large_obj_streaming(
    path: Path,
    parsed: ParsedModel,
    max_sample_tris: int = 160_000,
    *,
    max_verts_cap: int = 8_000_000,
) -> ParsedModel | None:
    """Memory-safe packed float32 streaming .obj parser for 120 MB - 1.5 GB cosplay/figurine meshes."""
    from array import array

    try:
        st_size = path.stat().st_size
        if st_size > 1536 * 1024 * 1024:
            return None
        est_faces = max(1, st_size // 70)
        face_stride = max(1, est_faces // max(1, max_sample_tris))

        verts_xyz = array("f")
        stored_verts = 0
        total_verts_seen = 0
        sampled_faces: list[tuple[int, int, int]] = []
        total_faces = 0

        with path.open("rb", buffering=1024 * 1024) as fh:
            for raw_line in fh:
                if len(raw_line) < 5:
                    continue
                b0 = raw_line[0]
                if b0 == 118 and raw_line[1] == 32:  # b"v "
                    parts = raw_line.split()
                    if len(parts) >= 4:
                        try:
                            vx = float(parts[1])
                            vy = float(parts[2])
                            vz = float(parts[3])
                        except ValueError:
                            continue
                        total_verts_seen += 1
                        if stored_verts < max_verts_cap:
                            verts_xyz.append(vx)
                            verts_xyz.append(vy)
                            verts_xyz.append(vz)
                            stored_verts += 1
                elif b0 == 102 and raw_line[1] == 32:  # b"f "
                    total_faces += 1
                    if (total_faces % face_stride) != 0:
                        continue
                    parts = raw_line.split()
                    if len(parts) < 4 or stored_verts < 3:
                        continue
                    idxs: list[int] = []
                    ok = True
                    for tok in parts[1:]:
                        slash = tok.find(b"/")
                        num_b = tok[:slash] if slash >= 0 else tok
                        try:
                            raw_vi = int(num_b)
                        except ValueError:
                            ok = False
                            break
                        if raw_vi == 0:
                            ok = False
                            break
                        vi = (raw_vi - 1) if raw_vi > 0 else (total_verts_seen + raw_vi)
                        if vi < 0 or vi >= stored_verts:
                            ok = False
                            break
                        idxs.append(vi)
                    if ok and len(idxs) >= 3:
                        v0 = idxs[0]
                        for k in range(1, len(idxs) - 1):
                            sampled_faces.append((v0, idxs[k], idxs[k + 1]))
                        if len(sampled_faces) >= max_sample_tris * 2:
                            sampled_faces = sampled_faces[::2]
                            face_stride *= 2

        if stored_verts == 0 or not sampled_faces:
            return None

        if len(sampled_faces) > max_sample_tris:
            idx = np.linspace(0, len(sampled_faces) - 1, max_sample_tris, dtype=np.int64)
            sampled_faces = [sampled_faces[int(j)] for j in idx]

        verts_arr = np.frombuffer(verts_xyz, dtype=np.float32).reshape(-1, 3)
        faces_arr = np.asarray(sampled_faces, dtype=np.int64)
        sub_tris = verts_arr[faces_arr]
        valid = np.all(np.isfinite(sub_tris.reshape(len(sub_tris), 9)), axis=1)
        if not np.any(valid):
            return None
        if not np.all(valid):
            sub_tris = sub_tris[valid]

        (dx, dy, dz), area_mm2, vol_mm3 = _compute_tris_metrics_fast(sub_tris)
        scale_factor = float(max(total_faces, len(sub_tris))) / max(1.0, float(len(sub_tris)))
        parsed.can_render_3d = True
        parsed.body_count = 1
        parsed.vertex_count = int(total_verts_seen)
        parsed.face_count = int(max(total_faces, len(sub_tris)))
        parsed.is_watertight = False
        parsed.dim_x = round(dx, 2)
        parsed.dim_y = round(dy, 2)
        parsed.dim_z = round(dz, 2)
        parsed.area_cm2 = round(max(0.0, area_mm2 * scale_factor) / 100.0, 3)
        parsed.volume_cm3 = round(max(0.0, vol_mm3 * scale_factor) / 1000.0, 3)
        parsed.preview_tris = np.ascontiguousarray(sub_tris, dtype=np.float32)
        parsed.extra_meta["sampled_large_mesh"] = True
        parsed.extra_meta["surfel_ver"] = "v273"
        parsed.extra_meta["metrics_approximate"] = True
        parsed.extra_meta["size_mb"] = round(st_size / (1024 * 1024), 1)
        return parsed
    except Exception:
        return None


def _parse_large_mesh_sampled(path: Path, ext: str, parsed: ParsedModel) -> ParsedModel | None:
    if ext == ".stl":
        return _parse_large_stl_sampled(path, parsed)
    if ext == ".obj":
        return _parse_large_obj_streaming(path, parsed)
    if ext == ".3mf":
        thumb, meta_3mf = _extract_3mf_extras(path)
        parsed.embedded_thumb_png = thumb
        parsed.extra_meta.update(meta_3mf)
        fallback = _parse_3mf_xml_fallback(path, max_total_tris=150_000)
        if fallback is not None and len(fallback.geometry) > 0:
            parsed.extra_meta["sampled_large_mesh"] = True
            parsed.extra_meta["surfel_ver"] = "v273"
            parsed.extra_meta["metrics_approximate"] = True
            return _finalize_scene_metrics(parsed, fallback, fast_metrics=True, drop_scene=True)
        if thumb:
            parsed.extra_meta["large_file_deferred"] = True
            return parsed
    return None


def parse_3d_file(
    path: Path,
    cache_glb_path: Path | None = None,
    *,
    bulk_scan: bool = False,
) -> ParsedModel:
    """Parse any supported 3D file into a unified ParsedModel and optional GLB/PC cache."""
    ext = resolve_3d_extension(path.name) or path.suffix.lower()
    spec = get_format_spec(ext)
    family = spec.family if spec else "unknown"
    parsed = ParsedModel(ext=ext, family=family)
    drop_scene = bool(bulk_scan and cache_glb_path is None)

    # Guard against multi-hundred-MB CAD/mesh monsters freezing worker threads,
    # using zero-RAM / streaming samplers for giant STL, OBJ, and 3MF meshes.
    try:
        st_size = path.stat().st_size
        cad_limit = 50 * 1024 * 1024
        general_limit = 120 * 1024 * 1024
        if ext in (".step", ".stp", ".iges", ".igs", ".brep", ".brp", ".fcstd") and st_size > cad_limit:
            parsed.extra_meta["large_file_deferred"] = True
            parsed.extra_meta["size_mb"] = round(st_size / (1024 * 1024), 1)
            return parsed
        if st_size > general_limit:
            sampled = _parse_large_mesh_sampled(path, ext, parsed)
            if sampled is not None:
                return sampled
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
            parsed = _parse_trimesh_native(path, parsed, bulk_scan=bulk_scan, drop_scene=drop_scene)
        elif ext == ".vox":
            parsed = _parse_vox(path, parsed)
        elif ext in (".gcode", ".gco"):
            parsed = _parse_gcode(path, parsed, bulk_scan=bulk_scan)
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
            parsed = _parse_scad(path, parsed, bulk_scan=bulk_scan)
        elif ext == ".pycad":
            parsed = _parse_pycad(path, parsed)
    except Exception as exc:
        parsed.extra_meta["parse_error"] = str(exc)[:200]

    if cache_glb_path is not None and parsed.can_render_3d:
        try:
            export_preview_cache(parsed, cache_glb_path)
        except Exception as exc:
            parsed.extra_meta["export_error"] = str(exc)[:200]

    return parsed
