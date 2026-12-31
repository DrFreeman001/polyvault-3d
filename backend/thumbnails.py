"""Headless GPU (Vulkan/wgpu 4x MSAA PBR) + CPU fallback studio 3D thumbnail renderer."""

from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from backend.formats import get_format_spec
from backend.gpu_thumbnailer import render_triangles_wgpu
from backend.parsers import ParsedModel

_GPU_CONFIG_PATH: Path | None = None


def set_gpu_config_path(path: Path | None) -> None:
    """Register the active `gpu_config.json` path used by headless GPU thumbnailing."""
    global _GPU_CONFIG_PATH
    _GPU_CONFIG_PATH = path

FAMILY_BASE_RGB: dict[str, tuple[int, int, int]] = {
    "cad_brep": (218, 178, 92),        # Warm anodized gold/titanium
    "compression_web": (72, 206, 158), # Emerald studio
    "maker_mesh": (98, 174, 246),      # Sky steel
    "dcc_game": (192, 134, 250),       # Violet ceramic
    "point_cloud": (64, 212, 204),     # Aqua LiDAR
}

_BACKDROP_CACHE: dict[int, Image.Image] = {}
_TRANSPARENT_BACKDROP_CACHE: dict[int, Image.Image] = {}


def _get_transparent_backdrop(px: int) -> Image.Image:
    """Return an RGBA transparent canvas with a soft dark radial contact shadow at the base."""
    if px in _TRANSPARENT_BACKDROP_CACHE:
        return _TRANSPARENT_BACKDROP_CACHE[px].copy()
    yy, xx = np.mgrid[0:px, 0:px].astype(np.float32)
    cx, cy = px * 0.5, px * 0.755
    rx, ry = max(1.0, px * 0.28), max(1.0, px * 0.072)
    d2 = ((xx - cx) / rx) ** 2 + ((yy - cy) / ry) ** 2
    falloff = np.clip(1.0 - d2, 0.0, 1.0)
    alpha = (falloff * falloff * 58.0).astype(np.uint8)
    rgba = np.zeros((px, px, 4), dtype=np.uint8)
    rgba[:, :, 0] = 8
    rgba[:, :, 1] = 12
    rgba[:, :, 2] = 22
    rgba[:, :, 3] = alpha
    bg = Image.fromarray(rgba, mode="RGBA")
    _TRANSPARENT_BACKDROP_CACHE[px] = bg
    return bg.copy()


def _get_studio_backdrop(px: int) -> Image.Image:
    if px in _BACKDROP_CACHE:
        return _BACKDROP_CACHE[px].copy()
    yy, xx = np.mgrid[0:px, 0:px].astype(np.float32)
    cx, cy = px * 0.5, px * 0.44
    dist = np.sqrt(((xx - cx) / (px * 0.62)) ** 2 + ((yy - cy) / (px * 0.62)) ** 2)
    t = np.clip(dist, 0.0, 1.0)
    # Dark obsidian radial studio gradient: #1d2538 -> #0a0d14
    r = (29.0 * (1.0 - t) + 10.0 * t).astype(np.uint8)
    g = (37.0 * (1.0 - t) + 13.0 * t).astype(np.uint8)
    b = (56.0 * (1.0 - t) + 20.0 * t).astype(np.uint8)
    bg = Image.fromarray(np.stack([r, g, b], axis=-1), mode="RGB")

    # Subtle floor glow & studio horizon lines
    draw = ImageDraw.Draw(bg, "RGBA")
    shadow_box = (int(px * 0.22), int(px * 0.72), int(px * 0.78), int(px * 0.87))
    draw.ellipse(shadow_box, fill=(4, 6, 11, 135))
    for k in range(-3, 4):
        y_line = int(px * (0.76 + k * 0.025))
        if 0 < y_line < px:
            draw.line([(int(px * 0.08), y_line), (int(px * 0.92), y_line)], fill=(120, 150, 200, 14), width=1)
    _BACKDROP_CACHE[px] = bg
    return bg.copy()


