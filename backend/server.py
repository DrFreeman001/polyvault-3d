"""Multi-threaded HTTP + REST JSON API server for PolyVault 3D."""

from __future__ import annotations

import base64
import hmac
import inspect
import json
import os
import secrets
import socket
import subprocess
import threading
import time
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from backend.ai_classifier import AIBatchManager, classify_shape_with_ai, load_ai_config, save_ai_config
from backend.archive_vfs import is_virtual_archive_path, materialize_model_path, split_archive_path
from backend.database import LibraryDatabase
from backend.dicom_anatomy_printer import build_anatomical_print_model
from backend.dicom_anonymizer import anonymize_series_or_folder
from backend.dicom_engine import (
    compute_dynamic_window_presets,
    extract_dicom_isosurface_glb,
    get_cached_series_from_file,
    render_single_mpr_slice_png_bytes,
    render_volume_raycast_png,
)
from backend.draco_engine import DracoBatchManager, DracoEncodeSettings, estimate_draco_savings
from backend.formats import list_formats_grouped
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
    ScanManager,
    browse_directory,
    build_classifier_adapter,
    export_organized_library,
    list_system_drives,
)
from backend.thumbnails import generate_model_thumbnail, render_multiview_sheet_png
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
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".svg": "image/svg+xml",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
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


