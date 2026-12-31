"""AI Studio Image Beautification, Antigravity CLI (Nano Banana Ultra) & Local GPU/Agent Enhancement for PolyVault 3D.

Supports:
  - Antigravity CLI (`agy -p`, built-in `image-generator` / Nano Banana) using the user's
    Google AI Ultra / Antigravity subscription with ZERO separate API key required (loopback-only).
  - Local GPU DirectML / CUDA / CPU enhancement (`FFDNet-Gray` ONNX + optional 2x Super-Resolution).
  - Local Diffusion Agent (`http://127.0.0.1:7860` Automatic1111 / SD-WebUI Forge `/sdapi/v1/img2img`,
    strictly loopback-only to prevent SSRF).
  - Google Gemini Image REST API (`gemini-2.5-flash-image` default, configurable model)
    via stdlib `urllib.request` with `x-goog-api-key` header.
"""

from __future__ import annotations

import base64
import io
import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from PIL import Image, ImageEnhance, ImageFilter

from backend.gpu_runtime import find_ffdnet_model_path, load_gpu_config, run_ffdnet_denoise_image

DEFAULT_GEMINI_IMAGE_MODEL = "gemini-2.5-flash-image"
DEFAULT_LOCAL_AGENT_URL = "http://127.0.0.1:7860"
DEFAULT_AGY_ORCHESTRATOR_MODEL = "gemini-4-hydrogen-low"

_IMG_PATH_RE = re.compile(r'([A-Za-z]:\\[^\s"\'<>|]+\.(?:png|jpg|jpeg|webp)|/[^\s"\'<>|]+\.(?:png|jpg|jpeg|webp))', re.IGNORECASE)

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


def find_agy_cli() -> str | None:
    """Locate Antigravity CLI (`agy` / `agy.exe`), including Windows WinGet install paths."""
    for name in ("agy", "agy.exe"):
        found = shutil.which(name)
        if found:
            return found

    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        winget_root = Path(local_app) / "Microsoft" / "WinGet" / "Packages"
        if winget_root.is_dir():
            for cand in sorted(winget_root.glob("Google.AntigravityCLI*/agy.exe")):
                if cand.is_file():
                    return str(cand)
        links = Path(local_app) / "Microsoft" / "WinGet" / "Links" / "agy.exe"
        if links.is_file():
            return str(links)
    return None


def _validate_loopback_url(raw_url: str) -> str:
    url = str(raw_url or DEFAULT_LOCAL_AGENT_URL).strip().rstrip("/")
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Local agent URL must use http:// or https://")
    host = (parsed.hostname or "").strip().lower()
    if host not in ("127.0.0.1", "localhost", "::1"):
        raise ValueError(
            f"Security guard: local agent URL must target loopback (127.0.0.1 / localhost), got '{host}'."
        )
    return url


