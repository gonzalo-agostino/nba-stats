"""Append-only Point-in-Time history of NBA Stats predictions and market bindings (Fase 0.6c).

Separates two distinct lifecycle moments:
1. Inference (`prediction_runs` + `prediction_snapshots` + `prediction_run_availability`):
   Records the exact model artifact hash, feature version, real features delivered to
   LightGBM, intermediates, and the exact injury context used at execution time.
2. Market binding (`prediction_market_bindings`):
   Optionally links a prediction to a concrete market selection (`odds_capture_id`,
   `odds_selection_ordinal`) when and only when odds were actually consumed, without
   ever fabricating references for cached, legacy, or estimated prices.

Durability note:
- `prediction_run_availability` establishes local eligibility for Point-in-Time queries
  (`generated_at <= available_at <= cutoff`).
- Remote durability requires confirmation of the DuckDB snapshot and manifest by
  `StorageManager`. Losing the container and its local file before remote confirmation
  can lose pending prediction snapshots.
- Recovery merges locally committed rows and existing availability markers without ever
  inventing retrospective `available_at` timestamps.
"""

from __future__ import annotations

import hashlib
import json
import math
import uuid
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb

from nba_stats.data.injury_history import normalize_name

_BINDING_NAMESPACE = uuid.UUID("a4b8d1f2-7c39-4d2e-9a1b-5f8e2c7d1a09")

STAT_TO_ODDS_MARKET: dict[str, str] = {
    "pts": "player_points",
    "reb": "player_rebounds",
    "ast": "player_assists",
    "pra": "player_points_rebounds_assists",
    "pr": "player_points_rebounds",
    "pa": "player_points_assists",
    "ra": "player_rebounds_assists",
    "fg3m": "player_threes",
    "stl": "player_steals",
    "blk": "player_blocks",
    "tov": "player_turnovers",
}


def create_prediction_history(con: duckdb.DuckDBPyConnection) -> None:
    """Create append-only prediction history tables (additive migration 005)."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS prediction_runs (
            run_id UUID PRIMARY KEY,
            storage_repo VARCHAR,
            source VARCHAR NOT NULL,
            game_id VARCHAR,
            game_date DATE,
            team_id BIGINT,
            opponent_team_id BIGINT,
            prediction_cutoff TIMESTAMPTZ NOT NULL,
            generated_at TIMESTAMPTZ NOT NULL,
            model_version VARCHAR NOT NULL,
            model_artifact_sha256 VARCHAR NOT NULL,
            feature_version VARCHAR NOT NULL,
            config_json VARCHAR NOT NULL,
            injury_capture_id UUID,
            injury_provenance_status VARCHAR NOT NULL CHECK (
                injury_provenance_status IN (
                    'verified_capture',
                    'stale_if_error',
                    'partial_capture',
                    'persistence_failed',
                    'missing_reference',
                    'not_applicable'
                )
            ),
            injury_context_json VARCHAR,
            completeness VARCHAR NOT NULL CHECK (completeness IN ('complete', 'partial')),
            missing_reasons_json VARCHAR
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS prediction_snapshots (
            prediction_id UUID PRIMARY KEY,
            run_id UUID NOT NULL,
            snapshot_ordinal INTEGER NOT NULL,
            storage_repo VARCHAR,
            game_id VARCHAR,
            nba_player_id BIGINT NOT NULL,
            player_name VARCHAR NOT NULL,
            team_abbreviation VARCHAR,
            opponent_abbreviation VARCHAR,
            stat VARCHAR NOT NULL,
            projected_value DOUBLE NOT NULL,
            projected_minutes DOUBLE NOT NULL,
            intermediate_json VARCHAR,
            prediction_cutoff TIMESTAMPTZ NOT NULL,
            generated_at TIMESTAMPTZ NOT NULL,
            model_version VARCHAR NOT NULL,
            model_artifact_sha256 VARCHAR NOT NULL,
            feature_version VARCHAR NOT NULL,
            features_json VARCHAR NOT NULL,
            injury_capture_id UUID,
            injury_observation_ordinal INTEGER,
            injury_provenance_status VARCHAR NOT NULL,
            completeness VARCHAR NOT NULL CHECK (completeness IN ('complete', 'partial')),
            missing_reasons_json VARCHAR,
            UNIQUE (run_id, snapshot_ordinal)
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS prediction_market_bindings (
            binding_id UUID PRIMARY KEY,
            prediction_id UUID NOT NULL,
            run_id UUID NOT NULL,
            storage_repo VARCHAR,
            binding_source VARCHAR NOT NULL,
            bound_at TIMESTAMPTZ NOT NULL,
            binding_cutoff TIMESTAMPTZ NOT NULL,
            odds_capture_id UUID,
            odds_selection_ordinal INTEGER,
            odds_provenance_status VARCHAR NOT NULL CHECK (
                odds_provenance_status IN (
                    'verified_observation',
                    'cached_without_capture',
                    'legacy_line',
                    'estimated_price',
                    'missing_reference'
                )
            ),
            event_id VARCHAR,
            bookmaker VARCHAR,
            market VARCHAR,
            side VARCHAR CHECK (side IS NULL OR side IN ('OVER', 'UNDER')),
            line DOUBLE,
            decimal_price DOUBLE,
            edge DOUBLE,
            missing_reasons_json VARCHAR
        )
    """)
    con.execute("""
        CREATE TABLE IF NOT EXISTS prediction_run_availability (
            run_id UUID PRIMARY KEY,
            available_at TIMESTAMPTZ NOT NULL
        )
    """)


