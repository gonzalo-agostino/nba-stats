"""Frozen Phase 1.4 temporal evaluation, baselines, ablations, and minutes diagnostics."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import time
import tracemalloc
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import joblib
import numpy as np
import pandas as pd

from nba_stats.config import FeaturesConfig, TrainingConfig
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS
from nba_stats.features.unified import (
    FEATURE_CONTRACT,
    config_fingerprint,
    model_matrix,
    training_frame,
)
from nba_stats.ml.rotation_evaluation import COMPOSITES, ridge_baseline
from nba_stats.ml.train import (
    RESIDUAL_ANCHORS,
    _build_lgbm,
    _params_for_target,
)
from nba_stats.simulator.rotation import RotationPlayer, allocate_rotation
from nba_stats.simulator.schemas import StatProjection

PRIMARY_TARGETS: tuple[str, ...] = ("min", "pts", "reb", "ast", "pra", "pr", "pa", "ra")
SECONDARY_TARGETS: tuple[str, ...] = ("stl", "blk", "tov", "pf", "fga", "ftm")
ALL_TARGETS: tuple[str, ...] = (*PRIMARY_TARGETS, *SECONDARY_TARGETS)
BASE_TARGETS: tuple[str, ...] = ("min", "pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm")
SIMPLE_BASELINES: tuple[str, ...] = ("last", "mean_l10", "median_l10", "ewma", "rate_x_minutes")
BOOTSTRAP_REPLICAS = 2000
BOOTSTRAP_SEED = 20261204


@dataclass(frozen=True)
class EvaluationConfig:
    n_dev_folds: int = 5
    embargo_days: int = 1
    bootstrap_replicas: int = BOOTSTRAP_REPLICAS
    bootstrap_seed: int = BOOTSTRAP_SEED
    n_jobs: int = 4
    random_state: int = 42


def _process_rss_mb() -> float | None:
    """Return current process RSS in MB on Windows or POSIX when available."""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            class _ProcessMemoryCounters(ctypes.Structure):
                _fields_ = [
                    ("cb", wintypes.DWORD),
                    ("PageFaultCount", wintypes.DWORD),
                    ("PeakWorkingSetSize", ctypes.c_size_t),
                    ("WorkingSetSize", ctypes.c_size_t),
                    ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
                    ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                    ("PagefileUsage", ctypes.c_size_t),
                    ("PeakPagefileUsage", ctypes.c_size_t),
                ]

            counters = _ProcessMemoryCounters()
            counters.cb = ctypes.sizeof(counters)
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            if ctypes.windll.psapi.GetProcessMemoryInfo(handle, ctypes.byref(counters), counters.cb):
                return round(counters.PeakWorkingSetSize / (1024 * 1024), 2)
        except (OSError, AttributeError):
            return None
    return None


def _git_sha(repo_root: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=repo_root, text=True, stderr=subprocess.DEVNULL
        )
        return out.strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _sha256_file(path: Path) -> str:
    with path.open("rb") as fh:
        return hashlib.file_digest(fh, "sha256").hexdigest()


def _attach_composites(df: pd.DataFrame, prefix: str) -> pd.DataFrame:
    out = df.copy()
    for comp, parts in COMPOSITES.items():
        cols = [f"{prefix}{p}" for p in parts]
        if all(c in out.columns for c in cols):
            out[f"{prefix}{comp}"] = out[cols].sum(axis=1, min_count=len(cols))
    return out


def compute_causal_historical_baselines(
    con: duckdb.DuckDBPyConnection,
    eval_keys: pd.DataFrame,
    targets: Sequence[str] = ALL_TARGETS,
) -> dict[str, pd.DataFrame]:
    """Compute last, L10 mean/median, EWMA(10), and rate_x_minutes strictly before each game_date."""
    player_ids = sorted({int(pid) for pid in eval_keys["player_id"].unique()})
    max_date = pd.to_datetime(eval_keys["game_date"]).max().date()
    logs = con.execute(
        """
        SELECT game_id, player_id, game_date, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
        FROM player_game_logs
        WHERE game_date < ? AND player_id IN (SELECT unnest(?::BIGINT[]))
        ORDER BY player_id, game_date, game_id
        """,
        [max_date, player_ids],
    ).fetchdf()
    logs["game_date"] = pd.to_datetime(logs["game_date"]).dt.normalize()
    for comp, parts in COMPOSITES.items():
        logs[comp] = logs[list(parts)].sum(axis=1, min_count=len(parts))

    eval_df = eval_keys[["game_id", "player_id", "game_date"]].copy()
    eval_df["game_date"] = pd.to_datetime(eval_df["game_date"]).dt.normalize()
    eval_df = eval_df.reset_index(drop=True)
    n_eval = len(eval_df)

    arrays = {
        name: {stat: np.full(n_eval, np.nan, dtype="float64") for stat in targets}
        for name in SIMPLE_BASELINES
    }
    eval_by_player = {int(pid): grp for pid, grp in eval_df.groupby("player_id", sort=False)}
    logs_by_player = {int(pid): grp for pid, grp in logs.groupby("player_id", sort=False)}

    for pid, target_rows in eval_by_player.items():
        past_all = logs_by_player.get(pid)
        if past_all is None or past_all.empty:
            continue
        past_dates = past_all["game_date"].to_numpy()
        past_gids = past_all["game_id"].to_numpy()
        # Precompute recursive EWMA(span=10) along the player's chronological log
        ewma_df = past_all[list(targets)].ewm(span=10, adjust=False, min_periods=1).mean()
        ewma_min_arr = past_all["min"].ewm(span=10, adjust=False, min_periods=1).mean().to_numpy()

        for row_idx, gid, gdate in zip(
            target_rows.index.to_numpy(),
            target_rows["game_id"].to_numpy(),
            target_rows["game_date"].to_numpy(),
            strict=True,
        ):
            # Strictly before game_date and not same game_id
            cutoff_pos = int(np.searchsorted(past_dates, gdate, side="left"))
            if cutoff_pos == 0:
                continue
            sub = past_all.iloc[:cutoff_pos]
            if (past_gids[:cutoff_pos] == gid).any():
                sub = sub.loc[sub["game_id"] != gid]
                if sub.empty:
                    continue
                last_idx = sub.index[-1]
                ewma_row = sub[list(targets)].ewm(span=10, adjust=False, min_periods=1).mean().iloc[-1]
                ewma_min = float(sub["min"].ewm(span=10, adjust=False, min_periods=1).mean().iloc[-1])
            else:
                last_idx = cutoff_pos - 1
                ewma_row = ewma_df.iloc[last_idx]
                ewma_min = float(ewma_min_arr[last_idx])

            unique_dates = sub["game_date"].drop_duplicates().tail(10)
            window = sub.loc[sub["game_date"].isin(unique_dates)]
            clipped_min = float(np.clip(ewma_min, 0.0, 48.0)) if np.isfinite(ewma_min) else np.nan

            for stat in targets:
                vals = sub[stat].dropna()
                if len(vals):
                    arrays["last"][stat][row_idx] = float(vals.iloc[-1])
                w_vals = window[stat].dropna()
                if len(w_vals):
                    arrays["mean_l10"][stat][row_idx] = float(w_vals.mean())
                    arrays["median_l10"][stat][row_idx] = float(w_vals.median())
                ew_val = ewma_row[stat]
                if pd.notna(ew_val):
                    arrays["ewma"][stat][row_idx] = float(ew_val)
                if stat == "min":
                    arrays["rate_x_minutes"][stat][row_idx] = ewma_min
                else:
                    paired = window.loc[window[stat].notna() & window["min"].notna()]
                    total_min = float(paired["min"].sum())
                    if total_min > 0 and np.isfinite(clipped_min):
                        arrays["rate_x_minutes"][stat][row_idx] = float(paired[stat].sum()) / total_min * clipped_min

    return {
        name: pd.DataFrame(cols, index=eval_df.index)
        for name, cols in arrays.items()
    }


def compute_causal_roles_and_game_types(
    con: duckdb.DuckDBPyConnection,
    eval_frame: pd.DataFrame,
) -> pd.DataFrame:
    """Attach strictly causal pregame role and realized game_type (REG vs OT) to eval_frame."""
    out = eval_frame[["game_id", "player_id", "game_date", "team_id", "games_played_prior", "is_returning_from_absence"]].copy()
    out["game_date"] = pd.to_datetime(out["game_date"]).dt.normalize()

    # Strictly prior last team_id per (player_id, game_date)
    prior_teams = con.execute(
        """
        WITH ranked AS (
            SELECT
                e.game_id,
                e.player_id,
                h.team_id AS prev_team_id,
                ROW_NUMBER() OVER (
                    PARTITION BY e.game_id, e.player_id
                    ORDER BY h.game_date DESC, h.game_id DESC
                ) AS rn
            FROM player_game_logs e
            JOIN player_game_logs h
              ON h.player_id = e.player_id
             AND h.game_date < e.game_date
             AND h.game_id <> e.game_id
            WHERE e.game_date BETWEEN ? AND ?
        )
        SELECT game_id, player_id, prev_team_id
        FROM ranked
        WHERE rn = 1
        """,
        [out["game_date"].min().date(), out["game_date"].max().date()],
    ).fetchdf()

    team_totals = con.execute(
        """
        SELECT game_id, team_id, SUM(min) AS team_actual_min, COUNT(*) AS team_played_count
        FROM player_game_logs
        WHERE season_type = 'Regular Season'
          AND min > 0
          AND game_date BETWEEN ? AND ?
        GROUP BY game_id, team_id
        """,
        [out["game_date"].min().date(), out["game_date"].max().date()],
    ).fetchdf()

    merged = out.merge(prior_teams, on=["game_id", "player_id"], how="left")
    merged = merged.merge(team_totals, on=["game_id", "team_id"], how="left")

    roles: list[str] = []
    for row in merged.itertuples(index=False):
        if pd.notna(row.prev_team_id) and int(row.prev_team_id) != int(row.team_id):
            roles.append("transfer")
        elif pd.notna(row.is_returning_from_absence) and float(row.is_returning_from_absence) == 1.0:
            roles.append("returning")
        elif float(row.games_played_prior) < 5:
            roles.append("cold_start")
        else:
            roles.append("established")
    merged["role"] = roles
    merged["game_type"] = np.where(merged["team_actual_min"] > 250.0, "OT", "REG")
    return merged[["game_id", "player_id", "role", "game_type", "team_actual_min", "team_played_count"]]


def _fit_before_block_embargoed(
    history: pd.DataFrame,
    features: list[str],
    target: pd.Series,
    params: dict[str, Any],
    embargo_days: int = 1,
) -> tuple[Any, int]:
    """Select iterations on a trailing slice respecting calendar embargo, then refit."""
    import lightgbm as lgb

    known = target.notna()
    history, target = history.loc[known], target.loc[known]
    dates = sorted(history["game_date"].unique())
    if not dates:
        raise ValueError("No available training labels before the prediction block.")
    iterations = int(params["n_estimators"])
    if len(dates) > 1:
        first_val_date = pd.Timestamp(dates[max(1, int(len(dates) * 0.8))])
        max_fit_date = first_val_date - timedelta(days=embargo_days + 1)
        fit = history["game_date"] <= max_fit_date
        val = history["game_date"] >= first_val_date
        if fit.any() and val.any():
            tuner, patience = _build_lgbm(params)
            tuner.fit(
                history.loc[fit, features],
                target.loc[fit],
                eval_X=history.loc[val, features],
                eval_y=target.loc[val],
                callbacks=[lgb.early_stopping(patience, verbose=False)],
            )
            iterations = int(tuner.best_iteration_ or iterations)
    model, _ = _build_lgbm({**params, "n_estimators": iterations})
    model.fit(history[features], target)
    return model, iterations


def _generate_causal_oof_minutes_embargoed(
    df_subset: pd.DataFrame,
    feature_cols: list[str],
    params: dict[str, Any],
    *,
    embargo_days: int = 1,
    n_inner_splits: int = 3,
) -> pd.Series:
    """Generate strictly causal out-of-fold pred_min respecting calendar embargo."""
    oof_min = pd.Series(np.nan, index=df_subset.index, dtype="float64")
    sub_reset = df_subset.reset_index(drop=True)
    n_dates = sub_reset["game_date"].nunique()
    if n_dates < 2:
        return oof_min
    first = max(1, int(n_dates * 0.30))
    dates = sorted(sub_reset["game_date"].unique())
    for block in np.array_split(dates[first:], min(n_inner_splits, n_dates - first)):
        block_start = pd.Timestamp(block[0])
        max_hist_date = block_start - timedelta(days=embargo_days + 1)
        history = sub_reset[sub_reset["game_date"] <= max_hist_date]
        va_idx = np.flatnonzero(sub_reset["game_date"].isin(block))
        if not history["target_min"].notna().any():
            continue
        model, _ = _fit_before_block_embargoed(
            history, feature_cols, history["target_min"], params, embargo_days=embargo_days
        )
        preds = np.clip(model.predict(sub_reset.iloc[va_idx][feature_cols]), 0.0, 48.0)
        oof_min.iloc[va_idx] = preds
    return oof_min


def fit_and_predict_lgbm_v1(
    train_df: pd.DataFrame,
    eval_df: pd.DataFrame,
    training_cfg: TrainingConfig,
    stage1_cols: list[str],
    *,
    embargo_days: int = 1,
) -> tuple[pd.DataFrame, dict[str, Any], dict[str, int]]:
    """Train causal two-stage LightGBM on train_df and predict on eval_df."""
    stage2_cols = [*stage1_cols, "pred_min"]
    train_work = train_df.copy()
    eval_work = eval_df.copy()

    models: dict[str, Any] = {}
    iterations: dict[str, int] = {}

    models["min"], iterations["min"] = _fit_before_block_embargoed(
        train_work, stage1_cols, train_work["target_min"], training_cfg.lightgbm, embargo_days=embargo_days
    )
    eval_work["pred_min"] = np.clip(models["min"].predict(eval_work[stage1_cols]), 0.0, 48.0)

    train_work["pred_min"] = _generate_causal_oof_minutes_embargoed(
        train_work, stage1_cols, training_cfg.lightgbm, embargo_days=embargo_days
    )
    stage2_train = train_work[train_work["pred_min"].notna()]

    preds = pd.DataFrame(index=eval_work.index)
    preds["min"] = eval_work["pred_min"].to_numpy(dtype="float64")

    for target in training_cfg.stage2_targets:
        anchor = RESIDUAL_ANCHORS.get(target)
        y_train = stage2_train[f"target_{target}"]
        anchor_pred: np.ndarray | float = 0.0
        if anchor in stage2_train.columns:
            y_train = y_train - stage2_train[anchor].fillna(0.0)
            anchor_pred = eval_work[anchor].fillna(0.0).to_numpy(dtype="float64")
        models[target], iterations[target] = _fit_before_block_embargoed(
            stage2_train, stage2_cols, y_train, _params_for_target(training_cfg, target), embargo_days=embargo_days
        )
        raw_pred = anchor_pred + models[target].predict(eval_work[stage2_cols])
        preds[target] = np.clip(raw_pred, 0.0, None)

    for comp, parts in COMPOSITES.items():
        preds[comp] = sum(preds[p] for p in parts)

    return preds[list(ALL_TARGETS)], models, iterations


def predict_stage2_with_custom_minutes(
    models: Mapping[str, Any],
    eval_df: pd.DataFrame,
    custom_minutes: pd.Series,
    training_cfg: TrainingConfig,
    stage1_cols: list[str],
) -> pd.DataFrame:
    """Re-run Stage 2 models using allocated minutes instead of linear proportional scaling."""
    stage2_cols = [*stage1_cols, "pred_min"]
    work = eval_df.copy()
    work["pred_min"] = np.clip(custom_minutes.to_numpy(dtype="float64"), 0.0, 48.0)
    preds = pd.DataFrame(index=work.index)
    preds["min"] = work["pred_min"].to_numpy(dtype="float64")
    for target in training_cfg.stage2_targets:
        anchor = RESIDUAL_ANCHORS.get(target)
        anchor_pred: np.ndarray | float = 0.0
        if anchor in work.columns:
            anchor_pred = work[anchor].fillna(0.0).to_numpy(dtype="float64")
        raw_pred = anchor_pred + models[target].predict(work[stage2_cols])
        preds[target] = np.clip(raw_pred, 0.0, None)
    for comp, parts in COMPOSITES.items():
        preds[comp] = sum(preds[p] for p in parts)
    return preds[list(ALL_TARGETS)]


def apply_rotation_ablations_to_predictions(
    eval_meta: pd.DataFrame,
    raw_preds: pd.DataFrame,
    wowy_preds: pd.DataFrame | None = None,
) -> dict[str, pd.DataFrame]:
    """Apply the five Phase 1.1 ablations across every (game_id, team_id) rotation."""
    wowy_source = raw_preds if wowy_preds is None else wowy_preds
    out = {
        name: pd.DataFrame(np.nan, index=eval_meta.index, columns=ALL_TARGETS, dtype="float64")
        for name in ("raw", "budget", "wowy", "availability_role", "full")
    }
    out["raw"] = raw_preds[list(ALL_TARGETS)].copy()
    out["wowy"] = wowy_source[list(ALL_TARGETS)].copy()

    def _to_stat_proj(row: pd.Series) -> StatProjection:
        data = {k: float(row[k]) for k in BASE_TARGETS if k in row and np.isfinite(row[k])}
        for comp, parts in COMPOSITES.items():
            data[comp] = sum(data.get(p, 0.0) for p in parts)
        return StatProjection(**data)

    for (_gid, _tid), grp in eval_meta.groupby(["game_id", "team_id"], sort=False):
        idxs = grp.index.to_list()
        pids = grp["player_id"].astype(int).to_list()
        roles = grp["role"].to_list()

        players_no_role = [
            RotationPlayer(pid, _to_stat_proj(raw_preds.loc[idx]), availability="unknown", role="established")
            for idx, pid in zip(idxs, pids, strict=True)
        ]
        players_role = [
            RotationPlayer(pid, _to_stat_proj(raw_preds.loc[idx]), availability="unknown", role=role)
            for idx, pid, role in zip(idxs, pids, roles, strict=True)
        ]
        players_full = [
            RotationPlayer(pid, _to_stat_proj(wowy_source.loc[idx]), availability="unknown", role=role)
            for idx, pid, role in zip(idxs, pids, roles, strict=True)
        ]

        alloc_budget = allocate_rotation(players_no_role, complete=True, apply_budget=True, role_bias=False)
        alloc_avail_role = allocate_rotation(players_role, complete=True, apply_budget=True, role_bias=True)
        alloc_full = allocate_rotation(players_full, complete=True, apply_budget=True, role_bias=True)

        for idx, pid in zip(idxs, pids, strict=True):
            for name, alloc in (
                ("budget", alloc_budget),
                ("availability_role", alloc_avail_role),
                ("full", alloc_full),
            ):
                proj = alloc.projections[pid].model_dump()
                for stat in ALL_TARGETS:
                    out[name].at[idx, stat] = float(proj[stat])

    return out


def predict_legacy_descriptive(
    legacy_dir: Path,
    eval_df: pd.DataFrame,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Run legacy models strictly as a separate descriptive reference (not OOS)."""
    meta = json.loads((legacy_dir / "metadata.json").read_text(encoding="utf-8"))
    stage1_cols = meta["stage1_features"]
    stage2_cols = [*stage1_cols, "pred_min"]
    work = eval_df.copy()
    min_model = joblib.load(legacy_dir / "min_model.joblib")
    work["pred_min"] = np.clip(min_model.predict(work[stage1_cols]), 0.0, 48.0)

    preds = pd.DataFrame(index=work.index)
    preds["min"] = work["pred_min"].to_numpy(dtype="float64")
    anchors = meta.get("residual_anchors", {})
    for target in meta["stage2_targets"]:
        model_path = legacy_dir / f"{target}_model.joblib"
        if not model_path.exists():
            continue
        model = joblib.load(model_path)
        anchor = anchors.get(target)
        anchor_pred: np.ndarray | float = 0.0
        if anchor and anchor in work.columns:
            anchor_pred = work[anchor].fillna(0.0).to_numpy(dtype="float64")
        preds[target] = np.clip(anchor_pred + model.predict(work[stage2_cols]), 0.0, None)
    for comp, parts in COMPOSITES.items():
        if all(p in preds.columns for p in parts):
            preds[comp] = sum(preds[p] for p in parts)
    return preds[list(ALL_TARGETS)], {
        "trained_at_utc": meta.get("trained_at_utc"),
        "train_rows": meta.get("train_rows"),
        "oof_rows": meta.get("oof_rows"),
        "descriptive_only_not_oos": True,
        "reason": "Legacy model trained_at_utc overlaps development and holdout windows; feature contract pre-1.3.",
    }


