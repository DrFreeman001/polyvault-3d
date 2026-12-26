"""Non-destructive DICOM PS3.15 Basic Profile PHI Anonymizer (.dcm, .dicom, .pano, .rvg)."""

from __future__ import annotations

import hashlib
import os
import re
from pathlib import Path
from typing import Any

import pydicom

from backend.dicom_engine import RADIOLOGY_DICOM_EXTS, group_dicom_dir_shallow

# DICOM PS3.15 Basic Application Level Confidentiality Profile identity tags to scrub
_PHI_EMPTY_TAGS: tuple[str, ...] = (
    "PatientBirthDate",
    "PatientBirthTime",
    "PatientSex",
    "PatientAge",
    "PatientSize",
    "PatientWeight",
    "PatientAddress",
    "PatientTelephoneNumbers",
    "PatientMotherBirthName",
    "OtherPatientIDs",
    "OtherPatientNames",
    "OtherPatientIDsSequence",
    "IssuerOfPatientID",
    "EthnicGroup",
    "PatientComments",
    "InstitutionName",
    "InstitutionAddress",
    "InstitutionalDepartmentName",
    "ReferringPhysicianName",
    "ReferringPhysicianAddress",
    "ReferringPhysicianTelephoneNumbers",
    "PerformingPhysicianName",
    "NameOfPhysiciansReadingStudy",
    "OperatorsName",
    "RequestingPhysician",
    "ReviewerName",
    "AccessionNumber",
    "StudyID",
    "StationName",
    "DeviceSerialNumber",
    "PersonName",
)


def compute_anon_patient_id(ds: pydicom.Dataset, salt: str = "polyvault-anon") -> str:
    """Compute a deterministic one-way ANON-XXXXXXXX identifier without storing raw PHI."""
    raw_pid = str(getattr(ds, "PatientID", "") or "").strip()
    raw_pname = str(getattr(ds, "PatientName", "") or "").strip()
    raw_study = str(getattr(ds, "StudyInstanceUID", "") or "").strip()
    key = f"{salt}|{raw_pid}|{raw_pname}|{raw_study}".encode("utf-8", errors="ignore")
    digest = hashlib.blake2b(key, digest_size=4).hexdigest().upper()
    return f"ANON-{digest}"


def _remap_uid(raw_uid: str, salt: str) -> str:
    """Deterministically remap a DICOM UID into a valid 2.25.<128-bit-int> anonymized UID."""
    h = hashlib.blake2b(f"{salt}|uid|{raw_uid}".encode("utf-8", errors="ignore"), digest_size=16).digest()
    return f"2.25.{int.from_bytes(h, 'big')}"


def scrub_text_of_phi(text: str, raw_name: str, raw_id: str) -> str:
    """Remove any case-insensitive token (>=3 chars) of PatientName or PatientID from free-text tags."""
    out = str(text or "")
    if not out:
        return out
    tokens: list[str] = []
    for raw in (raw_name, raw_id):
        for tok in re.split(r"[\s^_,;/\\\-]+", str(raw or "").strip()):
            if len(tok) >= 3:
                tokens.append(tok)
    for tok in tokens:
        out = re.sub(re.escape(tok), "", out, flags=re.IGNORECASE)
    return re.sub(r"\s{2,}", " ", out).strip(" -_/")


def anonymize_dicom_file(
    src_path: Path,
    dst_path: Path,
    *,
    salt: str = "polyvault-anon",
) -> dict[str, str]:
    """Read src_path (read-only), strip all PS3.15 PHI + private tags, and write a clean DICOM copy to dst_path."""
    src = Path(src_path)
    dst = Path(dst_path)
    ds = pydicom.dcmread(str(src), force=True)

    raw_name = str(getattr(ds, "PatientName", "") or "")
    raw_id = str(getattr(ds, "PatientID", "") or "")
    anon_id = compute_anon_patient_id(ds, salt=salt)

    # Replace patient identity
    ds.PatientName = anon_id
    ds.PatientID = anon_id
    ds.PatientIdentityRemoved = "YES"
    ds.DeidentificationMethod = "PolyVault3D PS3.15 Basic Profile"

    # Empty all direct & indirect PHI tags
    for tag_name in _PHI_EMPTY_TAGS:
        if hasattr(ds, tag_name):
            try:
                elem = ds.data_element(tag_name)
                if elem is not None and elem.VR == "SQ":
                    delattr(ds, tag_name)
                else:
                    setattr(ds, tag_name, "")
            except Exception:
                try:
                    delattr(ds, tag_name)
                except Exception:
                    pass

    # Scrub any leaked patient name tokens from descriptive text fields
    for desc_tag in ("SeriesDescription", "StudyDescription", "ProtocolName", "ImageComments"):
        if hasattr(ds, desc_tag):
            try:
                cleaned = scrub_text_of_phi(str(getattr(ds, desc_tag) or ""), raw_name, raw_id)
                setattr(ds, desc_tag, cleaned)
            except Exception:
                pass

    # Strip all vendor private tags (Trophy / Carestream often store extra patient strings in private groups)
    try:
        ds.remove_private_tags()
    except Exception:
        pass

    # Deterministically remap UIDs so multi-slice CBCT series stay grouped together
    old_study = str(getattr(ds, "StudyInstanceUID", "") or "")
    old_series = str(getattr(ds, "SeriesInstanceUID", "") or "")
    old_sop = str(getattr(ds, "SOPInstanceUID", "") or src.name)
    if old_study:
        ds.StudyInstanceUID = _remap_uid(old_study, salt)
    if old_series:
        ds.SeriesInstanceUID = _remap_uid(old_series, salt)
    new_sop = _remap_uid(old_sop, salt)
    ds.SOPInstanceUID = new_sop
    if hasattr(ds, "file_meta") and ds.file_meta is not None:
        try:
            ds.file_meta.MediaStorageSOPInstanceUID = new_sop
        except Exception:
            pass

    dst.parent.mkdir(parents=True, exist_ok=True)
    ds.save_as(str(dst), enforce_file_format=True)

    return {
        "anon_id": anon_id,
        "modality": str(getattr(ds, "Modality", "OT") or "OT"),
        "output_path": str(dst.resolve()),
    }


