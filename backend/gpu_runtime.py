"""Multi-vendor GPU Runtime & Local Neural DirectML/CUDA Acceleration Core.

Supports:
  - Vulkan 1.4 / D3D12 headless rendering via `wgpu` (Discrete GPU priority:
    NVIDIA RTX / Intel Arc / AMD RX -> Integrated GPU: AMD Radeon / Intel UHD -> CPU).
  - Local ONNX neural inference via `onnxruntime` with automatic priority chain:
    CUDA (auto-activates when NVIDIA + onnxruntime-gpu is present) ->
    DirectML (Windows DX12: Intel Arc A380, AMD Radeon iGPU, NVIDIA) -> CPU.
  - MIT `FFDNet-Gray` local denoiser (100% offline, Zero-Cloud, VRAM-safe tiling).
"""

from __future__ import annotations

import json
import os
import platform
import threading
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

_LOCK = threading.RLock()
_INVENTORY_CACHE: dict[str, Any] | None = None
_ORT_SESSIONS: dict[tuple[str, str, int], Any] = {}

DEFAULT_GPU_CONFIG: dict[str, Any] = {
    "renderer_backend": "auto",     # "auto" | "wgpu" | "cpu"
    "preferred_adapter": "auto",    # "auto" | exact adapter name or substring
    "ai_device": "auto",            # "auto" | "cuda" | "directml" | "cpu"
    "directml_device_id": 0,        # DX12 adapter index for DirectML
}

_VALID_RENDERER_BACKENDS = {"auto", "wgpu", "cpu"}
_VALID_AI_DEVICES = {"auto", "cuda", "directml", "cpu"}


def _normalize_adapter_type(raw: Any) -> str:
    s = str(raw or "").strip().lower().replace("_", "-")
    if "discrete" in s:
        return "discrete-gpu"
    if "integrated" in s:
        return "integrated-gpu"
    if "cpu" in s or "software" in s:
        return "cpu"
    return s or "unknown"


def _adapter_rank(info: dict[str, Any]) -> tuple[int, int, str]:
    atype = _normalize_adapter_type(info.get("adapter_type"))
    backend = str(info.get("backend_type") or "").strip().lower()
    device = str(info.get("device") or "")

    type_score = {"discrete-gpu": 0, "integrated-gpu": 1, "unknown": 2, "cpu": 3}.get(atype, 2)
    backend_score = {"vulkan": 0, "d3d12": 1, "metal": 1, "opengl": 2}.get(backend, 3)
    # Deprioritize Microsoft Basic Render Driver even if tagged unexpectedly
    if "microsoft basic render" in device.lower() or "llvmpipe" in device.lower():
        type_score = 4
    return (type_score, backend_score, device.lower())


def load_gpu_config(config_path: Path | None) -> dict[str, Any]:
    cfg = dict(DEFAULT_GPU_CONFIG)
    if config_path and config_path.is_file():
        try:
            raw = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                rb = str(raw.get("renderer_backend") or "auto").strip().lower()
                if rb in _VALID_RENDERER_BACKENDS:
                    cfg["renderer_backend"] = rb
                pa = str(raw.get("preferred_adapter") or "auto").strip()
                cfg["preferred_adapter"] = pa if pa else "auto"
                ad = str(raw.get("ai_device") or "auto").strip().lower()
                if ad in _VALID_AI_DEVICES:
                    cfg["ai_device"] = ad
                try:
                    dml_id = int(raw.get("directml_device_id", 0))
                    cfg["directml_device_id"] = max(0, min(7, dml_id))
                except (TypeError, ValueError):
                    cfg["directml_device_id"] = 0
        except Exception:
            pass
    return cfg


def save_gpu_config(config_path: Path, patch: dict[str, Any]) -> dict[str, Any]:
    cfg = load_gpu_config(config_path)
    if isinstance(patch, dict):
        if "renderer_backend" in patch:
            rb = str(patch["renderer_backend"] or "auto").strip().lower()
            if rb in _VALID_RENDERER_BACKENDS:
                cfg["renderer_backend"] = rb
        if "preferred_adapter" in patch:
            pa = str(patch["preferred_adapter"] or "auto").strip()
            cfg["preferred_adapter"] = pa if pa else "auto"
        if "ai_device" in patch:
            ad = str(patch["ai_device"] or "auto").strip().lower()
            if ad in _VALID_AI_DEVICES:
                cfg["ai_device"] = ad
        if "directml_device_id" in patch:
            try:
                cfg["directml_device_id"] = max(0, min(7, int(patch["directml_device_id"])))
            except (TypeError, ValueError):
                pass

    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    reset_gpu_caches()
    return cfg


