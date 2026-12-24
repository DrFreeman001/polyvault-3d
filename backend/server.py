"""Multi-threaded HTTP + REST JSON API server for PolyVault 3D."""

from __future__ import annotations

import base64
import json
import os
import subprocess
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

from backend.ai_classifier import classify_shape_with_ai, load_ai_config, save_ai_config
from backend.database import LibraryDatabase
from backend.formats import list_formats_grouped
from backend.parsers import parse_3d_file
from backend.printers import list_printer_presets
from backend.scanner import (
    ScanManager,
    browse_directory,
    build_classifier_adapter,
    export_organized_library,
    list_system_drives,
)
from backend.thumbnails import generate_model_thumbnail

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
    allow_reuse_address = True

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
        super().__init__(server_address, handler_cls)

    def server_close(self) -> None:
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
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_bytes(self, data: bytes, content_type: str, cache_control: str = "no-cache") -> None:
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", cache_control)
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
        cache = "public, max-age=3600" if "/vendor/" in f"/{clean}" else "no-cache"
        self._send_bytes(target.read_bytes(), ct, cache_control=cache)

    def do_GET(self) -> None:
        parsed_url = urlparse(self.path)
        path = parsed_url.path
        qs = parse_qs(parsed_url.query)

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
                self._handle_model_get(path)
            else:
                self._send_json({"error": "Endpoint inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def _handle_model_get(self, path: str) -> None:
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
                src = Path(model["path"])
                tpath = self.server.scanner.thumbs_dir / f"model_{model_id}.png"
                parsed = parse_3d_file(src) if src.is_file() else None
                if parsed is not None:
                    generate_model_thumbnail(parsed, tpath, size=512)
            if tpath and tpath.is_file():
                self._send_bytes(tpath.read_bytes(), "image/png", cache_control="no-cache")
            else:
                self._send_json({"error": "Miniature indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "preview.glb":
            gpath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if not gpath or not gpath.is_file() or gpath.suffix.lower() != ".glb":
                src = Path(model["path"])
                gpath = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                if src.is_file():
                    parse_3d_file(src, cache_glb_path=gpath)
            if gpath and gpath.is_file():
                self._send_bytes(gpath.read_bytes(), "model/gltf-binary", cache_control="private, max-age=300")
            else:
                self._send_json({"error": "Aperçu 3D indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "pointcloud.json":
            ppath = Path(model["preview_glb_path"]) if model["preview_glb_path"] else None
            if ppath and not str(ppath).endswith(".pc.json"):
                ppath = ppath.with_suffix(".pc.json")
            if not ppath or not ppath.is_file():
                src = Path(model["path"])
                base_glb = self.server.scanner.cache_dir / f"model_{model_id}.glb"
                if src.is_file():
                    parse_3d_file(src, cache_glb_path=base_glb)
                    ppath = base_glb.with_suffix(".pc.json")
            if ppath and ppath.is_file():
                self._send_bytes(ppath.read_bytes(), "application/json; charset=utf-8")
            else:
                self._send_json({"error": "Nuage de points indisponible"}, HTTPStatus.NOT_FOUND)
        elif sub == "raw":
            src = Path(model["path"])
            if src.is_file():
                ct = MIME_MAP.get(src.suffix.lower(), "application/octet-stream")
                self._send_bytes(src.read_bytes(), ct)
            else:
                self._send_json({"error": "Fichier source absent"}, HTTPStatus.NOT_FOUND)
        else:
            self._send_json({"error": "Sous-ressource inconnue"}, HTTPStatus.NOT_FOUND)

    def do_POST(self) -> None:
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
                state = self.server.scanner.start_scan(
                    paths=paths,
                    force_reindex=bool(body.get("force_reindex", False)),
                    extra_exclusions=body.get("extra_exclusions", []),
                    hydrate_cloud=bool(body.get("hydrate_cloud", False)),
                )
                self._send_json(state)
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
                    src = Path(m["path"])
                    parsed = parse_3d_file(src) if src.is_file() else None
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
                src = Path(m["path"])
                parsed = parse_3d_file(src) if src.is_file() else None
                ai_res = classify_shape_with_ai(m, parsed, cfg)
                updated_model = self.server.db.update_model_ai_meta(model_id, ai_res, apply_theme=bool(body.get("apply", True)))
                self._send_json({"ai": ai_res, "model": updated_model})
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
            elif path.startswith("/api/models/") and path.endswith("/reveal"):
                model_id = int(path.split("/")[3])
                model = self.server.db.get_model(model_id)
                if not model:
                    self._send_json({"error": "Modèle introuvable"}, HTTPStatus.NOT_FOUND)
                    return
                win_path = str(Path(model["path"]))
                cmd = f'explorer.exe /select,"{win_path}"'
                if not body.get("dry_run") and os.name == "nt":
                    subprocess.Popen(["explorer.exe", f"/select,{win_path}"])
                self._send_json({"ok": True, "command": cmd, "path": win_path})
            else:
                self._send_json({"error": "Endpoint POST inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_PATCH(self) -> None:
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
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:
        path = urlparse(self.path).path
        try:
            parts = [p for p in path.split("/") if p]
            if len(parts) == 3 and parts[0] == "api" and parts[1] == "collections" and parts[2].isdigit():
                ok = self.server.db.delete_collection(int(parts[2]))
                self._send_json({"ok": ok})
            elif len(parts) == 3 and parts[0] == "api" and parts[1] == "rules" and parts[2].isdigit():
                ok = self.server.db.delete_rule(int(parts[2]))
                self._send_json({"ok": ok})
            else:
                self._send_json({"error": "Endpoint DELETE inconnu"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)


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
