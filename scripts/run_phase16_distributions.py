"""Run offline Phase 1.6 predictive distribution experiments on the frozen snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
import time
import tracemalloc
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd
import scipy
import sklearn

from nba_stats.config import (
    FeaturesConfig,
    TrainingConfig,
    load_features_config,
    load_training_config,
)
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS
from nba_stats.features.unified import (
    FEATURE_CONTRACT,
    config_fingerprint,
    model_matrix,
    training_frame,
)
from nba_stats.ml.distributions import (
    COMPOSITES,
    DISTRIBUTION_CONTRACT,
    QUANTILE_LEVELS,
    DiscreteCountModel,
    EmpiricalResidualModel,
    HeteroscedasticResidualModel,
    JointCompositeResidualModel,
    evaluate_distribution_predictions,
)
from nba_stats.ml.phase14_evaluation import (
    _fit_before_block_embargoed,
    _generate_causal_oof_minutes_embargoed,
    compute_causal_roles_and_game_types,
    fit_and_predict_lgbm_v1,
)

COUNT_STATS = ("stl", "blk", "tov", "fg3m", "reb", "ast")
QUANTILE_STATS = ("min", "pts", "reb", "ast", "fg3m")
EVAL_BASE_STATS = ("min", "pts", "reb", "ast", "stl", "blk", "tov", "fg3m")
DEFAULT_SYNTHETIC_LINES: dict[str, float] = {
    "min": 20.5,
    "pts": 10.5,
    "reb": 3.5,
    "ast": 2.5,
    "stl": 0.5,
    "blk": 0.5,
    "tov": 1.5,
    "fg3m": 1.5,
}


def _fit_quantile_lgbm(
    train_df: pd.DataFrame,
    eval_df: pd.DataFrame,
    features: list[str],
    target_col: str,
    *,
    embargo_days: int = 1,
    n_jobs: int = 4,
    random_state: int = 42,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Fit causal LightGBM quantile regressors for all 9 QUANTILE_LEVELS and return (preds, models)."""
    known = train_df[target_col].notna()
    hist = train_df.loc[known]
    dates = sorted(hist["game_date"].unique())
    first_val = pd.Timestamp(dates[max(1, int(len(dates) * 0.8))])
    max_fit = first_val - timedelta(days=embargo_days + 1)
    fit_mask = hist["game_date"] <= max_fit
    val_mask = hist["game_date"] >= first_val

    q_preds = np.zeros((len(eval_df), len(QUANTILE_LEVELS)), dtype="float64")
    q_models: dict[str, Any] = {}
    upper = 48.0 if target_col == "target_min" else None

    for j, alpha in enumerate(QUANTILE_LEVELS):
        params = {
            "objective": "quantile",
            "alpha": float(alpha),
            "metric": "quantile",
            "learning_rate": 0.05,
            "num_leaves": 31,
            "min_child_samples": 50,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.8,
            "reg_alpha": 0.5,
            "reg_lambda": 1.0,
            "n_estimators": 300,
            "random_state": random_state,
            "n_jobs": n_jobs,
            "verbose": -1,
        }
        iters = params["n_estimators"]
        if fit_mask.any() and val_mask.any():
            tuner = lgb.LGBMRegressor(**params)
            tuner.fit(
                hist.loc[fit_mask, features],
                hist.loc[fit_mask, target_col],
                eval_X=hist.loc[val_mask, features],
                eval_y=hist.loc[val_mask, target_col],
                callbacks=[lgb.early_stopping(35, verbose=False)],
            )
            iters = int(tuner.best_iteration_ or iters)
        model = lgb.LGBMRegressor(**{**params, "n_estimators": iters})
        model.fit(hist[features], hist[target_col])
        q_preds[:, j] = np.clip(model.predict(eval_df[features]), 0.0, upper)
        q_models[f"q{alpha:.3f}"] = model

    return np.maximum.accumulate(q_preds, axis=1), q_models


