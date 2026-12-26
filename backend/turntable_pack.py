"""Product Visual Pack & 360-degree animated WebP Turntable exporter."""

from __future__ import annotations

import json
import re
import zipfile
from pathlib import Path
from typing import Any

from PIL import Image

from backend.parsers import ParsedModel
from backend.thumbnails import (
    _prepare_scene_triangles,
    _render_embedded_composite,
    _render_point_cloud_studio,
    _render_triangles_view,
    _render_vector_card,
)


def _sanitize_stem(filename: str) -> str:
    stem = Path(filename).stem
    safe = re.sub(r"[^A-Za-z0-9_-]+", "_", stem).strip("_")
    return safe or "model"


def _build_product_spec(parsed: ParsedModel, model_record: dict[str, Any]) -> dict[str, Any]:
    filename = str(model_record.get("filename") or model_record.get("name") or f"model{parsed.ext}")
    ext = str(model_record.get("ext") or parsed.ext)

    dim_x = float(parsed.dim_x if parsed.dim_x else model_record.get("dim_x", 0.0) or 0.0)
    dim_y = float(parsed.dim_y if parsed.dim_y else model_record.get("dim_y", 0.0) or 0.0)
    dim_z = float(parsed.dim_z if parsed.dim_z else model_record.get("dim_z", 0.0) or 0.0)

    volume_cm3 = float(parsed.volume_cm3 if parsed.volume_cm3 else model_record.get("volume_cm3", 0.0) or 0.0)
    area_cm2 = float(parsed.area_cm2 if parsed.area_cm2 else model_record.get("area_cm2", 0.0) or 0.0)
    face_count = int(parsed.face_count if parsed.face_count else model_record.get("face_count", 0) or 0)
    is_watertight = bool(
        parsed.is_watertight if parsed.face_count else model_record.get("is_watertight", False)
    )

    return {
        "filename": filename,
        "ext": ext,
        "dimensions_mm": [round(dim_x, 3), round(dim_y, 3), round(dim_z, 3)],
        "volume_cm3": round(volume_cm3, 3),
        "area_cm2": round(area_cm2, 3),
        "face_count": face_count,
        "is_watertight": is_watertight,
    }


def export_product_visual_pack(
    parsed: ParsedModel,
    model_record: dict[str, Any],
    out_dir: Path,
    *,
    frames: int = 24,
    size: int = 640,
) -> dict[str, Any]:
    """Generate a complete product visual pack (hero, quad views, 360 WebP turntable, spec JSON, ZIP)."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    frame_count = max(1, int(frames))
    render_size = max(64, int(size))

    verts, faces, fcols = _prepare_scene_triangles(parsed)
    has_mesh = len(faces) > 0
    has_pc = parsed.point_cloud is not None and len(parsed.point_cloud["positions"]) > 0
    fallback_cache: dict[int, Image.Image] = {}

    def _render_view(tile_size: int, yaw_deg: float, pitch_deg: float) -> Image.Image:
        if has_mesh:
            return _render_triangles_view(
                verts,
                faces,
                fcols,
                parsed.family,
                tile_size,
                yaw_deg=yaw_deg,
                pitch_deg=pitch_deg,
            )
        if has_pc:
            return _render_point_cloud_studio(parsed, tile_size, yaw_deg=yaw_deg, pitch_deg=pitch_deg)
        if tile_size not in fallback_cache:
            img: Image.Image | None = None
            if parsed.embedded_thumb_png:
                img = _render_embedded_composite(parsed.embedded_thumb_png, tile_size)
            if img is None:
                img = _render_vector_card(parsed, tile_size)
            fallback_cache[tile_size] = img
        return fallback_cache[tile_size].copy()

    # 1. Hero isometric renders (WebP + PNG)
    hero_img = _render_view(render_size, yaw_deg=38.0, pitch_deg=26.0)
    hero_webp_path = out_dir / "hero_iso.webp"
    hero_png_path = out_dir / "hero_iso.png"
    hero_img.save(hero_webp_path, format="WEBP", quality=84, method=4)
    hero_img.save(hero_png_path, format="PNG", optimize=True)

    # 2. Quad 2x2 studio sheet (WebP)
    half = render_size // 2
    quad_sheet = Image.new("RGB", (half * 2, half * 2), (10, 13, 20))
    quad_angles = [(38.0, 26.0), (0.0, 4.0), (0.0, 88.0), (90.0, 4.0)]
    quad_positions = [(0, 0), (half, 0), (0, half), (half, half)]
    for (yaw, pitch), (ox, oy) in zip(quad_angles, quad_positions):
        quad_sheet.paste(_render_view(half, yaw_deg=yaw, pitch_deg=pitch), (ox, oy))
    quad_path = out_dir / "quad_views.webp"
    quad_sheet.save(quad_path, format="WEBP", quality=84, method=4)

    # 3. 360-degree animated WebP turntable
    turntable_frames: list[Image.Image] = []
    for i in range(frame_count):
        yaw = (38.0 + (360.0 * i / frame_count)) % 360.0
        turntable_frames.append(_render_view(render_size, yaw_deg=yaw, pitch_deg=24.0))

    turntable_path = out_dir / "turntable_360.webp"
    turntable_frames[0].save(
        turntable_path,
        format="WEBP",
        save_all=True,
        append_images=turntable_frames[1:],
        duration=75,
        loop=0,
        quality=82,
    )

    # 4. Clean non-private product specification JSON
    spec = _build_product_spec(parsed, model_record)
    spec_path = out_dir / "product_spec.json"
    spec_path.write_text(json.dumps(spec, indent=2), encoding="utf-8")

    # 5. Package all 5 files into ZIP archive
    safe_stem = _sanitize_stem(spec["filename"])
    zip_path = out_dir / f"{safe_stem}_visual_pack.zip"
    pack_files = [
        hero_webp_path,
        hero_png_path,
        quad_path,
        turntable_path,
        spec_path,
    ]
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for file_path in pack_files:
            zf.write(file_path, arcname=file_path.name)

    return {
        "ok": True,
        "zip_path": str(zip_path),
        "turntable_path": str(turntable_path),
        "hero_path": str(hero_webp_path),
        "quad_path": str(quad_path),
        "frames": frame_count,
        "output_dir": str(out_dir),
    }
