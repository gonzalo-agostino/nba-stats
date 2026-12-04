"""Run offline Phase 1.7 probability calibration and CQR evaluation on the frozen snapshot."""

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

from nba_stats.config import load_features_config, load_training_config
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS
from nba_stats.features.unified import (
    FEATURE_CONTRACT,
    config_fingerprint,
    model_matrix,
    training_frame,
)
from nba_stats.ml.calibration import (
    BOOTSTRAP_REPLICAS,
    BOOTSTRAP_SEED,
    CALIBRATION_CONTRACT,
    ConformalQuantileCalibrator,
    MonotoneProbabilityCalibrator,
    evaluate_probability_calibration,
)
from nba_stats.ml.distributions import (
    COMPOSITES,
    DISTRIBUTION_CONTRACT,
    INTERVAL_SPECS,
    QUANTILE_KEYS,
    QUANTILE_LEVELS,
    DiscreteCountModel,
    HeteroscedasticResidualModel,
    JointCompositeResidualModel,
    discrete_line_probabilities_from_pmf,
)
from nba_stats.ml.phase14_evaluation import (
    _generate_causal_oof_minutes_embargoed,
    compute_causal_roles_and_game_types,
    fit_and_predict_lgbm_v1,
)
from scripts.run_phase16_distributions import (
    DEFAULT_SYNTHETIC_LINES,
    _attach_fg3m_target_and_ewma,
    _fit_and_predict_fg3m,
    _fit_quantile_lgbm,
)

CALIBRATOR_METHODS = ("uncalibrated", "platt", "isotonic", "beta")
HIGH_COUNT_STATS = ("min", "pts", "reb", "ast")
LOW_COUNT_STATS = ("stl", "blk", "tov", "fg3m")
ALL_CAL_STATS = (*HIGH_COUNT_STATS, *LOW_COUNT_STATS, "pra", "pr", "pa", "ra")
CQR_STATS = ("min", "pts", "reb", "ast")


