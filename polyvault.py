"""PolyVault 3D — Main CLI and Windows desktop application launcher."""

from __future__ import annotations

import argparse
import importlib.util
import json
import multiprocessing
import os
import subprocess
import sys
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from PIL import Image

from backend.database import LibraryDatabase
from backend.parsers import parse_3d_file
from backend.server import create_server
from backend.thumbnails import generate_model_thumbnail
from backend.tray import SystemTrayManager
from tools.extract_vendor import extract_three_vendor
from tools.generate_showcase_library import generate_showcase_library

CHROME_PATHS = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
]


def get_bundle_root() -> Path:
    """Return the root directory containing frontend/ and bundled assets (supports PyInstaller frozen mode)."""
    if getattr(sys, "frozen", False):
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    return Path(__file__).resolve().parent


def is_radiology_edition() -> bool:
    """Return True when the Radiology & DICOM modules are bundled in this edition."""
    return importlib.util.find_spec("backend.dicom_engine") is not None


def get_default_data_dir(bundle_root: Path) -> Path:
    """Return a writable data directory (LOCALAPPDATA when frozen, isolated per edition)."""
    if getattr(sys, "frozen", False):
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home())
        app_folder = "PolyVault3D-Radiology" if is_radiology_edition() else "PolyVault3D"
        return Path(local_app) / app_folder / "data"
    return bundle_root / "data"


def _open_desktop_window(url: str) -> None:
    time.sleep(0.4)
    for exe in CHROME_PATHS:
        if exe.is_file():
            try:
                subprocess.Popen([str(exe), f"--app={url}", "--window-size=1440,920"])
                return
            except OSError:
                pass
    webbrowser.open(url)


def render_explorer_thumbnail_cli(
    input_path: Path,
    output_png: Path,
    *,
    data_dir: Path,
    size: int = 256,
) -> int:
    """Fast headless 3D thumbnail generator for Windows Explorer IThumbnailProvider."""
    src = Path(input_path)
    out = Path(output_png)
    px = max(64, min(1024, int(size or 256)))
    if not src.is_file():
        return 2

    # 1. Fast cache lookup in PolyVault SQLite database (<10 ms)
    db_file = Path(data_dir) / "polyvault.db"
    if db_file.is_file():
        db: LibraryDatabase | None = None
        try:
            st = src.stat()
            db = LibraryDatabase(db_file)
            row = db.get_model_by_path(str(src.resolve()))
            if row and row.get("thumb_path"):
                cached = Path(str(row["thumb_path"]))
                if (
                    cached.is_file()
                    and int(row.get("size_bytes") or 0) == int(st.st_size)
                    and int(row.get("mtime_ns") or 0) == int(st.st_mtime_ns)
                ):
                    out.parent.mkdir(parents=True, exist_ok=True)
                    with Image.open(cached) as im:
                        im.convert("RGB").resize((px, px), Image.Resampling.LANCZOS).save(out, format="PNG")
                    return 0
        except Exception:
            pass
        finally:
            if db is not None:
                try:
                    db.close()
                except Exception:
                    pass

    # 2. Direct headless parse & studio render fallback
    try:
        parsed = parse_3d_file(src)
        out.parent.mkdir(parents=True, exist_ok=True)
        generate_model_thumbnail(parsed, out, size=px)
        return 0 if out.is_file() else 1
    except Exception:
        return 1


def try_forward_to_running_server(data_dir: Path, target_path: Path, mode: str = "open") -> str | None:
    """Forward --open-path / --compress-draco to an already-running local PolyVault 3D instance."""
    session_file = Path(data_dir) / ".server_session.json"
    if not session_file.is_file():
        return None
    try:
        sess = json.loads(session_file.read_text(encoding="utf-8"))
        base_url = str(sess.get("url") or "").rstrip("/")
        token = str(sess.get("token") or "")
        if not base_url or not token:
            return None
        payload = json.dumps({"path": str(target_path.resolve()), "mode": mode}).encode("utf-8")
        req = urllib.request.Request(
            f"{base_url}/api/cli/open-path",
            data=payload,
            method="POST",
            headers={"Content-Type": "application/json", "X-PolyVault-Token": token},
        )
        with urllib.request.urlopen(req, timeout=8) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            target_hash = str(data.get("target_hash") or "#view=models")
            return f"{base_url}/{target_hash}"
    except Exception:
        return None


