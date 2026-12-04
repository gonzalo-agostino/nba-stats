"""Run the five fixed rotation variants using a wholly synthetic warehouse."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory

import duckdb

from nba_stats.config import FeaturesConfig, Settings, TrainingConfig, ValidationConfig
from nba_stats.data.historical_context import HistoryBoundary
from nba_stats.data.injury_history import create_injury_history
from nba_stats.features.unified import PregameContext, training_frame
from nba_stats.ml.rotation_evaluation import (
    aligned_metrics,
    historical_baselines,
    ridge_baseline,
    rotation_ablations,
)
from nba_stats.ml.train import train_and_backtest
from nba_stats.simulator.what_if import WhatIfSimulator
from tests.test_leakage import _injury, _seed_synthetic_warehouse

TARGETS = ["min", "pts", "reb", "ast"]


def run() -> dict:
    with TemporaryDirectory(prefix="nba-rotation-synthetic-") as temp:
        root = Path(temp)
        settings = Settings(project_root=root, nba_stats_data_dir=root / "data")
        settings.ensure_dirs()
        features = FeaturesConfig()
        with duckdb.connect(str(settings.duckdb_path)) as con:
            _seed_synthetic_warehouse(con, n_games=25)
            create_injury_history(con)
            for month, day in ((11, 11), (11, 19), (12, 19)):
                t = datetime(2025, month, day, 4, tzinfo=UTC)
                _injury(con, t, t + timedelta(minutes=1))
            train = training_frame(con, features)
        train_and_backtest(train, settings, TrainingConfig(
            stage2_targets=["pts", "reb", "ast"], derived_targets={"pra": ["pts", "reb", "ast"]},
            validation=ValidationConfig(n_splits=3, min_train_fraction=0.5, min_prior_games=2),
            lightgbm={"n_estimators": 8, "min_child_samples": 2, "n_jobs": 1, "verbosity": -1},
        ))
        metadata = json.loads((settings.models_dir / "metadata.json").read_text())
        simulator = WhatIfSimulator(settings=settings, features_config=features)
        names = ((101, "Star Center"), (102, "Guard Sidekick"), *((i, f"Synthetic {i}") for i in range(900, 906)))
        context = PregameContext(
            "G0024", HistoryBoundary.build("2025-12-19", None),
            "2025-26", 1, 2, True, names, {1: [101]},
        )
        targets = [f"target_{stat}" for stat in TARGETS]
        labels = (
            train.loc[(train.game_id == context.game_id) & (train.team_id == 1)]
            .set_index("player_id")[targets].reindex([pid for pid, _ in names])
            .rename(columns=dict(zip(targets, TARGETS, strict=True)))
        )
        variants = rotation_ablations(simulator, context)
        with duckdb.connect(str(settings.duckdb_path), read_only=True) as con:
            baselines = historical_baselines(con, context, TARGETS)
        fit = train[train.game_date < metadata["holdout_start"]]
        _, matrix = simulator.predict_scheduled(context)
        ridge = ridge_baseline(fit, fit[targets].rename(columns=dict(zip(targets, TARGETS, strict=True))), matrix)
        return {
            "source": "synthetic_fixture",
            "game_id": context.game_id,
            "cutoff": context.boundary.cutoff.isoformat(),
            "rotation_totals": {name: float(frame["min"].sum()) for name, frame in variants.items()},
            "paired_ablations": aligned_metrics(labels, variants),
            "paired_baselines": aligned_metrics(labels, {**baselines, "ridge": ridge, "full": variants["full"]}),
        }


if __name__ == "__main__":
    print(json.dumps(run(), indent=2, allow_nan=False))
