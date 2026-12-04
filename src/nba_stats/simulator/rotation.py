"""Availability-aware, bounded allocation for versioned model projections."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from math import floor, isfinite
from typing import Literal

import pandas as pd

from nba_stats.simulator.schemas import ShapDriver, StatProjection

Availability = Literal["unknown", "confirmed_out", "hypothetical_out", "confirmed_available"]
ROTATION_POLICY = "regulation-rotation-v1"
COMPOSITES = {"pra": ("pts", "reb", "ast"), "pr": ("pts", "reb"), "pa": ("pts", "ast"), "ra": ("reb", "ast")}


@dataclass(frozen=True)
class PositionEvidence:
    team_id: int
    position: Literal["G", "F", "C"]
    available_at: datetime

    def applies(self, team_id: int, cutoff: datetime) -> bool:
        return self.team_id == team_id and self.available_at.utcoffset() is not None and self.available_at <= cutoff


@dataclass(frozen=True)
class RotationPlayer:
    player_id: int
    prediction: StatProjection
    availability: Availability = "unknown"
    role: Literal["established", "returning", "transfer", "cold_start"] = "established"
    position: str | None = None

    @property
    def unavailable(self) -> bool:
        return self.availability in {"confirmed_out", "hypothetical_out"}


@dataclass(frozen=True)
class RotationAllocation:
    regulation: dict[int, float]
    overtime: dict[int, float]
    projections: dict[int, StatProjection]
    complete_requested: bool
    status: Literal["complete", "incomplete", "insufficient_eligible_players"]
    unallocated_regulation: float
    unallocated_overtime: float
    overtime_periods: int
    budget_applied: bool
    excess_regulation: float

    def summary(self) -> dict:
        return {
            "policy": ROTATION_POLICY,
            "complete_requested": self.complete_requested,
            "status": self.status,
            "unallocated_regulation": self.unallocated_regulation,
            "unallocated_overtime": self.unallocated_overtime,
            "overtime_periods": self.overtime_periods,
            "budget_applied": self.budget_applied,
            "excess_regulation": self.excess_regulation,
        }


@dataclass(frozen=True)
class RotationOptions:
    complete: bool = False
    overtime_periods: int = 0
    apply_budget: bool = True
    role_bias: bool = True
    neutral: bool = False
    include_wowy: bool = True
    include_absence_features: bool = True
    enforce_out: bool = True


@dataclass(frozen=True)
class ProjectedRotation:
    allocation: RotationAllocation
    conditional: dict[int, StatProjection]
    availability: dict[int, Availability]
    roles: dict[int, str]
    features: pd.DataFrame
    wowy: dict[int, dict]
    drivers: dict[int, list[ShapDriver]]

    def player_minutes(self, player_id: int) -> dict:
        return {
            "availability": self.availability[player_id],
            "role": self.roles[player_id],
            "conditional": float(self.features.loc[player_id, "pred_min"]),
            "regulation": self.allocation.regulation[player_id],
            "overtime": self.allocation.overtime[player_id],
        }


def _share(total: int, capacities: Mapping[int, int], weights: Mapping[int, float]) -> dict[int, int]:
    """Bounded weighted allocation in hundredths with deterministic remainder."""
    result = dict.fromkeys(capacities, 0)
    remaining = min(total, sum(capacities.values()))
    while remaining:
        active = [pid for pid, cap in capacities.items() if result[pid] < cap]
        mass = sum(weights[pid] for pid in active)
        raw = {
            pid: remaining * (weights[pid] / mass if mass else 1 / len(active))
            for pid in active
        }
        assigned = 0
        for pid, share in raw.items():
            add = min(capacities[pid] - result[pid], floor(share))
            result[pid] += add
            assigned += add
        remaining -= assigned
        if not assigned:
            for pid in sorted(active, key=lambda pid: (-raw[pid], pid))[:remaining]:
                result[pid] += 1
                remaining -= 1
    return result


def _at_minutes(prediction: StatProjection, minutes: float) -> StatProjection:
    """Apply minutes exposure once, preserving composite identities."""
    if prediction.min <= 0:
        multiplier = 0.0
    else:
        multiplier = minutes / prediction.min
    stats = {
        key: round(value * multiplier, 2)
        for key, value in prediction.model_dump().items()
        if key != "min" and key not in COMPOSITES
    }
    for key, parts in COMPOSITES.items():
        stats[key] = round(sum(stats[part] for part in parts), 2)
    return StatProjection(min=minutes, **stats)


def allocate_rotation(
    players: list[RotationPlayer], *, complete: bool = False, overtime_periods: int = 0,
    apply_budget: bool = True, role_bias: bool = True,
) -> RotationAllocation:
    if not isinstance(overtime_periods, int) or isinstance(overtime_periods, bool) or overtime_periods < 0:
        raise ValueError("Overtime must be a nonnegative count of five-minute periods.")
    if len({row.player_id for row in players}) != len(players):
        raise ValueError("Rotation player IDs must be unique.")
    if any(not isfinite(row.prediction.min) or not 0 <= row.prediction.min <= 48 for row in players):
        raise ValueError("Conditional regulation minutes must be finite and between 0 and 48.")
    active = [row for row in players if not row.unavailable]
    feasible = apply_budget and complete and len(active) >= 5
    regulation = {row.player_id: 0 if row.unavailable else round(row.prediction.min * 100) for row in players}
    overtime = dict.fromkeys(regulation, 0)
    total = sum(regulation.values())
    if apply_budget and total > 24_000:
        regulation.update(_share(24_000, regulation, regulation))
    if feasible:
        vacancy_by_position: dict[str, float] = {}
        for row in players:
            if row.unavailable and row.position:
                vacancy_by_position[row.position] = vacancy_by_position.get(row.position, 0) + row.prediction.min
        factors = {"established": 1.0, "returning": 0.55, "transfer": 0.65, "cold_start": 0.5}
        weights = {
            row.player_id: max(1.0, row.prediction.min) * (factors[row.role] if role_bias else 1.0)
            * (1.0 + min(1.0, vacancy_by_position.get(row.position or "", 0) / 48))
            for row in active
        }
        additions = _share(
            max(0, 24_000 - sum(regulation.values())),
            {row.player_id: 4_800 - regulation[row.player_id] for row in active},
            weights,
        )
        for pid, extra in additions.items():
            regulation[pid] += extra
        if overtime_periods:
            overtime.update(_share(
                2_500 * overtime_periods,
                {row.player_id: 500 * overtime_periods for row in active},
                {row.player_id: regulation[row.player_id] for row in active},
            ))
    reg_minutes = {pid: value / 100 for pid, value in regulation.items()}
    ot_minutes = {pid: value / 100 for pid, value in overtime.items()}
    return RotationAllocation(
        regulation=reg_minutes,
        overtime=ot_minutes,
        projections={
            row.player_id: _at_minutes(row.prediction, (regulation[row.player_id] + overtime[row.player_id]) / 100)
            for row in players
        },
        complete_requested=complete,
        status="complete" if feasible else "insufficient_eligible_players" if complete and apply_budget else "incomplete",
        unallocated_regulation=max(0, 24_000 - sum(regulation.values())) / 100,
        unallocated_overtime=(2_500 * overtime_periods - sum(overtime.values())) / 100,
        overtime_periods=overtime_periods,
        budget_applied=apply_budget,
        excess_regulation=max(0, sum(regulation.values()) - 24_000) / 100,
    )


def balanced_wowy(raw_delta: float | None, n_with: int, n_without: int, prior_games: float) -> float | None:
    """Experimental diagnostic with support from both groups and a neutral prior."""
    support = min(n_with, n_without)
    if raw_delta is None or support <= 0 or not isfinite(raw_delta):
        return None
    if not isfinite(prior_games) or prior_games <= 0:
        raise ValueError("WOWY prior must be positive and finite.")
    return raw_delta * support / (support + prior_games)
