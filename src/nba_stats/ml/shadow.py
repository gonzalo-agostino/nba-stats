"""Shadow mode comparison, per-stat selection, and prospective grading (Phase 1.5)."""

from __future__ import annotations

import itertools
import json
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Any

import duckdb
import numpy as np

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
        parsed = datetime.fromisoformat(dt)
        return parsed.astimezone(UTC) if parsed.tzinfo else parsed.replace(tzinfo=UTC)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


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
    limit: int = 200,
) -> dict[str, Any]:
    """Read deduplicated persisted experimental shadow predictions (with actuals when available)."""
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
    params.append(int(limit))

    rows = con.execute(
        f"""
        WITH ranked AS (
            SELECT
                r.run_id::VARCHAR AS run_id,
                r.game_id,
                r.game_date::VARCHAR AS game_date,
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
                s.injury_capture_id::VARCHAR AS injury_capture_id,
                s.injury_provenance_status,
                s.intermediate_json,
                s.snapshot_ordinal,
                ROW_NUMBER() OVER (
                    PARTITION BY r.game_id, s.nba_player_id, s.stat, s.model_version
                    ORDER BY s.prediction_cutoff DESC, a.available_at DESC NULLS LAST, r.run_id ASC
                ) AS rn
            FROM prediction_snapshots s
            JOIN prediction_runs r ON r.run_id = s.run_id
            LEFT JOIN prediction_run_availability a ON a.run_id = r.run_id
            WHERE {' AND '.join(where)}
        )
        SELECT
            rk.run_id,
            rk.game_id,
            rk.game_date,
            rk.nba_player_id,
            rk.player_name,
            rk.team_abbreviation,
            rk.opponent_abbreviation,
            rk.stat,
            rk.projected_value,
            rk.projected_minutes,
            rk.model_version,
            rk.feature_version,
            rk.prediction_cutoff,
            rk.injury_capture_id,
            rk.injury_provenance_status,
            rk.intermediate_json,
            l.min AS actual_min,
            l.pts AS actual_pts,
            l.reb AS actual_reb,
            l.ast AS actual_ast,
            l.stl AS actual_stl,
            l.blk AS actual_blk,
            l.tov AS actual_tov,
            l.pf AS actual_pf,
            l.fga AS actual_fga,
            l.ftm AS actual_ftm
        FROM ranked rk
        LEFT JOIN player_game_logs l
          ON l.game_id = rk.game_id AND l.player_id = rk.nba_player_id
        WHERE rk.rn = 1
        ORDER BY rk.game_date DESC, rk.game_id, rk.nba_player_id, rk.snapshot_ordinal
        LIMIT ?
        """,
        params,
    ).fetchall()

    out_rows: list[dict[str, Any]] = []
    for rec in rows:
        meta = json.loads(rec[15]) if rec[15] else {}
        stat_key = str(rec[7])
        actual_map = {
            "min": rec[16], "pts": rec[17], "reb": rec[18], "ast": rec[19],
            "stl": rec[20], "blk": rec[21], "tov": rec[22], "pf": rec[23],
            "fga": rec[24], "ftm": rec[25],
        }
        if all(actual_map[p] is not None for p in ("pts", "reb", "ast")):
            actual_map["pra"] = actual_map["pts"] + actual_map["reb"] + actual_map["ast"]
            actual_map["pr"] = actual_map["pts"] + actual_map["reb"]
            actual_map["pa"] = actual_map["pts"] + actual_map["ast"]
            actual_map["ra"] = actual_map["reb"] + actual_map["ast"]
        actual_val = actual_map.get(stat_key)
        active_val = meta.get("active_value")
        cand_val = float(rec[8])
        out_rows.append({
            "run_id": rec[0],
            "game_id": rec[1],
            "game_date": rec[2],
            "player_id": int(rec[3]),
            "player_name": rec[4],
            "team_abbreviation": rec[5],
            "opponent_abbreviation": rec[6],
            "stat": stat_key,
            "candidate_value": cand_val,
            "candidate_minutes": float(rec[9]),
            "active_value": float(active_val) if active_val is not None else None,
            "delta_candidate_minus_active": (
                round(cand_val - float(active_val), 2) if active_val is not None else None
            ),
            "model_id": rec[10],
            "feature_contract": rec[11],
            "prediction_cutoff": rec[12].isoformat() if hasattr(rec[12], "isoformat") else str(rec[12]),
            "prospective_eligible": bool(meta.get("prospective_eligible", False)),
            "injury_capture_id": rec[13],
            "injury_capture_verified": bool(meta.get("injury_capture_verified", False)),
            "injury_provenance_status": rec[14],
            "method": meta.get("method"),
            "is_median_not_mean": bool(meta.get("is_median_not_mean", False)),
            "rotation_policy": meta.get("rotation_policy", "raw"),
            "experimental_variant": meta.get("experimental_variant"),
            "experimental_value": meta.get("experimental_value"),
            "availability": meta.get("availability"),
            "role": meta.get("role"),
            "actual_value": float(actual_val) if actual_val is not None else None,
            "actual_minutes": float(rec[16]) if rec[16] is not None else None,
        })

    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "dedup_rule": DEDUP_RULE,
        "count": len(out_rows),
        "rows": out_rows,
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
            l.min AS actual_min,
            l.pts AS actual_pts,
            l.reb AS actual_reb,
            l.ast AS actual_ast,
            l.stl AS actual_stl,
            l.blk AS actual_blk,
            l.tov AS actual_tov,
            l.pf AS actual_pf,
            l.fga AS actual_fga,
            l.ftm AS actual_ftm
        FROM prediction_snapshots s
        JOIN prediction_runs r ON r.run_id = s.run_id
        LEFT JOIN prediction_run_availability a ON a.run_id = r.run_id
        LEFT JOIN player_game_logs l
          ON l.game_id = s.game_id AND l.player_id = s.nba_player_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()

    # Check team boxscore completeness per (game_id, team_id)
    team_totals_rows = con.execute(
        """
        SELECT game_id, team_id, SUM(min) AS team_min
        FROM player_game_logs
        WHERE season_type = 'Regular Season'
        GROUP BY game_id, team_id
        """
    ).fetchall()
    team_min_map = {(str(gid), int(tid)): float(tmin or 0.0) for gid, tid, tmin in team_totals_rows}

    # Filter strictly prospective rows & apply deterministic deduplication
    excluded_non_prospective = 0
    dedup_candidates: dict[tuple[str, int, str], tuple[tuple[datetime, datetime, str], tuple[Any, ...]]] = {}
    for rec in raw_rows:
        run_id = str(rec[0])
        gid, pid, stat = str(rec[3]), int(rec[4]), str(rec[5])
        cutoff_dt = _to_utc(rec[7])
        gen_dt = _to_utc(rec[8])
        avail_dt = _to_utc(rec[9])
        meta = json.loads(rec[12]) if rec[12] else {}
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

        # Deterministic selection: latest valid pregame cutoff before tipoff
        key = (gid, pid, stat)
        rank_key = (cutoff_dt, avail_dt, run_id)
        prev = dedup_candidates.get(key)
        if prev is None or rank_key > prev[0]:
            dedup_candidates[key] = (rank_key, rec)

    eligible_rows = [item[1] for item in dedup_candidates.values()]

    strata_counts = {
        "pending_game": 0,
        "incomplete_boxscore": 0,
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
    seen_pg: set[tuple[str, int]] = set()
    covered_dates: set[str] = set()
    by_stat_records: dict[str, list[dict[str, Any]]] = {}

    for rec in eligible_rows:
        gdate = str(rec[1])
        tid = int(rec[2]) if rec[2] is not None else -1
        gid, pid, stat = str(rec[3]), int(rec[4]), str(rec[5])
        pred_val = float(rec[6])
        inj_status = str(rec[11] or "")
        meta = json.loads(rec[12]) if rec[12] else {}
        actual_min = rec[13]
        team_tot_min = team_min_map.get((gid, tid))

        if team_tot_min is None:
            outcome_class = "pending_game"
        elif team_tot_min < 235.0:
            outcome_class = "incomplete_boxscore"
        elif actual_min is not None and float(actual_min) > 0.0:
            outcome_class = "played"
        elif (actual_min is not None and float(actual_min) == 0.0) or meta.get("availability") == "confirmed_out":
            outcome_class = "confirmed_dnp"
        else:
            outcome_class = "unknown_absence"

        if (gid, pid) not in seen_pg:
            seen_pg.add((gid, pid))
            covered_dates.add(gdate)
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

        actual_map = {
            "min": rec[13], "pts": rec[14], "reb": rec[15], "ast": rec[16],
            "stl": rec[17], "blk": rec[18], "tov": rec[19], "pf": rec[20],
            "fga": rec[21], "ftm": rec[22],
        }
        if all(actual_map[p] is not None for p in ("pts", "reb", "ast")):
            actual_map["pra"] = actual_map["pts"] + actual_map["reb"] + actual_map["ast"]
            actual_map["pr"] = actual_map["pts"] + actual_map["reb"]
            actual_map["pa"] = actual_map["pts"] + actual_map["ast"]
            actual_map["ra"] = actual_map["reb"] + actual_map["ast"]
        act = actual_map.get(stat)
        if act is None:
            continue

        by_stat_records.setdefault(stat, []).append({
            "game_date": gdate,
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
            "deduplicated_prospective_snapshots": len(eligible_rows),
            "captured_player_games": total_pg,
            "pending_settlement_player_games": strata_counts["pending_game"] + strata_counts["incomplete_boxscore"],
            "evaluable_player_games": evaluable_pg,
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

    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "model_id": candidate_entry.model_id,
        "active_model_id": active_model_id,
        "game_date": game_date_str[:10],
        "captured_runs": captured_runs,
        "teams_processed": len(team_results),
        "skipped_games": skipped_games,
        "injury_capture_id": injury_capture_id,
        "injury_report_players": len(by_name),
        "teams": team_results,
    }
