"""External CAD/slicer integrations, format conversion, and safe staging launcher."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from backend.archive_vfs import is_virtual_archive_path, materialize_model_path

SLICER_NATIVE_EXTS: frozenset[str] = frozenset({
    ".stl",
    ".3mf",
    ".step",
    ".stp",
    ".obj",
    ".amf",
    ".gcode",
})

_PARAMETRIC_CAD_SUFFIXES: tuple[str, ...] = (
    ".scad",
    ".pycad",
    ".cad.py",
    ".ocp.py",
    ".cq.py",
    ".b123d.py",
)

_MIME_TYPES: dict[str, str] = {
    "stl": "model/stl",
    "3mf": "model/3mf",
    "glb": "model/gltf-binary",
    "obj": "text/plain; charset=utf-8",
    "ply": "application/octet-stream",
    "step": "application/step",
    "drc": "application/octet-stream",
}


def _candidate_windows_paths() -> dict[str, dict[str, Any]]:
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    local_app = os.environ.get("LOCALAPPDATA", "")

    def _p(base: str, *parts: str) -> str:
        return str(Path(base, *parts)) if base else ""

    return {
        "bambu_studio": {
            "id": "bambu_studio",
            "name": "Bambu Studio",
            "category": "slicer",
            "which": ["bambu-studio", "BambuStudio"],
            "paths": [
                _p(pf, "Bambu Studio", "bambu-studio.exe"),
                _p(pf, "BambuStudio", "bambu-studio.exe"),
                _p(local_app, "Programs", "Bambu Studio", "bambu-studio.exe"),
            ],
        },
        "orca_slicer": {
            "id": "orca_slicer",
            "name": "OrcaSlicer",
            "category": "slicer",
            "which": ["orca-slicer", "OrcaSlicer"],
            "paths": [
                _p(pf, "OrcaSlicer", "orca-slicer.exe"),
                _p(local_app, "Programs", "OrcaSlicer", "orca-slicer.exe"),
            ],
        },
        "prusa_slicer": {
            "id": "prusa_slicer",
            "name": "PrusaSlicer",
            "category": "slicer",
            "which": ["prusa-slicer", "PrusaSlicer"],
            "paths": [
                _p(pf, "Prusa3D", "PrusaSlicer", "prusa-slicer.exe"),
                _p(pf86, "Prusa3D", "PrusaSlicer", "prusa-slicer.exe"),
                _p(local_app, "Programs", "PrusaSlicer", "prusa-slicer.exe"),
            ],
        },
        "ultimaker_cura": {
            "id": "ultimaker_cura",
            "name": "UltiMaker Cura",
            "category": "slicer",
            "which": ["cura", "UltiMaker-Cura"],
            "paths": [
                _p(pf, "UltiMaker Cura*", "UltiMaker-Cura.exe"),
                _p(pf, "Ultimaker Cura*", "Ultimaker-Cura.exe"),
                _p(pf, "Ultimaker Cura*", "Cura.exe"),
                _p(local_app, "Programs", "UltiMaker Cura*", "UltiMaker-Cura.exe"),
            ],
        },
        "freecad": {
            "id": "freecad",
            "name": "FreeCAD",
            "category": "cad",
            "which": ["freecad", "FreeCAD"],
            "paths": [
                _p(pf, "FreeCAD*", "bin", "FreeCAD.exe"),
                _p(pf, "FreeCAD", "bin", "FreeCAD.exe"),
                _p(local_app, "Programs", "FreeCAD*", "bin", "FreeCAD.exe"),
            ],
        },
        "blender": {
            "id": "blender",
            "name": "Blender",
            "category": "cad",
            "which": ["blender"],
            "paths": [
                _p(pf, "Blender Foundation", "Blender*", "blender.exe"),
                _p(local_app, "Programs", "Blender Foundation", "Blender*", "blender.exe"),
            ],
        },
        "openscad": {
            "id": "openscad",
            "name": "OpenSCAD",
            "category": "cad",
            "which": ["openscad"],
            "paths": [
                _p(pf, "OpenSCAD", "openscad.exe"),
                _p(pf86, "OpenSCAD", "openscad.exe"),
                _p(local_app, "Programs", "OpenSCAD", "openscad.exe"),
            ],
        },
        "dracoconv": {
            "id": "dracoconv",
            "name": "DracoConv",
            "category": "utility",
            "which": ["dracoconv-gui", "dracoconv"],
            "paths": [
                _p(local_app, "Programs", "dracoconv", "dracoconv-gui.exe"),
                _p(pf, "dracoconv", "dracoconv-gui.exe"),
            ],
        },
    }


KNOWN_APPS: dict[str, dict[str, Any]] = _candidate_windows_paths()


def _resolve_candidate_exe(app_spec: dict[str, Any]) -> str:
    for pattern in app_spec.get("paths", []):
        if not pattern:
            continue
        if "*" in pattern:
            try:
                p = Path(pattern)
                # Walk up to find the non-glob anchor
                parts = p.parts
                anchor_idx = next((i for i, part in enumerate(parts) if "*" in part), len(parts))
                anchor = Path(*parts[:anchor_idx]) if anchor_idx > 0 else Path(".")
                rel_glob = str(Path(*parts[anchor_idx:]))
                if anchor.is_dir():
                    matches = sorted(anchor.glob(rel_glob), reverse=True)
                    for match in matches:
                        if match.is_file():
                            return str(match)
            except OSError:
                continue
        else:
            try:
                candidate = Path(pattern)
                if candidate.is_file():
                    return str(candidate)
            except OSError:
                continue

    for cmd_name in app_spec.get("which", []):
        found = shutil.which(cmd_name)
        if found:
            return found
    return ""


def _load_overrides(config_path: Path) -> dict[str, str]:
    try:
        if config_path.is_file():
            data = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
    except (OSError, ValueError):
        pass
    return {}


def list_external_apps(config_path: Path) -> list[dict[str, Any]]:
    """Return all known external CAD/slicer apps with resolved paths and install status."""
    overrides = _load_overrides(config_path)
    apps: list[dict[str, Any]] = []
    for app_id, spec in KNOWN_APPS.items():
        override_raw = overrides.get(app_id, "").strip()
        if override_raw:
            exe_path = override_raw
            try:
                installed = Path(exe_path).is_file()
            except OSError:
                installed = False
        else:
            exe_path = _resolve_candidate_exe(spec)
            installed = bool(exe_path)

        apps.append({
            "id": app_id,
            "name": spec["name"],
            "category": spec["category"],
            "exe_path": exe_path,
            "installed": installed,
        })
    return apps


def validate_local_executable_path(raw_path: str) -> str:
    """Validate that an external app path is an existing local executable (never UNC or network share)."""
    cleaned = str(raw_path or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith("\\\\") or cleaned.startswith("//"):
        raise ValueError("Network / UNC executable paths are forbidden for security")
    p = Path(cleaned)
    try:
        resolved = p.resolve()
    except OSError as exc:
        raise ValueError("Invalid executable path") from exc
    if str(resolved).startswith("\\\\") or str(resolved).startswith("//"):
        raise ValueError("Network / UNC executable paths are forbidden for security")
    if os.name == "nt":
        if resolved.suffix.lower() != ".exe":
            raise ValueError("Only local .exe executables are allowed on Windows")
        if resolved.drive:
            import ctypes

            drive_root = f"{resolved.drive}\\"
            if int(ctypes.windll.kernel32.GetDriveTypeW(ctypes.c_wchar_p(drive_root))) == 4:
                raise ValueError("Remote / mapped network drive executables are forbidden for security")
    if not resolved.is_file():
        raise ValueError("Local executable file does not exist")
    return str(resolved)


def save_external_apps_config(config_path: Path, overrides: dict[str, str]) -> list[dict[str, Any]]:
    """Persist validated local executable path overrides to integrations.json and return updated app list."""
    existing = _load_overrides(config_path)
    for app_id, path_val in (overrides or {}).items():
        if app_id not in KNOWN_APPS:
            continue
        cleaned = str(path_val or "").strip()
        if cleaned:
            existing[app_id] = validate_local_executable_path(cleaned)
        else:
            existing.pop(app_id, None)

    config_path.parent.mkdir(parents=True, exist_ok=True)
    config_path.write_text(json.dumps(existing, indent=2), encoding="utf-8")
    return list_external_apps(config_path)


def _ocp_convert_to_step_bytes(src_path: Path) -> bytes:
    from OCP.BRep import BRep_Builder
    from OCP.BRepTools import BRepTools
    from OCP.IFSelect import IFSelect_RetDone
    from OCP.IGESControl import IGESControl_Reader
    from OCP.STEPControl import STEPControl_AsIs, STEPControl_Writer
    from OCP.TopoDS import TopoDS_Shape

    ext = src_path.suffix.lower()
    shape: Any = None
    if ext in (".iges", ".igs"):
        reader = IGESControl_Reader()
        if reader.ReadFile(str(src_path)) != IFSelect_RetDone:
            raise ValueError(f"Failed to read IGES file: {src_path}")
        reader.TransferRoots()
        shape = reader.OneShape()
    elif ext in (".brep", ".brp"):
        shape = TopoDS_Shape()
        if not BRepTools.Read_s(shape, str(src_path), BRep_Builder()):
            raise ValueError(f"Failed to read BREP file: {src_path}")
    else:
        raise ValueError(f"Unsupported CAD B-Rep extension for STEP conversion: {ext}")

    if shape is None or shape.IsNull():
        raise ValueError(f"Empty B-Rep shape in {src_path}")

    with tempfile.TemporaryDirectory(prefix="pv_step_") as tmp_dir:
        out_step = Path(tmp_dir) / f"{src_path.stem}.step"
        writer = STEPControl_Writer()
        writer.Transfer(shape, STEPControl_AsIs)
        status = writer.Write(str(out_step))
        if status != IFSelect_RetDone or not out_step.is_file():
            raise RuntimeError(f"OCP STEPControl_Writer failed for {src_path}")
        return out_step.read_bytes()


def convert_model_to_bytes(model_record: dict[str, Any], target_ext: str) -> tuple[bytes, str, str]:
    """Convert a model record (disk or virtual archive path) into target format bytes."""
    norm_ext = str(target_ext or "").strip().lstrip(".").lower()
    if norm_ext not in _MIME_TYPES:
        raise ValueError(f"Unsupported export target format: {target_ext!r}")

    raw_path = str(model_record.get("path") or "")
    if not raw_path:
        raise ValueError("model_record is missing 'path'")

    filename = str(model_record.get("filename") or Path(raw_path).name)
    out_filename = f"{Path(filename).stem}.{norm_ext}"
    mime_type = _MIME_TYPES[norm_ext]

    with materialize_model_path(raw_path) as src_path:
        if not src_path.is_file():
            raise FileNotFoundError(f"Source model file not found: {src_path}")

        src_lower = src_path.name.lower()
        src_ext = src_path.suffix.lower()
        is_pycad_src = src_lower.endswith((".pycad", ".cad.py", ".ocp.py", ".cq.py", ".b123d.py"))

        if is_pycad_src:
            if is_virtual_archive_path(raw_path):
                raise ValueError("Security refusal: cannot convert Python CAD script inside a ZIP archive")
            if norm_ext == "step":
                if not model_record.get("can_render_3d") or model_record.get("extra_meta", {}).get("execution_required"):
                    raise ValueError("Execute and approve this Python CAD script in 3D Studio first before converting")
                from backend.parametric import export_parametric_bytes

                data = export_parametric_bytes(src_path, None, "step")
                return data, mime_type, out_filename
            cached_glb = Path(str(model_record.get("preview_glb_path") or ""))
            if not cached_glb.is_file():
                raise ValueError("Execute and approve this Python CAD script in 3D Studio first before converting")
            import trimesh

            scene = trimesh.load(str(cached_glb), force="scene")
            exported = scene.export(file_type=norm_ext)
            data_bytes = exported.encode("utf-8") if isinstance(exported, str) else bytes(exported)
            return data_bytes, mime_type, out_filename

        if norm_ext == "step":
            if src_ext in (".step", ".stp"):
                return src_path.read_bytes(), mime_type, out_filename
            if src_lower.endswith(".scad"):
                from backend.parametric import export_parametric_bytes

                data = export_parametric_bytes(src_path, None, "step")
                return data, mime_type, out_filename
            if src_ext in (".iges", ".igs", ".brep", ".brp"):
                data = _ocp_convert_to_step_bytes(src_path)
                return data, mime_type, out_filename
            raise ValueError(f"Cannot convert {src_ext or src_path.name} to STEP")

        if norm_ext == "drc":
            from backend.draco_engine import encode_mesh_bytes_to_drc

            data_bytes = encode_mesh_bytes_to_drc(src_path)
            return data_bytes, mime_type, out_filename

        from backend.parsers import parse_3d_file

        parsed = parse_3d_file(src_path)
        if parsed.scene is None:
            raise ValueError(f"Model could not be parsed into a 3D mesh scene: {src_path}")

        exported = parsed.scene.export(file_type=norm_ext)
        if isinstance(exported, str):
            data_bytes = exported.encode("utf-8")
        elif isinstance(exported, (bytes, bytearray)):
            data_bytes = bytes(exported)
        else:
            raise RuntimeError(f"Unexpected export payload type {type(exported)} for {norm_ext}")

        return data_bytes, mime_type, out_filename


def open_models_in_app(
    app_id: str,
    model_records: list[dict[str, Any]],
    config_path: Path,
    staging_dir: Path,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Prepare/stage models if needed and launch an external CAD or slicer application."""
    apps = {app["id"]: app for app in list_external_apps(config_path)}
    if app_id not in apps:
        raise ValueError(f"Unknown external application id: {app_id!r}")

    app_info = apps[app_id]
    if not dry_run and not app_info["installed"]:
        raise FileNotFoundError(f"External application '{app_info['name']}' is not installed")

    prepared_paths: list[str] = []
    for record in model_records:
        raw_path = str(record.get("path") or "")
        filename = str(record.get("filename") or Path(raw_path).name)
        ext = Path(filename).suffix.lower()
        is_virtual = is_virtual_archive_path(raw_path)
        needs_slicer_convert = app_info["category"] == "slicer" and ext not in SLICER_NATIVE_EXTS

        if is_virtual or needs_slicer_convert:
            staging_dir.mkdir(parents=True, exist_ok=True)
            if needs_slicer_convert:
                data_bytes, _, out_name = convert_model_to_bytes(record, "stl")
                dest = staging_dir / out_name
                dest.write_bytes(data_bytes)
            else:
                with materialize_model_path(raw_path) as extracted:
                    dest = staging_dir / extracted.name
                    shutil.copy2(extracted, dest)
            prepared_paths.append(str(dest))
        else:
            prepared_paths.append(str(Path(raw_path)))

    exe_path = app_info["exe_path"] or app_id
    if not dry_run:
        exe_path = validate_local_executable_path(exe_path)
    cmd = [exe_path, *prepared_paths]
    if not dry_run:
        subprocess.Popen(cmd)

    return {
        "ok": True,
        "app_id": app_id,
        "exe_path": exe_path,
        "launched_files": prepared_paths,
        "command": cmd,
    }
