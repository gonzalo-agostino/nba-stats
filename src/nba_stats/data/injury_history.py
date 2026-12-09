"""Append-only Point-in-Time history of NBA injury reports.

The local availability marker (`injury_capture_availability`) establishes eligibility
for historical queries (`observed_at <= available_at <= cutoff`).
Remote durability requires confirmation of the DuckDB snapshot and manifest.
Losing the container and its local file before remote confirmation can lose observations.

Absence semantics:
- A player missing from an injury report payload is NEVER inferred as `AVAILABLE`.
- Empty, partial, complete, and provider error/timeout captures are explicitly distinguished.
"""

from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb

DEFAULT_INJURY_PROVIDER = "espn_injuries"

# Map ESPN team abbreviations to NBA stats standard abbreviations where they differ
ESPN_TO_NBA_ABBR: dict[str, str] = {
    "GS": "GSW",
    "NO": "NOP",
    "NY": "NYK",
    "SA": "SAS",
    "UTAH": "UTA",
    "WSH": "WAS",
}

ESPN_TEAM_DISPLAY_NAME_TO_NBA_ABBR: dict[str, str] = {
    "atlanta hawks": "ATL",
    "boston celtics": "BOS",
    "brooklyn nets": "BKN",
    "charlotte hornets": "CHA",
    "chicago bulls": "CHI",
    "cleveland cavaliers": "CLE",
    "dallas mavericks": "DAL",
    "denver nuggets": "DEN",
    "detroit pistons": "DET",
    "golden state warriors": "GSW",
    "houston rockets": "HOU",
    "indiana pacers": "IND",
    "la clippers": "LAC",
    "los angeles clippers": "LAC",
    "la lakers": "LAL",
    "los angeles lakers": "LAL",
    "memphis grizzlies": "MEM",
    "miami heat": "MIA",
    "milwaukee bucks": "MIL",
    "minnesota timberwolves": "MIN",
    "new orleans pelicans": "NOP",
    "new york knicks": "NYK",
    "oklahoma city thunder": "OKC",
    "orlando magic": "ORL",
    "philadelphia 76ers": "PHI",
    "phoenix suns": "PHX",
    "portland trail blazers": "POR",
    "sacramento kings": "SAC",
    "san antonio spurs": "SAS",
    "toronto raptors": "TOR",
    "utah jazz": "UTA",
    "washington wizards": "WAS",
}


def extract_espn_team_abbreviations(
    team_block: Mapping[str, Any],
    item: Mapping[str, Any] | None = None,
) -> tuple[str | None, str | None]:
    """Extract `(raw_team_abbreviation, nba_team_abbreviation)` from an ESPN injury block/item.

    Precedence (fail-closed; never fabricates `raw_team_abbreviation` when absent):
    1. `item["athlete"]["team"]["abbreviation"]`
    2. `team_block["team"]["abbreviation"]`
    3. `team_block["abbreviation"]`
    4. Normalized `displayName` across the same hierarchy -> `(None, nba_abbr)`
    5. `(None, None)` when unresolvable.
    """
    athlete = item.get("athlete") if item is not None else None
    ath_team = athlete.get("team") if isinstance(athlete, Mapping) else None
    item_team: Mapping[str, Any] = ath_team if isinstance(ath_team, Mapping) else {}
    raw_bt = team_block.get("team")
    block_team: Mapping[str, Any] = raw_bt if isinstance(raw_bt, Mapping) else {}

    for container in (item_team, block_team, team_block):
        cand_abbr = container.get("abbreviation")
        if cand_abbr is not None:
            raw_abbr = str(cand_abbr).strip().upper()
            if raw_abbr:
                return raw_abbr, ESPN_TO_NBA_ABBR.get(raw_abbr, raw_abbr)

    for container in (item_team, block_team, team_block):
        cand_name = container.get("displayName")
        if cand_name is not None:
            norm_name = " ".join(str(cand_name).strip().lower().split())
            mapped = ESPN_TEAM_DISPLAY_NAME_TO_NBA_ABBR.get(norm_name)
            if mapped is not None:
                return None, mapped

    return None, None