def reset_gpu_caches() -> None:
    global _INVENTORY_CACHE
    with _LOCK:
        _INVENTORY_CACHE = None
        _ORT_SESSIONS.clear()


def find_ffdnet_model_path(extra_dirs: list[Path] | None = None) -> Path | None:
    """Locate MIT `ffdnet_gray.onnx` locally without bundling weights inside Git."""
    candidates: list[Path] = []
    env_override = os.environ.get("POLYVAULT_FFDNET_ONNX", "").strip()
    if env_override:
        candidates.append(Path(env_override))

    if extra_dirs:
        for d in extra_dirs:
            candidates.append(Path(d) / "ffdnet_gray.onnx")
            candidates.append(Path(d) / "models" / "ffdnet_gray.onnx")

    local_app = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / ".local" / "share"))
    candidates.extend(
        [
            local_app / "PolyVault3D" / "models" / "ffdnet_gray.onnx",
            local_app / "PolyVault3D-Radiology" / "models" / "ffdnet_gray.onnx",
            local_app / "DentalVault3D" / "models" / "radiograph_2d" / "ffdnet_gray" / "ffdnet_gray.onnx",
        ]
    )

    for p in candidates:
        try:
            if p.is_file() and p.stat().st_size > 100_000:
                return p
        except OSError:
            continue
    return None


def _probe_wgpu_adapters() -> tuple[bool, list[dict[str, Any]], str | None]:
    try:
        import wgpu  # type: ignore[import-not-found]
    except Exception as exc:
        return False, [], str(exc)

    try:
        raw_adapters = wgpu.gpu.enumerate_adapters_sync()
    except Exception as exc:
        return True, [], str(exc)

    seen: set[tuple[str, str, str]] = set()
    items: list[dict[str, Any]] = []
    for idx, ad in enumerate(raw_adapters):
        try:
            info = dict(ad.info)
        except Exception:
            continue
        device = str(info.get("device") or f"GPU-{idx}").strip()
        backend = str(info.get("backend_type") or "Unknown").strip()
        atype = _normalize_adapter_type(info.get("adapter_type"))
        vendor = str(info.get("vendor") or "").strip()
        key = (device.lower(), backend.lower(), atype)
        if key in seen:
            continue
        seen.add(key)
        items.append(
            {
                "index": idx,
                "name": device,
                "adapter_type": atype,
                "backend_type": backend,
                "vendor": vendor,
                "is_discrete": atype == "discrete-gpu",
                "is_integrated": atype == "integrated-gpu",
                "is_software": atype == "cpu" or "microsoft basic render" in device.lower(),
            }
        )

    items.sort(key=lambda it: _adapter_rank({"device": it["name"], "adapter_type": it["adapter_type"], "backend_type": it["backend_type"]}))
    return True, items, None


def _probe_ort() -> dict[str, Any]:
    out: dict[str, Any] = {
        "installed": False,
        "providers": [],
        "cuda": False,
        "directml": False,
        "cpu": False,
        "error": None,
    }
    try:
        import onnxruntime as ort  # type: ignore[import-not-found]

        provs = list(ort.get_available_providers())
        out["installed"] = True
        out["providers"] = provs
        out["cuda"] = "CUDAExecutionProvider" in provs
        out["directml"] = "DmlExecutionProvider" in provs
        out["cpu"] = "CPUExecutionProvider" in provs
    except Exception as exc:
        out["error"] = str(exc)
    return out


