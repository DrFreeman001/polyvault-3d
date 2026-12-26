[🇬🇧 English](ROADMAP.md) | 🇫🇷 **Français**

# PolyVault 3D — Feuille de route

## v2.5 — Publiée (Terminée)
- [x] **Piles Projets & Sprites de Survol 4 Angles WebP** : bouton Piles Projets (`#btn-group-stacks`) avec badge `×N` et survol 4 angles `hover-sprite.webp` en passe unique.
- [x] **Pack Visuel Produit & Turntable 360°** : export `.zip` en 1 clic (turntable WebP animé, 4 vues, `product_spec.json` via `/api/models/{id}/visual-pack`).
- [x] **Ajustement Diagonal 45°, Double Buse & Estimateur BOM** : rotation diagonale sur plateau, badges Bambu X1C / H2D-X2D double buse et calcul masse/coût filament `PLA/PETG/ASA/TPU/ABS` (`/api/models/{id}/cost-estimate`, `/api/kits`).
- [x] **Smart Duplicate Keeper v2.5 & Sauvegardes `.db.gz`** : puces d'espace récupérable par disque, Auto-Quarantaine 1 clic, panneau de Restauration et snapshots SQLite WAL compressés (`/api/backups`).
- [x] **Ollama Zéro-Quota, Apprentissage de Règles, Draco NAS Froid & Mises à jour GitHub** : statut Ollama en direct, suggestion de règles depuis les thèmes verrouillés, campagne Draco NAS froid et vérificateur GitHub Releases.
- [x] **Déploiement Unraid / Docker / Tailscale** : `Dockerfile`, `.dockerignore`, `docker-compose.unraid.yml` et validation `POLYVAULT_ALLOW_LAN=1` avec protection CSRF stricte.

## v2.4 — Publiée (Terminée)
- [x] **Pipeline de Scan NAS Turbo en 3 Phases** : exploration SMB 24 workers sans ouverture de fichiers, indexation SQLite progressive par lots avec lecture NAS séquentielle en passe unique + `BLAKE2b-256` à la volée, et déduplication parallèle 8 workers avec pré-hachage CRC32 `.zip`.
- [x] **Catalogue Rapide NAS & Miniatures Paresseuses Priorisées** : catalogage instantané avec génération des miniatures 3D en arrière-plan et priorisation automatique des cartes visibles (`/api/thumbnails/prioritize`).
- [x] **UX de Scan & Galerie en Flux Continu** : stepper visuel 3 phases, compteur de progression et ETA en direct, badge des miniatures en attente, contrôles Pause/Reprendre (`/api/scan/pause`, `/api/scan/resume`) et rafraîchissement en direct de la galerie pendant le scan.
- [x] **Scalabilité SQLite WAL 150 000+ Modèles & Cache d'Archives** : insertions/hachages SQLite groupés et cache persistant du répertoire d'archives pour zéro réouverture lors des rescans incrémentaux.

## v2.3 — Publiée (Terminée)
- [x] **Pont Réseau Bambu Lab LAN (MQTT TLS + FTPS Implicite)** : télémétrie directe et envoi `.3mf`/`.gcode` vers Bambu Lab X1C & H2D/X2D aux côtés de Klipper/Moonraker.
- [x] **Éditeur de Code CAO Paramétrique en Direct** : édition intégrée des scripts OpenCASCADE `.pycad` et OpenSCAD `.scad` avec aperçu 3D B-Rep en direct (`Ctrl+Entrée`) et sauvegarde atomique (`Ctrl+S`).

