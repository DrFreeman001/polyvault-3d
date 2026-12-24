🇬🇧 **English** | [🇫🇷 Français](RADIOLOGY_DICOM_STUDY.fr.md)

# Architectural Study — Dental & General Digital Radiology (DICOM) in PolyVault 3D

## 1. Executive Summary

Should digital dental and general medical radiology (**DICOM** `.dcm` 3D CBCT volumes, CT/MRI stacks, intraoral scans, and orthogonal MPR slices) be integrated directly into PolyVault 3D `main`, or developed on a **dedicated branch (`radiology-dicom`)**?

**Recommendation: Dedicated Branch (`radiology-dicom`) — sharing ~80% of PolyVault 3D's core engine while decoupling clinical data modeling, volumetric rendering, and privacy guardrails.**

---

## 2. Architectural Comparison (`main` vs. `radiology-dicom`)

| Dimension | Option A: Merge into `main` | Option B: Dedicated `radiology-dicom` Branch *(Recommended)* |
|---|---|---|
| **Data Model** | File-centric (`1 file = 1 3D model`). A 600-slice CBCT scan would flood the gallery with 600 `.dcm` cards. | **Hierarchical PACS model**: `Patient → Study (StudyInstanceUID) → Series (SeriesInstanceUID) → 1 3D Volume`, linked cleanly to intraoral `.stl`/`.ply` arch scans. |
| **3D & 2D Visualization** | Surface meshes (`.glb`) & single clipping plane. | **Multi-Planar Reconstruction (MPR: Axial, Coronal, Sagittal + Curved Dental Panoramic Arch)**, **Hounsfield Unit (`HU`) Windowing** (`WL/WW`), MIP, and **Marching Cubes 3D bone/enamel isosurface `.glb`** export. |
| **Privacy & Compliance** | Maker/CAD files have no patient PHI; optional cloud AI Vision is safe. | **Strict zero-cloud local-only mode**: automatic PHI stripping (`PatientName`, `PatientID`, `PatientBirthDate`, `InstitutionName`) aligned with **GDPR / HDS / HIPAA** principles, zero external LLM uploads. |
| **Reusability** | Tightly coupled with 3D printing build plates & maker themes. | Clean, focused foundation directly reusable as the core of a dedicated dental/radiology workstation project. |

---

## 3. Target Technical Pipeline on `radiology-dicom`

1. **Ingestion (`backend/dicom_engine.py` via `pydicom`)**:
   - Scans local/NAS/PACS directories for `.dcm` / `.dicom` files (plus `DICOMDIR` manifests).
   - Groups slices by `SeriesInstanceUID`, sorts accurately by `ImagePositionPatient[2]` / `InstanceNumber`, and reads real voxel spacing `(dz, dy, dx)` in millimeters.
   - Applies `HU = pixel_array * RescaleSlope + RescaleIntercept` to reconstruct calibrated **Hounsfield Unit** 3D arrays.
2. **Radiological Windowing Presets (`WL / WW`)**:
   - **Dental Enamel / Cortical Bone**: `WL = 800 HU, WW = 2500 HU`
   - **Trabecular Bone / CBCT**: `WL = 300 HU, WW = 1500 HU`
   - **Soft Tissue**: `WL = 40 HU, WW = 400 HU`
   - **Lung**: `WL = -600 HU, WW = 1500 HU`
   - **Brain**: `WL = 40 HU, WW = 80 HU`
3. **3D Volume & Hybrid Dental CAD Visualization**:
   - **MPR 2D Slices**: Axial, Coronal, and Sagittal interactive slice scrubbing + curved panoramic arch projection for dental CBCT.
   - **3D Isosurface Reconstruction (`scikit-image` Marching Cubes)**: Extracts watertight bone/tooth surfaces at configurable HU thresholds (e.g. `350 HU` bone, `1200 HU` enamel) into binary `.glb` meshes viewable inside PolyVault's **Three.js WebGL2 Studio** alongside STL/PLY intraoral scans and surgical guide STEP models, with live X/Y/Z cross-section slicing!

> [!NOTE]
> **Regulatory Disclaimer**: PolyVault 3D's `radiology-dicom` branch is an open-source research, archiving, and visualization tool and is **not** a certified Class IIa/IIb medical device (CE MDR / FDA 510(k)) for primary clinical diagnosis.
