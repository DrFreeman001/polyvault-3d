"""Printable Anatomical Bone Extractor & Monobloc PLA+TPU Spine/Joint .3mf Generator."""

from __future__ import annotations

import io
import json
import math
import re
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import manifold3d
import numpy as np
import trimesh
from PIL import Image, ImageDraw
from scipy import ndimage
from skimage.filters import threshold_multiotsu, threshold_otsu
from skimage.measure import marching_cubes

from backend.classifier import classify_model
from backend.database import LibraryDatabase
from backend.dicom_engine import (
    crop_volume_to_roi,
    get_cached_series_from_file,
    normalize_dicom_roi,
    suppress_dental_metal_streaks,
)
from backend.parsers import parse_3d_file
from backend.scanner import detect_storage_info
from backend.thumbnails import generate_model_thumbnail

BONE_COLOR_RGBA = np.array([235, 224, 200, 255], dtype=np.uint8)  # Ivory bone (#EBE0C8)
SOFT_COLOR_RGBA = np.array([56, 189, 248, 255], dtype=np.uint8)   # Anatomical cyan TPU (#38BDF8)


@dataclass
class _BoneComponent:
    index: int
    mask: np.ndarray  # bool (Z, Y, X)
    edt_inside: np.ndarray  # float32 mm distance to nearest bone exterior
    bbox_zyx: tuple[slice, slice, slice]
    centroid_xyz: np.ndarray
    volume_cm3: float
    mesh: trimesh.Trimesh
    manifold: manifold3d.Manifold


def _trimesh_to_manifold(tm: trimesh.Trimesh) -> manifold3d.Manifold:
    """Convert a trimesh.Trimesh to a watertight manifold3d.Manifold."""
    clean = tm.copy()
    try:
        clean.update_faces(clean.nondegenerate_faces())
        clean.remove_unreferenced_vertices()
        if not clean.is_winding_consistent:
            trimesh.repair.fix_winding(clean)
        trimesh.repair.fix_inversion(clean)
    except Exception:
        pass
    m3d = manifold3d.Mesh(
        vert_properties=np.asarray(clean.vertices, dtype=np.float32),
        tri_verts=np.asarray(clean.faces, dtype=np.uint32),
    )
    m3d.merge()
    mf = manifold3d.Manifold(m3d)
    if mf.status() != manifold3d.Error.NoError or mf.is_empty():
        # Attempt hole-filling fallback before giving up
        try:
            trimesh.repair.fill_holes(clean)
            trimesh.repair.fix_normals(clean)
            m3d2 = manifold3d.Mesh(
                vert_properties=np.asarray(clean.vertices, dtype=np.float32),
                tri_verts=np.asarray(clean.faces, dtype=np.uint32),
            )
            m3d2.merge()
            mf = manifold3d.Manifold(m3d2)
        except Exception:
            pass
    return mf


def _manifold_to_trimesh(mf: manifold3d.Manifold, color_rgba: np.ndarray | None = None) -> trimesh.Trimesh:
    om = mf.to_mesh()
    verts = np.asarray(om.vert_properties[:, :3], dtype=np.float64)
    faces = np.asarray(om.tri_verts, dtype=np.int64)
    # process=False preserves manifold3d's exact watertight topological connectivity without float merge artifacts
    tm = trimesh.Trimesh(vertices=verts, faces=faces, process=False)
    if color_rgba is not None and len(tm.faces) > 0:
        tm.visual.face_colors = np.tile(color_rgba, (len(tm.faces), 1))
    return tm


def _union_manifolds(items: list[manifold3d.Manifold]) -> manifold3d.Manifold | None:
    valid = [m for m in items if m is not None and not m.is_empty()]
    if not valid:
        return None
    return manifold3d.Manifold.batch_boolean(valid, manifold3d.OpType.Add)


def _spherical_struct(radius_vox: int) -> np.ndarray:
    r = max(1, int(radius_vox))
    zz, yy, xx = np.mgrid[-r : r + 1, -r : r + 1, -r : r + 1]
    return (xx * xx + yy * yy + zz * zz) <= (r * r)


def _mask_to_watertight_mesh(
    mask_zyx: np.ndarray,
    spacing_mm: tuple[float, float, float],
    *,
    origin_zyx: tuple[int, int, int] = (0, 0, 0),
    smooth_iters: int = 8,
) -> tuple[trimesh.Trimesh, manifold3d.Manifold]:
    dz, dy, dx = spacing_mm
    pad = 2
    padded = np.pad(mask_zyx.astype(np.float32), pad_width=pad, mode="constant", constant_values=0.0)
    verts_zyx, faces, _, _ = marching_cubes(padded, level=0.5, spacing=spacing_mm)
    # Shift from padded local coords back to global physical volume coordinates (X, Y, Z)
    oz, oy, ox = origin_zyx
    verts_xyz = np.empty_like(verts_zyx, dtype=np.float64)
    verts_xyz[:, 0] = verts_zyx[:, 2] + (ox - pad) * dx
    verts_xyz[:, 1] = verts_zyx[:, 1] + (oy - pad) * dy
    verts_xyz[:, 2] = verts_zyx[:, 0] + (oz - pad) * dz

    tm = trimesh.Trimesh(vertices=verts_xyz, faces=faces, process=True)
    if smooth_iters > 0 and len(tm.vertices) > 12:
        try:
            trimesh.smoothing.filter_taubin(tm, lamb=0.5, nu=-0.53, iterations=smooth_iters)
        except Exception:
            pass
    mf = _trimesh_to_manifold(tm)
    if not mf.is_empty():
        tm = _manifold_to_trimesh(mf)
    return tm, mf


def _compute_effective_threshold(vol: np.ndarray, threshold_mode: str, threshold_hu: float) -> float:
    if str(threshold_mode or "hu").strip().lower() == "adaptive":
        hi_clip = float(np.percentile(vol, 99.8))
        lo_clip = float(np.percentile(vol, 1.0))
        clipped = np.clip(vol, lo_clip, hi_clip)
        smoothed = ndimage.gaussian_filter(clipped, sigma=0.6)
        fg = smoothed[smoothed > float(np.percentile(smoothed, 15.0))]
        if fg.size < 64:
            return float((lo_clip + hi_clip) * 0.5)
        try:
            return float(threshold_multiotsu(fg, classes=3)[-1])
        except Exception:
            try:
                return float(threshold_otsu(fg))
            except Exception:
                return float((lo_clip + hi_clip) * 0.5)
    return float(threshold_hu)


