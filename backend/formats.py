"""Registry of 3D file formats (EN/FR) and Windows false-positive validation guards."""

from __future__ import annotations

import struct
from dataclasses import asdict, dataclass
from pathlib import Path


@dataclass(frozen=True)
class FormatSpec:
    ext: str
    label: str
    family: str
    family_label_fr: str
    family_label_en: str
    can_parse_3d: bool
    badge_color: str
    description_fr: str
    description_en: str

    def to_dict(self) -> dict:
        return asdict(self)


FAMILY_LABELS_FR: dict[str, str] = {
    "compression_web": "Compression & Web 3D",
    "maker_mesh": "Impression 3D & Maillages",
    "cad_brep": "CAO & Ingénierie Mécanique",
    "dcc_game": "Création 3D, Jeux & Voxels",
    "point_cloud": "Scans 3D & Nuages de Points",
    "radiology_dicom": "Radiologie Médicale & CBCT Dentaire",
}

FAMILY_LABELS_EN: dict[str, str] = {
    "compression_web": "Compression & Web 3D",
    "maker_mesh": "3D Printing & Meshes",
    "cad_brep": "CAD & Mechanical Engineering",
    "dcc_game": "3D Creation, Games & Voxels",
    "point_cloud": "3D Scans & Point Clouds",
    "radiology_dicom": "Medical Radiology & Dental CBCT",
}


def _spec(ext: str, label: str, family: str, can_parse: bool, color: str, desc_fr: str, desc_en: str) -> FormatSpec:
    return FormatSpec(
        ext=ext,
        label=label,
        family=family,
        family_label_fr=FAMILY_LABELS_FR[family],
        family_label_en=FAMILY_LABELS_EN[family],
        can_parse_3d=can_parse,
        badge_color=color,
        description_fr=desc_fr,
        description_en=desc_en,
    )


