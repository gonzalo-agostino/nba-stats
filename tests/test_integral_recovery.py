"""Requirement matrix for populated migration and persistence boundaries."""
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

import duckdb
import pytest
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.api.parlay import ParlayService
from nba_stats.data.migrations import MIGRATIONS, run_migrations
from nba_stats.data.preservation import CRITICAL_TABLES, validate_references
from nba_stats.data.storage import StorageManager, StorageTransientError
from tests.integral_fixture import REPO, build, contents
from tests.test_storage_reliability import InMemoryFakeHFBackend, _make_settings


def manager(tmp_path, remote, name):
    cfg = _make_settings(tmp_path / name, hf_dataset_repo=REPO, storage_sync_max_retries=0)
    mgr = StorageManager(cfg, backend=remote)
    assert mgr.initialize_on_startup().ok
    return cfg, mgr


@pytest.mark.parametrize("version", range(8))
def test_every_supported_migration_prefix(tmp_path, version):
    path = tmp_path / "legacy.duckdb"
    build(path, version)
    before = contents(path)
    assert all(rows for table, rows in before.items() if table != "schema_migrations")
    with duckdb.connect(str(path)) as con:
        assert run_migrations(con) == [v for v, _, _ in MIGRATIONS[version:]]
        assert run_migrations(con) == []
    after = contents(path)
    for table, rows in before.items():
        for key, row in rows.items():
            actual = after[table][key]["values"]
            assert {col: actual[col] for col in row["values"]} == row["values"]
    assert contents(path) == after
    validate_references(path)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(path)
    cfg, writer = manager(tmp_path, remote, "migrated")
    assert contents(cfg.duckdb_path) == after
    writer.mark_dirty("migrated fixture", critical=True)
    assert writer.sync_to_remote("migrated publication").durable
    restored, _ = manager(tmp_path, remote, "downloaded")
    assert contents(restored.duckdb_path) == after