def _attach_fg3m_target_and_ewma(con: duckdb.DuckDBPyConnection, df: pd.DataFrame) -> pd.DataFrame:
    """Attach causal fg3m target and strictly prior-date fg3m_ewma_10 (excluding entire target date)."""
    fg3_rows = con.execute(
        """
        SELECT game_id, player_id, game_date, fg3m AS target_fg3m
        FROM player_game_logs
        WHERE season_type = 'Regular Season' AND min > 0
        ORDER BY player_id, game_date, game_id
        """
    ).fetchdf()
    fg3_rows["game_date"] = pd.to_datetime(fg3_rows["game_date"]).dt.normalize()
    ewma_vals = np.full(len(fg3_rows), np.nan, dtype="float64")
    for _pid, grp in fg3_rows.groupby("player_id", sort=False):
        dates_arr = grp["game_date"].to_numpy()
        ewm_series = grp["target_fg3m"].ewm(span=10, adjust=False, min_periods=1).mean().to_numpy()
        idxs = grp.index.to_numpy()
        for row_i, gdate in zip(idxs, dates_arr, strict=True):
            prior_pos = int(np.searchsorted(dates_arr, gdate, side="left"))
            if prior_pos > 0:
                ewma_vals[row_i] = float(ewm_series[prior_pos - 1])
    fg3_rows["fg3m_ewma_10"] = ewma_vals
    return df.merge(
        fg3_rows[["game_id", "player_id", "target_fg3m", "fg3m_ewma_10"]],
        on=["game_id", "player_id"],
        how="left",
        validate="one_to_one",
    )


def _fit_and_predict_fg3m(
    train_df: pd.DataFrame,
    eval_df: pd.DataFrame,
    stage2_cols: list[str],
    *,
    embargo_days: int = 1,
    n_jobs: int = 4,
) -> tuple[np.ndarray, int, Any]:
    """Fit causal Poisson LightGBM for 3PM (fg3m) on causal OOF pred_min + stage2 features + fg3m_ewma_10."""
    cols = [*stage2_cols, "fg3m_ewma_10"]
    params = {
        "objective": "poisson",
        "metric": "mae",
        "learning_rate": 0.03,
        "num_leaves": 31,
        "min_child_samples": 40,
        "subsample": 0.8,
        "subsample_freq": 1,
        "colsample_bytree": 0.8,
        "reg_alpha": 0.5,
        "reg_lambda": 1.0,
        "n_estimators": 500,
        "early_stopping_rounds": 40,
        "random_state": 42,
        "n_jobs": n_jobs,
        "verbose": -1,
    }
    model, iters = _fit_before_block_embargoed(
        train_df, cols, train_df["target_fg3m"], params, embargo_days=embargo_days
    )
    preds = np.clip(model.predict(eval_df[cols]), 0.0, None)
    return preds.astype("float64"), iters, model


def _threshold_lines_for_stat(df: pd.DataFrame, stat: str) -> np.ndarray:
    """Construct strictly pregame synthetic half-point lines using predefined constant fallback (zero block stats)."""
    ewma_col = f"{stat}_ewma_10"
    fallback = DEFAULT_SYNTHETIC_LINES.get(stat, 1.5)
    if ewma_col in df.columns:
        base = df[ewma_col].fillna(fallback).to_numpy(dtype="float64")
    else:
        base = np.full(len(df), fallback, dtype="float64")
    return np.floor(np.clip(base, 0.0, None)) + 0.5


