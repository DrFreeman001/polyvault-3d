[🇬🇧 English](RADIOLOGY_DICOM_STUDY.md) | 🇫🇷 **Français**

# Étude d'Architecture — Radiologie Digitale Dentaire & Générale (DICOM) dans PolyVault 3D

## 1. Synthèse

Faut-il intégrer la radiologie digitale dentaire et médicale générale (**DICOM** `.dcm`, volumes CBCT 3D, séries scanner CT/IRM, empreintes optiques intra-orales et coupes MPR) directement dans la branche principale `main`, ou créer une **branche dédiée (`radiology-dicom`)** ?

**Recommandation : Branche dédiée (`radiology-dicom`) — elle réutilise ~80 % du socle PolyVault 3D (scan multi-disques/NAS, SQLite WAL, Studio WebGL2 Three.js, i18n EN/FR) tout en isolant le modèle de données clinique, le rendu volumique et les garanties de confidentialité.**

---

## 2. Comparaison Architecturale (`main` vs. `radiology-dicom`)

| Critère | Option A : Intégration dans `main` | Option B : Branche dédiée `radiology-dicom` *(Recommandée)* |
|---|---|---|
| **Modèle de données** | Orienté fichier (`1 fichier = 1 modèle`). Un CBCT dentaire de 600 coupes polluerait la galerie avec 600 cartes `.dcm`. | **Hiérarchie PACS native** : `Patient → Étude (StudyInstanceUID) → Série (SeriesInstanceUID) → 1 Volume 3D`, lié aux scans intra-oraux `.stl`/`.ply`. |
| **Visualisation 2D & 3D** | Maillages de surface (`.glb`) et plan de coupe simple. | **Reconstruction Multi-Planaire (MPR : Axiale, Coronale, Sagittale + Panoramique dentaire courbe)**, **Fenêtrage Hounsfield (`HU`)** (`WL/WW`), MIP et **extraction d'isosurface 3D Marching Cubes `.glb`**. |
| **Confidentialité & RGPD / HDS** | Modèles CAO/Maker sans données de santé ; IA Cloud optionnelle possible. | **Mode 100 % local zéro-cloud strict** : anonymisation automatique des balises PHI (`PatientName`, `PatientID`, `PatientBirthDate`, `InstitutionName`), aucun envoi vers une API externe. |
| **Réutilisabilité** | Couplée aux plateaux d'imprimantes 3D et aux thèmes Maker. | Socle propre et autonome, directement prêt à servir de base pour un projet dédié de station de radiologie dentaire / générale. |

---

## 3. Pipeline Technique sur la branche `radiology-dicom`

1. **Ingestion (`backend/dicom_engine.py` via `pydicom`)** :
   - Scanne les dossiers locaux, NAS SMB ou exports PACS (`.dcm`, `.dicom`).
   - Regroupe les coupes par `SeriesInstanceUID`, trie les coupes selon `ImagePositionPatient[2]` / `InstanceNumber` et lit l'espacement réel des voxels `(dz, dy, dx)` en millimètres.
   - Calcule les **Unités Hounsfield (`HU`)** calibrées via `HU = pixel_array * RescaleSlope + RescaleIntercept`.
2. **Préréglages de fenêtrage radiologique (`WL / WW`)** :
   - **Émail dentaire / Os cortical** : `WL = 800 HU, WW = 2500 HU`
   - **Os trabéculaire / CBCT** : `WL = 300 HU, WW = 1500 HU`
   - **Tissus mous** : `WL = 40 HU, WW = 400 HU`
   - **Poumons** : `WL = -600 HU, WW = 1500 HU`
   - **Cerveau** : `WL = 40 HU, WW = 80 HU`
3. **Rendu 3D & Superposition CAO Dentaire** :
   - **Coupes MPR 2D** : navigation fluide sur les 3 plans orthogonaux (Axial, Coronal, Sagittal) + vue panoramique courbe.
   - **Isosurface 3D (`scikit-image` Marching Cubes)** : reconstruction en maillage 3D `.glb` (seuil réglable ex. `350 HU` os, `1200 HU` émail) visualisable directement dans le **Studio WebGL2 Three.js** avec plan de coupe X/Y/Z temps réel et compatibilité directe avec les scans intra-oraux `.stl`/`.ply` et guides chirurgicaux `.step`.

> [!NOTE]
> **Avertissement réglementaire** : la branche `radiology-dicom` de PolyVault 3D est un outil open source d'archivage, de recherche et de visualisation ; il ne constitue **pas** un dispositif médical certifié (CE MDR / FDA 510(k)) pour le diagnostic clinique primaire.
