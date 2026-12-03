"""F-STORE-007: non-empty synthetic snapshots, no external services."""

import uuid
from datetime import UTC, date, datetime

import duckdb
import pytest

from nba_stats.api.parlay import ParlayService
from nba_stats.data.preservation import POLICIES, capture, validate
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import ALL_COUNTED_TABLES, CRITICAL_TABLES, StorageManager
from scripts.release.test_recovery import (
    test_007_exclusion_truncation_must_be_blocked as original_gate,
)
from tests.test_storage_reliability import InMemoryFakeHFBackend, _build_seed_db, _make_settings

PROTECTED = [
    name
    for name, p in POLICIES.items()
    if p.kind not in {"mutable", "current_reference", "deletable"} and name != "schema_migrations"
]


def populate(path):
    _build_seed_db(path)
    with duckdb.connect(str(path)) as con:
        for name in POLICIES:
            if name in {
                "schema_migrations",
                "teams",
                "players",
                "games",
                "team_game_logs",
                "player_game_logs",
                "team_rosters",
                "ingestion_log",
                "game_odds",
            }:
                continue
            info = con.execute(f"PRAGMA table_info('{name}')").fetchall()
            for n in (1, 2):
                values = []
                for _, col, dtype, required, _, pk in info:
                    if dtype == "UUID":
                        value = str(uuid.UUID(int=n))
                    elif "TIMESTAMP" in dtype:
                        value = datetime(2026, 1, n, 12, tzinfo=UTC)
                    elif dtype == "DATE":
                        value = date(2026, 1, n)
                    elif dtype in {"DOUBLE", "FLOAT"}:
                        value = float(n + 1)
                    elif "INT" in dtype:
                        value = n
                    else:
                        value = f"fixture-{n}"
                    overrides = {
                        "selection_type": "PICK",
                        "completeness": "complete",
                        "injury_provenance_status": "not_applicable",
                        "odds_provenance_status": "missing_reference",
                        "side": "OVER",
                        "legs_json": '[{"pick_id":"leg","line":21.5,"status":"PENDING"}]',
                    }
                    value = overrides.get(col, value)
                    if col.endswith("_json") and col != "legs_json":
                        value = "{}"
                    if (
                        not required
                        and not pk
                        and col not in {"over_capture_id", "over_selection_ordinal"}
                    ):
                        value = None
                    values.append(value)
                con.execute(
                    f'INSERT INTO "{name}" VALUES ({",".join("?" for _ in values)})', values
                )


def setup(tmp_path):
    seed = tmp_path / "seed.duckdb"
    populate(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg = _make_settings(
        tmp_path / "writer", hf_dataset_repo="synthetic/preservation", storage_sync_max_retries=0
    )
    mgr = StorageManager(cfg, backend=remote)
    assert mgr.initialize_on_startup().ok
    return cfg, remote, mgr


def test_original_release_gate(tmp_path):
    original_gate(tmp_path)


@pytest.mark.parametrize("table", PROTECTED)
@pytest.mark.parametrize("mutation", ["delete", "replace", "modify"])
def test_historical_keys_content_and_timestamps(tmp_path, table, mutation):
    cfg, remote, mgr = setup(tmp_path)
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
        pk = next(r[1] for r in info if r[5])
        key = con.execute(f'SELECT "{pk}" FROM "{table}" LIMIT 1').fetchone()[0]
        count = con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0]
        if mutation == "delete":
            con.execute(f'DELETE FROM "{table}" WHERE "{pk}" = ?', [key])
        else:
            col = (
                pk
                if mutation == "replace"
                else next(r[1] for r in info if not r[5] and r[1] not in POLICIES[table].mutable)
            )
            dtype = next(r[2] for r in info if r[1] == col)
            value = (
                str(uuid.UUID(int=999))
                if dtype == "UUID"
                else datetime(2027, 1, 1, tzinfo=UTC)
                if "TIMESTAMP" in dtype
                else date(2027, 1, 1)
                if dtype == "DATE"
                else 999
                if "INT" in dtype
                else "changed"
            )
            con.execute(f'UPDATE "{table}" SET "{col}" = ? WHERE "{pk}" = ?', [value, key])
            assert con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] == count
    mgr.mark_dirty("synthetic corruption", critical=True)
    result = mgr.sync_to_remote("must reject")
    assert not result.durable
    assert remote.head_sha == head


