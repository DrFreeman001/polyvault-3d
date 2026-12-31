"""Virtual filesystem helpers for inspecting and materializing 3D models inside .zip, .7z, and .rar archives."""

from __future__ import annotations

import contextlib
import hashlib
import os
import posixpath
import re
import shutil
import subprocess
import tempfile
import threading
import zipfile
from collections.abc import Iterator
from pathlib import Path, PurePosixPath

ARCHIVE_SEP = "::"
SUPPORTED_ARCHIVE_EXTS: frozenset[str] = frozenset({".zip", ".7z", ".rar"})
PARAMETRIC_CAD_SUFFIXES: tuple[str, ...] = (
    ".cad.py",
    ".ocp.py",
    ".cq.py",
    ".b123d.py",
)
_MESH_SIDECAR_EXTS: frozenset[str] = frozenset({".mtl", ".bin", ".png", ".jpg", ".jpeg"})


def is_supported_archive_name(filename: str) -> bool:
    """Return True if filename ends with a supported virtual archive extension (.zip, .7z, .rar)."""
    low = str(filename or "").lower()
    return any(low.endswith(ext) for ext in SUPPORTED_ARCHIVE_EXTS)


def is_virtual_archive_path(path_str: str) -> bool:
    """Return True if path_str points to an archive member using ARCHIVE_SEP ('::')."""
    raw = str(path_str or "")
    if ARCHIVE_SEP not in raw:
        return False
    archive_part, member_part = raw.split(ARCHIVE_SEP, 1)
    return bool(archive_part.strip() and member_part.strip())


def split_archive_path(path_str: str) -> tuple[Path, str]:
    """Split a virtual archive path 'archive.7z::member/path.stl' into (Path, member)."""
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


def _is_safe_archive_member(member: str) -> bool:
    """Reject path traversal (..), absolute paths, drive letters, and all control characters."""
    if not member or any(ord(ch) < 32 or ord(ch) == 127 for ch in member):
        return False
    norm = member.replace("\\", "/")
    if norm.startswith("/") or norm.startswith("~") or ":" in norm:
        return False
    parts = PurePosixPath(norm).parts
    if not parts or any(p in ("..", ".") for p in parts):
        return False
    if any(p.lower() == "__macosx" for p in parts):
        return False
    basename = parts[-1]
    if not basename or basename.startswith("._"):
        return False
    return True


def _matches_3d_entry(filename: str, normalized_exts: set[str] | frozenset[str]) -> bool:
    lower = filename.lower()
    if lower.endswith(PARAMETRIC_CAD_SUFFIXES):
        return True
    suffix = PurePosixPath(lower).suffix
    return bool(suffix and suffix in normalized_exts)


