"""TDD tests for EN/FR i18n parity, backend English metadata, and open-source repo hygiene."""

from __future__ import annotations

import re
from pathlib import Path

from backend.classifier import BUILTIN_THEMES
from backend.formats import FORMAT_REGISTRY, list_formats_grouped

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _extract_js_block_keys(source: str, lang_key: str) -> dict[str, str]:
    pattern = re.compile(rf"\b{lang_key}:\s*\{{(.*?)\n  \}},", re.S)
    m = pattern.search(source)
    assert m is not None, f"Could not find translation block '{lang_key}:' in i18n.js"
    entries: dict[str, str] = {}
    for km in re.finditer(r"^\s*([a-z0-9_]+):\s*\"((?:[^\"\\]|\\.)*)\",?$", m.group(1), re.M):
        entries[km.group(1)] = km.group(2)
    return entries


def test_frontend_i18n_en_fr_key_parity() -> None:
    i18n_src = (PROJECT_ROOT / "frontend" / "js" / "i18n.js").read_text(encoding="utf-8")
    fr_keys = _extract_js_block_keys(i18n_src, "fr")
    en_keys = _extract_js_block_keys(i18n_src, "en")

    assert len(fr_keys) >= 120
    assert set(fr_keys.keys()) == set(en_keys.keys()), (
        f"Key mismatch EN vs FR: only_fr={set(fr_keys) - set(en_keys)}, only_en={set(en_keys) - set(fr_keys)}"
    )
    for k, v in en_keys.items():
        assert v.strip(), f"Empty English translation for key '{k}'"
    for k, v in fr_keys.items():
        assert v.strip(), f"Empty French translation for key '{k}'"


def test_backend_bilingual_formats_and_themes() -> None:
    for ext, spec in FORMAT_REGISTRY.items():
        assert spec.family_label_en.strip(), f"Missing family_label_en for {ext}"
        assert spec.description_en.strip(), f"Missing description_en for {ext}"
    for group in list_formats_grouped():
        assert group["label_en"].strip()
        assert group["label_fr"].strip()
    for theme in BUILTIN_THEMES:
        assert theme.label_en.strip(), f"Missing label_en for {theme.slug}"


def test_open_source_files_and_no_private_paths() -> None:
    required_oss = [
        "LICENSE",
        "THIRD_PARTY_NOTICES.md",
        "README.md",
        "README.fr.md",
        "docs/ROADMAP.md",
        "docs/ROADMAP.fr.md",
        "docs/RADIOLOGY_DICOM_STUDY.md",
        "docs/RADIOLOGY_DICOM_STUDY.fr.md",
        "CONTRIBUTING.md",
        "AGENTS.md",
        "requirements.txt",
        "Launch_PolyVault_3D.bat",
        "Lancer_PolyVault_3D.bat",
        ".github/workflows/ci.yml",
    ]
    for rel in required_oss:
        fp = PROJECT_ROOT / rel
        assert fp.is_file() and fp.stat().st_size > 20, f"Missing or empty OSS file: {rel}"

    license_text = (PROJECT_ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text

    # Ensure zero leaked local conversation or .gemini paths in tracked source files
    forbidden = ("66742d0b", ".gemini")
    for folder in ("backend", "frontend/js", "frontend/styles", "tools", "tests"):
        for fp in (PROJECT_ROOT / folder).rglob("*"):
            if not fp.is_file() or fp.name == "test_i18n_and_oss.py" or "__pycache__" in fp.parts or fp.suffix == ".pyc":
                continue
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for bad in forbidden:
                assert bad not in txt, f"Private path token '{bad}' found in {fp}"
