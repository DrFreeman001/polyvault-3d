[🇬🇧 English](README_RADIOLOGY.md) | 🇫🇷 **Français**

# PolyVault 3D — Branche `radiology-dicom` (Radiologie Digitale Dentaire CBCT & Générale)

Cette branche dédiée adapte **PolyVault 3D** comme socle 100 % local pour la **radiologie digitale dentaire (CBCT) et médicale générale** (voir l'étude complète [docs/RADIOLOGY_DICOM_STUDY.fr.md](docs/RADIOLOGY_DICOM_STUDY.fr.md)).

## Socle technique inclus (`backend/dicom_engine.py`)
- **Regroupement des séries DICOM & Anonymisation PHI (`pydicom`)** : scanne les dossiers `.dcm` / `.dicom`, regroupe les coupes par `SeriesInstanceUID`, trie selon la coordonnée physique `ImagePositionPatient[2]`, lit l'espacement réel des voxels en millimètres et anonymise par défaut les balises patient.
- **Coupes MPR calibrées en Unités Hounsfield (`HU`)** : génère des planches 2×2 **Axiale / Coronale / Sagittale** avec fenêtrages radiologiques (*Émail / Os Cortical `WL=800, WW=2500`*, *Os Trabéculaire CBCT*, *Tissus Mous*, *Poumons*, *Cerveau*).
- **Reconstruction 3D d'isosurface `.glb` (`scikit-image` Marching Cubes)** : extrait de vrais maillages 3D os/émail depuis les volumes HU, directement visualisables dans le Studio WebGL2 Three.js de PolyVault aux côtés des scans intra-oraux `.stl`/`.ply` et guides chirurgicaux `.step`.

> **Avertissement** : socle open source d'archivage, de recherche et de visualisation — ne constitue pas un dispositif médical certifié CE MDR / FDA 510(k) pour le diagnostic clinique primaire.
