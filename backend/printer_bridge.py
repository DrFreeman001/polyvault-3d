"""Direct Klipper / Moonraker Network Printer Bridge (Voron 2.4 R2, RatRig V-Core 4.1, etc.)."""

from __future__ import annotations

import ipaddress
import json
import secrets
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MOONRAKER_ALLOWED_EXTS: frozenset[str] = frozenset({".gcode", ".gco", ".bgcode", ".ufp"})

NETWORK_PRINTER_TEMPLATES: list[dict[str, Any]] = [
    {
        "template_id": "voron_24_350",
        "name": "Voron 2.4 R2 (350×350)",
        "protocol": "moonraker",
        "base_url": "http://voron350.local:7125",
        "plate_mm": "350x350x350",
        "slicer_profile": "Voron 2.4 350",
    },
    {
        "template_id": "ratrig_vcore41_500",
        "name": "RatRig V-Core 4.1 (500×500)",
        "protocol": "moonraker",
        "base_url": "http://ratrig500.local:7125",
        "plate_mm": "500x500x500",
        "slicer_profile": "RatRig V-Core 4.1 500",
    },
    {
        "template_id": "klipper_generic",
        "name": "Klipper / Moonraker (LAN)",
        "protocol": "moonraker",
        "base_url": "http://192.168.1.50:7125",
        "plate_mm": "256x256x256",
        "slicer_profile": "Generic Klipper",
    },
]


def _mask_key(key: str) -> str:
    k = str(key or "").strip()
    if not k:
        return ""
    if len(k) <= 6:
        return "•" * len(k)
    return "••••••••" + k[-4:]


def validate_moonraker_url(url: str, *, forbidden_local_port: int = 0) -> str:
    """Validate a Moonraker HTTP/HTTPS URL and block SSRF to cloud metadata or PolyVault's own port."""
    raw = str(url or "").strip().rstrip("/")
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00")):
        raise ValueError("URL Moonraker invalide")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise ValueError("Seuls les schémas http:// et https:// sont autorisés")
    if parsed.username or parsed.password:
        raise ValueError("Les identifiants dans l'URL sont refusés (utilisez la clé API)")
    host = (parsed.hostname or "").strip().lower()
    if not host:
        raise ValueError("Nom d'hôte ou adresse IP requis")

    # Block cloud metadata endpoints (169.254.169.254, link-local metadata)
    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_link_local or str(ip_obj) == "169.254.169.254":
            raise ValueError("Adresse link-local / métadonnées refusée")
    except ValueError as exc:
        if "refusée" in str(exc):
            raise

    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    if forbidden_local_port and host in ("127.0.0.1", "localhost", "::1") and port == int(forbidden_local_port):
        raise ValueError("Boucle vers le serveur PolyVault 3D refusée")

    return f"{parsed.scheme}://{parsed.netloc}{parsed.path.rstrip('/')}"


def _load_raw_printers(config_path: Path) -> list[dict[str, Any]]:
    if not config_path.is_file():
        return []
    try:
        data = json.loads(config_path.read_text(encoding="utf-8"))
        if isinstance(data, list):
            return [x for x in data if isinstance(x, dict)]
    except Exception:
        pass
    return []


def _save_raw_printers(config_path: Path, printers: list[dict[str, Any]]) -> None:
    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(printers, indent=2, ensure_ascii=False), encoding="utf-8")


def list_network_printers(config_path: Path, *, mask_secret: bool = True) -> dict[str, Any]:
    items = _load_raw_printers(config_path)
    out: list[dict[str, Any]] = []
    for p in items:
        rec = {
            "id": str(p.get("id") or ""),
            "name": str(p.get("name") or "Klipper"),
            "protocol": str(p.get("protocol") or "moonraker"),
            "base_url": str(p.get("base_url") or ""),
            "plate_mm": str(p.get("plate_mm") or "350x350x350"),
            "slicer_profile": str(p.get("slicer_profile") or ""),
            "has_api_key": bool(str(p.get("api_key") or "").strip()),
        }
        if mask_secret:
            rec["api_key_masked"] = _mask_key(str(p.get("api_key") or ""))
        else:
            rec["api_key"] = str(p.get("api_key") or "")
        out.append(rec)
    return {"printers": out, "templates": NETWORK_PRINTER_TEMPLATES}


def save_network_printer(
    config_path: Path,
    payload: dict[str, Any],
    *,
    forbidden_local_port: int = 0,
) -> dict[str, Any]:
    name = str(payload.get("name") or "").strip()
    if not name:
        raise ValueError("Nom d'imprimante requis")
    base_url = validate_moonraker_url(str(payload.get("base_url") or ""), forbidden_local_port=forbidden_local_port)
    pid = str(payload.get("id") or "").strip() or f"prt_{secrets.token_hex(4)}"

    items = _load_raw_printers(config_path)
    existing = next((x for x in items if str(x.get("id")) == pid), None)
    new_key = payload.get("api_key")
    if new_key is None or str(new_key).startswith("••••"):
        final_key = str(existing.get("api_key") or "") if existing else ""
    else:
        final_key = str(new_key).strip()

    record = {
        "id": pid,
        "name": name,
        "protocol": str(payload.get("protocol") or "moonraker").strip().lower(),
        "base_url": base_url,
        "plate_mm": str(payload.get("plate_mm") or "350x350x350").strip(),
        "slicer_profile": str(payload.get("slicer_profile") or "").strip(),
        "api_key": final_key,
    }
    if existing is not None:
        items = [record if str(x.get("id")) == pid else x for x in items]
    else:
        items.append(record)
    _save_raw_printers(config_path, items)
    return list_network_printers(config_path, mask_secret=True)


