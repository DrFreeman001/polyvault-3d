"""Pluggable AI Vision & Offline Geometric 3D Shape Classifier (EN + FR)."""

from __future__ import annotations

import base64
import json
import os
import re
import threading
import time
import urllib.request
from collections import Counter, defaultdict
from pathlib import Path
from typing import Any

from backend.archive_vfs import materialize_model_path
from backend.classifier import BUILTIN_THEMES, THEME_MAP
from backend.parsers import ParsedModel, parse_3d_file
from backend.thumbnails import render_multiview_sheet_png

AI_PROVIDERS: dict[str, dict[str, Any]] = {
    "free_geometry": {
        "id": "free_geometry",
        "label_en": "Offline 3D Geometric Analyzer (100% Free, No Key)",
        "label_fr": "Analyseur Géométrique 3D Hors-Ligne (100 % Gratuit, sans clé)",
        "default_model": "builtin-shape-v1",
        "env_var": "",
        "is_free": True,
        "needs_key": False,
    },
    "agy_cli": {
        "id": "agy_cli",
        "label_en": "Antigravity CLI (Google AI Ultra Subscription, No Key)",
        "label_fr": "Antigravity CLI (Abonnement Google AI Ultra, 0 clé API)",
        "default_model": "gemini-4-hydrogen-low",
        "env_var": "",
        "is_free": True,
        "needs_key": False,
    },
    "gemini": {
        "id": "gemini",
        "label_en": "Google Gemini Vision (Free AI Studio Tier & Pro)",
        "label_fr": "Google Gemini Vision (Offre Gratuite AI Studio & Pro)",
        "default_model": "gemini-2.5-flash",
        "env_var": "GEMINI_API_KEY",
        "is_free": True,
        "needs_key": True,
    },
    "openrouter_free": {
        "id": "openrouter_free",
        "label_en": "OpenRouter Free Vision Models (:free)",
        "label_fr": "OpenRouter Modèles Vision Gratuits (:free)",
        "default_model": "google/gemma-3-27b-it:free",
        "base_url": "https://openrouter.ai/api/v1",
        "env_var": "OPENROUTER_API_KEY",
        "is_free": True,
        "needs_key": True,
    },
    "ollama_local": {
        "id": "ollama_local",
        "label_en": "Ollama Local Vision (100% Free Local GPU)",
        "label_fr": "Ollama Vision Local (100 % Gratuit sur votre GPU)",
        "default_model": "qwen2.5vl:7b",
        "base_url": "http://127.0.0.1:11434",
        "env_var": "",
        "is_free": True,
        "needs_key": False,
    },
    "openai": {
        "id": "openai",
        "label_en": "OpenAI / ChatGPT Vision API",
        "label_fr": "OpenAI / ChatGPT Vision API",
        "default_model": "gpt-4o-mini",
        "base_url": "https://api.openai.com/v1",
        "env_var": "OPENAI_API_KEY",
        "is_free": False,
        "needs_key": True,
    },
    "anthropic": {
        "id": "anthropic",
        "label_en": "Anthropic Claude Vision API",
        "label_fr": "Anthropic Claude Vision API",
        "default_model": "claude-3-5-haiku-latest",
        "base_url": "https://api.anthropic.com/v1",
        "env_var": "ANTHROPIC_API_KEY",
        "is_free": False,
        "needs_key": True,
    },
}

_THEME_LABELS = [t.label_fr for t in BUILTIN_THEMES]


def _mask_key(key: str) -> str:
    k = key.strip()
    if not k:
        return ""
    if len(k) <= 6:
        return "•" * len(k)
    return "••••••••" + k[-4:]