_SPECS: list[FormatSpec] = [
    # Compression & Web 3D
    _spec(".drc", "DRC", "compression_web", True, "#10b981", "Google Draco (maillage ou nuage compressé)", "Google Draco compressed mesh or point cloud"),
    _spec(".glb", "GLB", "compression_web", True, "#ec4899", "glTF 2.0 binaire (avec support Draco)", "glTF 2.0 binary (with Draco support)"),
    _spec(".gltf", "GLTF", "compression_web", True, "#f472b6", "glTF 2.0 JSON", "glTF 2.0 JSON"),
    _spec(".usdz", "USDZ", "compression_web", True, "#6366f1", "Universal Scene Description (archive)", "Universal Scene Description archive"),
    _spec(".usda", "USDA", "compression_web", True, "#818cf8", "Universal Scene Description (ASCII)", "Universal Scene Description (ASCII)"),
    _spec(".usdc", "USDC", "compression_web", False, "#6366f1", "Universal Scene Description (binaire)", "Universal Scene Description (binary)"),
    _spec(".usd", "USD", "compression_web", False, "#6366f1", "Universal Scene Description", "Universal Scene Description"),
    _spec(".wrl", "WRL", "compression_web", True, "#14b8a6", "VRML 2.0", "VRML 2.0"),
    _spec(".x3d", "X3D", "compression_web", True, "#2dd4bf", "Extensible 3D XML", "Extensible 3D XML"),
    # 3D Printing & Meshes
    _spec(".stl", "STL", "maker_mesh", True, "#38bdf8", "Stereolithography (binaire & ASCII)", "Stereolithography (binary & ASCII)"),
    _spec(".3mf", "3MF", "maker_mesh", True, "#a855f7", "3D Manufacturing Format (multi-corps & couleurs)", "3D Manufacturing Format (multi-body & colors)"),
    _spec(".amf", "AMF", "maker_mesh", True, "#c084fc", "Additive Manufacturing File", "Additive Manufacturing File"),
    _spec(".gcode", "GCODE", "maker_mesh", True, "#f97316", "Parcours d'impression 3D G-Code", "3D Printing G-Code toolpath"),
    _spec(".bgcode", "BGCODE", "maker_mesh", False, "#fb923c", "Prusa Binary G-Code", "Prusa Binary G-Code"),
    _spec(".gco", "GCO", "maker_mesh", True, "#f97316", "Parcours d'impression 3D G-Code", "3D Printing G-Code toolpath"),
    # CAD & Mechanical Engineering
    _spec(".step", "STEP", "cad_brep", True, "#f59e0b", "ISO 10303 STEP CAO B-Rep", "ISO 10303 STEP CAD B-Rep"),
    _spec(".stp", "STP", "cad_brep", True, "#f59e0b", "ISO 10303 STEP CAO B-Rep", "ISO 10303 STEP CAD B-Rep"),
    _spec(".iges", "IGES", "cad_brep", True, "#eab308", "IGES CAO B-Rep / Surfaces", "IGES CAD B-Rep / Surfaces"),
    _spec(".igs", "IGS", "cad_brep", True, "#eab308", "IGES CAO B-Rep / Surfaces", "IGES CAD B-Rep / Surfaces"),
    _spec(".brep", "BREP", "cad_brep", True, "#d97706", "OpenCASCADE B-Rep natif", "Native OpenCASCADE B-Rep"),
    _spec(".brp", "BRP", "cad_brep", True, "#d97706", "OpenCASCADE B-Rep natif", "Native OpenCASCADE B-Rep"),
    _spec(".fcstd", "FCSTD", "cad_brep", True, "#ef4444", "Projet FreeCAD (B-Rep + miniature)", "FreeCAD project (B-Rep + thumbnail)"),
    _spec(".scad", "SCAD", "cad_brep", True, "#facc15", "Script paramétrique OpenSCAD", "Parametric OpenSCAD script"),
    _spec(".pycad", "PYCAD", "cad_brep", True, "#f59e0b", "Script Python CAO OpenCASCADE", "OpenCASCADE Python CAD script"),
    _spec(".sldprt", "SLDPRT", "cad_brep", False, "#dc2626", "Pièce SolidWorks", "SolidWorks part"),
    _spec(".sldasm", "SLDASM", "cad_brep", False, "#b91c1c", "Assemblage SolidWorks", "SolidWorks assembly"),
    _spec(".ipt", "IPT", "cad_brep", False, "#ea580c", "Pièce Autodesk Inventor", "Autodesk Inventor part"),
    _spec(".iam", "IAM", "cad_brep", False, "#c2410c", "Assemblage Autodesk Inventor", "Autodesk Inventor assembly"),
    _spec(".f3d", "F3D", "cad_brep", False, "#f97316", "Archive Autodesk Fusion 360", "Autodesk Fusion 360 archive"),
    _spec(".3dm", "3DM", "cad_brep", False, "#64748b", "Rhinoceros 3D", "Rhinoceros 3D model"),
    _spec(".catpart", "CATPART", "cad_brep", False, "#2563eb", "Pièce CATIA", "CATIA part"),
    _spec(".catproduct", "CATPROD", "cad_brep", False, "#1d4ed8", "Assemblage CATIA", "CATIA assembly"),
    _spec(".prt", "PRT", "cad_brep", False, "#0284c7", "Pièce CAO Creo / Siemens NX", "Creo / Siemens NX CAD part"),
    _spec(".asm", "ASM", "cad_brep", False, "#0369a1", "Assemblage CAO Creo / NX", "Creo / Siemens NX CAD assembly"),
    _spec(".skp", "SKP", "cad_brep", False, "#0ea5e9", "Modèle SketchUp", "SketchUp model"),
    # 3D Creation, Games & Voxels
    _spec(".obj", "OBJ", "dcc_game", True, "#22d3ee", "Wavefront OBJ (+ matériaux MTL)", "Wavefront OBJ (+ MTL materials)"),
    _spec(".ply", "PLY", "dcc_game", True, "#34d399", "Polygon File Format (maillage & couleurs)", "Polygon File Format (mesh & colors)"),
    _spec(".fbx", "FBX", "dcc_game", True, "#06b6d4", "Autodesk FBX (ASCII & binaire)", "Autodesk FBX (ASCII & binary)"),
    _spec(".dae", "DAE", "dcc_game", True, "#0ea5e9", "COLLADA 3D", "COLLADA 3D"),
    _spec(".off", "OFF", "dcc_game", True, "#94a3b8", "Object File Format", "Object File Format"),
    _spec(".3ds", "3DS", "dcc_game", False, "#64748b", "Autodesk 3D Studio", "Autodesk 3D Studio"),
    _spec(".vox", "VOX", "dcc_game", True, "#84cc16", "MagicaVoxel 3D coloré", "Colored MagicaVoxel 3D"),
    _spec(".blend", "BLEND", "dcc_game", False, "#fb923c", "Scène Blender (avec miniature intégrée)", "Blender scene (with embedded thumbnail)"),
    _spec(".c4d", "C4D", "dcc_game", False, "#3b82f6", "Cinema 4D", "Cinema 4D scene"),
    _spec(".max", "MAX", "dcc_game", False, "#0891b2", "Autodesk 3ds Max", "Autodesk 3ds Max scene"),
    _spec(".ma", "MA", "dcc_game", False, "#0d9488", "Autodesk Maya ASCII", "Autodesk Maya ASCII"),
    _spec(".mb", "MB", "dcc_game", False, "#0f766e", "Autodesk Maya Binary", "Autodesk Maya Binary"),
    _spec(".zpr", "ZPR", "dcc_game", False, "#e11d48", "Projet ZBrush", "ZBrush project"),
    # 3D Scans & Point Clouds
    _spec(".xyz", "XYZ", "point_cloud", True, "#2dd4bf", "Nuage de points 3D XYZ", "3D XYZ point cloud"),
    _spec(".pts", "PTS", "point_cloud", True, "#14b8a6", "Nuage de points 3D PTS", "3D PTS point cloud"),
    _spec(".pcd", "PCD", "point_cloud", True, "#0d9488", "Point Cloud Data (PCL)", "Point Cloud Data (PCL)"),
    # Medical Radiology & Dental CBCT DICOM / NIfTI / NRRD
    _spec(".dcm", "DICOM", "radiology_dicom", True, "#06b6d4", "Volume DICOM 3D / Coupes MPR CBCT & CT", "DICOM 3D Volume / CBCT & CT MPR Slices"),
    _spec(".dicom", "DICOM", "radiology_dicom", True, "#06b6d4", "Volume DICOM 3D / Coupes MPR CBCT & CT", "DICOM 3D Volume / CBCT & CT MPR Slices"),
    _spec(".pano", "PANO", "radiology_dicom", True, "#0ea5e9", "Radiographie Panoramique Dentaire DICOM", "Dental Panoramic DICOM Radiograph"),
    _spec(".rvg", "RVG", "radiology_dicom", True, "#38bdf8", "Radiographie Intra-Orale DICOM RVG", "Intra-Oral RVG DICOM Radiograph"),
    _spec(".nii", "NIFTI", "radiology_dicom", True, "#14b8a6", "Volume 3D NIfTI-1 (Neuro-imagerie, IRM, CT, Segmentations)", "NIfTI-1 3D Volume (Neuroimaging, MRI, CT, Segmentations)"),
    _spec(".nii.gz", "NIFTI.GZ", "radiology_dicom", True, "#0d9488", "Volume 3D NIfTI-1 compressé GZip (IRM, CT, Segmentations)", "GZip-Compressed NIfTI-1 3D Volume (MRI, CT, Segmentations)"),
    _spec(".nrrd", "NRRD", "radiology_dicom", True, "#0284c7", "Volume 3D NRRD (3D Slicer, CT/CBCT, Segmentations)", "NRRD 3D Volume (3D Slicer, CT/CBCT, Segmentations)"),
]