def _project_iso(pts: np.ndarray, px: int, yaw_deg: float = 38.0, pitch_deg: float = 26.0) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Center, normalize, and project 3D points into a 3/4 isometric studio view."""
    center = (pts.min(axis=0) + pts.max(axis=0)) * 0.5
    centered = pts - center
    ext = pts.max(axis=0) - pts.min(axis=0)
    scale = float(np.linalg.norm(ext))
    if scale < 1e-6:
        scale = 1.0
    normed = centered / (scale * 0.5)

    yaw = math.radians(yaw_deg)
    pitch = math.radians(pitch_deg)
    cy, sy = math.cos(yaw), math.sin(yaw)
    cp, sp = math.cos(pitch), math.sin(pitch)

    # Rotate around Z (yaw), then tilt by pitch so Z points up cleanly
    x1 = normed[:, 0] * cy - normed[:, 1] * sy
    y1 = normed[:, 0] * sy + normed[:, 1] * cy
    z1 = normed[:, 2]

    sx = x1
    sy_proj = z1 * cp - y1 * sp
    depth = y1 * cp + z1 * sp

    margin = px * 0.37
    u = (px * 0.5) + sx * margin
    v = (px * 0.49) - sy_proj * margin
    return u, v, depth


def _extract_scene_triangles(scene: trimesh.Scene, default_rgb: tuple[int, int, int]) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    all_verts: list[np.ndarray] = []
    all_faces: list[np.ndarray] = []
    all_colors: list[np.ndarray] = []
    offset = 0

    for node_name in scene.graph.nodes_geometry:
        transform, geom_name = scene.graph[node_name]
        geom = scene.geometry.get(geom_name)
        if not isinstance(geom, trimesh.Trimesh) or len(geom.faces) == 0:
            continue
        verts = trimesh.transformations.transform_points(geom.vertices, transform)
        faces = np.asarray(geom.faces, dtype=np.int64)
        n_f = len(faces)

        fcols: np.ndarray | None = None
        try:
            vis = geom.visual
            if getattr(vis, "kind", None) == "face" and len(vis.face_colors) == n_f:
                fcols = np.asarray(vis.face_colors[:, :3], dtype=np.float32)
            elif getattr(vis, "kind", None) == "vertex" and len(vis.vertex_colors) == len(verts):
                vcols = np.asarray(vis.vertex_colors[:, :3], dtype=np.float32)
                fcols = vcols[faces].mean(axis=1)
            elif hasattr(vis, "material") and hasattr(vis.material, "main_color") and vis.material.main_color is not None:
                mc = np.asarray(vis.material.main_color[:3], dtype=np.float32)
                fcols = np.tile(mc, (n_f, 1))
        except Exception:
            fcols = None

        if fcols is None or np.all(fcols == 0):
            fcols = np.tile(np.array(default_rgb, dtype=np.float32), (n_f, 1))

        all_verts.append(np.asarray(verts, dtype=np.float32))
        all_faces.append(faces + offset)
        all_colors.append(fcols)
        offset += len(verts)

    if not all_verts:
        return np.empty((0, 3), dtype=np.float32), np.empty((0, 3), dtype=np.int64), np.empty((0, 3), dtype=np.float32)

    return np.vstack(all_verts), np.vstack(all_faces), np.vstack(all_colors)


def _inflate_sampled_micro_surfels(
    tris: np.ndarray,
    fcols: np.ndarray,
    total_faces: int,
) -> tuple[np.ndarray, np.ndarray]:
    """Expand strided sub-pixel micro-triangles into locally density-aware oriented tangent-plane quad surfels."""
    if len(tris) < 32:
        return tris, fcols
    if len(tris) > 120_000:
        idx = np.linspace(0, len(tris) - 1, 120_000, dtype=np.int64)
        tris = tris[idx]
        fcols = fcols[idx]
    pts = tris.reshape(-1, 3)
    diag = float(np.linalg.norm(pts.max(axis=0) - pts.min(axis=0)))
    if diag <= 1e-6:
        return tris, fcols
    decim = float(max(total_faces, len(tris))) / max(1.0, float(len(tris)))
    if decim <= 1.35:
        return tris, fcols

    c = tris.mean(axis=1)
    e1 = tris[:, 1] - tris[:, 0]
    e2 = tris[:, 2] - tris[:, 0]
    fn_raw = np.cross(e1, e2)
    raw_len = np.linalg.norm(fn_raw, axis=1)
    valid = raw_len > 1e-12
    if not np.any(valid):
        return tris, fcols
    if not np.all(valid):
        tris = tris[valid]
        fcols = fcols[valid]
        c = c[valid]
        e1 = e1[valid]
        fn_raw = fn_raw[valid]
        raw_len = raw_len[valid]

    n = fn_raw / raw_len[:, None]
    try:
        from scipy.spatial import cKDTree

        k_q = min(5, len(c))
        dists, _ = cKDTree(c).query(c, k=k_q)
        d_nn = np.asarray(dists[:, -1], dtype=np.float32)
        h_local = np.clip(d_nn * 0.82, diag * 0.0022, diag * 0.032)
    except Exception:
        tri_areas = 0.5 * raw_len
        est_total_area = max(float(tri_areas.sum()) * decim, 0.35 * diag * diag)
        target_area = (est_total_area / len(tris)) * 2.6
        h_scalar = float(np.clip(math.sqrt(target_area) * 0.55, diag * 0.003, diag * 0.02))
        h_local = np.full(len(tris), h_scalar, dtype=np.float32)

    r_curr = np.sqrt(np.max(np.sum((tris - c[:, None, :]) ** 2, axis=2), axis=1))
    mask = r_curr < (h_local * 1.15)
    if not np.any(mask):
        return tris, fcols

    n_m = n[mask]
    c_m = c[mask]
    e1_m = e1[mask]
    h_m = h_local[mask][:, None]
    e1_len = np.linalg.norm(e1_m, axis=1, keepdims=True)
    fallback_axis = np.where(
        np.abs(n_m[:, 0:1]) < 0.9,
        np.array([[1.0, 0.0, 0.0]], dtype=np.float32),
        np.array([[0.0, 1.0, 0.0]], dtype=np.float32),
    )
    t1_fallback = np.cross(n_m, fallback_axis)
    t1 = np.where(e1_len > 1e-8, e1_m / np.maximum(e1_len, 1e-8), t1_fallback)
    t1 = t1 - np.sum(t1 * n_m, axis=1, keepdims=True) * n_m
    t1 = t1 / np.maximum(np.linalg.norm(t1, axis=1, keepdims=True), 1e-8)
    t2 = np.cross(n_m, t1)

    q0 = c_m - h_m * t1 - h_m * t2
    q1 = c_m + h_m * t1 - h_m * t2
    q2 = c_m + h_m * t1 + h_m * t2
    q3 = c_m - h_m * t1 + h_m * t2
    tri_a = np.stack([q0, q1, q2], axis=1)
    tri_b = np.stack([q0, q2, q3], axis=1)

    keep = ~mask
    if np.any(keep):
        out_tris = np.concatenate([tris[keep], tri_a, tri_b], axis=0)
        out_cols = np.concatenate([fcols[keep], fcols[mask], fcols[mask]], axis=0)
    else:
        out_tris = np.concatenate([tri_a, tri_b], axis=0)
        out_cols = np.concatenate([fcols[mask], fcols[mask]], axis=0)
    return out_tris.astype(np.float32, copy=False), out_cols.astype(np.float32, copy=False)


def _prepare_scene_triangles(
    parsed: ParsedModel,
    max_tris: int = 24_000,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract and stride-subsample scene triangles once for single- or multi-angle rendering."""
    default_rgb = FAMILY_BASE_RGB.get(parsed.family, (140, 185, 240))
    is_sampled_large = bool((parsed.extra_meta or {}).get("sampled_large_mesh"))
    eff_max_tris = max(max_tris, 160_000) if is_sampled_large else max_tris
    preview_tris = getattr(parsed, "preview_tris", None)
    if (parsed.scene is None or len(parsed.scene.geometry) == 0) and preview_tris is not None and len(preview_tris) > 0:
        tris = np.asarray(preview_tris, dtype=np.float32)
        if tris.ndim == 3 and tris.shape[1:] == (3, 3):
            if len(tris) > eff_max_tris:
                idx = np.linspace(0, len(tris) - 1, eff_max_tris, dtype=np.int64)
                tris = tris[idx]
                pcols = getattr(parsed, "preview_face_rgb", None)
                if pcols is not None and len(pcols) == len(preview_tris):
                    fcols = np.asarray(pcols[idx], dtype=np.float32)
                else:
                    fcols = np.tile(np.array(default_rgb, dtype=np.float32), (len(tris), 1))
            else:
                pcols = getattr(parsed, "preview_face_rgb", None)
                if pcols is not None and len(pcols) == len(tris):
                    fcols = np.asarray(pcols, dtype=np.float32)
                else:
                    fcols = np.tile(np.array(default_rgb, dtype=np.float32), (len(tris), 1))
            if is_sampled_large:
                tris, fcols = _inflate_sampled_micro_surfels(tris, fcols, int(parsed.face_count or len(tris)))
            verts = tris.reshape(-1, 3)
            faces = np.arange(len(verts), dtype=np.int64).reshape(-1, 3)
            return verts, faces, fcols

    if parsed.scene is None or len(parsed.scene.geometry) == 0:
        return (
            np.empty((0, 3), dtype=np.float32),
            np.empty((0, 3), dtype=np.int64),
            np.empty((0, 3), dtype=np.float32),
        )

    verts, faces, fcols = _extract_scene_triangles(parsed.scene, default_rgb)
    if len(faces) > eff_max_tris:
        idx = np.linspace(0, len(faces) - 1, eff_max_tris, dtype=np.int64)
        faces = faces[idx]
        fcols = fcols[idx]
    if is_sampled_large and len(faces) > 0:
        tris_s = verts[faces]
        tris_s, fcols = _inflate_sampled_micro_surfels(tris_s, fcols, int(parsed.face_count or len(faces)))
        verts = tris_s.reshape(-1, 3)
        faces = np.arange(len(verts), dtype=np.int64).reshape(-1, 3)
    return verts, faces, fcols


