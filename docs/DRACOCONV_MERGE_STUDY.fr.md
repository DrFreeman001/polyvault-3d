[🇬🇧 English](DRACOCONV_MERGE_STUDY.md) | 🇫🇷 **Français**

# Étude de Fusion & Convergence — PolyVault 3D × DracoConv

## 1. Synthèse & Compatibilité des Licences

| Critère | **PolyVault 3D** (v2.0) | **DracoConv** (v0.4.0) | Compatibilité |
|---|---|---|---|
| **Licence** | MIT | Apache-2.0 | **100 % compatible** (conservation de la notice Apache-2.0 dans `THIRD_PARTY_NOTICES.md`) |
| **Stack Python** | Python 3.11–3.14, `DracoPy`, `trimesh`, `numpy`, `OCP` | Python 3.11–3.14, `DracoPy`, `trimesh`, `numpy`, `scipy`, `PySide6` | **Socle 100 % commun** (`PySide6` uniquement pour l'UI native) |
| **Cœur métier** | Bibliothèque multi-disques/NAS (`FTS5`), 40+ formats, Studio WebGL2 (plateaux 1:1, pied à coulisse, vue éclatée, comparaison 3D), CAO paramétrique, IA Vision | Compression/décompression par lots `.drc` industrielle : vérification bit-exacte & `cKDTree`, `keep_topology` (OrcaSlicer), projection de gain Go/qualité, écriture atomique `.part` + Corbeille sécurisée (`SHQueryRecycleBinW`), clic droit Explorateur | **Complémentarité parfaite** : PolyVault *lit* `.drc` sans encore compresser en lot ; DracoConv *compresse* sans bibliothèque visuelle 3D |

---

## 2. Architecture de Fusion Recommandée en 3 Phases

### Phase 1 — Unification du Design System *(Réalisée)*
- Application directe du design **PolyVault 3D « Obsidian & Light Studio »** à l'interface PySide6 de `DracoConv` :
  - Surfaces sombres obsidienne (`#0b0e16` / `#111623` / `#161d2e`) et clair ardoise (`#f1f5f9` / `#ffffff`), bordures fines, coins arrondis `12 px`.
  - Dégradé signature Cyan → Indigo (`#38bdf8 → #6366f1`) sur le bouton d'action principal et les barres de progression.
  - Emblème vectoriel hexagonal isométrique dans le bandeau latéral, KPI d'économie en émeraude (`#10b981`), boutons rapides 1-clic **`◐` (Sombre/Clair)** et **`EN/FR`** dans la barre supérieure, et courbes `QChart` harmonisées.

### Phase 2 — Intégration du Moteur Headless `dracoconv` dans PolyVault 3D
- Importer le cœur Python pur de `dracoconv` (`convert`, `batch`, `estimate`, `quality` — **zéro dépendance `PySide6`** côté serveur HTTP) dans PolyVault 3D :
  - `POST /api/draco/estimate` : calcule le gain projeté en Go et l'écart théorique en `mm` sur la sélection ou tout un disque NAS.
  - `POST /api/draco/compress` : lance la compression par lots atomique (`keep_topology`, mode Conserver / Miroir / Corbeille sécurisée) avec suivi temps réel et **mise à jour automatique sur place de SQLite** (`.stl` → `.drc` en conservant favoris, notes, tags et collections).
  - **Contrôle visuel avant/après** : réutilisation directe de la **Comparaison 3D côte-à-côte (`#compare-modal`)** de PolyVault v2.0 pour inspecter un `.stl` original face à son `.drc` compressé.

### Phase 3 — Suite Unifiée & Partage de Parseurs
- Partager les parseurs **`.3mf` Bambu Studio / OrcaSlicer** et **`.step` OpenCASCADE** de PolyVault 3D avec `DracoConv`.
- Conserver `dracoconv` CLI et les menus contextuels Windows Explorateur (*« Convertir en .drc »*, *« Ouvrir dans PolyVault 3D »*, *« Ouvrir dans le trancheur »*) dans un installateur unifié léger.
