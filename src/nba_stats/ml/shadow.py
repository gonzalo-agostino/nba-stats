"""Shadow mode comparison, per-stat selection, and prospective grading (Phase 1.5)."""

from __future__ import annotations

import itertools
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import duckdb
import numpy as np

from nba_stats.api.paper_trading import is_synthetic_game_id
from nba_stats.data.prediction_history import (
    append_prediction_run,
    deterministic_prediction_id,
    publish_prediction_availability,
)
from nba_stats.data.temporal_integrity import evaluate_game_pregame_policy
from nba_stats.features.unified import PregameContext
from nba_stats.ml.calibration import (
    evaluate_multiclass_line_calibration,
    evaluate_probability_calibration,
)
from nba_stats.ml.phase14_evaluation import (
    BOOTSTRAP_REPLICAS,
    BOOTSTRAP_SEED,
    cluster_bootstrap_mae_and_delta,
)
from nba_stats.ml.registry import ModelRegistryEntry, load_registry, resolve_stat_policy
from nba_stats.ml.rotation_evaluation import COMPOSITES, historical_baselines
from nba_stats.simulator.rotation import RotationOptions
from nba_stats.simulator.what_if import WhatIfSimulator

SHADOW_SOURCE = "shadow_candidate"
EVALUATION_PROTOCOL_VERSION = "shadow-eval-v1"
PROSPECTIVE_MIN_DATES = 14
PROSPECTIVE_TARGET_ROWS = 2000
PRELIMINARY_MIN_GAMES = 10
PRELIMINARY_MIN_PAIRED_ROWS = 100
FORMAL_MIN_GAMES = 30
FORMAL_MIN_PAIRED_ROWS = 300
DEFAULT_PRACTICAL_IMPROVEMENT_PCT = 2.0
DEDUP_RULE = "latest_valid_pregame_cutoff_before_tipoff"
SHADOW_STATS: tuple[str, ...] = (
    "min", "pts", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov", "pf", "fga", "ftm",
)
CORE_EVAL_STATS: tuple[str, ...] = (
    "min", "pts", "reb", "ast", "pra", "pr", "pa", "ra",
)
FLAGSHIP_EVAL_STATS: tuple[str, ...] = ("pts", "pra", "min")
CORE_STAT_WEIGHTS: dict[str, float] = {stat: 1.0 / len(CORE_EVAL_STATS) for stat in CORE_EVAL_STATS}
_TIE_TOL = 1e-9
_SHADOW_RUN_NAMESPACE = uuid.UUID("c7f92b41-4e8a-4d15-9c31-8b2a6e1f0d44")


def _to_utc(dt: datetime | str | None) -> datetime | None:
    if dt is None:
        return None
    if isinstance(dt, str):
        raw = dt.strip()
        if not raw:
            return None
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        parsed = datetime.fromisoformat(normalized)
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


@dataclass(frozen=True)
class OfficialGameRecord:
    game_id: str
    game_date: str
    home_team_id: int | None
    away_team_id: int | None
    finalized: bool
    has_partial_boxscore: bool


@dataclass(frozen=True)
class ResolvedShadowGame:
    raw_game_id: str
    resolved_game_id: str | None
    canonical_matchup_key: str
    canonical_cluster_id: str
    resolution_status: str
    is_synthetic: bool
    is_finalized: bool


def _canonical_matchup_key(
    game_date: str,
    raw_game_id: str,
    team_id: int | None,
    opponent_team_id: int | None,
    resolved_game_id: str | None = None,
) -> str:
    """Stable matchup key that unifies early synthetic `espn_*` and later official NBA game IDs."""
    gdate = str(game_date)[:10]
    if team_id is not None and opponent_team_id is not None and team_id > 0 and opponent_team_id > 0:
        lo, hi = sorted((int(team_id), int(opponent_team_id)))
        return f"{gdate}|teams:{lo}:{hi}"
    eff_gid = resolved_game_id or raw_game_id
    return f"{gdate}|gid:{eff_gid}"


def _build_official_game_index(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    """Build read-only lookup maps of official NBA games, boxscore finality, and team minutes."""
    partial_flags: dict[str, bool] = {}
    log_teams_by_game: dict[str, set[int]] = {}
    log_dates_by_game: dict[str, set[str]] = {}
    team_min_map: dict[tuple[str, int], float] = {}
    player_logs_by_game_player: dict[tuple[str, int], dict[str, float | None]] = {}

    log_rows = con.execute(
        """
        SELECT
            game_id,
            game_date::VARCHAR,
            team_id,
            player_id,
            wl,
            min,
            pts,
            reb,
            ast,
            stl,
            blk,
            tov,
            pf,
            fga,
            ftm
        FROM player_game_logs
        """
    ).fetchall()
    for row in log_rows:
        gid = str(row[0] or "").strip()
        if not gid or is_synthetic_game_id(gid):
            continue
        gdate = str(row[1])[:10] if row[1] is not None else ""
        tid = int(row[2]) if row[2] is not None else -1
        pid = int(row[3])
        wl = str(row[4] or "").strip().upper()
        if wl not in {"W", "L"}:
            partial_flags[gid] = True
        else:
            partial_flags.setdefault(gid, False)
        if tid > 0:
            log_teams_by_game.setdefault(gid, set()).add(tid)
            team_min_map[(gid, tid)] = team_min_map.get((gid, tid), 0.0) + float(row[5] or 0.0)
        if gdate:
            log_dates_by_game.setdefault(gid, set()).add(gdate)
        pts_v, reb_v, ast_v = row[6], row[7], row[8]
        actuals: dict[str, float | None] = {
            "min": float(row[5]) if row[5] is not None else None,
            "pts": float(pts_v) if pts_v is not None else None,
            "reb": float(reb_v) if reb_v is not None else None,
            "ast": float(ast_v) if ast_v is not None else None,
            "stl": float(row[9]) if row[9] is not None else None,
            "blk": float(row[10]) if row[10] is not None else None,
            "tov": float(row[11]) if row[11] is not None else None,
            "pf": float(row[12]) if row[12] is not None else None,
            "fga": float(row[13]) if row[13] is not None else None,
            "ftm": float(row[14]) if row[14] is not None else None,
        }
        if actuals["pts"] is not None and actuals["reb"] is not None and actuals["ast"] is not None:
            actuals["pra"] = actuals["pts"] + actuals["reb"] + actuals["ast"]
            actuals["pr"] = actuals["pts"] + actuals["reb"]
            actuals["pa"] = actuals["pts"] + actuals["ast"]
            actuals["ra"] = actuals["reb"] + actuals["ast"]
        player_logs_by_game_player[(gid, pid)] = actuals

    by_id: dict[str, OfficialGameRecord] = {}
    by_date_pair: dict[tuple[str, frozenset[int]], list[OfficialGameRecord]] = {}
    by_date_team: dict[tuple[str, int], list[OfficialGameRecord]] = {}
    games_by_date: dict[str, set[str]] = {}

    has_games_table = con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'games'"
    ).fetchone()
    if has_games_table and int(has_games_table[0]) > 0:
        game_rows = con.execute(
            """
            SELECT game_id, game_date::VARCHAR, home_team_id, away_team_id, home_pts, away_pts
            FROM games
            """
        ).fetchall()
        for gid_raw, gdate_raw, h_tid, a_tid, h_pts, a_pts in game_rows:
            gid = str(gid_raw or "").strip()
            if not gid or is_synthetic_game_id(gid):
                continue
            gdate = str(gdate_raw)[:10] if gdate_raw is not None else ""
            h_id = int(h_tid) if h_tid is not None else None
            a_id = int(a_tid) if a_tid is not None else None
            has_partial = bool(partial_flags.get(gid, False))
            scores_valid = (
                h_pts is not None and a_pts is not None and (float(h_pts) + float(a_pts)) > 0.0
            )
            finalized = scores_valid and not has_partial
            rec = OfficialGameRecord(
                game_id=gid,
                game_date=gdate,
                home_team_id=h_id,
                away_team_id=a_id,
                finalized=finalized,
                has_partial_boxscore=has_partial,
            )
            by_id[gid] = rec
            if gdate:
                games_by_date.setdefault(gdate, set()).add(gid)
                if h_id is not None and a_id is not None:
                    by_date_pair.setdefault((gdate, frozenset({h_id, a_id})), []).append(rec)
                if h_id is not None:
                    by_date_team.setdefault((gdate, h_id), []).append(rec)
                if a_id is not None:
                    by_date_team.setdefault((gdate, a_id), []).append(rec)

    # Fallback for synthetic test warehouses that seed `player_game_logs` without `games` rows
    for gid, dates in log_dates_by_game.items():
        if gid in by_id or len(dates) != 1:
            continue
        gdate = next(iter(dates))
        tids = sorted(log_teams_by_game.get(gid, set()))
        h_id = tids[0] if len(tids) >= 1 else None
        a_id = tids[1] if len(tids) >= 2 else None
        has_partial = bool(partial_flags.get(gid, False))
        rec = OfficialGameRecord(
            game_id=gid,
            game_date=gdate,
            home_team_id=h_id,
            away_team_id=a_id,
            finalized=not has_partial,
            has_partial_boxscore=has_partial,
        )
        by_id[gid] = rec
        games_by_date.setdefault(gdate, set()).add(gid)
        if len(tids) == 2:
            by_date_pair.setdefault((gdate, frozenset(tids)), []).append(rec)
        for tid in tids:
            by_date_team.setdefault((gdate, tid), []).append(rec)

    return {
        "by_id": by_id,
        "by_date_pair": by_date_pair,
        "by_date_team": by_date_team,
        "games_by_date": games_by_date,
        "team_min_map": team_min_map,
        "player_logs": player_logs_by_game_player,
    }