def _multi_threshold_events_from_quantiles(
    y_true: np.ndarray,
    q_matrix: np.ndarray,
    base_center: np.ndarray,
    dates: np.ndarray,
    roles: np.ndarray,
    stat: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build synthetic half-point threshold events across 3 offsets (-2, 0, +2 or -1, 0, +1) per row."""
    offsets = (-3.0, 0.0, 3.0) if stat in {"min", "pts", "pra", "pr", "pa"} else (-1.0, 0.0, 1.0)
    q_arr = np.asarray(QUANTILE_LEVELS, dtype="float64")
    ys, ps, ds, rs, ls = [], [], [], [], []
    for off in offsets:
        lines = np.floor(np.clip(base_center + off, 0.0, None)) + 0.5
        ev = (y_true > lines).astype("float64")
        p_over = np.empty(len(y_true), dtype="float64")
        for i in range(len(y_true)):
            cdf_at = float(np.interp(lines[i], q_matrix[i], q_arr, left=0.005, right=0.995))
            p_over[i] = 1.0 - cdf_at
        ys.append(ev)
        ps.append(p_over)
        ds.append(dates)
        rs.append(roles)
        ls.append(lines)
    return np.concatenate(ys), np.concatenate(ps), np.concatenate(ds), np.concatenate(rs), np.concatenate(ls)


def _multi_threshold_events_from_pmfs(
    y_true: np.ndarray,
    pmfs: list[np.ndarray],
    dates: np.ndarray,
    roles: np.ndarray,
    stat: str,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Build synthetic half-point threshold events across {0.5, 1.5, 2.5} for discrete count stats."""
    fixed_lines = (0.5, 1.5) if stat in {"stl", "blk"} else (0.5, 1.5, 2.5)
    ys, ps, ds, rs, ls = [], [], [], [], []
    for ln in fixed_lines:
        ev = (y_true > ln).astype("float64")
        p_over = np.array(
            [discrete_line_probabilities_from_pmf(pmf, stat, ln).p_over for pmf in pmfs],
            dtype="float64",
        )
        ys.append(ev)
        ps.append(p_over)
        ds.append(dates)
        rs.append(roles)
        ls.append(np.full(len(y_true), ln, dtype="float64"))
    return np.concatenate(ys), np.concatenate(ps), np.concatenate(ds), np.concatenate(rs), np.concatenate(ls)


def _evaluate_intervals(
    y_true: np.ndarray,
    intervals: dict[str, tuple[np.ndarray, np.ndarray]],
) -> dict[str, dict[str, float]]:
    out: dict[str, dict[str, float]] = {}
    for label, (_, _, nominal) in INTERVAL_SPECS.items():
        lo, hi = intervals[label]
        cov = float(np.mean((y_true >= lo) & (y_true <= hi)))
        width = float(np.mean(hi - lo))
        out[label] = {
            "nominal": nominal,
            "coverage": round(cov, 4),
            "calibration_error": round(cov - nominal, 4),
            "mean_width": round(width, 4),
        }
    return out


def _load_or_build_verified_features(
    snapshot_path: Path,
    features_cfg: Any,
    *,
    snap_sha: str,
    manifest_sha: str,
    expected_cfg_sha: str,
    cached_features_path: Path | None,
    n_jobs: int,
) -> pd.DataFrame:
    """Load cached features ONLY when bound sidecar matches snapshot, manifest, contract, and config hashes."""
    expected_meta = {
        "snapshot_sha256": snap_sha,
        "cohort_manifest_sha256": manifest_sha,
        "feature_contract": FEATURE_CONTRACT,
        "features_config_sha256": expected_cfg_sha,
    }
    if cached_features_path and cached_features_path.exists():
        meta_path = cached_features_path.with_suffix(".meta.json")
        if not meta_path.exists():
            raise ValueError(
                f"Cached features sidecar metadata missing: {meta_path}. "
                "Refusing to accept Parquet bound only by FeaturesConfig."
            )
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        for key, expected_val in expected_meta.items():
            if meta.get(key) != expected_val:
                raise ValueError(
                    f"Cached features metadata mismatch for {key}: "
                    f"got {meta.get(key)!r}, expected {expected_val!r}."
                )
        full_df = pd.read_parquet(cached_features_path)
        if full_df["features_config_sha256"].iloc[0] != expected_cfg_sha:
            raise ValueError("Cached features Parquet config SHA mismatch.")
        if meta.get("row_count") is not None and int(meta["row_count"]) != len(full_df):
            raise ValueError("Cached features Parquet row_count mismatch.")
        return full_df

    with duckdb.connect(str(snapshot_path), read_only=True) as con:
        con.execute(f"SET threads TO {max(1, n_jobs)}")
        full_df = training_frame(con, features_cfg)
    if cached_features_path:
        cached_features_path.parent.mkdir(parents=True, exist_ok=True)
        full_df.to_parquet(cached_features_path, index=False)
        meta_payload = {**expected_meta, "row_count": len(full_df)}
        cached_features_path.with_suffix(".meta.json").write_text(
            json.dumps(meta_payload, indent=2), encoding="utf-8"
        )
    return full_df


def run_phase17_calibration(
    snapshot_path: Path,
    manifest_path: Path,
    output_dir: Path,
    *,
    cached_features_path: Path | None = None,
    n_jobs: int = 4,
) -> dict[str, Any]:
    """Run strict temporal-split Phase 1.7 probability calibration & CQR evaluation."""
    features_cfg = load_features_config()
    training_cfg = load_training_config()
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
    full_df = _load_or_build_verified_features(
        snapshot_path,
        features_cfg,
        snap_sha=snap_sha,
        manifest_sha=manifest_sha,
        expected_cfg_sha=expected_cfg_sha,
        cached_features_path=cached_features_path,
        n_jobs=n_jobs,
    )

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

    # Strict 3-way chronological split inside train (with 1-day embargoes):
    # Block 1 (60%): base point & quantile model fit
    # Block 2 (20%): OOF residual distribution fit
    # Block 3 (20%): OOF calibrator & CQR fit
    train_elig = train_part.loc[~train_part["cold_start"]].reset_index(drop=True)
    dev_main = dev_part.loc[~dev_part["cold_start"]].reset_index(drop=True)
    ho_main = ho_part.loc[~ho_part["cold_start"]].reset_index(drop=True)

    t_dates = sorted(train_elig["game_date"].unique())
    d_split1 = pd.Timestamp(t_dates[int(len(t_dates) * 0.60)])
    d_split2 = pd.Timestamp(t_dates[int(len(t_dates) * 0.80)])

    b1_base = train_elig.loc[train_elig["game_date"] <= d_split1 - timedelta(days=2)].reset_index(drop=True)
    b2_dist = train_elig.loc[
        (train_elig["game_date"] >= d_split1) & (train_elig["game_date"] <= d_split2 - timedelta(days=2))
    ].reset_index(drop=True)
    b3_cal = train_elig.loc[train_elig["game_date"] >= d_split2].reset_index(drop=True)

    # 1. Fit base models on Block 1 -> OOF predictions on Block 2 (dist_fit) & Block 3 (cal_fit)
    b2_preds, _, _ = fit_and_predict_lgbm_v1(b1_base, b2_dist, training_cfg, stage1_cols, embargo_days=1)
    b3_preds, _, _ = fit_and_predict_lgbm_v1(b1_base, b3_cal, training_cfg, stage1_cols, embargo_days=1)

    b1_oof_min = _generate_causal_oof_minutes_embargoed(b1_base, stage1_cols, training_cfg.lightgbm, embargo_days=1)
    b1_s2 = b1_base.assign(pred_min=b1_oof_min).loc[lambda d: d["pred_min"].notna()].copy()
    b2_preds["fg3m"], _, b1_fg3_model = _fit_and_predict_fg3m(
        b1_s2, b2_dist.assign(pred_min=b2_preds["min"].to_numpy()).copy(), stage2_cols, embargo_days=1, n_jobs=n_jobs
    )
    b3_preds["fg3m"] = np.clip(
        b1_fg3_model.predict(b3_cal.assign(pred_min=b3_preds["min"].to_numpy())[[*stage2_cols, "fg3m_ewma_10"]]),
        0.0,
        None,
    )

    # Also fit point models on full train_elig for Development evaluation, and train_elig+dev_main for Holdout
    dev_preds, _, _ = fit_and_predict_lgbm_v1(train_elig, dev_main, training_cfg, stage1_cols, embargo_days=1)
    train_oof_min = _generate_causal_oof_minutes_embargoed(train_elig, stage1_cols, training_cfg.lightgbm, embargo_days=1)
    train_s2 = train_elig.assign(pred_min=train_oof_min).loc[lambda d: d["pred_min"].notna()].copy()
    dev_preds["fg3m"], _, _ = _fit_and_predict_fg3m(
        train_s2, dev_main.assign(pred_min=dev_preds["min"].to_numpy()).copy(), stage2_cols, embargo_days=1, n_jobs=n_jobs
    )

    train_dev = pd.concat([train_elig, dev_main], ignore_index=True)
    ho_preds, ho_point_models, _ = fit_and_predict_lgbm_v1(
        train_dev, ho_main, training_cfg, stage1_cols, embargo_days=1
    )
    td_oof_min = _generate_causal_oof_minutes_embargoed(train_dev, stage1_cols, training_cfg.lightgbm, embargo_days=1)
    td_s2 = train_dev.assign(pred_min=td_oof_min).loc[lambda d: d["pred_min"].notna()].copy()
    ho_preds["fg3m"], _, ho_fg3_model = _fit_and_predict_fg3m(
        td_s2, ho_main.assign(pred_min=ho_preds["min"].to_numpy()).copy(), stage2_cols, embargo_days=1, n_jobs=n_jobs
    )

    # 2. Fit distribution models strictly on Block 2 (b2_dist)
    b2_roles = b2_dist["role"].tolist()
    b3_roles = b3_cal["role"].tolist()
    dev_roles_list = dev_main["role"].tolist()
    ho_roles_list = ho_main["role"].tolist()

    b2_pmin = b2_preds["min"].to_numpy(dtype="float64")
    b3_pmin = b3_preds["min"].to_numpy(dtype="float64")
    dev_pmin = dev_preds["min"].to_numpy(dtype="float64")
    ho_pmin = ho_preds["min"].to_numpy(dtype="float64")

    dist_models_b2: dict[str, Any] = {}
    for stat in HIGH_COUNT_STATS:
        dist_models_b2[stat] = HeteroscedasticResidualModel.fit(
            b2_dist[f"target_{stat}"].to_numpy(dtype="float64"),
            b2_preds[stat].to_numpy(dtype="float64"),
            b2_pmin,
            b2_roles,
            stat,
        )
    for stat in LOW_COUNT_STATS:
        fam = "count_zinb" if stat == "fg3m" else ("count_poisson" if stat == "tov" else "count_negbin")
        dist_models_b2[stat] = DiscreteCountModel.fit(
            b2_dist[f"target_{stat}"].to_numpy(dtype="float64"),
            b2_preds[stat].to_numpy(dtype="float64"),
            stat,
            fam,
        )
    joint_b2 = JointCompositeResidualModel.fit(
        b2_dist["target_pts"].to_numpy(dtype="float64"),
        b2_preds["pts"].to_numpy(dtype="float64"),
        b2_dist["target_reb"].to_numpy(dtype="float64"),
        b2_preds["reb"].to_numpy(dtype="float64"),
        b2_dist["target_ast"].to_numpy(dtype="float64"),
        b2_preds["ast"].to_numpy(dtype="float64"),
        b2_pmin,
        b2_roles,
    )
    dist_models_b2["joint_composites"] = joint_b2

    # 3. Generate raw probabilities on Block 3 (cal_fit), Development, and Holdout
    def _extract_events(df_x: pd.DataFrame, preds_x: pd.DataFrame, roles_x: list[str], pmin_x: np.ndarray) -> dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]]:
        dates_s = df_x["game_date"].dt.strftime("%Y-%m-%d").to_numpy()
        roles_a = np.asarray(roles_x)
        events: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, np.ndarray]] = {}
        for stat in HIGH_COUNT_STATS:
            qm = dist_models_b2[stat].predict_quantiles(preds_x[stat].to_numpy(dtype="float64"), pmin_x, roles_x)
            center = df_x[f"{stat}_ewma_10"].fillna(DEFAULT_SYNTHETIC_LINES[stat]).to_numpy(dtype="float64")
            events[stat] = _multi_threshold_events_from_quantiles(
                df_x[f"target_{stat}"].to_numpy(dtype="float64"), qm, center, dates_s, roles_a, stat
            )
        for stat in LOW_COUNT_STATS:
            _, pmfs = dist_models_b2[stat].predict_quantiles_and_pmfs(preds_x[stat].to_numpy(dtype="float64"))
            events[stat] = _multi_threshold_events_from_pmfs(
                df_x[f"target_{stat}"].to_numpy(dtype="float64"), pmfs, dates_s, roles_a, stat
            )
        q_comps = joint_b2.predict_composite_quantiles(
            preds_x["pts"].to_numpy(dtype="float64"),
            preds_x["reb"].to_numpy(dtype="float64"),
            preds_x["ast"].to_numpy(dtype="float64"),
            pmin_x,
            roles_x,
            heteroscedastic=True,
        )
        for comp, parts in COMPOSITES.items():
            center = sum(
                df_x[f"{p}_ewma_10"].fillna(DEFAULT_SYNTHETIC_LINES[p]).to_numpy(dtype="float64")
                for p in parts
            )
            events[comp] = _multi_threshold_events_from_quantiles(
                df_x[f"target_{comp}"].to_numpy(dtype="float64"), q_comps[comp], center, dates_s, roles_a, comp
            )
        return events

    ev_b3 = _extract_events(b3_cal, b3_preds, b3_roles, b3_pmin)
    ev_dev = _extract_events(dev_main, dev_preds, dev_roles_list, dev_pmin)
    ev_ho = _extract_events(ho_main, ho_preds, ho_roles_list, ho_pmin)

    # 4. Fit all 4 calibrators on Block 3 -> evaluate & select EXCLUSIVELY on Development
    fitted_calibrators_b3: dict[str, dict[str, MonotoneProbabilityCalibrator]] = {}
    dev_cal_metrics: dict[str, dict[str, Any]] = {}
    calibrator_selection: dict[str, dict[str, Any]] = {}
    monotonicity_checks: dict[str, bool] = {}

    for stat in ALL_CAL_STATS:
        y_b3, p_b3, _, _, _ = ev_b3[stat]
        y_dv, p_dv, d_dv, _, _ = ev_dev[stat]
        fitted_calibrators_b3[stat] = {}
        dev_cal_metrics[stat] = {}

        for mname in CALIBRATOR_METHODS:
            cal = MonotoneProbabilityCalibrator.fit(p_b3, y_b3, mname)
            fitted_calibrators_b3[stat][mname] = cal
            p_cal_dv = cal.transform(p_dv)
            dev_cal_metrics[stat][mname] = evaluate_probability_calibration(
                y_dv,
                p_cal_dv,
                p_ref_uncalibrated=p_dv,
                dates=d_dv,
                bootstrap_replicas=BOOTSTRAP_REPLICAS,
                bootstrap_seed=BOOTSTRAP_SEED,
            )

        # Conservative selection rule locked on Development:
        # Pick calibrated method over uncalibrated ONLY if both delta_brier_ci95[1] < 0 AND delta_log_loss_ci95[1] < 0
        best_method = "uncalibrated"
        best_ll = dev_cal_metrics[stat]["uncalibrated"]["log_loss"]
        reason = "kept_uncalibrated_no_conclusive_improvement"
        for mname in ("platt", "beta", "isotonic"):
            blk = dev_cal_metrics[stat][mname]
            b_ci = blk["delta_brier_ci95"]
            l_ci = blk["delta_log_loss_ci95"]
            if b_ci and l_ci and b_ci[1] < 0.0 and l_ci[1] < 0.0 and blk["log_loss"] < best_ll:
                best_method = mname
                best_ll = blk["log_loss"]
                reason = "conclusive_brier_and_logloss_improvement_95ci"

        calibrator_selection[stat] = {
            "selected_calibrator": best_method,
            "reason": reason,
            "dev_uncalibrated_brier": dev_cal_metrics[stat]["uncalibrated"]["brier"],
            "dev_selected_brier": dev_cal_metrics[stat][best_method]["brier"],
            "dev_uncalibrated_logloss": dev_cal_metrics[stat]["uncalibrated"]["log_loss"],
            "dev_selected_logloss": dev_cal_metrics[stat][best_method]["log_loss"],
            "dev_uncalibrated_ece": dev_cal_metrics[stat]["uncalibrated"]["ece_10bin"],
            "dev_selected_ece": dev_cal_metrics[stat][best_method]["ece_10bin"],
        }

        # Verify monotonicity across a dense grid [0.01..0.99]
        grid = np.linspace(0.01, 0.99, 99)
        transformed = fitted_calibrators_b3[stat][best_method].transform(grid)
        monotonicity_checks[stat] = bool(np.all(np.diff(transformed) >= -1e-9))

    # 5. Evaluate frozen calibrators on Holdout (retrospective reference)
    ho_cal_metrics: dict[str, dict[str, Any]] = {}
    for stat in ALL_CAL_STATS:
        y_h, p_h, d_h, _, _ = ev_ho[stat]
        ho_cal_metrics[stat] = {}
        for mname in CALIBRATOR_METHODS:
            p_cal_h = fitted_calibrators_b3[stat][mname].transform(p_h)
            ho_cal_metrics[stat][mname] = evaluate_probability_calibration(
                y_h,
                p_cal_h,
                p_ref_uncalibrated=p_h,
                dates=d_h,
                bootstrap_replicas=BOOTSTRAP_REPLICAS,
                bootstrap_seed=BOOTSTRAP_SEED,
            )

    # 6. Separate CQR evaluation on Quantile LightGBM (trained on Block 1+2, CQR calibrated on Block 3 -> Dev & Holdout)
    b12_s2 = pd.concat(
        [
            b1_s2,
            b2_dist.assign(pred_min=b2_pmin),
        ],
        ignore_index=True,
    )
    cqr_results: dict[str, Any] = {}
    cqr_models: dict[str, ConformalQuantileCalibrator] = {}
    quantile_models_final: dict[str, Any] = {}
    q_idx = {k: i for i, k in enumerate(QUANTILE_KEYS)}

    for stat in CQR_STATS:
        feats = stage1_cols if stat == "min" else stage2_cols
        fit_src = b12_s2
        b3_src = b3_cal if stat == "min" else b3_cal.assign(pred_min=b3_pmin)
        dev_src = dev_main if stat == "min" else dev_main.assign(pred_min=dev_pmin)
        ho_src = ho_main if stat == "min" else ho_main.assign(pred_min=ho_pmin)

        q_b3, q_mods = _fit_quantile_lgbm(fit_src, b3_src, feats, f"target_{stat}", embargo_days=1, n_jobs=n_jobs)
        upper = 48.0 if stat == "min" else None
        q_dev = np.maximum.accumulate(
            np.column_stack([np.clip(m.predict(dev_src[feats]), 0.0, upper) for m in q_mods.values()]),
            axis=1,
        )
        q_ho = np.maximum.accumulate(
            np.column_stack([np.clip(m.predict(ho_src[feats]), 0.0, upper) for m in q_mods.values()]),
            axis=1,
        )
        cqr = ConformalQuantileCalibrator.fit(b3_cal[f"target_{stat}"].to_numpy(dtype="float64"), q_b3, stat)
        cqr_models[stat] = cqr
        quantile_models_final[stat] = q_mods

        raw_dev_iv = {
            lbl: (q_dev[:, q_idx[lo]], q_dev[:, q_idx[hi]]) for lbl, (lo, hi, _) in INTERVAL_SPECS.items()
        }
        raw_ho_iv = {
            lbl: (q_ho[:, q_idx[lo]], q_ho[:, q_idx[hi]]) for lbl, (lo, hi, _) in INTERVAL_SPECS.items()
        }
        cqr_results[stat] = {
            "cqr_margins": {k: round(v, 4) for k, v in cqr.margins.items()},
            "development_raw_quantile_lgbm": _evaluate_intervals(
                dev_main[f"target_{stat}"].to_numpy(dtype="float64"), raw_dev_iv
            ),
            "development_cqr": _evaluate_intervals(
                dev_main[f"target_{stat}"].to_numpy(dtype="float64"), cqr.adjust_intervals(q_dev)
            ),
            "holdout_raw_quantile_lgbm": _evaluate_intervals(
                ho_main[f"target_{stat}"].to_numpy(dtype="float64"), raw_ho_iv
            ),
            "holdout_cqr": _evaluate_intervals(
                ho_main[f"target_{stat}"].to_numpy(dtype="float64"), cqr.adjust_intervals(q_ho)
            ),
        }

    # 7. Package complete recoverable probabilistic candidate bundle outside Git (ZERO HF write!)
    prob_model_id = "lgbm-v1-prob-phase17-20261123"
    bundle_dir = output_dir / "prob_candidate_bundle" / prob_model_id
    bundle_dir.mkdir(parents=True, exist_ok=True)

    selected_cals = {
        stat: fitted_calibrators_b3[stat][calibrator_selection[stat]["selected_calibrator"]]
        for stat in ALL_CAL_STATS
    }
    artifacts_to_save = {
        "point_models.joblib": {"models": ho_point_models, "fg3m_model": ho_fg3_model},
        "distribution_models.joblib": dist_models_b2,
        "quantile_and_cqr_models.joblib": {"quantile_lgbm": quantile_models_final, "cqr": cqr_models},
        "calibrators.joblib": selected_cals,
    }
    artifact_hashes: dict[str, str] = {}
    checksum_lines: list[str] = []
    for fname, obj in artifacts_to_save.items():
        p = bundle_dir / fname
        joblib.dump(obj, p)
        with p.open("rb") as fh:
            h = hashlib.file_digest(fh, "sha256").hexdigest()
        artifact_hashes[fname] = h
        checksum_lines.append(f"{h}  {fname}")

    dep_versions = {
        "python": sys.version.split()[0],
        "lightgbm": lgb.__version__,
        "duckdb": duckdb.__version__,
        "pandas": pd.__version__,
        "numpy": np.__version__,
        "scipy": scipy.__version__,
        "scikit-learn": sklearn.__version__,
        "joblib": joblib.__version__,
    }
    cand_manifest = {
        "model_id": prob_model_id,
        "status": "candidate",
        "created_at_utc": datetime.now(UTC).isoformat(),
        "calibration_contract": CALIBRATION_CONTRACT,
        "distribution_contract": DISTRIBUTION_CONTRACT,
        "feature_contract": FEATURE_CONTRACT,
        "features_config_sha256": expected_cfg_sha,
        "snapshot_sha256": snap_sha,
        "cohort_manifest_sha256": manifest_sha,
        "embargo_policy": "d9affcb_internal_and_outer_embargo_days_1",
        "artifact_compatibility_note": (
            "point_models.joblib was fit on train+development (ho_point_models), whereas "
            "distribution_models.joblib was fit on b1_base->b2_dist residuals and "
            "calibrators.joblib on b1_base->b3_cal predictions. Calibration is NOT assumed "
            "to transfer automatically across distinct fits; prospective validation is required."
        ),
        "preserves_shadow_candidate": "lgbm-v1-phase14-20261123 (HF 50fffc839eb85fc723fdbf31ff70b65676ae92e5)",
        "calibrator_selection": calibrator_selection,
        "cqr_margins": {s: cqr_results[s]["cqr_margins"] for s in CQR_STATS},
        "artifact_sha256": artifact_hashes,
        "dependency_versions": dep_versions,
        "published_to_hf": False,
    }
    mf_path = bundle_dir / "candidate_manifest.json"
    mf_path.write_text(json.dumps(cand_manifest, indent=2), encoding="utf-8")
    with mf_path.open("rb") as fh:
        artifact_hashes["candidate_manifest.json"] = hashlib.file_digest(fh, "sha256").hexdigest()
    checksum_lines.append(f"{artifact_hashes['candidate_manifest.json']}  candidate_manifest.json")
    (bundle_dir / "SHA256SUMS.txt").write_text("\n".join(checksum_lines) + "\n", encoding="utf-8")

    _, peak_bytes = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    elapsed = time.perf_counter() - t0

    report = {
        "provenance": {
            "generated_at_utc": datetime.now(UTC).isoformat(),
            "probabilistic_model_id": prob_model_id,
            "calibration_contract": CALIBRATION_CONTRACT,
            "distribution_contract": DISTRIBUTION_CONTRACT,
            "feature_contract": FEATURE_CONTRACT,
            "snapshot_sha256": snap_sha,
            "cohort_manifest_sha256": manifest_sha,
            "temporal_blocks": {
                "b1_base_rows": len(b1_base),
                "b2_dist_rows": len(b2_dist),
                "b3_cal_rows": len(b3_cal),
                "dev_main_rows": len(dev_main),
                "holdout_main_rows": len(ho_main),
            },
            "holdout_note": "Known retrospective benchmark from Phase 1.4; not a new independent test set.",
            "threshold_note": "Synthetic half-point thresholds used; zero invented bookmaker odds.",
            "artifact_sha256": artifact_hashes,
            "dependency_versions": dep_versions,
        },
        "resources": {
            "total_sec": round(elapsed, 2),
            "peak_python_tracemalloc_mb": round(peak_bytes / (1024 * 1024), 2),
            "n_jobs": n_jobs,
        },
        "monotonicity_verified": monotonicity_checks,
        "calibrator_selection_from_development": calibrator_selection,
        "development_calibration": dev_cal_metrics,
        "holdout_calibration_retrospective": ho_cal_metrics,
        "cqr_interval_coverage": cqr_results,
    }
    res_path = output_dir / "phase17_results.json"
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

    report = run_phase17_calibration(
        args.snapshot,
        args.manifest,
        out_resolved,
        cached_features_path=args.cached_features,
        n_jobs=args.n_jobs,
    )
    print(json.dumps({
        "resources": report["resources"],
        "monotonicity_all_true": all(report["monotonicity_verified"].values()),
        "calibrator_selection_from_development": {
            k: {
                "selected": v["selected_calibrator"],
                "reason": v["reason"],
                "brier_raw_vs_sel": [v["dev_uncalibrated_brier"], v["dev_selected_brier"]],
                "ll_raw_vs_sel": [v["dev_uncalibrated_logloss"], v["dev_selected_logloss"]],
                "ece_raw_vs_sel": [v["dev_uncalibrated_ece"], v["dev_selected_ece"]],
            }
            for k, v in report["calibrator_selection_from_development"].items()
        },
        "artifact_sha256": report["provenance"]["artifact_sha256"],
        "results_path": str(out_resolved / "phase17_results.json"),
    }, indent=2))


if __name__ == "__main__":
    main()
