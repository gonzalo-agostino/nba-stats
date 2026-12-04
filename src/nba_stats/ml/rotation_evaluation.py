"""Read-only alignment and ablation helpers for the frozen Phase 1.4 evaluation."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

import duckdb
import numpy as np
import pandas as pd
from sklearn.linear_model import Ridge

from nba_stats.features.unified import PregameContext
from nba_stats.simulator.rotation import RotationOptions
from nba_stats.simulator.what_if import WhatIfSimulator

ABLATIONS = {
    "raw": RotationOptions(apply_budget=False, neutral=True, include_wowy=False, role_bias=False),
    "budget": RotationOptions(complete=True, neutral=True, include_wowy=False, role_bias=False),
    "wowy": RotationOptions(apply_budget=False, include_absence_features=False, enforce_out=False),
    "availability_role": RotationOptions(complete=True, include_wowy=False),
    "full": RotationOptions(complete=True),
}
RIDGE_COLUMNS = (
    "is_home", "rest_days", "is_back_to_back", "player_rest_days", "games_played_prior",
    "min_avg_10", "min_ewma_10", "pts_avg_10", "reb_avg_10", "ast_avg_10",
    "pts_per36_10", "reb_per36_10", "ast_per36_10", "fga_per36_10", "opp_pace_10", "opp_def_rating_10",
)
COMPOSITES = {"pra": ("pts", "reb", "ast"), "pr": ("pts", "reb"), "pa": ("pts", "ast"), "ra": ("reb", "ast")}


def aligned_metrics(labels: pd.DataFrame, forecasts: Mapping[str, pd.DataFrame]) -> dict[str, dict]:
    """Score every candidate on identical row IDs and finite values per target."""
    if not forecasts or not labels.index.is_unique or any(
        not frame.index.is_unique or len(frame) != len(labels)
        or not frame.index.difference(labels.index).empty
        for frame in forecasts.values()
    ):
        raise ValueError("Evaluation requires the same unique cohort rows for all methods.")
    result = {}
    for stat, actual in labels.items():
        rows = pd.DataFrame({name: frame[stat].reindex(labels.index) for name, frame in forecasts.items()})
        paired = np.isfinite(actual) & np.isfinite(rows).all(axis=1)
        residuals = rows.loc[paired].sub(actual.loc[paired], axis=0)
        baseline = residuals.iloc[:, 0].abs() if paired.any() else pd.Series(dtype=float)
        result[stat] = {
            "n": int(paired.sum()),
            "coverage": float(paired.mean()) if len(actual) else 0.0,
            "methods": {
                name: {
                    "mae": float(error.abs().mean()) if len(error) else None,
                    "rmse": float(np.sqrt(error.pow(2).mean())) if len(error) else None,
                    "bias": float(error.mean()) if len(error) else None,
                    "delta_mae_vs_first": float((error.abs() - baseline).mean()) if len(error) else None,
                }
                for name, error in residuals.items()
            },
        }
    return result


def rotation_ablations(simulator: WhatIfSimulator, context: PregameContext) -> dict[str, pd.DataFrame]:
    """Run five predeclared variants against a single asserted full rotation."""
    return {
        name: pd.DataFrame.from_dict(
            {pid: row.model_dump() for pid, row in simulator.project_rotation(context, options).allocation.projections.items()},
            orient="index",
        )
        for name, options in ABLATIONS.items()
    }


def historical_baselines(
    con: duckdb.DuckDBPyConnection, context: PregameContext, targets: Sequence[str],
) -> dict[str, pd.DataFrame]:
    """Last game, L10 mean/median, EWMA and rate times an independent minutes baseline."""
    ids = [pid for pid, _ in context.players]
    logs = con.execute("""
        SELECT * FROM player_game_logs
        WHERE game_date < ? AND game_id <> ? AND player_id IN (SELECT unnest(?::BIGINT[]))
        ORDER BY player_id, game_date, game_id
    """, [context.boundary.before_date, context.game_id, ids]).fetchdf()
    forecasts = {
        name: pd.DataFrame(np.nan, index=ids, columns=targets)
        for name in ("last", "mean_l10", "median_l10", "ewma", "rate_x_minutes")
    }
    for pid, past in logs.groupby("player_id"):
        for stat, components in COMPOSITES.items():
            past[stat] = past[list(components)].sum(axis=1, min_count=len(components))
        # A ten-date window may contain more than ten rows on dates with multiple games.
        window = past[past.game_date.isin(past.game_date.drop_duplicates().tail(10))]
        ewma = past[list(targets)].ewm(span=10, adjust=False, min_periods=1).mean().iloc[-1]
        minutes = past["min"].ewm(span=10, adjust=False, min_periods=1).mean().iloc[-1]
        for stat in targets:
            values = past[stat].dropna()
            forecasts["last"].loc[pid, stat] = values.iloc[-1] if len(values) else np.nan
            forecasts["mean_l10"].loc[pid, stat] = window[stat].mean()
            forecasts["median_l10"].loc[pid, stat] = window[stat].median()
            forecasts["ewma"].loc[pid, stat] = ewma[stat]
            paired = window.loc[window[stat].notna() & window["min"].notna()]
            total = paired["min"].sum()
            forecasts["rate_x_minutes"].loc[pid, stat] = (
                minutes if stat == "min" else
                paired[stat].sum() / total * np.clip(minutes, 0, 48) if total > 0 else np.nan
            )
    return forecasts


def ridge_baseline(train: pd.DataFrame, labels: pd.DataFrame, score: pd.DataFrame) -> pd.DataFrame:
    """Fit the frozen ridge specification on caller-supplied eligible training rows."""
    if not train.index.equals(labels.index):
        raise ValueError("Ridge training rows and labels must use the same index.")
    x = train[list(RIDGE_COLUMNS)]
    x_score = score[list(RIDGE_COLUMNS)]
    median = x.median().fillna(0)
    filled = x.fillna(median)
    mean = filled.mean()
    scale = filled.std(ddof=0).replace(0, 1)
    train_matrix = np.column_stack([(filled - mean) / scale, x.isna()])
    score_matrix = np.column_stack([(x_score.fillna(median) - mean) / scale, x_score.isna()])
    out = pd.DataFrame(np.nan, index=score.index, columns=labels.columns)
    for stat, y in labels.items():
        known = np.isfinite(y)
        if known.sum() >= 2:
            model = Ridge(alpha=1.0)
            model.fit(train_matrix[known], y.loc[known])
            out[stat] = model.predict(score_matrix)
    return out