def load_ai_config(config_path: Path, mask_secret: bool = True) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "provider": "free_geometry",
        "model": AI_PROVIDERS["free_geometry"]["default_model"],
        "base_url": "",
        "api_key": "",
    }
    if config_path.is_file():
        try:
            raw.update(json.loads(config_path.read_text(encoding="utf-8")))
        except Exception:
            pass

    prov = str(raw.get("provider") or "free_geometry")
    if prov not in AI_PROVIDERS:
        prov = "free_geometry"
    pinfo = AI_PROVIDERS[prov]
    env_key = os.environ.get(pinfo["env_var"], "") if pinfo["env_var"] else ""
    effective_key = str(raw.get("api_key") or env_key or "")

    out = {
        "provider": prov,
        "model": str(raw.get("model") or pinfo["default_model"]),
        "base_url": str(raw.get("base_url") or pinfo.get("base_url", "")),
        "has_key": bool(effective_key),
        "image_model": str(raw.get("image_model") or "gemini-2.5-flash-image"),
        "local_agent_url": str(raw.get("local_agent_url") or "http://127.0.0.1:7860"),
        "has_image_key": bool(str(raw.get("image_api_key") or "").strip() or (prov == "gemini" and effective_key) or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")),
        "providers": list(AI_PROVIDERS.values()),
    }
    if mask_secret:
        out["api_key_masked"] = _mask_key(effective_key)
        out["image_api_key_masked"] = _mask_key(str(raw.get("image_api_key") or ""))
    else:
        out["api_key"] = effective_key
        out["image_api_key"] = str(raw.get("image_api_key") or "")
    return out


def save_ai_config(config_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    existing = load_ai_config(config_path, mask_secret=False)
    prov = str(payload.get("provider") or existing["provider"])
    if prov not in AI_PROVIDERS:
        prov = "free_geometry"
    pinfo = AI_PROVIDERS[prov]

    new_key = payload.get("api_key")
    final_key = existing.get("api_key", "") if (new_key is None or str(new_key).startswith("••••")) else str(new_key).strip()
    new_img_key = payload.get("image_api_key")
    final_img_key = (
        existing.get("image_api_key", "")
        if (new_img_key is None or str(new_img_key).startswith("••••"))
        else str(new_img_key).strip()
    )
    to_save = {
        "provider": prov,
        "model": str(payload.get("model") or pinfo["default_model"]).strip(),
        "base_url": str(payload.get("base_url") if payload.get("base_url") is not None else pinfo.get("base_url", "")).strip(),
        "api_key": final_key,
        "image_model": str(payload.get("image_model") or existing.get("image_model") or "gemini-2.5-flash-image").strip(),
        "local_agent_url": str(payload.get("local_agent_url") or existing.get("local_agent_url") or "http://127.0.0.1:7860").strip(),
        "image_api_key": final_img_key,
    }
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(to_save, indent=2), encoding="utf-8")
    return load_ai_config(config_path, mask_secret=True)


def _offline_geometry_analyze(model_record: dict[str, Any]) -> dict[str, Any]:
    dims = sorted([
        float(model_record.get("dim_x", 0.0) or 0.0),
        float(model_record.get("dim_y", 0.0) or 0.0),
        float(model_record.get("dim_z", 0.0) or 0.0),
    ])
    d_min, d_mid, d_max = dims[0], max(dims[1], 1e-3), max(dims[2], 1e-3)
    bbox_vol_cm3 = (dims[0] * dims[1] * dims[2]) / 1000.0
    vol_cm3 = float(model_record.get("volume_cm3", 0.0) or 0.0)
    fill_ratio = (vol_cm3 / bbox_vol_cm3) if bbox_vol_cm3 > 1e-4 else 0.0
    faces = int(model_record.get("face_count", 0) or 0)
    ext = str(model_record.get("ext", "")).lower()

    flatness = d_min / d_mid
    elongation = d_max / d_mid

    if model_record.get("is_point_cloud") or ext in (".xyz", ".pts", ".pcd"):
        return {
            "provider": "free_geometry",
            "shape_en": "3D point cloud / surface scan",
            "shape_fr": "Nuage de points 3D / scan surfacique",
            "theme": "Scans 3D, Science & Médical",
            "tags": ["Nuage de Points", "Scan 3D"],
            "confidence": 0.85,
        }
    if ext == ".vox":
        return {
            "provider": "free_geometry",
            "shape_en": "Colored 3D voxel asset / game model",
            "shape_fr": "Modèle 3D voxel coloré / objet de jeu",
            "theme": "Jeux, Jouets & Modèles Articulés",
            "tags": ["Voxel", "Jeu"],
            "confidence": 0.82,
        }
    if elongation >= 2.4 and abs(d_min - d_mid) / d_mid < 0.28:
        return {
            "provider": "free_geometry",
            "shape_en": "Elongated cylindrical shaft, arm or structural profile",
            "shape_fr": "Axe cylindrique allongé, bras ou profilé structurel",
            "theme": "Mécanique & Ingénierie CAO",
            "tags": ["Profilé / Axe", "Mécanique"],
            "confidence": 0.74,
        }
    if flatness <= 0.22:
        return {
            "provider": "free_geometry",
            "shape_en": "Flat mounting plate, flange, gear wheel or frame",
            "shape_fr": "Plaque de montage plate, bride, roue dentée ou châssis",
            "theme": "Mécanique & Ingénierie CAO",
            "tags": ["Plaque / Bride", "Mécanique"],
            "confidence": 0.76,
        }
    if faces >= 25_000 and ext not in (".step", ".stp", ".iges", ".brep"):
        return {
            "provider": "free_geometry",
            "shape_en": "High-detail organic sculpture or figurine mesh",
            "shape_fr": "Sculpture organique haute définition ou figurine",
            "theme": "Figurines, Personnages & Cosplay",
            "tags": ["Sculpture Organique", "Haute Densité"],
            "confidence": 0.72,
        }
    if 0.05 < fill_ratio < 0.45 and model_record.get("is_watertight"):
        return {
            "provider": "free_geometry",
            "shape_en": "Hollow enclosure, tray or storage container",
            "shape_fr": "Boîtier creux, bac ou organiseur de rangement",
            "theme": "Maison, Rangement & Atelier",
            "tags": ["Boîtier / Contenant", "Étanche"],
            "confidence": 0.70,
        }
    return {
        "provider": "free_geometry",
        "shape_en": "Compact 3D mechanical part or CAD assembly",
        "shape_fr": "Pièce mécanique 3D compacte ou assemblage CAO",
        "theme": "Mécanique & Ingénierie CAO",
        "tags": ["Pièce 3D"],
        "confidence": 0.65,
    }


def _build_vision_prompt(model_record: dict[str, Any]) -> str:
    themes_str = ", ".join(f'"{x}"' for x in _THEME_LABELS)
    return (
        "You are a 3D CAD & 3D printing asset analyst. Inspect this 2x2 multi-angle render "
        "(Isometric, Front, Top, Right) of a 3D model.\n"
        f"Metadata: filename={model_record.get('filename')}, ext={model_record.get('ext')}, "
        f"dims={model_record.get('dim_x')}x{model_record.get('dim_y')}x{model_record.get('dim_z')} mm, "
        f"faces={model_record.get('face_count')}, bodies={model_record.get('body_count')}.\n"
        f"Respond ONLY with valid JSON containing:\n"
        f'- "shape_en": concise English description of the physical 3D object shape\n'
        f'- "shape_fr": concise French description of the physical 3D object shape\n'
        f'- "theme": MUST be one of [{themes_str}]\n'
        f'- "tags": array of 2-4 concise tags\n'
        f'- "confidence": float 0..1\n'
    )


def _extract_json_from_llm_text(text: str) -> dict[str, Any]:
    s = text.strip()
    if "```" in s:
        for part in s.split("```"):
            p = part.strip()
            if p.startswith("json"):
                p = p[4:].strip()
            if p.startswith("{"):
                s = p
                break
    start = s.find("{")
    end = s.rfind("}")
    if start != -1 and end != -1:
        s = s[start : end + 1]
    data = json.loads(s)
    if data.get("theme") not in THEME_MAP:
        data["theme"] = "À classer / Divers"
    return data


def _post_json(url: str, body: dict[str, Any], headers: dict[str, str]) -> dict[str, Any]:
    req = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers={"Content-Type": "application/json", **headers},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def classify_shape_with_ai(
    model_record: dict[str, Any],
    parsed: ParsedModel | None,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Identify the 3D object's shape & best theme using the configured Vision LLM or offline geometry."""
    provider = str(config.get("provider") or "free_geometry")
    if provider == "free_geometry":
        return _offline_geometry_analyze(model_record)

    pinfo = AI_PROVIDERS.get(provider)
    if not pinfo:
        return _offline_geometry_analyze(model_record)

    api_key = str(config.get("api_key") or "")
    if pinfo["needs_key"] and not api_key:
        res = _offline_geometry_analyze(model_record)
        res["fallback_notice"] = f"No API key set for {provider}; used free offline geometric analyzer."
        return res

    # Render 4-view studio sheet (or fall back to existing thumbnail)
    if parsed is not None:
        png_bytes = render_multiview_sheet_png(parsed, size=512)
    else:
        tpath = Path(str(model_record.get("thumb_path") or ""))
        png_bytes = tpath.read_bytes() if tpath.is_file() else b""
    b64_img = base64.b64encode(png_bytes).decode("ascii")
    prompt = _build_vision_prompt(model_record)
    model_name = str(config.get("model") or pinfo["default_model"])

    if provider == "gemini":
        url = f"https://generativelanguage.googleapis.com/v1beta/models/{model_name}:generateContent?key={api_key}"
        resp = _post_json(
            url,
            {
                "contents": [{
                    "parts": [
                        {"text": prompt},
                        {"inline_data": {"mime_type": "image/png", "data": b64_img}},
                    ]
                }],
                "generationConfig": {"responseMimeType": "application/json"},
            },
            {},
        )
        raw_text = resp["candidates"][0]["content"]["parts"][0]["text"]
    elif provider in ("openai", "openrouter_free"):
        base = str(config.get("base_url") or pinfo.get("base_url", "https://api.openai.com/v1")).rstrip("/")
        resp = _post_json(
            f"{base}/chat/completions",
            {
                "model": model_name,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64_img}"}},
                    ],
                }],
                "max_tokens": 350,
            },
            {"Authorization": f"Bearer {api_key}"},
        )
        raw_text = resp["choices"][0]["message"]["content"]
    elif provider == "anthropic":
        base = str(config.get("base_url") or "https://api.anthropic.com/v1").rstrip("/")
        resp = _post_json(
            f"{base}/messages",
            {
                "model": model_name,
                "max_tokens": 350,
                "messages": [{
                    "role": "user",
                    "content": [
                        {"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": b64_img}},
                        {"type": "text", "text": prompt},
                    ],
                }],
            },
            {"x-api-key": api_key, "anthropic-version": "2023-06-01"},
        )
        raw_text = resp["content"][0]["text"]
    elif provider == "agy_cli":
        import subprocess
        import tempfile

        from backend.ai_studio import find_agy_cli

        agy_bin = find_agy_cli()
        if not agy_bin:
            res = _offline_geometry_analyze(model_record)
            res["fallback_notice"] = "Antigravity CLI (agy) not found; used offline geometric analyzer."
            return res
        with tempfile.TemporaryDirectory(prefix="pv_agy_cls_") as tmpdir:
            sheet_path = Path(tmpdir) / "sheet.png"
            sheet_path.write_bytes(png_bytes)
            agy_prompt = (
                f"Inspect the 4-angle 3D model render at {sheet_path} using read_file and answer with ONLY the JSON object requested below:\n{prompt}"
            )
            proc = subprocess.run(
                [
                    agy_bin,
                    "-p",
                    agy_prompt,
                    "--model",
                    model_name,
                    "--mode",
                    "auto",
                    "--dangerously-skip-permissions",
                    "--disable-slash-commands",
                    "--output-format",
                    "json",
                    "--print-timeout",
                    "90s",
                ],
                cwd=tmpdir,
                capture_output=True,
                text=True,
                timeout=105,
                check=False,
            )
            try:
                envelope = json.loads((proc.stdout or "").strip())
                raw_text = str(envelope.get("response") or "")
            except Exception:
                raw_text = proc.stdout or ""
    elif provider == "ollama_local":
        base = str(config.get("base_url") or "http://127.0.0.1:11434").rstrip("/")
        resp = _post_json(
            f"{base}/api/chat",
            {
                "model": model_name,
                "stream": False,
                "format": "json",
                "messages": [{"role": "user", "content": prompt, "images": [b64_img]}],
            },
            {},
        )
        raw_text = resp["message"]["content"]
    else:
        return _offline_geometry_analyze(model_record)

    parsed_json = _extract_json_from_llm_text(raw_text)
    return {
        "provider": provider,
        "model": model_name,
        "shape_en": str(parsed_json.get("shape_en", "")),
        "shape_fr": str(parsed_json.get("shape_fr", "")),
        "theme": str(parsed_json.get("theme", "À classer / Divers")),
        "tags": [str(x)[:32] for x in parsed_json.get("tags", [])[:6]],
        "confidence": float(parsed_json.get("confidence", 0.85)),
    }