_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_FIRST_NAME_ALIASES: dict[str, str] = {
    "nic": "nicolas",
    "herb": "herbert",
    "cam": "cameron",
    "alex": "alexander",
    "moe": "moritz",
    "gg": "gregory",
    "nahshon": "bones",
    "svi": "sviatoslav",
}


def normalize_name(name: str) -> str:
    """Normalize player names across ESPN and NBA Stats (accents, punctuation, suffixes, aliases)."""
    nfkd = unicodedata.normalize("NFKD", name)
    cleaned = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = cleaned.lower().replace(".", "").replace("'", "").replace("’", "").replace("-", " ")
    tokens = [t for t in cleaned.split() if t]
    while len(tokens) > 2 and tokens[-1] in _NAME_SUFFIXES:
        tokens.pop()
    if tokens and tokens[0] in _FIRST_NAME_ALIASES:
        tokens[0] = _FIRST_NAME_ALIASES[tokens[0]]
    return " ".join(tokens)


def classify_injury_status(raw_status: str) -> str | None:
    """Normalize ESPN injury status into 'OUT', 'DTD', or None."""
    s = raw_status.strip().lower()
    if not s:
        return None
    if any(k in s for k in ("out", "suspended", "suspension", "doubtful")):
        return "OUT"
    if any(k in s for k in ("day-to-day", "questionable", "probable", "gtd")):
        return "DTD"
    return None


def create_injury_history(con: duckdb.DuckDBPyConnection) -> None:
    """Create append-only injury history tables (additive migration 004)."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS injury_captures (
            capture_id UUID PRIMARY KEY,
            storage_repo VARCHAR,
            provider VARCHAR NOT NULL,
            observed_at TIMESTAMPTZ NOT NULL,
            provider_updated_at TIMESTAMPTZ,
            completeness VARCHAR NOT NULL CHECK (
                completeness IN ('complete', 'partial', 'empty', 'provider_error', 'timeout')
            ),
            team_count INTEGER NOT NULL DEFAULT 0,
            observation_count INTEGER NOT NULL DEFAULT 0,
            malformed_entry_count INTEGER NOT NULL DEFAULT 0,
            error_message VARCHAR
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS injury_observations (
            capture_id UUID NOT NULL,
            observation_ordinal INTEGER NOT NULL,
            storage_repo VARCHAR,
            provider VARCHAR NOT NULL,
            provider_player_id VARCHAR,
            player_name VARCHAR,
            player_name_norm VARCHAR,
            nba_player_id BIGINT,
            identity_status VARCHAR NOT NULL,
            team_abbreviation VARCHAR,
            raw_team_abbreviation VARCHAR,
            status VARCHAR,
            raw_status VARCHAR NOT NULL,
            description VARCHAR,
            observed_at TIMESTAMPTZ NOT NULL,
            provider_updated_at TIMESTAMPTZ,
            PRIMARY KEY (capture_id, observation_ordinal)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS injury_capture_availability (
            capture_id UUID PRIMARY KEY,
            available_at TIMESTAMPTZ NOT NULL
        )
    """)


def _parse_provider_timestamp(value: Any) -> datetime | None:
    """Parse a timezone-aware ISO-8601 provider timestamp into UTC, or return None."""
    if value is None:
        return None
    text = str(value).strip()
    if not text:
        return None
    try:
        ts = datetime.fromisoformat(text)
    except ValueError:
        return None
    return ts.astimezone(UTC) if ts.utcoffset() is not None else None


def _require_aware_utc(ts: datetime, label: str) -> datetime:
    if ts.utcoffset() is None:
        raise ValueError(f"{label} debe incluir zona horaria.")
    return ts.astimezone(UTC)


def build_error_capture(
    *,
    capture_id: str,
    observed_at: datetime,
    storage_repo: str | None,
    timed_out: bool,
    error_message: str | None = None,
    provider: str = DEFAULT_INJURY_PROVIDER,
) -> dict[str, Any]:
    """Build a capture record representing a provider failure or timeout."""
    obs_utc = _require_aware_utc(observed_at, "La observación")
    return {
        "capture_id": capture_id,
        "storage_repo": storage_repo,
        "provider": provider,
        "observed_at": obs_utc,
        "provider_updated_at": None,
        "completeness": "timeout" if timed_out else "provider_error",
        "team_count": 0,
        "observation_count": 0,
        "malformed_entry_count": 0,
        "error_message": (error_message or "").strip()[:240] or None,
    }


