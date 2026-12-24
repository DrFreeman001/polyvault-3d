# PolyVault 3D — Spécification Technique et Produit

## Objectif
Logiciel de bureau moderne en français permettant de scanner tous les disques durs du PC (`C:\`, `D:\`, `E:\`, `F:\`, etc.) ou des dossiers choisis afin de centraliser, visualiser en 3D et ranger automatiquement tous les modèles 3D (Draco, STL, STEP, 3MF, IGES, BREP, FreeCAD, OBJ, PLY, GLB/GLTF, FBX, DAE, OFF, AMF, VOX, G-Code, WRL, X3D, USDA/USDZ, Blender, OpenSCAD, nuages de points et formats CAO natifs).

## Architecture
- **Backend Python 3.14 (`backend/`)** :
  - `formats.py` : Registre de 38+ extensions réparties en 5 familles + gardes anti faux-positifs Windows (rejet des `.obj` binaires MSVC COFF et des certificats Windows `.stl` ASN.1 DER).
  - `parsers.py` : Pipeline unifié (OpenCASCADE `OCP 8.0`, Google `DracoPy 2.2`, `trimesh 5.2`, parseurs natifs `.vox`, `.gcode`, `.fbx`, `.wrl`, `.x3d`, `.usda`/`.usdz`, `.fcstd`, `.blend`, `.scad`, `.xyz`/`.pts`/`.pcd`) avec export cache `.glb` et `.pc.json`.
  - `thumbnails.py` : Moteur de rendu studio headless 2x supersamplé (`1024 -> 512` Lanczos) à éclairage 3 points + extraction de miniatures embarquées + carte studio vectorielle de repli.
  - `classifier.py` : Classification automatique bilingue FR/EN en 9 thèmes + détection intelligente des projets (en ignorant les sous-dossiers techniques `stl/`, `exports/`, `cad/` et les racines génériques `Downloads`, `Desktop`) + auto-tags géométriques + règles personnalisables.
  - `database.py` : Persistance SQLite WAL thread-safe avec recherche multi-critères, filtre plateau d'imprimante 3D (dimensions triées X/Y/Z), détection de doublons par hash BLAKE2b en 2 étapes, collections, tags, verrous manuels (`theme_locked`, `project_locked`) et actions par lot.
  - `scanner.py` : Détection multi-disques (`psutil` + `GetLogicalDrives`), explorateur de dossiers, exclusions relatives au point de scan, scan incrémental `(size, mtime_ns)`, et exportateur non-destructif (`dry_run` + copie sécurisée `<Thème>/<Projet>/`).
  - `server.py` : Serveur HTTP + API REST multi-thread (`ThreadingHTTPServer`) servant `/api/*` et le frontend local sans dépendance externe.
- **Frontend SPA Moderne (`frontend/`)** :
  - Interface 100 % française, thème sombre Obsidian Studio + thème clair Studio, responsive bureau (`1440×900`) et mobile (`390×844`).
  - Persistance de l'état (vue, filtres, recherche, tri, thème UI) dans le hash URL et `localStorage`.
  - Studio 3D interactif Three.js `0.180.0` (100 % hors-ligne via `importmap`, `RoomEnvironment` PBR, `OrbitControls`, filaire, rayons X, plan de coupe X/Y/Z temps réel, cotes 3D en mm, rotation auto, capture de miniature en 1 clic).
- **Lanceurs Windows** : `polyvault.py`, `PolyVault3D.pyw`, `Lancer_PolyVault_3D.bat` ouvrant Chrome en mode fenêtre application (`--app`).
