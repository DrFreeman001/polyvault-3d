# PyInstaller spec for PolyVault 3D (Windows standalone executable + CLI)
# Build via tools/build_exe.ps1. Set POLYVAULT_LITE_NO_OCP=1 to omit OpenCASCADE (~250 MB).
import importlib.util
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs, collect_submodules

root = Path(SPECPATH).parent
datas = [
    (str(root / "frontend"), "frontend"),
]
ico_path = root / "docs" / "assets" / "polyvault.ico"
if ico_path.is_file():
    datas.append((str(ico_path), "docs/assets"))

binaries = []
thumb_dll = root / "build" / "win_thumb" / "PolyVaultThumbProvider.dll"
if thumb_dll.is_file():
    binaries.append((str(thumb_dll), "."))

for pkg in ("DracoPy", "manifold3d", "wgpu", "onnxruntime"):
    if importlib.util.find_spec(pkg) is not None:
        binaries += collect_dynamic_libs(pkg)
        datas += collect_data_files(pkg)

hiddenimports = [
    "backend",
    "backend.server",
    "backend.database",
    "backend.scanner",
    "backend.parsers",
    "backend.formats",
    "backend.classifier",
    "backend.ai_classifier",
    "backend.ai_studio",
    "backend.archive_vfs",
    "backend.auto_updater",
    "backend.backup_sync",
    "backend.draco_engine",
    "backend.gpu_runtime",
    "backend.gpu_thumbnailer",
    "backend.integrations",
    "backend.mesh_doctor",
    "backend.organizer",
    "backend.parametric",
    "backend.printer_bridge",
    "backend.printers",
    "backend.production_kits",
    "backend.thumbnails",
    "backend.tray",
    "backend.turntable_pack",
    "backend.watcher",
    "backend.windows_context_menu",
    "backend.windows_thumbnails",
    "DracoPy",
    "manifold3d",
    "mapbox_earcut",
    "wgpu",
    "onnxruntime",
]

for pkg in ("wgpu",):
    if importlib.util.find_spec(pkg) is not None:
        hiddenimports += collect_submodules(pkg)

excludes = [
    "tkinter",
    "pytest",
    "ruff",
    "playwright",
    "PySide6",
    "PyQt5",
    "PyQt6",
    "matplotlib",
    "IPython",
]

if os.environ.get("POLYVAULT_LITE_NO_OCP") == "1":
    excludes += ["OCP"]
elif importlib.util.find_spec("OCP") is not None:
    binaries += collect_dynamic_libs("OCP")
    hiddenimports += ["OCP"]


def _analyze():
    return Analysis(
        [str(root / "polyvault.py")],
        pathex=[str(root)],
        binaries=binaries,
        datas=datas,
        hiddenimports=hiddenimports,
        excludes=excludes,
        noarchive=False,
    )


a = _analyze()
pyz = PYZ(a.pure)
gui_exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PolyVault3D",
    icon=str(ico_path) if ico_path.is_file() else None,
    console=False,
)
cli_exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="PolyVault3D-cli",
    icon=str(ico_path) if ico_path.is_file() else None,
    console=True,
)
COLLECT(
    gui_exe,
    cli_exe,
    a.binaries,
    a.datas,
    name="PolyVault3D",
)