def parse_injury_capture(
    payload: Any,
    *,
    capture_id: str,
    observed_at: datetime,
    storage_repo: str | None,
    provider: str = DEFAULT_INJURY_PROVIDER,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Parse an ESPN injuries payload into a capture metadata row and canonical observations.

    Preserves uncertainty:
    - Never fabricates `AVAILABLE` statuses for absent players.
    - Never invents missing provider timestamps or descriptions.
    - Distinguishes complete, partial, empty, and provider_error captures.
    - Assigns deterministic `observation_ordinal` invariant to payload ordering.
    """
    obs_utc = _require_aware_utc(observed_at, "La observación")

    if not isinstance(payload, dict):
        return (
            build_error_capture(
                capture_id=capture_id,
                observed_at=obs_utc,
                storage_repo=storage_repo,
                timed_out=False,
                error_message="invalid_payload_not_dict",
                provider=provider,
            ),
            [],
        )

    top_updated_at = _parse_provider_timestamp(
        payload.get("timestamp") or payload.get("lastUpdated") or payload.get("date")
    )
    raw_teams = payload.get("injuries")
    if not isinstance(raw_teams, list):
        capture = build_error_capture(
            capture_id=capture_id,
            observed_at=obs_utc,
            storage_repo=storage_repo,
            timed_out=False,
            error_message="missing_or_invalid_injuries_list",
            provider=provider,
        )
        capture["provider_updated_at"] = top_updated_at
        return capture, []

    rows: list[dict[str, Any]] = []
    team_count = 0
    malformed_entry_count = 0

    for team_block in raw_teams:
        if not isinstance(team_block, dict):
            malformed_entry_count += 1
            continue
        team_count += 1
        team_info = team_block.get("team")
        if team_info is not None and not isinstance(team_info, dict):
            malformed_entry_count += 1

        team_items = team_block.get("injuries")
        if team_items is None:
            team_items = []
        elif not isinstance(team_items, list):
            malformed_entry_count += 1
            continue

        for item in team_items:
            if not isinstance(item, dict):
                malformed_entry_count += 1
                continue
            athlete = item.get("athlete")
            if athlete is not None and not isinstance(athlete, dict):
                malformed_entry_count += 1
                athlete = {}
            athlete = athlete or {}
            athlete_team = athlete.get("team")
            if athlete_team is not None and not isinstance(athlete_team, dict):
                malformed_entry_count += 1

            raw_abbr, nba_abbr = extract_espn_team_abbreviations(team_block, item)

            full_name = str(athlete.get("displayName") or "").strip() or None
            raw_pid = athlete.get("id")
            provider_player_id = None if raw_pid is None else (str(raw_pid).strip() or None)
            raw_status = str(item.get("status") or "").strip()

            if (full_name is None and provider_player_id is None) or not raw_status:
                malformed_entry_count += 1
                continue

            status = classify_injury_status(raw_status)
            short_comment = str(item.get("shortComment") or "").strip() or None
            long_comment = str(item.get("longComment") or "").strip() or None
            description = short_comment or long_comment
            item_updated_at = _parse_provider_timestamp(
                item.get("date") or item.get("lastUpdated")
            )

            rows.append(
                {
                    "capture_id": capture_id,
                    "storage_repo": storage_repo,
                    "provider": provider,
                    "provider_player_id": provider_player_id,
                    "player_name": full_name,
                    "player_name_norm": normalize_name(full_name) if full_name else None,
                    "nba_player_id": None,
                    "identity_status": "provider_id_only" if provider_player_id else "name_only",
                    "team_abbreviation": nba_abbr,
                    "raw_team_abbreviation": raw_abbr,
                    "status": status,
                    "raw_status": raw_status,
                    "description": description,
                    "observed_at": obs_utc,
                    "provider_updated_at": item_updated_at,
                }
            )

    # Canonical ordering guarantees identical ordinals on reordered replay of the same capture.
    rows.sort(key=lambda row: json.dumps(row, sort_keys=True, default=str))
    for ordinal, row in enumerate(rows, 1):
        row["observation_ordinal"] = ordinal

    if malformed_entry_count > 0 or bool(payload.get("partial")):
        completeness = "partial"
    elif not rows:
        completeness = "empty"
    else:
        completeness = "complete"

    capture = {
        "capture_id": capture_id,
        "storage_repo": storage_repo,
        "provider": provider,
        "observed_at": obs_utc,
        "provider_updated_at": top_updated_at,
        "completeness": completeness,
        "team_count": team_count,
        "observation_count": len(rows),
        "malformed_entry_count": malformed_entry_count,
        "error_message": None,
    }
    return capture, rows


def resolve_injury_players(
    con: duckdb.DuckDBPyConnection,
    observations: list[dict[str, Any]],
) -> None:
    """Resolve player catalog identities conservatively without guessing ambiguous matches."""
    if not observations:
        return
    players_by_name: dict[str, list[tuple[int, str]]] = {}
    has_players = con.execute(
        """
        SELECT 1 FROM information_schema.tables
        WHERE table_schema = 'main' AND table_name = 'players'
        """
    ).fetchone()
    if has_players:
        for player_id, name in con.execute("SELECT player_id, full_name FROM players").fetchall():
            if name:
                players_by_name.setdefault(normalize_name(str(name)), []).append(
                    (int(player_id), str(name))
                )

    for obs in observations:
        name = obs.get("player_name")
        normalized = normalize_name(name) if name else None
        matches = players_by_name.get(normalized, []) if normalized else []
        obs["player_name_norm"] = normalized
        obs["nba_player_id"] = None
        if len(matches) == 1 and name is not None and name.casefold() == matches[0][1].strip().casefold():
            obs["nba_player_id"] = matches[0][0]
            obs["identity_status"] = "matched_catalog_name"
        elif len(matches) > 1:
            obs["identity_status"] = "ambiguous_name"
        elif obs.get("provider_player_id") is not None:
            obs["identity_status"] = "provider_id_only"
        else:
            obs["identity_status"] = "name_only"


def append_injury_capture(
    con: duckdb.DuckDBPyConnection,
    capture: dict[str, Any],
    observations: list[dict[str, Any]],
) -> bool:
    """Append a capture and its observations once inside the caller's transaction.

    Returns True if the capture was newly inserted, False if already present (idempotent).
    """
    inserted = con.execute(
        """
        INSERT INTO injury_captures BY NAME
        SELECT captured.*
        FROM unnest(?) AS batch(captured)
        WHERE NOT EXISTS (
            SELECT 1 FROM injury_captures AS stored
            WHERE stored.capture_id = captured.capture_id::UUID
        )
        RETURNING capture_id
        """,
        [[capture]],
    ).fetchall()
    if not inserted:
        return False
    if observations:
        con.execute(
            """
            INSERT INTO injury_observations BY NAME
            SELECT obs.*
            FROM unnest(?) AS batch(obs)
            WHERE NOT EXISTS (
                SELECT 1 FROM injury_observations AS stored
                WHERE stored.capture_id = obs.capture_id::UUID
            )
            """,
            [observations],
        )
    return True


def publish_injury_availability(
    con: duckdb.DuckDBPyConnection,
    available_at: datetime,
    *,
    capture_ids: list[str],
) -> int:
    """Stamp locally committed captures with a confirmed UTC availability timestamp."""
    avail_utc = _require_aware_utc(available_at, "La disponibilidad")
    if not capture_ids:
        return 0
    return len(
        con.execute(
            """
            INSERT INTO injury_capture_availability
            SELECT capture_id, ?::TIMESTAMPTZ
            FROM injury_captures
            ANTI JOIN injury_capture_availability USING (capture_id)
            WHERE capture_id IN (SELECT unnest(?::UUID[]))
              AND ?::TIMESTAMPTZ >= observed_at
            RETURNING capture_id
            """,
            [avail_utc, capture_ids, avail_utc],
        ).fetchall()
    )


def _row_to_utc_dict(
    description: Any,
    row: tuple[Any, ...],
) -> dict[str, Any]:
    return {
        field[0]: value.astimezone(UTC) if isinstance(value, datetime) else value
        for field, value in zip(description, row, strict=True)
    }


def latest_injury_capture(
    con: duckdb.DuckDBPyConnection,
    *,
    cutoff: datetime,
    provider: str = DEFAULT_INJURY_PROVIDER,
    include_errors: bool = True,
) -> dict[str, Any] | None:
    """Return the latest confirmed injury capture with observed_at <= available_at <= cutoff."""
    cutoff_utc = _require_aware_utc(cutoff, "El cutoff")
    error_filter = "" if include_errors else "AND completeness IN ('complete', 'partial', 'empty')"
    cursor = con.execute(
        f"""
        SELECT
            c.capture_id,
            c.storage_repo,
            c.provider,
            c.observed_at,
            a.available_at,
            c.provider_updated_at,
            c.completeness,
            c.team_count,
            c.observation_count,
            c.malformed_entry_count,
            c.error_message
        FROM injury_captures AS c
        JOIN injury_capture_availability AS a USING (capture_id)
        WHERE c.provider = ?
          AND a.available_at >= c.observed_at
          AND a.available_at <= ?
          {error_filter}
        ORDER BY a.available_at DESC, c.observed_at DESC, c.capture_id ASC
        LIMIT 1
        """,
        [provider, cutoff_utc],
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return _row_to_utc_dict(cursor.description, row)


def latest_injury_observation(
    con: duckdb.DuckDBPyConnection,
    *,
    cutoff: datetime,
    provider: str = DEFAULT_INJURY_PROVIDER,
    nba_player_id: int | None = None,
    provider_player_id: str | None = None,
    player_name: str | None = None,
    team_abbreviation: str | None = None,
) -> dict[str, Any] | None:
    """Look up the latest reported injury observation for a player at an inclusive UTC cutoff.

    Fails closed when identity is unresolved, ambiguous, or conflicting across captures.
    """
    cutoff_utc = _require_aware_utc(cutoff, "El cutoff")
    identities = {
        "nba_player_id": nba_player_id,
        "provider_player_id": provider_player_id,
        "player_name": player_name,
    }
    selected = [(col, val) for col, val in identities.items() if val is not None]
    if len(selected) != 1:
        raise ValueError("Indicá una sola identidad del jugador.")
    column, identity = selected[0]
    team_filter = team_abbreviation.strip().upper() if team_abbreviation else None

    cursor = con.execute(
        f"""
        WITH visible AS (
            SELECT
                o.capture_id,
                o.observation_ordinal,
                o.storage_repo,
                o.provider,
                o.provider_player_id,
                o.player_name,
                o.player_name_norm,
                o.nba_player_id,
                o.identity_status,
                o.team_abbreviation,
                o.raw_team_abbreviation,
                o.status,
                o.raw_status,
                o.description,
                o.observed_at,
                a.available_at,
                o.provider_updated_at,
                c.completeness AS capture_completeness
            FROM injury_observations AS o
            JOIN injury_captures AS c USING (capture_id)
            JOIN injury_capture_availability AS a USING (capture_id)
            WHERE o.provider = ?
              AND a.available_at >= o.observed_at
              AND a.available_at <= ?
        ), matching AS (
            SELECT * FROM visible
            WHERE {column} = ?
              AND (?::VARCHAR IS NULL OR team_abbreviation = ?)
        ), identity_evidence AS (
            SELECT
                count(DISTINCT provider_player_id) AS provider_ids,
                count(DISTINCT nba_player_id) AS nba_ids,
                bool_or(identity_status = 'ambiguous_name') AS ambiguous
            FROM visible
            WHERE player_name_norm IN (SELECT player_name_norm FROM matching)
               OR nba_player_id IN (SELECT nba_player_id FROM matching)
               OR provider_player_id IN (SELECT provider_player_id FROM matching)
        )
        SELECT matching.*
        FROM matching, identity_evidence
        WHERE (
            ?
            OR (
                (matching.nba_player_id IS NOT NULL OR matching.provider_player_id IS NOT NULL)
                AND NOT coalesce(ambiguous, false)
                AND nba_ids <= 1
                AND provider_ids <= 1
                AND (provider_ids = 0 OR matching.provider_player_id IS NOT NULL)
            )
        )
        ORDER BY available_at DESC, observed_at DESC, capture_id ASC, observation_ordinal ASC
        LIMIT 1
        """,
        [
            provider,
            cutoff_utc,
            identity,
            team_filter,
            team_filter,
            column == "provider_player_id",
        ],
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return _row_to_utc_dict(cursor.description, row)


def get_injury_context_as_of(
    con: duckdb.DuckDBPyConnection,
    *,
    cutoff: datetime,
    provider: str = DEFAULT_INJURY_PROVIDER,
    team_abbreviation: str | None = None,
) -> dict[str, Any]:
    """Return the stable Point-in-Time injury context snapshot for downstream consumers (e.g. Prediction History).

    Never treats absence from the report as confirmed `AVAILABLE`.
    """
    cutoff_utc = _require_aware_utc(cutoff, "El cutoff")
    team_filter = team_abbreviation.strip().upper() if team_abbreviation else None
    capture = latest_injury_capture(con, cutoff=cutoff_utc, provider=provider, include_errors=True)
    if capture is None:
        return {
            "cutoff": cutoff_utc,
            "provider": provider,
            "context_status": "unknown",
            "capture_id": None,
            "observed_at": None,
            "available_at": None,
            "provider_updated_at": None,
            "completeness": None,
            "absence_semantics": "unknown_not_available",
            "observations": [],
        }

    cursor = con.execute(
        """
        SELECT
            capture_id,
            observation_ordinal,
            provider,
            provider_player_id,
            player_name,
            player_name_norm,
            nba_player_id,
            identity_status,
            team_abbreviation,
            raw_team_abbreviation,
            status,
            raw_status,
            description,
            observed_at,
            provider_updated_at
        FROM injury_observations
        WHERE capture_id = ?::UUID
          AND (?::VARCHAR IS NULL OR team_abbreviation = ?)
        ORDER BY observation_ordinal ASC
        """,
        [str(capture["capture_id"]), team_filter, team_filter],
    )
    observations = [
        _row_to_utc_dict(cursor.description, row) for row in cursor.fetchall()
    ]
    completeness = str(capture["completeness"])
    status_map = {
        "complete": "available",
        "partial": "partial",
        "empty": "empty_report",
        "provider_error": "provider_unavailable",
        "timeout": "provider_unavailable",
    }
    return {
        "cutoff": cutoff_utc,
        "provider": provider,
        "context_status": status_map.get(completeness, "unknown"),
        "capture_id": capture["capture_id"],
        "observed_at": capture["observed_at"],
        "available_at": capture["available_at"],
        "provider_updated_at": capture["provider_updated_at"],
        "completeness": completeness,
        "absence_semantics": "unknown_not_available",
        "observations": observations,
    }


def get_player_injury_status_as_of(
    con: duckdb.DuckDBPyConnection,
    *,
    cutoff: datetime,
    provider: str = DEFAULT_INJURY_PROVIDER,
    nba_player_id: int | None = None,
    provider_player_id: str | None = None,
    player_name: str | None = None,
    team_abbreviation: str | None = None,
) -> dict[str, Any]:
    """Return a player's Point-in-Time injury status without conflating absence with AVAILABLE."""
    cutoff_utc = _require_aware_utc(cutoff, "El cutoff")
    capture = latest_injury_capture(con, cutoff=cutoff_utc, provider=provider, include_errors=True)
    obs = latest_injury_observation(
        con,
        cutoff=cutoff_utc,
        provider=provider,
        nba_player_id=nba_player_id,
        provider_player_id=provider_player_id,
        player_name=player_name,
        team_abbreviation=team_abbreviation,
    )
    if capture is None:
        return {
            "cutoff": cutoff_utc,
            "availability_state": "unknown",
            "confirmed_available": False,
            "in_latest_capture": False,
            "latest_capture": None,
            "latest_observation": None,
        }
    completeness = str(capture["completeness"])
    if completeness in {"provider_error", "timeout"}:
        return {
            "cutoff": cutoff_utc,
            "availability_state": "unknown_provider_error",
            "confirmed_available": False,
            "in_latest_capture": False,
            "latest_capture": capture,
            "latest_observation": obs,
        }
    if obs is not None and str(obs["capture_id"]) == str(capture["capture_id"]):
        return {
            "cutoff": cutoff_utc,
            "availability_state": "reported",
            "confirmed_available": False,
            "in_latest_capture": True,
            "latest_capture": capture,
            "latest_observation": obs,
        }
    return {
        "cutoff": cutoff_utc,
        "availability_state": "absent_from_latest_capture",
        "confirmed_available": False,
        "in_latest_capture": False,
        "latest_capture": capture,
        "latest_observation": obs,
    }


def recover_injury_history(
    candidate: duckdb.DuckDBPyConnection,
    local_db: Path,
    repo: str,
) -> int:
    """Merge locally committed injury captures, observations, and availability markers without inventing timestamps."""
    escaped_path = str(local_db).replace("'", "''")
    candidate.execute(f"ATTACH '{escaped_path}' AS local_injury_history (READ_ONLY)")
    try:
        if not candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_injury_history' AND table_schema = 'main'
              AND table_name = 'injury_captures'
        """).fetchone():
            return 0

        candidate.execute(
            """
            CREATE TEMP TABLE missing_injury_captures AS
                SELECT * FROM local_injury_history.main.injury_captures WHERE storage_repo = ?
                EXCEPT SELECT * FROM injury_captures
            """,
            [repo],
        )
        capture_count = int(
            candidate.execute("SELECT count(*) FROM missing_injury_captures").fetchone()[0]
        )
        if capture_count:
            if candidate.execute("""
                SELECT 1 FROM missing_injury_captures
                SEMI JOIN injury_captures USING (capture_id)
                LIMIT 1
            """).fetchone():
                raise duckdb.ConstraintException(
                    "El historial local de lesiones difiere de una captura remota."
                )
            candidate.execute(
                "INSERT INTO injury_captures SELECT * FROM missing_injury_captures"
            )

        obs_count = 0
        if candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_injury_history' AND table_schema = 'main'
              AND table_name = 'injury_observations'
        """).fetchone():
            candidate.execute(
                """
                CREATE TEMP TABLE missing_injury_observations AS
                    SELECT * FROM local_injury_history.main.injury_observations WHERE storage_repo = ?
                    EXCEPT SELECT * FROM injury_observations
                """,
                [repo],
            )
            obs_count = int(
                candidate.execute("SELECT count(*) FROM missing_injury_observations").fetchone()[0]
            )
            if obs_count:
                if candidate.execute("""
                    SELECT 1 FROM missing_injury_observations
                    SEMI JOIN injury_observations USING (capture_id)
                    LIMIT 1
                """).fetchone():
                    raise duckdb.ConstraintException(
                        "Las observaciones locales de lesiones difieren de una captura remota."
                    )
                candidate.execute(
                    "INSERT INTO injury_observations SELECT * FROM missing_injury_observations"
                )

        recovered_markers = 0
        if candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_injury_history' AND table_schema = 'main'
              AND table_name = 'injury_capture_availability'
        """).fetchone():
            recovered_markers = len(
                candidate.execute(
                    """
                    INSERT INTO injury_capture_availability
                    SELECT marker.capture_id, marker.available_at
                    FROM local_injury_history.main.injury_capture_availability AS marker
                    WHERE EXISTS (
                        SELECT 1 FROM local_injury_history.main.injury_captures AS scoped
                        WHERE scoped.capture_id = marker.capture_id AND scoped.storage_repo = ?
                    )
                    EXCEPT SELECT * FROM injury_capture_availability
                    RETURNING capture_id
                    """,
                    [repo],
                ).fetchall()
            )

        return capture_count + obs_count + recovered_markers
    finally:
        candidate.execute("DROP TABLE IF EXISTS missing_injury_captures")
        candidate.execute("DROP TABLE IF EXISTS missing_injury_observations")
        candidate.execute("DETACH local_injury_history")
