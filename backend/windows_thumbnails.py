"""Per-user (HKCU) Windows Explorer 3D Thumbnail Provider registration manager."""

from __future__ import annotations

import os
import sys
from pathlib import Path
from typing import Any

THUMB_PROVIDER_CLSID = "{8E64D3A1-7F42-4B9E-A5C1-3D9F2E8B4C70}"
EXPLORER_DRACO_PREVIEW_CLSID = "{47E7A10B-10E8-4648-A385-849CBAB949F0}"
ITHUMBNAILPROVIDER_IID = "{E357FCCD-A995-4576-B01F-234630154E96}"

THUMB_EXTENSIONS: tuple[str, ...] = (
    ".drc",
    ".step",
    ".stp",
    ".iges",
    ".igs",
    ".brep",
    ".fcstd",
    ".3mf",
    ".stl",
    ".obj",
    ".ply",
    ".vox",
)

DEFAULT_REGISTRY_ROOT = r"Software\Classes"
DEFAULT_CONFIG_SUBKEY = r"Software\PolyVault3D\ThumbProvider"


def find_thumbnail_provider_dll(project_root: Path | None = None) -> Path | None:
    """Locate compiled PolyVaultThumbProvider.dll in frozen app dir or build/win_thumb."""
    candidates: list[Path] = []
    if getattr(sys, "frozen", False):
        exe_dir = Path(sys.executable).resolve().parent
        candidates.append(exe_dir / "PolyVaultThumbProvider.dll")
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "PolyVaultThumbProvider.dll")
    root = project_root or Path(__file__).resolve().parent.parent
    candidates.append(root / "build" / "win_thumb" / "PolyVaultThumbProvider.dll")
    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


def _command_prefix(project_root: Path | None = None) -> str:
    if getattr(sys, "frozen", False):
        return f'"{Path(sys.executable).resolve()}"'
    root = project_root or Path(__file__).resolve().parent.parent
    entry = root / "polyvault.py"
    py_exe = Path(sys.executable)
    pythonw = py_exe.with_name("pythonw.exe")
    exe = pythonw if pythonw.is_file() else py_exe
    return f'"{exe}" "{entry}"'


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


def _notify_shell_assoc_changed() -> None:
    if os.name != "nt":
        return
    try:
        import ctypes

        SHCNE_ASSOCCHANGED = 0x08000000
        SHCNF_IDLIST = 0x0000
        ctypes.windll.shell32.SHChangeNotify(SHCNE_ASSOCCHANGED, SHCNF_IDLIST, None, None)
    except Exception:
        pass


def _is_companion_preview_installed(registry_root: str = DEFAULT_REGISTRY_ROOT) -> bool:
    """Return True if sibling explorer-draco-step-preview (thumbnails + Alt+P 3D preview) is registered."""
    if os.name != "nt":
        return False
    import winreg

    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            f"{registry_root}\\CLSID\\{EXPLORER_DRACO_PREVIEW_CLSID}\\InprocServer32",
            0,
            winreg.KEY_READ,
        ) as k:
            dll_val, _ = winreg.QueryValueEx(k, "")
            return bool(str(dll_val or "").strip())
    except OSError:
        return False


def get_thumbnail_provider_status(
    *,
    registry_root: str = DEFAULT_REGISTRY_ROOT,
    project_root: Path | None = None,
) -> dict[str, Any]:
    dll = find_thumbnail_provider_dll(project_root)
    if os.name != "nt":
        return {
            "supported": False,
            "installed": False,
            "companion_installed": False,
            "dll_available": False,
            "dll_path": "",
            "registered_count": 0,
            "total_expected": len(THUMB_EXTENSIONS),
        }
    import winreg

    companion_installed = _is_companion_preview_installed(registry_root)
    clsid_registered = False
    try:
        with winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            f"{registry_root}\\CLSID\\{THUMB_PROVIDER_CLSID}\\InprocServer32",
            0,
            winreg.KEY_READ,
        ):
            clsid_registered = True
    except OSError:
        pass

    found = 0
    for ext in THUMB_EXTENSIONS:
        sub = f"{registry_root}\\SystemFileAssociations\\{ext}\\ShellEx\\{ITHUMBNAILPROVIDER_IID}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, "")
                if str(val).upper() == THUMB_PROVIDER_CLSID.upper():
                    found += 1
        except OSError:
            pass

    return {
        "supported": True,
        "installed": bool(clsid_registered and found > 0),
        "companion_installed": companion_installed,
        "dll_available": dll is not None,
        "dll_path": str(dll) if dll else "",
        "registered_count": found,
        "total_expected": len(THUMB_EXTENSIONS),
    }