## v2.2 — Publiée (Terminée)
- [x] **Studio de Compression Draco (Convergence `DracoConv`)** : encodage Draco vérifié, remplacement SQLite en place préservant les métadonnées utilisateur, comparaison 3D Avant/Après et menu contextuel Explorateur Windows (`HKCU`).
- [x] **Cycle de vie Windows Natif & Packaging Autonome** : icône System Tray Win32, arrêt propre, DLL C++ x64 native `IThumbnailProvider` pour l'Explorateur Windows, et installeur `PyInstaller` + `Inno Setup 6`.
- [x] **Surveillance Temps Réel en Profondeur** : suivi récursif 0–16 niveaux avec notifications Win32 et rescan ciblé des sous-dossiers modifiés.
- [x] **Archives Virtuelles `.7z` & `.rar` sans extraction** : indexation et matérialisation à la volée aux côtés du `.zip`.
- [x] **Diagnostic Impression 3D & Réparation 1-clic** : audit manifold/arêtes ouvertes/surplombs et réparation géométrique (`trimesh` + `manifold3d`).
- [x] **Pont Réseau Klipper / Moonraker** : supervision temps réel et envoi `.gcode`/`.bgcode` vers Voron 2.4 R2 et RatRig V-Core 4.1.
- [x] **Rangement Physique Assisté avec Annulation** : jeton `Dry-Run` obligatoire, déplacement atomique, réassociation SQLite en place et journal d'annulation 1-clic.
- [x] **File d'attente IA Vision en Arrière-Plan** : classification par lots cadencée et annulable respectant les thèmes verrouillés.

## v2.0 — Publiée (Terminée)

### T1 — Intégration des scripts CAO paramétriques & Rendu 3D réel
- [x] **Scripts paramétriques OpenCASCADE (`.pycad`, `*.cad.py`, `*.ocp.py`)** : évaluation en sandbox isolée de `OCP`, `CadQuery` et `Build123d` avec tessellation B-Rep réelle, édition de paramètres en direct et export `.step`/`.stl`.
- [x] **Évaluation 3D en direct OpenSCAD (`.scad`)** : rendu géométrique 3D réel et curseurs interactifs dans le Studio WebGL2.

### T2 — Archives sans extraction & Métadonnées `.3mf` Slicer
- [x] **Indexation `.zip` sans extraction** : indexation et aperçu des modèles 3D dans les archives `.zip` (`archive.zip::part.stl`) sans décompression sur disque.
- [x] **`.3mf` Bambu Studio / OrcaSlicer / PrusaSlicer** : extraction des métadonnées multi-plateaux et couleurs de filaments AMS.

### T3 — Moteur parallèle, Recherche instantanée & Déduplication géométrique
- [x] **Parsing & miniatures 3D multi-cœurs en parallèle** : traitement concurrent des géométries et miniatures studio.
- [x] **Recherche instantanée SQLite `FTS5`** : recherche plein texte instantanée sur les noms, tags, projets et métadonnées.
- [x] **Détection de quasi-doublons géométriques 3D invariants par rotation** : comparaison géométrique multi-formats.

### T4 — Surveillance en direct, NAS hors-ligne & Réassociation automatique
- [x] **Surveillance de dossiers en arrière-plan** : mise à jour incrémentale automatique lors des ajouts, modifications ou suppressions.
- [x] **Préservation NAS hors-ligne & Réassociation** : badge `Offline NAS` lors de la déconnexion réseau et réassociation automatique des fichiers déplacés via `BLAKE2b-256`.

### T5 — Passerelle Slicer/CAO & Convertisseur universel
- [x] **Passerelle Slicer/CAO en 1 clic** : ouverture directe dans Bambu Studio, OrcaSlicer, PrusaSlicer, Cura, FreeCAD, Blender et OpenSCAD.
- [x] **Convertisseur 3D universel intégré** : conversion entre `STL`, `3MF`, `GLB`, `OBJ`, `PLY` et `STEP`.

### U1–U5 — Studio WebGL2 Pro & Ergonomie
- [x] **U1** : Cage de volume d'impression 1:1 (X1C, H2D/X2D, Voron 350, RatRig 500), mise à plat sur face cliquée (*Lay-Flat*) et pied à coulisse 3D point-à-point (`mm`).
- [x] **U2** : Galerie à défilement infini, fil d'Ariane arborescent et survol 4 angles.
- [x] **U3** : Arbre d'assemblage multi-corps et curseur de vue éclatée (*Exploded View*).
- [x] **U4** : Comparaison 3D côte à côte synchronisée et superposition Fantôme A/B.
- [x] **U5** : Vues intelligentes, sélection multiple `Shift+Click`, glisser-déposer et palette de commandes `Ctrl+P`.
