[🇬🇧 English](README_RADIOLOGY.md) | 🇫🇷 **Français**

# PolyVault 3D — Branche `radiology-dicom` (CBCT, Scanner CT, IRM, Panoramique `.pano` / `.rvg` & Impression 3D PLA + TPU)

Cette branche dédiée étend **PolyVault 3D v2.4** en un poste 100 % local pour les **CBCT dentaires, scanners hospitaliers (`CT`), IRM (`MR`) et radiographies panoramiques (`.pano` / `.rvg`)**, avec synthèse 3D imprimable (voir [docs/RADIOLOGY_DICOM_STUDY.fr.md](docs/RADIOLOGY_DICOM_STUDY.fr.md)).

## Fonctionnalités intégrées
- **Ingestion Multi-Modalités & Décompression JPEG-Lossless native (`python-gdcm`)** : lit les scanners hospitaliers `CT`, les CBCT Carestream/Trophy (`.dcm`, `1.2.840.10008.1.2.4.70`), les `IRM` (`MR`), les panoramiques dentaires (`.pano`, `PX`) et rétro-alvéolaires (`.rvg`, `IO`). Chaque série 3D est regroupée en une seule carte par `SeriesInstanceUID`.
- **Anonymisation Zéro-PHI & Exportateur PS3.15 non destructif (`backend/dicom_anonymizer.py`)** :
  - Remplace automatiquement noms/identifiants patient par un hash anonyme `ANON-XXXXXXXX`, nettoie les descriptions et masque les noms de dossiers patient dans SQLite.
  - Exportateur dédié (`POST /api/dicom/{id}/export-anonymized`, bouton **🛡️ Exporter copie DICOM anonymisée**, ou CLI `python polyvault.py --anonymize-dicom <source> --anon-out <sortie>`) qui supprime toutes les balises PHI PS3.15, balises privées constructeur et fichiers `.txt`/`.xml` patient sans jamais modifier les originaux.
- **Viewer MPR 3 Plans, Raycast Volume 3D Direct (MIP / Translucide) & Auto-Contraste IRM / Panoramique** :
  - Cache LRU des volumes, coupes Axiale/Coronale/Sagittale à la molette, fenêtrages Hounsfield CT (`WL/WW`), et auto-fenêtrage dynamique par percentiles pour les IRM (`MR`) et panoramiques 2D (`.pano`/`.rvg`).
  - Raycaster orthographique 3D rapide (`GET /api/dicom/{id}/raycast`, `render_volume_raycast_png`) en modes **MIP** (Projection d'Intensité Maximale) et **Composite Translucide** (tissus mous + os cortical ivoire) avec Azimut/Élévation, ROI et MAR en direct (`< 250 ms` PNG).
- **Générateur d'Os Imprimable (Crâne) & Rachis Monobloc `PLA + TPU` (`.3mf`) (`backend/dicom_anatomy_printer.py`)** :
  - **Boîte de Recadrage 3D interactive (ROI) & Anti-Artéfacts Métalliques (MAR)** : recadrage visuel en direct sur les 3 coupes MPR (`X/Y/Z %`) appliqué au raycast 3D, à la reconstruction Marching Cubes et à l'export `.stl`/`.3mf`, plus atténuation morphologique des rayons étoilés métalliques (couronnes/implants dentaires).
  - **Coupe d'Ostéotomie Planaire 3D Interactive** : sectionnement booléen étanche exact `manifold3d` par demi-espace selon `X`, `Y` ou `Z` (`10–90 %`, côté inférieur/supérieur) sur les os rigides PLA comme sur les assemblages `PLA + TPU`.
  - **Socle Imprimable Biseauté `ANON-XXXX 1:1`** : piédestal plat de 3,0 mm fusionné de manière étanche sous `Z_min` avec étiquette gravée/embossée Zéro-PHI (`[A-Z0-9-]`, max 14 car.) et encoche de calibration physique de 10,0 mm.
  - **Palier 1 — Crâne / Os seul Prêt-à-Imprimer (`.stl`)** : seuillage HU ou auto-adaptatif CBCT Multi-Otsu, suppression automatique de la table du scanner et des artefacts flottants, remplissage de l'os spongieux interne (en préservant canal rachidien et foramens), lissage Taubin (cotes mm exactes) et étanchéité `manifold3d`.
  - **Palier 2/3 — Rachis / Articulation Monobloc `PLA + TPU` (`.3mf` Bambu Lab X2D / OrcaSlicer)** : synthèse procédurale des disques intervertébraux/cartilages, tendons & ligaments anatomiques classiques à entèses évasées, **ancrages mécaniques internes en champignon (`PLA ↔ TPU`) avec jeu radial réglable (`0.15 mm` par défaut pour X2D)** par booléens exacts `manifold3d` sans chevauchement de volume, et bouton 1-clic **🩻 Inspecter les ancrages (Rayons X)** dans le Studio 3D.
- **Scan « Turbo » pour Archives Géantes (160 000+ fichiers) & Installeur Windows Autonome** :
  - Empreinte dossier incrémentale zéro-`dcmread` (`< 1 s` au rescan), échantillonnage rapide sur 4 coupes pour les séries CBCT homogènes, filtre de scan (`Tous` / `3D + Panoramiques sans .rvg` / `Volumes 3D uniquement`), et installeur Windows dédié `PolyVault3D-Radiology-<version>-setup.exe` embarquant nativement `_gdcm` et `scikit-image`.

> **Avertissement** : outil open source d'archivage, de recherche et d'impression 3D anatomique — ne constitue pas un dispositif médical certifié CE MDR / FDA 510(k) pour le diagnostic clinique primaire.
