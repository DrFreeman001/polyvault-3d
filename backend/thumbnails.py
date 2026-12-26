"""Headless 2x-supersampled studio 3D thumbnail renderer using NumPy + Pillow."""

from __future__ import annotations

import io
import math
from pathlib import Path

import numpy as np
import trimesh
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from backend.formats import get_format_spec
from backend.parsers import ParsedModel

FAMILY_BASE_RGB: dict[str, tuple[int, int, int]] = {
    "cad_brep": (218, 178, 92),        # Warm anodized gold/titanium
    "compression_web": (72, 206, 158), # Emerald studio
    "maker_mesh": (98, 174, 246),      # Sky steel
    "dcc_game": (192, 134, 250),       # Violet ceramic
    "point_cloud": (64, 212, 204),     # Aqua LiDAR
    "radiology_dicom": (56, 189, 248), # Clinical cyan CBCT/CT
}

_BACKDROP_CACHE: dict[int, Image.Image] = {}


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


def _prepare_scene_triangles(
    parsed: ParsedModel,
    max_tris: int = 24_000,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Extract and stride-subsample scene triangles once for single- or multi-angle rendering."""
    if parsed.scene is None or len(parsed.scene.geometry) == 0:
        return (
            np.empty((0, 3), dtype=np.float32),
            np.empty((0, 3), dtype=np.int64),
            np.empty((0, 3), dtype=np.float32),
        )

    default_rgb = FAMILY_BASE_RGB.get(parsed.family, (140, 185, 240))
    verts, faces, fcols = _extract_scene_triangles(parsed.scene, default_rgb)
    if len(faces) > max_tris:
        idx = np.linspace(0, len(faces) - 1, max_tris, dtype=np.int64)
        faces = faces[idx]
        fcols = fcols[idx]
    return verts, faces, fcols


def _render_triangles_view(
    verts: np.ndarray,
    faces: np.ndarray,
    fcols: np.ndarray,
    family: str,
    size: int,
    yaw_deg: float = 38.0,
    pitch_deg: float = 26.0,
) -> Image.Image:
    """Rasterize pre-extracted triangles from a given yaw/pitch onto a 2x-supersampled studio backdrop."""
    ss = size * 2
    bg = _get_studio_backdrop(ss)
    if len(faces) == 0:
        return bg.resize((size, size), Image.Resampling.LANCZOS)

    if len(fcols) != len(faces):
        default_rgb = FAMILY_BASE_RGB.get(family, (140, 185, 240))
        fcols = np.tile(np.array(default_rgb, dtype=np.float32), (len(faces), 1))

    u, v, depth = _project_iso(verts, ss, yaw_deg=yaw_deg, pitch_deg=pitch_deg)
    tri_pts_3d = verts[faces]
    v0 = tri_pts_3d[:, 0, :]
    e1 = tri_pts_3d[:, 1, :] - v0
    e2 = tri_pts_3d[:, 2, :] - v0
    normals = np.cross(e1, e2)
    norms = np.linalg.norm(normals, axis=1, keepdims=True)
    normals = normals / np.maximum(norms, 1e-8)

    # 3-point studio lighting in world space
    key_dir = np.array([0.52, -0.48, 0.71], dtype=np.float32)
    fill_dir = np.array([-0.68, -0.25, 0.45], dtype=np.float32)
    rim_dir = np.array([0.10, 0.86, 0.50], dtype=np.float32)
    view_dir = np.array([0.55, -0.62, 0.44], dtype=np.float32)
    view_dir /= np.linalg.norm(view_dir)

    # Two-sided absolute-safe lighting so open/flipped shells stay well lit
    ndotl_key = np.maximum(0.0, np.abs(normals @ key_dir) * 0.75 + np.maximum(0.0, normals @ key_dir) * 0.25)
    ndotl_fill = np.maximum(0.0, np.abs(normals @ fill_dir))
    ndotl_rim = np.maximum(0.0, np.abs(normals @ rim_dir))

    half_vec = key_dir + view_dir
    half_vec /= np.linalg.norm(half_vec)
    spec = np.power(np.maximum(0.0, np.abs(normals @ half_vec)), 22.0) * 0.34

    ambient = 0.24
    intensity = np.clip(ambient + 0.68 * ndotl_key + 0.22 * ndotl_fill + 0.16 * ndotl_rim, 0.18, 1.25)
    shaded = fcols * intensity[:, None] + (spec[:, None] * 255.0)
    shaded = np.clip(shaded, 0, 255).astype(np.uint8)

    tri_depth = depth[faces].mean(axis=1)
    order = np.argsort(tri_depth)[::-1]  # back-to-front painter's sort

    draw = ImageDraw.Draw(bg)
    u_arr = u[faces[order]]
    v_arr = v[faces[order]]
    c_arr = shaded[order]

    for i in range(len(order)):
        poly = [
            (float(u_arr[i, 0]), float(v_arr[i, 0])),
            (float(u_arr[i, 1]), float(v_arr[i, 1])),
            (float(u_arr[i, 2]), float(v_arr[i, 2])),
        ]
        col = (int(c_arr[i, 0]), int(c_arr[i, 1]), int(c_arr[i, 2]))
        draw.polygon(poly, fill=col)

    return bg.resize((size, size), Image.Resampling.LANCZOS)


def _render_mesh_studio(parsed: ParsedModel, size: int, yaw_deg: float = 38.0, pitch_deg: float = 26.0) -> Image.Image:
    verts, faces, fcols = _prepare_scene_triangles(parsed)
    if len(faces) == 0:
        return _render_vector_card(parsed, size)
    return _render_triangles_view(verts, faces, fcols, parsed.family, size, yaw_deg=yaw_deg, pitch_deg=pitch_deg)


def _render_point_cloud_studio(
    parsed: ParsedModel,
    size: int,
    yaw_deg: float = 38.0,
    pitch_deg: float = 26.0,
) -> Image.Image:
    ss = size * 2
    bg = _get_studio_backdrop(ss)
    pc = parsed.point_cloud
    if pc is None or len(pc["positions"]) == 0:
        return _render_vector_card(parsed, size)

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
        c = (int(cols[i, 0]), int(cols[i, 1]), int(cols[i, 2]))
        draw.ellipse((px_u - rad, px_v - rad, px_u + rad, px_v + rad), fill=c)

    return bg.resize((size, size), Image.Resampling.LANCZOS)


def _render_embedded_composite(png_bytes: bytes, size: int) -> Image.Image | None:
    try:
        emb = Image.open(io.BytesIO(png_bytes)).convert("RGBA")
    except Exception:
        return None
    bg = _get_studio_backdrop(size).convert("RGBA")
    pad = int(size * 0.12)
    max_side = size - pad * 2
    emb.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    ox = (size - emb.width) // 2
    oy = (size - emb.height) // 2
    bg.alpha_composite(emb, (ox, oy))
    return bg.convert("RGB")


def _hex_to_rgb(hex_str: str) -> tuple[int, int, int]:
    h = hex_str.lstrip("#")
    if len(h) == 6:
        return (int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16))
    return (99, 102, 241)


def _render_vector_card(parsed: ParsedModel, size: int) -> Image.Image:
    bg = _get_studio_backdrop(size).convert("RGBA")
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
    draw.polygon(pts, fill=(22, 29, 44, 190), outline=(*accent, 235), width=max(2, size // 140))
    for k in (1, 3, 5):
        draw.line([(cx, cy), pts[k]], fill=(*accent, 190), width=max(2, size // 170))

    label = (spec.label if spec else parsed.ext.lstrip(".").upper()) or "3D"
    try:
        font_lg = ImageFont.truetype("segoeui.ttf", max(20, size // 11))
        font_sm = ImageFont.truetype("segoeui.ttf", max(13, size // 26))
    except Exception:
        font_lg = ImageFont.load_default()
        font_sm = ImageFont.load_default()

    draw.text((cx, int(size * 0.77)), label, fill=(241, 245, 249, 255), anchor="mm", font=font_lg)
    sub = "Paramétrique" if parsed.ext == ".scad" else "Catalogue CAO Natif"
    if parsed.ext == ".scad" and parsed.extra_meta.get("parameters"):
        sub = f"{len(parsed.extra_meta['parameters'])} paramètres OpenSCAD"
    draw.text((cx, int(size * 0.86)), sub, fill=(148, 163, 184, 240), anchor="mm", font=font_sm)
    return bg.convert("RGB")


def generate_model_thumbnail(
    parsed: ParsedModel,
    out_png_path: Path,
    size: int = 512,
    prefer_embedded: bool = False,
) -> Path:
    """Render and save a crisp studio PNG or WebP thumbnail for any ParsedModel."""
    out_png_path.parent.mkdir(parents=True, exist_ok=True)
    img: Image.Image | None = None

    if prefer_embedded and parsed.embedded_thumb_png:
        img = _render_embedded_composite(parsed.embedded_thumb_png, size)

    if img is None and parsed.scene is not None and len(parsed.scene.geometry) > 0:
        img = _render_mesh_studio(parsed, size)
    elif img is None and parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0:
        img = _render_point_cloud_studio(parsed, size)
    elif img is None and parsed.embedded_thumb_png:
        img = _render_embedded_composite(parsed.embedded_thumb_png, size)

    if img is None:
        img = _render_vector_card(parsed, size)

    if out_png_path.suffix.lower() == ".webp":
        img.save(out_png_path, format="WEBP", quality=84, method=4)
    else:
        img.save(out_png_path, format="PNG", optimize=True)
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
    strip = Image.new("RGB", (tile_size * len(yaws), tile_size), (10, 13, 20))

    verts, faces, fcols = _prepare_scene_triangles(parsed)
    has_mesh = len(faces) > 0
    has_pc = parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0
    fallback_tile: Image.Image | None = None

    if not has_mesh and not has_pc:
        if parsed.embedded_thumb_png:
            fallback_tile = _render_embedded_composite(parsed.embedded_thumb_png, tile_size)
        if fallback_tile is None:
            fallback_tile = _render_vector_card(parsed, tile_size)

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
            )
        elif has_pc:
            tile = _render_point_cloud_studio(parsed, tile_size, yaw_deg=yaw, pitch_deg=pitch_deg)
        else:
            tile = fallback_tile  # type: ignore[assignment]
        strip.paste(tile, (idx * tile_size, 0))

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
    fallback_tile: Image.Image | None = None if (has_mesh or has_pc) else _render_vector_card(parsed, half)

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
            )
        elif has_pc:
            tile = _render_point_cloud_studio(parsed, half, yaw_deg=yaw, pitch_deg=pitch)
        else:
            tile = fallback_tile  # type: ignore[assignment]
        sheet.paste(tile, (ox, oy))

    buf = io.BytesIO()
    sheet.save(buf, format="PNG", optimize=True)
    return buf.getvalue()
