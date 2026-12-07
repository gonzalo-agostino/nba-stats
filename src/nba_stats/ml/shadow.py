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
from nba_stats.ml.phase14_evaluation import (
    BOOTSTRAP_REPLICAS,
    BOOTSTRAP_SEED,
    cluster_bootstrap_mae_and_delta,
)
from nba_stats.ml.registry import ModelRegistryEntry, resolve_stat_policy
from nba_stats.ml.rotation_evaluation import COMPOSITES, historical_baselines
from nba_stats.simulator.rotation import RotationOptions
from nba_stats.simulator.what_if import WhatIfSimulator

SHADOW_SOURCE = "shadow_candidate"
PROSPECTIVE_MIN_DATES = 14
PROSPECTIVE_TARGET_ROWS = 2000
DEDUP_RULE = "latest_valid_pregame_cutoff_before_tipoff"
SHADOW_STATS: tuple[str, ...] = (
    "min", "pts", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov", "pf", "fga", "ftm",
)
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


def grade_prospective_shadow(
    con: duckdb.DuckDBPyConnection,
    model_id: str,
    *,
    window_start_date: str | None = None,
    window_end_date: str | None = None,
    bootstrap_replicas: int = BOOTSTRAP_REPLICAS,
    bootstrap_seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Grade strictly prospective, deduplicated shadow predictions with paired metrics and bootstrap."""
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

    # Filter strictly prospective rows & apply deterministic canonical deduplication
    excluded_non_prospective = 0
    dedup_candidates: dict[
        tuple[str, int, str],
        tuple[tuple[datetime, datetime, int, str], tuple[Any, ...], dict[str, Any], ResolvedShadowGame],
    ] = {}
    for rec in raw_rows:
        run_id = str(rec[0])
        gdate = str(rec[1])[:10] if rec[1] is not None else ""
        tid = int(rec[2]) if rec[2] is not None else None
        opp_tid = int(rec[3]) if rec[3] is not None else None
        raw_gid = str(rec[4] or "")
        pid, stat = int(rec[5]), str(rec[6])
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

        resolved = _resolve_shadow_game(
            raw_game_id=raw_gid,
            game_date=gdate,
            team_id=tid,
            opponent_team_id=opp_tid,
            index=game_index,
        )
        # Canonical deduplication key unifies synthetic espn_* and official NBA IDs for the same matchup
        key = (resolved.canonical_matchup_key, pid, stat)
        rank_key = (cutoff_dt, avail_dt, 0 if resolved.is_synthetic else 1, run_id)
        prev = dedup_candidates.get(key)
        if prev is None or rank_key > prev[0]:
            dedup_candidates[key] = (rank_key, rec, meta, resolved)

    eligible_entries = list(dedup_candidates.values())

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
        elif not resolved.is_finalized or team_tot_min is None:
            outcome_class = "pending_game"
        elif team_tot_min < 235.0:
            outcome_class = "incomplete_boxscore"
        elif actual_min is not None and float(actual_min) > 0.0:
            outcome_class = "played"
        elif (actual_min is not None and float(actual_min) == 0.0) or meta.get("availability") == "confirmed_out":
            outcome_class = "confirmed_dnp"
        else:
            outcome_class = "unknown_absence"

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

        by_stat_records.setdefault(stat, []).append({
            "game_date": gdate,
            "game_id": resolved.canonical_cluster_id,
            "actual": float(act),
            "candidate": pred_val,
            "active": float(meta["active_value"]) if meta.get("active_value") is not None else np.nan,
            "ewma": float(meta["baseline_ewma"]) if meta.get("baseline_ewma") is not None else np.nan,
            "median_l10": (
                float(meta["baseline_median_l10"]) if meta.get("baseline_median_l10") is not None else np.nan
            ),
        })

    # Compute paired metrics + cluster bootstrap by game_date
    metrics_played: dict[str, Any] = {}
    for stat, recs in sorted(by_stat_records.items()):
        n_total = len(recs)
        dates_all = np.array([r["game_date"] for r in recs])
        actual_arr = np.array([r["actual"] for r in recs], dtype="float64")
        methods_arr = {
            m: np.array([r[m] for r in recs], dtype="float64")
            for m in ("candidate", "active", "ewma", "median_l10")
        }
        # Evaluate candidate vs each comparator on identical paired finite rows
        paired_all = np.isfinite(actual_arr) & np.isfinite(methods_arr["candidate"])
        available_methods = ["candidate"]
        for m in ("active", "ewma", "median_l10"):
            if np.isfinite(methods_arr[m]).any():
                available_methods.append(m)
                paired_all &= np.isfinite(methods_arr[m])

        n_paired = int(paired_all.sum())
        method_blocks: dict[str, Any] = {}
        if n_paired > 0:
            y = actual_arr[paired_all]
            d_sub = dates_all[paired_all]
            ref_key = "active" if "active" in available_methods else ("ewma" if "ewma" in available_methods else "candidate")
            ref_abs = np.abs(methods_arr[ref_key][paired_all] - y)
            for m in available_methods:
                err = methods_arr[m][paired_all] - y
                abs_err = np.abs(err)
                boot = cluster_bootstrap_mae_and_delta(
                    d_sub, abs_err, ref_abs, n_resamples=bootstrap_replicas, seed=bootstrap_seed
                )
                method_blocks[m] = {
                    "n_paired": n_paired,
                    "coverage": round(n_paired / n_total, 4),
                    "mae": round(float(np.mean(abs_err)), 4),
                    "mae_ci95": boot["mae_ci95"],
                    "rmse": round(float(np.sqrt(np.mean(err ** 2))), 4),
                    "bias": round(float(np.mean(err)), 4),
                    "delta_mae_vs_ref": round(float(np.mean(abs_err - ref_abs)), 4),
                    "delta_mae_ci95": boot["delta_mae_ci95"],
                }
        metrics_played[stat] = {
            "n_played_total": n_total,
            "n_paired": n_paired,
            "reference_method": "active" if "active" in available_methods else "ewma",
            "methods": method_blocks,
        }

    # Consecutive NBA calendar dates check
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

    # Capture coverage vs scheduled/played official NBA games on finalized dates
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
    return {
        "model_id": model_id,
        "dedup_rule": DEDUP_RULE,
        "window": {
            "start_date": window_start_date,
            "end_date": window_end_date,
        },
        "protocol_target": {
            "min_consecutive_dates": PROSPECTIVE_MIN_DATES,
            "target_player_game_rows": PROSPECTIVE_TARGET_ROWS,
        },
        "counts": {
            "raw_snapshots": len(raw_rows),
            "excluded_non_prospective_snapshots": excluded_non_prospective,
            "deduplicated_prospective_snapshots": len(eligible_entries),
            "captured_player_games": total_pg,
            "pending_settlement_player_games": strata_counts["pending_game"] + strata_counts["incomplete_boxscore"],
            "resolution_rejected_player_games": strata_counts["resolution_rejected"],
            "evaluable_player_games": evaluable_pg,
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
