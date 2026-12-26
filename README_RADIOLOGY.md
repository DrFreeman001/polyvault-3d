🇬🇧 **English** | [🇫🇷 Français](README_RADIOLOGY.fr.md)

# PolyVault 3D — `radiology-dicom` Branch (CBCT, CT, MRI, Panoramic `.pano` / `.rvg` & Printable PLA+TPU Anatomy)

This dedicated branch extends **PolyVault 3D v2.4** into a 100% local, privacy-first **Dental CBCT, Hospital CT, MRI & Panoramic Radiology** workbench with 3D-printable anatomical mesh synthesis (see [docs/RADIOLOGY_DICOM_STUDY.md](docs/RADIOLOGY_DICOM_STUDY.md)).

## Full Integrated Capabilities
- **Multi-Modality DICOM Ingestion & Native JPEG-Lossless Decoding (`python-gdcm`)**: Reads hospital `CT`, Carestream/Trophy `CBCT` (`.dcm`, `TransferSyntaxUID 1.2.840.10008.1.2.4.70`), `MRI` (`MR`), Dental Panoramic X-rays (`.pano`, `PX`), and Intra-Oral radiographs (`.rvg`, `IO`). Multi-slice 3D exams are grouped automatically into one entry per `SeriesInstanceUID`.
- **Zero-PHI Privacy & Non-Destructive PS3.15 Anonymizer (`backend/dicom_anonymizer.py`)**:
  - Automatically replaces patient names/IDs with deterministic one-way hashes (`ANON-XXXXXXXX`), scrubs name tokens from descriptions, and hides patient folder names from SQLite projects.
  - Built-in non-destructive exporter (`POST /api/dicom/{id}/export-anonymized`, UI button **🛡️ Export Anonymized DICOM Copy**, or CLI `python polyvault.py --anonymize-dicom <src> --anon-out <dst>`) strips all PS3.15 PHI tags, private vendor tags, and `.txt`/`.xml` patient files while leaving original archives untouched.
- **Interactive 3-Plane MPR, Direct 3D Volume Raycast (MIP / Translucent Composite) & Auto-Contrast MRI/Panoramic Viewer**:
  - Thread-safe LRU volume cache, Axial/Coronal/Sagittal sliders + mouse-wheel scrolling, clinical CT Hounsfield presets (`WL/WW`), and automatic percentile windowing for `MR` (MRI) and 2D `.pano`/`.rvg` radiographs.
  - Fast orthographic 3D Volume Raycaster (`GET /api/dicom/{id}/raycast`, `render_volume_raycast_png`) supporting both **MIP** (Maximum Intensity Projection) and **Translucent Composite** (soft tissue + ivory cortical bone) with live Azimuth/Elevation, ROI, and MAR controls (`< 250 ms` PNG).
- **Printable Skull/Bone Extractor & Monobloc `PLA + TPU` Spine/Joint `.3mf` Generator (`backend/dicom_anatomy_printer.py`)**:
  - **Interactive 3D ROI Crop Box & Dental Metal Artifact Reduction (MAR)**: Live emerald crop overlay on all 3 MPR planes (`X/Y/Z %`) applied to live 3D raycast, Marching Cubes preview, and `.stl`/`.3mf` builds, plus morphological attenuation of high-density dental crown/implant metal streaks.
  - **Interactive 3D Planar Osteotomy Cut**: Exact watertight `manifold3d` half-space boolean sectioning along `X`, `Y`, or `Z` (`10–90%`, lower/upper side) across both rigid PLA bone and dual-material `PLA + TPU` assemblies.
  - **Engraved `ANON-XXXX 1:1` Printable Base Plinth**: Optional 3.0 mm beveled pedestal fused watertight beneath `Z_min` with a Zero-PHI block-stroke `ANON-XXXX 1:1` label (`[A-Z0-9-]`, max 14 chars) and a physical 10.0 mm calibration reference notch.
  - **Palier 1 — Clean Printable Skull / Bone (`.stl`)**: Calibrated HU or CBCT auto-adaptive Multi-Otsu thresholding, automatic scanner-table & floating-island removal, internal trabecular sponge cavity filling (preserving spinal canal & foramina), volume-preserving Taubin smoothing, and watertight `manifold3d` output.
  - **Palier 2/3 — Monobloc `PLA + TPU` Spine & Articulations (`.3mf` for Bambu Lab X2D / OrcaSlicer)**: Synthesizes procedural intervertebral discs/cartilage pads, classical anatomical ligaments & tendons with flared entheses, thickness-clamped internal mushroom mechanical anchors (`PLA ↔ TPU` interlock) with tunable radial clearance (`0.15 mm` default for X2D) using exact zero-overlap `manifold3d` booleans, and 1-click **🩻 Inspect Anchors (X-Ray)** directly in the 3D Studio.
- **Turbo 160,000+ File Archive Scanner & Standalone Radiology Windows Installer**:
  - Zero-`dcmread` incremental directory fingerprinting (`< 1s` rescans), 4-slice fast header sampling on homogeneous CBCT folders, scan mode filter (`All` / `3D + Panoramics skip .rvg` / `3D Volumes Only`), and standalone `PolyVault3D-Radiology-<version>-setup.exe` bundling `_gdcm` and `scikit-image`.

> **Disclaimer**: Open-source research, archiving, and anatomical 3D-printing workbench — not a CE MDR / FDA 510(k) cleared medical device for primary clinical diagnosis.
