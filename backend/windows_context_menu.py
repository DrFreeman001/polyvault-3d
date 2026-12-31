"""Per-user (HKCU) Windows Explorer right-click context menu manager for PolyVault 3D."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

OPEN_EXTENSIONS: tuple[str, ...] = (
    ".drc",
    ".stl",
    ".step",
    ".stp",
    ".3mf",
    ".glb",
    ".obj",
    ".ply",
    ".iges",
    ".igs",
    ".fcstd",
    ".scad",
)

DRACO_COMPRESS_EXTENSIONS: tuple[str, ...] = (
    ".stl",
    ".obj",
    ".ply",
    ".3mf",
    ".step",
    ".stp",
)

DEFAULT_REGISTRY_ROOT = r"Software\Classes"
_OPEN_KEY = "polyvault3d.open"
_DRACO_KEY = "polyvault3d.draco"


def _launcher_command(flag: str, project_root: Path | None = None) -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}" {flag} "%1"'
    root = project_root or Path(__file__).resolve().parent.parent
    entry = root / "polyvault.py"
    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.is_file() else py_exe
    return f'"{exe}" "{entry}" {flag} "%1"'


def _delete_tree_hkcu(winreg: Any, subkey: str) -> None:
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, subkey, 0, winreg.KEY_ALL_ACCESS) as key:
            while True:
                try:
                    child = winreg.EnumKey(key, 0)
                except OSError:
                    break
                _delete_tree_hkcu(winreg, f"{subkey}\\{child}")
        winreg.DeleteKey(winreg.HKEY_CURRENT_USER, subkey)
    except OSError:
        pass


def get_context_menu_status(registry_root: str = DEFAULT_REGISTRY_ROOT) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False, "registered_count": 0}
    import winreg

    checked = [
        f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_OPEN_KEY}\\command"
        for ext in OPEN_EXTENSIONS
    ] + [
        f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_DRACO_KEY}\\command"
        for ext in DRACO_COMPRESS_EXTENSIONS
    ] + [
        f"{registry_root}\\Directory\\shell\\{_OPEN_KEY}\\command",
        f"{registry_root}\\Directory\\shell\\{_DRACO_KEY}\\command",
    ]

    found = 0
    for sub in checked:
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ):
                found += 1
        except OSError:
            pass
    return {
        "supported": True,
        "installed": found > 0,
        "registered_count": found,
        "total_expected": len(checked),
    }


def install_context_menu(
    lang: str = "fr",
    *,
    registry_root: str = DEFAULT_REGISTRY_ROOT,
    project_root: Path | None = None,
) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False, "registered_count": 0}
    import winreg

    is_en = str(lang or "fr").lower().startswith("en")
    open_label = "Open in PolyVault 3D" if is_en else "Ouvrir dans PolyVault 3D"
    draco_label = "Compress to Draco (.drc) with PolyVault 3D" if is_en else "Compresser en Draco (.drc) avec PolyVault 3D"
    open_cmd = _launcher_command("--open-path", project_root)
    draco_cmd = _launcher_command("--compress-draco", project_root)

    def _write_verb(base_subkey: str, label: str, cmd: str) -> None:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, base_subkey) as k:
            winreg.SetValueEx(k, "", 0, winreg.REG_SZ, label)
            winreg.SetValueEx(k, "MultiSelectModel", 0, winreg.REG_SZ, "Single")
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{base_subkey}\\command") as ck:
            winreg.SetValueEx(ck, "", 0, winreg.REG_SZ, cmd)

    for ext in OPEN_EXTENSIONS:
        _write_verb(f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_OPEN_KEY}", open_label, open_cmd)
    for ext in DRACO_COMPRESS_EXTENSIONS:
        _write_verb(f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_DRACO_KEY}", draco_label, draco_cmd)
    _write_verb(f"{registry_root}\\Directory\\shell\\{_OPEN_KEY}", open_label, open_cmd)
    _write_verb(f"{registry_root}\\Directory\\shell\\{_DRACO_KEY}", draco_label, draco_cmd)

    return get_context_menu_status(registry_root=registry_root)


def uninstall_context_menu(registry_root: str = DEFAULT_REGISTRY_ROOT) -> dict[str, Any]:
    if os.name != "nt":
        return {"supported": False, "installed": False, "registered_count": 0}
    import winreg

    for ext in OPEN_EXTENSIONS:
        _delete_tree_hkcu(winreg, f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_OPEN_KEY}")
    for ext in DRACO_COMPRESS_EXTENSIONS:
        _delete_tree_hkcu(winreg, f"{registry_root}\\SystemFileAssociations\\{ext}\\shell\\{_DRACO_KEY}")
    _delete_tree_hkcu(winreg, f"{registry_root}\\Directory\\shell\\{_OPEN_KEY}")
    _delete_tree_hkcu(winreg, f"{registry_root}\\Directory\\shell\\{_DRACO_KEY}")

    return get_context_menu_status(registry_root=registry_root)
