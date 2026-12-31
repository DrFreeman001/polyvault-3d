"""Thread-safe SQLite (WAL) persistence layer for PolyVault 3D."""

from __future__ import annotations

import datetime
import hashlib
import json
import math
import os
import re
import shutil
import sqlite3
import stat
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from backend.classifier import BUILTIN_THEMES, THEME_MAP
from backend.formats import FORMAT_REGISTRY
from backend.printers import check_printer_compatibility


def _finite_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        return f if math.isfinite(f) else default
    except (TypeError, ValueError):
        return default


def _escape_sql_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _normalize_path_for_prefix(path_str: str) -> str:
    raw = str(path_str or "").strip()
    if not raw:
        return ""
    sep = "\\" if os.name == "nt" else "/"
    norm = raw.replace("/", sep).replace("\\", sep)
    if os.name == "nt":
        norm = norm.lower()
    return norm


def _path_matches_prefix(path_str: str, prefix: str) -> bool:
    norm_path = _normalize_path_for_prefix(path_str)
    norm_pref = _normalize_path_for_prefix(prefix)
    if not norm_path or not norm_pref:
        return False
    sep = "\\" if os.name == "nt" else "/"
    if norm_pref.endswith(sep):
        return norm_path.startswith(norm_pref) or norm_path == norm_pref.rstrip(sep)
    return norm_path == norm_pref or norm_path.startswith(norm_pref + sep)


def _compute_file_blake2b(path: Path) -> str | None:
    try:
        h = hashlib.blake2b(digest_size=32)
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1 << 20)
                if not chunk:
                    break
                h.update(chunk)
        return h.hexdigest()
    except OSError:
        return None


def compute_geo_hash(dim_x: float, dim_y: float, dim_z: float) -> str | None:
    """Compute orientation-invariant geometric bounding-box hash (0.1 mm resolution)."""
    dims = sorted([_finite_float(dim_x), _finite_float(dim_y), _finite_float(dim_z)])
    if dims[2] < 0.5:
        return None
    return f"g:{round(dims[0], 1)}:{round(dims[1], 1)}:{round(dims[2], 1)}"


def _sorted_dims(dim_x: float, dim_y: float, dim_z: float) -> tuple[float, float, float]:
    d = sorted((_finite_float(dim_x), _finite_float(dim_y), _finite_float(dim_z)))
    return (d[0], d[1], d[2])


def _build_fts5_match_expr(raw_query: str) -> str:
    tokens: list[str] = []
    for raw_tok in raw_query.split():
        cleaned = re.sub(r'["*]+', " ", raw_tok).strip()
        if cleaned and any(ch.isalnum() for ch in cleaned):
            tokens.append(f'"{cleaned}"*')
    return " AND ".join(tokens)


class LibraryDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._quarantine_lock = threading.Lock()
        self._cache_version = 0
        self._facets_cache: tuple[int, dict[str, Any]] | None = None
        self._dashboard_cache: tuple[int, dict[str, Any]] | None = None
        self._projects_cache: tuple[int, list[dict[str, Any]]] | None = None
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.create_function("py_lower", 1, lambda s: s.lower() if isinstance(s, str) else s)
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

    def _invalidate_caches(self) -> None:
        self._cache_version += 1
        self._facets_cache = None
        self._dashboard_cache = None
        self._projects_cache = None

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS models (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT UNIQUE NOT NULL,
                drive TEXT NOT NULL DEFAULT '',
                storage_tier TEXT NOT NULL DEFAULT 'local',
                filename TEXT NOT NULL,
                ext TEXT NOT NULL,
                family TEXT NOT NULL,
                size_bytes INTEGER NOT NULL DEFAULT 0,
                mtime_ns INTEGER NOT NULL DEFAULT 0,
                content_hash TEXT,
                duplicate_group TEXT,
                theme TEXT NOT NULL DEFAULT 'À classer / Divers',
                theme_color TEXT NOT NULL DEFAULT '#94a3b8',
                theme_locked INTEGER NOT NULL DEFAULT 0,
                project_name TEXT NOT NULL DEFAULT 'Fichiers indépendants',
                project_root TEXT NOT NULL DEFAULT '',
                project_locked INTEGER NOT NULL DEFAULT 0,
                favorite INTEGER NOT NULL DEFAULT 0,
                rating INTEGER NOT NULL DEFAULT 0,
                notes TEXT NOT NULL DEFAULT '',
                vertex_count INTEGER NOT NULL DEFAULT 0,
                face_count INTEGER NOT NULL DEFAULT 0,
                body_count INTEGER NOT NULL DEFAULT 0,
                is_watertight INTEGER NOT NULL DEFAULT 0,
                is_point_cloud INTEGER NOT NULL DEFAULT 0,
                dim_x REAL NOT NULL DEFAULT 0.0,
                dim_y REAL NOT NULL DEFAULT 0.0,
                dim_z REAL NOT NULL DEFAULT 0.0,
                dim_min REAL NOT NULL DEFAULT 0.0,
                dim_mid REAL NOT NULL DEFAULT 0.0,
                dim_max REAL NOT NULL DEFAULT 0.0,
                volume_cm3 REAL NOT NULL DEFAULT 0.0,
                area_cm2 REAL NOT NULL DEFAULT 0.0,
                can_render_3d INTEGER NOT NULL DEFAULT 0,
                thumb_path TEXT NOT NULL DEFAULT '',
                preview_glb_path TEXT NOT NULL DEFAULT '',
                extra_meta_json TEXT NOT NULL DEFAULT '{}',
                indexed_at REAL NOT NULL DEFAULT 0.0,
                is_missing INTEGER NOT NULL DEFAULT 0,
                thumb_pending INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS archive_cache (
                archive_path TEXT PRIMARY KEY,
                mtime_ns INTEGER NOT NULL,
                size_bytes INTEGER NOT NULL,
                entries_json TEXT NOT NULL,
                updated_at REAL NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_models_theme ON models(theme);
            CREATE INDEX IF NOT EXISTS idx_models_project ON models(project_name);
            CREATE INDEX IF NOT EXISTS idx_models_ext ON models(ext);
            CREATE INDEX IF NOT EXISTS idx_models_drive ON models(drive);
            CREATE INDEX IF NOT EXISTS idx_models_hash ON models(content_hash);
            CREATE INDEX IF NOT EXISTS idx_models_dup ON models(duplicate_group);

            CREATE TABLE IF NOT EXISTS tags (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL
            );

            CREATE TABLE IF NOT EXISTS model_tags (
                model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                tag_id INTEGER NOT NULL REFERENCES tags(id) ON DELETE CASCADE,
                is_auto INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (model_id, tag_id)
            );

            CREATE TABLE IF NOT EXISTS collections (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                color TEXT NOT NULL DEFAULT '#6366f1',
                description TEXT NOT NULL DEFAULT '',
                created_at REAL NOT NULL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS collection_items (
                collection_id INTEGER NOT NULL REFERENCES collections(id) ON DELETE CASCADE,
                model_id INTEGER NOT NULL REFERENCES models(id) ON DELETE CASCADE,
                added_at REAL NOT NULL DEFAULT 0.0,
                PRIMARY KEY (collection_id, model_id)
            );

            CREATE TABLE IF NOT EXISTS theme_rules (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pattern_type TEXT NOT NULL DEFAULT 'keyword',
                pattern TEXT NOT NULL,
                target_theme TEXT NOT NULL,
                priority INTEGER NOT NULL DEFAULT 50,
                created_at REAL NOT NULL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS scan_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                roots_json TEXT NOT NULL,
                started_at REAL NOT NULL,
                finished_at REAL NOT NULL,
                matched_3d INTEGER NOT NULL DEFAULT 0,
                indexed_new INTEGER NOT NULL DEFAULT 0,
                skipped_unchanged INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'completed'
            );

            CREATE TABLE IF NOT EXISTS storage_locations (
                prefix TEXT PRIMARY KEY,
                tier TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT ''
            );

            CREATE VIRTUAL TABLE IF NOT EXISTS models_fts USING fts5(
                filename,
                project_name,
                theme,
                ext,
                path,
                notes,
                tags_text
            );

            CREATE TABLE IF NOT EXISTS smart_views (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                icon TEXT NOT NULL DEFAULT '⚡',
                filters_json TEXT NOT NULL DEFAULT '{}',
                created_at REAL NOT NULL DEFAULT 0.0
            );

            CREATE TABLE IF NOT EXISTS watched_folders (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                path TEXT UNIQUE NOT NULL,
                enabled INTEGER NOT NULL DEFAULT 1,
                last_event_at REAL NOT NULL DEFAULT 0.0,
                events_count INTEGER NOT NULL DEFAULT 0
            );
            """
        )
        # Safe schema migrations for existing v1.0 / v1.1 databases
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(models)").fetchall()}
        if "storage_tier" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN storage_tier TEXT NOT NULL DEFAULT 'local'")
        if "geo_hash" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN geo_hash TEXT")
        if "is_offline" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN is_offline INTEGER NOT NULL DEFAULT 0")
        if "dim_min" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN dim_min REAL NOT NULL DEFAULT 0.0")
        if "dim_mid" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN dim_mid REAL NOT NULL DEFAULT 0.0")
        if "dim_max" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN dim_max REAL NOT NULL DEFAULT 0.0")
        if "thumb_pending" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN thumb_pending INTEGER NOT NULL DEFAULT 0")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_geohash ON models(geo_hash)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_dims_sorted ON models(dim_max, dim_mid, dim_min)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_indexed_at ON models(indexed_at DESC, id DESC)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_missing_indexed ON models(is_missing, indexed_at DESC, id DESC)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_thumb_pending ON models(thumb_pending, is_missing, id DESC)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_active_facets ON models(is_missing, theme, ext, drive, storage_tier)")
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_models_size_bytes ON models(size_bytes)")

        # Single-SQL backfill for sorted dimensions on existing databases
        self._conn.execute(
            """
            UPDATE models
            SET dim_min = MIN(dim_x, dim_y, dim_z),
                dim_max = MAX(dim_x, dim_y, dim_z),
                dim_mid = (dim_x + dim_y + dim_z) - MIN(dim_x, dim_y, dim_z) - MAX(dim_x, dim_y, dim_z)
            WHERE dim_max = 0 AND (dim_x > 0 OR dim_y > 0 OR dim_z > 0)
            """
        )

        # Seed default Smart Views when table is empty
        sv_cnt = int(self._conn.execute("SELECT COUNT(*) AS c FROM smart_views").fetchone()["c"])
        if sv_cnt == 0:
            now = time.time()
            defaults = [
                ("> 256 mm (H2D / Voron / RatRig)", "🖨️", {"min_max_dim_mm": 256.5}),
                ("CAO & Paramétrique", "⚙️", {"family": "cad_brep"}),
                ("Haute Densité (Polygones)", "💎", {"sort": "faces_desc"}),
            ]
            for sv_name, sv_icon, sv_filters in defaults:
                self._conn.execute(
                    "INSERT INTO smart_views (name, icon, filters_json, created_at) VALUES (?, ?, ?, ?)",
                    (sv_name, sv_icon, json.dumps(sv_filters, ensure_ascii=False), now),
                )

        # Backfill geo_hash if missing on existing dimensional models
        missing_geo = self._conn.execute(
            "SELECT id, dim_x, dim_y, dim_z FROM models WHERE geo_hash IS NULL AND (dim_x > 0 OR dim_y > 0 OR dim_z > 0)"
        ).fetchall()
        for r in missing_geo:
            gh = compute_geo_hash(r["dim_x"], r["dim_y"], r["dim_z"])
            if gh is not None:
                self._conn.execute("UPDATE models SET geo_hash = ? WHERE id = ?", (gh, int(r["id"])))

        # Sync/backfill FTS5 virtual table if out of sync with active models
        active_cnt = int(self._conn.execute("SELECT COUNT(*) AS c FROM models WHERE is_missing = 0").fetchone()["c"])
        fts_cnt = int(self._conn.execute("SELECT COUNT(*) AS c FROM models_fts").fetchone()["c"])
        if fts_cnt != active_cnt:
            self._conn.execute("DELETE FROM models_fts")
            all_ids = [int(r["id"]) for r in self._conn.execute("SELECT id FROM models WHERE is_missing = 0").fetchall()]
            for mid in all_ids:
                self._sync_fts_row_unlocked(mid)

        self._conn.commit()

    def _sync_fts_row_unlocked(self, model_id: int) -> None:
        self._conn.execute("DELETE FROM models_fts WHERE rowid = ?", (int(model_id),))
        row = self._conn.execute(
            "SELECT id, filename, project_name, theme, ext, path, notes, is_missing FROM models WHERE id = ?",
            (int(model_id),),
        ).fetchone()
        if not row or row["is_missing"]:
            return
        t_rows = self._conn.execute(
            "SELECT t.name FROM model_tags mt JOIN tags t ON t.id = mt.tag_id WHERE mt.model_id = ?",
            (int(model_id),),
        ).fetchall()
        tags_text = " ".join(r["name"] for r in t_rows)
        self._conn.execute(
            "INSERT INTO models_fts(rowid, filename, project_name, theme, ext, path, notes, tags_text) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                int(row["id"]),
                row["filename"] or "",
                row["project_name"] or "",
                row["theme"] or "",
                row["ext"] or "",
                row["path"] or "",
                row["notes"] or "",
                tags_text,
            ),
        )

    def set_storage_override(self, prefix: str, tier: str, label: str = "") -> dict[str, str]:
        clean_prefix = prefix.strip()
        clean_tier = tier.strip().lower() if tier.strip().lower() in ("nas", "cloud", "local", "removable") else "local"
        low_pref = clean_prefix.lower()
        escaped_pref = _escape_sql_like(low_pref)
        with self._lock:
            self._conn.execute(
                "INSERT INTO storage_locations (prefix, tier, label) VALUES (?, ?, ?) "
                "ON CONFLICT(prefix) DO UPDATE SET tier=excluded.tier, label=excluded.label",
                (clean_prefix, clean_tier, label.strip()),
            )
            # Update already-indexed models matching this component-aware prefix immediately (escaping LIKE wildcards)
            if low_pref.endswith(("\\", "/")):
                self._conn.execute(
                    "UPDATE models SET storage_tier = ? WHERE py_lower(path) LIKE ? ESCAPE '\\'",
                    (clean_tier, f"{escaped_pref}%"),
                )
            else:
                self._conn.execute(
                    "UPDATE models SET storage_tier = ? "
                    "WHERE py_lower(path) = ? "
                    "OR py_lower(path) LIKE ? ESCAPE '\\' "
                    "OR py_lower(path) LIKE ? ESCAPE '\\'",
                    (clean_tier, low_pref, f"{escaped_pref}\\\\%", f"{escaped_pref}/%"),
                )
            self._invalidate_caches()
            self._conn.commit()
        return {"prefix": clean_prefix, "tier": clean_tier, "label": label.strip()}

    def list_storage_overrides(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute("SELECT prefix, tier, label FROM storage_locations ORDER BY LENGTH(prefix) DESC").fetchall()
            return [dict(r) for r in rows]

    def get_existing_file_index(self) -> dict[str, tuple[int, int, int, str]]:
        """Return {path: (size_bytes, mtime_ns, id, thumb_path)} for incremental scanning."""
        with self._lock:
            rows = self._conn.execute("SELECT id, path, size_bytes, mtime_ns, thumb_path FROM models WHERE is_missing = 0").fetchall()
            return {r["path"]: (r["size_bytes"], r["mtime_ns"], r["id"], r["thumb_path"]) for r in rows}

    def get_missing_sizes(self) -> set[int]:
        """Return distinct file sizes of missing models so moved files can be hashed and relinked."""
        with self._lock:
            rows = self._conn.execute("SELECT DISTINCT size_bytes FROM models WHERE is_missing = 1 AND size_bytes > 0").fetchall()
            return {int(r["size_bytes"]) for r in rows}

    def mark_missing_by_id(self, model_id: int) -> None:
        with self._lock:
            self._conn.execute("UPDATE models SET is_missing = 1, duplicate_group = NULL WHERE id = ?", (int(model_id),))
            self._sync_fts_row_unlocked(int(model_id))
            self._invalidate_caches()
            self._conn.commit()

    def mark_missing_batch(self, model_ids: list[int]) -> int:
        clean = list(dict.fromkeys(int(mid) for mid in model_ids if int(mid) > 0))
        if not clean:
            return 0
        with self._lock:
            for i in range(0, len(clean), 900):
                chunk = clean[i : i + 900]
                ph = ",".join("?" for _ in chunk)
                self._conn.execute(
                    f"UPDATE models SET is_missing = 1, duplicate_group = NULL WHERE id IN ({ph})",
                    tuple(chunk),
                )
                self._conn.execute(f"DELETE FROM models_fts WHERE rowid IN ({ph})", tuple(chunk))
            self._invalidate_caches()
            self._conn.commit()
        return len(clean)

    def get_all_size_counts(self) -> Counter[int]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT size_bytes, COUNT(*) AS c FROM models WHERE is_missing = 0 AND size_bytes > 0 GROUP BY size_bytes"
            ).fetchall()
            return Counter({int(r["size_bytes"]): int(r["c"]) for r in rows})

    def get_paths_by_sizes(self, sizes: set[int]) -> list[tuple[int, str]]:
        if not sizes:
            return []
        size_list = [int(s) for s in sizes]
        out: list[tuple[int, str]] = []
        chunk_size = 900
        with self._lock:
            for i in range(0, len(size_list), chunk_size):
                chunk = size_list[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT id, path FROM models WHERE +is_missing = 0 AND size_bytes IN ({placeholders}) AND content_hash IS NULL ORDER BY id ASC",
                    tuple(chunk),
                ).fetchall()
                out.extend((int(r["id"]), str(r["path"])) for r in rows)
        out.sort(key=lambda pair: pair[0])
        return out

    def get_unhashed_size_collision_candidates(self) -> list[tuple[int, str, int, str]]:
        """Return active unhashed models whose size_bytes appears >= 2 times among active rows."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, path, size_bytes, storage_tier
                FROM models
                WHERE is_missing = 0
                  AND content_hash IS NULL
                  AND size_bytes > 0
                  AND size_bytes IN (
                      SELECT size_bytes
                      FROM models
                      WHERE is_missing = 0 AND size_bytes > 0
                      GROUP BY size_bytes
                      HAVING COUNT(*) >= 2
                  )
                """
            ).fetchall()
        return [
            (int(r["id"]), str(r["path"]), int(r["size_bytes"]), str(r["storage_tier"] or "local"))
            for r in rows
        ]

    def get_unhashed_models_for_dedup(self) -> list[tuple[int, str, int, int, str]]:
        """Return active unhashed size-collision candidates including mtime_ns for guarded Phase 3 hashing."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, path, size_bytes, mtime_ns, storage_tier
                FROM models
                WHERE is_missing = 0
                  AND content_hash IS NULL
                  AND size_bytes > 0
                  AND size_bytes IN (
                      SELECT size_bytes
                      FROM models
                      WHERE is_missing = 0 AND size_bytes > 0
                      GROUP BY size_bytes
                      HAVING COUNT(*) >= 2
                  )
                """
            ).fetchall()
        return [
            (int(r["id"]), str(r["path"]), int(r["size_bytes"]), int(r["mtime_ns"] or 0), str(r["storage_tier"] or "local"))
            for r in rows
        ]

    def get_hashed_sizes_set(self) -> set[int]:
        """Return distinct file sizes of active models that already have a content_hash."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT DISTINCT size_bytes FROM models WHERE is_missing = 0 AND content_hash IS NOT NULL AND size_bytes > 0"
            ).fetchall()
        return {int(r["size_bytes"]) for r in rows}

    def get_model_fingerprints(self, model_ids: list[int]) -> dict[int, tuple[str, int, int]]:
        """Return {model_id: (path, size_bytes, mtime_ns)} for conditional background hash updates."""
        clean = list(dict.fromkeys(int(mid) for mid in model_ids if int(mid) > 0))
        if not clean:
            return {}
        out: dict[int, tuple[str, int, int]] = {}
        with self._lock:
            for i in range(0, len(clean), 900):
                chunk = clean[i : i + 900]
                ph = ",".join("?" for _ in chunk)
                rows = self._conn.execute(
                    f"SELECT id, path, size_bytes, mtime_ns FROM models WHERE id IN ({ph})",
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    out[int(r["id"])] = (str(r["path"]), int(r["size_bytes"] or 0), int(r["mtime_ns"] or 0))
        return out

    def set_content_hash(
        self,
        model_id: int,
        content_hash: str,
        *,
        expected_path: str | None = None,
        expected_size: int | None = None,
        expected_mtime: int | None = None,
    ) -> bool:
        conds = ["id = ?"]
        params: list[Any] = [content_hash, int(model_id)]
        if expected_path is not None:
            conds.append("path = ?")
            params.append(str(expected_path))
        if expected_size is not None:
            conds.append("size_bytes = ?")
            params.append(int(expected_size))
        if expected_mtime is not None:
            conds.append("mtime_ns = ?")
            params.append(int(expected_mtime))
        with self._lock:
            try:
                cur = self._conn.execute(
                    f"UPDATE models SET content_hash = ? WHERE {' AND '.join(conds)}",
                    tuple(params),
                )
                updated = cur.rowcount > 0
                self._conn.commit()
                if updated:
                    self._invalidate_caches()
                return updated
            except BaseException:
                self._conn.rollback()
                raise

    def set_content_hashes_batch(self, pairs: list[tuple[Any, ...]]) -> int:
        if not pairs:
            return 0
        updated_count = 0
        with self._lock:
            try:
                simple: list[tuple[str, int]] = []
                guarded: list[tuple[str, int, str | None, int | None, int | None]] = []
                for item in pairs:
                    if len(item) >= 5:
                        mid, h, exp_path, exp_size, exp_mtime = item[:5]
                        guarded.append((str(h), int(mid), exp_path, exp_size, exp_mtime))
                    else:
                        mid, h = item[0], item[1]
                        simple.append((str(h), int(mid)))
                if simple:
                    cur = self._conn.executemany(
                        "UPDATE models SET content_hash = ? WHERE id = ?",
                        simple,
                    )
                    updated_count += max(0, int(cur.rowcount or 0))
                for h_val, mid, exp_path, exp_size, exp_mtime in guarded:
                    conds = ["id = ?"]
                    params: list[Any] = [h_val, mid]
                    if exp_path is not None:
                        conds.append("path = ?")
                        params.append(str(exp_path))
                    if exp_size is not None:
                        conds.append("size_bytes = ?")
                        params.append(int(exp_size))
                    if exp_mtime is not None:
                        conds.append("mtime_ns = ?")
                        params.append(int(exp_mtime))
                    cur = self._conn.execute(
                        f"UPDATE models SET content_hash = ? WHERE {' AND '.join(conds)}",
                        tuple(params),
                    )
                    updated_count += max(0, int(cur.rowcount or 0))
                self._conn.commit()
                if updated_count > 0:
                    self._invalidate_caches()
            except BaseException:
                self._conn.rollback()
                raise
        return updated_count

    def _detach_quarantined_path_collision_unlocked(self, row: sqlite3.Row) -> bool:
        """If exact-path lookup hit a quarantined row, move it to a distinct internal path so restore metadata survives."""
        if int(row["is_missing"] or 0) != 1:
            return False
        raw_meta = str(row["extra_meta_json"] or "")
        if '"quarantined_to"' not in raw_meta:
            return False
        try:
            meta = json.loads(raw_meta)
            if not isinstance(meta, dict) or not meta.get("quarantined_to"):
                return False
        except Exception:
            return False
        qid = int(row["id"])
        orig_path = str(row["path"])
        meta.setdefault("quarantined_original_path", orig_path)
        detached_path = f"__quarantined__::{qid}::{orig_path}"
        self._conn.execute(
            "UPDATE models SET path = ?, extra_meta_json = ? WHERE id = ?",
            (detached_path, json.dumps(meta, ensure_ascii=False), qid),
        )
        self._sync_fts_row_unlocked(qid)
        return True

    def upsert_model(self, record: dict[str, Any], auto_tags: list[str] | None = None) -> int:
        now = time.time()
        dim_x = _finite_float(record["dim_x"])
        dim_y = _finite_float(record["dim_y"])
        dim_z = _finite_float(record["dim_z"])
        vol_cm3 = _finite_float(record["volume_cm3"])
        area_cm2 = _finite_float(record["area_cm2"])
        geo_hash = compute_geo_hash(dim_x, dim_y, dim_z)
        dim_min, dim_mid, dim_max = _sorted_dims(dim_x, dim_y, dim_z)
        thumb_pending = int(record.get("thumb_pending", 0))
        with self._lock:
            self._conn.execute("SAVEPOINT pv_upsert_one")
            try:
                existing = self._conn.execute(
                    "SELECT id, path, size_bytes, mtime_ns, content_hash, duplicate_group, "
                    "is_missing, extra_meta_json, "
                    "theme, theme_color, theme_locked, project_name, project_root, project_locked "
                    "FROM models WHERE path = ?",
                    (record["path"],),
                ).fetchone()
                if existing is not None and self._detach_quarantined_path_collision_unlocked(existing):
                    existing = None

                # Moved-file BLAKE2b-256 auto-relinking: exclude quarantined records
                if existing is None and record.get("content_hash"):
                    existing = self._conn.execute(
                        "SELECT id, path, size_bytes, mtime_ns, content_hash, duplicate_group, "
                        "is_missing, extra_meta_json, "
                        "theme, theme_color, theme_locked, project_name, project_root, project_locked "
                        "FROM models WHERE is_missing = 1 AND size_bytes = ? AND content_hash = ? "
                        "AND COALESCE(extra_meta_json, '') NOT LIKE '%\"quarantined_to\"%' LIMIT 1",
                        (int(record["size_bytes"]), str(record["content_hash"])),
                    ).fetchone()

                if existing:
                    model_id = int(existing["id"])
                    theme = existing["theme"] if existing["theme_locked"] else record["theme"]
                    theme_color = existing["theme_color"] if existing["theme_locked"] else record["theme_color"]
                    project_name = existing["project_name"] if existing["project_locked"] else record["project_name"]
                    project_root = existing["project_root"] if existing["project_locked"] else record["project_root"]

                    same_path = str(existing["path"]) == str(record["path"])
                    same_fp = (
                        same_path
                        and int(existing["size_bytes"] or 0) == int(record["size_bytes"])
                        and int(existing["mtime_ns"] or 0) == int(record["mtime_ns"])
                    )
                    incoming_hash = record.get("content_hash")
                    if incoming_hash is not None:
                        new_hash: str | None = str(incoming_hash)
                        new_dup_group = (
                            existing["duplicate_group"]
                            if (same_fp and new_hash == existing["content_hash"])
                            else None
                        )
                    elif same_fp:
                        new_hash = existing["content_hash"]
                        new_dup_group = existing["duplicate_group"]
                    else:
                        new_hash = None
                        new_dup_group = None

                    self._conn.execute(
                        """
                        UPDATE models SET
                            path=?, drive=?, storage_tier=?, filename=?, ext=?, family=?, size_bytes=?, mtime_ns=?,
                            content_hash=?, duplicate_group=?, geo_hash=?,
                            theme=?, theme_color=?, project_name=?, project_root=?,
                            vertex_count=?, face_count=?, body_count=?, is_watertight=?, is_point_cloud=?,
                            dim_x=?, dim_y=?, dim_z=?, dim_min=?, dim_mid=?, dim_max=?, volume_cm3=?, area_cm2=?,
                            can_render_3d=?, thumb_path=?, preview_glb_path=?, extra_meta_json=?,
                            indexed_at=?, is_missing=0, is_offline=0, thumb_pending=?
                        WHERE id=?
                        """,
                        (
                            record["path"], record["drive"], record.get("storage_tier", "local"),
                            record["filename"], record["ext"], record["family"],
                            record["size_bytes"], record["mtime_ns"], new_hash, new_dup_group, geo_hash,
                            theme, theme_color, project_name, project_root,
                            record["vertex_count"], record["face_count"], record["body_count"],
                            int(record["is_watertight"]), int(record["is_point_cloud"]),
                            dim_x, dim_y, dim_z,
                            dim_min, dim_mid, dim_max,
                            vol_cm3, area_cm2,
                            int(record["can_render_3d"]), record["thumb_path"], record["preview_glb_path"],
                            json.dumps(record.get("extra_meta", {}), ensure_ascii=False),
                            now, thumb_pending, model_id,
                        ),
                    )
                else:
                    cur = self._conn.execute(
                        """
                        INSERT INTO models (
                            path, drive, storage_tier, filename, ext, family, size_bytes, mtime_ns, content_hash, geo_hash,
                            theme, theme_color, project_name, project_root,
                            vertex_count, face_count, body_count, is_watertight, is_point_cloud,
                            dim_x, dim_y, dim_z, dim_min, dim_mid, dim_max, volume_cm3, area_cm2,
                            can_render_3d, thumb_path, preview_glb_path, extra_meta_json, indexed_at, is_missing, is_offline, thumb_pending
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                        """,
                        (
                            record["path"], record["drive"], record.get("storage_tier", "local"),
                            record["filename"], record["ext"], record["family"],
                            record["size_bytes"], record["mtime_ns"], record.get("content_hash"), geo_hash,
                            record["theme"], record["theme_color"], record["project_name"], record["project_root"],
                            record["vertex_count"], record["face_count"], record["body_count"],
                            int(record["is_watertight"]), int(record["is_point_cloud"]),
                            dim_x, dim_y, dim_z,
                            dim_min, dim_mid, dim_max,
                            vol_cm3, area_cm2,
                            int(record["can_render_3d"]), record["thumb_path"], record["preview_glb_path"],
                            json.dumps(record.get("extra_meta", {}), ensure_ascii=False), now, thumb_pending,
                        ),
                    )
                    model_id = int(cur.lastrowid)

                if auto_tags is not None:
                    self._conn.execute("DELETE FROM model_tags WHERE model_id = ? AND is_auto = 1", (model_id,))
                    for tname in auto_tags:
                        self._attach_tag_unlocked(model_id, tname, is_auto=1)

                self._sync_fts_row_unlocked(model_id)
                self._conn.execute("RELEASE SAVEPOINT pv_upsert_one")
                self._conn.commit()
                self._invalidate_caches()
                return model_id
            except BaseException:
                self._conn.execute("ROLLBACK TO SAVEPOINT pv_upsert_one")
                self._conn.execute("RELEASE SAVEPOINT pv_upsert_one")
                raise

    def upsert_models_batch(
        self, items: list[tuple[dict[str, Any], list[str] | None]]
    ) -> tuple[int, int, list[int]]:
        if not items:
            return (0, 0, [])
        now = time.time()
        inserted_new = 0
        updated = 0
        model_ids: list[int] = []
        tag_cache: dict[str, int] = {}

        with self._lock:
            self._conn.execute("SAVEPOINT pv_upsert_batch")
            try:
                for record, auto_tags in items:
                    dim_x = _finite_float(record["dim_x"])
                    dim_y = _finite_float(record["dim_y"])
                    dim_z = _finite_float(record["dim_z"])
                    vol_cm3 = _finite_float(record["volume_cm3"])
                    area_cm2 = _finite_float(record["area_cm2"])
                    geo_hash = compute_geo_hash(dim_x, dim_y, dim_z)
                    dim_min, dim_mid, dim_max = _sorted_dims(dim_x, dim_y, dim_z)
                    thumb_pending = int(record.get("thumb_pending", 0))

                    existing = self._conn.execute(
                        "SELECT id, path, size_bytes, mtime_ns, content_hash, duplicate_group, "
                        "is_missing, extra_meta_json, "
                        "theme, theme_color, theme_locked, project_name, project_root, project_locked "
                        "FROM models WHERE path = ?",
                        (record["path"],),
                    ).fetchone()
                    if existing is not None and self._detach_quarantined_path_collision_unlocked(existing):
                        existing = None

                    if existing is None and record.get("content_hash"):
                        existing = self._conn.execute(
                            "SELECT id, path, size_bytes, mtime_ns, content_hash, duplicate_group, "
                            "is_missing, extra_meta_json, "
                            "theme, theme_color, theme_locked, project_name, project_root, project_locked "
                            "FROM models WHERE is_missing = 1 AND size_bytes = ? AND content_hash = ? "
                            "AND COALESCE(extra_meta_json, '') NOT LIKE '%\"quarantined_to\"%' LIMIT 1",
                            (int(record["size_bytes"]), str(record["content_hash"])),
                        ).fetchone()

                    if existing:
                        model_id = int(existing["id"])
                        theme = existing["theme"] if existing["theme_locked"] else record["theme"]
                        theme_color = existing["theme_color"] if existing["theme_locked"] else record["theme_color"]
                        project_name = existing["project_name"] if existing["project_locked"] else record["project_name"]
                        project_root = existing["project_root"] if existing["project_locked"] else record["project_root"]

                        same_path = str(existing["path"]) == str(record["path"])
                        same_fp = (
                            same_path
                            and int(existing["size_bytes"] or 0) == int(record["size_bytes"])
                            and int(existing["mtime_ns"] or 0) == int(record["mtime_ns"])
                        )
                        incoming_hash = record.get("content_hash")
                        if incoming_hash is not None:
                            new_hash: str | None = str(incoming_hash)
                            new_dup_group = (
                                existing["duplicate_group"]
                                if (same_fp and new_hash == existing["content_hash"])
                                else None
                            )
                        elif same_fp:
                            new_hash = existing["content_hash"]
                            new_dup_group = existing["duplicate_group"]
                        else:
                            new_hash = None
                            new_dup_group = None

                        self._conn.execute(
                            """
                            UPDATE models SET
                                path=?, drive=?, storage_tier=?, filename=?, ext=?, family=?, size_bytes=?, mtime_ns=?,
                                content_hash=?, duplicate_group=?, geo_hash=?,
                                theme=?, theme_color=?, project_name=?, project_root=?,
                                vertex_count=?, face_count=?, body_count=?, is_watertight=?, is_point_cloud=?,
                                dim_x=?, dim_y=?, dim_z=?, dim_min=?, dim_mid=?, dim_max=?, volume_cm3=?, area_cm2=?,
                                can_render_3d=?, thumb_path=?, preview_glb_path=?, extra_meta_json=?,
                                indexed_at=?, is_missing=0, is_offline=0, thumb_pending=?
                            WHERE id=?
                            """,
                            (
                                record["path"], record["drive"], record.get("storage_tier", "local"),
                                record["filename"], record["ext"], record["family"],
                                record["size_bytes"], record["mtime_ns"], new_hash, new_dup_group, geo_hash,
                                theme, theme_color, project_name, project_root,
                                record["vertex_count"], record["face_count"], record["body_count"],
                                int(record["is_watertight"]), int(record["is_point_cloud"]),
                                dim_x, dim_y, dim_z,
                                dim_min, dim_mid, dim_max,
                                vol_cm3, area_cm2,
                                int(record["can_render_3d"]), record["thumb_path"], record["preview_glb_path"],
                                json.dumps(record.get("extra_meta", {}), ensure_ascii=False),
                                now, thumb_pending, model_id,
                            ),
                        )
                        if auto_tags is not None:
                            self._conn.execute("DELETE FROM model_tags WHERE model_id = ? AND is_auto = 1", (model_id,))
                            for tname in auto_tags:
                                self._attach_tag_unlocked(model_id, tname, is_auto=1, tag_cache=tag_cache)
                        self._sync_fts_row_unlocked(model_id)
                        updated += 1
                    else:
                        cur = self._conn.execute(
                            """
                            INSERT INTO models (
                                path, drive, storage_tier, filename, ext, family, size_bytes, mtime_ns, content_hash, geo_hash,
                                theme, theme_color, project_name, project_root,
                                vertex_count, face_count, body_count, is_watertight, is_point_cloud,
                                dim_x, dim_y, dim_z, dim_min, dim_mid, dim_max, volume_cm3, area_cm2,
                                can_render_3d, thumb_path, preview_glb_path, extra_meta_json, indexed_at, is_missing, is_offline, thumb_pending
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
                            """,
                            (
                                record["path"], record["drive"], record.get("storage_tier", "local"),
                                record["filename"], record["ext"], record["family"],
                                record["size_bytes"], record["mtime_ns"], record.get("content_hash"), geo_hash,
                                record["theme"], record["theme_color"], record["project_name"], record["project_root"],
                                record["vertex_count"], record["face_count"], record["body_count"],
                                int(record["is_watertight"]), int(record["is_point_cloud"]),
                                dim_x, dim_y, dim_z,
                                dim_min, dim_mid, dim_max,
                                vol_cm3, area_cm2,
                                int(record["can_render_3d"]), record["thumb_path"], record["preview_glb_path"],
                                json.dumps(record.get("extra_meta", {}), ensure_ascii=False), now, thumb_pending,
                            ),
                        )
                        model_id = int(cur.lastrowid)
                        clean_tags: list[str] = []
                        if auto_tags:
                            seen_tags: set[str] = set()
                            for tname in auto_tags:
                                clean = tname.strip()
                                if clean and clean not in seen_tags:
                                    seen_tags.add(clean)
                                    clean_tags.append(clean)
                                    self._attach_tag_unlocked(model_id, clean, is_auto=1, tag_cache=tag_cache)
                        self._conn.execute(
                            "INSERT INTO models_fts(rowid, filename, project_name, theme, ext, path, notes, tags_text) "
                            "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                model_id,
                                record["filename"] or "",
                                record["project_name"] or "",
                                record["theme"] or "",
                                record["ext"] or "",
                                record["path"] or "",
                                "",
                                " ".join(clean_tags),
                            ),
                        )
                        inserted_new += 1

                    model_ids.append(model_id)

                self._conn.execute("RELEASE SAVEPOINT pv_upsert_batch")
                self._conn.commit()
                self._invalidate_caches()
            except BaseException:
                self._conn.execute("ROLLBACK TO SAVEPOINT pv_upsert_batch")
                self._conn.execute("RELEASE SAVEPOINT pv_upsert_batch")
                raise
        return (inserted_new, updated, model_ids)

    # Archive cache & lazy thumbnail queue APIs
    def get_archive_cache_map(self) -> dict[str, tuple[int, int, list[tuple[str, int, int]]]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT archive_path, mtime_ns, size_bytes, entries_json FROM archive_cache"
            ).fetchall()
        result: dict[str, tuple[int, int, list[tuple[str, int, int]]]] = {}
        for r in rows:
            try:
                raw_entries = json.loads(r["entries_json"] or "[]")
                entries = [
                    (str(e[0]), int(e[1]), int(e[2]))
                    for e in raw_entries
                    if isinstance(e, (list, tuple)) and len(e) >= 3
                ]
            except Exception:
                entries = []
            result[str(r["archive_path"])] = (int(r["mtime_ns"]), int(r["size_bytes"]), entries)
        return result

    def upsert_archive_cache_batch(
        self, rows: list[tuple[str, int, int, list[tuple[str, int, int]]]]
    ) -> None:
        if not rows:
            return
        now = time.time()
        payload = [
            (
                str(archive_path),
                int(mtime_ns),
                int(size_bytes),
                json.dumps(
                    [[str(m), int(u), int(c)] for m, u, c in entries],
                    ensure_ascii=False,
                ),
                now,
            )
            for archive_path, mtime_ns, size_bytes, entries in rows
        ]
        with self._lock:
            self._conn.executemany(
                """
                INSERT INTO archive_cache (archive_path, mtime_ns, size_bytes, entries_json, updated_at)
                VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(archive_path) DO UPDATE SET
                    mtime_ns = excluded.mtime_ns,
                    size_bytes = excluded.size_bytes,
                    entries_json = excluded.entries_json,
                    updated_at = excluded.updated_at
                """,
                payload,
            )
            self._conn.commit()

    def claim_pending_thumbnails(
        self, prioritize_ids: list[int] | None = None, limit: int = 32
    ) -> list[dict[str, Any]]:
        lim = int(limit or 0)
        if lim <= 0:
            return []
        prio_ids = list(dict.fromkeys(int(i) for i in (prioritize_ids or [])))
        selected_rows: list[sqlite3.Row] = []
        selected_ids: set[int] = set()

        with self._lock:
            if prio_ids:
                by_id: dict[int, sqlite3.Row] = {}
                for i in range(0, len(prio_ids), 900):
                    chunk = prio_ids[i : i + 900]
                    ph = ",".join("?" for _ in chunk)
                    rows = self._conn.execute(
                        f"SELECT * FROM models WHERE thumb_pending = 1 AND is_missing = 0 AND id IN ({ph})",
                        tuple(chunk),
                    ).fetchall()
                    for r in rows:
                        by_id[int(r["id"])] = r
                for pid in prio_ids:
                    if pid in by_id:
                        selected_rows.append(by_id[pid])
                        selected_ids.add(pid)
                        if len(selected_rows) >= lim:
                            break

            remaining = lim - len(selected_rows)
            if remaining > 0:
                if selected_ids and len(selected_ids) <= 900:
                    ph = ",".join("?" for _ in selected_ids)
                    extra_rows = self._conn.execute(
                        f"SELECT * FROM models WHERE thumb_pending = 1 AND is_missing = 0 AND id NOT IN ({ph}) "
                        "ORDER BY id DESC LIMIT ?",
                        (*selected_ids, remaining),
                    ).fetchall()
                    selected_rows.extend(extra_rows)
                else:
                    fetch_lim = remaining + len(selected_ids)
                    extra_rows = self._conn.execute(
                        "SELECT * FROM models WHERE thumb_pending = 1 AND is_missing = 0 "
                        "ORDER BY id DESC LIMIT ?",
                        (fetch_lim,),
                    ).fetchall()
                    for r in extra_rows:
                        rid = int(r["id"])
                        if rid not in selected_ids:
                            selected_rows.append(r)
                            selected_ids.add(rid)
                            if len(selected_rows) >= lim:
                                break

        return [self._hydrate_row(r) for r in selected_rows]

    def complete_pending_thumbnail(
        self,
        model_id: int,
        *,
        geometry_patch: dict[str, Any] | None = None,
        content_hash: str | None = None,
        expected_path: str | None = None,
        expected_size: int | None = None,
        expected_mtime: int | None = None,
    ) -> bool:
        mid = int(model_id)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, path, size_bytes, mtime_ns, content_hash, dim_x, dim_y, dim_z, extra_meta_json "
                "FROM models WHERE id = ?",
                (mid,),
            ).fetchone()
            if not row:
                return False
            if expected_path is not None and str(row["path"]) != str(expected_path):
                return False
            if expected_size is not None and int(row["size_bytes"] or 0) != int(expected_size):
                return False
            if expected_mtime is not None and int(row["mtime_ns"] or 0) != int(expected_mtime):
                return False

            sets: list[str] = ["thumb_pending = 0"]
            vals: list[Any] = []

            if content_hash and not row["content_hash"]:
                sets.append("content_hash = ?")
                vals.append(str(content_hash))

            if geometry_patch:
                int_fields = ("vertex_count", "face_count", "body_count")
                bool_int_fields = ("is_watertight", "is_point_cloud", "can_render_3d")
                float_fields = ("dim_x", "dim_y", "dim_z", "volume_cm3", "area_cm2")
                str_fields = ("thumb_path", "preview_glb_path")

                for k in int_fields:
                    if k in geometry_patch and geometry_patch[k] is not None:
                        sets.append(f"{k} = ?")
                        vals.append(int(geometry_patch[k]))
                for k in bool_int_fields:
                    if k in geometry_patch and geometry_patch[k] is not None:
                        sets.append(f"{k} = ?")
                        vals.append(int(bool(geometry_patch[k])))
                for k in float_fields:
                    if k in geometry_patch and geometry_patch[k] is not None:
                        sets.append(f"{k} = ?")
                        vals.append(_finite_float(geometry_patch[k]))
                for k in str_fields:
                    if k in geometry_patch and geometry_patch[k] is not None:
                        sets.append(f"{k} = ?")
                        vals.append(str(geometry_patch[k]))

                if any(k in geometry_patch for k in ("dim_x", "dim_y", "dim_z")):
                    dx = _finite_float(geometry_patch.get("dim_x", row["dim_x"]))
                    dy = _finite_float(geometry_patch.get("dim_y", row["dim_y"]))
                    dz = _finite_float(geometry_patch.get("dim_z", row["dim_z"]))
                    dim_min, dim_mid, dim_max = _sorted_dims(dx, dy, dz)
                    geo_hash = compute_geo_hash(dx, dy, dz)
                    sets.extend(["dim_min = ?", "dim_mid = ?", "dim_max = ?", "geo_hash = ?"])
                    vals.extend([dim_min, dim_mid, dim_max, geo_hash])

                if "extra_meta" in geometry_patch and isinstance(geometry_patch["extra_meta"], dict):
                    try:
                        existing_meta = json.loads(row["extra_meta_json"] or "{}")
                        if not isinstance(existing_meta, dict):
                            existing_meta = {}
                    except Exception:
                        existing_meta = {}
                    merged = {**existing_meta, **geometry_patch["extra_meta"]}
                    merged = {k: v for k, v in merged.items() if v is not None}
                    sets.append("extra_meta_json = ?")
                    vals.append(json.dumps(merged, ensure_ascii=False))

            conds = ["id = ?"]
            vals.append(mid)
            if expected_path is not None:
                conds.append("path = ?")
                vals.append(str(expected_path))
            if expected_size is not None:
                conds.append("size_bytes = ?")
                vals.append(int(expected_size))
            if expected_mtime is not None:
                conds.append("mtime_ns = ?")
                vals.append(int(expected_mtime))

            try:
                cur = self._conn.execute(
                    f"UPDATE models SET {', '.join(sets)} WHERE {' AND '.join(conds)}",
                    tuple(vals),
                )
                updated = cur.rowcount > 0
                self._conn.commit()
                if updated:
                    self._invalidate_caches()
                return updated
            except BaseException:
                self._conn.rollback()
                raise

    def count_pending_thumbnails(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM models WHERE thumb_pending = 1 AND is_missing = 0"
            ).fetchone()
            return int(row["c"])

    def update_model_geometry(
        self,
        model_id: int,
        *,
        vertex_count: int,
        face_count: int,
        body_count: int,
        is_watertight: bool,
        is_point_cloud: bool,
        dim_x: float,
        dim_y: float,
        dim_z: float,
        volume_cm3: float,
        area_cm2: float,
        can_render_3d: bool,
        thumb_path: str,
        preview_glb_path: str,
        extra_meta: dict[str, Any],
        expected_path: str | None = None,
        expected_size: int | None = None,
        expected_mtime: int | None = None,
    ) -> dict[str, Any] | None:
        dx = _finite_float(dim_x)
        dy = _finite_float(dim_y)
        dz = _finite_float(dim_z)
        vol = _finite_float(volume_cm3)
        area = _finite_float(area_cm2)
        geo_hash = compute_geo_hash(dx, dy, dz)
        dim_min, dim_mid, dim_max = _sorted_dims(dx, dy, dz)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, path, size_bytes, mtime_ns FROM models WHERE id = ?",
                (int(model_id),),
            ).fetchone()
            if not row:
                return None
            if expected_path is not None and str(row["path"]) != str(expected_path):
                return None
            if expected_size is not None and int(row["size_bytes"] or 0) != int(expected_size):
                return None
            if expected_mtime is not None and int(row["mtime_ns"] or 0) != int(expected_mtime):
                return None
            try:
                self._conn.execute(
                    """
                    UPDATE models SET
                        geo_hash=?, vertex_count=?, face_count=?, body_count=?,
                        is_watertight=?, is_point_cloud=?,
                        dim_x=?, dim_y=?, dim_z=?, dim_min=?, dim_mid=?, dim_max=?, volume_cm3=?, area_cm2=?,
                        can_render_3d=?, thumb_path=?, preview_glb_path=?, extra_meta_json=?
                    WHERE id=?
                    """,
                    (
                        geo_hash,
                        int(vertex_count),
                        int(face_count),
                        int(body_count),
                        int(is_watertight),
                        int(is_point_cloud),
                        dx,
                        dy,
                        dz,
                        dim_min,
                        dim_mid,
                        dim_max,
                        vol,
                        area,
                        int(can_render_3d),
                        thumb_path,
                        preview_glb_path,
                        json.dumps(extra_meta, ensure_ascii=False),
                        int(model_id),
                    ),
                )
                self._conn.commit()
                self._invalidate_caches()
            except BaseException:
                self._conn.rollback()
                raise
        return self.get_model(int(model_id))

    def replace_model_with_draco(
        self,
        model_id: int,
        new_record: dict[str, Any],
        *,
        expected_path: str | None = None,
        expected_size: int | None = None,
        expected_mtime: int | None = None,
    ) -> dict[str, Any] | None:
        """Replace a model's file in-place with its verified .drc version, preserving user metadata & links."""
        now = time.time()
        dx = _finite_float(new_record["dim_x"])
        dy = _finite_float(new_record["dim_y"])
        dz = _finite_float(new_record["dim_z"])
        vol = _finite_float(new_record["volume_cm3"])
        area = _finite_float(new_record["area_cm2"])
        geo_hash = compute_geo_hash(dx, dy, dz)
        dim_min, dim_mid, dim_max = _sorted_dims(dx, dy, dz)
        with self._lock:
            row = self._conn.execute(
                "SELECT id, path, size_bytes, mtime_ns, extra_meta_json FROM models WHERE id = ?",
                (int(model_id),),
            ).fetchone()
            if not row:
                return None
            if expected_path is not None and str(row["path"]) != str(expected_path):
                return None
            if expected_size is not None and int(row["size_bytes"] or 0) != int(expected_size):
                return None
            if expected_mtime is not None and int(row["mtime_ns"] or 0) != int(expected_mtime):
                return None
            try:
                existing_meta = json.loads(row["extra_meta_json"] or "{}")
                if not isinstance(existing_meta, dict):
                    existing_meta = {}
            except Exception:
                existing_meta = {}
            merged_meta = {**existing_meta, **dict(new_record.get("extra_meta") or {})}
            self._conn.execute("SAVEPOINT pv_draco_replace")
            try:
                self._conn.execute(
                    """
                    UPDATE models SET
                        path=?, drive=?, storage_tier=?, filename=?, ext=?, family=?, size_bytes=?, mtime_ns=?,
                        content_hash=?, duplicate_group=NULL, geo_hash=?,
                        vertex_count=?, face_count=?, body_count=?, is_watertight=?, is_point_cloud=?,
                        dim_x=?, dim_y=?, dim_z=?, dim_min=?, dim_mid=?, dim_max=?, volume_cm3=?, area_cm2=?,
                        can_render_3d=?, thumb_path=?, preview_glb_path=?, extra_meta_json=?,
                        indexed_at=?, is_missing=0, is_offline=0
                    WHERE id=?
                    """,
                    (
                        new_record["path"], new_record["drive"], new_record.get("storage_tier", "local"),
                        new_record["filename"], new_record["ext"], new_record["family"],
                        int(new_record["size_bytes"]), int(new_record["mtime_ns"]),
                        new_record.get("content_hash"), geo_hash,
                        int(new_record["vertex_count"]), int(new_record["face_count"]), int(new_record["body_count"]),
                        int(new_record["is_watertight"]), int(new_record["is_point_cloud"]),
                        dx, dy, dz,
                        dim_min, dim_mid, dim_max,
                        vol, area,
                        int(new_record["can_render_3d"]), new_record["thumb_path"], new_record["preview_glb_path"],
                        json.dumps(merged_meta, ensure_ascii=False), now, int(model_id),
                    ),
                )
                self._sync_fts_row_unlocked(int(model_id))
                self._conn.execute("RELEASE SAVEPOINT pv_draco_replace")
                self._conn.commit()
                self._invalidate_caches()
            except BaseException:
                self._conn.execute("ROLLBACK TO SAVEPOINT pv_draco_replace")
                self._conn.execute("RELEASE SAVEPOINT pv_draco_replace")
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise
        try:
            hydrated = self.get_model(int(model_id))
            return hydrated if hydrated is not None else {"id": int(model_id), "path": new_record["path"]}
        except Exception:
            return {"id": int(model_id), "path": new_record["path"]}

    def patch_model_extra_meta(self, model_id: int, patch: dict[str, Any]) -> None:
        with self._lock:
            row = self._conn.execute("SELECT extra_meta_json FROM models WHERE id = ?", (int(model_id),)).fetchone()
            if not row:
                return
            try:
                meta = json.loads(row["extra_meta_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            meta.update(patch)
            self._conn.execute(
                "UPDATE models SET extra_meta_json = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), int(model_id)),
            )
            self._invalidate_caches()
            self._conn.commit()

    def get_model_by_path(self, path_str: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT id FROM models WHERE path = ?", (str(path_str),)).fetchone()
            if not row:
                row = self._conn.execute("SELECT id FROM models WHERE LOWER(path) = LOWER(?)", (str(path_str),)).fetchone()
        if not row:
            return None
        return self.get_model(int(row["id"]))

    def relocate_model_filepath(self, model_id: int, new_filepath: str) -> dict[str, Any] | None:
        """Update a model's physical path in-place, preserving id, notes, tags, favorites, and collections."""
        new_p = Path(new_filepath)
        drive = new_p.drive.upper() if new_p.drive else (
            f"\\\\{new_p.parts[0].lstrip(chr(92))}" if str(new_p).startswith("\\\\") and new_p.parts else "LOCAL"
        )
        with self._lock:
            row = self._conn.execute("SELECT id FROM models WHERE id = ?", (int(model_id),)).fetchone()
            if not row:
                return None
            self._conn.execute(
                """
                UPDATE models SET
                    path=?, drive=?, filename=?, ext=?, is_missing=0, is_offline=0
                WHERE id=?
                """,
                (str(new_p), drive, new_p.name, new_p.suffix.lower(), int(model_id)),
            )
            self._sync_fts_row_unlocked(int(model_id))
            self._invalidate_caches()
            self._conn.commit()
        return self.get_model(int(model_id))

    def get_models_for_ai_batch(
        self,
        scope: str = "unclassified",
        model_ids: list[int] | None = None,
        limit: int = 200,
    ) -> list[dict[str, Any]]:
        lim = max(1, min(500, int(limit or 200)))
        with self._lock:
            if scope == "selection":
                ids = [int(i) for i in (model_ids or [])][:lim]
                if not ids:
                    return []
                ph = ",".join("?" for _ in ids)
                rows = self._conn.execute(
                    f"SELECT id FROM models WHERE id IN ({ph}) AND is_missing = 0 AND is_offline = 0 AND theme_locked = 0",
                    ids,
                ).fetchall()
            elif scope == "all_unlocked":
                rows = self._conn.execute(
                    "SELECT id FROM models WHERE is_missing = 0 AND is_offline = 0 AND theme_locked = 0 ORDER BY id DESC LIMIT ?",
                    (lim,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    """
                    SELECT id FROM models
                    WHERE is_missing = 0 AND is_offline = 0 AND theme_locked = 0
                      AND (theme IN ('general', 'other', '') OR extra_meta_json NOT LIKE '%"ai_vision"%')
                    ORDER BY id DESC LIMIT ?
                    """,
                    (lim,),
                ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            m = self.get_model(int(r["id"]))
            if m is not None:
                out.append(m)
        return out

    def get_models_for_draco_scope(
        self,
        scope: str,
        model_ids: list[int] | None = None,
        drive: str = "",
    ) -> list[dict[str, Any]]:
        cols = (
            "id, path, drive, storage_tier, filename, ext, family, size_bytes, "
            "dim_x, dim_y, dim_z, theme, theme_color, project_name, project_root, is_offline"
        )
        with self._lock:
            if scope == "selection":
                ids = [int(i) for i in (model_ids or [])]
                if not ids:
                    return []
                ph = ",".join("?" for _ in ids)
                rows = self._conn.execute(
                    f"SELECT {cols} FROM models WHERE is_missing = 0 AND id IN ({ph}) ORDER BY size_bytes DESC",
                    tuple(ids),
                ).fetchall()
            elif scope == "drive" and drive.strip():
                rows = self._conn.execute(
                    f"SELECT {cols} FROM models WHERE is_missing = 0 AND UPPER(drive) = UPPER(?) ORDER BY size_bytes DESC",
                    (drive.strip(),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    f"SELECT {cols} FROM models WHERE is_missing = 0 ORDER BY size_bytes DESC"
                ).fetchall()
        return [dict(r) for r in rows]

    def _attach_tag_unlocked(
        self,
        model_id: int,
        tag_name: str,
        is_auto: int,
        tag_cache: dict[str, int] | None = None,
    ) -> None:
        clean = tag_name.strip()
        if not clean:
            return
        tag_id = tag_cache.get(clean) if tag_cache is not None else None
        if tag_id is None:
            self._conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (clean,))
            tag_id = int(self._conn.execute("SELECT id FROM tags WHERE name = ?", (clean,)).fetchone()["id"])
            if tag_cache is not None:
                tag_cache[clean] = tag_id
        self._conn.execute(
            "INSERT OR IGNORE INTO model_tags (model_id, tag_id, is_auto) VALUES (?, ?, ?)",
            (model_id, tag_id, is_auto),
        )

    def recompute_duplicates(self) -> int:
        with self._lock:
            cur1 = self._conn.execute(
                """
                UPDATE models
                SET duplicate_group = NULL
                WHERE duplicate_group IS NOT NULL
                  AND (
                      is_missing = 1
                      OR content_hash IS NULL
                      OR content_hash NOT IN (
                          SELECT content_hash FROM models
                          WHERE is_missing = 0 AND content_hash IS NOT NULL
                          GROUP BY content_hash
                          HAVING COUNT(*) > 1
                      )
                  )
                """
            )
            cur2 = self._conn.execute(
                """
                UPDATE models
                SET duplicate_group = content_hash
                WHERE is_missing = 0
                  AND content_hash IS NOT NULL
                  AND (duplicate_group IS NULL OR duplicate_group != content_hash)
                  AND content_hash IN (
                      SELECT content_hash FROM models
                      WHERE is_missing = 0 AND content_hash IS NOT NULL
                      GROUP BY content_hash
                      HAVING COUNT(*) > 1
                  )
                """
            )
            self._conn.commit()
            if cur1.rowcount > 0 or cur2.rowcount > 0:
                self._invalidate_caches()
            row = self._conn.execute(
                "SELECT COUNT(*) AS c FROM models WHERE is_missing = 0 AND duplicate_group IS NOT NULL"
            ).fetchone()
            return int(row["c"])

    def _hydrate_row(self, row: sqlite3.Row) -> dict[str, Any]:
        d = dict(row)
        try:
            d["extra_meta"] = json.loads(d.pop("extra_meta_json", "{}") or "{}")
        except Exception:
            d["extra_meta"] = {}
        d["is_watertight"] = bool(d["is_watertight"])
        d["is_point_cloud"] = bool(d["is_point_cloud"])
        d["can_render_3d"] = bool(d["can_render_3d"])
        d["is_offline"] = bool(d.get("is_offline", 0))
        d["thumb_pending"] = bool(d.get("thumb_pending", 0))
        d["is_archive_entry"] = "::" in str(d.get("path", ""))
        d["is_parametric"] = str(d.get("ext", "")).lower() in (".scad", ".pycad")
        d["favorite"] = int(d["favorite"])
        d["theme_locked"] = int(d["theme_locked"])
        d["project_locked"] = int(d["project_locked"])
        spec = FORMAT_REGISTRY.get(d["ext"].lower())
        d["format_label"] = spec.label if spec else d["ext"].lstrip(".").upper()
        d["badge_color"] = spec.badge_color if spec else "#64748b"
        d["storage_tier"] = d.get("storage_tier") or "local"
        mtime_ns = int(d.get("mtime_ns") or 0)
        if mtime_ns > 0:
            d["mtime_iso"] = datetime.datetime.fromtimestamp(mtime_ns / 1e9).strftime("%Y-%m-%d %H:%M:%S")
        else:
            d["mtime_iso"] = ""
        d["printer_compat"] = check_printer_compatibility(d["dim_x"], d["dim_y"], d["dim_z"])
        return d

    def _attach_tags_and_collections(self, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not items:
            return items
        ids = [int(it["id"]) for it in items]
        ph = ",".join("?" for _ in ids)
        with self._lock:
            t_rows = self._conn.execute(
                f"SELECT mt.model_id, t.name, mt.is_auto FROM model_tags mt JOIN tags t ON t.id = mt.tag_id WHERE mt.model_id IN ({ph})",
                tuple(ids),
            ).fetchall()
            c_rows = self._conn.execute(
                f"SELECT ci.model_id, c.id, c.name, c.color FROM collection_items ci JOIN collections c ON c.id = ci.collection_id WHERE ci.model_id IN ({ph})",
                tuple(ids),
            ).fetchall()

        tags_by_id: dict[int, list[dict[str, Any]]] = {i: [] for i in ids}
        for r in t_rows:
            tags_by_id[int(r["model_id"])].append({"name": r["name"], "is_auto": bool(r["is_auto"])})
        cols_by_id: dict[int, list[dict[str, Any]]] = {i: [] for i in ids}
        for r in c_rows:
            cols_by_id[int(r["model_id"])].append({"id": int(r["id"]), "name": r["name"], "color": r["color"]})

        for it in items:
            mid = int(it["id"])
            it["tags"] = tags_by_id.get(mid, [])
            it["collections"] = cols_by_id.get(mid, [])
        return items

    def get_model(self, model_id: int) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM models WHERE id = ?", (model_id,)).fetchone()
            if not row:
                return None
            return self._attach_tags_and_collections([self._hydrate_row(row)])[0]

    def query_models(self, filters: dict[str, Any]) -> dict[str, Any]:
        where: list[str] = ["m.is_missing = 0"]
        params: list[Any] = []

        if filters.get("theme"):
            where.append("m.theme = ?")
            params.append(filters["theme"])
        if filters.get("project"):
            where.append("m.project_name = ?")
            params.append(filters["project"])
        if filters.get("drive"):
            where.append("UPPER(m.drive) = UPPER(?)")
            params.append(filters["drive"])
        if filters.get("folder_prefix"):
            raw_fp = str(filters["folder_prefix"]).strip()
            low_fp = raw_fp.lower()
            esc_fp = _escape_sql_like(low_fp)
            if low_fp.endswith(("\\", "/")):
                where.append("py_lower(m.path) LIKE ? ESCAPE '\\'")
                params.append(f"{esc_fp}%")
            else:
                where.append(
                    "(py_lower(m.path) = ? OR py_lower(m.path) LIKE ? ESCAPE '\\' OR py_lower(m.path) LIKE ? ESCAPE '\\')"
                )
                params.extend([low_fp, f"{esc_fp}\\\\%", f"{esc_fp}/%"])
        if filters.get("ext"):
            ext_val = str(filters["ext"]).lower()
            if not ext_val.startswith("."):
                ext_val = f".{ext_val}"
            where.append("m.ext = ?")
            params.append(ext_val)
        if filters.get("family"):
            where.append("m.family = ?")
            params.append(filters["family"])
        if filters.get("favorites_only"):
            where.append("m.favorite = 1")
        if filters.get("duplicates_only"):
            where.append("m.duplicate_group IS NOT NULL")
        if filters.get("watertight_only"):
            where.append("m.is_watertight = 1")
        if filters.get("offline_only"):
            where.append("m.is_offline = 1")
        if filters.get("min_max_dim_mm") is not None and str(filters.get("min_max_dim_mm")) != "":
            where.append("m.dim_max >= ?")
            params.append(float(filters["min_max_dim_mm"]))
        max_dim = filters.get("max_dim_mm")
        if max_dim and len(max_dim) == 3:
            plate = sorted([float(max_dim[0]), float(max_dim[1]), float(max_dim[2])])
            where.append("m.dim_max > 0 AND m.dim_min <= ? AND m.dim_mid <= ? AND m.dim_max <= ?")
            params.extend([plate[0], plate[1], plate[2]])
        if filters.get("recent_days") is not None and str(filters.get("recent_days")) != "":
            cutoff = time.time() - (float(filters["recent_days"]) * 86400.0)
            where.append("m.indexed_at >= ?")
            params.append(cutoff)
        if filters.get("collection_id"):
            where.append("EXISTS (SELECT 1 FROM collection_items ci WHERE ci.model_id = m.id AND ci.collection_id = ?)")
            params.append(int(filters["collection_id"]))
        if filters.get("tag"):
            where.append(
                "EXISTS (SELECT 1 FROM model_tags mt JOIN tags t ON t.id = mt.tag_id "
                "WHERE mt.model_id = m.id AND LOWER(t.name) = LOWER(?))"
            )
            params.append(str(filters["tag"]))

        sort_key = str(filters.get("sort") or "recent")
        order_map = {
            "recent": "m.indexed_at DESC, m.id DESC",
            "name_asc": "LOWER(m.filename) ASC",
            "size_desc": "m.size_bytes DESC",
            "faces_desc": "m.face_count DESC",
            "volume_desc": "m.volume_cm3 DESC",
        }
        order_sql = order_map.get(sort_key, order_map["recent"])
        offset = max(0, int(filters.get("offset") or 0))
        limit = max(1, min(1000, int(filters.get("limit") or 120)))

        q = str(filters.get("q") or "").strip()
        rows: list[sqlite3.Row] = []
        total = 0
        if q:
            fts_expr = _build_fts5_match_expr(q)
            used_fts = False
            if fts_expr:
                fts_where = [*where, "m.id IN (SELECT rowid FROM models_fts WHERE models_fts MATCH ?)"]
                fts_params = [*params, fts_expr]
                fts_where_sql = " AND ".join(fts_where)
                try:
                    with self._lock:
                        total = int(
                            self._conn.execute(
                                f"SELECT COUNT(*) AS c FROM models m WHERE {fts_where_sql}",
                                tuple(fts_params),
                            ).fetchone()["c"]
                        )
                        rows = self._conn.execute(
                            f"SELECT m.* FROM models m WHERE {fts_where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                            (*fts_params, limit, offset),
                        ).fetchall()
                    used_fts = True
                except sqlite3.OperationalError:
                    used_fts = False

            if not used_fts:
                like_where = list(where)
                like_params = list(params)
                for token in q.split():
                    like = f"%{token.lower()}%"
                    like_where.append(
                        "(LOWER(m.filename) LIKE ? OR LOWER(m.project_name) LIKE ? OR LOWER(m.theme) LIKE ? "
                        "OR LOWER(m.ext) LIKE ? OR LOWER(m.path) LIKE ? OR LOWER(m.notes) LIKE ? "
                        "OR EXISTS (SELECT 1 FROM model_tags mt JOIN tags t ON t.id = mt.tag_id "
                        "WHERE mt.model_id = m.id AND LOWER(t.name) LIKE ?))"
                    )
                    like_params.extend([like, like, like, like, like, like, like])
                like_where_sql = " AND ".join(like_where)
                with self._lock:
                    total = int(
                        self._conn.execute(
                            f"SELECT COUNT(*) AS c FROM models m WHERE {like_where_sql}",
                            tuple(like_params),
                        ).fetchone()["c"]
                    )
                    rows = self._conn.execute(
                        f"SELECT m.* FROM models m WHERE {like_where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                        (*like_params, limit, offset),
                    ).fetchall()
        else:
            where_sql = " AND ".join(where)
            with self._lock:
                total = int(
                    self._conn.execute(
                        f"SELECT COUNT(*) AS c FROM models m WHERE {where_sql}",
                        tuple(params),
                    ).fetchone()["c"]
                )
                rows = self._conn.execute(
                    f"SELECT m.* FROM models m WHERE {where_sql} ORDER BY {order_sql} LIMIT ? OFFSET ?",
                    (*params, limit, offset),
                ).fetchall()

        page_items = self._attach_tags_and_collections([self._hydrate_row(r) for r in rows])

        return {
            "items": page_items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "facets": self.get_sidebar_facets(),
        }

    def get_sidebar_facets(self) -> dict[str, Any]:
        with self._lock:
            if self._facets_cache is not None and self._facets_cache[0] == self._cache_version:
                return dict(self._facets_cache[1])
            ver = self._cache_version
            agg = self._conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN favorite = 1 THEN 1 ELSE 0 END), 0) AS favs,
                    COALESCE(SUM(CASE WHEN duplicate_group IS NOT NULL THEN 1 ELSE 0 END), 0) AS dups,
                    COUNT(DISTINCT project_name) AS projs
                FROM models
                WHERE is_missing = 0
                """
            ).fetchone()
            total = int(agg["total"])
            favs = int(agg["favs"])
            dups = int(agg["dups"])
            projs = int(agg["projs"])
            t_rows = self._conn.execute(
                "SELECT theme, theme_color, COUNT(*) AS count FROM models WHERE is_missing = 0 GROUP BY theme ORDER BY count DESC, theme ASC"
            ).fetchall()
            f_rows = self._conn.execute(
                "SELECT ext, family, COUNT(*) AS count FROM models WHERE is_missing = 0 GROUP BY ext ORDER BY count DESC, ext ASC"
            ).fetchall()
            d_rows = self._conn.execute(
                "SELECT drive, COUNT(*) AS count, SUM(size_bytes) AS bytes FROM models WHERE is_missing = 0 GROUP BY drive ORDER BY drive ASC"
            ).fetchall()
            c_rows = self._conn.execute(
                "SELECT c.id, c.name, c.color, c.description, COUNT(ci.model_id) AS count "
                "FROM collections c LEFT JOIN collection_items ci ON ci.collection_id = c.id "
                "GROUP BY c.id ORDER BY c.name ASC"
            ).fetchall()
            smart_views = self.list_smart_views()

            formats = []
            for r in f_rows:
                spec = FORMAT_REGISTRY.get(r["ext"].lower())
                formats.append({
                    "ext": r["ext"],
                    "label": spec.label if spec else r["ext"].lstrip(".").upper(),
                    "family": r["family"],
                    "badge_color": spec.badge_color if spec else "#64748b",
                    "count": int(r["count"]),
                })

            result = {
                "total_models": total,
                "favorites_count": favs,
                "duplicates_count": dups,
                "projects_count": projs,
                "themes": [{"theme": r["theme"], "color": r["theme_color"], "count": int(r["count"])} for r in t_rows],
                "formats": formats,
                "drives": [{"drive": r["drive"], "count": int(r["count"]), "size_bytes": int(r["bytes"] or 0)} for r in d_rows],
                "collections": [dict(r) for r in c_rows],
                "smart_views": smart_views,
            }
            if self._cache_version == ver:
                self._facets_cache = (ver, result)
            return dict(result)

    def update_model_user_fields(
        self,
        model_id: int,
        *,
        theme: str | None = None,
        project_name: str | None = None,
        favorite: bool | None = None,
        rating: int | None = None,
        notes: str | None = None,
        add_tags: list[str] | None = None,
        remove_tags: list[str] | None = None,
    ) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT id FROM models WHERE id = ?", (model_id,)).fetchone()
            if not row:
                return None
            sets: list[str] = []
            vals: list[Any] = []
            if theme is not None:
                tdef = THEME_MAP.get(theme)
                sets.extend(["theme = ?", "theme_color = ?", "theme_locked = 1"])
                vals.extend([theme, tdef.color if tdef else "#6366f1"])
            if project_name is not None:
                sets.extend(["project_name = ?", "project_locked = 1"])
                vals.append(project_name.strip() or "Fichiers indépendants")
            if favorite is not None:
                sets.append("favorite = ?")
                vals.append(1 if favorite else 0)
            if rating is not None:
                sets.append("rating = ?")
                vals.append(max(0, min(5, int(rating))))
            if notes is not None:
                sets.append("notes = ?")
                vals.append(str(notes))

            if sets:
                vals.append(model_id)
                self._conn.execute(f"UPDATE models SET {', '.join(sets)} WHERE id = ?", tuple(vals))

            if add_tags:
                for t in add_tags:
                    self._attach_tag_unlocked(model_id, t, is_auto=0)
            if remove_tags:
                for t in remove_tags:
                    self._conn.execute(
                        "DELETE FROM model_tags WHERE model_id = ? AND tag_id IN (SELECT id FROM tags WHERE LOWER(name) = LOWER(?))",
                        (model_id, t.strip()),
                    )
            self._sync_fts_row_unlocked(model_id)
            self._invalidate_caches()
            self._conn.commit()
        return self.get_model(model_id)

    def batch_update_models(self, model_ids: list[int], action: str, payload: dict[str, Any]) -> dict[str, Any]:
        updated = 0
        for mid in model_ids:
            mid_int = int(mid)
            if action == "set_theme" and payload.get("theme"):
                if self.update_model_user_fields(mid_int, theme=str(payload["theme"])):
                    updated += 1
            elif action == "set_project" and payload.get("project_name"):
                if self.update_model_user_fields(mid_int, project_name=str(payload["project_name"])):
                    updated += 1
            elif action == "add_tag" and payload.get("tag"):
                if self.update_model_user_fields(mid_int, add_tags=[str(payload["tag"])]):
                    updated += 1
            elif action == "set_favorite":
                if self.update_model_user_fields(mid_int, favorite=bool(payload.get("favorite", True))):
                    updated += 1
            elif action == "add_to_collection" and payload.get("collection_id"):
                self.add_items_to_collection(int(payload["collection_id"]), [mid_int])
                updated += 1
        return {"updated": updated, "action": action}

    def get_projects_summary(self) -> list[dict[str, Any]]:
        with self._lock:
            if self._projects_cache is not None and self._projects_cache[0] == self._cache_version:
                return [dict(item) for item in self._projects_cache[1]]
            ver = self._cache_version
            proj_rows = self._conn.execute(
                """
                SELECT
                    project_name,
                    MIN(project_root) AS project_root,
                    MIN(drive) AS drive,
                    COUNT(*) AS model_count,
                    COALESCE(SUM(size_bytes), 0) AS total_size_bytes,
                    GROUP_CONCAT(DISTINCT ext) AS exts_csv
                FROM models
                WHERE is_missing = 0
                GROUP BY project_name
                ORDER BY model_count DESC, LOWER(project_name) ASC
                """
            ).fetchall()
            theme_rows = self._conn.execute(
                """
                SELECT project_name, theme, theme_color, COUNT(*) AS cnt
                FROM models
                WHERE is_missing = 0
                GROUP BY project_name, theme
                ORDER BY project_name ASC, cnt DESC, theme ASC
                """
            ).fetchall()
            preview_rows = self._conn.execute(
                """
                SELECT project_name, id
                FROM (
                    SELECT project_name, id,
                           ROW_NUMBER() OVER (PARTITION BY project_name ORDER BY id ASC) AS rn
                    FROM models
                    WHERE is_missing = 0
                )
                WHERE rn <= 4
                ORDER BY project_name ASC, id ASC
                """
            ).fetchall()

        dom_themes: dict[str, tuple[str, str]] = {}
        for tr in theme_rows:
            pname = tr["project_name"]
            if pname not in dom_themes:
                dom_themes[pname] = (str(tr["theme"]), str(tr["theme_color"] or "#6366f1"))

        previews_by_proj: dict[str, list[int]] = {}
        for pr in preview_rows:
            previews_by_proj.setdefault(pr["project_name"], []).append(int(pr["id"]))

        result: list[dict[str, Any]] = []
        for r in proj_rows:
            pname = r["project_name"]
            exts_raw = str(r["exts_csv"] or "").split(",")
            formats = sorted({
                (FORMAT_REGISTRY.get(e.lower()).label if FORMAT_REGISTRY.get(e.lower()) else e.lstrip(".").upper())
                for e in exts_raw
                if e
            })
            dom_theme, theme_color = dom_themes.get(pname, ("À classer / Divers", "#6366f1"))
            result.append({
                "project_name": pname,
                "project_root": r["project_root"],
                "drive": r["drive"],
                "model_count": int(r["model_count"]),
                "total_size_bytes": int(r["total_size_bytes"] or 0),
                "formats": formats,
                "dominant_theme": dom_theme,
                "theme_color": theme_color,
                "preview_model_ids": previews_by_proj.get(pname, []),
            })

        with self._lock:
            if self._cache_version == ver:
                self._projects_cache = (ver, result)
        return [dict(item) for item in result]

    def get_duplicates_summary(
        self,
        strategy: str = "nas_first",
        limit_groups: int = 500,
        limit_geo_groups: int = 300,
    ) -> dict[str, Any]:
        tier_weights_map = {
            "nas_first": {"nas": 400, "local": 260, "cloud": 220, "removable": 120},
            "security_first": {"nas": 400, "cloud": 340, "local": 220, "removable": 120},
            "local_first": {"local": 400, "nas": 320, "cloud": 200, "removable": 120},
        }
        weights = tier_weights_map.get(strategy, tier_weights_map["nas_first"])
        noisy_tokens = ("backup", "sauvegarde", "copy", "copie", "downloads", "telechargements", "temp", "tmp", "old", "ancien")
        lim_g = max(0, int(limit_groups))
        lim_geo = max(0, int(limit_geo_groups))

        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM models WHERE is_missing = 0 AND duplicate_group IS NOT NULL ORDER BY size_bytes DESC, duplicate_group ASC"
            ).fetchall()
            geo_bucket_rows = self._conn.execute(
                """
                SELECT geo_hash, MAX(size_bytes) AS max_size
                FROM models
                WHERE is_missing = 0 AND geo_hash IS NOT NULL
                GROUP BY geo_hash
                HAVING COUNT(*) BETWEEN 2 AND 40
                   AND (COUNT(content_hash) < COUNT(*) OR COUNT(DISTINCT content_hash) > 1)
                ORDER BY max_size DESC, geo_hash ASC
                """
            ).fetchall()

            total_geometric_groups = len(geo_bucket_rows)
            selected_geo_hashes = [str(r["geo_hash"]) for r in geo_bucket_rows[:lim_geo]]
            geo_rows: list[sqlite3.Row] = []
            for i in range(0, len(selected_geo_hashes), 900):
                chunk = selected_geo_hashes[i : i + 900]
                ph = ",".join("?" for _ in chunk)
                geo_rows.extend(
                    self._conn.execute(
                        f"SELECT * FROM models WHERE is_missing = 0 AND geo_hash IN ({ph}) ORDER BY size_bytes DESC, id ASC",
                        tuple(chunk),
                    ).fetchall()
                )

        groups_map: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            h = self._hydrate_row(r)
            groups_map.setdefault(str(h["duplicate_group"]), []).append(h)

        all_groups: list[dict[str, Any]] = []
        total_wasted = 0
        wasted_by_drive: dict[str, int] = {}
        auto_quarantine_ids: list[int] = []
        for dhash, items in groups_map.items():
            if len(items) < 2:
                continue
            size_b = int(items[0]["size_bytes"])
            wasted = size_b * (len(items) - 1)
            total_wasted += wasted

            # Score each copy to recommend the safest/best keeper
            scored: list[tuple[float, dict[str, Any]]] = []
            for it in items:
                tier = it.get("storage_tier", "local")
                score = float(weights.get(tier, 150))
                low_path = it["path"].lower()
                is_noisy = any(tok in low_path for tok in noisy_tokens)
                if not is_noisy:
                    score += 45.0
                if it.get("favorite"):
                    score += 30.0
                # Slight tie-breaker toward newer valid mtime
                score += min(10.0, float(it.get("mtime_ns", 0)) / 1e18)
                can_q = (not bool(it.get("is_offline"))) and ("::" not in str(it.get("path") or ""))
                it["can_quarantine"] = can_q
                it["keep_score"] = round(score, 1)
                it["recommended_keep"] = False
                it["keep_reason_key"] = ""
                scored.append((score, it))

            scored.sort(key=lambda pair: pair[0], reverse=True)
            best = scored[0][1]
            best["recommended_keep"] = True
            btier = best.get("storage_tier", "local")
            if btier == "nas":
                best["keep_reason_key"] = "dup_reason_nas"
            elif btier == "cloud":
                best["keep_reason_key"] = "dup_reason_cloud"
            elif btier == "local":
                best["keep_reason_key"] = "dup_reason_local"
            else:
                best["keep_reason_key"] = "dup_reason_structured"

            keeper_safe = bool(best.get("can_quarantine"))
            for _sc, non_keeper in scored[1:]:
                drv = str(non_keeper.get("drive") or "")
                wasted_by_drive[drv] = wasted_by_drive.get(drv, 0) + int(non_keeper.get("size_bytes") or 0)
                if keeper_safe and bool(non_keeper.get("can_quarantine")):
                    auto_quarantine_ids.append(int(non_keeper["id"]))

            has_cloud = any(it.get("storage_tier") == "cloud" for it in items)
            all_groups.append({
                "hash": dhash,
                "count": len(items),
                "size_bytes": size_b,
                "wasted_bytes": wasted,
                "strategy": strategy,
                "has_cloud_copy": has_cloud,
                "items": [pair[1] for pair in scored],
            })

        all_groups.sort(key=lambda g: (-int(g["wasted_bytes"]), str(g["hash"])))
        total_groups = len(all_groups)
        groups = all_groups[:lim_g]

        geo_map: dict[str, list[dict[str, Any]]] = {}
        for r in geo_rows:
            gh_item = self._hydrate_row(r)
            geo_map.setdefault(str(gh_item["geo_hash"]), []).append(gh_item)

        geometric_groups: list[dict[str, Any]] = []
        for ghash in selected_geo_hashes:
            gitems = geo_map.get(ghash, [])
            if len(gitems) < 2:
                continue
            d0, d1, d2 = sorted([float(gitems[0]["dim_x"]), float(gitems[0]["dim_y"]), float(gitems[0]["dim_z"])])
            formats = sorted({str(it.get("format_label") or it["ext"].lstrip(".").upper()) for it in gitems})
            geometric_groups.append({
                "geo_hash": ghash,
                "count": len(gitems),
                "formats": formats,
                "dims_mm": f"{round(d0)}×{round(d1)}×{round(d2)} mm",
                "items": gitems,
            })

        return {
            "groups": groups,
            "total_groups": total_groups,
            "shown_groups": len(groups),
            "truncated_groups": total_groups > len(groups),
            "total_wasted_bytes": total_wasted,
            "wasted_by_drive": wasted_by_drive,
            "auto_quarantine_ids": auto_quarantine_ids,
            "geometric_groups": geometric_groups,
            "total_geometric_groups": total_geometric_groups,
            "strategy": strategy,
        }

    def quarantine_models(
        self,
        model_ids: list[int],
        quarantine_dir: Path,
        *,
        verify_duplicates: bool = False,
    ) -> dict[str, Any]:
        """Safely move selected redundant copies to quarantine folder and hide from active index."""
        qdir = Path(quarantine_dir)
        qdir.mkdir(parents=True, exist_ok=True)
        moved = 0
        items: list[dict[str, str]] = []
        with self._quarantine_lock:
            for mid in model_ids:
                m = self.get_model(int(mid))
                if not m:
                    continue
                src = Path(m["path"])
                if not src.is_file():
                    continue

                if verify_duplicates:
                    try:
                        st_now = src.stat()
                    except OSError:
                        continue
                    if int(st_now.st_size) != int(m.get("size_bytes") or 0):
                        continue
                    expected_hash = str(m.get("content_hash") or "")
                    dup_group = str(m.get("duplicate_group") or "")
                    if not expected_hash or not dup_group:
                        continue
                    actual_hash = _compute_file_blake2b(src)
                    if actual_hash != expected_hash:
                        continue
                    # Ensure at least one other live copy on disk still matches size & hash
                    with self._lock:
                        peers = self._conn.execute(
                            "SELECT id, path, size_bytes FROM models "
                            "WHERE is_missing = 0 AND duplicate_group = ? AND id != ?",
                            (dup_group, int(mid)),
                        ).fetchall()
                    keeper_verified = False
                    for peer in peers:
                        p_str = str(peer["path"] or "")
                        if "::" in p_str:
                            continue
                        peer_p = Path(p_str)
                        try:
                            if not peer_p.is_file():
                                continue
                            if os.path.samefile(src, peer_p):
                                continue
                            if int(peer_p.stat().st_size) != int(st_now.st_size):
                                continue
                        except OSError:
                            continue
                        if _compute_file_blake2b(peer_p) == expected_hash:
                            keeper_verified = True
                            break
                    if not keeper_verified:
                        continue

                idx = 0
                while True:
                    dest = qdir / (f"{m['id']}_{src.name}" if idx == 0 else f"{m['id']}_{src.stem}_{idx}{src.suffix}")
                    try:
                        fd = os.open(str(dest), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                        os.close(fd)
                        break
                    except FileExistsError:
                        idx += 1

                shutil.move(str(src), str(dest))
                try:
                    with self._lock:
                        self._conn.execute("SAVEPOINT pv_quarantine_one")
                        try:
                            meta = dict(m.get("extra_meta", {}))
                            meta["quarantined_to"] = str(dest)
                            meta.setdefault("quarantined_original_path", str(m["path"]))
                            self._conn.execute(
                                "UPDATE models SET is_missing = 1, duplicate_group = NULL, extra_meta_json = ? WHERE id = ?",
                                (json.dumps(meta, ensure_ascii=False), int(mid)),
                            )
                            self._sync_fts_row_unlocked(int(mid))
                            self._conn.execute("RELEASE SAVEPOINT pv_quarantine_one")
                            self._conn.commit()
                            self._invalidate_caches()
                        except BaseException:
                            self._conn.execute("ROLLBACK TO SAVEPOINT pv_quarantine_one")
                            self._conn.execute("RELEASE SAVEPOINT pv_quarantine_one")
                            if self._conn.in_transaction:
                                self._conn.rollback()
                            raise
                except BaseException:
                    # Compensate filesystem move if DB update failed
                    try:
                        if dest.is_file() and not src.exists():
                            shutil.move(str(dest), str(src))
                    except OSError:
                        pass
                    raise
                moved += 1
                items.append({"model_id": str(mid), "from": str(src), "to": str(dest)})
        self.recompute_duplicates()
        return {"quarantined": moved, "items": items}

    def list_quarantined_models(self) -> list[dict[str, Any]]:
        """List models previously moved to quarantine along with on-disk availability."""
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT id, filename, path, drive, size_bytes, extra_meta_json
                FROM models
                WHERE is_missing = 1 AND extra_meta_json LIKE '%"quarantined_to"%'
                ORDER BY id DESC
                """
            ).fetchall()

        result: list[dict[str, Any]] = []
        for r in rows:
            try:
                meta = json.loads(r["extra_meta_json"] or "{}")
                if not isinstance(meta, dict):
                    meta = {}
            except Exception:
                meta = {}
            q_to = str(meta.get("quarantined_to") or "")
            if not q_to:
                continue
            orig_path = str(meta.get("quarantined_original_path") or r["path"])
            try:
                exists = Path(q_to).is_file()
            except OSError:
                exists = False
            result.append({
                "id": int(r["id"]),
                "filename": str(r["filename"]),
                "original_path": orig_path,
                "quarantined_to": q_to,
                "drive": str(r["drive"]),
                "size_bytes": int(r["size_bytes"] or 0),
                "file_exists": exists,
            })
        return result

    def restore_quarantined_models(self, model_ids: list[int]) -> dict[str, Any]:
        """Restore quarantined models back to their original paths (or *_restored on collision)."""
        restored = 0
        items: list[dict[str, Any]] = []
        for raw_mid in model_ids:
            mid = int(raw_mid)
            m = self.get_model(mid)
            if not m:
                continue
            meta = dict(m.get("extra_meta") or {})
            q_to = str(meta.get("quarantined_to") or "")
            if not q_to:
                continue
            q_src = Path(q_to)
            try:
                if not q_src.is_file():
                    continue
            except OSError:
                continue

            orig_target_str = str(meta.get("quarantined_original_path") or m["path"])
            target = Path(orig_target_str)
            target.parent.mkdir(parents=True, exist_ok=True)
            dest = target
            if dest.exists():
                dest = target.with_name(f"{target.stem}_restored{target.suffix}")
                counter = 2
                while dest.exists():
                    dest = target.with_name(f"{target.stem}_restored_{counter}{target.suffix}")
                    counter += 1

            shutil.move(str(q_src), str(dest))
            meta.pop("quarantined_to", None)
            meta.pop("quarantined_original_path", None)
            with self._lock:
                self._conn.execute(
                    """
                    UPDATE models
                    SET path = ?, filename = ?, is_missing = 0, extra_meta_json = ?
                    WHERE id = ?
                    """,
                    (str(dest), dest.name, json.dumps(meta, ensure_ascii=False), mid),
                )
                self._sync_fts_row_unlocked(mid)
                self._invalidate_caches()
                self._conn.commit()
            restored += 1
            items.append({
                "model_id": mid,
                "from": str(q_src),
                "to": str(dest),
                "filename": dest.name,
            })

        self.recompute_duplicates()
        return {"restored": restored, "items": items}

    def update_model_ai_meta(self, model_id: int, ai_result: dict[str, Any], apply_theme: bool = False) -> dict[str, Any] | None:
        m = self.get_model(model_id)
        if not m:
            return None
        meta = dict(m.get("extra_meta", {}))
        meta["ai_provider"] = ai_result.get("provider", "free_geometry")
        meta["ai_shape_en"] = ai_result.get("shape_en", "")
        meta["ai_shape_fr"] = ai_result.get("shape_fr", "")
        meta["ai_confidence"] = ai_result.get("confidence", 0.0)
        with self._lock:
            self._conn.execute(
                "UPDATE models SET extra_meta_json = ? WHERE id = ?",
                (json.dumps(meta, ensure_ascii=False), model_id),
            )
            self._invalidate_caches()
            self._conn.commit()
        if apply_theme:
            return self.update_model_user_fields(
                model_id,
                theme=ai_result.get("theme"),
                add_tags=ai_result.get("tags", []),
            )
        return self.get_model(model_id)

    def get_dashboard_summary(self) -> dict[str, Any]:
        with self._lock:
            if self._dashboard_cache is not None and self._dashboard_cache[0] == self._cache_version:
                return dict(self._dashboard_cache[1])
            ver = self._cache_version
            facets = self.get_sidebar_facets()
            totals_row = self._conn.execute(
                "SELECT COALESCE(SUM(size_bytes), 0) AS s, COALESCE(SUM(face_count), 0) AS f FROM models WHERE is_missing = 0"
            ).fetchone()
            total_bytes = int(totals_row["s"])
            total_faces = int(totals_row["f"])

            wasted_row = self._conn.execute(
                """
                SELECT COALESCE(SUM(size_bytes * (cnt - 1)), 0) AS wasted
                FROM (
                    SELECT duplicate_group, MIN(size_bytes) AS size_bytes, COUNT(*) AS cnt
                    FROM models
                    WHERE +is_missing = 0 AND duplicate_group IS NOT NULL
                    GROUP BY duplicate_group
                    HAVING COUNT(*) > 1
                )
                """
            ).fetchone()
            wasted_bytes = int(wasted_row["wasted"]) if wasted_row else 0

            proj_rows = self._conn.execute(
                """
                SELECT project_name, MIN(project_root) AS project_root, MIN(drive) AS drive,
                       COUNT(*) AS model_count, COALESCE(SUM(size_bytes), 0) AS total_size_bytes
                FROM models
                WHERE is_missing = 0
                GROUP BY project_name
                ORDER BY model_count DESC, LOWER(project_name) ASC
                LIMIT 6
                """
            ).fetchall()

            top_projects: list[dict[str, Any]] = []
            for pr in proj_rows:
                pname = pr["project_name"]
                dom_row = self._conn.execute(
                    """
                    SELECT theme, theme_color, COUNT(*) AS c
                    FROM models
                    WHERE +is_missing = 0 AND project_name = ?
                    GROUP BY theme
                    ORDER BY c DESC, theme ASC
                    LIMIT 1
                    """,
                    (pname,),
                ).fetchone()
                ext_rows = self._conn.execute(
                    "SELECT DISTINCT ext FROM models WHERE +is_missing = 0 AND project_name = ?",
                    (pname,),
                ).fetchall()
                prev_rows = self._conn.execute(
                    "SELECT id FROM models WHERE +is_missing = 0 AND project_name = ? ORDER BY id ASC LIMIT 4",
                    (pname,),
                ).fetchall()
                fmts = sorted({
                    (FORMAT_REGISTRY.get(er["ext"].lower()).label if FORMAT_REGISTRY.get(er["ext"].lower()) else er["ext"].lstrip(".").upper())
                    for er in ext_rows
                })
                top_projects.append({
                    "project_name": pname,
                    "project_root": pr["project_root"],
                    "drive": pr["drive"],
                    "model_count": int(pr["model_count"]),
                    "total_size_bytes": int(pr["total_size_bytes"]),
                    "formats": fmts,
                    "dominant_theme": dom_row["theme"] if dom_row else "À classer / Divers",
                    "theme_color": dom_row["theme_color"] if dom_row else "#6366f1",
                    "preview_model_ids": [int(r["id"]) for r in prev_rows],
                })

            recent_rows = self._conn.execute(
                "SELECT * FROM models WHERE is_missing = 0 ORDER BY indexed_at DESC, id DESC LIMIT 8"
            ).fetchall()
            last_scan_row = self._conn.execute(
                "SELECT * FROM scan_history ORDER BY id DESC LIMIT 1"
            ).fetchone()
            recent = self._attach_tags_and_collections([self._hydrate_row(r) for r in recent_rows])
            last_scan = None
            if last_scan_row:
                st_ts = float(last_scan_row["started_at"])
                fin_ts = float(last_scan_row["finished_at"])
                last_scan = {
                    "roots": json.loads(last_scan_row["roots_json"] or "[]"),
                    "started_at_iso": datetime.datetime.fromtimestamp(st_ts).strftime("%Y-%m-%d %H:%M:%S") if st_ts > 0 else "",
                    "finished_at_iso": datetime.datetime.fromtimestamp(fin_ts).strftime("%Y-%m-%d %H:%M:%S") if fin_ts > 0 else "",
                    "elapsed_sec": round(max(0.0, fin_ts - st_ts), 2),
                    "matched_3d": int(last_scan_row["matched_3d"]),
                    "status": last_scan_row["status"],
                }
            result = {
                "total_models": facets["total_models"],
                "total_size_bytes": total_bytes,
                "total_faces": total_faces,
                "projects_count": facets["projects_count"],
                "favorites_count": facets["favorites_count"],
                "duplicates_count": facets["duplicates_count"],
                "wasted_bytes": wasted_bytes,
                "themes": facets["themes"],
                "formats": facets["formats"],
                "drives": facets["drives"],
                "top_projects": top_projects,
                "recent_models": recent,
                "last_scan": last_scan,
                "builtin_themes": [
                    {"label": t.label_fr, "label_en": t.label_en, "color": t.color, "icon": t.icon}
                    for t in BUILTIN_THEMES
                ],
            }
            if self._cache_version == ver:
                self._dashboard_cache = (ver, result)
            return dict(result)

    # Collections CRUD
    def list_collections(self) -> list[dict[str, Any]]:
        return self.get_sidebar_facets()["collections"]

    def create_collection(self, name: str, color: str = "#6366f1", description: str = "") -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO collections (name, color, description, created_at) VALUES (?, ?, ?, ?)",
                (name.strip(), color, description.strip(), time.time()),
            )
            self._invalidate_caches()
            self._conn.commit()
            cid = int(cur.lastrowid)
        return {"id": cid, "name": name.strip(), "color": color, "description": description.strip(), "count": 0}

    def delete_collection(self, collection_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
            self._invalidate_caches()
            self._conn.commit()
            return cur.rowcount > 0

    def add_items_to_collection(self, collection_id: int, model_ids: list[int]) -> int:
        added = 0
        now = time.time()
        with self._lock:
            for mid in model_ids:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO collection_items (collection_id, model_id, added_at) VALUES (?, ?, ?)",
                    (collection_id, int(mid), now),
                )
                added += cur.rowcount
            self._invalidate_caches()
            self._conn.commit()
        return added

    # Theme Rules CRUD & Reclassification
    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM theme_rules ORDER BY priority DESC, id DESC").fetchall()
            return [dict(r) for r in rows]

    def create_rule(self, pattern_type: str, pattern: str, target_theme: str, priority: int = 80) -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO theme_rules (pattern_type, pattern, target_theme, priority, created_at) VALUES (?, ?, ?, ?, ?)",
                (pattern_type, pattern.strip(), target_theme.strip(), int(priority), time.time()),
            )
            self._invalidate_caches()
            self._conn.commit()
            rid = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM theme_rules WHERE id = ?", (rid,)).fetchone()
            return dict(row)

    def delete_rule(self, rule_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM theme_rules WHERE id = ?", (rule_id,))
            self._invalidate_caches()
            self._conn.commit()
            return cur.rowcount > 0

    def reclassify_unlocked_models(self, classifier_fn: Callable[[Path, dict[str, Any], list[dict[str, Any]]], Any]) -> int:
        rules = self.list_rules()
        updated = 0
        with self._lock:
            rows = self._conn.execute("SELECT * FROM models WHERE is_missing = 0 AND theme_locked = 0").fetchall()
            for r in rows:
                d = self._hydrate_row(r)
                res = classifier_fn(Path(d["path"]), d, rules)
                self._conn.execute(
                    "UPDATE models SET theme = ?, theme_color = ? WHERE id = ?",
                    (res.theme, res.theme_color, d["id"]),
                )
                self._sync_fts_row_unlocked(int(d["id"]))
                updated += 1
            self._invalidate_caches()
            self._conn.commit()
        return updated

    def get_folder_tree(self, drive: str = "", prefix: str = "") -> dict[str, Any]:
        """Build hierarchical folder explorer breadcrumbs and immediate child directory counts."""
        clean_drive = str(drive or "").strip()
        raw_prefix = str(prefix or "").strip()

        with self._lock:
            if clean_drive:
                rows = self._conn.execute(
                    "SELECT path FROM models WHERE is_missing = 0 AND UPPER(drive) = UPPER(?)",
                    (clean_drive,),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT path FROM models WHERE is_missing = 0"
                ).fetchall()

        dir_counts: Counter[str] = Counter()
        for r in rows:
            raw_p = str(r["path"])
            sep_idx = raw_p.find("::")
            disk_str = raw_p[:sep_idx] if sep_idx != -1 else raw_p
            parent_dir = os.path.dirname(disk_str)
            if parent_dir:
                dir_counts[parent_dir] += 1

        dir_parts_weighted: list[tuple[tuple[str, ...], int]] = []
        for parent_dir, cnt in dir_counts.items():
            parts = Path(parent_dir).parts
            if parts:
                dir_parts_weighted.append((parts, cnt))

        if not dir_parts_weighted:
            return {"drive": clean_drive, "prefix": raw_prefix, "breadcrumbs": [], "folders": []}

        if raw_prefix:
            p_parts = Path(raw_prefix).parts
            p_low = tuple(seg.lower() for seg in p_parts)
            matching = [
                (mp, cnt) for mp, cnt in dir_parts_weighted
                if len(mp) >= len(p_low) and tuple(s.lower() for s in mp[: len(p_low)]) == p_low
            ]
        else:
            p_parts = ()
            matching = list(dir_parts_weighted)
            # Auto-collapse single-root ancestor chains when no explicit prefix was requested
            while matching:
                depth = len(p_parts)
                direct_here = sum(cnt for mp, cnt in matching if len(mp) == depth)
                children = {mp[depth].lower(): mp[depth] for mp, _cnt in matching if len(mp) > depth}
                if direct_here == 0 and len(children) == 1:
                    only_child_low, only_child_orig = next(iter(children.items()))
                    deeper_grandchildren = any(
                        len(mp) > depth + 1
                        for mp, _cnt in matching
                        if len(mp) > depth and mp[depth].lower() == only_child_low
                    )
                    if deeper_grandchildren:
                        p_parts = (*p_parts, only_child_orig)
                        continue
                break

        depth = len(p_parts)
        child_counts: Counter[str] = Counter()
        child_display: dict[str, str] = {}
        for mp, cnt in matching:
            if len(mp) > depth:
                seg = mp[depth]
                key = seg.lower()
                child_counts[key] += cnt
                if key not in child_display:
                    child_display[key] = seg

        breadcrumbs: list[dict[str, str]] = []
        for idx in range(len(p_parts)):
            crumb_prefix = str(Path(*p_parts[: idx + 1]))
            crumb_name = p_parts[idx].rstrip("\\/") or p_parts[idx]
            breadcrumbs.append({"name": crumb_name, "prefix": crumb_prefix})

        folders: list[dict[str, Any]] = []
        for key, disp in sorted(child_display.items(), key=lambda kv: kv[1].lower()):
            child_prefix = str(Path(*p_parts, disp)) if p_parts else str(Path(disp))
            disp_name = disp.rstrip("\\/") or disp
            folders.append({
                "name": disp_name,
                "prefix": child_prefix,
                "count": int(child_counts[key]),
            })

        resolved_prefix = str(Path(*p_parts)) if p_parts else ""
        return {
            "drive": clean_drive,
            "prefix": resolved_prefix,
            "breadcrumbs": breadcrumbs,
            "folders": folders,
        }

    def reconcile_library_paths(self) -> dict[str, int]:
        """Reconcile active library models against disk & NAS/removable root reachability."""
        overrides = self.list_storage_overrides()
        overrides_clean = [
            (str(ov.get("prefix") or "").strip(), str(ov.get("tier") or "").lower())
            for ov in overrides
            if str(ov.get("prefix") or "").strip()
        ]
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, path, drive, storage_tier, is_offline FROM models WHERE is_missing = 0"
            ).fetchall()

        root_cache: dict[str, bool] = {}
        file_status_cache: dict[str, str] = {}
        # Value is (set[str], had_entry_error) on successful listing, "absent" if parent dir missing, or None on error
        dir_files_cache: dict[str, tuple[set[str], bool] | str | None] = {}

        def _is_root_reachable(root_str: str) -> bool:
            key = root_str.lower() if os.name == "nt" else root_str
            if key not in root_cache:
                try:
                    root_cache[key] = Path(root_str).exists()
                except OSError:
                    root_cache[key] = False
            return root_cache[key]

        def _stat_file_state(norm_disk: str) -> str:
            try:
                st = os.stat(norm_disk)
                return "present" if stat.S_ISREG(st.st_mode) else "absent"
            except (FileNotFoundError, NotADirectoryError):
                return "absent"
            except OSError:
                return "unknown"

        def _check_file_state(disk_str: str) -> str:
            norm_disk = os.path.normpath(disk_str)
            disk_key = norm_disk.lower() if os.name == "nt" else norm_disk
            cached = file_status_cache.get(disk_key)
            if cached is not None:
                return cached

            parent_dir = os.path.dirname(norm_disk)
            fname = os.path.basename(norm_disk)
            fname_key = fname.lower() if os.name == "nt" else fname
            if not parent_dir or not fname_key:
                state = _stat_file_state(norm_disk)
                file_status_cache[disk_key] = state
                return state

            parent_key = parent_dir.lower() if os.name == "nt" else parent_dir
            if parent_key not in dir_files_cache:
                try:
                    names: set[str] = set()
                    had_entry_err = False
                    with os.scandir(parent_dir) as it:
                        for entry in it:
                            try:
                                if entry.is_file():
                                    names.add(entry.name.lower() if os.name == "nt" else entry.name)
                            except OSError:
                                had_entry_err = True
                                continue
                    dir_files_cache[parent_key] = (names, had_entry_err)
                except (FileNotFoundError, NotADirectoryError):
                    dir_files_cache[parent_key] = "absent"
                except OSError:
                    dir_files_cache[parent_key] = None

            dir_files = dir_files_cache[parent_key]
            if isinstance(dir_files, tuple):
                names_set, had_err = dir_files
                if fname_key in names_set:
                    state = "present"
                elif had_err:
                    state = _stat_file_state(norm_disk)
                else:
                    state = "absent"
            elif dir_files == "absent":
                state = "absent"
            else:
                # Directory listing failed with permission/transient error: fall back to direct stat, preserve unknown
                state = _stat_file_state(norm_disk)

            file_status_cache[disk_key] = state
            return state

        checked = 0
        online = 0
        offline = 0
        missing = 0
        unknown = 0
        updates: list[tuple[int, int, int, str]] = []

        for r in rows:
            checked += 1
            mid = int(r["id"])
            old_offline = int(r["is_offline"] or 0)
            raw_path = str(r["path"])
            tier = str(r["storage_tier"] or "local").lower()
            sep_idx = raw_path.find("::")
            disk_str = raw_path[:sep_idx] if sep_idx != -1 else raw_path

            # Resolve effective storage root (honoring custom storage_locations prefixes first)
            root_str = ""
            for pref, ov_tier in overrides_clean:
                if _path_matches_prefix(raw_path, pref):
                    root_str = pref
                    if ov_tier:
                        tier = ov_tier
                    break
            if not root_str:
                drv_part = os.path.splitdrive(disk_str)[0]
                if drv_part:
                    root_str = f"{drv_part}\\" if not drv_part.endswith("\\") else drv_part
                elif r["drive"]:
                    drv = str(r["drive"])
                    root_str = f"{drv}\\" if len(drv) == 2 and drv[1] == ":" else drv

            root_ok = _is_root_reachable(root_str) if root_str else True
            if not root_ok and tier in ("nas", "removable"):
                offline += 1
                new_offline, new_missing = 1, 0
            else:
                fstate = _check_file_state(disk_str)
                if fstate == "present":
                    online += 1
                    new_offline, new_missing = 0, 0
                elif fstate == "unknown":
                    unknown += 1
                    new_offline, new_missing = old_offline, 0
                else:
                    missing += 1
                    new_offline, new_missing = 0, 1

            if new_offline != old_offline or new_missing != 0:
                updates.append((new_offline, new_missing, mid, raw_path))

        if updates:
            transitioned_missing: list[int] = []
            with self._lock:
                for new_off, new_miss, mid, expected_p in updates:
                    cur = self._conn.execute(
                        "UPDATE models SET is_offline = ?, is_missing = ? WHERE id = ? AND path = ?",
                        (new_off, new_miss, mid, expected_p),
                    )
                    if new_miss and cur.rowcount > 0:
                        transitioned_missing.append(mid)
                for i in range(0, len(transitioned_missing), 900):
                    chunk = transitioned_missing[i : i + 900]
                    ph = ",".join("?" for _ in chunk)
                    self._conn.execute(f"DELETE FROM models_fts WHERE rowid IN ({ph})", tuple(chunk))
                self._invalidate_caches()
                self._conn.commit()
            if transitioned_missing:
                self.recompute_duplicates()

        return {
            "checked": checked,
            "online": online,
            "offline": offline,
            "missing": missing,
            "unknown": unknown,
        }

    def get_models_light_for_analytics(self, limit: int = 200_000) -> list[dict[str, Any]]:
        """Return lightweight active model rows for analytics/storage breakdowns."""
        lim = max(1, int(limit or 200_000))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT
                    id, path, drive, storage_tier, filename, ext, family,
                    size_bytes, mtime_ns, theme, theme_locked, project_name, project_root,
                    dim_x, dim_y, dim_z, volume_cm3, area_cm2, is_offline
                FROM models
                WHERE is_missing = 0
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            raw_p = str(r["path"] or "")
            sep_idx = raw_p.find("::")
            disk_str = raw_p[:sep_idx] if sep_idx != -1 else raw_p
            out.append({
                "id": int(r["id"]),
                "path": raw_p,
                "parent_dir": os.path.dirname(disk_str),
                "drive": str(r["drive"] or ""),
                "storage_tier": str(r["storage_tier"] or "local"),
                "filename": str(r["filename"] or ""),
                "ext": str(r["ext"] or ""),
                "family": str(r["family"] or ""),
                "size_bytes": int(r["size_bytes"] or 0),
                "mtime_ns": int(r["mtime_ns"] or 0),
                "theme": str(r["theme"] or ""),
                "theme_locked": int(r["theme_locked"] or 0),
                "project_name": str(r["project_name"] or ""),
                "project_root": str(r["project_root"] or ""),
                "dim_x": float(r["dim_x"] or 0.0),
                "dim_y": float(r["dim_y"] or 0.0),
                "dim_z": float(r["dim_z"] or 0.0),
                "volume_cm3": float(r["volume_cm3"] or 0.0),
                "area_cm2": float(r["area_cm2"] or 0.0),
                "is_offline": bool(r["is_offline"]),
            })
        return out

    def clear_preview_glb_paths(self) -> int:
        """Clear cached preview GLB paths from all models and invalidate caches."""
        with self._lock:
            cur = self._conn.execute(
                "UPDATE models SET preview_glb_path = '' WHERE preview_glb_path != ''"
            )
            changed = int(cur.rowcount or 0)
            self._invalidate_caches()
            self._conn.commit()
        return changed

    # Smart Views CRUD
    def list_smart_views(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM smart_views ORDER BY id ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                filt = json.loads(r["filters_json"] or "{}")
            except Exception:
                filt = {}
            out.append({
                "id": int(r["id"]),
                "name": r["name"],
                "icon": r["icon"],
                "filters": filt if isinstance(filt, dict) else {},
                "created_at": float(r["created_at"]),
            })
        return out

    def create_smart_view(self, name: str, icon: str = "⚡", filters: dict[str, Any] | None = None) -> dict[str, Any]:
        clean_name = name.strip()
        clean_icon = (icon or "⚡").strip() or "⚡"
        clean_filters = dict(filters or {})
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO smart_views (name, icon, filters_json, created_at) VALUES (?, ?, ?, ?)",
                (clean_name, clean_icon, json.dumps(clean_filters, ensure_ascii=False), now),
            )
            self._invalidate_caches()
            self._conn.commit()
            vid = int(cur.lastrowid)
        return {
            "id": vid,
            "name": clean_name,
            "icon": clean_icon,
            "filters": clean_filters,
            "created_at": now,
        }

    def delete_smart_view(self, view_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM smart_views WHERE id = ?", (int(view_id),))
            self._invalidate_caches()
            self._conn.commit()
            return cur.rowcount > 0

    # Watched Folders CRUD
    def list_watched_folders(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM watched_folders ORDER BY id ASC").fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            ts = float(r["last_event_at"] or 0.0)
            out.append({
                "id": int(r["id"]),
                "path": r["path"],
                "enabled": bool(r["enabled"]),
                "last_event_at": ts,
                "last_event_iso": datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts > 0 else "",
                "events_count": int(r["events_count"] or 0),
            })
        return out

    def add_watched_folder(self, folder_path: str, enabled: bool = True) -> dict[str, Any]:
        clean_path = str(Path(folder_path.strip()))
        en_int = 1 if enabled else 0
        with self._lock:
            self._conn.execute(
                "INSERT INTO watched_folders (path, enabled, last_event_at, events_count) VALUES (?, ?, 0.0, 0) "
                "ON CONFLICT(path) DO UPDATE SET enabled = excluded.enabled",
                (clean_path, en_int),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM watched_folders WHERE path = ?", (clean_path,)).fetchone()
        ts = float(row["last_event_at"] or 0.0)
        return {
            "id": int(row["id"]),
            "path": row["path"],
            "enabled": bool(row["enabled"]),
            "last_event_at": ts,
            "last_event_iso": datetime.datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M:%S") if ts > 0 else "",
            "events_count": int(row["events_count"] or 0),
        }

    def delete_watched_folder(self, folder_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM watched_folders WHERE id = ?", (int(folder_id),))
            self._conn.commit()
            return cur.rowcount > 0

    def record_watch_event(self, folder_path: str) -> None:
        clean_path = str(Path(folder_path.strip()))
        now = time.time()
        with self._lock:
            self._conn.execute(
                "UPDATE watched_folders SET last_event_at = ?, events_count = events_count + 1 WHERE LOWER(path) = LOWER(?)",
                (now, clean_path),
            )
            self._conn.commit()

    def record_scan_history(self, roots: list[str], started_at: float, finished_at: float, matched: int, indexed_new: int, skipped: int, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO scan_history (roots_json, started_at, finished_at, matched_3d, indexed_new, skipped_unchanged, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (json.dumps(roots), started_at, finished_at, matched, indexed_new, skipped, status),
            )
            self._invalidate_caches()
            self._conn.commit()