def find_7z_executable() -> str | None:
    """Locate 7-Zip CLI (7z.exe) if installed."""
    found = shutil.which("7z") or shutil.which("7zz")
    if found:
        return found
    for cand in (
        Path(r"C:\Program Files\7-Zip\7z.exe"),
        Path(r"C:\Program Files (x86)\7-Zip\7z.exe"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def find_tar_executable() -> str | None:
    """Locate bsdtar / Windows System32 tar.exe (libarchive) fallback."""
    win_tar = Path(r"C:\Windows\System32\tar.exe")
    if os.name == "nt" and win_tar.is_file():
        return str(win_tar)
    return shutil.which("tar")


def _run_hidden(cmd: list[str], timeout: int = 30) -> subprocess.CompletedProcess[str]:
    kwargs: dict[str, object] = {}
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    return subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
        **kwargs,  # type: ignore[arg-type]
    )


def _list_7z_all_entries_with_crc(archive_path: Path) -> list[tuple[str, int, int]]:
    """List (posix_path, size, crc32_int) for files inside .7z/.rar using 7z.exe -slt or bsdtar fallback."""
    seven_z = find_7z_executable()
    if seven_z:
        try:
            proc = _run_hidden([seven_z, "l", "-slt", "-sccUTF-8", "--", str(archive_path)], timeout=25)
            if proc.returncode == 0:
                entries: list[tuple[str, int, int]] = []
                in_items = False
                cur: dict[str, str] = {}

                def _flush() -> None:
                    p = cur.get("Path", "").replace("\\", "/").lstrip("/")
                    is_folder = cur.get("Folder", "-") == "+"
                    attrs = cur.get("Attributes", "")
                    is_link = "L" in attrs or "l" in attrs or bool(cur.get("Symbolic Link"))
                    try:
                        sz = int(cur.get("Size", "0") or "0")
                    except ValueError:
                        sz = 0
                    raw_crc = cur.get("CRC", "").strip()
                    crc_int = 0
                    if raw_crc and len(raw_crc) <= 8:
                        try:
                            crc_int = int(raw_crc, 16) & 0xFFFFFFFF
                        except ValueError:
                            crc_int = 0
                    if p and not is_folder and not is_link and _is_safe_archive_member(p):
                        entries.append((p, sz, crc_int))

                for line in proc.stdout.splitlines():
                    s = line.strip()
                    if s == "----------":
                        in_items = True
                        cur = {}
                        continue
                    if not in_items:
                        continue
                    if not s:
                        if cur:
                            _flush()
                            cur = {}
                        continue
                    if " = " in line:
                        k, v = line.split(" = ", 1)
                        cur[k.strip()] = v.strip()
                if cur:
                    _flush()
                return entries
        except (OSError, subprocess.SubprocessError):
            pass

    tar_exe = find_tar_executable()
    if tar_exe:
        try:
            proc = _run_hidden([tar_exe, "-tvf", str(archive_path)], timeout=25)
            if proc.returncode == 0:
                entries = []
                # bsdtar -tvf format: "-rw-r--r--  0 0      0       12345 Dec 26 12:00 dir/file.stl"
                line_re = re.compile(r"^([\-dlcbps])\S+\s+\S+\s+\S+\s+\S+\s+(\d+)\s+\S+\s+\S+\s+\S+\s+(.+)$")
                for line in proc.stdout.splitlines():
                    m = line_re.match(line.strip())
                    if not m:
                        continue
                    ftype, size_str, raw_name = m.group(1), m.group(2), m.group(3).strip()
                    if ftype != "-":
                        continue
                    norm_name = raw_name.replace("\\", "/").lstrip("/")
                    if _is_safe_archive_member(norm_name):
                        entries.append((norm_name, int(size_str), 0))
                return entries
        except (OSError, subprocess.SubprocessError):
            pass

    return []


def probe_archive_member_names_lower(archive_path: Path) -> tuple[bool, set[str]]:
    """Return (listing_succeeded, lowercase_posix_member_names) without any entry size cap.

    Distinguishes a confirmed empty archive ``(True, set())`` from a failed listing ``(False, set())``.
    """
    ext = archive_path.suffix.lower()
    if ext == ".zip":
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                return True, {
                    n.replace("\\", "/").lstrip("/").lower()
                    for n in zf.namelist()
                    if not n.endswith("/")
                }
        except (OSError, zipfile.BadZipFile):
            return False, set()

    if ext in (".7z", ".rar"):
        seven_z = find_7z_executable()
        if seven_z:
            try:
                proc = _run_hidden([seven_z, "l", "-slt", "-sccUTF-8", "--", str(archive_path)], timeout=45)
                if proc.returncode == 0:
                    members: set[str] = set()
                    in_items = False
                    cur: dict[str, str] = {}

                    def _flush() -> None:
                        p = cur.get("Path", "").replace("\\", "/").lstrip("/")
                        is_folder = cur.get("Folder", "-") == "+"
                        attrs = cur.get("Attributes", "")
                        is_link = "L" in attrs or "l" in attrs or bool(cur.get("Symbolic Link"))
                        if p and not is_folder and not is_link:
                            members.add(p.lower())

                    for line in proc.stdout.splitlines():
                        s = line.strip()
                        if s == "----------":
                            in_items = True
                            cur = {}
                            continue
                        if not in_items:
                            continue
                        if not s:
                            if cur:
                                _flush()
                                cur = {}
                            continue
                        if " = " in line:
                            k, v = line.split(" = ", 1)
                            cur[k.strip()] = v.strip()
                    if cur:
                        _flush()
                    return True, members
            except (OSError, subprocess.SubprocessError):
                pass

        tar_exe = find_tar_executable()
        if tar_exe:
            try:
                proc = _run_hidden([tar_exe, "-tvf", str(archive_path)], timeout=45)
                if proc.returncode == 0:
                    members = set()
                    line_re = re.compile(r"^([\-dlcbps])\S+\s+\S+\s+\S+\s+\S+\s+\d+\s+\S+\s+\S+\s+\S+\s+(.+)$")
                    for line in proc.stdout.splitlines():
                        m = line_re.match(line.strip())
                        if m and m.group(1) == "-":
                            norm = m.group(2).strip().replace("\\", "/").lstrip("/")
                            if norm:
                                members.add(norm.lower())
                    return True, members
            except (OSError, subprocess.SubprocessError):
                pass

    return False, set()


def _list_7z_all_entries(archive_path: Path) -> list[tuple[str, int]]:
    """List (posix_path, size) for files inside .7z/.rar using 7z.exe -slt or bsdtar fallback."""
    return [(p, sz) for p, sz, _crc in _list_7z_all_entries_with_crc(archive_path)]


def list_archive_3d_entries_with_crc(
    archive_path: Path,
    supported_exts: set[str] | frozenset[str],
    max_entry_bytes: int = 262_144_000,
) -> list[tuple[str, int, int]]:
    """List (member, uncompressed_size, crc32_int) for 3D entries inside .zip, .7z, or .rar.

    For .zip archives, reads CRC-32 directly from the central directory with zero decompression.
    For .7z and .rar archives, reads CRC-32 from `7z l -slt` headers with zero decompression (0 on bsdtar fallback).
    """
    norm_exts = {
        ext.lower() if ext.startswith(".") else f".{ext.lower()}"
        for ext in supported_exts
        if ext
    }
    ext = archive_path.suffix.lower()
    results: list[tuple[str, int, int]] = []

    if ext == ".zip":
        try:
            with zipfile.ZipFile(archive_path, "r") as zf:
                for info in zf.infolist():
                    if info.is_dir():
                        continue
                    name = info.filename.replace("\\", "/")
                    if not _is_safe_archive_member(name):
                        continue
                    size = int(info.file_size)
                    if size <= 0 or size > max_entry_bytes:
                        continue
                    if _matches_3d_entry(name, norm_exts):
                        results.append((name, size, int(info.CRC) & 0xFFFFFFFF))
        except (OSError, zipfile.BadZipFile):
            return []
        return results

    if ext in (".7z", ".rar"):
        for name, size, crc_int in _list_7z_all_entries_with_crc(archive_path):
            if size <= 0 or size > max_entry_bytes:
                continue
            if _matches_3d_entry(name, norm_exts):
                results.append((name, size, crc_int))
        return results

    return []


def stream_zip_members_blake2b(
    archive_path: Path,
    members: list[tuple[int, str]],
    cancel_event: threading.Event | None = None,
) -> list[tuple[int, str]]:
    """Open a .zip archive ONCE and stream requested (model_id, member) entries into BLAKE2b-256 in memory."""
    if not members or (cancel_event is not None and cancel_event.is_set()):
        return []
    results: list[tuple[int, str]] = []
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            names = zf.namelist()
            name_set = set(names)
            lower_map = {n.replace("\\", "/").lower(): n for n in names}
            for model_id, member in members:
                if cancel_event is not None and cancel_event.is_set():
                    break
                member_norm = str(member or "").replace("\\", "/").lstrip("/")
                if not _is_safe_archive_member(member_norm):
                    continue
                target = (
                    member_norm
                    if member_norm in name_set
                    else (member if member in name_set else lower_map.get(member_norm.lower()))
                )
                if target is None:
                    continue
                try:
                    h = hashlib.blake2b(digest_size=32)
                    aborted = False
                    with zf.open(target, "r") as src:
                        while True:
                            if cancel_event is not None and cancel_event.is_set():
                                aborted = True
                                break
                            chunk = src.read(262144)
                            if not chunk:
                                break
                            h.update(chunk)
                    if aborted:
                        break
                    results.append((int(model_id), h.hexdigest()))
                except (OSError, KeyError, zipfile.BadZipFile, RuntimeError, ValueError):
                    continue
    except (OSError, zipfile.BadZipFile):
        return results
    return results


def list_archive_3d_entries(
    archive_path: Path,
    supported_exts: set[str] | frozenset[str],
    max_entry_bytes: int = 262_144_000,
) -> list[tuple[str, int]]:
    """List 3D model entries inside a .zip, .7z, or .rar archive without permanent extraction."""
    return [
        (name, size)
        for name, size, _crc in list_archive_3d_entries_with_crc(
            archive_path,
            supported_exts,
            max_entry_bytes=max_entry_bytes,
        )
    ]


def list_zip_3d_entries(
    zip_path: Path,
    supported_exts: set[str] | frozenset[str],
    max_entry_bytes: int = 262_144_000,
) -> list[tuple[str, int]]:
    """Backwards-compatible alias for list_archive_3d_entries."""
    return list_archive_3d_entries(zip_path, supported_exts, max_entry_bytes=max_entry_bytes)


def _safe_extract_zip_member(zf: zipfile.ZipFile, member_name: str, dest_dir: Path) -> Path:
    if not _is_safe_archive_member(member_name):
        raise ValueError(f"Unsafe archive member name: {member_name!r}")
    leaf_name = PurePosixPath(member_name.replace("\\", "/")).name
    dest_path = dest_dir / leaf_name
    with zf.open(member_name, "r") as src, dest_path.open("wb") as dst:
        while chunk := src.read(65536):
            dst.write(chunk)
    return dest_path


def _compute_archive_timeout_s(archive_path: Path, member_count: int = 1) -> int:
    """Compute a unified bounded extraction timeout (60s-300s) scaled by archive size and batch size."""
    try:
        arch_mb = archive_path.stat().st_size / (1024 * 1024)
    except OSError:
        arch_mb = 50.0
    return max(60, min(300, int(arch_mb / 8.0) + 45 + min(60, max(0, member_count - 1) // 4)))


def _extract_7z_or_rar_members(archive_path: Path, members: list[str], tmp_dir: Path) -> None:
    """Extract only specific validated member paths from .7z/.rar/.zip(Deflate64) into tmp_dir."""
    safe_members = [m for m in members if _is_safe_archive_member(m)]
    if not safe_members:
        raise ValueError("No valid archive members requested")

    timeout_s = _compute_archive_timeout_s(archive_path, len(safe_members))

    seven_z = find_7z_executable()
    if seven_z:
        # 7z e with @listfile + -spd (literal filenames, no wildcard or leading -/@ switch confusion)
        Path(tmp_dir).mkdir(parents=True, exist_ok=True)
        listfile = Path(tmp_dir) / "_pv_single_list.txt"
        try:
            listfile.write_text("\n".join(safe_members), encoding="utf-8")
            cmd = [
                seven_z,
                "e",
                "-y",
                "-aoa",
                "-spd",
                "-scsUTF-8",
                f"-o{tmp_dir}",
                str(archive_path.resolve()),
                f"@{listfile}",
            ]
            proc = _run_hidden(cmd, timeout=timeout_s)
            if proc.returncode in (0, 1):
                return
        finally:
            try:
                listfile.unlink()
            except OSError:
                pass

    tar_exe = find_tar_executable()
    if tar_exe:
        cmd = [tar_exe, "-xf", str(archive_path.resolve()), "-C", str(tmp_dir), "--", *safe_members]
        proc = _run_hidden(cmd, timeout=timeout_s)
        if proc.returncode == 0:
            return

    raise FileNotFoundError(f"Unable to extract {safe_members[0]!r} from {archive_path.name} (7z/tar failed)")


def batch_extract_archive_members(
    archive_path: Path,
    members: list[str],
    tmp_dir: Path,
    timeout: int | None = None,
) -> dict[str, Path]:
    """Extract many validated members from .7z/.rar in a single sequential pass, preserving relative paths."""
    safe_members: list[str] = []
    seen: set[str] = set()
    for raw_m in members:
        norm = str(raw_m or "").replace("\\", "/").lstrip("/")
        if norm and norm not in seen and _is_safe_archive_member(norm):
            seen.add(norm)
            safe_members.append(norm)
    if not safe_members:
        return {}

    eff_timeout = timeout if timeout is not None else _compute_archive_timeout_s(archive_path, len(safe_members))
    dest_root = Path(tmp_dir).resolve()
    dest_root.mkdir(parents=True, exist_ok=True)
    extracted_ok = False

    seven_z = find_7z_executable()
    if seven_z:
        listfile = dest_root / "_pv_members_list.txt"
        try:
            listfile.write_text("\n".join(safe_members), encoding="utf-8")
            cmd = [
                seven_z,
                "x",
                "-y",
                "-aoa",
                "-spd",
                "-scsUTF-8",
                f"-o{dest_root}",
                str(archive_path.resolve()),
                f"@{listfile}",
            ]
            proc = _run_hidden(cmd, timeout=eff_timeout)
            if proc.returncode in (0, 1):
                extracted_ok = True
        except (OSError, subprocess.SubprocessError):
            extracted_ok = False
        finally:
            try:
                listfile.unlink()
            except OSError:
                pass

    if not extracted_ok:
        tar_exe = find_tar_executable()
        if tar_exe:
            # Chunk arguments so CreateProcessW command line never exceeds Windows 32 KB limit
            chunk: list[str] = []
            chunk_chars = 0
            for m in safe_members:
                if chunk and (chunk_chars + len(m) > 12000 or len(chunk) >= 64):
                    try:
                        _run_hidden([tar_exe, "-xf", str(archive_path), "-C", str(dest_root), "--", *chunk], timeout=eff_timeout)
                    except (OSError, subprocess.SubprocessError):
                        pass
                    chunk = []
                    chunk_chars = 0
                chunk.append(m)
                chunk_chars += len(m) + 3
            if chunk:
                try:
                    _run_hidden([tar_exe, "-xf", str(archive_path), "-C", str(dest_root), "--", *chunk], timeout=eff_timeout)
                except (OSError, subprocess.SubprocessError):
                    pass

    found: dict[str, Path] = {}
    for norm in safe_members:
        cand = dest_root / Path(*PurePosixPath(norm).parts)
        if cand.is_file() and not cand.is_symlink():
            try:
                resolved = cand.resolve()
                if resolved.is_relative_to(dest_root):
                    found[norm] = resolved
            except OSError:
                continue
    return found


@contextlib.contextmanager
def materialize_model_path(path_str: str) -> Iterator[Path]:
    """Yield a real local Path for either a disk file or a virtual archive::member path."""
    if not is_virtual_archive_path(path_str):
        yield Path(path_str)
        return

    archive_path, member = split_archive_path(path_str)
    member_norm = member.replace("\\", "/")
    if not _is_safe_archive_member(member_norm):
        raise ValueError(f"Unsafe archive member path: {member!r}")

    ext = archive_path.suffix.lower()
    with tempfile.TemporaryDirectory(prefix="pv_vfs_") as tmp_dir_str:
        tmp_dir = Path(tmp_dir_str).resolve()

        if ext == ".zip":
            used_7z_fallback = False
            target_member: str | None = None
            to_extract: list[str] = []
            try:
                with zipfile.ZipFile(archive_path, "r") as zf:
                    names = zf.namelist()
                    target_member = member_norm if member_norm in names else None
                    if target_member is None:
                        lower_map = {n.replace("\\", "/").lower(): n for n in names}
                        target_member = lower_map.get(member_norm.lower())
                    if target_member is None:
                        raise FileNotFoundError(f"Archive member not found: {member!r} in {archive_path}")

                    to_extract = [target_member]
                    main_ext = PurePosixPath(target_member.lower()).suffix
                    if main_ext in (".obj", ".gltf"):
                        parent_dir = posixpath.dirname(target_member.replace("\\", "/"))
                        for candidate in names:
                            cand_norm = candidate.replace("\\", "/")
                            if cand_norm == target_member.replace("\\", "/") or candidate.endswith("/"):
                                continue
                            if posixpath.dirname(cand_norm) != parent_dir:
                                continue
                            if PurePosixPath(cand_norm.lower()).suffix in _MESH_SIDECAR_EXTS:
                                to_extract.append(candidate)

                    extracted_main = _safe_extract_zip_member(zf, target_member, tmp_dir)
                    for sidecar in to_extract[1:]:
                        try:
                            _safe_extract_zip_member(zf, sidecar, tmp_dir)
                        except (OSError, ValueError, KeyError, NotImplementedError):
                            pass
            except (NotImplementedError, RuntimeError, zipfile.BadZipFile):
                # Deflate64 (compress_type=9), LZMA, PPMd, or Zstd .zip -> extract via 7z.exe / tar.exe
                if not to_extract:
                    to_extract = [target_member or member_norm]
                _extract_7z_or_rar_members(archive_path, to_extract, tmp_dir)
                leaf_name = PurePosixPath(to_extract[0]).name
                flat_cand = tmp_dir / leaf_name
                nested_cand = tmp_dir / Path(*PurePosixPath(to_extract[0]).parts)
                extracted_main = flat_cand if flat_cand.is_file() else nested_cand
                if not extracted_main.is_file() or extracted_main.is_symlink():
                    raise FileNotFoundError(f"Extracted ZIP member missing: {member!r}") from None
                resolved = extracted_main.resolve()
                if not resolved.is_relative_to(tmp_dir):
                    raise ValueError(f"Path traversal blocked after ZIP fallback extraction: {member!r}") from None
                extracted_main = resolved
                used_7z_fallback = True
            _ = used_7z_fallback
            yield extracted_main
            return

        if ext in (".7z", ".rar"):
            all_entries = [p for p, _ in _list_7z_all_entries(archive_path)]
            target_member = member_norm if member_norm in all_entries else None
            if target_member is None:
                lower_map = {p.lower(): p for p in all_entries}
                target_member = lower_map.get(member_norm.lower())
            if target_member is None:
                raise FileNotFoundError(f"Archive member not found: {member!r} in {archive_path}")

            to_extract = [target_member]
            main_ext = PurePosixPath(target_member.lower()).suffix
            if main_ext in (".obj", ".gltf"):
                parent_dir = posixpath.dirname(target_member)
                for cand in all_entries:
                    if cand == target_member:
                        continue
                    if posixpath.dirname(cand) != parent_dir:
                        continue
                    if PurePosixPath(cand.lower()).suffix in _MESH_SIDECAR_EXTS:
                        to_extract.append(cand)

            _extract_7z_or_rar_members(archive_path, to_extract, tmp_dir)

            leaf_name = PurePosixPath(target_member).name
            flat_cand = tmp_dir / leaf_name
            nested_cand = tmp_dir / Path(*PurePosixPath(target_member).parts)
            extracted_main = flat_cand if flat_cand.is_file() else nested_cand
            if not extracted_main.is_file() or extracted_main.is_symlink():
                raise FileNotFoundError(f"Extracted member missing or symlink: {member!r}")
            resolved = extracted_main.resolve()
            if not resolved.is_relative_to(tmp_dir):
                raise ValueError(f"Path traversal blocked after extraction: {member!r}")
            yield resolved
            return

        raise ValueError(f"Unsupported archive format: {archive_path.suffix}")
