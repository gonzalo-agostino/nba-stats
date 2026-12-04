"""Read-only Phase 1 diagnostics. Write the detailed aggregate output outside Git."""

import argparse
import hashlib
import json
from pathlib import Path

import duckdb
import numpy as np
import pandas as pd

STATS = ("min", "pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm", "fg3m", "pr", "pa", "ra", "pra")


def errors(predicted, actual):
    delta = (predicted - actual).dropna()
    if delta.empty:
        return {"n": 0}
    return {
        "n": len(delta),
        "bias": round(float(delta.mean()), 3),
        "mae": round(float(delta.abs().mean()), 3),
        "rmse": round(float(np.sqrt(delta.pow(2).mean())), 3),
        "medae": round(float(delta.abs().median()), 3),
    }


def historical_baselines(logs, start, end):
    """Earlier dates only. The warehouse has no per-boxscore availability timestamps."""
    columns = list(STATS)
    targets = []
    for _, rows in logs.groupby("player_id", sort=False):
        rows = rows.sort_values(["game_date", "game_id"])
        dates = rows["game_date"].to_numpy(dtype="datetime64[D]")
        values = rows[columns].reset_index(drop=True)
        historical_ewma = values.ewm(span=10, adjust=False, min_periods=5).mean()
        for i in np.flatnonzero((dates >= np.datetime64(start)) & (dates <= np.datetime64(end))):
            cutoff = int(dates.searchsorted(dates[i], side="left"))
            delayed = int(dates.searchsorted(dates[i] - np.timedelta64(1, "D"), side="left"))
            if min(cutoff, delayed) < 5:
                continue
            last = values.iloc[max(0, cutoff - 10):cutoff]
            last_delayed = values.iloc[max(0, delayed - 10):delayed]
            ewma = historical_ewma.iloc[cutoff - 1]
            rate = last.sum(min_count=5) / last["min"].sum() * ewma["min"]
            targets.append({
                "game_date": dates[i],
                "actual": values.iloc[i].to_dict(),
                "last": values.iloc[cutoff - 1].to_dict(),
                "mean10": last.mean().to_dict(),
                "median10": last.median().to_dict(),
                "ewma10": ewma.to_dict(),
                "mean10_embargo_1d": last_delayed.mean().to_dict(),
                "rate_per_min_x_ewma_minutes": rate.to_dict(),
                "min_role": "under_15" if ewma["min"] < 15 else "15_to_30" if ewma["min"] < 30 else "30_plus",
                "rest_gap": "7_plus_days" if (dates[i] - dates[cutoff - 1]).astype(int) >= 7 else "under_7_days",
                "team_change": bool(rows.iloc[i]["team_id"] != rows.iloc[cutoff - 1]["team_id"]),
            })
    result = pd.DataFrame(targets)
    if result.empty:
        return {"n": 0}
    result["game_date"] = pd.to_datetime(result["game_date"]).dt.strftime("%Y-%m-%d")
    predictors = ("last", "mean10", "median10", "ewma10", "mean10_embargo_1d", "rate_per_min_x_ewma_minutes")
    series_by_predictor = {name: pd.DataFrame(result[name].tolist()) for name in ("actual", *predictors)}
    actual = series_by_predictor["actual"]
    by_stat = {
        stat: {
            name: errors(series_by_predictor[name][stat], actual[stat])
            for name in predictors if name != "rate_per_min_x_ewma_minutes" or stat != "min"
        } for stat in STATS
    }
    result["min_actual"] = actual["min"]
    result["min_ewma"] = series_by_predictor["ewma10"]["min"]
    return {
        "n": len(result),
        "dates": int(result["game_date"].nunique()),
        "actual_minutes_above_48": int((actual["min"] > 48).sum()),
        "actual_minutes_under_5": int((actual["min"] < 5).sum()),
        "by_stat": by_stat,
        "minutes_ewma_slices": {
            key: {
                str(value): errors(group["min_ewma"], group["min_actual"])
                for value, group in result.groupby(key)
            } for key in ("min_role", "rest_gap", "team_change")
        },
    }


def pick_metrics(group):
    return {
        **errors(group["projected_value"], group["boxscore"]),
        "wins": int(group["status"].eq("WIN").sum()),
        "games": int(group["game_id"].nunique()),
        "game_player_stat": int(group[["game_id", "player_id", "stat"]].drop_duplicates().shape[0]),
    }