def cluster_bootstrap_mae_and_delta(
    dates: np.ndarray,
    abs_err_model: np.ndarray,
    abs_err_ref: np.ndarray | None,
    n_resamples: int = BOOTSTRAP_REPLICAS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, list[float] | None]:
    """Vectorized cluster bootstrap grouped by unique game_date."""
    if len(dates) == 0:
        return {"mae_ci95": None, "delta_mae_ci95": None}
    unique_dates, inv = np.unique(dates, return_inverse=True)
    n_clusters = len(unique_dates)
    counts = np.bincount(inv, minlength=n_clusters).astype("float64")
    sum_m = np.bincount(inv, weights=abs_err_model, minlength=n_clusters)
    sum_r = np.bincount(inv, weights=abs_err_ref, minlength=n_clusters) if abs_err_ref is not None else None

    rng = np.random.default_rng(seed)
    # Draw cluster multiplicities per replicate: shape (n_resamples, n_clusters)
    draws = rng.integers(0, n_clusters, size=(n_resamples, n_clusters))
    # Accumulate weights efficiently
    weights = np.zeros((n_resamples, n_clusters), dtype="float64")
    rows = np.repeat(np.arange(n_resamples), n_clusters)
    np.add.at(weights, (rows, draws.ravel()), 1.0)

    denom = weights @ counts
    mae_boot = (weights @ sum_m) / denom
    mae_ci = [round(float(np.quantile(mae_boot, 0.025)), 4), round(float(np.quantile(mae_boot, 0.975)), 4)]

    delta_ci = None
    if sum_r is not None:
        delta_boot = (weights @ (sum_m - sum_r)) / denom
        delta_ci = [
            round(float(np.quantile(delta_boot, 0.025)), 4),
            round(float(np.quantile(delta_boot, 0.975)), 4),
        ]
    return {"mae_ci95": mae_ci, "delta_mae_ci95": delta_ci}


