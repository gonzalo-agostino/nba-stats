"""Offline unit and integration tests for Phase 1.6 predictive distributions (nba-dist-v1)."""

from __future__ import annotations

import numpy as np
import pytest

from nba_stats.ml.distributions import (
    DISTRIBUTION_CONTRACT,
    QUANTILE_LEVELS,
    DiscreteCountModel,
    EmpiricalResidualModel,
    HeteroscedasticResidualModel,
    JointCompositeResidualModel,
    crps_from_pmfs,
    crps_from_quantiles,
    discrete_line_probabilities_from_pmf,
    discrete_line_probabilities_from_samples,
    distribution_from_quantiles,
    distribution_from_samples,
    evaluate_distribution_predictions,
    pinball_loss,
)


def test_integer_line_push_vs_half_point_and_dnp_void_separation() -> None:
    samples = np.array([0, 0, 1, 1, 2, 2, 2, 3, 4, 5], dtype="float64")

    # Integer line (2.0): must produce non-zero p_push and exact sum == 1.0
    p_int = discrete_line_probabilities_from_samples(samples, "fg3m", 2.0, discrete=True)
    assert p_int.is_integer_line is True
    assert p_int.p_push == pytest.approx(0.3)
    assert p_int.p_over == pytest.approx(0.3)
    assert p_int.p_under == pytest.approx(0.4)
    assert p_int.p_over + p_int.p_under + p_int.p_push == pytest.approx(1.0)
    assert p_int.conditioned_on_playing is True
    assert p_int.dnp_void_separate is True
    assert p_int.is_calibrated is False

    # Half-point line (2.5): p_push must be 0.0 and p_over + p_under == 1.0
    p_half = discrete_line_probabilities_from_samples(samples, "fg3m", 2.5, discrete=True)
    assert p_half.is_integer_line is False
    assert p_half.p_push == 0.0
    assert p_half.p_over == pytest.approx(0.3)
    assert p_half.p_under == pytest.approx(0.7)

    # Realized 0 (played) is distinct from DNP/VOID
    p_zero = discrete_line_probabilities_from_samples(samples, "fg3m", 0.5, discrete=True)
    assert p_zero.p_under == pytest.approx(0.2)
    assert p_zero.dnp_void_separate is True

    # Continuous stat (min): no push even on integer line
    p_cont = discrete_line_probabilities_from_samples(np.linspace(15.0, 35.0, 100), "min", 25.0, discrete=False)
    assert p_cont.p_push == 0.0
    assert p_cont.p_over + p_cont.p_under == pytest.approx(1.0)


def test_distribution_contract_monotone_quantiles_and_intervals() -> None:
    rng = np.random.default_rng(42)
    samples = np.clip(rng.normal(20.0, 5.0, size=500), 0.0, None)
    dist = distribution_from_samples(samples, stat="pts", family="empirical_oof", model_id="test-v1")
    assert dist.contract_version == DISTRIBUTION_CONTRACT
    assert dist.is_calibrated is False
    assert dist.discrete is True
    assert set(dist.intervals) == {"50%", "80%", "90%", "95%"}
    q_vals = list(dist.quantiles.values())
    assert q_vals == sorted(q_vals)

    # Monotone rearrangement prevents crossing quantiles
    crossing = [5.0, 8.0, 7.0, 12.0, 15.0, 14.0, 20.0, 22.0, 21.0]
    dist_q = distribution_from_quantiles(crossing, stat="pts", family="quantile_lgbm", model_id="test-v1")
    fixed_vals = list(dist_q.quantiles.values())
    assert fixed_vals == sorted(fixed_vals)


