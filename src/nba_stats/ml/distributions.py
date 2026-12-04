"""Versioned predictive distributions, count models, joint composites, and proper scoring (Phase 1.6)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from pydantic import BaseModel, Field
from scipy.stats import nbinom, poisson

DISTRIBUTION_CONTRACT = "nba-dist-v1"
QUANTILE_LEVELS: tuple[float, ...] = (0.025, 0.05, 0.10, 0.25, 0.50, 0.75, 0.90, 0.95, 0.975)
QUANTILE_KEYS: tuple[str, ...] = ("q025", "q05", "q10", "q25", "q50", "q75", "q90", "q95", "q975")
INTERVAL_SPECS: dict[str, tuple[str, str, float]] = {
    "50%": ("q25", "q75", 0.50),
    "80%": ("q10", "q90", 0.80),
    "90%": ("q05", "q95", 0.90),
    "95%": ("q025", "q975", 0.95),
}
DISCRETE_STATS: frozenset[str] = frozenset(
    {"pts", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov", "pf", "fga", "ftm", "fg3m"}
)
COMPOSITES: dict[str, tuple[str, ...]] = {
    "pra": ("pts", "reb", "ast"),
    "pr": ("pts", "reb"),
    "pa": ("pts", "ast"),
    "ra": ("reb", "ast"),
}


class MarketProbabilities(BaseModel):
    """Experimental market event probabilities respecting integer PUSH vs half-point and DNP/VOID."""

    stat: str
    line: float
    is_integer_line: bool
    p_over: float
    p_under: float
    p_push: float
    conditioned_on_playing: bool = True
    dnp_void_separate: bool = True
    availability_status: str = "unknown"
    is_calibrated: bool = False
    note: str = (
        "Experimental distribution probabilities conditioned on playing (min > 0). "
        "DNP/VOID is separate from a realized zero stat; final calibration is Phase 1.7."
    )


class PredictiveDistribution(BaseModel):
    """Versioned predictive distribution contract (nba-dist-v1)."""

    contract_version: str = DISTRIBUTION_CONTRACT
    stat: str
    family: str
    model_id: str
    discrete: bool
    mean: float
    median: float
    std: float
    quantiles: dict[str, float]
    intervals: dict[str, list[float]]
    is_calibrated: bool = False
    conditioned_on_playing: bool = True
    minutes_uncertainty_note: str = (
        "Conditioned on playing; availability/DNP and overtime are tracked separately."
    )
    metadata: dict[str, Any] = Field(default_factory=dict)


def discrete_line_probabilities_from_samples(
    samples: np.ndarray,
    stat: str,
    line: float,
    *,
    discrete: bool = True,
    availability_status: str = "unknown",
) -> MarketProbabilities:
    """Compute coherent OVER/UNDER/PUSH probabilities from predictive samples."""
    arr = np.asarray(samples, dtype="float64")
    arr = arr[np.isfinite(arr)]
    if len(arr) == 0:
        raise ValueError("Cannot compute probabilities from empty samples.")

    is_int_line = discrete and math.isclose(line, round(line), abs_tol=1e-9)
    if discrete:
        vals = np.rint(np.clip(arr, 0.0, None))
        if is_int_line:
            k = round(line)
            p_over = float(np.mean(vals > k))
            p_push = float(np.mean(vals == k))
            p_under = float(np.mean(vals < k))
        else:
            p_over = float(np.mean(vals > line))
            p_push = 0.0
            p_under = float(np.mean(vals < line))
    else:
        p_over = float(np.mean(arr > line))
        p_push = 0.0
        p_under = float(np.mean(arr <= line))

    # Normalize floating rounding drift so p_over + p_under + p_push == 1.0
    total = p_over + p_under + p_push
    if total > 0:
        p_over, p_under, p_push = p_over / total, p_under / total, p_push / total

    r_over = round(p_over, 6)
    r_push = round(p_push, 6)
    r_under = round(max(0.0, 1.0 - r_over - r_push), 6)

    return MarketProbabilities(
        stat=stat,
        line=float(line),
        is_integer_line=is_int_line,
        p_over=r_over,
        p_under=r_under,
        p_push=r_push,
        availability_status=availability_status,
    )


def discrete_line_probabilities_from_pmf(
    pmf: np.ndarray,
    stat: str,
    line: float,
    *,
    availability_status: str = "unknown",
) -> MarketProbabilities:
    """Exact OVER/UNDER/PUSH probabilities from a discrete count PMF on k = 0..K."""
    probs = np.asarray(pmf, dtype="float64")
    probs = np.clip(probs, 0.0, 1.0)
    probs = probs / probs.sum()
    k_vals = np.arange(len(probs))
    is_int_line = math.isclose(line, round(line), abs_tol=1e-9)
    if is_int_line:
        k = round(line)
        p_over = float(probs[k_vals > k].sum())
        p_push = float(probs[k]) if 0 <= k < len(probs) else 0.0
        p_under = float(probs[k_vals < k].sum())
    else:
        p_over = float(probs[k_vals > line].sum())
        p_push = 0.0
        p_under = float(probs[k_vals < line].sum())
    total = p_over + p_under + p_push
    if total > 0:
        p_over, p_under, p_push = p_over / total, p_under / total, p_push / total
    r_over = round(p_over, 6)
    r_push = round(p_push, 6)
    r_under = round(max(0.0, 1.0 - r_over - r_push), 6)

    return MarketProbabilities(
        stat=stat,
        line=float(line),
        is_integer_line=is_int_line,
        p_over=r_over,
        p_under=r_under,
        p_push=r_push,
        availability_status=availability_status,
    )


def distribution_from_samples(
    samples: np.ndarray,
    *,
    stat: str,
    family: str,
    model_id: str,
    discrete: bool | None = None,
    metadata: dict[str, Any] | None = None,
) -> PredictiveDistribution:
    """Summarize predictive samples into the versioned PredictiveDistribution contract."""
    is_disc = stat in DISCRETE_STATS if discrete is None else discrete
    arr = np.asarray(samples, dtype="float64")
    arr = np.clip(arr[np.isfinite(arr)], 0.0, 48.0 if stat == "min" else None)
    if is_disc:
        arr = np.rint(arr)
    q_vals = np.quantile(arr, QUANTILE_LEVELS)
    q_map = {k: round(float(v), 4) for k, v in zip(QUANTILE_KEYS, q_vals, strict=True)}
    intervals = {
        label: [q_map[lo], q_map[hi]] for label, (lo, hi, _) in INTERVAL_SPECS.items()
    }
    return PredictiveDistribution(
        stat=stat,
        family=family,
        model_id=model_id,
        discrete=is_disc,
        mean=round(float(np.mean(arr)), 4),
        median=round(float(np.median(arr)), 4),
        std=round(float(np.std(arr)), 4),
        quantiles=q_map,
        intervals=intervals,
        metadata=metadata or {},
    )


def distribution_from_quantiles(
    q_values: Sequence[float],
    *,
    stat: str,
    family: str,
    model_id: str,
    mean_estimate: float | None = None,
    discrete: bool | None = None,
    metadata: dict[str, Any] | None = None,
) -> PredictiveDistribution:
    """Build PredictiveDistribution from monotone-rearranged quantile predictions."""
    is_disc = stat in DISCRETE_STATS if discrete is None else discrete
    arr = np.maximum.accumulate(np.clip(np.asarray(q_values, dtype="float64"), 0.0, 48.0 if stat == "min" else None))
    q_map = {k: round(float(v), 4) for k, v in zip(QUANTILE_KEYS, arr, strict=True)}
    intervals = {label: [q_map[lo], q_map[hi]] for label, (lo, hi, _) in INTERVAL_SPECS.items()}
    median_val = q_map["q50"]
    mean_val = round(float(mean_estimate), 4) if mean_estimate is not None else round(float(np.mean(arr)), 4)
    # Approximate std from IQR / 1.349 when only quantiles are available
    iqr_std = round(float((q_map["q75"] - q_map["q25"]) / 1.349), 4)
    return PredictiveDistribution(
        stat=stat,
        family=family,
        model_id=model_id,
        discrete=is_disc,
        mean=mean_val,
        median=median_val,
        std=max(0.0, iqr_std),
        quantiles=q_map,
        intervals=intervals,
        metadata=metadata or {},
    )


@dataclass
class EmpiricalResidualModel:
    """Causal empirical OOF residual distribution (homoscedastic)."""

    stat: str
    residuals: np.ndarray
    upper_bound: float | None = None

    @classmethod
    def fit(cls, y_true: np.ndarray, y_pred: np.ndarray, stat: str) -> EmpiricalResidualModel:
        mask = np.isfinite(y_true) & np.isfinite(y_pred)
        res = np.asarray(y_true[mask] - y_pred[mask], dtype="float64")
        return cls(stat=stat, residuals=res, upper_bound=48.0 if stat == "min" else None)

    def predict_quantiles(self, y_pred: np.ndarray) -> np.ndarray:
        """Return (N, len(QUANTILE_LEVELS)) quantile matrix."""
        q_res = np.quantile(self.residuals, QUANTILE_LEVELS)
        out = y_pred[:, None] + q_res[None, :]
        out = np.clip(out, 0.0, self.upper_bound)
        return np.maximum.accumulate(out, axis=1)

    def predict_samples(self, y_pred_scalar: float, max_samples: int = 500, seed: int = 20261204) -> np.ndarray:
        rng = np.random.default_rng(seed)
        pool = self.residuals
        if len(pool) > max_samples:
            pool = rng.choice(pool, size=max_samples, replace=False)
        return np.clip(y_pred_scalar + pool, 0.0, self.upper_bound)


@dataclass
class HeteroscedasticResidualModel:
    """Variable-dispersion OOF residual model conditioned on predicted minutes and role."""

    stat: str
    bin_edges: np.ndarray
    bin_scales: np.ndarray
    role_multipliers: dict[str, float]
    global_scale: float
    std_residuals: np.ndarray
    upper_bound: float | None = None

    @classmethod
    def fit(
        cls,
        y_true: np.ndarray,
        y_pred: np.ndarray,
        pred_min: np.ndarray,
        roles: Sequence[str],
        stat: str,
        n_bins: int = 5,
        shrinkage_n: float = 30.0,
    ) -> HeteroscedasticResidualModel:
        mask = np.isfinite(y_true) & np.isfinite(y_pred) & np.isfinite(pred_min)
        res = np.asarray(y_true[mask] - y_pred[mask], dtype="float64")
        pmin = np.asarray(pred_min[mask], dtype="float64")
        role_arr = np.asarray(roles)[mask]

        abs_res = np.abs(res)
        global_scale = max(0.15, float(np.mean(abs_res)))
        quantiles = np.linspace(0.0, 1.0, n_bins + 1)
        edges = np.unique(np.quantile(pmin, quantiles))
        if len(edges) < 2:
            edges = np.array([0.0, 48.0])
        edges[0] = -1e9
        edges[-1] = 1e9

        bin_ids = np.clip(np.digitize(pmin, edges) - 1, 0, len(edges) - 2)
        bin_scales = np.full(len(edges) - 1, global_scale, dtype="float64")
        for b in range(len(bin_scales)):
            bm = bin_ids == b
            cnt = int(bm.sum())
            if cnt > 0:
                bin_scales[b] = max(
                    0.15,
                    (float(abs_res[bm].sum()) + shrinkage_n * global_scale) / (cnt + shrinkage_n),
                )

        base_scale = bin_scales[bin_ids]
        rel = abs_res / base_scale
        role_mults: dict[str, float] = {}
        for rname in ("established", "returning", "transfer", "cold_start"):
            rm = role_arr == rname
            cnt = int(rm.sum())
            if cnt > 0:
                role_mults[rname] = float(
                    np.clip((float(rel[rm].sum()) + shrinkage_n * 1.0) / (cnt + shrinkage_n), 0.7, 1.6)
                )
            else:
                role_mults[rname] = 1.0

        row_scales = np.array(
            [base_scale[i] * role_mults.get(str(role_arr[i]), 1.0) for i in range(len(res))],
            dtype="float64",
        )
        std_res = res / np.maximum(row_scales, 0.15)
        return cls(
            stat=stat,
            bin_edges=edges,
            bin_scales=bin_scales,
            role_multipliers=role_mults,
            global_scale=global_scale,
            std_residuals=std_res,
            upper_bound=48.0 if stat == "min" else None,
        )

    def predict_scales(self, pred_min: np.ndarray, roles: Sequence[str]) -> np.ndarray:
        pmin = np.asarray(pred_min, dtype="float64")
        bin_ids = np.clip(np.digitize(pmin, self.bin_edges) - 1, 0, len(self.bin_scales) - 1)
        base = self.bin_scales[bin_ids]
        mult = np.array([self.role_multipliers.get(str(r), 1.0) for r in roles], dtype="float64")
        return np.maximum(base * mult, 0.15)

    def predict_quantiles(self, y_pred: np.ndarray, pred_min: np.ndarray, roles: Sequence[str]) -> np.ndarray:
        scales = self.predict_scales(pred_min, roles)
        q_z = np.quantile(self.std_residuals, QUANTILE_LEVELS)
        out = y_pred[:, None] + scales[:, None] * q_z[None, :]
        out = np.clip(out, 0.0, self.upper_bound)
        return np.maximum.accumulate(out, axis=1)


@dataclass
class DiscreteCountModel:
    """Causal discrete count distribution: Poisson, Negative Binomial, or Zero-Inflated NB."""

    stat: str
    family: str  # "count_poisson", "count_negbin", "count_zinb"
    alpha: float = 0.0  # NB overdispersion: Var = mu + alpha * mu^2
    zero_inflation: float = 0.0  # Excess zero probability pi_0 in [0, 0.8]
    max_k: int = 35

    @classmethod
    def fit(cls, y_true: np.ndarray, mu_pred: np.ndarray, stat: str, family: str) -> DiscreteCountModel:
        mask = np.isfinite(y_true) & np.isfinite(mu_pred)
        y = np.rint(np.clip(y_true[mask], 0.0, None))
        mu = np.clip(mu_pred[mask], 1e-3, None)
        max_mu = float(np.max(mu)) if len(mu) else 10.0
        max_k = max(
            25,
            int(np.max(y)) + 15 if len(y) else 25,
            math.ceil(max_mu + 8.0 * math.sqrt(max_mu + 1.0)),
        )

        if family == "count_poisson":
            return cls(stat=stat, family=family, alpha=0.0, zero_inflation=0.0, max_k=max_k)

        # Method-of-moments overdispersion strictly from OOF residuals: E[(y - mu)^2 - mu] / E[mu^2]
        sq_err = (y - mu) ** 2
        denom = float(np.mean(mu ** 2))
        alpha = max(0.0, float(np.mean(sq_err - mu)) / denom) if denom > 0 else 0.0
        alpha = min(alpha, 5.0)

        pi_0 = 0.0
        if family == "count_zinb" and len(y) > 0:
            obs_zero = float(np.mean(y == 0))
            if alpha > 1e-6:
                r = 1.0 / alpha
                p_nb = r / (r + mu)
                exp_zero = float(np.mean(p_nb ** r))
            else:
                exp_zero = float(np.mean(np.exp(-mu)))
            if obs_zero > exp_zero and exp_zero < 0.99:
                pi_0 = float(np.clip((obs_zero - exp_zero) / (1.0 - exp_zero), 0.0, 0.8))

        return cls(stat=stat, family=family, alpha=alpha, zero_inflation=pi_0, max_k=max_k)

    def pmf_for_mu(self, mu: float) -> np.ndarray:
        k = np.arange(self.max_k + 1)
        m = max(1e-4, float(mu))
        if self.family == "count_poisson" or self.alpha <= 1e-6:
            base = poisson.pmf(k, m)
        else:
            r = 1.0 / self.alpha
            p = r / (r + m)
            base = nbinom.pmf(k, r, p)
        if self.zero_inflation > 0:
            probs = (1.0 - self.zero_inflation) * base
            probs[0] += self.zero_inflation
        else:
            probs = base
        total = float(probs.sum())
        return probs / total if total > 0 else np.eye(1, len(k))[0]

    def predict_quantiles_and_pmfs(self, mu_pred: np.ndarray) -> tuple[np.ndarray, list[np.ndarray]]:
        n = len(mu_pred)
        q_mat = np.zeros((n, len(QUANTILE_LEVELS)), dtype="float64")
        pmfs: list[np.ndarray] = []
        for i, m in enumerate(mu_pred):
            pmf = self.pmf_for_mu(float(m))
            pmfs.append(pmf)
            cdf = np.cumsum(pmf)
            for j, q in enumerate(QUANTILE_LEVELS):
                q_mat[i, j] = float(np.searchsorted(cdf, q))
        return q_mat, pmfs


@dataclass
class JointCompositeResidualModel:
    """Preserves within-player dependence between PTS, REB, and AST via joint OOF residual vectors."""

    residuals_3d: np.ndarray  # shape (M, 3) for (pts, reb, ast)
    scales_pts: HeteroscedasticResidualModel
    scales_reb: HeteroscedasticResidualModel
    scales_ast: HeteroscedasticResidualModel
    std_residuals_3d: np.ndarray  # shape (M, 3)

    @classmethod
    def fit(
        cls,
        y_pts: np.ndarray,
        p_pts: np.ndarray,
        y_reb: np.ndarray,
        p_reb: np.ndarray,
        y_ast: np.ndarray,
        p_ast: np.ndarray,
        pred_min: np.ndarray,
        roles: Sequence[str],
    ) -> JointCompositeResidualModel:
        mask = (
            np.isfinite(y_pts) & np.isfinite(p_pts)
            & np.isfinite(y_reb) & np.isfinite(p_reb)
            & np.isfinite(y_ast) & np.isfinite(p_ast)
            & np.isfinite(pred_min)
        )
        res_3d = np.column_stack([
            y_pts[mask] - p_pts[mask],
            y_reb[mask] - p_reb[mask],
            y_ast[mask] - p_ast[mask],
        ])
        s_pts = HeteroscedasticResidualModel.fit(y_pts, p_pts, pred_min, roles, "pts")
        s_reb = HeteroscedasticResidualModel.fit(y_reb, p_reb, pred_min, roles, "reb")
        s_ast = HeteroscedasticResidualModel.fit(y_ast, p_ast, pred_min, roles, "ast")

        r_sub = [roles[i] for i in range(len(roles)) if mask[i]]
        pm_sub = pred_min[mask]
        std_3d = np.column_stack([
            res_3d[:, 0] / s_pts.predict_scales(pm_sub, r_sub),
            res_3d[:, 1] / s_reb.predict_scales(pm_sub, r_sub),
            res_3d[:, 2] / s_ast.predict_scales(pm_sub, r_sub),
        ])
        return cls(
            residuals_3d=res_3d,
            scales_pts=s_pts,
            scales_reb=s_reb,
            scales_ast=s_ast,
            std_residuals_3d=std_3d,
        )

    def predict_composite_quantiles(
        self,
        p_pts: np.ndarray,
        p_reb: np.ndarray,
        p_ast: np.ndarray,
        pred_min: np.ndarray,
        roles: Sequence[str],
        *,
        heteroscedastic: bool = True,
        independent_ablation: bool = False,
        n_draws: int = 400,
        seed: int = 20261204,
    ) -> dict[str, np.ndarray]:
        """Generate coherent composite quantiles preserving (PTS, REB, AST) dependence."""
        rng = np.random.default_rng(seed)
        m = len(self.std_residuals_3d)
        idx = rng.integers(0, m, size=n_draws)
        if independent_ablation:
            idx_r = rng.integers(0, m, size=n_draws)
            idx_a = rng.integers(0, m, size=n_draws)
        else:
            idx_r = idx
            idx_a = idx

        n = len(p_pts)
        sc_p = self.scales_pts.predict_scales(pred_min, roles) if heteroscedastic else np.ones(n)
        sc_r = self.scales_reb.predict_scales(pred_min, roles) if heteroscedastic else np.ones(n)
        sc_a = self.scales_ast.predict_scales(pred_min, roles) if heteroscedastic else np.ones(n)

        pool = self.std_residuals_3d if heteroscedastic else self.residuals_3d
        zp, zr, za = pool[idx, 0], pool[idx_r, 1], pool[idx_a, 2]

        draws_pts = np.clip(p_pts[:, None] + sc_p[:, None] * zp[None, :], 0.0, None)
        draws_reb = np.clip(p_reb[:, None] + sc_r[:, None] * zr[None, :], 0.0, None)
        draws_ast = np.clip(p_ast[:, None] + sc_a[:, None] * za[None, :], 0.0, None)

        comp_draws = {
            "pra": draws_pts + draws_reb + draws_ast,
            "pr": draws_pts + draws_reb,
            "pa": draws_pts + draws_ast,
            "ra": draws_reb + draws_ast,
        }
        return {
            comp: np.quantile(mat, QUANTILE_LEVELS, axis=1).T
            for comp, mat in comp_draws.items()
        }


# ---------------------------------------------------------------------------
# Proper Scoring Rules: Pinball Loss, CRPS, Coverage, Width, Brier, Log Loss
# ---------------------------------------------------------------------------

def pinball_loss(y_true: np.ndarray, q_pred: np.ndarray, alpha: float) -> float:
    diff = y_true - q_pred
    return float(np.mean(np.maximum(alpha * diff, (alpha - 1.0) * diff)))


def crps_from_quantiles(y_true: np.ndarray, q_matrix: np.ndarray) -> float:
    """Proper trapezoidal integration of CRPS = 2 * integral_0^1 Pinball(q) dq on non-uniform quantiles."""
    losses = np.array(
        [pinball_loss(y_true, q_matrix[:, j], q) for j, q in enumerate(QUANTILE_LEVELS)],
        dtype="float64",
    )
    # Include boundary endpoints q=0 and q=1 where pinball loss -> 0
    qs = np.concatenate([[0.0], np.asarray(QUANTILE_LEVELS, dtype="float64"), [1.0]])
    ls = np.concatenate([[0.0], losses, [0.0]])
    return float(2.0 * np.trapezoid(ls, qs))


def crps_from_pmfs(y_true: np.ndarray, pmfs: Sequence[np.ndarray]) -> float:
    """Exact discrete CRPS = sum_k (F(k) - 1{k >= y})^2."""
    total = 0.0
    for y_val, pmf in zip(y_true, pmfs, strict=True):
        cdf = np.cumsum(pmf)
        k = np.arange(len(pmf))
        indicator = (k >= y_val).astype("float64")
        total += float(np.sum((cdf - indicator) ** 2))
    return total / len(y_true) if len(y_true) else float("nan")


def evaluate_distribution_predictions(
    y_true: np.ndarray,
    q_matrix: np.ndarray,
    *,
    stat: str,
    mean_pred: np.ndarray | None = None,
    pmfs: Sequence[np.ndarray] | None = None,
    threshold_lines: np.ndarray | None = None,
) -> dict[str, Any]:
    """Compute Pinball Loss, CRPS, 50/80/90/95% coverage & width, bias, and preliminary Brier/LogLoss."""
    y = np.asarray(y_true, dtype="float64")
    qm = np.asarray(q_matrix, dtype="float64")
    mask = np.isfinite(y) & np.isfinite(qm).all(axis=1)
    if mean_pred is not None:
        mask &= np.isfinite(mean_pred)
    n = int(mask.sum())
    if n == 0:
        return {"n": 0}

    y = y[mask]
    qm = qm[mask]
    q_idx = {k: i for i, k in enumerate(QUANTILE_KEYS)}

    pinball_by_q = {
        k: round(pinball_loss(y, qm[:, i], q), 4)
        for i, (k, q) in enumerate(zip(QUANTILE_KEYS, QUANTILE_LEVELS, strict=True))
    }
    mean_pinball = round(float(np.mean(list(pinball_by_q.values()))), 4)
    crps_val = (
        crps_from_pmfs(y, [pmfs[i] for i in range(len(pmfs)) if mask[i]])
        if pmfs is not None
        else crps_from_quantiles(y, qm)
    )

    intervals_out: dict[str, dict[str, float]] = {}
    for label, (lo_k, hi_k, nominal) in INTERVAL_SPECS.items():
        lo = qm[:, q_idx[lo_k]]
        hi = qm[:, q_idx[hi_k]]
        cov = float(np.mean((y >= lo) & (y <= hi)))
        width = float(np.mean(hi - lo))
        intervals_out[label] = {
            "nominal": nominal,
            "coverage": round(cov, 4),
            "calibration_error": round(cov - nominal, 4),
            "mean_width": round(width, 4),
        }

    median_pred = qm[:, q_idx["q50"]]
    mean_arr = mean_pred[mask] if mean_pred is not None else median_pred
    out: dict[str, Any] = {
        "n": n,
        "mean_pinball_loss": mean_pinball,
        "crps": round(float(crps_val), 4),
        "median_mae": round(float(np.mean(np.abs(median_pred - y))), 4),
        "mean_bias": round(float(np.mean(mean_arr - y)), 4),
        "median_bias": round(float(np.mean(median_pred - y)), 4),
        "pinball_by_quantile": pinball_by_q,
        "intervals": intervals_out,
    }

    # Preliminary Brier & Log Loss on well-defined half-point threshold events (experimental, uncalibrated)
    if threshold_lines is not None:
        lines = np.asarray(threshold_lines, dtype="float64")[mask]
        event_over = (y > lines).astype("float64")
        if pmfs is not None:
            sub_pmfs = [pmfs[i] for i in range(len(pmfs)) if mask[i]]
            p_over = np.array(
                [
                    discrete_line_probabilities_from_pmf(pmf, stat, float(ln)).p_over
                    for pmf, ln in zip(sub_pmfs, lines, strict=True)
                ],
                dtype="float64",
            )
        else:
            # Interpolate CDF at line from the 9 predicted quantiles
            p_over = np.empty(n, dtype="float64")
            q_arr = np.asarray(QUANTILE_LEVELS, dtype="float64")
            for i in range(n):
                cdf_at_line = float(np.interp(lines[i], qm[i], q_arr, left=0.01, right=0.99))
                p_over[i] = 1.0 - cdf_at_line
        p_clip = np.clip(p_over, 1e-4, 1.0 - 1e-4)
        brier = float(np.mean((p_clip - event_over) ** 2))
        logloss = float(-np.mean(event_over * np.log(p_clip) + (1.0 - event_over) * np.log(1.0 - p_clip)))
        out["preliminary_event_over"] = {
            "is_calibrated": False,
            "base_rate": round(float(np.mean(event_over)), 4),
            "mean_pred_prob": round(float(np.mean(p_clip)), 4),
            "brier_score": round(brier, 4),
            "log_loss": round(logloss, 4),
        }

    return out