def create_odds_line_provenance(con: duckdb.DuckDBPyConnection) -> None:
    """Create companion provenance table mapping projected prop_lines sides to exact odds observations (DATA-04)."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS prop_line_provenance (
            game_date DATE NOT NULL,
            event_id VARCHAR NOT NULL,
            bookmaker VARCHAR NOT NULL,
            player_name_norm VARCHAR NOT NULL,
            stat VARCHAR NOT NULL,
            line DOUBLE NOT NULL,
            over_odds DOUBLE,
            over_capture_id UUID,
            over_selection_ordinal INTEGER,
            under_odds DOUBLE,
            under_capture_id UUID,
            under_selection_ordinal INTEGER,
            PRIMARY KEY (game_date, event_id, bookmaker, player_name_norm, stat)
        )
    """)


def _require_aware_utc(ts: datetime, label: str) -> datetime:
    if ts.utcoffset() is None:
        raise ValueError(f"{label} debe incluir zona horaria.")
    return ts.astimezone(UTC)


def _canonical_json(obj: Any) -> str:
    def _clean(val: Any) -> Any:
        if isinstance(val, float):
            if not math.isfinite(val):
                return None
            return val
        if isinstance(val, datetime):
            return val.astimezone(UTC).isoformat() if val.utcoffset() is not None else val.isoformat()
        if isinstance(val, date):
            return val.isoformat()
        if isinstance(val, dict):
            return {str(k): _clean(v) for k, v in sorted(val.items(), key=lambda kv: str(kv[0]))}
        if isinstance(val, (list, tuple)):
            return [_clean(v) for v in val]
        return val

    return json.dumps(_clean(obj), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def compute_artifact_sha256(paths: list[Path]) -> str:
    """Compute a deterministic content SHA-256 across all loaded model artifact files."""
    digest = hashlib.sha256()
    for path in sorted((Path(p) for p in paths), key=lambda p: p.name):
        if not path.exists():
            continue
        digest.update(path.name.encode("utf-8"))
        digest.update(b"\x00")
        with path.open("rb") as fh:
            while True:
                chunk = fh.read(1024 * 1024)
                if not chunk:
                    break
                digest.update(chunk)
        digest.update(b"\x00")
    return digest.hexdigest()


def compute_feature_version(
    stage1_features: list[str],
    stage2_features: list[str],
    stage2_targets: list[str],
    residual_anchors: dict[str, str],
) -> str:
    """Compute a deterministic fingerprint of the exact feature schema used at inference."""
    payload = _canonical_json(
        {
            "stage1_features": list(stage1_features),
            "stage2_features": list(stage2_features),
            "stage2_targets": sorted(stage2_targets),
            "residual_anchors": dict(residual_anchors),
        }
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def deterministic_prediction_id(run_id: str, snapshot_ordinal: int) -> str:
    """Deterministic UUID for a (run_id, snapshot_ordinal) pair so replays are idempotent."""
    return str(uuid.uuid5(uuid.UUID(str(run_id)), f"snapshot:{snapshot_ordinal}"))


def deterministic_binding_id(
    *,
    prediction_id: str,
    binding_source: str,
    event_id: str | None,
    bookmaker: str | None,
    market: str | None,
    side: str | None,
    line: float | None,
    odds_capture_id: str | None,
    odds_selection_ordinal: int | None,
) -> str:
    """Deterministic UUID for a market binding so screen refreshes and retries do not duplicate."""
    key = "|".join(
        [
            str(prediction_id),
            str(binding_source),
            str(event_id or ""),
            str(bookmaker or "").lower(),
            str(market or ""),
            str(side or "").upper(),
            "" if line is None else f"{float(line):.4f}",
            str(odds_capture_id or ""),
            "" if odds_selection_ordinal is None else str(int(odds_selection_ordinal)),
        ]
    )
    return str(uuid.uuid5(_BINDING_NAMESPACE, key))


def validate_injury_context_for_run(
    con: duckdb.DuckDBPyConnection | None,
    *,
    injury_context: dict[str, Any] | None,
    prediction_cutoff: datetime,
) -> dict[str, Any]:
    """Inspect the exact injury context actually used during execution and validate its historical ref.

    NEVER retrospectively queries "latest capture" to assign a different capture to this run.
    """
    cutoff_utc = _require_aware_utc(prediction_cutoff, "El prediction_cutoff")
    if injury_context is None:
        return {
            "injury_capture_id": None,
            "injury_provenance_status": "not_applicable",
            "observation_ordinals_by_name": {},
            "missing_reasons": [],
            "context_summary": None,
        }

    missing_reasons: list[str] = []
    freshness = str(injury_context.get("freshness") or "")
    stale = bool(injury_context.get("stale", False))
    fallback = bool(injury_context.get("fallback", False))
    fingerprint = injury_context.get("fingerprint")
    provenance = injury_context.get("history_provenance")
    by_name = injury_context.get("by_name") or {}

    summary: dict[str, Any] = {
        "fingerprint": fingerprint,
        "freshness": freshness or None,
        "stale": stale,
        "fallback": fallback,
        "source": injury_context.get("source"),
        "updated_at": injury_context.get("updated_at"),
        "effective_out_players": sorted(
            str(rec.get("player_name") or name)
            for name, rec in by_name.items()
            if isinstance(rec, dict) and rec.get("status") == "OUT"
        ),
        "effective_dtd_players": sorted(
            str(rec.get("player_name") or name)
            for name, rec in by_name.items()
            if isinstance(rec, dict) and rec.get("status") == "DTD"
        ),
    }

    if not isinstance(provenance, dict):
        missing_reasons.append("injury_reference_missing")
        return {
            "injury_capture_id": None,
            "injury_provenance_status": "missing_reference",
            "observation_ordinals_by_name": {},
            "missing_reasons": missing_reasons,
            "context_summary": summary,
        }

    raw_capture_id = provenance.get("capture_id")
    persisted = bool(provenance.get("persisted", False))
    avail_confirmed = bool(provenance.get("availability_confirmed", False))
    completeness = provenance.get("completeness")
    persistence_error = provenance.get("persistence_error")
    summary["capture_completeness"] = completeness
    summary["persisted"] = persisted
    summary["availability_confirmed"] = avail_confirmed
    if persistence_error:
        summary["persistence_error"] = str(persistence_error)

    if not persisted or not avail_confirmed or not raw_capture_id:
        if persistence_error or (raw_capture_id and (not persisted or not avail_confirmed)):
            missing_reasons.append("injury_persistence_failed")
            status = "persistence_failed"
        else:
            missing_reasons.append("injury_reference_missing")
            status = "missing_reference"
        return {
            "injury_capture_id": None,
            "injury_provenance_status": status,
            "observation_ordinals_by_name": {},
            "missing_reasons": missing_reasons,
            "context_summary": summary,
        }

    # Validate that this exact capture exists in DuckDB with available_at <= prediction_cutoff
    verified_in_db = False
    db_ordinals: dict[str, int] = {}
    if con is not None:
        has_tables = con.execute(
            """
            SELECT count(*) FROM information_schema.tables
            WHERE table_schema = 'main'
              AND table_name IN ('injury_captures', 'injury_capture_availability', 'injury_observations')
            """
        ).fetchone()
        if has_tables and int(has_tables[0]) == 3:
            row = con.execute(
                """
                SELECT c.completeness, c.observed_at, a.available_at
                FROM injury_captures AS c
                JOIN injury_capture_availability AS a USING (capture_id)
                WHERE c.capture_id = ?::UUID
                  AND a.available_at >= c.observed_at
                  AND a.available_at <= ?
                """,
                [str(raw_capture_id), cutoff_utc],
            ).fetchone()
            if row is not None:
                verified_in_db = True
                completeness = str(row[0])
                summary["capture_completeness"] = completeness
                for norm_name, ordinal in con.execute(
                    """
                    SELECT player_name_norm, observation_ordinal
                    FROM injury_observations
                    WHERE capture_id = ?::UUID AND player_name_norm IS NOT NULL
                    ORDER BY observation_ordinal ASC
                    """,
                    [str(raw_capture_id)],
                ).fetchall():
                    # Keep first deterministic ordinal if duplicate norm_name exists
                    db_ordinals.setdefault(str(norm_name), int(ordinal))

    if not verified_in_db:
        missing_reasons.append("injury_capture_not_available_at_cutoff")
        return {
            "injury_capture_id": None,
            "injury_provenance_status": "missing_reference",
            "observation_ordinals_by_name": {},
            "missing_reasons": missing_reasons,
            "context_summary": summary,
        }

    if freshness == "stale_if_error" or stale:
        missing_reasons.append("injury_context_stale_if_error")
        status = "stale_if_error"
    elif completeness == "partial":
        missing_reasons.append("injury_capture_partial")
        status = "partial_capture"
    elif completeness in {"provider_error", "timeout"}:
        missing_reasons.append(f"injury_capture_{completeness}")
        status = "missing_reference"
        return {
            "injury_capture_id": None,
            "injury_provenance_status": status,
            "observation_ordinals_by_name": {},
            "missing_reasons": missing_reasons,
            "context_summary": summary,
        }
    else:
        status = "verified_capture"

    return {
        "injury_capture_id": str(raw_capture_id),
        "injury_provenance_status": status,
        "observation_ordinals_by_name": db_ordinals,
        "missing_reasons": missing_reasons,
        "context_summary": summary,
    }


def resolve_exact_odds_reference(
    con: duckdb.DuckDBPyConnection,
    *,
    event_id: str | None,
    bookmaker: str | None,
    market: str | None,
    side: str | None,
    line: float | None,
    decimal_price: float | None,
    player_name: str | None,
    nba_player_id: int | None,
    cutoff: datetime,
    odds_source: str | None = None,
    odds_capture_id: str | None = None,
    odds_selection_ordinal: int | None = None,
) -> dict[str, Any]:
    """Validate a propagated `(odds_capture_id, odds_selection_ordinal)` against `odds_observations`.

    NEVER infers a capture reference by matching line/price values (DATA-04).
    Fails closed (returns NULL references + explicit status/reason) when:
    - odds are estimated (`ESTIMATED_DEFAULT`) or legacy (`UNKNOWN`)
    - `(odds_capture_id, odds_selection_ordinal)` was not propagated from the actual capture/cache
    - the exact observation does not exist with confirmed availability `observed_at <= available_at <= cutoff`
    - selection fields (event/bookmaker/market/side/line/price) do not match the referenced observation
    - player identity is ambiguous or a known `nba_player_id` contradicts the observation's `nba_player_id`.
    """
    cutoff_utc = _require_aware_utc(cutoff, "El binding_cutoff")
    src = str(odds_source or "").strip().upper()
    if src == "ESTIMATED_DEFAULT":
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "estimated_price",
            "missing_reasons": ["estimated_default_price"],
        }
    if src == "UNKNOWN":
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "legacy_line",
            "missing_reasons": ["legacy_unknown_odds_source"],
        }
    if (
        not event_id
        or not bookmaker
        or not market
        or not side
        or line is None
        or decimal_price is None
    ):
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["incomplete_market_selection_keys"],
        }
    if not odds_capture_id or odds_selection_ordinal is None:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "cached_without_capture",
            "missing_reasons": ["odds_capture_reference_not_propagated"],
        }

    try:
        validated_capture_id = str(uuid.UUID(str(odds_capture_id)))
        validated_ordinal = int(odds_selection_ordinal)
    except (TypeError, ValueError):
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["invalid_odds_capture_reference"],
        }
    if validated_ordinal < 1:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["invalid_odds_capture_reference"],
        }

    has_tables = con.execute(
        """
        SELECT count(*) FROM information_schema.tables
        WHERE table_schema = 'main'
          AND table_name IN ('odds_observations', 'odds_capture_availability')
        """
    ).fetchone()
    if not has_tables or int(has_tables[0]) < 2:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["odds_history_tables_absent"],
        }

    row = con.execute(
        """
        SELECT
            o.capture_id,
            o.selection_ordinal,
            o.event_id,
            o.bookmaker,
            o.market,
            o.side,
            o.line,
            o.decimal_price,
            o.nba_player_id,
            o.player_name_norm,
            o.identity_status,
            o.observed_at,
            a.available_at
        FROM odds_observations AS o
        LEFT JOIN odds_capture_availability AS a USING (capture_id)
        WHERE o.capture_id = ?::UUID
          AND o.selection_ordinal = ?
        LIMIT 1
        """,
        [validated_capture_id, validated_ordinal],
    ).fetchone()

    if row is None:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "cached_without_capture",
            "missing_reasons": ["odds_observation_not_found"],
        }

    (
        o_capture_id,
        o_selection_ordinal,
        o_event_id,
        o_bookmaker,
        o_market,
        o_side,
        o_line,
        o_price,
        o_nba_player_id,
        o_player_name_norm,
        o_identity_status,
        o_observed_at,
        o_available_at,
    ) = row

    if o_available_at is None or o_observed_at is None:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "cached_without_capture",
            "missing_reasons": ["odds_capture_not_available_at_cutoff"],
        }
    avail_utc = o_available_at.astimezone(UTC)
    obs_utc = o_observed_at.astimezone(UTC)
    if avail_utc < obs_utc or avail_utc > cutoff_utc:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "cached_without_capture",
            "missing_reasons": ["odds_capture_not_available_at_cutoff"],
        }

    if (
        str(o_event_id) != str(event_id)
        or str(o_bookmaker).strip().lower() != str(bookmaker).strip().lower()
        or str(o_market).strip() != str(market).strip()
        or str(o_side).strip().upper() != str(side).strip().upper()
        or abs(float(o_line) - float(line)) > 1e-6
        or abs(float(o_price) - float(decimal_price)) > 1e-4
    ):
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["odds_observation_selection_mismatch"],
        }

    if str(o_identity_status or "") == "ambiguous_name":
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["odds_player_identity_ambiguous"],
        }

    norm_name = normalize_name(player_name) if player_name else None
    if nba_player_id is not None and o_nba_player_id is not None:
        if int(o_nba_player_id) != int(nba_player_id):
            return {
                "odds_capture_id": None,
                "odds_selection_ordinal": None,
                "odds_provenance_status": "missing_reference",
                "missing_reasons": ["odds_player_id_mismatch"],
            }
    elif norm_name is None or str(o_player_name_norm or "") != norm_name:
        return {
            "odds_capture_id": None,
            "odds_selection_ordinal": None,
            "odds_provenance_status": "missing_reference",
            "missing_reasons": ["odds_player_name_mismatch"],
        }

    return {
        "odds_capture_id": str(o_capture_id),
        "odds_selection_ordinal": int(o_selection_ordinal),
        "odds_provenance_status": "verified_observation",
        "missing_reasons": [],
    }


