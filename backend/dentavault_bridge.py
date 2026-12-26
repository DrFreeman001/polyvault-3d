"""Zero-PHI DentaVault 3D Handoff Bridge (DICOM PS3.15 + stripped NIfTI/NRRD)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pydicom

from backend.dicom_anonymizer import anonymize_series_or_folder, compute_anon_patient_id
from backend.dicom_engine import RADIOLOGY_DICOM_EXTS
from backend.nifti_nrrd_loader import (
    is_nifti_nrrd_path,
    load_nifti_or_nrrd,
    resolve_nifti_nrrd_ext,
    write_stripped_nifti_gz,
    write_stripped_nrrd,
)


def _default_dentavault_inbox() -> Path:
    env_dir = os.environ.get("DENTAVAULT_INBOX_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    return Path.home() / "DentaVault3D" / "Inbox"


def _make_unique_handoff_dir(inbox: Path, anon_id: str) -> Path:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    base_name = f"{anon_id}_{ts}"
    cand = inbox / base_name
    idx = 1
    while cand.exists():
        cand = inbox / f"{base_name}_{idx}"
        idx += 1
    cand.mkdir(parents=True, exist_ok=True)
    return cand


def _resolve_dicom_anon_id(src: Path) -> tuple[str, str]:
    target_file: Path | None = None
    if src.is_file():
        target_file = src
    elif src.is_dir():
        for fp in sorted(src.rglob("*")):
            if fp.is_file() and fp.suffix.lower() in RADIOLOGY_DICOM_EXTS:
                target_file = fp
                break
    if target_file is None:
        raise ValueError(f"No readable DICOM file found in: {src}")
    ds = pydicom.dcmread(str(target_file), stop_before_pixels=True, force=True)
    anon_id = compute_anon_patient_id(ds)
    modality = str(getattr(ds, "Modality", "CT") or "CT").upper()
    return anon_id, modality


def export_anonymized_to_dentavault(
    source_path: Path,
    dentavault_inbox_dir: Path | None = None,
) -> dict[str, Any]:
    """Export an anonymized DICOM series or stripped NIfTI/NRRD volume into DentaVault 3D inbox.

    Creates `ANON-XXXX_<timestamp>/` containing only Zero-PHI imaging files and `handoff_manifest.json`.
    """
    src = Path(source_path).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source radiology path not found: {src}")

    inbox = Path(dentavault_inbox_dir).resolve() if dentavault_inbox_dir is not None else _default_dentavault_inbox().resolve()
    inbox.mkdir(parents=True, exist_ok=True)

    exported_files = 0
    rel_files: list[str] = []
    shape_zyx: list[int] | None = None
    spacing_mm: list[float] | None = None

    if src.is_file() and is_nifti_nrrd_path(src):
        vol, spacing, meta = load_nifti_or_nrrd(src)
        anon_id = str(meta["anon_id"])
        modality = str(meta["modality"])
        source_format = str(meta["format"])
        shape_zyx = [int(x) for x in vol.shape]
        spacing_mm = [round(float(x), 4) for x in spacing]

        handoff_dir = _make_unique_handoff_dir(inbox, anon_id)
        ext = resolve_nifti_nrrd_ext(src)
        if ext in (".nii", ".nii.gz"):
            out_file = handoff_dir / f"{anon_id}.nii.gz"
            write_stripped_nifti_gz(vol, spacing, out_file)
        else:
            out_file = handoff_dir / f"{anon_id}.nrrd"
            write_stripped_nrrd(vol, spacing, out_file, compress=True)
        exported_files = 1
        rel_files = [out_file.name]
    else:
        anon_id, modality = _resolve_dicom_anon_id(src)
        source_format = "dicom"
        handoff_dir = _make_unique_handoff_dir(inbox, anon_id)
        res = anonymize_series_or_folder(src, handoff_dir)
        exported_files = int(res.get("exported_files", 0))
        if exported_files <= 0:
            raise ValueError("Failed to export any anonymized DICOM files for DentaVault handoff")
        rel_files = sorted(
            str(p.relative_to(handoff_dir)).replace("\\", "/")
            for p in handoff_dir.rglob("*")
            if p.is_file()
        )

    # Strictly Zero-PHI manifest: never record raw source_path, original filenames, or patient info
    manifest: dict[str, Any] = {
        "schema": "polyvault-dentavault-handoff-v1",
        "exported_at_utc": datetime.now(timezone.utc).isoformat(),
        "anon_id": anon_id,
        "source_format": source_format,
        "modality": modality,
        "exported_files": exported_files,
        "files": rel_files,
        "phi_stripped": True,
    }
    if shape_zyx is not None:
        manifest["shape_zyx"] = shape_zyx
    if spacing_mm is not None:
        manifest["spacing_mm"] = spacing_mm

    manifest_path = handoff_dir / "handoff_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")

    return {
        "ok": True,
        "anon_id": anon_id,
        "handoff_dir": str(handoff_dir.resolve()),
        "manifest_path": str(manifest_path.resolve()),
        "exported_files": exported_files,
        "source_format": source_format,
    }
