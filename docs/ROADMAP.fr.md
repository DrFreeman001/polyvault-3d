[🇬🇧 English](ROADMAP.md) | 🇫🇷 **Français**

# PolyVault 3D — Feuille de route

## v2.0 — Publiée (Terminée)

### T1 — Intégration des scripts CAO paramétriques & Rendu 3D réel
- [x] **Scripts paramétriques OpenCASCADE (`.pycad`, `*.cad.py`, `*.ocp.py`)** : évaluation en sandbox isolée de `OCP`, `CadQuery` et `Build123d` avec tessellation B-Rep réelle, édition de paramètres en direct et export `.step`/`.stl`.
- [x] **Évaluation 3D en direct OpenSCAD (`.scad`)** : rendu géométrique 3D réel et curseurs interactifs dans le Studio WebGL2.

### T2 — Archives sans extraction & Métadonnées `.3mf` Slicer
- [x] **Indexation `.zip` sans extraction** : indexation et aperçu des modèles 3D dans les archives `.zip` (`archive.zip::part.stl`) sans décompression sur disque.
- [x] **`.3mf` Bambu Studio / OrcaSlicer / PrusaSlicer** : extraction des métadonnées multi-plateaux et couleurs de filaments AMS.

### T3 — Moteur parallèle, Recherche instantanée & Déduplication géométrique
- [x] **Parsing & miniatures 3D multi-cœurs en parallèle** : traitement concurrent des géométries et miniatures studio.
- [x] **Recherche instantanée SQLite `FTS5`** : recherche plein texte instantanée sur les noms, tags, projets et métadonnées.
- [x] **Détection de quasi-doublons géométriques 3D invariants par rotation** : comparaison géométrique multi-formats.

### T4 — Surveillance en direct, NAS hors-ligne & Réassociation automatique
- [x] **Surveillance de dossiers en arrière-plan** : mise à jour incrémentale automatique lors des ajouts, modifications ou suppressions.
- [x] **Préservation NAS hors-ligne & Réassociation** : badge `Offline NAS` lors de la déconnexion réseau et réassociation automatique des fichiers déplacés via `BLAKE2b-256`.

### T5 — Passerelle Slicer/CAO & Convertisseur universel
- [x] **Passerelle Slicer/CAO en 1 clic** : ouverture directe dans Bambu Studio, OrcaSlicer, PrusaSlicer, Cura, FreeCAD, Blender et OpenSCAD.
- [x] **Convertisseur 3D universel intégré** : conversion entre `STL`, `3MF`, `GLB`, `OBJ`, `PLY` et `STEP`.

### U1–U5 — Studio WebGL2 Pro & Ergonomie
- [x] **U1** : Cage de volume d'impression 1:1 (X1C, H2D/X2D, Voron 350, RatRig 500), mise à plat sur face cliquée (*Lay-Flat*) et pied à coulisse 3D point-à-point (`mm`).
- [x] **U2** : Galerie à défilement infini, fil d'Ariane arborescent et survol 4 angles.
- [x] **U3** : Arbre d'assemblage multi-corps et curseur de vue éclatée (*Exploded View*).
- [x] **U4** : Comparaison 3D côte à côte synchronisée et superposition Fantôme A/B.
- [x] **U5** : Vues intelligentes, sélection multiple `Shift+Click`, glisser-déposer et palette de commandes `Ctrl+P`.
