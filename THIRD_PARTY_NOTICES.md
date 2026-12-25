# Third-Party Notices

PolyVault 3D itself is licensed under the **MIT License** (see [LICENSE](LICENSE)).
At runtime, PolyVault 3D imports or loads the following open-source libraries as external dependencies, each governed by its own license:

| Dependency | Role | License |
|---|---|---|
| **Three.js** (`three@0.180.0`) | Interactive WebGL2 3D viewport, PBR studio lighting & Draco WASM loader | MIT |
| **OpenCASCADE Technology / `cadquery-ocp-novtk`** | Native STEP, IGES, BREP & FreeCAD B-Rep tessellation and mass properties | LGPL-2.1 |
| **Google Draco / `DracoPy`** | Draco `.drc` compressed mesh & point cloud decoding/encoding | Apache-2.0 |
| **trimesh** | STL, 3MF, OBJ, PLY, GLB/GLTF, OFF, DAE, AMF parsing & GLB export | MIT |
| **NumPy / SciPy** | Geometry transforms, vectorized studio shading & math | BSD-3-Clause |
| **Pillow** | Headless 2× supersampled PNG studio thumbnail rendering | MIT-CMU (HPND) |
| **psutil** | Cross-platform hard-drive & partition enumeration | BSD-3-Clause |
| **lxml** | XML parsing for 3MF & FreeCAD documents | BSD-3-Clause |
| **manifold3d** | Mesh geometry support | Apache-2.0 |
| **DracoConv** (`DrFreeman001/dracoconv`) | Calibrated Draco compression ratios, bit-exact & cKDTree verification, slicer topology preservation | Apache-2.0 |
