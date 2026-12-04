"""Probability calibration, Conformalized Quantile Regression, and pricing contracts (Phase 1.7)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

import numpy as np
from pydantic import BaseModel
from scipy.optimize import minimize
from sklearn.isotonic import IsotonicRegression

from nba_stats.ml.distributions import INTERVAL_SPECS, QUANTILE_KEYS

CALIBRATION_CONTRACT = "nba-prob-v1"
CalibratorName = Literal["uncalibrated", "platt", "isotonic", "beta"]
BOOTSTRAP_REPLICAS = 2000
BOOTSTRAP_SEED = 20261204
_EPS = 1e-5


def _clip_prob(p: np.ndarray | float) -> np.ndarray:
    return np.clip(np.asarray(p, dtype="float64"), _EPS, 1.0 - _EPS)


def _sigmoid(x: np.ndarray) -> np.ndarray:
    return 1.0 / (1.0 + np.exp(-np.clip(x, -30.0, 30.0)))


def _logit(p: np.ndarray) -> np.ndarray:
    pc = _clip_prob(p)
    return np.log(pc / (1.0 - pc))


class CalibratedEventProbabilities(BaseModel):
    """Versioned calibrated market event probabilities (nba-prob-v1)."""

    contract_version: str = CALIBRATION_CONTRACT
    stat: str
    line: float
    is_integer_line: bool
    p_over: float
    p_under: float
    p_push: float
    calibrator: CalibratorName
    is_calibrated: bool
    conditioned_on_playing: bool = True
    dnp_void_separate: bool = True
    availability_status: str = "unknown"
    threshold_source: Literal["real_market", "synthetic_threshold"] = "synthetic_threshold"


class PricingEdgeContract(BaseModel):
    """Explicit separation of statistical edge, probabilities, no-vig odds, and EV (not active in ranking)."""

    contract_version: str = CALIBRATION_CONTRACT
    stat: str
    line: float
    projected_value: float
    stat_edge_units: float
    probabilities: CalibratedEventProbabilities
    over_odds_decimal: float | None = None
    under_odds_decimal: float | None = None
    implied_prob_over: float | None = None
    implied_prob_under: float | None = None
    no_vig_prob_over: float | None = None
    no_vig_prob_under: float | None = None
    probabilistic_edge_over: float | None = None
    probabilistic_edge_under: float | None = None
    expected_value_over: float | None = None
    expected_value_under: float | None = None
    odds_provenance: str = "no_market_odds"


def build_pricing_edge_contract(
    *,
    projected_value: float,
    probs: CalibratedEventProbabilities,
    over_odds_decimal: float | None = None,
    under_odds_decimal: float | None = None,
    odds_provenance: str = "no_market_odds",
) -> PricingEdgeContract:
    """Assemble explicit stat edge vs probabilistic edge vs EV without ever inventing odds."""
    imp_over = (1.0 / over_odds_decimal) if (over_odds_decimal and over_odds_decimal > 1.0) else None
    imp_under = (1.0 / under_odds_decimal) if (under_odds_decimal and under_odds_decimal > 1.0) else None

    novig_over = novig_under = None
    if imp_over is not None and imp_under is not None and (imp_over + imp_under) > 0:
        overround = imp_over + imp_under
        novig_over = round(imp_over / overround, 6)
        novig_under = round(imp_under / overround, 6)

    # Exact EV accounting for PUSH returning stake (0 profit/loss)
    ev_over = (
        round(probs.p_over * (over_odds_decimal - 1.0) - probs.p_under, 6)
        if (over_odds_decimal and over_odds_decimal > 1.0)
        else None
    )
    ev_under = (
        round(probs.p_under * (under_odds_decimal - 1.0) - probs.p_over, 6)
        if (under_odds_decimal and under_odds_decimal > 1.0)
        else None
    )
    prob_edge_over = (
        round(probs.p_over - novig_over, 6)
        if novig_over is not None
        else (round(probs.p_over - imp_over, 6) if imp_over is not None else None)
    )
    prob_edge_under = (
        round(probs.p_under - novig_under, 6)
        if novig_under is not None
        else (round(probs.p_under - imp_under, 6) if imp_under is not None else None)
    )

    return PricingEdgeContract(
        stat=probs.stat,
        line=probs.line,
        projected_value=round(float(projected_value), 4),
        stat_edge_units=round(float(projected_value - probs.line), 4),
        probabilities=probs,
        over_odds_decimal=over_odds_decimal,
        under_odds_decimal=under_odds_decimal,
        implied_prob_over=round(imp_over, 6) if imp_over is not None else None,
        implied_prob_under=round(imp_under, 6) if imp_under is not None else None,
        no_vig_prob_over=novig_over,
        no_vig_prob_under=novig_under,
        probabilistic_edge_over=prob_edge_over,
        probabilistic_edge_under=prob_edge_under,
        expected_value_over=ev_over,
        expected_value_under=ev_under,
        odds_provenance=odds_provenance,
    )


@dataclass
class MonotoneProbabilityCalibrator:
    """Monotone survival-probability calibrator guaranteeing cross-line coherence & integer PUSH."""

    method: CalibratorName
    params: dict[str, Any] = field(default_factory=dict)
    _iso: IsotonicRegression | None = None

    @classmethod
    def fit(cls, p_raw: np.ndarray, y_event: np.ndarray, method: CalibratorName) -> MonotoneProbabilityCalibrator:
        p = _clip_prob(p_raw)
        y = np.asarray(y_event, dtype="float64")
        mask = np.isfinite(p) & np.isfinite(y)
        p, y = p[mask], y[mask]

        if method == "uncalibrated" or len(p) < 20 or len(np.unique(y)) < 2:
            return cls(method="uncalibrated", params={})

        if method == "isotonic":
            iso = IsotonicRegression(y_min=_EPS, y_max=1.0 - _EPS, out_of_bounds="clip", increasing=True)
            iso.fit(p, y)
            return cls(method="isotonic", params={"n_fit": len(p)}, _iso=iso)

        if method == "platt":
            logits = _logit(p)

            def _nll(theta: np.ndarray) -> float:
                a, b = theta
                q = _clip_prob(_sigmoid(a * logits + b))
                return float(-np.mean(y * np.log(q) + (1.0 - y) * np.log(1.0 - q))) + 1e-4 * (a - 1.0) ** 2

            res = minimize(_nll, x0=np.array([1.0, 0.0]), bounds=[(0.01, 10.0), (-5.0, 5.0)], method="L-BFGS-B")
            a, b = float(res.x[0]), float(res.x[1])
            return cls(method="platt", params={"a": round(a, 6), "b": round(b, 6), "n_fit": len(p)})

        if method == "beta":
            lp = np.log(p)
            l1p = np.log(1.0 - p)

            def _nll_beta(theta: np.ndarray) -> float:
                a, b, c = theta
                q = _clip_prob(_sigmoid(a * lp - b * l1p + c))
                reg = 1e-4 * ((a - 1.0) ** 2 + (b - 1.0) ** 2)
                return float(-np.mean(y * np.log(q) + (1.0 - y) * np.log(1.0 - q))) + reg

            res = minimize(
                _nll_beta,
                x0=np.array([1.0, 1.0, 0.0]),
                bounds=[(0.0, 10.0), (0.0, 10.0), (-5.0, 5.0)],
                method="L-BFGS-B",
            )
            a, b, c = float(res.x[0]), float(res.x[1]), float(res.x[2])
            return cls(
                method="beta",
                params={"a": round(a, 6), "b": round(b, 6), "c": round(c, 6), "n_fit": len(p)},
            )

        raise ValueError(f"Unsupported calibrator method: {method!r}")

    def transform(self, p_raw: np.ndarray | float) -> np.ndarray:
        p = _clip_prob(p_raw)
        if self.method == "uncalibrated":
            return p
        if self.method == "isotonic" and self._iso is not None:
            if p.ndim == 0:
                return _clip_prob(self._iso.predict(np.atleast_1d(p))[0])
            return _clip_prob(self._iso.predict(p))
        if self.method == "platt":
            return _clip_prob(_sigmoid(self.params["a"] * _logit(p) + self.params["b"]))
        if self.method == "beta":
            return _clip_prob(
                _sigmoid(self.params["a"] * np.log(p) - self.params["b"] * np.log(1.0 - p) + self.params["c"])
            )
        return p

    def calibrate_discrete_line(
        self,
        *,
        stat: str,
        line: float,
        raw_p_over_k: float,
        raw_p_over_k_minus_1: float | None = None,
        discrete: bool = True,
        availability_status: str = "unknown",
        threshold_source: Literal["real_market", "synthetic_threshold"] = "synthetic_threshold",
    ) -> CalibratedEventProbabilities:
        """Calibrate OVER/UNDER/PUSH coherently via monotone survival calibration (zero cross-line inversion)."""
        is_int_line = discrete and math.isclose(line, round(line), abs_tol=1e-9)
        s_k = float(self.transform(raw_p_over_k))
        if is_int_line:
            if raw_p_over_k_minus_1 is None:
                raise ValueError("Integer line calibration requires raw P(Y > k-1) to compute coherent PUSH.")
            # Guarantee raw_p_over_k_minus_1 >= raw_p_over_k
            s_prev = float(self.transform(max(raw_p_over_k, raw_p_over_k_minus_1)))
            p_over = round(s_k, 6)
            p_push = round(max(0.0, s_prev - s_k), 6)
            p_under = round(max(0.0, 1.0 - p_over - p_push), 6)
        else:
            p_over = round(s_k, 6)
            p_push = 0.0
            p_under = round(max(0.0, 1.0 - p_over), 6)

        return CalibratedEventProbabilities(
            stat=stat,
            line=float(line),
            is_integer_line=is_int_line,
            p_over=p_over,
            p_under=p_under,
            p_push=p_push,
            calibrator=self.method,
            is_calibrated=self.method != "uncalibrated",
            availability_status=availability_status,
            threshold_source=threshold_source,
        )


@dataclass
class ConformalQuantileCalibrator:
    """Conformalized Quantile Regression (CQR) strictly for predictive interval coverage (NOT OVER/UNDER prob)."""

    stat: str
    margins: dict[str, float]  # nominal label ("50%", "80%", "90%", "95%") -> conformal adjustment Q_{1-alpha}
    upper_bound: float | None = None

    @classmethod
    def fit(cls, y_cal: np.ndarray, q_cal: np.ndarray, stat: str) -> ConformalQuantileCalibrator:
        q_idx = {k: i for i, k in enumerate(QUANTILE_KEYS)}
        y = np.asarray(y_cal, dtype="float64")
        qm = np.asarray(q_cal, dtype="float64")
        mask = np.isfinite(y) & np.isfinite(qm).all(axis=1)
        y, qm = y[mask], qm[mask]
        n = len(y)
        margins: dict[str, float] = {}
        for label, (lo_k, hi_k, nominal) in INTERVAL_SPECS.items():
            if n == 0:
                margins[label] = 0.0
                continue
            scores = np.maximum(qm[:, q_idx[lo_k]] - y, y - qm[:, q_idx[hi_k]])
            level = min(1.0, math.ceil((n + 1) * nominal) / n)
            margins[label] = float(np.quantile(scores, level))
        return cls(stat=stat, margins=margins, upper_bound=48.0 if stat == "min" else None)

    def adjust_intervals(self, q_matrix: np.ndarray) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        q_idx = {k: i for i, k in enumerate(QUANTILE_KEYS)}
        qm = np.asarray(q_matrix, dtype="float64")
        out: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        prev_lo: np.ndarray | None = None
        prev_hi: np.ndarray | None = None
        for label in ("50%", "80%", "90%", "95%"):
            lo_k, hi_k, _ = INTERVAL_SPECS[label]
            m = self.margins[label]
            lo = np.clip(qm[:, q_idx[lo_k]] - m, 0.0, self.upper_bound)
            hi = np.clip(qm[:, q_idx[hi_k]] + m, 0.0, self.upper_bound)
            hi = np.maximum(lo, hi)
            if prev_lo is not None and prev_hi is not None:
                lo = np.minimum(lo, prev_lo)
                hi = np.maximum(hi, prev_hi)
            prev_lo, prev_hi = lo, hi
            out[label] = (lo, hi)
        return out


# ---------------------------------------------------------------------------
# Calibration Metrics, Reliability Diagrams & Cluster Bootstrap by game_date
# ---------------------------------------------------------------------------

def _calibration_slope_intercept(p: np.ndarray, y: np.ndarray) -> tuple[float | None, float | None]:
    if len(p) < 20 or len(np.unique(y)) < 2:
        return None, None
    logits = _logit(p)

    def _nll(theta: np.ndarray) -> float:
        slope, intercept = theta
        q = _clip_prob(_sigmoid(slope * logits + intercept))
        return float(-np.mean(y * np.log(q) + (1.0 - y) * np.log(1.0 - q)))

    res = minimize(_nll, x0=np.array([1.0, 0.0]), method="BFGS")
    if not np.all(np.isfinite(res.x)):
        return None, None
    return round(float(res.x[0]), 4), round(float(res.x[1]), 4)


def _cluster_bootstrap_paired_score(
    dates: np.ndarray,
    loss_model: np.ndarray,
    loss_ref: np.ndarray,
    *,
    n_resamples: int = BOOTSTRAP_REPLICAS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, list[float] | None]:
    if len(dates) == 0:
        return {"score_ci95": None, "delta_ci95": None}
    unique_dates, inv = np.unique(dates, return_inverse=True)
    n_clusters = len(unique_dates)
    counts = np.bincount(inv, minlength=n_clusters).astype("float64")
    sum_m = np.bincount(inv, weights=loss_model, minlength=n_clusters)
    sum_r = np.bincount(inv, weights=loss_ref, minlength=n_clusters)

    rng = np.random.default_rng(seed)
    draws = rng.integers(0, n_clusters, size=(n_resamples, n_clusters))
    weights = np.zeros((n_resamples, n_clusters), dtype="float64")
    rows = np.repeat(np.arange(n_resamples), n_clusters)
    np.add.at(weights, (rows, draws.ravel()), 1.0)

    denom = weights @ counts
    s_boot = (weights @ sum_m) / denom
    d_boot = (weights @ (sum_m - sum_r)) / denom
    return {
        "score_ci95": [round(float(np.quantile(s_boot, 0.025)), 4), round(float(np.quantile(s_boot, 0.975)), 4)],
        "delta_ci95": [round(float(np.quantile(d_boot, 0.025)), 4), round(float(np.quantile(d_boot, 0.975)), 4)],
    }


def evaluate_probability_calibration(
    y_event: np.ndarray,
    p_pred: np.ndarray,
    *,
    p_ref_uncalibrated: np.ndarray | None = None,
    dates: Sequence[str] | None = None,
    n_bins: int = 10,
    bootstrap_replicas: int = BOOTSTRAP_REPLICAS,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    with_bootstrap: bool = True,
) -> dict[str, Any]:
    """Compute Brier, LogLoss, ECE, reliability diagram, bias, slope/intercept, and cluster-bootstrap CIs."""
    y = np.asarray(y_event, dtype="float64")
    p = _clip_prob(p_pred)
    mask = np.isfinite(y) & np.isfinite(p)
    if p_ref_uncalibrated is not None:
        p_ref = _clip_prob(p_ref_uncalibrated)
        mask &= np.isfinite(p_ref)
    else:
        p_ref = p

    n = int(mask.sum())
    if n == 0:
        return {"n": 0}

    y, p, p_ref = y[mask], p[mask], p_ref[mask]
    brier_vec = (p - y) ** 2
    brier_ref_vec = (p_ref - y) ** 2
    ll_vec = -(y * np.log(p) + (1.0 - y) * np.log(1.0 - p))
    ll_ref_vec = -(y * np.log(p_ref) + (1.0 - y) * np.log(1.0 - p_ref))

    # Documented uniform 10-bin reliability diagram and ECE
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    reliability: list[dict[str, Any]] = []
    ece = 0.0
    for b in range(n_bins):
        lo, hi = float(edges[b]), float(edges[b + 1])
        bm = (p >= lo) & (p <= hi if b == n_bins - 1 else p < hi)
        cnt = int(bm.sum())
        if cnt == 0:
            reliability.append({"bin": f"[{lo:.1f},{hi:.1f}]", "n": 0, "mean_pred": None, "empirical_rate": None, "gap": None})
            continue
        mp = float(np.mean(p[bm]))
        er = float(np.mean(y[bm]))
        gap = mp - er
        ece += (cnt / n) * abs(gap)
        reliability.append({
            "bin": f"[{lo:.1f},{hi:.1f}]",
            "n": cnt,
            "mean_pred": round(mp, 4),
            "empirical_rate": round(er, 4),
            "gap": round(gap, 4),
        })

    slope, intercept = _calibration_slope_intercept(p, y)
    brier = float(np.mean(brier_vec))
    logloss = float(np.mean(ll_vec))
    delta_brier = float(np.mean(brier_vec - brier_ref_vec))
    delta_ll = float(np.mean(ll_vec - ll_ref_vec))

    brier_boot = {"score_ci95": None, "delta_ci95": None}
    ll_boot = {"score_ci95": None, "delta_ci95": None}
    n_dates = 0
    if dates is not None:
        d_arr = np.asarray(dates)[mask]
        n_dates = len(np.unique(d_arr))
        if with_bootstrap and n_dates >= 2:
            brier_boot = _cluster_bootstrap_paired_score(
                d_arr, brier_vec, brier_ref_vec, n_resamples=bootstrap_replicas, seed=bootstrap_seed
            )
            ll_boot = _cluster_bootstrap_paired_score(
                d_arr, ll_vec, ll_ref_vec, n_resamples=bootstrap_replicas, seed=bootstrap_seed
            )

    return {
        "n": n,
        "n_dates": n_dates,
        "base_rate": round(float(np.mean(y)), 4),
        "mean_pred_prob": round(float(np.mean(p)), 4),
        "prob_bias": round(float(np.mean(p) - np.mean(y)), 4),
        "brier": round(brier, 4),
        "brier_ci95": brier_boot["score_ci95"],
        "delta_brier_vs_uncalibrated": round(delta_brier, 4),
        "delta_brier_ci95": brier_boot["delta_ci95"],
        "log_loss": round(logloss, 4),
        "log_loss_ci95": ll_boot["score_ci95"],
        "delta_log_loss_vs_uncalibrated": round(delta_ll, 4),
        "delta_log_loss_ci95": ll_boot["delta_ci95"],
        "ece_10bin": round(float(ece), 4),
        "calibration_slope": slope,
        "calibration_intercept": intercept,
        "reliability_bins": reliability,
    }


def evaluate_multiclass_line_calibration(
    y_true: np.ndarray,
    lines: np.ndarray,
    p_under: np.ndarray,
    p_push: np.ndarray,
    p_over: np.ndarray,
) -> dict[str, Any]:
    """Compute 3-class Brier and LogLoss (UNDER / PUSH / OVER) for integer lines."""
    y = np.asarray(y_true, dtype="float64")
    ln = np.asarray(lines, dtype="float64")
    pu = np.asarray(p_under, dtype="float64")
    pp = np.asarray(p_push, dtype="float64")
    po = np.asarray(p_over, dtype="float64")
    mask = np.isfinite(y) & np.isfinite(ln) & np.isfinite(pu) & np.isfinite(pp) & np.isfinite(po)
    n = int(mask.sum())
    if n == 0:
        return {"n": 0}
    y, ln, pu, pp, po = y[mask], ln[mask], pu[mask], pp[mask], po[mask]
    probs = np.column_stack([pu, pp, po])
    probs = np.clip(probs, _EPS, 1.0)
    probs = probs / probs.sum(axis=1, keepdims=True)

    obs_under = (y < ln).astype("float64")
    obs_push = np.isclose(y, ln, atol=1e-9).astype("float64")
    obs_over = (y > ln).astype("float64")
    targets = np.column_stack([obs_under, obs_push, obs_over])

    brier_mc = float(np.mean(np.sum((probs - targets) ** 2, axis=1)))
    logloss_mc = float(-np.mean(np.sum(targets * np.log(probs), axis=1)))
    return {
        "n": n,
        "multiclass_brier": round(brier_mc, 4),
        "multiclass_log_loss": round(logloss_mc, 4),
        "empirical_push_rate": round(float(np.mean(obs_push)), 4),
        "mean_pred_push_prob": round(float(np.mean(probs[:, 1])), 4),
        "empirical_over_rate": round(float(np.mean(obs_over)), 4),
        "mean_pred_over_prob": round(float(np.mean(probs[:, 2])), 4),
    }