FORMAT_REGISTRY: dict[str, FormatSpec] = {spec.ext: spec for spec in _SPECS}
SUPPORTED_EXTENSIONS: frozenset[str] = frozenset(FORMAT_REGISTRY.keys())
_PYCAD_COMPOUND_SUFFIXES: tuple[str, ...] = (".cad.py", ".ocp.py", ".cq.py", ".b123d.py")


def resolve_3d_extension(filename: str) -> str:
    """Resolve canonical 3D extension (including compound *.cad.py / *.ocp.py -> '.pycad' and *.nii.gz)."""
    low = str(filename or "").strip().lower()
    if not low:
        return ""
    if low.endswith(_PYCAD_COMPOUND_SUFFIXES):
        return ".pycad"
    if low.endswith(".nii.gz"):
        return ".nii.gz"
    ext = Path(low).suffix.lower()
    return ext if ext in SUPPORTED_EXTENSIONS else ""


def get_format_spec(ext: str) -> FormatSpec | None:
    return FORMAT_REGISTRY.get(ext.lower())


def list_formats_grouped() -> list[dict]:
    groups: dict[str, list[dict]] = {k: [] for k in FAMILY_LABELS_FR}
    for spec in _SPECS:
        groups[spec.family].append(spec.to_dict())
    return [
        {
            "family": family,
            "label_fr": FAMILY_LABELS_FR[family],
            "label_en": FAMILY_LABELS_EN[family],
            "formats": items,
        }
        for family, items in groups.items()
    ]


