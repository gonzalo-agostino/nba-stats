"""Causal rotation and WOWY regressions on isolated synthetic models."""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

import duckdb
import pytest

from nba_stats.config import FeaturesConfig, Settings, TrainingConfig, ValidationConfig
from nba_stats.data.historical_context import HistoryBoundary
from nba_stats.data.injury_history import create_injury_history
from nba_stats.features.unified import PregameContext, training_frame
from nba_stats.ml.train import train_and_backtest
from nba_stats.simulator.rotation import (
    PositionEvidence,
    RotationOptions,
    RotationPlayer,
    allocate_rotation,
    balanced_wowy,
)
from nba_stats.simulator.schemas import ScenarioRequest, StatProjection
from nba_stats.simulator.what_if import WhatIfSimulator
from scripts.run_rotation_ablations import run
from tests.test_leakage import _injury, _seed_synthetic_warehouse


def _prediction(minutes: float) -> StatProjection:
    return StatProjection(min=minutes, pts=minutes / 2, reb=minutes / 4, ast=0, pra=minutes * 0.75)


def test_complete_rotation_conserves_regulation_and_overtime_with_multiple_outs() -> None:
    starters = [
        RotationPlayer(i, _prediction(33 - i), position="G" if i % 2 else "F")
        for i in range(1, 9)
    ]
    players = [
        replace(row, availability="confirmed_out" if row.player_id == 1 else "hypothetical_out")
        if row.player_id < 3 else row for row in starters
    ]
    budget = allocate_rotation(players, complete=True, overtime_periods=2)
    assert sum(budget.regulation.values()) == pytest.approx(240)
    assert sum(budget.overtime.values()) == pytest.approx(50)
    assert all(0 <= minutes <= 48 for minutes in budget.regulation.values())
    assert all(0 <= minutes <= 10 for minutes in budget.overtime.values())
    assert budget.unallocated_regulation == budget.unallocated_overtime == 0
    assert budget.status == "complete"
    for pid in (1, 2):
        assert budget.projections[pid].min == budget.projections[pid].pts == 0
    for pid in range(3, 9):
        projection = budget.projections[pid]
        assert projection.pts == pytest.approx(projection.min / 2, abs=0.01)
        assert projection.pra == pytest.approx(projection.pts + projection.reb + projection.ast)


def test_partial_and_infeasible_rotations_never_invent_minutes() -> None:
    partial = [RotationPlayer(i, _prediction(28)) for i in range(6)]
    allocation = allocate_rotation(partial, overtime_periods=1)
    assert sum(allocation.regulation.values()) == 168
    assert allocation.unallocated_regulation == 72
    assert allocation.unallocated_overtime == 25
    too_few = allocate_rotation(partial[:4], complete=True)
    assert too_few.status == "insufficient_eligible_players"
    assert sum(too_few.regulation.values()) == 112
    too_many = allocate_rotation([RotationPlayer(i, _prediction(48)) for i in range(8)])
    assert sum(too_many.regulation.values()) == pytest.approx(240)
    assert too_many.status == "incomplete"
    with pytest.raises(ValueError, match="Overtime"):
        allocate_rotation(partial, overtime_periods=-1)
    with pytest.raises(ValueError, match="unique"):
        allocate_rotation(partial + partial)
    with pytest.raises(ValueError, match="between 0 and 48"):
        allocate_rotation([RotationPlayer(1, _prediction(49))])


def test_role_and_position_weights_use_evidence_without_hardcoding_a_shared_cap() -> None:
    rows = [
        RotationPlayer(1, _prediction(25), "confirmed_out", position="G"),
        RotationPlayer(2, _prediction(25), position="G"),
        RotationPlayer(3, _prediction(25), position="F"),
        RotationPlayer(4, _prediction(25), role="returning"),
        RotationPlayer(5, _prediction(25), role="transfer"),
        RotationPlayer(6, _prediction(25), role="cold_start"),
        RotationPlayer(7, _prediction(25)),
        RotationPlayer(8, _prediction(25)),
    ]
    allocated = allocate_rotation(rows, complete=True)
    assert allocated.regulation[2] > allocated.regulation[3]
    assert allocated.regulation[4] < allocated.regulation[3]
    assert allocated.regulation[5] < allocated.regulation[3]
    assert allocated.regulation[6] < allocated.regulation[3]
    now = datetime(2025, 12, 1, tzinfo=UTC)
    assert PositionEvidence(1, "G", now).applies(1, now)
    assert not PositionEvidence(1, "G", now + timedelta(seconds=1)).applies(1, now)
    assert not PositionEvidence(2, "G", now).applies(1, now)
    assert balanced_wowy(12, 12, 0, 6) is None
    assert balanced_wowy(12, 12, 1, 6) == pytest.approx(12 / 7)
    assert balanced_wowy(12, 1, 12, 6) == pytest.approx(12 / 7)
    assert balanced_wowy(12, 12, 12, 6) == 8
    with pytest.raises(ValueError, match="WOWY prior"):
        balanced_wowy(12, 1, 1, 0)


