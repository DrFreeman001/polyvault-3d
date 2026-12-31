"""Multi-threaded HTTP + REST JSON API server for PolyVault 3D."""

from __future__ import annotations

import base64
import gzip
import hashlib
import hmac
import importlib
import inspect
import ipaddress
import json
import math
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import tempfile
import threading
import time
from datetime import datetime, timezone
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

from backend import __version__
from backend import ai_classifier as _ai_classifier_mod
from backend import draco_engine as _draco_engine_mod
from backend import thumbnails as _thumbnails_mod
from backend.ai_classifier import AIBatchManager, classify_shape_with_ai, load_ai_config, save_ai_config
from backend.ai_studio import STUDIO_PRESETS, enhance_studio_image, get_ai_studio_capabilities
from backend.archive_vfs import is_virtual_archive_path, materialize_model_path, split_archive_path
from backend.database import LibraryDatabase
from backend.draco_engine import DracoBatchManager, DracoEncodeSettings, estimate_draco_savings
from backend.formats import list_formats_grouped
from backend.gpu_runtime import detect_gpu_inventory, load_gpu_config, save_gpu_config
from backend.gpu_thumbnailer import reset_wgpu_thumbnailer
from backend.integrations import (
    convert_model_to_bytes,
    list_external_apps,
    open_models_in_app,
    save_external_apps_config,
)
from backend.mesh_doctor import audit_mesh_printability, repair_model_mesh
from backend.organizer import (
    execute_physical_organize,
    list_organize_journals,
    preview_physical_organize,
    undo_physical_organize,
)
from backend.parametric import MAX_PARAMETRIC_SOURCE_BYTES, evaluate_parametric_file
from backend.parsers import ParsedModel, _finalize_scene_metrics, export_preview_cache, parse_3d_file
from backend.printer_bridge import (
    delete_network_printer,
    get_network_printer,
    list_network_printers,
    probe_network_printer,
    save_network_printer,
    upload_to_network_printer,
)
from backend.printers import list_printer_presets
from backend.scanner import (
    THUMB_RENDER_VER,
    ScanManager,
    browse_directory,
    build_classifier_adapter,
    export_organized_library,
    list_system_drives,
    model_needs_thumbnail_regen,
)
from backend.thumbnails import generate_model_thumbnail, render_multiview_sheet_png, set_gpu_config_path
from backend.watcher import FolderWatchManager
from backend.windows_context_menu import (
    get_context_menu_status,
    install_context_menu,
    uninstall_context_menu,
)
from backend.windows_thumbnails import (
    get_thumbnail_provider_status,
    install_thumbnail_provider,
    uninstall_thumbnail_provider,
)


def _win32_select_in_explorer(norm_path: str) -> bool:
    """Select an existing file or folder in Windows Explorer via SHOpenFolderAndSelectItems (immune to spaces/commas)."""
    if os.name != "nt":
        return False
    try:
        import ctypes

        ole32 = ctypes.windll.ole32
        shell32 = ctypes.windll.shell32
        shell32.ILCreateFromPathW.argtypes = [ctypes.c_wchar_p]
        shell32.ILCreateFromPathW.restype = ctypes.c_void_p
        shell32.ILFree.argtypes = [ctypes.c_void_p]
        shell32.ILFree.restype = None
        shell32.SHOpenFolderAndSelectItems.argtypes = [
            ctypes.c_void_p,
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.c_ulong,
        ]
        shell32.SHOpenFolderAndSelectItems.restype = ctypes.c_long

        hr_init = ole32.CoInitializeEx(None, 0x2)  # COINIT_APARTMENTTHREADED
        pidl = None
        try:
            pidl = shell32.ILCreateFromPathW(norm_path)
            if not pidl:
                return False
            hr = shell32.SHOpenFolderAndSelectItems(pidl, 0, None, 0)
            return hr == 0
        finally:
            if pidl:
                shell32.ILFree(pidl)
            if hr_init in (0, 1):
                ole32.CoUninitialize()
    except Exception:
        return False


def _reveal_path_on_windows(target: Path, *, dry_run: bool = False) -> tuple[bool, dict[str, Any]]:
    """Reveal a file in Windows Explorer without list2cmdline /select, quoting corruption."""
    norm_path = os.path.normpath(str(target))
    if any(ch in norm_path for ch in ("\x00", "\r", "\n", '"')):
        return False, {"error": "Chemin invalide / Invalid path", "path": norm_path}

    cmd = f'explorer.exe /select,"{norm_path}"'
    if dry_run or os.name != "nt":
        return True, {"ok": True, "command": cmd, "path": norm_path}

    p = Path(norm_path)
    try:
        exists = p.exists()
    except OSError:
        exists = False

    if exists:
        if not _win32_select_in_explorer(norm_path):
            explorer_exe = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "explorer.exe")
            # Raw command line string avoids subprocess.list2cmdline quoting "/select,..." before the comma
            subprocess.Popen(f'"{explorer_exe}" /select,"{norm_path}"')
        return True, {"ok": True, "command": cmd, "path": norm_path, "selected": True}

    # Walk up at most 3 parent directories if the file was deleted/moved
    anc = p.parent
    for _ in range(3):
        try:
            if anc and anc != anc.parent and anc.is_dir():
                anc_str = os.path.normpath(str(anc))
                os.startfile(anc_str)  # type: ignore[attr-defined]
                return True, {"ok": True, "command": cmd, "path": anc_str, "opened_parent": True}
        except OSError:
            pass
        if not anc or anc == anc.parent:
            break
        anc = anc.parent

    return False, {
        "error": "Fichier ou dossier introuvable sur le disque / File or folder not found on disk",
        "path": norm_path,
    }


MIME_MAP: dict[str, str] = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".mjs": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".wasm": "application/wasm",
    ".glb": "model/gltf-binary",
    ".gltf": "model/gltf+json",
    ".png": "image/png",
    ".webp": "image/webp",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


_VALID_HOSTNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*$")
_TAILSCALE_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")
_SAFE_CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline' 'unsafe-eval' blob:; "
    "style-src 'self' 'unsafe-inline'; "
    "img-src 'self' data: blob:; "
    "connect-src 'self' blob:; "
    "font-src 'self' data:; "
    "worker-src 'self' blob:; "
    "object-src 'none'; "
    "frame-ancestors 'self'"
)


class _MalformedJSONError(ValueError):
    """Raised when an HTTP request body is not valid JSON."""


def _optional_attr(module_name: str, attr_name: str) -> Any:
    try:
        mod = importlib.import_module(module_name)
    except Exception:
        return None
    return getattr(mod, attr_name, None)


def _is_valid_lan_or_tailscale_host(host_only: str) -> bool:
    cleaned = host_only.strip().lower()
    if not cleaned:
        return False
    bare = cleaned[1:-1] if cleaned.startswith("[") and cleaned.endswith("]") else cleaned
    if not bare:
        return False

    raw_allowed = os.environ.get("POLYVAULT_ALLOWED_HOSTS", "")
    if raw_allowed:
        explicit = {item.strip().lower() for item in raw_allowed.split(",") if item.strip()}
        if bare in explicit:
            return True

    try:
        ip = ipaddress.ip_address(bare)
        if ip.is_loopback or ip.is_private or ip.is_link_local:
            return True
        if isinstance(ip, ipaddress.IPv4Address) and ip in _TAILSCALE_CGNAT_NET:
            return True
        return False
    except ValueError:
        pass

    if not _VALID_HOSTNAME_RE.match(bare):
        return False
    if bare.endswith((".ts.net", ".local", ".lan", ".home.arpa")):
        return True
    if "." not in bare:
        return True
    return False


def _fallback_estimate_filament_and_cost(
    volume_cm3: float,
    area_cm2: float,
    *,
    material: str = "PLA",
    infill_pct: float = 15.0,
    wall_thickness_mm: float = 1.2,
    cost_per_kg: float | None = None,
) -> dict[str, Any]:
    profiles = {
        "PLA": (1.24, 22.0),
        "PETG": (1.27, 24.0),
        "ASA": (1.07, 29.0),
        "TPU": (1.21, 34.0),
        "ABS": (1.04, 23.0),
    }
    mat = (material or "PLA").strip().upper()
    density, default_eur = profiles.get(mat, profiles["PLA"])
    eur_kg = float(cost_per_kg) if cost_per_kg is not None else default_eur
    vol = max(0.0, float(volume_cm3 or 0.0))
    area = max(0.0, float(area_cm2 or 0.0))
    infill = max(0.0, min(100.0, float(infill_pct or 15.0)))
    shell_cm3 = min(vol, area * (max(0.4, float(wall_thickness_mm or 1.2)) / 10.0))
    interior_cm3 = max(0.0, vol - shell_cm3)
    effective_cm3 = round(shell_cm3 + interior_cm3 * (infill / 100.0), 3)
    grams = round(effective_cm3 * density, 2)
    meters_175mm = round(effective_cm3 / 2.40528, 2)
    estimated_cost_eur = round((grams / 1000.0) * eur_kg, 2)
    estimated_print_minutes = max(1, int(round(effective_cm3 * 2.4))) if effective_cm3 > 0 else 0
    return {
        "material": mat,
        "infill_pct": infill,
        "effective_cm3": effective_cm3,
        "grams": grams,
        "meters_175mm": meters_175mm,
        "estimated_cost_eur": estimated_cost_eur,
        "estimated_print_minutes": estimated_print_minutes,
    }


def _fallback_create_catalog_backup(db_path: Path, dest_dir: Path, *, max_keep: int = 5) -> dict[str, Any]:
    dest_dir.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_gz = dest_dir / f"polyvault_backup_{ts}.db.gz"
    models_count = 0
    with tempfile.TemporaryDirectory() as tmp:
        tmp_db = Path(tmp) / "snapshot.db"
        src = sqlite3.connect(str(db_path))
        dst = sqlite3.connect(str(tmp_db))
        try:
            src.backup(dst)
            row = dst.execute("SELECT COUNT(*) FROM models WHERE is_missing = 0").fetchone()
            models_count = int(row[0]) if row else 0
        finally:
            dst.close()
            src.close()
        with tmp_db.open("rb") as f_in, gzip.open(out_gz, "wb", compresslevel=6) as f_out:
            while chunk := f_in.read(65536):
                f_out.write(chunk)
    digest = hashlib.sha256(out_gz.read_bytes()).hexdigest()
    created_iso = datetime.now(timezone.utc).isoformat()
    all_snaps = sorted(dest_dir.glob("polyvault_backup_*.db.gz"), key=lambda p: p.name, reverse=True)
    for old in all_snaps[max_keep:]:
        try:
            old.unlink()
        except OSError:
            pass
    return {
        "ok": True,
        "backup_path": str(out_gz),
        "filename": out_gz.name,
        "size_bytes": out_gz.stat().st_size,
        "sha256": digest,
        "models_count": models_count,
        "created_at_iso": created_iso,
    }


class PolyVaultHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def server_bind(self) -> None:
        if os.name == "nt" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def __init__(
        self,
        server_address: tuple[str, int],
        handler_cls: type[BaseHTTPRequestHandler],
        *,
        db: LibraryDatabase,
        scanner: ScanManager,
        data_dir: Path,
        frontend_dir: Path,
    ) -> None:
        self.db = db
        self.scanner = scanner
        self.data_dir = Path(data_dir)
        self.frontend_dir = Path(frontend_dir)
        self.api_token: str = secrets.token_urlsafe(32)
        self.draco_manager = DracoBatchManager(self.db, self.data_dir)
        self.ai_batch_manager = AIBatchManager(self.db, self.data_dir)
        self.active_clients: dict[str, float] = {}
        self.auto_exit_on_close: bool = False
        self._lifecycle_lock = threading.Lock()
        self._parametric_locks_guard = threading.Lock()
        self._parametric_locks: dict[int, threading.Lock] = {}
        self._session_file = self.data_dir / ".server_session.json"
        self.watcher = FolderWatchManager(
            get_folders_fn=lambda: [f["path"] for f in self.db.list_watched_folders() if f.get("enabled")],
            on_folder_changed_fn=lambda folder: self.scanner.scan_folder_quick(folder),
            is_busy_fn=lambda: self.scanner.get_status().get("status") in ("scanning", "paused", "cancelling"),
            target_subtrees=True,
        )
        super().__init__(server_address, handler_cls)
        self._write_session_file()
        self.watcher.start()

    def get_parametric_lock(self, model_id: int) -> threading.Lock:
        with self._parametric_locks_guard:
            lk = self._parametric_locks.get(int(model_id))
            if lk is None:
                lk = threading.Lock()
                self._parametric_locks[int(model_id)] = lk
            return lk

    def _write_session_file(self) -> None:
        try:
            host = self.server_address[0] or "127.0.0.1"
            port = int(self.server_address[1])
            payload = {"url": f"http://{host}:{port}", "pid": os.getpid(), "token": self.api_token}
            self._session_file.parent.mkdir(parents=True, exist_ok=True)
            self._session_file.write_text(json.dumps(payload), encoding="utf-8")
        except OSError:
            pass

    def server_close(self) -> None:
        try:
            if getattr(self, "draco_manager", None) is not None:
                self.draco_manager.cancel()
        except Exception:
            pass
        try:
            if getattr(self, "ai_batch_manager", None) is not None:
                self.ai_batch_manager.cancel()
        except Exception:
            pass
        try:
            if getattr(self, "_session_file", None) is not None and self._session_file.is_file():
                self._session_file.unlink()
        except OSError:
            pass
        try:
            if getattr(self, "watcher", None) is not None:
                self.watcher.stop()
        finally:
            try:
                self.db.close()
            finally:
                super().server_close()


def _sanitize_json_value(obj: Any) -> Any:
    """Recursively replace non-finite floats (NaN/Inf) with None so JSON is always RFC 8259 valid."""
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, dict):
        return {k: _sanitize_json_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_sanitize_json_value(v) for v in obj]
    if isinstance(obj, tuple):
        return [_sanitize_json_value(v) for v in obj]
    return obj


def _is_derived_stale(derived_path: Path, model: dict[str, Any]) -> bool:
    """Return True if derived asset does not exist or predates the model's current mtime_ns."""
    try:
        if not derived_path.is_file():
            return True
        src_mtime_ns = int(model.get("mtime_ns") or 0)
        if src_mtime_ns > 0 and derived_path.stat().st_mtime_ns < src_mtime_ns:
            return True
    except OSError:
        return True
    return False


