"""WAL-safe compressed SQLite catalog backup & snapshot retention for PolyVault 3D."""

from __future__ import annotations

import datetime
import gzip
import hashlib
import json
import shutil
import sqlite3
import tempfile
from pathlib import Path
from typing import Any

MANIFEST_FILENAME = "backup_manifest.json"
BACKUP_GLOB = "polyvault_backup_*.db.gz"


def _compute_file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1048576)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _load_manifest(manifest_path: Path) -> dict[str, dict[str, Any]]:
    if not manifest_path.is_file():
        return {}
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except Exception:
        return {}
    entries = raw.get("backups", []) if isinstance(raw, dict) else []
    by_name: dict[str, dict[str, Any]] = {}
    for entry in entries:
        if isinstance(entry, dict) and entry.get("filename"):
            by_name[str(entry["filename"])] = entry
    return by_name


def _write_manifest(manifest_path: Path, entries: list[dict[str, Any]]) -> None:
    payload = {
        "updated_at_iso": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "count": len(entries),
        "backups": entries,
    }
    manifest_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8")


def create_catalog_backup(
    db_path: Path,
    dest_dir: Path,
    *,
    max_keep: int = 5,
) -> dict[str, Any]:
    """Create a WAL-safe gzipped SQLite snapshot, update manifest, and prune old backups."""
    src_db = Path(db_path)
    out_dir = Path(dest_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    now_utc = datetime.datetime.now(datetime.timezone.utc)
    ts = now_utc.strftime("%Y%m%d_%H%M%S_%f")
    created_at_iso = now_utc.isoformat()
    gz_path = out_dir / f"polyvault_backup_{ts}.db.gz"
    suffix_idx = 1
    while gz_path.exists():
        gz_path = out_dir / f"polyvault_backup_{ts}_{suffix_idx}.db.gz"
        suffix_idx += 1

    models_count = 0
    with tempfile.TemporaryDirectory(prefix="pv_backup_") as tmp_dir:
        tmp_db = Path(tmp_dir) / "snapshot.db"
        src_conn = sqlite3.connect(str(src_db))
        dst_conn = sqlite3.connect(str(tmp_db))
        try:
            src_conn.backup(dst_conn)
            try:
                row = dst_conn.execute("SELECT COUNT(*) FROM models WHERE is_missing = 0").fetchone()
                models_count = int(row[0]) if row else 0
            except sqlite3.OperationalError:
                models_count = 0
        finally:
            dst_conn.close()
            src_conn.close()

        with tmp_db.open("rb") as f_in, gzip.open(gz_path, "wb", compresslevel=6) as f_out:
            shutil.copyfileobj(f_in, f_out, length=1048576)

    size_bytes = int(gz_path.stat().st_size)
    sha256_hex = _compute_file_sha256(gz_path)

    record: dict[str, Any] = {
        "ok": True,
        "backup_path": str(gz_path),
        "filename": gz_path.name,
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
        "models_count": models_count,
        "created_at_iso": created_at_iso,
    }

    manifest_path = out_dir / MANIFEST_FILENAME
    manifest_map = _load_manifest(manifest_path)
    manifest_map[gz_path.name] = {
        "filename": gz_path.name,
        "backup_path": str(gz_path),
        "size_bytes": size_bytes,
        "sha256": sha256_hex,
        "models_count": models_count,
        "created_at_iso": created_at_iso,
    }

    # Prune oldest snapshots beyond max_keep
    keep_limit = max(1, int(max_keep))
    all_files = sorted(
        out_dir.glob(BACKUP_GLOB),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )
    for stale in all_files[keep_limit:]:
        try:
            stale.unlink(missing_ok=True)
        except OSError:
            pass
        manifest_map.pop(stale.name, None)

    kept_names = {p.name for p in all_files[:keep_limit] if p.is_file()}
    ordered_entries = [
        manifest_map[p.name]
        for p in all_files[:keep_limit]
        if p.name in kept_names and p.name in manifest_map
    ]
    _write_manifest(manifest_path, ordered_entries)

    return record


def list_catalog_backups(dest_dir: Path) -> list[dict[str, Any]]:
    """List catalog backup snapshots in dest_dir ordered newest-first."""
    out_dir = Path(dest_dir)
    if not out_dir.is_dir():
        return []

    manifest_map = _load_manifest(out_dir / MANIFEST_FILENAME)
    files = sorted(
        (p for p in out_dir.glob(BACKUP_GLOB) if p.is_file()),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )

    items: list[dict[str, Any]] = []
    for fp in files:
        st = fp.stat()
        meta = manifest_map.get(fp.name, {})
        created_iso = str(
            meta.get("created_at_iso")
            or datetime.datetime.fromtimestamp(st.st_mtime, tz=datetime.timezone.utc).isoformat()
        )
        items.append({
            "backup_path": str(fp),
            "filename": fp.name,
            "size_bytes": int(st.st_size),
            "sha256": str(meta.get("sha256") or ""),
            "models_count": int(meta.get("models_count") or 0),
            "created_at_iso": created_iso,
        })
    return items
