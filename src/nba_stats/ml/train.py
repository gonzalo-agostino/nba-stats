"""Two-stage LightGBM training (Stage 1: MIN -> Stage 2: PTS, REB, AST -> PRA)."""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd

from nba_stats.config import Settings, TrainingConfig, load_training_config
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS
from nba_stats.features.unified import FEATURE_CONTRACT, LEGACY_CONTRACT, model_matrix
from nba_stats.ml.evaluate import evaluate_backtest, expanding_date_splits

logger = logging.getLogger(__name__)


@dataclass
class TrainingResult:
    metrics: dict[str, dict[str, dict[str, float]]]
    oof_rows: int
    train_rows: int
    models_dir: Path
    oof_path: Path


RESIDUAL_ANCHORS: dict[str, str] = {
    "pts": "pts_ewma_10",
    "reb": "reb_ewma_10",
    "ast": "ast_ewma_10",
    "fga": "fga_ewma_10",
}


def _params_for_target(cfg: TrainingConfig, target: str) -> dict[str, Any]:
    params = dict(cfg.lightgbm)
    if target in RESIDUAL_ANCHORS:
        # Huber loss on residuals eliminates L1 downward median bias & tree leaf ceiling on 30+ PPG stars
        params["objective"] = "huber"
        params["metric"] = "mae"
    elif target in cfg.target_objectives:
        params["objective"] = cfg.target_objectives[target]
        params["metric"] = "mae"
    return params


def _build_lgbm(params: dict[str, Any]) -> tuple[lgb.LGBMRegressor, int]:
    clean = dict(params)
    early_stopping = int(clean.pop("early_stopping_rounds", 50))
    return lgb.LGBMRegressor(**clean), early_stopping


def _fit_before_block(
    history: pd.DataFrame,
    features: list[str],
    target: pd.Series,
    params: dict[str, Any],
) -> tuple[lgb.LGBMRegressor, int]:
    """Select iterations on a trailing slice of history, then refit on all history."""
    known = target.notna()
    history, target = history.loc[known], target.loc[known]
    dates = sorted(history["game_date"].unique())
    if not dates:
        raise ValueError("No available training labels before the prediction block.")
    iterations = int(params["n_estimators"])
    if len(dates) > 1:
        first_validation_date = dates[max(1, int(len(dates) * 0.8))]
        fit = history["game_date"] < first_validation_date
        tuner, patience = _build_lgbm(params)
        tuner.fit(
            history.loc[fit, features],
            target.loc[fit],
            eval_X=history.loc[~fit, features],
            eval_y=target.loc[~fit],
            callbacks=[lgb.early_stopping(patience, verbose=False)],
        )
        iterations = int(tuner.best_iteration_ or iterations)
    model, _ = _build_lgbm({**params, "n_estimators": iterations})
    model.fit(history[features], target)
    return model, iterations


def _generate_causal_oof_minutes(
    df_subset: pd.DataFrame,
    feature_cols: list[str],
    params: dict[str, Any],
    n_inner_splits: int = 3,
) -> pd.Series:
    """Generate strictly causal out-of-fold pred_min within a training slice."""
    oof_min = pd.Series(np.nan, index=df_subset.index, dtype="float64")
    sub_reset = df_subset.reset_index(drop=True)
    n_dates = sub_reset["game_date"].nunique()
    if n_dates < 2:
        return oof_min
    first = max(1, int(n_dates * 0.30))
    dates = sorted(sub_reset["game_date"].unique())
    for block in np.array_split(dates[first:], min(n_inner_splits, n_dates - first)):
        history = sub_reset[sub_reset["game_date"] < block[0]]
        va_idx = np.flatnonzero(sub_reset["game_date"].isin(block))
        if not history["target_min"].notna().any():
            continue
        model, _ = _fit_before_block(history, feature_cols, history["target_min"], params)
        preds = np.clip(model.predict(sub_reset.iloc[va_idx][feature_cols]), 0.0, 48.0)
        oof_min.iloc[va_idx] = preds
    return oof_min