def get_preferred_wgpu_adapter(config: dict[str, Any] | None = None) -> tuple[Any | None, dict[str, Any] | None]:
    """Return `(wgpu.GPUAdapter, info_dict)` matching user config, or `(None, None)`."""
    cfg = config or DEFAULT_GPU_CONFIG
    if cfg.get("renderer_backend") == "cpu":
        return None, None
    try:
        import wgpu  # type: ignore[import-not-found]

        adapters = wgpu.gpu.enumerate_adapters_sync()
    except Exception:
        return None, None

    if not adapters:
        return None, None

    pref = str(cfg.get("preferred_adapter") or "auto").strip()
    scored: list[tuple[tuple[int, int, str], Any, dict[str, Any]]] = []
    for ad in adapters:
        try:
            info = dict(ad.info)
        except Exception:
            continue
        # Skip OpenGL backend on Windows when Vulkan/D3D12 are available (often misreports type)
        if str(info.get("backend_type") or "").lower() == "opengl" and platform.system() == "Windows":
            continue
        entry = {
            "name": str(info.get("device") or "Unknown GPU").strip(),
            "adapter_type": _normalize_adapter_type(info.get("adapter_type")),
            "backend_type": str(info.get("backend_type") or "Unknown").strip(),
            "vendor": str(info.get("vendor") or "").strip(),
        }
        scored.append((_adapter_rank(info), ad, entry))

    if not scored:
        return None, None

    scored.sort(key=lambda item: item[0])

    if pref and pref.lower() != "auto":
        pref_l = pref.lower()
        for _, ad, entry in scored:
            if pref_l in entry["name"].lower() or pref_l in f"{entry['name']} ({entry['backend_type']})".lower():
                return ad, entry

    # Default: best hardware adapter (avoid CPU software rasterizer in auto mode)
    for _, ad, entry in scored:
        if entry["adapter_type"] != "cpu" and "microsoft basic render" not in entry["name"].lower():
            return ad, entry

    return scored[0][1], scored[0][2]


def get_ort_providers(config: dict[str, Any] | None = None) -> tuple[list[Any], str, str]:
    """Return `(ort_providers_list, active_mode, human_label)`."""
    cfg = config or DEFAULT_GPU_CONFIG
    ort_info = _probe_ort()
    if not ort_info["installed"]:
        return [], "unavailable", "ONNX Runtime not installed"

    req = str(cfg.get("ai_device") or "auto").strip().lower()
    dml_id = int(cfg.get("directml_device_id", 0) or 0)

    if req == "cpu":
        return ["CPUExecutionProvider"], "cpu", "CPU (ONNX Runtime)"

    if req == "cuda":
        if ort_info["cuda"]:
            return ["CUDAExecutionProvider", "CPUExecutionProvider"], "cuda", "NVIDIA CUDA"
        return ["CPUExecutionProvider"], "cpu", "CPU (CUDA unavailable)"

    if req == "directml":
        if ort_info["directml"]:
            return (
                [("DmlExecutionProvider", {"device_id": dml_id}), "CPUExecutionProvider"],
                "directml",
                f"DirectML GPU #{dml_id}",
            )
        return ["CPUExecutionProvider"], "cpu", "CPU (DirectML unavailable)"

    # Auto priority: CUDA (if NVIDIA + onnxruntime-gpu present) -> DirectML (Intel Arc / AMD / NVIDIA DX12) -> CPU
    if ort_info["cuda"]:
        return ["CUDAExecutionProvider", "CPUExecutionProvider"], "cuda", "NVIDIA CUDA"
    if ort_info["directml"]:
        return (
            [("DmlExecutionProvider", {"device_id": dml_id}), "CPUExecutionProvider"],
            "directml",
            f"DirectML GPU #{dml_id}",
        )
    return ["CPUExecutionProvider"], "cpu", "CPU (ONNX Runtime)"


