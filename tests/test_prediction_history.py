"""Comprehensive Point-in-Time Prediction History test suite (Fase 0.6c).

Uses synthetic fixtures, isolated temporary DuckDB databases, and mocked providers.
NEVER connects to Hugging Face, ESPN, The Odds API, or production data.
"""

from __future__ import annotations

import json
import os
import shutil
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest
import requests

from nba_stats.api.injuries import InjuryService
from nba_stats.api.odds import OddsService
from nba_stats.api.paper_trading import nba_today
from nba_stats.config import Settings
from nba_stats.data import migrations
from nba_stats.data.historical_context import HistoryBoundary
from nba_stats.data.injury_history import (
    append_injury_capture,
    create_injury_history,
    parse_injury_capture,
    publish_injury_availability,
    resolve_injury_players,
)
from nba_stats.data.odds_history import (
    append_observations,
    parse_observations,
    publish_availability,
)
from nba_stats.data.prediction_history import (
    append_prediction_market_bindings,
    append_prediction_run,
    deterministic_binding_id,
    get_market_bindings_for_prediction,
    latest_prediction_snapshot,
    publish_prediction_availability,
    resolve_exact_odds_reference,
    validate_injury_context_for_run,
)
from nba_stats.data.schema import init_schema
from nba_stats.simulator.schemas import ScenarioRequest
from nba_stats.simulator.what_if import WhatIfSimulator
from tests.test_simulator import _build_temp_warehouse_and_models

NOW = datetime(2026, 1, 15, 19, 0, tzinfo=UTC)
CAP_INJ_1 = "20000000-0000-0000-0000-000000000001"
CAP_INJ_2 = "20000000-0000-0000-0000-000000000002"
CAP_ODDS_1 = "30000000-0000-0000-0000-000000000001"
RUN_1 = "40000000-0000-0000-0000-000000000001"


@pytest.fixture(scope="module")
def trained_template(tmp_path_factory: pytest.TempPathFactory) -> Settings:
    """Build synthetic DuckDB + LightGBM models once per module for fast isolated copies."""
    base_dir = tmp_path_factory.mktemp("pred_hist_template")
    return _build_temp_warehouse_and_models(base_dir)


def _clone_env(template: Settings, dest: Path) -> Settings:
    dest.mkdir(parents=True, exist_ok=True)
    shutil.copytree(template.data_dir, dest / "data")
    shutil.copytree(template.models_dir, dest / "artifacts" / "models")
    return Settings(
        _env_file=None,
        nba_stats_data_dir=dest / "data",
        project_root=dest,
        app_env="test",
        hf_dataset_repo=None,
        hf_token=None,
        the_odds_api_key=None,
    )


def _espn_payload(player_name: str, status: str, *, player_id: str = "espn-101") -> dict[str, object]:
    return {
        "timestamp": "2026-01-15T18:45:00Z",
        "injuries": [
            {
                "team": {"abbreviation": "DEN"},
                "injuries": [
                    {
                        "athlete": {"displayName": player_name, "id": player_id},
                        "status": status,
                        "shortComment": "Synthetic injury note",
                        "date": "2026-01-15T18:30:00Z",
                    }
                ],
            }
        ],
    }


