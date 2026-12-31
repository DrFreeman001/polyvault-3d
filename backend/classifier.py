"""Multi-signal bilingual (FR/EN) automatic theme, project & auto-tag classifier."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.parsers import ParsedModel


@dataclass(frozen=True)
class ThemeDef:
    slug: str
    label_fr: str
    label_en: str
    icon: str
    color: str
    keywords: tuple[str, ...]
    bonus_families: tuple[str, ...] = ()


BUILTIN_THEMES: list[ThemeDef] = [
    ThemeDef(
        slug="mecanique-cao",
        label_fr="Mécanique & Ingénierie CAO",
        label_en="Mechanical & CAD Engineering",
        icon="cog",
        color="#d97706",
        keywords=(
            "engrenage", "gear", "bearing", "roulement", "bracket", "equerre", "support",
            "mount", "vis", "bolt", "nut", "ecrou", "screw", "shaft", "axe", "hinge",
            "charniere", "flange", "bride", "housing", "carter", "reducteur", "pince",
            "robot", "robotique", "bras", "servo", "nema", "nema17", "stepper", "moteur",
            "motor", "extrusion", "voron", "prusa", "cnc", "poulie", "pulley", "bushing",
            "piston", "valve", "gearbox", "coupler", "accouplement", "chassis_mec", "cad",
        ),
        bonus_families=("cad_brep",),
    ),
    ThemeDef(
        slug="maison-atelier",
        label_fr="Maison, Rangement & Atelier",
        label_en="Home, Storage & Workshop",
        icon="home",
        color="#059669",
        keywords=(
            "gridfinity", "skadis", "ikea", "organizer", "organiseur", "rangement",
            "boite", "box", "tiroir", "drawer", "crochet", "hook", "etagere", "shelf",
            "vase", "lampe", "lamp", "pot", "atelier", "outil", "tool", "stand",
            "holder", "tray", "plateau", "clip", "coaster", "visserie", "bocal", "cuisine",
            "cable", "bureau", "desk", "bin",
        ),
    ),
    ThemeDef(
        slug="figurines-cosplay",
        label_fr="Figurines, Personnages & Cosplay",
        label_en="Figurines, Characters & Cosplay",
        icon="sparkles",
        color="#9333ea",
        keywords=(
            "figurine", "miniature", "buste", "bust", "dragon", "statue", "character",
            "personnage", "warrior", "guerrier", "monster", "monstre", "cosplay",
            "casque", "helmet", "mask", "masque", "armor", "armure", "dnd", "wargame",
            "sculpt", "gardien", "cristal", "socle", "runique", "fantaisie", "fantasy",
            "hero", "anime", "elf", "orc", "knight", "chevalier",
        ),
    ),
    ThemeDef(
        slug="vehicules-drones",
        label_fr="Véhicules, Drones & Aéromodélisme",
        label_en="Vehicles, Drones & RC",
        icon="plane",
        color="#0284c7",
        keywords=(
            "drone", "fpv", "quad", "quadcopter", "chassis", "frame", "helice",
            "propeller", "avion", "plane", "wing", "aile", "voiture", "car", "wheel",
            "roue", "tire", "pneu", "bateau", "boat", "train", "fuselage", "rc",
            "cockpit", "aileron", "spoiler", "moto", "bike", "velo",
        ),
    ),
    ThemeDef(
        slug="electronique-iot",
        label_fr="Électronique, IoT & Informatique",
        label_en="Electronics, IoT & Computing",
        icon="cpu",
        color="#0891b2",
        keywords=(
            "esp32", "arduino", "raspberry", "rpi", "pcb", "boitier", "enclosure",
            "clavier", "keyboard", "keycap", "ventilateur", "fan", "usb", "hdmi",
            "capteur", "sensor", "led", "batterie", "battery", "server", "serveur",
            "rack", "gpu", "oled", "iot", "meteo", "station", "switch", "routeur",
        ),
    ),
    ThemeDef(
        slug="architecture-decors",
        label_fr="Architecture, Décors & Maquettes",
        label_en="Architecture, Scenery & Scale Models",
        icon="building",
        color="#ca8a04",
        keywords=(
            "architecture", "maison", "house", "batiment", "building", "decor",
            "terrain", "dungeon", "donjon", "ruine", "meuble", "furniture", "diorama",
            "maquette", "pont", "bridge", "tour", "tower", "arbre", "tree", "pavillon",
            "arche", "facade", "colonne", "chateau", "castle", "ville", "city",
        ),
    ),
    ThemeDef(
        slug="jeux-jouets",
        label_fr="Jeux, Jouets & Modèles Articulés",
        label_en="Games, Toys & Articulated Models",
        icon="gamepad",
        color="#db2777",
        keywords=(
            "fidget", "articulated", "articule", "flexi", "puzzle", "jouet", "toy",
            "jeu", "game", "dice", "de", "chess", "echecs", "arcade", "retro",
            "voxel", "spaceship", "vaisseau", "spinner", "lego", "figurine_jeu",
        ),
    ),
    ThemeDef(
        slug="scans-science",
        label_fr="Scans 3D, Science & Médical",
        label_en="3D Scans, Science & Medical",
        icon="scan",
        color="#0d9488",
        keywords=(
            "scan", "lidar", "photogrammetry", "photogrammetrie", "archeologie",
            "amphore", "artefact", "crane", "skull", "anatomie", "bone", "os",
            "molecule", "lab", "optique", "microscope", "medical", "dentaire",
            "prothese", "fossile", "nuage",
        ),
        bonus_families=("point_cloud",),
    ),
    ThemeDef(
        slug="divers",
        label_fr="À classer / Divers",
        label_en="Uncategorized / Misc",
        icon="layers",
        color="#64748b",
        keywords=(),
    ),
]

THEME_MAP: dict[str, ThemeDef] = {t.label_fr: t for t in BUILTIN_THEMES}
THEME_COLORS: dict[str, str] = {t.label_fr: t.color for t in BUILTIN_THEMES}

GENERIC_BUCKET_DIRS: frozenset[str] = frozenset({
    "stl", "stls", "step", "steps", "stp", "cad", "cao", "3mf", "gcode", "gcodes",
    "obj", "fbx", "glb", "gltf", "drc", "draco", "files", "fichiers", "models",
    "modeles", "meshes", "maillages", "exports", "export", "parts", "pieces",
    "source", "sources", "print", "prints", "impression", "assets", "sculpts",
    "sculpt", "textures", "renders", "v1", "v2", "v3", "final", "backup", "backups",
})

GENERIC_OS_DIRS: frozenset[str] = frozenset({
    "users", "utilisateurs", "admin", "public", "downloads", "telechargements",
    "desktop", "bureau", "documents", "3d objects", "objets 3d", "onedrive",
    "dropbox", "google drive", "scratch", "demo_models", "polyvault-3d", "temp", "tmp",
})


@dataclass
class ClassificationResult:
    theme: str
    theme_color: str
    project_name: str
    project_root: str
    auto_tags: list[str]
    confidence: float


def _normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    ascii_only = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return ascii_only.lower()


def _humanize_name(raw: str) -> str:
    cleaned = re.sub(r"[_\-]+", " ", raw).strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned or "Fichiers indépendants"


def detect_project(file_path: Path, scan_root: Path | None = None) -> tuple[str, str]:
    """Detect the human project folder name and root path, skipping asset buckets & OS dirs."""
    parent = file_path.parent
    stop_at = scan_root.resolve() if scan_root is not None else None

    cur = parent
    while True:
        name = cur.name
        if not name or cur == cur.parent:
            break
        if stop_at is not None and cur.resolve() == stop_at:
            break
        norm = _normalize_text(name)
        if norm in GENERIC_BUCKET_DIRS:
            cur = cur.parent
            continue
        if norm in GENERIC_OS_DIRS:
            # File sits loose inside Downloads / Desktop / demo_models -> cluster by filename stem
            stem = _normalize_text(file_path.stem)
            tokens = [t for t in re.split(r"[_\-\s]+", stem) if t and not re.fullmatch(r"v\d+|\d+", t)]
            if len(tokens) >= 2:
                return _humanize_name(" ".join(tokens[:2])).title(), str(parent)
            return "Fichiers indépendants", str(parent)
        return _humanize_name(name), str(cur)

    return "Fichiers indépendants", str(parent)


def _generate_auto_tags(parsed: ParsedModel) -> list[str]:
    tags: list[str] = []
    ext = parsed.ext.lower()
    if ext == ".drc":
        tags.append("Draco")
    if ext in (".step", ".stp", ".iges", ".igs", ".brep", ".brp", ".fcstd"):
        tags.append("CAO B-Rep")
    if ext in (".stl", ".3mf", ".amf"):
        tags.append("Impression 3D")
    if ext in (".gcode", ".gco", ".bgcode"):
        tags.append("G-Code Tranché")
        if parsed.extra_meta.get("filament_type"):
            tags.append(str(parsed.extra_meta["filament_type"])[:24])
    if ext == ".vox":
        tags.append("Voxel")
    if ext == ".scad":
        tags.append("Paramétrique")
    if parsed.is_point_cloud:
        tags.append("Nuage de Points")
    if parsed.is_watertight and parsed.face_count > 0:
        tags.append("Étanche")
    if parsed.body_count > 1:
        tags.append("Multi-Corps")
    if parsed.face_count >= 100_000:
        tags.append("Haute Densité")
    if max(parsed.dim_x, parsed.dim_y, parsed.dim_z) >= 250.0:
        tags.append("Grand Format")
    return list(dict.fromkeys(tags))


def classify_model(
    file_path: Path,
    parsed: ParsedModel,
    custom_rules: list[dict[str, Any]] | None = None,
    scan_root: Path | None = None,
) -> ClassificationResult:
    """Classify a 3D model into a French theme, smart project and auto-tags."""
    project_name, project_root = detect_project(file_path, scan_root=scan_root)
    auto_tags = _generate_auto_tags(parsed)

    # Combine filename, parent folders, and internal metadata for matching
    rel_parts = " ".join(file_path.parts[-5:])
    extra_tokens = " ".join(str(v) for v in parsed.extra_meta.values())
    norm_full = _normalize_text(f"{rel_parts} {extra_tokens}")
    norm_filename = _normalize_text(file_path.stem)
    tokens = set(re.findall(r"[a-z0-9]+", norm_full))
    fn_tokens = set(re.findall(r"[a-z0-9]+", norm_filename))

    # 1. Custom user rules take top priority
    if custom_rules:
        ordered = sorted(custom_rules, key=lambda r: int(r.get("priority", 0)), reverse=True)
        for rule in ordered:
            ptype = str(rule.get("pattern_type", "keyword")).lower()
            pat = _normalize_text(str(rule.get("pattern", "")).strip())
            target = str(rule.get("target_theme", "")).strip()
            if not pat or not target:
                continue
            matched = False
            if ptype == "keyword" and (pat in norm_full or pat in tokens):
                matched = True
            elif ptype == "folder" and pat in _normalize_text(str(file_path.parent)):
                matched = True
            elif ptype == "ext" and parsed.ext.lower() == (pat if pat.startswith(".") else f".{pat}"):
                matched = True
            if matched:
                tdef = THEME_MAP.get(target)
                return ClassificationResult(
                    theme=target,
                    theme_color=tdef.color if tdef else "#6366f1",
                    project_name=project_name,
                    project_root=project_root,
                    auto_tags=auto_tags,
                    confidence=1.0,
                )

    # 2. Multi-signal bilingual scoring across built-in themes
    best_theme = BUILTIN_THEMES[-1]  # À classer / Divers
    best_score = 0.0

    for tdef in BUILTIN_THEMES[:-1]:
        score = 0.0
        for kw in tdef.keywords:
            if kw in fn_tokens:
                score += 4.0
            elif kw in tokens:
                score += 2.5
            elif len(kw) >= 4 and kw in norm_full:
                score += 1.5
        if parsed.family in tdef.bonus_families:
            score += 1.8
        if score > best_score:
            best_score = score
            best_theme = tdef

    if best_score < 1.5:
        best_theme = BUILTIN_THEMES[-1]
        confidence = 0.2
    else:
        confidence = min(1.0, round(best_score / 8.0, 2))

    return ClassificationResult(
        theme=best_theme.label_fr,
        theme_color=best_theme.color,
        project_name=project_name,
        project_root=project_root,
        auto_tags=auto_tags,
        confidence=confidence,
    )