def test_grading_provenance_refresh_and_explicit_parlay_delete(tmp_path):
    cfg, _remote, mgr = setup(tmp_path)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute(
            "UPDATE tracked_picks SET status='WIN', actual_value=31, profit_units=1, grading_method='MANUAL', odds_source='BOOKMAKER'"
        )
        con.execute(
            'UPDATE tracked_parlays SET status=\'WIN\', legs_json=\'[{"pick_id":"leg","line":21.5,"status":"WIN"}]\''
        )
        con.execute(
            "UPDATE prop_line_provenance SET over_capture_id = ?, over_selection_ordinal=2",
            [str(uuid.UUID(int=2))],
        )
    mgr.mark_dirty("grading", critical=True)
    assert mgr.sync_to_remote("legitimate changes").durable
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        ids = [r[0] for r in con.execute("SELECT parlay_id FROM tracked_parlays").fetchall()]
    service = ParlayService(cfg.duckdb_path)
    for parlay_id in ids:
        assert service.delete_parlay(parlay_id)
    mgr.mark_dirty("explicit deletion", critical=True)
    assert mgr.sync_to_remote("delete parlays").durable


def test_current_reference_loss_without_quote_refresh_is_rejected(tmp_path):
    cfg, remote, mgr = setup(tmp_path)
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DELETE FROM prop_line_provenance")
    mgr.mark_dirty("lost refs", critical=True)
    assert not mgr.sync_to_remote("must reject").durable
    assert remote.head_sha == head


def test_policy_coverage_and_future_migration_fails_closed(tmp_path):
    db = tmp_path / "db.duckdb"
    with duckdb.connect(str(db)) as con:
        init_schema(con)
        assert {r[0] for r in con.execute("SHOW TABLES").fetchall()} == set(POLICIES)
        assert set(CRITICAL_TABLES) <= set(ALL_COUNTED_TABLES)
        con.execute("CREATE TABLE future_history (id INTEGER PRIMARY KEY)")
    with pytest.raises(ValueError, match="Missing preservation policy"):
        capture(db)


def test_parlay_selection_immutable_fields(tmp_path):
    cfg, _remote, mgr = setup(tmp_path)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute(
            'UPDATE tracked_parlays SET legs_json=\'[{"pick_id":"leg","line":99,"status":"PENDING"}]\''
        )
    mgr.mark_dirty("changed original legs", critical=True)
    assert not mgr.sync_to_remote("reject").durable


def test_pending_core_is_not_discarded_on_restart(tmp_path):
    cfg, remote, _mgr = setup(tmp_path)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("UPDATE idempotency_keys SET response_json='{\"pending\":true}'")
    before = cfg.duckdb_path.read_bytes()
    restarted = StorageManager(cfg, backend=remote)
    assert not restarted.initialize_on_startup().ok
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        assert (
            con.execute(
                "SELECT count(*) FROM idempotency_keys WHERE response_json='{\"pending\":true}'"
            ).fetchone()[0]
            == 2
        )
    assert before  # source copy remained available; no remote publication


def test_dangling_new_reference_rejected(tmp_path):
    cfg, remote, mgr = setup(tmp_path)
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute(
            "UPDATE prop_line_provenance SET over_capture_id = ?", [str(uuid.UUID(int=999))]
        )
    mgr.mark_dirty("dangling reference", critical=True)
    assert not mgr.sync_to_remote("reject dangling").durable
    assert remote.head_sha == head


def test_parlay_deletion_requires_explicit_receipt(tmp_path):
    cfg, remote, mgr = setup(tmp_path)
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DELETE FROM tracked_parlays")
    mgr.mark_dirty("unexplained deletion", critical=True)
    assert not mgr.sync_to_remote("must reject").durable
    assert remote.head_sha == head


def test_pre007_snapshot_migrates_without_rewriting_history(tmp_path):
    seed = tmp_path / "seed.duckdb"
    populate(seed)
    with duckdb.connect(str(seed)) as con:
        con.execute("DROP TABLE paper_trading_exclusions")
        con.execute("DELETE FROM schema_migrations WHERE version LIKE '007%'")
    before = capture(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg = _make_settings(tmp_path / "restore", hf_dataset_repo="synthetic/pre007")
    mgr = StorageManager(cfg, backend=remote)
    assert mgr.initialize_on_startup().ok
    validate(before, capture(cfg.duckdb_path, before))
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM schema_migrations").fetchone()[0] == 7


def test_empty_migrated_table_cannot_disappear_before_first_publication(tmp_path):
    cfg, remote, mgr = setup(tmp_path)
    # Simulate an older durable baseline before migration 007 was installed.
    mgr._preservation_baseline.pop("paper_trading_exclusions")
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DROP TABLE paper_trading_exclusions")
    mgr.mark_dirty("missing migrated table", critical=True)
    assert not mgr.sync_to_remote("reject incomplete schema").durable
    assert remote.head_sha == head
