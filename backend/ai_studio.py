"""AI Studio Image Beautification & Local DirectML Enhancement for PolyVault 3D.

Supports:
  - Google Gemini Image REST API (`gemini-2.5-flash-image` default, configurable model)
    via stdlib `urllib.request` with `x-goog-api-key` header (zero extra SDK bloat,
    key never placed in URL query strings).
  - Local GPU DirectML / CUDA / CPU enhancement (`FFDNet-Gray` ONNX + studio micro-contrast).
"""

from __future__ import annotations

import base64
import io
import json
import os
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from PIL import Image, ImageEnhance, ImageFilter

from backend.gpu_runtime import find_ffdnet_model_path, load_gpu_config, run_ffdnet_denoise_image

DEFAULT_GEMINI_IMAGE_MODEL = "gemini-2.5-flash-image"

STUDIO_PRESETS: dict[str, dict[str, str]] = {
    "packshot_pla": {
        "label_en": "3D Printed PLA Packshot (Matte Studio)",
        "label_fr": "Packshot PLA Imprimé 3D (Studio Mat)",
        "prompt": (
            "Transform this 3D model render into a photorealistic product studio photograph of a "
            "freshly 3D-printed matte PLA physical prototype resting on a clean minimalist architectural "
            "slate surface. Preserve the exact 3D shape, silhouette, proportions, holes, and camera angle "
            "strictly. Add subtle realistic FDM matte filament texture, soft studio softbox key light, "
            "gentle contact shadows, and crisp depth of field. No text, no watermarks."
        ),
    },
    "resin_pro": {
        "label_en": "SLA Engineering Resin Prototype",
        "label_fr": "Prototype Résine SLA Haute Précision",
        "prompt": (
            "Transform this 3D model render into a photorealistic macro studio photograph of an ultra-smooth "
            "SLA engineering resin prototype with subtle satin clearcoat reflections on a neutral studio cyclorama. "
            "Preserve the exact 3D geometry, silhouette, and camera angle strictly. Soft studio rim lighting, "
            "realistic shadows, crisp sharp focus. No text, no watermarks."
        ),
    },
    "cnc_metal": {
        "label_en": "CNC Machined Aluminum / Titanium",
        "label_fr": "Aluminium / Titane Usiné CNC",
        "prompt": (
            "Transform this 3D model render into an industrial product photograph of a precision CNC-machined "
            "bead-blasted anodized aluminum and titanium part. Preserve the exact 3D geometry, edges, cutouts, "
            "and camera angle strictly. Add realistic metallic specular highlights, subtle brushed reflections, "
            "and soft studio lighting on a dark graphite surface. No text, no watermarks."
        ),
    },
    "showcase_hero": {
        "label_en": "Dark Obsidian Showcase Hero",
        "label_fr": "Rendu Hero Studio Obsidienne",
        "prompt": (
            "Transform this 3D model render into a dramatic high-end portfolio hero render on a sleek dark "
            "obsidian studio plinth with subtle cyan and warm rim lights highlighting every chamfer and curve. "
            "Preserve the exact 3D geometry and camera angle strictly. Photorealistic global illumination, "
            "soft ambient occlusion, ultra-clean studio quality. No text, no watermarks."
        ),
    },
}


def decode_data_url_image(image_data: str) -> Image.Image:
    raw = str(image_data or "").strip()
    if "," in raw and raw.lower().startswith("data:image/"):
        raw = raw.split(",", 1)[1]
    blob = base64.b64decode(raw, validate=False)
    img = Image.open(io.BytesIO(blob))
    img.load()
    return img


def encode_image_data_url(img: Image.Image, fmt: str = "PNG") -> str:
    buf = io.BytesIO()
    save_img = img if fmt.upper() == "PNG" else img.convert("RGB")
    save_img.save(buf, format=fmt.upper())
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    mime = "image/png" if fmt.upper() == "PNG" else "image/jpeg"
    return f"data:{mime};base64,{b64}"