def _render_triangles_view(
    verts: np.ndarray,
    faces: np.ndarray,
    fcols: np.ndarray,
    family: str,
    size: int,
    yaw_deg: float = 38.0,
    pitch_deg: float = 26.0,
    *,
    ss_factor: float = 2.0,
    transparent: bool = True,
    force_cpu: bool = False,
) -> Image.Image:
    """Rasterize pre-extracted triangles using Vulkan/wgpu PBR (with automatic CPU fallback)."""
    if len(faces) == 0:
        bg0 = _get_transparent_backdrop(size) if transparent else _get_studio_backdrop(size)
        return bg0

    if len(fcols) != len(faces):
        default_rgb = FAMILY_BASE_RGB.get(family, (140, 185, 240))
        fcols = np.tile(np.array(default_rgb, dtype=np.float32), (len(faces), 1))

    if not force_cpu:
        gpu_rgba = render_triangles_wgpu(
            verts,
            faces,
            fcols,
            size,
            yaw_deg=yaw_deg,
            pitch_deg=pitch_deg,
            config_path=_GPU_CONFIG_PATH,
        )
        if gpu_rgba is not None:
            if transparent:
                canvas = _get_transparent_backdrop(size)
                canvas.alpha_composite(gpu_rgba)
                return canvas
            canvas = _get_studio_backdrop(size).convert("RGBA")
            canvas.alpha_composite(gpu_rgba)
            return canvas.convert("RGB")

    # CPU fallback (headless CI without Vulkan or user-selected CPU mode)
    ss = max(size, int(round(size * ss_factor)))
    bg = _get_transparent_backdrop(ss) if transparent else _get_studio_backdrop(ss)
    if len(faces) > 24_000:
        idx = np.linspace(0, len(faces) - 1, 24_000, dtype=np.int64)
        faces = faces[idx]
        fcols = fcols[idx]

    u, v, depth = _project_iso(verts, ss, yaw_deg=yaw_deg, pitch_deg=pitch_deg)
    u3 = u[faces]
    v3 = v[faces]

    # Screen-space sub-pixel triangle culling before sorting & rasterizing
    area2 = np.abs((u3[:, 1] - u3[:, 0]) * (v3[:, 2] - v3[:, 0]) - (u3[:, 2] - u3[:, 0]) * (v3[:, 1] - v3[:, 0]))
    keep = area2 >= 0.35
    if np.any(keep):
        faces_k = faces[keep]
        fcols_k = fcols[keep]
        u3 = u3[keep]
        v3 = v3[keep]
    else:
        faces_k = faces
        fcols_k = fcols

    tri_pts_3d = verts[faces_k]
    v0 = tri_pts_3d[:, 0, :]
    e1 = tri_pts_3d[:, 1, :] - v0
    e2 = tri_pts_3d[:, 2, :] - v0
    nx = e1[:, 1] * e2[:, 2] - e1[:, 2] * e2[:, 1]
    ny = e1[:, 2] * e2[:, 0] - e1[:, 0] * e2[:, 2]
    nz = e1[:, 0] * e2[:, 1] - e1[:, 1] * e2[:, 0]
    inv_len = 1.0 / np.maximum(np.sqrt(nx * nx + ny * ny + nz * nz), 1e-8)
    nx *= inv_len
    ny *= inv_len
    nz *= inv_len

    # 3-point studio lighting in world space (two-sided absolute-safe shading)
    dot_key = nx * 0.52 - ny * 0.48 + nz * 0.71
    ndotl_key = np.abs(dot_key) * 0.75 + np.maximum(0.0, dot_key) * 0.25
    ndotl_fill = np.abs(-nx * 0.68 - ny * 0.25 + nz * 0.45)
    ndotl_rim = np.abs(nx * 0.10 + ny * 0.86 + nz * 0.50)

    # Normalized half_vec of key_dir + view_dir
    ndoth = np.abs(nx * 0.5831 - ny * 0.5993 + nz * 0.5485)
    spec = np.power(ndoth, 22.0) * (0.34 * 255.0)

    intensity = np.clip(0.24 + 0.68 * ndotl_key + 0.22 * ndotl_fill + 0.16 * ndotl_rim, 0.18, 1.25)
    shaded = np.clip(fcols_k * intensity[:, None] + spec[:, None], 0, 255).astype(np.uint8)

    tri_depth = depth[faces_k].mean(axis=1)
    order = np.argsort(tri_depth)[::-1]  # back-to-front painter's sort

    u_ord = u3[order]
    v_ord = v3[order]
    coords_flat = np.empty((len(order), 6), dtype=np.float32)
    coords_flat[:, 0] = u_ord[:, 0]
    coords_flat[:, 1] = v_ord[:, 0]
    coords_flat[:, 2] = u_ord[:, 1]
    coords_flat[:, 3] = v_ord[:, 1]
    coords_flat[:, 4] = u_ord[:, 2]
    coords_flat[:, 5] = v_ord[:, 2]

    draw_poly = ImageDraw.Draw(bg).polygon
    if transparent:
        for pts6, rgb in zip(coords_flat.tolist(), shaded[order].tolist(), strict=False):
            draw_poly(pts6, fill=(rgb[0], rgb[1], rgb[2], 255))
    else:
        for pts6, rgb in zip(coords_flat.tolist(), shaded[order].tolist(), strict=False):
            draw_poly(pts6, fill=tuple(rgb))

    return bg.resize((size, size), Image.Resampling.BILINEAR)


