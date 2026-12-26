🇬🇧 **English** | [🇫🇷 Français](README_RADIOLOGY.fr.md)

# PolyVault 3D — `radiology-dicom` Branch (Dental CBCT & General Medical Radiology)

This dedicated branch extends **PolyVault 3D v2.2** into a 100% local, privacy-first **Dental CBCT & General Medical Radiology** DICOM viewer and 3D volume studio (see [docs/RADIOLOGY_DICOM_STUDY.md](docs/RADIOLOGY_DICOM_STUDY.md)).

## Full Integrated Capabilities
- **Automatic DICOM Series Grouping & PHI Anonymization (`backend/dicom_engine.py`, `backend/scanner.py`)**: Scans multi-slice `.dcm`/`.dicom` folders and groups each `SeriesInstanceUID` into a single 3D volume entry (never flooding the gallery with hundreds of 2D slices), sorts by physical `ImagePositionPatient[2]`, reads real millimeter voxel spacing, and anonymizes patient PHI by default (`ANON-XXXXXXXX`).
- **Interactive 3-Plane MPR Viewer (`Axial Z / Coronal Y / Sagittal X`)**: Built directly into the PolyVault Studio inspector with thread-safe LRU HU volume caching, slice sliders + mouse-wheel scrolling, physical aspect-ratio scaling, and clinical Hounsfield (`WL/WW`) presets (*Dental Enamel / Cortical Bone*, *CBCT Trabecular Bone*, *Soft Tissue*, *Lung*, *Brain*).
- **Live 3D Marching Cubes Isosurface Reconstruction (`POST /api/dicom/{id}/isosurface`)**: Extract real 3D bone/enamel anatomical `.glb` meshes at any Hounsfield threshold and inspect them interactively in the WebGL2 Three.js Studio with millimeter 3D caliper measurement and X/Y/Z clipping planes.

> **Disclaimer**: Open-source research, archiving, and visualization workbench — not a CE MDR / FDA 510(k) cleared medical device for primary clinical diagnosis.