def _resolve_gemini_image_credentials(
    ai_config_path: Path | None,
    *,
    model_override: str | None = None,
) -> tuple[str, str]:
    api_key = ""
    model = DEFAULT_GEMINI_IMAGE_MODEL

    if ai_config_path and ai_config_path.is_file():
        try:
            raw = json.loads(ai_config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                saved_img_model = str(raw.get("image_model") or "").strip()
                if saved_img_model:
                    model = saved_img_model
                saved_img_key = str(raw.get("image_api_key") or "").strip()
                if saved_img_key:
                    api_key = saved_img_key
                elif str(raw.get("provider") or "") == "gemini" and str(raw.get("api_key") or "").strip():
                    api_key = str(raw["api_key"]).strip()
        except Exception:
            pass

    if not api_key:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()

    if model_override and str(model_override).strip():
        model = str(model_override).strip()

    return api_key, model


def _call_gemini_image_rest(
    png_bytes: bytes,
    prompt: str,
    *,
    api_key: str,
    model: str = DEFAULT_GEMINI_IMAGE_MODEL,
    timeout_s: float = 90.0,
) -> tuple[bytes, str]:
    if not api_key:
        raise ValueError(
            "Missing Gemini API key. Configure your Gemini API key in AI Settings "
            "(or set GEMINI_API_KEY)."
        )

    safe_model = model.strip().lstrip("models/")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{safe_model}:generateContent"
    payload = {
        "contents": [
            {
                "parts": [
                    {"text": prompt},
                    {
                        "inline_data": {
                            "mime_type": "image/png",
                            "data": base64.b64encode(png_bytes).decode("ascii"),
                        }
                    },
                ]
            }
        ],
        "generationConfig": {
            "responseModalities": ["IMAGE", "TEXT"],
        },
    }

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-goog-api-key": api_key,
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        err_text = ""
        try:
            err_text = exc.read().decode("utf-8", errors="replace")[:400]
        except Exception:
            pass
        if exc.code == 429:
            raise RuntimeError(f"Gemini Image quota / rate limit reached (HTTP 429): {err_text}") from exc
        if exc.code in (401, 403):
            raise RuntimeError(f"Gemini Image authentication error (HTTP {exc.code}): {err_text}") from exc
        if exc.code == 404:
            raise RuntimeError(
                f"Gemini Image model '{safe_model}' not found (HTTP 404). Try 'gemini-2.5-flash-image'. {err_text}"
            ) from exc
        raise RuntimeError(f"Gemini Image API error (HTTP {exc.code}): {err_text}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Gemini Image network error: {exc.reason}") from exc

    candidates = body.get("candidates") or []
    for cand in candidates:
        content = cand.get("content") or {}
        for part in content.get("parts") or []:
            inline = part.get("inlineData") or part.get("inline_data")
            if isinstance(inline, dict) and inline.get("data"):
                mime = str(inline.get("mimeType") or inline.get("mime_type") or "image/png")
                if mime.startswith("image/"):
                    return base64.b64decode(inline["data"]), mime

    finish_reason = candidates[0].get("finishReason") if candidates else "NO_CANDIDATES"
    raise RuntimeError(f"Gemini Image returned no image payload (finishReason={finish_reason}).")


def enhance_studio_image(
    image_data: str,
    *,
    mode: str = "gemini",
    preset: str = "packshot_pla",
    custom_prompt: str = "",
    sigma: float = 12.0,
    ai_config_path: Path | None = None,
    gpu_config_path: Path | None = None,
    model_override: str | None = None,
) -> dict[str, Any]:
    """Run either Gemini Image studio beautification or Local DirectML GPU polish."""
    t0 = time.perf_counter()
    src_img = decode_data_url_image(image_data)
    # Cap input dimension to 1280px for crisp fast inference
    if max(src_img.width, src_img.height) > 1280:
        src_img = src_img.copy()
        src_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)

    req_mode = str(mode or "gemini").strip().lower()
    if req_mode == "local_gpu":
        gpu_cfg = load_gpu_config(gpu_config_path)
        device_label = "CPU Pillow Studio"
        engine = "local_studio_polish"
        out_img = src_img.convert("RGB")

        if find_ffdnet_model_path() is not None:
            out_img, fmeta = run_ffdnet_denoise_image(out_img, sigma=sigma, config=gpu_cfg)
            device_label = str(fmeta.get("device_label") or fmeta.get("provider") or "DirectML GPU")
            engine = f"local_ffdnet ({fmeta.get('provider', 'CPU')})"

        # Crisp studio micro-contrast & subtle unsharp mask polish
        out_img = ImageEnhance.Contrast(out_img).enhance(1.06)
        out_img = ImageEnhance.Color(out_img).enhance(1.05)
        out_img = out_img.filter(ImageFilter.UnsharpMask(radius=1.2, percent=95, threshold=2))

        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "engine": engine,
            "model_used": "FFDNet-Gray + Studio Polish" if "ffdnet" in engine else "Studio Polish",
            "device_used": device_label,
            "preset": preset,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": False,
        }

    # Cloud opt-in: Google Gemini Image
    api_key, model = _resolve_gemini_image_credentials(ai_config_path, model_override=model_override)
    pinfo = STUDIO_PRESETS.get(preset, STUDIO_PRESETS["packshot_pla"])
    prompt = pinfo["prompt"]
    extra = str(custom_prompt or "").strip()
    if extra:
        prompt = f"{prompt} Additional style guidance: {extra[:300]}"

    buf = io.BytesIO()
    src_img.convert("RGBA").save(buf, format="PNG")
    out_bytes, out_mime = _call_gemini_image_rest(
        buf.getvalue(),
        prompt,
        api_key=api_key,
        model=model,
    )
    b64 = base64.b64encode(out_bytes).decode("ascii")
    return {
        "image_data": f"data:{out_mime};base64,{b64}",
        "engine": "gemini_image",
        "model_used": model,
        "device_used": "Google Gemini Cloud",
        "preset": preset,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
        "illustrative_only": True,
    }
