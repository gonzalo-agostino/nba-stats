"""Shadow mode comparison, per-stat selection, and prospective grading (Phase 1.5)."""

from __future__ import annotations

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
from nba_stats.features.unified import PregameContext
from nba_stats.ml.registry import ModelRegistryEntry, resolve_stat_policy
from nba_stats.ml.rotation_evaluation import COMPOSITES, historical_baselines
from nba_stats.simulator.rotation import RotationOptions
from nba_stats.simulator.what_if import WhatIfSimulator

SHADOW_SOURCE = "shadow_candidate"
PROSPECTIVE_MIN_DATES = 14
PROSPECTIVE_TARGET_ROWS = 2000
SHADOW_STATS: tuple[str, ...] = (
    "min", "pts", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov", "pf", "fga", "ftm",
)
_SHADOW_RUN_NAMESPACE = uuid.UUID("c7f92b41-4e8a-4d15-9c31-8b2a6e1f0d44")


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

    # Keep composite stats strictly coherent with selected components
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


def run_shadow_comparison(
    con: duckdb.DuckDBPyConnection,
    candidate_simulator: WhatIfSimulator,
    candidate_entry: ModelRegistryEntry,
    context: PregameContext,
    *,
    active_projections: Mapping[int, Mapping[str, float]] | None = None,
    active_model_id: str = "legacy-prod-20261126",
    injury_capture_id: str | None = None,
    injury_provenance_status: str = "missing_reference",
    experimental_variant: str | None = "budget",
    complete_rotation: bool = False,
    persist: bool = True,
    storage_repo: str | None = None,
) -> dict[str, Any]:
    """Run candidate in shadow mode alongside active model on the exact same pregame cutoff.

    Primary reference is strictly `raw` (no ex-post inputs, no default role multipliers).
    Persists into existing Point-in-Time `prediction_runs` / `prediction_snapshots` tables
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
    generated_at = datetime.now(UTC)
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
            stat: (float(median_l10_df.loc[pid, stat]) if pid in median_l10_df.index and np.isfinite(median_l10_df.loc[pid, stat]) else None)
            for stat in SHADOW_STATS
        }
        ewma_map = {
            stat: (round(float(ewma_df.loc[pid, stat]), 2) if pid in ewma_df.index and np.isfinite(ewma_df.loc[pid, stat]) else None)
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
                "injury_capture_id": injury_capture_id,
                "injury_observation_ordinal": None,
                "injury_provenance_status": injury_provenance_status,
                "completeness": "complete" if injury_capture_id else "partial",
                "missing_reasons_json": json.dumps([] if injury_capture_id else ["no_injury_capture_bound"]),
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
                },
                sort_keys=True,
            ),
            "injury_capture_id": injury_capture_id,
            "injury_provenance_status": injury_provenance_status,
            "injury_context_json": None,
            "completeness": "complete" if injury_capture_id else "partial",
            "missing_reasons_json": json.dumps([] if injury_capture_id else ["no_injury_capture_bound"]),
        }
        persisted = append_prediction_run(con, run_row, snapshots)
        if persisted:
            publish_prediction_availability(con, datetime.now(UTC), run_ids=[run_id])

    return {
        "experimental": True,
        "not_included_in_official_picks": True,
        "run_id": run_id,
        "persisted": persisted,
        "model_id": candidate_entry.model_id,
        "active_model_id": active_model_id,
        "game_id": context.game_id,
        "game_date": context.boundary.game_date.isoformat(),
        "team_id": context.team_id,
        "opponent_id": context.opponent_id,
        "prediction_cutoff": cutoff_utc.isoformat(),
        "rotation_policy": "raw",
        "experimental_variant": experimental_variant,
        "injury_capture_id": injury_capture_id,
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
    """Read persisted experimental shadow predictions (with realized actuals when available)."""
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
        SELECT
            r.run_id::VARCHAR,
            r.game_id,
            r.game_date::VARCHAR,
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
        LEFT JOIN player_game_logs l
          ON l.game_id = s.game_id AND l.player_id = s.nba_player_id
        WHERE {' AND '.join(where)}
        ORDER BY r.game_date DESC, s.game_id, s.nba_player_id, s.snapshot_ordinal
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
        out_rows.append({
            "run_id": rec[0],
            "game_id": rec[1],
            "game_date": rec[2],
            "player_id": int(rec[3]),
            "player_name": rec[4],
            "team_abbreviation": rec[5],
            "opponent_abbreviation": rec[6],
            "stat": stat_key,
            "candidate_value": float(rec[8]),
            "candidate_minutes": float(rec[9]),
            "model_id": rec[10],
            "feature_contract": rec[11],
            "prediction_cutoff": rec[12].isoformat() if hasattr(rec[12], "isoformat") else str(rec[12]),
            "injury_capture_id": rec[13],
            "injury_provenance_status": rec[14],
            "method": meta.get("method"),
            "is_median_not_mean": bool(meta.get("is_median_not_mean", False)),
            "rotation_policy": meta.get("rotation_policy", "raw"),
            "active_value": meta.get("active_value"),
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
        "count": len(out_rows),
        "rows": out_rows,
    }


def grade_prospective_shadow(
    con: duckdb.DuckDBPyConnection,
    model_id: str,
    *,
    start_date: str | None = None,
    end_date: str | None = None,
) -> dict[str, Any]:
    """Grade frozen prospective shadow predictions separating played, DNP, availability, cold start, and rotation."""
    where = ["r.source = ?", "s.model_version = ?"]
    params: list[Any] = [SHADOW_SOURCE, model_id]
    if start_date:
        where.append("r.game_date >= ?::DATE")
        params.append(start_date[:10])
    if end_date:
        where.append("r.game_date <= ?::DATE")
        params.append(end_date[:10])

    rows = con.execute(
        f"""
        SELECT
            r.game_date::VARCHAR,
            s.game_id,
            s.nba_player_id,
            s.stat,
            s.projected_value,
            s.injury_capture_id::VARCHAR,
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
        LEFT JOIN player_game_logs l
          ON l.game_id = s.game_id AND l.player_id = s.nba_player_id
        WHERE {' AND '.join(where)}
        """,
        params,
    ).fetchall()

    dates = sorted({str(rec[0]) for rec in rows})
    player_games = {(str(rec[1]), int(rec[2])) for rec in rows}
    strata_counts = {
        "played": 0,
        "dnp_or_absent": 0,
        "confirmed_out": 0,
        "unknown_availability": 0,
        "cold_start": 0,
        "main_cohort": 0,
        "complete_rotation": 0,
        "incomplete_rotation": 0,
        "with_verified_injury_capture": 0,
    }
    seen_pg: set[tuple[str, int]] = set()
    by_stat_errors: dict[str, list[tuple[float, float | None, float | None]]] = {}

    for rec in rows:
        gid, pid = str(rec[1]), int(rec[2])
        stat = str(rec[3])
        pred_val = float(rec[4])
        inj_cid = rec[5]
        meta = json.loads(rec[6]) if rec[6] else {}
        actual_min = rec[7]
        played = actual_min is not None and float(actual_min) > 0.0

        if (gid, pid) not in seen_pg:
            seen_pg.add((gid, pid))
            strata_counts["played" if played else "dnp_or_absent"] += 1
            if meta.get("availability") == "confirmed_out":
                strata_counts["confirmed_out"] += 1
            else:
                strata_counts["unknown_availability"] += 1
            strata_counts["cold_start" if meta.get("cold_start") else "main_cohort"] += 1
            strata_counts["complete_rotation" if meta.get("rotation_complete") else "incomplete_rotation"] += 1
            if inj_cid:
                strata_counts["with_verified_injury_capture"] += 1

        if not played:
            continue
        actual_map = {
            "min": rec[7], "pts": rec[8], "reb": rec[9], "ast": rec[10],
            "stl": rec[11], "blk": rec[12], "tov": rec[13], "pf": rec[14],
            "fga": rec[15], "ftm": rec[16],
        }
        if all(actual_map[p] is not None for p in ("pts", "reb", "ast")):
            actual_map["pra"] = actual_map["pts"] + actual_map["reb"] + actual_map["ast"]
            actual_map["pr"] = actual_map["pts"] + actual_map["reb"]
            actual_map["pa"] = actual_map["pts"] + actual_map["ast"]
            actual_map["ra"] = actual_map["reb"] + actual_map["ast"]
        act = actual_map.get(stat)
        if act is None:
            continue
        cand_err = pred_val - float(act)
        act_pred = meta.get("active_value")
        ewma_pred = meta.get("baseline_ewma")
        by_stat_errors.setdefault(stat, []).append((
            cand_err,
            (float(act_pred) - float(act)) if act_pred is not None else None,
            (float(ewma_pred) - float(act)) if ewma_pred is not None else None,
        ))

    metrics_played: dict[str, Any] = {}
    for stat, errs in sorted(by_stat_errors.items()):
        c_arr = np.array([e[0] for e in errs], dtype="float64")
        a_list = [e[1] for e in errs if e[1] is not None]
        b_list = [e[2] for e in errs if e[2] is not None]
        metrics_played[stat] = {
            "n_played": len(errs),
            "candidate_mae": round(float(np.mean(np.abs(c_arr))), 4),
            "candidate_bias": round(float(np.mean(c_arr)), 4),
            "active_mae": round(float(np.mean(np.abs(a_list))), 4) if a_list else None,
            "ewma_mae": round(float(np.mean(np.abs(b_list))), 4) if b_list else None,
        }

    total_pg = len(player_games)
    return {
        "model_id": model_id,
        "protocol_target": {
            "min_consecutive_dates": PROSPECTIVE_MIN_DATES,
            "target_player_game_rows": PROSPECTIVE_TARGET_ROWS,
        },
        "progress": {
            "observed_dates": len(dates),
            "observed_player_games": total_pg,
            "meets_minimum_dates": len(dates) >= PROSPECTIVE_MIN_DATES,
            "meets_target_rows": total_pg >= PROSPECTIVE_TARGET_ROWS,
            "injury_capture_coverage": round(
                strata_counts["with_verified_injury_capture"] / total_pg, 4
            ) if total_pg else 0.0,
        },
        "strata_counts": strata_counts,
        "metrics_played": metrics_played,
    }
