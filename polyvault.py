"""PolyVault 3D — Main CLI and Windows desktop application launcher."""

from __future__ import annotations

import argparse
import json
import subprocess
import threading
import time
import urllib.request
import webbrowser
from pathlib import Path

from backend.server import create_server
from tools.extract_vendor import extract_three_vendor
from tools.generate_showcase_library import generate_showcase_library

CHROME_PATHS = [
    Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
    Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
]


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


def main() -> None:
    parser = argparse.ArgumentParser(description="PolyVault 3D — Bibliothèque 3D multi-disques")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-demo-seed", action="store_true")
    parser.add_argument("--seed-only", action="store_true", help="Initialise la base de démonstration puis quitte")
    parser.add_argument("--open-path", default="", help="Indexe et ouvre un fichier ou dossier 3D dans PolyVault 3D")
    parser.add_argument("--compress-draco", default="", help="Ouvre le Studio Draco sur un fichier ou dossier 3D")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parent
    extract_three_vendor(project_root)

    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = project_root / data_dir
    frontend_dir = project_root / "frontend"

    cli_path_raw = str(args.compress_draco or args.open_path or "").strip()
    cli_mode = "draco" if str(args.compress_draco or "").strip() else "open"
    if cli_path_raw:
        cli_target = Path(cli_path_raw).resolve()
        forwarded_url = try_forward_to_running_server(data_dir, cli_target, mode=cli_mode)
        if forwarded_url:
            if not args.no_browser:
                _open_desktop_window(forwarded_url)
            return

    server = create_server(args.host, args.port, data_dir=data_dir, frontend_dir=frontend_dir)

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
    # First boot: seed showcase models if library is empty
    elif not args.no_demo_seed and server.db.get_sidebar_facets()["total_models"] == 0:
        demo_dir = project_root / "demo_models"
        if not demo_dir.exists() or not any(demo_dir.rglob("*")):
            generate_showcase_library(demo_dir)
        server.scanner.scan_sync([str(demo_dir)])

    if args.seed_only:
        total = server.db.get_sidebar_facets()["total_models"]
        server.server_close()
        print(f"PolyVault 3D initialisé avec {total} modèles de démonstration.")
        return

    url = f"http://{args.host}:{server.server_address[1]}{initial_hash}"
    print(f"PolyVault 3D démarré sur {url} (Ctrl+C pour quitter)")

    if not args.no_browser:
        threading.Thread(target=_open_desktop_window, args=(url,), daemon=True).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()


if __name__ == "__main__":
    main()