def detect_gpu_inventory(
    config: dict[str, Any] | None = None,
    *,
    refresh: bool = False,
    extra_model_dirs: list[Path] | None = None,
) -> dict[str, Any]:
    """Return complete hardware acceleration status for UI & API `/api/system/gpu`."""
    global _INVENTORY_CACHE
    cfg = config or DEFAULT_GPU_CONFIG

    with _LOCK:
        if _INVENTORY_CACHE is None or refresh:
            wgpu_ok, adapters, wgpu_err = _probe_wgpu_adapters()
            ort_info = _probe_ort()
            _INVENTORY_CACHE = {
                "wgpu_installed": wgpu_ok,
                "wgpu_error": wgpu_err,
                "adapters": adapters,
                "ort": ort_info,
            }
        base = _INVENTORY_CACHE

    adapters = list(base["adapters"])
    # Unique hardware GPU names for DirectML selector (ordered Discrete -> Integrated)
    hw_gpus: list[dict[str, Any]] = []
    seen_hw: set[str] = set()
    for a in adapters:
        if a["is_software"]:
            continue
        k = a["name"].lower()
        if k not in seen_hw:
            seen_hw.add(k)
            hw_gpus.append(
                {
                    "id": len(hw_gpus),
                    "name": a["name"],
                    "adapter_type": a["adapter_type"],
                    "vendor": a["vendor"],
                }
            )

    # Resolve active renderer
    active_renderer = "cpu"
    active_renderer_name = "CPU Software Rasterizer"
    active_renderer_backend = "CPU"
    if cfg.get("renderer_backend") != "cpu" and base["wgpu_installed"] and adapters:
        _, chosen = get_preferred_wgpu_adapter(cfg)
        if chosen and chosen["adapter_type"] != "cpu" and "microsoft basic render" not in chosen["name"].lower():
            active_renderer = "wgpu"
            active_renderer_name = chosen["name"]
            active_renderer_backend = chosen["backend_type"]

    # Resolve active AI device
    _, ai_mode, ai_label = get_ort_providers(cfg)
    dml_id = int(cfg.get("directml_device_id", 0) or 0)
    if ai_mode == "directml" and 0 <= dml_id < len(hw_gpus):
        ai_label = f"{hw_gpus[dml_id]['name']} (DirectML)"

    ffdnet_path = find_ffdnet_model_path(extra_model_dirs)

    return {
        "platform": platform.system(),
        "wgpu_installed": bool(base["wgpu_installed"]),
        "wgpu_error": base["wgpu_error"],
        "adapters": adapters,
        "hardware_gpus": hw_gpus,
        "active_renderer": {
            "backend": active_renderer,
            "adapter_name": active_renderer_name,
            "api": active_renderer_backend,
        },
        "onnxruntime": base["ort"],
        "active_ai": {
            "mode": ai_mode,
            "label": ai_label,
            "directml_device_id": dml_id,
            "cuda_ready": bool(base["ort"].get("cuda")),
            "cuda_note": "CUDA auto-activates when an NVIDIA GPU + onnxruntime-gpu is installed.",
        },
        "ffdnet": {
            "available": ffdnet_path is not None,
            "model_name": "FFDNet-Gray (MIT)",
            "model_path": str(ffdnet_path) if ffdnet_path else None,
        },
        "config": dict(cfg),
    }


def _get_ffdnet_session(model_path: Path, config: dict[str, Any] | None = None) -> tuple[Any, str, str]:
    import onnxruntime as ort  # type: ignore[import-not-found]

    cfg = config or DEFAULT_GPU_CONFIG
    providers, ai_mode, ai_label = get_ort_providers(cfg)
    dml_id = int(cfg.get("directml_device_id", 0) or 0)
    key = (str(model_path), ai_mode, dml_id)

    with _LOCK:
        sess = _ORT_SESSIONS.get(key)
        if sess is None:
            opts = ort.SessionOptions()
            opts.enable_mem_pattern = False  # Required for stable DirectML dynamic shapes
            opts.execution_mode = ort.ExecutionMode.ORT_SEQUENTIAL
            sess = ort.InferenceSession(str(model_path), sess_options=opts, providers=providers)
            _ORT_SESSIONS[key] = sess

    active_provs = list(sess.get_providers())
    used_provider = active_provs[0] if active_provs else "CPUExecutionProvider"
    return sess, used_provider, ai_label