def append_prediction_run(
    con: duckdb.DuckDBPyConnection,
    run: dict[str, Any],
    snapshots: list[dict[str, Any]],
) -> bool:
    """Append a prediction run and its snapshots once inside the caller's transaction.

    Returns True if newly inserted, False if `run_id` already existed (idempotent).
    """
    inserted = con.execute(
        """
        INSERT INTO prediction_runs BY NAME
        SELECT item.*
        FROM unnest(?) AS batch(item)
        WHERE NOT EXISTS (
            SELECT 1 FROM prediction_runs AS stored
            WHERE stored.run_id = item.run_id::UUID
        )
        RETURNING run_id
        """,
        [[run]],
    ).fetchall()
    if not inserted:
        return False
    if snapshots:
        con.execute(
            """
            INSERT INTO prediction_snapshots BY NAME
            SELECT snap.*
            FROM unnest(?) AS batch(snap)
            WHERE NOT EXISTS (
                SELECT 1 FROM prediction_snapshots AS stored
                WHERE stored.prediction_id = snap.prediction_id::UUID
            )
            """,
            [snapshots],
        )
    return True


def append_prediction_market_bindings(
    con: duckdb.DuckDBPyConnection,
    bindings: list[dict[str, Any]],
) -> int:
    """Append market selection bindings idempotently by `binding_id`."""
    if not bindings:
        return 0
    rows = con.execute(
        """
        INSERT INTO prediction_market_bindings BY NAME
        SELECT item.*
        FROM unnest(?) AS batch(item)
        WHERE NOT EXISTS (
            SELECT 1 FROM prediction_market_bindings AS stored
            WHERE stored.binding_id = item.binding_id::UUID
        )
        RETURNING binding_id
        """,
        [bindings],
    ).fetchall()
    return len(rows)