class PolyVaultHandler(BaseHTTPRequestHandler):
    server: PolyVaultHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_security_headers(self) -> None:
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Content-Security-Policy", _SAFE_CSP_HEADER)

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(_sanitize_json_value(data), ensure_ascii=False, allow_nan=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_bytes(self, data: bytes, content_type: str, cache_control: str = "no-cache") -> None:
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", cache_control)
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_attachment(self, data: bytes, content_type: str, filename: str) -> None:
        clean_name = "".join(ch for ch in str(filename or "download") if ord(ch) >= 0x20 and ord(ch) != 0x7F).strip()
        if not clean_name:
            clean_name = "download"
        ascii_fallback = re.sub(r'[^A-Za-z0-9._ -]+', "_", clean_name).strip(" .") or "download"
        utf8_name = quote(clean_name, safe="")
        try:
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{utf8_name}',
            )
            self.send_header("Cache-Control", "no-store")
            self._send_security_headers()
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 25 * 1024 * 1024))
        if not raw.strip():
            return {}
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _MalformedJSONError(f"Corps JSON invalide: {exc}") from exc
        if not isinstance(parsed, dict):
            raise _MalformedJSONError("Le corps JSON doit être un objet")
        return parsed

    def _extract_request_host_only(self) -> str:
        host_hdr = (self.headers.get("Host") or "").strip()
        if not host_hdr:
            return ""
        if host_hdr.startswith("["):
            bracket_end = host_hdr.find("]")
            return host_hdr[: bracket_end + 1].lower() if bracket_end != -1 else host_hdr.lower()
        if ":" in host_hdr:
            return host_hdr.rsplit(":", 1)[0].lower()
        return host_hdr.lower()

    def _is_lan_exec_blocked(self) -> bool:
        if os.environ.get("POLYVAULT_LAN_ALLOW_EXEC") == "1":
            return False
        client_ip = str(self.client_address[0] if self.client_address else "").strip()
        if client_ip:
            try:
                if not ipaddress.ip_address(client_ip).is_loopback:
                    return True
            except ValueError:
                return True
        host_only = self._extract_request_host_only()
        return host_only not in ("127.0.0.1", "localhost", "::1", "[::1]")

    def _enforce_request_security(self, *, mutating: bool, is_api: bool) -> bool:
        """Guard against DNS rebinding, cross-site requests, and CSRF on the HTTP server."""
        port = int(self.server.server_address[1])
        bind_host = str(self.server.server_address[0] or "127.0.0.1").strip()
        allow_lan = os.environ.get("POLYVAULT_ALLOW_LAN") == "1" or bind_host == "0.0.0.0"
        allowed_hosts = {"127.0.0.1", "localhost", "::1", "[::1]"}

        host_hdr = (self.headers.get("Host") or "").strip()
        if not host_hdr:
            self._send_json({"error": "Host requis"}, HTTPStatus.FORBIDDEN)
            return False
        if host_hdr.startswith("["):
            bracket_end = host_hdr.find("]")
            host_only = host_hdr[: bracket_end + 1].lower() if bracket_end != -1 else host_hdr.lower()
            port_part = host_hdr[bracket_end + 2 :] if bracket_end != -1 and host_hdr[bracket_end + 1 : bracket_end + 2] == ":" else ""
        elif ":" in host_hdr:
            host_only, port_part = host_hdr.rsplit(":", 1)
            host_only = host_only.lower()
        else:
            host_only, port_part = host_hdr.lower(), ""

        if allow_lan:
            if host_only not in allowed_hosts and not _is_valid_lan_or_tailscale_host(host_only):
                self._send_json({"error": "Host non autorisé"}, HTTPStatus.FORBIDDEN)
                return False
            if port_part:
                if not port_part.isdigit():
                    self._send_json({"error": "Port Host non autorisé"}, HTTPStatus.FORBIDDEN)
                    return False
                is_ts = host_only.endswith(".ts.net")
                if int(port_part) != port and not (is_ts and int(port_part) in (80, 443)):
                    self._send_json({"error": "Port Host non autorisé"}, HTTPStatus.FORBIDDEN)
                    return False
        else:
            if host_only not in allowed_hosts:
                self._send_json({"error": "Host non autorisé"}, HTTPStatus.FORBIDDEN)
                return False
            if port_part and (not port_part.isdigit() or int(port_part) != port):
                self._send_json({"error": "Port Host non autorisé"}, HTTPStatus.FORBIDDEN)
                return False

        if is_api or mutating:
            sec_fetch_site = (self.headers.get("Sec-Fetch-Site") or "").strip().lower()
            if sec_fetch_site == "cross-site":
                self._send_json({"error": "Requête cross-site refusée"}, HTTPStatus.FORBIDDEN)
                return False
            origin = (self.headers.get("Origin") or "").strip()
            if origin:
                if origin.lower() == "null":
                    self._send_json({"error": "Origin nul refusé"}, HTTPStatus.FORBIDDEN)
                    return False
                parsed_o = urlparse(origin)
                o_host = (parsed_o.hostname or "").lower()
                o_port = parsed_o.port or (443 if parsed_o.scheme == "https" else 80)
                if allow_lan:
                    bare_host = host_only[1:-1] if host_only.startswith("[") and host_only.endswith("]") else host_only
                    expected_ports = {port}
                    if port_part and port_part.isdigit():
                        expected_ports.add(int(port_part))
                    if bare_host.endswith(".ts.net") or parsed_o.scheme == "https":
                        expected_ports.update({80, 443})
                    if parsed_o.scheme not in ("http", "https") or o_host != bare_host or o_port not in expected_ports:
                        self._send_json({"error": "Origin non autorisé"}, HTTPStatus.FORBIDDEN)
                        return False
                else:
                    if parsed_o.scheme not in ("http", "https") or o_host not in ("127.0.0.1", "localhost", "::1") or o_port != port:
                        self._send_json({"error": "Origin non autorisé"}, HTTPStatus.FORBIDDEN)
                        return False

        if mutating:
            if self.command in ("POST", "PATCH"):
                ctype = (self.headers.get("Content-Type") or "").strip().lower()
                if not ctype.startswith("application/json"):
                    self._send_json({"error": "Content-Type application/json requis"}, HTTPStatus.UNSUPPORTED_MEDIA_TYPE)
                    return False
            supplied = (self.headers.get("X-PolyVault-Token") or "").strip()
            if not supplied or not hmac.compare_digest(supplied, self.server.api_token):
                self._send_json({"error": "Jeton CSRF invalide ou manquant"}, HTTPStatus.FORBIDDEN)
                return False

        return True

    def _serve_static(self, rel_path: str) -> None:
        clean = unquote(rel_path).lstrip("/")
        if not clean or clean == "/":
            clean = "index.html"
        root = self.server.frontend_dir.resolve()
        target = (root / clean).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            self._send_json({"error": "Chemin interdit"}, HTTPStatus.FORBIDDEN)
            return
        if not target.is_file():
            self._send_json({"error": "Fichier introuvable"}, HTTPStatus.NOT_FOUND)
            return
        ct = MIME_MAP.get(target.suffix.lower(), "application/octet-stream")
        if clean == "index.html":
            html = target.read_text(encoding="utf-8")
            meta_tag = f'<meta name="polyvault-token" content="{self.server.api_token}" />'
            if "</head>" in html:
                html = html.replace("</head>", f"  {meta_tag}\n</head>", 1)
            self._send_bytes(html.encode("utf-8"), ct, cache_control="no-store")
            return
        cache = "public, max-age=3600" if "/vendor/" in f"/{clean}" else "no-cache"
        self._send_bytes(target.read_bytes(), ct, cache_control=cache)

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        qs = parse_qs(parsed_url.query)

        if not self._enforce_request_security(mutating=False, is_api=path.startswith("/api/")):
            return

        if path == "/favicon.ico":
            self.send_response(HTTPStatus.NO_CONTENT)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return

        if not path.startswith("/api/"):
            self._serve_static(path)
            return

        try:
            if path == "/api/health":
                self._send_json({"status": "ok", "app": "PolyVault 3D", "version": __version__})
            elif path == "/api/dashboard":
                self._send_json(self.server.db.get_dashboard_summary())
            elif path == "/api/drives":
                overrides = self.server.db.list_storage_overrides()
                self._send_json({"drives": list_system_drives(overrides=overrides), "overrides": overrides})
            elif path == "/api/printers":
                self._send_json(list_printer_presets())
            elif path == "/api/storage/tiers":
                self._send_json({"overrides": self.server.db.list_storage_overrides()})
            elif path == "/api/ai/config":
                self._send_json(load_ai_config(self.server.data_dir / "ai_config.json", mask_secret=True))
            elif path == "/api/ai/ollama/status":
                cfg = load_ai_config(self.server.data_dir / "ai_config.json", mask_secret=True)
                base_url = qs.get("base_url", [""])[0] or cfg.get("base_url") or "http://127.0.0.1:11434"
                probe_fn = getattr(_ai_classifier_mod, "probe_ollama_local", None)
                if callable(probe_fn):
                    self._send_json(probe_fn(base_url=base_url))
                else:
                    self._send_json({
                        "online": False,
                        "base_url": base_url,
                        "models": [],
                        "vision_models": [],
                        "recommended_model": "",
                    })
            elif path == "/api/ai/suggest-rules":
                suggest_fn = getattr(_ai_classifier_mod, "suggest_rules_from_locked_models", None)
                light_fn = getattr(self.server.db, "get_models_light_for_analytics", None)
                models = (
                    light_fn(limit=200_000)
                    if callable(light_fn)
                    else self.server.db.query_models({"limit": 10000}).get("items", [])
                )
                existing = {str(r.get("pattern") or "").strip().lower() for r in self.server.db.list_rules()}
                suggestions = suggest_fn(models, existing_patterns=existing) if callable(suggest_fn) else []
                self._send_json({"suggestions": suggestions, "total": len(suggestions)})
            elif path == "/api/formats":
                self._send_json({"groups": list_formats_grouped()})
            elif path == "/api/fs/browse":
                target = qs.get("path", [""])[0]
                self._send_json(browse_directory(target))
            elif path == "/api/scan/status":
                self._send_json(self.server.scanner.get_status())
            elif path == "/api/projects":
                self._send_json({"projects": self.server.db.get_projects_summary()})
            elif path == "/api/duplicates":
                strategy = qs.get("strategy", ["nas_first"])[0]
                self._send_json(self.server.db.get_duplicates_summary(strategy=strategy))
            elif path == "/api/duplicates/quarantine":
                list_q_fn = getattr(self.server.db, "list_quarantined_models", None)
                items = list_q_fn() if callable(list_q_fn) else []
                self._send_json({"items": items, "total": len(items)})
            elif path == "/api/kits":
                material = qs.get("material", ["PLA"])[0] or "PLA"
                infill_pct = float(qs.get("infill_pct", ["15"])[0] or 15.0)
                light_fn = getattr(self.server.db, "get_models_light_for_analytics", None)
                models = (
                    light_fn(limit=200_000)
                    if callable(light_fn)
                    else self.server.db.query_models({"limit": 10000}).get("items", [])
                )
                kits_fn = _optional_attr("backend.production_kits", "build_production_kits_summary")
                if callable(kits_fn):
                    kits = kits_fn(models, material=material, infill_pct=infill_pct)
                else:
                    grouped: dict[str, list[dict[str, Any]]] = {}
                    for m in models:
                        key = str(m.get("parent_dir") or m.get("project_name") or "root")
                        grouped.setdefault(key, []).append(m)
                    kits = [
                        {
                            "kit_key": k,
                            "project_name": Path(k).name or k,
                            "folder_path": k,
                            "drive": items[0].get("drive", ""),
                            "total_files": len(items),
                            "source_parts_count": len(items),
                            "sliced_plates_count": 0,
                            "total_grams": 0.0,
                            "total_cost_eur": 0.0,
                            "recommended_printer_id": "",
                            "recommended_printer_name": "",
                            "part_ids": [int(it["id"]) for it in items],
                        }
                        for k, items in grouped.items()
                    ]
                    kits.sort(key=lambda item: item["total_files"], reverse=True)
                self._send_json({"kits": kits, "total": len(kits), "material": material, "infill_pct": infill_pct})
            elif path == "/api/backups":
                backup_dir = self.server.data_dir / "backups"
                list_fn = _optional_attr("backend.backup_sync", "list_catalog_backups")
                if callable(list_fn):
                    backups = list_fn(backup_dir)
                elif backup_dir.is_dir():
                    backups = [
                        {
                            "filename": p.name,
                            "backup_path": str(p),
                            "size_bytes": p.stat().st_size,
                        }
                        for p in sorted(backup_dir.glob("polyvault_backup_*.db.gz"), key=lambda x: x.name, reverse=True)
                    ]
                else:
                    backups = []
                self._send_json({"backups": backups, "backup_dir": str(backup_dir)})
            elif path == "/api/draco/cold-campaign":
                min_size_mb = float(qs.get("min_size_mb", ["5.0"])[0] or 5.0)
                min_age_days = int(qs.get("min_age_days", ["30"])[0] or 30)
                tier_filter = qs.get("tier", ["nas"])[0] or "nas"
                profile = qs.get("profile", ["lossless"])[0] or "lossless"
                plan_fn = getattr(_draco_engine_mod, "plan_nas_cold_draco_campaign", None)
                if callable(plan_fn):
                    light_fn = getattr(self.server.db, "get_models_light_for_analytics", None)
                    models = (
                        light_fn(limit=200_000)
                        if callable(light_fn)
                        else self.server.db.query_models({"limit": 10000}).get("items", [])
                    )
                    self._send_json(
                        plan_fn(
                            models,
                            min_size_mb=min_size_mb,
                            min_age_days=min_age_days,
                            tier_filter=tier_filter,
                            profile=profile,
                        )
                    )
                else:
                    self._send_json({
                        "eligible_count": 0,
                        "current_bytes": 0,
                        "estimated_after_bytes": 0,
                        "estimated_saved_bytes": 0,
                        "estimated_saved_gb": 0.0,
                        "by_drive": {},
                        "model_ids": [],
                        "candidates": [],
                    })
            elif path == "/api/system/gpu":
                gpu_cfg_path = self.server.data_dir / "gpu_config.json"
                set_gpu_config_path(gpu_cfg_path)
                refresh = qs.get("refresh", ["0"])[0] in ("1", "true", "yes")
                inv = detect_gpu_inventory(load_gpu_config(gpu_cfg_path), refresh=refresh)
                inv["studio_presets"] = STUDIO_PRESETS
                inv["ai_studio"] = get_ai_studio_capabilities(self.server.data_dir / "ai_config.json", gpu_cfg_path)
                self._send_json(inv)
            elif path == "/api/system/cache-stats":
                def _scan_dir_stats(target_dir: Path) -> tuple[int, int]:
                    count = 0
                    total_bytes = 0
                    if target_dir.is_dir():
                        try:
                            with os.scandir(target_dir) as it:
                                for entry in it:
                                    try:
                                        if entry.is_file(follow_symlinks=False):
                                            count += 1
                                            total_bytes += int(entry.stat(follow_symlinks=False).st_size)
                                    except OSError:
                                        pass
                        except OSError:
                            pass
                    return count, total_bytes

                n1, b1 = _scan_dir_stats(Path(self.server.scanner.cache_dir))
                n2, b2 = _scan_dir_stats(Path(self.server.scanner.thumbs_dir))
                db_path = Path(self.server.db.db_path)
                try:
                    b3 = int(db_path.stat().st_size) if db_path.is_file() else 0
                except OSError:
                    b3 = 0
                self._send_json({
                    "ok": True,
                    "preview_cache_files": n1,
                    "preview_cache_bytes": b1,
                    "thumbnails_files": n2,
                    "thumbnails_bytes": b2,
                    "db_size_bytes": b3,
                })
            elif path == "/api/system/update-check":
                edition = qs.get("edition", ["general"])[0] or "general"
                check_fn = _optional_attr("backend.auto_updater", "check_github_update")
                if callable(check_fn):
                    self._send_json(check_fn(__version__, edition=edition))
                else:
                    self._send_json({
                        "ok": False,
                        "update_available": False,
                        "current_version": __version__,
                        "latest_version": __version__,
                        "edition": edition,
                        "asset_name": "",
                        "download_url": "",
                        "sha256": "",
                        "release_url": "",
                        "error": "updater_unavailable",
                    })
            elif path == "/api/collections":
                self._send_json({"collections": self.server.db.list_collections()})
            elif path == "/api/rules":
                self._send_json({"rules": self.server.db.list_rules()})
            elif path == "/api/folders":
                drive = qs.get("drive", [""])[0]
                prefix = qs.get("prefix", [""])[0]
                self._send_json(self.server.db.get_folder_tree(drive=drive, prefix=prefix))
            elif path == "/api/smart-views":
                self._send_json({"smart_views": self.server.db.list_smart_views()})
            elif path == "/api/watcher":
                active = bool(self.server.watcher and self.server.watcher._thread and self.server.watcher._thread.is_alive())
                self._send_json({"folders": self.server.db.list_watched_folders(), "active": active})
            elif path == "/api/integrations":
                apps = list_external_apps(self.server.data_dir / "integrations.json")
                self._send_json({"apps": apps})
            elif path == "/api/integrations/context-menu":
                self._send_json(get_context_menu_status())
            elif path == "/api/integrations/explorer-thumbnails":
                self._send_json(get_thumbnail_provider_status())
            elif path == "/api/draco/status":
                self._send_json(self.server.draco_manager.get_status())
            elif path == "/api/ai/batch/status":
                self._send_json(self.server.ai_batch_manager.get_status())
            elif path == "/api/printers/network":
                self._send_json(list_network_printers(self.server.data_dir / "network_printers.json", mask_secret=True))
            elif path == "/api/organizer/history":
                self._send_json({"batches": list_organize_journals(self.server.data_dir / "organize_journals")})
            elif path == "/api/lifecycle/status":
                now = time.monotonic()
                with self.server._lifecycle_lock:
                    active = sum(1 for ts in self.server.active_clients.values() if now - ts < 30.0)
                    auto_exit = bool(self.server.auto_exit_on_close)
                self._send_json({"active_clients": active, "auto_exit_on_close": auto_exit, "pid": os.getpid()})
            elif path == "/api/models":
                filters: dict[str, Any] = {}
                for key in ("q", "theme", "project", "drive", "folder_prefix", "ext", "family", "tag", "sort"):
                    if key in qs and qs[key][0]:
                        filters[key] = qs[key][0]
                if qs.get("collection_id", [""])[0]:
                    filters["collection_id"] = int(qs["collection_id"][0])
                if qs.get("favorites_only", [""])[0] in ("1", "true", "yes"):
                    filters["favorites_only"] = True
                if qs.get("duplicates_only", [""])[0] in ("1", "true", "yes"):
                    filters["duplicates_only"] = True
                if qs.get("watertight_only", [""])[0] in ("1", "true", "yes"):
                    filters["watertight_only"] = True
                if qs.get("offline_only", [""])[0] in ("1", "true", "yes"):
                    filters["offline_only"] = True
                if qs.get("min_max_dim_mm", [""])[0]:
                    filters["min_max_dim_mm"] = float(qs["min_max_dim_mm"][0])
                if qs.get("recent_days", [""])[0]:
                    filters["recent_days"] = float(qs["recent_days"][0])
                if qs.get("plate_mm", [""])[0]:
                    parts = [float(x) for x in qs["plate_mm"][0].split("x") if x.strip()]
                    if len(parts) == 3:
                        filters["max_dim_mm"] = tuple(parts)
                if qs.get("limit", [""])[0]:
                    filters["limit"] = int(qs["limit"][0])
                if qs.get("offset", [""])[0]:
                    filters["offset"] = int(qs["offset"][0])
                self._send_json(self.server.db.query_models(filters))
            elif path.startswith("/api/models/"):
                self._handle_model_get(path, qs)
            else:
                self._send_json({"error": "Endpoint inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_model_get(self, path: str, qs: dict[str, list[str]]) -> None:
        parts = [p for p in path.split("/") if p]
        # ['api', 'models', '<id>', optional_sub]
        if len(parts) < 3 or not parts[2].isdigit():
            self._send_json({"error": "ID modèle invalide"}, HTTPStatus.BAD_REQUEST)
            return
        model_id = int(parts[2])
        model = self.server.db.get_model(model_id)
        if not model:
            self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
            return

        if len(parts) == 3:
            self._send_json(model)
            return

        sub = parts[3]
        if sub == "thumbnail":
            req_lang = (
                "en"
                if str(qs.get("lang", [""])[0] or self.headers.get("Accept-Language", "fr")).strip().lower().startswith("en")
                else "fr"
            )
            thumb_ver = THUMB_RENDER_VER

            def _resolve_tpath(m_row: dict[str, Any]) -> Path | None:
                tp = Path(m_row["thumb_path"]) if m_row.get("thumb_path") else None
                if tp and not tp.is_file():
                    alt_webp = tp.with_suffix(".webp")
                    alt_png = tp.with_suffix(".png")
                    if alt_webp.is_file():
                        return alt_webp
                    if alt_png.is_file():
                        return alt_png
                return tp

            def _needs_regen(m_row: dict[str, Any], tp: Path | None) -> bool:
                return model_needs_thumbnail_regen(m_row, bool(tp and tp.is_file()), thumb_ver)

            def _send_dynamic_fallback_card(m_row: dict[str, Any]) -> None:
                from backend.thumbnails import _render_vector_card

                em = m_row.get("extra_meta") if isinstance(m_row.get("extra_meta"), dict) else {}
                p_raw = str(m_row.get("path") or "")
                base_p = split_archive_path(p_raw)[0] if is_virtual_archive_path(p_raw) else Path(p_raw)
                try:
                    base_exists = bool(p_raw) and base_p.is_file()
                except OSError:
                    base_exists = False
                if m_row.get("is_missing") or not base_exists:
                    status_kind: str | None = "missing"
                elif em.get("large_file_deferred") or em.get("large_archive_deferred"):
                    status_kind = "deferred"
                elif str(m_row.get("family") or "") == "cad_brep" or str(m_row.get("ext") or "").lower() in (".scad", ".pycad"):
                    status_kind = None
                else:
                    status_kind = "unavailable"
                fallback_parsed = ParsedModel(
                    ext=str(m_row.get("ext") or ".stl"),
                    family=str(m_row.get("family") or "maker_mesh"),
                    extra_meta=em,
                )
                card_img = _render_vector_card(
                    fallback_parsed,
                    256,
                    transparent=True,
                    status_kind=status_kind,
                    lang=req_lang,
                )
                import io as _io

                buf = _io.BytesIO()
                card_img.save(buf, format="PNG", compress_level=1)
                self._send_bytes(buf.getvalue(), "image/png", cache_control="no-store")

            tpath = _resolve_tpath(model)
            if _needs_regen(model, tpath):
                with self.server.scanner._get_thumb_model_lock(model_id):
                    fresh = self.server.db.get_model(model_id) or model
                    model = fresh
                    tpath = _resolve_tpath(fresh)
                    if _needs_regen(fresh, tpath):
                        extra_meta = fresh.get("extra_meta") if isinstance(fresh.get("extra_meta"), dict) else {}
                        expected_path = str(fresh.get("path") or "")
                        expected_size = int(fresh.get("size_bytes") or 0)
                        expected_mtime = int(fresh.get("mtime_ns") or 0)
                        attempt_sig = f"{thumb_ver}:{expected_mtime}"
                        target_tpath = (
                            tpath
                            if (tpath and tpath.parent.is_dir())
                            else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
                        )
                        tmp_tpath = target_tpath.with_name(
                            f"{target_tpath.stem}.{secrets.token_hex(6)}.tmp{target_tpath.suffix}"
                        )
                        try:
                            with materialize_model_path(expected_path) as src:
                                parsed = parse_3d_file(src, bulk_scan=True) if src.is_file() else None
                            has_embedded = bool(parsed is not None and parsed.embedded_thumb_png)
                            has_real_render = bool(
                                parsed is not None
                                and (parsed.face_count > 0 or parsed.vertex_count > 0 or has_embedded)
                            )
                            new_meta = dict(extra_meta)
                            if parsed is not None:
                                new_meta.update(parsed.extra_meta or {})
                            new_meta["fast_catalog_pending"] = None
                            new_meta["thumb_attempt_sig"] = attempt_sig
                            if has_real_render and parsed is not None:
                                generate_model_thumbnail(parsed, tmp_tpath, size=512)
                                if tmp_tpath.is_file():
                                    new_meta["large_file_deferred"] = None
                                    new_meta["thumb_ver"] = thumb_ver
                                    new_meta["has_embedded_thumb"] = True if has_embedded else None
                                    if new_meta.get("sampled_large_mesh"):
                                        new_meta["surfel_ver"] = thumb_ver
                                    accepted = self.server.db.complete_pending_thumbnail(
                                        model_id,
                                        geometry_patch={
                                            "vertex_count": parsed.vertex_count,
                                            "face_count": parsed.face_count,
                                            "body_count": parsed.body_count,
                                            "is_watertight": parsed.is_watertight,
                                            "is_point_cloud": parsed.is_point_cloud,
                                            "dim_x": parsed.dim_x,
                                            "dim_y": parsed.dim_y,
                                            "dim_z": parsed.dim_z,
                                            "volume_cm3": parsed.volume_cm3,
                                            "area_cm2": parsed.area_cm2,
                                            "can_render_3d": parsed.can_render_3d,
                                            "thumb_path": str(target_tpath),
                                            "extra_meta": new_meta,
                                        },
                                        expected_path=expected_path,
                                        expected_size=expected_size,
                                        expected_mtime=expected_mtime,
                                    )
                                    if accepted:
                                        os.replace(str(tmp_tpath), str(target_tpath))
                                        tpath = target_tpath
                                        model = self.server.db.get_model(model_id) or fresh
                            else:
                                # Record terminal attempt signature so permanently deferred/corrupt files do not loop
                                new_meta["has_embedded_thumb"] = None
                                self.server.db.complete_pending_thumbnail(
                                    model_id,
                                    geometry_patch={"extra_meta": new_meta},
                                    expected_path=expected_path,
                                    expected_size=expected_size,
                                    expected_mtime=expected_mtime,
                                )
                                model = self.server.db.get_model(model_id) or fresh
                        except Exception:
                            try:
                                self.server.db.complete_pending_thumbnail(
                                    model_id,
                                    geometry_patch={
                                        "extra_meta": {
                                            "thumb_attempt_sig": attempt_sig,
                                            "fast_catalog_pending": None,
                                        }
                                    },
                                    expected_path=expected_path,
                                    expected_size=expected_size,
                                    expected_mtime=expected_mtime,
                                )
                            except Exception:
                                pass
                        finally:
                            try:
                                if tmp_tpath.is_file():
                                    tmp_tpath.unlink()
                            except OSError:
                                pass

            em_cur = model.get("extra_meta") if isinstance(model.get("extra_meta"), dict) else {}
            is_custom_thumb = "custom" in str(model.get("thumb_path") or "").lower()
            has_real_visual = (
                int(model.get("face_count") or 0) > 0
                or int(model.get("vertex_count") or 0) > 0
                or bool(model.get("is_point_cloud"))
                or bool(em_cur.get("has_embedded_thumb"))
                or str(model.get("ext") or "").lower() in (".blend", ".gcode", ".gco", ".bgcode")
                or is_custom_thumb
            )
            if model.get("is_missing") or (not has_real_visual) or not tpath or not tpath.is_file():
                try:
                    _send_dynamic_fallback_card(model)
                    return
                except Exception:
                    pass
            if tpath and tpath.is_file():
                ct = MIME_MAP.get(tpath.suffix.lower(), "image/png")
                self._send_bytes(tpath.read_bytes(), ct, cache_control="no-cache")
            else:
                self._send_json({"error": "Miniature indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "hover-sprite.webp":
            cache_key = Path(model["thumb_path"]).stem if model.get("thumb_path") else f"model_{model_id}"
            sprite_path = self.server.scanner.thumbs_dir / f"{cache_key}_hover4.webp"
            if _is_derived_stale(sprite_path, model):
                gen_sprite = getattr(_thumbnails_mod, "generate_hover_sprite_webp", None)
                if callable(gen_sprite):
                    tmp_sprite = sprite_path.with_name(f"{sprite_path.stem}.{secrets.token_hex(6)}.tmp.webp")
                    try:
                        with materialize_model_path(model["path"]) as src:
                            parsed = parse_3d_file(src) if src.is_file() else None
                        if parsed is not None:
                            sprite_path.parent.mkdir(parents=True, exist_ok=True)
                            gen_sprite(parsed, tmp_sprite)
                            if tmp_sprite.is_file():
                                os.replace(str(tmp_sprite), str(sprite_path))
                    except (OSError, ValueError):
                        pass
                    finally:
                        try:
                            if tmp_sprite.is_file():
                                tmp_sprite.unlink()
                        except OSError:
                            pass
            if sprite_path.is_file():
                self._send_bytes(sprite_path.read_bytes(), "image/webp", cache_control="private, max-age=3600")
            else:
                self._send_json({"error": "Sprite 4 angles indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "cost-estimate":
            material = qs.get("material", ["PLA"])[0] or "PLA"
            infill_pct = float(qs.get("infill_pct", ["15"])[0] or 15.0)
            wall_mm = float(qs.get("wall_thickness_mm", ["1.2"])[0] or 1.2)
            raw_cost = qs.get("cost_per_kg", [""])[0]
            cost_per_kg = float(raw_cost) if raw_cost else None
            est_fn = _optional_attr("backend.production_kits", "estimate_filament_and_cost")
            tel_fn = _optional_attr("backend.production_kits", "extract_sliced_telemetry")
            if callable(est_fn):
                estimate = est_fn(
                    float(model.get("volume_cm3") or 0.0),
                    float(model.get("area_cm2") or 0.0),
                    material=material,
                    infill_pct=infill_pct,
                    wall_thickness_mm=wall_mm,
                    cost_per_kg=cost_per_kg,
                )
            else:
                estimate = _fallback_estimate_filament_and_cost(
                    float(model.get("volume_cm3") or 0.0),
                    float(model.get("area_cm2") or 0.0),
                    material=material,
                    infill_pct=infill_pct,
                    wall_thickness_mm=wall_mm,
                    cost_per_kg=cost_per_kg,
                )
            telemetry: dict[str, Any] = {"kind": "source_model"}
            if callable(tel_fn) and not is_virtual_archive_path(model["path"]):
                p = Path(model["path"])
                if p.is_file():
                    try:
                        telemetry = tel_fn(p)
                    except Exception:
                        telemetry = {"kind": "source_model"}
            self._send_json({"ok": True, "model_id": model_id, "estimate": estimate, "telemetry": telemetry})
        elif sub == "multiview.png":
            base_thumb = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
            mv_path = base_thumb.parent / f"{base_thumb.stem}_mv.png"
            if _is_derived_stale(mv_path, model):
                tmp_mv = mv_path.with_name(f"{mv_path.stem}.{secrets.token_hex(6)}.tmp.png")
                try:
                    with materialize_model_path(model["path"]) as src:
                        parsed = parse_3d_file(src) if src.is_file() else None
                    if parsed is not None:
                        mv_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp_mv.write_bytes(render_multiview_sheet_png(parsed, size=512))
                        os.replace(str(tmp_mv), str(mv_path))
                except (OSError, ValueError):
                    pass
                finally:
                    try:
                        if tmp_mv.is_file():
                            tmp_mv.unlink()
                    except OSError:
                        pass
            if mv_path.is_file():
                self._send_bytes(mv_path.read_bytes(), "image/png", cache_control="no-cache")
            else:
                self._send_json({"error": "Planche multi-vues indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "convert":
            target = qs.get("target", qs.get("format", ["stl"]))[0]
            try:
                data_bytes, mime_type, out_filename = convert_model_to_bytes(model, target)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                return
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                return
            self._send_attachment(data_bytes, mime_type, out_filename)
        elif sub == "preview.glb":
            draft_id = (qs.get("draft", [""])[0] or "").strip()
            if draft_id:
                if not re.fullmatch(r"[0-9a-f]{8,32}", draft_id):
                    self._send_json({"error": "Identifiant de brouillon invalide"}, HTTPStatus.BAD_REQUEST)
                    return
                draft_path = self.server.scanner.cache_dir / f"draft_{model_id}_{draft_id}.glb"
                if draft_path.is_file():
                    self._send_bytes(draft_path.read_bytes(), "model/gltf-binary", cache_control="no-store")
                else:
                    self._send_json({"error": "Aperçu brouillon indisponible"}, HTTPStatus.NOT_FOUND)
                return

            gpath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            need_regen = (
                gpath is None
                or gpath.suffix.lower() != ".glb"
                or _is_derived_stale(gpath, model)
            )
            if need_regen:
                target_glb = (
                    gpath
                    if (gpath is not None and gpath.suffix.lower() == ".glb")
                    else (self.server.scanner.cache_dir / f"model_{model_id}.glb")
                )
                regenerated: Path | None = None
                try:
                    with materialize_model_path(model["path"]) as src:
                        if src.is_file():
                            parsed_p = parse_3d_file(src, cache_glb_path=None)
                            if parsed_p.can_render_3d:
                                regenerated = export_preview_cache(parsed_p, target_glb)
                except (OSError, ValueError):
                    regenerated = None
                if regenerated is not None and regenerated.is_file():
                    gpath = regenerated
                elif target_glb.is_file() and not _is_derived_stale(target_glb, model):
                    gpath = target_glb
                else:
                    gpath = None
            if gpath and gpath.is_file():
                self._send_bytes(gpath.read_bytes(), "model/gltf-binary", cache_control="private, max-age=300")
            else:
                self._send_json({"error": "Aperçu 3D indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "pointcloud.json":
            ppath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if ppath and not str(ppath).endswith(".pc.json"):
                ppath = ppath.with_suffix(".pc.json")
            if ppath is None or _is_derived_stale(ppath, model):
                base_glb = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                regenerated_pc: Path | None = None
                try:
                    with materialize_model_path(model["path"]) as src:
                        if src.is_file():
                            parsed_pc = parse_3d_file(src, cache_glb_path=None)
                            if parsed_pc.can_render_3d:
                                regenerated_pc = export_preview_cache(parsed_pc, base_glb)
                except (OSError, ValueError):
                    regenerated_pc = None
                ppath = regenerated_pc if (regenerated_pc is not None and regenerated_pc.is_file()) else None
            if ppath and ppath.is_file():
                self._send_bytes(ppath.read_bytes(), "application/json; charset=utf-8")
            else:
                self._send_json({"error": "Nuage de points indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "parametric-source":
            if model["ext"].lower() not in (".scad", ".pycad"):
                self._send_json({"error": "Ce modèle n'est pas un script CAO paramétrique"}, HTTPStatus.BAD_REQUEST)
                return
            editable = not is_virtual_archive_path(model["path"])
            try:
                with materialize_model_path(model["path"]) as src:
                    if not src.is_file():
                        self._send_json({"error": "Fichier source absent"}, HTTPStatus.NOT_FOUND)
                        return
                    raw_bytes = src.read_bytes()[: MAX_PARAMETRIC_SOURCE_BYTES + 1]
                    if len(raw_bytes) > MAX_PARAMETRIC_SOURCE_BYTES:
                        self._send_json(
                            {"error": f"Script trop volumineux (> {MAX_PARAMETRIC_SOURCE_BYTES // 1024} Ko)"},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    src_text = raw_bytes.decode("utf-8", errors="replace")
                    source_sha256 = hashlib.sha256(raw_bytes).hexdigest()
                    if editable:
                        try:
                            mtime_ns_str = str(int(src.stat().st_mtime_ns))
                        except OSError:
                            mtime_ns_str = str(int(model.get("mtime_ns") or 0))
                    else:
                        mtime_ns_str = str(int(model.get("mtime_ns") or 0))
                self._send_json({
                    "model_id": model_id,
                    "filename": model["filename"],
                    "ext": model["ext"],
                    "editable": editable,
                    "source_code": src_text,
                    "source_sha256": source_sha256,
                    "mtime_ns_str": mtime_ns_str,
                    "parameters": model.get("extra_meta", {}).get("parameters", []),
                })
            except (OSError, ValueError) as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        elif sub == "print-audit":
            try:
                audit = audit_mesh_printability(model["path"])
                self._send_json({"ok": True, "model_id": model_id, "audit": audit})
            except FileNotFoundError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            except ValueError as exc:
                self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        elif sub == "raw":
            try:
                with materialize_model_path(model["path"]) as src:
                    if src.is_file():
                        ct = MIME_MAP.get(src.suffix.lower(), "application/octet-stream")
                        self._send_bytes(src.read_bytes(), ct)
                        return
            except (OSError, ValueError):
                pass
            self._send_json({"error": "Fichier source absent"}, HTTPStatus.NOT_FOUND)
        else:
            self._send_json({"error": "Sous-ressource inconnue"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except _MalformedJSONError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        try:
            if path == "/api/scan/start":
                dedup_only = bool(body.get("dedup_only", False))
                if body.get("scan_all_drives"):
                    drives = [d["root"] for d in list_system_drives() if d.get("accessible")]
                    paths = drives
                else:
                    paths = [str(p) for p in body.get("paths", []) if str(p).strip()]
                if dedup_only and not paths:
                    paths = ["[Phase 3 Dedup]"]
                if not paths:
                    self._send_json({"error": "Aucun disque ou dossier sélectionné"}, HTTPStatus.BAD_REQUEST)
                    return
                scan_sig_params = inspect.signature(self.server.scanner.start_scan).parameters
                scan_kwargs: dict[str, Any] = {
                    "paths": paths,
                    "force_reindex": bool(body.get("force_reindex", False)),
                    "extra_exclusions": body.get("extra_exclusions", []),
                    "hydrate_cloud": bool(body.get("hydrate_cloud", False)),
                }
                if "fast_catalog" in scan_sig_params:
                    scan_kwargs["fast_catalog"] = bool(body.get("fast_catalog", False))
                if "dedup_only" in scan_sig_params:
                    scan_kwargs["dedup_only"] = dedup_only
                state = self.server.scanner.start_scan(**scan_kwargs)
                self._send_json(state)
            elif path == "/api/system/purge-preview-cache":
                cache_dir = Path(self.server.scanner.cache_dir)
                deleted_n = 0
                freed_b = 0
                if cache_dir.is_dir():
                    try:
                        with os.scandir(cache_dir) as it:
                            for entry in it:
                                try:
                                    if not entry.is_file(follow_symlinks=False):
                                        continue
                                    low_name = entry.name.lower()
                                    if not (low_name.endswith(".glb") or low_name.endswith(".pc.json")):
                                        continue
                                    fsize = int(entry.stat(follow_symlinks=False).st_size)
                                    os.unlink(entry.path)
                                    deleted_n += 1
                                    freed_b += fsize
                                except OSError:
                                    pass
                    except OSError:
                        pass
                clear_fn = getattr(self.server.db, "clear_preview_glb_paths", None)
                if callable(clear_fn):
                    clear_fn()
                self._send_json({"ok": True, "deleted_files": deleted_n, "freed_bytes": freed_b})
            elif path == "/api/scan/pause":
                pause_fn = getattr(self.server.scanner, "pause", None)
                state = pause_fn() if callable(pause_fn) else self.server.scanner.get_status()
                self._send_json(state)
            elif path == "/api/scan/resume":
                resume_fn = getattr(self.server.scanner, "resume", None)
                state = resume_fn() if callable(resume_fn) else self.server.scanner.get_status()
                self._send_json(state)
            elif path == "/api/thumbnails/prioritize":
                raw_ids = body.get("model_ids", [])
                ids: list[int] = []
                if isinstance(raw_ids, list):
                    for item in raw_ids:
                        if isinstance(item, bool):
                            continue
                        if isinstance(item, int):
                            ids.append(item)
                        elif isinstance(item, str) and item.strip().isdigit():
                            ids.append(int(item.strip()))
                prio_fn = getattr(self.server.scanner, "prioritize_thumbnails", None)
                res = prio_fn(ids) if callable(prio_fn) else {"ok": True, "pending": 0}
                self._send_json(res)
            elif path == "/api/storage/tiers":
                prefix = str(body.get("prefix", "")).strip()
                tier = str(body.get("tier", "local")).strip()
                label = str(body.get("label", "")).strip()
                if not prefix:
                    self._send_json({"error": "Chemin ou disque requis"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(self.server.db.set_storage_override(prefix, tier, label))
            elif path == "/api/duplicates/quarantine":
                ids = body.get("model_ids", [])
                verify_dups = bool(body.get("verify_duplicates", True))
                res = self.server.db.quarantine_models(
                    ids, self.server.data_dir / "quarantine", verify_duplicates=verify_dups
                )
                self._send_json(res)
            elif path == "/api/duplicates/auto-quarantine":
                strategy = str(body.get("strategy") or "nas_first").strip()
                summary = self.server.db.get_duplicates_summary(strategy=strategy)
                ids = [int(i) for i in (summary.get("auto_quarantine_ids") or []) if str(i).isdigit()]
                if not ids:
                    self._send_json({"ok": True, "strategy": strategy, "quarantined": 0, "model_ids": []})
                    return
                res = self.server.db.quarantine_models(
                    ids, self.server.data_dir / "quarantine", verify_duplicates=True
                )
                self._send_json({"ok": True, "strategy": strategy, "model_ids": ids, **res})
            elif path == "/api/duplicates/restore":
                ids = [int(i) for i in body.get("model_ids", []) if str(i).isdigit()]
                restore_fn = getattr(self.server.db, "restore_quarantined_models", None)
                if callable(restore_fn):
                    res = restore_fn(ids)
                    self._send_json({"ok": True, **res})
                else:
                    self._send_json({"ok": False, "restored": 0, "items": []})
            elif path == "/api/backups/create":
                if body.get("dest_dir") and self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : dest_dir arbitraire bloqué sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                dest_dir = Path(str(body.get("dest_dir"))) if body.get("dest_dir") else (self.server.data_dir / "backups")
                max_keep = max(1, min(50, int(body.get("max_keep") or 5)))
                create_fn = _optional_attr("backend.backup_sync", "create_catalog_backup")
                if callable(create_fn):
                    res = create_fn(self.server.db.db_path, dest_dir, max_keep=max_keep)
                else:
                    res = _fallback_create_catalog_backup(self.server.db.db_path, dest_dir, max_keep=max_keep)
                self._send_json(res)
            elif path.startswith("/api/models/") and path.endswith("/visual-pack"):
                model_id = int(path.split("/")[3])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                if body.get("output_dir") and self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : output_dir arbitraire bloqué sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                export_pack_fn = _optional_attr("backend.turntable_pack", "export_product_visual_pack")
                if not callable(export_pack_fn):
                    self._send_json({"error": "Module visual-pack indisponible"}, HTTPStatus.NOT_IMPLEMENTED)
                    return
                frames = max(4, min(60, int(body.get("frames") or 24)))
                size = max(256, min(1280, int(body.get("size") or 640)))
                out_dir = Path(str(body.get("output_dir"))) if body.get("output_dir") else (self.server.data_dir / "visual_packs" / f"model_{model_id}")
                out_dir.mkdir(parents=True, exist_ok=True)
                try:
                    with materialize_model_path(m["path"]) as src:
                        if not src.is_file():
                            self._send_json({"error": "Fichier source absent"}, HTTPStatus.NOT_FOUND)
                            return
                        parsed = parse_3d_file(src)
                    res = export_pack_fn(parsed, m, out_dir, frames=frames, size=size)
                    self._send_json(res)
                except (OSError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/system/gpu":
                gpu_cfg_path = self.server.data_dir / "gpu_config.json"
                cfg = save_gpu_config(gpu_cfg_path, body if isinstance(body, dict) else {})
                set_gpu_config_path(gpu_cfg_path)
                reset_wgpu_thumbnailer()
                inv = detect_gpu_inventory(cfg, refresh=True)
                inv["studio_presets"] = STUDIO_PRESETS
                self._send_json(inv)
            elif path == "/api/ai/config":
                self._send_json(save_ai_config(self.server.data_dir / "ai_config.json", body))
            elif path == "/api/models/batch-ai-classify":
                ids = body.get("model_ids", [])
                apply_theme = bool(body.get("apply", True))
                cfg = load_ai_config(self.server.data_dir / "ai_config.json", mask_secret=False)
                results = []
                for mid in ids[:30]:
                    m = self.server.db.get_model(int(mid))
                    if not m:
                        continue
                    parsed = None
                    try:
                        with materialize_model_path(m["path"]) as src:
                            parsed = parse_3d_file(src) if src.is_file() else None
                    except (OSError, ValueError):
                        parsed = None
                    ai_res = classify_shape_with_ai(m, parsed, cfg)
                    self.server.db.update_model_ai_meta(int(mid), ai_res, apply_theme=apply_theme)
                    results.append({"id": int(mid), **ai_res})
                self._send_json({"processed": len(results), "results": results})
            elif path.startswith("/api/models/") and path.endswith("/ai-classify"):
                model_id = int(path.split("/")[3])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                cfg = load_ai_config(self.server.data_dir / "ai_config.json", mask_secret=False)
                parsed = None
                try:
                    with materialize_model_path(m["path"]) as src:
                        parsed = parse_3d_file(src) if src.is_file() else None
                except (OSError, ValueError):
                    parsed = None
                ai_res = classify_shape_with_ai(m, parsed, cfg)
                updated_model = self.server.db.update_model_ai_meta(model_id, ai_res, apply_theme=bool(body.get("apply", True)))
                self._send_json({"ai": ai_res, "model": updated_model})
            elif path.startswith("/api/models/") and path.endswith("/parametric"):
                model_id = int(path.split("/")[3])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                if m["ext"].lower() not in (".scad", ".pycad"):
                    self._send_json({"error": "Ce modèle n'est pas un script CAO paramétrique"}, HTTPStatus.BAD_REQUEST)
                    return
                if m["ext"].lower() == ".pycad":
                    if is_virtual_archive_path(m["path"]):
                        self._send_json(
                            {"error": "Refus de sécurité : exécution interdite depuis une archive ZIP"},
                            HTTPStatus.FORBIDDEN,
                        )
                        return
                    if self._is_lan_exec_blocked():
                        self._send_json(
                            {"error": "Refus de sécurité : exécution Python .pycad bloquée sur le réseau LAN (définir POLYVAULT_LAN_ALLOW_EXEC=1 pour autoriser)"},
                            HTTPStatus.FORBIDDEN,
                        )
                        return
                    if not bool(body.get("confirm_execute", False)):
                        self._send_json(
                            {"error": "Confirmation explicite requise (confirm_execute=true) pour exécuter ce script Python"},
                            HTTPStatus.FORBIDDEN,
                        )
                        return
                raw_params = body.get("parameters", {})
                if isinstance(raw_params, list):
                    overrides = {
                        str(item["name"]): item["value"]
                        for item in raw_params
                        if isinstance(item, dict) and "name" in item and "value" in item
                    }
                elif isinstance(raw_params, dict):
                    overrides = dict(raw_params)
                else:
                    overrides = {}

                source_code = body.get("source_code")
                save_to_disk = bool(body.get("save_to_disk", False))
                if source_code is not None and not isinstance(source_code, str):
                    self._send_json({"error": "source_code doit être une chaîne UTF-8"}, HTTPStatus.BAD_REQUEST)
                    return
                if save_to_disk:
                    if is_virtual_archive_path(m["path"]):
                        self._send_json(
                            {"error": "Refus de sécurité : enregistrement impossible dans une archive"},
                            HTTPStatus.FORBIDDEN,
                        )
                        return
                    if not isinstance(source_code, str) or not source_code.strip():
                        self._send_json({"error": "Code source requis pour enregistrer"}, HTTPStatus.BAD_REQUEST)
                        return
                    if len(source_code.encode("utf-8")) > MAX_PARAMETRIC_SOURCE_BYTES:
                        self._send_json(
                            {"error": f"Script trop volumineux (> {MAX_PARAMETRIC_SOURCE_BYTES // 1024} Ko)"},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return

                pre_compile_mtime_ns: int | None = None
                pre_source_sha256: str = ""
                if not is_virtual_archive_path(m["path"]):
                    try:
                        disk_p = Path(m["path"])
                        pre_compile_mtime_ns = int(disk_p.stat().st_mtime_ns)
                        pre_source_sha256 = hashlib.sha256(disk_p.read_bytes()).hexdigest()
                    except OSError:
                        pre_compile_mtime_ns = None
                        pre_source_sha256 = ""

                with materialize_model_path(m["path"]) as src_path:
                    res = evaluate_parametric_file(
                        src_path,
                        overrides=overrides,
                        allow_subprocess=True,
                        source_override=source_code,
                    )

                scene = res.get("scene")
                if not res.get("ok") or scene is None or len(scene.geometry) == 0:
                    self._send_json(
                        {"ok": False, "error": res.get("error") or "Échec de compilation paramétrique"},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return

                extra_meta = dict(m.get("extra_meta", {}))
                extra_meta["parameters"] = res.get("parameters", [])
                extra_meta["parametric_engine"] = res.get("engine", "")
                extra_meta["execution_required"] = False
                extra_meta.update(res.get("cad_meta", {}))
                extra_meta.pop("parse_error", None)

                parsed_param = ParsedModel(ext=m["ext"], family=m["family"], extra_meta=extra_meta)
                _finalize_scene_metrics(
                    parsed_param,
                    scene,
                    override_vol_cm3=res.get("volume_cm3"),
                    override_area_cm2=res.get("area_cm2"),
                )

                # Unsaved live draft preview: export to isolated draft file without touching persistent GLB cache/DB
                if source_code is not None and not save_to_disk:
                    draft_token = secrets.token_hex(8)
                    draft_glb_path = self.server.scanner.cache_dir / f"draft_{model_id}_{draft_token}.glb"
                    exported_draft = export_preview_cache(parsed_param, draft_glb_path)
                    if exported_draft is None or not exported_draft.is_file():
                        self._send_json(
                            {"ok": False, "error": "Échec de génération de l'aperçu GLB brouillon"},
                            HTTPStatus.BAD_REQUEST,
                        )
                        return
                    preview_model = {
                        **m,
                        "vertex_count": parsed_param.vertex_count,
                        "face_count": parsed_param.face_count,
                        "body_count": parsed_param.body_count,
                        "is_watertight": parsed_param.is_watertight,
                        "dim_x": parsed_param.dim_x,
                        "dim_y": parsed_param.dim_y,
                        "dim_z": parsed_param.dim_z,
                        "volume_cm3": parsed_param.volume_cm3,
                        "area_cm2": parsed_param.area_cm2,
                        "preview_glb_path": str(exported_draft),
                        "extra_meta": extra_meta,
                    }
                    self._send_json({
                        "ok": True,
                        "saved": False,
                        "draft_preview_id": draft_token,
                        "preview_url": f"/api/models/{model_id}/preview.glb?draft={draft_token}",
                        "source_sha256": pre_source_sha256,
                        "mtime_ns_str": str(pre_compile_mtime_ns if pre_compile_mtime_ns is not None else int(m.get("mtime_ns") or 0)),
                        "parameters": res.get("parameters", []),
                        "volume_cm3": parsed_param.volume_cm3,
                        "area_cm2": parsed_param.area_cm2,
                        "dim_x": parsed_param.dim_x,
                        "dim_y": parsed_param.dim_y,
                        "dim_z": parsed_param.dim_z,
                        "model": preview_model,
                    })
                    return

                glb_path = (
                    Path(m["preview_glb_path"])
                    if m.get("preview_glb_path") and str(m["preview_glb_path"]).lower().endswith(".glb")
                    else (self.server.scanner.cache_dir / f"model_{model_id}.glb")
                )
                thumb_path = (
                    Path(m["thumb_path"])
                    if m.get("thumb_path")
                    else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
                )

                # Stage compiled GLB first so a failed export never modifies source on disk
                staged_glb = glb_path.with_name(f"{glb_path.stem}.stage_{secrets.token_hex(6)}.glb")
                exported_stage = export_preview_cache(parsed_param, staged_glb)
                if exported_stage is None or not exported_stage.is_file():
                    self._send_json(
                        {"ok": False, "error": "Échec de génération de l'aperçu GLB"},
                        HTTPStatus.BAD_REQUEST,
                    )
                    return

                saved_source_sha256 = ""
                saved_mtime_ns_str = str(int(m.get("mtime_ns") or 0))
                try:
                    with self.server.get_parametric_lock(model_id):
                        if save_to_disk and isinstance(source_code, str):
                            fresh_m = self.server.db.get_model(model_id)
                            if not fresh_m:
                                self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                                return
                            target_disk = Path(fresh_m["path"])
                            exp_mtime_raw = body.get("expected_mtime_ns")
                            exp_sha_raw = body.get("expected_source_sha256")
                            if exp_mtime_raw is not None:
                                try:
                                    cur_mtime_ns = int(target_disk.stat().st_mtime_ns) if target_disk.is_file() else int(fresh_m.get("mtime_ns") or 0)
                                    if cur_mtime_ns != int(str(exp_mtime_raw).strip()):
                                        self._send_json(
                                            {"ok": False, "conflict": True, "error": "Le fichier source a été modifié entre-temps"},
                                            HTTPStatus.CONFLICT,
                                        )
                                        return
                                except (OSError, ValueError, TypeError):
                                    self._send_json(
                                        {"ok": False, "conflict": True, "error": "Conflit de version du fichier source"},
                                        HTTPStatus.CONFLICT,
                                    )
                                    return
                            if isinstance(exp_sha_raw, str) and exp_sha_raw.strip():
                                try:
                                    cur_sha = hashlib.sha256(target_disk.read_bytes()).hexdigest() if target_disk.is_file() else ""
                                    if cur_sha != exp_sha_raw.strip().lower():
                                        self._send_json(
                                            {"ok": False, "conflict": True, "error": "Le contenu source a été modifié entre-temps"},
                                            HTTPStatus.CONFLICT,
                                        )
                                        return
                                except OSError:
                                    self._send_json(
                                        {"ok": False, "conflict": True, "error": "Conflit de contenu source"},
                                        HTTPStatus.CONFLICT,
                                    )
                                    return

                            src_encoded = source_code.encode("utf-8")
                            saved_source_sha256 = hashlib.sha256(src_encoded).hexdigest()
                            tmp_file = target_disk.with_suffix(target_disk.suffix + f".pvtmp_{secrets.token_hex(4)}")
                            tmp_file.write_bytes(src_encoded)
                            os.replace(str(tmp_file), str(target_disk))
                            st_new = target_disk.stat()
                            saved_mtime_ns_str = str(int(st_new.st_mtime_ns))
                            with self.server.db._lock:
                                self.server.db._conn.execute(
                                    "UPDATE models SET size_bytes = ?, mtime_ns = ?, content_hash = NULL, duplicate_group = NULL WHERE id = ?",
                                    (int(st_new.st_size), int(st_new.st_mtime_ns), model_id),
                                )
                                self.server.db._conn.commit()
                                self.server.db._invalidate_caches()
                            self.server.db.recompute_duplicates()

                            # Publish staged GLB AFTER source write and align mtime >= source mtime_ns
                            os.replace(str(staged_glb), str(glb_path))
                            try:
                                if glb_path.stat().st_mtime_ns < int(st_new.st_mtime_ns):
                                    os.utime(str(glb_path), ns=(int(st_new.st_mtime_ns), int(st_new.st_mtime_ns)))
                            except OSError:
                                pass
                        else:
                            # Parameter-only persistent rebuild: fail closed (409) if source changed or unreadable during compile (P1-D)
                            fresh_m = self.server.db.get_model(model_id)
                            if not fresh_m:
                                self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                                return
                            if not is_virtual_archive_path(fresh_m["path"]):
                                if pre_compile_mtime_ns is None or not pre_source_sha256:
                                    self._send_json(
                                        {"ok": False, "conflict": True, "error": "Impossible de vérifier l'état du fichier source"},
                                        HTTPStatus.CONFLICT,
                                    )
                                    return
                                try:
                                    disk_now = Path(fresh_m["path"])
                                    cur_disk_mtime = int(disk_now.stat().st_mtime_ns)
                                    cur_disk_sha = hashlib.sha256(disk_now.read_bytes()).hexdigest()
                                except OSError:
                                    self._send_json(
                                        {"ok": False, "conflict": True, "error": "Fichier source inaccessible pendant la publication"},
                                        HTTPStatus.CONFLICT,
                                    )
                                    return
                                if (
                                    cur_disk_mtime != pre_compile_mtime_ns
                                    or cur_disk_sha != pre_source_sha256
                                    or int(fresh_m.get("mtime_ns") or 0) != int(m.get("mtime_ns") or 0)
                                ):
                                    self._send_json(
                                        {"ok": False, "conflict": True, "error": "Le fichier source a changé pendant la compilation"},
                                        HTTPStatus.CONFLICT,
                                    )
                                    return
                                saved_source_sha256 = cur_disk_sha
                                saved_mtime_ns_str = str(cur_disk_mtime)
                            os.replace(str(staged_glb), str(glb_path))

                        generate_model_thumbnail(parsed_param, thumb_path, size=512)
                        for derived_stale in (
                            thumb_path.parent / f"{thumb_path.stem}_mv.png",
                            self.server.scanner.thumbs_dir / f"{thumb_path.stem}_hover4.webp",
                        ):
                            if derived_stale.is_file():
                                try:
                                    derived_stale.unlink()
                                except OSError:
                                    pass

                        updated_model = self.server.db.update_model_geometry(
                            model_id,
                            vertex_count=parsed_param.vertex_count,
                            face_count=parsed_param.face_count,
                            body_count=parsed_param.body_count,
                            is_watertight=parsed_param.is_watertight,
                            is_point_cloud=parsed_param.is_point_cloud,
                            dim_x=parsed_param.dim_x,
                            dim_y=parsed_param.dim_y,
                            dim_z=parsed_param.dim_z,
                            volume_cm3=parsed_param.volume_cm3,
                            area_cm2=parsed_param.area_cm2,
                            can_render_3d=parsed_param.can_render_3d,
                            thumb_path=str(thumb_path),
                            preview_glb_path=str(glb_path),
                            extra_meta=parsed_param.extra_meta,
                        )
                finally:
                    try:
                        if staged_glb.is_file():
                            staged_glb.unlink()
                    except OSError:
                        pass
                resp_payload: dict[str, Any] = {
                    "ok": True,
                    "saved": bool(save_to_disk),
                    "source_sha256": saved_source_sha256,
                    "mtime_ns_str": saved_mtime_ns_str,
                    "model": updated_model,
                }
                self._send_json(resp_payload)
            elif path == "/api/scan/cancel":
                self._send_json(self.server.scanner.cancel())
            elif path == "/api/models/batch":
                ids = body.get("model_ids", [])
                action = str(body.get("action", ""))
                payload = body.get("payload", {})
                self._send_json(self.server.db.batch_update_models(ids, action, payload))
            elif path == "/api/collections":
                name = str(body.get("name", "")).strip()
                if not name:
                    self._send_json({"error": "Nom de collection requis"}, HTTPStatus.BAD_REQUEST)
                    return
                col = self.server.db.create_collection(
                    name=name,
                    color=str(body.get("color", "#6366f1")),
                    description=str(body.get("description", "")),
                )
                self._send_json(col)
            elif path.startswith("/api/collections/") and path.endswith("/items"):
                cid = int(path.split("/")[3])
                added = self.server.db.add_items_to_collection(cid, body.get("model_ids", []))
                self._send_json({"ok": True, "added": added})
            elif path == "/api/rules":
                rule = self.server.db.create_rule(
                    pattern_type=str(body.get("pattern_type", "keyword")),
                    pattern=str(body.get("pattern", "")),
                    target_theme=str(body.get("target_theme", "")),
                    priority=int(body.get("priority", 80)),
                )
                self._send_json(rule)
            elif path == "/api/rules/reclassify":
                updated = self.server.db.reclassify_unlocked_models(build_classifier_adapter())
                self._send_json({"ok": True, "updated": updated})
            elif path == "/api/organize/export":
                ids = body.get("model_ids", [])
                target_root = str(body.get("target_root", "")).strip()
                if not target_root:
                    self._send_json({"error": "Dossier cible requis"}, HTTPStatus.BAD_REQUEST)
                    return
                if not bool(body.get("dry_run", True)) and self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : écriture dans target_root arbitraire bloquée sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                res = export_organized_library(
                    self.server.db,
                    ids,
                    Path(target_root),
                    dry_run=bool(body.get("dry_run", True)),
                )
                self._send_json(res)
            elif path.startswith("/api/models/") and path.endswith("/render-gpu-thumb"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                gpu_cfg_path = self.server.data_dir / "gpu_config.json"
                set_gpu_config_path(gpu_cfg_path)
                try:
                    with materialize_model_path(model["path"]) as src:
                        if not src.is_file():
                            self._send_json({"error": "Fichier source absent"}, HTTPStatus.NOT_FOUND)
                            return
                        parsed = parse_3d_file(src)
                    tpath = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
                    generate_model_thumbnail(parsed, tpath, size=512)
                    self._send_json({"ok": True, "thumb_url": f"/api/models/{model_id}/thumbnail?t={int(time.time() * 1000)}"})
                except Exception as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path.startswith("/api/models/") and path.endswith("/ai-studio-render"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                img_data = str(body.get("image_data", "")).strip()
                if not img_data:
                    self._send_json({"error": "image_data requis / required"}, HTTPStatus.BAD_REQUEST)
                    return
                req_mode = str(body.get("mode", "agy_cli")).strip().lower()
                if req_mode in ("agy_cli", "local_agent") and not self._is_loopback_client():
                    self._send_json(
                        {"error": "Refus de sécurité : agy_cli / local_agent réservé au poste local (loopback)"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                try:
                    res = enhance_studio_image(
                        img_data,
                        mode=req_mode,
                        preset=str(body.get("preset", "packshot_pla")),
                        custom_prompt=str(body.get("custom_prompt", "")),
                        sigma=float(body.get("sigma", 12.0)),
                        ai_config_path=self.server.data_dir / "ai_config.json",
                        gpu_config_path=self.server.data_dir / "gpu_config.json",
                        model_override=body.get("model_override"),
                        local_agent_url=body.get("local_agent_url"),
                    )
                    saved_thumb = False
                    if bool(body.get("save_as_thumbnail", False)) and res.get("image_data"):
                        raw_b64 = res["image_data"].split(",", 1)[1] if "," in res["image_data"] else res["image_data"]
                        tpath = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
                        tpath.parent.mkdir(parents=True, exist_ok=True)
                        tpath.write_bytes(base64.b64decode(raw_b64))
                        saved_thumb = True
                    res["saved_thumbnail"] = saved_thumb
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except (RuntimeError, FileNotFoundError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
            elif path.startswith("/api/models/") and path.endswith("/thumbnail"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                img_data = str(body.get("image_data", ""))
                if "," in img_data:
                    img_data = img_data.split(",", 1)[1]
                raw_png = base64.b64decode(img_data)
                tpath = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
                tpath.parent.mkdir(parents=True, exist_ok=True)
                tpath.write_bytes(raw_png)
                self._send_json({"ok": True, "size": len(raw_png)})
            elif path == "/api/smart-views":
                name = str(body.get("name", "")).strip()
                if not name:
                    self._send_json({"error": "Nom de vue intelligente requis"}, HTTPStatus.BAD_REQUEST)
                    return
                icon = str(body.get("icon", "⚡")).strip() or "⚡"
                raw_filters = body.get("filters", {})
                if isinstance(raw_filters, str):
                    try:
                        raw_filters = json.loads(raw_filters)
                    except Exception:
                        raw_filters = {}
                view = self.server.db.create_smart_view(
                    name=name,
                    icon=icon,
                    filters=raw_filters if isinstance(raw_filters, dict) else {},
                )
                self._send_json(view)
            elif path == "/api/watcher":
                folder_path = str(body.get("path", "")).strip()
                if not folder_path:
                    self._send_json({"error": "Chemin de dossier requis"}, HTTPStatus.BAD_REQUEST)
                    return
                enabled = bool(body.get("enabled", True))
                self._send_json(self.server.db.add_watched_folder(folder_path, enabled=enabled))
            elif path == "/api/library/reconcile":
                self._send_json(self.server.db.reconcile_library_paths())
            elif path == "/api/integrations/config":
                if self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : configuration d'exécutables externes bloquée sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else body
                try:
                    apps = save_external_apps_config(self.server.data_dir / "integrations.json", overrides)
                    self._send_json({"ok": True, "apps": apps})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/integrations/open":
                if self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : lancement d'applications externes bloqué sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                app_id = str(body.get("app_id", "")).strip()
                if not app_id:
                    self._send_json({"error": "Application cible requise"}, HTTPStatus.BAD_REQUEST)
                    return
                model_ids = body.get("model_ids", [])
                if not model_ids and body.get("model_id") is not None:
                    model_ids = [body["model_id"]]
                records = [m for mid in model_ids if (m := self.server.db.get_model(int(mid))) is not None]
                if not records:
                    self._send_json({"error": "Aucun modèle valide sélectionné"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    res = open_models_in_app(
                        app_id=app_id,
                        model_records=records,
                        config_path=self.server.data_dir / "integrations.json",
                        staging_dir=self.server.data_dir / "staging",
                        dry_run=bool(body.get("dry_run", False)),
                    )
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            elif path == "/api/draco/estimate":
                scope = str(body.get("scope") or "selection").strip().lower()
                model_ids = [int(i) for i in body.get("model_ids", []) if str(i).isdigit()]
                drive = str(body.get("drive") or "").strip()
                models = self.server.db.get_models_for_draco_scope(scope, model_ids=model_ids, drive=drive)
                settings = DracoEncodeSettings.from_dict(body)
                est = estimate_draco_savings(models, settings, sample=bool(body.get("sample", False)))
                self._send_json(est)
            elif path == "/api/draco/compress":
                if str(body.get("mirror_dir") or "").strip() and self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : mirror_dir arbitraire bloqué sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                scope = str(body.get("scope") or "selection").strip().lower()
                model_ids = [int(i) for i in body.get("model_ids", []) if str(i).isdigit()]
                drive = str(body.get("drive") or "").strip()
                models = self.server.db.get_models_for_draco_scope(scope, model_ids=model_ids, drive=drive)
                settings = DracoEncodeSettings.from_dict(body)
                try:
                    status = self.server.draco_manager.start_batch(
                        models=models,
                        settings=settings,
                        originals=str(body.get("originals") or "keep"),
                        mirror_dir=str(body.get("mirror_dir") or ""),
                        confirm_replace=bool(body.get("confirm_replace", False)),
                        sync=bool(body.get("sync", False)),
                    )
                    self._send_json(status)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            elif path == "/api/draco/cancel":
                self._send_json(self.server.draco_manager.cancel())
            elif path == "/api/integrations/context-menu":
                action = str(body.get("action") or "status").strip().lower()
                lang = str(body.get("lang") or "fr").strip().lower()
                if action == "install":
                    self._send_json(install_context_menu(lang=lang))
                elif action == "uninstall":
                    self._send_json(uninstall_context_menu())
                else:
                    self._send_json(get_context_menu_status())
            elif path == "/api/integrations/explorer-thumbnails":
                action = str(body.get("action") or "status").strip().lower()
                try:
                    if action == "install":
                        self._send_json(install_thumbnail_provider())
                    elif action == "uninstall":
                        self._send_json(uninstall_thumbnail_provider())
                    else:
                        self._send_json(get_thumbnail_provider_status())
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/lifecycle/heartbeat":
                tab_id = str(body.get("tab_id") or "default")[:64]
                with self.server._lifecycle_lock:
                    self.server.active_clients[tab_id] = time.monotonic()
                    if "auto_exit_on_close" in body:
                        self.server.auto_exit_on_close = bool(body.get("auto_exit_on_close"))
                    auto_exit = bool(self.server.auto_exit_on_close)
                    active = len(self.server.active_clients)
                self._send_json({"ok": True, "active_clients": active, "auto_exit_on_close": auto_exit})
            elif path == "/api/lifecycle/client-close":
                tab_id = str(body.get("tab_id") or "default")[:64]
                with self.server._lifecycle_lock:
                    self.server.active_clients.pop(tab_id, None)
                    auto_exit = bool(self.server.auto_exit_on_close)
                if auto_exit:
                    def _delayed_auto_shutdown() -> None:
                        time.sleep(5.0)
                        now = time.monotonic()
                        with self.server._lifecycle_lock:
                            still_alive = any(now - ts < 15.0 for ts in self.server.active_clients.values())
                            should_exit = bool(self.server.auto_exit_on_close and not still_alive)
                        if should_exit:
                            self.server.shutdown()

                    threading.Thread(target=_delayed_auto_shutdown, daemon=True).start()
                self._send_json({"ok": True, "auto_exit_scheduled": auto_exit})
            elif path == "/api/lifecycle/shutdown":
                self._send_json({"ok": True, "status": "shutting_down"})
                if not body.get("dry_run"):
                    threading.Thread(target=self.server.shutdown, daemon=True).start()
            elif path.startswith("/api/models/") and path.endswith("/repair"):
                model_id = int(path.split("/")[3])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                target_ext = str(body.get("target_ext") or ".stl").strip().lower()
                try:
                    res = repair_model_mesh(
                        self.server.db,
                        m,
                        target_ext=target_ext,
                        thumbs_dir=self.server.scanner.thumbs_dir,
                    )
                    self._send_json(res)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/printers/network":
                try:
                    res = save_network_printer(
                        self.server.data_dir / "network_printers.json",
                        body,
                        forbidden_local_port=int(self.server.server_address[1]),
                    )
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path.startswith("/api/printers/network/") and path.endswith("/probe"):
                pid = path.split("/")[4]
                prt = get_network_printer(self.server.data_dir / "network_printers.json", pid)
                if not prt:
                    self._send_json({"error": "Imprimante introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json(probe_network_printer(prt))
            elif path.startswith("/api/printers/network/") and path.endswith("/upload"):
                pid = path.split("/")[4]
                prt = get_network_printer(self.server.data_dir / "network_printers.json", pid)
                if not prt:
                    self._send_json({"error": "Imprimante introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                mid = int(body.get("model_id") or 0)
                m = self.server.db.get_model(mid)
                if not m:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    with materialize_model_path(m["path"]) as src:
                        res = upload_to_network_printer(
                            prt,
                            src,
                            m["filename"],
                            start_print=bool(body.get("start_print", False)),
                        )
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_GATEWAY)
            elif path == "/api/organizer/preview":
                ids = body.get("model_ids", [])
                target_root = str(body.get("target_root") or "").strip()
                pattern = str(body.get("pattern") or "{project}/{theme}/{filename}").strip()
                if not target_root:
                    self._send_json({"error": "Dossier cible requis"}, HTTPStatus.BAD_REQUEST)
                    return
                self._send_json(
                    preview_physical_organize(self.server.db, ids, Path(target_root), pattern=pattern)
                )
            elif path == "/api/organizer/execute":
                if self._is_lan_exec_blocked():
                    self._send_json(
                        {"error": "Refus de sécurité : réorganisation physique bloquée sur le réseau LAN"},
                        HTTPStatus.FORBIDDEN,
                    )
                    return
                ids = body.get("model_ids", [])
                target_root = str(body.get("target_root") or "").strip()
                pattern = str(body.get("pattern") or "{project}/{theme}/{filename}").strip()
                token = str(body.get("preview_token") or "").strip()
                if not target_root:
                    self._send_json({"error": "Dossier cible requis"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    res = execute_physical_organize(
                        self.server.db,
                        ids,
                        Path(target_root),
                        pattern=pattern,
                        preview_token=token,
                        journal_dir=self.server.data_dir / "organize_journals",
                    )
                    self._send_json(res)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            elif path == "/api/organizer/undo":
                batch_id = str(body.get("batch_id") or "").strip()
                if not batch_id:
                    self._send_json({"error": "batch_id requis"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    res = undo_physical_organize(
                        self.server.db,
                        batch_id,
                        self.server.data_dir / "organize_journals",
                    )
                    self._send_json(res)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            elif path == "/api/ai/batch/start":
                try:
                    res = self.server.ai_batch_manager.start(
                        scope=str(body.get("scope") or "unclassified"),
                        model_ids=body.get("model_ids"),
                        delay_sec=body.get("delay_sec"),
                        max_items=int(body.get("max_items") or 200),
                        apply_theme=bool(body.get("apply", True)),
                        sync=bool(body.get("sync", False)),
                    )
                    self._send_json(res)
                except RuntimeError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.CONFLICT)
            elif path == "/api/ai/batch/cancel":
                self._send_json(self.server.ai_batch_manager.cancel())
            elif path == "/api/cli/open-path":
                raw_target = str(body.get("path") or "").strip()
                mode = str(body.get("mode") or "open").strip().lower()
                if not raw_target:
                    self._send_json({"error": "Chemin requis"}, HTTPStatus.BAD_REQUEST)
                    return
                target_path = Path(raw_target).resolve()
                if not target_path.exists():
                    self._send_json({"error": "Chemin introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                if target_path.is_file():
                    mid = self.server.scanner.index_single_file(target_path)
                    if mid is None:
                        found = self.server.db.query_models({"folder_prefix": str(target_path), "limit": 5})
                        mid = int(found["items"][0]["id"]) if found["items"] else None
                    if mode == "draco" and mid is not None:
                        target_hash = f"#view=models&draco=1&select={mid}"
                    elif mid is not None:
                        target_hash = f"#model={mid}"
                    else:
                        target_hash = "#view=models&draco=1" if mode == "draco" else "#view=models"
                    self._send_json({"ok": True, "model_id": mid, "target_hash": target_hash})
                else:
                    self.server.scanner.start_scan([str(target_path)], fast_catalog=True)
                    target_hash = "#view=models&draco=1" if mode == "draco" else "#view=models"
                    self._send_json({"ok": True, "model_id": None, "target_hash": target_hash})
            elif path.startswith("/api/models/") and path.endswith("/reveal"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                disk_target = split_archive_path(model["path"])[0] if is_virtual_archive_path(model["path"]) else Path(model["path"])
                ok, payload = _reveal_path_on_windows(disk_target, dry_run=bool(body.get("dry_run")))
                if ok:
                    self._send_json(payload)
                else:
                    self._send_json(payload, HTTPStatus.NOT_FOUND)
            else:
                self._send_json({"error": "Endpoint POST inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PATCH(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        try:
            body = self._read_json_body()
        except _MalformedJSONError as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            return
        try:
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "models" and parts[2].isdigit():
                model_id = int(parts[2])
                updated = self.server.db.update_model_user_fields(
                    model_id,
                    theme=body.get("theme"),
                    project_name=body.get("project_name"),
                    favorite=body.get("favorite"),
                    rating=body.get("rating"),
                    notes=body.get("notes"),
                    add_tags=body.get("add_tags"),
                    remove_tags=body.get("remove_tags"),
                )
                if not updated:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                self._send_json(updated)
            else:
                self._send_json({"error": "Endpoint PATCH inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        try:
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "collections" and parts[2].isdigit():
                ok = self.server.db.delete_collection(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "rules" and parts[2].isdigit():
                ok = self.server.db.delete_rule(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "smart-views" and parts[2].isdigit():
                ok = self.server.db.delete_smart_view(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "watcher" and parts[2].isdigit():
                ok = self.server.db.delete_watched_folder(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 4 and parts[0] == "api" and parts[1] == "printers" and parts[2] == "network":
                res = delete_network_printer(self.server.data_dir / "network_printers.json", parts[3])
                self._send_json(res)
            else:
                self._send_json({"error": "Endpoint DELETE inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)


def create_server(
    host: str,
    port: int,
    *,
    data_dir: Path,
    frontend_dir: Path,
) -> PolyVaultHTTPServer:
    data_dir = Path(data_dir)
    data_dir.mkdir(parents=True, exist_ok=True)
    set_gpu_config_path(data_dir / "gpu_config.json")
    db = LibraryDatabase(data_dir / "polyvault.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    scanner.heal_unrendered_thumbnails_on_startup()
    return PolyVaultHTTPServer(
        (host, port),
        PolyVaultHandler,
        db=db,
        scanner=scanner,
        data_dir=data_dir,
        frontend_dir=frontend_dir,
    )
