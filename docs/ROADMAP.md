🇬🇧 **English** | [🇫🇷 Français](ROADMAP.fr.md)

# PolyVault 3D — Roadmap

## v1.1 / v2.0 — Parametric CAD Script Integration & Real 3D Model Rendering

### 1. OpenCASCADE Parametric Scripts (`OCP`, `CadQuery`, `Build123d`)
- **Automatic Discovery**: Detect Python CAD scripts using `OCP`, `cadquery`, or `build123d` during multi-drive disk scans.
- **Script & Operation Visualization**: Parse AST / feature steps and exposed dimensional parameters so users can immediately see *what the script builds* and which operations (extrudes, fillets, booleans, holes) it performs.
- **True 3D Model Generation (Primary Goal)**: Execute scripts inside an isolated, time-limited sandbox worker to evaluate the resulting `TopoDS_Shape`, tessellate it via OpenCASCADE, and render the **actual interactive 3D B-Rep model** directly in the WebGL2 Studio (with real studio thumbnails, exact volume/dimensions, and live X/Y/Z cross-section cuts).

### 2. OpenSCAD (`.scad`) Live 3D Evaluation
- Upgrade `.scad` support from parameter/module extraction to **real 3D geometry rendering** via `openscad` CLI or an in-process `manifold3d` CSG evaluator.
- Interactive customizer sliders in the Studio inspector to tweak parametric variables and regenerate the live 3D preview on the fly.