def _resolve_shadow_game(
    *,
    raw_game_id: str,
    game_date: str,
    team_id: int | None,
    opponent_team_id: int | None,
    index: dict[str, Any],
) -> ResolvedShadowGame:
    """Fail-closed resolution of a shadow run's game identity to an official NBA game_id."""
    gid = str(raw_game_id or "").strip()
    gdate = str(game_date or "")[:10]
    synthetic = is_synthetic_game_id(gid)
    by_id: dict[str, OfficialGameRecord] = index["by_id"]
    by_date_pair: dict[tuple[str, frozenset[int]], list[OfficialGameRecord]] = index["by_date_pair"]
    by_date_team: dict[tuple[str, int], list[OfficialGameRecord]] = index["by_date_team"]

    matchup_key = _canonical_matchup_key(gdate, gid, team_id, opponent_team_id)

    if not synthetic:
        rec = by_id.get(gid)
        if rec is None:
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=gid,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=gid,
                resolution_status="official_pending",
                is_synthetic=False,
                is_finalized=False,
            )
        if rec.game_date and gdate and rec.game_date != gdate:
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=None,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=matchup_key,
                resolution_status="date_mismatch_rejected",
                is_synthetic=False,
                is_finalized=False,
            )
        valid_teams = {t for t in (rec.home_team_id, rec.away_team_id) if t is not None}
        if valid_teams:
            if team_id is not None and team_id not in valid_teams:
                return ResolvedShadowGame(
                    raw_game_id=gid,
                    resolved_game_id=None,
                    canonical_matchup_key=matchup_key,
                    canonical_cluster_id=matchup_key,
                    resolution_status="team_mismatch_rejected",
                    is_synthetic=False,
                    is_finalized=False,
                )
            if opponent_team_id is not None and opponent_team_id not in valid_teams:
                return ResolvedShadowGame(
                    raw_game_id=gid,
                    resolved_game_id=None,
                    canonical_matchup_key=matchup_key,
                    canonical_cluster_id=matchup_key,
                    resolution_status="team_mismatch_rejected",
                    is_synthetic=False,
                    is_finalized=False,
                )
        return ResolvedShadowGame(
            raw_game_id=gid,
            resolved_game_id=rec.game_id,
            canonical_matchup_key=matchup_key,
            canonical_cluster_id=rec.game_id,
            resolution_status="official_exact" if rec.finalized else "official_unfinalized",
            is_synthetic=False,
            is_finalized=rec.finalized,
        )

    # Synthetic game_id (e.g. espn_*) -> fail-closed resolution on exact date & exact teams
    if gdate and team_id is not None and opponent_team_id is not None:
        pair_matches = by_date_pair.get((gdate, frozenset({team_id, opponent_team_id})), [])
        if len(pair_matches) == 1:
            rec = pair_matches[0]
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=rec.game_id,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=rec.game_id,
                resolution_status="synthetic_resolved_by_matchup" if rec.finalized else "synthetic_unfinalized",
                is_synthetic=True,
                is_finalized=rec.finalized,
            )
        if len(pair_matches) > 1:
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=None,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=matchup_key,
                resolution_status="ambiguous_game_resolution",
                is_synthetic=True,
                is_finalized=False,
            )
        # Fail-closed check: if either team played a DIFFERENT opponent on the same exact date
        if by_date_team.get((gdate, team_id)):
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=None,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=matchup_key,
                resolution_status="team_mismatch_rejected",
                is_synthetic=True,
                is_finalized=False,
            )
        return ResolvedShadowGame(
            raw_game_id=gid,
            resolved_game_id=None,
            canonical_matchup_key=matchup_key,
            canonical_cluster_id=matchup_key,
            resolution_status="synthetic_pending",
            is_synthetic=True,
            is_finalized=False,
        )

    if gdate and team_id is not None:
        team_matches = by_date_team.get((gdate, team_id), [])
        if len(team_matches) == 1:
            rec = team_matches[0]
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=rec.game_id,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=rec.game_id,
                resolution_status="synthetic_resolved_by_team" if rec.finalized else "synthetic_unfinalized",
                is_synthetic=True,
                is_finalized=rec.finalized,
            )
        if len(team_matches) > 1:
            return ResolvedShadowGame(
                raw_game_id=gid,
                resolved_game_id=None,
                canonical_matchup_key=matchup_key,
                canonical_cluster_id=matchup_key,
                resolution_status="ambiguous_game_resolution",
                is_synthetic=True,
                is_finalized=False,
            )
        return ResolvedShadowGame(
            raw_game_id=gid,
            resolved_game_id=None,
            canonical_matchup_key=matchup_key,
            canonical_cluster_id=matchup_key,
            resolution_status="synthetic_pending",
            is_synthetic=True,
            is_finalized=False,
        )

    return ResolvedShadowGame(
        raw_game_id=gid,
        resolved_game_id=None,
        canonical_matchup_key=matchup_key,
        canonical_cluster_id=matchup_key,
        resolution_status="ambiguous_game_resolution",
        is_synthetic=True,
        is_finalized=False,
    )


def apply_per_stat_selection(
    lgbm_projection: Mapping[str, float],
    median_l10_by_stat: Mapping[str, float | None] | None,
    entry: ModelRegistryEntry,
) -> tuple[dict[str, float], dict[str, str]]:
    """Select per-stat point prediction according to the registry policy and enforce composite coherence."""
    selected: dict[str, float] = {}
    methods: dict[str, str] = {}
    medians = median_l10_by_stat or {}

    base_stats = ("min", "pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm")
    for stat in base_stats:
        policy = resolve_stat_policy(entry, stat)
        if policy.method == "median_l10":
            med_val = medians.get(stat)
            if med_val is not None and np.isfinite(med_val):
                selected[stat] = round(float(med_val), 2)
                methods[stat] = "median_l10"
                continue
        if stat in lgbm_projection and np.isfinite(lgbm_projection[stat]):
            selected[stat] = round(float(lgbm_projection[stat]), 2)
            methods[stat] = policy.method if policy.method != "median_l10" else "lgbm_v1_fallback"

    for comp, parts in COMPOSITES.items():
        if all(p in selected for p in parts):
            selected[comp] = round(sum(selected[p] for p in parts), 2)
            methods[comp] = "derived_sum_of_components"

    return selected, methods


def deterministic_shadow_run_id(
    model_id: str,
    game_id: str,
    team_id: int,
    cutoff: datetime,
    rotation_policy: str = "raw",
) -> str:
    key = f"{model_id}|{game_id}|{team_id}|{cutoff.astimezone(UTC).isoformat()}|{rotation_policy}"
    return str(uuid.uuid5(_SHADOW_RUN_NAMESPACE, key))


def verify_injury_capture_at_cutoff(
    con: duckdb.DuckDBPyConnection,
    injury_capture_id: str | None,
    cutoff_utc: datetime,
) -> dict[str, Any]:
    """Verify injury capture identity, completeness, timestamps, and availability <= cutoff."""
    if not injury_capture_id:
        return {"verified": False, "status": "missing_reference", "reason": "no_injury_capture_id"}
    row = con.execute(
        """
        SELECT c.observed_at, c.completeness, a.available_at,
               (SELECT COUNT(*) FROM injury_observations o WHERE o.capture_id = c.capture_id) AS obs_count
        FROM injury_captures c
        LEFT JOIN injury_capture_availability a ON a.capture_id = c.capture_id
        WHERE c.capture_id = ?::UUID
        """,
        [str(injury_capture_id)],
    ).fetchone()
    if row is None:
        return {"verified": False, "status": "missing_reference", "reason": "capture_not_found"}
    obs_at = _to_utc(row[0])
    completeness = str(row[1] or "")
    avail_at = _to_utc(row[2])
    obs_count = int(row[3] or 0)
    if avail_at is None or obs_at is None:
        return {"verified": False, "status": "missing_reference", "reason": "availability_missing"}
    if obs_at > avail_at or avail_at > cutoff_utc:
        return {"verified": False, "status": "missing_reference", "reason": "available_after_cutoff"}
    if completeness != "complete":
        return {"verified": False, "status": "partial_capture", "reason": f"completeness_{completeness}"}
    return {
        "verified": True,
        "status": "verified_capture",
        "observed_at": obs_at.isoformat(),
        "available_at": avail_at.isoformat(),
        "observation_count": obs_count,
    }


def run_shadow_comparison(
    con: duckdb.DuckDBPyConnection,
    candidate_simulator: WhatIfSimulator,
    candidate_entry: ModelRegistryEntry,
    context: PregameContext,
    *,
    active_projections: Mapping[int, Mapping[str, float]] | None = None,
    active_model_id: str = "legacy-prod-20261126",
    tipoff_utc: datetime | None = None,
    game_status: str = "SCHEDULED",
    retrospective: bool = False,
    injury_capture_id: str | None = None,
    experimental_variant: str | None = "budget",
    complete_rotation: bool = False,
    persist: bool = True,
    storage_repo: str | None = None,
    generated_at_override: datetime | None = None,
) -> dict[str, Any]:
    """Run candidate in shadow mode alongside active model on the exact same pregame cutoff.

    Primary reference is strictly `raw` (no ex-post inputs, no default role multipliers).
    Persists transactionally into existing PIT `prediction_runs` / `prediction_snapshots`
    with `source='shadow_candidate'` without ever touching `tracked_picks` or official ROI.
    """
    raw_opts = RotationOptions(
        complete=False, apply_budget=False, role_bias=False, neutral=False, include_wowy=True
    )
    raw_forecast = candidate_simulator.project_rotation(context, raw_opts)

    exp_forecast = None
    if experimental_variant == "budget":
        exp_forecast = candidate_simulator.project_rotation(
            context,
            RotationOptions(
                complete=complete_rotation,
                apply_budget=True,
                role_bias=False,
                neutral=True,
                include_wowy=False,
            ),
        )
    elif experimental_variant == "availability_role":
        exp_forecast = candidate_simulator.project_rotation(
            context,
            RotationOptions(
                complete=complete_rotation,
                apply_budget=True,
                role_bias=True,
                neutral=False,
                include_wowy=False,
            ),
        )
    elif experimental_variant == "full":
        exp_forecast = candidate_simulator.project_rotation(
            context,
            RotationOptions(complete=complete_rotation, apply_budget=True, role_bias=True),
        )

    baselines = historical_baselines(con, context, SHADOW_STATS)
    median_l10_df = baselines["median_l10"]
    ewma_df = baselines["ewma"]

    cutoff_utc = context.boundary.injury_cutoff.astimezone(UTC)
    generated_at = _to_utc(generated_at_override) or datetime.now(UTC)
    tipoff_dt = _to_utc(tipoff_utc)
    status_norm = str(game_status or "UNKNOWN").upper()

    # Strict temporal eligibility check for prospective counting
    prospective_reasons: list[str] = []
    if retrospective:
        prospective_reasons.append("retrospective_execution")
    if status_norm not in {"SCHEDULED", "PREGAME", "PRE"}:
        prospective_reasons.append(f"game_status_{status_norm.lower()}")
    if tipoff_dt is None:
        prospective_reasons.append("missing_tipoff_utc")
    else:
        if cutoff_utc >= tipoff_dt:
            prospective_reasons.append("cutoff_after_tipoff")
        if generated_at >= tipoff_dt:
            prospective_reasons.append("generated_after_tipoff")
    prospective_eligible = len(prospective_reasons) == 0

    inj_check = verify_injury_capture_at_cutoff(con, injury_capture_id, cutoff_utc)
    eff_injury_cid = injury_capture_id if inj_check["verified"] else None
    eff_injury_status = str(inj_check["status"])

    run_id = deterministic_shadow_run_id(
        candidate_entry.model_id, context.game_id, context.team_id, cutoff_utc, "raw"
    )

    team_rows = con.execute(
        "SELECT team_id, abbreviation FROM teams WHERE team_id IN (?, ?)",
        [context.team_id, context.opponent_id],
    ).fetchall()
    abbr_by_id = {int(tid): str(abbr) for tid, abbr in team_rows}
    team_abbr = abbr_by_id.get(context.team_id)
    opp_abbr = abbr_by_id.get(context.opponent_id) if context.opponent_id is not None else None

    player_comparisons: list[dict[str, Any]] = []
    snapshots: list[dict[str, Any]] = []
    snap_ordinal = 0

    for pid, pname in context.players:
        raw_proj = raw_forecast.allocation.projections[pid].model_dump()
        med_map = {
            stat: (
                float(median_l10_df.loc[pid, stat])
                if pid in median_l10_df.index and np.isfinite(median_l10_df.loc[pid, stat])
                else None
            )
            for stat in SHADOW_STATS
        }
        ewma_map = {
            stat: (
                round(float(ewma_df.loc[pid, stat]), 2)
                if pid in ewma_df.index and np.isfinite(ewma_df.loc[pid, stat])
                else None
            )
            for stat in SHADOW_STATS
        }
        selected_proj, method_by_stat = apply_per_stat_selection(raw_proj, med_map, candidate_entry)
        exp_proj = (
            exp_forecast.allocation.projections[pid].model_dump()
            if exp_forecast is not None and pid in exp_forecast.allocation.projections
            else None
        )
        act_proj = dict(active_projections.get(pid, {})) if active_projections else None
        feat_row = {
            k: (None if not np.isfinite(v) else round(float(v), 6))
            for k, v in raw_forecast.features.loc[pid].to_dict().items()
        }
        cond_min = float(raw_forecast.features.loc[pid, "pred_min"])
        availability = raw_forecast.availability[pid]
        role = raw_forecast.roles[pid]
        games_prior = feat_row.get("games_played_prior")
        is_cold_start = games_prior is None or float(games_prior) < 5.0
        has_wowy = any(
            feat_row.get(k) is not None for k in feat_row if k.startswith("wowy_")
        )

        player_comparisons.append({
            "player_id": pid,
            "player_name": pname,
            "availability": availability,
            "role": role,
            "cold_start": is_cold_start,
            "conditional_min": round(cond_min, 2),
            "candidate_raw": selected_proj,
            "method_by_stat": method_by_stat,
            "active_projection": act_proj,
            "experimental_variant": experimental_variant,
            "experimental_projection": exp_proj,
            "baseline_ewma": ewma_map,
            "baseline_median_l10": {k: (round(v, 2) if v is not None else None) for k, v in med_map.items()},
        })

        for stat in SHADOW_STATS:
            if stat not in selected_proj:
                continue
            snap_ordinal += 1
            intermediate = {
                "experimental": True,
                "not_included_in_official_picks": True,
                "model_id": candidate_entry.model_id,
                "model_status": candidate_entry.status,
                "active_model_id": active_model_id,
                "rotation_policy": "raw",
                "rotation_complete": bool(complete_rotation),
                "prospective_eligible": prospective_eligible,
                "prospective_exclusion_reasons": prospective_reasons,
                "retrospective": bool(retrospective),
                "game_status_at_capture": status_norm,
                "tipoff_utc": tipoff_dt.isoformat() if tipoff_dt else None,
                "injury_capture_verified": bool(inj_check["verified"]),
                "has_wowy_signal": has_wowy,
                "availability": availability,
                "role": role,
                "cold_start": is_cold_start,
                "method": method_by_stat.get(stat),
                "is_median_not_mean": method_by_stat.get(stat) == "median_l10",
                "conditional_min": round(cond_min, 2),
                "active_value": act_proj.get(stat) if act_proj else None,
                "experimental_variant": experimental_variant,
                "experimental_value": exp_proj.get(stat) if exp_proj else None,
                "baseline_ewma": ewma_map.get(stat),
                "baseline_median_l10": round(med_map[stat], 2) if med_map.get(stat) is not None else None,
            }
            snapshots.append({
                "prediction_id": deterministic_prediction_id(run_id, snap_ordinal),
                "run_id": run_id,
                "snapshot_ordinal": snap_ordinal,
                "storage_repo": storage_repo,
                "game_id": context.game_id,
                "nba_player_id": int(pid),
                "player_name": str(pname),
                "team_abbreviation": team_abbr,
                "opponent_abbreviation": opp_abbr,
                "stat": stat,
                "projected_value": float(selected_proj[stat]),
                "projected_minutes": round(cond_min, 2),
                "intermediate_json": json.dumps(intermediate, sort_keys=True),
                "prediction_cutoff": cutoff_utc,
                "generated_at": generated_at,
                "model_version": candidate_entry.model_id,
                "model_artifact_sha256": candidate_entry.artifact_sha256.get("metadata.json", ""),
                "feature_version": candidate_entry.feature_contract,
                "features_json": json.dumps(feat_row, sort_keys=True),
                "injury_capture_id": eff_injury_cid,
                "injury_observation_ordinal": None,
                "injury_provenance_status": eff_injury_status,
                "completeness": "complete" if eff_injury_cid else "partial",
                "missing_reasons_json": json.dumps(
                    [] if eff_injury_cid else [str(inj_check.get("reason", "no_injury_capture_bound"))]
                ),
            })

    persisted = False
    if persist and snapshots:
        run_row = {
            "run_id": run_id,
            "storage_repo": storage_repo,
            "source": SHADOW_SOURCE,
            "game_id": context.game_id,
            "game_date": context.boundary.game_date,
            "team_id": int(context.team_id),
            "opponent_team_id": int(context.opponent_id) if context.opponent_id is not None else None,
            "prediction_cutoff": cutoff_utc,
            "generated_at": generated_at,
            "model_version": candidate_entry.model_id,
            "model_artifact_sha256": candidate_entry.artifact_sha256.get("metadata.json", ""),
            "feature_version": candidate_entry.feature_contract,
            "config_json": json.dumps(
                {
                    "experimental": True,
                    "not_included_in_official_picks": True,
                    "model_id": candidate_entry.model_id,
                    "model_status": candidate_entry.status,
                    "active_model_id": active_model_id,
                    "rotation_policy": "raw",
                    "experimental_variant": experimental_variant,
                    "rotation_complete": bool(complete_rotation),
                    "prospective_eligible": prospective_eligible,
                    "prospective_exclusion_reasons": prospective_reasons,
                    "tipoff_utc": tipoff_dt.isoformat() if tipoff_dt else None,
                    "dedup_rule": DEDUP_RULE,
                },
                sort_keys=True,
            ),
            "injury_capture_id": eff_injury_cid,
            "injury_provenance_status": eff_injury_status,
            "injury_context_json": json.dumps(inj_check, sort_keys=True),
            "completeness": "complete" if eff_injury_cid else "partial",
            "missing_reasons_json": json.dumps(
                [] if eff_injury_cid else [str(inj_check.get("reason", "no_injury_capture_bound"))]
            ),
        }
        con.begin()
        try:
            persisted = append_prediction_run(con, run_row, snapshots)
            if persisted:
                publish_prediction_availability(con, generated_at, run_ids=[run_id])
            con.commit()
        except Exception:
            con.rollback()
            raise

    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "prospective_eligible": prospective_eligible,
        "prospective_exclusion_reasons": prospective_reasons,
        "run_id": run_id,
        "persisted": persisted,
        "model_id": candidate_entry.model_id,
        "active_model_id": active_model_id,
        "game_id": context.game_id,
        "game_date": context.boundary.game_date.isoformat(),
        "team_id": context.team_id,
        "opponent_id": context.opponent_id,
        "prediction_cutoff": cutoff_utc.isoformat(),
        "tipoff_utc": tipoff_dt.isoformat() if tipoff_dt else None,
        "rotation_policy": "raw",
        "experimental_variant": experimental_variant,
        "injury_capture_id": eff_injury_cid,
        "injury_capture_verified": bool(inj_check["verified"]),
        "players": player_comparisons,
    }