def publish_prediction_availability(
    con: duckdb.DuckDBPyConnection,
    available_at: datetime,
    *,
    run_ids: list[str],
) -> int:
    """Stamp locally committed prediction runs with a confirmed UTC availability timestamp."""
    avail_utc = _require_aware_utc(available_at, "La disponibilidad")
    if not run_ids:
        return 0
    return len(
        con.execute(
            """
            INSERT INTO prediction_run_availability
            SELECT run_id, ?::TIMESTAMPTZ
            FROM prediction_runs
            ANTI JOIN prediction_run_availability USING (run_id)
            WHERE run_id IN (SELECT unnest(?::UUID[]))
              AND ?::TIMESTAMPTZ >= generated_at
            RETURNING run_id
            """,
            [avail_utc, run_ids, avail_utc],
        ).fetchall()
    )


def _row_to_utc_dict(description: Any, row: tuple[Any, ...]) -> dict[str, Any]:
    return {
        field[0]: value.astimezone(UTC) if isinstance(value, datetime) else value
        for field, value in zip(description, row, strict=True)
    }


def latest_prediction_snapshot(
    con: duckdb.DuckDBPyConnection,
    *,
    nba_player_id: int,
    stat: str,
    cutoff: datetime,
    game_id: str | None = None,
    source: str | None = None,
) -> dict[str, Any] | None:
    """Return the latest confirmed prediction snapshot with generated_at <= available_at <= cutoff."""
    cutoff_utc = _require_aware_utc(cutoff, "El cutoff")
    cursor = con.execute(
        """
        SELECT
            s.prediction_id,
            s.run_id,
            s.snapshot_ordinal,
            s.storage_repo,
            r.source,
            s.game_id,
            r.game_date,
            s.nba_player_id,
            s.player_name,
            s.team_abbreviation,
            s.opponent_abbreviation,
            s.stat,
            s.projected_value,
            s.projected_minutes,
            s.intermediate_json,
            s.prediction_cutoff,
            s.generated_at,
            a.available_at,
            s.model_version,
            s.model_artifact_sha256,
            s.feature_version,
            s.features_json,
            r.config_json,
            s.injury_capture_id,
            s.injury_observation_ordinal,
            s.injury_provenance_status,
            r.injury_context_json,
            s.completeness,
            s.missing_reasons_json
        FROM prediction_snapshots AS s
        JOIN prediction_runs AS r USING (run_id)
        JOIN prediction_run_availability AS a USING (run_id)
        WHERE s.nba_player_id = ?
          AND s.stat = ?
          AND a.available_at >= s.generated_at
          AND a.available_at <= ?
          AND (?::VARCHAR IS NULL OR s.game_id = ?)
          AND (?::VARCHAR IS NULL OR r.source = ?)
        ORDER BY a.available_at DESC, s.generated_at DESC, s.run_id ASC, s.snapshot_ordinal ASC
        LIMIT 1
        """,
        [
            int(nba_player_id),
            str(stat).strip().lower(),
            cutoff_utc,
            game_id,
            game_id,
            source,
            source,
        ],
    )
    row = cursor.fetchone()
    if row is None:
        return None
    return _row_to_utc_dict(cursor.description, row)