def _segment_bone_components(
    vol: np.ndarray,
    spacing_mm: tuple[float, float, float],
    *,
    threshold_mode: str = "hu",
    threshold_hu: float = 280.0,
    max_bones: int = 24,
    min_bone_volume_cm3: float = 0.08,
    fill_cavities: bool = True,
    separate_touching: bool = False,
    smooth_iters: int = 8,
) -> tuple[list[_BoneComponent], float]:
    eff_thresh = _compute_effective_threshold(vol, threshold_mode, threshold_hu)
    raw_mask = vol >= eff_thresh
    if separate_touching:
        raw_mask = ndimage.binary_opening(raw_mask, structure=_spherical_struct(1))

    labeled, num_features = ndimage.label(raw_mask, structure=np.ones((3, 3, 3), dtype=np.int8))
    if num_features == 0:
        return [], eff_thresh

    dz, dy, dx = spacing_mm
    vox_cm3 = (dz * dy * dx) / 1000.0
    counts = np.bincount(labeled.ravel())
    counts[0] = 0

    # Keep components above minimum physical volume, sorted largest first
    comp_ids = [
        int(cid)
        for cid in np.argsort(counts)[::-1]
        if counts[cid] > 0 and (counts[cid] * vox_cm3) >= min_bone_volume_cm3
    ]
    if not comp_ids:
        # Fallback: keep single largest component if volume is small (e.g. tiny phantom)
        best = int(np.argmax(counts))
        if counts[best] >= 8:
            comp_ids = [best]

    kept_ids = comp_ids[: max(1, int(max_bones))]
    slices_all = ndimage.find_objects(labeled)

    close_radius = max(1, min(2, int(round(0.85 / max(min(spacing_mm), 0.1)))))
    close_struct = _spherical_struct(close_radius)

    bones: list[_BoneComponent] = []
    for idx, cid in enumerate(kept_ids):
        sl = slices_all[cid - 1]
        if sl is None:
            continue
        # Expand slice box slightly for morphological closing without edge clipping
        z0 = max(0, sl[0].start - 2)
        z1 = min(vol.shape[0], sl[0].stop + 2)
        y0 = max(0, sl[1].start - 2)
        y1 = min(vol.shape[1], sl[1].stop + 2)
        x0 = max(0, sl[2].start - 2)
        x1 = min(vol.shape[2], sl[2].stop + 2)

        sub = labeled[z0:z1, y0:y1, x0:x1] == cid
        if fill_cavities:
            sub = ndimage.binary_closing(sub, structure=close_struct)
            sub = ndimage.binary_fill_holes(sub)

        full_mask = np.zeros_like(raw_mask, dtype=bool)
        full_mask[z0:z1, y0:y1, x0:x1] = sub

        edt_sub = ndimage.distance_transform_edt(sub, sampling=spacing_mm).astype(np.float32)
        edt_full = np.zeros(vol.shape, dtype=np.float32)
        edt_full[z0:z1, y0:y1, x0:x1] = edt_sub

        tm, mf = _mask_to_watertight_mesh(sub, spacing_mm, origin_zyx=(z0, y0, x0), smooth_iters=smooth_iters)
        if mf.is_empty() or len(tm.faces) == 0:
            continue

        vol_cm3 = round(float(np.sum(sub)) * vox_cm3, 3)
        centroid = np.asarray(tm.centroid, dtype=np.float64)
        bones.append(
            _BoneComponent(
                index=idx,
                mask=full_mask,
                edt_inside=edt_full,
                bbox_zyx=(slice(z0, z1), slice(y0, y1), slice(x0, x1)),
                centroid_xyz=centroid,
                volume_cm3=vol_cm3,
                mesh=tm,
                manifold=mf,
            )
        )

    return bones, eff_thresh


