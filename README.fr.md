[🇬🇧 English](README.md) | 🇫🇷 **Français**

# PolyVault 3D

[![Licence : MIT](https://img.shields.io/badge/Licence-MIT-38bdf8.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-6366f1.svg)](pyproject.toml)
[![WebGL2 Three.js](https://img.shields.io/badge/Studio%203D-Three.js%200.180-10b981.svg)](frontend/js/viewer3d.js)
[![Bilingue EN/FR](https://img.shields.io/badge/Interface-Fran%C3%A7ais%20%7C%20English-a855f7.svg)](frontend/js/i18n.js)

**PolyVault 3D** est un logiciel local moderne, rapide et respectueux de votre vie privée pour **scanner tous vos disques durs (`C:\`, `D:\`, `E:\`, `F:\`…)**, centraliser **plus de 40 formats 3D** — dont **Google Draco (`.drc`)**, **STEP / IGES / BREP**, **FreeCAD (`.fcstd`)**, **STL**, **3MF**, **GLB/GLTF**, **OBJ**, **PLY**, **FBX**, **MagicaVoxel (`.vox`)**, **G-Code**, **Blender (`.blend`)**, **OpenSCAD (`.scad`)** et **nuages de points LiDAR** — avec miniatures studio automatiques, visionneuse 3D interactive WebGL2 et rangement intelligent par thèmes et projets.

![Aperçu de PolyVault 3D](docs/assets/polyvault-preview.png)

---

## Fonctionnalités principales

- **Scan multi-disques incrémental** : détecte automatiquement tous les disques du PC, ignore les dossiers système/build (`Windows`, `node_modules`, `.git`, `$Recycle.Bin`…), élimine les faux positifs Windows (rejet des `.obj` binaires MSVC COFF et des certificats Windows `.stl` ASN.1 DER), et saute les fichiers inchangés en quelques microsecondes via `(taille, mtime_ns)`.
- **40+ formats 3D répartis en 5 familles** :
  - **Compression & Web 3D** : Google Draco `.drc` (maillages et nuages via `DracoPy`), `.glb` / `.gltf` (avec décodeur Draco WASM hors-ligne), `.usdz` / `.usda` / `.usdc` / `.usd`, `.wrl`, `.x3d`.
  - **CAO & Ingénierie Mécanique** : `.step` / `.stp`, `.iges` / `.igs`, `.brep` / `.brp` et projets FreeCAD `.fcstd` tessellés nativement par **OpenCASCADE (`OCP`)** avec calcul exact du volume, de la surface et des corps/faces/arêtes ; scripts `.scad` (paramètres extraits) ; catalogage CAO natif (`.sldprt`, `.sldasm`, `.ipt`, `.iam`, `.f3d`, `.3dm`, `.catpart`, `.skp`…).
  - **Impression 3D & Maillages** : `.stl` (binaire & ASCII), `.3mf` (multi-corps, couleurs et miniatures intégrées), `.amf`, `.gcode` / `.gco` / `.bgcode` (métadonnées slicer, miniature intégrée et parcours 3D).
  - **Création 3D, Jeux & Voxels** : `.obj` (+ `.mtl`), `.ply`, `.fbx` (ASCII & binaire Kaydara), `.dae`, `.off`, `.3ds`, `.vox` (MagicaVoxel coloré), `.blend` (extraction de la miniature `TEST`), `.c4d`, `.max`, `.ma`, `.mb`, `.zpr`.
  - **Scans 3D & Nuages de Points** : `.xyz`, `.pts`, `.pcd`.
- **Studio 3D WebGL2 Interactif (100 % hors-ligne)** :
  - Three.js `0.180.0` avec éclairage studio PBR `RoomEnvironment` et `OrbitControls`.
  - Préréglages caméra (*Iso*, *Face*, *Dessus*, *Droite*, *Recadrer*), matériaux PBR, *Filaire*, *Rayons X*, *Grille & Cotes en mm*, *Rotation auto*, **plan de coupe transversale X/Y/Z en temps réel**, estimation de masse PLA, et **capture de miniature en 1 clic**.
- **Rangement automatique & Ergonomie** :
  - **Interface bilingue Français / Anglais (`FR | EN`)** commutable en 1 clic.
  - **Reconnaissance de forme 3D par IA** : branchez **Google Gemini** (offre gratuite AI Studio), **OpenRouter (`:free`)**, **Ollama local** (100 % gratuit), **OpenAI / ChatGPT** ou **Claude** — plus un **analyseur géométrique 3D hors-ligne gratuit** intégré — pour identifier les formes sur 4 angles.
  - **Catalogue complet de plateaux d'imprimantes 3D & badges de compatibilité** : **Bambu Lab X1C / H2D-X2D / P1S / A1 Mini**, **Voron 2.4 R2 (350×350) / 300 / 0.2**, **RatRig V-Core 4.1 (500×500 / 400)**, **Prusa MK4S / CORE One / XL**, **Creality**, **Qidi**, **Elegoo** et résine MSLA.
  - **Optimisations NAS / Samba (SMB) & Cloud + Heure & Disque actif** : pré-vérification incrémentale sans ouverture réseau, parcours multi-threads SMB, exclusions NAS (`@eaDir`, `#recycle`), protection des fichiers Cloud hors-ligne, télémétrie en direct du **disque actif et de l'heure du scan**, et **détection de doublons `BLAKE2b-256` en 3 étapes avec recommandation intelligente** (`NAS > Local > Cloud`, `Sécurité max` ou `Accès rapide`) + quarantaine sécurisée.
  - **Étude & Branche Radiologie Digitale / DICOM** : voir [docs/RADIOLOGY_DICOM_STUDY.fr.md](docs/RADIOLOGY_DICOM_STUDY.fr.md) et la branche dédiée [`radiology-dicom`](https://github.com/DrFreeman001/polyvault-3d/tree/radiology-dicom) pour la radiologie dentaire CBCT et médicale générale.

### Nouveautés v2.7.3
- **Durcissement Gate GPT-6.3 Astra (0 P0 / 0 P1)** : suppression explicite des clés `extra_meta` (`None`) dans SQLite pour garantir 1 seule passe de régénération, restauration des plafonds mémoire/XML sur les `.3mf` géants, lecture en flux intégrale à couverture spatiale complète pour les STL ASCII géants, buffers `float32` compacts et indices négatifs sécurisés pour les `.obj`, verrou par modèle + publication atomique sur `GET /thumbnail`, arrêt des boucles de résurrection d'entrées absentes d'archives, durcissement `7z.exe` (`-spd` + `@listfile` + rejet des caractères de contrôle), surfels quad adaptatifs à la densité locale (`cKDTree`), et badges de secours bilingues EN/FR conformes **WCAG 2.2 AA** (`>= 9,8:1` sous-titre, `>= 3,5:1` bordure de pilule).
- **Correctif natif Win32 « Ouvrir dans l'Explorateur » (`SHOpenFolderAndSelectItems`)** : corrige le bug Windows où `explorer.exe` ouvrait toujours *Documents* sur les chemins avec espaces/virgules, avec ouverture automatique du dossier parent si le fichier a été déplacé ou supprimé.

### Nouveautés v2.7.2
- **Miniatures PBR Zéro-RAM pour Fichiers Géants (`> 120 Mo` STL / OBJ / 3MF)** : échantillonnage stridé par `np.memmap` (`< 15 Mo` RAM) pour les `.stl` binaires jusqu'à 4 Go+ et lecture en flux pour les `.obj`/`.3mf` géants, générant de vraies miniatures 3D Vulkan PBR au lieu de cartes vectorielles génériques.
- **Correctifs Archives `.zip` Deflate64 & `.rar` Solides (`7z.exe`)** : correction de l'ordre des arguments `@listfile` pour `7z.exe`, délais d'extraction dynamiques (`60s–300s`), et repli automatique `7z.exe`/`tar.exe` pour les archives `.zip` compressées en `Deflate64` (`compress_type=9`).
- **Auto-réparation du Worker de Miniatures au Démarrage** : isolation de `NotImplementedError` pour ne plus jamais bloquer la file de rendu, réhabilitation automatique des entrées `.rar` faussement marquées manquantes et des placeholders de gros fichiers, et badge vectoriel propre (`HTTP 200`) pour les fichiers supprimés du disque.

### Nouveautés v2.7.0
- **Moteur de Miniatures GPU PBR Vulkan 1.4 (`wgpu`) MSAA 4×** : remplace le rendu CPU plat par des normales lissées préservant les arêtes vives, ombrage Cook-Torrance GGX PBR, éclairage studio 3 points, reflets IBL procéduraux, occlusion de contact et tone mapping ACES Filmic (`~8–25×` plus rapide sur Intel Arc / AMD Radeon / NVIDIA, repli CPU automatique).
- **Studio 3D WebGL2 enrichi** : ombres portées douces temps réel (`PCFSoftShadowMap 2048×2048`), 10 matières réalistes (*PLA Mat, PLA Silk, Résine SLA, Alu Brossé CNC, Titane, Céramique, Or, Émeraude, Bois*) et 3 ambiances d'éclairage (*Softbox Studio, Rim Dramatique, CAO Clair*).
- **Rendu Studio IA & Panneau GPU Multi-Cartes** : embellissement photoréaliste opt-in par **Google Gemini Image** (`gemini-2.5-flash-image`) + débruitage/netteté **GPU local DirectML** (`MIT FFDNet-Gray` sur Intel Arc et AMD Radeon ; support NVIDIA CUDA auto-détecté), comparateur interactif Avant/Après et enregistrement en miniature en 1 clic.

### Nouveautés v2.6.0
- **Refonte Artistique & UI Astra + Opus 5.6 (WCAG 2.2 AA 62/62)** : palette studio sombre affinée validant 62/62 contrôles de contraste WCAG 2.2 AA, hiérarchie visuelle des cartes plus nette, barre d'outils plus ergonomique et mise en page responsive sans troncature.
- **Miniatures Studio RGBA Transparentes** : rendu des miniatures PNG/WebP sur fond alpha transparent afin que chaque pièce 3D s'intègre naturellement sur les cartes de la galerie.
- **Studio 3D `Z-up → Y-up` Redressé & WebGL2 Zéro-Fuite** : redressement automatique des maillages CAO/STL `Z-up` en `Y-up` et libération déterministe des géométries/matériaux/textures WebGL2 pour éliminer toute fuite mémoire GPU lors des longues sessions.
- **Durcissement LAN / DNS-Rebinding / RCE & Garde-fous Disque** : validation renforcée Host/Origin, protections anti-RCE, quarantaine de doublons protégée par `samefile`, garde-fous Draco sur lecteurs mappés, correctif `mesh_doctor` et budget anti-DoS OpenSCAD.

### Nouveautés v2.5.2
- **Déduplication Turbo Phase 3 par CRC d'Archive & Streaming ZIP** : la lecture directe des `CRC-32` dans les archives `.7z` solides (`7z l -slt`) et `.zip` élimine instantanément les fausses collisions de taille STL binaire (`84 + 50×N` octets) sans aucune extraction, les vrais doublons `.zip` sont hachés en `BLAKE2b-256` en flux mémoire, et les archives `.7z`/`.rar` solides > 2 Go sont différées en toute sécurité sans déclencher d'extraction en arrière-plan.
- **Bouton Déduplication Phase 3 Autonome en 1 Clic** : lancez uniquement la Phase 3 `BLAKE2b-256` (`dedup_only=True`) depuis la fenêtre de scan ou la vue Doublons avec progression en direct (`dedup_processed / dedup_total`, débit et ETA).
- **Optimisations SQLite Post-Scan 150 000+ Modèles** : `recompute_duplicates()` différentiel, `get_duplicates_summary()` sans aucun appel `stat()` réseau avec badges lecture seule pour les entrées d'archive et bandeau de troncature, `reconcile_library_paths()` avec cache de dossiers, résumés de projets SQL mis en cache et requêtes analytiques allégées.
- **Purge du Cache Aperçus GLB en 1 Clic** : affichage de la taille du cache dans la barre latérale (`GET /api/system/cache-stats`) et nettoyage instantané des fichiers `.glb` / `.pc.json` (`POST /api/system/purge-preview-cache`).

### Nouveautés v2.5
- **Piles Projets & Survol 4 Angles WebP** : regroupez les dossiers multi-pièces en cartes empilées (`#btn-group-stacks`, badge `×N`) et explorez 4 angles au survol grâce aux sprites `hover-sprite.webp` générés en passe unique.
- **Pack Visuel Produit & Turntable 360° WebP Animé** : exportez en 1 clic depuis l'inspecteur 3D une archive `.zip` complète (`hero_iso.webp`, `hero_iso.png`, `quad_views.webp`, `turntable_360.webp` animé et `product_spec.json`).
- **Compatibilité Diagonale 45°, Double Buse PLA+TPU & Estimateur BOM Filament** : badges d'ajustement diagonal 45°, zones d'exclusion Bambu Lab X1C & H2D/X2D double buse, et calculateur de masse/coût filament (`PLA`, `PETG`, `ASA`, `TPU`, `ABS`) + vue Kits de production (`/api/kits`).
- **Smart Duplicate Keeper v2.5 & Sauvegardes SQLite `.db.gz`** : puces d'espace récupérable par disque (`wasted_by_drive`), Auto-Quarantaine en 1 clic avec panneau de Restauration dépliable, et snapshots SQLite WAL compressés (`/api/backups`).
- **Ollama Local Zéro-Quota, Apprentissage de Règles, Campagne Draco NAS Froid & Vérificateur GitHub** : détection en direct d'Ollama local, suggestion de règles depuis vos thèmes verrouillés, planificateur Draco pour archives froides NAS, et vérification des mises à jour GitHub.
- **Support Unraid / Docker / Tailscale** : `Dockerfile` (`python:3.12-slim`) et `docker-compose.unraid.yml` prêts à l'emploi avec `POLYVAULT_ALLOW_LAN=1` (IP LAN & `*.ts.net` Tailscale) tout en conservant la protection CSRF `X-PolyVault-Token`.

### Nouveautés v2.4
- **Pipeline de Scan NAS Turbo en 3 Phases** : exploration SMB ultra-rapide sur 24 workers sans ouverture de fichiers (`1. Exploration`), indexation SQLite progressive par lots de 250 modèles avec lecture NAS séquentielle en passe unique + hachage `BLAKE2b-256` à la volée (`2. Indexation 3D`), et déduplication parallèle sur 8 workers avec pré-hachage CRC32 `.zip` sans décompression (`3. Déduplication BLAKE2b`).
- **Catalogue Rapide NAS & Miniatures 3D Priorisées à l'Écran** : le mode optionnel **Catalogue Rapide NAS** indexe instantanément de très grandes bibliothèques NAS et génère les miniatures 3D en arrière-plan, en priorisant automatiquement les modèles visibles dans la galerie.
- **Contrôles de Scan Interactifs & Galerie en Temps Réel** : **stepper visuel 3 phases**, compteur en direct `traités / total` avec ETA formaté (`~Xm Ys`), badge des miniatures en attente, boutons **Pause / Reprendre** (`/api/scan/pause`, `/api/scan/resume`), et rafraîchissement fluide de la galerie pour voir les modèles apparaître en direct pendant le scan.
- **Scalabilité SQLite WAL 150 000+ Modèles** : transactions SQLite groupées, cache de répertoire d'archives (`archive_cache`) pour zéro réouverture lors des rescans, et index optimisés pour les bibliothèques locales et NAS massives.

### Nouveautés v2.3
- **Pont Réseau Bambu Lab Mode LAN (X1C & H2D / X2D)** : télémétrie temps réel MQTT TLS (`8883`, températures simple/double buse, plateau, chambre, progression `%`) et envoi FTPS implicite (`990`) de `.3mf`/`.gcode` aux côtés de Klipper / Moonraker (`Voron 2.4 R2`, `RatRig V-Core 4.1`).
- **Éditeur de Code CAO Paramétrique en Direct (`.pycad` / `.scad`)** : édition directe des scripts OpenCASCADE Python & OpenSCAD dans le Studio 3D avec aperçu B-Rep 3D en direct sans écraser (`Ctrl+Entrée`), diagnostics d'erreur intégrés et sauvegarde atomique sur disque (`Ctrl+S`).

### Nouveautés v2.2
- **Studio de Compression Draco (Moteur `DracoConv`)** : compression par lots `.drc` vérifiée (bit-exacte ou tolérance mm), protection de topologie slicer (`keep_topology`), remplacement SQLite en place préservant favoris/notes/tags/collections et **Comparaison 3D Avant/Après** en 1 clic.
- **Intégration Desktop Windows Native & Installeur Autonome** : icône System Tray Win32 native (*Ouvrir / Scanner / Quitter*), arrêt propre du serveur, menu clic droit Explorateur Windows (`HKCU`), **DLL C++ x64 native `IThumbnailProvider`** pour les miniatures 3D dans l'Explorateur Windows, et installeur Windows autonome `PyInstaller` + `Inno Setup 6` (`tools/build_installer.ps1`).
- **Surveillance Temps Réel en Profondeur** : détection récursive jusqu'à 16 niveaux avec notifications Win32 et rescan ciblé du sous-dossier modifié (idéal NAS).
- **Archives Virtuelles `.zip`, `.7z` et `.rar` sans extraction** : indexation et aperçu 3D directs dans les packs `.zip`, `.7z` et `.rar` (`pack.7z::piece.stl`) avec protection stricte contre la traversée de chemins.
- **Diagnostic « Prêt à imprimer » & Réparation 1-clic** : contrôle d'étanchéité manifold, arêtes ouvertes/non-manifold, ratio de surplombs > 45° et réparation géométrique (`trimesh` + `manifold3d`) créant une copie réparée indexée + comparaison 3D.
- **Pont Direct Klipper / Moonraker** : supervision temps réel (températures buse/plateau, état Klipper) et envoi `.gcode`/`.bgcode` vers vos Voron 2.4 R2, RatRig V-Core 4.1 et machines Klipper.
- **Rangement Physique Assisté avec Annulation (Rollback)** : déplacement physique sur disque/NAS par modèle d'arborescence (`{Projet}/{Thème}/{Fichier}`), **Aperçu `Dry-Run` obligatoire**, mise à jour SQLite en place et **journal d'annulation en 1 clic**.
- **File d'attente IA Vision en Arrière-Plan** : enrichissement automatique par lots avec cadence réglable et annulation instantanée, sans jamais écraser les thèmes verrouillés.
- **Sécurité Locale & Scalabilité 50 000+ Modèles** : protection DNS-rebinding/CSRF par jeton de session, zéro exécution de script au scan, et pagination SQLite indexée `O(page_size)`.

### Nouveautés v2.0
- **CAO Paramétrique & Personnalisation en direct (T1)** : rendu 3D B-Rep OpenCASCADE réel et édition de paramètres en direct pour `.scad` (OpenSCAD) et scripts Python OpenCASCADE `.pycad` / `*.cad.py` / `*.ocp.py` avec export `.step`/`.stl`.
- **Archives sans extraction & `.3mf` Slicer (T2)** : indexation `.zip` sans extraction (`archive.zip::part.stl`) et métadonnées `.3mf` multi-plateaux & couleurs de filaments AMS (Bambu Studio, OrcaSlicer, PrusaSlicer).
- **Moteur parallèle, FTS5 & Déduplication géométrique (T3)** : parsing/miniatures 3D multi-cœurs en parallèle, recherche instantanée SQLite `FTS5` et détection de quasi-doublons géométriques 3D invariants par rotation multi-formats.
- **Surveillance en direct, NAS hors-ligne & Réassociation (T4)** : surveillance de dossiers en arrière-plan, préservation intelligente des NAS hors-ligne (badge `Offline NAS`) et réassociation automatique des fichiers déplacés via `BLAKE2b-256`.
- **Passerelle Slicer/CAO & Convertisseur universel (T5)** : ouverture en 1 clic vers Bambu Studio, OrcaSlicer, PrusaSlicer, Cura, FreeCAD, Blender ou OpenSCAD, plus convertisseur 3D universel intégré (`STL`, `3MF`, `GLB`, `OBJ`, `PLY`, `STEP`).
- **Studio Pro & Ergonomie (U1–U5)** :
  - **U1** : Cage de volume d'impression 1:1 (X1C, H2D/X2D, Voron 350, RatRig 500), mise à plat sur face cliquée (*Lay-Flat*) et pied à coulisse 3D point-à-point (`mm`).
  - **U2** : Galerie à défilement infini, fil d'Ariane arborescent et survol 4 angles.
  - **U3** : Arbre d'assemblage multi-corps et curseur de vue éclatée (*Exploded View*).
  - **U4** : Comparaison 3D côte à côte synchronisée et superposition Fantôme A/B.
  - **U5** : Vues intelligentes, sélection multiple `Shift+Click`, glisser-déposer et palette de commandes `Ctrl+P`.

---

## Démarrage rapide

### 1. Installer les dépendances Python
Nécessite **Python 3.12+** (testé sur Python 3.14).

```bash
pip install -r requirements.txt
```

### 2. Lancer PolyVault 3D
- **Windows (fenêtre application en 1 clic)** : double-cliquez sur `Lancer_PolyVault_3D.bat` (ou `Launch_PolyVault_3D.bat`, ou `PolyVault3D.pyw` sans console).
- **Ligne de commande (Windows / macOS / Linux)** :

```bash
python polyvault.py
```

---

## Feuille de route

Consultez [docs/ROADMAP.fr.md](docs/ROADMAP.fr.md) ([English version](docs/ROADMAP.md)) pour l'historique complet des versions et les évolutions en cours (dont la branche dédiée `radiology-dicom`).

---

## Licence

Distribué sous [licence MIT](LICENSE). Voir [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) pour les licences des bibliothèques tierces utilisées à l'exécution.