def test_reproducible_prediction_real_features_parity_and_cache_dedup(
    trained_template: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Real model artifact hash, real features, field parity, cache hit dedup, and distinct runs."""
    monkeypatch.setattr("nba_stats.simulator.what_if.nba_today", lambda: date(2026, 1, 15))
    cfg_plain = _clone_env(trained_template, tmp_path / "plain")
    cfg_hist = _clone_env(trained_template, tmp_path / "hist")

    sim_plain = WhatIfSimulator(settings=cfg_plain)
    sim_plain.record_prediction_history = False

    sim_hist = WhatIfSimulator(settings=cfg_hist)
    sim_hist.record_prediction_history = True

    assert len(sim_hist.model_artifact_sha256) == 64
    assert sim_hist.model_artifact_sha256 == sim_plain.model_artifact_sha256
    assert len(sim_hist.feature_version) == 16

    req = ScenarioRequest(
        player_name="Jamal Murray",
        opponent_team="LAL",
        is_home=True,
    )
    res_plain = sim_plain.simulate(req, game_date="2026-01-15")
    res_hist_1 = sim_hist.simulate(req, game_date="2026-01-15", game_id="0022500100")

    # Field-by-field consumer parity
    assert res_hist_1.model_dump() == res_plain.model_dump()

    # Cache hit MUST NOT generate a duplicate inference run
    res_hist_cached = sim_hist.simulate(req, game_date="2026-01-15", game_id="0022500100")
    assert res_hist_cached.model_dump() == res_hist_1.model_dump()

    with duckdb.connect(str(cfg_hist.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM prediction_run_availability").fetchone() == (1,)
        # No odds were used -> 0 market bindings
        assert con.execute("SELECT count(*) FROM prediction_market_bindings").fetchone() == (0,)

        snap = latest_prediction_snapshot(
            con,
            nba_player_id=102,
            stat="pts",
            cutoff=datetime.now(UTC) + timedelta(seconds=1),
            game_id="0022500100",
        )
        assert snap is not None
        assert snap["projected_value"] == res_hist_1.scenario_projection.pts
        assert snap["projected_minutes"] == res_hist_1.scenario_projection.min
        assert snap["model_version"] == sim_hist.model_version
        assert snap["model_artifact_sha256"] == sim_hist.model_artifact_sha256
        assert snap["feature_version"] == sim_hist.feature_version
        feats = json.loads(snap["features_json"])
        assert "pred_min" in feats
        assert feats["pred_min"] == pytest.approx(res_hist_1.scenario_projection.min, abs=1e-2)
        for col in sim_hist.stage1_features:
            assert col in feats

    # Second distinct execution (after cache clear) with identical inputs creates a second run
    sim_hist._sim_result_cache.clear()
    res_hist_2 = sim_hist.simulate(req, game_date="2026-01-15", game_id="0022500100")
    assert res_hist_2.model_dump() == res_hist_1.model_dump()
    with duckdb.connect(str(cfg_hist.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM prediction_run_availability").fetchone() == (2,)


def test_idempotency_exact_cutoff_and_future_exclusion(
    trained_template: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Replaying the same run_id is idempotent; cutoff is inclusive UTC; future runs excluded."""
    monkeypatch.setattr("nba_stats.simulator.what_if.nba_today", lambda: date(2026, 1, 15))
    cfg = _clone_env(trained_template, tmp_path / "cutoff")
    sim = WhatIfSimulator(settings=cfg)
    sim.record_prediction_history = True

    req = ScenarioRequest(player_name="Jamal Murray", opponent_team="LAL", is_home=True)
    with patch("nba_stats.simulator.what_if.publish_prediction_availability") as mock_pub:
        mock_pub.return_value = 0
        sim.simulate(req, game_date="2026-01-15", game_id="G-CUTOFF", run_id=RUN_1)

    with duckdb.connect(str(cfg.duckdb_path)) as con:
        # Unconfirmed run is excluded from Point-in-Time queries
        assert (
            latest_prediction_snapshot(
                con, nba_player_id=102, stat="pts", cutoff=datetime.now(UTC) + timedelta(hours=1)
            )
            is None
        )
        gen_at = con.execute(
            "SELECT generated_at FROM prediction_runs WHERE run_id = ?::UUID", [RUN_1]
        ).fetchone()[0].astimezone(UTC)

        t_avail = gen_at + timedelta(minutes=3)
        assert publish_prediction_availability(con, t_avail, run_ids=[RUN_1]) == 1
        # Idempotent availability replay
        assert publish_prediction_availability(con, t_avail + timedelta(minutes=1), run_ids=[RUN_1]) == 0

        # Before availability -> excluded
        assert (
            latest_prediction_snapshot(
                con, nba_player_id=102, stat="pts", cutoff=t_avail - timedelta(microseconds=1)
            )
            is None
        )
        # Exact inclusive cutoff -> included
        exact = latest_prediction_snapshot(con, nba_player_id=102, stat="pts", cutoff=t_avail)
        assert exact is not None
        assert str(exact["run_id"]) == RUN_1
        assert exact["available_at"] == t_avail

        # Naive cutoff rejected
        with pytest.raises(ValueError, match="zona horaria"):
            latest_prediction_snapshot(
                con, nba_player_id=102, stat="pts", cutoff=t_avail.replace(tzinfo=None)
            )

        # Idempotent append_prediction_run with same run_id
        run_row = dict(
            zip(
                [d[0] for d in con.execute("SELECT * FROM prediction_runs LIMIT 0").description],
                con.execute("SELECT * FROM prediction_runs WHERE run_id = ?::UUID", [RUN_1]).fetchone(),
                strict=True,
            )
        )
        assert append_prediction_run(con, run_row, []) is False


def test_injury_provenance_stale_missing_persistence_failed_and_concurrent_change(
    trained_template: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Records exact injury context actually used: verified, stale-if-error, missing, persistence_failed, concurrent."""
    monkeypatch.setattr("nba_stats.simulator.what_if.nba_today", lambda: date(2026, 1, 15))
    cfg = _clone_env(trained_template, tmp_path / "inj_ctx")
    inj_svc = InjuryService(ttl_seconds=600, duckdb_path=cfg.duckdb_path)
    sim = WhatIfSimulator(settings=cfg)
    sim.record_prediction_history = True

    # 1. Verified capture
    with patch.object(
        inj_svc, "_fetch_raw_json", return_value=_espn_payload("Nikola Jokić", "Out")
    ) as fetch_mock:
        inj_v1 = inj_svc.get_injuries()
        assert fetch_mock.call_count == 1
    cap_v1 = inj_v1["history_provenance"]["capture_id"]
    assert inj_v1["history_provenance"]["persisted"] is True
    assert inj_v1["history_provenance"]["availability_confirmed"] is True

    # Concurrent context change: InjuryService refreshes to a NEW capture v2 while an in-flight
    # prediction still holds inj_v1 -> MUST link cap_v1, NOT cap_v2!
    with patch.object(
        inj_svc, "_fetch_raw_json", return_value=_espn_payload("Jamal Murray", "Questionable")
    ):
        inj_v2 = inj_svc.get_injuries(force_refresh=True)
    cap_v2 = inj_v2["history_provenance"]["capture_id"]
    assert cap_v2 != cap_v1

    sim.simulate_team(
        team_id=1,
        opponent_team_id=2,
        out_player_ids=[101],
        game_date="2026-01-15",
        game_id="G-CONC",
        injury_context=inj_v1,
        source="props_board",
    )
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        row = con.execute(
            "SELECT injury_capture_id, injury_provenance_status FROM prediction_runs WHERE game_id = 'G-CONC'"
        ).fetchone()
        assert str(row[0]) == cap_v1  # exact v1 capture, NOT v2!
        assert row[1] == "verified_capture"

    # 2. Stale-if-error: provider times out, InjuryService serves cached v2 as stale_if_error
    with patch.object(inj_svc, "_fetch_raw_json", side_effect=requests.Timeout("timeout")):
        inj_stale = inj_svc.get_injuries(force_refresh=True)
    assert inj_stale["freshness"] == "stale_if_error"
    sim._sim_result_cache.clear()
    sim.simulate_team(
        team_id=1,
        opponent_team_id=2,
        game_date="2026-01-15",
        game_id="G-STALE",
        injury_context=inj_stale,
        source="props_board",
    )
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        row = con.execute(
            "SELECT injury_capture_id, injury_provenance_status, missing_reasons_json FROM prediction_runs WHERE game_id = 'G-STALE'"
        ).fetchone()
        assert str(row[0]) == cap_v2
        assert row[1] == "stale_if_error"
        assert "injury_context_stale_if_error" in row[2]

    # 3. Persistence failure of Injury History -> injury_capture_id MUST be NULL, status persistence_failed
    with (
        patch.object(inj_svc, "_fetch_raw_json", return_value=_espn_payload("Nikola Jokić", "Out")),
        patch(
            "nba_stats.api.injuries.publish_injury_availability",
            side_effect=RuntimeError("disk full"),
        ),
    ):
        inj_failed = inj_svc.get_injuries(force_refresh=True)
    assert inj_failed["history_provenance"]["availability_confirmed"] is False
    sim._sim_result_cache.clear()
    sim.simulate_team(
        team_id=1,
        opponent_team_id=2,
        game_date="2026-01-15",
        game_id="G-PERSIST-FAIL",
        injury_context=inj_failed,
        source="props_board",
    )
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        row = con.execute(
            "SELECT injury_capture_id, injury_provenance_status, completeness, missing_reasons_json "
            "FROM prediction_runs WHERE game_id = 'G-PERSIST-FAIL'"
        ).fetchone()
        assert row[0] is None  # never links unconfirmed or different capture
        assert row[1] == "persistence_failed"
        assert row[2] == "partial"
        assert "injury_persistence_failed" in row[3]

    # 4. Missing reference (e.g. mocked injury dict without history_provenance)
    sim._sim_result_cache.clear()
    sim.simulate_team(
        team_id=1,
        opponent_team_id=2,
        game_date="2026-01-15",
        game_id="G-MISSING-REF",
        injury_context={
            "by_name": {"nikola jokic": {"player_name": "Nikola Jokić", "status": "OUT"}},
            "fingerprint": "mock-fp",
            "fallback": False,
        },
        source="props_board",
    )
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        row = con.execute(
            "SELECT injury_capture_id, injury_provenance_status, injury_context_json, missing_reasons_json "
            "FROM prediction_runs WHERE game_id = 'G-MISSING-REF'"
        ).fetchone()
        assert row[0] is None
        assert row[1] == "missing_reference"
        assert "Nikola Jokić" in row[2]  # effective input preserved!
        assert "injury_reference_missing" in row[3]

    # 5. Future injury capture is rejected by validate_injury_context_for_run
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        cap_future, obs_future = parse_injury_capture(
            _espn_payload("Nikola Jokić", "Out"),
            capture_id=CAP_INJ_1,
            observed_at=NOW + timedelta(hours=2),
            storage_repo=None,
        )
        resolve_injury_players(con, obs_future)
        append_injury_capture(con, cap_future, obs_future)
        publish_injury_availability(con, NOW + timedelta(hours=2, minutes=1), capture_ids=[CAP_INJ_1])

        checked = validate_injury_context_for_run(
            con,
            injury_context={
                "history_provenance": {
                    "capture_id": CAP_INJ_1,
                    "persisted": True,
                    "availability_confirmed": True,
                    "completeness": "complete",
                }
            },
            prediction_cutoff=NOW,
        )
        assert checked["injury_capture_id"] is None
        assert checked["injury_provenance_status"] == "missing_reference"
        assert "injury_capture_not_available_at_cutoff" in checked["missing_reasons"]


def test_market_bindings_exact_thresholds_estimated_legacy_and_zero_extra_calls(
    trained_template: Settings, tmp_path: Path
) -> None:
    """Verifies exact (capture_id, selection_ordinal) per threshold, estimated/legacy NULL refs, and 0 extra HTTP calls."""
    cfg = _clone_env(trained_template, tmp_path / "bindings")
    today = nba_today()
    sim = WhatIfSimulator(settings=cfg)
    sim.record_prediction_history = True

    # Seed verified odds_observations with TWO different thresholds (20.5 and 21.5)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        odds_rows = parse_observations(
            {
                "bookmakers": [
                    {
                        "key": "fanduel",
                        "markets": [
                            {
                                "key": "player_points",
                                "outcomes": [
                                    {
                                        "name": "Over",
                                        "point": 20.5,
                                        "price": 1.91,
                                        "description": "Jamal Murray",
                                        "player_id": "p-murray",
                                    },
                                    {
                                        "name": "Under",
                                        "point": 20.5,
                                        "price": 1.89,
                                        "description": "Jamal Murray",
                                        "player_id": "p-murray",
                                    },
                                    {
                                        "name": "Over",
                                        "point": 21.5,
                                        "price": 2.15,
                                        "description": "Jamal Murray",
                                        "player_id": "p-murray",
                                    },
                                ],
                            }
                        ],
                    }
                ]
            },
            capture_id=CAP_ODDS_1,
            event_id="evt-den-lal",
            observed_at=NOW,
            storage_repo=None,
        )
        OddsService._resolve_observation_players(con, odds_rows)
        append_observations(con, odds_rows)
        publish_availability(con, NOW + timedelta(seconds=10), capture_ids=[CAP_ODDS_1])

        ord_205_over = next(
            r["selection_ordinal"]
            for r in odds_rows
            if r["side"] == "OVER" and abs(r["line"] - 20.5) < 1e-6
        )
        ord_205_under = next(
            r["selection_ordinal"]
            for r in odds_rows
            if r["side"] == "UNDER" and abs(r["line"] - 20.5) < 1e-6
        )
        ord_215_over = next(
            r["selection_ordinal"]
            for r in odds_rows
            if r["side"] == "OVER" and abs(r["line"] - 21.5) < 1e-6
        )

        # Verify distinct thresholds map to distinct selection_ordinals when propagated
        ref_205 = resolve_exact_odds_reference(
            con,
            event_id="evt-den-lal",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=20.5,
            decimal_price=1.91,
            player_name="Jamal Murray",
            nba_player_id=102,
            cutoff=NOW + timedelta(minutes=1),
            odds_source="THE_ODDS_API",
            odds_capture_id=CAP_ODDS_1,
            odds_selection_ordinal=ord_205_over,
        )
        ref_215 = resolve_exact_odds_reference(
            con,
            event_id="evt-den-lal",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=21.5,
            decimal_price=2.15,
            player_name="Jamal Murray",
            nba_player_id=102,
            cutoff=NOW + timedelta(minutes=1),
            odds_source="THE_ODDS_API",
            odds_capture_id=CAP_ODDS_1,
            odds_selection_ordinal=ord_215_over,
        )
        assert ref_205["odds_provenance_status"] == "verified_observation"
        assert ref_215["odds_provenance_status"] == "verified_observation"
        assert ref_205["odds_capture_id"] == CAP_ODDS_1
        assert ref_215["odds_capture_id"] == CAP_ODDS_1
        assert ref_205["odds_selection_ordinal"] != ref_215["odds_selection_ordinal"]

        # Future odds cutoff excluded -> cached_without_capture with NULL refs
        ref_future = resolve_exact_odds_reference(
            con,
            event_id="evt-den-lal",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=20.5,
            decimal_price=1.91,
            player_name="Jamal Murray",
            nba_player_id=102,
            cutoff=NOW + timedelta(seconds=5),  # before available_at (NOW+10s)
            odds_source="THE_ODDS_API",
            odds_capture_id=CAP_ODDS_1,
            odds_selection_ordinal=ord_205_over,
        )
        assert ref_future["odds_capture_id"] is None
        assert ref_future["odds_selection_ordinal"] is None
        assert ref_future["odds_provenance_status"] == "cached_without_capture"

        # Estimated & legacy odds -> NULL refs + explicit status
        ref_est = resolve_exact_odds_reference(
            con,
            event_id="evt-den-lal",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=20.5,
            decimal_price=1.91,
            player_name="Jamal Murray",
            nba_player_id=102,
            cutoff=NOW + timedelta(minutes=1),
            odds_source="ESTIMATED_DEFAULT",
        )
        assert ref_est["odds_capture_id"] is None
        assert ref_est["odds_provenance_status"] == "estimated_price"

        ref_legacy = resolve_exact_odds_reference(
            con,
            event_id="evt-den-lal",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=20.5,
            decimal_price=1.91,
            player_name="Jamal Murray",
            nba_player_id=102,
            cutoff=NOW + timedelta(minutes=1),
            odds_source="UNKNOWN",
        )
        assert ref_legacy["odds_capture_id"] is None
        assert ref_legacy["odds_provenance_status"] == "legacy_line"

        # Seed prop_lines + prop_line_provenance for build_prop_board (0 external requests!)
        con.execute(
            """
            INSERT INTO prop_lines VALUES
            (?, 'evt-den-lal', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
             'Jamal Murray', 'jamal murray', 'pts', 20.5, 1.91, 1.89, current_timestamp)
            """,
            [today],
        )
        con.execute(
            """
            INSERT INTO prop_line_provenance VALUES
            (?, 'evt-den-lal', 'fanduel', 'jamal murray', 'pts', 20.5,
             1.91, ?::UUID, ?, 1.89, ?::UUID, ?)
            """,
            [today, CAP_ODDS_1, ord_205_over, CAP_ODDS_1, ord_205_under],
        )

    odds_svc = OddsService(cfg.duckdb_path, api_key=None)
    inj_svc = InjuryService(ttl_seconds=600, duckdb_path=cfg.duckdb_path)
    slate = MagicMock()
    slate.get_cached_espn_game_odds.return_value = []
    slate.get_today_slate.return_value = {
        "game_date": today.isoformat(),
        "games": [
            {
                "game_id": "0022500999",
                "away_team_id": 2,
                "home_team_id": 1,
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "away_b2b": False,
                "home_b2b": False,
                "status_code": 1,
            }
        ],
    }

    with (
        patch.object(inj_svc, "_fetch_raw_json", return_value=_espn_payload("Nikola Jokić", "Out")) as espn_fetch,
        patch.object(odds_svc, "_fetch_events", side_effect=AssertionError("no paid calls")) as _,
    ):
        board_1 = odds_svc.build_prop_board(sim, slate, inj_svc, game_date_str=today.isoformat())
        # Second call hits board cache -> 0 new runs, 0 new bindings, 0 extra ESPN calls
        board_2 = odds_svc.build_prop_board(sim, slate, inj_svc, game_date_str=today.isoformat())
        assert espn_fetch.call_count == 1
        assert board_2["meta"]["cache_hit"] is True
        assert len(board_1["items"]) == 1

    with duckdb.connect(str(cfg.duckdb_path)) as con:
        bindings = con.execute(
            """
            SELECT prediction_id, odds_capture_id, odds_selection_ordinal, odds_provenance_status, line
            FROM prediction_market_bindings
            """
        ).fetchall()
        assert len(bindings) == 1
        pred_id, cap_id, sel_ord, prov_status, line_val = bindings[0]
        assert str(cap_id) == CAP_ODDS_1
        assert sel_ord is not None
        assert prov_status == "verified_observation"
        assert line_val == pytest.approx(20.5)

        # Query helper returns exact binding
        fetched = get_market_bindings_for_prediction(con, prediction_id=str(pred_id))
        assert len(fetched) == 1
        assert str(fetched[0]["odds_capture_id"]) == CAP_ODDS_1

        # Idempotent binding append does not duplicate
        bid = deterministic_binding_id(
            prediction_id=str(pred_id),
            binding_source="props_board",
            event_id="evt-den-lal",
            bookmaker="fanduel",
            market="player_points",
            side=fetched[0]["side"],
            line=20.5,
            odds_capture_id=CAP_ODDS_1,
            odds_selection_ordinal=sel_ord,
        )
        assert str(fetched[0]["binding_id"]) == bid
        assert append_prediction_market_bindings(con, [fetched[0]]) == 0


def test_double_migration_005_preserves_all_prior_tables(tmp_path: Path) -> None:
    """Migration 005 is additive, idempotent on double run, and preserves picks, odds & injury history."""
    db_path = tmp_path / "pre005.duckdb"
    pre_005 = tuple(m for m in migrations.MIGRATIONS if m[0] < "005_prediction_history")
    with duckdb.connect(str(db_path)) as con:
        with patch.object(migrations, "MIGRATIONS", pre_005):
            init_schema(con)

        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, game_date, player_id, player_name, team_abbreviation, opponent_abbreviation,
                stat, bookmaker, side, line, odds_decimal, projected_value, edge, status,
                profit_units, created_at, grading_method, odds_source
            ) VALUES (
                'pick-005-legacy', DATE '2026-01-10', 102, 'Jamal Murray', 'DEN', 'LAL',
                'pts', 'fanduel', 'OVER', 20.5, 1.91, 23.0, 2.5, 'WIN',
                0.91, TIMESTAMP '2026-01-10 18:00:00', 'AUTO_BOXSCORE', 'THE_ODDS_API'
            )
            """
        )
        cap_inj, obs_inj = parse_injury_capture(
            _espn_payload("Nikola Jokić", "Out"),
            capture_id=CAP_INJ_2,
            observed_at=NOW,
            storage_repo=None,
        )
        append_injury_capture(con, cap_inj, obs_inj)
        publish_injury_availability(con, NOW + timedelta(seconds=5), capture_ids=[CAP_INJ_2])

        first = migrations.run_migrations(con)
        second = migrations.run_migrations(con)
        assert "005_prediction_history" in first
        assert "006_odds_line_provenance" in first
        assert second == []

        assert con.execute("SELECT count(*), sum(profit_units) FROM tracked_picks").fetchone() == (1, 0.91)
        assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM injury_observations").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM prediction_snapshots").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM prediction_market_bindings").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM prediction_run_availability").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM prop_line_provenance").fetchone() == (0,)