def evaluate_paired_cohort(
    meta: pd.DataFrame,
    labels: pd.DataFrame,
    forecasts: Mapping[str, pd.DataFrame],
    targets: Sequence[str] = ALL_TARGETS,
    reference_candidates: Sequence[str] = SIMPLE_BASELINES,
    fixed_reference_by_stat: Mapping[str, str | None] | None = None,
    bootstrap_replicas: int = BOOTSTRAP_REPLICAS,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    with_bootstrap: bool = True,
) -> dict[str, dict[str, Any]]:
    """Compute paired MAE, RMSE, bias, MedAE, coverage, and cluster-bootstrap CIs."""
    results: dict[str, dict[str, Any]] = {}
    total_manifest_rows = len(meta)

    for stat in targets:
        actual = labels[stat].to_numpy(dtype="float64")
        pred_mat = {name: frame[stat].to_numpy(dtype="float64") for name, frame in forecasts.items()}
        paired_mask = np.isfinite(actual)
        for arr in pred_mat.values():
            paired_mask &= np.isfinite(arr)

        n_paired = int(paired_mask.sum())
        coverage = round(float(n_paired / total_manifest_rows), 4) if total_manifest_rows else 0.0
        sub_meta = meta.loc[paired_mask]
        n_games = int(sub_meta["game_id"].nunique()) if n_paired else 0
        n_dates = int(sub_meta["game_date"].nunique()) if n_paired else 0
        dates_arr = pd.to_datetime(sub_meta["game_date"]).dt.strftime("%Y-%m-%d").to_numpy()

        # Use fixed reference baseline from development when supplied; otherwise select best simple baseline
        best_base_name = None
        y_true = actual[paired_mask]
        if fixed_reference_by_stat is not None and stat in fixed_reference_by_stat:
            candidate_ref = fixed_reference_by_stat[stat]
            if candidate_ref in pred_mat and n_paired > 0:
                best_base_name = candidate_ref
        else:
            best_base_mae = float("inf")
            for bname in reference_candidates:
                if bname not in pred_mat or n_paired == 0:
                    continue
                b_mae = float(np.mean(np.abs(pred_mat[bname][paired_mask] - y_true)))
                if b_mae < best_base_mae:
                    best_base_mae = b_mae
                    best_base_name = bname

        ref_abs_err = (
            np.abs(pred_mat[best_base_name][paired_mask] - y_true)
            if best_base_name is not None and n_paired > 0
            else None
        )
        ref_rmse = (
            float(np.sqrt(np.mean((pred_mat[best_base_name][paired_mask] - y_true) ** 2)))
            if best_base_name is not None and n_paired > 0
            else None
        )

        methods_out: dict[str, dict[str, Any]] = {}
        for name, arr in pred_mat.items():
            if n_paired == 0:
                methods_out[name] = {
                    "mae": None, "mae_ci95": None, "rmse": None, "bias": None, "medae": None,
                    "delta_mae_vs_best_baseline": None, "delta_mae_ci95": None,
                    "delta_rmse_vs_best_baseline": None,
                }
                continue
            err = arr[paired_mask] - y_true
            abs_err = np.abs(err)
            mae = float(np.mean(abs_err))
            rmse = float(np.sqrt(np.mean(err ** 2)))
            bias = float(np.mean(err))
            medae = float(np.median(abs_err))
            delta_mae = float(np.mean(abs_err - ref_abs_err)) if ref_abs_err is not None else None
            delta_rmse = float(rmse - ref_rmse) if ref_rmse is not None else None
            boot = (
                cluster_bootstrap_mae_and_delta(
                    dates_arr, abs_err, ref_abs_err, n_resamples=bootstrap_replicas, seed=bootstrap_seed
                )
                if with_bootstrap
                else {"mae_ci95": None, "delta_mae_ci95": None}
            )
            methods_out[name] = {
                "mae": round(mae, 4),
                "mae_ci95": boot["mae_ci95"],
                "rmse": round(rmse, 4),
                "bias": round(bias, 4),
                "medae": round(medae, 4),
                "delta_mae_vs_best_baseline": round(delta_mae, 4) if delta_mae is not None else None,
                "delta_mae_ci95": boot["delta_mae_ci95"],
                "delta_rmse_vs_best_baseline": round(delta_rmse, 4) if delta_rmse is not None else None,
            }

        results[stat] = {
            "n_rows": n_paired,
            "manifest_rows": total_manifest_rows,
            "coverage": coverage,
            "n_games": n_games,
            "n_dates": n_dates,
            "best_simple_baseline": best_base_name,
            "methods": methods_out,
        }
    return results


