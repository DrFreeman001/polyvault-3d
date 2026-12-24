🇬🇧 **English** | [🇫🇷 Français](README_RADIOLOGY.fr.md)

# PolyVault 3D — `radiology-dicom` Branch (Dental CBCT & General Medical DICOM)

This dedicated branch extends **PolyVault 3D** into a local-first foundation for **Dental CBCT & General Digital Radiology** (see [docs/RADIOLOGY_DICOM_STUDY.md](docs/RADIOLOGY_DICOM_STUDY.md)).

## Included Foundation (`backend/dicom_engine.py`)
- **DICOM Series Grouping & PHI Anonymization (`pydicom`)**: Scans `.dcm` / `.dicom` folders, groups slices by `SeriesInstanceUID`, sorts by physical `ImagePositionPatient[2]`, reads real millimeter voxel spacing, and strips PHI (`PatientName`, `PatientID`) by default.
- **Calibrated Hounsfield Unit (`HU`) MPR Orthoslices**: Generates 2×2 **Axial / Coronal / Sagittal** previews with radiological windowing presets (*Dental Enamel/Bone `WL=800, WW=2500`*, *CBCT Trabecular*, *Soft Tissue*, *Lung*, *Brain*).
- **3D Anatomical Isosurface `.glb` Reconstruction (`scikit-image` Marching Cubes)**: Reconstructs real 3D bone/tooth meshes from HU volumes for direct inspection inside PolyVault's Three.js WebGL2 Studio alongside intraoral `.stl`/`.ply` scans and surgical guide `.step` models.

> **Disclaimer**: Open-source research and visualization foundation — not a certified CE MDR / FDA 510(k) medical diagnostic device.
