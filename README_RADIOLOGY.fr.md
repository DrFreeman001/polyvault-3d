[🇬🇧 English](README_RADIOLOGY.md) | 🇫🇷 **Français**

# PolyVault 3D — Branche `radiology-dicom` (CBCT, Scanner CT, IRM, Panoramique `.pano` / `.rvg` & Impression 3D PLA + TPU)

Cette branche dédiée étend **PolyVault 3D v2.2** en un poste 100 % local pour les **CBCT dentaires, scanners hospitaliers (`CT`), IRM (`MR`) et radiographies panoramiques (`.pano` / `.rvg`)**, avec synthèse 3D imprimable (voir [docs/RADIOLOGY_DICOM_STUDY.fr.md](docs/RADIOLOGY_DICOM_STUDY.fr.md)).

## Fonctionnalités intégrées
- **Ingestion Multi-Modalités & Décompression JPEG-Lossless native (`python-gdcm`)** : lit les scanners hospitaliers `CT`, les CBCT Carestream/Trophy (`.dcm`, `1.2.840.10008.1.2.4.70`), les `IRM` (`MR`), les panoramiques dentaires (`.pano`, `PX`) et rétro-alvéolaires (`.rvg`, `IO`). Chaque série 3D est regroupée en une seule carte par `SeriesInstanceUID`.
- **Anonymisation Zéro-PHI & Exportateur PS3.15 non destructif (`backend/dicom_anonymizer.py`)** :
  - Remplace automatiquement noms/identifiants patient par un hash anonyme `ANON-XXXXXXXX`, nettoie les descriptions et masque les noms de dossiers patient dans SQLite.
  - Exportateur dédié (`POST /api/dicom/{id}/export-anonymized`, bouton **🛡️ Exporter copie DICOM anonymisée**, ou CLI `python polyvault.py --anonymize-dicom <source> --anon-out <sortie>`) qui supprime toutes les balises PHI PS3.15, balises privées constructeur et fichiers `.txt`/`.xml` patient sans jamais modifier les originaux.
- **Viewer MPR 3 Plans & Auto-Contraste IRM / Panoramique** : cache LRU des volumes, coupes Axiale/Coronale/Sagittale à la molette, fenêtrages Hounsfield CT (`WL/WW`), et auto-fenêtrage dynamique par percentiles pour les IRM (`MR`) et panoramiques 2D (`.pano`/`.rvg`).
- **Générateur d'Os Imprimable (Crâne) & Rachis Monobloc `PLA + TPU` (`.3mf`) (`backend/dicom_anatomy_printer.py`)** :
  - **Palier 1 — Crâne / Os seul Prêt-à-Imprimer (`.stl`)** : seuillage HU ou auto-adaptatif CBCT Multi-Otsu, suppression automatique de la table du scanner et des artefacts flottants, remplissage de l'os spongieux interne (en préservant canal rachidien et foramens), lissage Taubin (cotes mm exactes) et étanchéité `manifold3d`.
  - **Palier 2/3 — Rachis / Articulation Monobloc `PLA + TPU` (`.3mf` Bambu Lab X2D / OrcaSlicer)** : synthèse procédurale des disques intervertébraux/cartilages, tendons & ligaments anatomiques classiques à entèses évasées, et **ancrages mécaniques internes en champignon (`PLA ↔ TPU`)** par booléens exacts `manifold3d` sans chevauchement de volume, pré-assignés double extrudeur `PLA` + `TPU`.

> **Avertissement** : outil open source d'archivage, de recherche et d'impression 3D anatomique — ne constitue pas un dispositif médical certifié CE MDR / FDA 510(k) pour le diagnostic clinique primaire.