def test_as_of_rotation_roles_wowy_and_full_universe_integration(tmp_path: Path) -> None:
    cfg = FeaturesConfig()
    settings = Settings(project_root=tmp_path, nba_stats_data_dir=tmp_path / "data")
    settings.ensure_dirs()
    cutoff = datetime(2025, 11, 19, 13, tzinfo=UTC)
    with duckdb.connect(str(settings.duckdb_path)) as con:
        _seed_synthetic_warehouse(con, n_games=25)
        create_injury_history(con)
        earlier = datetime(2025, 11, 11, 4, tzinfo=UTC)
        _injury(con, earlier, earlier + timedelta(minutes=1))
        _injury(con, cutoff - timedelta(minutes=30), cutoff - timedelta(minutes=20))
        con.execute("""
            INSERT INTO team_game_logs
            SELECT * REPLACE ('B2B' AS game_id, DATE '2025-11-18' AS game_date)
            FROM team_game_logs WHERE game_id = 'G0008'
        """)
        con.execute("""
            INSERT INTO player_game_logs
            SELECT * REPLACE ('RETURN' AS game_id, 900 AS player_id, 'Returning' AS player_name)
            FROM player_game_logs WHERE game_id = 'G0005' AND player_id = 102
        """)
        train = training_frame(con, cfg)
    train_and_backtest(train, settings, TrainingConfig(
        stage2_targets=["pts"], derived_targets={},
        validation=ValidationConfig(n_splits=3, min_train_fraction=0.5, min_prior_games=2),
        lightgbm={"n_estimators": 8, "min_child_samples": 2, "n_jobs": 1, "verbosity": -1},
    ))
    sim = WhatIfSimulator(settings=settings, features_config=cfg)
    sim.record_prediction_history = True
    names = (
        (101, "Star Center"), (102, "Guard Sidekick"), (201, "Opp Guard"), (900, "Returning"),
        *((i, f"Rookie {i}") for i in range(901, 906)),
    )
    context = PregameContext(
        "G0009", HistoryBoundary.build("2025-11-19", cutoff), "2025-26", 1, 2, False, names,
        {1: [901]},
    )
    forecast = sim.project_rotation(context, RotationOptions(complete=True, overtime_periods=1))
    assert forecast.availability[101] == "confirmed_out"
    assert forecast.availability[901] == "hypothetical_out"
    assert forecast.availability[102] == "unknown"
    assert forecast.roles[201] == "transfer"
    assert forecast.roles[900] == "returning"
    assert forecast.roles[902] == "cold_start"
    assert forecast.features.loc[102, "is_back_to_back"] == 1
    assert forecast.wowy[102]["n_without"] == 1
    assert forecast.wowy[102]["n_with"] >= 1
    assert forecast.wowy[102]["observed_difference"]["fga_p36"] is not None
    assert forecast.wowy[902]["balanced_neutral_prior"]["min"] is None
    assert forecast.player_minutes(101)["regulation"] == 0
    assert forecast.player_minutes(102)["conditional"] == forecast.features.loc[102, "pred_min"]
    assert sum(forecast.allocation.regulation.values()) == pytest.approx(240)
    assert sum(forecast.allocation.overtime.values()) == pytest.approx(25)
    # Same full universe, observed context and exact cutoff for both entry points.
    args = {
        "game_date": "2025-11-19", "game_id": "G0009", "prediction_cutoff": cutoff,
        "complete_rotation": True, "rotation_players": names, "overtime_periods": 1,
    }
    single = sim.simulate(
        ScenarioRequest(player_name="Guard Sidekick", opponent_team="LAL", is_home=False), **args,
    )
    team = sim.simulate_team(1, 2, is_home=False, include_shap=False, **args)
    teammate = next(row for row in team["rows"] if row["player_id"] == 102)
    assert teammate["scenario"] == single.scenario_projection
    assert teammate["minutes_context"] == single.minutes_context
    assert team["rotation"] == single.rotation
    with duckdb.connect(str(settings.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (0,)
        con.execute("UPDATE player_game_logs SET min = 99, team_id = 2 WHERE game_date >= DATE '2025-11-19'")
        _injury(con, cutoff + timedelta(minutes=1), cutoff + timedelta(minutes=2), status="DTD")
    repeated = sim.project_rotation(context, RotationOptions(complete=True, overtime_periods=1))
    assert repeated.allocation == forecast.allocation
    assert repeated.wowy == forecast.wowy


def test_synthetic_ablations_keep_a_paired_cohort_and_all_frozen_baselines() -> None:
    report = run()
    assert report["source"] == "synthetic_fixture"
    assert report["rotation_totals"]["budget"] == pytest.approx(240)
    assert report["rotation_totals"]["full"] == pytest.approx(240)
    assert report["paired_ablations"]["min"]["n"] > 0
    assert set(report["paired_baselines"]["min"]["methods"]) == {
        "last", "mean_l10", "median_l10", "ewma", "rate_x_minutes", "ridge", "full",
    }