def get_market_bindings_for_prediction(
    con: duckdb.DuckDBPyConnection,
    *,
    prediction_id: str,
    cutoff: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return market selection bindings associated with a prediction, optionally filtered by cutoff."""
    cutoff_utc = _require_aware_utc(cutoff, "El cutoff") if cutoff is not None else None
    cursor = con.execute(
        """
        SELECT
            binding_id,
            prediction_id,
            run_id,
            storage_repo,
            binding_source,
            bound_at,
            binding_cutoff,
            odds_capture_id,
            odds_selection_ordinal,
            odds_provenance_status,
            event_id,
            bookmaker,
            market,
            side,
            line,
            decimal_price,
            edge,
            missing_reasons_json
        FROM prediction_market_bindings
        WHERE prediction_id = ?::UUID
          AND (?::TIMESTAMPTZ IS NULL OR bound_at <= ?)
        ORDER BY bound_at ASC, binding_id ASC
        """,
        [str(prediction_id), cutoff_utc, cutoff_utc],
    )
    return [_row_to_utc_dict(cursor.description, row) for row in cursor.fetchall()]


def recover_prediction_history(
    candidate: duckdb.DuckDBPyConnection,
    local_db: Path,
    repo: str,
) -> int:
    """Merge locally committed prediction runs, snapshots, bindings, and existing availability markers.

    NEVER invents `available_at` timestamps for unconfirmed runs.
    """
    escaped_path = str(local_db).replace("'", "''")
    candidate.execute(f"ATTACH '{escaped_path}' AS local_pred_history (READ_ONLY)")
    try:
        if not candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_pred_history' AND table_schema = 'main'
              AND table_name = 'prediction_runs'
        """).fetchone():
            return 0

        candidate.execute(
            """
            CREATE TEMP TABLE missing_prediction_runs AS
                SELECT * FROM local_pred_history.main.prediction_runs WHERE storage_repo = ?
                EXCEPT SELECT * FROM prediction_runs
            """,
            [repo],
        )
        run_count = int(
            candidate.execute("SELECT count(*) FROM missing_prediction_runs").fetchone()[0]
        )
        if run_count:
            if candidate.execute("""
                SELECT 1 FROM missing_prediction_runs
                SEMI JOIN prediction_runs USING (run_id)
                LIMIT 1
            """).fetchone():
                raise duckdb.ConstraintException(
                    "El historial local de predicciones difiere de una ejecución remota."
                )
            candidate.execute(
                "INSERT INTO prediction_runs SELECT * FROM missing_prediction_runs"
            )

        snap_count = 0
        if candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_pred_history' AND table_schema = 'main'
              AND table_name = 'prediction_snapshots'
        """).fetchone():
            candidate.execute(
                """
                CREATE TEMP TABLE missing_prediction_snapshots AS
                    SELECT * FROM local_pred_history.main.prediction_snapshots WHERE storage_repo = ?
                    EXCEPT SELECT * FROM prediction_snapshots
                """,
                [repo],
            )
            snap_count = int(
                candidate.execute("SELECT count(*) FROM missing_prediction_snapshots").fetchone()[0]
            )
            if snap_count:
                if candidate.execute("""
                    SELECT 1 FROM missing_prediction_snapshots
                    SEMI JOIN prediction_snapshots USING (prediction_id)
                    LIMIT 1
                """).fetchone():
                    raise duckdb.ConstraintException(
                        "Los snapshots locales de predicciones difieren de los remotos."
                    )
                candidate.execute(
                    "INSERT INTO prediction_snapshots SELECT * FROM missing_prediction_snapshots"
                )

        bind_count = 0
        if candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_pred_history' AND table_schema = 'main'
              AND table_name = 'prediction_market_bindings'
        """).fetchone():
            candidate.execute(
                """
                CREATE TEMP TABLE missing_prediction_bindings AS
                    SELECT * FROM local_pred_history.main.prediction_market_bindings WHERE storage_repo = ?
                    EXCEPT SELECT * FROM prediction_market_bindings
                """,
                [repo],
            )
            bind_count = int(
                candidate.execute("SELECT count(*) FROM missing_prediction_bindings").fetchone()[0]
            )
            if bind_count:
                if candidate.execute("""
                    SELECT 1 FROM missing_prediction_bindings
                    SEMI JOIN prediction_market_bindings USING (binding_id)
                    LIMIT 1
                """).fetchone():
                    raise duckdb.ConstraintException(
                        "Los vínculos locales de mercado difieren de los remotos."
                    )
                candidate.execute(
                    "INSERT INTO prediction_market_bindings SELECT * FROM missing_prediction_bindings"
                )

        recovered_markers = 0
        if candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_pred_history' AND table_schema = 'main'
              AND table_name = 'prediction_run_availability'
        """).fetchone():
            recovered_markers = len(
                candidate.execute(
                    """
                    INSERT INTO prediction_run_availability
                    SELECT marker.run_id, marker.available_at
                    FROM local_pred_history.main.prediction_run_availability AS marker
                    WHERE EXISTS (
                        SELECT 1 FROM local_pred_history.main.prediction_runs AS scoped
                        WHERE scoped.run_id = marker.run_id AND scoped.storage_repo = ?
                    )
                    EXCEPT SELECT * FROM prediction_run_availability
                    RETURNING run_id
                    """,
                    [repo],
                ).fetchall()
            )

        return run_count + snap_count + bind_count + recovered_markers
    finally:
        candidate.execute("DROP TABLE IF EXISTS missing_prediction_runs")
        candidate.execute("DROP TABLE IF EXISTS missing_prediction_snapshots")
        candidate.execute("DROP TABLE IF EXISTS missing_prediction_bindings")
        candidate.execute("DETACH local_pred_history")