def _run_ffdnet_plane_f32(sess: Any, plane: np.ndarray, sigma: float) -> np.ndarray:
    """Run FFDNet-Gray on a 2D float32 `[0, 1]` plane with automatic even padding and VRAM-safe tiling."""
    h, w = int(plane.shape[0]), int(plane.shape[1])
    sig_val = float(np.clip(sigma, 2.0, 60.0)) / 255.0

    inp0 = sess.get_inputs()[0].name
    has_sig = len(sess.get_inputs()) > 1
    inp1 = sess.get_inputs()[1].name if has_sig else ""
    sig_arr = np.array([[[[sig_val]]]], dtype=np.float32)

    def _infer_patch(patch: np.ndarray) -> np.ndarray:
        ph, pw = patch.shape[0] % 2, patch.shape[1] % 2
        p_in = np.pad(patch, ((0, ph), (0, pw)), mode="reflect") if (ph or pw) else patch
        tensor = np.ascontiguousarray(p_in[None, None, :, :], dtype=np.float32)
        feeds = {inp0: tensor}
        if has_sig:
            feeds[inp1] = sig_arr
        out = sess.run(None, feeds)[0][0, 0]
        if ph or pw:
            out = out[: patch.shape[0], : patch.shape[1]]
        return np.clip(np.nan_to_num(out, nan=0.0, posinf=1.0, neginf=0.0), 0.0, 1.0)

    tile_max = 1536
    if h <= tile_max and w <= tile_max:
        return _infer_patch(plane)

    # Tiled inference with overlap feathering for large radiographs/renders
    tile = 1024
    overlap = 32
    step = tile - overlap * 2
    acc = np.zeros((h, w), dtype=np.float32)
    wsum = np.zeros((h, w), dtype=np.float32)

    y0 = 0
    while y0 < h:
        y1 = min(h, y0 + tile)
        x0 = 0
        while x0 < w:
            x1 = min(w, x0 + tile)
            patch = plane[y0:y1, x0:x1]
            den = _infer_patch(patch)
            wy = np.ones((y1 - y0, 1), dtype=np.float32)
            wx = np.ones((1, x1 - x0), dtype=np.float32)
            if y0 > 0 and (y1 - y0) > overlap:
                wy[:overlap, 0] = np.linspace(0.05, 1.0, overlap, dtype=np.float32)
            if y1 < h and (y1 - y0) > overlap:
                wy[-overlap:, 0] = np.linspace(1.0, 0.05, overlap, dtype=np.float32)
            if x0 > 0 and (x1 - x0) > overlap:
                wx[0, :overlap] = np.linspace(0.05, 1.0, overlap, dtype=np.float32)
            if x1 < w and (x1 - x0) > overlap:
                wx[0, -overlap:] = np.linspace(1.0, 0.05, overlap, dtype=np.float32)
            weight = wy * wx
            acc[y0:y1, x0:x1] += den * weight
            wsum[y0:y1, x0:x1] += weight
            if x1 >= w:
                break
            x0 += step
        if y1 >= h:
            break
        y0 += step

    return np.clip(acc / np.maximum(wsum, 1e-6), 0.0, 1.0)


def run_ffdnet_denoise_image(
    img: Image.Image | np.ndarray,
    *,
    sigma: float = 16.0,
    config: dict[str, Any] | None = None,
    extra_model_dirs: list[Path] | None = None,
) -> tuple[Image.Image, dict[str, Any]]:
    """Denoise a grayscale, RGB, or RGBA image using local MIT FFDNet-Gray on DirectML/CUDA/CPU."""
    model_path = find_ffdnet_model_path(extra_model_dirs)
    if model_path is None:
        raise FileNotFoundError(
            "MIT FFDNet-Gray weights (ffdnet_gray.onnx) not found locally. "
            "Place ffdnet_gray.onnx in %LOCALAPPDATA%\\PolyVault3D\\models\\."
        )

    pil_img = img if isinstance(img, Image.Image) else Image.fromarray(np.asarray(img))
    orig_mode = pil_img.mode
    t0 = time.perf_counter()
    sess, used_provider, ai_label = _get_ffdnet_session(model_path, config=config)

    if orig_mode in ("L", "I;16", "F"):
        arr = np.asarray(pil_img.convert("L"), dtype=np.float32) / 255.0
        den = _run_ffdnet_plane_f32(sess, arr, sigma)
        out_img = Image.fromarray(np.rint(den * 255.0).astype(np.uint8), mode="L")
    else:
        has_alpha = orig_mode in ("RGBA", "LA", "PA")
        alpha_band = pil_img.convert("RGBA").getchannel("A") if has_alpha else None
        ycbcr = pil_img.convert("YCbCr")
        y_ch, cb_ch, cr_ch = ycbcr.split()
        y_f32 = np.asarray(y_ch, dtype=np.float32) / 255.0
        y_den = _run_ffdnet_plane_f32(sess, y_f32, sigma)
        y_out = Image.fromarray(np.rint(y_den * 255.0).astype(np.uint8), mode="L")
        out_rgb = Image.merge("YCbCr", (y_out, cb_ch, cr_ch)).convert("RGB")
        if has_alpha and alpha_band is not None:
            out_img = out_rgb.convert("RGBA")
            out_img.putalpha(alpha_band)
        else:
            out_img = out_rgb

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    return out_img, {
        "engine": "ffdnet_gray_onnx",
        "provider": used_provider,
        "device_label": ai_label,
        "sigma": round(float(sigma), 1),
        "elapsed_ms": elapsed_ms,
        "tiled": max(pil_img.width, pil_img.height) > 1536,
    }
