"""Smart Physical File Organizer with mandatory Dry-Run token & 1-click Rollback Journal."""

from __future__ import annotations

import datetime
import hashlib
import hmac
import json
import re
import secrets
import shutil
from pathlib import Path
from typing import Any

from backend.archive_vfs import is_virtual_archive_path
from backend.classifier import THEME_MAP
from backend.database import LibraryDatabase

ORGANIZE_PATTERNS: dict[str, str] = {
    "project_theme": "{project}/{theme}/{filename}",
    "theme_project": "{theme}/{project}/{filename}",
    "theme_only": "{theme}/{filename}",
    "family_theme": "{family}/{theme}/{filename}",
}

_SAFE_SEGMENT_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]+')


def _sanitize_folder_segment(value: str, fallback: str) -> str:
    cleaned = _SAFE_SEGMENT_RE.sub("_", str(value or "").strip()).strip(". ")
    if not cleaned or cleaned in (".", ".."):
        return fallback
    return cleaned[:80]


def _compute_preview_token(target_root: str, pattern: str, moves: list[dict[str, Any]]) -> str:
    canonical = json.dumps(
        {
            "target_root": str(Path(target_root).resolve()),
            "pattern": pattern,
            "moves": [(int(m["model_id"]), str(m["old_path"]), str(m["new_path"])) for m in moves],
        },
        sort_keys=True,
        ensure_ascii=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:32]


def _resolve_unique_dest(dest_dir: Path, filename: str, reserved: set[str]) -> Path:
    stem = Path(filename).stem
    suffix = Path(filename).suffix
    cand = dest_dir / filename
    idx = 1
    while str(cand).lower() in reserved or cand.exists():
        cand = dest_dir / f"{stem}_{idx}{suffix}"
        idx += 1
    reserved.add(str(cand).lower())
    return cand


def preview_physical_organize(
    db: LibraryDatabase,
    model_ids: list[int],
    target_root: Path,
    *,
    pattern: str = "{project}/{theme}/{filename}",
) -> dict[str, Any]:
    """Compute a deterministic Dry-Run move plan without touching any files on disk."""
    root = Path(target_root).resolve()
    pat = pattern if pattern in ORGANIZE_PATTERNS.values() else ORGANIZE_PATTERNS.get(pattern, "{project}/{theme}/{filename}")

    moves: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    reserved: set[str] = set()

    for raw_id in model_ids:
        try:
            mid = int(raw_id)
        except (TypeError, ValueError):
            continue
        m = db.get_model(mid)
        if not m:
            skipped.append({"model_id": mid, "reason": "not_found"})
            continue

        src_str = str(m["path"])
        if is_virtual_archive_path(src_str):
            skipped.append({"model_id": mid, "filename": m["filename"], "reason": "virtual_archive"})
            continue
        if m.get("is_cloud_placeholder"):
            skipped.append({"model_id": mid, "filename": m["filename"], "reason": "cloud_placeholder"})
            continue
        src = Path(src_str)
        if not src.is_file():
            skipped.append({"model_id": mid, "filename": m["filename"], "reason": "missing_or_offline"})
            continue

        theme_slug = str(m.get("theme") or "general")
        theme_obj = THEME_MAP.get(theme_slug)
        theme_dir = _sanitize_folder_segment(theme_obj.label_fr if theme_obj else theme_slug, "General")
        project_dir = _sanitize_folder_segment(str(m.get("project_name") or ""), "Sans_Projet")
        family_dir = _sanitize_folder_segment(str(m.get("family") or "maker_mesh"), "3D")

        rel = pat.format(
            project=project_dir,
            theme=theme_dir,
            family=family_dir,
            filename=src.name,
        )
        rel_parts = [p for p in Path(rel).parts if p not in ("", ".", "..")]
        dest_dir = root.joinpath(*rel_parts[:-1]) if len(rel_parts) > 1 else root
        candidate_direct = dest_dir / src.name

        if candidate_direct.resolve() == src.resolve():
            skipped.append({"model_id": mid, "filename": m["filename"], "reason": "already_organized"})
            continue

        dest_path = _resolve_unique_dest(dest_dir, src.name, reserved)

        sidecars: list[dict[str, str]] = []
        if src.suffix.lower() == ".obj":
            mtl = src.with_suffix(".mtl")
            if mtl.is_file():
                mtl_dst = _resolve_unique_dest(dest_dir, f"{dest_path.stem}.mtl", reserved)
                sidecars.append({"old_path": str(mtl.resolve()), "new_path": str(mtl_dst.resolve())})

        moves.append({
            "model_id": mid,
            "filename": m["filename"],
            "old_path": str(src.resolve()),
            "new_path": str(dest_path.resolve()),
            "sidecars": sidecars,
        })

    token = _compute_preview_token(str(root), pat, moves)
    return {
        "dry_run": True,
        "target_root": str(root),
        "pattern": pat,
        "preview_token": token,
        "planned_count": len(moves),
        "skipped_count": len(skipped),
        "moves": moves,
        "skipped": skipped,
    }


