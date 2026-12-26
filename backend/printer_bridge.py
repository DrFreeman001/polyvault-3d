"""Direct Klipper / Moonraker & Bambu Lab LAN Network Printer Bridge (Voron 2.4 R2, RatRig V-Core 4.1, Bambu X1C / H2D-X2D)."""

from __future__ import annotations

import ftplib
import io
import ipaddress
import json
import secrets
import socket
import ssl
import struct
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

MOONRAKER_ALLOWED_EXTS: frozenset[str] = frozenset({".gcode", ".gco", ".bgcode", ".ufp"})
BAMBU_ALLOWED_EXTS: frozenset[str] = frozenset({".3mf", ".gcode", ".gco"})

NETWORK_PRINTER_TEMPLATES: list[dict[str, Any]] = [
    {
        "template_id": "bambu_x2d_lan",
        "name": "Bambu Lab H2D / X2D (LAN)",
        "protocol": "bambu_lan",
        "base_url": "192.168.1.60",
        "host": "192.168.1.60",
        "plate_mm": "350x320x325",
        "slicer_profile": "Bambu Lab H2D / X2D",
    },
    {
        "template_id": "bambu_x1c_lan",
        "name": "Bambu Lab X1C (LAN)",
        "protocol": "bambu_lan",
        "base_url": "192.168.1.61",
        "host": "192.168.1.61",
        "plate_mm": "256x256x256",
        "slicer_profile": "Bambu Lab X1C",
    },
    {
        "template_id": "voron_24_350",
        "name": "Voron 2.4 R2 (350×350)",
        "protocol": "moonraker",
        "base_url": "http://voron350.local:7125",
        "host": "voron350.local",
        "plate_mm": "350x350x350",
        "slicer_profile": "Voron 2.4 350",
    },
    {
        "template_id": "ratrig_vcore41_500",
        "name": "RatRig V-Core 4.1 (500×500)",
        "protocol": "moonraker",
        "base_url": "http://ratrig500.local:7125",
        "host": "ratrig500.local",
        "plate_mm": "500x500x500",
        "slicer_profile": "RatRig V-Core 4.1 500",
    },
    {
        "template_id": "klipper_generic",
        "name": "Klipper / Moonraker (LAN)",
        "protocol": "moonraker",
        "base_url": "http://192.168.1.50:7125",
        "host": "192.168.1.50",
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


def validate_bambu_host(
    raw_host: str,
    *,
    mqtt_port: int = 8883,
    ftps_port: int = 990,
    forbidden_local_port: int = 0,
) -> str:
    """Validate a Bambu Lab LAN IP/hostname and block SSRF to link-local metadata or PolyVault's port."""
    raw = str(raw_host or "").strip()
    if not raw or any(ch in raw for ch in ("\r", "\n", "\x00", "@")):
        raise ValueError("Adresse IP ou hôte Bambu Lab LAN invalide")
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").strip().lower()
    else:
        # Handle optional host:port pasted by user
        if raw.count(":") == 1 and not raw.startswith("["):
            host = raw.split(":", 1)[0].strip().lower()
        else:
            host = raw.strip("[]").lower()
    if not host or "/" in host or "\\" in host or " " in host:
        raise ValueError("Adresse IP ou hôte Bambu Lab LAN invalide")

    try:
        ip_obj = ipaddress.ip_address(host)
        if ip_obj.is_link_local or str(ip_obj) == "169.254.169.254":
            raise ValueError("Adresse link-local / métadonnées refusée")
    except ValueError as exc:
        if "refusée" in str(exc):
            raise

    if forbidden_local_port and host in ("127.0.0.1", "localhost", "::1"):
        if int(forbidden_local_port) in (int(mqtt_port), int(ftps_port)):
            raise ValueError("Boucle vers le serveur PolyVault 3D refusée")

    return host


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
        proto = str(p.get("protocol") or "moonraker").strip().lower()
        rec: dict[str, Any] = {
            "id": str(p.get("id") or ""),
            "name": str(p.get("name") or ("Bambu Lab" if proto == "bambu_lan" else "Klipper")),
            "protocol": proto,
            "base_url": str(p.get("base_url") or ""),
            "host": str(p.get("host") or ""),
            "serial": str(p.get("serial") or ""),
            "mqtt_port": int(p.get("mqtt_port") or 8883),
            "ftps_port": int(p.get("ftps_port") or 990),
            "plate_mm": str(p.get("plate_mm") or ("256x256x256" if proto == "bambu_lan" else "350x350x350")),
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
    protocol = str(payload.get("protocol") or "moonraker").strip().lower()
    if protocol not in ("moonraker", "bambu_lan"):
        raise ValueError(f"Protocole d'imprimante non supporté : {protocol}")

    pid = str(payload.get("id") or "").strip() or f"prt_{secrets.token_hex(4)}"
    items = _load_raw_printers(config_path)
    existing = next((x for x in items if str(x.get("id")) == pid), None)
    new_key = payload.get("api_key")
    if new_key is None or str(new_key).startswith("••••"):
        final_key = str(existing.get("api_key") or "") if existing else ""
    else:
        final_key = str(new_key).strip()

    if protocol == "bambu_lan":
        mqtt_port = int(payload.get("mqtt_port") or 8883)
        ftps_port = int(payload.get("ftps_port") or 990)
        raw_host = str(payload.get("host") or payload.get("base_url") or "").strip()
        host = validate_bambu_host(
            raw_host,
            mqtt_port=mqtt_port,
            ftps_port=ftps_port,
            forbidden_local_port=forbidden_local_port,
        )
        serial = str(payload.get("serial") or "").strip()
        record = {
            "id": pid,
            "name": name,
            "protocol": "bambu_lan",
            "host": host,
            "base_url": f"bambu://{host}",
            "serial": serial,
            "mqtt_port": mqtt_port,
            "ftps_port": ftps_port,
            "plate_mm": str(payload.get("plate_mm") or "256x256x256").strip(),
            "slicer_profile": str(payload.get("slicer_profile") or "Bambu Lab").strip(),
            "api_key": final_key,
        }
    else:
        base_url = validate_moonraker_url(str(payload.get("base_url") or ""), forbidden_local_port=forbidden_local_port)
        parsed = urlparse(base_url)
        record = {
            "id": pid,
            "name": name,
            "protocol": "moonraker",
            "host": (parsed.hostname or "").strip().lower(),
            "base_url": base_url,
            "serial": "",
            "mqtt_port": 8883,
            "ftps_port": 990,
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
            "protocol": "moonraker",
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
        "protocol": "moonraker",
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


# ---------------------------------------------------------------------------
# Pure-Python Bambu Lab LAN Protocol (MQTT v3.1.1 over TLS 8883 + Implicit FTPS 990)
# ---------------------------------------------------------------------------


def _mqtt_encode_str(text: str) -> bytes:
    raw = text.encode("utf-8")
    return struct.pack("!H", len(raw)) + raw


def _mqtt_encode_remaining_length(n: int) -> bytes:
    out = bytearray()
    while True:
        byte = n % 128
        n //= 128
        if n > 0:
            byte |= 0x80
        out.append(byte)
        if n == 0:
            break
    return bytes(out)


def _mqtt_recv_exact(sock: socket.socket, count: int) -> bytes:
    buf = bytearray()
    while len(buf) < count:
        chunk = sock.recv(count - len(buf))
        if not chunk:
            raise ConnectionError("Connexion MQTT fermée par l'imprimante")
        buf.extend(chunk)
    return bytes(buf)


def _mqtt_read_packet(sock: socket.socket) -> tuple[int, bytes]:
    hdr = _mqtt_recv_exact(sock, 1)[0]
    mult = 1
    rem_len = 0
    for _ in range(4):
        b = _mqtt_recv_exact(sock, 1)[0]
        rem_len += (b & 0x7F) * mult
        if (b & 0x80) == 0:
            break
        mult *= 128
    payload = _mqtt_recv_exact(sock, rem_len) if rem_len > 0 else b""
    return hdr, payload


def probe_bambu_lan_printer(printer: dict[str, Any], *, timeout: float = 3.5) -> dict[str, Any]:
    """Connect over TLS MQTT (port 8883) to a Bambu Lab LAN printer (X1C, H2D/X2D) for live telemetry."""
    host = str(printer.get("host") or "").strip()
    if not host:
        raw_u = str(printer.get("base_url") or "")
        host = urlparse(raw_u).hostname or raw_u
    port = int(printer.get("mqtt_port") or 8883)
    access_code = str(printer.get("api_key") or "").strip()
    serial = str(printer.get("serial") or "").strip()

    if not access_code:
        return {
            "online": False,
            "protocol": "bambu_lan",
            "state": "offline",
            "error": "Code d'accès LAN Bambu requis (8 caractères)",
            "printer_id": printer.get("id", ""),
            "name": printer.get("name", ""),
        }

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    raw_sock: socket.socket | None = None
    tls_sock: ssl.SSLSocket | None = None
    try:
        raw_sock = socket.create_connection((host, port), timeout=timeout)
        tls_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        tls_sock.settimeout(timeout)

        # 1. MQTT 3.1.1 CONNECT (username="bblp", password=access_code)
        var_hdr = _mqtt_encode_str("MQTT") + bytes([0x04, 0xC2]) + struct.pack("!H", 15)
        client_id = f"polyvault_{secrets.token_hex(3)}"
        conn_payload = _mqtt_encode_str(client_id) + _mqtt_encode_str("bblp") + _mqtt_encode_str(access_code)
        body = var_hdr + conn_payload
        tls_sock.sendall(bytes([0x10]) + _mqtt_encode_remaining_length(len(body)) + body)

        hdr, resp = _mqtt_read_packet(tls_sock)
        if (hdr & 0xF0) != 0x20 or len(resp) < 2:
            raise RuntimeError("Réponse MQTT CONNACK invalide")
        if resp[1] != 0:
            msg = "Code d'accès LAN Bambu invalide" if resp[1] in (4, 5) else f"MQTT CONNACK refusé (code {resp[1]})"
            return {
                "online": False,
                "protocol": "bambu_lan",
                "state": "offline",
                "error": msg,
                "printer_id": printer.get("id", ""),
                "name": printer.get("name", ""),
            }

        # 2. SUBSCRIBE to device/{serial or +}/report
        sub_topic = f"device/{serial}/report" if serial else "device/+/report"
        sub_body = struct.pack("!H", 1) + _mqtt_encode_str(sub_topic) + bytes([0x00])
        tls_sock.sendall(bytes([0x82]) + _mqtt_encode_remaining_length(len(sub_body)) + sub_body)

        # 3. Request immediate full telemetry snapshot when serial is known
        if serial:
            req_topic = f"device/{serial}/request"
            req_json = json.dumps({"pushing": {"sequence_id": "0", "command": "pushall"}}).encode("utf-8")
            pub_body = _mqtt_encode_str(req_topic) + req_json
            tls_sock.sendall(bytes([0x30]) + _mqtt_encode_remaining_length(len(pub_body)) + pub_body)

        merged_print: dict[str, Any] = {}
        deadline = time.monotonic() + max(1.0, timeout)
        while time.monotonic() < deadline:
            remaining = max(0.2, deadline - time.monotonic())
            tls_sock.settimeout(remaining)
            try:
                p_hdr, p_body = _mqtt_read_packet(tls_sock)
            except (TimeoutError, socket.timeout):
                break
            pkt_type = p_hdr & 0xF0
            if pkt_type == 0x30 and len(p_body) >= 2:
                tlen = struct.unpack("!H", p_body[:2])[0]
                offset = 2 + tlen
                qos = (p_hdr >> 1) & 0x03
                if qos > 0:
                    offset += 2
                try:
                    msg_obj = json.loads(p_body[offset:].decode("utf-8", errors="replace"))
                    if isinstance(msg_obj, dict) and isinstance(msg_obj.get("print"), dict):
                        merged_print.update(msg_obj["print"])
                        if any(k in merged_print for k in ("gcode_state", "nozzle_temper", "bed_temper")):
                            break
                except Exception:
                    continue

        try:
            tls_sock.sendall(b"\xe0\x00")
        except Exception:
            pass

        gcode_state = str(merged_print.get("gcode_state") or "IDLE")
        ext_temp = merged_print.get("nozzle_temper")
        ext_target = merged_print.get("nozzle_target_temper")
        ext2_temp: float | None = None
        # Dual-nozzle Bambu Lab H2D / X2D reports extruder.info list when available
        extruder_block = merged_print.get("extruder")
        if isinstance(extruder_block, dict) and isinstance(extruder_block.get("info"), list):
            infos = extruder_block["info"]
            if len(infos) >= 2 and isinstance(infos[1], dict):
                raw_t2 = infos[1].get("temp")
                if raw_t2 is not None:
                    try:
                        # H2D/X2D may pack integer temp or lower 16 bits
                        val2 = float(raw_t2 & 0xFFFF) if isinstance(raw_t2, int) and raw_t2 > 1000 else float(raw_t2)
                        ext2_temp = round(val2, 1)
                    except Exception:
                        pass

        bed_temp = merged_print.get("bed_temper")
        bed_target = merged_print.get("bed_target_temper")
        chamber_temp = merged_print.get("chamber_temper")
        mc_pct = merged_print.get("mc_percent")
        rem_min = merged_print.get("mc_remaining_time")

        return {
            "online": True,
            "protocol": "bambu_lan",
            "printer_id": printer.get("id", ""),
            "name": printer.get("name", ""),
            "state": gcode_state.lower(),
            "print_state": gcode_state,
            "current_file": str(merged_print.get("subtask_name") or merged_print.get("gcode_file") or ""),
            "progress_pct": int(mc_pct) if mc_pct is not None else None,
            "remaining_min": int(rem_min) if rem_min is not None else None,
            "extruder_temp": round(float(ext_temp), 1) if ext_temp is not None else None,
            "extruder_target": round(float(ext_target), 1) if ext_target is not None else None,
            "extruder2_temp": ext2_temp,
            "bed_temp": round(float(bed_temp), 1) if bed_temp is not None else None,
            "bed_target": round(float(bed_target), 1) if bed_target is not None else None,
            "chamber_temp": round(float(chamber_temp), 1) if chamber_temp is not None else None,
        }
    except Exception as exc:
        return {
            "online": False,
            "protocol": "bambu_lan",
            "state": "offline",
            "error": str(exc),
            "printer_id": printer.get("id", ""),
            "name": printer.get("name", ""),
        }
    finally:
        for s in (tls_sock, raw_sock):
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass


class _ImplicitFTP_TLS(ftplib.FTP_TLS):
    """Implicit FTPS (port 990) client tailored for Bambu Lab LAN printers (PASV IP fix + TLS session reuse)."""

    def connect(self, host: str = "", port: int = 990, timeout: float = -999, source_address: Any = None) -> str:
        if host != "":
            self.host = host
        if port > 0:
            self.port = port
        if timeout != -999:
            self.timeout = timeout
        if source_address is not None:
            self.source_address = source_address
        self.af = socket.AF_INET
        raw = socket.create_connection((self.host, self.port), self.timeout, source_address=self.source_address)
        self.sock = self.context.wrap_socket(raw, server_hostname=self.host)
        self.file = self.sock.makefile("r", encoding=self.encoding)
        self.welcome = self.getresp()
        return self.welcome

    def makepasv(self) -> tuple[str, int]:
        pasv_host, pasv_port = super().makepasv()
        # Bambu LAN firmware frequently replies with 0.0.0.0 or internal IP in PASV
        if pasv_host in ("0.0.0.0", "127.0.0.1", "") or pasv_host != self.host:
            return self.host, pasv_port
        return pasv_host, pasv_port

    def ntransfercmd(self, cmd: str, rest: Any = None) -> tuple[socket.socket, int | None]:
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            session = getattr(self.sock, "session", None)
            conn = self.context.wrap_socket(conn, server_hostname=self.host, session=session)
        return conn, size


def upload_file_to_bambu_lan(
    printer: dict[str, Any],
    file_path: Path,
    filename: str,
    *,
    timeout: float = 45.0,
) -> dict[str, Any]:
    """Upload a .3mf / .gcode file to a Bambu Lab LAN printer over Implicit FTPS (port 990)."""
    ext = Path(filename).suffix.lower()
    if ext not in BAMBU_ALLOWED_EXTS:
        raise ValueError(
            "bambu_format_required: Bambu Lab LAN accepte les fichiers .3mf, .gcode et .gco. "
            "Exportez ou tranchez d'abord le modèle en .3mf."
        )
    if not file_path.is_file():
        raise FileNotFoundError(f"Fichier introuvable : {file_path}")

    host = str(printer.get("host") or "").strip()
    if not host:
        raw_u = str(printer.get("base_url") or "")
        host = urlparse(raw_u).hostname or raw_u
    port = int(printer.get("ftps_port") or 990)
    access_code = str(printer.get("api_key") or "").strip()
    if not access_code:
        raise ValueError("Code d'accès LAN Bambu requis (8 caractères)")

    raw_bytes = file_path.read_bytes()
    safe_name = Path(filename).name.replace('"', "_").replace("\r", "").replace("\n", "")

    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE

    ftp = _ImplicitFTP_TLS(context=ctx)
    remote_path = f"/cache/{safe_name}"
    try:
        ftp.connect(host=host, port=port, timeout=timeout)
        ftp.login(user="bblp", passwd=access_code)
        ftp.prot_p()
        try:
            ftp.storbinary(f"STOR {remote_path}", io.BytesIO(raw_bytes))
        except ftplib.error_perm:
            remote_path = f"/{safe_name}"
            ftp.storbinary(f"STOR {remote_path}", io.BytesIO(raw_bytes))
        try:
            ftp.quit()
        except Exception:
            ftp.close()
        return {
            "ok": True,
            "protocol": "bambu_lan",
            "printer_id": printer.get("id", ""),
            "printer_name": printer.get("name", ""),
            "filename": safe_name,
            "remote_path": remote_path,
            "started": False,
            "size_bytes": len(raw_bytes),
        }
    except Exception as exc:
        try:
            ftp.close()
        except Exception:
            pass
        raise RuntimeError(f"Échec envoi FTPS Bambu Lab LAN ({host}:{port}) : {exc}") from exc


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
                "protocol": "moonraker",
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


def probe_network_printer(printer: dict[str, Any], *, timeout: float = 3.5) -> dict[str, Any]:
    """Dispatch live status probe to Moonraker/Klipper or Bambu Lab LAN."""
    if str(printer.get("protocol") or "moonraker").strip().lower() == "bambu_lan":
        return probe_bambu_lan_printer(printer, timeout=timeout)
    return probe_moonraker_printer(printer, timeout=timeout)


def upload_to_network_printer(
    printer: dict[str, Any],
    file_path: Path,
    filename: str,
    *,
    start_print: bool = False,
    timeout: float = 35.0,
) -> dict[str, Any]:
    """Dispatch file upload to Moonraker/Klipper or Bambu Lab LAN."""
    if str(printer.get("protocol") or "moonraker").strip().lower() == "bambu_lan":
        return upload_file_to_bambu_lan(printer, file_path, filename, timeout=timeout)
    return upload_gcode_to_moonraker(printer, file_path, filename, start_print=start_print, timeout=timeout)
