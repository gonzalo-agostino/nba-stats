"""Parity, causal clocks and compatibility tests for the shared feature vector."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from nba_stats.config import FeaturesConfig, Settings, TrainingConfig, ValidationConfig
from nba_stats.data.historical_context import HistoryBoundary
from nba_stats.data.injury_history import create_injury_history
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS, build_feature_dataframe
from nba_stats.features.unified import (
    FEATURE_CONTRACT,
    LEGACY_CONTRACT,
    PregameContext,
    model_contract,
    model_matrix,
    pregame_frame,
    training_frame,
)
from nba_stats.ml.train import train_and_backtest
from nba_stats.simulator.schemas import ScenarioRequest
from nba_stats.simulator.what_if import WhatIfSimulator
from scripts.freeze_phase14 import freeze_cohort
from tests.test_leakage import _injury, _seed_synthetic_warehouse


def _context(cutoff=None, *, players=((102, "Guard Sidekick"),)):
    return PregameContext(
        "G0009", HistoryBoundary.build("2025-11-19", cutoff), "2025-26", 1, 2, False, players,
    )


def test_full_vector_training_inference_parity_and_historical_causality() -> None:
    with duckdb.connect() as con:
        _seed_synthetic_warehouse(con)
        create_injury_history(con)
        observed = datetime(2025, 11, 19, 4, tzinfo=UTC)
        _injury(con, observed, observed + timedelta(minutes=1))
        cfg = FeaturesConfig()
        training = training_frame(con, cfg)
        expected = training.loc[(training.game_id == "G0009") & (training.player_id == 102)].set_index("player_id")
        inference = pregame_frame(con, _context(), cfg)
        pd.testing.assert_frame_equal(model_matrix(expected), model_matrix(inference))
        evidence = ["history_basis", "injury_context_mode", "team_injury_evidence", "opponent_injury_evidence", "prediction_cutoff"]
        pd.testing.assert_frame_equal(expected[evidence], inference[evidence])
        assert model_matrix(inference).columns.tolist() == BASE_FEATURE_COLUMNS
        assert set(model_matrix(inference).dtypes) == {np.dtype("float64")}
        assert inference.loc[102, "team_injury_evidence"] == "confirmed_out"
        # Neither the target result nor a later transfer/current catalog may alter this vector.
        con.execute("UPDATE player_game_logs SET min = 99, team_id = 2 WHERE game_id > 'G0009'")
        con.execute("UPDATE player_game_logs SET min = 99, pts = 99 WHERE game_id = 'G0009'")
        con.execute("UPDATE players SET team_id = 2, pos_group = 'C' WHERE player_id = 102")
        pd.testing.assert_frame_equal(model_matrix(inference), model_matrix(pregame_frame(con, _context(), cfg)))
        assert list(con.execute("SHOW TABLES").fetchnumpy()["name"]).count("feature_cutoffs") == 0


def test_scoped_feature_build_matches_batch_with_archived_injuries() -> None:
    with duckdb.connect() as con:
        _seed_synthetic_warehouse(con)
        create_injury_history(con)
        observed = datetime(2025, 11, 19, 4, tzinfo=UTC)
        _injury(con, observed, observed + timedelta(minutes=1))
        batch = build_feature_dataframe(con)
        expected = batch.loc[batch.game_id == "G0009"].reset_index(drop=True)
        assert expected.team_injury_evidence.eq("confirmed_out").any()
        pd.testing.assert_frame_equal(
            build_feature_dataframe(con, game_id="G0009"), expected, check_dtype=False,
        )


def test_intraday_availability_and_scenario_are_separate_from_cold_start() -> None:
    with duckdb.connect() as con:
        _seed_synthetic_warehouse(con)
        create_injury_history(con)
        observed = datetime(2025, 11, 19, 15, tzinfo=UTC)
        _injury(con, observed, observed + timedelta(minutes=10))
        cfg = FeaturesConfig()
        early_context = _context(observed + timedelta(minutes=5), players=((102, "Guard Sidekick"), (999, "Rookie")))
        early = pregame_frame(con, early_context, cfg)
        late_context = _context(observed + timedelta(minutes=15))
        late = pregame_frame(con, late_context, cfg)
        eligible = training_frame(con, cfg, [late_context]).set_index("player_id")
        pd.testing.assert_frame_equal(model_matrix(eligible), model_matrix(late))
        assert eligible.loc[102, "target_pts"] == 26
        assert pd.isna(late.loc[102, "target_pts"])
        scenario = pregame_frame(con, replace(early_context, hypothetical_out={1: [101]}), cfg)
        assert pd.isna(early.loc[102, "missing_team_minutes"])
        assert late.loc[102, "missing_team_minutes"] == scenario.loc[102, "missing_team_minutes"] == 35
        assert early.loc[102, "team_injury_evidence"] == "unknown"
        assert scenario.loc[102, "injury_context_mode"] == "hypothetical"
        assert early.loc[999, "games_played_prior"] == 0
        assert pd.isna(early.loc[999, "player_rest_days"])
        assert pd.isna(early.loc[999, "min_ewma_10"])


def test_versioned_artifact_uses_shared_vector_and_rejects_incompatibility(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings = Settings(project_root=tmp_path, nba_stats_data_dir=tmp_path / "data")
    settings.ensure_dirs()
    features_config = FeaturesConfig()
    with duckdb.connect(str(settings.duckdb_path)) as con:
        _seed_synthetic_warehouse(con, n_games=25)
        training = training_frame(con, features_config)
    config = TrainingConfig(
        stage2_targets=["pts"], derived_targets={},
        validation=ValidationConfig(n_splits=3, min_train_fraction=0.5, min_prior_games=2),
        lightgbm={"n_estimators": 8, "min_child_samples": 2, "n_jobs": 1, "verbosity": -1},
    )
    train_and_backtest(training, settings, config)
    metadata_path = settings.models_dir / "metadata.json"
    metadata = json.loads(metadata_path.read_text())
    assert metadata["feature_contract"] == FEATURE_CONTRACT
    assert model_contract({}, features_config) == LEGACY_CONTRACT
    simulator = WhatIfSimulator(settings=settings, features_config=features_config)
    simulator.record_prediction_history = True
    predictions, matrix = simulator.predict_scheduled(_context())
    expected = training.loc[(training.game_id == "G0009") & (training.player_id == 102)].set_index("player_id")
    pd.testing.assert_frame_equal(matrix, model_matrix(expected))
    individual = simulator.simulate(
        ScenarioRequest(player_name="Guard Sidekick", opponent_team="LAL", is_home=False),
        game_date="2025-11-19", game_id="G0009",
    )
    assert individual.scenario_projection == predictions[0]
    team = simulator.simulate_team(1, 2, is_home=False, game_date="2025-11-19", game_id="G0009")
    player = next(row for row in team["rows"] if row["player_id"] == 102)
    assert player["scenario"] == predictions[0]
    with duckdb.connect(str(settings.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (0,)
    monkeypatch.setattr("nba_stats.simulator.what_if.nba_today", lambda: date(2025, 11, 19))
    live_cutoff = datetime(2025, 11, 19, 14, tzinfo=UTC)
    simulator.simulate_team(
        1, 2, is_home=False, game_date="2025-11-19", game_id="G0009",
        prediction_cutoff=live_cutoff, source="props_board",
        injury_context={"history_provenance": {"capture_id": "fake-live-payload"}},
    )
    with duckdb.connect(str(settings.duckdb_path)) as con:
        actual_cutoff, injury_status, config_json = con.execute(
            "SELECT prediction_cutoff, injury_provenance_status, config_json FROM prediction_runs",
        ).fetchone()
    assert actual_cutoff == live_cutoff
    assert injury_status == "missing_reference"
    assert json.loads(config_json)["feature_contract"] == FEATURE_CONTRACT
    with pytest.raises(ValueError, match="Incompatible LightGBM"):
        WhatIfSimulator(settings=settings, features_config=FeaturesConfig(wowy={"shrinkage_k": 15}))
    metadata["stage1_features"] = list(reversed(metadata["stage1_features"]))
    metadata_path.write_text(json.dumps(metadata))
    with pytest.raises(ValueError, match="Incompatible LightGBM"):
        WhatIfSimulator(settings=settings, features_config=features_config)


def test_frozen_evaluation_ids_and_embargo() -> None:
    with duckdb.connect() as con:
        _seed_synthetic_warehouse(con)
        con.execute("""
            INSERT INTO player_game_logs
            SELECT l.* REPLACE (new_game AS game_id, new_date AS game_date)
              FROM player_game_logs l
              CROSS JOIN (VALUES
                ('train', DATE '2026-10-18'),
                ('embargo1', DATE '2026-10-19'),
                ('dev', DATE '2026-10-20'),
                ('embargo2', DATE '2026-11-24'),
                ('holdout', DATE '2026-11-25')
              ) AS cases(new_game, new_date)
             WHERE game_id = 'G0000' AND player_id = 102
        """)
        manifest = freeze_cohort(con)
        assert manifest == freeze_cohort(con)
        assert {
            split: {row["game_id"] for row in rows}
            for split, rows in manifest["partitions"].items() if split != "train"
        } == {"development": {"dev"}, "holdout": {"holdout"}}
        train_ids = {row["game_id"] for row in manifest["partitions"]["train"]}
        assert "train" in train_ids and "embargo1" not in train_ids
        assert manifest["partitions"]["holdout"][0]["prediction_cutoff"] == "2026-11-25T05:00:00+00:00"


def test_scoped_base_sql_and_wowy_parity_with_trades_and_injuries() -> None:
    """Scoped game_id queries must stay bit-for-bit identical to unscoped batch queries."""
    from nba_stats.features.sql_features import compute_base_sql_features
    from nba_stats.features.wowy import compute_wowy_features

    with duckdb.connect() as con:
        _seed_synthetic_warehouse(con, n_games=18)
        con.execute("INSERT INTO teams VALUES (3, 'BOS', 'Boston Celtics', 'Celtics', 'Boston', 'MA', 1946)")
        con.execute(
            """
            INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES
                (103, 'Traded Wing', 'F', 'F', 1, TRUE),
                (104, 'Departed Guard', 'G', 'G', 3, TRUE)
            """
        )
        # Prior season + cross-team history + recent trades within 28 days of G0017 (2025-12-05)
        con.execute(
            """
            INSERT INTO team_game_logs
                (game_id, team_id, season, season_type, game_date, matchup, is_home, opp_team_id,
                 wl, min, pts, reb, ast, fta, off_rating, def_rating, pace)
            VALUES
                ('OLD01', 3, '2024-25', 'Regular Season', DATE '2025-02-01', 'BOS vs. LAL', TRUE, 2, 'W', 240, 118, 45, 29, 20, 116, 107, 98),
                ('OLD02', 2, '2024-25', 'Regular Season', DATE '2025-02-01', 'LAL @ BOS', FALSE, 3, 'L', 240, 107, 40, 22, 18, 107, 116, 98),
                ('BOS01', 3, '2025-26', 'Regular Season', DATE '2025-11-20', 'BOS vs. LAL', TRUE, 2, 'W', 240, 115, 44, 27, 19, 115, 109, 99),
                ('BOS02', 2, '2025-26', 'Regular Season', DATE '2025-11-20', 'LAL @ BOS', FALSE, 3, 'L', 240, 109, 41, 21, 17, 109, 115, 99),
                ('BOS03', 3, '2025-26', 'Regular Season', DATE '2025-12-01', 'BOS vs. LAL', TRUE, 2, 'W', 240, 112, 43, 25, 18, 112, 108, 97),
                ('BOS04', 2, '2025-26', 'Regular Season', DATE '2025-12-01', 'LAL @ BOS', FALSE, 3, 'L', 240, 108, 39, 20, 16, 108, 112, 97)
            """
        )
        con.execute(
            """
            INSERT INTO player_game_logs
                (game_id, player_id, player_name, team_id, team_abbreviation, season, season_type,
                 game_date, matchup, is_home, opp_team_id, wl, min, pts, reb, ast, fga, fta, ftm,
                 usg_pct, ts_pct, ast_pct, reb_pct)
            VALUES
                ('OLD01', 103, 'Traded Wing', 3, 'BOS', '2024-25', 'Regular Season', DATE '2025-02-01', 'BOS vs. LAL', TRUE, 2, 'W', 28.0, 14.0, 5.0, 3.0, 11.0, 3.0, 2.0, 0.20, 0.56, 0.14, 0.09),
                ('BOS01', 103, 'Traded Wing', 3, 'BOS', '2025-26', 'Regular Season', DATE '2025-11-20', 'BOS vs. LAL', TRUE, 2, 'W', 30.0, 15.0, 6.0, 4.0, 12.0, 3.0, 2.0, 0.21, 0.58, 0.16, 0.10),
                ('G0015', 103, 'Traded Wing', 1, 'DEN', '2025-26', 'Regular Season', DATE '2025-12-01', 'DEN vs. LAL', FALSE, 2, 'W', 29.0, 17.0, 6.0, 3.0, 13.0, 2.0, 2.0, 0.22, 0.59, 0.15, 0.11),
                ('G0017', 103, 'Traded Wing', 1, 'DEN', '2025-26', 'Regular Season', DATE '2025-12-05', 'DEN vs. LAL', FALSE, 2, 'W', 31.0, 19.0, 7.0, 4.0, 14.0, 3.0, 3.0, 0.23, 0.61, 0.17, 0.12),
                ('G0014', 104, 'Departed Guard', 1, 'DEN', '2025-26', 'Regular Season', DATE '2025-11-29', 'DEN vs. LAL', TRUE, 2, 'W', 32.0, 18.0, 4.0, 6.0, 13.0, 4.0, 3.0, 0.24, 0.58, 0.24, 0.07),
                ('BOS03', 104, 'Departed Guard', 3, 'BOS', '2025-26', 'Regular Season', DATE '2025-12-01', 'BOS vs. LAL', TRUE, 2, 'W', 33.0, 20.0, 4.0, 7.0, 15.0, 4.0, 3.0, 0.25, 0.60, 0.26, 0.07)
            """
        )

        create_injury_history(con)
        # Historical injury (G0009: 2025-11-19) and target game injury (G0017: 2025-12-05)
        for day_dt in (datetime(2025, 11, 19, 4, tzinfo=UTC), datetime(2025, 12, 5, 4, tzinfo=UTC)):
            _injury(con, day_dt, day_dt + timedelta(minutes=2), status="OUT", player_name="Star Center")
        con.execute("UPDATE injury_observations SET nba_player_id = 101, team_abbreviation = 'DEN'")

        cfg = FeaturesConfig()
        base_full = compute_base_sql_features(con)
        base_exp = base_full.loc[base_full["game_id"] == "G0017"].reset_index(drop=True)
        base_scoped = compute_base_sql_features(con, game_id="G0017").reset_index(drop=True)
        pd.testing.assert_frame_equal(base_scoped, base_exp, check_dtype=False)

        wowy_full = compute_wowy_features(con, cfg)
        wowy_exp = wowy_full.loc[wowy_full["game_id"] == "G0017"].reset_index(drop=True)
        wowy_scoped = compute_wowy_features(con, cfg, game_id="G0017").reset_index(drop=True)
        assert wowy_scoped["team_injury_evidence"].eq("confirmed_out").any()
        pd.testing.assert_frame_equal(wowy_scoped, wowy_exp, check_dtype=False)

        with con.cursor() as scoped_cur:
            scoped_cur.begin()
            scoped_cur.execute("CREATE TEMP TABLE feature_cutoffs (game_id VARCHAR, cutoff TIMESTAMPTZ)")
            scoped_cur.execute(
                "INSERT INTO feature_cutoffs VALUES ('G0017', ?::TIMESTAMPTZ)",
                [datetime(2025, 12, 5, 15, 0, tzinfo=UTC)],
            )
            scoped_cur.execute(
                "CREATE TEMP TABLE feature_out_overrides (game_id VARCHAR, team_id BIGINT, player_id BIGINT)"
            )
            scoped_cur.execute("INSERT INTO feature_out_overrides VALUES ('G0017', 1, 102)")
            ov_full = compute_wowy_features(scoped_cur, cfg)
            ov_exp = ov_full.loc[ov_full["game_id"] == "G0017"].reset_index(drop=True)
            ov_scoped = compute_wowy_features(scoped_cur, cfg, game_id="G0017").reset_index(drop=True)
            pd.testing.assert_frame_equal(ov_scoped, ov_exp, check_dtype=False)
