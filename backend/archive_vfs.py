"""Virtual filesystem helpers for inspecting and materializing 3D models inside .zip archives."""

from __future__ import annotations

import contextlib
import posixpath
import tempfile
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

ARCHIVE_SEP = "::"
PARAMETRIC_CAD_SUFFIXES: tuple[str, ...] = (
    ".cad.py",
    ".ocp.py",
    ".cq.py",
    ".b123d.py",
)
_MESH_SIDECAR_EXTS: frozenset[str] = frozenset({".mtl", ".bin", ".png", ".jpg", ".jpeg"})


def is_virtual_archive_path(path_str: str) -> bool:
    """Return True if path_str points to an archive member using ARCHIVE_SEP ('::')."""
    raw = str(path_str or "")
    if ARCHIVE_SEP not in raw:
        return False
    archive_part, member_part = raw.split(ARCHIVE_SEP, 1)
    return bool(archive_part.strip() and member_part.strip())


def split_archive_path(path_str: str) -> tuple[Path, str]:
    """Split a virtual archive path 'archive.zip::member/path.stl' into (Path, member)."""
    raw = str(path_str or "")
    if not is_virtual_archive_path(raw):
        raise ValueError(f"Not a virtual archive path: {path_str!r}")
    archive_part, member_part = raw.split(ARCHIVE_SEP, 1)
    return Path(archive_part), member_part.lstrip("/\\")


def virtual_display_filename(path_str: str) -> str:
    """Return the leaf filename for either a regular path or a virtual archive path."""
    if is_virtual_archive_path(path_str):
        _, member = split_archive_path(path_str)
        return PurePosixPath(member.replace("\\", "/")).name
    return Path(str(path_str or "")).name


def _matches_3d_entry(filename: str, normalized_exts: set[str] | frozenset[str]) -> bool:
    lower = filename.lower()
    if lower.endswith(PARAMETRIC_CAD_SUFFIXES):
        return True
    suffix = PurePosixPath(lower).suffix
    return bool(suffix and suffix in normalized_exts)


def list_zip_3d_entries(
    zip_path: Path,
    supported_exts: set[str] | frozenset[str],
    max_entry_bytes: int = 262_144_000,
) -> list[tuple[str, int]]:
    """List 3D model entries inside a .zip archive by reading only its central directory."""
    norm_exts = {
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in supported_exts
        if ext
    }
    results: list[tuple[str, int]] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            for info in zf.infolist():
                if info.is_dir():
                    continue
                name = info.filename
                posix_parts = PurePosixPath(name.replace("\\", "/")).parts
                if any(part.lower() == "__macosx" for part in posix_parts):
                    continue
                basename = posix_parts[-1] if posix_parts else ""
                if not basename or basename.startswith("._"):
                    continue
                size = int(info.file_size)
                if size <= 0 or size > max_entry_bytes:
                    continue
                if _matches_3d_entry(name, norm_exts):
                    results.append((name, size))
    except (OSError, zipfile.BadZipFile):
        return []
    return results


def _safe_extract_member(zf: zipfile.ZipFile, member_name: str, dest_dir: Path) -> Path:
    leaf_name = PurePosixPath(member_name.replace("\\", "/")).name
    if not leaf_name or leaf_name in (".", ".."):
        raise ValueError(f"Unsafe archive member name: {member_name!r}")
    dest_path = dest_dir / leaf_name
    with zf.open(member_name, "r") as src, dest_path.open("wb") as dst:
        while chunk := src.read(65536):
            dst.write(chunk)
    return dest_path


@contextlib.contextmanager
def materialize_model_path(path_str: str) -> Iterator[Path]:
    """Yield a real local Path for either a disk file or a zip::member virtual path."""
    if not is_virtual_archive_path(path_str):
        yield Path(path_str)
        return

    zip_path, member = split_archive_path(path_str)
    member_norm = member.replace("\\", "/")
    with tempfile.TemporaryDirectory(prefix="pv_vfs_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str)
        with zipfile.ZipFile(zip_path, "r") as zf:
            names = zf.namelist()
            target_member = member_norm if member_norm in names else None
            if target_member is None:
                # Case-insensitive fallback lookup
                lower_map = {n.replace("\\", "/").lower(): n for n in names}
                target_member = lower_map.get(member_norm.lower())
            if target_member is None:
                raise FileNotFoundError(f"Archive member not found: {member!r} in {zip_path}")

            extracted_main = _safe_extract_member(zf, target_member, tmp_dir)

            # Extract sibling sidecar assets (.mtl, .bin, .png, .jpg) for .obj / .gltf scenes
            main_ext = PurePosixPath(target_member.lower()).suffix
            if main_ext in (".obj", ".gltf"):
                parent_dir = posixpath.dirname(target_member.replace("\\", "/"))
                for candidate in names:
                    cand_norm = candidate.replace("\\", "/")
                    if cand_norm == target_member.replace("\\", "/") or candidate.endswith("/"):
                        continue
                    if posixpath.dirname(cand_norm) != parent_dir:
                        continue
                    cand_ext = PurePosixPath(cand_norm.lower()).suffix
                    if cand_ext in _MESH_SIDECAR_EXTS:
                        try:
                            _safe_extract_member(zf, candidate, tmp_dir)
                        except (OSError, ValueError, KeyError):
                            pass

        yield extracted_main