def try_get_running_server_url(data_dir: Path) -> str | None:
    """Return the URL of an already-running local v2.2+ instance sharing this data_dir, if alive."""
    session_file = Path(data_dir) / ".server_session.json"
    if not session_file.is_file():
        return None
    try:
        sess = json.loads(session_file.read_text(encoding="utf-8"))
        base_url = str(sess.get("url") or "").rstrip("/")
        if not base_url:
            return None
        req = urllib.request.Request(f"{base_url}/api/lifecycle/status", method="GET")
        with urllib.request.urlopen(req, timeout=1.5) as resp:
            if resp.status == 200:
                payload = json.loads(resp.read().decode("utf-8", errors="ignore"))
                if isinstance(payload, dict) and ("active_clients" in payload or "auto_exit_on_close" in payload):
                    return base_url
    except Exception:
        try:
            session_file.unlink()
        except OSError:
            pass
        return None
    return None


def main() -> None:
    default_port = 8775 if is_radiology_edition() else 8765
    parser = argparse.ArgumentParser(description="PolyVault 3D — Bibliothèque 3D multi-disques")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=default_port)
    parser.add_argument("--data-dir", default="")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-tray", action="store_true", help="Désactive l'icône en barre système Windows")
    parser.add_argument("--auto-exit-on-close", action="store_true", help="Quitte le serveur à la fermeture de la fenêtre")
    parser.add_argument("--no-demo-seed", action="store_true")
    parser.add_argument("--seed-only", action="store_true", help="Initialise la base de démonstration puis quitte")
    parser.add_argument("--open-path", default="", help="Indexe et ouvre un fichier ou dossier 3D dans PolyVault 3D")
    parser.add_argument("--compress-draco", default="", help="Ouvre le Studio Draco sur un fichier ou dossier 3D")
    parser.add_argument("--render-thumb", default="", help="Génère une miniature PNG headless pour un modèle 3D")
    parser.add_argument("--thumb-out", default="", help="Chemin PNG de sortie pour --render-thumb")
    parser.add_argument("--thumb-size", type=int, default=256, help="Taille px de la miniature (--render-thumb)")
    parser.add_argument("--anonymize-dicom", default="", help="Exporte une copie DICOM/CBCT/Pano/RVG 100% anonymisée (sans nom patient)")
    parser.add_argument("--anon-out", default="", help="Dossier de destination pour --anonymize-dicom")
    args = parser.parse_args()

    bundle_root = get_bundle_root()
    if str(args.data_dir or "").strip():
        data_dir = Path(args.data_dir)
        if not data_dir.is_absolute():
            data_dir = bundle_root / data_dir
    else:
        data_dir = get_default_data_dir(bundle_root)

    # Fast headless Explorer thumbnail mode (zero HTTP server startup)
    if str(args.render_thumb or "").strip():
        out_png = Path(args.thumb_out) if str(args.thumb_out or "").strip() else Path(args.render_thumb).with_suffix(".png")
        code = render_explorer_thumbnail_cli(
            Path(args.render_thumb),
            out_png,
            data_dir=data_dir,
            size=int(args.thumb_size or 256),
        )
        sys.exit(code)

    # Non-destructive batch DICOM/Pano/CBCT/RVG PHI anonymizer CLI
    if str(args.anonymize_dicom or "").strip():
        from backend.dicom_anonymizer import anonymize_series_or_folder

        src_anon = Path(args.anonymize_dicom)
        dst_anon = Path(args.anon_out) if str(args.anon_out or "").strip() else (data_dir / "anonymized_dicom")
        res = anonymize_series_or_folder(src_anon, dst_anon)
        print(
            f"Anonymisation terminée : {res['exported_files']} fichier(s), "
            f"{res['patients_count']} patient(s) anonymisé(s) -> {res['output_dir']}"
        )
        sys.exit(0 if res["exported_files"] > 0 else 1)

    if not getattr(sys, "frozen", False):
        extract_three_vendor(bundle_root)

    frontend_dir = bundle_root / "frontend"

    cli_path_raw = str(args.compress_draco or args.open_path or "").strip()
    cli_mode = "draco" if str(args.compress_draco or "").strip() else "open"
    if cli_path_raw:
        cli_target = Path(cli_path_raw).resolve()
        forwarded_url = try_forward_to_running_server(data_dir, cli_target, mode=cli_mode)
        if forwarded_url:
            if not args.no_browser:
                _open_desktop_window(forwarded_url)
            return
    elif not args.seed_only:
        running_url = try_get_running_server_url(data_dir)
        if running_url:
            if not args.no_browser:
                _open_desktop_window(running_url)
            return

    try:
        server = create_server(args.host, args.port, data_dir=data_dir, frontend_dir=frontend_dir)
    except OSError:
        server = create_server(args.host, 0, data_dir=data_dir, frontend_dir=frontend_dir)
    if args.auto_exit_on_close:
        server.auto_exit_on_close = True

    initial_hash = ""
    if cli_path_raw:
        cli_target = Path(cli_path_raw).resolve()
        if cli_target.exists():
            scan_root = cli_target.parent if cli_target.is_file() else cli_target
            server.scanner.scan_sync([str(scan_root)])
            if cli_target.is_file():
                found = server.db.query_models({"folder_prefix": str(cli_target), "limit": 5})
                mid = int(found["items"][0]["id"]) if found["items"] else None
                if cli_mode == "draco" and mid is not None:
                    initial_hash = f"/#view=models&draco=1&select={mid}"
                elif mid is not None:
                    initial_hash = f"/#model={mid}"
            elif cli_mode == "draco":
                initial_hash = "/#view=models&draco=1"
    elif not args.no_demo_seed and server.db.get_sidebar_facets()["total_models"] == 0:
        demo_dir = (data_dir / "demo_models") if getattr(sys, "frozen", False) else (bundle_root / "demo_models")
        if not demo_dir.exists() or not any(demo_dir.rglob("*")):
            generate_showcase_library(demo_dir)
        server.scanner.scan_sync([str(demo_dir)])

    if args.seed_only:
        total = server.db.get_sidebar_facets()["total_models"]
        server.server_close()
        print(f"PolyVault 3D initialisé avec {total} modèles de démonstration.")
        return

    base_url = f"http://{args.host}:{server.server_address[1]}"
    url = f"{base_url}{initial_hash}"
    print(f"PolyVault 3D démarré sur {url} (Ctrl+C pour quitter)")

    icon_candidate = bundle_root / "docs" / "assets" / "polyvault.ico"
    if not icon_candidate.is_file():
        icon_candidate = Path(sys.executable).resolve().parent / "polyvault.ico"

    tray = SystemTrayManager(
        icon_path=icon_candidate if icon_candidate.is_file() else None,
        on_open=lambda: _open_desktop_window(base_url),
        on_scan=lambda: _open_desktop_window(f"{base_url}/#scan=1"),
        on_open_data=lambda: os.startfile(str(data_dir)) if os.name == "nt" and data_dir.exists() else None,
        on_quit=lambda: threading.Thread(target=server.shutdown, daemon=True).start(),
        enabled=not args.no_tray,
    )
    tray.start()

    if not args.no_browser:
        threading.Thread(target=_open_desktop_window, args=(url,), daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        tray.stop()
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    multiprocessing.freeze_support()
    main()
