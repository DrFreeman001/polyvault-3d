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
  - **9 thèmes automatiques bilingues** + règles personnalisables (mot-clé, dossier, extension) + verrouillage manuel.
  - **Projets détectés automatiquement** en cartes mosaïques 2×2 regroupant CAO, STL, 3MF et G-Code.
  - **Filtre plateau d'imprimante 3D** (`180³`, `220×220×250`, `256³`, `350³` mm), recherche instantanée (`Ctrl+K`), collections, favoris, tags, actions par lot, **détection de doublons exacts BLAKE2b**, et **exportateur de copie rangée non destructif** (aperçu *Dry-Run* puis copie `Thème/Projet/Fichier` sans jamais déplacer vos originaux).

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

## Feuille de route (Versions futures)

Prévu pour les prochaines versions — voir [docs/ROADMAP.fr.md](docs/ROADMAP.fr.md) ([English version](docs/ROADMAP.md)) :
- **Scripts CAO paramétriques OpenCASCADE (`OCP`, `CadQuery`, `Build123d`) & OpenSCAD (`.scad`)** : visualiser ce que fait le script et l'évaluer dans un worker isolé afin d'afficher le **vrai modèle 3D généré** directement dans le Studio WebGL2.

---

## Licence

Distribué sous [licence MIT](LICENSE). Voir [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) pour les licences des bibliothèques tierces utilisées à l'exécution.
