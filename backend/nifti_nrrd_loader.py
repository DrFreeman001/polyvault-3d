"""Pure NumPy + stdlib NIfTI-1 (.nii, .nii.gz) & NRRD (.nrrd) 3D Volume Loader (Zero-PHI)."""

from __future__ import annotations

import gzip
import hashlib
import math
import re
import struct
from pathlib import Path
from typing import Any

import numpy as np

NIFTI_NRRD_EXTS: tuple[str, ...] = (".nii", ".nii.gz", ".nrrd")

# NIfTI-1 datatype code -> numpy dtype char (without endianness prefix)
_NIFTI_DTYPE_MAP: dict[int, tuple[str, int]] = {
    2: ("u1", 1),    # DT_UINT8
    4: ("i2", 2),    # DT_INT16
    8: ("i4", 4),    # DT_INT32
    16: ("f4", 4),   # DT_FLOAT32
    64: ("f8", 8),   # DT_FLOAT64
    256: ("i1", 1),  # DT_INT8
    512: ("u2", 2),  # DT_UINT16
    768: ("u4", 4),  # DT_UINT32
}

# NRRD type string -> numpy dtype char (without endianness prefix)
_NRRD_TYPE_MAP: dict[str, str] = {
    "signed char": "i1",
    "int8": "i1",
    "int8_t": "i1",
    "uchar": "u1",
    "unsigned char": "u1",
    "uint8": "u1",
    "uint8_t": "u1",
    "short": "i2",
    "short int": "i2",
    "signed short": "i2",
    "signed short int": "i2",
    "int16": "i2",
    "int16_t": "i2",
    "ushort": "u2",
    "unsigned short": "u2",
    "unsigned short int": "u2",
    "uint16": "u2",
    "uint16_t": "u2",
    "int": "i4",
    "signed int": "i4",
    "int32": "i4",
    "int32_t": "i4",
    "uint": "u4",
    "unsigned int": "u4",
    "uint32": "u4",
    "uint32_t": "u4",
    "float": "f4",
    "float32": "f4",
    "double": "f8",
    "float64": "f8",
}


def resolve_nifti_nrrd_ext(filename: str | Path) -> str:
    """Return canonical lowercase extension ('.nii.gz', '.nii', '.nrrd') or ''."""
    low = str(filename or "").strip().lower()
    if low.endswith(".nii.gz"):
        return ".nii.gz"
    if low.endswith(".nii"):
        return ".nii"
    if low.endswith(".nrrd"):
        return ".nrrd"
    return ""


def is_nifti_nrrd_path(path: str | Path) -> bool:
    return bool(resolve_nifti_nrrd_ext(path))


