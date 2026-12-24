[🇬🇧 English](ROADMAP.md) | 🇫🇷 **Français**

# PolyVault 3D — Feuille de route

## v1.1 / v2.0 — Intégration des scripts CAO paramétriques & Rendu du vrai modèle 3D

### 1. Scripts paramétriques OpenCASCADE (`OCP`, `CadQuery`, `Build123d`)
- **Détection automatique** : repérer les scripts Python CAO utilisant `OCP`, `cadquery` ou `build123d` lors du scan multi-disques.
- **Visualisation des opérations** : analyser la structure du script et ses paramètres exposés pour afficher immédiatement *ce que fait le script* (extrusions, congés, opérations booléennes, perçages).
- **Rendu du vrai modèle 3D (objectif prioritaire)** : exécuter le script dans un worker isolé et sécurisé (sandbox + timeout) afin d'évaluer le `TopoDS_Shape` résultant, le tesseller via OpenCASCADE et afficher le **vrai modèle 3D interactif** dans le Studio WebGL2 (avec miniature studio, volume/dimensions exacts et plan de coupe X/Y/Z).

### 2. Évaluation 3D en direct des scripts OpenSCAD (`.scad`)
- Faire évoluer la prise en charge `.scad` (actuellement extraction des paramètres/modules) vers la **génération du vrai maillage 3D** via la CLI `openscad` ou un évaluateur CSG `manifold3d`.
- Curseurs interactifs dans l'inspecteur du Studio 3D pour ajuster les paramètres et régénérer le modèle en direct.
