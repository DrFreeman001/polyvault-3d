"""PolyVault 3D — Main CLI and Windows desktop application launcher."""

from __future__ import annotations

import argparse
import subprocess
import threading
import time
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


def main() -> None:
    parser = argparse.ArgumentParser(description="PolyVault 3D — Bibliothèque 3D multi-disques")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", default="data")
    parser.add_argument("--no-browser", action="store_true")
    parser.add_argument("--no-demo-seed", action="store_true")
    parser.add_argument("--seed-only", action="store_true", help="Initialise la base de démonstration puis quitte")
    args = parser.parse_args()

    project_root = Path(__file__).resolve().parent
    extract_three_vendor(project_root)

    data_dir = Path(args.data_dir)
    if not data_dir.is_absolute():
        data_dir = project_root / data_dir
    frontend_dir = project_root / "frontend"

    server = create_server(args.host, args.port, data_dir=data_dir, frontend_dir=frontend_dir)

    # First boot: seed showcase models if library is empty
    if not args.no_demo_seed and server.db.get_sidebar_facets()["total_models"] == 0:
        demo_dir = project_root / "demo_models"
        if not demo_dir.exists() or not any(demo_dir.rglob("*")):
            generate_showcase_library(demo_dir)
        server.scanner.scan_sync([str(demo_dir)])

    if args.seed_only:
        total = server.db.get_sidebar_facets()["total_models"]
        server.server_close()
        print(f"PolyVault 3D initialisé avec {total} modèles de démonstration.")
        return

    url = f"http://{args.host}:{server.server_address[1]}"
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
