"""Thread-safe SQLite (WAL) persistence layer for PolyVault 3D."""

from __future__ import annotations

import datetime
import json
import shutil
import sqlite3
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

from backend.classifier import BUILTIN_THEMES, THEME_MAP
from backend.formats import FORMAT_REGISTRY
from backend.printers import check_printer_compatibility


class LibraryDatabase:
    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA foreign_keys=ON;")
            self._init_schema()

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
                volume_cm3 REAL NOT NULL DEFAULT 0.0,
                area_cm2 REAL NOT NULL DEFAULT 0.0,
                can_render_3d INTEGER NOT NULL DEFAULT 0,
                thumb_path TEXT NOT NULL DEFAULT '',
                preview_glb_path TEXT NOT NULL DEFAULT '',
                extra_meta_json TEXT NOT NULL DEFAULT '{}',
                indexed_at REAL NOT NULL DEFAULT 0.0,
                is_missing INTEGER NOT NULL DEFAULT 0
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
            """
        )
        # Safe schema migration for existing v1.0 databases
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(models)").fetchall()}
        if "storage_tier" not in cols:
            self._conn.execute("ALTER TABLE models ADD COLUMN storage_tier TEXT NOT NULL DEFAULT 'local'")
        self._conn.commit()

    def set_storage_override(self, prefix: str, tier: str, label: str = "") -> dict[str, str]:
        clean_prefix = prefix.strip()
        clean_tier = tier.strip().lower() if tier.strip().lower() in ("nas", "cloud", "local", "removable") else "local"
        with self._lock:
            self._conn.execute(
                "INSERT INTO storage_locations (prefix, tier, label) VALUES (?, ?, ?) "
                "ON CONFLICT(prefix) DO UPDATE SET tier=excluded.tier, label=excluded.label",
                (clean_prefix, clean_tier, label.strip()),
            )
            # Update already-indexed models matching this prefix immediately
            self._conn.execute(
                "UPDATE models SET storage_tier = ? WHERE LOWER(path) LIKE ?",
                (clean_tier, f"{clean_prefix.lower()}%"),
            )
            self._conn.commit()
        return {"prefix": clean_prefix, "tier": clean_tier, "label": label.strip()}

    def list_storage_overrides(self) -> list[dict[str, str]]:
        with self._lock:
            rows = self._conn.execute("SELECT prefix, tier, label FROM storage_locations ORDER BY LENGTH(prefix) DESC").fetchall()
            return [dict(r) for r in rows]

    def get_existing_file_index(self) -> dict[str, tuple[int, int, int, str]]:
        """Return {path: (size_bytes, mtime_ns, id, thumb_path)} for incremental scanning."""
        with self._lock:
            rows = self._conn.execute("SELECT id, path, size_bytes, mtime_ns, thumb_path FROM models").fetchall()
            return {r["path"]: (r["size_bytes"], r["mtime_ns"], r["id"], r["thumb_path"]) for r in rows}

    def get_all_size_counts(self) -> Counter[int]:
        with self._lock:
            rows = self._conn.execute("SELECT size_bytes, COUNT(*) AS c FROM models WHERE size_bytes > 0 GROUP BY size_bytes").fetchall()
            return Counter({int(r["size_bytes"]): int(r["c"]) for r in rows})

    def get_paths_by_sizes(self, sizes: set[int]) -> list[tuple[int, str]]:
        if not sizes:
            return []
        with self._lock:
            placeholders = ",".join("?" for _ in sizes)
            rows = self._conn.execute(
                f"SELECT id, path FROM models WHERE size_bytes IN ({placeholders}) AND content_hash IS NULL",
                tuple(sizes),
            ).fetchall()
            return [(int(r["id"]), str(r["path"])) for r in rows]

    def set_content_hash(self, model_id: int, content_hash: str) -> None:
        with self._lock:
            self._conn.execute("UPDATE models SET content_hash = ? WHERE id = ?", (content_hash, model_id))
            self._conn.commit()

    def upsert_model(self, record: dict[str, Any], auto_tags: list[str] | None = None) -> int:
        now = time.time()
        with self._lock:
            existing = self._conn.execute(
                "SELECT id, theme, theme_color, theme_locked, project_name, project_root, project_locked "
                "FROM models WHERE path = ?",
                (record["path"],),
            ).fetchone()

            if existing:
                model_id = int(existing["id"])
                theme = existing["theme"] if existing["theme_locked"] else record["theme"]
                theme_color = existing["theme_color"] if existing["theme_locked"] else record["theme_color"]
                project_name = existing["project_name"] if existing["project_locked"] else record["project_name"]
                project_root = existing["project_root"] if existing["project_locked"] else record["project_root"]

                self._conn.execute(
                    """
                    UPDATE models SET
                        drive=?, storage_tier=?, filename=?, ext=?, family=?, size_bytes=?, mtime_ns=?,
                        content_hash=COALESCE(?, content_hash),
                        theme=?, theme_color=?, project_name=?, project_root=?,
                        vertex_count=?, face_count=?, body_count=?, is_watertight=?, is_point_cloud=?,
                        dim_x=?, dim_y=?, dim_z=?, volume_cm3=?, area_cm2=?,
                        can_render_3d=?, thumb_path=?, preview_glb_path=?, extra_meta_json=?,
                        indexed_at=?, is_missing=0
                    WHERE id=?
                    """,
                    (
                        record["drive"], record.get("storage_tier", "local"), record["filename"], record["ext"], record["family"],
                        record["size_bytes"], record["mtime_ns"], record.get("content_hash"),
                        theme, theme_color, project_name, project_root,
                        record["vertex_count"], record["face_count"], record["body_count"],
                        int(record["is_watertight"]), int(record["is_point_cloud"]),
                        record["dim_x"], record["dim_y"], record["dim_z"],
                        record["volume_cm3"], record["area_cm2"],
                        int(record["can_render_3d"]), record["thumb_path"], record["preview_glb_path"],
                        json.dumps(record.get("extra_meta", {}), ensure_ascii=False),
                        now, model_id,
                    ),
                )
            else:
                cur = self._conn.execute(
                    """
                    INSERT INTO models (
                        path, drive, storage_tier, filename, ext, family, size_bytes, mtime_ns, content_hash,
                        theme, theme_color, project_name, project_root,
                        vertex_count, face_count, body_count, is_watertight, is_point_cloud,
                        dim_x, dim_y, dim_z, volume_cm3, area_cm2,
                        can_render_3d, thumb_path, preview_glb_path, extra_meta_json, indexed_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record["path"], record["drive"], record.get("storage_tier", "local"), record["filename"], record["ext"], record["family"],
                        record["size_bytes"], record["mtime_ns"], record.get("content_hash"),
                        record["theme"], record["theme_color"], record["project_name"], record["project_root"],
                        record["vertex_count"], record["face_count"], record["body_count"],
                        int(record["is_watertight"]), int(record["is_point_cloud"]),
                        record["dim_x"], record["dim_y"], record["dim_z"],
                        record["volume_cm3"], record["area_cm2"],
                        int(record["can_render_3d"]), record["thumb_path"], record["preview_glb_path"],
                        json.dumps(record.get("extra_meta", {}), ensure_ascii=False), now,
                    ),
                )
                model_id = int(cur.lastrowid)

            if auto_tags is not None:
                self._conn.execute("DELETE FROM model_tags WHERE model_id = ? AND is_auto = 1", (model_id,))
                for tname in auto_tags:
                    self._attach_tag_unlocked(model_id, tname, is_auto=1)

            self._conn.commit()
            return model_id

    def _attach_tag_unlocked(self, model_id: int, tag_name: str, is_auto: int) -> None:
        clean = tag_name.strip()
        if not clean:
            return
        self._conn.execute("INSERT OR IGNORE INTO tags (name) VALUES (?)", (clean,))
        tag_id = int(self._conn.execute("SELECT id FROM tags WHERE name = ?", (clean,)).fetchone()["id"])
        self._conn.execute(
            "INSERT OR IGNORE INTO model_tags (model_id, tag_id, is_auto) VALUES (?, ?, ?)",
            (model_id, tag_id, is_auto),
        )

    def recompute_duplicates(self) -> int:
        with self._lock:
            self._conn.execute("UPDATE models SET duplicate_group = NULL")
            self._conn.execute(
                """
                UPDATE models
                SET duplicate_group = content_hash
                WHERE content_hash IS NOT NULL
                  AND content_hash IN (
                      SELECT content_hash FROM models
                      WHERE content_hash IS NOT NULL
                      GROUP BY content_hash
                      HAVING COUNT(*) > 1
                  )
                """
            )
            self._conn.commit()
            row = self._conn.execute("SELECT COUNT(*) AS c FROM models WHERE duplicate_group IS NOT NULL").fetchone()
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
            where.append("LOWER(m.path) LIKE ?")
            params.append(f"{str(filters['folder_prefix']).lower()}%")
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
        if filters.get("collection_id"):
            where.append("EXISTS (SELECT 1 FROM collection_items ci WHERE ci.model_id = m.id AND ci.collection_id = ?)")
            params.append(int(filters["collection_id"]))
        if filters.get("tag"):
            where.append(
                "EXISTS (SELECT 1 FROM model_tags mt JOIN tags t ON t.id = mt.tag_id "
                "WHERE mt.model_id = m.id AND LOWER(t.name) = LOWER(?))"
            )
            params.append(str(filters["tag"]))

        q = str(filters.get("q") or "").strip()
        if q:
            for token in q.split():
                like = f"%{token.lower()}%"
                where.append(
                    "(LOWER(m.filename) LIKE ? OR LOWER(m.project_name) LIKE ? OR LOWER(m.theme) LIKE ? "
                    "OR LOWER(m.ext) LIKE ? OR LOWER(m.path) LIKE ? OR LOWER(m.notes) LIKE ? "
                    "OR EXISTS (SELECT 1 FROM model_tags mt JOIN tags t ON t.id = mt.tag_id "
                    "WHERE mt.model_id = m.id AND LOWER(t.name) LIKE ?))"
                )
                params.extend([like, like, like, like, like, like, like])

        sort_key = str(filters.get("sort") or "recent")
        order_map = {
            "recent": "m.indexed_at DESC, m.id DESC",
            "name_asc": "LOWER(m.filename) ASC",
            "size_desc": "m.size_bytes DESC",
            "faces_desc": "m.face_count DESC",
            "volume_desc": "m.volume_cm3 DESC",
        }
        order_sql = order_map.get(sort_key, order_map["recent"])
        where_sql = " AND ".join(where)

        with self._lock:
            rows = self._conn.execute(f"SELECT m.* FROM models m WHERE {where_sql} ORDER BY {order_sql}", tuple(params)).fetchall()

        hydrated = [self._hydrate_row(r) for r in rows]

        # Build-plate sorted-dimension filter (handles rotated parts accurately)
        max_dim = filters.get("max_dim_mm")
        if max_dim and len(max_dim) == 3:
            plate = sorted([float(max_dim[0]), float(max_dim[1]), float(max_dim[2])])
            filtered_plate = []
            for it in hydrated:
                dims = sorted([float(it["dim_x"]), float(it["dim_y"]), float(it["dim_z"])])
                if dims[2] > 0 and dims[0] <= plate[0] and dims[1] <= plate[1] and dims[2] <= plate[2]:
                    filtered_plate.append(it)
            hydrated = filtered_plate

        total = len(hydrated)
        offset = max(0, int(filters.get("offset") or 0))
        limit = max(1, min(500, int(filters.get("limit") or 120)))
        page_items = self._attach_tags_and_collections(hydrated[offset : offset + limit])

        return {
            "items": page_items,
            "total": total,
            "offset": offset,
            "limit": limit,
            "facets": self.get_sidebar_facets(),
        }

    def get_sidebar_facets(self) -> dict[str, Any]:
        with self._lock:
            total = int(self._conn.execute("SELECT COUNT(*) AS c FROM models WHERE is_missing = 0").fetchone()["c"])
            favs = int(self._conn.execute("SELECT COUNT(*) AS c FROM models WHERE is_missing = 0 AND favorite = 1").fetchone()["c"])
            dups = int(self._conn.execute("SELECT COUNT(*) AS c FROM models WHERE is_missing = 0 AND duplicate_group IS NOT NULL").fetchone()["c"])
            projs = int(self._conn.execute("SELECT COUNT(DISTINCT project_name) AS c FROM models WHERE is_missing = 0").fetchone()["c"])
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

        return {
            "total_models": total,
            "favorites_count": favs,
            "duplicates_count": dups,
            "projects_count": projs,
            "themes": [{"theme": r["theme"], "color": r["theme_color"], "count": int(r["count"])} for r in t_rows],
            "formats": formats,
            "drives": [{"drive": r["drive"], "count": int(r["count"]), "size_bytes": int(r["bytes"] or 0)} for r in d_rows],
            "collections": [dict(r) for r in c_rows],
        }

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
            rows = self._conn.execute(
                "SELECT id, project_name, project_root, drive, ext, size_bytes, theme, theme_color "
                "FROM models WHERE is_missing = 0 ORDER BY project_name ASC, id ASC"
            ).fetchall()

        grouped: dict[str, dict[str, Any]] = {}
        for r in rows:
            pname = r["project_name"]
            if pname not in grouped:
                grouped[pname] = {
                    "project_name": pname,
                    "project_root": r["project_root"],
                    "drive": r["drive"],
                    "model_count": 0,
                    "total_size_bytes": 0,
                    "formats": set(),
                    "theme_counts": Counter(),
                    "theme_colors": {},
                    "preview_model_ids": [],
                }
            g = grouped[pname]
            g["model_count"] += 1
            g["total_size_bytes"] += int(r["size_bytes"])
            spec = FORMAT_REGISTRY.get(r["ext"].lower())
            g["formats"].add(spec.label if spec else r["ext"].lstrip(".").upper())
            g["theme_counts"][r["theme"]] += 1
            g["theme_colors"][r["theme"]] = r["theme_color"]
            if len(g["preview_model_ids"]) < 4:
                g["preview_model_ids"].append(int(r["id"]))

        result = []
        for g in grouped.values():
            dom_theme = g["theme_counts"].most_common(1)[0][0]
            result.append({
                "project_name": g["project_name"],
                "project_root": g["project_root"],
                "drive": g["drive"],
                "model_count": g["model_count"],
                "total_size_bytes": g["total_size_bytes"],
                "formats": sorted(g["formats"]),
                "dominant_theme": dom_theme,
                "theme_color": g["theme_colors"].get(dom_theme, "#6366f1"),
                "preview_model_ids": g["preview_model_ids"],
            })
        return sorted(result, key=lambda x: (-x["model_count"], x["project_name"].lower()))

    def get_duplicates_summary(self, strategy: str = "nas_first") -> dict[str, Any]:
        tier_weights_map = {
            "nas_first": {"nas": 400, "local": 260, "cloud": 220, "removable": 120},
            "security_first": {"nas": 400, "cloud": 340, "local": 220, "removable": 120},
            "local_first": {"local": 400, "nas": 320, "cloud": 200, "removable": 120},
        }
        weights = tier_weights_map.get(strategy, tier_weights_map["nas_first"])
        noisy_tokens = ("backup", "sauvegarde", "copy", "copie", "downloads", "telechargements", "temp", "tmp", "old", "ancien")

        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM models WHERE is_missing = 0 AND duplicate_group IS NOT NULL ORDER BY size_bytes DESC, duplicate_group ASC"
            ).fetchall()

        groups_map: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            h = self._hydrate_row(r)
            groups_map.setdefault(str(h["duplicate_group"]), []).append(h)

        groups = []
        total_wasted = 0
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

            has_cloud = any(it.get("storage_tier") == "cloud" for it in items)
            groups.append({
                "hash": dhash,
                "count": len(items),
                "size_bytes": size_b,
                "wasted_bytes": wasted,
                "strategy": strategy,
                "has_cloud_copy": has_cloud,
                "items": [pair[1] for pair in scored],
            })
        return {
            "groups": groups,
            "total_groups": len(groups),
            "total_wasted_bytes": total_wasted,
            "strategy": strategy,
        }

    def quarantine_models(self, model_ids: list[int], quarantine_dir: Path) -> dict[str, Any]:
        """Safely move selected redundant copies to quarantine folder and hide from active index."""
        qdir = Path(quarantine_dir)
        qdir.mkdir(parents=True, exist_ok=True)
        moved = 0
        items: list[dict[str, str]] = []
        for mid in model_ids:
            m = self.get_model(int(mid))
            if not m:
                continue
            src = Path(m["path"])
            if not src.is_file():
                continue
            dest = qdir / f"{m['id']}_{src.name}"
            shutil.move(str(src), str(dest))
            with self._lock:
                meta = dict(m.get("extra_meta", {}))
                meta["quarantined_to"] = str(dest)
                self._conn.execute(
                    "UPDATE models SET is_missing = 1, duplicate_group = NULL, extra_meta_json = ? WHERE id = ?",
                    (json.dumps(meta, ensure_ascii=False), int(mid)),
                )
                self._conn.commit()
            moved += 1
            items.append({"model_id": str(mid), "from": str(src), "to": str(dest)})
        self.recompute_duplicates()
        return {"quarantined": moved, "items": items}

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
            self._conn.commit()
        if apply_theme:
            return self.update_model_user_fields(
                model_id,
                theme=ai_result.get("theme"),
                add_tags=ai_result.get("tags", []),
            )
        return self.get_model(model_id)

    def get_dashboard_summary(self) -> dict[str, Any]:
        facets = self.get_sidebar_facets()
        dups = self.get_duplicates_summary()
        projects = self.get_projects_summary()
        with self._lock:
            total_bytes = int(self._conn.execute("SELECT COALESCE(SUM(size_bytes), 0) AS s FROM models WHERE is_missing = 0").fetchone()["s"])
            total_faces = int(self._conn.execute("SELECT COALESCE(SUM(face_count), 0) AS s FROM models WHERE is_missing = 0").fetchone()["s"])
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
        return {
            "total_models": facets["total_models"],
            "total_size_bytes": total_bytes,
            "total_faces": total_faces,
            "projects_count": facets["projects_count"],
            "favorites_count": facets["favorites_count"],
            "duplicates_count": facets["duplicates_count"],
            "wasted_bytes": dups["total_wasted_bytes"],
            "themes": facets["themes"],
            "formats": facets["formats"],
            "drives": facets["drives"],
            "top_projects": projects[:6],
            "recent_models": recent,
            "last_scan": last_scan,
            "builtin_themes": [
                {"label": t.label_fr, "label_en": t.label_en, "color": t.color, "icon": t.icon}
                for t in BUILTIN_THEMES
            ],
        }

    # Collections CRUD
    def list_collections(self) -> list[dict[str, Any]]:
        return self.get_sidebar_facets()["collections"]

    def create_collection(self, name: str, color: str = "#6366f1", description: str = "") -> dict[str, Any]:
        with self._lock:
            cur = self._conn.execute(
                "INSERT INTO collections (name, color, description, created_at) VALUES (?, ?, ?, ?)",
                (name.strip(), color, description.strip(), time.time()),
            )
            self._conn.commit()
            cid = int(cur.lastrowid)
        return {"id": cid, "name": name.strip(), "color": color, "description": description.strip(), "count": 0}

    def delete_collection(self, collection_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM collections WHERE id = ?", (collection_id,))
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
            self._conn.commit()
            rid = int(cur.lastrowid)
            row = self._conn.execute("SELECT * FROM theme_rules WHERE id = ?", (rid,)).fetchone()
            return dict(row)

    def delete_rule(self, rule_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM theme_rules WHERE id = ?", (rule_id,))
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
                updated += 1
            self._conn.commit()
        return updated

    def record_scan_history(self, roots: list[str], started_at: float, finished_at: float, matched: int, indexed_new: int, skipped: int, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO scan_history (roots_json, started_at, finished_at, matched_3d, indexed_new, skipped_unchanged, status) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                (json.dumps(roots), started_at, finished_at, matched, indexed_new, skipped, status),
            )
            self._conn.commit()