def _compute_zero_phi_id(prefix: str, vol: np.ndarray, spacing_mm: tuple[float, float, float]) -> str:
    """Compute a deterministic Zero-PHI identifier from voxel geometry & sampled content (never filenames/comments)."""
    h = hashlib.blake2b(digest_size=4)
    h.update(f"{prefix}|{vol.shape}|{spacing_mm[0]:.4f}|{spacing_mm[1]:.4f}|{spacing_mm[2]:.4f}|".encode("ascii"))
    flat = vol.ravel()
    if flat.size > 0:
        stride = max(1, flat.size // 4096)
        sample = np.ascontiguousarray(flat[::stride], dtype=np.float32)
        h.update(sample.tobytes())
    return f"ANON-{prefix}-{h.hexdigest().upper()}"


def _sanitize_spacing(val: float, default: float = 1.0) -> float:
    try:
        f = float(val)
        if math.isfinite(f) and f > 1e-5:
            return round(f, 4)
    except Exception:
        pass
    return default


def load_nifti_volume(path: Path) -> tuple[np.ndarray, tuple[float, float, float], dict[str, Any]]:
    """Load a NIfTI-1 (.nii or .nii.gz) 3D volume as float32 (Z, Y, X) with (dz, dy, dx) mm spacing.

    Strips all free-text header comments (descrip, aux_file, extensions) and emits a deterministic Zero-PHI ID.
    """
    fp = Path(path)
    if not fp.is_file():
        raise FileNotFoundError(f"NIfTI file not found: {fp}")

    raw_bytes = fp.read_bytes()
    if fp.name.lower().endswith(".nii.gz") or raw_bytes[:2] == b"\x1f\x8b":
        raw_bytes = gzip.decompress(raw_bytes)

    if len(raw_bytes) < 348:
        raise ValueError(f"Invalid NIfTI-1 file (too short: {len(raw_bytes)} bytes)")

    hdr_le = struct.unpack("<i", raw_bytes[0:4])[0]
    hdr_be = struct.unpack(">i", raw_bytes[0:4])[0]
    if hdr_le == 348:
        endian = "<"
    elif hdr_be == 348:
        endian = ">"
    else:
        raise ValueError(f"Unsupported NIfTI header size (expected 348, got LE={hdr_le}/BE={hdr_be})")

    dims = struct.unpack(f"{endian}8h", raw_bytes[40:56])
    ndim = int(dims[0])
    if ndim < 2 or ndim > 7:
        raise ValueError(f"Invalid NIfTI ndim: {ndim}")
    nx = int(dims[1])
    ny = int(dims[2])
    nz = int(dims[3]) if ndim >= 3 and int(dims[3]) > 0 else 1
    if nx <= 0 or ny <= 0 or nz <= 0:
        raise ValueError(f"Invalid NIfTI dimensions: ({nx}, {ny}, {nz})")

    datatype, _bitpix = struct.unpack(f"{endian}hh", raw_bytes[70:74])
    if datatype not in _NIFTI_DTYPE_MAP:
        raise ValueError(f"Unsupported NIfTI datatype code: {datatype}")
    dtype_code, itemsize = _NIFTI_DTYPE_MAP[datatype]

    pixdim = struct.unpack(f"{endian}8f", raw_bytes[76:108])
    dx = _sanitize_spacing(abs(pixdim[1]), 1.0)
    dy = _sanitize_spacing(abs(pixdim[2]), 1.0)
    dz = _sanitize_spacing(abs(pixdim[3]), 1.0)
    spacing_mm = (dz, dy, dx)

    vox_offset_f, scl_slope, scl_inter = struct.unpack(f"{endian}3f", raw_bytes[108:120])
    vox_offset = int(round(vox_offset_f)) if (math.isfinite(vox_offset_f) and vox_offset_f >= 348.0) else 352

    voxel_count = nx * ny * nz
    needed_bytes = voxel_count * itemsize
    if vox_offset + needed_bytes > len(raw_bytes):
        raise ValueError(
            f"Truncated NIfTI voxel data: need {vox_offset + needed_bytes} bytes, got {len(raw_bytes)}"
        )

    dt = np.dtype(f"{endian}{dtype_code}")
    arr = np.frombuffer(raw_bytes, dtype=dt, count=voxel_count, offset=vox_offset)
    # NIfTI stores voxels in Fortran (X, Y, Z) order -> C-order (Z, Y, X)
    vol = arr.reshape((nz, ny, nx)).astype(np.float32, copy=True)

    if math.isfinite(scl_slope) and scl_slope != 0.0:
        inter = float(scl_inter) if math.isfinite(scl_inter) else 0.0
        vol = vol * np.float32(scl_slope) + np.float32(inter)

    # Zero-PHI: intentionally ignore descrip (148..228), aux_file (228..252), and extension bytes
    anon_id = _compute_zero_phi_id("NII", vol, spacing_mm)
    meta: dict[str, Any] = {
        "format": "nifti",
        "anon_id": anon_id,
        "modality": "NIFTI",
        "shape_zyx": (nz, ny, nx),
        "spacing_mm": spacing_mm,
        "datatype_code": int(datatype),
        "phi_stripped": True,
    }
    return vol, spacing_mm, meta


def _parse_nrrd_space_directions(raw: str) -> tuple[float, float, float] | None:
    vecs = re.findall(r"\(([^)]+)\)", raw)
    if len(vecs) < 3:
        return None
    norms: list[float] = []
    for v_str in vecs[:3]:
        parts = [float(p.strip()) for p in v_str.split(",") if p.strip()]
        if len(parts) != 3:
            return None
        mag = math.sqrt(sum(c * c for c in parts))
        norms.append(_sanitize_spacing(mag, 1.0))
    # NRRD axes order: (X, Y, Z) -> return (dz, dy, dx)
    return (norms[2], norms[1], norms[0])


def load_nrrd_volume(path: Path) -> tuple[np.ndarray, tuple[float, float, float], dict[str, Any]]:
    """Load an NRRD (NRRD0001..NRRD0005) 3D volume as float32 (Z, Y, X) with (dz, dy, dx) mm spacing.

    Strips all free-text comments (#...) and key:=value custom metadata; emits a deterministic Zero-PHI ID.
    """
    fp = Path(path)
    if not fp.is_file():
        raise FileNotFoundError(f"NRRD file not found: {fp}")

    raw_bytes = fp.read_bytes()
    sep_idx = raw_bytes.find(b"\n\n")
    sep_len = 2
    crlf_idx = raw_bytes.find(b"\r\n\r\n")
    if crlf_idx != -1 and (sep_idx == -1 or crlf_idx < sep_idx):
        sep_idx = crlf_idx
        sep_len = 4

    if sep_idx == -1:
        header_bytes = raw_bytes
        payload_bytes = b""
    else:
        header_bytes = raw_bytes[:sep_idx]
        payload_bytes = raw_bytes[sep_idx + sep_len :]

    header_lines = header_bytes.decode("latin-1", errors="ignore").splitlines()
    if not header_lines or not re.match(r"^NRRD000[1-5]\b", header_lines[0].strip()):
        raise ValueError("Invalid NRRD magic (expected NRRD0001..NRRD0005)")

    fields: dict[str, str] = {}
    for line in header_lines[1:]:
        s = line.strip()
        if not s or s.startswith("#"):
            # Strip comments completely (Zero-PHI)
            continue
        if ":=" in s:
            # Strip custom key:=value free-text metadata completely (Zero-PHI)
            continue
        if ":" in s:
            k, v = s.split(":", 1)
            fields[k.strip().lower()] = v.strip()

    dim = int(fields.get("dimension", "0"))
    if dim != 3:
        raise ValueError(f"Unsupported NRRD dimension: {dim} (expected 3)")

    sizes_toks = fields.get("sizes", "").split()
    if len(sizes_toks) != 3:
        raise ValueError(f"Invalid NRRD sizes: {fields.get('sizes', '')!r}")
    nx, ny, nz = (int(sizes_toks[0]), int(sizes_toks[1]), int(sizes_toks[2]))
    if nx <= 0 or ny <= 0 or nz <= 0:
        raise ValueError(f"Invalid NRRD dimensions: ({nx}, {ny}, {nz})")

    type_key = " ".join(fields.get("type", "").lower().split())
    if type_key not in _NRRD_TYPE_MAP:
        raise ValueError(f"Unsupported NRRD type: {type_key!r}")
    dtype_code = _NRRD_TYPE_MAP[type_key]

    endian_str = fields.get("endian", "little").strip().lower()
    if endian_str == "big":
        endian = ">"
    elif endian_str == "little":
        endian = "<"
    else:
        raise ValueError(f"Unsupported NRRD endian: {endian_str!r}")

    spacing_mm = (1.0, 1.0, 1.0)
    if "space directions" in fields:
        parsed_sd = _parse_nrrd_space_directions(fields["space directions"])
        if parsed_sd is not None:
            spacing_mm = parsed_sd
    elif "spacings" in fields:
        sp_toks = fields["spacings"].split()
        if len(sp_toks) >= 3:
            dx = _sanitize_spacing(float(sp_toks[0]) if sp_toks[0].lower() != "nan" else 1.0, 1.0)
            dy = _sanitize_spacing(float(sp_toks[1]) if sp_toks[1].lower() != "nan" else 1.0, 1.0)
            dz = _sanitize_spacing(float(sp_toks[2]) if sp_toks[2].lower() != "nan" else 1.0, 1.0)
            spacing_mm = (dz, dy, dx)

    data_file = fields.get("data file") or fields.get("datafile")
    if data_file and not payload_bytes:
        detached = (fp.parent / data_file).resolve()
        if detached.is_file() and detached.parent == fp.parent.resolve():
            payload_bytes = detached.read_bytes()

    encoding = fields.get("encoding", "raw").strip().lower()
    if encoding in ("gzip", "gz"):
        payload_bytes = gzip.decompress(payload_bytes)
    elif encoding != "raw":
        raise ValueError(f"Unsupported NRRD encoding: {encoding!r} (supported: raw, gzip)")

    dt = np.dtype(f"{endian}{dtype_code}")
    voxel_count = nx * ny * nz
    needed_bytes = voxel_count * dt.itemsize
    if len(payload_bytes) < needed_bytes:
        raise ValueError(f"Truncated NRRD voxel data: need {needed_bytes} bytes, got {len(payload_bytes)}")

    arr = np.frombuffer(payload_bytes, dtype=dt, count=voxel_count)
    vol = arr.reshape((nz, ny, nx)).astype(np.float32, copy=True)

    anon_id = _compute_zero_phi_id("NRRD", vol, spacing_mm)
    meta: dict[str, Any] = {
        "format": "nrrd",
        "anon_id": anon_id,
        "modality": "NRRD",
        "shape_zyx": (nz, ny, nx),
        "spacing_mm": spacing_mm,
        "nrrd_type": type_key,
        "encoding": encoding,
        "phi_stripped": True,
    }
    return vol, spacing_mm, meta


def load_nifti_or_nrrd(path: Path) -> tuple[np.ndarray, tuple[float, float, float], dict[str, Any]]:
    """Dispatch loader for .nii, .nii.gz, and .nrrd volumes."""
    ext = resolve_nifti_nrrd_ext(path)
    if ext in (".nii", ".nii.gz"):
        return load_nifti_volume(path)
    if ext == ".nrrd":
        return load_nrrd_volume(path)
    raise ValueError(f"Not a NIfTI/NRRD file: {path}")


def write_stripped_nifti_gz(
    vol_zyx: np.ndarray,
    spacing_mm: tuple[float, float, float],
    dst_path: Path,
    *,
    dtype: Any = np.float32,
) -> Path:
    """Write a clean, Zero-PHI NIfTI-1 (.nii.gz) volume with zero free-text descrip/aux_file/extensions."""
    arr = np.ascontiguousarray(vol_zyx, dtype=dtype)
    if arr.ndim != 3:
        raise ValueError(f"Expected 3D (Z, Y, X) volume, got shape {arr.shape}")
    nz, ny, nx = arr.shape
    dz, dy, dx = (float(spacing_mm[0]), float(spacing_mm[1]), float(spacing_mm[2]))

    dtype_code_inv = {
        np.dtype("uint8"): (2, 8, "<u1"),
        np.dtype("int16"): (4, 16, "<i2"),
        np.dtype("int32"): (8, 32, "<i4"),
        np.dtype("float32"): (16, 32, "<f4"),
        np.dtype("float64"): (64, 64, "<f8"),
        np.dtype("uint16"): (512, 16, "<u2"),
    }
    np_dt = np.dtype(arr.dtype)
    if np_dt not in dtype_code_inv:
        arr = arr.astype(np.float32)
        np_dt = np.dtype("float32")
    nii_code, bitpix, le_dt = dtype_code_inv[np_dt]

    hdr = bytearray(352)
    struct.pack_into("<i", hdr, 0, 348)
    struct.pack_into("<8h", hdr, 40, 3, nx, ny, nz, 1, 1, 1, 1)
    struct.pack_into("<hh", hdr, 70, nii_code, bitpix)
    struct.pack_into("<8f", hdr, 76, 1.0, dx, dy, dz, 0.0, 0.0, 0.0, 0.0)
    struct.pack_into("<3f", hdr, 108, 352.0, 1.0, 0.0)
    hdr[344:348] = b"n+1\x00"

    raw_vox = np.ascontiguousarray(arr, dtype=np.dtype(le_dt)).tobytes(order="C")
    out = Path(dst_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    if out.name.lower().endswith(".gz"):
        with gzip.open(out, "wb", compresslevel=6) as gz:
            gz.write(hdr)
            gz.write(raw_vox)
    else:
        out.write_bytes(bytes(hdr) + raw_vox)
    return out


def write_stripped_nrrd(
    vol_zyx: np.ndarray,
    spacing_mm: tuple[float, float, float],
    dst_path: Path,
    *,
    compress: bool = True,
    dtype: Any = np.float32,
) -> Path:
    """Write a clean, Zero-PHI NRRD0004 volume with zero comments or custom key:=value metadata."""
    arr = np.ascontiguousarray(vol_zyx, dtype=dtype)
    if arr.ndim != 3:
        raise ValueError(f"Expected 3D (Z, Y, X) volume, got shape {arr.shape}")
    nz, ny, nx = arr.shape
    dz, dy, dx = (float(spacing_mm[0]), float(spacing_mm[1]), float(spacing_mm[2]))

    nrrd_type_inv = {
        np.dtype("uint8"): ("uint8", "<u1"),
        np.dtype("int16"): ("int16", "<i2"),
        np.dtype("uint16"): ("uint16", "<u2"),
        np.dtype("int32"): ("int32", "<i4"),
        np.dtype("float32"): ("float", "<f4"),
        np.dtype("float64"): ("double", "<f8"),
    }
    np_dt = np.dtype(arr.dtype)
    if np_dt not in nrrd_type_inv:
        arr = arr.astype(np.float32)
        np_dt = np.dtype("float32")
    nrrd_type, le_dt = nrrd_type_inv[np_dt]

    raw_vox = np.ascontiguousarray(arr, dtype=np.dtype(le_dt)).tobytes(order="C")
    encoding = "gzip" if compress else "raw"
    payload = gzip.compress(raw_vox, compresslevel=6) if compress else raw_vox

    header = (
        "NRRD0004\n"
        f"type: {nrrd_type}\n"
        "dimension: 3\n"
        f"sizes: {nx} {ny} {nz}\n"
        f"space directions: ({dx:.4f},0,0) (0,{dy:.4f},0) (0,0,{dz:.4f})\n"
        "endian: little\n"
        f"encoding: {encoding}\n"
        "\n"
    ).encode("ascii")

    out = Path(dst_path)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_bytes(header + payload)
    return out