def train_and_backtest(
    features_df: pd.DataFrame | None = None,
    settings: Settings | None = None,
    config: TrainingConfig | None = None,
) -> TrainingResult:
    """Run expanding-window evaluation and save the fit evaluated on the final holdout."""
    settings = settings or Settings()
    settings.ensure_dirs()
    cfg = config or load_training_config(settings)

    if features_df is None:
        feat_path = settings.processed_dir / "features.parquet"
        if not feat_path.exists():
            raise FileNotFoundError(
                f"Feature dataset not found at {feat_path}. Run `nba-stats build-features` first."
            )
        features_df = pd.read_parquet(feat_path)
        if "feature_contract" not in features_df:
            raise ValueError("Rebuild features with the versioned feature builder before training.")

    version = LEGACY_CONTRACT
    contract_config = None
    if "feature_contract" in features_df:
        versions = features_df["feature_contract"].drop_duplicates().tolist()
        configs = features_df["features_config_sha256"].drop_duplicates().tolist()
        if versions != [FEATURE_CONTRACT] or len(configs) != 1 or not isinstance(configs[0], str):
            raise ValueError("The training frame must use one supported feature contract and configuration.")
        version, contract_config = versions[0], configs[0]
        features_df = features_df.assign(**model_matrix(features_df))

    stage1_cols = [c for c in BASE_FEATURE_COLUMNS if c in features_df.columns]
    stage2_cols = [*stage1_cols, "pred_min"]

    eligible = (
        features_df.loc[features_df["games_played_prior"] >= cfg.validation.min_prior_games]
        .assign(game_date=lambda rows: pd.to_datetime(rows["game_date"]).dt.normalize())
        .sort_values(["game_date", "game_id", "player_id"])
        .reset_index(drop=True)
    )
    if eligible["game_date"].isna().any():
        raise ValueError("Every eligible row must have an NBA game date.")
    splits = expanding_date_splits(
        eligible["game_date"],
        n_splits=cfg.validation.n_splits,
        min_train_fraction=cfg.validation.min_train_fraction,
    )
    if len(splits) < 2:
        raise ValueError("Training requires development folds and a distinct final holdout.")
    oof_frames: list[pd.DataFrame] = []
    models: dict[str, lgb.LGBMRegressor] = {}
    iterations: dict[str, int] = {}

    for fold_idx, (train_idx, val_idx) in enumerate(splits, start=1):
        train_df = eligible.iloc[train_idx].copy()
        val_df = eligible.iloc[val_idx].copy()
        models["min"], iterations["min"] = _fit_before_block(
            train_df, stage1_cols, train_df["target_min"], cfg.lightgbm,
        )
        val_df["pred_min"] = np.clip(models["min"].predict(val_df[stage1_cols]), 0.0, 48.0)
        train_df["pred_min"] = _generate_causal_oof_minutes(train_df, stage1_cols, cfg.lightgbm)
        stage2_train = train_df[train_df["pred_min"].notna()]

        for target in cfg.stage2_targets:
            anchor = RESIDUAL_ANCHORS.get(target)
            y_train = stage2_train[f"target_{target}"]
            anchor_prediction = 0.0
            if anchor in stage2_train.columns:
                y_train = y_train - stage2_train[anchor].fillna(0.0)
                anchor_prediction = val_df[anchor].fillna(0.0).to_numpy()
            models[target], iterations[target] = _fit_before_block(
                stage2_train, stage2_cols, y_train, _params_for_target(cfg, target),
            )
            raw_pred = anchor_prediction + models[target].predict(val_df[stage2_cols])
            val_df[f"pred_{target}"] = np.clip(raw_pred, 0.0, None)

        for comp_name, parts in cfg.derived_targets.items():
            val_df[f"pred_{comp_name}"] = sum(val_df[f"pred_{p}"] for p in parts)
        for target, count in iterations.items():
            val_df[f"iterations_{target}"] = count
        val_df["fold"] = fold_idx
        val_df["is_holdout"] = fold_idx == len(splits)
        oof_frames.append(val_df)

    oof_df = pd.concat(oof_frames, ignore_index=True)
    eval_targets = [cfg.stage1_target, *cfg.stage2_targets, *cfg.derived_targets.keys()]
    metrics = evaluate_backtest(oof_df.loc[~oof_df["is_holdout"]], targets=eval_targets)
    holdout_metrics = evaluate_backtest(oof_frames[-1], targets=eval_targets)

    # Save OOF predictions
    oof_path = settings.artifacts_dir / "backtest_oof.parquet"
    keep_cols = [
        "fold",
        "is_holdout",
        *[f"iterations_{t}" for t in models],
        "game_id",
        "player_id",
        "player_name",
        "team_abbreviation",
        "season",
        "game_date",
        "is_back_to_back",
        "star_teammate_out",
        *[f"target_{t}" for t in eval_targets],
        *[f"pred_{t}" for t in eval_targets],
        *[f"{t}_avg_10" for t in eval_targets],
    ]
    oof_df[keep_cols].to_parquet(oof_path, index=False)

    # The saved fit is the one evaluated on the holdout. Its labels never enter a fit.
    for target, model in models.items():
        joblib.dump(model, settings.models_dir / f"{target}_model.joblib")

    metadata = {
        "trained_at_utc": datetime.now(UTC).isoformat(),
        "train_rows": len(splits[-1][0]),
        "holdout_start": oof_frames[-1]["game_date"].min().date().isoformat(),
        "holdout_metrics": holdout_metrics,
        "selected_iterations": iterations,
        "oof_rows": len(oof_df),
        "feature_contract": version,
        "features_config_sha256": contract_config,
        "stage1_features": stage1_cols,
        "stage2_features": stage2_cols,
        "stage1_target": cfg.stage1_target,
        "stage2_targets": cfg.stage2_targets,
        "residual_anchors": {
            t: col for t, col in RESIDUAL_ANCHORS.items() if t in cfg.stage2_targets
        },
        "derived_targets": cfg.derived_targets,
        "metrics": metrics,
    }
    with (settings.models_dir / "metadata.json").open("w", encoding="utf-8") as fh:
        json.dump(metadata, fh, indent=2)

    return TrainingResult(
        metrics=metrics,
        oof_rows=len(oof_df),
        train_rows=len(splits[-1][0]),
        models_dir=settings.models_dir,
        oof_path=oof_path,
    )