def test_data04_capture_a_b_c_cache_propagation_no_value_inference_and_identity(
    trained_template: Settings, tmp_path: Path
) -> None:
    """DATA-04 mandatory regressions:
    1-5: Captures A (1.90), B (1.80), C (1.90); consumer using A from cache MUST reference A, never C.
    6: Unknown original capture -> NULL reference + explicit incomplete provenance.
    7: Contradictory NBA player_id with matching player_name -> rejected (fail-closed).
    8: Partial updates with independent per-side (OVER/UNDER) capture references.
    9: Cache hits, restarts (new OddsService instance), and StorageManager recovery.
    10: Field-by-field business output parity and simulator cache non-invalidation.
    """
    cfg = _clone_env(trained_template, tmp_path / "data04")
    today = nba_today()
    cap_a = "aaaaaaaa-0000-4000-8000-00000000000a"
    cap_b = "bbbbbbbb-0000-4000-8000-00000000000b"
    cap_c = "cccccccc-0000-4000-8000-00000000000c"

    def _payload(over_price: float | None, under_price: float | None) -> dict[str, Any]:
        outcomes: list[dict[str, Any]] = []
        if over_price is not None:
            outcomes.append(
                {
                    "name": "Over",
                    "point": 20.5,
                    "price": over_price,
                    "description": "Jamal Murray",
                    "player_id": "p-murray",
                }
            )
        if under_price is not None:
            outcomes.append(
                {
                    "name": "Under",
                    "point": 20.5,
                    "price": under_price,
                    "description": "Jamal Murray",
                    "player_id": "p-murray",
                }
            )
        return {
            "bookmakers": [
                {
                    "key": "fanduel",
                    "markets": [{"key": "player_points", "outcomes": outcomes}],
                }
            ]
        }

    odds_svc = OddsService(cfg.duckdb_path, api_key="fake-key")
    events = [
        {
            "id": "evt-abc",
            "commence_time": f"{today.isoformat()}T23:30:00Z",
            "home_team": "Denver Nuggets",
            "away_team": "Los Angeles Lakers",
        }
    ]

    # Step 1: Capture A (OVER 1.90, UNDER 1.90) persisted through real OddsService pipeline
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", return_value=_payload(1.90, 1.90)),
        patch("nba_stats.api.odds.uuid.uuid4", return_value=cap_a),
    ):
        cnt, used_cache = odds_svc.fetch_and_cache_lines(
            today, markets=("player_points",), force_refresh=True
        )
        assert cnt == 1
        assert used_cache is False

    # Steps 2 & 3: Insert later Captures B (1.80) and C (1.90) into odds_observations ONLY
    # while prop_lines cache still holds Capture A (1.90).
    t_b = datetime.now(UTC) + timedelta(seconds=2)
    t_c = datetime.now(UTC) + timedelta(seconds=4)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        obs_b = parse_observations(
            _payload(1.80, 1.80),
            capture_id=cap_b,
            event_id="evt-abc",
            observed_at=t_b,
            storage_repo=None,
        )
        obs_c = parse_observations(
            _payload(1.90, 1.90),
            capture_id=cap_c,
            event_id="evt-abc",
            observed_at=t_c,
            storage_repo=None,
        )
        OddsService._resolve_observation_players(con, obs_b)
        OddsService._resolve_observation_players(con, obs_c)
        append_observations(con, obs_b)
        append_observations(con, obs_c)
        publish_availability(con, t_b + timedelta(seconds=1), capture_ids=[cap_b])
        publish_availability(con, t_c + timedelta(seconds=1), capture_ids=[cap_c])

        # Verify historical observations A, B, C are all intact and unmodified
        caps_in_db = {
            str(r[0])
            for r in con.execute("SELECT DISTINCT capture_id FROM odds_observations").fetchall()
        }
        assert {cap_a, cap_b, cap_c}.issubset(caps_in_db)

    # Step 4 & 5 & 9: Restarted OddsService reads A from DuckDB cache (0 provider calls)
    restarted_odds = OddsService(cfg.duckdb_path, api_key=None)
    cached_lines_no_prov = restarted_odds.get_lines_for_date(today)
    cached_lines_with_prov = restarted_odds.get_lines_for_date(today, include_provenance=True)
    # Business shape preserved when include_provenance=False
    assert "over_capture_id" not in cached_lines_no_prov[0]
    assert cached_lines_with_prov[0]["over_capture_id"] == cap_a
    assert cached_lines_with_prov[0]["under_capture_id"] == cap_a

    # Build prop board using restarted service -> binding MUST reference Capture A, NEVER Capture C!
    sim = WhatIfSimulator(settings=cfg)
    sim.record_prediction_history = True
    inj_svc = InjuryService(ttl_seconds=600, duckdb_path=cfg.duckdb_path)
    slate = MagicMock()
    slate.get_cached_espn_game_odds.return_value = []
    slate.get_today_slate.return_value = {
        "game_date": today.isoformat(),
        "games": [
            {
                "game_id": "0022500999",
                "away_team_id": 2,
                "home_team_id": 1,
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "away_b2b": False,
                "home_b2b": False,
                "status_code": 1,
            }
        ],
    }

    with (
        patch.object(inj_svc, "_fetch_raw_json", return_value=_espn_payload("Nikola Jokić", "Out")),
        patch.object(restarted_odds, "_fetch_events", side_effect=AssertionError("0 paid calls")),
    ):
        dv_before = sim.data_version
        board_1 = restarted_odds.build_prop_board(sim, slate, inj_svc, game_date_str=today.isoformat())
        # Simulator data_version MUST NOT be invalidated by prediction history / binding writes
        assert sim.data_version == dv_before
        board_2 = restarted_odds.build_prop_board(sim, slate, inj_svc, game_date_str=today.isoformat())
        assert board_2["meta"]["cache_hit"] is True
        assert board_1["items"] == board_2["items"]

    with duckdb.connect(str(cfg.duckdb_path)) as con:
        rows = con.execute(
            """
            SELECT odds_capture_id, odds_selection_ordinal, odds_provenance_status
            FROM prediction_market_bindings
            WHERE event_id = 'evt-abc'
            """
        ).fetchall()
        assert len(rows) == 1
        assert str(rows[0][0]) == cap_a
        assert str(rows[0][0]) != cap_c
        assert rows[0][1] is not None
        assert rows[0][2] == "verified_observation"

        # Step 6: Unknown original capture (no propagated capture_id) -> NULL ref, NEVER value match C!
        ref_unknown = resolve_exact_odds_reference(
            con,
            event_id="evt-abc",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=20.5,
            decimal_price=1.90,
            player_name="Jamal Murray",
            nba_player_id=102,
            cutoff=t_c + timedelta(minutes=1),
            odds_source="THE_ODDS_API",
            odds_capture_id=None,
            odds_selection_ordinal=None,
        )
        assert ref_unknown["odds_capture_id"] is None
        assert ref_unknown["odds_selection_ordinal"] is None
        assert ref_unknown["odds_provenance_status"] == "cached_without_capture"
        assert "odds_capture_reference_not_propagated" in ref_unknown["missing_reasons"]

        # Step 7: Contradictory NBA player_id (999999 vs 102) with matching player_name -> FAIL CLOSED!
        ref_id_conflict = resolve_exact_odds_reference(
            con,
            event_id="evt-abc",
            bookmaker="fanduel",
            market="player_points",
            side="OVER",
            line=20.5,
            decimal_price=1.90,
            player_name="Jamal Murray",
            nba_player_id=999999,
            cutoff=t_c + timedelta(minutes=1),
            odds_source="THE_ODDS_API",
            odds_capture_id=cap_a,
            odds_selection_ordinal=cached_lines_with_prov[0]["over_selection_ordinal"],
        )
        assert ref_id_conflict["odds_capture_id"] is None
        assert ref_id_conflict["odds_selection_ordinal"] is None
        assert ref_id_conflict["odds_provenance_status"] == "missing_reference"
        assert "odds_player_id_mismatch" in ref_id_conflict["missing_reasons"]

    # Step 8: Partial update (UNDER-only Capture D at 1.85) preserves OVER from Capture A
    # and updates UNDER to Capture D independently!
    cap_d = "dddddddd-0000-4000-8000-00000000000d"
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", return_value=_payload(None, 1.85)),
        patch("nba_stats.api.odds.uuid.uuid4", return_value=cap_d),
    ):
        odds_svc.fetch_and_cache_lines(today, markets=("player_points",), force_refresh=True)

    merged_lines = odds_svc.get_lines_for_date(today, include_provenance=True)
    assert len(merged_lines) == 1
    assert merged_lines[0]["over_odds"] == pytest.approx(1.90)
    assert merged_lines[0]["over_capture_id"] == cap_a
    assert merged_lines[0]["under_odds"] == pytest.approx(1.85)
    assert merged_lines[0]["under_capture_id"] == cap_d
    assert merged_lines[0]["over_capture_id"] != merged_lines[0]["under_capture_id"]

    # Step 10 (extra): Verify real warehouse write (new game) DOES invalidate simulator data_version
    dv_before_ext = sim.data_version
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES ('0022599999', '2025-26', 'Regular Season', DATE '2026-03-01', 1, 2, 110, 105)
            """
        )
        con.execute("CHECKPOINT")
    orig_stat = cfg.duckdb_path.stat()
    os.utime(cfg.duckdb_path, ns=(orig_stat.st_atime_ns, orig_stat.st_mtime_ns + 1_000_000))
    assert sim.data_version != dv_before_ext


def test_replay_uses_scoped_roster_boxscores_and_intraday_cache(trained_template, tmp_path):
    from tests.test_leakage import _injury

    cfg = _clone_env(trained_template, tmp_path / "replay")
    sim = WhatIfSimulator(settings=cfg)
    sim.record_prediction_history = True
    cutoff = datetime(2025, 12, 23, 15, tzinfo=UTC)
    early = {"game_date": "2025-12-23", "prediction_cutoff": cutoff}
    req = ScenarioRequest(player_name="Jamal Murray", opponent_team="LAL")
    first = sim.simulate(req, **early)
    assert first.history_basis == "nba_date_approximation"
    assert first.team_id == 1
    assert first.out_players_resolved == []
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        create_injury_history(con)
        con.execute("""
            INSERT INTO player_game_logs
            SELECT * REPLACE ('FUTURE' AS game_id, DATE '2025-12-31' AS game_date,
                              2 AS team_id, 'LAL' AS team_abbreviation, 90 AS pts)
              FROM player_game_logs WHERE player_id = 102
              ORDER BY game_date DESC LIMIT 1
        """)
        con.execute("UPDATE players SET team_id = 2, pos_group = 'C' WHERE player_id = 102")
        # Late observation must not enter the earlier replay with the same target date.
        _injury(con, cutoff + timedelta(minutes=5), cutoff + timedelta(minutes=10), player_name="Nikola Jokic")
    after = sim.simulate(req, **early)
    assert after.model_dump() == first.model_dump()
    later = sim.simulate(req, game_date="2025-12-23", prediction_cutoff=cutoff + timedelta(hours=1))
    assert len(later.out_players_resolved) == 1
    assert sim.simulate(req, **early).model_dump() == first.model_dump()

    team = sim.simulate_team(1, 2, include_shap=False, **early)
    assert team["opp_dvp_by_pos"] == {}
    assert {row["player_id"] for row in team["rows"]} == {101, 102}
    assert not any(row["is_out"] for row in team["rows"])

    manual = sim.simulate(
        ScenarioRequest(player_name="Jamal Murray", opponent_team="LAL", out_players=["Nikola Jokic"]),
        game_date="2025-12-23",
    )
    assert manual.injury_evidence == "scenario"
    assert manual.out_players_resolved
    assert manual.team_id == 1
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (0,)
    sim.simulate(ScenarioRequest(player_name="Jamal Murray", opponent_team="LAL", out_players=["Nikola Jokic"]))
    sim.simulate_team(1, 2, out_player_ids=[101], include_shap=False)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (0,)
    live = sim.simulate(req)
    assert live.history_basis == "live"
    assert live.team_id == 2
    assert sim.simulate(req, **early).model_dump() == first.model_dump()


    odds = OddsService(duckdb_path=cfg.duckdb_path)
    chart = odds.get_player_chart_data(
        102, "PTS", 25, boundary=HistoryBoundary.build("2025-12-23", cutoff),
    )
    assert chart["history_basis"] == "nba_date_approximation"
    assert chart["games"] and all(game["game_date"] < "2025-12-23" for game in chart["games"])

    slate = MagicMock()
    injuries = MagicMock()
    board = odds.build_prop_board(sim, slate, injuries, game_date_str="2025-12-23")
    assert board["items"] == []
    assert board["meta"]["history_basis"] == "point_in_time_unavailable"
    slate.get_today_slate.assert_not_called()
    injuries.get_injuries.assert_not_called()