def install_thumbnail_provider(
    *,
    registry_root: str = DEFAULT_REGISTRY_ROOT,
    config_subkey: str = DEFAULT_CONFIG_SUBKEY,
    project_root: Path | None = None,
    dll_path: Path | None = None,
    force: bool = False,
) -> dict[str, Any]:
    if os.name != "nt":
        return get_thumbnail_provider_status(registry_root=registry_root, project_root=project_root)
    import winreg

    dll = Path(dll_path).resolve() if dll_path else find_thumbnail_provider_dll(project_root)
    if dll is None or not dll.is_file():
        raise FileNotFoundError(
            "PolyVaultThumbProvider.dll introuvable — exécutez tools/build_thumb_provider.ps1 d'abord"
        )

    companion_active = _is_companion_preview_installed(registry_root) and not force

    clsid_key = f"{registry_root}\\CLSID\\{THUMB_PROVIDER_CLSID}"
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, clsid_key) as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, "PolyVault 3D Explorer Thumbnail Provider")
    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, f"{clsid_key}\\InprocServer32") as k:
        winreg.SetValueEx(k, "", 0, winreg.REG_SZ, str(dll))
        winreg.SetValueEx(k, "ThreadingModel", 0, winreg.REG_SZ, "Apartment")

    with winreg.CreateKey(winreg.HKEY_CURRENT_USER, config_subkey) as ck:
        winreg.SetValueEx(ck, "CommandPrefix", 0, winreg.REG_SZ, _command_prefix(project_root))

    for ext in THUMB_EXTENSIONS:
        sub = f"{registry_root}\\SystemFileAssociations\\{ext}\\ShellEx\\{ITHUMBNAILPROVIDER_IID}"
        if companion_active:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ) as ek:
                    existing, _ = winreg.QueryValueEx(ek, "")
                if str(existing).upper() == EXPLORER_DRACO_PREVIEW_CLSID.upper():
                    continue
            except OSError:
                pass
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, sub) as ek:
            winreg.SetValueEx(ek, "", 0, winreg.REG_SZ, THUMB_PROVIDER_CLSID)

    if registry_root == DEFAULT_REGISTRY_ROOT:
        _notify_shell_assoc_changed()

    return get_thumbnail_provider_status(registry_root=registry_root, project_root=project_root)


def uninstall_thumbnail_provider(
    *,
    registry_root: str = DEFAULT_REGISTRY_ROOT,
    config_subkey: str = DEFAULT_CONFIG_SUBKEY,
    project_root: Path | None = None,
) -> dict[str, Any]:
    if os.name != "nt":
        return get_thumbnail_provider_status(registry_root=registry_root, project_root=project_root)
    import winreg

    for ext in THUMB_EXTENSIONS:
        sub = f"{registry_root}\\SystemFileAssociations\\{ext}\\ShellEx\\{ITHUMBNAILPROVIDER_IID}"
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, sub, 0, winreg.KEY_READ) as k:
                val, _ = winreg.QueryValueEx(k, "")
            if str(val).upper() == THUMB_PROVIDER_CLSID.upper():
                _delete_tree_hkcu(winreg, sub)
        except OSError:
            pass

    _delete_tree_hkcu(winreg, f"{registry_root}\\CLSID\\{THUMB_PROVIDER_CLSID}")
    _delete_tree_hkcu(winreg, config_subkey)

    if registry_root == DEFAULT_REGISTRY_ROOT:
        _notify_shell_assoc_changed()

    return get_thumbnail_provider_status(registry_root=registry_root, project_root=project_root)