def _is_valid_wavefront_obj(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(65536)
    except OSError:
        return False
    if not head or b"\x00" in head:
        return False
    # Reject MSVC COFF (.obj), ELF, ar archives
    if head[:2] in (b"\x4c\x01", b"\x64\x86", b"\x64\xaa"):
        return False
    if head.startswith((b"\x7fELF", b"!<arch>", b"\x00\x00\xff\xff")):
        return False
    text = head.decode("utf-8", errors="ignore")
    has_vertex = False
    has_other = False
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("v "):
            has_vertex = True
        elif line.startswith(("f ", "vn ", "vt ", "l ", "p ", "o ", "g ", "mtllib ", "usemtl ")):
            has_other = True
        if has_vertex and has_other:
            return True
    return has_vertex


def _is_valid_stl(path: Path, size: int) -> bool:
    if size < 15:
        return False
    try:
        with path.open("rb") as fh:
            # Read compact 84 bytes first (single SMB2 packet on NAS shares)
            head84 = fh.read(84)
            if len(head84) < 15:
                return False
            # Reject Windows Certificate Trust List (.stl) ASN.1 DER (0x30 0x82 ...)
            if head84[:2] == b"\x30\x82":
                return False
            # Check Binary STL exact size equation: 84 + tri_count * 50 == size
            if size >= 84 and len(head84) >= 84:
                tri_count = struct.unpack("<I", head84[80:84])[0]
                if tri_count >= 1 and abs((84 + tri_count * 50) - size) <= 2:
                    return True
            head = head84 + fh.read(4012)
    except OSError:
        return False
    # Check ASCII STL
    lower_head = head.lower()
    if b"solid" in lower_head[:256] and (b"facet" in lower_head or b"endsolid" in lower_head):
        return True
    return False


def _is_valid_gcode(path: Path) -> bool:
    try:
        with path.open("rb") as fh:
            head = fh.read(4096)
    except OSError:
        return False
    if not head or b"\x00" in head[:256]:
        return False
    text = head.decode("utf-8", errors="ignore")
    markers = ("G0 ", "G1 ", "G28", "G90", "G92", "M104", "M109", "M140", ";FLAVOR", "; generated by", "; thumbnail")
    return any(m in text for m in markers)


def is_valid_3d_file(path: Path) -> bool:
    """Validate that a candidate file is a genuine 3D file and not a Windows collision."""
    name = path.name
    if not name or name.startswith("._"):
        return False
    ext = resolve_3d_extension(name)
    if not ext or ext not in FORMAT_REGISTRY:
        return False
    try:
        st = path.stat()
    except OSError:
        return False
    if st.st_size <= 0:
        return False

    if ext == ".obj":
        return _is_valid_wavefront_obj(path)
    if ext == ".stl":
        return _is_valid_stl(path, st.st_size)
    if ext in (".gco", ".gcode"):
        return _is_valid_gcode(path)
    return True