def summarize_picks(picks, logs):
    box = logs.melt(id_vars=["game_id", "player_id", "game_date"], value_vars=STATS,
                    var_name="stat", value_name="boxscore")
    joined = picks.merge(box, on=["game_id", "player_id", "game_date", "stat"],
                         how="left", validate="many_to_one")
    grade = joined["status"].isin(["WIN", "LOSS"])
    value_match = joined["actual_value"].sub(joined["boxscore"]).abs().le(1e-8)
    matched = joined.loc[grade & value_match & joined["projected_value"].notna()].copy()
    # Edge is projection minus line in raw stat units, not probability or EV.
    matched["side_edge"] = matched["projected_value"].sub(matched["line"]).where(
        matched["side"].eq("OVER"), matched["line"].sub(matched["projected_value"])
    )
    matched["edge_band"] = pd.cut(matched["side_edge"], [-np.inf, 0, 1, 3, np.inf],
                                  labels=["<=0", "(0,1]", "(1,3]", ">3"])
    # This is a warning flag, not proof of pregame eligibility for the remainder.
    created_et = pd.to_datetime(joined["created_at"], utc=True).dt.tz_convert("America/New_York")
    created_dates = created_et.dt.tz_localize(None).dt.normalize()
    slices = {}
    for label, keys in {
        "stat": ["stat"],
        "side": ["side"],
        "stat_side": ["stat", "side"],
        "stat_edge": ["stat", "edge_band"],
        "stat_team": ["stat", "team_abbreviation"],
        "stat_player": ["stat", "player_id"],
        "date": ["game_date"],
    }.items():
        slices[label] = {
            " | ".join(map(str, value if isinstance(value, tuple) else (value,))): pick_metrics(group)
            for value, group in matched.groupby(keys, observed=True)
        }
    units = matched.groupby(["game_id", "player_id", "stat"], as_index=False).agg(
        projected_value=("projected_value", "median"), boxscore=("boxscore", "first"),
        distinct_projections=("projected_value", "nunique"),
    )
    return {
        "total": len(picks),
        "statuses": {str(k): int(v) for k, v in picks["status"].value_counts().items()},
        "bookmaker_source_tagged": int(picks["odds_source"].eq("BOOKMAKER").sum()),
        "exact_boxscore_with_stat": int(joined["boxscore"].notna().sum()),
        "settled_value_mismatch": int((grade & ~value_match).sum()),
        "created_after_game_calendar_day_et": int((created_dates > joined["game_date"]).sum()),
        "matched_settled_created_after_game_calendar_day_et": int((created_dates.loc[matched.index] > matched["game_date"]).sum()),
        "created_before_game_calendar_day_et": int((created_dates < joined["game_date"]).sum()),
        "matched_settled": pick_metrics(matched),
        "unique_projection_units_with_multiple_values": int((units["distinct_projections"] > 1).sum()),
        "unique_projection_units_median_per_stat": {
            stat: errors(rows["projected_value"], rows["boxscore"]) for stat, rows in units.groupby("stat")
        },
        "segments": slices,
    }


def diagnose(db, manifest, start, end):
    with db.open("rb") as stream:
        sha = hashlib.file_digest(stream, "sha256").hexdigest()
    if sha != manifest["sha256"] or db.stat().st_size != manifest["size_bytes"]:
        raise ValueError("Snapshot checksum or size differs from manifest")
    with duckdb.connect(str(db), read_only=True) as con:
        con.execute("SET TimeZone='UTC'")
        logs = con.execute("""
            SELECT game_id, player_id, team_id, game_date, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm, fg3m,
                   pts+reb AS pr, pts+ast AS pa, reb+ast AS ra, pts+reb+ast AS pra
            FROM player_game_logs
        """).fetchdf()
        picks = con.execute("SELECT * FROM tracked_picks").fetchdf()
        coverage = con.execute("""
            SELECT (SELECT count(*) FROM prediction_runs) AS prediction_runs,
                   (SELECT count(*) FROM prediction_snapshots) AS prediction_rows,
                   (SELECT count(*) FROM prediction_runs r
                    JOIN prediction_run_availability a USING(run_id)
                    WHERE CAST(timezone('America/New_York', a.available_at) AS DATE) < r.game_date
                      AND r.prediction_cutoff <= r.generated_at AND r.generated_at <= a.available_at)
                       AS runs_available_before_game_calendar_day_et,
                   (SELECT count(*) FROM prediction_snapshots s
                    JOIN player_game_logs l ON l.game_id=s.game_id AND l.player_id=s.nba_player_id) AS snapshot_boxscore_matches,
                   (SELECT count(*) FROM prediction_market_bindings) AS market_bindings,
                   (SELECT count(*) FROM prediction_market_bindings WHERE odds_capture_id IS NOT NULL) AS bindings_with_capture,
                   (SELECT count(*) FROM odds_observations) AS odds_observations,
                   (SELECT count(*) FROM injury_captures) AS injury_captures,
                   (SELECT count(*) FROM grading_audit_log) AS grading_audits
        """).fetchdf().iloc[0].astype(int).to_dict()
        coverage["conviction_in_tracked_picks"] = "conviction_score" in picks.columns
    eligible_logs = logs.loc[logs["min"].gt(0)].copy()
    return {
        "warehouse": {"sha256": sha, "rows": len(logs), "min_date": logs["game_date"].min().isoformat(),
                      "max_date": logs["game_date"].max().isoformat(),
                      "same_player_date_rows": int(logs.duplicated(["player_id", "game_date"], keep=False).sum()),
                      "nonpositive_minutes": int(logs["min"].le(0).sum())},
        "coverage": coverage,
        "descriptive_picks": summarize_picks(picks, logs),
        "date_cutoff_baselines": historical_baselines(eligible_logs, start, end),
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--output", required=True, type=Path)
    options = parser.parse_args()
    if options.output.resolve().is_relative_to(Path(__file__).resolve().parents[1]):
        parser.error("--output must be outside the repository")
    result = diagnose(options.database, json.loads(options.manifest.read_bytes()), options.start, options.end)
    options.output.write_text(json.dumps(result, allow_nan=False, indent=2), encoding="utf-8")
    print("Diagnostic aggregates written.")
