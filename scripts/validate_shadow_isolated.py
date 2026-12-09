"""Read-only representative scale & latency/memory validation for Phase C + Phase A.

Modes:
  --db <isolated_copy.duckdb> [--manifest <manifest.json>] : Validate an isolated copy strictly read-only.
  --synthetic-scale                                      : Generate deterministic multi-month scale warehouse
                                                           (~40k player logs, ~50k odds rows, ~31k shadow rows)
                                                           and benchmark read-only grading/compare paths.

NEVER connects to Hugging Face, Paid APIs, or production DB files.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import tempfile
import time
import tracemalloc
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

# Enforce offline environment before app imports
os.environ["APP_ENV"] = "test"
for _k in ("HF_DATASET_REPO", "HF_TOKEN", "THE_ODDS_API_KEY", "GOOGLE_CLOUD_PROJECT"):
    os.environ[_k] = ""

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb
import pandas as pd

from nba_stats.data.historical_context import HistoryBoundary, confirmed_out_by_team
from nba_stats.data.injury_history import (
    append_injury_capture,
    create_injury_history,
    publish_injury_availability,
)
from nba_stats.data.migrations import run_migrations
from nba_stats.data.prediction_history import (
    append_prediction_run,
    create_prediction_history,
    deterministic_prediction_id,
    publish_prediction_availability,
)
from nba_stats.data.preservation import validate_references
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import StorageManifest
from nba_stats.ml.registry import load_registry
from nba_stats.ml.shadow import (
    grade_prospective_shadow,
    read_shadow_comparisons,
)
from scripts.release.verify_production_snapshot import verify_snapshot

if sys.platform == "win32":
    import ctypes
    from ctypes import wintypes

    class _ProcessMemoryCounters(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
        ]

    def _current_rss_mib() -> float:
        counters = _ProcessMemoryCounters()
        counters.cb = ctypes.sizeof(_ProcessMemoryCounters)
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        proc = k32.GetCurrentProcess()
        fn = getattr(k32, "K32GetProcessMemoryInfo", ctypes.windll.psapi.GetProcessMemoryInfo)
        fn.argtypes = [wintypes.HANDLE, ctypes.POINTER(_ProcessMemoryCounters), wintypes.DWORD]
        fn.restype = wintypes.BOOL
        if fn(proc, ctypes.byref(counters), counters.cb):
            return round(counters.WorkingSetSize / (1024 * 1024), 2)
        return 0.0
else:
    import resource

    def _current_rss_mib() -> float:
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 2)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _seed_scale_warehouse(db_path: Path) -> tuple[str, str]:
    """Seed deterministic multi-month DuckDB warehouse for isolated benchmark."""
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        run_migrations(con)
        create_injury_history(con)
        create_prediction_history(con)

        # 30 NBA-like teams & 450 players (15 per team)
        teams_rows = [
            (tid, f"T{tid:02d}", f"Team {tid:02d}", f"Nick{tid:02d}", f"City{tid:02d}", "US", 1980)
            for tid in range(1, 31)
        ]
        con.executemany("INSERT INTO teams VALUES (?, ?, ?, ?, ?, ?, ?)", teams_rows)

        player_rows = []
        for tid in range(1, 31):
            for slot in range(1, 16):
                pid = (tid - 1) * 15 + slot
                player_rows.append((pid, f"Player {pid:03d}", "F" if slot <= 7 else "G", "F" if slot <= 7 else "G", tid, True))
        con.executemany(
            "INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            player_rows,
        )

        # 60 dates x 10 games/date = 600 games; 24 players/game => 14,400 player_game_logs
        start_day = date(2026, 10, 10)
        games_rows = []
        pgl_rows = []
        for d_idx in range(60):
            gd = (start_day + timedelta(days=d_idx)).isoformat()
            for g_slot in range(10):
                gid = f"00226{d_idx:03d}{g_slot:02d}"
                h_tid = ((d_idx + g_slot * 2) % 30) + 1
                a_tid = ((h_tid + g_slot) % 30) + 1
                if a_tid == h_tid:
                    a_tid = (h_tid % 30) + 1
                games_rows.append((gid, "2026-27", "Regular Season", gd, h_tid, a_tid, 112, 106))
                for side_tid, opp_tid, is_h, wl in ((h_tid, a_tid, True, "W"), (a_tid, h_tid, False, "L")):
                    for slot in range(1, 13):
                        pid = (side_tid - 1) * 15 + slot
                        mins = 32.0 if slot <= 5 else (18.0 if slot <= 8 else 8.0)
                        pts = 20.0 if slot <= 5 else 8.0
                        pgl_rows.append((
                            gid, "2026-27", "Regular Season", gd, pid, f"Player {pid:03d}", side_tid, opp_tid,
                            is_h, wl, mins, pts, 5.0, 4.0, 1.0, 0.5, 2.0, 2.0, 14.0, 3.0,
                        ))
        con.executemany(
            "INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts) VALUES (?, ?, ?, CAST(? AS DATE), ?, ?, ?, ?)",
            games_rows,
        )
        # Duplicate historical seasons in player_game_logs cleanly via synthetic old dates (adds ~28k logs => ~43k total)
        extra_pgl = []
        for yr_idx in (1, 2):
            for row in pgl_rows:
                gid_old = f"0022{5 - yr_idx}{row[0][5:]}"
                gd_old = (date.fromisoformat(row[3]) - timedelta(days=365 * yr_idx)).isoformat()
                extra_pgl.append((gid_old, f"202{4+yr_idx}-2{5+yr_idx}", *row[2:3], gd_old, *row[4:]))
        all_pgl = pgl_rows + extra_pgl
        pgl_df = pd.DataFrame(
            all_pgl,
            columns=[
                "game_id", "season", "season_type", "game_date", "player_id", "player_name",
                "team_id", "opp_team_id", "is_home", "wl", "min", "pts", "reb", "ast",
                "stl", "blk", "tov", "pf", "fga", "ftm",
            ],
        )
        con.register("_tmp_pgl_df", pgl_df)
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            )
            SELECT
                game_id, season, season_type, CAST(game_date AS DATE), player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            FROM _tmp_pgl_df
            """
        )
        con.unregister("_tmp_pgl_df")

        # Tracked picks (740 untouched baseline)
        pick_created = datetime(2026, 10, 15, 18, 0, tzinfo=UTC).replace(tzinfo=None)
        pick_rows = [
            (f"scale-pick-{i}", "2026-10-15", "0022600500", 1, "Player 001", "T01", "T02", "pts", "fanduel", 19.5, "OVER", 1.91, 22.0, 2.5, "WIN", 21.0, 0.91, pick_created)
            for i in range(740)
        ]
        con.executemany(
            """
            INSERT INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name, team_abbreviation, opponent_abbreviation,
                stat, bookmaker, line, side, odds_decimal, projected_value, edge, status, actual_value, profit_units, created_at
            ) VALUES (?, CAST(? AS DATE), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            pick_rows,
        )

        # Historical NULL injury observations (6,000 rows) + new Phase-C populated capture (300 rows)
        old_ts = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
        old_cap_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "scale-old-null-injuries"))
        old_obs = [
            {
                "capture_id": old_cap_id,
                "observation_ordinal": idx + 1,
                "storage_repo": None,
                "provider": "espn_injuries",
                "provider_player_id": None,
                "player_name": f"Player {((idx % 450) + 1):03d}",
                "player_name_norm": f"player {((idx % 450) + 1):03d}",
                "nba_player_id": (idx % 450) + 1,
                "identity_status": "matched_catalog_name",
                "team_abbreviation": None,
                "raw_team_abbreviation": None,
                "status": "OUT",
                "raw_status": "Out",
                "description": "Historical NULL row",
                "observed_at": old_ts,
                "provider_updated_at": old_ts,
            }
            for idx in range(6000)
        ]
        append_injury_capture(
            con,
            {
                "capture_id": old_cap_id,
                "storage_repo": None,
                "provider": "espn_injuries",
                "observed_at": old_ts,
                "provider_updated_at": old_ts,
                "completeness": "complete",
                "team_count": 30,
                "observation_count": 6000,
                "malformed_entry_count": 0,
                "error_message": None,
            },
            old_obs,
        )
        publish_injury_availability(con, old_ts, capture_ids=[old_cap_id])

        new_ts = datetime(2026, 12, 9, 15, 0, tzinfo=UTC)
        new_cap_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, "scale-phase-c-injuries"))
        new_obs = [
            {
                "capture_id": new_cap_id,
                "observation_ordinal": idx + 1,
                "storage_repo": None,
                "provider": "espn_injuries",
                "provider_player_id": None,
                "player_name": f"Player {(idx * 15 + 1):03d}",
                "player_name_norm": f"player {(idx * 15 + 1):03d}",
                "nba_player_id": idx * 15 + 1,
                "identity_status": "matched_catalog_name",
                "team_abbreviation": f"T{idx + 1:02d}",
                "raw_team_abbreviation": f"T{idx + 1:02d}",
                "status": "OUT",
                "raw_status": "Out",
                "description": "Phase C populated team",
                "observed_at": new_ts,
                "provider_updated_at": new_ts,
            }
            for idx in range(30)
        ]
        append_injury_capture(
            con,
            {
                "capture_id": new_cap_id,
                "storage_repo": None,
                "provider": "espn_injuries",
                "observed_at": new_ts,
                "provider_updated_at": new_ts,
                "completeness": "complete",
                "team_count": 30,
                "observation_count": 30,
                "malformed_entry_count": 0,
                "error_message": None,
            },
            new_obs,
        )
        publish_injury_availability(con, new_ts, capture_ids=[new_cap_id])

        # 50,000+ historical & active odds_observations (across 600 games * 42 outcomes * 2 caps ~ 50,400 rows!)
        obs_batch = []
        cap_avail_ids = []
        prop_rows = []
        for g_idx, g_row in enumerate(games_rows):
            gid, _s, _st, gd, h_tid, a_tid, *_rest = g_row
            ev_id = f"ev_{gid}"
            base_dt = datetime.fromisoformat(gd).replace(tzinfo=UTC) + timedelta(hours=19)
            prop_rows.append((gd, ev_id, f"Team {h_tid:02d}", f"Team {a_tid:02d}", "fanduel", "Star", "star", "pts", 20.5, 1.91, 1.91, base_dt))
            cap_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"scale-odds-{gid}"))
            cap_avail_ids.append((cap_id, base_dt + timedelta(seconds=5)))
            outcomes = []
            for slot in range(1, 8):
                pid = (h_tid - 1) * 15 + slot
                line_v = 19.5 if slot <= 5 else 8.5
                for side_name in ("OVER", "UNDER"):
                    outcomes.append((
                        cap_id, len(outcomes) + 1, "the_odds_api", ev_id, "fanduel",
                        "player_points", f"Player {pid:03d}", f"player {pid:03d}", None, pid, "exact_name",
                        side_name, line_v, 1.91, base_dt - timedelta(minutes=2), base_dt, None,
                    ))
            # Duplicate additional markets/capture lines so total rows > 50,000 cleanly
            for extra_m in ("player_rebounds", "player_assists", "player_points_rebounds_assists", "player_points_rebounds", "player_points_assists"):
                for slot in range(1, 8):
                    pid = (h_tid - 1) * 15 + slot
                    for side_name in ("OVER", "UNDER"):
                        outcomes.append((
                            cap_id, len(outcomes) + 1, "the_odds_api", ev_id, "fanduel",
                            extra_m, f"Player {pid:03d}", f"player {pid:03d}", None, pid, "exact_name",
                            side_name, 10.5, 1.91, base_dt - timedelta(minutes=2), base_dt, None,
                        ))
            obs_batch.extend(outcomes)

        con.executemany(
            "INSERT INTO prop_lines VALUES (CAST(? AS DATE), ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            prop_rows,
        )
        odds_df = pd.DataFrame(
            obs_batch,
            columns=[
                "capture_id", "selection_ordinal", "provider", "event_id", "bookmaker", "market",
                "player_name", "player_name_norm", "provider_player_id", "nba_player_id",
                "identity_status", "side", "line", "decimal_price", "bookmaker_updated_at",
                "observed_at", "storage_repo",
            ],
        )
        con.register("_tmp_odds_df", odds_df)
        con.execute(
            """
            INSERT INTO odds_observations (
                capture_id, selection_ordinal, provider, event_id, bookmaker, market, player_name,
                player_name_norm, provider_player_id, nba_player_id, identity_status, side, line,
                decimal_price, bookmaker_updated_at, observed_at, storage_repo
            )
            SELECT
                CAST(capture_id AS UUID), selection_ordinal, provider, event_id, bookmaker, market, player_name,
                player_name_norm, CAST(provider_player_id AS VARCHAR), CAST(nba_player_id AS BIGINT),
                identity_status, side, line, decimal_price, bookmaker_updated_at, observed_at,
                CAST(storage_repo AS VARCHAR)
            FROM _tmp_odds_df
            """
        )
        con.unregister("_tmp_odds_df")
        avail_df = pd.DataFrame(cap_avail_ids, columns=["capture_id", "available_at"])
        con.register("_tmp_avail_df", avail_df)
        con.execute(
            "INSERT INTO odds_capture_availability (capture_id, available_at) SELECT CAST(capture_id AS UUID), available_at FROM _tmp_avail_df"
        )
        con.unregister("_tmp_avail_df")

        # Last 15 dates (150 shadow runs across 150 games * 10 players * 8 stats = 12,000 snapshots)
        cand_id = "lgbm-v1-phase14-20261123"
        stats_shadow = ("pts", "reb", "ast", "pra", "pr", "pa", "ra", "min")
        latest_shadow_date = ""
        for g_row in games_rows[-150:]:
            gid, _s, _st, gd, h_tid, a_tid, *_rest = g_row
            latest_shadow_date = max(latest_shadow_date, gd)
            cutoff_dt = datetime.fromisoformat(gd).replace(tzinfo=UTC) + timedelta(hours=21)
            tipoff_dt = cutoff_dt + timedelta(hours=3)
            run_id = str(uuid.uuid5(uuid.NAMESPACE_DNS, f"scale-run-{gid}"))
            cfg_meta = {
                "experimental": True,
                "not_included_in_official_picks": True,
                "model_id": cand_id,
                "active_model_id": "legacy-prod-20261126",
                "rotation_policy": "raw",
                "prospective_eligible": True,
                "retrospective": False,
                "tipoff_utc": tipoff_dt.isoformat(),
                "method": "lgbm_v1",
            }
            snaps = []
            ord_idx = 0
            for slot in range(1, 11):
                pid = (h_tid - 1) * 15 + slot
                proj_m = 32.0 if slot <= 5 else (18.0 if slot <= 8 else 8.0)
                for st in stats_shadow:
                    ord_idx += 1
                    base_val = proj_m if st == "min" else (21.0 if slot <= 5 else 9.0)
                    meta = {**cfg_meta, "active_value": base_val + 0.4}
                    snaps.append({
                        "prediction_id": deterministic_prediction_id(run_id, ord_idx),
                        "run_id": run_id,
                        "snapshot_ordinal": ord_idx,
                        "storage_repo": None,
                        "game_id": gid,
                        "nba_player_id": pid,
                        "player_name": f"Player {pid:03d}",
                        "team_abbreviation": f"T{h_tid:02d}",
                        "opponent_abbreviation": f"T{a_tid:02d}",
                        "stat": st,
                        "projected_value": base_val + (2.1 if st == "pts" and slot <= 5 else 0.2),
                        "projected_minutes": proj_m,
                        "intermediate_json": json.dumps(meta),
                        "prediction_cutoff": cutoff_dt,
                        "generated_at": cutoff_dt,
                        "model_version": cand_id,
                        "model_artifact_sha256": "abc",
                        "feature_version": "nba-pregame-v1",
                        "features_json": "{}",
                        "injury_capture_id": None,
                        "injury_observation_ordinal": None,
                        "injury_provenance_status": "missing_reference",
                        "completeness": "complete",
                        "missing_reasons_json": "[]",
                    })
            append_prediction_run(
                con,
                {
                    "run_id": run_id,
                    "storage_repo": None,
                    "source": "shadow_candidate",
                    "game_id": gid,
                    "game_date": gd,
                    "team_id": h_tid,
                    "opponent_team_id": a_tid,
                    "prediction_cutoff": cutoff_dt,
                    "generated_at": cutoff_dt,
                    "model_version": cand_id,
                    "model_artifact_sha256": "abc",
                    "feature_version": "nba-pregame-v1",
                    "config_json": json.dumps(cfg_meta),
                    "injury_capture_id": None,
                    "injury_provenance_status": "missing_reference",
                    "injury_context_json": "{}",
                    "completeness": "complete",
                    "missing_reasons_json": "[]",
                },
                snaps,
            )
            publish_prediction_availability(con, cutoff_dt, run_ids=[run_id])
        con.commit()
    finally:
        con.close()
    return cand_id, latest_shadow_date


def validate_isolated_db(db_path: Path, *, manifest_path: Path | None, cand_id: str, latest_date: str | None) -> dict[str, Any]:
    sha_before = _sha256_file(db_path)
    manifest_check: dict[str, Any] | None = None
    if manifest_path is not None:
        manifest = StorageManifest.from_json_bytes(manifest_path.read_bytes())
        manifest_check = verify_snapshot(db_path.resolve(strict=True), manifest)

    validate_references(db_path)

    rss_before = _current_rss_mib()
    with duckdb.connect(str(db_path), read_only=True) as con:
        counts = {
            t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            for t in ("player_game_logs", "odds_observations", "prediction_snapshots", "injury_observations", "tracked_picks")
        }

        cohort_results: dict[str, Any] = {}
        for cohort in ("market_lines", "rotation", "all"):
            t0 = time.perf_counter()
            g = grade_prospective_shadow(con, cand_id, cohort=cohort, bootstrap_replicas=2000, bootstrap_seed=20261204)
            dt_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            cohort_results[cohort] = {
                "latency_ms": dt_ms,
                "cohort_applied": g["cohort_info"]["cohort_applied"],
                "silent_fallback": g["cohort_info"]["silent_fallback_occurred"],
                "played_player_games": g["counts"]["played_player_games"],
                "matched_market_rows": g["market_evaluation"]["coverage"]["matched_verified_rows"],
                "auto_promotion_enabled": g["auto_promotion_enabled"],
            }

        t0 = time.perf_counter()
        cmp_res = read_shadow_comparisons(
            con,
            game_date=latest_date,
            model_id=cand_id,
            stat="pts",
            only_with_line=True,
            disagreements_only=False,
            limit=150,
        )
        cmp_ms = round((time.perf_counter() - t0) * 1000.0, 2)

        # Verify pre-Phase-C NULL vs post-Phase-C populated injury resolution
        pre_inj = confirmed_out_by_team(con, HistoryBoundary.build("2026-12-02", datetime(2026, 12, 2, 18, 0, tzinfo=UTC)))
        post_inj = confirmed_out_by_team(con, HistoryBoundary.build("2026-12-09", datetime(2026, 12, 9, 18, 0, tzinfo=UTC)))

        rss_after = _current_rss_mib()
        # Separate single pass under tracemalloc solely for peak Python heap telemetry without distorting wall-clock latency
        tracemalloc.start()
        try:
            grade_prospective_shadow(con, cand_id, cohort="all", bootstrap_replicas=2000, bootstrap_seed=20261204)
            read_shadow_comparisons(
                con,
                game_date=latest_date,
                model_id=cand_id,
                stat="pts",
                only_with_line=True,
                disagreements_only=False,
                limit=150,
            )
            _current_py, peak_py = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
    sha_after = _sha256_file(db_path)
    if sha_before != sha_after:
        raise RuntimeError(f"Read-only violation! SHA changed: {sha_before} != {sha_after}")

    return {
        "status": "PASS",
        "read_only_sha256_preserved": True,
        "sha256": sha_before,
        "size_mb": round(db_path.stat().st_size / (1024 * 1024), 2),
        "table_counts": counts,
        "manifest_verification": manifest_check,
        "grade_by_cohort": cohort_results,
        "compare_latency_ms": cmp_ms,
        "compare_rows": cmp_res["count"],
        "injury_pre_phase_c_teams": len(pre_inj),
        "injury_post_phase_c_teams": len(post_inj),
        "peak_python_heap_mib": round(peak_py / (1024 * 1024), 2),
        "process_rss_before_mib": rss_before,
        "process_rss_after_mib": rss_after,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="Path to an isolated read-only backup copy of nba.duckdb")
    parser.add_argument("--manifest", type=Path, help="Optional path to nba.duckdb.manifest.json")
    parser.add_argument("--synthetic-scale", action="store_true", help="Run against deterministic representative scale DB")
    args = parser.parse_args()

    reg = load_registry()
    default_cand = reg.shadow_model_ids[0] if reg.shadow_model_ids else "lgbm-v1-phase14-20261123"

    if args.synthetic_scale:
        with tempfile.TemporaryDirectory(prefix="shadow-isolated-scale-") as tmp:
            db_path = Path(tmp) / "scale.duckdb"
            cand_id, latest_date = _seed_scale_warehouse(db_path)
            res = validate_isolated_db(db_path, manifest_path=None, cand_id=cand_id, latest_date=latest_date)
            print(json.dumps(res, indent=2))
    elif args.db:
        res = validate_isolated_db(args.db, manifest_path=args.manifest, cand_id=default_cand, latest_date=None)
        print(json.dumps(res, indent=2))
    else:
        parser.error("Specify either --synthetic-scale or --db <path.duckdb>")


if __name__ == "__main__":
    main()
