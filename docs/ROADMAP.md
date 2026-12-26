🇬🇧 **English** | [🇫🇷 Français](ROADMAP.fr.md)

# PolyVault 3D — Roadmap

## v2.5 — Released (Completed)
- [x] **Project Stacks & 4-Angle WebP Hover Sprites**: Gallery folder/project stack toggle (`#btn-group-stacks`) with `×N` badge and single-pass `hover-sprite.webp` 4-angle scrubbing.
- [x] **Product Visual Pack & 360° Turntable**: 1-click animated WebP turntable + quad views + `product_spec.json` ZIP export (`/api/models/{id}/visual-pack`).
- [x] **45° Diagonal Plate Fit, Dual-Nozzle & BOM Estimator**: Diagonal build-plate rotation check, Bambu X1C / H2D-X2D dual-nozzle badges, and live `PLA/PETG/ASA/TPU/ABS` filament cost estimator (`/api/models/{id}/cost-estimate`, `/api/kits`).
- [x] **Smart Duplicate Keeper v2.5 & `.db.gz` Catalog Backups**: Per-drive wasted space chips, 1-click safe Auto-Quarantine, Quarantine Restore panel, and WAL-safe compressed SQLite snapshots (`/api/backups`).
- [x] **Ollama Zero-Quota Discovery, Rule Learning, Cold NAS Draco & Updater**: Live Ollama status badge, locked-theme rule suggestions, NAS cold-archive Draco campaign chip, and GitHub Releases update checker.
- [x] **Unraid / Docker / Tailscale Deployment**: `Dockerfile`, `.dockerignore`, `docker-compose.unraid.yml`, and `POLYVAULT_ALLOW_LAN=1` host/origin validation with strict CSRF enforcement.

## v2.4 — Released (Completed)
- [x] **NAS Turbo 3-Phase Scan Pipeline**: 24-worker zero-file-open SMB discovery, progressive batch SQLite indexing with single-pass sequential NAS reads + on-the-fly `BLAKE2b-256`, and 8-worker parallel deduplication with `.zip` CRC32 pre-hashing.
- [x] **Fast NAS Catalog & Viewport Lazy Thumbnails**: Instant catalog indexing with background 3D thumbnail generation and debounced viewport prioritization (`/api/thumbnails/prioritize`).
- [x] **Scan UX & Live Streaming Gallery**: Visual 3-Phase Pipeline Stepper, live progress & ETA counter, pending thumbnail badge, Pause/Resume scan controls (`/api/scan/pause`, `/api/scan/resume`), and live gallery streaming during active scans.
- [x] **150,000+ Model SQLite WAL & Archive Cache**: Batched SQLite upserts/hashes and persistent archive central-directory caching for zero-reopen incremental rescans.

## v2.3 — Released (Completed)
- [x] **Bambu Lab LAN Bridge (MQTT TLS + Implicit FTPS)**: Direct LAN telemetry and `.3mf`/`.gcode` upload for Bambu Lab X1C & H2D/X2D alongside Klipper/Moonraker.
- [x] **Live Parametric CAD Script Editor**: In-studio source editor for OpenCASCADE `.pycad` and OpenSCAD `.scad` with unsaved live B-Rep preview (`Ctrl+Enter`) and atomic disk save (`Ctrl+S`).

## v2.2 — Released (Completed)
- [x] **Draco Compression Studio (`DracoConv` Convergence)**: Headless verified Draco encoding, in-place SQLite replacement preserving user metadata, Before/After 3D comparison, and Windows Explorer context menu (`HKCU`).
- [x] **Native Windows Lifecycle & Packaging**: Pure Win32 System Tray icon, clean shutdown API, native x64 C++ Explorer `IThumbnailProvider` DLL, and standalone `PyInstaller` + `Inno Setup 6` Windows installer.
- [x] **Deep Recursive Watcher**: Depth 0–16 monitoring with Win32 subtree notifications and targeted changed-subtree rescans.
- [x] **Zero-Extract `.7z` & `.rar` Archives**: Virtual archive indexing and single-member materialization alongside `.zip`.
- [x] **3D Printability Doctor & 1-Click Repair**: Manifold/open-edge/overhang audit and 1-click mesh repair (`trimesh` + `manifold3d`).
- [x] **Klipper / Moonraker Network Bridge**: Live status/temperature probe and safe multipart `.gcode`/`.bgcode` upload (`Voron 2.4 R2`, `RatRig V-Core 4.1`).
- [x] **Smart Physical Organizer with Rollback**: Mandatory `Dry-Run` token, atomic move, in-place SQLite relocation, and 1-click Undo journal.
- [x] **Background AI Vision Queue**: Rate-limited cancellable batch classification respecting locked themes.

## v2.0 — Released (Completed)

### T1 — Parametric CAD Script Integration & Real 3D Model Rendering
- [x] **OpenCASCADE Parametric Scripts (`.pycad`, `*.cad.py`, `*.ocp.py`)**: Isolated sandbox evaluation of `OCP`, `CadQuery`, and `Build123d` scripts with real B-Rep tessellation, live parameter editing, and `.step`/`.stl` export.
- [x] **OpenSCAD (`.scad`) Live 3D Evaluation**: Real 3D geometry rendering and interactive customizer sliders in the WebGL2 Studio.

### T2 — Zero-Extraction Archives & Slicer `.3mf` Metadata
- [x] **Zero-Extraction `.zip` 3D Indexing**: Index and preview 3D models inside `.zip` archives (`archive.zip::part.stl`) without extracting to disk.
- [x] **Bambu Studio / OrcaSlicer / PrusaSlicer `.3mf`**: Multi-plate & AMS filament color metadata extraction.

### T3 — Parallel Engine, Instant Search & Geometric Deduplication
- [x] **Multi-Core Parallel Parsing & Thumbnailing**: Concurrent 3D geometry parsing and studio thumbnail generation.
- [x] **SQLite `FTS5` Instant Search**: Sub-millisecond full-text search across filenames, tags, projects, and metadata.
- [x] **Rotation-Invariant 3D Geometric Near-Duplicate Detection**: Cross-format geometric similarity matching.

### T4 — Live Watcher, Offline NAS & Auto-Relink
- [x] **Live Background Folder Watcher**: Automatic incremental updates when files are added, modified, or removed.
- [x] **Smart NAS Offline Preservation & Auto-Relink**: `Offline NAS` badge when network shares are disconnected, plus `BLAKE2b-256` moved-file auto-relinking.

### T5 — Slicer/CAD Bridge & Universal Format Converter
- [x] **1-Click Slicer/CAD Bridge**: Direct handoff to Bambu Studio, OrcaSlicer, PrusaSlicer, Cura, FreeCAD, Blender, and OpenSCAD.
- [x] **Built-in Universal 3D Format Converter**: Convert between `STL`, `3MF`, `GLB`, `OBJ`, `PLY`, and `STEP`.

### U1–U5 — Pro WebGL2 Studio & Ergonomics
- [x] **U1**: True 1:1 printer build-volume cage (X1C, H2D/X2D, Voron 350, RatRig 500), Lay-Flat on clicked face, and 3D point-to-point caliper (`mm`).
- [x] **U2**: Infinite-scroll gallery, folder tree breadcrumbs, and 4-angle hover scrubbing.
- [x] **U3**: Multi-body assembly tree and Exploded View slider.
- [x] **U4**: Synchronized side-by-side 3D Comparison and Ghost A/B overlay.
- [x] **U5**: Smart Views, `Shift+Click` multi-select, Drag & Drop, and `Ctrl+P` Command Palette.
