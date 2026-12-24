🇬🇧 **English** | [🇫🇷 Français](README.fr.md)

# PolyVault 3D

[![License: MIT](https://img.shields.io/badge/License-MIT-38bdf8.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-6366f1.svg)](pyproject.toml)
[![WebGL2 Three.js](https://img.shields.io/badge/3D%20Studio-Three.js%200.180-10b981.svg)](frontend/js/viewer3d.js)
[![Bilingual EN/FR](https://img.shields.io/badge/UI-English%20%7C%20Fran%C3%A7ais-a855f7.svg)](frontend/js/i18n.js)

**PolyVault 3D** is a modern, local, privacy-first **multi-drive 3D model library, automatic organizer, and interactive WebGL2 Studio**. It scans all your hard drives (`C:\`, `D:\`, `E:\`, `F:\`… or any custom folder) to centralize **40+ 3D file formats** — including **Google Draco (`.drc`)**, **STEP / IGES / BREP**, **FreeCAD (`.fcstd`)**, **STL**, **3MF**, **GLB/GLTF**, **OBJ**, **PLY**, **FBX**, **MagicaVoxel (`.vox`)**, **G-Code**, **Blender (`.blend`)**, **OpenSCAD (`.scad`)**, and **LiDAR point clouds** — with instant studio thumbnails and smart project & theme organization.

![PolyVault 3D Preview](docs/assets/polyvault-preview.png)

---

## Key Features

- **Multi-Drive Incremental Disk Scanner**: Auto-detects all mounted drives and partitions, skips OS/build noise (`Windows`, `node_modules`, `.git`, `$Recycle.Bin`…), guards against Windows extension collisions (automatically rejects MSVC COFF binary `.obj` files and Windows ASN.1 Certificate Trust List `.stl` files), and skips unchanged files in microseconds via `(size, mtime_ns)`.
- **40+ 3D Formats Across 5 Families**:
  - **Compression & Web 3D**: Google Draco `.drc` (meshes & point clouds via `DracoPy`), `.glb` / `.gltf` (with local offline Draco WASM), `.usdz` / `.usda` / `.usdc` / `.usd`, `.wrl`, `.x3d`.
  - **CAD & Mechanical Engineering**: `.step` / `.stp`, `.iges` / `.igs`, `.brep` / `.brp`, and FreeCAD `.fcstd` archives natively tessellated via **OpenCASCADE (`OCP`)** with exact solid/face/edge counts, volume, and surface area; `.scad` parameter extraction; native CAD cataloging (`.sldprt`, `.sldasm`, `.ipt`, `.iam`, `.f3d`, `.3dm`, `.catpart`, `.skp`…).
  - **3D Printing & Meshes**: `.stl` (binary & ASCII), `.3mf` (multi-body colors, metadata & embedded thumbnails), `.amf`, `.gcode` / `.gco` / `.bgcode` (slicer metadata, embedded preview & 3D toolpath).
  - **3D Creation, Games & Voxels**: `.obj` (+ `.mtl`), `.ply`, `.fbx` (ASCII & Kaydara binary), `.dae`, `.off`, `.3ds`, `.vox` (MagicaVoxel colored voxels with face culling), `.blend` (embedded `TEST` RGBA thumbnail extraction), `.c4d`, `.max`, `.ma`, `.mb`, `.zpr`.
  - **3D Scans & Point Clouds**: `.xyz`, `.pts`, `.pcd`.
- **Interactive WebGL2 Studio 3D Viewer (100% Offline)**:
  - Three.js `0.180.0` with `RoomEnvironment` PBR studio lighting and `OrbitControls`.
  - Camera presets (*Iso*, *Front*, *Top*, *Right*, *Fit*), PBR material switcher, *Wireframe*, *X-Ray*, millimeter *Grid & Bounding Box*, *Turntable*, **real-time X/Y/Z Cross-Section Clipping Plane**, PLA mass estimation, and **1-click custom thumbnail capture** from any angle.
- **Automatic Organization & Ergonomics**:
  - **Bilingual EN / FR UI** with 1-click language switch and automatic persistence.
  - **Smart Auto-Themes** (9 built-in bilingual themes + customizable keyword/folder/extension rules + manual lock protection).
  - **Auto-Detected Projects** with 2×2 visual mosaic cards grouping CAD, STL, 3MF, and G-Code assets together.
  - **3D Printer Build-Plate Filter** (`180³`, `220×220×250`, `256³`, `350³` mm — rotation-aware), instant search (`Ctrl+K`), collections, favorites, tags, batch actions, **2-stage BLAKE2b duplicate finder**, and a **non-destructive Safe Copy Organizer** (Dry-Run preview + `Theme/Project/File` copy without ever moving original files).

---

## Quick Start

### 1. Install Python Dependencies
Requires **Python 3.12+** (tested on Python 3.14).

```bash
pip install -r requirements.txt
```

### 2. Launch PolyVault 3D
- **Windows (1-click Desktop App Window)**: Double-click `Launch_PolyVault_3D.bat` (or `Lancer_PolyVault_3D.bat`, or `PolyVault3D.pyw` for windowless launch).
- **Command Line (Windows / macOS / Linux)**:

```bash
python polyvault.py
```

On first launch, PolyVault 3D automatically prepares the offline Three.js `0.180.0` bundle (`tools/extract_vendor.py`), seeds 18 multi-format demo models so you can explore the studio right away, and opens a dedicated desktop window ready to scan all your drives.

### CLI Options
```bash
python polyvault.py --host 127.0.0.1 --port 8765 --data-dir ./data [--no-browser] [--no-demo-seed] [--seed-only]
```

---

## Development & Tests

```bash
pip install pytest ruff playwright
ruff check .
pytest -v
python tools/verify_browser.py
```

See [CONTRIBUTING.md](CONTRIBUTING.md) and [AGENTS.md](AGENTS.md) for guidelines (including the mandatory EN/FR bilingual parity rule).

## Roadmap

Planned for upcoming versions — see [docs/ROADMAP.md](docs/ROADMAP.md) ([Version française](docs/ROADMAP.fr.md)):
- **OpenCASCADE (`OCP`, `CadQuery`, `Build123d`) & OpenSCAD (`.scad`) Script Visualization**: Inspect what parametric CAD scripts build and evaluate them in an isolated worker to render the **real resulting 3D model** directly in the WebGL2 Studio.

## License

Released under the [MIT License](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for external runtime dependency licenses.
