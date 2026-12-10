"""Shadow mode comparison, per-stat selection, and prospective grading (Phase 1.5)."""

from __future__ import annotations

import itertools
import json
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import duckdb
import numpy as np

from nba_stats.api.odds import (
    AUTO_TRACK_EXCLUDED_STATS,
    DEFAULT_MIN_EDGE_BY_STAT,
    MARKET_TO_STAT,
    PREFERRED_BOOKMAKERS,
)
from nba_stats.api.paper_trading import (
    EPSILON,
    compute_pick_profit,
    is_synthetic_game_id,
    settle_pick_outcome,
    summarize_performance,
)
from nba_stats.data.injury_history import normalize_name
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
MARKET_PROTOCOL_VERSION = "shadow-market-v1"
SHADOW_EPOCH_V2_ID = "v2"
SHADOW_EPOCH_V1_ID = "v1_legacy"
VALID_EPOCHS: tuple[str, ...] = (SHADOW_EPOCH_V2_ID, SHADOW_EPOCH_V1_ID, "all")
SHADOW_EPOCH_V2_START_UTC = datetime(2026, 12, 9, 19, 44, 57, tzinfo=UTC)
SHADOW_EPOCH_V2_START_DATE = "2026-12-09"
SHADOW_EPOCH_V2_RELEASE_COMMIT = "a0bc31c4b765f34f65421459bcd8d9d8af30370e"
SHADOW_EPOCH_V2_MERGE_COMMIT = "c14c50373a60da05d60fd459b1e571561336bad9"
PROSPECTIVE_MIN_DATES = 14
PROSPECTIVE_TARGET_ROWS = 2000
PRELIMINARY_MIN_GAMES = 10
PRELIMINARY_MIN_PAIRED_ROWS = 100
FORMAL_MIN_GAMES = 30
FORMAL_MIN_PAIRED_ROWS = 300
DEFAULT_PRACTICAL_IMPROVEMENT_PCT = 2.0
DEDUP_RULE = "latest_valid_pregame_cutoff_before_tipoff"
MARKET_LINE_SELECTION_POLICY = "latest_pre_decision_complete_pair_preferred_bookmaker_main_line"
ROTATION_MIN_PROJECTED_MINUTES = 20.0
VALID_COHORTS: tuple[str, ...] = ("market_lines", "rotation", "all")
MARKET_EVAL_MIN_GAMES = 30
MARKET_EVAL_MIN_DECIDED_PICKS = 100
SHADOW_STATS: tuple[str, ...] = (
    "min", "pts", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov", "pf", "fga", "ftm",
)
CORE_EVAL_STATS: tuple[str, ...] = (
    "min", "pts", "reb", "ast", "pra", "pr", "pa", "ra",
)
BETTABLE_CORE_STATS: tuple[str, ...] = (
    "pts", "reb", "ast", "pra", "pr", "pa", "ra",
)
AUXILIARY_DRIVER_STATS: tuple[str, ...] = ("min",)
AUXILIARY_SECONDARY_STATS: tuple[str, ...] = ("stl", "blk", "tov", "pf", "fga", "ftm")
FLAGSHIP_EVAL_STATS: tuple[str, ...] = ("pts", "pra", "min")
BETTABLE_FLAGSHIP_STATS: tuple[str, ...] = ("pts", "pra")
CORE_STAT_WEIGHTS: dict[str, float] = {stat: 1.0 / len(CORE_EVAL_STATS) for stat in CORE_EVAL_STATS}
BETTABLE_STAT_WEIGHTS: dict[str, float] = {
    stat: 1.0 / len(BETTABLE_CORE_STATS) for stat in BETTABLE_CORE_STATS
}
_BOOKMAKER_PRIORITY: dict[str, int] = {bm: idx for idx, bm in enumerate(PREFERRED_BOOKMAKERS)}
_BETTABLE_STAT_SET = frozenset(BETTABLE_CORE_STATS)
_DISAGREEMENT_FILTER_TYPES = frozenset(
    {"opposite_sides_picks", "only_candidate_picks", "only_active_picks", "opposite_sides_no_pick"}
)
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


def _date_window_bounds(scoped_dates: list[str], pad_days: int) -> tuple[str, str] | None:
    if not scoped_dates:
        return None
    parsed_days = []
    for ds in scoped_dates:
        try:
            parsed_days.append(datetime.fromisoformat(ds[:10]).date())
        except ValueError:
            return None
    lo = min(parsed_days) - timedelta(days=pad_days)
    hi = max(parsed_days) + timedelta(days=pad_days)
    return lo.isoformat(), hi.isoformat()


