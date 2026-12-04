"""Offline tests for Phase 1.7 probability calibration, CQR, and pricing contracts (nba-prob-v1)."""

from __future__ import annotations

import numpy as np
import pytest

from nba_stats.ml.calibration import (
    CALIBRATION_CONTRACT,
    ConformalQuantileCalibrator,
    MonotoneProbabilityCalibrator,
    build_pricing_edge_contract,
    evaluate_multiclass_line_calibration,
    evaluate_probability_calibration,
)


def test_monotone_calibrators_preserve_cross_line_monotonicity_and_integer_push() -> None:
    rng = np.random.default_rng(20261204)
    p_raw = rng.uniform(0.05, 0.95, size=600)
    # Slightly miscalibrated true outcome probability
    y_true = (rng.uniform(0.0, 1.0, size=600) < np.clip(p_raw ** 1.25, 0.01, 0.99)).astype("float64")

    grid = np.linspace(0.01, 0.99, 50)
    for method in ("uncalibrated", "platt", "isotonic", "beta"):
        cal = MonotoneProbabilityCalibrator.fit(p_raw, y_true, method)
        mapped = cal.transform(grid)
        # Strict monotonicity across all lines of the same stat
        assert np.all(np.diff(mapped) >= -1e-9)

        # Integer line coherence: P(OVER) + P(UNDER) + P(PUSH) == 1.0, PUSH >= 0
        ev_int = cal.calibrate_discrete_line(
            stat="pts", line=20.0, raw_p_over_k=0.42, raw_p_over_k_minus_1=0.51, discrete=True
        )
        assert ev_int.contract_version == CALIBRATION_CONTRACT
        assert ev_int.is_integer_line is True
        assert ev_int.p_push >= 0.0
        assert ev_int.p_over + ev_int.p_under + ev_int.p_push == pytest.approx(1.0)
        assert ev_int.conditioned_on_playing is True
        assert ev_int.dnp_void_separate is True

        # Half-point line coherence: PUSH == 0.0, P(OVER) + P(UNDER) == 1.0
        ev_half = cal.calibrate_discrete_line(
            stat="pts", line=20.5, raw_p_over_k=0.42, discrete=True
        )
        assert ev_half.is_integer_line is False
        assert ev_half.p_push == 0.0
        assert ev_half.p_over + ev_half.p_under == pytest.approx(1.0)


def test_cqr_adjusts_interval_coverage_separately_from_probabilities() -> None:
    rng = np.random.default_rng(7)
    n = 400
    y = rng.normal(20.0, 5.0, size=n)
    # Intentionally under-covering raw quantiles (too narrow)
    q_raw = np.column_stack([
        np.full(n, 16.0),  # q025
        np.full(n, 17.0),  # q05
        np.full(n, 18.0),  # q10
        np.full(n, 19.0),  # q25
        np.full(n, 20.0),  # q50
        np.full(n, 21.0),  # q75
        np.full(n, 22.0),  # q90
        np.full(n, 23.0),  # q95
        np.full(n, 24.0),  # q975
    ])
    cqr = ConformalQuantileCalibrator.fit(y[:200], q_raw[:200], "pts")
    adj = cqr.adjust_intervals(q_raw[200:])
    lo80, hi80 = adj["80%"]
    raw_cov80 = float(np.mean((y[200:] >= q_raw[200:, 2]) & (y[200:] <= q_raw[200:, 6])))
    cqr_cov80 = float(np.mean((y[200:] >= lo80) & (y[200:] <= hi80)))
    assert cqr_cov80 > raw_cov80
    assert 0.72 <= cqr_cov80 <= 0.90


def test_pricing_edge_contract_separates_stat_edge_probs_novig_and_ev() -> None:
    cal = MonotoneProbabilityCalibrator.fit(np.array([]), np.array([]), "uncalibrated")
    probs = cal.calibrate_discrete_line(
        stat="pts", line=20.0, raw_p_over_k=0.52, raw_p_over_k_minus_1=0.58,
        discrete=True, threshold_source="real_market",
    )
    # Without odds: never invents prices or EV
    no_odds = build_pricing_edge_contract(projected_value=21.5, probs=probs)
    assert no_odds.stat_edge_units == pytest.approx(1.5)
    assert no_odds.implied_prob_over is None
    assert no_odds.no_vig_prob_over is None
    assert no_odds.expected_value_over is None

    # With real bookmaker odds (1.91 / 1.91): exact no-vig and push-aware EV
    with_odds = build_pricing_edge_contract(
        projected_value=21.5,
        probs=probs,
        over_odds_decimal=1.91,
        under_odds_decimal=1.91,
        odds_provenance="verified_capture",
    )
    assert with_odds.no_vig_prob_over == pytest.approx(0.5, abs=1e-4)
    assert with_odds.probabilistic_edge_over == pytest.approx(probs.p_over - 0.5, abs=1e-4)
    expected_ev = probs.p_over * (1.91 - 1.0) - probs.p_under
    assert with_odds.expected_value_over == pytest.approx(expected_ev, abs=1e-5)


