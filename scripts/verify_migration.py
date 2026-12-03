"""Standalone verification tool for DuckDB schema migrations on an isolated DB copy.

Safety guarantees:
- NEVER connects to Hugging Face or downloads/uploads any file.
- Computes deterministic counts and MD5 checksums of immutable historical fields BEFORE migrating.
- Runs `run_migrations(con)` TWICE to verify idempotency.
- Fails with non-zero exit code if ANY historical prediction, parlay, or settled value changed.

Usage:
    python scripts/verify_migration.py path/to/isolated_copy.duckdb
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import duckdb

from nba_stats.data.migrations import run_migrations


def _snapshot_metrics(con: duckdb.DuckDBPyConnection) -> dict[str, Any]:
    tables = {
        str(r[0]).lower()
        for r in con.execute("SELECT table_name FROM information_schema.tables").fetchall()
    }
    out: dict[str, Any] = {"tables": sorted(tables)}

    if "tracked_picks" in tables:
        row = con.execute(
            """
            SELECT
                COUNT(*) AS n_picks,
                COALESCE(SUM(CASE WHEN status = 'WIN' THEN 1 ELSE 0 END), 0) AS wins,
                COALESCE(SUM(CASE WHEN status = 'LOSS' THEN 1 ELSE 0 END), 0) AS losses,
                COALESCE(SUM(CASE WHEN status = 'PUSH' THEN 1 ELSE 0 END), 0) AS pushes,
                COALESCE(SUM(CASE WHEN status = 'VOID' THEN 1 ELSE 0 END), 0) AS voids,
                COALESCE(SUM(CASE WHEN status = 'PENDING' THEN 1 ELSE 0 END), 0) AS pending,
                ROUND(COALESCE(SUM(profit_units), 0.0), 4) AS sum_profit_units
            FROM tracked_picks
            """
        ).fetchone()
        pick_rows = con.execute(
            """
            SELECT
                pick_id, CAST(game_date AS VARCHAR), COALESCE(game_id, ''),
                player_id, stat, side, line, odds_decimal, projected_value, edge,
                status, actual_value, profit_units
            FROM tracked_picks
            ORDER BY pick_id
            """
        ).fetchall()
        h = hashlib.md5(usedforsecurity=False)
        for pr in pick_rows:
            h.update(json.dumps(list(pr), default=str, separators=(",", ":")).encode("utf-8"))
            h.update(b"\n")
        out["tracked_picks"] = {
            "count": int(row[0]),
            "wins": int(row[1]),
            "losses": int(row[2]),
            "pushes": int(row[3]),
            "voids": int(row[4]),
            "pending": int(row[5]),
            "sum_profit_units": float(row[6]),
            "checksum_md5": h.hexdigest(),
        }

    if "tracked_parlays" in tables:
        prow = con.execute(
            """
            SELECT
                COUNT(*) AS n_parlays,
                COALESCE(SUM(legs_total), 0) AS total_legs,
                ROUND(COALESCE(SUM(profit_units), 0.0), 4) AS sum_profit_units
            FROM tracked_parlays
            """
        ).fetchone()
        parlay_rows = con.execute(
            """
            SELECT
                parlay_id, CAST(game_date AS VARCHAR), combined_odds, stake_units,
                legs_total, status, profit_units, legs_json
            FROM tracked_parlays
            ORDER BY parlay_id
            """
        ).fetchall()
        hp = hashlib.md5(usedforsecurity=False)
        for pr in parlay_rows:
            hp.update(json.dumps(list(pr), default=str, separators=(",", ":")).encode("utf-8"))
            hp.update(b"\n")
        out["tracked_parlays"] = {
            "count": int(prow[0]),
            "total_legs": int(prow[1]),
            "sum_profit_units": float(prow[2]),
            "checksum_md5": hp.hexdigest(),
        }

    return out


def verify_migration(db_path: Path) -> int:
    if not db_path.exists():
        print(f"ERROR: Database copy not found: {db_path}", file=sys.stderr)
        return 2

    with duckdb.connect(str(db_path)) as con:
        before = _snapshot_metrics(con)
        applied_first = run_migrations(con)
        applied_second = run_migrations(con)
        after = _snapshot_metrics(con)

        # Post-migration provenance checks
        provenance: dict[str, Any] = {}
        if "tracked_picks" in after:
            gm_rows = con.execute(
                "SELECT COALESCE(grading_method, 'NULL'), COUNT(*) FROM tracked_picks GROUP BY 1 ORDER BY 1"
            ).fetchall()
            os_rows = con.execute(
                "SELECT COALESCE(odds_source, 'NULL'), COUNT(*) FROM tracked_picks GROUP BY 1 ORDER BY 1"
            ).fetchall()
            provenance["grading_method_counts"] = {str(r[0]): int(r[1]) for r in gm_rows}
            provenance["odds_source_counts"] = {str(r[0]): int(r[1]) for r in os_rows}

    report = {
        "db_path": str(db_path),
        "applied_first_run": applied_first,
        "applied_second_run": applied_second,
        "before": {k: v for k, v in before.items() if k != "tables"},
        "after": {k: v for k, v in after.items() if k != "tables"},
        "provenance": provenance,
    }
    print(json.dumps(report, indent=2, ensure_ascii=False))

    errors: list[str] = []
    if applied_second:
        errors.append(f"Second migration run was NOT idempotent: {applied_second}")
    if before.get("tracked_picks") != after.get("tracked_picks"):
        errors.append("MISMATCH in tracked_picks counts or historical checksum after migration!")
    if before.get("tracked_parlays") != after.get("tracked_parlays"):
        errors.append("MISMATCH in tracked_parlays counts or historical checksum after migration!")

    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1

    print("PASS: Migration preserved 100% of historical picks, parlays, legs, and checksums.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Verify DuckDB Phase 0.2 migration on an isolated copy (offline, no HF access)."
    )
    parser.add_argument("db_copy_path", type=Path, help="Path to an isolated copy of nba.duckdb")
    args = parser.parse_args()
    raise SystemExit(verify_migration(args.db_copy_path))


if __name__ == "__main__":
    main()