class AIBatchManager:
    """Rate-limited, cancellable background AI Vision batch classification queue."""

    def __init__(self, db: Any, data_dir: Path) -> None:
        self.db = db
        self.data_dir = Path(data_dir)
        self._lock = threading.Lock()
        self._cancel_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._state: dict[str, Any] = {
            "status": "idle",
            "scope": "unclassified",
            "provider": "free_geometry",
            "total": 0,
            "processed": 0,
            "updated": 0,
            "errors": 0,
            "current_file": "",
            "delay_sec": 0.5,
            "started_at": 0.0,
            "finished_at": 0.0,
            "recent_results": [],
        }

    def get_status(self) -> dict[str, Any]:
        with self._lock:
            return {**self._state, "recent_results": list(self._state["recent_results"])}

    def cancel(self) -> dict[str, Any]:
        self._cancel_event.set()
        with self._lock:
            if self._state["status"] == "running":
                self._state["status"] = "cancelling"
        return self.get_status()

    def start(
        self,
        *,
        scope: str = "unclassified",
        model_ids: list[int] | None = None,
        delay_sec: float | None = None,
        max_items: int = 200,
        apply_theme: bool = True,
        sync: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            if self._state["status"] in ("running", "cancelling"):
                raise RuntimeError("Une file de classification IA est déjà en cours")

        cfg = load_ai_config(self.data_dir / "ai_config.json", mask_secret=False)
        prov = str(cfg.get("provider") or "free_geometry")
        default_delay = 0.02 if prov in ("free_geometry", "ollama_local") else 1.5
        eff_delay = max(0.0, min(30.0, float(default_delay if delay_sec is None else delay_sec)))
        targets = self.db.get_models_for_ai_batch(scope=scope, model_ids=model_ids, limit=max_items)

        self._cancel_event.clear()
        with self._lock:
            self._state = {
                "status": "running",
                "scope": scope,
                "provider": prov,
                "total": len(targets),
                "processed": 0,
                "updated": 0,
                "errors": 0,
                "current_file": "",
                "delay_sec": eff_delay,
                "started_at": time.time(),
                "finished_at": 0.0,
                "recent_results": [],
            }

        def _worker() -> None:
            try:
                for idx, m in enumerate(targets):
                    if self._cancel_event.is_set():
                        break
                    with self._lock:
                        self._state["current_file"] = str(m.get("filename") or "")
                    try:
                        parsed = None
                        if prov != "free_geometry":
                            try:
                                with materialize_model_path(m["path"]) as src:
                                    parsed = parse_3d_file(src) if src.is_file() else None
                            except (OSError, ValueError):
                                parsed = None
                        ai_res = classify_shape_with_ai(m, parsed, cfg)
                        self.db.update_model_ai_meta(int(m["id"]), ai_res, apply_theme=apply_theme)
                        with self._lock:
                            self._state["processed"] += 1
                            self._state["updated"] += 1
                            rec = {
                                "id": int(m["id"]),
                                "filename": m.get("filename", ""),
                                "theme": ai_res.get("theme", ""),
                                "shape_fr": ai_res.get("shape_fr", ""),
                                "shape_en": ai_res.get("shape_en", ""),
                            }
                            self._state["recent_results"] = (self._state["recent_results"] + [rec])[-15:]
                    except Exception as exc:
                        with self._lock:
                            self._state["processed"] += 1
                            self._state["errors"] += 1
                            rec = {"id": int(m["id"]), "filename": m.get("filename", ""), "error": str(exc)[:140]}
                            self._state["recent_results"] = (self._state["recent_results"] + [rec])[-15:]

                    if idx + 1 < len(targets) and eff_delay > 0:
                        if self._cancel_event.wait(eff_delay):
                            break
            finally:
                with self._lock:
                    self._state["current_file"] = ""
                    self._state["finished_at"] = time.time()
                    self._state["status"] = "cancelled" if self._cancel_event.is_set() else "completed"

        if sync:
            _worker()
            return self.get_status()

        self._thread = threading.Thread(target=_worker, name="PolyVaultAIBatch", daemon=True)
        self._thread.start()
        return self.get_status()


_OLLAMA_VISION_HINTS: tuple[str, ...] = (
    "qwen2.5vl",
    "qwen2-vl",
    "llama3.2-vision",
    "gemma3",
    "minicpm-v",
    "llava",
    "moondream",
    "bakllava",
)

_RULE_STOPWORDS: frozenset[str] = frozenset(
    {"stl", "models", "files", "print", "part", "final", "v1", "v2"}
)


def probe_ollama_local(
    base_url: str = "http://127.0.0.1:11434",
    timeout_sec: float = 1.2,
) -> dict[str, Any]:
    """Probe a local Ollama daemon for installed models and vision-capable models."""
    clean_url = str(base_url or "http://127.0.0.1:11434").strip().rstrip("/")
    empty = {
        "online": False,
        "base_url": clean_url,
        "models": [],
        "vision_models": [],
        "recommended_model": "",
    }
    try:
        req = urllib.request.Request(
            f"{clean_url}/api/tags",
            headers={"Accept": "application/json"},
            method="GET",
        )
        with urllib.request.urlopen(req, timeout=float(timeout_sec)) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
    except Exception:
        return empty

    raw_models = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(raw_models, list):
        return {**empty, "online": True}

    models: list[str] = []
    for entry in raw_models:
        if isinstance(entry, dict):
            name = str(entry.get("name") or entry.get("model") or "").strip()
        else:
            name = str(entry or "").strip()
        if name and name not in models:
            models.append(name)

    vision_models = [
        name for name in models if any(hint in name.lower() for hint in _OLLAMA_VISION_HINTS)
    ]

    recommended = ""
    for hint in _OLLAMA_VISION_HINTS:
        for name in vision_models:
            if hint in name.lower():
                recommended = name
                break
        if recommended:
            break

    return {
        "online": True,
        "base_url": clean_url,
        "models": models,
        "vision_models": vision_models,
        "recommended_model": recommended,
    }


def _tokenize_rule_text(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in re.findall(r"[a-z0-9\u00c0-\u024f]+", text.lower()):
        if len(raw) >= 4 and raw not in _RULE_STOPWORDS:
            tokens.add(raw)
    return tokens


def suggest_rules_from_locked_models(
    models: list[dict[str, Any]],
    existing_patterns: set[str] | None = None,
) -> list[dict[str, Any]]:
    """Suggest high-precision keyword rules learned from user-locked (theme_locked=1) models."""
    existing = {str(p).strip().lower() for p in (existing_patterns or set()) if str(p).strip()}
    token_totals: Counter[str] = Counter()
    token_themes: dict[str, Counter[str]] = defaultdict(Counter)

    for m in models:
        if int(m.get("theme_locked") or 0) != 1:
            continue
        theme = str(m.get("theme") or "").strip()
        if not theme:
            continue

        raw_path = str(m.get("path") or "").replace("\\", "/").rstrip("/")
        path_parts = [p for p in raw_path.split("/") if p]
        raw_fname = str(m.get("filename") or "").replace("\\", "/").rstrip("/")
        filename = raw_fname.split("/")[-1] if raw_fname else (path_parts[-1] if path_parts else "")
        stem = Path(filename).stem if filename else ""
        parent_name = path_parts[-2] if len(path_parts) >= 2 else ""

        model_tokens = _tokenize_rule_text(parent_name) | _tokenize_rule_text(stem)
        for tok in model_tokens:
            token_totals[tok] += 1
            token_themes[tok][theme] += 1

    suggestions: list[dict[str, Any]] = []
    for tok, total in token_totals.items():
        if tok in existing or total < 2:
            continue
        best_theme, best_count = token_themes[tok].most_common(1)[0]
        precision = best_count / total
        if best_count >= 2 and precision >= 0.85:
            suggestions.append(
                {
                    "pattern": tok,
                    "theme": best_theme,
                    "support_count": int(best_count),
                    "precision": round(precision, 4),
                }
            )

    suggestions.sort(key=lambda item: (-item["support_count"], -item["precision"], item["pattern"]))
    return suggestions
