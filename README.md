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
  - **AI Vision 3D Shape Recognition**: Plug in **Google Gemini** (free AI Studio tier), **OpenRouter (`:free`)**, **local Ollama** (100% free GPU), **OpenAI / ChatGPT**, or **Anthropic Claude** — plus a built-in **free offline 3D geometric shape analyzer** — to identify unlabeled 3D models from 4-angle renders.
  - **Expanded 3D Printer Build-Plate Filter & Compatibility Badges**: Includes **Bambu Lab X1C / H2D-X2D / P1S / A1 Mini**, **Voron 2.4 R2 (350×350) / Trident / 0.2**, **RatRig V-Core 4.1 (500×500 / 400)**, **Prusa MK4S / CORE One / XL**, **Creality**, **Qidi**, **Elegoo**, and MSLA resin printers.
  - **NAS / Samba (SMB) & Cloud Optimizations + Live Drive Clock**: Zero-roundtrip incremental scan pre-checks, multi-worker network directory walk, NAS metadata exclusions (`@eaDir`, `#recycle`), Cloud placeholder protection, live **active-drive & scan clock telemetry**, and **3-stage `BLAKE2b-256` smart duplicate recommendations** (`NAS > Local > Cloud`, `Max Safety`, or `Local First`) with safe quarantine.
  - **Digital Radiology / DICOM Branch**: See [docs/RADIOLOGY_DICOM_STUDY.md](docs/RADIOLOGY_DICOM_STUDY.md) and the dedicated [`radiology-dicom`](https://github.com/DrFreeman001/polyvault-3d/tree/radiology-dicom) branch for Dental CBCT & General Medical DICOM 3D volumes and MPR slices.

### What's New in v2.7.3
- **GPT-6.3 Astra Release-Gate Hardening**: Fixed SQLite `extra_meta` key deletion (`None` pruning) to terminate thumbnail regeneration cleanly after 1 pass, restored hard memory/XML budgets for oversized `.3mf` files, upgraded giant ASCII STL parsing to full-stream spatially uniform coverage, switched OBJ streaming to packed `float32` buffers with safe negative-index bounds, added per-model lock + atomic temp-file publication on `GET /thumbnail`, prevented startup resurrection loops on absent archive members, hardened `7z.exe` (`-spd` + `@listfile` + control-char rejection), and upgraded fallback cards to bilingual EN/FR WCAG 2.2 AA (`>= 9.8:1` subtitle, `>= 3.5:1` pill border) with locally density-aware `cKDTree` quad surfels.
- **Native Win32 "Open in Explorer" (`SHOpenFolderAndSelectItems`)**: Fixed Windows Explorer always opening `Documents` for paths with spaces/commas (`subprocess.list2cmdline` quoting bug), with automatic parent-folder fallback when a file was deleted.

### What's New in v2.7.2
- **Giant Mesh Zero-RAM Thumbnailing (`> 120 MB` STL / OBJ / 3MF)**: Binary `.stl` files up to 4 GB+ are strided-sampled via `np.memmap` (`< 15 MB` RAM) and giant `.obj`/`.3mf` files are streamed for real Vulkan 4× MSAA PBR thumbnails instead of placeholder vector cards.
- **Deflate64 `.zip` & Solid `.rar` (`7z.exe`) Fixes**: Fixed reversed `7z.exe` `@listfile` argument order, dynamic extraction timeouts (`60s–300s`), and automatic `7z.exe`/`tar.exe` fallback for `Deflate64` (`compress_type=9`) `.zip` archives.
- **Self-Healing Background Thumbnail Worker**: Prevented `NotImplementedError` from stalling `_thumb_worker_loop`, added startup auto-heal for falsely-missing archive rows and deferred large-file placeholders, and ensured deleted files return a clean fallback badge (`HTTP 200`, zero broken `<img>` icons).

### What's New in v2.7.0
- **Vulkan 1.4 (`wgpu`) 4× MSAA PBR GPU Thumbnailer**: Replaces flat CPU rasterization with smooth crease-aware normals, Cook-Torrance GGX PBR, 3-point studio lighting, procedural IBL reflections, height contact AO, and ACES Filmic tone mapping (`~8–25×` faster on Intel Arc / AMD Radeon / NVIDIA GPUs, with automatic CPU fallback).
- **Upgraded Studio 3D WebGL2 Viewport**: Real-time `PCFSoftShadowMap` (`2048×2048`) directional shadows + ground shadow catcher, 10 physical material finishes (*Matte PLA, Silk PLA, SLA Resin, CNC Brushed Aluminum, Titanium, Ceramic, Gold, Emerald, Wood*), and 3 lighting rigs (*Studio Softbox, Dramatic Rim, Bright CAD*).
- **AI Studio Render & Multi-Vendor GPU Panel**: Opt-in **Google Gemini Image** (`gemini-2.5-flash-image`) photorealistic packshot/hero rendering + 100% local **ONNX Runtime DirectML** (`MIT FFDNet-Gray` on Intel Arc & AMD Radeon iGPU; NVIDIA CUDA auto-activates when present), with an interactive Before/After split comparator and 1-click Save as Thumbnail.

### What's New in v2.6.0
- **Astra + Opus 5.6 Artistic & UI Overhaul (WCAG 2.2 AA 62/62)**: Precision-refined studio dark palette passing 62/62 WCAG 2.2 AA contrast checks, sharper card hierarchy, cleaner toolbar ergonomics, and zero-clipping responsive layouts.
- **Transparent RGBA Studio Thumbnails**: Cut-out RGBA PNG/WebP studio thumbnails rendered on clean alpha backgrounds so 3D parts float naturally over every card surface.
- **Upright `Z-up → Y-up` Studio 3D & Zero-Leak WebGL2**: Automatic upright orientation conversion for Z-up CAD/STL meshes alongside deterministic WebGL2 geometry/material/texture disposal to prevent GPU memory leaks across long sessions.
- **LAN / DNS-Rebinding / RCE Hardening & Safe Operations**: Tightened Host/Origin validation, CSRF/RCE guards, `samefile`-safe duplicate quarantine, mapped-drive Draco compression guards, `mesh_doctor` stability fix, and OpenSCAD DoS execution budgets.

### What's New in v2.5.2
- **Turbo Phase 3 Archive-CRC & Streaming-ZIP Deduplication**: Real `CRC-32` extraction from solid `.7z` (`7z l -slt`) and `.zip` central directories eliminates false Binary STL size collisions (`84 + 50×N` bytes) with zero extraction, while true `.zip` duplicates stream directly into `BLAKE2b-256` in memory and >2 GB solid `.7z`/`.rar` archives are safely deferred without triggering background extraction storms.
- **1-Click Standalone Phase 3 Dedup**: Run `BLAKE2b-256` deduplication independently (`dedup_only=True`) from the Scan modal or Duplicates toolbar with live `dedup_processed / dedup_total`, throughput, and ETA telemetry.
- **150k+ Post-Scan SQLite Optimizations**: Differential `recompute_duplicates()`, zero-`stat()` `get_duplicates_summary()` with read-only badges for archive entries and truncated-group banners, directory-cached `reconcile_library_paths()`, cached SQL project summaries, and lightweight analytics queries.
- **1-Click GLB Preview Cache Purge**: Live sidebar cache footprint (`GET /api/system/cache-stats`) with instant `.glb` / `.pc.json` preview cache cleanup (`POST /api/system/purge-preview-cache`).

### What's New in v2.5
- **Project Stacks & 4-Angle WebP Hover Scrub**: Collapse multi-part project folders into stacked cards (`#btn-group-stacks`, `×N` badge) and scrub 4-angle studio renders smoothly via single-pass `hover-sprite.webp` strips.
- **Product Visual Pack & 360° Animated WebP Turntable**: Export a ready-to-share `.zip` pack (`hero_iso.webp`, `hero_iso.png`, `quad_views.webp`, animated `turntable_360.webp`, and `product_spec.json`) in 1 click from the 3D Studio inspector.
- **45° Diagonal Build-Plate Fit, Dual-Nozzle PLA+TPU & Filament BOM Estimator**: Diagonal build-plate compatibility badges, Bambu Lab X1C & H2D/X2D dual-nozzle keep-out notes, and live Filament Mass / Cost BOM estimation (`PLA`, `PETG`, `ASA`, `TPU`, `ABS`) + Production Kits summary (`/api/kits`).
- **Smart Duplicate Keeper v2.5 & WAL-Safe `.db.gz` Catalog Backups**: Per-drive reclaimable space chips (`wasted_by_drive`), 1-click safe Auto-Quarantine with collapsible Quarantine Restore panel, and WAL-safe compressed SQLite snapshots (`/api/backups`).
- **Zero-Quota Local Ollama, Rule Learning, Cold NAS Draco & GitHub Updater**: Live local Ollama discovery badge, automatic rule suggestions from locked themes, NAS cold-archive Draco campaign planner, and 1-click GitHub Releases update checker.
- **Unraid / Docker / Tailscale Support**: Ready-to-run `Dockerfile` (`python:3.12-slim`) and `docker-compose.unraid.yml` with `POLYVAULT_ALLOW_LAN=1` LAN/Tailscale (`*.ts.net`) host validation while strictly preserving `X-PolyVault-Token` CSRF protection.

### What's New in v2.4
- **NAS Turbo 3-Phase Scan Pipeline**: Ultra-fast zero-file-open 24-worker SMB directory discovery (`1. Discovery`), progressive 250-model batch SQLite indexing with single-pass sequential NAS reads + on-the-fly `BLAKE2b-256` hashing (`2. 3D Indexing`), and 8-worker parallel Stage-2/3 deduplication with zero-decompression `.zip` CRC32 pre-hashing (`3. BLAKE2b Deduplication`).
- **Fast NAS Catalog & Viewport-Prioritized Lazy Thumbnails**: Optional **Fast NAS Catalog** mode indexes large NAS libraries in seconds and renders 3D thumbnails in the background, automatically prioritizing models currently visible in the gallery viewport.
- **Interactive Scan Controls & Live Streaming Gallery**: Visual **3-Phase Pipeline Stepper**, live `processed / total` counter with formatted ETA (`~Xm Ys`), pending lazy-thumbnail badge, **Pause / Resume** scan controls (`/api/scan/pause`, `/api/scan/resume`), and automatic background gallery refreshes so newly indexed models appear live while scanning.
- **150,000+ Model SQLite WAL Scale**: Batched SQLite transactions, archive central-directory cache (`archive_cache`) for zero-reopen rescans, and optimized indexes for massive local & NAS collections.

### What's New in v2.3
- **Bambu Lab LAN Mode Bridge (X1C & H2D / X2D)**: Pure-Python TLS MQTT (`8883`) live telemetry (single & dual-nozzle temperatures, bed/chamber temps, progress `%`) and Implicit FTPS (`990`) `.3mf`/`.gcode` upload alongside Klipper / Moonraker (`Voron 2.4 R2`, `RatRig V-Core 4.1`).
- **Live Parametric CAD Code Editor (`.pycad` / `.scad`)**: Edit OpenCASCADE Python & OpenSCAD scripts directly inside the 3D Studio with instant unsaved B-Rep 3D preview (`Ctrl+Enter`), inline error diagnostics, and atomic disk save (`Ctrl+S`).

### What's New in v2.2
- **Draco Compression Studio (`DracoConv` Engine)**: Verified bit-exact or mm-tolerance batch `.drc` compression, slicer topology protection (`keep_topology`), in-place SQLite replacement preserving favorites/notes/tags/collections, and 1-click **Before/After 3D Comparison**.
- **Native Windows Desktop Lifecycle & Explorer Integration**: Pure Win32 System Tray icon (`Ouvrir / Scanner / Quitter`), clean shutdown lifecycle, HKCU Windows Explorer right-click menu (`--open-path` / `--compress-draco`), **native x64 C++ `IThumbnailProvider` DLL** for 3D thumbnails in Windows Explorer, and standalone `PyInstaller` + `Inno Setup 6` Windows installer (`tools/build_installer.ps1`).
- **Deep Recursive Folder Watcher**: Full-depth (0–16) folder monitoring with Win32 subtree notifications and targeted changed-subtree rescans for deep NAS hierarchies.
- **Zero-Extraction `.zip`, `.7z`, and `.rar` Virtual Archives**: Browse and preview 3D models inside `.zip`, `.7z`, and `.rar` packs (`pack.7z::part.stl`) with strict path-traversal protection.
- **3D Printability Doctor & 1-Click Mesh Repair**: Watertight/manifold check, open/non-manifold edge counts, >45° overhang ratio, and 1-click mesh repair (`trimesh` + `manifold3d`) saving a new indexed sibling model with Before/After 3D comparison.
- **Direct Klipper / Moonraker Network Printer Bridge**: Live temperature/state probing and RFC 7578 multipart `.gcode`/`.bgcode` uploads to Voron 2.4 R2, RatRig V-Core 4.1, and any Klipper/Moonraker machine.
- **Smart Physical File Organizer with Rollback**: Assisted physical moving on disk/NAS with template trees (`{project}/{theme}/{filename}`), mandatory `Dry-Run` token verification, in-place SQLite relocation, and 1-click **Undo Rollback Journal**.
- **Background AI Vision Batch Queue**: Rate-limited, cancellable background AI classification for unclassified models without touching user-locked themes.
- **Hardened Local Security & 50,000+ Model Scale**: Host/DNS-rebinding & CSRF token guard, zero scan-time script execution, and `O(page_size)` indexed SQLite pagination.

### What's New in v2.0
- **Parametric CAD & Live Customizer (T1)**: Real OpenCASCADE 3D B-Rep rendering & live parameter editing for `.scad` (OpenSCAD) and `.pycad` / `*.cad.py` / `*.ocp.py` OpenCASCADE Python scripts with `.step`/`.stl` export.
- **Zero-Extraction Archives & Slicer `.3mf` (T2)**: Zero-extraction `.zip` 3D archive indexing (`archive.zip::part.stl`) plus Bambu Studio, OrcaSlicer, and PrusaSlicer `.3mf` multi-plate & AMS filament color metadata.
- **Parallel Engine, FTS5 & Geometric Deduplication (T3)**: Multi-core parallel 3D parsing/thumbnailing, SQLite `FTS5` instant full-text search, and rotation-invariant 3D geometric near-duplicate detection across formats.
- **Live Watcher, Offline NAS & Auto-Relink (T4)**: Live background folder watcher, smart NAS offline preservation (`Offline NAS` badge), and `BLAKE2b-256` moved-file auto-relinking.
- **Slicer/CAD Bridge & Format Converter (T5)**: 1-click launch into Bambu Studio, OrcaSlicer, PrusaSlicer, Cura, FreeCAD, Blender, or OpenSCAD, plus a built-in universal 3D format converter (`STL`, `3MF`, `GLB`, `OBJ`, `PLY`, `STEP`).
- **Pro Studio & Ergonomics (U1–U5)**:
  - **U1**: True 1:1 printer build-volume cage (X1C, H2D/X2D, Voron 350, RatRig 500), Lay-Flat on clicked face, and 3D point-to-point caliper (`mm`).
  - **U2**: Infinite-scroll gallery, folder tree breadcrumbs, and 4-angle hover scrubbing.
  - **U3**: Multi-body assembly tree and Exploded View slider.
  - **U4**: Synchronized side-by-side 3D Comparison and Ghost A/B overlay.
  - **U5**: Smart Views, `Shift+Click` multi-select, Drag & Drop, and `Ctrl+P` Command Palette.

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

See [docs/ROADMAP.md](docs/ROADMAP.md) ([Version française](docs/ROADMAP.fr.md)) for the full changelog and upcoming milestones (including the `radiology-dicom` CBCT/Medical MPR & 3D Isosurface branch).

## License

Released under the [MIT License](LICENSE). See [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md) for external runtime dependency licenses.