def execute_physical_organize(
    db: LibraryDatabase,
    model_ids: list[int],
    target_root: Path,
    *,
    pattern: str = "{project}/{theme}/{filename}",
    preview_token: str,
    journal_dir: Path,
) -> dict[str, Any]:
    """Execute a verified Dry-Run physical move plan, update SQLite in-place, and write a rollback journal."""
    if not str(preview_token or "").strip():
        raise ValueError("preview_token manquant : lancez un Aperçu (Dry-Run) avant de déplacer des fichiers")

    plan = preview_physical_organize(db, model_ids, target_root, pattern=pattern)
    if not hmac.compare_digest(str(plan["preview_token"]), str(preview_token)):
        raise RuntimeError("Le plan Dry-Run n'est plus à jour (fichiers modifiés). Relancez l'aperçu avant exécution.")

    moved_items: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []

    for item in plan["moves"]:
        old_p = Path(item["old_path"])
        new_p = Path(item["new_path"])
        if not old_p.is_file() or new_p.exists():
            errors.append({"model_id": item["model_id"], "error": "Source absente ou destination déjà occupée"})
            continue
        try:
            new_p.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(old_p), str(new_p))
            moved_sidecars: list[dict[str, str]] = []
            for sc in item.get("sidecars", []):
                sc_old = Path(sc["old_path"])
                sc_new = Path(sc["new_path"])
                if sc_old.is_file() and not sc_new.exists():
                    sc_new.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(sc_old), str(sc_new))
                    moved_sidecars.append({"old_path": str(sc_old), "new_path": str(sc_new)})
            db.relocate_model_filepath(int(item["model_id"]), str(new_p.resolve()))
            moved_items.append({
                "model_id": int(item["model_id"]),
                "filename": item["filename"],
                "old_path": str(old_p),
                "new_path": str(new_p.resolve()),
                "sidecars": moved_sidecars,
            })
        except OSError as exc:
            errors.append({"model_id": item["model_id"], "error": str(exc)})

    batch_id = f"org_{datetime.datetime.now().strftime('%Y%m%d_%H%M%S')}_{secrets.token_hex(3)}"
    journal_dir.mkdir(parents=True, exist_ok=True)
    journal_payload = {
        "batch_id": batch_id,
        "created_at": datetime.datetime.now().isoformat(timespec="seconds"),
        "target_root": str(Path(target_root).resolve()),
        "pattern": plan["pattern"],
        "status": "applied",
        "moved_count": len(moved_items),
        "items": moved_items,
    }
    if moved_items:
        (journal_dir / f"{batch_id}.json").write_text(
            json.dumps(journal_payload, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

    return {
        "ok": True,
        "batch_id": batch_id if moved_items else "",
        "moved_count": len(moved_items),
        "skipped_count": plan["skipped_count"],
        "error_count": len(errors),
        "items": moved_items,
        "errors": errors,
    }


def list_organize_journals(journal_dir: Path) -> list[dict[str, Any]]:
    """Return recent physical organize batches ordered newest first."""
    if not journal_dir.is_dir():
        return []
    batches: list[dict[str, Any]] = []
    for fp in sorted(journal_dir.glob("org_*.json"), reverse=True)[:30]:
        try:
            data = json.loads(fp.read_text(encoding="utf-8"))
            batches.append({
                "batch_id": str(data.get("batch_id") or fp.stem),
                "created_at": str(data.get("created_at") or ""),
                "target_root": str(data.get("target_root") or ""),
                "pattern": str(data.get("pattern") or ""),
                "status": str(data.get("status") or "applied"),
                "moved_count": int(data.get("moved_count") or len(data.get("items") or [])),
            })
        except Exception:
            continue
    return batches


def undo_physical_organize(db: LibraryDatabase, batch_id: str, journal_dir: Path) -> dict[str, Any]:
    """Revert a physical organize batch, restoring original paths on disk and in SQLite."""
    safe_id = Path(str(batch_id or "")).name
    jpath = journal_dir / f"{safe_id}.json"
    if not jpath.is_file():
        raise FileNotFoundError(f"Journal introuvable : {safe_id}")

    data = json.loads(jpath.read_text(encoding="utf-8"))
    if data.get("status") == "undone":
        return {"ok": True, "batch_id": safe_id, "restored_count": 0, "already_undone": True}

    target_root = Path(str(data.get("target_root") or "")).resolve()
    items = list(data.get("items") or [])
    restored = 0
    errors: list[dict[str, Any]] = []
    dirs_to_prune: set[Path] = set()

    for item in reversed(items):
        cur_p = Path(item["new_path"])
        orig_p = Path(item["old_path"])
        if not cur_p.is_file():
            errors.append({"model_id": item["model_id"], "error": f"Fichier déplacé absent : {cur_p}"})
            continue
        if orig_p.exists():
            errors.append({"model_id": item["model_id"], "error": f"Emplacement d'origine occupé : {orig_p}"})
            continue
        try:
            orig_p.parent.mkdir(parents=True, exist_ok=True)
            dirs_to_prune.add(cur_p.parent)
            shutil.move(str(cur_p), str(orig_p))
            for sc in item.get("sidecars", []):
                sc_cur = Path(sc["new_path"])
                sc_orig = Path(sc["old_path"])
                if sc_cur.is_file() and not sc_orig.exists():
                    sc_orig.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(sc_cur), str(sc_orig))
            db.relocate_model_filepath(int(item["model_id"]), str(orig_p.resolve()))
            restored += 1
        except OSError as exc:
            errors.append({"model_id": item["model_id"], "error": str(exc)})

    # Safely prune empty directories inside target_root
    for d in sorted(dirs_to_prune, key=lambda p: len(p.parts), reverse=True):
        cur = d.resolve()
        while cur != target_root and cur.is_relative_to(target_root):
            try:
                cur.rmdir()
                cur = cur.parent
            except OSError:
                break

    if not errors:
        data["status"] = "undone"
        data["undone_at"] = datetime.datetime.now().isoformat(timespec="seconds")
        jpath.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")

    return {
        "ok": len(errors) == 0,
        "batch_id": safe_id,
        "restored_count": restored,
        "error_count": len(errors),
        "errors": errors,
    }