def _scoped_date_or_id_where(
    *,
    date_col: str,
    id_col: str,
    bounds: tuple[str, str] | None,
    ids: list[str],
) -> tuple[str, list[Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if bounds is not None:
        clauses.append(f"{date_col} BETWEEN ?::DATE AND ?::DATE")
        params.extend([bounds[0], bounds[1]])
    if ids:
        clauses.append(f"{id_col} IN (SELECT UNNEST(?::VARCHAR[]))")
        params.append(ids)
    if not clauses:
        return "", []
    return "WHERE (" + " OR ".join(clauses) + ")", params


def _build_official_game_index(
    con: duckdb.DuckDBPyConnection,
    *,
    game_dates: set[str] | None = None,
    raw_game_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Build read-only lookup maps of official NBA games, boxscore finality, and team minutes."""
    partial_flags: dict[str, bool] = {}
    log_teams_by_game: dict[str, set[int]] = {}
    log_dates_by_game: dict[str, set[str]] = {}
    team_min_map: dict[tuple[str, int], float] = {}
    player_logs_by_game_player: dict[tuple[str, int], dict[str, float | None]] = {}

    scoped_dates = sorted({str(d)[:10] for d in (game_dates or ()) if d and len(str(d)) >= 10})
    scoped_gids = sorted({str(g).strip() for g in (raw_game_ids or ()) if g and not is_synthetic_game_id(str(g))})
    if game_dates is not None and not scoped_dates and not scoped_gids:
        return {
            "by_id": {},
            "by_date_pair": {},
            "by_date_team": {},
            "games_by_date": {},
            "team_min_map": {},
            "player_logs": {},
        }

    bounds = _date_window_bounds(scoped_dates, pad_days=7) if game_dates is not None else None
    logs_where, logs_params = (
        _scoped_date_or_id_where(date_col="game_date", id_col="game_id", bounds=bounds, ids=scoped_gids)
        if (game_dates is not None and (bounds is not None or not scoped_dates))
        else ("", [])
    )

    log_rows = con.execute(
        f"""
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
        {logs_where}
        """,
        logs_params,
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
        games_where, games_params = (
            _scoped_date_or_id_where(date_col="game_date", id_col="game_id", bounds=bounds, ids=scoped_gids)
            if (game_dates is not None and (bounds is not None or not scoped_dates))
            else ("", [])
        )
        game_rows = con.execute(
            f"""
            SELECT game_id, game_date::VARCHAR, home_team_id, away_team_id, home_pts, away_pts
            FROM games
            {games_where}
            """,
            games_params,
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


def _classify_snapshot_epoch(meta: Mapping[str, Any], cutoff_dt: datetime | None) -> str:
    """Classify a shadow snapshot deterministically into Epoch V2 (parity + Phase C) vs V1 legacy."""
    raw_epoch = str(meta.get("evaluation_epoch") or "").strip().lower()
    if raw_epoch == SHADOW_EPOCH_V2_ID:
        return SHADOW_EPOCH_V2_ID
    if raw_epoch in {SHADOW_EPOCH_V1_ID, "v1"}:
        return SHADOW_EPOCH_V1_ID
    if cutoff_dt is not None and cutoff_dt >= SHADOW_EPOCH_V2_START_UTC:
        return SHADOW_EPOCH_V2_ID
    return SHADOW_EPOCH_V1_ID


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
                "evaluation_epoch": SHADOW_EPOCH_V2_ID,
                "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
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
                    "evaluation_epoch": SHADOW_EPOCH_V2_ID,
                    "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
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


def _is_strictly_prospective(
    meta: Mapping[str, Any],
    cutoff_raw: Any,
    gen_raw: Any,
    avail_raw: Any,
) -> bool:
    """Return True iff snapshot satisfies strict pre-tipoff prospective eligibility."""
    cutoff_dt = _to_utc(cutoff_raw)
    gen_dt = _to_utc(gen_raw)
    avail_dt = _to_utc(avail_raw)
    tipoff_dt = _to_utc(meta.get("tipoff_utc"))
    return bool(
        bool(meta.get("prospective_eligible", False))
        and not bool(meta.get("retrospective", False))
        and tipoff_dt is not None
        and cutoff_dt is not None
        and gen_dt is not None
        and avail_dt is not None
        and cutoff_dt < tipoff_dt
        and gen_dt < tipoff_dt
        and avail_dt < tipoff_dt
    )


def _normalize_team_key(value: str | None) -> str:
    return " ".join(str(value or "").strip().lower().split())


def _register_event_candidate(
    event_candidates: dict[str, dict[str, Any]],
    *,
    event_id: str,
    game_date: str,
    team_ids: frozenset[int] | None,
    team_names: frozenset[str] | None,
) -> None:
    if not event_id or not game_date:
        return
    bucket = event_candidates.setdefault(
        event_id,
        {"dates": set(), "team_id_pairs": set(), "team_name_pairs": set()},
    )
    bucket["dates"].add(game_date[:10])
    if team_ids is not None and len(team_ids) == 2:
        bucket["team_id_pairs"].add(team_ids)
    elif team_names is not None and len(team_names) == 2:
        bucket["team_name_pairs"].add(team_names)


def _build_causal_market_index(
    con: duckdb.DuckDBPyConnection,
    *,
    game_dates: set[str] | None = None,
    raw_game_ids: set[str] | None = None,
) -> dict[str, Any]:
    """Build read-only causal lookup over odds_observations, availability, and verified events."""
    tables = {
        str(r[0])
        for r in con.execute(
            "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
        ).fetchall()
    }
    empty_index: dict[str, Any] = {
        "available": False,
        "has_teams_table": False,
        "event_meta": {},
        "events_by_date_teams": {},
        "events_by_date_names": {},
        "all_event_ids": set(),
        "player_norm_by_id": {},
        "obs_by_event_stat_pid": {},
        "obs_by_event_stat_norm": {},
    }
    if "odds_observations" not in tables:
        return empty_index

    scoped_dates = sorted({str(d)[:10] for d in (game_dates or ()) if d and len(str(d)) >= 10})
    scoped_raw_list = sorted({str(g).strip() for g in (raw_game_ids or ()) if str(g or "").strip()})
    if game_dates is not None and not scoped_dates and not scoped_raw_list:
        return empty_index

    bounds = _date_window_bounds(scoped_dates, pad_days=2) if game_dates is not None else None
    is_scoped = game_dates is not None and (bounds is not None or not scoped_dates)

    team_lookup: dict[str, int] = {}
    has_teams_table = False
    if "teams" in tables:
        team_rows = con.execute("SELECT team_id, abbreviation, full_name FROM teams").fetchall()
        has_teams_table = len(team_rows) > 0
        for tid, abbr, full_name in team_rows:
            tid_i = int(tid)
            if abbr:
                team_lookup[_normalize_team_key(abbr)] = tid_i
            if full_name:
                full_k = _normalize_team_key(full_name)
                team_lookup[full_k] = tid_i
                if full_k == "los angeles clippers":
                    team_lookup["la clippers"] = tid_i
                elif full_k == "la clippers":
                    team_lookup["los angeles clippers"] = tid_i
                elif full_k == "los angeles lakers":
                    team_lookup["la lakers"] = tid_i

    def _resolve_tid_pair(home_raw: str | None, away_raw: str | None) -> tuple[frozenset[int] | None, frozenset[str] | None]:
        hk, ak = _normalize_team_key(home_raw), _normalize_team_key(away_raw)
        h_id = team_lookup.get(hk)
        a_id = team_lookup.get(ak)
        t_ids = frozenset({h_id, a_id}) if (h_id is not None and a_id is not None and h_id != a_id) else None
        t_names = frozenset({hk, ak}) if (hk and ak and hk != ak) else None
        return t_ids, t_names

    event_candidates: dict[str, dict[str, Any]] = {}
    ev_where, ev_params = (
        _scoped_date_or_id_where(date_col="game_date", id_col="event_id", bounds=bounds, ids=scoped_raw_list)
        if is_scoped
        else ("", [])
    )
    if "prop_lines" in tables:
        for ev_id, gdate_raw, h_raw, a_raw in con.execute(
            f"SELECT DISTINCT event_id, game_date::VARCHAR, home_team, away_team FROM prop_lines {ev_where}",
            ev_params,
        ).fetchall():
            t_ids, t_names = _resolve_tid_pair(h_raw, a_raw)
            _register_event_candidate(
                event_candidates,
                event_id=str(ev_id or "").strip(),
                game_date=str(gdate_raw or "")[:10],
                team_ids=t_ids,
                team_names=t_names,
            )
    if "game_odds" in tables:
        for ev_id, gdate_raw, h_raw, a_raw in con.execute(
            f"SELECT DISTINCT event_id, game_date::VARCHAR, home_team, away_team FROM game_odds {ev_where}",
            ev_params,
        ).fetchall():
            t_ids, t_names = _resolve_tid_pair(h_raw, a_raw)
            _register_event_candidate(
                event_candidates,
                event_id=str(ev_id or "").strip(),
                game_date=str(gdate_raw or "")[:10],
                team_ids=t_ids,
                team_names=t_names,
            )
    if "games" in tables:
        g_where, g_params = (
            _scoped_date_or_id_where(
                date_col="game_date",
                id_col="game_id",
                bounds=bounds,
                ids=[g for g in scoped_raw_list if not is_synthetic_game_id(g)],
            )
            if is_scoped
            else ("", [])
        )
        for gid_raw, gdate_raw, h_tid, a_tid in con.execute(
            f"SELECT game_id, game_date::VARCHAR, home_team_id, away_team_id FROM games {g_where}",
            g_params,
        ).fetchall():
            gid = str(gid_raw or "").strip()
            if not gid or is_synthetic_game_id(gid):
                continue
            t_ids = (
                frozenset({int(h_tid), int(a_tid)})
                if (h_tid is not None and a_tid is not None and int(h_tid) != int(a_tid))
                else None
            )
            _register_event_candidate(
                event_candidates,
                event_id=gid,
                game_date=str(gdate_raw or "")[:10],
                team_ids=t_ids,
                team_names=None,
            )

    event_meta: dict[str, dict[str, Any]] = {}
    events_by_date_teams: dict[tuple[str, frozenset[int]], set[str]] = {}
    events_by_date_names: dict[tuple[str, frozenset[str]], set[str]] = {}
    for ev_id, cands in event_candidates.items():
        dates = cands["dates"]
        tid_pairs = cands["team_id_pairs"]
        name_pairs = cands["team_name_pairs"]
        ambiguous = len(dates) != 1 or len(tid_pairs) > 1 or (len(tid_pairs) == 0 and len(name_pairs) > 1)
        gdate = next(iter(dates)) if len(dates) == 1 else None
        t_ids = next(iter(tid_pairs)) if len(tid_pairs) == 1 else None
        t_names = next(iter(name_pairs)) if len(name_pairs) == 1 else None
        event_meta[ev_id] = {
            "status": "ambiguous" if ambiguous else "resolved",
            "game_date": gdate,
            "team_ids": t_ids,
            "team_names": t_names,
        }
        if not ambiguous and gdate is not None:
            if t_ids is not None:
                events_by_date_teams.setdefault((gdate, t_ids), set()).add(ev_id)
            if t_names is not None:
                events_by_date_names.setdefault((gdate, t_names), set()).add(ev_id)

    relevant_events = sorted(set(event_candidates.keys()) | set(scoped_raw_list))
    if is_scoped and not relevant_events:
        return {**empty_index, "available": True, "has_teams_table": has_teams_table, "event_meta": event_meta}

    player_norm_by_id: dict[int, str] = {}
    if "players" in tables:
        for pid, full_name in con.execute("SELECT player_id, full_name FROM players").fetchall():
            if pid is not None and full_name:
                player_norm_by_id[int(pid)] = normalize_name(str(full_name))

    has_avail = "odds_capture_availability" in tables
    avail_join = "LEFT JOIN odds_capture_availability AS a ON a.capture_id = o.capture_id" if has_avail else ""
    avail_col = "a.available_at" if has_avail else "NULL AS available_at"
    obs_event_filter = " AND o.event_id IN (SELECT UNNEST(?::VARCHAR[]))" if is_scoped else ""
    obs_params: list[Any] = [relevant_events] if is_scoped else []
    obs_rows = con.execute(
        f"""
        SELECT
            o.capture_id::VARCHAR,
            o.selection_ordinal,
            o.event_id,
            o.bookmaker,
            o.market,
            o.player_name_norm,
            o.nba_player_id,
            o.identity_status,
            o.side,
            o.line,
            o.decimal_price,
            o.observed_at,
            {avail_col}
        FROM odds_observations AS o
        {avail_join}
        WHERE o.provider = 'the_odds_api'{obs_event_filter}
        """,
        obs_params,
    ).fetchall()

    obs_by_event_stat_pid: dict[tuple[str, str, int], list[dict[str, Any]]] = {}
    obs_by_event_stat_norm: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    all_event_ids: set[str] = set()

    for rec in obs_rows:
        stat = MARKET_TO_STAT.get(str(rec[4] or ""))
        if not stat:
            continue
        ev_id = str(rec[2] or "").strip()
        if not ev_id:
            continue
        all_event_ids.add(ev_id)
        p_norm = str(rec[5] or "").strip() or None
        nba_pid = int(rec[6]) if rec[6] is not None else None
        parsed = {
            "capture_id": str(rec[0]),
            "selection_ordinal": int(rec[1]),
            "event_id": ev_id,
            "bookmaker": str(rec[3] or "").strip().lower(),
            "stat": stat,
            "player_name_norm": p_norm,
            "nba_player_id": nba_pid,
            "identity_status": str(rec[7] or ""),
            "side": str(rec[8] or "").strip().upper(),
            "line": float(rec[9]) if rec[9] is not None else None,
            "decimal_price": float(rec[10]) if rec[10] is not None else None,
            "observed_at": _to_utc(rec[11]),
            "available_at": _to_utc(rec[12]),
        }
        if nba_pid is not None:
            obs_by_event_stat_pid.setdefault((ev_id, stat, nba_pid), []).append(parsed)
        if p_norm is not None:
            obs_by_event_stat_norm.setdefault((ev_id, stat, p_norm), []).append(parsed)

    return {
        "available": True,
        "has_teams_table": has_teams_table,
        "event_meta": event_meta,
        "events_by_date_teams": events_by_date_teams,
        "events_by_date_names": events_by_date_names,
        "all_event_ids": all_event_ids,
        "player_norm_by_id": player_norm_by_id,
        "obs_by_event_stat_pid": obs_by_event_stat_pid,
        "obs_by_event_stat_norm": obs_by_event_stat_norm,
    }


def _match_causal_market_quote(
    *,
    market_index: Mapping[str, Any],
    gdate: str,
    raw_gid: str,
    resolved_gid: str | None,
    team_id: int | None,
    opp_team_id: int | None,
    team_abbr: str | None,
    opp_abbr: str | None,
    player_id: int,
    player_name: str | None,
    stat: str,
    decision_cutoff: datetime | None,
    tipoff_dt: datetime | None,
) -> tuple[dict[str, Any] | None, str]:
    """Deterministically select at most one verified pre-decision complete market quote pair."""
    if not market_index.get("available"):
        return None, "no_market_line_for_stat"

    event_meta: dict[str, dict[str, Any]] = market_index["event_meta"]
    events_by_date_teams: dict[tuple[str, frozenset[int]], set[str]] = market_index["events_by_date_teams"]
    events_by_date_names: dict[tuple[str, frozenset[str]], set[str]] = market_index["events_by_date_names"]
    all_event_ids: set[str] = market_index["all_event_ids"]

    cand_events: set[str] = set()
    if team_id is not None and opp_team_id is not None:
        cand_events.update(events_by_date_teams.get((gdate, frozenset({team_id, opp_team_id})), set()))
    if raw_gid and raw_gid in all_event_ids:
        cand_events.add(raw_gid)
    if resolved_gid and resolved_gid in all_event_ids:
        cand_events.add(resolved_gid)
    if not market_index.get("has_teams_table") and team_abbr and opp_abbr:
        name_pair = frozenset({_normalize_team_key(team_abbr), _normalize_team_key(opp_abbr)})
        cand_events.update(events_by_date_names.get((gdate, name_pair), set()))

    if not cand_events:
        # Check if an event for this date/team was registered as ambiguous in event_meta
        for candidate_ev in (raw_gid, resolved_gid):
            if candidate_ev and (event_meta.get(candidate_ev) or {}).get("status") == "ambiguous":
                return None, "ambiguous_player_or_event_identity"
        return None, "no_market_line_for_stat"

    saw_identity_conflict = False
    saw_incomplete = False
    saw_after_cutoff = False
    saw_missing_avail = False
    valid_events: list[str] = []

    expected_tids = (
        frozenset({team_id, opp_team_id})
        if (team_id is not None and opp_team_id is not None)
        else None
    )
    for ev_id in sorted(cand_events):
        meta = event_meta.get(ev_id)
        if meta is None or meta["status"] == "ambiguous":
            saw_identity_conflict = True
            continue
        if meta["game_date"] != gdate:
            saw_identity_conflict = True
            continue
        if expected_tids is not None and meta["team_ids"] is not None and meta["team_ids"] != expected_tids:
            saw_identity_conflict = True
            continue
        valid_events.append(ev_id)

    p_norm = market_index["player_norm_by_id"].get(player_id) or (
        normalize_name(player_name) if player_name else None
    )
    obs_by_pid: dict[tuple[str, str, int], list[dict[str, Any]]] = market_index["obs_by_event_stat_pid"]
    obs_by_norm: dict[tuple[str, str, str], list[dict[str, Any]]] = market_index["obs_by_event_stat_norm"]

    complete_candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    for ev_id in valid_events:
        norm_rows = obs_by_norm.get((ev_id, stat, p_norm), []) if p_norm else []
        pid_rows = obs_by_pid.get((ev_id, stat, player_id), [])

        # Fail closed on ambiguous player identity in visible/pre-decision quotes
        if norm_rows:
            pre_norm_rows = [
                r
                for r in norm_rows
                if r["available_at"] is not None
                and r["observed_at"] is not None
                and r["available_at"] >= r["observed_at"]
                and decision_cutoff is not None
                and tipoff_dt is not None
                and r["available_at"] <= decision_cutoff
                and r["available_at"] < tipoff_dt
            ]
            distinct_pids = {r["nba_player_id"] for r in pre_norm_rows if r["nba_player_id"] is not None}
            has_ambig = any(r["identity_status"] == "ambiguous_name" for r in pre_norm_rows)
            if has_ambig or len(distinct_pids) > 1:
                saw_identity_conflict = True
                continue
            if not pid_rows and any(r["nba_player_id"] is None for r in norm_rows):
                saw_identity_conflict = True
                continue

        if not pid_rows:
            continue

        by_cap_bm_line: dict[tuple[str, str, float], dict[str, dict[str, Any]]] = {}
        for r in pid_rows:
            if r["identity_status"] == "ambiguous_name":
                saw_identity_conflict = True
                continue
            obs_at = r["observed_at"]
            avail_at = r["available_at"]
            if avail_at is None or obs_at is None or avail_at < obs_at:
                saw_missing_avail = True
                continue
            if decision_cutoff is None or tipoff_dt is None or avail_at > decision_cutoff or avail_at >= tipoff_dt:
                saw_after_cutoff = True
                continue
            line_v = r["line"]
            price_v = r["decimal_price"]
            side = r["side"]
            if (
                line_v is None
                or price_v is None
                or not np.isfinite(line_v)
                or not np.isfinite(price_v)
                or price_v <= 1.0
                or side not in {"OVER", "UNDER"}
            ):
                saw_incomplete = True
                continue
            key = (r["capture_id"], r["bookmaker"], round(float(line_v), 4))
            sides_map = by_cap_bm_line.setdefault(key, {})
            prev_side = sides_map.get(side)
            if prev_side is None or r["selection_ordinal"] < prev_side["selection_ordinal"]:
                sides_map[side] = r

        for (cap_id, bm, line_v), sides_map in by_cap_bm_line.items():
            over_obs = sides_map.get("OVER")
            under_obs = sides_map.get("UNDER")
            if over_obs is None or under_obs is None:
                saw_incomplete = True
                continue
            avail_at = over_obs["available_at"]
            obs_at = over_obs["observed_at"]
            over_odds = float(over_obs["decimal_price"])
            under_odds = float(under_obs["decimal_price"])
            sort_key = (
                -avail_at.timestamp(),
                -obs_at.timestamp(),
                _BOOKMAKER_PRIORITY.get(bm, 999),
                bm,
                round(abs(over_odds - under_odds), 6),
                line_v,
                cap_id,
                int(over_obs["selection_ordinal"]),
                int(under_obs["selection_ordinal"]),
            )
            complete_candidates.append(
                (
                    sort_key,
                    {
                        "event_id": ev_id,
                        "bookmaker": bm,
                        "line": float(line_v),
                        "over_odds": round(over_odds, 4),
                        "under_odds": round(under_odds, 4),
                        "capture_id": cap_id,
                        "over_selection_ordinal": int(over_obs["selection_ordinal"]),
                        "under_selection_ordinal": int(under_obs["selection_ordinal"]),
                        "observed_at": obs_at.isoformat(),
                        "available_at": avail_at.isoformat(),
                        "decision_cutoff": decision_cutoff.isoformat() if decision_cutoff else None,
                    },
                )
            )

    if complete_candidates:
        _, best_quote = min(complete_candidates, key=lambda kv: kv[0])
        return best_quote, "matched"

    if saw_identity_conflict:
        return None, "ambiguous_player_or_event_identity"
    if saw_incomplete:
        return None, "single_sided_or_incomplete_odds"
    if saw_after_cutoff:
        return None, "odds_available_after_decision_cutoff"
    if saw_missing_avail:
        return None, "odds_missing_availability_marker"
    return None, "no_market_line_for_stat"


def _evaluate_market_side_and_pick(
    proj_val: float,
    line_val: float,
    over_odds: float,
    under_odds: float,
    stat: str,
) -> dict[str, Any]:
    """Evaluate OVER/UNDER direction and immutable production edge pick rule."""
    if proj_val > line_val + _TIE_TOL:
        side: str | None = "OVER"
    elif proj_val < line_val - _TIE_TOL:
        side = "UNDER"
    else:
        side = None
    edge = round(float(proj_val) - float(line_val), 2)
    threshold = DEFAULT_MIN_EDGE_BY_STAT.get(stat)
    fires_pick = bool(
        stat not in AUTO_TRACK_EXCLUDED_STATS
        and threshold is not None
        and abs(edge) >= threshold
        and side is not None
    )
    pick_odds = (over_odds if side == "OVER" else under_odds) if fires_pick else None
    return {
        "side": side,
        "edge": edge,
        "threshold": threshold,
        "fires_pick": fires_pick,
        "pick_odds": pick_odds,
    }


def _classify_market_disagreement(
    act_res: Mapping[str, Any] | None,
    cand_res: Mapping[str, Any],
) -> str | None:
    if act_res is None:
        return None
    act_fires = bool(act_res["fires_pick"])
    cand_fires = bool(cand_res["fires_pick"])
    act_side = act_res["side"]
    cand_side = cand_res["side"]
    if act_fires and cand_fires:
        if act_side != cand_side:
            return "opposite_sides_picks"
        return "both_same_side_picks"
    if cand_fires and not act_fires:
        return "only_candidate_picks"
    if act_fires and not cand_fires:
        return "only_active_picks"
    if act_side is not None and cand_side is not None and act_side != cand_side:
        return "opposite_sides_no_pick"
    return "agree_no_pick"


def _summarize_pick_records_with_sides(records: list[dict[str, Any]]) -> dict[str, Any]:
    base = summarize_performance(records, default_stake=1.0)
    over_recs = [r for r in records if r.get("side") == "OVER"]
    under_recs = [r for r in records if r.get("side") == "UNDER"]
    over_sum = summarize_performance(over_recs, default_stake=1.0)
    under_sum = summarize_performance(under_recs, default_stake=1.0)
    total = int(base["total"])
    over_n = len(over_recs)
    under_n = len(under_recs)
    return {
        "picks": total,
        "wins": int(base["wins"]),
        "losses": int(base["losses"]),
        "pushes": int(base["pushes"]),
        "voids": int(base["voids"]),
        "decided": int(base["wins"]) + int(base["losses"]),
        "stake_win_loss": float(base["stake_win_loss"]),
        "win_rate_pct": base["win_rate_pct"],
        "win_rate_pct_ci95": None,
        "roi_pct": base["roi_pct"],
        "roi_pct_ci95": None,
        "yield_pct": base["yield_pct"],
        "net_units": float(base["net_units"]),
        "net_units_ci95": None,
        "over_picks": over_n,
        "under_picks": under_n,
        "over_pct_of_picks": round(over_n / total * 100.0, 1) if total > 0 else None,
        "over_record": f"{over_sum['wins']}-{over_sum['losses']}",
        "under_record": f"{under_sum['wins']}-{under_sum['losses']}",
    }


def _bootstrap_pick_arrays(
    records: list[dict[str, Any]],
    game_to_idx: Mapping[str, int],
    n_games: int,
) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray, set[str]]:
    wins = np.zeros(n_games, dtype="float64")
    decided = np.zeros(n_games, dtype="float64")
    profit = np.zeros(n_games, dtype="float64")
    stake_wl = np.zeros(n_games, dtype="float64")
    games_seen: set[str] = set()
    for r in records:
        gid = str(r["game_id"])
        idx = game_to_idx[gid]
        games_seen.add(gid)
        st = str(r["status"]).upper()
        stake = float(r.get("stake_units") or 1.0)
        if st == "WIN":
            wins[idx] += 1.0
            decided[idx] += 1.0
            stake_wl[idx] += stake
            profit[idx] += float(r.get("profit_units") or 0.0)
        elif st == "LOSS":
            decided[idx] += 1.0
            stake_wl[idx] += stake
            profit[idx] += float(r.get("profit_units") or 0.0)
    return wins, decided, profit, stake_wl, games_seen


def _quantile_ci(arr: np.ndarray, mask: np.ndarray, digits: int = 2) -> list[float] | None:
    valid = arr[mask]
    if len(valid) < 20:
        return None
    return [
        round(float(np.quantile(valid, 0.025)), digits),
        round(float(np.quantile(valid, 0.975)), digits),
    ]


def _bootstrap_market_h2h_pair(
    act_records: list[dict[str, Any]],
    cand_records: list[dict[str, Any]],
    universe_games: list[str],
    *,
    n_resamples: int,
    seed: int,
) -> dict[str, Any]:
    """Paired game-clustered bootstrap for Active vs Candidate market pick performance."""
    act_summary = _summarize_pick_records_with_sides(act_records)
    cand_summary = _summarize_pick_records_with_sides(cand_records)
    delta_wr = (
        round(cand_summary["win_rate_pct"] - act_summary["win_rate_pct"], 2)
        if (cand_summary["win_rate_pct"] is not None and act_summary["win_rate_pct"] is not None)
        else None
    )
    delta_roi = (
        round(cand_summary["roi_pct"] - act_summary["roi_pct"], 2)
        if (cand_summary["roi_pct"] is not None and act_summary["roi_pct"] is not None)
        else None
    )
    delta_units = round(cand_summary["net_units"] - act_summary["net_units"], 2)

    all_games = sorted({*universe_games, *(str(r["game_id"]) for r in act_records), *(str(r["game_id"]) for r in cand_records)})
    n_games = len(all_games)
    act_games = {str(r["game_id"]) for r in act_records if r["status"] in {"WIN", "LOSS"}}
    cand_games = {str(r["game_id"]) for r in cand_records if r["status"] in {"WIN", "LOSS"}}
    union_decided_games = act_games | cand_games

    if n_games >= 2:
        game_to_idx = {g: i for i, g in enumerate(all_games)}
        rng = np.random.default_rng(seed)
        draws = rng.integers(0, n_games, size=(n_resamples, n_games))
        w_mat = np.zeros((n_resamples, n_games), dtype="float64")
        rows_idx = np.repeat(np.arange(n_resamples), n_games)
        np.add.at(w_mat, (rows_idx, draws.ravel()), 1.0)

        a_w, a_d, a_p, a_s, _ = _bootstrap_pick_arrays(act_records, game_to_idx, n_games)
        c_w, c_d, c_p, c_s, _ = _bootstrap_pick_arrays(cand_records, game_to_idx, n_games)

        a_d_b = w_mat @ a_d
        c_d_b = w_mat @ c_d
        a_s_b = w_mat @ a_s
        c_s_b = w_mat @ c_s
        a_p_b = w_mat @ a_p
        c_p_b = w_mat @ c_p

        a_ok = a_d_b > 0
        c_ok = c_d_b > 0
        both_ok = a_ok & c_ok

        a_wr_b = np.divide(w_mat @ a_w, a_d_b, out=np.zeros_like(a_d_b), where=a_ok) * 100.0
        c_wr_b = np.divide(w_mat @ c_w, c_d_b, out=np.zeros_like(c_d_b), where=c_ok) * 100.0
        a_roi_b = np.divide(a_p_b, a_s_b, out=np.zeros_like(a_s_b), where=(a_s_b > 0)) * 100.0
        c_roi_b = np.divide(c_p_b, c_s_b, out=np.zeros_like(c_s_b), where=(c_s_b > 0)) * 100.0

        if len(act_games) >= 2:
            act_summary["win_rate_pct_ci95"] = _quantile_ci(a_wr_b, a_ok, 2)
            act_summary["roi_pct_ci95"] = _quantile_ci(a_roi_b, a_s_b > 0, 2)
            act_summary["net_units_ci95"] = _quantile_ci(a_p_b, np.ones(n_resamples, dtype=bool), 2)
        if len(cand_games) >= 2:
            cand_summary["win_rate_pct_ci95"] = _quantile_ci(c_wr_b, c_ok, 2)
            cand_summary["roi_pct_ci95"] = _quantile_ci(c_roi_b, c_s_b > 0, 2)
            cand_summary["net_units_ci95"] = _quantile_ci(c_p_b, np.ones(n_resamples, dtype=bool), 2)

        delta_wr_ci = _quantile_ci(c_wr_b - a_wr_b, both_ok, 2) if len(union_decided_games) >= 2 else None
        delta_roi_ci = (
            _quantile_ci(c_roi_b - a_roi_b, (a_s_b > 0) & (c_s_b > 0), 2)
            if len(union_decided_games) >= 2
            else None
        )
        delta_units_ci = (
            _quantile_ci(c_p_b - a_p_b, np.ones(n_resamples, dtype=bool), 2)
            if len(union_decided_games) >= 2
            else None
        )
    else:
        delta_wr_ci = None
        delta_roi_ci = None
        delta_units_ci = None

    return {
        "active": act_summary,
        "candidate": cand_summary,
        "comparison": {
            "n_games": len({str(r["game_id"]) for r in act_records} | {str(r["game_id"]) for r in cand_records}),
            "delta_win_rate_pct": delta_wr,
            "delta_win_rate_pct_ci95": delta_wr_ci,
            "delta_roi_pct": delta_roi,
            "delta_roi_pct_ci95": delta_roi_ci,
            "delta_net_units": delta_units,
            "delta_net_units_ci95": delta_units_ci,
        },
    }


def _bootstrap_directional_rows(
    dir_rows: list[dict[str, Any]],
    *,
    n_resamples: int,
    seed: int,
) -> dict[str, Any]:
    """Paired game-clustered bootstrap for directional accuracy over matched market lines."""
    n_total = len(dir_rows)
    non_push = [r for r in dir_rows if not r["is_push"]]
    pushes = n_total - len(non_push)
    n_non_push = len(non_push)
    games = sorted({str(r["game_id"]) for r in non_push})
    n_games = len(games)

    act_correct = sum(1 for r in non_push if r["active_correct"])
    cand_correct = sum(1 for r in non_push if r["candidate_correct"])
    act_acc = round(act_correct / n_non_push * 100.0, 2) if n_non_push > 0 else None
    cand_acc = round(cand_correct / n_non_push * 100.0, 2) if n_non_push > 0 else None
    delta_acc = round(cand_acc - act_acc, 2) if (cand_acc is not None and act_acc is not None) else None

    act_ci: list[float] | None = None
    cand_ci: list[float] | None = None
    delta_ci: list[float] | None = None
    if n_games >= 2:
        g_idx = {g: i for i, g in enumerate(games)}
        inv = np.array([g_idx[str(r["game_id"])] for r in non_push], dtype=np.int64)
        counts = np.bincount(inv, minlength=n_games).astype("float64")
        a_hits = np.bincount(
            inv, weights=np.array([1.0 if r["active_correct"] else 0.0 for r in non_push]), minlength=n_games
        )
        c_hits = np.bincount(
            inv, weights=np.array([1.0 if r["candidate_correct"] else 0.0 for r in non_push]), minlength=n_games
        )
        rng = np.random.default_rng(seed)
        draws = rng.integers(0, n_games, size=(n_resamples, n_games))
        w_mat = np.zeros((n_resamples, n_games), dtype="float64")
        np.add.at(w_mat, (np.repeat(np.arange(n_resamples), n_games), draws.ravel()), 1.0)
        denom = w_mat @ counts
        ok = denom > 0
        a_b = np.divide(w_mat @ a_hits, denom, out=np.zeros_like(denom), where=ok) * 100.0
        c_b = np.divide(w_mat @ c_hits, denom, out=np.zeros_like(denom), where=ok) * 100.0
        act_ci = _quantile_ci(a_b, ok, 2)
        cand_ci = _quantile_ci(c_b, ok, 2)
        delta_ci = _quantile_ci(c_b - a_b, ok, 2)

    return {
        "n_total_with_line": n_total,
        "n_non_push": n_non_push,
        "pushes": pushes,
        "n_games": n_games,
        "active_correct": act_correct,
        "active_acc_pct": act_acc,
        "active_acc_pct_ci95": act_ci,
        "candidate_correct": cand_correct,
        "candidate_acc_pct": cand_acc,
        "candidate_acc_pct_ci95": cand_ci,
        "delta_acc_pct": delta_acc,
        "delta_acc_pct_ci95": delta_ci,
    }


def _build_cumulative_weighted_series(
    cumulative_by_stat: Mapping[str, list[dict[str, Any]]],
    stats_tuple: tuple[str, ...],
    weights_map: Mapping[str, float],
) -> list[dict[str, Any]]:
    dates = sorted({
        pt["game_date"]
        for s in stats_tuple
        for pt in cumulative_by_stat.get(s, [])
    })
    cum_lookup = {
        s: {pt["game_date"]: pt for pt in cumulative_by_stat.get(s, [])}
        for s in stats_tuple
    }
    series: list[dict[str, Any]] = []
    last_seen: dict[str, dict[str, Any]] = {}
    for day_str in dates:
        for s in stats_tuple:
            if day_str in cum_lookup[s]:
                last_seen[s] = cum_lookup[s][day_str]
        avail = [
            s
            for s in stats_tuple
            if s in last_seen and last_seen[s].get("improvement_mae_pct_cum") is not None
        ]
        if not avail:
            continue
        w_sum = sum(weights_map[s] for s in avail)
        w_impr = sum((weights_map[s] / w_sum) * float(last_seen[s]["improvement_mae_pct_cum"]) for s in avail)
        series.append({
            "game_date": day_str,
            "n_games_cum": max(int(last_seen[s]["n_games_cum"]) for s in avail),
            "n_player_games_cum": max(int(last_seen[s]["n_rows_cum"]) for s in avail),
            "weighted_improvement_mae_pct_cum": round(w_impr, 2),
            "stats_included": avail,
        })
    return series


def _evaluate_weighted_group_status(
    *,
    stats_tuple: tuple[str, ...],
    flagship_stats: tuple[str, ...],
    by_stat: Mapping[str, Mapping[str, Any]],
    weighted_relative: Mapping[str, Any],
    consecutive_dates: int,
    evaluable_pg: int,
    min_practical_improvement_pct: float,
    stage_key: str = "evaluation_stage",
    status_key: str = "evaluation_status",
    allow_formal_promotion: bool = True,
    promotion_blocked_reason: str | None = None,
) -> dict[str, Any]:
    """Classify formal and exploratory evaluation status for a stat group without auto-promotion."""
    present = [s for s in stats_tuple if s in by_stat]
    missing = [s for s in stats_tuple if s not in by_stat]
    all_formal = (
        len(present) == len(stats_tuple)
        and all(by_stat[s][stage_key] == "formal" for s in stats_tuple)
    )
    all_prelim = (
        len(present) == len(stats_tuple)
        and all(by_stat[s][stage_key] in {"preliminary", "formal"} for s in stats_tuple)
    )
    meets_formal = (
        consecutive_dates >= PROSPECTIVE_MIN_DATES
        and evaluable_pg >= PROSPECTIVE_TARGET_ROWS
        and all_formal
    )

    w_impr = weighted_relative.get("weighted_improvement_mae_pct")
    w_ci = weighted_relative.get("weighted_improvement_mae_pct_ci95")
    inferior_stats = [s for s in present if by_stat[s][status_key] == "candidate_inferior"]
    flagship_inferior = [
        s for s in flagship_stats if s in by_stat and by_stat[s][status_key] == "candidate_inferior"
    ]
    superior_stats = [s for s in present if by_stat[s][status_key] == "candidate_superior"]

    if meets_formal:
        stage = "formal"
        if flagship_inferior or (
            w_ci is not None and w_ci[1] < 0.0 and w_impr is not None and w_impr <= -min_practical_improvement_pct
        ):
            status = "candidate_inferior"
            reason = (
                "flagship_stat_formal_regression"
                if flagship_inferior
                else "weighted_core_ci_below_zero_and_exceeds_practical_threshold"
            )
        elif (
            w_ci is not None
            and w_ci[0] > 0.0
            and w_impr is not None
            and w_impr >= min_practical_improvement_pct
            and not inferior_stats
        ):
            status = "candidate_superior"
            reason = "weighted_core_ci_above_zero_meets_practical_threshold_no_core_regression"
        else:
            status = "inconclusive"
            if w_ci is not None and w_ci[0] > 0.0 and w_impr is not None and w_impr < min_practical_improvement_pct:
                reason = "statistically_positive_but_below_practical_threshold"
            elif inferior_stats:
                reason = "mixed_results_with_core_stat_regression"
            else:
                reason = "weighted_core_ci_crosses_zero"
        exploratory_status = status
        exploratory_reason = reason
    else:
        stage = "preliminary" if all_prelim else "insufficient"
        status = "insufficient_sample"
        missing_parts: list[str] = []
        if consecutive_dates < PROSPECTIVE_MIN_DATES:
            missing_parts.append(f"consecutive_dates:{consecutive_dates}/{PROSPECTIVE_MIN_DATES}")
        if evaluable_pg < PROSPECTIVE_TARGET_ROWS:
            missing_parts.append(f"evaluable_player_games:{evaluable_pg}/{PROSPECTIVE_TARGET_ROWS}")
        if not all_formal:
            missing_parts.append("core_stats_below_formal_threshold")
        reason = "formal_protocol_not_met:" + ",".join(missing_parts)

        if not all_prelim or w_ci is None or w_impr is None:
            exploratory_status = "insufficient_sample"
            exploratory_reason = "below_preliminary_core_threshold"
        elif w_ci[1] < 0.0 and w_impr <= -min_practical_improvement_pct:
            exploratory_status = "candidate_inferior"
            exploratory_reason = "exploratory_preliminary_regression_signal"
        elif w_ci[0] > 0.0 and w_impr >= min_practical_improvement_pct and not inferior_stats:
            exploratory_status = "candidate_superior"
            exploratory_reason = "exploratory_preliminary_improvement_signal"
        else:
            exploratory_status = "inconclusive"
            exploratory_reason = (
                "exploratory_below_practical_threshold"
                if (w_ci[0] > 0.0 and w_impr < min_practical_improvement_pct)
                else "exploratory_ci_crosses_zero"
            )

    if not allow_formal_promotion:
        is_formal_ready = False
        if meets_formal:
            stage = "preliminary"
            status = "insufficient_sample"
            reason = f"promotion_blocked:{promotion_blocked_reason or 'non_v2_epoch'}"
    else:
        is_formal_ready = meets_formal

    return {
        "formal_stage": stage,
        "status": status,
        "status_reason": reason,
        "is_formal_ready": is_formal_ready,
        "promotion_eligible": bool(allow_formal_promotion and is_formal_ready),
        "promotion_blocked_reason": promotion_blocked_reason,
        "exploratory_status": exploratory_status,
        "exploratory_reason": exploratory_reason,
        "superior_stats": superior_stats,
        "inferior_stats": inferior_stats,
        "flagship_inferior": flagship_inferior,
        "stats_present": present,
        "stats_missing": missing,
    }


def _compute_market_evaluation(
    *,
    played_bettable_entries: list[dict[str, Any]],
    dnp_bettable_entries: list[dict[str, Any]],
    exclusion_counts: Mapping[str, int],
    total_played_games: int,
    cohort_scope: str = "all_bettable",
    bootstrap_replicas: int,
    bootstrap_seed: int,
) -> dict[str, Any]:
    """Compute causal market directional accuracy, Paper Trading H2H, disagreements, and coverage."""
    matched_played = [e for e in played_bettable_entries if e.get("market_quote") is not None]
    matched_dnp = [e for e in dnp_bettable_entries if e.get("market_quote") is not None]

    total_bettable_played = len(played_bettable_entries)
    matched_count = len(matched_played)
    matched_games_set = {str(e["game_id"]) for e in matched_played}
    matched_pg_set = {(str(e["matchup_key"]), int(e["player_id"])) for e in matched_played}

    by_bookmaker: dict[str, int] = {}
    dir_rows: list[dict[str, Any]] = []
    opp_dir_rows: list[dict[str, Any]] = []
    act_picks: list[dict[str, Any]] = []
    cand_picks: list[dict[str, Any]] = []

    opp_picks_act: list[dict[str, Any]] = []
    opp_picks_cand: list[dict[str, Any]] = []
    only_cand_picks: list[dict[str, Any]] = []
    only_act_picks: list[dict[str, Any]] = []
    both_same_picks: list[dict[str, Any]] = []

    by_stat_played: dict[str, list[dict[str, Any]]] = {s: [] for s in BETTABLE_CORE_STATS}
    by_stat_matched: dict[str, list[dict[str, Any]]] = {s: [] for s in BETTABLE_CORE_STATS}
    by_stat_dir: dict[str, list[dict[str, Any]]] = {s: [] for s in BETTABLE_CORE_STATS}
    by_stat_act_picks: dict[str, list[dict[str, Any]]] = {s: [] for s in BETTABLE_CORE_STATS}
    by_stat_cand_picks: dict[str, list[dict[str, Any]]] = {s: [] for s in BETTABLE_CORE_STATS}

    for e in played_bettable_entries:
        st = e["stat"]
        if st in by_stat_played:
            by_stat_played[st].append(e)

    def _build_pick_rec(entry: Mapping[str, Any], eval_res: Mapping[str, Any], quote: Mapping[str, Any], is_dnp_void: bool) -> dict[str, Any]:
        side = str(eval_res["side"])
        odds = float(eval_res["pick_odds"])
        if is_dnp_void:
            status = "VOID"
            profit = 0.0
        else:
            status = settle_pick_outcome(side, float(quote["line"]), float(entry["actual"]))
            profit = float(compute_pick_profit(status, odds, stake=1.0) or 0.0)
        return {
            "game_date": entry["game_date"],
            "game_id": str(entry["game_id"]),
            "player_id": int(entry["player_id"]),
            "stat": entry["stat"],
            "side": side,
            "line": float(quote["line"]),
            "odds_decimal": odds,
            "stake_units": 1.0,
            "status": status,
            "profit_units": profit,
        }

    for e in matched_played:
        quote = e["market_quote"]
        bm = str(quote["bookmaker"])
        by_bookmaker[bm] = by_bookmaker.get(bm, 0) + 1

        st = e["stat"]
        line_v = float(quote["line"])
        over_o = float(quote["over_odds"])
        under_o = float(quote["under_odds"])
        actual_v = float(e["actual"])
        act_v = float(e["active"])
        cand_v = float(e["candidate"])

        by_stat_matched[st].append(e)

        act_eval = _evaluate_market_side_and_pick(act_v, line_v, over_o, under_o, st)
        cand_eval = _evaluate_market_side_and_pick(cand_v, line_v, over_o, under_o, st)

        is_push = abs(actual_v - line_v) < EPSILON
        act_ok = bool(act_eval["side"] is not None and settle_pick_outcome(act_eval["side"], line_v, actual_v) == "WIN")
        cand_ok = bool(cand_eval["side"] is not None and settle_pick_outcome(cand_eval["side"], line_v, actual_v) == "WIN")
        d_rec = {
            "game_id": str(e["game_id"]),
            "is_push": is_push,
            "active_correct": act_ok,
            "candidate_correct": cand_ok,
        }
        dir_rows.append(d_rec)
        by_stat_dir[st].append(d_rec)
        if act_eval["side"] is not None and cand_eval["side"] is not None and act_eval["side"] != cand_eval["side"]:
            opp_dir_rows.append(d_rec)

        a_rec = _build_pick_rec(e, act_eval, quote, False) if act_eval["fires_pick"] else None
        c_rec = _build_pick_rec(e, cand_eval, quote, False) if cand_eval["fires_pick"] else None
        if a_rec is not None:
            act_picks.append(a_rec)
            by_stat_act_picks[st].append(a_rec)
        if c_rec is not None:
            cand_picks.append(c_rec)
            by_stat_cand_picks[st].append(c_rec)

        if a_rec is not None and c_rec is not None:
            if a_rec["side"] != c_rec["side"]:
                opp_picks_act.append(a_rec)
                opp_picks_cand.append(c_rec)
            else:
                both_same_picks.append(c_rec)
        elif c_rec is not None and a_rec is None:
            only_cand_picks.append(c_rec)
        elif a_rec is not None and c_rec is None:
            only_act_picks.append(a_rec)

    dnp_void_count = 0
    for e in matched_dnp:
        quote = e["market_quote"]
        st = e["stat"]
        line_v = float(quote["line"])
        over_o = float(quote["over_odds"])
        under_o = float(quote["under_odds"])
        act_eval = _evaluate_market_side_and_pick(float(e["active"]), line_v, over_o, under_o, st)
        cand_eval = _evaluate_market_side_and_pick(float(e["candidate"]), line_v, over_o, under_o, st)
        a_rec = _build_pick_rec(e, act_eval, quote, True) if act_eval["fires_pick"] else None
        c_rec = _build_pick_rec(e, cand_eval, quote, True) if cand_eval["fires_pick"] else None
        if a_rec is not None or c_rec is not None:
            dnp_void_count += 1
        if a_rec is not None:
            act_picks.append(a_rec)
            by_stat_act_picks[st].append(a_rec)
        if c_rec is not None:
            cand_picks.append(c_rec)
            by_stat_cand_picks[st].append(c_rec)
        if a_rec is not None and c_rec is not None:
            if a_rec["side"] != c_rec["side"]:
                opp_picks_act.append(a_rec)
                opp_picks_cand.append(c_rec)
            else:
                both_same_picks.append(c_rec)
        elif c_rec is not None:
            only_cand_picks.append(c_rec)
        elif a_rec is not None:
            only_act_picks.append(a_rec)

    universe_games = sorted(
        matched_games_set
        | {str(r["game_id"]) for r in act_picks}
        | {str(r["game_id"]) for r in cand_picks}
    )

    dir_summary = _bootstrap_directional_rows(dir_rows, n_resamples=bootstrap_replicas, seed=bootstrap_seed)
    h2h_summary = _bootstrap_market_h2h_pair(
        act_picks, cand_picks, universe_games, n_resamples=bootstrap_replicas, seed=bootstrap_seed
    )

    opp_all_dir = _bootstrap_directional_rows(opp_dir_rows, n_resamples=bootstrap_replicas, seed=bootstrap_seed)
    opp_picks_h2h = _bootstrap_market_h2h_pair(
        opp_picks_act,
        opp_picks_cand,
        sorted({str(r["game_id"]) for r in opp_picks_act} | {str(r["game_id"]) for r in opp_picks_cand}),
        n_resamples=bootstrap_replicas,
        seed=bootstrap_seed,
    )
    only_cand_h2h = _bootstrap_market_h2h_pair(
        [],
        only_cand_picks,
        sorted({str(r["game_id"]) for r in only_cand_picks}),
        n_resamples=bootstrap_replicas,
        seed=bootstrap_seed,
    )
    only_act_h2h = _bootstrap_market_h2h_pair(
        only_act_picks,
        [],
        sorted({str(r["game_id"]) for r in only_act_picks}),
        n_resamples=bootstrap_replicas,
        seed=bootstrap_seed,
    )
    both_same_summary = _summarize_pick_records_with_sides(both_same_picks)

    by_stat_out: list[dict[str, Any]] = []
    for st in BETTABLE_CORE_STATS:
        played_st = by_stat_played[st]
        matched_st = by_stat_matched[st]
        n_tot_st = len(played_st)
        n_line_st = len(matched_st)
        cov_st = round(n_line_st / n_tot_st * 100.0, 2) if n_tot_st > 0 else 0.0
        mae_act_st = mae_cand_st = impr_st = bias_act_st = bias_cand_st = None
        delta_mae_ci_st = None
        if n_line_st > 0:
            y_s = np.array([float(r["actual"]) for r in matched_st], dtype="float64")
            e_a = np.array([float(r["active"]) for r in matched_st], dtype="float64") - y_s
            e_c = np.array([float(r["candidate"]) for r in matched_st], dtype="float64") - y_s
            g_s = np.array([str(r["game_id"]) for r in matched_st])
            mae_a_f = float(np.mean(np.abs(e_a)))
            mae_c_f = float(np.mean(np.abs(e_c)))
            mae_act_st = round(mae_a_f, 4)
            mae_cand_st = round(mae_c_f, 4)
            impr_st = round((mae_a_f - mae_c_f) / mae_a_f * 100.0, 2) if mae_a_f > 1e-12 else None
            bias_act_st = round(float(np.mean(e_a)), 4)
            bias_cand_st = round(float(np.mean(e_c)), 4)
            boot_st = _game_cluster_bootstrap_h2h(
                g_s, e_c, e_a, n_resamples=bootstrap_replicas, seed=bootstrap_seed
            )
            delta_mae_ci_st = boot_st["delta_mae_ci95"]

        dir_st = _bootstrap_directional_rows(by_stat_dir[st], n_resamples=bootstrap_replicas, seed=bootstrap_seed)
        picks_st = _bootstrap_market_h2h_pair(
            by_stat_act_picks[st],
            by_stat_cand_picks[st],
            sorted({str(r["game_id"]) for r in matched_st}),
            n_resamples=bootstrap_replicas,
            seed=bootstrap_seed,
        )
        by_stat_out.append({
            "stat": st,
            "n_played_total": n_tot_st,
            "n_with_line": n_line_st,
            "line_coverage_pct": cov_st,
            "n_games_with_line": len({str(r["game_id"]) for r in matched_st}),
            "mae_active": mae_act_st,
            "mae_candidate": mae_cand_st,
            "improvement_mae_pct": impr_st,
            "delta_mae_ci95": delta_mae_ci_st,
            "bias_active": bias_act_st,
            "bias_candidate": bias_cand_st,
            "directional_active_pct": dir_st["active_acc_pct"],
            "directional_candidate_pct": dir_st["candidate_acc_pct"],
            "delta_directional_pct": dir_st["delta_acc_pct"],
            "delta_directional_pct_ci95": dir_st["delta_acc_pct_ci95"],
            "active_picks": picks_st["active"],
            "candidate_picks": picks_st["candidate"],
        })

    min_decided = min(h2h_summary["active"]["decided"], h2h_summary["candidate"]["decided"])
    is_exploratory = len(universe_games) < MARKET_EVAL_MIN_GAMES or min_decided < MARKET_EVAL_MIN_DECIDED_PICKS

    return {
        "protocol": {
            "version": MARKET_PROTOCOL_VERSION,
            "cohort_scope": cohort_scope,
            "causality_rule": "observed_at <= available_at <= prediction_cutoff < tipoff_utc",
            "decision_cutoff_field": "prediction_cutoff",
            "line_selection_policy": MARKET_LINE_SELECTION_POLICY,
            "bookmaker_priority": list(PREFERRED_BOOKMAKERS),
            "bettable_stats": list(BETTABLE_CORE_STATS),
            "edge_thresholds_used": {s: DEFAULT_MIN_EDGE_BY_STAT[s] for s in BETTABLE_CORE_STATS if s in DEFAULT_MIN_EDGE_BY_STAT},
            "edge_thresholds_source": "production_default_immutable",
            "auto_track_excluded_stats": sorted(AUTO_TRACK_EXCLUDED_STATS),
            "no_synthetic_fallback_odds": True,
            "is_exploratory": is_exploratory,
            "exploratory_min_games": MARKET_EVAL_MIN_GAMES,
            "exploratory_min_decided_picks": MARKET_EVAL_MIN_DECIDED_PICKS,
            "auto_promotion_enabled": False,
        },
        "coverage": {
            "total_bettable_played_rows": total_bettable_played,
            "matched_verified_rows": matched_count,
            "coverage_pct": round(matched_count / total_bettable_played * 100.0, 2) if total_bettable_played > 0 else 0.0,
            "matched_games": len(matched_games_set),
            "total_games": total_played_games,
            "matched_player_games": len(matched_pg_set),
            "dnp_matched_void_picks": dnp_void_count,
            "by_bookmaker": by_bookmaker,
            "exclusions": {
                "odds_available_after_decision_cutoff": int(exclusion_counts.get("odds_available_after_decision_cutoff", 0)),
                "odds_missing_availability_marker": int(exclusion_counts.get("odds_missing_availability_marker", 0)),
                "single_sided_or_incomplete_odds": int(exclusion_counts.get("single_sided_or_incomplete_odds", 0)),
                "ambiguous_player_or_event_identity": int(exclusion_counts.get("ambiguous_player_or_event_identity", 0)),
                "no_market_line_for_stat": int(exclusion_counts.get("no_market_line_for_stat", 0)),
            },
        },
        "directional_accuracy": dir_summary,
        "paper_trading_h2h": h2h_summary,
        "disagreements": {
            "opposite_sides_all_lines": {
                "n": opp_all_dir["n_total_with_line"],
                "n_non_push": opp_all_dir["n_non_push"],
                "pushes": opp_all_dir["pushes"],
                "n_games": opp_all_dir["n_games"],
                "active_correct": opp_all_dir["active_correct"],
                "active_acc_pct": opp_all_dir["active_acc_pct"],
                "candidate_correct": opp_all_dir["candidate_correct"],
                "candidate_acc_pct": opp_all_dir["candidate_acc_pct"],
                "delta_acc_pct": opp_all_dir["delta_acc_pct"],
                "delta_acc_pct_ci95": opp_all_dir["delta_acc_pct_ci95"],
            },
            "opposite_sides_picks": {
                "n": len(opp_picks_cand),
                "n_games": opp_picks_h2h["comparison"]["n_games"],
                **opp_picks_h2h,
            },
            "only_candidate_picks": {
                "n": len(only_cand_picks),
                "n_games": len({str(r["game_id"]) for r in only_cand_picks}),
                "candidate": only_cand_h2h["candidate"],
            },
            "only_active_picks": {
                "n": len(only_act_picks),
                "n_games": len({str(r["game_id"]) for r in only_act_picks}),
                "active": only_act_h2h["active"],
            },
            "both_same_side_picks": {
                "n": len(both_same_picks),
                "n_games": len({str(r["game_id"]) for r in both_same_picks}),
                "summary": both_same_summary,
            },
        },
        "by_stat": by_stat_out,
    }


def read_shadow_comparisons(
    con: duckdb.DuckDBPyConnection,
    *,
    game_date: str | None = None,
    model_id: str | None = None,
    stat: str | None = None,
    epoch: str = "all",
    prospective_only: bool = False,
    only_with_line: bool = False,
    disagreements_only: bool = False,
    limit: int = 200,
) -> dict[str, Any]:
    """Read canonically deduplicated persisted experimental shadow predictions (with actuals & causal market lines)."""
    if epoch not in VALID_EPOCHS:
        raise ValueError(f"Época inválida: {epoch}. Opciones: {', '.join(VALID_EPOCHS)}")
    table_check = con.execute(
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'prediction_snapshots'"
    ).fetchone()
    if not table_check or int(table_check[0]) == 0:
        return {
            "experimental": True,
            "not_included_in_official_picks": True,
            "epoch_requested": epoch,
            "epoch_applied": epoch,
            "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
            "available_dates": [],
            "count": 0,
            "rows": [],
        }

    avail_where = ["r.source = ?"]
    avail_params: list[Any] = [SHADOW_SOURCE]
    if model_id:
        avail_where.append("s.model_version = ?")
        avail_params.append(model_id)
    date_rows = con.execute(
        f"""
        SELECT
            r.game_date::VARCHAR AS game_date,
            s.prediction_cutoff,
            s.generated_at,
            a.available_at,
            s.intermediate_json
        FROM prediction_snapshots s
        JOIN prediction_runs r ON r.run_id = s.run_id
        LEFT JOIN prediction_run_availability a ON a.run_id = r.run_id
        WHERE {' AND '.join(avail_where)}
        QUALIFY row_number() OVER (PARTITION BY r.run_id ORDER BY s.snapshot_ordinal) = 1
        """,
        avail_params,
    ).fetchall()
    avail_dates_set: set[str] = set()
    for d_raw, c_raw, g_raw, a_raw, meta_raw in date_rows:
        g_s = str(d_raw or "")[:10]
        if not g_s:
            continue
        if prospective_only or epoch != "all":
            meta_d = json.loads(meta_raw) if meta_raw else {}
            if prospective_only and not _is_strictly_prospective(meta_d, c_raw, g_raw, a_raw):
                continue
            if epoch != "all" and _classify_snapshot_epoch(meta_d, _to_utc(c_raw)) != epoch:
                continue
        avail_dates_set.add(g_s)
    available_dates = sorted(avail_dates_set, reverse=True)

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

    if not raw_rows:
        return {
            "experimental": True,
            "not_included_in_official_picks": True,
            "dedup_rule": DEDUP_RULE,
            "epoch_requested": epoch,
            "epoch_applied": epoch,
            "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
            "available_dates": available_dates,
            "count": 0,
            "rows": [],
        }

    scoped_dates = {str(r[2])[:10] for r in raw_rows if r[2] is not None}
    scoped_raw_gids = {str(r[1] or "").strip() for r in raw_rows if r[1]}
    game_index = _build_official_game_index(con, game_dates=scoped_dates, raw_game_ids=scoped_raw_gids)
    player_logs: dict[tuple[str, int], dict[str, float | None]] = game_index["player_logs"]
    team_min_map: dict[tuple[str, int], float] = game_index["team_min_map"]

    # Deduplicate canonically first so market lookup runs once per unique opportunity
    dedup_raw: dict[
        tuple[str, int, str, str],
        tuple[tuple[datetime, datetime, int, str], tuple[Any, ...], dict[str, Any], ResolvedShadowGame, bool],
    ] = {}
    for rec in raw_rows:
        run_id = str(rec[0])
        raw_gid = str(rec[1] or "")
        gdate = str(rec[2])[:10] if rec[2] is not None else ""
        tid = int(rec[3]) if rec[3] is not None else None
        opp_tid = int(rec[4]) if rec[4] is not None else None
        pid = int(rec[5])
        stat_key = str(rec[9])
        model_ver = str(rec[12])
        cutoff_dt_raw = _to_utc(rec[14])
        cutoff_dt = cutoff_dt_raw or datetime.min.replace(tzinfo=UTC)
        avail_dt = _to_utc(rec[16]) or datetime.min.replace(tzinfo=UTC)
        meta = json.loads(rec[19]) if rec[19] else {}
        snap_epoch = _classify_snapshot_epoch(meta, cutoff_dt_raw)
        if epoch != "all" and snap_epoch != epoch:
            continue

        strictly_prospective = _is_strictly_prospective(meta, rec[14], rec[15], rec[16])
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
        prev = dedup_raw.get(dedup_key)
        if prev is None or rank_key > prev[0]:
            dedup_raw[dedup_key] = (rank_key, rec, meta, resolved, strictly_prospective)

    winners = list(dedup_raw.values())
    if not winners:
        return {
            "experimental": True,
            "not_included_in_official_picks": True,
            "dedup_rule": DEDUP_RULE,
            "epoch_requested": epoch,
            "epoch_applied": epoch,
            "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
            "available_dates": available_dates,
            "count": 0,
            "rows": [],
        }

    # Pre-sort and pre-slice BEFORE market lookup when no post-market filters are active
    winners.sort(
        key=lambda entry: (
            str(entry[1][2])[:10] if entry[1][2] is not None else "",
            entry[3].resolved_game_id or str(entry[1][1] or ""),
            -int(entry[1][5]),
            -int(entry[1][20] or 0),
        ),
        reverse=True,
    )
    if not only_with_line and not disagreements_only:
        winners = winners[: int(limit)]

    mkt_dates = {str(e[1][2])[:10] for e in winners if e[1][2] is not None}
    mkt_gids = {str(e[1][1] or "").strip() for e in winners if e[1][1]} | {
        e[3].resolved_game_id for e in winners if e[3].resolved_game_id
    }
    market_index = _build_causal_market_index(con, game_dates=mkt_dates, raw_game_ids=mkt_gids)

    rows_list: list[dict[str, Any]] = []
    for _rank_key, rec, meta, resolved, strictly_prospective in winners:
        run_id = str(rec[0])
        raw_gid = str(rec[1] or "")
        gdate = str(rec[2])[:10] if rec[2] is not None else ""
        tid = int(rec[3]) if rec[3] is not None else None
        opp_tid = int(rec[4]) if rec[4] is not None else None
        pid = int(rec[5])
        stat_key = str(rec[9])
        model_ver = str(rec[12])
        tipoff_dt = _to_utc(meta.get("tipoff_utc"))

        team_tot_min = (
            team_min_map.get((resolved.resolved_game_id, tid))
            if (resolved.resolved_game_id and resolved.is_finalized and tid is not None)
            else None
        )
        boxscore_complete = bool(
            resolved.resolved_game_id
            and resolved.is_finalized
            and team_tot_min is not None
            and team_tot_min >= 235.0
        )
        actual_map = player_logs.get((resolved.resolved_game_id, pid), {}) if boxscore_complete else {}
        actual_val = actual_map.get(stat_key)
        actual_min = actual_map.get("min")
        active_val = meta.get("active_value")
        cand_val = float(rec[10])
        act_float = float(active_val) if active_val is not None else None

        quote, _m_reason = _match_causal_market_quote(
            market_index=market_index,
            gdate=gdate,
            raw_gid=raw_gid,
            resolved_gid=resolved.resolved_game_id,
            team_id=tid,
            opp_team_id=opp_tid,
            team_abbr=rec[7],
            opp_abbr=rec[8],
            player_id=pid,
            player_name=rec[6],
            stat=stat_key,
            decision_cutoff=_to_utc(rec[14]),
            tipoff_dt=tipoff_dt,
        )
        mkt_line = quote["line"] if quote is not None else None
        mkt_bm = quote["bookmaker"] if quote is not None else None
        mkt_over = quote["over_odds"] if quote is not None else None
        mkt_under = quote["under_odds"] if quote is not None else None

        cand_side = cand_edge = cand_fires = None
        act_side = act_edge = act_fires = None
        disagree_type = None
        ou_winner = None
        if quote is not None:
            c_eval = _evaluate_market_side_and_pick(
                cand_val, mkt_line, mkt_over, mkt_under, stat_key
            )
            cand_side = c_eval["side"]
            cand_edge = c_eval["edge"]
            cand_fires = c_eval["fires_pick"]
            a_eval = (
                _evaluate_market_side_and_pick(
                    act_float, mkt_line, mkt_over, mkt_under, stat_key
                )
                if act_float is not None
                else None
            )
            if a_eval is not None:
                act_side = a_eval["side"]
                act_edge = a_eval["edge"]
                act_fires = a_eval["fires_pick"]
                disagree_type = _classify_market_disagreement(a_eval, c_eval)
            if boxscore_complete:
                if actual_min is None or float(actual_min) <= 0.0:
                    ou_winner = "VOID"
                elif actual_val is not None:
                    act_f = float(actual_val)
                    if abs(act_f - mkt_line) < EPSILON:
                        ou_winner = "PUSH"
                    else:
                        ou_winner = "OVER" if act_f > mkt_line else "UNDER"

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
            "active_value": act_float,
            "delta_candidate_minus_active": (
                round(cand_val - act_float, 2) if act_float is not None else None
            ),
            "model_id": model_ver,
            "active_model_id": meta.get("active_model_id"),
            "feature_contract": rec[13],
            "prediction_cutoff": rec[14].isoformat() if hasattr(rec[14], "isoformat") else str(rec[14]),
            "tipoff_utc": meta.get("tipoff_utc"),
            "evaluation_epoch": _classify_snapshot_epoch(meta, _to_utc(rec[14])),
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
            "market_line": mkt_line,
            "market_bookmaker": mkt_bm,
            "market_over_odds": mkt_over,
            "market_under_odds": mkt_under,
            "active_side": act_side,
            "candidate_side": cand_side,
            "active_edge": act_edge,
            "candidate_edge": cand_edge,
            "active_fires_pick": act_fires,
            "candidate_fires_pick": cand_fires,
            "disagreement_type": disagree_type,
            "market_ou_winner": ou_winner,
        }
        rows_list.append(item)

    if only_with_line:
        rows_list = [r for r in rows_list if r["market_line"] is not None]
    if disagreements_only:
        rows_list = [r for r in rows_list if r["disagreement_type"] in _DISAGREEMENT_FILTER_TYPES]

    ordered = rows_list[: int(limit)]

    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "dedup_rule": DEDUP_RULE,
        "epoch_requested": epoch,
        "epoch_applied": epoch,
        "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
        "available_dates": available_dates,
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
    target_stats: tuple[str, ...] = CORE_EVAL_STATS,
    n_resamples: int = BOOTSTRAP_REPLICAS,
    seed: int = BOOTSTRAP_SEED,
) -> dict[str, Any]:
    """Joint game-clustered bootstrap of weighted relative MAE improvement (%) across target stats.

    Never mixes raw errors of different scales: each statistic contributes its dimensionless
    relative MAE improvement `(active_mae - candidate_mae) / active_mae * 100` weighted by
    explicit pre-specified weights, preserving cross-stat covariance within each NBA game.
    """
    present = [s for s in target_stats if s in core_arrays and len(core_arrays[s][0]) > 0]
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
    cohort: str = "all",
    epoch: str = "all",
    window_start_date: str | None = None,
    window_end_date: str | None = None,
    bootstrap_replicas: int = BOOTSTRAP_REPLICAS,
    bootstrap_seed: int = BOOTSTRAP_SEED,
    min_practical_improvement_pct: float = DEFAULT_PRACTICAL_IMPROVEMENT_PCT,
) -> dict[str, Any]:
    """Grade strictly prospective, canonically deduplicated shadow predictions under shadow-eval-v1."""
    if cohort not in VALID_COHORTS:
        raise ValueError(f"Cohorte inválida: {cohort}. Opciones: {', '.join(VALID_COHORTS)}")
    if epoch not in VALID_EPOCHS:
        raise ValueError(f"Época inválida: {epoch}. Opciones: {', '.join(VALID_EPOCHS)}")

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
            s.intermediate_json,
            s.team_abbreviation,
            s.opponent_abbreviation,
            s.player_name
        FROM prediction_snapshots s
        JOIN prediction_runs r ON r.run_id = s.run_id
        LEFT JOIN prediction_run_availability a ON a.run_id = r.run_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()

    scoped_dates = {str(r[1])[:10] for r in raw_rows if r[1] is not None} if raw_rows else set()
    scoped_gids = {str(r[4] or "").strip() for r in raw_rows if r[4]} if raw_rows else set()
    game_index = _build_official_game_index(con, game_dates=scoped_dates, raw_game_ids=scoped_gids)
    market_index = _build_causal_market_index(con, game_dates=scoped_dates, raw_game_ids=scoped_gids)
    team_min_map: dict[tuple[str, int], float] = game_index["team_min_map"]
    player_logs: dict[tuple[str, int], dict[str, float | None]] = game_index["player_logs"]
    games_by_date: dict[str, set[str]] = game_index["games_by_date"]

    # Step 1: Filter strictly prospective snapshots, classify evaluation epoch, and discover experiment cohorts
    excluded_non_prospective = 0
    excluded_other_epoch = 0
    v1_prospective_count = 0
    v2_prospective_count = 0
    prospective_parsed: list[tuple[tuple[Any, ...], dict[str, Any], datetime, datetime, str, str]] = []
    cohort_stats: dict[tuple[str, str], dict[str, Any]] = {}

    for rec in raw_rows:
        cutoff_dt = _to_utc(rec[8])
        avail_dt = _to_utc(rec[10])
        meta = json.loads(rec[13]) if rec[13] else {}

        if not _is_strictly_prospective(meta, rec[8], rec[9], rec[10]):
            excluded_non_prospective += 1
            continue
        assert cutoff_dt is not None and avail_dt is not None

        snap_epoch = _classify_snapshot_epoch(meta, cutoff_dt)
        if snap_epoch == SHADOW_EPOCH_V2_ID:
            v2_prospective_count += 1
        else:
            v1_prospective_count += 1
        if epoch != "all" and snap_epoch != epoch:
            excluded_other_epoch += 1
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
    played_entries: list[dict[str, Any]] = []
    played_bettable_entries: list[dict[str, Any]] = []
    dnp_bettable_entries: list[dict[str, Any]] = []
    dnp_pg_dates: set[tuple[tuple[str, int], str]] = set()
    sym_proj_min_by_pg: dict[tuple[str, int], float] = {}
    exclusion_counts: dict[str, int] = {
        "odds_available_after_decision_cutoff": 0,
        "odds_missing_availability_marker": 0,
        "single_sided_or_incomplete_odds": 0,
        "ambiguous_player_or_event_identity": 0,
        "no_market_line_for_stat": 0,
    }
    pred_counts = {
        "captured_prospective": len(eligible_entries),
        "pending": 0,
        "resolution_rejected": 0,
        "resolved": 0,
        "eligible_paired": 0,
    }

    selected_v1_count = 0
    for _rank_key, rec, meta, resolved in eligible_entries:
        gdate = str(rec[1])[:10] if rec[1] is not None else ""
        tid = int(rec[2]) if rec[2] is not None else -1
        opp_tid = int(rec[3]) if rec[3] is not None else None
        raw_gid = str(rec[4] or "")
        pid, stat = int(rec[5]), str(rec[6])
        pred_val = float(rec[7])
        decision_cutoff = _to_utc(rec[8])
        if _classify_snapshot_epoch(meta, decision_cutoff) == SHADOW_EPOCH_V1_ID:
            selected_v1_count += 1
        tipoff_dt = _to_utc(meta.get("tipoff_utc"))
        inj_status = str(rec[12] or "")
        team_abbr = str(rec[14]) if rec[14] is not None else None
        opp_abbr = str(rec[15]) if rec[15] is not None else None
        player_name = str(rec[16]) if rec[16] is not None else None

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

        act_val_raw = meta.get("active_value")
        act_pred_f = float(act_val_raw) if act_val_raw is not None else np.nan
        both_pred_finite = np.isfinite(pred_val) and np.isfinite(act_pred_f)
        if both_pred_finite and stat == "min":
            sym_proj_min_by_pg[pg_key] = (act_pred_f + pred_val) / 2.0

        if outcome_class in {"confirmed_dnp", "unknown_absence"}:
            dnp_pg_dates.add((pg_key, gdate))
            if stat in _BETTABLE_STAT_SET and both_pred_finite:
                quote, _ = _match_causal_market_quote(
                    market_index=market_index,
                    gdate=gdate,
                    raw_gid=raw_gid,
                    resolved_gid=resolved.resolved_game_id,
                    team_id=tid if tid >= 0 else None,
                    opp_team_id=opp_tid,
                    team_abbr=team_abbr,
                    opp_abbr=opp_abbr,
                    player_id=pid,
                    player_name=player_name,
                    stat=stat,
                    decision_cutoff=decision_cutoff,
                    tipoff_dt=tipoff_dt,
                )
                if quote is not None:
                    dnp_bettable_entries.append({
                        "game_date": gdate,
                        "game_id": resolved.canonical_cluster_id,
                        "matchup_key": resolved.canonical_matchup_key,
                        "pg_key": pg_key,
                        "player_id": pid,
                        "stat": stat,
                        "candidate": pred_val,
                        "active": act_pred_f,
                        "market_quote": quote,
                    })
            continue

        if outcome_class != "played":
            continue

        act = actual_map.get(stat)
        if act is None:
            continue

        if both_pred_finite and np.isfinite(float(act)):
            pred_counts["eligible_paired"] += 1

        quote: dict[str, Any] | None = None
        quote_reason = "no_market_line_for_stat"
        if both_pred_finite and np.isfinite(float(act)) and stat in MARKET_TO_STAT.values():
            quote, quote_reason = _match_causal_market_quote(
                market_index=market_index,
                gdate=gdate,
                raw_gid=raw_gid,
                resolved_gid=resolved.resolved_game_id,
                team_id=tid if tid >= 0 else None,
                opp_team_id=opp_tid,
                team_abbr=team_abbr,
                opp_abbr=opp_abbr,
                player_id=pid,
                player_name=player_name,
                stat=stat,
                decision_cutoff=decision_cutoff,
                tipoff_dt=tipoff_dt,
            )

        entry_rec = {
            "game_date": gdate,
            "game_id": resolved.canonical_cluster_id,
            "matchup_key": resolved.canonical_matchup_key,
            "pg_key": pg_key,
            "player_id": pid,
            "stat": stat,
            "actual": float(act),
            "candidate": pred_val,
            "active": act_pred_f,
            "ewma": float(meta["baseline_ewma"]) if meta.get("baseline_ewma") is not None else np.nan,
            "median_l10": (
                float(meta["baseline_median_l10"]) if meta.get("baseline_median_l10") is not None else np.nan
            ),
            "method": meta.get("method"),
            "paired_h2h": bool(both_pred_finite and np.isfinite(float(act))),
            "market_quote": quote,
            "quote_reason": quote_reason,
            "meta": meta,
        }
        played_entries.append(entry_rec)
        if stat in _BETTABLE_STAT_SET and entry_rec["paired_h2h"]:
            played_bettable_entries.append(entry_rec)
            if quote is None:
                exclusion_counts[quote_reason] = exclusion_counts.get(quote_reason, 0) + 1

    # Compute symmetric cohort counts across all 3 universe filters (zero silent fallback)
    cohort_summary_counts: dict[str, dict[str, int]] = {}
    for cname in VALID_COHORTS:
        c_bettable = 0
        c_all = 0
        c_pgs: set[tuple[str, int]] = set()
        c_games: set[str] = set()
        for e in played_entries:
            if not e["paired_h2h"]:
                continue
            if cname == "market_lines" and e["market_quote"] is None:
                continue
            if cname == "rotation" and sym_proj_min_by_pg.get(e["pg_key"], -1.0) < ROTATION_MIN_PROJECTED_MINUTES:
                continue
            c_all += 1
            if e["stat"] in _BETTABLE_STAT_SET:
                c_bettable += 1
            c_pgs.add(e["pg_key"])
            c_games.add(str(e["game_id"]))
        cohort_summary_counts[cname] = {
            "bettable_paired_rows": c_bettable,
            "all_paired_rows": c_all,
            "player_games": len(c_pgs),
            "games": len(c_games),
        }

    # Apply requested cohort filter strictly (NEVER fall back silently to another cohort!)
    by_stat_records: dict[str, list[dict[str, Any]]] = {}
    ou_records: list[dict[str, Any]] = []
    for e in played_entries:
        if cohort == "market_lines" and e["market_quote"] is None:
            continue
        if cohort == "rotation" and sym_proj_min_by_pg.get(e["pg_key"], -1.0) < ROTATION_MIN_PROJECTED_MINUTES:
            continue
        stat = e["stat"]
        by_stat_records.setdefault(stat, []).append({
            "game_date": e["game_date"],
            "game_id": e["game_id"],
            "player_id": e["player_id"],
            "actual": e["actual"],
            "candidate": e["candidate"],
            "active": e["active"],
            "ewma": e["ewma"],
            "median_l10": e["median_l10"],
            "method": e["method"],
        })
        meta = e["meta"]
        cand_p_over = meta.get("candidate_p_over") if meta.get("candidate_p_over") is not None else meta.get("p_over")
        act_p_over = meta.get("active_p_over")
        mkt_line = meta.get("market_line") if meta.get("market_line") is not None else meta.get("line")
        if cand_p_over is not None and act_p_over is not None and mkt_line is not None:
            try:
                ou_records.append({
                    "game_date": e["game_date"],
                    "game_id": e["game_id"],
                    "stat": stat,
                    "actual": float(e["actual"]),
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
    bettable_boot_arrays: dict[str, tuple[np.ndarray, np.ndarray, np.ndarray]] = {}
    cumulative_by_stat: dict[str, list[dict[str, Any]]] = {}
    core_h2h_totals = {"candidate_wins": 0, "active_wins": 0, "ties": 0, "n_paired": 0}
    bettable_h2h_totals = {"candidate_wins": 0, "active_wins": 0, "ties": 0, "n_paired": 0}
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
        if stat in BETTABLE_CORE_STATS:
            bettable_boot_arrays[stat] = (g_sub, abs_cand, abs_act)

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
        if stat in BETTABLE_CORE_STATS:
            bettable_h2h_totals["candidate_wins"] += cand_wins
            bettable_h2h_totals["active_wins"] += act_wins
            bettable_h2h_totals["ties"] += ties
            bettable_h2h_totals["n_paired"] += n_paired_h2h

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

    # Step 4: Multiple-comparison control (Holm-Bonferroni) across core (8), bettable (7), & all stats
    core_pvals = {
        s: by_stat_raw[s]["p_value_two_sided"]
        for s in CORE_EVAL_STATS
        if s in by_stat_raw and by_stat_raw[s]["n_paired"] > 0
    }
    core_p_holm = _holm_bonferroni(core_pvals)
    bettable_pvals = {
        s: by_stat_raw[s]["p_value_two_sided"]
        for s in BETTABLE_CORE_STATS
        if s in by_stat_raw and by_stat_raw[s]["n_paired"] > 0
    }
    bettable_p_holm = _holm_bonferroni(bettable_pvals)
    all_pvals = {
        s: blk["p_value_two_sided"]
        for s, blk in by_stat_raw.items()
        if blk["n_paired"] > 0
    }
    all_p_holm = _holm_bonferroni(all_pvals)

    by_stat: dict[str, Any] = {}
    for stat, blk in sorted(by_stat_raw.items()):
        p_holm = core_p_holm.get(stat) if stat in CORE_EVAL_STATS else all_p_holm.get(stat)
        p_holm_bet = bettable_p_holm.get(stat) if stat in BETTABLE_CORE_STATS else None
        blk["p_value_holm"] = p_holm
        blk["p_value_holm_bettable"] = p_holm_bet
        blk["p_value_holm_all_stats"] = all_p_holm.get(stat)
        blk["is_bettable"] = stat in BETTABLE_CORE_STATS
        blk["stat_group"] = (
            "bettable_core"
            if stat in BETTABLE_CORE_STATS
            else ("auxiliary_driver" if stat in AUXILIARY_DRIVER_STATS else "auxiliary_secondary")
        )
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
        if stat in BETTABLE_CORE_STATS:
            b_stage, b_status, b_reason = _classify_stat_evaluation(
                n_games=int(blk["n_games"]),
                n_paired=int(blk["n_paired"]),
                improvement_mae_pct=comp["improvement_mae_pct"] if comp else None,
                delta_mae_ci95=comp["delta_mae_ci95"] if comp else None,
                p_holm=p_holm_bet,
                min_practical_improvement_pct=float(min_practical_improvement_pct),
            )
            blk["bettable_evaluation_stage"] = b_stage
            blk["bettable_evaluation_status"] = b_status
            blk["bettable_status_reason"] = b_reason
        else:
            blk["bettable_evaluation_stage"] = None
            blk["bettable_evaluation_status"] = None
            blk["bettable_status_reason"] = None
        by_stat[stat] = blk

    # Step 5: Joint weighted relative improvement across core (8) and bettable (7) stats
    core_weighted = _joint_core_relative_bootstrap(
        core_boot_arrays,
        CORE_STAT_WEIGHTS,
        target_stats=CORE_EVAL_STATS,
        n_resamples=bootstrap_replicas,
        seed=bootstrap_seed,
    )
    bettable_weighted = _joint_core_relative_bootstrap(
        bettable_boot_arrays,
        BETTABLE_STAT_WEIGHTS,
        target_stats=BETTABLE_CORE_STATS,
        n_resamples=bootstrap_replicas,
        seed=bootstrap_seed,
    )

    core_weighted_evolution = _build_cumulative_weighted_series(
        cumulative_by_stat, CORE_EVAL_STATS, CORE_STAT_WEIGHTS
    )
    bettable_weighted_evolution = _build_cumulative_weighted_series(
        cumulative_by_stat, BETTABLE_CORE_STATS, BETTABLE_STAT_WEIGHTS
    )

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

    if cohort == "all":
        cohort_evaluable_pg = evaluable_pg
        cohort_consecutive_dates = consecutive_dates
    else:
        cohort_pg_set: set[tuple[str, int]] = set()
        cohort_dates: set[str] = set()
        for e in played_entries:
            if not e["paired_h2h"]:
                continue
            if cohort == "market_lines" and e["market_quote"] is None:
                continue
            if cohort == "rotation" and sym_proj_min_by_pg.get(e["pg_key"], -1.0) < ROTATION_MIN_PROJECTED_MINUTES:
                continue
            cohort_pg_set.add(e["pg_key"])
            cohort_dates.add(e["game_date"])
        if cohort == "market_lines":
            for dnp_e in dnp_bettable_entries:
                cohort_pg_set.add(dnp_e["pg_key"])
                cohort_dates.add(dnp_e["game_date"])
        elif cohort == "rotation":
            for dnp_pg_key, dnp_date in dnp_pg_dates:
                if sym_proj_min_by_pg.get(dnp_pg_key, -1.0) >= ROTATION_MIN_PROJECTED_MINUTES:
                    cohort_pg_set.add(dnp_pg_key)
                    cohort_dates.add(dnp_date)
        cohort_evaluable_pg = len(cohort_pg_set)
        cohort_consecutive_dates = _longest_consecutive_nba_dates(cohort_dates, cal_dates)

    includes_contaminated_v1_history = (epoch != SHADOW_EPOCH_V2_ID) and (selected_v1_count > 0)
    epoch_promotion_eligible = (epoch == SHADOW_EPOCH_V2_ID) and (not includes_contaminated_v1_history)
    if includes_contaminated_v1_history:
        promotion_blocked_reason: str | None = "contains_v1_pre_parity_history"
    elif epoch != SHADOW_EPOCH_V2_ID:
        promotion_blocked_reason = "non_v2_epoch_selected"
    else:
        promotion_blocked_reason = None

    # Step 7: Global formal vs exploratory evaluation status (pre-specified criteria, zero auto-promotion)
    core_eval_res = _evaluate_weighted_group_status(
        stats_tuple=CORE_EVAL_STATS,
        flagship_stats=FLAGSHIP_EVAL_STATS,
        by_stat=by_stat,
        weighted_relative=core_weighted,
        consecutive_dates=cohort_consecutive_dates,
        evaluable_pg=cohort_evaluable_pg,
        min_practical_improvement_pct=float(min_practical_improvement_pct),
        allow_formal_promotion=epoch_promotion_eligible,
        promotion_blocked_reason=promotion_blocked_reason,
    )
    bettable_eval_res = _evaluate_weighted_group_status(
        stats_tuple=BETTABLE_CORE_STATS,
        flagship_stats=BETTABLE_FLAGSHIP_STATS,
        by_stat=by_stat,
        weighted_relative=bettable_weighted,
        consecutive_dates=cohort_consecutive_dates,
        evaluable_pg=cohort_evaluable_pg,
        min_practical_improvement_pct=float(min_practical_improvement_pct),
        stage_key="bettable_evaluation_stage",
        status_key="bettable_evaluation_status",
        allow_formal_promotion=epoch_promotion_eligible,
        promotion_blocked_reason=promotion_blocked_reason,
    )

    core_decided = core_h2h_totals["candidate_wins"] + core_h2h_totals["active_wins"]
    bettable_decided = bettable_h2h_totals["candidate_wins"] + bettable_h2h_totals["active_wins"]
    all_decided = all_h2h_totals["candidate_wins"] + all_h2h_totals["active_wins"]

    over_under_cal = _evaluate_over_under_calibration_from_records(
        ou_records,
        bootstrap_replicas=bootstrap_replicas,
        bootstrap_seed=bootstrap_seed,
    )
    if cohort == "rotation":
        mkt_played = [
            e
            for e in played_bettable_entries
            if sym_proj_min_by_pg.get(e["pg_key"], -1.0) >= ROTATION_MIN_PROJECTED_MINUTES
        ]
        mkt_dnp = [
            e
            for e in dnp_bettable_entries
            if sym_proj_min_by_pg.get(e["pg_key"], -1.0) >= ROTATION_MIN_PROJECTED_MINUTES
        ]
        mkt_exclusions = {k: 0 for k in exclusion_counts}
        for e in mkt_played:
            if e["market_quote"] is None:
                reason_k = str(e.get("quote_reason") or "no_market_line_for_stat")
                mkt_exclusions[reason_k] = mkt_exclusions.get(reason_k, 0) + 1
        mkt_total_games = len(
            {
                str(e["game_id"])
                for e in played_entries
                if e["paired_h2h"] and sym_proj_min_by_pg.get(e["pg_key"], -1.0) >= ROTATION_MIN_PROJECTED_MINUTES
            }
        )
        mkt_scope = "rotation"
    else:
        mkt_played = played_bettable_entries
        mkt_dnp = dnp_bettable_entries
        mkt_exclusions = exclusion_counts
        mkt_total_games = len({str(e["game_id"]) for e in played_entries if e["paired_h2h"]})
        mkt_scope = "all_bettable"

    market_evaluation = _compute_market_evaluation(
        played_bettable_entries=mkt_played,
        dnp_bettable_entries=mkt_dnp,
        exclusion_counts=mkt_exclusions,
        total_played_games=mkt_total_games,
        cohort_scope=mkt_scope,
        bootstrap_replicas=bootstrap_replicas,
        bootstrap_seed=bootstrap_seed,
    )
    minutes_diag = by_stat.get("min")

    return {
        "model_id": model_id,
        "protocol_version": EVALUATION_PROTOCOL_VERSION,
        "market_protocol_version": MARKET_PROTOCOL_VERSION,
        "auto_promotion_enabled": False,
        "dedup_rule": DEDUP_RULE,
        "cohort_info": {
            "cohort_requested": cohort,
            "cohort_applied": cohort,
            "silent_fallback_occurred": False,
            "rotation_min_projected_minutes": ROTATION_MIN_PROJECTED_MINUTES,
            "counts": cohort_summary_counts.get(cohort, {}),
            "cohort_evaluable_player_games": cohort_evaluable_pg,
            "cohort_consecutive_nba_dates": cohort_consecutive_dates,
        },
        "epoch_info": {
            "current_epoch": SHADOW_EPOCH_V2_ID,
            "epoch_requested": epoch,
            "epoch_applied": epoch,
            "silent_fallback_occurred": False,
            "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
            "epoch_v2_start_date": SHADOW_EPOCH_V2_START_DATE,
            "epoch_v2_release_commit": SHADOW_EPOCH_V2_RELEASE_COMMIT,
            "epoch_v2_merge_commit": SHADOW_EPOCH_V2_MERGE_COMMIT,
            "promotion_eligible_epoch": SHADOW_EPOCH_V2_ID,
            "v1_legacy_prospective_snapshots": v1_prospective_count,
            "v2_prospective_snapshots": v2_prospective_count,
            "excluded_other_epoch_snapshots": excluded_other_epoch,
            "includes_contaminated_v1_history": includes_contaminated_v1_history,
            "promotion_eligible": epoch_promotion_eligible,
            "promotion_blocked_reason": promotion_blocked_reason,
            "contamination_note": (
                "La época V1 (< 2026-12-09 19:44 UTC) carece de lesiones por equipo (RISK-07) y paridad B2B/lesiones "
                "en shadow_active_ref; se conserva append-only para trazabilidad y queda excluida de promoción."
            ),
        },
        "cohort_summary_counts": cohort_summary_counts,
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
            "market_protocol_version": MARKET_PROTOCOL_VERSION,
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
            "bettable_core_stats": list(BETTABLE_CORE_STATS),
            "bettable_flagship_stats": list(BETTABLE_FLAGSHIP_STATS),
            "bettable_stat_weights": dict(BETTABLE_STAT_WEIGHTS),
            "auxiliary_driver_stats": list(AUXILIARY_DRIVER_STATS),
            "auxiliary_secondary_stats": list(AUXILIARY_SECONDARY_STATS),
            "rotation_min_projected_minutes": ROTATION_MIN_PROJECTED_MINUTES,
            "epoch_v2_start_utc": SHADOW_EPOCH_V2_START_UTC.isoformat(),
            "capture_dedup_policy": DEDUP_RULE,
            "market_line_selection_policy": MARKET_LINE_SELECTION_POLICY,
            "edge_thresholds_used": {s: DEFAULT_MIN_EDGE_BY_STAT[s] for s in BETTABLE_CORE_STATS if s in DEFAULT_MIN_EDGE_BY_STAT},
            "edge_thresholds_source": "production_default_immutable",
            "auto_track_excluded_stats": sorted(AUTO_TRACK_EXCLUDED_STATS),
            "aggregation_rule": "weighted_relative_mae_improvement_pct_never_mix_raw_units",
        },
        "protocol_target": {
            "min_consecutive_dates": PROSPECTIVE_MIN_DATES,
            "target_player_game_rows": PROSPECTIVE_TARGET_ROWS,
        },
        "evaluation": {
            "formal_stage": core_eval_res["formal_stage"],
            "status": core_eval_res["status"],
            "status_reason": core_eval_res["status_reason"],
            "is_formal_ready": core_eval_res["is_formal_ready"],
            "promotion_eligible": core_eval_res["promotion_eligible"],
            "promotion_blocked_reason": core_eval_res["promotion_blocked_reason"],
            "exploratory_status": core_eval_res["exploratory_status"],
            "exploratory_reason": core_eval_res["exploratory_reason"],
            "weighted_core_relative": core_weighted,
            "core_stats_superior": core_eval_res["superior_stats"],
            "core_stats_inferior": core_eval_res["inferior_stats"],
            "flagship_stats_inferior": core_eval_res["flagship_inferior"],
            "core_head_to_head": {
                **core_h2h_totals,
                "candidate_win_rate_excl_ties_pct": (
                    round(core_h2h_totals["candidate_wins"] / core_decided * 100.0, 2)
                    if core_decided > 0
                    else None
                ),
            },
            "weighted_bettable_relative": bettable_weighted,
            "bettable_head_to_head": {
                **bettable_h2h_totals,
                "candidate_win_rate_excl_ties_pct": (
                    round(bettable_h2h_totals["candidate_wins"] / bettable_decided * 100.0, 2)
                    if bettable_decided > 0
                    else None
                ),
            },
            "bettable_evaluation": {
                "formal_stage": bettable_eval_res["formal_stage"],
                "status": bettable_eval_res["status"],
                "status_reason": bettable_eval_res["status_reason"],
                "is_formal_ready": bettable_eval_res["is_formal_ready"],
                "promotion_eligible": bettable_eval_res["promotion_eligible"],
                "promotion_blocked_reason": bettable_eval_res["promotion_blocked_reason"],
                "exploratory_status": bettable_eval_res["exploratory_status"],
                "exploratory_reason": bettable_eval_res["exploratory_reason"],
                "bettable_stats_superior": bettable_eval_res["superior_stats"],
                "bettable_stats_inferior": bettable_eval_res["inferior_stats"],
                "bettable_flagship_inferior": bettable_eval_res["flagship_inferior"],
                "stats_present": bettable_eval_res["stats_present"],
                "stats_missing": bettable_eval_res["stats_missing"],
            },
            "minutes_diagnostic": minutes_diag,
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
            "excluded_other_epoch_snapshots": excluded_other_epoch,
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
            "bettable_weighted_relative": bettable_weighted_evolution,
            "by_stat": cumulative_by_stat,
        },
        "market_evaluation": market_evaluation,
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
            b2b_key = "home_b2b" if is_home else "away_b2b"
            if b2b_key in game and game.get(b2b_key) is not None:
                is_b2b = bool(game.get(b2b_key))
            elif hasattr(active_simulator, "_team_rest_as_of"):
                try:
                    has_tgl = con.execute(
                        "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'team_game_logs'"
                    ).fetchone()
                    if has_tgl and int(has_tgl[0]) > 0:
                        prev_gd = con.execute(
                            "SELECT MAX(game_date) FROM team_game_logs WHERE team_id = ? AND game_date < ?",
                            [tid, boundary.before_date],
                        ).fetchone()[0]
                        is_b2b = (
                            max(0, (boundary.game_date - prev_gd).days - 1) == 0
                            if prev_gd is not None
                            else False
                        )
                    else:
                        is_b2b = False
                except duckdb.Error:
                    is_b2b = False
            else:
                is_b2b = False
            active_payload = active_simulator.simulate_team(
                team_id=tid,
                opponent_team_id=opp_id,
                is_back_to_back=is_b2b,
                is_home=is_home,
                include_base=False,
                include_shap=False,
                game_date=game_date_str[:10],
                game_id=gid,
                prediction_cutoff=now_utc,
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
                elif r.get("is_out"):
                    active_projs[int(r["player_id"])] = {
                        k: 0.0 for k in ("min", "pts", "reb", "ast", "stl", "blk", "tov", "pra", "pr", "pa", "ra")
                    }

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
