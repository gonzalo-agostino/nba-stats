"""Append-only observations of individual player prop prices.

The local availability marker establishes eligibility for historical queries.
Remote durability requires confirmation of the DuckDB snapshot and manifest.
Losing the container and its local file before then can lose observations.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb


def create_odds_history(con: duckdb.DuckDBPyConnection) -> None:
    con.execute("""
        CREATE TABLE IF NOT EXISTS odds_observations (
            capture_id UUID NOT NULL,
            selection_ordinal INTEGER NOT NULL,
            storage_repo VARCHAR,
            provider VARCHAR NOT NULL,
            event_id VARCHAR NOT NULL,
            bookmaker VARCHAR NOT NULL,
            market VARCHAR NOT NULL,
            player_name VARCHAR,
            player_name_norm VARCHAR,
            provider_player_id VARCHAR,
            provider_selection_id VARCHAR,
            nba_player_id BIGINT,
            identity_status VARCHAR NOT NULL,
            side VARCHAR NOT NULL CHECK (side IN ('OVER', 'UNDER')),
            line DOUBLE NOT NULL,
            decimal_price DOUBLE NOT NULL,
            observed_at TIMESTAMPTZ NOT NULL,
            event_updated_at TIMESTAMPTZ,
            bookmaker_updated_at TIMESTAMPTZ,
            market_updated_at TIMESTAMPTZ,
            selection_updated_at TIMESTAMPTZ,
            PRIMARY KEY (capture_id, selection_ordinal)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS odds_capture_availability (
            capture_id UUID PRIMARY KEY,
            available_at TIMESTAMPTZ NOT NULL
        )
    """)


def _source_timestamp(payload: dict[str, Any]) -> datetime | None:
    value = payload.get("last_update")
    try:
        timestamp = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return timestamp.astimezone(UTC) if timestamp.utcoffset() is not None else None


def parse_observations(
    payload: dict[str, Any],
    *,
    capture_id: str,
    event_id: str,
    observed_at: datetime,
    storage_repo: str | None,
) -> list[dict[str, Any]]:
    if observed_at.utcoffset() is None:
        raise ValueError("La observación debe incluir zona horaria.")
    observed_at = observed_at.astimezone(UTC)
    rows: list[dict[str, Any]] = []
    for book in payload.get("bookmakers") or []:
        for market in book.get("markets") or []:
            for selection in market.get("outcomes") or []:
                side = str(selection.get("name") or "").strip().upper()
                player_name = str(selection.get("description") or "").strip() or None
                source_player_id = selection.get("player_id")
                provider_player_id = (
                    "" if source_player_id is None else str(source_player_id).strip()
                )
                if (
                    side not in {"OVER", "UNDER"}
                    or not market.get("key")
                    or not book.get("key")
                    or (player_name is None and not provider_player_id)
                ):
                    continue
                try:
                    line = float(selection["point"])
                    price = float(selection["price"])
                except (KeyError, TypeError, ValueError, OverflowError):
                    continue
                if not math.isfinite(line) or not math.isfinite(price) or price <= 1:
                    continue
                selection_id = selection.get("id")
                rows.append(
                    {
                        "capture_id": capture_id,
                        "storage_repo": storage_repo,
                        "provider": "the_odds_api",
                        "event_id": event_id,
                        "bookmaker": str(book["key"]).lower(),
                        "market": str(market["key"]),
                        "player_name": player_name,
                        "provider_player_id": provider_player_id or None,
                        "provider_selection_id": None
                        if selection_id is None
                        else str(selection_id),
                        "side": side,
                        "line": line,
                        "decimal_price": price,
                        "observed_at": observed_at,
                        "event_updated_at": _source_timestamp(payload),
                        "bookmaker_updated_at": _source_timestamp(book),
                        "market_updated_at": _source_timestamp(market),
                        "selection_updated_at": _source_timestamp(selection),
                    }
                )
    # A reordered copy of the same response assigns the same ordinal to each quote.
    rows.sort(key=lambda row: json.dumps(row, sort_keys=True, default=str))
    for ordinal, row in enumerate(rows, 1):
        row["selection_ordinal"] = ordinal
    return rows


def append_observations(
    con: duckdb.DuckDBPyConnection,
    rows: list[dict[str, Any]],
) -> set[str]:
    """Append complete captures once inside the caller's transaction."""
    if not rows:
        return set()
    return {
        str(capture_id)
        for (capture_id,) in con.execute(
            """
        INSERT INTO odds_observations BY NAME
        SELECT selection.*
        FROM unnest(?) AS captured(selection)
        WHERE NOT EXISTS (
            SELECT 1 FROM odds_observations AS stored
            WHERE stored.capture_id = selection.capture_id::UUID
        )
        RETURNING capture_id
    """,
            [rows],
        ).fetchall()
    }


def publish_availability(
    con: duckdb.DuckDBPyConnection,
    available_at: datetime,
    *,
    capture_ids: list[str],
) -> int:
    """Stamp captures from the just-committed batch, with a known local availability."""
    if available_at.utcoffset() is None:
        raise ValueError("La disponibilidad debe incluir zona horaria.")
    return len(
        con.execute(
            """
        INSERT INTO odds_capture_availability
        SELECT capture_id, ?::TIMESTAMPTZ
        FROM odds_observations
        ANTI JOIN odds_capture_availability USING (capture_id)
        WHERE capture_id IN (SELECT unnest(?::UUID[]))
        GROUP BY capture_id
        HAVING ?::TIMESTAMPTZ >= max(observed_at)
        RETURNING capture_id
    """,
            [available_at, capture_ids, available_at],
        ).fetchall()
    )


def latest_observation(
    con: duckdb.DuckDBPyConnection,
    *,
    event_id: str,
    bookmaker: str,
    market: str,
    side: str,
    cutoff: datetime,
    nba_player_id: int | None = None,
    provider_player_id: str | None = None,
    player_name: str | None = None,
    line: float | None = None,
) -> dict[str, Any] | None:
    """Look up one side at an inclusive cutoff. Unidentified or conflicting names fail closed.

    Price CLV must specify the exact `line` to avoid comparing different thresholds.
    A prediction can reference the returned `(capture_id, selection_ordinal)`.
    """
    if cutoff.utcoffset() is None:
        raise ValueError("El cutoff debe incluir zona horaria.")
    identities = {
        "nba_player_id": nba_player_id,
        "provider_player_id": provider_player_id,
        "player_name": player_name,
    }
    selected = [(column, value) for column, value in identities.items() if value is not None]
    if len(selected) != 1:
        raise ValueError("Indicá una sola identidad del jugador.")
    column, identity = selected[0]
    cursor = con.execute(
        f"""
        WITH visible AS (
            SELECT * FROM odds_observations JOIN odds_capture_availability USING (capture_id)
            WHERE provider = 'the_odds_api' AND event_id = ?
              AND available_at >= observed_at AND available_at <= ?
        ), matching AS (
            SELECT * FROM visible WHERE {column} = ?
        ), identity_evidence AS (
            SELECT count(DISTINCT provider_player_id) AS provider_ids,
                   count(DISTINCT nba_player_id) AS nba_ids,
                   bool_or(identity_status = 'ambiguous_name') AS ambiguous
            FROM visible
            WHERE player_name_norm IN (SELECT player_name_norm FROM matching)
               OR nba_player_id IN (SELECT nba_player_id FROM matching)
               OR provider_player_id IN (SELECT provider_player_id FROM matching)
        )
        SELECT matching.* FROM matching, identity_evidence
        WHERE bookmaker = ? AND market = ? AND side = ?
          AND (?::DOUBLE IS NULL OR line = ?)
          AND (? OR (
              (matching.nba_player_id IS NOT NULL OR matching.provider_player_id IS NOT NULL)
              AND NOT coalesce(ambiguous, false) AND nba_ids <= 1 AND provider_ids <= 1
              AND (provider_ids = 0 OR matching.provider_player_id IS NOT NULL)
          ))
        ORDER BY available_at DESC, observed_at DESC, capture_id ASC, selection_ordinal ASC
        LIMIT 1
    """,
        [
            event_id,
            cutoff,
            identity,
            bookmaker.lower(),
            market,
            side.upper(),
            line,
            line,
            column == "provider_player_id",
        ],
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return {
        field[0]: value.astimezone(UTC) if isinstance(value, datetime) else value
        for field, value in zip(cursor.description, row, strict=True)
    }


def recover_observations(
    candidate: duckdb.DuckDBPyConnection,
    local_db: Path,
    repo: str,
) -> int:
    """Merge committed rows and existing availability markers without dating interrupted captures."""
    escaped_path = str(local_db).replace("'", "''")
    candidate.execute(f"ATTACH '{escaped_path}' AS local_history (READ_ONLY)")
    try:
        if not candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_history' AND table_schema = 'main'
              AND table_name = 'odds_observations'
        """).fetchone():
            return 0
        candidate.execute(
            """
            CREATE TEMP TABLE missing_observations AS
                SELECT * FROM local_history.main.odds_observations WHERE storage_repo = ?
                EXCEPT SELECT * FROM odds_observations
        """,
            [repo],
        )
        count = candidate.execute("SELECT count(*) FROM missing_observations").fetchone()[0]
        if count:
            if candidate.execute("""
                SELECT 1 FROM missing_observations
                SEMI JOIN odds_observations USING (capture_id)
                LIMIT 1
            """).fetchone():
                raise duckdb.ConstraintException(
                    "El historial local difiere de una captura remota."
                )
            candidate.execute("INSERT INTO odds_observations SELECT * FROM missing_observations")
        recovered_markers = candidate.execute(
            """
            INSERT INTO odds_capture_availability
            SELECT marker.capture_id, marker.available_at
            FROM local_history.main.odds_capture_availability AS marker
            WHERE EXISTS (
                SELECT 1 FROM local_history.main.odds_observations AS scoped
                WHERE scoped.capture_id = marker.capture_id AND scoped.storage_repo = ?
            )
            EXCEPT SELECT * FROM odds_capture_availability
            RETURNING capture_id
        """,
            [repo],
        ).fetchall()
        return count + len(recovered_markers)
    finally:
        candidate.execute("DETACH local_history")
