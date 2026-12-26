🇬🇧 **English** | [🇫🇷 Français](README_RADIOLOGY.fr.md)

# PolyVault 3D — `radiology-dicom` Branch (CBCT, CT, MRI, Panoramic `.pano` / `.rvg` & Printable PLA+TPU Anatomy)

This dedicated branch extends **PolyVault 3D v2.2** into a 100% local, privacy-first **Dental CBCT, Hospital CT, MRI & Panoramic Radiology** workbench with 3D-printable anatomical mesh synthesis (see [docs/RADIOLOGY_DICOM_STUDY.md](docs/RADIOLOGY_DICOM_STUDY.md)).

## Full Integrated Capabilities
- **Multi-Modality DICOM Ingestion & Native JPEG-Lossless Decoding (`python-gdcm`)**: Reads hospital `CT`, Carestream/Trophy `CBCT` (`.dcm`, `TransferSyntaxUID 1.2.840.10008.1.2.4.70`), `MRI` (`MR`), Dental Panoramic X-rays (`.pano`, `PX`), and Intra-Oral radiographs (`.rvg`, `IO`). Multi-slice 3D exams are grouped automatically into one entry per `SeriesInstanceUID`.
- **Zero-PHI Privacy & Non-Destructive PS3.15 Anonymizer (`backend/dicom_anonymizer.py`)**:
  - Automatically replaces patient names/IDs with deterministic one-way hashes (`ANON-XXXXXXXX`), scrubs name tokens from descriptions, and hides patient folder names from SQLite projects.
  - Built-in non-destructive exporter (`POST /api/dicom/{id}/export-anonymized`, UI button **🛡️ Export Anonymized DICOM Copy**, or CLI `python polyvault.py --anonymize-dicom <src> --anon-out <dst>`) strips all PS3.15 PHI tags, private vendor tags, and `.txt`/`.xml` patient files while leaving original archives untouched.
- **Interactive 3-Plane MPR & Auto-Contrast MRI/Panoramic Viewer**: Thread-safe LRU volume cache, Axial/Coronal/Sagittal sliders + mouse-wheel scrolling, clinical CT Hounsfield presets (`WL/WW`), and automatic percentile windowing for `MR` (MRI) and 2D `.pano`/`.rvg` radiographs.
- **Printable Skull/Bone Extractor & Monobloc `PLA + TPU` Spine/Joint `.3mf` Generator (`backend/dicom_anatomy_printer.py`)**:
  - **Palier 1 — Clean Printable Skull / Bone (`.stl`)**: Calibrated HU or CBCT auto-adaptive Multi-Otsu thresholding, automatic scanner-table & floating-island removal, internal trabecular sponge cavity filling (preserving spinal canal & foramina), volume-preserving Taubin smoothing, and watertight `manifold3d` output.
  - **Palier 2/3 — Monobloc `PLA + TPU` Spine & Articulations (`.3mf` for Bambu Lab X2D / OrcaSlicer)**: Synthesizes procedural intervertebral discs/cartilage pads, classical anatomical ligaments & tendons with flared entheses, and thickness-clamped internal mushroom mechanical anchors (`PLA ↔ TPU` interlock) using exact zero-overlap `manifold3d` booleans, pre-tagged for dual-extruder `PLA` + `TPU`.

> **Disclaimer**: Open-source research, archiving, and anatomical 3D-printing workbench — not a CE MDR / FDA 510(k) cleared medical device for primary clinical diagnosis.
