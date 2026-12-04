"""Additional release invariants. All rows are synthetic; no network backend."""

import hashlib
import json

import duckdb

from nba_stats.data.migrations import run_migrations
from nba_stats.data.storage import StorageManager
from tests.test_storage_reliability import InMemoryFakeHFBackend, _build_seed_db, _make_settings


def snapshot(path):
    with duckdb.connect(str(path), read_only=True) as con:
        result = {}
        for (table,) in con.execute("SHOW TABLES").fetchall():
            rows = sorted(
                json.dumps(row, default=str)
                for row in con.execute(f'SELECT * FROM "{table}"').fetchall()
            )
            result[table] = {
                "rows": len(rows),
                "sha256": hashlib.sha256("\n".join(rows).encode()).hexdigest(),
            }
        return result


def test_exact_final_schema_roundtrip(tmp_path):
    seed = tmp_path / "seed.duckdb"
    _build_seed_db(seed)
    with duckdb.connect(str(seed)) as con:
        assert run_migrations(con) == []
        assert len(con.execute("SELECT * FROM schema_migrations").fetchall()) == 7
    before = snapshot(seed)
    with duckdb.connect(str(seed)) as con:
        assert run_migrations(con) == []
    assert snapshot(seed) == before
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg = _make_settings(tmp_path / "restore", hf_dataset_repo="synthetic/release")
    manager = StorageManager(cfg, backend=remote)
    assert manager.initialize_on_startup().ok
    assert snapshot(cfg.duckdb_path) == before


def test_007_exclusion_truncation_must_be_blocked(tmp_path):
    seed = tmp_path / "seed.duckdb"
    _build_seed_db(seed)
    with duckdb.connect(str(seed)) as con:
        con.execute(
            "INSERT INTO paper_trading_exclusions (exclusion_id, operation, selection_type, selection_key, exclusion_reason, evaluated_at, schedule_source, game_state_category) VALUES ('00000000-0000-4000-8000-000000000007', 'save_parlay', 'PARLAY_LEG', 'release-leg', 'started', current_timestamp, 'synthetic', 'started')"
        )
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg = _make_settings(
        tmp_path / "writer", hf_dataset_repo="synthetic/release", storage_sync_max_retries=0
    )
    manager = StorageManager(cfg, backend=remote)
    assert manager.initialize_on_startup().ok
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DELETE FROM paper_trading_exclusions")
    manager.mark_dirty("synthetic truncation", critical=True)
    result = manager.sync_to_remote("must reject exclusion loss")
    assert not result.durable, "BLOCKER: migration 007 exclusions can be truncated remotely"


def test_populated_integral_publication_restart(tmp_path):
    # Reuse the nonempty 001-007 matrix fixture; compare every field of every table.
    from nba_stats.data.preservation import CRITICAL_TABLES, validate_references
    from tests.test_storage_preservation import populate

    seed = tmp_path / "integral.duckdb"
    populate(seed)
    validate_references(seed)
    before = snapshot(seed)
    assert all(before[t]["rows"] > 0 for t in CRITICAL_TABLES)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg = _make_settings(tmp_path / "writer", hf_dataset_repo="synthetic/integral",
                         storage_sync_max_retries=0)
    writer = StorageManager(cfg, backend=remote)
    assert writer.initialize_on_startup().ok
    assert snapshot(cfg.duckdb_path) == before
    writer.mark_dirty("integral publication", critical=True)
    remote.drop_response_after_commit = True
    assert writer.sync_to_remote("integral lost response").durable
    restored_cfg = _make_settings(tmp_path / "restored", hf_dataset_repo="synthetic/integral")
    restored = StorageManager(restored_cfg, backend=remote)
    assert restored.initialize_on_startup().ok
    assert snapshot(restored_cfg.duckdb_path) == before
    validate_references(restored_cfg.duckdb_path)
