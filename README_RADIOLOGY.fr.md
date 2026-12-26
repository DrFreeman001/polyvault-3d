[🇬🇧 English](README_RADIOLOGY.md) | 🇫🇷 **Français**

# PolyVault 3D — Branche `radiology-dicom` (Radiologie Digitale Dentaire CBCT & Générale)

Cette branche dédiée étend **PolyVault 3D v2.2** en un poste 100 % local pour la **radiologie digitale dentaire (CBCT) et médicale générale** (voir [docs/RADIOLOGY_DICOM_STUDY.fr.md](docs/RADIOLOGY_DICOM_STUDY.fr.md)).

## Fonctionnalités intégrées
- **Regroupement automatique des séries DICOM & Anonymisation PHI (`backend/dicom_engine.py`, `backend/scanner.py`)** : scanne les dossiers `.dcm`/`.dicom` et regroupe chaque `SeriesInstanceUID` en une seule carte volume 3D dans la bibliothèque (sans noyer la galerie sous des centaines de coupes 2D), trie par coordonnée physique `ImagePositionPatient[2]`, lit l'espacement réel des voxels en millimètres et anonymise par défaut les données patient (`ANON-XXXXXXXX`).
- **Visualiseur MPR 3 Plans interactif (`Axiale Z / Coronale Y / Sagittale X`)** : intégré directement dans le Studio PolyVault avec cache LRU des volumes HU, curseurs + défilement molette sur chaque coupe, respect des proportions physiques en mm et fenêtrages radiologiques (`WL/WW` : *Émail/Os Cortical*, *Os Trabéculaire CBCT*, *Tissus Mous*, *Poumons*, *Cerveau*).
- **Reconstruction 3D d'isosurface Marching Cubes en direct (`POST /api/dicom/{id}/isosurface`)** : génère de vrais maillages 3D os/émail `.glb` au seuil Hounsfield choisi et les charge directement dans le Studio WebGL2 Three.js (avec pied à coulisse 3D en mm et plans de coupe X/Y/Z).

> **Avertissement** : socle open source d'archivage, de recherche et de visualisation — ne constitue pas un dispositif médical certifié CE MDR / FDA 510(k) pour le diagnostic clinique primaire.