def run_phase16_evaluation(
    snapshot_path: Path,
    manifest_path: Path,
    output_dir: Path,
    *,
    cached_features_path: Path | None = None,
    n_jobs: int = 4,
    features_cfg: FeaturesConfig | None = None,
    training_cfg: TrainingConfig | None = None,
) -> dict[str, Any]:
    """Run causal Phase 1.6 predictive distribution comparison on frozen real data."""
    features_cfg = features_cfg or load_features_config()
    training_cfg = training_cfg or load_training_config()
    lgb_params = {**training_cfg.lightgbm, "n_jobs": n_jobs, "random_state": 42}
    training_cfg = training_cfg.model_copy(update={"lightgbm": lgb_params})

    output_dir.mkdir(parents=True, exist_ok=True)
    tracemalloc.start()
    t0 = time.perf_counter()

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    with snapshot_path.open("rb") as fh:
        snap_sha = hashlib.file_digest(fh, "sha256").hexdigest()
    with manifest_path.open("rb") as fh:
        manifest_sha = hashlib.file_digest(fh, "sha256").hexdigest()
    if manifest.get("source_sha256") and manifest["source_sha256"] != snap_sha:
        raise ValueError("Snapshot SHA-256 mismatch.")

    expected_cfg_sha = config_fingerprint(features_cfg)
    if cached_features_path and cached_features_path.exists():
        full_df = pd.read_parquet(cached_features_path)
        contracts = full_df["feature_contract"].drop_duplicates().tolist() if "feature_contract" in full_df else []
        cfg_shas = full_df["features_config_sha256"].drop_duplicates().tolist() if "features_config_sha256" in full_df else []
        if contracts != [FEATURE_CONTRACT] or cfg_shas != [expected_cfg_sha]:
            raise ValueError("Cached features Parquet contract/config SHA-256 mismatch.")
    else:
        with duckdb.connect(str(snapshot_path), read_only=True) as con:
            con.execute(f"SET threads TO {max(1, n_jobs)}")
            full_df = training_frame(con, features_cfg)
        if cached_features_path:
            full_df.to_parquet(cached_features_path, index=False)

    with duckdb.connect(str(snapshot_path), read_only=True) as con:
        con.execute(f"SET threads TO {max(1, n_jobs)}")
        full_df = _attach_fg3m_target_and_ewma(con, full_df)
    full_df["target_ra"] = full_df["target_reb"] + full_df["target_ast"]
    full_df["game_date"] = pd.to_datetime(full_df["game_date"]).dt.normalize()
    full_df = full_df.assign(**model_matrix(full_df))
    stage1_cols = [c for c in BASE_FEATURE_COLUMNS if c in full_df.columns]
    stage2_cols = [*stage1_cols, "pred_min"]

    def _align(part_name: str) -> pd.DataFrame:
        rows = pd.DataFrame(manifest["partitions"][part_name])
        rows["game_date"] = pd.to_datetime(rows["game_date"]).dt.normalize()
        merged = rows[["game_id", "player_id", "game_date", "cold_start"]].merge(
            full_df.drop(columns=["game_date"]),
            on=["game_id", "player_id"],
            how="left",
            validate="one_to_one",
        )
        return merged.sort_values(["game_date", "game_id", "player_id"]).reset_index(drop=True)

    train_part = _align("train")
    dev_part = _align("development")
    ho_part = _align("holdout")

    with duckdb.connect(str(snapshot_path), read_only=True) as con:
        con.execute(f"SET threads TO {max(1, n_jobs)}")
        train_roles = compute_causal_roles_and_game_types(con, train_part)
        dev_roles = compute_causal_roles_and_game_types(con, dev_part)
        ho_roles = compute_causal_roles_and_game_types(con, ho_part)

    train_part = train_part.merge(train_roles, on=["game_id", "player_id"], how="left", validate="one_to_one")
    dev_part = dev_part.merge(dev_roles, on=["game_id", "player_id"], how="left", validate="one_to_one")
    ho_part = ho_part.merge(ho_roles, on=["game_id", "player_id"], how="left", validate="one_to_one")

    # 1. Split train into base_fit (~70% dates) and cal_oof (~30% dates) with 1-day embargo
    train_elig = train_part.loc[~train_part["cold_start"]].reset_index(drop=True)
    train_dates = sorted(train_elig["game_date"].unique())
    split_date = pd.Timestamp(train_dates[int(len(train_dates) * 0.70)])
    base_fit = train_elig.loc[train_elig["game_date"] <= split_date - timedelta(days=2)].reset_index(drop=True)
    cal_oof = train_elig.loc[train_elig["game_date"] >= split_date].reset_index(drop=True)

    # Fit causal point models (with embargo_days=1 internal/OOF!) on base_fit -> predict on cal_oof
    cal_preds, _, _ = fit_and_predict_lgbm_v1(base_fit, cal_oof, training_cfg, stage1_cols, embargo_days=1)
    base_fit_oof_min = _generate_causal_oof_minutes_embargoed(
        base_fit, stage1_cols, training_cfg.lightgbm, embargo_days=1
    )
    base_fit_s2 = base_fit.assign(pred_min=base_fit_oof_min).loc[lambda d: d["pred_min"].notna()].copy()
    cal_oof_s2 = cal_oof.assign(pred_min=cal_preds["min"].to_numpy()).copy()
    cal_preds["fg3m"], _, _ = _fit_and_predict_fg3m(base_fit_s2, cal_oof_s2, stage2_cols, embargo_days=1, n_jobs=n_jobs)

    # Fit causal point models on full train_elig -> predict on dev_part (main)
    dev_main = dev_part.loc[~dev_part["cold_start"]].reset_index(drop=True)
    dev_preds, _, dev_iters = fit_and_predict_lgbm_v1(train_elig, dev_main, training_cfg, stage1_cols, embargo_days=1)
    train_elig_oof_min = _generate_causal_oof_minutes_embargoed(
        train_elig, stage1_cols, training_cfg.lightgbm, embargo_days=1
    )
    train_elig_s2 = train_elig.assign(pred_min=train_elig_oof_min).loc[lambda d: d["pred_min"].notna()].copy()
    dev_main_s2 = dev_main.assign(pred_min=dev_preds["min"].to_numpy()).copy()
    dev_preds["fg3m"], dev_fg3_iter, _ = _fit_and_predict_fg3m(
        train_elig_s2, dev_main_s2, stage2_cols, embargo_days=1, n_jobs=n_jobs
    )

    # Fit causal point models on train_elig + dev_main (<= 2026-11-23, embargo 2026-11-24) -> predict on ho_main
    ho_main = ho_part.loc[~ho_part["cold_start"]].reset_index(drop=True)
    train_dev_elig = pd.concat([train_elig, dev_main], ignore_index=True)
    ho_preds, ho_point_models, ho_iters = fit_and_predict_lgbm_v1(
        train_dev_elig, ho_main, training_cfg, stage1_cols, embargo_days=1
    )
    train_dev_oof_min = _generate_causal_oof_minutes_embargoed(
        train_dev_elig, stage1_cols, training_cfg.lightgbm, embargo_days=1
    )
    train_dev_s2 = train_dev_elig.assign(pred_min=train_dev_oof_min).loc[lambda d: d["pred_min"].notna()].copy()
    ho_main_s2 = ho_main.assign(pred_min=ho_preds["min"].to_numpy()).copy()
    ho_preds["fg3m"], ho_fg3_iter, ho_fg3_model = _fit_and_predict_fg3m(
        train_dev_s2, ho_main_s2, stage2_cols, embargo_days=1, n_jobs=n_jobs
    )

    # 2. Evaluate all candidate distribution families on Development (using cal_oof strictly!)
    # and on Holdout (using cal_oof + dev_main OOF strictly!)
    def _evaluate_partition(
        cal_df: pd.DataFrame,
        cal_p: pd.DataFrame,
        eval_df: pd.DataFrame,
        eval_p: pd.DataFrame,
        fit_q_df: pd.DataFrame,
    ) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        stat_results: dict[str, Any] = {}
        fitted_models: dict[str, Any] = {}
        eval_roles = eval_df["role"].tolist()
        cal_roles = cal_df["role"].tolist()
        eval_pmin = eval_p["min"].to_numpy(dtype="float64")
        cal_pmin = cal_p["min"].to_numpy(dtype="float64")

        # Keep marginal quantile matrices for naive sum_of_quantiles ablation
        marginal_q_het: dict[str, np.ndarray] = {}

        for stat in EVAL_BASE_STATS:
            y_cal = cal_df[f"target_{stat}"].to_numpy(dtype="float64")
            p_cal = cal_p[stat].to_numpy(dtype="float64")
            y_ev = eval_df[f"target_{stat}"].to_numpy(dtype="float64")
            p_ev = eval_p[stat].to_numpy(dtype="float64")
            lines = _threshold_lines_for_stat(eval_df, stat)

            families_out: dict[str, Any] = {}

            # 1) Empirical OOF residuals
            emp = EmpiricalResidualModel.fit(y_cal, p_cal, stat)
            q_emp = emp.predict_quantiles(p_ev)
            families_out["empirical_oof"] = evaluate_distribution_predictions(
                y_ev, q_emp, stat=stat, mean_pred=p_ev, threshold_lines=lines
            )

            # 2) Heteroscedastic OOF residuals (minutes + role dispersion)
            het = HeteroscedasticResidualModel.fit(y_cal, p_cal, cal_pmin, cal_roles, stat)
            q_het = het.predict_quantiles(p_ev, eval_pmin, eval_roles)
            marginal_q_het[stat] = q_het
            families_out["heteroscedastic_oof"] = evaluate_distribution_predictions(
                y_ev, q_het, stat=stat, mean_pred=p_ev, threshold_lines=lines
            )
            families_out["heteroscedastic_oof"]["role_multipliers"] = {
                k: round(v, 3) for k, v in het.role_multipliers.items()
            }
            fitted_models[f"{stat}_heteroscedastic"] = het

            # 3) Quantile LightGBM (using causal OOF pred_min in training — zero training-serving skew!)
            if stat in QUANTILE_STATS:
                q_feats = stage1_cols if stat == "min" else (
                    [*stage2_cols, "fg3m_ewma_10"] if stat == "fg3m" else stage2_cols
                )
                fit_src = fit_q_df if stat == "min" else fit_q_df.loc[fit_q_df["pred_min"].notna()]
                ev_src = eval_df.assign(pred_min=eval_pmin).copy() if stat != "min" else eval_df
                q_lgb, q_models = _fit_quantile_lgbm(
                    fit_src, ev_src, q_feats, f"target_{stat}", embargo_days=1, n_jobs=n_jobs
                )
                families_out["quantile_lgbm"] = evaluate_distribution_predictions(
                    y_ev, q_lgb, stat=stat, mean_pred=p_ev, threshold_lines=lines
                )
                fitted_models[f"{stat}_quantile_lgbm"] = q_models

            # 4) Discrete count families (Poisson, Negative Binomial, ZINB)
            if stat in COUNT_STATS:
                for cfam in ("count_poisson", "count_negbin", "count_zinb"):
                    cmod = DiscreteCountModel.fit(y_cal, p_cal, stat, cfam)
                    q_cnt, pmfs = cmod.predict_quantiles_and_pmfs(p_ev)
                    res = evaluate_distribution_predictions(
                        y_ev, q_cnt, stat=stat, mean_pred=p_ev, pmfs=pmfs, threshold_lines=lines
                    )
                    res["dispersion_alpha"] = round(cmod.alpha, 4)
                    res["zero_inflation_pi0"] = round(cmod.zero_inflation, 4)
                    families_out[cfam] = res
                    fitted_models[f"{stat}_{cfam}"] = cmod

            stat_results[stat] = families_out

        # Composites: joint multivariate vs independent vs naive sum of marginal quantiles
        joint_mod = JointCompositeResidualModel.fit(
            cal_df["target_pts"].to_numpy(dtype="float64"),
            cal_p["pts"].to_numpy(dtype="float64"),
            cal_df["target_reb"].to_numpy(dtype="float64"),
            cal_p["reb"].to_numpy(dtype="float64"),
            cal_df["target_ast"].to_numpy(dtype="float64"),
            cal_p["ast"].to_numpy(dtype="float64"),
            cal_pmin,
            cal_roles,
        )
        fitted_models["joint_composites"] = joint_mod
        q_joint_het = joint_mod.predict_composite_quantiles(
            eval_p["pts"].to_numpy(dtype="float64"),
            eval_p["reb"].to_numpy(dtype="float64"),
            eval_p["ast"].to_numpy(dtype="float64"),
            eval_pmin,
            eval_roles,
            heteroscedastic=True,
            independent_ablation=False,
        )
        q_indep_het = joint_mod.predict_composite_quantiles(
            eval_p["pts"].to_numpy(dtype="float64"),
            eval_p["reb"].to_numpy(dtype="float64"),
            eval_p["ast"].to_numpy(dtype="float64"),
            eval_pmin,
            eval_roles,
            heteroscedastic=True,
            independent_ablation=True,
        )

        comp_results: dict[str, Any] = {}
        for comp, parts in COMPOSITES.items():
            y_ev = eval_df[f"target_{comp}"].to_numpy(dtype="float64")
            p_ev = sum(eval_p[p].to_numpy(dtype="float64") for p in parts)
            lines = np.floor(np.clip(p_ev, 0.0, None)) + 0.5
            q_naive_sum = sum(marginal_q_het[p] for p in parts)
            comp_results[comp] = {
                "joint_heteroscedastic_oof": evaluate_distribution_predictions(
                    y_ev, q_joint_het[comp], stat=comp, mean_pred=p_ev, threshold_lines=lines
                ),
                "independent_marginals_ablation": evaluate_distribution_predictions(
                    y_ev, q_indep_het[comp], stat=comp, mean_pred=p_ev, threshold_lines=lines
                ),
                "naive_sum_of_quantiles_anti_pattern": evaluate_distribution_predictions(
                    y_ev, q_naive_sum, stat=comp, mean_pred=p_ev, threshold_lines=lines
                ),
            }

        # Subgroup breakdown by role and REG vs OT for PTS and MIN using heteroscedastic_oof
        subgroups: dict[str, Any] = {}
        for sname, smask in (
            ("role_established", (eval_df["role"] == "established").to_numpy()),
            ("role_returning", (eval_df["role"] == "returning").to_numpy()),
            ("role_transfer", (eval_df["role"] == "transfer").to_numpy()),
            ("game_REG", (eval_df["game_type"] == "REG").to_numpy()),
            ("game_OT", (eval_df["game_type"] == "OT").to_numpy()),
        ):
            if int(smask.sum()) < 20:
                subgroups[sname] = {"n": int(smask.sum()), "status": "insufficient_sample"}
                continue
            subgroups[sname] = {
                stat: evaluate_distribution_predictions(
                    eval_df.loc[smask, f"target_{stat}"].to_numpy(dtype="float64"),
                    marginal_q_het[stat][smask],
                    stat=stat,
                    mean_pred=eval_p.loc[smask, stat].to_numpy(dtype="float64"),
                )
                for stat in ("min", "pts", "reb", "ast")
            }

        return stat_results, comp_results, subgroups, fitted_models

    dev_stats, dev_comps, dev_subgroups, _ = _evaluate_partition(
        cal_oof, cal_preds, dev_main, dev_preds, train_elig_s2
    )

    # Select best family per stat EXCLUSIVELY on Development (CRPS primary, Pinball tie-break;
    # exclude naive_sum_of_quantiles_anti_pattern from selectable families)
    family_selection: dict[str, dict[str, Any]] = {}
    for stat, fams in {**dev_stats, **dev_comps}.items():
        ranked = sorted(
            [
                (fname, fblk["crps"], fblk["mean_pinball_loss"])
                for fname, fblk in fams.items()
                if fblk.get("n", 0) > 0
                and fblk.get("crps") is not None
                and fname != "naive_sum_of_quantiles_anti_pattern"
            ],
            key=lambda x: (x[1], x[2]),
        )
        winner = ranked[0]
        family_selection[stat] = {
            "selected_family": winner[0],
            "dev_crps": winner[1],
            "dev_mean_pinball": winner[2],
            "ranking": [{"family": r[0], "crps": r[1], "pinball": r[2]} for r in ranked],
        }

    # Retrospective Holdout benchmark (using cal_oof + dev_main OOF as residual pool)
    cal_ho_df = pd.concat([cal_oof, dev_main], ignore_index=True)
    cal_ho_p = pd.concat([cal_preds, dev_preds], ignore_index=True)
    ho_stats, ho_comps, ho_subgroups, ho_fitted = _evaluate_partition(
        cal_ho_df, cal_ho_p, ho_main, ho_preds, train_dev_s2
    )

    # Save complete reproducible bundle (point + fg3m + quantile + count + joint models + deps) outside Git
    dist_artifact_path = output_dir / "phase16_distribution_bundle_v2.joblib"
    bundle_payload = {
        "distribution_contract": DISTRIBUTION_CONTRACT,
        "feature_contract": FEATURE_CONTRACT,
        "features_config_sha256": expected_cfg_sha,
        "snapshot_sha256": snap_sha,
        "cohort_manifest_sha256": manifest_sha,
        "family_selection": family_selection,
        "point_models": ho_point_models,
        "fg3m_model": ho_fg3_model,
        "distribution_models": ho_fitted,
        "dependency_versions": {
            "python": sys.version.split()[0],
            "lightgbm": lgb.__version__,
            "duckdb": duckdb.__version__,
            "pandas": pd.__version__,
            "numpy": np.__version__,
            "scipy": scipy.__version__,
            "scikit-learn": sklearn.__version__,
            "joblib": joblib.__version__,
        },
    }
    joblib.dump(bundle_payload, dist_artifact_path)
    with dist_artifact_path.open("rb") as fh:
        dist_sha = hashlib.file_digest(fh, "sha256").hexdigest()

    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    elapsed = time.perf_counter() - t0

    report = {
        "provenance": {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "distribution_contract": DISTRIBUTION_CONTRACT,
            "feature_contract": FEATURE_CONTRACT,
            "features_config_sha256": config_fingerprint(features_cfg),
            "snapshot_sha256": snap_sha,
            "embargo_policy": "d9affcb_internal_and_outer_embargo_days_1",
            "note_candidate_preservation": (
                "lgbm-v1-phase14-20261123 (HF 50fffc83) was NOT modified. "
                "This offline experiment uses the post-d9affcb embargoed training algorithm."
            ),
            "holdout_benchmark_note": "Known retrospective benchmark (not a new independent test set).",
            "artifact_sha256": {dist_artifact_path.name: dist_sha},
            "dev_iterations": {**dev_iters, "fg3m": dev_fg3_iter},
            "holdout_iterations": {**ho_iters, "fg3m": ho_fg3_iter},
        },
        "resources": {
            "total_sec": round(elapsed, 2),
            "peak_python_tracemalloc_mb": round(peak_bytes / (1024 * 1024), 2),
            "n_jobs": n_jobs,
            "cal_oof_rows": len(cal_oof),
            "dev_main_rows": len(dev_main),
            "holdout_main_rows": len(ho_main),
        },
        "family_selection_from_development": family_selection,
        "development_stats": dev_stats,
        "development_composites": dev_comps,
        "development_subgroups": dev_subgroups,
        "holdout_stats_retrospective": ho_stats,
        "holdout_composites_retrospective": ho_comps,
        "holdout_subgroups_retrospective": ho_subgroups,
    }

    res_path = output_dir / "phase16_results.json"
    res_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("output_dir", type=Path)
    parser.add_argument("--cached-features", type=Path, default=None)
    parser.add_argument("--n-jobs", type=int, default=4)
    args = parser.parse_args()

    repo = Path(__file__).resolve().parents[1]
    out_resolved = args.output_dir.resolve()
    if out_resolved.is_relative_to(repo):
        parser.error("Output directory must be outside the Git repository.")

    report = run_phase16_evaluation(
        args.snapshot,
        args.manifest,
        out_resolved,
        cached_features_path=args.cached_features,
        n_jobs=args.n_jobs,
    )
    print(json.dumps({
        "resources": report["resources"],
        "family_selection_from_development": {
            k: {"selected": v["selected_family"], "dev_crps": v["dev_crps"], "dev_pinball": v["dev_mean_pinball"]}
            for k, v in report["family_selection_from_development"].items()
        },
        "artifact_sha256": report["provenance"]["artifact_sha256"],
        "results_path": str(out_resolved / "phase16_results.json"),
    }, indent=2))


if __name__ == "__main__":
    main()