def delete_network_printer(config_path: Path, printer_id: str) -> dict[str, Any]:
    items = _load_raw_printers(config_path)
    kept = [x for x in items if str(x.get("id")) != str(printer_id)]
    _save_raw_printers(config_path, kept)
    return list_network_printers(config_path, mask_secret=True)


def get_network_printer(config_path: Path, printer_id: str) -> dict[str, Any] | None:
    for p in _load_raw_printers(config_path):
        if str(p.get("id")) == str(printer_id):
            return p
    return None


def probe_moonraker_printer(printer: dict[str, Any], *, timeout: float = 3.0) -> dict[str, Any]:
    """Query Moonraker /printer/info and /printer/objects/query for live Klipper status & temperatures."""
    base = str(printer.get("base_url") or "").rstrip("/")
    headers: dict[str, str] = {"Accept": "application/json"}
    api_key = str(printer.get("api_key") or "").strip()
    if api_key:
        headers["X-Api-Key"] = api_key

    info_data: dict[str, Any] = {}
    try:
        req = urllib.request.Request(f"{base}/printer/info", headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            info_data = json.loads(resp.read().decode("utf-8", errors="replace")).get("result", {})
    except Exception as exc:
        return {
            "online": False,
            "state": "offline",
            "error": str(exc),
            "printer_id": printer.get("id", ""),
            "name": printer.get("name", ""),
        }

    temps: dict[str, Any] = {}
    try:
        q_url = f"{base}/printer/objects/query?print_stats&extruder&heater_bed"
        req2 = urllib.request.Request(q_url, headers=headers, method="GET")
        with urllib.request.urlopen(req2, timeout=timeout) as resp2:
            temps = json.loads(resp2.read().decode("utf-8", errors="replace")).get("result", {}).get("status", {})
    except Exception:
        temps = {}

    extruder = temps.get("extruder") or {}
    bed = temps.get("heater_bed") or {}
    pstats = temps.get("print_stats") or {}

    return {
        "online": True,
        "printer_id": printer.get("id", ""),
        "name": printer.get("name", ""),
        "state": str(info_data.get("state") or "ready"),
        "state_message": str(info_data.get("state_message") or ""),
        "hostname": str(info_data.get("hostname") or ""),
        "print_state": str(pstats.get("state") or "standby"),
        "current_file": str(pstats.get("filename") or ""),
        "extruder_temp": round(float(extruder.get("temperature", 0.0)), 1) if extruder else None,
        "extruder_target": round(float(extruder.get("target", 0.0)), 1) if extruder else None,
        "bed_temp": round(float(bed.get("temperature", 0.0)), 1) if bed else None,
        "bed_target": round(float(bed.get("target", 0.0)), 1) if bed else None,
    }


def upload_gcode_to_moonraker(
    printer: dict[str, Any],
    file_path: Path,
    filename: str,
    *,
    start_print: bool = False,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Upload a sliced .gcode/.gco/.bgcode file to Moonraker via RFC 7578 multipart/form-data."""
    ext = Path(filename).suffix.lower()
    if ext not in MOONRAKER_ALLOWED_EXTS:
        raise ValueError(
            "gcode_required: Klipper/Moonraker accepte uniquement les fichiers tranchés (.gcode, .gco, .bgcode). "
            "Ouvrez d'abord ce modèle dans OrcaSlicer / Bambu Studio."
        )
    if not file_path.is_file():
        raise FileNotFoundError(f"Fichier introuvable : {file_path}")

    raw_bytes = file_path.read_bytes()
    safe_name = Path(filename).name.replace('"', "_").replace("\r", "").replace("\n", "")
    boundary = f"----PolyVaultMoonraker{secrets.token_hex(12)}"

    chunks: list[bytes] = []
    for field_name, field_val in (("root", "gcodes"), ("print", "true" if start_print else "false")):
        chunks.append(
            (
                f"--{boundary}\r\n"
                f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
                f"{field_val}\r\n"
            ).encode("utf-8")
        )
    chunks.append(
        (
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="file"; filename="{safe_name}"\r\n'
            f"Content-Type: application/octet-stream\r\n\r\n"
        ).encode("utf-8")
    )
    chunks.append(raw_bytes)
    chunks.append(f"\r\n--{boundary}--\r\n".encode("utf-8"))
    body = b"".join(chunks)

    base = str(printer.get("base_url") or "").rstrip("/")
    headers = {
        "Content-Type": f"multipart/form-data; boundary={boundary}",
        "Content-Length": str(len(body)),
    }
    api_key = str(printer.get("api_key") or "").strip()
    if api_key:
        headers["X-Api-Key"] = api_key

    req = urllib.request.Request(f"{base}/server/files/upload", data=body, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp_raw = resp.read().decode("utf-8", errors="replace")
            try:
                parsed = json.loads(resp_raw)
            except Exception:
                parsed = {"raw": resp_raw}
            return {
                "ok": True,
                "printer_id": printer.get("id", ""),
                "printer_name": printer.get("name", ""),
                "filename": safe_name,
                "started": bool(start_print),
                "size_bytes": len(raw_bytes),
                "response": parsed,
            }
    except urllib.error.HTTPError as exc:
        err_body = exc.read().decode("utf-8", errors="replace")[:300]
        raise RuntimeError(f"Erreur Moonraker HTTP {exc.code}: {err_body}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"Imprimante Moonraker injoignable : {exc.reason}") from exc
