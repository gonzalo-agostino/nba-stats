"""Freeze the Phase 1.4 retrospective played cohort from a pinned local snapshot."""

from __future__ import annotations

import argparse
import hashlib
import json
from pathlib import Path

import duckdb

from nba_stats.data.historical_context import HistoryBoundary

PLAN_VERSION = "phase-1.4-played-v1"
SOURCE_SHA256 = "bc0698cbead02d7d343fe09242a05cf8bb22005ed2c56a0ec89af26bb51d9ff0"
WINDOWS = {
    "train": ("2024-10-22", "2026-10-18"),
    "development": ("2026-10-20", "2026-11-23"),
    "holdout": ("2026-11-25", "2026-12-02"),
}
TARGETS = ("min", "pts", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov", "pf", "fga", "ftm")


def freeze_cohort(con: duckdb.DuckDBPyConnection) -> dict:
    """Capture stable event/player IDs and cold-start stratum before fitting."""
    partitions = {}
    for name, (start, end) in WINDOWS.items():
        rows = con.execute("""
            SELECT l.game_id, l.player_id, l.game_date::VARCHAR, l.team_id,
                   l.opp_team_id, l.is_home,
                   (SELECT count(*) FROM player_game_logs h
                    WHERE h.player_id = l.player_id AND h.game_date < l.game_date) AS prior_games
            FROM player_game_logs l
            WHERE l.game_date BETWEEN ?::DATE AND ?::DATE
              AND l.season_type = 'Regular Season' AND l.min > 0
              AND l.opp_team_id IS NOT NULL
            ORDER BY l.game_date, l.game_id, l.player_id
        """, [start, end]).fetchall()
        partitions[name] = [
            {
                "game_id": game_id, "player_id": player_id, "game_date": game_date,
                "prediction_cutoff": HistoryBoundary.build(game_date, None).cutoff.isoformat(),
                "team_id": team_id, "opponent_id": opponent_id,
                "home": home, "cold_start": games < 5,
            }
            for game_id, player_id, game_date, team_id, opponent_id, home, games in rows
        ]
    return {"plan": PLAN_VERSION, "windows": WINDOWS, "targets": TARGETS, "partitions": partitions}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path, help="New manifest path outside the repository")
    args = parser.parse_args()
    with args.snapshot.open("rb") as snapshot:
        checksum = hashlib.file_digest(snapshot, "sha256").hexdigest()
    if checksum != SOURCE_SHA256:
        parser.error("Snapshot SHA-256 differs from the frozen Phase 1.4 source.")
    repo = Path(__file__).resolve().parents[1]
    output = args.output.resolve()
    if output.is_relative_to(repo):
        parser.error("Write the cohort manifest outside the repository.")
    with duckdb.connect(str(args.snapshot), read_only=True) as con:
        manifest = freeze_cohort(con)
    manifest["source_sha256"] = checksum
    payload = json.dumps(manifest, sort_keys=True, separators=(",", ":")).encode()
    with output.open("xb") as out:
        out.write(payload)
    print(f"Manifest SHA-256: {hashlib.sha256(payload).hexdigest()}")


if __name__ == "__main__":
    main()