def _compute_anatomical_frame(bones: list[_BoneComponent]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Compute orthonormal (u_axis, u_AP, u_LR) frame; u_axis follows the spine/longitudinal bone chain."""
    centroids = np.array([b.centroid_xyz for b in bones], dtype=np.float64)
    if len(bones) >= 2:
        c_centered = centroids - centroids.mean(axis=0)
        _, _, vt = np.linalg.svd(c_centered, full_matrices=False)
        u_axis = vt[0]
        if u_axis[2] < 0:
            u_axis = -u_axis
    else:
        u_axis = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    u_axis = u_axis / max(float(np.linalg.norm(u_axis)), 1e-8)

    # Project all bone vertices perpendicular to u_axis to find AP and LR transverse axes
    all_pts = np.vstack([b.mesh.vertices for b in bones])
    centered = all_pts - all_pts.mean(axis=0)
    proj = centered - np.outer(centered @ u_axis, u_axis)
    _, _, vt2 = np.linalg.svd(proj, full_matrices=False)
    u_ap = vt2[0]
    u_ap = u_ap - np.dot(u_ap, u_axis) * u_axis
    if np.linalg.norm(u_ap) < 1e-6:
        fallback = np.array([0.0, 1.0, 0.0]) if abs(u_axis[1]) < 0.9 else np.array([1.0, 0.0, 0.0])
        u_ap = fallback - np.dot(fallback, u_axis) * u_axis
    u_ap = u_ap / max(float(np.linalg.norm(u_ap)), 1e-8)
    u_lr = np.cross(u_axis, u_ap)
    u_lr = u_lr / max(float(np.linalg.norm(u_lr)), 1e-8)
    return u_axis, u_ap, u_lr


def _make_capsule_manifold(p0: np.ndarray, p1: np.ndarray, radius: float, flare: float = 1.35) -> manifold3d.Manifold | None:
    vec = p1 - p0
    length = float(np.linalg.norm(vec))
    if length < 0.5:
        return None
    mid = (p0 + p1) * 0.5
    direction = vec / length

    # Extend 0.8 mm into both bones so boolean subtraction creates zero-gap contact
    ext_len = length + 1.6
    cyl = trimesh.creation.cylinder(radius=radius, height=ext_len, sections=16)
    z_axis = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    dot = float(np.clip(np.dot(z_axis, direction), -1.0, 1.0))
    if abs(dot) < 0.9999:
        axis = np.cross(z_axis, direction)
        angle = float(np.arccos(dot))
        rot = trimesh.transformations.rotation_matrix(angle, axis)
        cyl.apply_transform(rot)
    elif dot < 0:
        rot = trimesh.transformations.rotation_matrix(np.pi, [1.0, 0.0, 0.0])
        cyl.apply_transform(rot)
    cyl.apply_translation(mid)

    # Flared anatomical enthesis bulbs at both bone insertions
    end0 = trimesh.creation.icosphere(subdivisions=2, radius=radius * flare)
    end0.apply_translation(p0)
    end1 = trimesh.creation.icosphere(subdivisions=2, radius=radius * flare)
    end1.apply_translation(p1)

    return _union_manifolds([_trimesh_to_manifold(cyl), _trimesh_to_manifold(end0), _trimesh_to_manifold(end1)])


def _generate_procedural_discs(
    bones: list[_BoneComponent],
    spacing_mm: tuple[float, float, float],
    *,
    max_joint_gap_mm: float = 8.0,
    disc_bulge_mm: float = 2.0,
) -> tuple[list[manifold3d.Manifold], list[tuple[np.ndarray, _BoneComponent]]]:
    """Synthesize anatomical intervertebral discs / articular cartilage pads in narrow gaps between bones."""
    dz, dy, dx = spacing_mm
    margin_z = max(3, int(np.ceil(max_joint_gap_mm / max(dz, 0.1))) + 2)
    margin_y = max(3, int(np.ceil(max_joint_gap_mm / max(dy, 0.1))) + 2)
    margin_x = max(3, int(np.ceil(max_joint_gap_mm / max(dx, 0.1))) + 2)

    discs: list[manifold3d.Manifold] = []
    anchor_sites: list[tuple[np.ndarray, _BoneComponent]] = []
    shape = bones[0].mask.shape

    for i in range(len(bones)):
        for j in range(i + 1, len(bones)):
            bi, bj = bones[i], bones[j]
            # Fast bounding-box gap precheck
            b_i = bi.bbox_zyx
            b_j = bj.bbox_zyx
            if (
                b_i[0].stop + margin_z < b_j[0].start
                or b_j[0].stop + margin_z < b_i[0].start
                or b_i[1].stop + margin_y < b_j[1].start
                or b_j[1].stop + margin_y < b_i[1].start
                or b_i[2].stop + margin_x < b_j[2].start
                or b_j[2].stop + margin_x < b_i[2].start
            ):
                continue

            z0 = max(0, min(b_i[0].start, b_j[0].start) - 2)
            z1 = min(shape[0], max(b_i[0].stop, b_j[0].stop) + 2)
            y0 = max(0, min(b_i[1].start, b_j[1].start) - 2)
            y1 = min(shape[1], max(b_i[1].stop, b_j[1].stop) + 2)
            x0 = max(0, min(b_i[2].start, b_j[2].start) - 2)
            x1 = min(shape[2], max(b_i[2].stop, b_j[2].stop) + 2)

            mi = bi.mask[z0:z1, y0:y1, x0:x1]
            mj = bj.mask[z0:z1, y0:y1, x0:x1]
            di = ndimage.distance_transform_edt(~mi, sampling=spacing_mm)
            gap_ij = float(np.min(di[mj])) if np.any(mj) else 999.0
            if gap_ij > max_joint_gap_mm:
                continue

            dj = ndimage.distance_transform_edt(~mj, sampling=spacing_mm)
            sum_thresh = max(gap_ij, 1.2) + float(disc_bulge_mm)
            disc_mask = (
                (~mi)
                & (~mj)
                & (di <= max_joint_gap_mm)
                & (dj <= max_joint_gap_mm)
                & ((di + dj) <= sum_thresh)
            )
            if int(np.sum(disc_mask)) < 8:
                continue

            # Smooth + 1-voxel dilation for ~0.5 mm pre-boolean bone overlap (zero-gap conformal fit!)
            disc_mask = ndimage.binary_closing(disc_mask, structure=_spherical_struct(1))
            disc_mask = ndimage.binary_dilation(disc_mask, structure=_spherical_struct(1))

            _, disc_mf = _mask_to_watertight_mesh(
                disc_mask,
                spacing_mm,
                origin_zyx=(z0, y0, x0),
                smooth_iters=6,
            )
            if disc_mf.is_empty():
                continue
            discs.append(disc_mf)

            # Record contact centroids on both opposing bone endplates for internal mushroom anchors
            ci_pts = np.argwhere(mi & (dj <= gap_ij + 1.5))
            if len(ci_pts) > 0:
                mean_zyx = ci_pts.mean(axis=0)
                pt_i = np.array([(mean_zyx[2] + x0) * dx, (mean_zyx[1] + y0) * dy, (mean_zyx[0] + z0) * dz])
                anchor_sites.append((pt_i, bi))
            cj_pts = np.argwhere(mj & (di <= gap_ij + 1.5))
            if len(cj_pts) > 0:
                mean_zyx = cj_pts.mean(axis=0)
                pt_j = np.array([(mean_zyx[2] + x0) * dx, (mean_zyx[1] + y0) * dy, (mean_zyx[0] + z0) * dz])
                anchor_sites.append((pt_j, bj))

    return discs, anchor_sites


def _pick_cardinal_landmark(verts: np.ndarray, direction: np.ndarray, facing_axis: np.ndarray, toward_pos: bool) -> np.ndarray:
    """Pick an outer cortical landmark along direction biased toward the facing half of the bone."""
    axial = verts @ facing_axis
    med = float(np.median(axial))
    sub = verts[axial >= med] if toward_pos else verts[axial <= med]
    if len(sub) < 6:
        sub = verts
    scores = sub @ direction
    top_k = max(1, min(12, len(sub) // 10))
    idx = np.argsort(scores)[-top_k:]
    return np.asarray(sub[idx].mean(axis=0), dtype=np.float64)


def _generate_procedural_tendons(
    bones: list[_BoneComponent],
    u_axis: np.ndarray,
    u_ap: np.ndarray,
    u_lr: np.ndarray,
    *,
    tendon_radius_mm: float = 1.8,
    max_tendon_span_mm: float = 45.0,
) -> tuple[list[manifold3d.Manifold], list[tuple[np.ndarray, _BoneComponent]]]:
    """Synthesize procedural human-anatomy ligaments & tendons (interspinous, anterior, L/R intertransverse)."""
    tendons: list[manifold3d.Manifold] = []
    anchor_sites: list[tuple[np.ndarray, _BoneComponent]] = []
    tracts = (u_ap, -u_ap, u_lr, -u_lr)

    for i in range(len(bones) - 1):
        bi, bj = bones[i], bones[i + 1]
        for tract_dir in tracts:
            pi = _pick_cardinal_landmark(bi.mesh.vertices, tract_dir, u_axis, toward_pos=True)
            pj = _pick_cardinal_landmark(bj.mesh.vertices, tract_dir, u_axis, toward_pos=False)
            dist = float(np.linalg.norm(pj - pi))
            if dist < 1.5 or dist > max_tendon_span_mm:
                continue
            cap_mf = _make_capsule_manifold(pi, pj, radius=float(tendon_radius_mm), flare=1.35)
            if cap_mf is not None and not cap_mf.is_empty():
                tendons.append(cap_mf)
                anchor_sites.append((pi, bi))
                anchor_sites.append((pj, bj))

    return tendons, anchor_sites


def _make_mushroom_pin(
    p_outer: np.ndarray,
    bulb_center: np.ndarray,
    r_neck: float,
    r_bulb: float,
) -> manifold3d.Manifold | None:
    neck_vec = bulb_center - p_outer
    neck_len = float(np.linalg.norm(neck_vec))
    if neck_len < 0.4 or r_bulb < 0.6 or r_neck < 0.4:
        return None

    neck = trimesh.creation.cylinder(radius=r_neck, height=neck_len, sections=14)
    z_axis = np.array([0.0, 0.0, 1.0], dtype=np.float64)
    n_dir = neck_vec / neck_len
    dot = float(np.clip(np.dot(z_axis, n_dir), -1.0, 1.0))
    if abs(dot) < 0.9999:
        rot = trimesh.transformations.rotation_matrix(float(np.arccos(dot)), np.cross(z_axis, n_dir))
        neck.apply_transform(rot)
    elif dot < 0:
        neck.apply_transform(trimesh.transformations.rotation_matrix(np.pi, [1.0, 0.0, 0.0]))
    neck.apply_translation((p_outer + bulb_center) * 0.5)

    bulb = trimesh.creation.icosphere(subdivisions=2, radius=r_bulb)
    bulb.apply_translation(bulb_center)
    return _union_manifolds([_trimesh_to_manifold(neck), _trimesh_to_manifold(bulb)])


def _generate_mechanical_anchors(
    anchor_sites: list[tuple[np.ndarray, _BoneComponent]],
    spacing_mm: tuple[float, float, float],
    *,
    anchor_depth_mm: float = 2.2,
    anchor_clearance_mm: float = 0.15,
) -> tuple[list[manifold3d.Manifold], list[manifold3d.Manifold]]:
    """Generate thickness-safe internal mushroom locking pins (TPU) and clearance cavities (PLA) inside rigid bones."""
    dz, dy, dx = spacing_mm
    clearance = max(0.0, min(0.5, float(anchor_clearance_mm)))
    pins: list[manifold3d.Manifold] = []
    cavities: list[manifold3d.Manifold] = []

    for surf_pt, bone in anchor_sites:
        inward = bone.centroid_xyz - surf_pt
        norm = float(np.linalg.norm(inward))
        if norm < 1e-4:
            continue
        d_in = inward / norm
        bulb_center = surf_pt + d_in * float(anchor_depth_mm)

        # Query local bone wall thickness (edt_inside) so anchor never pokes through thin opposite cortex
        vz = int(np.clip(round(bulb_center[2] / dz), 0, bone.edt_inside.shape[0] - 1))
        vy = int(np.clip(round(bulb_center[1] / dy), 0, bone.edt_inside.shape[1] - 1))
        vx = int(np.clip(round(bulb_center[0] / dx), 0, bone.edt_inside.shape[2] - 1))
        local_edt = float(bone.edt_inside[vz, vy, vx])
        if local_edt < 0.8:
            bulb_center = surf_pt + d_in * (float(anchor_depth_mm) * 0.6)
            vz = int(np.clip(round(bulb_center[2] / dz), 0, bone.edt_inside.shape[0] - 1))
            vy = int(np.clip(round(bulb_center[1] / dy), 0, bone.edt_inside.shape[1] - 1))
            vx = int(np.clip(round(bulb_center[0] / dx), 0, bone.edt_inside.shape[2] - 1))
            local_edt = float(bone.edt_inside[vz, vy, vx])

        r_bulb = min(1.85, max(0.0, local_edt - 0.5 - clearance))
        if r_bulb < 0.9:
            continue
        r_neck = min(1.15, r_bulb * 0.68)
        p_outer = surf_pt - d_in * 0.6

        pin_mf = _make_mushroom_pin(p_outer, bulb_center, r_neck, r_bulb)
        if pin_mf is None or pin_mf.is_empty():
            continue
        pins.append(pin_mf)

        if clearance > 1e-4:
            cav_r_bulb = min(local_edt - 0.3, r_bulb + clearance)
            cav_r_neck = r_neck + clearance
            cav_mf = _make_mushroom_pin(p_outer, bulb_center, cav_r_neck, cav_r_bulb)
            cavities.append(cav_mf if (cav_mf is not None and not cav_mf.is_empty()) else pin_mf)
        else:
            cavities.append(pin_mf)

    return pins, cavities


def _export_dual_material_3mf(bone_tm: trimesh.Trimesh, soft_tm: trimesh.Trimesh, out_path: Path) -> None:
    """Write a Bambu Studio / OrcaSlicer dual-extruder PLA+TPU .3mf with named colored bodies."""
    scene = trimesh.Scene({
        "Bone_Rigid_PLA": bone_tm,
        "Cartilage_Tendons_TPU": soft_tm,
    })
    base_bytes = scene.export(file_type="3mf")

    # Inject Bambu Studio / OrcaSlicer dual-extruder metadata (PLA Ivory + TPU Cyan for Bambu Lab X2D)
    project_settings = {
        "printer_model": "Bambu Lab H2D / X2D",
        "filament_type": ["PLA", "TPU"],
        "filament_colour": ["#EBE0C8", "#38BDF8"],
        "nozzle_diameter": ["0.4", "0.4"],
        "layer_height": "0.16",
    }
    model_settings_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        "<config>\n"
        '  <object id="1">\n'
        '    <metadata key="name" value="Bone_Rigid_PLA"/>\n'
        '    <metadata key="extruder" value="1"/>\n'
        "  </object>\n"
        '  <object id="2">\n'
        '    <metadata key="name" value="Cartilage_Tendons_TPU"/>\n'
        '    <metadata key="extruder" value="2"/>\n'
        "  </object>\n"
        "</config>\n"
    )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(base_bytes), "r") as zin, zipfile.ZipFile(
        out_path, "w", compression=zipfile.ZIP_DEFLATED
    ) as zout:
        for item in zin.infolist():
            zout.writestr(item, zin.read(item.filename))
        zout.writestr("Metadata/project_settings.config", json.dumps(project_settings, indent=2))
        zout.writestr("Metadata/model_settings.config", model_settings_xml)


def _unique_output_path(base_dir: Path, stem: str, suffix: str) -> Path:
    safe_stem = "".join(c if c.isalnum() or c in ("-", "_") else "_" for c in stem).strip("_") or "dicom_anatomy"
    cand = base_dir / f"{safe_stem}{suffix}"
    idx = 1
    while cand.exists():
        cand = base_dir / f"{safe_stem}_{idx}{suffix}"
        idx += 1
    return cand


# Minimal 3x5 vector block-stroke glyphs for Zero-PHI embossed 3D labels ([A-Z0-9-: ])
_STROKE_FONT: dict[str, list[tuple[float, float, float, float]]] = {
    "A": [(0, 0, 0, 0.8), (0, 0.8, 0.5, 1), (0.5, 1, 1, 0.8), (1, 0.8, 1, 0), (0, 0.45, 1, 0.45)],
    "B": [(0, 0, 0, 1), (0, 1, 0.85, 1), (0.85, 1, 1, 0.75), (1, 0.75, 0.85, 0.5), (0, 0.5, 0.85, 0.5), (0.85, 0.5, 1, 0.25), (1, 0.25, 0.85, 0), (0, 0, 0.85, 0)],
    "C": [(1, 0.9, 0.2, 1), (0.2, 1, 0, 0.8), (0, 0.8, 0, 0.2), (0, 0.2, 0.2, 0), (0.2, 0, 1, 0.1)],
    "D": [(0, 0, 0, 1), (0, 1, 0.75, 1), (0.75, 1, 1, 0.75), (1, 0.75, 1, 0.25), (1, 0.25, 0.75, 0), (0, 0, 0.75, 0)],
    "E": [(0, 0, 0, 1), (0, 1, 1, 1), (0, 0.5, 0.8, 0.5), (0, 0, 1, 0)],
    "F": [(0, 0, 0, 1), (0, 1, 1, 1), (0, 0.5, 0.8, 0.5)],
    "G": [(1, 0.9, 0.2, 1), (0.2, 1, 0, 0.8), (0, 0.8, 0, 0.2), (0, 0.2, 0.2, 0), (0.2, 0, 1, 0), (1, 0, 1, 0.45), (0.5, 0.45, 1, 0.45)],
    "H": [(0, 0, 0, 1), (1, 0, 1, 1), (0, 0.5, 1, 0.5)],
    "I": [(0.2, 1, 0.8, 1), (0.5, 0, 0.5, 1), (0.2, 0, 0.8, 0)],
    "J": [(0.2, 1, 1, 1), (0.75, 1, 0.75, 0.2), (0.75, 0.2, 0.5, 0), (0.5, 0, 0, 0.2)],
    "K": [(0, 0, 0, 1), (0, 0.5, 1, 1), (0, 0.5, 1, 0)],
    "L": [(0, 1, 0, 0), (0, 0, 1, 0)],
    "M": [(0, 0, 0, 1), (0, 1, 0.5, 0.45), (0.5, 0.45, 1, 1), (1, 1, 1, 0)],
    "N": [(0, 0, 0, 1), (0, 1, 1, 0), (1, 0, 1, 1)],
    "O": [(0, 0.2, 0, 0.8), (0, 0.8, 0.2, 1), (0.2, 1, 0.8, 1), (0.8, 1, 1, 0.8), (1, 0.8, 1, 0.2), (1, 0.2, 0.8, 0), (0.8, 0, 0.2, 0), (0.2, 0, 0, 0.2)],
    "P": [(0, 0, 0, 1), (0, 1, 0.85, 1), (0.85, 1, 1, 0.75), (1, 0.75, 0.85, 0.5), (0, 0.5, 0.85, 0.5)],
    "Q": [(0, 0.2, 0, 0.8), (0, 0.8, 0.2, 1), (0.2, 1, 0.8, 1), (0.8, 1, 1, 0.8), (1, 0.8, 1, 0.2), (1, 0.2, 0.8, 0), (0.8, 0, 0.2, 0), (0.2, 0, 0, 0.2), (0.6, 0.3, 1, 0)],
    "R": [(0, 0, 0, 1), (0, 1, 0.85, 1), (0.85, 1, 1, 0.75), (1, 0.75, 0.85, 0.5), (0, 0.5, 0.85, 0.5), (0.5, 0.5, 1, 0)],
    "S": [(1, 0.9, 0.2, 1), (0.2, 1, 0, 0.75), (0, 0.75, 0.2, 0.5), (0.2, 0.5, 0.8, 0.5), (0.8, 0.5, 1, 0.25), (1, 0.25, 0.8, 0), (0.8, 0, 0, 0.1)],
    "T": [(0, 1, 1, 1), (0.5, 0, 0.5, 1)],
    "U": [(0, 1, 0, 0.2), (0, 0.2, 0.2, 0), (0.2, 0, 0.8, 0), (0.8, 0, 1, 0.2), (1, 0.2, 1, 1)],
    "V": [(0, 1, 0.5, 0), (0.5, 0, 1, 1)],
    "W": [(0, 1, 0.25, 0), (0.25, 0, 0.5, 0.55), (0.5, 0.55, 0.75, 0), (0.75, 0, 1, 1)],
    "X": [(0, 1, 1, 0), (0, 0, 1, 1)],
    "Y": [(0, 1, 0.5, 0.5), (1, 1, 0.5, 0.5), (0.5, 0.5, 0.5, 0)],
    "Z": [(0, 1, 1, 1), (1, 1, 0, 0), (0, 0, 1, 0)],
    "0": [(0, 0, 0, 1), (0, 1, 1, 1), (1, 1, 1, 0), (1, 0, 0, 0), (0, 0, 1, 1)],
    "1": [(0.2, 0.8, 0.5, 1), (0.5, 1, 0.5, 0), (0.15, 0, 0.85, 0)],
    "2": [(0, 0.8, 0.2, 1), (0.2, 1, 0.8, 1), (0.8, 1, 1, 0.75), (1, 0.75, 0, 0), (0, 0, 1, 0)],
    "3": [(0, 1, 1, 1), (1, 1, 1, 0), (1, 0, 0, 0), (0.2, 0.5, 1, 0.5)],
    "4": [(0, 1, 0, 0.45), (0, 0.45, 1, 0.45), (0.8, 1, 0.8, 0)],
    "5": [(1, 1, 0, 1), (0, 1, 0, 0.5), (0, 0.5, 0.85, 0.5), (0.85, 0.5, 1, 0.25), (1, 0.25, 0.85, 0), (0.85, 0, 0, 0)],
    "6": [(1, 1, 0, 1), (0, 1, 0, 0), (0, 0, 1, 0), (1, 0, 1, 0.5), (1, 0.5, 0, 0.5)],
    "7": [(0, 1, 1, 1), (1, 1, 0.35, 0)],
    "8": [(0, 0, 0, 1), (0, 1, 1, 1), (1, 1, 1, 0), (1, 0, 0, 0), (0, 0.5, 1, 0.5)],
    "9": [(1, 0, 1, 1), (1, 1, 0, 1), (0, 1, 0, 0.5), (0, 0.5, 1, 0.5), (0, 0, 1, 0)],
    "-": [(0.15, 0.5, 0.85, 0.5)],
    ":": [(0.45, 0.72, 0.55, 0.82), (0.45, 0.18, 0.55, 0.28)],
}


def sanitize_anon_label(label: str | None, fallback: str = "ANON") -> str:
    """Strictly sanitize base plinth label to [A-Z0-9-], max 14 chars (Zero-PHI)."""
    cleaned = re.sub(r"[^A-Z0-9-]", "", str(label or "").upper())[:14]
    return cleaned or fallback


def normalize_osteotomy_cut(osteotomy_cut: dict[str, Any] | None) -> dict[str, Any] | None:
    """Validate optional planar osteotomy cut config (with optional alignment pins or magnet pockets)."""
    if not osteotomy_cut or not isinstance(osteotomy_cut, dict) or not bool(osteotomy_cut.get("enabled", False)):
        return None
    axis = str(osteotomy_cut.get("axis") or "z").strip().lower()
    if axis not in ("x", "y", "z"):
        axis = "z"

    raw_keep = osteotomy_cut.get("keep")
    if raw_keep is None:
        raw_keep = osteotomy_cut.get("keep_side")
    keep_str = str(raw_keep or "below").strip().lower()
    keep_map = {
        "lower": "below",
        "below": "below",
        "upper": "above",
        "above": "above",
        "both": "both",
    }
    keep = keep_map.get(keep_str, "below")
    keep_side = "upper" if keep == "above" else ("both" if keep == "both" else "lower")

    try:
        pos_pct = max(5.0, min(95.0, float(osteotomy_cut.get("position_pct", 50.0))))
    except Exception:
        pos_pct = 50.0

    connectors = str(osteotomy_cut.get("connectors") or "none").strip().lower()
    if connectors not in ("none", "pins", "magnets"):
        connectors = "none"

    try:
        connector_diameter_mm = max(1.5, min(16.0, float(osteotomy_cut.get("connector_diameter_mm", 4.0))))
    except Exception:
        connector_diameter_mm = 4.0
    try:
        connector_depth_mm = max(1.0, min(15.0, float(osteotomy_cut.get("connector_depth_mm", 3.0))))
    except Exception:
        connector_depth_mm = 3.0
    try:
        clearance_mm = max(0.0, min(1.0, float(osteotomy_cut.get("clearance_mm", 0.2))))
    except Exception:
        clearance_mm = 0.2
    try:
        connector_count = max(1, min(8, int(osteotomy_cut.get("connector_count", 2))))
    except Exception:
        connector_count = 2

    return {
        "enabled": True,
        "axis": axis,
        "position_pct": round(pos_pct, 2),
        "keep": keep,
        "keep_side": keep_side,
        "connectors": connectors,
        "connector_diameter_mm": round(connector_diameter_mm, 3),
        "connector_depth_mm": round(connector_depth_mm, 3),
        "clearance_mm": round(clearance_mm, 3),
        "connector_count": connector_count,
    }


def _build_osteotomy_keep_box(
    bounds_min: tuple[float, float, float],
    bounds_max: tuple[float, float, float],
    cut_cfg: dict[str, Any],
    *,
    side_override: str | None = None,
) -> manifold3d.Manifold:
    margin = 10.0
    lo = [bounds_min[0] - margin, bounds_min[1] - margin, bounds_min[2] - margin]
    hi = [bounds_max[0] + margin, bounds_max[1] + margin, bounds_max[2] + margin]
    axis_idx = {"x": 0, "y": 1, "z": 2}[cut_cfg["axis"]]
    cut_coord = bounds_min[axis_idx] + (bounds_max[axis_idx] - bounds_min[axis_idx]) * (cut_cfg["position_pct"] / 100.0)
    side = side_override or cut_cfg.get("keep") or cut_cfg.get("keep_side", "below")
    if side in ("lower", "below"):
        hi[axis_idx] = cut_coord
    else:
        lo[axis_idx] = cut_coord
    size = [max(hi[i] - lo[i], 1e-3) for i in range(3)]
    return manifold3d.Manifold.cube(size, False).translate(lo)


def apply_osteotomy_cut_manifold(
    mf: manifold3d.Manifold,
    bounds_min: tuple[float, float, float],
    bounds_max: tuple[float, float, float],
    osteotomy_cut: dict[str, Any] | None,
) -> manifold3d.Manifold:
    """Perform an exact watertight manifold3d half-space planar osteotomy cut."""
    cut_cfg = normalize_osteotomy_cut(osteotomy_cut)
    if cut_cfg is None or mf.is_empty():
        return mf
    keep_box = _build_osteotomy_keep_box(bounds_min, bounds_max, cut_cfg)
    return mf ^ keep_box


def _make_oriented_cylinder(
    center_xyz: tuple[float, float, float],
    axis: str,
    radius: float,
    height: float,
) -> manifold3d.Manifold:
    cyl = manifold3d.Manifold.cylinder(float(height), float(radius), float(radius), 32, True)
    if axis == "x":
        cyl = cyl.rotate([0.0, 90.0, 0.0])
    elif axis == "y":
        cyl = cyl.rotate([-90.0, 0.0, 0.0])
    return cyl.translate([float(center_xyz[0]), float(center_xyz[1]), float(center_xyz[2])])


def _find_safe_cross_section_centroids(
    mf: manifold3d.Manifold,
    *,
    axis: str,
    cut_coord: float,
    min_inset_mm: float,
    min_separation_mm: float,
    max_count: int,
) -> list[tuple[float, float, float]]:
    """Find interior cross-section centroids inset >= min_inset_mm from all walls via distance_transform_edt."""
    if axis == "x":
        mf_rot = mf.rotate([0.0, -90.0, 0.0])
    elif axis == "y":
        mf_rot = mf.rotate([90.0, 0.0, 0.0])
    else:
        mf_rot = mf

    cs = mf_rot.slice(float(cut_coord))
    if cs.is_empty():
        return []
    polys = cs.to_polygons()
    if not polys:
        return []

    u_min, v_min, u_max, v_max = cs.bounds()
    span_u = max(float(u_max - u_min), 1e-3)
    span_v = max(float(v_max - v_min), 1e-3)
    res = max(0.15, min(0.4, max(span_u, span_v) / 220.0))

    pad_px = 3
    u0 = float(u_min) - pad_px * res
    v0 = float(v_min) - pad_px * res
    w_px = max(8, int(math.ceil(span_u / res)) + pad_px * 2)
    h_px = max(8, int(math.ceil(span_v / res)) + pad_px * 2)

    mask = np.zeros((h_px, w_px), dtype=bool)
    for poly in polys:
        if len(poly) < 3:
            continue
        pts = [((float(p[0]) - u0) / res, (float(p[1]) - v0) / res) for p in poly]
        tmp_img = Image.new("L", (w_px, h_px), 0)
        ImageDraw.Draw(tmp_img).polygon(pts, fill=1)
        mask ^= np.asarray(tmp_img, dtype=np.uint8) > 0

    if not np.any(mask):
        return []

    edt = ndimage.distance_transform_edt(mask, sampling=(res, res))
    work_edt = edt.copy()
    min_sep_px = max(2.0, float(min_separation_mm) / res)
    yy, xx = np.ogrid[:h_px, :w_px]

    centers_3d: list[tuple[float, float, float]] = []
    for _ in range(max(1, int(max_count))):
        idx_flat = int(np.argmax(work_edt))
        best_dist = float(work_edt.ravel()[idx_flat])
        if best_dist < float(min_inset_mm):
            break
        iy, ix = divmod(idx_flat, w_px)
        u_mm = u0 + ix * res
        v_mm = v0 + iy * res
        if axis == "x":
            pt_3d = (float(cut_coord), v_mm, -u_mm)
        elif axis == "y":
            pt_3d = (u_mm, float(cut_coord), -v_mm)
        else:
            pt_3d = (u_mm, v_mm, float(cut_coord))
        centers_3d.append(pt_3d)
        work_edt[(xx - ix) ** 2 + (yy - iy) ** 2 <= (min_sep_px ** 2)] = 0.0

    return centers_3d


def apply_osteotomy_with_connectors(
    mf: manifold3d.Manifold,
    cut_cfg: dict[str, Any],
    *,
    bounds_override: tuple[tuple[float, float, float], tuple[float, float, float]] | None = None,
) -> dict[str, manifold3d.Manifold]:
    """Split a watertight manifold along an osteotomy plane and add coaxial dowel pins or magnet pockets.

    Returns a dict keyed by kept half ('below', 'above', or both). In 'both' mode, the upper half is offset
    by 6.0 mm on the print bed so both halves print cleanly without overlap. Every output manifold is watertight.
    """
    if mf.is_empty():
        return {}

    cfg_in = dict(cut_cfg or {})
    if "enabled" not in cfg_in:
        cfg_in["enabled"] = True
    cfg = normalize_osteotomy_cut(cfg_in)
    if cfg is None:
        return {"below": mf}

    if bounds_override is not None:
        bmin, bmax = bounds_override
    else:
        x0, y0, z0, x1, y1, z1 = mf.bounding_box()
        bmin = (float(x0), float(y0), float(z0))
        bmax = (float(x1), float(y1), float(z1))

    axis = cfg["axis"]
    axis_idx = {"x": 0, "y": 1, "z": 2}[axis]
    cut_coord = bmin[axis_idx] + (bmax[axis_idx] - bmin[axis_idx]) * (cfg["position_pct"] / 100.0)

    below_box = _build_osteotomy_keep_box(bmin, bmax, cfg, side_override="below")
    above_box = _build_osteotomy_keep_box(bmin, bmax, cfg, side_override="above")
    below_mf = mf ^ below_box
    above_mf = mf ^ above_box

    connectors = cfg["connectors"]
    if connectors in ("pins", "magnets") and not below_mf.is_empty() and not above_mf.is_empty():
        diam = float(cfg["connector_diameter_mm"])
        radius = diam * 0.5
        depth = float(cfg["connector_depth_mm"])
        clearance = float(cfg["clearance_mm"])
        count = int(cfg["connector_count"])

        # Clamp depth to stay comfortably inside thin halves
        below_thick = max(0.0, cut_coord - bmin[axis_idx])
        above_thick = max(0.0, bmax[axis_idx] - cut_coord)
        max_safe_depth = min(below_thick, above_thick) - 0.8
        eff_depth = min(depth, max_safe_depth) if max_safe_depth >= 1.0 else depth

        min_inset = radius + 1.2 + clearance
        centroids = _find_safe_cross_section_centroids(
            mf,
            axis=axis,
            cut_coord=cut_coord,
            min_inset_mm=min_inset,
            min_separation_mm=max(diam * 2.2, 6.0),
            max_count=count,
        )

        n_vec = np.zeros(3, dtype=np.float64)
        n_vec[axis_idx] = 1.0

        if connectors == "pins" and centroids:
            pin_parts: list[manifold3d.Manifold] = []
            sock_parts: list[manifold3d.Manifold] = []
            embed = min(1.2, max(0.5, below_thick * 0.3))
            pin_h = eff_depth + embed
            sock_h = eff_depth + clearance + 0.5
            for c3 in centroids:
                c_arr = np.array(c3, dtype=np.float64)
                pin_center = c_arr + n_vec * ((eff_depth - embed) * 0.5)
                sock_center = c_arr + n_vec * ((eff_depth + clearance - 0.5) * 0.5)
                pin_parts.append(_make_oriented_cylinder(tuple(pin_center), axis, radius, pin_h))
                sock_parts.append(_make_oriented_cylinder(tuple(sock_center), axis, radius + clearance, sock_h))

            pins_u = _union_manifolds(pin_parts)
            socks_u = _union_manifolds(sock_parts)
            if pins_u is not None and not pins_u.is_empty():
                below_mf = below_mf + pins_u
            if socks_u is not None and not socks_u.is_empty():
                above_mf = above_mf - socks_u

        elif connectors == "magnets" and centroids:
            below_pockets: list[manifold3d.Manifold] = []
            above_pockets: list[manifold3d.Manifold] = []
            pocket_r = radius + clearance
            pocket_d = eff_depth + clearance
            pocket_h = pocket_d + 0.5
            for c3 in centroids:
                c_arr = np.array(c3, dtype=np.float64)
                c_below = c_arr - n_vec * ((pocket_d - 0.5) * 0.5)
                c_above = c_arr + n_vec * ((pocket_d - 0.5) * 0.5)
                below_pockets.append(_make_oriented_cylinder(tuple(c_below), axis, pocket_r, pocket_h))
                above_pockets.append(_make_oriented_cylinder(tuple(c_above), axis, pocket_r, pocket_h))

            bp_u = _union_manifolds(below_pockets)
            ap_u = _union_manifolds(above_pockets)
            if bp_u is not None and not bp_u.is_empty():
                below_mf = below_mf - bp_u
            if ap_u is not None and not ap_u.is_empty():
                above_mf = above_mf - ap_u

    keep = cfg["keep"]
    result: dict[str, manifold3d.Manifold] = {}
    if keep == "below":
        if not below_mf.is_empty():
            result["below"] = below_mf
    elif keep == "above":
        if not above_mf.is_empty():
            result["above"] = above_mf
    else:
        # keep == "both": place both watertight halves on the print bed with a 6.0 mm clear gap
        if not below_mf.is_empty():
            result["below"] = below_mf
        if not above_mf.is_empty():
            if not below_mf.is_empty():
                bx0, by0, bz0, bx1, by1, _ = below_mf.bounding_box()
                ax0, ay0, az0, _, _, _ = above_mf.bounding_box()
                if axis == "y":
                    offset_vec = [0.0, float(by1 - ay0) + 6.0, 0.0]
                elif axis == "x":
                    offset_vec = [float(bx1 - ax0) + 6.0, 0.0, 0.0]
                else:
                    offset_vec = [float(bx1 - ax0) + 6.0, 0.0, float(bz0 - az0)]
                above_mf = above_mf.translate(offset_vec)
            result["above"] = above_mf

    return result


def _build_stroke_text_manifolds(
    text: str,
    *,
    origin_x: float,
    origin_y: float,
    z_base: float,
    char_w: float,
    char_h: float,
    stroke_w: float,
    extrude_h: float,
) -> list[manifold3d.Manifold]:
    parts: list[manifold3d.Manifold] = []
    step_x = char_w * 1.38
    cx = origin_x
    for ch in text:
        segs = _STROKE_FONT.get(ch)
        if not segs:
            cx += step_x * 0.65
            continue
        for x0, y0, x1, y1 in segs:
            p0 = np.array([cx + x0 * char_w, origin_y + y0 * char_h], dtype=np.float64)
            p1 = np.array([cx + x1 * char_w, origin_y + y1 * char_h], dtype=np.float64)
            vec = p1 - p0
            seg_len = float(np.linalg.norm(vec))
            box_len = seg_len + stroke_w
            angle_deg = float(np.degrees(np.arctan2(vec[1], vec[0]))) if seg_len > 1e-5 else 0.0
            mid = (p0 + p1) * 0.5
            bar = manifold3d.Manifold.cube([box_len, stroke_w, extrude_h], True)
            if abs(angle_deg) > 1e-3:
                bar = bar.rotate([0.0, 0.0, angle_deg])
            bar = bar.translate([float(mid[0]), float(mid[1]), z_base + extrude_h * 0.5])
            parts.append(bar)
        cx += step_x
    return parts


def add_anon_base_plinth(
    bone_mf: manifold3d.Manifold,
    *,
    anon_label: str = "ANON",
    plinth_height_mm: float = 3.0,
) -> tuple[manifold3d.Manifold, str]:
    """Fuse a flat 3.0 mm beveled printable pedestal under Z_min with embossed ANON 1:1 label & 10 mm reference notch."""
    safe_label = sanitize_anon_label(anon_label)
    if bone_mf.is_empty():
        return bone_mf, safe_label

    x0, y0, z0, x1, y1, _ = bone_mf.bounding_box()
    cx = 0.5 * (x0 + x1)
    h = max(2.0, float(plinth_height_mm))
    apron_d = 7.5
    bevel = 0.8

    # Ensure plinth is wide enough to hold the embossed label and 10 mm calibration notch comfortably
    label_full = f"{safe_label} 1:1"
    w = max(32.0, (x1 - x0) + 6.0)
    d_body = max(14.0, (y1 - y0) + 4.0)
    d_total = d_body + apron_d
    y_front = y0 - apron_d - 2.0
    y_back = y_front + d_total
    cy = 0.5 * (y_front + y_back)

    # Beveled pedestal: bottom slab at z0 - h, top slab embedded +0.6 mm into bone bottom for watertight fusion
    bot_slab = manifold3d.Manifold.cube([w, d_total, 0.4], True).translate([cx, cy, z0 - h + 0.2])
    top_slab = manifold3d.Manifold.cube([w - 2.0 * bevel, d_total - 2.0 * bevel, 0.6], True).translate(
        [cx, cy, z0 + 0.3]
    )
    plinth_mf = (bot_slab + top_slab).hull()

    # Recessed 10.0 mm calibration reference notch centered on the front edge of the plinth
    notch_w = 10.0
    notch_d = 1.4
    notch_h = h + 1.0
    notch_box = manifold3d.Manifold.cube([notch_w, notch_d * 2.0, notch_h], True).translate(
        [cx, y_front, z0 - h * 0.5]
    )
    plinth_mf = plinth_mf - notch_box

    # Embossed 3D block-stroke label ("ANON-XXXX 1:1") + 10.0 mm scale bar on front apron shelf
    avail_w = max(16.0, w - 5.0)
    char_count = max(len(label_full), 4)
    char_w = min(2.0, avail_w / (char_count * 1.42))
    char_h = char_w * 1.45
    stroke_w = max(0.32, char_w * 0.24)
    text_total_w = char_count * char_w * 1.38
    text_x0 = cx - 0.5 * text_total_w
    text_y0 = y_front + 2.2
    emboss_z = z0 + 0.45

    emboss_parts = _build_stroke_text_manifolds(
        label_full,
        origin_x=text_x0,
        origin_y=text_y0,
        z_base=emboss_z,
        char_w=char_w,
        char_h=char_h,
        stroke_w=stroke_w,
        extrude_h=0.55,
    )
    # 10.0 mm physical calibration bar with end ticks directly behind the notch
    cal_y = y_front + 1.5
    emboss_parts.append(
        manifold3d.Manifold.cube([10.0, 0.45, 0.55], True).translate([cx, cal_y, emboss_z + 0.275])
    )
    emboss_parts.append(
        manifold3d.Manifold.cube([0.45, 1.1, 0.55], True).translate([cx - 5.0, cal_y, emboss_z + 0.275])
    )
    emboss_parts.append(
        manifold3d.Manifold.cube([0.45, 1.1, 0.55], True).translate([cx + 5.0, cal_y, emboss_z + 0.275])
    )

    emboss_union = _union_manifolds(emboss_parts)
    if emboss_union is not None and not emboss_union.is_empty():
        plinth_mf = plinth_mf + emboss_union

    fused = bone_mf + plinth_mf
    return fused, safe_label


def build_anatomical_print_model(
    db: LibraryDatabase,
    model_record: dict[str, Any],
    params: dict[str, Any],
    *,
    thumbs_dir: Path | None = None,
    cache_dir: Path | None = None,
    output_dir: Path | None = None,
) -> dict[str, Any]:
    """Build a 3D-printable Bone (.stl) or Monobloc PLA+TPU Biomechanical Assembly (.3mf) from a DICOM series."""
    src_slice = Path(str(model_record["path"]))
    series, vol = get_cached_series_from_file(src_slice, anonymize=True)

    norm_roi = normalize_dicom_roi(params.get("roi"))
    if norm_roi is not None:
        vol, _ = crop_volume_to_roi(vol, norm_roi)
    reduce_metal = bool(params.get("reduce_metal_artifacts", False))
    if reduce_metal:
        vol = suppress_dental_metal_streaks(vol, series.spacing_mm)

    mode = str(params.get("mode") or "bone_only").strip().lower()
    threshold_mode = str(params.get("threshold_mode") or "hu").strip().lower()
    threshold_hu = float(params.get("threshold_hu", 280.0))
    max_bones = max(1, min(64, int(params.get("max_bones", 1 if mode == "bone_only" else 24))))
    min_bone_volume_cm3 = float(params.get("min_bone_volume_cm3", 0.08))
    fill_cavities = bool(params.get("fill_cavities", True))
    include_discs = bool(params.get("include_discs", True))
    include_tendons = bool(params.get("include_tendons", True))
    mechanical_anchors = bool(params.get("mechanical_anchors", True))
    max_joint_gap_mm = max(1.0, min(25.0, float(params.get("max_joint_gap_mm", 8.0))))
    tendon_radius_mm = max(0.6, min(6.0, float(params.get("tendon_radius_mm", 1.8))))
    anchor_depth_mm = max(1.0, min(5.0, float(params.get("anchor_depth_mm", 2.2))))
    anchor_clearance_mm = max(0.0, min(0.5, float(params.get("anchor_clearance_mm", 0.15))))
    raw_cut = params.get("osteotomy_cut")
    if isinstance(raw_cut, dict) and params.get("osteotomy_connectors") and "connectors" not in raw_cut:
        raw_cut = {**raw_cut, "connectors": params.get("osteotomy_connectors")}
    osteotomy_cut = normalize_osteotomy_cut(raw_cut)
    add_anon_base = bool(params.get("add_anon_base", False))
    raw_anon_label = params.get("anon_label")
    anon_label_used = sanitize_anon_label(raw_anon_label if raw_anon_label else series.patient_label)

    bones, eff_thresh = _segment_bone_components(
        vol,
        series.spacing_mm,
        threshold_mode=threshold_mode,
        threshold_hu=threshold_hu,
        max_bones=max_bones,
        min_bone_volume_cm3=min_bone_volume_cm3,
        fill_cavities=fill_cavities,
    )
    if not bones:
        raise ValueError(
            f"Aucun volume osseux détecté au seuil {eff_thresh:.1f} (essayez un seuil plus bas ou le mode Auto-Adaptatif CBCT)"
        )

    u_axis, u_ap, u_lr = _compute_anatomical_frame(bones)
    bones.sort(key=lambda b: float(np.dot(b.centroid_xyz, u_axis)))

    all_bones_mf = _union_manifolds([b.manifold for b in bones])
    if all_bones_mf is None or all_bones_mf.is_empty():
        raise ValueError("Échec de reconstruction booléenne des os")

    disc_count = 0
    tendon_count = 0
    anchor_count = 0
    out_dir = Path(output_dir) if output_dir is not None else src_slice.parent
    out_dir.mkdir(parents=True, exist_ok=True)
    stem_base = f"{series.modality}_{series.patient_label}"

    bone_final_mf: manifold3d.Manifold = all_bones_mf
    soft_final_mf: manifold3d.Manifold | None = None

    if mode == "biomechanical_3mf" and len(bones) >= 2:
        soft_parts: list[manifold3d.Manifold] = []
        anchor_sites: list[tuple[np.ndarray, _BoneComponent]] = []

        if include_discs:
            discs_mf, disc_sites = _generate_procedural_discs(
                bones,
                series.spacing_mm,
                max_joint_gap_mm=max_joint_gap_mm,
            )
            disc_count = len(discs_mf)
            soft_parts.extend(discs_mf)
            anchor_sites.extend(disc_sites)

        if include_tendons:
            tendons_mf, tendon_sites = _generate_procedural_tendons(
                bones,
                u_axis,
                u_ap,
                u_lr,
                tendon_radius_mm=tendon_radius_mm,
            )
            tendon_count = len(tendons_mf)
            soft_parts.extend(tendons_mf)
            anchor_sites.extend(tendon_sites)

        anchors_pins_mf_list: list[manifold3d.Manifold] = []
        anchors_cav_mf_list: list[manifold3d.Manifold] = []
        if mechanical_anchors and anchor_sites:
            anchors_pins_mf_list, anchors_cav_mf_list = _generate_mechanical_anchors(
                anchor_sites,
                series.spacing_mm,
                anchor_depth_mm=anchor_depth_mm,
                anchor_clearance_mm=anchor_clearance_mm,
            )
            anchor_count = len(anchors_pins_mf_list)

        all_soft_mf = _union_manifolds(soft_parts)
        all_pins_mf = _union_manifolds(anchors_pins_mf_list)
        all_cav_mf = _union_manifolds(anchors_cav_mf_list)

        if all_soft_mf is not None and not all_soft_mf.is_empty():
            if (
                all_pins_mf is not None
                and not all_pins_mf.is_empty()
                and all_cav_mf is not None
                and not all_cav_mf.is_empty()
            ):
                # Carve clearance pocket inside PLA bone, then seat TPU pin strictly inside pocket (0.000 mm3 overlap)
                cavities_inside = all_cav_mf ^ all_bones_mf
                pins_inside = all_pins_mf ^ cavities_inside
                bone_final_mf = all_bones_mf - cavities_inside
                soft_final_mf = (all_soft_mf - all_bones_mf) + pins_inside
            else:
                bone_final_mf = all_bones_mf
                soft_final_mf = all_soft_mf - all_bones_mf

    # Optional exact watertight planar osteotomy cut (with optional pins / magnets & dual-half print-bed layout)
    if osteotomy_cut is not None:
        bx0, by0, bz0, bx1, by1, bz1 = bone_final_mf.bounding_box()
        if soft_final_mf is not None and not soft_final_mf.is_empty():
            sx0, sy0, sz0, sx1, sy1, sz1 = soft_final_mf.bounding_box()
            bmin = (min(bx0, sx0), min(by0, sy0), min(bz0, sz0))
            bmax = (max(bx1, sx1), max(by1, sy1), max(bz1, sz1))
        else:
            bmin = (bx0, by0, bz0)
            bmax = (bx1, by1, bz1)

        bone_halves = apply_osteotomy_with_connectors(
            bone_final_mf,
            osteotomy_cut,
            bounds_override=(bmin, bmax),
        )
        bone_merged = _union_manifolds(list(bone_halves.values()))
        if bone_merged is None or bone_merged.is_empty():
            raise ValueError("La coupe d'ostéotomie a supprimé tout le volume osseux (ajustez le % ou le côté conservé)")
        bone_final_mf = bone_merged

        if soft_final_mf is not None:
            soft_cut_cfg = {**osteotomy_cut, "connectors": "none"}
            soft_halves = apply_osteotomy_with_connectors(
                soft_final_mf,
                soft_cut_cfg,
                bounds_override=(bmin, bmax),
            )
            # Align soft upper half with bone upper half offset in 'both' mode
            if (
                osteotomy_cut["keep"] == "both"
                and "above" in soft_halves
                and "below" in bone_halves
                and "above" in bone_halves
            ):
                # Recompute soft upper half from original un-offset cut and apply bone's exact shift
                soft_above_raw = soft_final_mf ^ _build_osteotomy_keep_box(bmin, bmax, soft_cut_cfg, side_override="above")
                if not soft_above_raw.is_empty():
                    b_above_raw = all_bones_mf ^ _build_osteotomy_keep_box(bmin, bmax, soft_cut_cfg, side_override="above")
                    if not b_above_raw.is_empty():
                        raw_bb = b_above_raw.bounding_box()
                        new_bb = bone_halves["above"].bounding_box()
                        shift = [
                            float(new_bb[0] - raw_bb[0]),
                            float(new_bb[1] - raw_bb[1]),
                            float(new_bb[2] - raw_bb[2]),
                        ]
                        soft_halves["above"] = soft_above_raw.translate(shift)
            soft_merged = _union_manifolds(list(soft_halves.values()))
            if soft_merged is not None and not soft_merged.is_empty():
                soft_final_mf = soft_merged - bone_final_mf
                if soft_final_mf.is_empty():
                    soft_final_mf = None
            else:
                soft_final_mf = None

    # Optional flat 3.0 mm beveled ANON-XXXX 1:1 base plinth with 10 mm calibration notch
    if add_anon_base:
        bone_final_mf, anon_label_used = add_anon_base_plinth(
            bone_final_mf,
            anon_label=anon_label_used,
            plinth_height_mm=3.0,
        )
        if soft_final_mf is not None and not soft_final_mf.is_empty():
            soft_final_mf = soft_final_mf - bone_final_mf
            if soft_final_mf.is_empty():
                soft_final_mf = None

    soft_final_tm: trimesh.Trimesh | None = None
    bone_final_tm = _manifold_to_trimesh(bone_final_mf, BONE_COLOR_RGBA)
    if soft_final_mf is not None and not soft_final_mf.is_empty():
        soft_final_tm = _manifold_to_trimesh(soft_final_mf, SOFT_COLOR_RGBA)
        out_path = _unique_output_path(out_dir, f"{stem_base}_biomech_PLA_TPU", ".3mf")
        _export_dual_material_3mf(bone_final_tm, soft_final_tm, out_path)
    else:
        out_path = _unique_output_path(out_dir, f"{stem_base}_bone_printable", ".stl")
        out_path.write_bytes(bytes(bone_final_tm.export(file_type="stl")))

    # Index generated printable model into SQLite so it opens immediately in the 3D Studio
    st = out_path.stat()
    glb_cache = (cache_dir / f"anat_{out_path.stem}.glb") if cache_dir is not None else None
    parsed_new = parse_3d_file(out_path, cache_glb_path=glb_cache)
    rules = db.list_rules()
    cls = classify_model(out_path, parsed_new, custom_rules=rules)
    storage = detect_storage_info(str(out_path), db.list_storage_overrides())

    thumb_path_str = ""
    if thumbs_dir is not None:
        thumbs_dir.mkdir(parents=True, exist_ok=True)
        tfile = thumbs_dir / f"anat_{out_path.stem}.png"
        try:
            generate_model_thumbnail(parsed_new, tfile, size=512)
            thumb_path_str = str(tfile)
        except Exception:
            pass

    raw_tags = model_record.get("tags") or cls.auto_tags
    clean_tags = [str(t["name"]) if isinstance(t, dict) else str(t) for t in raw_tags if t]
    for extra_tag in ("DICOM", "Anatomie 3D", "PLA+TPU" if soft_final_tm is not None else "Os Imprimable"):
        if extra_tag not in clean_tags:
            clean_tags.append(extra_tag)

    record = {
        "path": str(out_path.resolve()),
        "drive": out_path.drive.upper() if out_path.drive else str(model_record.get("drive") or "LOCAL"),
        "storage_tier": storage["tier"],
        "filename": out_path.name,
        "ext": out_path.suffix.lower(),
        "family": parsed_new.family,
        "size_bytes": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "content_hash": None,
        "theme": str(model_record.get("theme") or cls.theme),
        "theme_color": str(model_record.get("theme_color") or cls.theme_color),
        "project_name": str(model_record.get("project_name") or cls.project_name),
        "project_root": str(model_record.get("project_root") or out_path.parent),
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
        "preview_glb_path": str(glb_cache) if (glb_cache and glb_cache.is_file()) else "",
        "extra_meta": {
            **(parsed_new.extra_meta or {}),
            "source_dicom_id": int(model_record["id"]),
            "anatomy_build": {
                "mode": mode,
                "threshold_mode": threshold_mode,
                "effective_threshold": round(eff_thresh, 1),
                "bone_count": len(bones),
                "disc_count": disc_count,
                "tendon_count": tendon_count,
                "anchor_count": anchor_count,
                "dual_material": soft_final_tm is not None,
                "osteotomy_cut": osteotomy_cut,
                "add_anon_base": add_anon_base,
                "anon_label": anon_label_used if add_anon_base else None,
            },
        },
    }
    new_id = db.upsert_model(record, auto_tags=clean_tags)
    new_model = db.get_model(new_id)

    return {
        "ok": True,
        "mode": mode,
        "effective_threshold": round(eff_thresh, 1),
        "bone_count": len(bones),
        "disc_count": disc_count,
        "tendon_count": tendon_count,
        "anchor_count": anchor_count,
        "dual_material": soft_final_tm is not None,
        "osteotomy_cut": osteotomy_cut,
        "add_anon_base": add_anon_base,
        "anon_label": anon_label_used if add_anon_base else None,
        "is_watertight": bool(bone_final_tm.is_watertight and (soft_final_tm is None or soft_final_tm.is_watertight)),
        "output_path": str(out_path.resolve()),
        "filename": out_path.name,
        "new_model_id": int(new_id),
        "new_model": new_model,
    }