def _render_mesh_studio(
    parsed: ParsedModel,
    size: int,
    yaw_deg: float = 38.0,
    pitch_deg: float = 26.0,
    *,
    max_tris: int = 160_000,
    ss_factor: float = 2.0,
    transparent: bool = True,
) -> Image.Image:
    verts, faces, fcols = _prepare_scene_triangles(parsed, max_tris=max_tris)
    if len(faces) == 0:
        return _render_vector_card(parsed, size, transparent=transparent)
    return _render_triangles_view(
        verts,
        faces,
        fcols,
        parsed.family,
        size,
        yaw_deg=yaw_deg,
        pitch_deg=pitch_deg,
        ss_factor=ss_factor,
        transparent=transparent,
    )


def _render_point_cloud_studio(
    parsed: ParsedModel,
    size: int,
    yaw_deg: float = 38.0,
    pitch_deg: float = 26.0,
    *,
    transparent: bool = True,
) -> Image.Image:
    ss = size * 2
    bg = _get_transparent_backdrop(ss) if transparent else _get_studio_backdrop(ss)
    pc = parsed.point_cloud
    if pc is None or len(pc["positions"]) == 0:
        return _render_vector_card(parsed, size, transparent=transparent)

    pts = np.asarray(pc["positions"], dtype=np.float32)
    cols = pc.get("colors")
    if len(pts) > 20_000:
        idx = np.linspace(0, len(pts) - 1, 20_000, dtype=np.int64)
        pts = pts[idx]
        if cols is not None:
            cols = np.asarray(cols, dtype=np.uint8)[idx]

    if cols is None:
        z = pts[:, 2]
        zn = (z - z.min()) / max(float(z.max() - z.min()), 1e-4)
        r = np.clip((1.0 - zn) * 56 + zn * 245, 0, 255).astype(np.uint8)
        g = np.clip((1.0 - zn) * 189 + zn * 158, 0, 255).astype(np.uint8)
        b = np.clip((1.0 - zn) * 248 + zn * 66, 0, 255).astype(np.uint8)
        cols = np.stack([r, g, b], axis=1)

    u, v, depth = _project_iso(pts, ss, yaw_deg=yaw_deg, pitch_deg=pitch_deg)
    order = np.argsort(depth)[::-1]
    draw = ImageDraw.Draw(bg)
    rad = max(2, ss // 260)
    for i in order:
        px_u, px_v = float(u[i]), float(v[i])
        if transparent:
            c = (int(cols[i, 0]), int(cols[i, 1]), int(cols[i, 2]), 255)
        else:
            c = (int(cols[i, 0]), int(cols[i, 1]), int(cols[i, 2]))
        draw.ellipse((px_u - rad, px_v - rad, px_u + rad, px_v + rad), fill=c)

    return bg.resize((size, size), Image.Resampling.LANCZOS)


def _render_embedded_composite(png_bytes: bytes, size: int, *, transparent: bool = True) -> Image.Image | None:
    try:
        emb = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    except Exception:
        return None
    bg = _get_transparent_backdrop(size) if transparent else _get_studio_backdrop(size).convert("RGBA")
    pad = int(size * 0.12)
    max_side = size - pad * 2
    emb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    ox = (size - emb.width) // 2
    oy = (size - emb.height) // 2
    bg.alpha_composite(emb, (ox, oy))
    return bg if transparent else bg.convert("RGB")


def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    h = hex_str.lstrip("#")
    if len(h) == 6:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    return (99, 102, 241)


def _render_vector_card(
    parsed: ParsedModel,
    size: int,
    *,
    transparent: bool = True,
    status_kind: str | None = None,
    lang: str = "fr",
) -> Image.Image:
    bg = _get_transparent_backdrop(size) if transparent else _get_studio_backdrop(size).convert("RGBA")
    spec = get_format_spec(parsed.ext)
    accent = _hex_to_rgb(spec.badge_color if spec else "#38bdf8")

    # Soft accent glow behind isometric wireframe emblem
    glow = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    gdraw = ImageDraw.Draw(glow)
    r_glow = int(size * 0.24)
    cx, cy = size // 2, int(size * 0.44)
    gdraw.ellipse((cx - r_glow, cy - r_glow, cx + r_glow, cy + r_glow), fill=(*accent, 55))
    glow = glow.filter(ImageFilter.GaussianBlur(radius=size * 0.08))
    bg.alpha_composite(glow)

    draw = ImageDraw.Draw(bg)
    # Isometric hexagon wireframe cube
    rad = int(size * 0.21)
    pts = []
    for k in range(6):
        ang = math.radians(60 * k - 30)
        pts.append((cx + rad * math.cos(ang), cy + rad * math.sin(ang)))
    draw.polygon(pts, fill=(24, 33, 48, 242), outline=(*accent, 240), width=max(2, size // 140))
    for k in (1, 3, 5):
        draw.line([(cx, cy), pts[k]], fill=(*accent, 200), width=max(2, size // 170))

    label = (spec.label if spec else parsed.ext.lstrip(".").upper()) or "3D"
    try:
        font_lg = ImageFont.truetype("segoeui.ttf", max(20, size // 11))
        font_sm = ImageFont.truetype("segoeui.ttf", max(13, size // 26))
    except Exception:
        font_lg = ImageFont.load_default()
        font_sm = ImageFont.load_default()

    if transparent:
        pill = (int(size * 0.14), int(size * 0.70), int(size * 0.86), int(size * 0.92))
        draw.rounded_rectangle(
            pill,
            radius=max(8, size // 32),
            fill=(24, 33, 48, 248),
            outline=(100, 116, 139, 255),
            width=max(2, size // 160),
        )

    is_en = str(lang or "fr").lower().startswith("en")
    if status_kind == "missing":
        sub = "File not found" if is_en else "Fichier introuvable"
    elif status_kind == "deferred":
        sub = "Preview pending" if is_en else "Aperçu en attente"
    elif status_kind == "unavailable":
        sub = "Preview unavailable" if is_en else "Aperçu indisponible"
    elif parsed.ext == ".scad":
        if parsed.extra_meta.get("parameters"):
            n_params = len(parsed.extra_meta["parameters"])
            sub = f"{n_params} OpenSCAD params" if is_en else f"{n_params} paramètres OpenSCAD"
        else:
            sub = "Parametric" if is_en else "Paramétrique"
    elif parsed.ext == ".pycad":
        sub = "Python CAD" if is_en else "CAO Python"
    elif parsed.family == "cad_brep":
        sub = "Native CAD Catalog" if is_en else "Catalogue CAO Natif"
    else:
        sub = "Preview unavailable" if is_en else "Aperçu indisponible"

    draw.text((cx, int(size * 0.77)), label, fill=(248, 250, 252, 255), anchor="mm", font=font_lg)
    draw.text((cx, int(size * 0.86)), sub, fill=(203, 213, 225, 255), anchor="mm", font=font_sm)
    return bg if transparent else bg.convert("RGB")


def generate_model_thumbnail(
    parsed: ParsedModel,
    out_png_path: Path,
    size: int = 512,
    prefer_embedded: bool = False,
    *,
    fast_save: bool = False,
    max_tris: int = 160_000,
) -> Path:
    """Render and save a crisp studio PNG or WebP thumbnail for any ParsedModel."""
    out_png_path.parent.mkdir(parents=True, exist_ok=True)
    img: Image.Image | None = None

    if prefer_embedded and parsed.embedded_thumb_png:
        img = _render_embedded_composite(parsed.embedded_thumb_png, size)

    has_preview_tris = getattr(parsed, "preview_tris", None) is not None and len(parsed.preview_tris) > 0
    if img is None and (has_preview_tris or (parsed.scene is not None and len(parsed.scene.geometry) > 0)):
        img = _render_mesh_studio(
            parsed,
            size,
            max_tris=max_tris,
            ss_factor=1.5 if fast_save else 2.0,
        )
    elif img is None and parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0:
        img = _render_point_cloud_studio(parsed, size)
    elif img is None and parsed.embedded_thumb_png:
        img = _render_embedded_composite(parsed.embedded_thumb_png, size)

    if img is None:
        img = _render_vector_card(parsed, size)

    if out_png_path.suffix.lower() == ".webp":
        img.save(out_png_path, format="WEBP", quality=84, method=1 if fast_save else 4)
    else:
        img.save(out_png_path, format="PNG", compress_level=1 if fast_save else 3)
    return out_png_path


def generate_hover_sprite_webp(
    parsed: ParsedModel,
    out_webp_path: Path,
    tile_size: int = 256,
) -> Path:
    """Render a 4x1 horizontal WebP hover-turntable sprite from a single triangle extraction pass."""
    out_webp_path.parent.mkdir(parents=True, exist_ok=True)
    yaws = (38.0, 128.0, 218.0, 308.0)
    pitch_deg = 24.0
    strip = Image.new("RGBA", (tile_size * len(yaws), tile_size), (0, 0, 0, 0))

    verts, faces, fcols = _prepare_scene_triangles(parsed)
    has_mesh = len(faces) > 0
    has_pc = parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0
    fallback_tile: Image.Image | None = None

    if not has_mesh and not has_pc:
        if parsed.embedded_thumb_png:
            fallback_tile = _render_embedded_composite(parsed.embedded_thumb_png, tile_size, transparent=True)
        if fallback_tile is None:
            fallback_tile = _render_vector_card(parsed, tile_size, transparent=True)

    for idx, yaw in enumerate(yaws):
        if has_mesh:
            tile = _render_triangles_view(
                verts,
                faces,
                fcols,
                parsed.family,
                tile_size,
                yaw_deg=yaw,
                pitch_deg=pitch_deg,
                transparent=True,
            )
        elif has_pc:
            tile = _render_point_cloud_studio(parsed, tile_size, yaw_deg=yaw, pitch_deg=pitch_deg, transparent=True)
        else:
            tile = fallback_tile  # type: ignore[assignment]
        strip.paste(tile, (idx * tile_size, 0), tile if tile.mode == "RGBA" else None)

    strip.save(out_webp_path, format="WEBP", quality=82, method=4)
    return out_webp_path


def render_multiview_sheet_png(parsed: ParsedModel, size: int = 512) -> bytes:
    """Render a 2x2 multi-angle studio PNG (Iso, Front, Top, Right) for Vision LLM shape recognition."""
    half = size // 2
    sheet = Image.new("RGB", (size, size), (10, 13, 20))
    angles = [(38.0, 26.0), (0.0, 4.0), (0.0, 88.0), (90.0, 4.0)]
    positions = [(0, 0), (half, 0), (0, half), (half, half)]

    verts, faces, fcols = _prepare_scene_triangles(parsed)
    has_mesh = len(faces) > 0
    has_pc = parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0
    fallback_tile: Image.Image | None = None if (has_mesh or has_pc) else _render_vector_card(parsed, half, transparent=False)

    for (yaw, pitch), (ox, oy) in zip(angles, positions):
        if has_mesh:
            tile = _render_triangles_view(
                verts,
                faces,
                fcols,
                parsed.family,
                half,
                yaw_deg=yaw,
                pitch_deg=pitch,
                transparent=False,
            )
        elif has_pc:
            tile = _render_point_cloud_studio(parsed, half, yaw_deg=yaw, pitch_deg=pitch, transparent=False)
        else:
            tile = fallback_tile  # type: ignore[assignment]
        sheet.paste(tile, (ox, oy))

    buf = io.BytesIO()
    sheet.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
