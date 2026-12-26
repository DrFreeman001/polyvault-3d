"""150k-scale SQLite optimizations, batch upsert, chunked size queries, archive cache, and lazy thumbnail queue tests."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from typing import Any

from backend.database import LibraryDatabase


def _make_record(
    idx: int,
    *,
    path: str | None = None,
    size_bytes: int | None = None,
    content_hash: str | None = None,
    theme: str = "Mécanique & Ingénierie CAO",
    theme_color: str = "#f59e0b",
    project_name: str | None = None,
    thumb_pending: int = 0,
    dim_x: float = 40.0,
    dim_y: float = 30.0,
    dim_z: float = 20.0,
) -> dict[str, Any]:
    proj = project_name or f"Project_{idx % 100:03d}"
    fname = f"part_{idx:06d}.stl"
    return {
        "path": path or f"Z:\\NAS_3D\\{proj}\\{fname}",
        "drive": "Z:",
        "storage_tier": "nas",
        "filename": fname,
        "ext": ".stl",
        "family": "maker_mesh",
        "size_bytes": size_bytes if size_bytes is not None else 10_000 + idx,
        "mtime_ns": 1_700_000_000_000_000_000 + idx,
        "content_hash": content_hash,
        "theme": theme,
        "theme_color": theme_color,
        "project_name": proj,
        "project_root": f"Z:\\NAS_3D\\{proj}",
        "vertex_count": 250,
        "face_count": 500,
        "body_count": 1,
        "is_watertight": True,
        "is_point_cloud": False,
        "dim_x": dim_x,
        "dim_y": dim_y,
        "dim_z": dim_z,
        "volume_cm3": 12.5,
        "area_cm2": 36.0,
        "can_render_3d": True,
        "thumb_path": "",
        "preview_glb_path": "",
        "extra_meta": {"source": "scale_test"},
        "thumb_pending": thumb_pending,
    }


def test_schema_migration_adds_v24_columns_tables_and_indexes(tmp_path: Path) -> None:
    db_path = tmp_path / "legacy.db"
    # Create a legacy models table without thumb_pending or archive_cache
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        """
        CREATE TABLE models (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            path TEXT UNIQUE NOT NULL,
            drive TEXT NOT NULL DEFAULT '',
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
        )
        """
    )
    conn.commit()
    conn.close()

    db = LibraryDatabase(db_path)
    try:
        with db._lock:
            cols = {r["name"] for r in db._conn.execute("PRAGMA table_info(models)").fetchall()}
            indexes = {r["name"] for r in db._conn.execute("PRAGMA index_list(models)").fetchall()}
            tables = {
                r["name"]
                for r in db._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
        assert "thumb_pending" in cols
        assert "idx_models_thumb_pending" in indexes
        assert "idx_models_active_facets" in indexes
        assert "archive_cache" in tables
    finally:
        db.close()


def test_upsert_models_batch_locks_relinking_and_single_thumb_pending(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "batch_semantics.db")
    try:
        # Single upsert_model supports thumb_pending
        rec1 = _make_record(1, thumb_pending=1)
        single_id = db.upsert_model(rec1, auto_tags=["gear", "stl"])
        single_m = db.get_model(single_id)
        assert single_m is not None
        assert single_m["thumb_pending"] is True

        # Lock theme & project on model 1, then update via upsert_models_batch
        db.update_model_user_fields(
            single_id,
            theme="Figurines, Personnages & Cosplay",
            project_name="LockedProject",
            favorite=True,
            notes="keep-me",
        )

        # Insert model 2 with a content_hash, mark missing, then relink at new path via batch
        rec2 = _make_record(2, size_bytes=98765, content_hash="blake2b_moved_file_hash")
        id2 = db.upsert_model(rec2, auto_tags=["bracket"])
        db.update_model_user_fields(id2, favorite=True, notes="moved-note")
        db.mark_missing_by_id(id2)

        batch_items = [
            (
                _make_record(
                    1,
                    path=rec1["path"],
                    theme="Maison, Rangement & Atelier",
                    project_name="NewProject",
                    thumb_pending=0,
                ),
                ["updated-tag"],
            ),
            (
                _make_record(
                    2,
                    path="Z:\\NAS_3D\\Moved\\part_000002_relocated.stl",
                    size_bytes=98765,
                    content_hash="blake2b_moved_file_hash",
                    thumb_pending=1,
                ),
                ["relocated-tag"],
            ),
            (_make_record(3, thumb_pending=1), ["fresh-tag"]),
        ]
        inserted_new, updated_cnt, ids = db.upsert_models_batch(batch_items)
        assert inserted_new == 1
        assert updated_cnt == 2
        assert ids[0] == single_id
        assert ids[1] == id2
        assert len(ids) == 3

        m1 = db.get_model(single_id)
        assert m1 is not None
        assert m1["theme"] == "Figurines, Personnages & Cosplay"
        assert m1["project_name"] == "LockedProject"
        assert m1["thumb_pending"] is False
        assert any(t["name"] == "updated-tag" for t in m1["tags"])

        m2 = db.get_model(id2)
        assert m2 is not None
        assert m2["path"] == "Z:\\NAS_3D\\Moved\\part_000002_relocated.stl"
        assert m2["favorite"] == 1
        assert m2["notes"] == "moved-note"
        assert m2["is_missing"] == 0
        assert m2["thumb_pending"] is True

        # Verify FTS5 search finds both newly inserted and updated rows
        fts_res = db.query_models({"q": "fresh-tag", "limit": 10})
        assert fts_res["total"] == 1
        assert fts_res["items"][0]["id"] == ids[2]
    finally:
        db.close()


def test_archive_cache_round_trip(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "archive_cache.db")
    try:
        assert db.get_archive_cache_map() == {}

        entries_a = [("folder/model_a.stl", 4096, 0x1234ABCD), ("folder/model_b.3mf", 8192, 0xDEADBEEF)]
        entries_b = [("pack/part.obj", 1024, 0xCAFEBABE)]
        db.upsert_archive_cache_batch([
            ("Z:\\Archives\\pack_a.zip", 1_700_000_000_000, 50_000, entries_a),
            ("Z:\\Archives\\pack_b.zip", 1_700_000_000_100, 12_000, entries_b),
        ])

        cmap = db.get_archive_cache_map()
        assert len(cmap) == 2
        assert cmap["Z:\\Archives\\pack_a.zip"] == (1_700_000_000_000, 50_000, entries_a)
        assert cmap["Z:\\Archives\\pack_b.zip"] == (1_700_000_000_100, 12_000, entries_b)

        # Upsert update on existing key
        entries_a_v2 = [("folder/model_a_v2.stl", 5120, 0x11112222)]
        db.upsert_archive_cache_batch([
            ("Z:\\Archives\\pack_a.zip", 1_700_000_000_999, 55_000, entries_a_v2),
        ])
        cmap2 = db.get_archive_cache_map()
        assert cmap2["Z:\\Archives\\pack_a.zip"] == (1_700_000_000_999, 55_000, entries_a_v2)
        assert cmap2["Z:\\Archives\\pack_b.zip"] == (1_700_000_000_100, 12_000, entries_b)
    finally:
        db.close()


def test_lazy_thumbnail_queue_priority_and_completion(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "thumb_queue.db")
    try:
        items = [
            (_make_record(i, thumb_pending=1 if i % 2 == 1 else 0), None)
            for i in range(1, 11)
        ]
        _, _, ids = db.upsert_models_batch(items)
        # Pending IDs are odd indices: ids[0], ids[2], ids[4], ids[6], ids[8] (5 models)
        assert db.count_pending_thumbnails() == 5

        # Mark one pending model missing -> excluded from count & claim
        db.mark_missing_by_id(ids[6])
        assert db.count_pending_thumbnails() == 4

        # Claim with prioritize_ids containing one valid pending, one non-pending, one missing, and one valid pending
        claimed = db.claim_pending_thumbnails(
            prioritize_ids=[ids[2], ids[1], ids[6], ids[0]],
            limit=3,
        )
        claimed_ids = [m["id"] for m in claimed]
        # ids[2] and ids[0] come first in requested priority order, then highest remaining pending id (ids[8])
        assert claimed_ids == [ids[2], ids[0], ids[8]]

        # Complete thumbnail with geometry_patch
        db.complete_pending_thumbnail(
            ids[2],
            geometry_patch={
                "vertex_count": 1200,
                "face_count": 2400,
                "dim_x": 100.0,
                "dim_y": 50.0,
                "dim_z": 25.0,
                "volume_cm3": 64.0,
                "area_cm2": 120.0,
                "is_watertight": True,
                "can_render_3d": True,
                "thumb_path": "thumbs/2.webp",
                "preview_glb_path": "previews/2.glb",
                "extra_meta": {"lazy_thumb_ms": 14},
            },
        )
        assert db.count_pending_thumbnails() == 3

        updated = db.get_model(ids[2])
        assert updated is not None
        assert updated["thumb_pending"] is False
        assert updated["vertex_count"] == 1200
        assert updated["face_count"] == 2400
        assert updated["dim_min"] == 25.0
        assert updated["dim_mid"] == 50.0
        assert updated["dim_max"] == 100.0
        assert updated["geo_hash"] == "g:25.0:50.0:100.0"
        assert updated["thumb_path"] == "thumbs/2.webp"
        assert updated["preview_glb_path"] == "previews/2.glb"
        assert updated["extra_meta"]["source"] == "scale_test"
        assert updated["extra_meta"]["lazy_thumb_ms"] == 14
    finally:
        db.close()


def test_scale_25k_batch_upsert_chunked_40k_sizes_and_fast_facets(tmp_path: Path) -> None:
    db = LibraryDatabase(tmp_path / "scale_25k.db")
    try:
        n_rows = 25_000
        themes = [
            ("Mécanique & Ingénierie CAO", "#f59e0b"),
            ("Maison, Rangement & Atelier", "#38bdf8"),
            ("Véhicules, Drones & Aéromodélisme", "#10b981"),
            ("Figurines, Personnages & Cosplay", "#a855f7"),
        ]
        batch_items = [
            (
                _make_record(
                    i,
                    size_bytes=50_000 + i,
                    theme=themes[i % len(themes)][0],
                    theme_color=themes[i % len(themes)][1],
                    thumb_pending=1 if i % 10 == 0 else 0,
                ),
                ["stl", "batch"],
            )
            for i in range(1, n_rows + 1)
        ]

        t0 = time.perf_counter()
        inserted_new, updated_cnt, ids = db.upsert_models_batch(batch_items)
        batch_elapsed = time.perf_counter() - t0
        assert inserted_new == n_rows
        assert updated_cnt == 0
        assert len(ids) == n_rows
        assert batch_elapsed < 10.0, f"25k batch upsert took too long: {batch_elapsed:.2f}s"
        assert db.count_pending_thumbnails() == n_rows // 10

        # 40,000-size get_paths_by_sizes (> SQLite's 32,766 max SQL variables limit)
        large_sizes = set(range(50_001, 90_001))
        assert len(large_sizes) == 40_000
        t1 = time.perf_counter()
        matched_paths = db.get_paths_by_sizes(large_sizes)
        chunk_elapsed = time.perf_counter() - t1
        assert len(matched_paths) == n_rows
        assert chunk_elapsed < 5.0, f"40k-size chunked lookup took too long: {chunk_elapsed:.2f}s"

        # set_content_hashes_batch updates 500 rows in one transaction
        hash_pairs = [(mid, f"h_{mid:06d}") for mid, _ in matched_paths[:500]]
        db.set_content_hashes_batch(hash_pairs)
        remaining = db.get_paths_by_sizes(set(range(50_001, 50_601)))
        assert len(remaining) == 100

        # Facets query must be < 50 ms
        t2 = time.perf_counter()
        facets_cold = db.get_sidebar_facets()
        cold_ms = (time.perf_counter() - t2) * 1000.0
        assert facets_cold["total_models"] == n_rows
        assert len(facets_cold["themes"]) == 4

        t3 = time.perf_counter()
        facets_warm = db.get_sidebar_facets()
        warm_ms = (time.perf_counter() - t3) * 1000.0
        assert facets_warm["total_models"] == n_rows
        assert cold_ms < 50.0, f"Cold facets query exceeded 50 ms: {cold_ms:.2f} ms"
        assert warm_ms < 5.0, f"Warm facets query exceeded 5 ms: {warm_ms:.2f} ms"
    finally:
        db.close()