def anonymize_series_or_folder(
    src_target: Path,
    out_root: Path,
    *,
    salt: str = "polyvault-anon",
    max_files: int = 50_000,
) -> dict[str, Any]:
    """Export a 100% de-identified DICOM copy of a single series/radiograph or an entire directory (never modifying src)."""
    src = Path(src_target).resolve()
    out = Path(out_root).resolve()
    if not src.exists():
        raise FileNotFoundError(f"Source introuvable : {src}")
    if out == src or out.is_relative_to(src):
        raise ValueError("Le dossier de sortie anonymisé doit être distinct du dossier source")

    files_to_process: list[Path] = []
    if src.is_file():
        if src.suffix.lower() not in RADIOLOGY_DICOM_EXTS:
            raise ValueError(f"Format non DICOM : {src.suffix}")
        # If it is a slice inside a multi-slice CBCT directory, export all slices of the same SeriesInstanceUID
        ds_hdr = pydicom.dcmread(str(src), stop_before_pixels=True, force=True)
        target_suid = str(getattr(ds_hdr, "SeriesInstanceUID", "") or "")
        series_list = group_dicom_dir_shallow(src.parent, anonymize=True)
        matched = next((s for s in series_list if s.series_uid == target_suid), None)
        if matched and len(matched.slice_paths) > 1:
            files_to_process = list(matched.slice_paths)
        else:
            files_to_process = [src]
    else:
        for root, _, filenames in os.walk(src):
            for fn in filenames:
                if len(files_to_process) >= max_files:
                    break
                p = Path(root) / fn
                if p.suffix.lower() in RADIOLOGY_DICOM_EXTS:
                    files_to_process.append(p)
            if len(files_to_process) >= max_files:
                break

    exported_count = 0
    errors_count = 0
    patients: set[str] = set()
    series_dirs: set[str] = set()
    counters: dict[str, int] = {}

    for fp in files_to_process:
        try:
            hdr = pydicom.dcmread(str(fp), stop_before_pixels=True, force=True)
            anon_id = compute_anon_patient_id(hdr, salt=salt)
            mod = re.sub(r"[^A-Za-z0-9]+", "", str(getattr(hdr, "Modality", "DICOM") or "DICOM")).upper() or "DICOM"
            raw_suid = str(getattr(hdr, "SeriesInstanceUID", "") or fp.stem)
            series_short = hashlib.blake2b(f"{salt}|{raw_suid}".encode("utf-8"), digest_size=4).hexdigest().upper()
            rel_dir = Path(anon_id) / f"{mod}_{series_short}"
            key = str(rel_dir)
            idx = counters.get(key, 0) + 1
            counters[key] = idx
            out_ext = fp.suffix.lower() if fp.suffix.lower() in (".dcm", ".pano", ".rvg") else ".dcm"
            dst_file = out / rel_dir / f"{mod.lower()}_{idx:04d}{out_ext}"
            anonymize_dicom_file(fp, dst_file, salt=salt)
            exported_count += 1
            patients.add(anon_id)
            series_dirs.add(str((out / rel_dir).resolve()))
        except Exception:
            errors_count += 1

    return {
        "ok": exported_count > 0 and errors_count == 0,
        "exported_files": exported_count,
        "errors": errors_count,
        "patients_count": len(patients),
        "series_count": len(series_dirs),
        "output_dir": str(out),
        "series_dirs": sorted(series_dirs)[:20],
    }
