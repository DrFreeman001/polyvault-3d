"""3D Printability Doctor & 1-Click Mesh Repair engine (trimesh + manifold3d)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import numpy as np
import trimesh

from backend.archive_vfs import is_virtual_archive_path, materialize_model_path, split_archive_path
from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.parsers import parse_3d_file
from backend.scanner import detect_storage_info
from backend.thumbnails import generate_model_thumbnail


def _extract_trimesh(path_str: str) -> trimesh.Trimesh:
    with materialize_model_path(path_str) as real_path:
        if not real_path.is_file():
            raise FileNotFoundError(f"Fichier introuvable : {path_str}")
        parsed = parse_3d_file(real_path)
        if parsed.scene is None or len(parsed.scene.geometry) == 0:
            raise ValueError("Aucune géométrie maillée exploitable dans ce fichier")
        meshes: list[trimesh.Trimesh] = []
        nodes = list(parsed.scene.graph.nodes_geometry)
        if nodes:
            for node_name in nodes:
                transform, geom_name = parsed.scene.graph[node_name]
                geom = parsed.scene.geometry.get(geom_name)
                if isinstance(geom, trimesh.Trimesh) and len(geom.vertices) > 0 and len(geom.faces) > 0:
                    m_copy = geom.copy()
                    if transform is not None and not np.allclose(transform, np.eye(4)):
                        m_copy.apply_transform(transform)
                    meshes.append(m_copy)
        if not meshes:
            for geom in parsed.scene.geometry.values():
                if isinstance(geom, trimesh.Trimesh) and len(geom.vertices) > 0 and len(geom.faces) > 0:
                    meshes.append(geom.copy())
        if not meshes:
            raise ValueError("Ce modèle ne contient pas de triangles (nuage de points ou métadonnées uniquement)")
        if len(meshes) == 1:
            return meshes[0]
        return trimesh.util.concatenate(meshes)


def _compute_mesh_metrics(mesh: trimesh.Trimesh) -> dict[str, Any]:
    vertex_count = int(len(mesh.vertices))
    face_count = int(len(mesh.faces))
    is_watertight = bool(mesh.is_watertight)
    is_winding_consistent = bool(mesh.is_winding_consistent)

    # Edge multiplicity: 1 = open boundary edge, >2 = non-manifold edge
    open_edges = 0
    non_manifold_edges = 0
    try:
        edges = mesh.edges_sorted
        if len(edges) > 0:
            _, counts = np.unique(edges, axis=0, return_counts=True)
            open_edges = int(np.sum(counts == 1))
            non_manifold_edges = int(np.sum(counts > 2))
    except Exception:
        pass

    degenerate_faces = 0
    overhang_45_percent = 0.0
    try:
        areas = np.asarray(mesh.area_faces, dtype=np.float64)
        degenerate_faces = int(np.sum(areas <= 1e-10))
        total_area = float(np.sum(areas))
        if total_area > 1e-8 and len(mesh.face_normals) == len(areas):
            # Faces pointing downward steeper than 45 degrees from horizontal (-Z normal < -cos(45°))
            nz = np.asarray(mesh.face_normals[:, 2], dtype=np.float64)
            # Exclude bottom flat build-plate faces sitting at min Z
            z_min = float(mesh.bounds[0, 2])
            tri_z_max = np.max(mesh.triangles[:, :, 2], axis=1)
            elevated = tri_z_max > (z_min + 0.35)
            steep_down = (nz < -0.70710678) & elevated
            overhang_area = float(np.sum(areas[steep_down]))
            overhang_45_percent = round(min(100.0, (overhang_area / total_area) * 100.0), 1)
    except Exception:
        pass

    component_count = 1
    try:
        component_count = int(mesh.body_count)
    except Exception:
        component_count = 1

    volume_cm3 = 0.0
    try:
        vol = abs(float(mesh.volume))
        if np.isfinite(vol):
            volume_cm3 = round(vol / 1000.0, 2)
    except Exception:
        pass

    ext = mesh.extents if mesh.bounds is not None else np.zeros(3)
    bbox_mm = [round(float(ext[0]), 2), round(float(ext[1]), 2), round(float(ext[2]), 2)]

    issues: list[str] = []
    score = 100
    if not is_watertight or open_edges > 0:
        issues.append("open_edges")
        score -= 35
    if non_manifold_edges > 0:
        issues.append("non_manifold")
        score -= 25
    if not is_winding_consistent:
        issues.append("inconsistent_normals")
        score -= 20
    if degenerate_faces > 0:
        issues.append("degenerate_faces")
        score -= 10
    if overhang_45_percent >= 12.0:
        issues.append("steep_overhangs")
        score -= 10
    if component_count > 1:
        issues.append("multi_shell")
        score -= 5

    score = max(0, min(100, score))
    if not is_watertight or non_manifold_edges > 0 or not is_winding_consistent:
        status = "needs_repair"
    elif issues:
        status = "warning"
    else:
        status = "ready"

    return {
        "vertex_count": vertex_count,
        "face_count": face_count,
        "is_watertight": is_watertight,
        "is_winding_consistent": is_winding_consistent,
        "open_edges_count": open_edges,
        "non_manifold_edges_count": non_manifold_edges,
        "degenerate_faces_count": degenerate_faces,
        "component_count": component_count,
        "overhang_45_percent": overhang_45_percent,
        "volume_cm3": volume_cm3,
        "bbox_mm": bbox_mm,
        "score": score,
        "status": status,
        "issues": issues,
    }


def audit_mesh_printability(path_str: str) -> dict[str, Any]:
    """Run a comprehensive 3D printability & manifold health audit on a model file."""
    mesh = _extract_trimesh(path_str)
    return _compute_mesh_metrics(mesh)


def _cls_field(obj: Any, name: str, default: Any = "") -> Any:
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _unique_repaired_path(source_path_str: str, target_ext: str) -> Path:
    """Atomically reserve a unique sibling *_repaired path using O_CREAT | O_EXCL."""
    ext = target_ext.lower() if target_ext.startswith(".") else f".{target_ext.lower()}"
    if ext not in (".stl", ".3mf"):
        ext = ".stl"
    if is_virtual_archive_path(source_path_str):
        arc_path, member = split_archive_path(source_path_str)
        base_dir = arc_path.parent
        stem = Path(member).stem
    else:
        p = Path(source_path_str)
        base_dir = p.parent
        stem = p.stem

    base_dir.mkdir(parents=True, exist_ok=True)
    idx = 0
    while True:
        cand = base_dir / (f"{stem}_repaired{ext}" if idx == 0 else f"{stem}_repaired_{idx}{ext}")
        try:
            fd = os.open(str(cand), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            os.close(fd)
            return cand
        except FileExistsError:
            idx += 1


def repair_model_mesh(
    db: LibraryDatabase,
    model_record: dict[str, Any],
    *,
    target_ext: str = ".stl",
    thumbs_dir: Path | None = None,
) -> dict[str, Any]:
    """Repair open holes, degenerate faces, and inverted normals, saving a new sibling file indexed in SQLite."""
    src_path_str = str(model_record["path"])
    mesh = _extract_trimesh(src_path_str)
    before = _compute_mesh_metrics(mesh)

    # Stage 1: Clean degenerate/duplicate faces & weld vertices
    repaired = mesh.copy()
    try:
        repaired.update_faces(repaired.nondegenerate_faces())
    except Exception:
        pass
    try:
        repaired.update_faces(repaired.unique_faces())
    except Exception:
        pass
    try:
        repaired.remove_unreferenced_vertices()
        repaired.merge_vertices()
    except Exception:
        pass

    # Stage 2: Repair winding, normals, and fill open boundary holes
    try:
        trimesh.repair.fix_winding(repaired)
    except Exception:
        pass
    try:
        trimesh.repair.fix_inversion(repaired)
    except Exception:
        pass
    try:
        trimesh.repair.fill_holes(repaired)
    except Exception:
        pass
    try:
        trimesh.repair.fix_normals(repaired)
    except Exception:
        pass

    # Stage 3: If manifold3d is available and mesh still has issues, try manifold reconstruction
    if not repaired.is_watertight:
        try:
            import manifold3d

            m3d_mesh = manifold3d.Mesh(
                vert_properties=np.asarray(repaired.vertices, dtype=np.float32),
                tri_verts=np.asarray(repaired.faces, dtype=np.uint32),
            )
            m3d_mesh.merge()
            mf = manifold3d.Manifold(m3d_mesh)
            if mf.status() == manifold3d.Error.NoError:
                out_m = mf.to_mesh()
                if len(out_m.tri_verts) > 0:
                    cand_mesh = trimesh.Trimesh(
                        vertices=np.asarray(out_m.vert_properties[:, :3], dtype=np.float64),
                        faces=np.asarray(out_m.tri_verts, dtype=np.int64),
                        process=True,
                    )
                    if cand_mesh.is_watertight:
                        repaired = cand_mesh
        except Exception:
            pass

    after = _compute_mesh_metrics(repaired)
    out_path = _unique_repaired_path(src_path_str, target_ext)
    export_fmt = out_path.suffix.lstrip(".").lower()
    try:
        raw_bytes = repaired.export(file_type=export_fmt)
        if isinstance(raw_bytes, str):
            out_path.write_text(raw_bytes, encoding="utf-8")
        else:
            out_path.write_bytes(bytes(raw_bytes))
    except BaseException:
        try:
            if out_path.is_file():
                out_path.unlink()
        except OSError:
            pass
        raise

    # Index the repaired model in SQLite, preserving theme/project/tags
    st = out_path.stat()
    parsed_new = parse_3d_file(out_path)
    rules = db.list_rules()
    cls = classify_model(out_path, parsed_new, custom_rules=rules)
    storage = detect_storage_info(str(out_path), db.list_storage_overrides())

    thumb_path_str = ""
    if thumbs_dir is not None:
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        tfile = thumbs_dir / f"repaired_{out_path.stem}_{int(st.st_mtime_ns) & 0xFFFF}.png"
        try:
            generate_model_thumbnail(parsed_new, tfile, size=512)
            thumb_path_str = str(tfile)
        except Exception:
            pass

    record = {
        "path": str(out_path.resolve()),
        "filename": out_path.name,
        "ext": out_path.suffix.lower(),
        "family": parsed_new.family,
        "drive": out_path.drive.upper() if out_path.drive else str(model_record.get("drive") or ""),
        "folder": str(out_path.parent),
        "size_bytes": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "sha256": "",
        "vertex_count": parsed_new.vertex_count,
        "face_count": parsed_new.face_count,
        "body_count": parsed_new.body_count,
        "is_watertight": parsed_new.is_watertight,
        "is_point_cloud": parsed_new.is_point_cloud,
        "dim_x": parsed_new.dim_x,
        "dim_y": parsed_new.dim_y,
        "dim_z": parsed_new.dim_z,
        "volume_cm3": parsed_new.volume_cm3,
        "area_cm2": parsed_new.area_cm2,
        "can_render_3d": parsed_new.can_render_3d,
        "thumb_path": thumb_path_str,
        "preview_glb_path": "",
        "theme": str(model_record.get("theme") or _cls_field(cls, "theme", "À classer / Divers")),
        "theme_color": str(model_record.get("theme_color") or _cls_field(cls, "theme_color", "#6366f1")),
        "theme_confidence": 1.0,
        "project_name": str(model_record.get("project_name") or _cls_field(cls, "project_name", "Fichiers indépendants")),
        "project_root": str(model_record.get("project_root") or _cls_field(cls, "project_root", str(out_path.parent))),
        "storage_tier": storage["tier"],
        "storage_protocol": storage["protocol"],
        "is_cloud_placeholder": False,
        "extra_meta": {
            **(parsed_new.extra_meta or {}),
            "repaired_from_id": int(model_record["id"]),
            "print_audit": after,
        },
    }
    raw_tags = model_record.get("tags") or _cls_field(cls, "auto_tags", None) or _cls_field(cls, "tags", [])
    clean_tags = [str(t["name"]) if isinstance(t, dict) else str(t) for t in raw_tags if t]
    new_id = db.upsert_model(record, auto_tags=clean_tags)
    new_model = db.get_model(new_id)
    return {
        "ok": True,
        "before": before,
        "after": after,
        "output_path": str(out_path.resolve()),
        "new_model_id": int(new_id),
        "new_model": new_model,
    }