def read_shadow_comparisons(
    con: duckdb.DuckDBPyConnection,
    *,
    game_date: str | None = None,
    model_id: str | None = None,
    stat: str | None = None,
    prospective_only: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """Read canonically deduplicated persisted experimental shadow predictions (with actuals when finalized)."""
    table_check = con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'prediction_snapshots'"
    ).fetchone()
    if not table_check or int(table_check[0]) == 0:
        return {
            "experimental": True,
            "not_included_in_official_picks": True,
            "count": 0,
            "rows": [],
        }

    where = ["r.source = ?"]
    params: list[Any] = [SHADOW_SOURCE]
    if game_date:
        where.append("r.game_date = ?::DATE")
        params.append(game_date[:10])
    if model_id:
        where.append("s.model_version = ?")
        params.append(model_id)
    if stat:
        where.append("s.stat = ?")
        params.append(stat.lower())

    raw_rows = con.execute(
        f"""
        SELECT
            r.run_id::VARCHAR AS run_id,
            r.game_id,
            r.game_date::VARCHAR AS game_date,
            r.team_id,
            r.opponent_team_id,
            s.nba_player_id,
            s.player_name,
            s.team_abbreviation,
            s.opponent_abbreviation,
            s.stat,
            s.projected_value,
            s.projected_minutes,
            s.model_version,
            s.feature_version,
            s.prediction_cutoff,
            s.generated_at,
            a.available_at,
            s.injury_capture_id::VARCHAR AS injury_capture_id,
            s.injury_provenance_status,
            s.intermediate_json,
            s.snapshot_ordinal
        FROM prediction_snapshots s
        JOIN prediction_runs r ON r.run_id = s.run_id
        LEFT JOIN prediction_run_availability a ON a.run_id = r.run_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()

    game_index = _build_official_game_index(con)
    player_logs: dict[tuple[str, int], dict[str, float | None]] = game_index["player_logs"]

    dedup: dict[tuple[str, int, str, str], tuple[tuple[datetime, datetime, int, str], dict[str, Any]]] = {}
    for rec in raw_rows:
        run_id = str(rec[0])
        raw_gid = str(rec[1] or "")
        gdate = str(rec[2])[:10] if rec[2] is not None else ""
        tid = int(rec[3]) if rec[3] is not None else None
        opp_tid = int(rec[4]) if rec[4] is not None else None
        pid = int(rec[5])
        stat_key = str(rec[9])
        model_ver = str(rec[12])
        cutoff_dt = _to_utc(rec[14]) or datetime.min.replace(tzinfo=UTC)
        gen_dt = _to_utc(rec[15])
        avail_dt = _to_utc(rec[16]) or datetime.min.replace(tzinfo=UTC)
        meta = json.loads(rec[19]) if rec[19] else {}
        tipoff_dt = _to_utc(meta.get("tipoff_utc"))

        strictly_prospective = (
            bool(meta.get("prospective_eligible", False))
            and not bool(meta.get("retrospective", False))
            and tipoff_dt is not None
            and rec[14] is not None
            and gen_dt is not None
            and rec[16] is not None
            and cutoff_dt < tipoff_dt
            and gen_dt < tipoff_dt
            and avail_dt < tipoff_dt
        )
        if prospective_only and not strictly_prospective:
            continue

        resolved = _resolve_shadow_game(
            raw_game_id=raw_gid,
            game_date=gdate,
            team_id=tid,
            opponent_team_id=opp_tid,
            index=game_index,
        )
        dedup_key = (resolved.canonical_matchup_key, pid, stat_key, model_ver)
        rank_key = (cutoff_dt, avail_dt, 0 if resolved.is_synthetic else 1, run_id)

        actual_map = (
            player_logs.get((resolved.resolved_game_id, pid), {})
            if (resolved.resolved_game_id and resolved.is_finalized)
            else {}
        )
        actual_val = actual_map.get(stat_key)
        actual_min = actual_map.get("min")
        active_val = meta.get("active_value")
        cand_val = float(rec[10])

        item = {
            "run_id": run_id,
            "game_id": resolved.resolved_game_id or raw_gid,
            "raw_game_id": raw_gid,
            "game_resolution_status": resolved.resolution_status,
            "game_date": gdate,
            "player_id": pid,
            "player_name": rec[6],
            "team_abbreviation": rec[7],
            "opponent_abbreviation": rec[8],
            "stat": stat_key,
            "candidate_value": cand_val,
            "candidate_minutes": float(rec[11]),
            "active_value": float(active_val) if active_val is not None else None,
            "delta_candidate_minus_active": (
                round(cand_val - float(active_val), 2) if active_val is not None else None
            ),
            "model_id": model_ver,
            "active_model_id": meta.get("active_model_id"),
            "feature_contract": rec[13],
            "prediction_cutoff": rec[14].isoformat() if hasattr(rec[14], "isoformat") else str(rec[14]),
            "tipoff_utc": meta.get("tipoff_utc"),
            "prospective_eligible": strictly_prospective,
            "injury_capture_id": rec[17],
            "injury_capture_verified": bool(meta.get("injury_capture_verified", False)),
            "injury_provenance_status": rec[18],
            "method": meta.get("method"),
            "is_median_not_mean": bool(meta.get("is_median_not_mean", False)),
            "rotation_policy": meta.get("rotation_policy", "raw"),
            "experimental_variant": meta.get("experimental_variant"),
            "experimental_value": meta.get("experimental_value"),
            "availability": meta.get("availability"),
            "role": meta.get("role"),
            "actual_value": float(actual_val) if actual_val is not None else None,
            "actual_minutes": float(actual_min) if actual_min is not None else None,
            "_sort_ordinal": int(rec[20] or 0),
        }
        prev = dedup.get(dedup_key)
        if prev is None or rank_key > prev[0]:
            dedup[dedup_key] = (rank_key, item)

    ordered = sorted(
        (v[1] for v in dedup.values()),
        key=lambda x: (x["game_date"], x["game_id"], -x["player_id"], -x["_sort_ordinal"]),
        reverse=True,
    )[: int(limit)]
    for item in ordered:
        item.pop("_sort_ordinal", None)

    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "dedup_rule": DEDUP_RULE,
        "count": len(ordered),
        "rows": ordered,
    }


def _longest_consecutive_nba_dates(
    covered_dates: set[str],
    calendar_dates: list[str],
) -> int:
    """Return longest consecutive streak of NBA calendar dates covered without gaps."""
    if not covered_dates:
        return 0
    if not calendar_dates:
        # Fallback: consecutive ISO calendar days
        ordered = sorted(covered_dates)
        best = cur = 1
        for prev, curr in itertools.pairwise(ordered):
            d_prev = datetime.fromisoformat(prev).date()
            d_curr = datetime.fromisoformat(curr).date()
            if (d_curr - d_prev).days == 1:
                cur += 1
                best = max(best, cur)
            else:
                cur = 1
        return best

    best = cur = 0
    for d in sorted(calendar_dates):
        if d in covered_dates:
            cur += 1
            best = max(best, cur)
        else:
            cur = 0
    return best


def _holm_bonferroni(p_values: Mapping[str, float | None]) -> dict[str, float | None]:
    """Step-down Holm-Bonferroni multiple-comparison adjustment over non-null p-values."""
    valid = [(k, float(v)) for k, v in p_values.items() if v is not None and np.isfinite(v)]
    out: dict[str, float | None] = {k: None for k in p_values}
    m = len(valid)
    if m == 0:
        return out
    valid.sort(key=lambda kv: (kv[1], kv[0]))
    running_max = 0.0
    for rank_idx, (key, p_val) in enumerate(valid):
        adj = min(1.0, (m - rank_idx) * p_val)
        running_max = max(running_max, adj)
        out[key] = round(running_max, 6)
    return out


def _game_cluster_bootstrap_h2h(
    game_ids: np.ndarray,
    err_cand: np.ndarray,
    err_act: np.ndarray,
    *,
    n_resamples: int = BOOTSTRAP_REPLICAS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Paired cluster bootstrap grouped by canonical game_id (partido) with 95% CIs and p-value."""
    n = len(game_ids)
    if n == 0:
        return {
            "n_games": 0,
            "ci_valid": False,
            "candidate_mae_ci95": None,
            "active_mae_ci95": None,
            "delta_mae_ci95": None,
            "improvement_mae_pct_ci95": None,
            "delta_rmse_ci95": None,
            "p_value_two_sided": None,
        }
    unique_games, inv = np.unique(game_ids, return_inverse=True)
    n_games = len(unique_games)
    if n_games < 2:
        return {
            "n_games": n_games,
            "ci_valid": False,
            "candidate_mae_ci95": None,
            "active_mae_ci95": None,
            "delta_mae_ci95": None,
            "improvement_mae_pct_ci95": None,
            "delta_rmse_ci95": None,
            "p_value_two_sided": None,
        }

    abs_cand = np.abs(err_cand)
    abs_act = np.abs(err_act)
    sq_cand = err_cand ** 2
    sq_act = err_act ** 2

    counts = np.bincount(inv, minlength=n_games).astype("float64")
    sum_abs_cand = np.bincount(inv, weights=abs_cand, minlength=n_games)
    sum_abs_act = np.bincount(inv, weights=abs_act, minlength=n_games)
    sum_sq_cand = np.bincount(inv, weights=sq_cand, minlength=n_games)
    sum_sq_act = np.bincount(inv, weights=sq_act, minlength=n_games)

    rng = np.random.default_rng(seed)
    draws = rng.integers(0, n_games, size=(n_resamples, n_games))
    weights = np.zeros((n_resamples, n_games), dtype="float64")
    rows = np.repeat(np.arange(n_resamples), n_games)
    np.add.at(weights, (rows, draws.ravel()), 1.0)

    denom = weights @ counts
    mae_cand_boot = (weights @ sum_abs_cand) / denom
    mae_act_boot = (weights @ sum_abs_act) / denom
    delta_mae_boot = mae_cand_boot - mae_act_boot
    rmse_cand_boot = np.sqrt((weights @ sum_sq_cand) / denom)
    rmse_act_boot = np.sqrt((weights @ sum_sq_act) / denom)
    delta_rmse_boot = rmse_cand_boot - rmse_act_boot

    impr_ci: list[float] | None = None
    pos_act = mae_act_boot > 1e-12
    if np.any(pos_act):
        impr_boot = (mae_act_boot[pos_act] - mae_cand_boot[pos_act]) / mae_act_boot[pos_act] * 100.0
        impr_ci = [round(float(np.quantile(impr_boot, 0.025)), 2), round(float(np.quantile(impr_boot, 0.975)), 2)]

    # Two-sided Phipson-Smyth cluster bootstrap p-value for H0: E[delta_mae] = 0
    p_le = (float(np.sum(delta_mae_boot <= 0.0)) + 1.0) / (n_resamples + 1.0)
    p_ge = (float(np.sum(delta_mae_boot >= 0.0)) + 1.0) / (n_resamples + 1.0)
    p_two_sided = min(1.0, 2.0 * min(p_le, p_ge))

    return {
        "n_games": n_games,
        "ci_valid": True,
        "candidate_mae_ci95": [
            round(float(np.quantile(mae_cand_boot, 0.025)), 4),
            round(float(np.quantile(mae_cand_boot, 0.975)), 4),
        ],
        "active_mae_ci95": [
            round(float(np.quantile(mae_act_boot, 0.025)), 4),
            round(float(np.quantile(mae_act_boot, 0.975)), 4),
        ],
        "delta_mae_ci95": [
            round(float(np.quantile(delta_mae_boot, 0.025)), 4),
            round(float(np.quantile(delta_mae_boot, 0.975)), 4),
        ],
        "improvement_mae_pct_ci95": impr_ci,
        "delta_rmse_ci95": [
            round(float(np.quantile(delta_rmse_boot, 0.025)), 4),
            round(float(np.quantile(delta_rmse_boot, 0.975)), 4),
        ],
        "p_value_two_sided": round(p_two_sided, 6),
    }


def _joint_core_relative_bootstrap(
    core_arrays: Mapping[str, tuple[np.ndarray, np.ndarray, np.ndarray]],
    base_weights: Mapping[str, float],
    *,
    n_resamples: int = BOOTSTRAP_REPLICAS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Joint game-clustered bootstrap of weighted relative MAE improvement (%) across core stats.

    Never mixes raw errors of different scales: each statistic contributes its dimensionless
    relative MAE improvement `(active_mae - candidate_mae) / active_mae * 100` weighted by
    explicit pre-specified weights, preserving cross-stat covariance within each NBA game.
    """
    present = [s for s in CORE_EVAL_STATS if s in core_arrays and len(core_arrays[s][0]) > 0]
    if not present:
        return {
            "stats_included": [],
            "weights_used": {},
            "n_games": 0,
            "weighted_improvement_mae_pct": None,
            "weighted_improvement_mae_pct_ci95": None,
            "p_value_two_sided": None,
        }

    raw_w = {s: float(base_weights.get(s, 0.0)) for s in present}
    w_sum = sum(raw_w.values())
    norm_w = {s: (w / w_sum if w_sum > 0 else 1.0 / len(present)) for s, w in raw_w.items()}

    # Full-sample weighted relative improvement
    point_terms: list[float] = []
    valid_stats: list[str] = []
    all_games_set: set[str] = set()
    for s in present:
        gids, abs_c, abs_a = core_arrays[s]
        mae_a = float(np.mean(abs_a))
        mae_c = float(np.mean(abs_c))
        if mae_a <= 1e-12:
            continue
        valid_stats.append(s)
        point_terms.append(norm_w[s] * ((mae_a - mae_c) / mae_a * 100.0))
        all_games_set.update(str(g) for g in gids)

    if not valid_stats:
        return {
            "stats_included": [],
            "weights_used": {},
            "n_games": 0,
            "weighted_improvement_mae_pct": None,
            "weighted_improvement_mae_pct_ci95": None,
            "p_value_two_sided": None,
        }

    # Renormalize weights strictly over valid stats (if any stat had 0 active MAE)
    vw_sum = sum(norm_w[s] for s in valid_stats)
    eff_w = {s: round(norm_w[s] / vw_sum, 6) for s in valid_stats}
    point_est = round(sum(point_terms) / vw_sum, 2)

    all_games = np.array(sorted(all_games_set))
    n_games = len(all_games)
    if n_games < 2:
        return {
            "stats_included": valid_stats,
            "weights_used": eff_w,
            "n_games": n_games,
            "weighted_improvement_mae_pct": point_est,
            "weighted_improvement_mae_pct_ci95": None,
            "p_value_two_sided": None,
        }

    game_to_idx = {str(g): i for i, g in enumerate(all_games)}
    rng = np.random.default_rng(seed)
    draws = rng.integers(0, n_games, size=(n_resamples, n_games))
    weights_mat = np.zeros((n_resamples, n_games), dtype="float64")
    rows = np.repeat(np.arange(n_resamples), n_games)
    np.add.at(weights_mat, (rows, draws.ravel()), 1.0)

    weighted_boot = np.zeros(n_resamples, dtype="float64")
    valid_mask = np.ones(n_resamples, dtype=bool)
    for s in valid_stats:
        gids, abs_c, abs_a = core_arrays[s]
        inv = np.array([game_to_idx[str(g)] for g in gids], dtype=np.int64)
        counts = np.bincount(inv, minlength=n_games).astype("float64")
        sum_c = np.bincount(inv, weights=abs_c, minlength=n_games)
        sum_a = np.bincount(inv, weights=abs_a, minlength=n_games)
        denom = weights_mat @ counts
        ok = (denom > 0) & ((weights_mat @ sum_a) > 1e-12)
        valid_mask &= ok
        mae_c_b = np.divide(weights_mat @ sum_c, denom, out=np.zeros_like(denom), where=ok)
        mae_a_b = np.divide(weights_mat @ sum_a, denom, out=np.ones_like(denom), where=ok)
        impr_b = np.where(ok, (mae_a_b - mae_c_b) / mae_a_b * 100.0, 0.0)
        weighted_boot += (norm_w[s] / vw_sum) * impr_b

    valid_boot = weighted_boot[valid_mask]
    if len(valid_boot) < 20:
        return {
            "stats_included": valid_stats,
            "weights_used": eff_w,
            "n_games": n_games,
            "weighted_improvement_mae_pct": point_est,
            "weighted_improvement_mae_pct_ci95": None,
            "p_value_two_sided": None,
        }

    ci95 = [round(float(np.quantile(valid_boot, 0.025)), 2), round(float(np.quantile(valid_boot, 0.975)), 2)]
    p_le = (float(np.sum(valid_boot <= 0.0)) + 1.0) / (len(valid_boot) + 1.0)
    p_ge = (float(np.sum(valid_boot >= 0.0)) + 1.0) / (len(valid_boot) + 1.0)
    p_two = min(1.0, 2.0 * min(p_le, p_ge))
    return {
        "stats_included": valid_stats,
        "weights_used": eff_w,
        "n_games": n_games,
        "weighted_improvement_mae_pct": point_est,
        "weighted_improvement_mae_pct_ci95": ci95,
        "p_value_two_sided": round(p_two, 6),
    }


def _classify_stat_evaluation(
    *,
    n_games: int,
    n_paired: int,
    improvement_mae_pct: float | None,
    delta_mae_ci95: list[float] | None,
    p_holm: float | None,
    min_practical_improvement_pct: float,
) -> tuple[str, str, str]:
    """Return (evaluation_stage, evaluation_status, status_reason) for a single statistic."""
    if n_games < PRELIMINARY_MIN_GAMES or n_paired < PRELIMINARY_MIN_PAIRED_ROWS:
        return "insufficient", "insufficient_sample", "below_preliminary_sample_threshold"

    stage = "formal" if (n_games >= FORMAL_MIN_GAMES and n_paired >= FORMAL_MIN_PAIRED_ROWS) else "preliminary"
    if delta_mae_ci95 is None or improvement_mae_pct is None:
        return stage, "insufficient_sample", "insufficient_game_clusters_for_ci"

    ci_lo, ci_hi = delta_mae_ci95
    if ci_hi < 0.0:
        if stage == "formal" and (p_holm is None or p_holm >= 0.05):
            return stage, "inconclusive", "not_significant_after_holm_adjustment"
        if improvement_mae_pct < min_practical_improvement_pct:
            return stage, "inconclusive", "below_practical_improvement_threshold"
        return stage, "candidate_superior", "ci_below_zero_and_meets_practical_threshold"

    if ci_lo > 0.0:
        if stage == "formal" and (p_holm is None or p_holm >= 0.05):
            return stage, "inconclusive", "not_significant_after_holm_adjustment"
        if abs(improvement_mae_pct) < min_practical_improvement_pct:
            return stage, "inconclusive", "regression_below_practical_threshold"
        return stage, "candidate_inferior", "ci_above_zero_and_exceeds_practical_threshold"

    return stage, "inconclusive", "ci_crosses_zero"


def _evaluate_over_under_calibration_from_records(
    ou_records: list[dict[str, Any]],
    *,
    bootstrap_replicas: int,
    bootstrap_seed: int,
) -> dict[str, Any]:
    """Conditionally evaluate paired prospective Over/Under probabilities & calibration if present."""
    if not ou_records:
        return {
            "available": False,
            "reason": "point_models_without_prospective_ou_probabilities",
            "n_paired": 0,
            "n_games": 0,
            "note": (
                "Los modelos en comparación (activo y sombra puntual) no emiten probabilidades "
                "Over/Under prospectivas. Se habilitará automáticamente al incorporar un experimento "
                "probabilístico calibrado (ej. Fase 1.7) con líneas prepartido verificadas."
            ),
        }

    # Separate non-push binary events for binary Brier/LogLoss/ECE and integer lines for 3-class
    binary_recs = [r for r in ou_records if abs(r["actual"] - r["line"]) > 1e-9]
    game_ids_all = sorted({r["game_id"] for r in ou_records})
    if not binary_recs:
        return {
            "available": False,
            "reason": "only_push_outcomes_observed",
            "n_paired": len(ou_records),
            "n_games": len(game_ids_all),
        }

    y_over = np.array([1.0 if r["actual"] > r["line"] else 0.0 for r in binary_recs], dtype="float64")
    p_cand = np.array([r["candidate_p_over"] for r in binary_recs], dtype="float64")
    p_act = np.array([r["active_p_over"] for r in binary_recs], dtype="float64")
    gids = [r["game_id"] for r in binary_recs]

    cand_cal = evaluate_probability_calibration(
        y_over,
        p_cand,
        p_ref_uncalibrated=p_act,
        dates=gids,
        n_bins=10,
        bootstrap_replicas=bootstrap_replicas,
        bootstrap_seed=bootstrap_seed,
        with_bootstrap=len(set(gids)) >= 2,
    )
    act_cal = evaluate_probability_calibration(
        y_over,
        p_act,
        p_ref_uncalibrated=p_act,
        dates=gids,
        n_bins=10,
        bootstrap_replicas=bootstrap_replicas,
        bootstrap_seed=bootstrap_seed,
        with_bootstrap=len(set(gids)) >= 2,
    )

    multiclass_cand = None
    multiclass_act = None
    mc_recs = [
        r
        for r in ou_records
        if r.get("candidate_p_under") is not None
        and r.get("candidate_p_push") is not None
        and r.get("active_p_under") is not None
        and r.get("active_p_push") is not None
    ]
    if mc_recs:
        y_mc = np.array([r["actual"] for r in mc_recs], dtype="float64")
        ln_mc = np.array([r["line"] for r in mc_recs], dtype="float64")
        multiclass_cand = evaluate_multiclass_line_calibration(
            y_mc,
            ln_mc,
            np.array([r["candidate_p_under"] for r in mc_recs], dtype="float64"),
            np.array([r["candidate_p_push"] for r in mc_recs], dtype="float64"),
            np.array([r["candidate_p_over"] for r in mc_recs], dtype="float64"),
        )
        multiclass_act = evaluate_multiclass_line_calibration(
            y_mc,
            ln_mc,
            np.array([r["active_p_under"] for r in mc_recs], dtype="float64"),
            np.array([r["active_p_push"] for r in mc_recs], dtype="float64"),
            np.array([r["active_p_over"] for r in mc_recs], dtype="float64"),
        )

    brier_cand = cand_cal.get("brier")
    brier_act = act_cal.get("brier")
    brier_impr_pct = (
        round((brier_act - brier_cand) / brier_act * 100.0, 2)
        if (brier_cand is not None and brier_act is not None and brier_act > 1e-12)
        else None
    )

    return {
        "available": True,
        "cluster_unit": "game_id",
        "n_paired_total": len(ou_records),
        "n_paired_binary": len(binary_recs),
        "n_games": len(set(gids)),
        "candidate": cand_cal,
        "active": act_cal,
        "delta_brier_candidate_minus_active": cand_cal.get("delta_brier_vs_uncalibrated"),
        "delta_brier_ci95": cand_cal.get("delta_brier_ci95"),
        "brier_improvement_pct": brier_impr_pct,
        "delta_log_loss_candidate_minus_active": cand_cal.get("delta_log_loss_vs_uncalibrated"),
        "delta_log_loss_ci95": cand_cal.get("delta_log_loss_ci95"),
        "multiclass_integer_lines": (
            {"candidate": multiclass_cand, "active": multiclass_act}
            if multiclass_cand is not None
            else None
        ),
    }


def grade_prospective_shadow(
    con: duckdb.DuckDBPyConnection,
    model_id: str,
    *,
    active_model_id: str | None = None,
    rotation_policy: str | None = None,
    window_start_date: str | None = None,
    window_end_date: str | None = None,
    bootstrap_replicas: int = BOOTSTRAP_REPLICAS,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    min_practical_improvement_pct: float = DEFAULT_PRACTICAL_IMPROVEMENT_PCT,
) -> dict[str, Any]:
    """Grade strictly prospective, canonically deduplicated shadow predictions under shadow-eval-v1."""
    where = ["r.source = ?", "s.model_version = ?"]
    params: list[Any] = [SHADOW_SOURCE, model_id]
    if window_start_date:
        where.append("r.game_date >= ?::DATE")
        params.append(window_start_date[:10])
    if window_end_date:
        where.append("r.game_date <= ?::DATE")
        params.append(window_end_date[:10])

    raw_rows = con.execute(
        f"""
        SELECT
            r.run_id::VARCHAR,
            r.game_date::VARCHAR,
            r.team_id,
            r.opponent_team_id,
            s.game_id,
            s.nba_player_id,
            s.stat,
            s.projected_value,
            s.prediction_cutoff,
            s.generated_at,
            a.available_at,
            s.injury_capture_id::VARCHAR,
            s.injury_provenance_status,
            s.intermediate_json
        FROM prediction_snapshots s
        JOIN prediction_runs r ON r.run_id = s.run_id
        LEFT JOIN prediction_run_availability a ON a.run_id = r.run_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()

    game_index = _build_official_game_index(con)
    team_min_map: dict[tuple[str, int], float] = game_index["team_min_map"]
    player_logs: dict[tuple[str, int], dict[str, float | None]] = game_index["player_logs"]
    games_by_date: dict[str, set[str]] = game_index["games_by_date"]

    # Step 1: Filter strictly prospective snapshots and discover experiment cohorts
    excluded_non_prospective = 0
    prospective_parsed: list[tuple[tuple[Any, ...], dict[str, Any], datetime, datetime, str, str]] = []
    cohort_stats: dict[tuple[str, str], dict[str, Any]] = {}

    for rec in raw_rows:
        cutoff_dt = _to_utc(rec[8])
        gen_dt = _to_utc(rec[9])
        avail_dt = _to_utc(rec[10])
        meta = json.loads(rec[13]) if rec[13] else {}
        tipoff_dt = _to_utc(meta.get("tipoff_utc"))

        is_prospective = (
            bool(meta.get("prospective_eligible", False))
            and not bool(meta.get("retrospective", False))
            and tipoff_dt is not None
            and cutoff_dt is not None
            and gen_dt is not None
            and avail_dt is not None
            and gen_dt < tipoff_dt
            and cutoff_dt < tipoff_dt
            and avail_dt < tipoff_dt
        )
        if not is_prospective:
            excluded_non_prospective += 1
            continue

        row_active_id = str(meta.get("active_model_id") or "unknown")
        row_rot_policy = str(meta.get("rotation_policy") or "raw")
        ckey = (row_active_id, row_rot_policy)
        cinfo = cohort_stats.setdefault(
            ckey,
            {
                "active_model_id": row_active_id,
                "candidate_model_id": model_id,
                "rotation_policy": row_rot_policy,
                "snapshots": 0,
                "latest_cutoff": cutoff_dt,
            },
        )
        cinfo["snapshots"] += 1
        cinfo["latest_cutoff"] = max(cinfo["latest_cutoff"], cutoff_dt)
        prospective_parsed.append((rec, meta, cutoff_dt, avail_dt, row_active_id, row_rot_policy))

    available_experiments = [
        {
            "active_model_id": info["active_model_id"],
            "candidate_model_id": info["candidate_model_id"],
            "rotation_policy": info["rotation_policy"],
            "protocol_version": EVALUATION_PROTOCOL_VERSION,
            "prospective_snapshots": info["snapshots"],
            "latest_cutoff": info["latest_cutoff"].isoformat(),
        }
        for info in sorted(
            cohort_stats.values(),
            key=lambda x: (1 if x["rotation_policy"] == "raw" else 0, x["latest_cutoff"]),
            reverse=True,
        )
    ]

    selected_active_id = active_model_id
    selected_rot_policy = rotation_policy
    if cohort_stats:
        if selected_rot_policy is None:
            raw_cohorts = [k for k in cohort_stats if k[1] == "raw"]
            if raw_cohorts:
                selected_rot_policy = "raw"
            else:
                selected_rot_policy = max(cohort_stats.items(), key=lambda kv: kv[1]["latest_cutoff"])[0][1]
        if selected_active_id is None:
            matching = [kv for kv in cohort_stats.items() if kv[0][1] == selected_rot_policy]
            if matching:
                selected_active_id = max(matching, key=lambda kv: kv[1]["latest_cutoff"])[0][0]
            else:
                selected_active_id = max(cohort_stats.items(), key=lambda kv: kv[1]["latest_cutoff"])[0][0]
    else:
        selected_active_id = selected_active_id or "legacy-prod-20261126"
        selected_rot_policy = selected_rot_policy or "raw"

    # Step 2: Filter to selected experiment cohort & apply canonical deduplication
    excluded_other_experiments = 0
    dedup_candidates: dict[
        tuple[str, int, str],
        tuple[tuple[datetime, datetime, int, str], tuple[Any, ...], dict[str, Any], ResolvedShadowGame],
    ] = {}
    for rec, meta, cutoff_dt, avail_dt, row_active_id, row_rot_policy in prospective_parsed:
        if row_active_id != selected_active_id or row_rot_policy != selected_rot_policy:
            excluded_other_experiments += 1
            continue
        run_id = str(rec[0])
        gdate = str(rec[1])[:10] if rec[1] is not None else ""
        tid = int(rec[2]) if rec[2] is not None else None
        opp_tid = int(rec[3]) if rec[3] is not None else None
        raw_gid = str(rec[4] or "")
        pid, stat = int(rec[5]), str(rec[6])

        resolved = _resolve_shadow_game(
            raw_game_id=raw_gid,
            game_date=gdate,
            team_id=tid,
            opponent_team_id=opp_tid,
            index=game_index,
        )
        key = (resolved.canonical_matchup_key, pid, stat)
        rank_key = (cutoff_dt, avail_dt, 0 if resolved.is_synthetic else 1, run_id)
        prev = dedup_candidates.get(key)
        if prev is None or rank_key > prev[0]:
            dedup_candidates[key] = (rank_key, rec, meta, resolved)

    eligible_entries = list(dedup_candidates.values())

    # Resolve registry policy labels per stat (read-only)
    cand_entry: ModelRegistryEntry | None = None
    try:
        reg = load_registry()
        if model_id in reg.models:
            cand_entry = reg.get_model(model_id)
    except (OSError, KeyError, ValueError):
        cand_entry = None

    strata_counts = {
        "pending_game": 0,
        "incomplete_boxscore": 0,
        "resolution_rejected": 0,
        "played": 0,
        "confirmed_dnp": 0,
        "unknown_absence": 0,
        "confirmed_out": 0,
        "unknown_availability": 0,
        "cold_start": 0,
        "main_cohort": 0,
        "complete_rotation": 0,
        "incomplete_rotation": 0,
        "with_verified_injury_capture": 0,
        "with_wowy_signal": 0,
    }
    resolution_counts: dict[str, int] = {}
    seen_pg: set[tuple[str, int]] = set()
    covered_dates: set[str] = set()
    captured_matchups_by_date: dict[str, set[str]] = {}
    resolved_games_by_date: dict[str, set[str]] = {}
    by_stat_records: dict[str, list[dict[str, Any]]] = {}
    ou_records: list[dict[str, Any]] = []
    pred_counts = {
        "captured_prospective": len(eligible_entries),
        "pending": 0,
        "resolution_rejected": 0,
        "resolved": 0,
        "eligible_paired": 0,
    }

    for _rank_key, rec, meta, resolved in eligible_entries:
        gdate = str(rec[1])[:10] if rec[1] is not None else ""
        tid = int(rec[2]) if rec[2] is not None else -1
        pid, stat = int(rec[5]), str(rec[6])
        pred_val = float(rec[7])
        inj_status = str(rec[12] or "")

        is_rejected = resolved.resolution_status in {
            "ambiguous_game_resolution",
            "date_mismatch_rejected",
            "team_mismatch_rejected",
        }
        actual_map = (
            player_logs.get((resolved.resolved_game_id, pid), {})
            if (resolved.resolved_game_id and resolved.is_finalized and not is_rejected)
            else {}
        )
        actual_min = actual_map.get("min")
        team_tot_min = (
            team_min_map.get((resolved.resolved_game_id, tid))
            if (resolved.resolved_game_id and not is_rejected)
            else None
        )

        if is_rejected:
            outcome_class = "resolution_rejected"
            pred_counts["resolution_rejected"] += 1
        elif not resolved.is_finalized or team_tot_min is None:
            outcome_class = "pending_game"
            pred_counts["pending"] += 1
        elif team_tot_min < 235.0:
            outcome_class = "incomplete_boxscore"
            pred_counts["pending"] += 1
        elif actual_min is not None and float(actual_min) > 0.0:
            outcome_class = "played"
            pred_counts["resolved"] += 1
        elif (actual_min is not None and float(actual_min) == 0.0) or meta.get("availability") == "confirmed_out":
            outcome_class = "confirmed_dnp"
            pred_counts["resolved"] += 1
        else:
            outcome_class = "unknown_absence"
            pred_counts["resolved"] += 1

        pg_key = (resolved.canonical_matchup_key, pid)
        if pg_key not in seen_pg:
            seen_pg.add(pg_key)
            covered_dates.add(gdate)
            captured_matchups_by_date.setdefault(gdate, set()).add(resolved.canonical_matchup_key)
            if resolved.resolved_game_id and resolved.is_finalized and not is_rejected:
                resolved_games_by_date.setdefault(gdate, set()).add(resolved.resolved_game_id)
            resolution_counts[resolved.resolution_status] = resolution_counts.get(resolved.resolution_status, 0) + 1
            strata_counts[outcome_class] += 1
            if meta.get("availability") == "confirmed_out":
                strata_counts["confirmed_out"] += 1
            else:
                strata_counts["unknown_availability"] += 1
            strata_counts["cold_start" if meta.get("cold_start") else "main_cohort"] += 1
            strata_counts["complete_rotation" if meta.get("rotation_complete") else "incomplete_rotation"] += 1
            if inj_status == "verified_capture" and meta.get("injury_capture_verified"):
                strata_counts["with_verified_injury_capture"] += 1
            if meta.get("has_wowy_signal"):
                strata_counts["with_wowy_signal"] += 1

        if outcome_class != "played":
            continue

        act = actual_map.get(stat)
        if act is None:
            continue

        act_val_raw = meta.get("active_value")
        act_pred_f = float(act_val_raw) if act_val_raw is not None else np.nan
        if np.isfinite(pred_val) and np.isfinite(act_pred_f) and np.isfinite(float(act)):
            pred_counts["eligible_paired"] += 1

        by_stat_records.setdefault(stat, []).append({
            "game_date": gdate,
            "game_id": resolved.canonical_cluster_id,
            "player_id": pid,
            "actual": float(act),
            "candidate": pred_val,
            "active": act_pred_f,
            "ewma": float(meta["baseline_ewma"]) if meta.get("baseline_ewma") is not None else np.nan,
            "median_l10": (
                float(meta["baseline_median_l10"]) if meta.get("baseline_median_l10") is not None else np.nan
            ),
            "method": meta.get("method"),
        })

        # Optional prospective Over/Under probability comparison (only when BOTH models emitted verified pregame probs)
        cand_p_over = meta.get("candidate_p_over") if meta.get("candidate_p_over") is not None else meta.get("p_over")
        act_p_over = meta.get("active_p_over")
        mkt_line = meta.get("market_line") if meta.get("market_line") is not None else meta.get("line")
        if cand_p_over is not None and act_p_over is not None and mkt_line is not None:
            try:
                ou_records.append({
                    "game_date": gdate,
                    "game_id": resolved.canonical_cluster_id,
                    "stat": stat,
                    "actual": float(act),
                    "line": float(mkt_line),
                    "candidate_p_over": float(cand_p_over),
                    "active_p_over": float(act_p_over),
                    "candidate_p_under": float(meta["candidate_p_under"]) if meta.get("candidate_p_under") is not None else None,
                    "candidate_p_push": float(meta["candidate_p_push"]) if meta.get("candidate_p_push") is not None else None,
                    "active_p_under": float(meta["active_p_under"]) if meta.get("active_p_under") is not None else None,
                    "active_p_push": float(meta["active_p_push"]) if meta.get("active_p_push") is not None else None,
                })
            except (TypeError, ValueError):
                pass

    # Step 3: Paired metrics + game-clustered bootstrap (2000 replicas) + W/L/T + cumulative evolution
    metrics_played: dict[str, Any] = {}
    by_stat_raw: dict[str, dict[str, Any]] = {}
    core_boot_arrays: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    cumulative_by_stat: dict[str, list[dict[str, Any]]] = {}
    core_h2h_totals = {"candidate_wins": 0, "active_wins": 0, "ties": 0, "n_paired": 0}
    all_h2h_totals = {"candidate_wins": 0, "active_wins": 0, "ties": 0, "n_paired": 0}

    for stat, recs in sorted(by_stat_records.items()):
        n_total = len(recs)
        gids_all = np.array([r["game_id"] for r in recs])
        dates_all = np.array([r["game_date"] for r in recs])
        actual_arr = np.array([r["actual"] for r in recs], dtype="float64")
        methods_arr = {
            m: np.array([r[m] for r in recs], dtype="float64")
            for m in ("candidate", "active", "ewma", "median_l10")
        }

        # Primary Active vs Candidate paired sample (NEVER reduced by missing secondary baselines!)
        paired_h2h = (
            np.isfinite(actual_arr)
            & np.isfinite(methods_arr["candidate"])
            & np.isfinite(methods_arr["active"])
        )
        n_paired_h2h = int(paired_h2h.sum())

        # Backward-compatible `metrics_played` using game_id clusters
        method_blocks: dict[str, Any] = {}
        ref_key = "active" if n_paired_h2h > 0 else ("ewma" if np.isfinite(methods_arr["ewma"]).any() else "candidate")
        for m in ("candidate", "active", "ewma", "median_l10"):
            if not np.isfinite(methods_arr[m]).any():
                continue
            m_mask = np.isfinite(actual_arr) & np.isfinite(methods_arr[m]) & np.isfinite(methods_arr[ref_key])
            m_n = int(m_mask.sum())
            if m_n == 0:
                continue
            y_m = actual_arr[m_mask]
            g_m = gids_all[m_mask]
            err_m = methods_arr[m][m_mask] - y_m
            abs_m = np.abs(err_m)
            ref_abs_m = np.abs(methods_arr[ref_key][m_mask] - y_m)
            boot_m = cluster_bootstrap_mae_and_delta(
                g_m, abs_m, ref_abs_m, n_resamples=bootstrap_replicas, seed=bootstrap_seed
            )
            method_blocks[m] = {
                "n_paired": m_n,
                "n_games": len(np.unique(g_m)),
                "coverage": round(m_n / n_total, 4),
                "mae": round(float(np.mean(abs_m)), 4),
                "mae_ci95": boot_m["mae_ci95"],
                "rmse": round(float(np.sqrt(np.mean(err_m ** 2))), 4),
                "bias": round(float(np.mean(err_m)), 4),
                "delta_mae_vs_ref": round(float(np.mean(abs_m - ref_abs_m)), 4),
                "delta_mae_ci95": boot_m["delta_mae_ci95"],
            }
        metrics_played[stat] = {
            "n_played_total": n_total,
            "n_paired": n_paired_h2h if n_paired_h2h > 0 else int(np.isfinite(actual_arr).sum()),
            "cluster_unit": "game_id",
            "reference_method": ref_key,
            "methods": method_blocks,
        }

        policy_method = (
            resolve_stat_policy(cand_entry, stat).method
            if cand_entry is not None
            else (recs[0].get("method") or "lgbm_v1")
        )

        if n_paired_h2h == 0:
            by_stat_raw[stat] = {
                "stat": stat,
                "is_core": stat in CORE_EVAL_STATS,
                "is_flagship": stat in FLAGSHIP_EVAL_STATS,
                "policy_method": policy_method,
                "n_played_total": n_total,
                "n_paired": 0,
                "n_games": 0,
                "n_dates": 0,
                "active": None,
                "candidate": None,
                "comparison": None,
                "head_to_head": None,
                "p_value_two_sided": None,
                "p_value_holm": None,
                "evaluation_stage": "insufficient",
                "evaluation_status": "insufficient_sample",
                "status_reason": "no_paired_observations",
            }
            continue

        y = actual_arr[paired_h2h]
        g_sub = gids_all[paired_h2h]
        d_sub = dates_all[paired_h2h]
        err_cand = methods_arr["candidate"][paired_h2h] - y
        err_act = methods_arr["active"][paired_h2h] - y
        abs_cand = np.abs(err_cand)
        abs_act = np.abs(err_act)

        if stat in CORE_EVAL_STATS:
            core_boot_arrays[stat] = (g_sub, abs_cand, abs_act)

        cand_mae = float(np.mean(abs_cand))
        act_mae = float(np.mean(abs_act))
        cand_rmse = float(np.sqrt(np.mean(err_cand ** 2)))
        act_rmse = float(np.sqrt(np.mean(err_act ** 2)))
        cand_bias = float(np.mean(err_cand))
        act_bias = float(np.mean(err_act))

        delta_mae = cand_mae - act_mae
        delta_rmse = cand_rmse - act_rmse
        delta_abs_bias = abs(cand_bias) - abs(act_bias)
        impr_mae_pct = round((act_mae - cand_mae) / act_mae * 100.0, 2) if act_mae > 1e-12 else None
        impr_rmse_pct = round((act_rmse - cand_rmse) / act_rmse * 100.0, 2) if act_rmse > 1e-12 else None

        cand_wins = int(np.sum(abs_cand < (abs_act - _TIE_TOL)))
        act_wins = int(np.sum(abs_cand > (abs_act + _TIE_TOL)))
        ties = int(n_paired_h2h - cand_wins - act_wins)
        decided = cand_wins + act_wins

        all_h2h_totals["candidate_wins"] += cand_wins
        all_h2h_totals["active_wins"] += act_wins
        all_h2h_totals["ties"] += ties
        all_h2h_totals["n_paired"] += n_paired_h2h
        if stat in CORE_EVAL_STATS:
            core_h2h_totals["candidate_wins"] += cand_wins
            core_h2h_totals["active_wins"] += act_wins
            core_h2h_totals["ties"] += ties
            core_h2h_totals["n_paired"] += n_paired_h2h

        boot_h2h = _game_cluster_bootstrap_h2h(
            g_sub,
            err_cand,
            err_act,
            n_resamples=bootstrap_replicas,
            seed=bootstrap_seed,
        )

        # Cumulative temporal evolution ordered chronologically by game_date
        cum_series: list[dict[str, Any]] = []
        cum_n = 0
        cum_abs_c = 0.0
        cum_abs_a = 0.0
        cum_err_c = 0.0
        cum_err_a = 0.0
        cum_w = 0
        cum_l = 0
        cum_t = 0
        cum_games: set[str] = set()
        for day_str in sorted({str(d) for d in d_sub}):
            day_mask = d_sub == day_str
            day_n = int(day_mask.sum())
            day_games = {str(g) for g in g_sub[day_mask]}
            cum_games.update(day_games)
            cum_n += day_n
            cum_abs_c += float(np.sum(abs_cand[day_mask]))
            cum_abs_a += float(np.sum(abs_act[day_mask]))
            cum_err_c += float(np.sum(err_cand[day_mask]))
            cum_err_a += float(np.sum(err_act[day_mask]))
            day_w = int(np.sum(abs_cand[day_mask] < (abs_act[day_mask] - _TIE_TOL)))
            day_l = int(np.sum(abs_cand[day_mask] > (abs_act[day_mask] + _TIE_TOL)))
            day_t = day_n - day_w - day_l
            cum_w += day_w
            cum_l += day_l
            cum_t += day_t

            c_mae = cum_abs_c / cum_n
            a_mae = cum_abs_a / cum_n
            cum_series.append({
                "game_date": day_str,
                "n_games_day": len(day_games),
                "n_rows_day": day_n,
                "n_games_cum": len(cum_games),
                "n_rows_cum": cum_n,
                "active_mae_cum": round(a_mae, 4),
                "candidate_mae_cum": round(c_mae, 4),
                "delta_mae_cum": round(c_mae - a_mae, 4),
                "improvement_mae_pct_cum": (
                    round((a_mae - c_mae) / a_mae * 100.0, 2) if a_mae > 1e-12 else None
                ),
                "active_bias_cum": round(cum_err_a / cum_n, 4),
                "candidate_bias_cum": round(cum_err_c / cum_n, 4),
                "candidate_wins_cum": cum_w,
                "active_wins_cum": cum_l,
                "ties_cum": cum_t,
            })
        cumulative_by_stat[stat] = cum_series

        by_stat_raw[stat] = {
            "stat": stat,
            "is_core": stat in CORE_EVAL_STATS,
            "is_flagship": stat in FLAGSHIP_EVAL_STATS,
            "policy_method": policy_method,
            "n_played_total": n_total,
            "n_paired": n_paired_h2h,
            "n_games": int(boot_h2h["n_games"]),
            "n_dates": len({str(d) for d in d_sub}),
            "active": {
                "mae": round(act_mae, 4),
                "mae_ci95": boot_h2h["active_mae_ci95"],
                "rmse": round(act_rmse, 4),
                "bias": round(act_bias, 4),
            },
            "candidate": {
                "mae": round(cand_mae, 4),
                "mae_ci95": boot_h2h["candidate_mae_ci95"],
                "rmse": round(cand_rmse, 4),
                "bias": round(cand_bias, 4),
            },
            "comparison": {
                "delta_mae": round(delta_mae, 4),
                "delta_mae_ci95": boot_h2h["delta_mae_ci95"],
                "improvement_mae_pct": impr_mae_pct,
                "improvement_mae_pct_ci95": boot_h2h["improvement_mae_pct_ci95"],
                "delta_rmse": round(delta_rmse, 4),
                "delta_rmse_ci95": boot_h2h["delta_rmse_ci95"],
                "improvement_rmse_pct": impr_rmse_pct,
                "delta_abs_bias": round(delta_abs_bias, 4),
                "ci_valid": bool(boot_h2h["ci_valid"]),
                "cluster_unit": "game_id",
            },
            "head_to_head": {
                "candidate_wins": cand_wins,
                "active_wins": act_wins,
                "ties": ties,
                "candidate_win_rate_excl_ties_pct": (
                    round(cand_wins / decided * 100.0, 2) if decided > 0 else None
                ),
                "candidate_win_rate_all_pct": round(cand_wins / n_paired_h2h * 100.0, 2),
            },
            "p_value_two_sided": boot_h2h["p_value_two_sided"],
            "p_value_holm": None,
        }

    # Step 4: Multiple-comparison control (Holm-Bonferroni) across core family & secondary stats
    core_pvals = {
        s: by_stat_raw[s]["p_value_two_sided"]
        for s in CORE_EVAL_STATS
        if s in by_stat_raw and by_stat_raw[s]["n_paired"] > 0
    }
    core_p_holm = _holm_bonferroni(core_pvals)
    all_pvals = {
        s: blk["p_value_two_sided"]
        for s, blk in by_stat_raw.items()
        if blk["n_paired"] > 0
    }
    all_p_holm = _holm_bonferroni(all_pvals)

    by_stat: dict[str, Any] = {}
    for stat, blk in sorted(by_stat_raw.items()):
        p_holm = core_p_holm.get(stat) if stat in CORE_EVAL_STATS else all_p_holm.get(stat)
        blk["p_value_holm"] = p_holm
        blk["p_value_holm_all_stats"] = all_p_holm.get(stat)
        blk["multiple_testing_family"] = "core_8_stats" if stat in CORE_EVAL_STATS else "all_evaluated_stats"
        comp = blk.get("comparison")
        stage, status, reason = _classify_stat_evaluation(
            n_games=int(blk["n_games"]),
            n_paired=int(blk["n_paired"]),
            improvement_mae_pct=comp["improvement_mae_pct"] if comp else None,
            delta_mae_ci95=comp["delta_mae_ci95"] if comp else None,
            p_holm=p_holm,
            min_practical_improvement_pct=float(min_practical_improvement_pct),
        )
        blk["evaluation_stage"] = stage
        blk["evaluation_status"] = status
        blk["status_reason"] = reason
        by_stat[stat] = blk

    # Step 5: Joint weighted relative improvement across core stats (never mixing raw error scales!)
    core_weighted = _joint_core_relative_bootstrap(
        core_boot_arrays,
        CORE_STAT_WEIGHTS,
        n_resamples=bootstrap_replicas,
        seed=bootstrap_seed,
    )

    # Cumulative weighted core relative improvement by date
    core_dates = sorted({
        pt["game_date"]
        for s in CORE_EVAL_STATS
        for pt in cumulative_by_stat.get(s, [])
    })
    cum_lookup = {
        s: {pt["game_date"]: pt for pt in cumulative_by_stat.get(s, [])}
        for s in CORE_EVAL_STATS
    }
    core_weighted_evolution: list[dict[str, Any]] = []
    last_seen: dict[str, dict[str, Any]] = {}
    for day_str in core_dates:
        for s in CORE_EVAL_STATS:
            if day_str in cum_lookup[s]:
                last_seen[s] = cum_lookup[s][day_str]
        avail = [
            s for s in CORE_EVAL_STATS
            if s in last_seen and last_seen[s].get("improvement_mae_pct_cum") is not None
        ]
        if not avail:
            continue
        w_sum = sum(CORE_STAT_WEIGHTS[s] for s in avail)
        w_impr = sum((CORE_STAT_WEIGHTS[s] / w_sum) * float(last_seen[s]["improvement_mae_pct_cum"]) for s in avail)
        max_games = max(int(last_seen[s]["n_games_cum"]) for s in avail)
        max_rows = max(int(last_seen[s]["n_rows_cum"]) for s in avail)
        core_weighted_evolution.append({
            "game_date": day_str,
            "n_games_cum": max_games,
            "n_player_games_cum": max_rows,
            "weighted_improvement_mae_pct_cum": round(w_impr, 2),
            "stats_included": avail,
        })

    # Step 6: Consecutive NBA calendar dates & capture coverage
    cal_dates: list[str] = []
    if covered_dates:
        min_d = window_start_date or min(covered_dates)
        max_d = window_end_date or max(covered_dates)
        cal_rows = con.execute(
            """
            SELECT DISTINCT game_date::VARCHAR
            FROM games
            WHERE game_date BETWEEN ?::DATE AND ?::DATE
            ORDER BY 1
            """,
            [min_d, max_d],
        ).fetchall()
        cal_dates = [str(r[0]) for r in cal_rows]
    consecutive_dates = _longest_consecutive_nba_dates(covered_dates, cal_dates)

    coverage_by_date: list[dict[str, Any]] = []
    total_finalized_games = 0
    total_captured_finalized_games = 0
    for d in sorted(covered_dates):
        official_gids = games_by_date.get(d, set())
        captured_cnt = len(captured_matchups_by_date.get(d, set()))
        resolved_cnt = len(resolved_games_by_date.get(d, set()))
        official_cnt = len(official_gids)
        if official_cnt > 0:
            total_finalized_games += official_cnt
            total_captured_finalized_games += min(resolved_cnt, official_cnt)
        coverage_by_date.append({
            "game_date": d,
            "official_games_in_db": official_cnt,
            "captured_games": captured_cnt,
            "resolved_games": resolved_cnt,
            "missed_games": max(0, official_cnt - resolved_cnt) if official_cnt > 0 else 0,
            "coverage_pct": (
                round(min(resolved_cnt, official_cnt) / official_cnt * 100.0, 2)
                if official_cnt > 0
                else None
            ),
            "status": "finalized_date" if official_cnt > 0 else "pending_date",
        })

    total_pg = len(seen_pg)
    evaluable_pg = strata_counts["played"] + strata_counts["confirmed_dnp"] + strata_counts["unknown_absence"]

    # Step 7: Global formal vs exploratory evaluation status (pre-specified criteria, zero auto-promotion)
    core_present = [s for s in CORE_EVAL_STATS if s in by_stat]
    all_core_formal = (
        len(core_present) == len(CORE_EVAL_STATS)
        and all(by_stat[s]["evaluation_stage"] == "formal" for s in CORE_EVAL_STATS)
    )
    all_core_prelim = (
        len(core_present) == len(CORE_EVAL_STATS)
        and all(by_stat[s]["evaluation_stage"] in {"preliminary", "formal"} for s in CORE_EVAL_STATS)
    )
    meets_global_formal = (
        consecutive_dates >= PROSPECTIVE_MIN_DATES
        and evaluable_pg >= PROSPECTIVE_TARGET_ROWS
        and all_core_formal
    )

    w_impr = core_weighted.get("weighted_improvement_mae_pct")
    w_ci = core_weighted.get("weighted_improvement_mae_pct_ci95")
    core_inferior_stats = [
        s for s in core_present if by_stat[s]["evaluation_status"] == "candidate_inferior"
    ]
    flagship_inferior_stats = [
        s for s in FLAGSHIP_EVAL_STATS if s in by_stat and by_stat[s]["evaluation_status"] == "candidate_inferior"
    ]
    core_superior_stats = [
        s for s in core_present if by_stat[s]["evaluation_status"] == "candidate_superior"
    ]

    if meets_global_formal:
        global_stage = "formal"
        if flagship_inferior_stats or (
            w_ci is not None and w_ci[1] < 0.0 and w_impr is not None and w_impr <= -min_practical_improvement_pct
        ):
            global_status = "candidate_inferior"
            global_reason = (
                "flagship_stat_formal_regression"
                if flagship_inferior_stats
                else "weighted_core_ci_below_zero_and_exceeds_practical_threshold"
            )
        elif (
            w_ci is not None
            and w_ci[0] > 0.0
            and w_impr is not None
            and w_impr >= min_practical_improvement_pct
            and not core_inferior_stats
        ):
            global_status = "candidate_superior"
            global_reason = "weighted_core_ci_above_zero_meets_practical_threshold_no_core_regression"
        else:
            global_status = "inconclusive"
            if w_ci is not None and w_ci[0] > 0.0 and w_impr is not None and w_impr < min_practical_improvement_pct:
                global_reason = "statistically_positive_but_below_practical_threshold"
            elif core_inferior_stats:
                global_reason = "mixed_results_with_core_stat_regression"
            else:
                global_reason = "weighted_core_ci_crosses_zero"
        exploratory_status = global_status
        exploratory_reason = global_reason
    else:
        global_stage = "preliminary" if all_core_prelim else "insufficient"
        global_status = "insufficient_sample"
        missing_parts: list[str] = []
        if consecutive_dates < PROSPECTIVE_MIN_DATES:
            missing_parts.append(f"consecutive_dates:{consecutive_dates}/{PROSPECTIVE_MIN_DATES}")
        if evaluable_pg < PROSPECTIVE_TARGET_ROWS:
            missing_parts.append(f"evaluable_player_games:{evaluable_pg}/{PROSPECTIVE_TARGET_ROWS}")
        if not all_core_formal:
            missing_parts.append("core_stats_below_formal_threshold")
        global_reason = "formal_protocol_not_met:" + ",".join(missing_parts)

        # Separate non-binding daily exploratory readout (explicitly labeled exploratory)
        if not all_core_prelim or w_ci is None or w_impr is None:
            exploratory_status = "insufficient_sample"
            exploratory_reason = "below_preliminary_core_threshold"
        elif w_ci[1] < 0.0 and w_impr <= -min_practical_improvement_pct:
            exploratory_status = "candidate_inferior"
            exploratory_reason = "exploratory_preliminary_regression_signal"
        elif w_ci[0] > 0.0 and w_impr >= min_practical_improvement_pct and not core_inferior_stats:
            exploratory_status = "candidate_superior"
            exploratory_reason = "exploratory_preliminary_improvement_signal"
        else:
            exploratory_status = "inconclusive"
            exploratory_reason = (
                "exploratory_below_practical_threshold"
                if (w_ci[0] > 0.0 and w_impr < min_practical_improvement_pct)
                else "exploratory_ci_crosses_zero"
            )

    core_decided = core_h2h_totals["candidate_wins"] + core_h2h_totals["active_wins"]
    all_decided = all_h2h_totals["candidate_wins"] + all_h2h_totals["active_wins"]

    over_under_cal = _evaluate_over_under_calibration_from_records(
        ou_records,
        bootstrap_replicas=bootstrap_replicas,
        bootstrap_seed=bootstrap_seed,
    )

    return {
        "model_id": model_id,
        "protocol_version": EVALUATION_PROTOCOL_VERSION,
        "auto_promotion_enabled": False,
        "dedup_rule": DEDUP_RULE,
        "experiment": {
            "active_model_id": selected_active_id,
            "candidate_model_id": model_id,
            "rotation_policy": selected_rot_policy,
            "protocol_version": EVALUATION_PROTOCOL_VERSION,
            "excluded_other_experiments_snapshots": excluded_other_experiments,
            "available_experiments": available_experiments,
        },
        "window": {
            "start_date": window_start_date,
            "end_date": window_end_date,
        },
        "protocol": {
            "version": EVALUATION_PROTOCOL_VERSION,
            "bootstrap_cluster_unit": "game_id",
            "bootstrap_replicas": int(bootstrap_replicas),
            "bootstrap_seed": int(bootstrap_seed),
            "confidence_level": 0.95,
            "min_practical_mae_improvement_pct": float(min_practical_improvement_pct),
            "multiple_comparison_method": "holm_bonferroni",
            "preliminary_stat_threshold": {
                "min_games": PRELIMINARY_MIN_GAMES,
                "min_paired_rows": PRELIMINARY_MIN_PAIRED_ROWS,
            },
            "formal_stat_threshold": {
                "min_games": FORMAL_MIN_GAMES,
                "min_paired_rows": FORMAL_MIN_PAIRED_ROWS,
            },
            "global_formal_threshold": {
                "min_consecutive_dates": PROSPECTIVE_MIN_DATES,
                "target_player_game_rows": PROSPECTIVE_TARGET_ROWS,
                "require_all_core_stats_formal": True,
            },
            "core_stats": list(CORE_EVAL_STATS),
            "flagship_stats": list(FLAGSHIP_EVAL_STATS),
            "core_stat_weights": dict(CORE_STAT_WEIGHTS),
            "aggregation_rule": "weighted_relative_mae_improvement_pct_never_mix_raw_units",
        },
        "protocol_target": {
            "min_consecutive_dates": PROSPECTIVE_MIN_DATES,
            "target_player_game_rows": PROSPECTIVE_TARGET_ROWS,
        },
        "evaluation": {
            "formal_stage": global_stage,
            "status": global_status,
            "status_reason": global_reason,
            "is_formal_ready": meets_global_formal,
            "exploratory_status": exploratory_status,
            "exploratory_reason": exploratory_reason,
            "weighted_core_relative": core_weighted,
            "core_stats_superior": core_superior_stats,
            "core_stats_inferior": core_inferior_stats,
            "flagship_stats_inferior": flagship_inferior_stats,
            "core_head_to_head": {
                **core_h2h_totals,
                "candidate_win_rate_excl_ties_pct": (
                    round(core_h2h_totals["candidate_wins"] / core_decided * 100.0, 2)
                    if core_decided > 0
                    else None
                ),
            },
            "all_stats_head_to_head": {
                **all_h2h_totals,
                "candidate_win_rate_excl_ties_pct": (
                    round(all_h2h_totals["candidate_wins"] / all_decided * 100.0, 2)
                    if all_decided > 0
                    else None
                ),
            },
        },
        "counts": {
            "raw_snapshots": len(raw_rows),
            "excluded_non_prospective_snapshots": excluded_non_prospective,
            "excluded_other_experiments_snapshots": excluded_other_experiments,
            "deduplicated_prospective_snapshots": len(eligible_entries),
            "captured_player_games": total_pg,
            "pending_settlement_player_games": strata_counts["pending_game"] + strata_counts["incomplete_boxscore"],
            "resolution_rejected_player_games": strata_counts["resolution_rejected"],
            "evaluable_player_games": evaluable_pg,
            "played_player_games": strata_counts["played"],
            "predictions": pred_counts,
            "distinct_games_eligible": int(core_weighted.get("n_games", 0)),
        },
        "resolution_diagnostics": resolution_counts,
        "capture_coverage": {
            "finalized_dates_count": sum(1 for item in coverage_by_date if item["status"] == "finalized_date"),
            "pending_dates_count": sum(1 for item in coverage_by_date if item["status"] == "pending_date"),
            "official_games_on_finalized_dates": total_finalized_games,
            "captured_games_on_finalized_dates": total_captured_finalized_games,
            "missed_games_on_finalized_dates": max(0, total_finalized_games - total_captured_finalized_games),
            "game_capture_coverage_pct": (
                round(total_captured_finalized_games / total_finalized_games * 100.0, 2)
                if total_finalized_games > 0
                else None
            ),
            "by_date": coverage_by_date,
        },
        "progress": {
            "observed_distinct_dates": len(covered_dates),
            "consecutive_nba_dates": consecutive_dates,
            "consecutive_dates_pct": round(min(100.0, consecutive_dates / PROSPECTIVE_MIN_DATES * 100.0), 1),
            "evaluable_rows_pct": round(min(100.0, evaluable_pg / PROSPECTIVE_TARGET_ROWS * 100.0), 1),
            "meets_minimum_consecutive_dates": consecutive_dates >= PROSPECTIVE_MIN_DATES,
            "meets_target_rows": evaluable_pg >= PROSPECTIVE_TARGET_ROWS,
            "verified_injury_capture_coverage": (
                round(strata_counts["with_verified_injury_capture"] / total_pg, 4) if total_pg else 0.0
            ),
            "wowy_signal_coverage": (
                round(strata_counts["with_wowy_signal"] / total_pg, 4) if total_pg else 0.0
            ),
        },
        "strata_counts": strata_counts,
        "by_stat": by_stat,
        "cumulative_evolution": {
            "core_weighted_relative": core_weighted_evolution,
            "by_stat": cumulative_by_stat,
        },
        "over_under_calibration": over_under_cal,
        "metrics_played": metrics_played,
    }


def capture_slate_shadow_predictions(
    con: duckdb.DuckDBPyConnection,
    *,
    active_simulator: WhatIfSimulator,
    candidate_simulator: WhatIfSimulator,
    candidate_entry: ModelRegistryEntry,
    active_model_id: str,
    games: list[dict[str, Any]],
    game_date_str: str,
    slate_meta: dict[str, Any] | None = None,
    injury_context: dict[str, Any] | None = None,
    experimental_variant: str | None = "budget",
    storage_repo: str | None = None,
) -> dict[str, Any]:
    """Operational pregame shadow capture for a full NBA slate reusing active projections and injuries."""
    from nba_stats.data.historical_context import HistoryBoundary

    now_utc = datetime.now(UTC)
    day = datetime.fromisoformat(game_date_str[:10]).date()
    inj_prov = (injury_context or {}).get("history_provenance") or {}
    injury_capture_id = inj_prov.get("capture_id")
    by_name = (injury_context or {}).get("by_name") or {}

    captured_runs = 0
    skipped_games: list[dict[str, Any]] = []
    team_results: list[dict[str, Any]] = []

    for game in games:
        gid = str(game.get("game_id") or "")
        status_name = str(game.get("status_name") or "").strip().upper()
        status = str(game.get("game_status") or game.get("status") or "").strip()
        game_state = str(game.get("game_state") or "").strip()
        if not game_state and (
            status_name == "STATUS_SCHEDULED" or status.upper() in {"SCHEDULED", "PREGAME", "PRE"}
        ):
            game_state = "pre"
        decision = evaluate_game_pregame_policy(
            {
                **game,
                "game_state": game_state,
                "game_status": status,
                "commence_time_utc": game.get("tipoff_utc") or game.get("commence_time_utc"),
            },
            ref_date=day,
            now_utc=now_utc,
            slate_meta=slate_meta,
            con=con,
        )
        if not gid or not decision.eligible or decision.cutoff_utc is None:
            skipped_games.append({"game_id": gid, "reason": decision.reason if gid else "missing_game_id"})
            continue

        home_id = game.get("home_team_id")
        away_id = game.get("away_team_id")
        if home_id is None or away_id is None:
            skipped_games.append({"game_id": gid, "reason": "missing_team_ids"})
            continue

        first_year = day.year if day.month >= 7 else day.year - 1
        season = f"{first_year}-{(first_year + 1) % 100:02d}"
        boundary = HistoryBoundary.build(game_date_str[:10], now_utc)

        for tid, opp_id, is_home in ((int(away_id), int(home_id), False), (int(home_id), int(away_id), True)):
            active_payload = active_simulator.simulate_team(
                team_id=tid,
                opponent_team_id=opp_id,
                is_home=is_home,
                include_base=False,
                include_shap=False,
                game_date=game_date_str[:10],
                game_id=gid,
                injury_context=injury_context,
                source="shadow_active_ref",
            )
            rows = active_payload.get("rows") or []
            if not rows:
                continue
            players = tuple((int(r["player_id"]), str(r["player_name"])) for r in rows)
            active_projs: dict[int, dict[str, float]] = {}
            for r in rows:
                scen = r.get("scenario")
                if scen is not None:
                    active_projs[int(r["player_id"])] = (
                        scen.model_dump() if hasattr(scen, "model_dump") else dict(scen)
                    )

            ctx = PregameContext(
                game_id=gid,
                boundary=boundary,
                season=season,
                team_id=tid,
                opponent_id=opp_id,
                is_home=is_home,
                players=players,
            )
            res = run_shadow_comparison(
                con,
                candidate_simulator,
                candidate_entry,
                ctx,
                active_projections=active_projs,
                active_model_id=active_model_id,
                tipoff_utc=decision.cutoff_utc,
                game_status=decision.game_state_category,
                retrospective=False,
                injury_capture_id=injury_capture_id,
                experimental_variant=experimental_variant,
                complete_rotation=False,
                persist=True,
                storage_repo=storage_repo,
                generated_at_override=now_utc,
            )
            if res["persisted"]:
                captured_runs += 1
            team_results.append({
                "game_id": gid,
                "team_id": tid,
                "run_id": res["run_id"],
                "persisted": res["persisted"],
                "prospective_eligible": res["prospective_eligible"],
                "players_count": len(players),
            })

    captured_game_ids = {t["game_id"] for t in team_results if t.get("persisted")}
    eligible_game_ids = {t["game_id"] for t in team_results}
    scheduled_count = len(games)
    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "model_id": candidate_entry.model_id,
        "active_model_id": active_model_id,
        "game_date": game_date_str[:10],
        "captured_runs": captured_runs,
        "teams_processed": len(team_results),
        "scheduled_games_in_slate": scheduled_count,
        "eligible_games_in_slate": len(eligible_game_ids),
        "captured_games_count": len(captured_game_ids),
        "capture_coverage_pct": (
            round(len(eligible_game_ids) / scheduled_count * 100.0, 2) if scheduled_count > 0 else 0.0
        ),
        "skipped_games": skipped_games,
        "injury_capture_id": injury_capture_id,
        "injury_report_players": len(by_name),
        "teams": team_results,
    }