def test_evaluate_probability_calibration_metrics_reliability_and_bootstrap() -> None:
    rng = np.random.default_rng(123)
    n = 300
    p = rng.uniform(0.1, 0.9, size=n)
    y = (rng.uniform(0.0, 1.0, size=n) < p).astype("float64")
    dates = [f"2026-10-{(i % 10) + 10:02d}" for i in range(n)]

    res = evaluate_probability_calibration(
        y, p, p_ref_uncalibrated=p, dates=dates, n_bins=10, bootstrap_replicas=100, bootstrap_seed=20261204
    )
    assert res["n"] == n
    assert res["n_dates"] == 10
    assert len(res["reliability_bins"]) == 10
    assert sum(b["n"] for b in res["reliability_bins"]) == n
    assert res["brier_ci95"] is not None
    assert res["log_loss_ci95"] is not None
    assert 0.0 <= res["ece_10bin"] <= 1.0


def test_cqr_enforces_strict_interval_nesting_and_support_bounds() -> None:
    # Margin for 50% larger than 80% (can happen on real data, e.g. PTS/REB)
    cqr = ConformalQuantileCalibrator(
        stat="min",
        margins={"50%": 2.5, "80%": 0.2, "90%": 0.1, "95%": 0.05},
        upper_bound=48.0,
    )
    q_mat = np.array([
        [0.5, 1.0, 2.0, 3.0, 10.0, 12.0, 12.5, 13.0, 47.9],
        [40.0, 41.0, 42.0, 44.0, 45.0, 46.5, 47.0, 47.5, 48.0],
    ])
    adj = cqr.adjust_intervals(q_mat)
    for lbl in ("50%", "80%", "90%", "95%"):
        lo, hi = adj[lbl]
        assert np.all(lo >= 0.0)
        assert np.all(hi <= 48.0)
        assert np.all(lo <= hi)
    # Strict nesting: 50% ⊆ 80% ⊆ 90% ⊆ 95%
    for narrow, wide in (("50%", "80%"), ("80%", "90%"), ("90%", "95%")):
        lo_n, hi_n = adj[narrow]
        lo_w, hi_w = adj[wide]
        assert np.all(lo_w <= lo_n + 1e-12)
        assert np.all(hi_w >= hi_n - 1e-12)


def test_integer_line_multiclass_brier_logloss_and_half_point_coherence() -> None:
    cal = MonotoneProbabilityCalibrator.fit(np.array([]), np.array([]), "uncalibrated")
    # Integer line k=2 vs half-point lines k-0.5=1.5 and k+0.5=2.5
    ev_int = cal.calibrate_discrete_line(
        stat="fg3m", line=2.0, raw_p_over_k=0.30, raw_p_over_k_minus_1=0.55, discrete=True
    )
    ev_lo_half = cal.calibrate_discrete_line(
        stat="fg3m", line=1.5, raw_p_over_k=0.55, discrete=True
    )
    ev_hi_half = cal.calibrate_discrete_line(
        stat="fg3m", line=2.5, raw_p_over_k=0.30, discrete=True
    )
    # Exact coherence between integer line and adjacent half-point lines
    assert ev_int.p_over == pytest.approx(ev_hi_half.p_over, abs=1e-6)
    assert ev_int.p_over + ev_int.p_push == pytest.approx(ev_lo_half.p_over, abs=1e-6)
    assert ev_int.p_under == pytest.approx(ev_lo_half.p_under, abs=1e-6)

    mc = evaluate_multiclass_line_calibration(
        y_true=np.array([1.0, 2.0, 3.0, 2.0]),
        lines=np.array([2.0, 2.0, 2.0, 2.0]),
        p_under=np.full(4, ev_int.p_under),
        p_push=np.full(4, ev_int.p_push),
        p_over=np.full(4, ev_int.p_over),
    )
    assert mc["n"] == 4
    assert mc["empirical_push_rate"] == pytest.approx(0.5)
    assert mc["mean_pred_push_prob"] == pytest.approx(ev_int.p_push, abs=1e-4)
    assert mc["multiclass_brier"] > 0.0
    assert mc["multiclass_log_loss"] > 0.0


def test_feature_cache_requires_bound_metadata_sidecar(tmp_path) -> None:
    import json

    import pandas as pd

    from scripts.run_phase17_calibration import _load_or_build_verified_features

    pq = tmp_path / "features.parquet"
    pd.DataFrame({"features_config_sha256": ["cfg1"], "x": [1]}).to_parquet(pq, index=False)

    # Missing sidecar must raise ValueError (not accept Parquet solely by FeaturesConfig)
    with pytest.raises(ValueError, match="sidecar metadata missing"):
        _load_or_build_verified_features(
            tmp_path / "dummy.duckdb",
            None,
            snap_sha="snap1",
            manifest_sha="mf1",
            expected_cfg_sha="cfg1",
            cached_features_path=pq,
            n_jobs=1,
        )

    # Mismatched snapshot hash must also raise ValueError
    pq.with_suffix(".meta.json").write_text(
        json.dumps({
            "snapshot_sha256": "WRONG_SNAP",
            "cohort_manifest_sha256": "mf1",
            "feature_contract": "nba-features-v1",
            "features_config_sha256": "cfg1",
            "row_count": 1,
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="snapshot_sha256"):
        _load_or_build_verified_features(
            tmp_path / "dummy.duckdb",
            None,
            snap_sha="snap1",
            manifest_sha="mf1",
            expected_cfg_sha="cfg1",
            cached_features_path=pq,
            n_jobs=1,
        )