def test_integral_fail_commit_restart_cas_and_grading(tmp_path):
    seed = tmp_path / "seed.duckdb"
    build(seed)
    expected = contents(seed)
    assert all(expected[t] for t in CRITICAL_TABLES)
    validate_references(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg, writer = manager(tmp_path, remote, "writer")
    stale_cfg, stale = manager(tmp_path, remote, "stale")
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("UPDATE tracked_picks SET status='WIN', actual_value=31, profit_units=.91, grading_method='MANUAL' WHERE pick_id='pick-1'")
    graded = contents(cfg.duckdb_path)
    writer.mark_dirty("legitimate grading", critical=True)
    remote.fail_commit_queue = [StorageTransientError("synthetic precommit failure")]
    assert not writer.sync_to_remote("failure").durable
    assert remote.head_sha == head
    # Pending core is deliberately retained and blocks automatic overwrite on restart.
    restarted = StorageManager(cfg, backend=remote)
    assert not restarted.initialize_on_startup().ok
    assert contents(cfg.duckdb_path) == graded
    remote.drop_response_after_commit = True
    assert writer.sync_to_remote("lost response").durable
    durable_head = remote.head_sha
    with duckdb.connect(str(stale_cfg.duckdb_path)) as con:
        con.execute("UPDATE tracked_picks SET status='LOSS', actual_value=10 WHERE pick_id='pick-1'")
    stale_contents = contents(stale_cfg.duckdb_path)
    stale.mark_dirty("obsolete writer", critical=True)
    assert not stale.sync_to_remote("CAS rejection").durable
    assert remote.head_sha == durable_head
    assert contents(stale_cfg.duckdb_path) == stale_contents
    restored_cfg, restored = manager(tmp_path, remote, "restored")
    assert contents(restored_cfg.duckdb_path) == graded
    assert ParlayService(restored_cfg.duckdb_path).delete_parlay("parlay-1")
    deleted = contents(restored_cfg.duckdb_path)
    assert len(deleted["tracked_parlays"]) == 1
    assert len(deleted["grading_audit_log"]) == 3
    restored.mark_dirty("authorized deletion", critical=True)
    assert restored.sync_to_remote("delete receipt").durable
    final_cfg, _ = manager(tmp_path, remote, "final")
    assert contents(final_cfg.duckdb_path) == deleted


@pytest.mark.parametrize("mutation", ["partial", "same_count", "historical", "reference"])
def test_integral_corruption_cannot_publish(tmp_path, mutation):
    seed = tmp_path / "seed.duckdb"
    build(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg, writer = manager(tmp_path, remote, "writer")
    head = remote.head_sha
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        statements = {
            "partial": "DELETE FROM paper_trading_exclusions WHERE selection_key='pick-1'",
            "same_count": "UPDATE odds_observations SET capture_id='00000000-0000-0000-0000-000000000099' WHERE selection_ordinal=1",
            "historical": "UPDATE prediction_snapshots SET features_json='{}' WHERE snapshot_ordinal=1",
            "reference": "UPDATE prop_line_provenance SET over_capture_id='00000000-0000-0000-0000-000000000099' WHERE over_capture_id IS NOT NULL",
        }
        con.execute(statements[mutation])
    writer.mark_dirty("corrupt fixture", critical=True)
    assert not writer.sync_to_remote("must reject").durable
    assert remote.head_sha == head


def test_integral_optional_fields_and_hashes(tmp_path):
    path = tmp_path / "fixture.duckdb"
    build(path)
    rows = contents(path)
    assert rows == contents(path)
    with duckdb.connect(str(path)) as con:
        for (table,) in con.execute("SHOW TABLES").fetchall():
            if table == "schema_migrations":
                continue
            assert con.execute(f'SELECT count(*) FROM "{table}"').fetchone()[0] == (3 if table in {"injury_captures", "odds_observations"} else 2)
            info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
            for _, col, _, required, _, pk in info:
                if not required and not pk and col not in {"estimated_prob", "actual_value", "graded_at", "profit_units", "grading_method", "effective_odds", "error_message", "prev_actual_value", "prev_profit_units", "prev_grading_method"}:
                    values = con.execute(f'SELECT "{col}" FROM "{table}"').fetchall()
                    assert any(v[0] is None for v in values), (table, col)
                    assert any(v[0] is not None for v in values), (table, col)
        assert len(json.loads(con.execute("SELECT features_json FROM prediction_snapshots LIMIT 1").fetchone()[0])) == 96
        for side in ("over", "under"):
            rows = con.execute(f"SELECT o.side, o.line, o.decimal_price, p.line, p.{side}_odds FROM prop_line_provenance p JOIN odds_observations o ON p.{side}_capture_id=o.capture_id AND p.{side}_selection_ordinal=o.selection_ordinal WHERE p.{side}_capture_id IS NOT NULL").fetchall()
            assert rows and all(s == side.upper() and line == expected_line and price == expected_price for s, line, price, expected_line, expected_price in rows)
        assert con.execute("SELECT count(*) FROM prediction_runs p LEFT JOIN injury_captures i ON p.injury_capture_id=i.capture_id WHERE p.injury_capture_id IS NOT NULL AND i.capture_id IS NULL").fetchone()[0] == 0
        assert con.execute("SELECT count(*) FROM prediction_snapshots p LEFT JOIN injury_observations i ON p.injury_capture_id=i.capture_id AND p.injury_observation_ordinal=i.observation_ordinal WHERE p.injury_capture_id IS NOT NULL AND i.capture_id IS NULL").fetchone()[0] == 0


def test_integral_pending_histories_recover_original_timestamps(tmp_path):
    seed = tmp_path / "seed.duckdb"
    build(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg, writer = manager(tmp_path, remote, "pending")
    tables = [t for t in CRITICAL_TABLES if t.startswith(("odds_", "injury_", "prediction_", "paper_trading_exclusions"))]
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        for table in tables:
            info = con.execute(f"PRAGMA table_info('{table}')").fetchall()
            fields = ["'00000000-0000-0000-0000-000000000099'::UUID" if r[2] == "UUID" else f'"{r[1]}"' for r in info]
            # Select populated (non-null reference) variant deterministically.
            keys = ",".join(f'"{r[1]}"' for r in info if r[5])
            con.execute(f'INSERT INTO "{table}" SELECT {",".join(fields)} FROM "{table}" ORDER BY {keys} LIMIT 1')
    before = contents(cfg.duckdb_path)
    writer.mark_dirty("pending linked histories", critical=True)
    remote.fail_commit_queue = [StorageTransientError("before commit")]
    head = remote.head_sha
    assert not writer.sync_to_remote("pending").durable
    assert remote.head_sha == head
    restarted = StorageManager(cfg, backend=remote)
    assert restarted.initialize_on_startup().ok
    assert contents(cfg.duckdb_path) == before
    validate_references(cfg.duckdb_path)
    assert restarted.sync_to_remote("recovered pending").durable
    final_cfg, _ = manager(tmp_path, remote, "pending-final")
    assert contents(final_cfg.duckdb_path) == before


def test_builder_coexists_with_service_connection_without_mutating_history(tmp_path):
    cfg = _make_settings(tmp_path / "api", hf_dataset_repo="")
    cfg.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
    build(cfg.duckdb_path)
    tipoff = datetime.now(UTC) + timedelta(days=1)
    game_date = tipoff.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    slate = MagicMock()
    slate.get_today_slate.return_value = {
        "game_date": game_date, "source": "nba_cdn_live", "freshness": "fresh",
        "stale": False, "fallback": False, "age_seconds": 0,
        "games": [{"game_id": f"future-{n}", "game_state": "pre",
                   "game_status": "Scheduled", "commence_time_utc": tipoff.isoformat(),
                   "schedule_source": "nba_cdn_live"} for n in (1, 2)],
    }
    odds = MagicMock()
    odds.build_prop_board.return_value = {"game_date": game_date, "items": [
        {"id": f"future-pick-{n}", "game_id": f"future-{n}", "player_id": n,
         "player_name": f"Synthetic Player {n}", "team_abbreviation": "AAA",
         "opponent_abbreviation": "BBB", "stat": "pts", "recommended_side": "OVER",
         "line": 10.5, "odds_decimal": 1.9, "bookmaker": "synthetic", "ml_projection": 12.,
         "ml_edge": 1.5, "ml_agrees": True, "conviction_score": 80,
         "l10": {"hits": 6, "total": 10, "pct": 60.}} for n in (1, 2)]}
    app = create_app(settings=cfg, simulator=MagicMock(), odds_service=odds,
                     slate_service=slate, injury_service=MagicMock())
    with TestClient(app, raise_server_exceptions=False) as client:
        before = contents(cfg.duckdb_path)
        # Deterministic reproduction of an overlapping performance/service connection.
        with duckdb.connect(str(cfg.duckdb_path)) as service_connection:
            assert service_connection.execute("SELECT count(*) FROM tracked_picks").fetchone()[0]
            response = client.post("/api/v1/props/build-parlay?client_contract=2", json={"target_odds": 3.5})
        assert response.status_code == 200, response.text
        assert response.json()["parlays"]
        first = response.json()["parlays"][0]
        assert first["estimated_prob_pct"] is None
        assert first["implied_prob_pct"] is None
        assert first["ev_pct"] is None
        assert contents(cfg.duckdb_path) == before
