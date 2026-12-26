🇬🇧 **English** | [🇫🇷 Français](DRACOCONV_MERGE_STUDY.fr.md)

# Merge & Convergence Study — PolyVault 3D × DracoConv

## 1. Executive Summary & License Compatibility

| Criterion | **PolyVault 3D** (v2.0) | **DracoConv** (v0.4.0) | Compatibility |
|---|---|---|---|
| **License** | MIT | Apache-2.0 | **100% compatible** (retain Apache-2.0 notice in `THIRD_PARTY_NOTICES.md`) |
| **Python Stack** | Python 3.11–3.14, `DracoPy`, `trimesh`, `numpy`, `OCP` | Python 3.11–3.14, `DracoPy`, `trimesh`, `numpy`, `scipy`, `PySide6` | **100% shared core** (`PySide6` needed only for native desktop UI) |
| **Core Strength** | Multi-drive/NAS library (`FTS5`), 40+ formats, WebGL2 Studio (1:1 printer cages, 3D caliper, explode, 3D compare), parametric CAD, AI Vision | Industrial batch `.drc` compression/decompression: bit-exact & `cKDTree` geometric verification, `keep_topology` (OrcaSlicer), GB savings & quality curve projection, atomic `.part` + Recycle Bin guard (`SHQueryRecycleBinW`), Explorer context menus | **Exact complement**: PolyVault *decodes* `.drc` without batch encoding; DracoConv *compresses* without a visual 3D DAM |

---

## 2. Recommended 3-Phase Convergence Roadmap

### Phase 1 — Design System Unification *(Completed)*
- Brought `DracoConv`'s PySide6 GUI onto **PolyVault 3D's "Obsidian & Light Studio" Design System**:
  - Obsidian dark surfaces (`#0b0e16` / `#111623` / `#161d2e`) and clean slate light surfaces (`#f1f5f9` / `#ffffff`), crisp 1 px borders, `12 px` card radii.
  - Signature Cyan → Indigo gradient (`#38bdf8 → #6366f1`) on primary CTAs and progress bars.
  - Isometric hexagon cube vector brand emblem in the sidebar header, emerald (`#10b981`) space-savings KPI highlight, 1-click **`◐` (Dark/Light)** and **`EN/FR`** topbar pills, and matching `QChart` curves.

### Phase 2 — Headless `dracoconv` Core Integration into PolyVault 3D
- Mount `dracoconv`'s pure-Python engine (`convert`, `batch`, `estimate`, `quality` — **zero `PySide6` dependency** in the web server) inside PolyVault 3D:
  - `POST /api/draco/estimate`: instant & sampled GB savings and theoretical `mm` deviation for any selected models, project, or NAS drive.
  - `POST /api/draco/compress`: atomic batch `.drc` encoding (`keep_topology`, Keep / Mirror / Safe Recycle modes) with live progress and **in-place SQLite index migration** (`.stl` → `.drc` preserving favorites, notes, tags, and collections).
  - **Visual QA**: reuse PolyVault v2.0's **Side-by-Side 3D Compare (`#compare-modal`)** to inspect original `.stl` vs compressed `.drc` tolerances.

### Phase 3 — Unified Suite & Shared Parsers
- Share PolyVault 3D's **Bambu Studio / OrcaSlicer `.3mf`** and **OpenCASCADE `.step`** parsers with `DracoConv`.
- Keep `dracoconv` CLI and Windows Explorer right-click shell verbs (*"Convert to .drc"*, *"Open in PolyVault 3D"*, *"Open in slicer"*) unified under one streamlined Windows installer.