def test_empirical_heteroscedastic_and_count_models_fit_and_score() -> None:
    rng = np.random.default_rng(20261204)
    n = 300
    pred_min = rng.uniform(12.0, 38.0, size=n)
    roles = ["transfer" if i % 10 == 0 else "established" for i in range(n)]
    y_pred = 0.5 * pred_min
    noise = rng.normal(0.0, 0.15 * pred_min * np.where(np.array(roles) == "transfer", 1.3, 1.0))
    y_true = np.clip(np.rint(y_pred + noise), 0.0, None)

    emp = EmpiricalResidualModel.fit(y_true, y_pred, "pts")
    q_emp = emp.predict_quantiles(y_pred)
    assert q_emp.shape == (n, len(QUANTILE_LEVELS))
    assert len(emp.predict_samples(18.0, max_samples=100)) == 100

    het = HeteroscedasticResidualModel.fit(y_true, y_pred, pred_min, roles, "pts")
    q_het = het.predict_quantiles(y_pred, pred_min, roles)
    assert q_het.shape == (n, len(QUANTILE_LEVELS))
    assert het.role_multipliers["transfer"] > 1.0

    # Discrete count models (Poisson, NB, ZINB) on zero-inflated overdispersed counts
    mu = rng.uniform(0.3, 2.5, size=n)
    y_cnt = rng.poisson(mu * rng.gamma(2.0, 0.5, size=n)).astype("float64")
    y_cnt[:60] = 0.0  # inject excess zeros
    for fam in ("count_poisson", "count_negbin", "count_zinb"):
        cmod = DiscreteCountModel.fit(y_cnt, mu, "fg3m", fam)
        q_c, pmfs = cmod.predict_quantiles_and_pmfs(mu[:20])
        assert q_c.shape == (20, len(QUANTILE_LEVELS))
        p_ev = discrete_line_probabilities_from_pmf(pmfs[0], "fg3m", 1.0)
        assert p_ev.p_over + p_ev.p_under + p_ev.p_push == pytest.approx(1.0)
        assert crps_from_pmfs(y_cnt[:20], pmfs) >= 0.0

    # Proper scoring evaluation
    metrics = evaluate_distribution_predictions(
        y_true, q_het, stat="pts", mean_pred=y_pred, threshold_lines=np.floor(y_pred) + 0.5
    )
    assert metrics["n"] == n
    assert metrics["mean_pinball_loss"] > 0
    assert metrics["crps"] == pytest.approx(crps_from_quantiles(y_true, q_het), abs=1e-4)
    assert "preliminary_event_over" in metrics
    assert metrics["preliminary_event_over"]["is_calibrated"] is False
    assert 0.0 <= metrics["preliminary_event_over"]["brier_score"] <= 1.0
    assert pinball_loss(y_true, q_het[:, 4], 0.5) >= 0.0


def test_joint_composite_residuals_preserve_within_player_dependence() -> None:
    rng = np.random.default_rng(7)
    n = 400
    pred_min = rng.uniform(15.0, 36.0, size=n)
    roles = ["established"] * n
    # Shared minutes shock drives strong positive correlation between PTS, REB, AST residuals
    shared_shock = rng.normal(0.0, 1.0, size=n)
    p_pts, p_reb, p_ast = 0.5 * pred_min, 0.2 * pred_min, 0.15 * pred_min
    y_pts = np.clip(p_pts + 3.5 * shared_shock + rng.normal(0, 1.5, n), 0, None)
    y_reb = np.clip(p_reb + 1.5 * shared_shock + rng.normal(0, 0.8, n), 0, None)
    y_ast = np.clip(p_ast + 1.2 * shared_shock + rng.normal(0, 0.7, n), 0, None)

    joint = JointCompositeResidualModel.fit(y_pts, p_pts, y_reb, p_reb, y_ast, p_ast, pred_min, roles)
    q_joint = joint.predict_composite_quantiles(p_pts, p_reb, p_ast, pred_min, roles, independent_ablation=False)
    q_indep = joint.predict_composite_quantiles(p_pts, p_reb, p_ast, pred_min, roles, independent_ablation=True)

    # Joint 80% interval for PRA must be wider than independent assumption under positive correlation
    width_joint = float(np.mean(q_joint["pra"][:, 6] - q_joint["pra"][:, 2]))
    width_indep = float(np.mean(q_indep["pra"][:, 6] - q_indep["pra"][:, 2]))
    assert width_joint > width_indep
