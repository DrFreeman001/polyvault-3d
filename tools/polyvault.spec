# PyInstaller spec for PolyVault 3D (Windows standalone executable + CLI)
# Build via tools/build_exe.ps1. Set POLYVAULT_LITE_NO_OCP=1 to omit OpenCASCADE (~250 MB).
import importlib.util
import os
from pathlib import Path

from PyInstaller.utils.hooks import collect_dynamic_libs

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

for pkg in ("DracoPy", "manifold3d"):
    if importlib.util.find_spec(pkg) is not None:
        binaries += collect_dynamic_libs(pkg)

hiddenimports = [
    "backend",
    "backend.server",
    "backend.database",
    "backend.scanner",
    "backend.parsers",
    "backend.formats",
    "backend.classifier",
    "backend.ai_classifier",
    "backend.archive_vfs",
    "backend.auto_updater",
    "backend.backup_sync",
    "backend.draco_engine",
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
]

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

# Radiology & DICOM Edition auto-detection (bundles pydicom, _gdcm/_gdcmswig.pyd + XML dicts, scikit-image)
has_radiology = (root / "backend" / "dicom_engine.py").is_file() and os.environ.get("POLYVAULT_NO_DICOM") != "1"
if has_radiology:
    hiddenimports += [
        "backend.dentavault_bridge",
        "backend.dicom_engine",
        "backend.dicom_anonymizer",
        "backend.dicom_anatomy_printer",
        "backend.nifti_nrrd_loader",
        "pydicom",
        "pydicom.pixel_data_handlers",
        "pydicom.pixel_data_handlers.gdcm_handler",
        "pydicom.encoders",
        "pydicom.encoders.gdcm",
        "gdcm",
        "_gdcm",
        "_gdcm.gdcmswig",
        "skimage.measure",
        "skimage.measure._marching_cubes_lewiner",
        "skimage.filters",
        "scipy.ndimage",
    ]
    gdcm_spec = importlib.util.find_spec("_gdcm")
    if gdcm_spec and gdcm_spec.submodule_search_locations:
        gdcm_dir = Path(list(gdcm_spec.submodule_search_locations)[0])
        for bin_file in list(gdcm_dir.glob("_gdcmswig*.pyd")) + list(gdcm_dir.glob("*.dll")):
            binaries.append((str(bin_file), "_gdcm"))
        xml_dir = gdcm_dir / "XML"
        if xml_dir.is_dir():
            for xml_file in xml_dir.glob("*.xml"):
                datas.append((str(xml_file), "_gdcm/XML"))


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
