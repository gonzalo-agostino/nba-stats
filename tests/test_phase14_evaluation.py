"""Offline synthetic regressions for Phase 1.4 temporal evaluation helpers."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd
import pytest

from nba_stats.config import FeaturesConfig, TrainingConfig
from nba_stats.data.injury_history import create_injury_history
from nba_stats.ml.phase14_evaluation import (
    EvaluationConfig,
    cluster_bootstrap_mae_and_delta,
    evaluate_paired_cohort,
    run_phase14_evaluation,
    select_candidates_on_development,
)
from tests.test_leakage import _seed_synthetic_warehouse


def test_cluster_bootstrap_is_deterministic_and_bounded() -> None:
    dates = np.array(["2026-10-20"] * 10 + ["2026-10-21"] * 10 + ["2026-10-22"] * 10)
    err_model = np.full(30, 2.0)
    err_ref = np.full(30, 3.0)
    b1 = cluster_bootstrap_mae_and_delta(dates, err_model, err_ref, n_resamples=200, seed=20261204)
    b2 = cluster_bootstrap_mae_and_delta(dates, err_model, err_ref, n_resamples=200, seed=20261204)
    assert b1 == b2
    assert b1["mae_ci95"] == [2.0, 2.0]
    assert b1["delta_mae_ci95"] == [-1.0, -1.0]


def test_evaluate_paired_cohort_and_candidate_selection_do_not_force_lgbm() -> None:
    meta = pd.DataFrame({
        "game_id": ["G1", "G1", "G2", "G2", "G3", "G3"],
        "game_date": pd.to_datetime(["2026-10-20", "2026-10-20", "2026-10-22", "2026-10-22", "2026-10-24", "2026-10-24"]),
    })
    labels = pd.DataFrame({"pts": [20.0, 10.0, 22.0, 12.0, 18.0, 14.0]})
    forecasts = {
        "last": pd.DataFrame({"pts": [19.0, 11.0, 21.0, 11.0, 19.0, 13.0]}),
        "mean_l10": pd.DataFrame({"pts": [20.0, 10.0, 22.0, 12.0, 18.0, 14.0]}),
        "median_l10": pd.DataFrame({"pts": [18.0, 12.0, 20.0, 14.0, 16.0, 16.0]}),
        "ewma": pd.DataFrame({"pts": [19.5, 10.5, 21.5, 11.5, 18.5, 13.5]}),
        "rate_x_minutes": pd.DataFrame({"pts": [19.0, 10.0, 21.0, 12.0, 17.0, 14.0]}),
        "ridge": pd.DataFrame({"pts": [18.5, 11.5, 20.5, 13.5, 16.5, 15.5]}),
        "lgbm_v1": pd.DataFrame({"pts": [17.0, 13.0, 19.0, 15.0, 15.0, 17.0]}),
    }
    metrics = evaluate_paired_cohort(
        meta, labels, forecasts, targets=("pts",), bootstrap_replicas=200, bootstrap_seed=20261204
    )
    assert metrics["pts"]["n_rows"] == 6
    assert metrics["pts"]["coverage"] == pytest.approx(1.0)
    assert metrics["pts"]["best_simple_baseline"] == "mean_l10"
    assert metrics["pts"]["methods"]["mean_l10"]["mae"] == pytest.approx(0.0)
    selection = select_candidates_on_development(metrics)
    assert selection["pts"]["selected_candidate"] == "mean_l10"
    assert selection["pts"]["decision_status"] == "baseline_wins_or_ties"


def test_run_phase14_evaluation_end_to_end_on_synthetic_warehouse(tmp_path: Path) -> None:
    db_path = tmp_path / "nba.duckdb"
    with duckdb.connect(str(db_path)) as con:
        _seed_synthetic_warehouse(con, n_games=25)
        con.execute("UPDATE player_game_logs SET stl=1, blk=1, tov=1, pf=2, fga=10, ftm=2")
        create_injury_history(con)
        rows = con.execute("""
            SELECT game_id, player_id, game_date::VARCHAR, team_id, opp_team_id, is_home,
                   (SELECT count(*) FROM player_game_logs h
                    WHERE h.player_id = l.player_id AND h.game_date < l.game_date) AS prior_games
            FROM player_game_logs l
            WHERE l.season_type = 'Regular Season' AND l.min > 0 AND l.opp_team_id IS NOT NULL
            ORDER BY l.game_date, l.game_id, l.player_id
        """).fetchall()

    dates = sorted({r[2] for r in rows})
    train_end, dev_end = dates[15], dates[21]
    partitions: dict[str, list[dict]] = {"train": [], "development": [], "holdout": []}
    for gid, pid, gdate, tid, opp, home, prior in rows:
        entry = {
            "game_id": gid,
            "player_id": pid,
            "game_date": gdate,
            "team_id": tid,
            "opponent_id": opp,
            "home": home,
            "cold_start": prior < 5,
        }
        if gdate <= train_end:
            partitions["train"].append(entry)
        elif gdate <= dev_end:
            partitions["development"].append(entry)
        else:
            partitions["holdout"].append(entry)

    # Set frozen holdout date boundary compatible with synthetic dates by aligning windows
    snapshot_sha = hashlib.file_digest(db_path.open("rb"), "sha256").hexdigest()
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps({
            "plan": "synthetic-phase14-test",
            "source_sha256": snapshot_sha,
            "windows": {
                "train": [dates[0], train_end],
                "development": [dates[16], dev_end],
                "holdout": [dates[22], dates[-1]],
            },
            "partitions": partitions,
        }),
        encoding="utf-8",
    )

    out_dir = tmp_path / "eval_out"
    cfg = TrainingConfig(
        stage1_target="min",
        stage2_targets=["pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm"],
        derived_targets={"pra": ["pts", "reb", "ast"], "pr": ["pts", "reb"], "pa": ["pts", "ast"], "ra": ["reb", "ast"]},
        target_objectives={"stl": "poisson", "blk": "poisson", "tov": "poisson", "pf": "poisson"},
        lightgbm={
            "objective": "regression_l1",
            "metric": "mae",
            "n_estimators": 6,
            "min_child_samples": 2,
            "learning_rate": 0.1,
            "n_jobs": 1,
            "verbosity": -1,
        },
    )
    report = run_phase14_evaluation(
        snapshot_path=db_path,
        manifest_path=manifest_path,
        output_dir=out_dir,
        cached_features_path=tmp_path / "cached_features.parquet",
        eval_cfg=EvaluationConfig(n_dev_folds=2, embargo_days=0, bootstrap_replicas=40, n_jobs=1),
        training_cfg=cfg,
        features_cfg=FeaturesConfig(),
    )
    assert report["provenance"]["snapshot_sha256"] == snapshot_sha
    assert report["development_main"]["min"]["n_rows"] > 0
    assert report["holdout_main"]["min"]["n_rows"] > 0
    assert (
        report["holdout_main"]["min"]["best_simple_baseline"]
        == report["development_main"]["min"]["best_simple_baseline"]
    )
    assert report["ablations_universe_provenance"]["budget_universe"] == "ex_post_played_cohort_min_gt_0"
    assert set(report["ablations_development_main"]["min"]["methods"]) >= {
        "raw", "budget", "wowy", "availability_role", "full", "stage2_on_budget_min",
    }
    assert (out_dir / "phase14_results.json").exists()
    assert (out_dir / "candidate_models" / "metadata.json").exists()
