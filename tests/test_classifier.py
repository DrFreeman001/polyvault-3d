"""TDD tests for backend.classifier automatic theme, project & tag engine."""

from __future__ import annotations

from pathlib import Path

from backend.classifier import BUILTIN_THEMES, classify_model, detect_project
from backend.parsers import ParsedModel


def test_builtin_themes_and_smart_project_detection() -> None:
    assert len(BUILTIN_THEMES) >= 9

    # Skips generic asset buckets ('exports', 'stl') to promote real project folder
    proj_name, proj_root = detect_project(
        Path("D:/Projets_CAO/Bras_Robot_6Axes/exports/stl/engrenage_nema17.stl")
    )
    assert proj_name == "Bras Robot 6Axes"
    assert proj_root.endswith("Bras_Robot_6Axes")

    # Never uses generic OS folder 'Downloads' as project name
    proj_dl, _ = detect_project(Path("C:/Users/Maker/Downloads/buste_dragon_sculpt.drc"))
    assert proj_dl.lower() != "downloads"
    assert "buste" in proj_dl.lower() or "dragon" in proj_dl.lower() or "indépendants" in proj_dl.lower()


def test_theme_classification_bilingual_and_custom_rules() -> None:
    cad_parsed = ParsedModel(ext=".step", family="cad_brep", can_render_3d=True, body_count=3, is_watertight=True)
    res_cad = classify_model(
        Path("D:/Projets_CAO/Bras_Robot_6Axes/cad/engrenage_nema17.step"),
        cad_parsed,
    )
    assert res_cad.theme == "Mécanique & Ingénierie CAO"
    assert "CAO B-Rep" in res_cad.auto_tags
    assert "Multi-Corps" in res_cad.auto_tags

    drc_parsed = ParsedModel(ext=".drc", family="compression_web", can_render_3d=True, face_count=150000)
    res_fig = classify_model(
        Path("C:/Users/Maker/Downloads/buste_dragon_sculpt.drc"),
        drc_parsed,
    )
    assert res_fig.theme == "Figurines, Personnages & Cosplay"
    assert "Draco" in res_fig.auto_tags
    assert "Haute Densité" in res_fig.auto_tags

    # Custom user rule overrides built-in keyword scoring
    custom_rules = [
        {
            "pattern_type": "keyword",
            "pattern": "nema17",
            "target_theme": "Électronique, IoT & Informatique",
            "priority": 100,
        }
    ]
    res_override = classify_model(
        Path("D:/Projets_CAO/Bras_Robot_6Axes/cad/engrenage_nema17.step"),
        cad_parsed,
        custom_rules=custom_rules,
    )
    assert res_override.theme == "Électronique, IoT & Informatique"