def _load_raw_ai_json(ai_config_path: Path | None) -> dict[str, Any]:
    if ai_config_path and ai_config_path.is_file():
        try:
            raw = json.loads(ai_config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except Exception:
            pass
    return {}


def get_ai_studio_capabilities(
    ai_config_path: Path | None = None,
    gpu_config_path: Path | None = None,
) -> dict[str, Any]:
    agy_bin = find_agy_cli()
    raw = _load_raw_ai_json(ai_config_path)
    api_key, img_model = _resolve_gemini_image_credentials(ai_config_path)
    return {
        "agy_cli_available": agy_bin is not None,
        "agy_cli_path": agy_bin,
        "local_agent_url": str(raw.get("local_agent_url") or DEFAULT_LOCAL_AGENT_URL).strip(),
        "gemini_has_key": bool(api_key),
        "gemini_image_model": img_model,
        "ffdnet_available": find_ffdnet_model_path() is not None,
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

    raw = _load_raw_ai_json(ai_config_path)
    if raw:
        saved_img_model = str(raw.get("image_model") or "").strip()
        if saved_img_model:
            model = saved_img_model
        saved_img_key = str(raw.get("image_api_key") or "").strip()
        if saved_img_key:
            api_key = saved_img_key
        elif str(raw.get("provider") or "") == "gemini" and str(raw.get("api_key") or "").strip():
            api_key = str(raw["api_key"]).strip()

    if not api_key:
        api_key = os.environ.get("GEMINI_API_KEY", "").strip() or os.environ.get("GOOGLE_API_KEY", "").strip()

    if model_override and str(model_override).strip():
        model = str(model_override).strip()

    return api_key, model


def _call_agy_cli_image_edit(src_img: Image.Image, prompt: str, *, timeout_s: int = 120) -> Image.Image:
    """Invoke Antigravity CLI (`agy -p`) -> built-in `image-generator` (Nano Banana) in an isolated temp dir."""
    agy_bin = find_agy_cli()
    if not agy_bin:
        raise FileNotFoundError(
            "Antigravity CLI (agy) not found on this machine. Install Antigravity CLI and run `agy login`."
        )

    with tempfile.TemporaryDirectory(prefix="pv_agy_") as tmpdir:
        in_path = Path(tmpdir) / "input.png"
        out_path = Path(tmpdir) / "output.png"
        # Save clean pixel-only PNG (zero metadata)
        src_img.convert("RGB").save(in_path, format="PNG")

        agy_prompt = (
            f"Use the built-in `image-generator` subagent to edit the reference image at {in_path} "
            f"with these exact instructions: {prompt} "
            f"Save or copy the generated PNG image to {out_path}, and reply ONLY with the final absolute path."
        )
        cmd = [
            agy_bin,
            "-p",
            agy_prompt,
            "--model",
            DEFAULT_AGY_ORCHESTRATOR_MODEL,
            "--mode",
            "auto",
            "--dangerously-skip-permissions",
            "--disable-slash-commands",
            "--output-format",
            "json",
            "--print-timeout",
            f"{timeout_s}s",
        ]
        try:
            proc = subprocess.run(
                cmd,
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=timeout_s + 20,
                check=False,
            )
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Antigravity CLI (Nano Banana) timed out.") from exc

        if out_path.is_file() and out_path.stat().st_size > 64:
            im = Image.open(out_path)
            im.load()
            return im.copy()

        # Fallback: extract returned image path from JSON response text
        resp_text = ""
        try:
            parsed = json.loads((proc.stdout or "").strip())
            resp_text = str(parsed.get("response") or "")
        except Exception:
            resp_text = (proc.stdout or "") + "\n" + (proc.stderr or "")

        for m in _IMG_PATH_RE.finditer(resp_text):
            cand = Path(m.group(1))
            if cand != in_path and cand.is_file() and cand.stat().st_size > 64:
                im = Image.open(cand)
                im.load()
                return im.copy()

        err_snip = (proc.stderr or proc.stdout or "").strip()[:300]
        raise RuntimeError(
            f"Antigravity CLI did not produce an output image (exit={proc.returncode}): {err_snip}"
        )


def _call_local_agent_img2img(
    src_img: Image.Image,
    prompt: str,
    *,
    base_url: str = DEFAULT_LOCAL_AGENT_URL,
    timeout_s: float = 120.0,
) -> Image.Image:
    """Call a loopback local diffusion agent (Automatic1111 / SD-WebUI Forge `/sdapi/v1/img2img`)."""
    safe_base = _validate_loopback_url(base_url)
    buf = io.BytesIO()
    rgb = src_img.convert("RGB")
    rgb.save(buf, format="PNG")
    b64_in = base64.b64encode(buf.getvalue()).decode("ascii")

    w = max(256, min(1024, (rgb.width // 8) * 8 or 512))
    h = max(256, min(1024, (rgb.height // 8) * 8 or 512))
    payload = {
        "init_images": [b64_in],
        "prompt": prompt,
        "negative_prompt": "text, watermark, blurry, distorted geometry, lowres, artifacts",
        "denoising_strength": 0.42,
        "steps": 20,
        "cfg_scale": 6.5,
        "width": w,
        "height": h,
    }

    url = f"{safe_base}/sdapi/v1/img2img"
    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            body = json.loads(resp.read().decode("utf-8"))
    except urllib.error.URLError as exc:
        raise RuntimeError(
            f"Local Diffusion Agent unreachable at {url} ({exc.reason}). "
            "Start Automatic1111 / SD-WebUI Forge with --api on port 7860, or choose Antigravity CLI / GPU Local DirectML."
        ) from exc
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"Local Diffusion Agent HTTP {exc.code} at {url}") from exc

    images = body.get("images") or []
    if not images:
        raise RuntimeError("Local Diffusion Agent returned no images.")
    raw_out = base64.b64decode(images[0])
    out_im = Image.open(io.BytesIO(raw_out))
    out_im.load()
    return out_im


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
            "(or switch to Antigravity CLI to use your Google AI Ultra subscription with 0 API key)."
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
    mode: str = "agy_cli",
    preset: str = "packshot_pla",
    custom_prompt: str = "",
    sigma: float = 12.0,
    ai_config_path: Path | None = None,
    gpu_config_path: Path | None = None,
    model_override: str | None = None,
    local_agent_url: str | None = None,
) -> dict[str, Any]:
    """Run Antigravity CLI (Nano Banana), Local DirectML GPU (1x/2x), Local Diffusion Agent, or Gemini REST."""
    t0 = time.perf_counter()
    src_img = decode_data_url_image(image_data)
    if max(src_img.width, src_img.height) > 1280:
        src_img = src_img.copy()
        src_img.thumbnail((1280, 1280), Image.Resampling.LANCZOS)

    req_mode = str(mode or "agy_cli").strip().lower()
    pinfo = STUDIO_PRESETS.get(preset, STUDIO_PRESETS["packshot_pla"])
    prompt = pinfo["prompt"]
    extra = str(custom_prompt or "").strip()
    if extra:
        prompt = f"{prompt} Additional style guidance: {extra[:300]}"

    if req_mode in ("local_gpu", "local_gpu_2x"):
        gpu_cfg = load_gpu_config(gpu_config_path)
        device_label = "CPU Pillow Studio"
        engine = "local_studio_polish"
        out_img = src_img.convert("RGB")

        if find_ffdnet_model_path() is not None:
            out_img, fmeta = run_ffdnet_denoise_image(out_img, sigma=sigma, config=gpu_cfg)
            device_label = str(fmeta.get("device_label") or fmeta.get("provider") or "DirectML GPU")
            engine = f"local_ffdnet ({fmeta.get('provider', 'CPU')})"

        if req_mode == "local_gpu_2x":
            new_w = min(2048, out_img.width * 2)
            new_h = min(2048, out_img.height * 2)
            out_img = out_img.resize((new_w, new_h), Image.Resampling.LANCZOS)
            out_img = out_img.filter(ImageFilter.UnsharpMask(radius=1.4, percent=115, threshold=2))
            model_label = "FFDNet-Gray + 2x Super-Res" if "ffdnet" in engine else "2x Super-Res Polish"
        else:
            out_img = out_img.filter(ImageFilter.UnsharpMask(radius=1.2, percent=95, threshold=2))
            model_label = "FFDNet-Gray + Studio Polish" if "ffdnet" in engine else "Studio Polish"

        out_img = ImageEnhance.Contrast(out_img).enhance(1.06)
        out_img = ImageEnhance.Color(out_img).enhance(1.05)

        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "engine": engine,
            "model_used": model_label,
            "device_used": device_label,
            "preset": preset,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": False,
        }

    if req_mode == "agy_cli":
        out_img = _call_agy_cli_image_edit(src_img, prompt)
        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "engine": "agy_cli_nano_banana",
            "model_used": "Antigravity CLI (Nano Banana)",
            "device_used": "Google AI Ultra (CLI)",
            "preset": preset,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": True,
        }

    if req_mode == "local_agent":
        raw = _load_raw_ai_json(ai_config_path)
        target_url = str(local_agent_url or raw.get("local_agent_url") or DEFAULT_LOCAL_AGENT_URL).strip()
        out_img = _call_local_agent_img2img(src_img, prompt, base_url=target_url)
        return {
            "image_data": encode_image_data_url(out_img, "PNG"),
            "engine": "local_diffusion_agent",
            "model_used": "Local Diffusion Agent (Img2Img)",
            "device_used": target_url,
            "preset": preset,
            "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 1),
            "illustrative_only": True,
        }

    # Cloud opt-in: Google Gemini Image REST API
    api_key, model = _resolve_gemini_image_credentials(ai_config_path, model_override=model_override)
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
