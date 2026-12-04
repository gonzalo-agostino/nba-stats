"""Explicit, idempotent DuckDB schema migrations for NBA Stats.

Safety guarantees:
- Never drops tables or columns.
- Never deletes or overwrites historical prediction data (line, odds_decimal, projected_value, edge, status, etc.).
- Runs each migration inside an explicit transaction and records completion in `schema_migrations`.
- Re-running `run_migrations(con)` multiple times is safe and a no-op once applied.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, datetime

import duckdb

from nba_stats.data.injury_history import create_injury_history
from nba_stats.data.odds_history import create_odds_history
from nba_stats.data.prediction_history import (
    create_odds_line_provenance,
    create_prediction_history,
)
from nba_stats.data.temporal_integrity import create_paper_trading_exclusions

logger = logging.getLogger(__name__)


def _table_exists(con: duckdb.DuckDBPyConnection, table_name: str) -> bool:
    row = con.execute(
        """
        SELECT COUNT(*)
        FROM information_schema.tables
        WHERE table_name = ?
        """,
        [table_name],
    ).fetchone()
    return bool(row and int(row[0]) > 0)


def _table_columns(con: duckdb.DuckDBPyConnection, table_name: str) -> set[str]:
    if not _table_exists(con, table_name):
        return set()
    rows = con.execute(f"PRAGMA table_info('{table_name}')").fetchall()
    return {str(r[1]).lower() for r in rows}


def _migration_001_paper_trading_integrity(con: duckdb.DuckDBPyConnection) -> None:
    """Add grading_method & odds_source to tracked_picks and create grading_audit_log."""
    if _table_exists(con, "tracked_picks"):
        cols = _table_columns(con, "tracked_picks")
        if "grading_method" not in cols:
            con.execute("ALTER TABLE tracked_picks ADD COLUMN grading_method VARCHAR")
        if "odds_source" not in cols:
            con.execute("ALTER TABLE tracked_picks ADD COLUMN odds_source VARCHAR DEFAULT 'UNKNOWN'")

        # Mark historical already-graded picks whose grading origin is unknown as 'UNKNOWN'
        # without ever mutating historical status, actual_value, profit_units, or original lines/odds.
        con.execute(
            """
            UPDATE tracked_picks
            SET grading_method = 'UNKNOWN'
            WHERE grading_method IS NULL
              AND status <> 'PENDING'
            """
        )
        # Mark historical picks without recorded odds provenance as 'UNKNOWN' (never guess retroactively).
        con.execute(
            """
            UPDATE tracked_picks
            SET odds_source = 'UNKNOWN'
            WHERE odds_source IS NULL
            """
        )

    con.execute(
        """
        CREATE TABLE IF NOT EXISTS grading_audit_log (
            audit_id VARCHAR PRIMARY KEY,
            entity_type VARCHAR NOT NULL,
            entity_id VARCHAR NOT NULL,
            sub_entity_id VARCHAR,
            action VARCHAR NOT NULL,
            actor_role VARCHAR NOT NULL,
            prev_status VARCHAR,
            new_status VARCHAR,
            prev_actual_value DOUBLE,
            new_actual_value DOUBLE,
            prev_profit_units DOUBLE,
            new_profit_units DOUBLE,
            prev_grading_method VARCHAR,
            new_grading_method VARCHAR,
            note VARCHAR,
            created_at TIMESTAMP NOT NULL
        )
        """
    )


def _migration_002_storage_reliability_metadata(con: duckdb.DuckDBPyConnection) -> None:
    """Create idempotency_keys table for safe retries of critical Paper Trading writes."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS idempotency_keys (
            idempotency_key VARCHAR NOT NULL,
            endpoint VARCHAR NOT NULL,
            request_hash VARCHAR NOT NULL,
            operation_id VARCHAR NOT NULL,
            status_code INTEGER NOT NULL,
            response_json VARCHAR NOT NULL,
            created_at TIMESTAMP NOT NULL,
            PRIMARY KEY (idempotency_key, endpoint)
        )
        """
    )


MIGRATIONS: tuple[tuple[str, str, Callable[[duckdb.DuckDBPyConnection], None]], ...] = (
    (
        "001_paper_trading_integrity",
        "Add grading_method and odds_source to tracked_picks and create append-only grading_audit_log.",
        _migration_001_paper_trading_integrity,
    ),
    (
        "002_storage_reliability_metadata",
        "Create idempotency_keys table for safe retries of critical writes (Fase 0.4).",
        _migration_002_storage_reliability_metadata,
    ),
    (
        "003_odds_observations",
        "Create append-only player prop odds history.",
        create_odds_history,
    ),
    (
        "004_injury_history",
        "Create append-only Point-in-Time injury history.",
        create_injury_history,
    ),
    (
        "005_prediction_history",
        "Create append-only Point-in-Time prediction history and market bindings.",
        create_prediction_history,
    ),
    (
        "006_odds_line_provenance",
        "Create prop_line_provenance to propagate exact odds capture references per side (DATA-04).",
        create_odds_line_provenance,
    ),
    (
        "007_paper_trading_temporal_integrity",
        "Create append-only paper_trading_exclusions audit table for pre-game temporal integrity (Fase 0.6d).",
        create_paper_trading_exclusions,
    ),
)


def run_migrations(con: duckdb.DuckDBPyConnection) -> list[str]:
    """Apply all pending DuckDB migrations transactionally and return applied version IDs."""
    con.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version VARCHAR PRIMARY KEY,
            description VARCHAR NOT NULL,
            applied_at TIMESTAMP NOT NULL
        )
        """
    )

    applied_rows = con.execute("SELECT version FROM schema_migrations").fetchall()
    applied = {str(r[0]) for r in applied_rows}
    newly_applied: list[str] = []

    for version, description, fn in MIGRATIONS:
        if version in applied:
            continue
        now_ts = datetime.now(UTC).replace(tzinfo=None)
        con.execute("BEGIN TRANSACTION")
        try:
            fn(con)
            con.execute(
                """
                INSERT INTO schema_migrations (version, description, applied_at)
                VALUES (?, ?, ?)
                ON CONFLICT (version) DO NOTHING
                """,
                [version, description, now_ts],
            )
            con.execute("COMMIT")
            newly_applied.append(version)
            logger.info("Applied DuckDB migration %s: %s", version, description)
        except Exception:
            con.execute("ROLLBACK")
            raise

    return newly_applied