def minutes_diagnostics(
    meta: pd.DataFrame,
    labels: pd.DataFrame,
    pred_raw: pd.DataFrame,
    pred_budget: pd.DataFrame,
    pred_ewma: pd.DataFrame,
    pred_stage2_alloc: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Compare conditional, budgeted, EWMA, and actual minutes plus scaling diagnostics."""
    diag: dict[str, Any] = {}
    actual_min = labels["min"].to_numpy(dtype="float64")
    cond_min = pred_raw["min"].to_numpy(dtype="float64")
    alloc_min = pred_budget["min"].to_numpy(dtype="float64")
    ewma_min = pred_ewma["min"].to_numpy(dtype="float64")

    valid = np.isfinite(actual_min) & np.isfinite(cond_min) & np.isfinite(alloc_min) & np.isfinite(ewma_min)

    def _summarize_slice(mask: np.ndarray) -> dict[str, Any]:
        m = valid & mask
        n = int(m.sum())
        if n == 0:
            return {"n": 0}
        act = actual_min[m]
        cnd = cond_min[m]
        alc = alloc_min[m]
        ewm = ewma_min[m]
        ratio = np.divide(alc, cnd, out=np.ones_like(alc), where=cnd > 0.1)
        out_s: dict[str, Any] = {
            "n": n,
            "actual_min_mean": round(float(np.mean(act)), 3),
            "conditional": {
                "mae": round(float(np.mean(np.abs(cnd - act))), 4),
                "rmse": round(float(np.sqrt(np.mean((cnd - act) ** 2))), 4),
                "bias": round(float(np.mean(cnd - act)), 4),
            },
            "budgeted": {
                "mae": round(float(np.mean(np.abs(alc - act))), 4),
                "rmse": round(float(np.sqrt(np.mean((alc - act) ** 2))), 4),
                "bias": round(float(np.mean(alc - act)), 4),
            },
            "ewma": {
                "mae": round(float(np.mean(np.abs(ewm - act))), 4),
                "rmse": round(float(np.sqrt(np.mean((ewm - act) ** 2))), 4),
                "bias": round(float(np.mean(ewm - act)), 4),
            },
            "scaling": {
                "mean_ratio_alloc_over_cond": round(float(np.mean(ratio)), 4),
                "pct_excessive_gt_1_25": round(float(np.mean(ratio > 1.25) * 100.0), 2),
                "pct_insufficient_lt_0_80": round(float(np.mean(ratio < 0.80) * 100.0), 2),
                "max_ratio": round(float(np.max(ratio)), 4),
                "min_ratio": round(float(np.min(ratio)), 4),
            },
        }
        # Correlation between |min_err| and |stat_err| for PTS, REB, AST
        corr_map = {}
        min_abs_err = np.abs(cnd - act)
        for stat in ("pts", "reb", "ast"):
            s_act = labels[stat].to_numpy(dtype="float64")[m]
            s_raw = pred_raw[stat].to_numpy(dtype="float64")[m]
            s_bud = pred_budget[stat].to_numpy(dtype="float64")[m]
            s_err = np.abs(s_raw - s_act)
            corr = float(np.corrcoef(min_abs_err, s_err)[0, 1]) if n > 2 else float("nan")
            entry = {
                "corr_abs_min_err_vs_abs_stat_err": round(corr, 4) if np.isfinite(corr) else None,
                "raw_mae": round(float(np.mean(np.abs(s_raw - s_act))), 4),
                "proportional_scaled_mae": round(float(np.mean(np.abs(s_bud - s_act))), 4),
                "proportional_scaled_bias": round(float(np.mean(s_bud - s_act)), 4),
            }
            if pred_stage2_alloc is not None:
                s_s2 = pred_stage2_alloc[stat].to_numpy(dtype="float64")[m]
                entry["stage2_conditioned_on_budget_min_mae"] = round(float(np.mean(np.abs(s_s2 - s_act))), 4)
                entry["stage2_conditioned_on_budget_min_bias"] = round(float(np.mean(s_s2 - s_act)), 4)
            corr_map[stat] = entry
        out_s["stat_error_link"] = corr_map
        return out_s

    diag["all"] = _summarize_slice(np.ones(len(meta), dtype=bool))
    for gtype in ("REG", "OT"):
        diag[gtype] = _summarize_slice((meta["game_type"] == gtype).to_numpy())

    # Team-level sum of conditional vs budgeted vs actual minutes
    team_sums = (
        pd.DataFrame({
            "game_id": meta["game_id"].to_numpy(),
            "team_id": meta["team_id"].to_numpy(),
            "game_type": meta["game_type"].to_numpy(),
            "cond_min": cond_min,
            "alloc_min": alloc_min,
            "actual_min": actual_min,
        })
        .groupby(["game_id", "team_id", "game_type"], as_index=False)
        .agg(
            n_players=("cond_min", "count"),
            sum_cond=("cond_min", "sum"),
            sum_alloc=("alloc_min", "sum"),
            sum_actual=("actual_min", "sum"),
        )
    )
    diag["team_totals"] = {
        gtype: {
            "n_team_games": len(sub),
            "mean_played_players": round(float(sub["n_players"].mean()), 2),
            "mean_sum_conditional": round(float(sub["sum_cond"].mean()), 2),
            "mean_sum_budgeted": round(float(sub["sum_alloc"].mean()), 2),
            "mean_sum_actual": round(float(sub["sum_actual"].mean()), 2),
            "pct_cond_over_240": round(float((sub["sum_cond"] > 240.0).mean() * 100.0), 2),
            "pct_cond_under_220": round(float((sub["sum_cond"] < 220.0).mean() * 100.0), 2),
        }
        for gtype, sub in team_sums.groupby("game_type")
    }
    return diag


def select_candidates_on_development(
    dev_metrics: Mapping[str, Mapping[str, Any]],
    candidate_names: Sequence[str] = (*SIMPLE_BASELINES, "ridge", "lgbm_v1"),
) -> dict[str, dict[str, Any]]:
    """Apply pre-registered selection rule exclusively on Development main cohort."""
    selections: dict[str, dict[str, Any]] = {}
    for stat, block in dev_metrics.items():
        methods = block["methods"]
        best_base = block["best_simple_baseline"]
        ranked = sorted(
            [(name, methods[name]["mae"]) for name in candidate_names if methods[name]["mae"] is not None],
            key=lambda x: x[1],
        )
        if not ranked:
            selections[stat] = {"selected": None, "status": "insufficient_data"}
            continue
        winner_name, winner_mae = ranked[0]
        runner_up_name, runner_up_mae = ranked[1] if len(ranked) > 1 else (None, None)
        delta_vs_base = methods[winner_name]["delta_mae_vs_best_baseline"]
        delta_ci = methods[winner_name]["delta_mae_ci95"]

        if winner_name in SIMPLE_BASELINES:
            status = "baseline_wins_or_ties"
        elif delta_ci is not None and delta_ci[1] < 0.0:
            status = "clear_winner_over_best_baseline"
        else:
            status = "uncertain_within_95ci"

        selections[stat] = {
            "selected_candidate": winner_name,
            "dev_mae": winner_mae,
            "runner_up": runner_up_name,
            "runner_up_dev_mae": runner_up_mae,
            "best_simple_baseline": best_base,
            "dev_delta_mae_vs_best_baseline": delta_vs_base,
            "dev_delta_mae_ci95": delta_ci,
            "decision_status": status,
        }
    return selections


def run_phase14_evaluation(
    snapshot_path: Path,
    manifest_path: Path,
    output_dir: Path,
    *,
    legacy_models_dir: Path | None = None,
    cached_features_path: Path | None = None,
    eval_cfg: EvaluationConfig | None = None,
    training_cfg: TrainingConfig | None = None,
    features_cfg: FeaturesConfig | None = None,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Execute the complete frozen Phase 1.4 evaluation pipeline offline."""
    eval_cfg = eval_cfg or EvaluationConfig()
    features_cfg = features_cfg or FeaturesConfig()
    if training_cfg is None:
        training_cfg = TrainingConfig(
            stage1_target="min",
            stage2_targets=["pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm"],
            derived_targets={"pra": ["pts", "reb", "ast"], "pr": ["pts", "reb"], "pa": ["pts", "ast"], "ra": ["reb", "ast"]},
            target_objectives={"stl": "poisson", "blk": "poisson", "tov": "poisson", "pf": "poisson"},
            lightgbm={
                "objective": "regression_l1",
                "metric": "mae",
                "learning_rate": 0.03,
                "num_leaves": 31,
                "min_child_samples": 40,
                "subsample": 0.8,
                "subsample_freq": 1,
                "colsample_bytree": 0.8,
                "reg_alpha": 0.5,
                "reg_lambda": 1.0,
                "n_estimators": 800,
                "early_stopping_rounds": 50,
                "random_state": eval_cfg.random_state,
                "n_jobs": eval_cfg.n_jobs,
                "verbose": -1,
            },
        )
    else:
        lgb_params = dict(training_cfg.lightgbm)
        lgb_params["n_jobs"] = eval_cfg.n_jobs
        lgb_params["random_state"] = eval_cfg.random_state
        training_cfg = training_cfg.model_copy(update={"lightgbm": lgb_params})

    output_dir.mkdir(parents=True, exist_ok=True)
    tracemalloc.start()
    t_total_start = time.perf_counter()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    snapshot_sha = _sha256_file(snapshot_path)
    manifest_sha = _sha256_file(manifest_path)
    if manifest.get("source_sha256") and manifest["source_sha256"] != snapshot_sha:
        raise ValueError("Snapshot SHA-256 does not match cohort manifest source_sha256.")

    # 1. Feature generation (or reuse cached causal parquet)
    t_feat_start = time.perf_counter()
    if cached_features_path is not None and cached_features_path.exists():
        full_df = pd.read_parquet(cached_features_path)
        feature_reused = True
    else:
        with duckdb.connect(str(snapshot_path), read_only=True) as con:
            con.execute(f"SET threads TO {max(1, eval_cfg.n_jobs)}")
            full_df = training_frame(con, features_cfg)
        feature_reused = False
        if cached_features_path is not None:
            full_df.to_parquet(cached_features_path, index=False)
    t_feat_sec = time.perf_counter() - t_feat_start

    full_df = _attach_composites(full_df, "target_")
    full_df["game_date"] = pd.to_datetime(full_df["game_date"]).dt.normalize()
    full_df = full_df.assign(**model_matrix(full_df))
    stage1_cols = [c for c in BASE_FEATURE_COLUMNS if c in full_df.columns]

    # Build partition frames strictly matching frozen manifest (game_id, player_id)
    def _align_partition(part_name: str) -> pd.DataFrame:
        rows = pd.DataFrame(manifest["partitions"][part_name])
        rows["game_date"] = pd.to_datetime(rows["game_date"]).dt.normalize()
        merged = rows[["game_id", "player_id", "game_date", "cold_start"]].merge(
            full_df.drop(columns=["game_date"]),
            on=["game_id", "player_id"],
            how="left",
            validate="one_to_one",
        )
        return merged.sort_values(["game_date", "game_id", "player_id"]).reset_index(drop=True)

    train_part = _align_partition("train")
    dev_part = _align_partition("development")
    holdout_part = _align_partition("holdout")

    # Attach causal roles & OT game_type + compute historical baselines
    t_eval_prep_start = time.perf_counter()
    with duckdb.connect(str(snapshot_path), read_only=True) as con:
        con.execute(f"SET threads TO {max(1, eval_cfg.n_jobs)}")
        dev_roles = compute_causal_roles_and_game_types(con, dev_part)
        ho_roles = compute_causal_roles_and_game_types(con, holdout_part)
        dev_baselines = compute_causal_historical_baselines(con, dev_part, ALL_TARGETS)
        ho_baselines = compute_causal_historical_baselines(con, holdout_part, ALL_TARGETS)
        injury_obs_before_ho = int(
            con.execute(
                """
                SELECT COUNT(*) FROM injury_observations o
                JOIN injury_capture_availability a ON a.capture_id = o.capture_id
                WHERE a.available_at <= TIMESTAMPTZ '2026-12-02 05:00:00+00'
                """
            ).fetchone()[0]
        )
    dev_part = dev_part.merge(dev_roles, on=["game_id", "player_id"], how="left", validate="one_to_one")
    holdout_part = holdout_part.merge(ho_roles, on=["game_id", "player_id"], how="left", validate="one_to_one")
    t_prep_sec = time.perf_counter() - t_eval_prep_start

    # Injury & WOWY coverage diagnostics
    wowy_cols = [c for c in full_df.columns if c.startswith("wowy_")]
    miss_cols = [
        c for c in full_df.columns
        if c.startswith(("missing_", "opp_missing_"))
        or c in {"num_rotation_players_out", "star_teammate_out", "opp_star_out"}
    ]
    coverage_diagnostics = {
        "archived_injury_observations_available_before_holdout_end": injury_obs_before_ho,
        "dev_wowy_non_null_rows": int(dev_part[wowy_cols].notna().any(axis=1).sum()),
        "dev_absence_nonzero_rows": int((dev_part[miss_cols].fillna(0) != 0).any(axis=1).sum()),
        "holdout_wowy_non_null_rows": int(holdout_part[wowy_cols].notna().any(axis=1).sum()),
        "holdout_absence_nonzero_rows": int((holdout_part[miss_cols].fillna(0) != 0).any(axis=1).sum()),
    }

    # 2. Walk-forward training on Development (5 chronological folds with embargo)
    t_train_start = time.perf_counter()
    train_and_dev = pd.concat([train_part, dev_part], ignore_index=True)
    dev_dates = np.sort(dev_part["game_date"].unique())
    dev_blocks = [b for b in np.array_split(dev_dates, eval_cfg.n_dev_folds) if len(b) > 0]

    def _run_dev_walk_forward(embargo_days: int) -> tuple[pd.DataFrame, pd.DataFrame, pd.DataFrame, list[dict[str, Any]]]:
        ridge_oof = pd.DataFrame(np.nan, index=dev_part.index, columns=ALL_TARGETS, dtype="float64")
        lgbm_oof = pd.DataFrame(np.nan, index=dev_part.index, columns=ALL_TARGETS, dtype="float64")
        stage2_alloc_oof = pd.DataFrame(np.nan, index=dev_part.index, columns=ALL_TARGETS, dtype="float64")
        fold_logs: list[dict[str, Any]] = []

        for fold_idx, block in enumerate(dev_blocks, start=1):
            block_start = pd.Timestamp(block[0])
            block_end = pd.Timestamp(block[-1])
            # Exclude at least embargo_days calendar dates immediately preceding block_start
            max_train_date = block_start - timedelta(days=embargo_days + 1)
            fit_mask = (train_and_dev["game_date"] <= max_train_date) & (train_and_dev["games_played_prior"] >= 5)
            fit_df = train_and_dev.loc[fit_mask].copy()
            val_mask = dev_part["game_date"].isin(block)
            val_df = dev_part.loc[val_mask].copy()

            target_cols = [f"target_{s}" for s in ALL_TARGETS]
            fit_labels = fit_df[target_cols].rename(columns=dict(zip(target_cols, ALL_TARGETS, strict=True)))
            ridge_pred = ridge_baseline(fit_df, fit_labels, val_df)
            ridge_oof.loc[val_mask, list(ALL_TARGETS)] = ridge_pred[list(ALL_TARGETS)].to_numpy()

            lgbm_pred, fold_models, fold_iters = fit_and_predict_lgbm_v1(
                fit_df, val_df, training_cfg, stage1_cols, embargo_days=embargo_days
            )
            lgbm_oof.loc[val_mask, list(ALL_TARGETS)] = lgbm_pred[list(ALL_TARGETS)].to_numpy()

            # Compute budgeted minutes for this fold and test Stage 2 conditioned on budgeted minutes
            fold_abl = apply_rotation_ablations_to_predictions(val_df, lgbm_pred)
            s2_alloc_pred = predict_stage2_with_custom_minutes(
                fold_models, val_df, fold_abl["budget"]["min"], training_cfg, stage1_cols
            )
            stage2_alloc_oof.loc[val_mask, list(ALL_TARGETS)] = s2_alloc_pred[list(ALL_TARGETS)].to_numpy()

            fold_logs.append({
                "fold": fold_idx,
                "val_start": block_start.date().isoformat(),
                "val_end": block_end.date().isoformat(),
                "max_train_date": max_train_date.date().isoformat(),
                "n_train": len(fit_df),
                "n_val": len(val_df),
                "n_val_dates": len(block),
                "iterations": fold_iters,
            })
        return ridge_oof, lgbm_oof, stage2_alloc_oof, fold_logs

    dev_ridge, dev_lgbm, dev_s2_alloc, dev_fold_logs = _run_dev_walk_forward(eval_cfg.embargo_days)

    # Sensitivity check: +1 extra calendar day embargo on Development
    sens_ridge, sens_lgbm, _, sens_fold_logs = _run_dev_walk_forward(eval_cfg.embargo_days + 1)

    # 3. Freeze models at end of Development (respecting embargo) and evaluate Holdout
    dev_end_date = str(manifest["windows"]["development"][1])
    ho_fit_mask = (train_and_dev["game_date"] <= pd.Timestamp(dev_end_date)) & (
        train_and_dev["games_played_prior"] >= 5
    )
    ho_fit_df = train_and_dev.loc[ho_fit_mask].copy()
    target_cols = [f"target_{s}" for s in ALL_TARGETS]
    ho_fit_labels = ho_fit_df[target_cols].rename(columns=dict(zip(target_cols, ALL_TARGETS, strict=True)))

    ho_ridge = ridge_baseline(ho_fit_df, ho_fit_labels, holdout_part)
    ho_lgbm, frozen_models, frozen_iters = fit_and_predict_lgbm_v1(
        ho_fit_df, holdout_part, training_cfg, stage1_cols, embargo_days=eval_cfg.embargo_days
    )
    t_train_sec = time.perf_counter() - t_train_start

    # Save isolated candidate artifacts + hashes
    cand_dir = output_dir / "candidate_models"
    cand_dir.mkdir(parents=True, exist_ok=True)
    artifact_hashes: dict[str, str] = {}
    for target, model in frozen_models.items():
        p = cand_dir / f"{target}_model.joblib"
        joblib.dump(model, p)
        artifact_hashes[p.name] = _sha256_file(p)

    # 4. Five real ablations on Development and Holdout + Stage2-on-budget-min diagnostic
    t_eval_start = time.perf_counter()
    dev_ablations = apply_rotation_ablations_to_predictions(dev_part, dev_lgbm)
    ho_ablations = apply_rotation_ablations_to_predictions(holdout_part, ho_lgbm)
    ho_s2_alloc = predict_stage2_with_custom_minutes(
        frozen_models, holdout_part, ho_ablations["budget"]["min"], training_cfg, stage1_cols
    )

    dev_labels = dev_part[target_cols].rename(columns=dict(zip(target_cols, ALL_TARGETS, strict=True)))
    ho_labels = holdout_part[target_cols].rename(columns=dict(zip(target_cols, ALL_TARGETS, strict=True)))

    dev_all_forecasts = {**dev_baselines, "ridge": dev_ridge, "lgbm_v1": dev_lgbm}
    ho_all_forecasts = {**ho_baselines, "ridge": ho_ridge, "lgbm_v1": ho_lgbm}

    # Main cohort (>=5 prior games) vs Cold Start (<5)
    dev_main_mask = ~dev_part["cold_start"].to_numpy()
    dev_cold_mask = dev_part["cold_start"].to_numpy()
    ho_main_mask = ~holdout_part["cold_start"].to_numpy()
    ho_cold_mask = holdout_part["cold_start"].to_numpy()

    def _slice_forecasts(fmap: Mapping[str, pd.DataFrame], mask: np.ndarray) -> dict[str, pd.DataFrame]:
        return {k: v.loc[mask] for k, v in fmap.items()}

    dev_main_metrics = evaluate_paired_cohort(
        dev_part.loc[dev_main_mask],
        dev_labels.loc[dev_main_mask],
        _slice_forecasts(dev_all_forecasts, dev_main_mask),
        ALL_TARGETS,
        bootstrap_replicas=eval_cfg.bootstrap_replicas,
        bootstrap_seed=eval_cfg.bootstrap_seed,
    )
    dev_cold_metrics = evaluate_paired_cohort(
        dev_part.loc[dev_cold_mask],
        dev_labels.loc[dev_cold_mask],
        _slice_forecasts(dev_all_forecasts, dev_cold_mask),
        PRIMARY_TARGETS,
        with_bootstrap=False,
    )
    dev_fixed_baselines = {
        stat: dev_main_metrics[stat]["best_simple_baseline"] for stat in ALL_TARGETS
    }
    ho_main_metrics = evaluate_paired_cohort(
        holdout_part.loc[ho_main_mask],
        ho_labels.loc[ho_main_mask],
        _slice_forecasts(ho_all_forecasts, ho_main_mask),
        ALL_TARGETS,
        fixed_reference_by_stat=dev_fixed_baselines,
        bootstrap_replicas=eval_cfg.bootstrap_replicas,
        bootstrap_seed=eval_cfg.bootstrap_seed,
    )
    ho_cold_metrics = evaluate_paired_cohort(
        holdout_part.loc[ho_cold_mask],
        ho_labels.loc[ho_cold_mask],
        _slice_forecasts(ho_all_forecasts, ho_cold_mask),
        PRIMARY_TARGETS,
        with_bootstrap=False,
    )

    # Sensitivity (+1 extra embargo day) on Dev main
    sens_forecasts = {**dev_baselines, "ridge": sens_ridge, "lgbm_v1": sens_lgbm}
    dev_sensitivity_metrics = evaluate_paired_cohort(
        dev_part.loc[dev_main_mask],
        dev_labels.loc[dev_main_mask],
        _slice_forecasts(sens_forecasts, dev_main_mask),
        PRIMARY_TARGETS,
        with_bootstrap=False,
    )

    # Ablation metrics (reference = raw) on Dev main and Holdout main
    dev_ablation_metrics = evaluate_paired_cohort(
        dev_part.loc[dev_main_mask],
        dev_labels.loc[dev_main_mask],
        _slice_forecasts(
            {**dev_ablations, "stage2_on_budget_min": dev_s2_alloc}, dev_main_mask
        ),
        PRIMARY_TARGETS,
        reference_candidates=("raw",),
        bootstrap_replicas=eval_cfg.bootstrap_replicas,
        bootstrap_seed=eval_cfg.bootstrap_seed,
    )
    ho_ablation_metrics = evaluate_paired_cohort(
        holdout_part.loc[ho_main_mask],
        ho_labels.loc[ho_main_mask],
        _slice_forecasts(
            {**ho_ablations, "stage2_on_budget_min": ho_s2_alloc}, ho_main_mask
        ),
        PRIMARY_TARGETS,
        reference_candidates=("raw",),
        bootstrap_replicas=eval_cfg.bootstrap_replicas,
        bootstrap_seed=eval_cfg.bootstrap_seed,
    )

    # Role-specific ablation evaluation (to specifically test returning/transfer/cold_start multipliers)
    role_ablation_metrics: dict[str, Any] = {}
    for role_name in ("established", "returning", "transfer", "cold_start"):
        rmask = (dev_part["role"] == role_name).to_numpy()
        if int(rmask.sum()) >= 10:
            role_ablation_metrics[role_name] = evaluate_paired_cohort(
                dev_part.loc[rmask],
                dev_labels.loc[rmask],
                _slice_forecasts(dev_ablations, rmask),
                ("min", "pts", "reb", "ast", "pra"),
                reference_candidates=("raw",),
                with_bootstrap=False,
            )

    # Subgroup metrics on Development (all rows for role/cold_start, main for home/b2b)
    def _subgroup_eval(part: pd.DataFrame, lbls: pd.DataFrame, fmaps: Mapping[str, pd.DataFrame]) -> dict[str, Any]:
        sub_out: dict[str, Any] = {}
        slices = {
            "role_established": (part["role"] == "established").to_numpy(),
            "role_returning": (part["role"] == "returning").to_numpy(),
            "role_transfer": (part["role"] == "transfer").to_numpy(),
            "role_cold_start": (part["role"] == "cold_start").to_numpy(),
            "home": ((~part["cold_start"]) & (part["is_home"] == 1)).to_numpy(),
            "away": ((~part["cold_start"]) & (part["is_home"] == 0)).to_numpy(),
            "b2b": ((~part["cold_start"]) & (part["is_back_to_back"] == 1)).to_numpy(),
            "rested": ((~part["cold_start"]) & (part["is_back_to_back"] == 0)).to_numpy(),
            "game_REG": ((~part["cold_start"]) & (part["game_type"] == "REG")).to_numpy(),
            "game_OT": ((~part["cold_start"]) & (part["game_type"] == "OT")).to_numpy(),
        }
        for sname, smask in slices.items():
            if int(smask.sum()) < 15:
                sub_out[sname] = {"n_rows": int(smask.sum()), "status": "insufficient_sample"}
                continue
            sub_out[sname] = evaluate_paired_cohort(
                part.loc[smask],
                lbls.loc[smask],
                _slice_forecasts(fmaps, smask),
                ("min", "pts", "reb", "ast", "pra"),
                with_bootstrap=False,
            )
        return sub_out

    dev_subgroups = _subgroup_eval(dev_part, dev_labels, dev_all_forecasts)
    ho_subgroups = _subgroup_eval(holdout_part, ho_labels, ho_all_forecasts)

    # Minutes diagnostics
    dev_min_diag = minutes_diagnostics(
        dev_part.loc[dev_main_mask],
        dev_labels.loc[dev_main_mask],
        dev_lgbm.loc[dev_main_mask],
        dev_ablations["budget"].loc[dev_main_mask],
        dev_baselines["ewma"].loc[dev_main_mask],
        dev_s2_alloc.loc[dev_main_mask],
    )
    ho_min_diag = minutes_diagnostics(
        holdout_part.loc[ho_main_mask],
        ho_labels.loc[ho_main_mask],
        ho_lgbm.loc[ho_main_mask],
        ho_ablations["budget"].loc[ho_main_mask],
        ho_baselines["ewma"].loc[ho_main_mask],
        ho_s2_alloc.loc[ho_main_mask],
    )

    # Legacy descriptive reference (strictly separate, non-OOS)
    legacy_reference = None
    if legacy_models_dir is not None and (legacy_models_dir / "metadata.json").exists():
        leg_dev_preds, leg_meta = predict_legacy_descriptive(legacy_models_dir, dev_part)
        leg_ho_preds, _ = predict_legacy_descriptive(legacy_models_dir, holdout_part)
        legacy_reference = {
            "metadata": leg_meta,
            "development_main_descriptive": evaluate_paired_cohort(
                dev_part.loc[dev_main_mask],
                dev_labels.loc[dev_main_mask],
                {"legacy_non_oos": leg_dev_preds.loc[dev_main_mask]},
                PRIMARY_TARGETS,
                reference_candidates=(),
                with_bootstrap=False,
            ),
            "holdout_main_descriptive": evaluate_paired_cohort(
                holdout_part.loc[ho_main_mask],
                ho_labels.loc[ho_main_mask],
                {"legacy_non_oos": leg_ho_preds.loc[ho_main_mask]},
                PRIMARY_TARGETS,
                reference_candidates=(),
                with_bootstrap=False,
            ),
        }

    # Candidate selection (exclusively on Development main cohort!)
    candidate_selection = select_candidates_on_development(dev_main_metrics)
    t_eval_sec = time.perf_counter() - t_eval_start

    _, peak_tracemalloc_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    total_sec = time.perf_counter() - t_total_start

    # Save candidate metadata
    cand_meta = {
        "created_at_utc": datetime.now(UTC).isoformat(),
        "feature_contract": FEATURE_CONTRACT,
        "features_config_sha256": config_fingerprint(features_cfg),
        "stage1_features": stage1_cols,
        "stage2_features": [*stage1_cols, "pred_min"],
        "stage1_target": training_cfg.stage1_target,
        "stage2_targets": training_cfg.stage2_targets,
        "residual_anchors": {t: col for t, col in RESIDUAL_ANCHORS.items() if t in training_cfg.stage2_targets},
        "derived_targets": training_cfg.derived_targets,
        "train_max_date": dev_end_date,
        "train_rows": len(ho_fit_df),
        "selected_iterations": frozen_iters,
        "snapshot_sha256": snapshot_sha,
        "cohort_manifest_sha256": manifest_sha,
        "code_sha": _git_sha(repo_root) if repo_root else None,
        "artifact_sha256": artifact_hashes,
    }
    cand_meta_path = cand_dir / "metadata.json"
    cand_meta_path.write_text(json.dumps(cand_meta, indent=2), encoding="utf-8")
    artifact_hashes["metadata.json"] = _sha256_file(cand_meta_path)

    report = {
        "provenance": {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "code_sha": _git_sha(repo_root) if repo_root else None,
            "snapshot_sha256": snapshot_sha,
            "snapshot_size_bytes": snapshot_path.stat().st_size,
            "cohort_manifest_sha256": manifest_sha,
            "plan": manifest.get("plan"),
            "windows": manifest.get("windows"),
            "feature_contract": FEATURE_CONTRACT,
            "features_config_sha256": config_fingerprint(features_cfg),
            "seeds": {
                "lightgbm_random_state": eval_cfg.random_state,
                "bootstrap_seed": eval_cfg.bootstrap_seed,
                "bootstrap_replicas": eval_cfg.bootstrap_replicas,
            },
            "eval_config": {
                "n_dev_folds": eval_cfg.n_dev_folds,
                "embargo_days": eval_cfg.embargo_days,
                "n_jobs": eval_cfg.n_jobs,
            },
            "candidate_artifact_sha256": artifact_hashes,
        },
        "resources": {
            "feature_generation_sec": round(t_feat_sec, 2),
            "feature_reused_from_cache": feature_reused,
            "baseline_and_role_prep_sec": round(t_prep_sec, 2),
            "training_sec": round(t_train_sec, 2),
            "evaluation_and_bootstrap_sec": round(t_eval_sec, 2),
            "total_sec": round(total_sec, 2),
            "peak_python_tracemalloc_mb": round(peak_tracemalloc_bytes / (1024 * 1024), 2),
            "peak_process_rss_mb": _process_rss_mb(),
        },
        "coverage_diagnostics": coverage_diagnostics,
        "dev_fold_logs": dev_fold_logs,
        "sensitivity_fold_logs": sens_fold_logs,
        "frozen_holdout_fit": {
            "max_train_date": dev_end_date,
            "n_train": len(ho_fit_df),
            "iterations": frozen_iters,
        },
        "development_main": dev_main_metrics,
        "development_cold_start": dev_cold_metrics,
        "development_sensitivity_embargo_plus_1": dev_sensitivity_metrics,
        "holdout_main": ho_main_metrics,
        "holdout_cold_start": ho_cold_metrics,
        "ablations_universe_provenance": {
            "raw_inputs": "strictly_pregame_nba_pregame_v1_no_ex_post_info",
            "budget_universe": "ex_post_played_cohort_min_gt_0",
            "caveat": "Budget improvement is an upper bound conditioned on ex-post played roster; not pregame roster.",
        },
        "ablations_development_main": dev_ablation_metrics,
        "ablations_holdout_main": ho_ablation_metrics,
        "ablations_by_role_development": role_ablation_metrics,
        "subgroups_development": dev_subgroups,
        "subgroups_holdout": ho_subgroups,
        "minutes_diagnostics_development": dev_min_diag,
        "minutes_diagnostics_holdout": ho_min_diag,
        "legacy_descriptive_reference": legacy_reference,
        "candidate_selection_from_development": candidate_selection,
    }

    summary_path = output_dir / "phase14_results.json"
    summary_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report
