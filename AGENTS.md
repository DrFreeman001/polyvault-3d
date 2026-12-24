# Agent & Developer Instructions — PolyVault 3D

## 1. Permanent Localization Rule (EN + FR Always Required)
- **Every software feature, UI component, toast, modal, launcher, and documentation update MUST always include a full English (`en`) version alongside French (`fr`).**
- Never hardcode single-language strings in `frontend/js/app.js` or `frontend/js/components.js`: always add matching keys to both `TRANSLATIONS.en` and `TRANSLATIONS.fr` in `frontend/js/i18n.js`.
- Always keep `README.md` (English primary) and `README.fr.md` (French) synchronized.
- Run `pytest -v` (including `tests/test_i18n_and_oss.py`) and `ruff check .` before every commit.

## 2. 180-Second Keep-Warm Heartbeat
- During long-running tasks, test suites, or waits for external user sign-in/input, maintain a **180-second keep-warm heartbeat timer** (`schedule` with `DurationSeconds: 180, TimerCondition: "any"`, up to 10 cycles / 30 min safety cap) to keep the 5-minute LLM prompt cache warm while auto-cancelling on user reply.