class PolyVaultHandler(BaseHTTPRequestHandler):
    server: PolyVaultHTTPServer

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, data: Any, status: int = HTTPStatus.OK) -> None:
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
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
            self.end_headers()
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionAbortedError, ConnectionResetError):
            pass

    def _send_attachment(self, data: bytes, content_type: str, filename: str) -> None:
        safe_name = filename.replace('"', "_")
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition", f'attachment; filename="{safe_name}"')
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(min(length, 25 * 1024 * 1024))
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def _enforce_request_security(self, *, mutating: bool, is_api: bool) -> bool:
        """Guard against DNS rebinding, cross-site requests, and CSRF on the local HTTP server."""
        port = int(self.server.server_address[1])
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
                self._send_json({"status": "ok", "app": "PolyVault 3D"})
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
            elif path.startswith("/api/dicom/"):
                self._handle_dicom_get(path, qs)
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
            tpath = Path(model["thumb_path"]) if model["thumb_path"] else None
            if not tpath or not tpath.is_file():
                tpath = self.server.scanner.thumbs_dir / f"model_{model_id}.png"
                try:
                    with materialize_model_path(model["path"]) as src:
                        parsed = parse_3d_file(src) if src.is_file() else None
                    if parsed is not None:
                        generate_model_thumbnail(parsed, tpath, size=512)
                except (OSError, ValueError):
                    pass
            if tpath and tpath.is_file():
                self._send_bytes(tpath.read_bytes(), "image/png", cache_control="no-cache")
            else:
                self._send_json({"error": "Miniature indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "multiview.png":
            base_thumb = Path(model["thumb_path"]) if model["thumb_path"] else (self.server.scanner.thumbs_dir / f"model_{model_id}.png")
            mv_path = base_thumb.parent / f"{base_thumb.stem}_mv.png"
            if not mv_path.is_file():
                try:
                    with materialize_model_path(model["path"]) as src:
                        parsed = parse_3d_file(src) if src.is_file() else None
                    if parsed is not None:
                        mv_path.parent.mkdir(parents=True, exist_ok=True)
                        mv_path.write_bytes(render_multiview_sheet_png(parsed, size=512))
                except (OSError, ValueError):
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
            gpath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if not gpath or not gpath.is_file() or gpath.suffix.lower() != ".glb":
                gpath = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                try:
                    with materialize_model_path(model["path"]) as src:
                        if src.is_file():
                            parse_3d_file(src, cache_glb_path=gpath)
                except (OSError, ValueError):
                    pass
            if gpath and gpath.is_file():
                self._send_bytes(gpath.read_bytes(), "model/gltf-binary", cache_control="private, max-age=300")
            else:
                self._send_json({"error": "Aperçu 3D indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "pointcloud.json":
            ppath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if ppath and not str(ppath).endswith(".pc.json"):
                ppath = ppath.with_suffix(".pc.json")
            if not ppath or not ppath.is_file():
                base_glb = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                try:
                    with materialize_model_path(model["path"]) as src:
                        if src.is_file():
                            parse_3d_file(src, cache_glb_path=base_glb)
                            ppath = base_glb.with_suffix(".pc.json")
                except (OSError, ValueError):
                    pass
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
                self._send_json({
                    "model_id": model_id,
                    "filename": model["filename"],
                    "ext": model["ext"],
                    "editable": editable,
                    "source_code": src_text,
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

    def _handle_dicom_get(self, path: str, qs: dict[str, list[str]]) -> None:
        parts = [p for p in path.split("/") if p]
        if len(parts) < 4 or not parts[2].isdigit():
            self._send_json({"error": "Endpoint DICOM invalide"}, HTTPStatus.BAD_REQUEST)
            return
        model_id = int(parts[2])
        sub = parts[3]
        model = self.server.db.get_model(model_id)
        if not model:
            self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
            return
        try:
            series, vol = get_cached_series_from_file(Path(model["path"]), anonymize=True)
        except (FileNotFoundError, ValueError) as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
            return

        if sub == "info":
            presets, rec_key = compute_dynamic_window_presets(series, vol)
            self._send_json({
                "model_id": model_id,
                "series_uid": series.series_uid,
                "modality": series.modality,
                "series_description": series.series_description,
                "patient_label": series.patient_label,
                "anonymized": series.anonymized,
                "shape_zyx": list(vol.shape),
                "spacing_mm": list(series.spacing_mm),
                "hu_min": round(float(vol.min()), 1),
                "hu_max": round(float(vol.max()), 1),
                "presets": presets,
                "recommended_preset": rec_key,
                "default_wl": presets[rec_key]["wl"],
                "default_ww": presets[rec_key]["ww"],
            })
            return

        if sub == "slice":
            plane = qs.get("plane", ["axial"])[0]
            raw_idx = qs.get("index", [""])[0]
            idx = int(raw_idx) if raw_idx.lstrip("-").isdigit() else None
            wl = float(qs.get("wl", ["800"])[0])
            ww = float(qs.get("ww", ["2500"])[0])
            roi_dict: dict[str, float] | None = None
            raw_roi = qs.get("roi", [""])[0].strip()
            if raw_roi:
                rparts = [p.strip() for p in raw_roi.split(",") if p.strip()]
                if len(rparts) == 6:
                    try:
                        vals = [float(v) for v in rparts]
                        roi_dict = {
                            "x0": vals[0],
                            "x1": vals[1],
                            "y0": vals[2],
                            "y1": vals[3],
                            "z0": vals[4],
                            "z1": vals[5],
                        }
                    except ValueError:
                        roi_dict = None
            png_bytes = render_single_mpr_slice_png_bytes(
                series,
                vol,
                plane=plane,
                index=idx,
                wl=wl,
                ww=ww,
                size=360,
                roi=roi_dict,
            )
            self._send_bytes(png_bytes, "image/png", cache_control="no-store")
            return

        if sub == "raycast":
            mode = qs.get("mode", ["composite"])[0]
            try:
                azimuth = float(qs.get("azimuth", ["35"])[0])
            except ValueError:
                azimuth = 35.0
            try:
                elevation = float(qs.get("elevation", ["20"])[0])
            except ValueError:
                elevation = 20.0
            try:
                wl = float(qs.get("wl", ["300"])[0])
            except ValueError:
                wl = 300.0
            try:
                ww = float(qs.get("ww", ["1500"])[0])
            except ValueError:
                ww = 1500.0
            try:
                max_dim = max(64, min(512, int(qs.get("max_dim", ["192"])[0])))
            except ValueError:
                max_dim = 192
            suppress_metal = qs.get("suppress_metal", ["0"])[0].strip().lower() in ("1", "true", "yes", "on")

            roi_dict: dict[str, float] | None = None
            raw_roi = qs.get("roi", [""])[0].strip()
            if raw_roi:
                rparts = [p.strip() for p in raw_roi.split(",") if p.strip()]
                if len(rparts) == 6:
                    try:
                        vals = [float(v) for v in rparts]
                        roi_dict = {
                            "x0": vals[0],
                            "x1": vals[1],
                            "y0": vals[2],
                            "y1": vals[3],
                            "z0": vals[4],
                            "z1": vals[5],
                        }
                    except ValueError:
                        roi_dict = None
            elif any(k in qs for k in ("x0", "x1", "y0", "y1", "z0", "z1")):
                try:
                    roi_dict = {
                        "x0": float(qs.get("x0", ["0"])[0]),
                        "x1": float(qs.get("x1", ["1"])[0]),
                        "y0": float(qs.get("y0", ["0"])[0]),
                        "y1": float(qs.get("y1", ["1"])[0]),
                        "z0": float(qs.get("z0", ["0"])[0]),
                        "z1": float(qs.get("z1", ["1"])[0]),
                    }
                except ValueError:
                    roi_dict = None

            png_bytes = render_volume_raycast_png(
                Path(model["path"]),
                mode=mode,
                azimuth_deg=azimuth,
                elevation_deg=elevation,
                wl=wl,
                ww=ww,
                roi=roi_dict,
                suppress_metal=suppress_metal,
                max_dim=max_dim,
            )
            self._send_bytes(png_bytes, "image/png", cache_control="no-store")
            return

        self._send_json({"error": "Sous-ressource DICOM inconnue"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        body = self._read_json_body()
        try:
            if path == "/api/scan/start":
                if body.get("scan_all_drives"):
                    drives = [d["root"] for d in list_system_drives() if d.get("accessible")]
                    paths = drives
                else:
                    paths = [str(p) for p in body.get("paths", []) if str(p).strip()]
                if not paths:
                    self._send_json({"error": "Aucun disque ou dossier sélectionné"}, HTTPStatus.BAD_REQUEST)
                    return
                scan_kwargs: dict[str, Any] = {
                    "paths": paths,
                    "force_reindex": bool(body.get("force_reindex", False)),
                    "extra_exclusions": body.get("extra_exclusions", []),
                    "hydrate_cloud": bool(body.get("hydrate_cloud", False)),
                    "dicom_filter_mode": str(body.get("dicom_filter_mode") or "all"),
                }
                if "fast_catalog" in inspect.signature(self.server.scanner.start_scan).parameters:
                    scan_kwargs["fast_catalog"] = bool(body.get("fast_catalog", False))
                state = self.server.scanner.start_scan(**scan_kwargs)
                self._send_json(state)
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
                res = self.server.db.quarantine_models(ids, self.server.data_dir / "quarantine")
                self._send_json(res)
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
                export_preview_cache(parsed_param, glb_path)

                # Unsaved live draft preview: return updated preview GLB & metrics without modifying disk/DB
                if source_code is not None and not save_to_disk:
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
                        "preview_glb_path": str(glb_path),
                        "extra_meta": extra_meta,
                    }
                    self._send_json({
                        "ok": True,
                        "saved": False,
                        "parameters": res.get("parameters", []),
                        "volume_cm3": parsed_param.volume_cm3,
                        "area_cm2": parsed_param.area_cm2,
                        "dim_x": parsed_param.dim_x,
                        "dim_y": parsed_param.dim_y,
                        "dim_z": parsed_param.dim_z,
                        "model": preview_model,
                    })
                    return

                if save_to_disk and isinstance(source_code, str):
                    target_disk = Path(m["path"])
                    tmp_file = target_disk.with_suffix(target_disk.suffix + f".pvtmp_{secrets.token_hex(4)}")
                    tmp_file.write_text(source_code, encoding="utf-8")
                    os.replace(str(tmp_file), str(target_disk))
                    st_new = target_disk.stat()
                    with self.server.db._lock:
                        self.server.db._conn.execute(
                            "UPDATE models SET size_bytes = ?, mtime_ns = ? WHERE id = ?",
                            (int(st_new.st_size), int(st_new.st_mtime_ns), model_id),
                        )
                        self.server.db._conn.commit()

                generate_model_thumbnail(parsed_param, thumb_path, size=512)
                mv_cached = thumb_path.parent / f"{thumb_path.stem}_mv.png"
                if mv_cached.is_file():
                    try:
                        mv_cached.unlink()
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
                self._send_json({"ok": True, "saved": bool(save_to_disk), "model": updated_model})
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
                res = export_organized_library(
                    self.server.db,
                    ids,
                    Path(target_root),
                    dry_run=bool(body.get("dry_run", True)),
                )
                self._send_json(res)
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
                overrides = body.get("overrides") if isinstance(body.get("overrides"), dict) else body
                try:
                    apps = save_external_apps_config(self.server.data_dir / "integrations.json", overrides)
                    self._send_json({"ok": True, "apps": apps})
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/integrations/open":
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
            elif path.startswith("/api/dicom/") and path.endswith("/isosurface"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                threshold_hu = float(body.get("threshold_hu", 350.0))
                roi_param = body.get("roi") if isinstance(body.get("roi"), dict) else None
                reduce_metal = bool(body.get("reduce_metal_artifacts", False))
                try:
                    series, vol = get_cached_series_from_file(Path(m["path"]), anonymize=True)
                    glb_path = (
                        Path(m["preview_glb_path"])
                        if m.get("preview_glb_path") and str(m["preview_glb_path"]).lower().endswith(".glb")
                        else (self.server.scanner.cache_dir / f"model_{model_id}.glb")
                    )
                    res = extract_dicom_isosurface_glb(
                        series,
                        glb_path,
                        threshold_hu=threshold_hu,
                        vol=vol,
                        roi=roi_param,
                        reduce_metal=reduce_metal,
                    )
                    self.server.db.patch_model_extra_meta(
                        model_id,
                        {"dicom": {**(m.get("extra_meta", {}).get("dicom") or {}), "threshold_hu": threshold_hu}},
                    )
                    self._send_json({
                        "ok": True,
                        "model_id": model_id,
                        "glb_url": f"/api/models/{model_id}/preview.glb?t={int(time.time() * 1000)}",
                        **res,
                    })
                except (FileNotFoundError, ValueError) as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path.startswith("/api/dicom/") and path.endswith("/print-build"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                try:
                    res = build_anatomical_print_model(
                        self.server.db,
                        m,
                        body,
                        thumbs_dir=self.server.scanner.thumbs_dir,
                        cache_dir=self.server.scanner.cache_dir,
                        output_dir=self.server.data_dir / "exports_anonymized",
                    )
                    self._send_json(res)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path.startswith("/api/dicom/") and path.endswith("/export-anonymized"):
                parts = [p for p in path.split("/") if p]
                model_id = int(parts[2])
                m = self.server.db.get_model(model_id)
                if not m:
                    self._send_json({"error": "Série DICOM introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                raw_target = str(body.get("target_dir") or "").strip()
                out_root = Path(raw_target) if raw_target else (self.server.data_dir / "anonymized_dicom")
                try:
                    res = anonymize_series_or_folder(Path(m["path"]), out_root)
                    self._send_json(res)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
            elif path == "/api/dicom/anonymize-folder":
                src_dir = str(body.get("source_dir") or "").strip()
                dst_dir = str(body.get("target_dir") or "").strip()
                if not src_dir or not dst_dir:
                    self._send_json({"error": "source_dir et target_dir requis"}, HTTPStatus.BAD_REQUEST)
                    return
                try:
                    res = anonymize_series_or_folder(Path(src_dir), Path(dst_dir))
                    self._send_json(res)
                except FileNotFoundError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.NOT_FOUND)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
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
                    self.server.scanner.scan_sync([str(target_path.parent)])
                    found = self.server.db.query_models({"folder_prefix": str(target_path), "limit": 5})
                    mid = int(found["items"][0]["id"]) if found["items"] else None
                    if mode == "draco" and mid is not None:
                        target_hash = f"#view=models&draco=1&select={mid}"
                    elif mid is not None:
                        target_hash = f"#model={mid}"
                    else:
                        target_hash = "#view=models"
                    self._send_json({"ok": True, "model_id": mid, "target_hash": target_hash})
                else:
                    self.server.scanner.scan_sync([str(target_path)])
                    target_hash = "#view=models&draco=1" if mode == "draco" else "#view=models"
                    self._send_json({"ok": True, "model_id": None, "target_hash": target_hash})
            elif path.startswith("/api/models/") and path.endswith("/reveal"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                disk_target = split_archive_path(model["path"])[0] if is_virtual_archive_path(model["path"]) else Path(model["path"])
                win_path = str(disk_target)
                cmd = f'explorer.exe /select,"{win_path}"'
                if not body.get("dry_run") and os.name == "nt":
                    subprocess.Popen(["explorer.exe", f"/select,{win_path}"])
                self._send_json({"ok": True, "command": cmd, "path": win_path})
            else:
                self._send_json({"error": "Endpoint POST inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception:
            self._send_json({"error": "Erreur interne du serveur / Internal server error"}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PATCH(self) -> None:
        if not self._enforce_request_security(mutating=True, is_api=True):
            return
        path = urlparse(self.path).path
        body = self._read_json_body()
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
    db = LibraryDatabase(data_dir / "polyvault.db")
    scanner = ScanManager(db=db, data_dir=data_dir)
    return PolyVaultHTTPServer(
        (host, port),
        PolyVaultHandler,
        db=db,
        scanner=scanner,
        data_dir=data_dir,
        frontend_dir=frontend_dir,
    )
