# Contributing to PolyVault 3D

Thank you for contributing to **PolyVault 3D**!

## Mandatory Bilingual Standard (English + French)
Every user-facing feature, UI label, modal, launcher, and documentation change **must include both English (`en`) and French (`fr`) versions**:
- Update both `TRANSLATIONS.en` and `TRANSLATIONS.fr` in `frontend/js/i18n.js` (verified automatically by `tests/test_i18n_and_oss.py`).
- Keep `README.md` (English) and `README.fr.md` (French) in sync.

## Local Development & Verification
```bash
pip install -r requirements.txt pytest ruff playwright
ruff check .
pytest -v
python tools/verify_browser.py
```

## Pull Request Checklist
- [ ] All unit and API tests pass (`pytest -v`)
- [ ] Zero lint errors (`ruff check .`)
- [ ] 100% EN/FR translation key parity (`tests/test_i18n_and_oss.py`)
- [ ] No hardcoded user/machine paths committed
