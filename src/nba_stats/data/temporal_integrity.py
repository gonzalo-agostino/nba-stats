"""Centralized pre-game temporal eligibility policy and append-only exclusion audit (Fase 0.6d / Etapa D).

Design principles:
- Fail-closed whenever evidence is insufficient to prove pre-game eligibility.
- Never assume a game has not started merely because no boxscore exists yet.
- Differentiate explicitly: scheduled, started, live, finished, postponed, canceled,
  unknown_schedule, ambiguous_status, and stale_status.
- Respect exact inclusive cutoff (`now_utc >= cutoff_utc` is NOT eligible), UTC timestamps,
  and America/New_York schedule dates (automatic EST/EDT via zoneinfo).
- Persist auditable exclusion records idempotently in `paper_trading_exclusions` (migration 007)
  so retries never create artificial duplicates.
"""

from __future__ import annotations

import json
import re
import uuid
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import duckdb

_EXCLUSION_NAMESPACE = uuid.UUID("c7f2a8b1-4e63-4c92-9d31-8b5a7e1f4c22")

DEFAULT_MAX_SLATE_AGE_SECONDS = 600.0

VALID_GAME_STATE_CATEGORIES: frozenset[str] = frozenset(
    {
        "scheduled",
        "started",
        "live",
        "finished",
        "postponed",
        "canceled",
        "unknown_schedule",
        "ambiguous_status",
        "stale_status",
    }
)

_IN_PROGRESS_STATUS_RE = re.compile(
    r"(\bq[1-4]\b|\b[1-4](st|nd|rd|th)\b|\bot\d*\b|\bhalf(time)?\b|\bend of\b|\bin progress\b|\blive\b)",
    re.IGNORECASE,
)
_FINISHED_STATUS_RE = re.compile(r"(\bfinal\b|\bft\b|\bcompleted\b)", re.IGNORECASE)
_POSTPONED_STATUS_RE = re.compile(
    r"(\bppd\b|\bpostponed\b|\bsuspended\b|\bdelayed\b|\brescheduled\b)",
    re.IGNORECASE,
)
_CANCELED_STATUS_RE = re.compile(r"(\bcancel(l)?ed\b|\bforfeit(ed)?\b)", re.IGNORECASE)
_AMBIGUOUS_STATUS_RE = re.compile(
    r"(\btbd\b|\btba\b|\bunknown\b|\bunscheduled\b|\bstatus_other\b)",
    re.IGNORECASE,
)
_SCHEDULED_TIME_RE = re.compile(
    r"(\bscheduled\b|\bpre\b|\b\d{1,2}:\d{2}\s*(am|pm)?\s*(et|est|edt|utc)?\b)",
    re.IGNORECASE,
)


def _get_nba_tz() -> ZoneInfo | timezone:
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-5))


def _nba_today(now_utc: datetime, rollover_hour_et: int = 4) -> date:
    ref = now_utc if now_utc.tzinfo is not None else now_utc.replace(tzinfo=UTC)
    return (ref.astimezone(_get_nba_tz()) - timedelta(hours=rollover_hour_et)).date()


def parse_strict_utc_timestamp(value: Any) -> datetime | None:
    """Parse a timezone-aware ISO-8601 timestamp or aware datetime into UTC.

    Naive timestamps (without explicit `Z` or UTC offset) are rejected (return None)
    so ambiguous local times are never silently treated as UTC.
    """
    if isinstance(value, datetime):
        if value.utcoffset() is None:
            return None
        return value.astimezone(UTC)
    raw = str(value or "").strip()
    if not raw:
        return None
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
    except ValueError:
        return None
    if dt.utcoffset() is None:
        return None
    return dt.astimezone(UTC)


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)


@dataclass(frozen=True)
class EligibilityDecision:
    eligible: bool
    game_state_category: str
    reason: str
    evaluated_at_utc: datetime
    cutoff_utc: datetime | None
    schedule_source: str
    raw_game_status: str | None = None
    game_id: str | None = None
    ref_date: date | None = None
    details: dict[str, Any] = field(default_factory=dict)


class PregameEligibilityError(ValueError):
    """Raised when a Paper Trading write violates pre-game temporal integrity."""

    def __init__(self, message: str, exclusions: list[dict[str, Any]]) -> None:
        super().__init__(message)
        self.exclusions = exclusions


def _has_boxscore_activity(con: duckdb.DuckDBPyConnection | None, game_id: str | None) -> str | None:
    """Check DuckDB for boxscore/score evidence that a game has already started or finished.

    IMPORTANT: Returning None (no boxscore yet) NEVER proves a game has not started!
    """
    gid = str(game_id or "").strip()
    if con is None or not gid or gid.lower().startswith("espn_"):
        return None
    try:
        log_row = con.execute(
            """
            SELECT
                COUNT(*) AS total_rows,
                SUM(CASE WHEN UPPER(COALESCE(wl, '')) IN ('W', 'L') THEN 1 ELSE 0 END) AS final_rows
            FROM player_game_logs
            WHERE game_id = ?
            """,
            [gid],
        ).fetchone()
        if log_row and int(log_row[0] or 0) > 0:
            total_rows = int(log_row[0] or 0)
            final_rows = int(log_row[1] or 0)
            if final_rows == total_rows:
                return "finished"
            return "live"
        game_row = con.execute(
            "SELECT home_pts, away_pts FROM games WHERE game_id = ? LIMIT 1",
            [gid],
        ).fetchone()
        if (
            game_row is not None
            and game_row[0] is not None
            and game_row[1] is not None
            and (float(game_row[0]) + float(game_row[1])) > 0.0
        ):
            return "finished"
    except duckdb.Error:
        return None
    return None


def evaluate_game_pregame_policy(
    game: dict[str, Any] | None,
    *,
    ref_date: date,
    now_utc: datetime | None = None,
    slate_meta: dict[str, Any] | None = None,
    con: duckdb.DuckDBPyConnection | None = None,
    max_slate_age_seconds: float = DEFAULT_MAX_SLATE_AGE_SECONDS,
    prediction_generated_at: datetime | None = None,
    require_prediction_provenance: bool = False,
    odds_observed_at: datetime | None = None,
    odds_provenance_status: str | None = None,
    require_odds_provenance: bool = False,
) -> EligibilityDecision:
    """Centralized, fail-closed pre-game eligibility policy for NBA Paper Trading."""
    eval_now = now_utc if now_utc is not None else datetime.now(UTC)
    if eval_now.tzinfo is None:
        eval_now = eval_now.replace(tzinfo=UTC)
    else:
        eval_now = eval_now.astimezone(UTC)

    slate_meta = slate_meta or {}
    game_dict = game if isinstance(game, dict) else None
    game_id = str(game_dict.get("game_id") or "").strip() or None if game_dict else None
    schedule_source = str(
        (game_dict or {}).get("schedule_source")
        or slate_meta.get("source")
        or "unknown"
    ).strip() or "unknown"
    raw_status = str((game_dict or {}).get("game_status") or "").strip() or None

    # 1. Check slate freshness / staleness BEFORE trusting schedule status
    slate_stale = bool(slate_meta.get("stale", False))
    slate_fallback = bool(slate_meta.get("fallback", False))
    slate_freshness = str(slate_meta.get("freshness") or "").strip().lower()
    slate_age = slate_meta.get("age_seconds")
    if (
        slate_stale
        or slate_fallback
        or slate_freshness in {"stale", "stale_if_error", "unavailable", "fallback"}
        or (slate_age is not None and float(slate_age) > float(max_slate_age_seconds))
    ):
        return EligibilityDecision(
            eligible=False,
            game_state_category="stale_status",
            reason="stale_schedule_data",
            evaluated_at_utc=eval_now,
            cutoff_utc=parse_strict_utc_timestamp(
                (game_dict or {}).get("commence_time_utc")
                or (game_dict or {}).get("commence_time")
                or (game_dict or {}).get("game_time_utc")
            ),
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
            details={
                "slate_stale": slate_stale,
                "slate_fallback": slate_fallback,
                "slate_freshness": slate_freshness or None,
                "slate_age_seconds": slate_age,
            },
        )

    # 2. Missing authoritative game record -> fail closed
    if game_dict is None:
        return EligibilityDecision(
            eligible=False,
            game_state_category="unknown_schedule",
            reason="game_not_found_in_slate",
            evaluated_at_utc=eval_now,
            cutoff_utc=None,
            schedule_source=schedule_source,
            raw_game_status=None,
            game_id=None,
            ref_date=ref_date,
        )

    # 3. Historical NBA schedule date check (America/New_York with 04:00 ET rollover)
    if ref_date < _nba_today(eval_now):
        return EligibilityDecision(
            eligible=False,
            game_state_category="finished",
            reason="historical_date",
            evaluated_at_utc=eval_now,
            cutoff_utc=parse_strict_utc_timestamp(
                game_dict.get("commence_time_utc")
                or game_dict.get("commence_time")
                or game_dict.get("game_time_utc")
            ),
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )

    raw_start = (
        game_dict.get("commence_time_utc")
        or game_dict.get("commence_time")
        or game_dict.get("game_time_utc")
    )
    start_utc = parse_strict_utc_timestamp(raw_start)

    game_state = str(game_dict.get("game_state") or "").strip().lower()
    status_name = str(game_dict.get("status_name") or "").strip().lower()
    status_text = raw_status or ""
    status_code_raw = game_dict.get("status_code")
    status_code: int | None = None
    if status_code_raw is not None:
        try:
            status_code = int(status_code_raw)
        except (TypeError, ValueError):
            status_code = None

    # 4. Explicit canceled / postponed / finished / live checks (status_name, game_state, status_code, text)
    is_canceled = (
        game_state in {"canceled", "cancelled"}
        or "cancel" in status_name
        or bool(_CANCELED_STATUS_RE.search(status_text))
    )
    is_postponed = (
        game_state in {"postponed", "suspended", "delayed", "rescheduled"}
        or any(tok in status_name for tok in ("postponed", "suspended", "delayed"))
        or bool(_POSTPONED_STATUS_RE.search(status_text))
    )
    is_finished = (
        game_state == "post"
        or status_code == 3
        or "final" in status_name
        or bool(_FINISHED_STATUS_RE.search(status_text))
    )
    is_live = (
        game_state == "in"
        or status_code == 2
        or "in_progress" in status_name
        or bool(_IN_PROGRESS_STATUS_RE.search(status_text))
    )

    # Check conflicting / ambiguous state signals (e.g. game_state="pre" with status_code=2, or "TBD")
    if is_canceled:
        return EligibilityDecision(
            eligible=False,
            game_state_category="canceled",
            reason="game_canceled",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )
    if is_postponed:
        return EligibilityDecision(
            eligible=False,
            game_state_category="postponed",
            reason="game_postponed_or_suspended",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )
    if is_finished:
        return EligibilityDecision(
            eligible=False,
            game_state_category="finished",
            reason="game_finished",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )
    if is_live:
        return EligibilityDecision(
            eligible=False,
            game_state_category="live",
            reason="game_in_progress",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )

    # 5. Boxscore activity check (presence proves started/finished; absence proves NOTHING)
    box_state = _has_boxscore_activity(con, game_id)
    if box_state == "finished":
        return EligibilityDecision(
            eligible=False,
            game_state_category="finished",
            reason="game_finished",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=f"{schedule_source}+duckdb_boxscore",
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )
    if box_state == "live":
        return EligibilityDecision(
            eligible=False,
            game_state_category="live",
            reason="game_in_progress",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=f"{schedule_source}+duckdb_boxscore",
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )

    # 6. Ambiguous status checks (unrecognized game_state, TBD/TBA, unknown status_code)
    known_pre_state = (game_state == "pre") or (status_code == 1)
    unrecognized_state = bool(game_state and game_state not in {"pre"}) or (
        status_code is not None and status_code not in {1}
    )
    ambiguous_text = bool(_AMBIGUOUS_STATUS_RE.search(status_text))
    unrecognized_text = bool(
        not known_pre_state
        and (not status_text or not _SCHEDULED_TIME_RE.search(status_text))
    )
    if unrecognized_state or ambiguous_text or unrecognized_text:
        return EligibilityDecision(
            eligible=False,
            game_state_category="ambiguous_status",
            reason="ambiguous_game_status",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
            details={
                "game_state": game_state or None,
                "status_code": status_code,
                "status_name": status_name or None,
            },
        )

    # 7. Verifiable timezone-aware UTC commence_time is mandatory
    if start_utc is None:
        return EligibilityDecision(
            eligible=False,
            game_state_category="unknown_schedule",
            reason="unknown_start_time",
            evaluated_at_utc=eval_now,
            cutoff_utc=None,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )

    # 8. Check NBA local schedule date coherence (America/New_York EST/EDT)
    actual_nba_date = start_utc.astimezone(_get_nba_tz()).date()
    if actual_nba_date != ref_date:
        return EligibilityDecision(
            eligible=False,
            game_state_category="ambiguous_status",
            reason="schedule_date_mismatch",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
            details={
                "expected_nba_date": ref_date.isoformat(),
                "commence_nba_date": actual_nba_date.isoformat(),
            },
        )

    # 9. Exact cutoff check: now_utc >= start_utc is NOT eligible (strictly before tipoff)
    if eval_now >= start_utc:
        return EligibilityDecision(
            eligible=False,
            game_state_category="started",
            reason="game_already_started",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )

    # 10. Prediction temporal provenance check
    if require_prediction_provenance and prediction_generated_at is None:
        return EligibilityDecision(
            eligible=False,
            game_state_category="scheduled",
            reason="insufficient_prediction_provenance",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
        )
    if prediction_generated_at is not None:
        pred_utc = parse_strict_utc_timestamp(prediction_generated_at)
        if pred_utc is None:
            return EligibilityDecision(
                eligible=False,
                game_state_category="scheduled",
                reason="insufficient_prediction_provenance",
                evaluated_at_utc=eval_now,
                cutoff_utc=start_utc,
                schedule_source=schedule_source,
                raw_game_status=raw_status,
                game_id=game_id,
                ref_date=ref_date,
            )
        if pred_utc >= start_utc:
            return EligibilityDecision(
                eligible=False,
                game_state_category="started",
                reason="prediction_generated_after_cutoff",
                evaluated_at_utc=eval_now,
                cutoff_utc=start_utc,
                schedule_source=schedule_source,
                raw_game_status=raw_status,
                game_id=game_id,
                ref_date=ref_date,
                details={"prediction_generated_at": pred_utc.isoformat()},
            )

    # 11. Odds temporal provenance check
    if require_odds_provenance and odds_provenance_status != "verified_observation":
        return EligibilityDecision(
            eligible=False,
            game_state_category="scheduled",
            reason="insufficient_odds_provenance",
            evaluated_at_utc=eval_now,
            cutoff_utc=start_utc,
            schedule_source=schedule_source,
            raw_game_status=raw_status,
            game_id=game_id,
            ref_date=ref_date,
            details={"odds_provenance_status": odds_provenance_status},
        )
    if odds_observed_at is not None:
        odds_utc = parse_strict_utc_timestamp(odds_observed_at)
        if odds_utc is None:
            return EligibilityDecision(
                eligible=False,
                game_state_category="scheduled",
                reason="insufficient_odds_provenance",
                evaluated_at_utc=eval_now,
                cutoff_utc=start_utc,
                schedule_source=schedule_source,
                raw_game_status=raw_status,
                game_id=game_id,
                ref_date=ref_date,
            )
        if odds_utc >= start_utc:
            return EligibilityDecision(
                eligible=False,
                game_state_category="started",
                reason="odds_observed_after_cutoff",
                evaluated_at_utc=eval_now,
                cutoff_utc=start_utc,
                schedule_source=schedule_source,
                raw_game_status=raw_status,
                game_id=game_id,
                ref_date=ref_date,
                details={"odds_observed_at": odds_utc.isoformat()},
            )

    return EligibilityDecision(
        eligible=True,
        game_state_category="scheduled",
        reason="eligible_pregame",
        evaluated_at_utc=eval_now,
        cutoff_utc=start_utc,
        schedule_source=schedule_source,
        raw_game_status=raw_status,
        game_id=game_id,
        ref_date=ref_date,
    )


# ---------------------------------------------------------------------------
# Persistent Append-Only Exclusion Audit (Migration 007)
# ---------------------------------------------------------------------------


def create_paper_trading_exclusions(con: duckdb.DuckDBPyConnection) -> None:
    """Create append-only table for auditable pre-game temporal exclusions (migration 007)."""
    con.execute("""
        CREATE TABLE IF NOT EXISTS paper_trading_exclusions (
            exclusion_id UUID PRIMARY KEY,
            storage_repo VARCHAR,
            operation VARCHAR NOT NULL,
            selection_type VARCHAR NOT NULL CHECK (
                selection_type IN ('GAME', 'PICK', 'PARLAY_LEG', 'PARLAY')
            ),
            selection_key VARCHAR NOT NULL,
            game_id VARCHAR,
            game_date DATE,
            nba_player_id BIGINT,
            player_name VARCHAR,
            stat VARCHAR,
            side VARCHAR,
            line DOUBLE,
            evaluated_at TIMESTAMPTZ NOT NULL,
            schedule_source VARCHAR NOT NULL,
            game_state_category VARCHAR NOT NULL,
            raw_game_status VARCHAR,
            cutoff_utc TIMESTAMPTZ,
            exclusion_reason VARCHAR NOT NULL,
            prediction_id UUID,
            prediction_run_id UUID,
            details_json VARCHAR
        )
    """)


def deterministic_exclusion_id(
    *,
    operation: str,
    selection_type: str,
    selection_key: str,
    game_id: str | None,
    game_date: date | None,
    exclusion_reason: str,
    cutoff_utc: datetime | None,
    prediction_id: str | None = None,
) -> str:
    """Deterministic UUID5 so identical retries do not produce artificial audit duplicates."""
    key = "|".join(
        [
            str(operation).strip(),
            str(selection_type).strip().upper(),
            str(selection_key).strip(),
            str(game_id or "").strip(),
            game_date.isoformat() if game_date is not None else "",
            str(exclusion_reason).strip(),
            cutoff_utc.astimezone(UTC).isoformat() if cutoff_utc is not None else "",
            str(prediction_id or "").strip(),
        ]
    )
    return str(uuid.uuid5(_EXCLUSION_NAMESPACE, key))


def build_exclusion_record(
    *,
    operation: str,
    selection_type: str,
    selection_key: str,
    decision: EligibilityDecision,
    storage_repo: str | None = None,
    game_id: str | None = None,
    game_date: date | None = None,
    nba_player_id: int | None = None,
    player_name: str | None = None,
    stat: str | None = None,
    side: str | None = None,
    line: float | None = None,
    prediction_id: str | None = None,
    prediction_run_id: str | None = None,
    reason_override: str | None = None,
    extra_details: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Construct a normalized row ready for `append_paper_trading_exclusions`."""
    eff_gid = game_id or decision.game_id
    eff_date = game_date or decision.ref_date
    eff_reason = reason_override or decision.reason
    valid_pred_id: str | None = None
    if prediction_id:
        try:
            valid_pred_id = str(uuid.UUID(str(prediction_id)))
        except ValueError:
            valid_pred_id = None
    valid_run_id: str | None = None
    if prediction_run_id:
        try:
            valid_run_id = str(uuid.UUID(str(prediction_run_id)))
        except ValueError:
            valid_run_id = None

    merged_details = {**decision.details, **(extra_details or {})}
    excl_id = deterministic_exclusion_id(
        operation=operation,
        selection_type=selection_type,
        selection_key=selection_key,
        game_id=eff_gid,
        game_date=eff_date,
        exclusion_reason=eff_reason,
        cutoff_utc=decision.cutoff_utc,
        prediction_id=valid_pred_id,
    )
    return {
        "exclusion_id": excl_id,
        "storage_repo": storage_repo,
        "operation": str(operation),
        "selection_type": str(selection_type).upper(),
        "selection_key": str(selection_key),
        "game_id": eff_gid,
        "game_date": eff_date,
        "nba_player_id": int(nba_player_id) if nba_player_id is not None else None,
        "player_name": str(player_name) if player_name else None,
        "stat": str(stat).lower() if stat else None,
        "side": str(side).upper() if side else None,
        "line": float(line) if line is not None else None,
        "evaluated_at": decision.evaluated_at_utc.astimezone(UTC),
        "schedule_source": decision.schedule_source,
        "game_state_category": decision.game_state_category,
        "raw_game_status": decision.raw_game_status,
        "cutoff_utc": decision.cutoff_utc.astimezone(UTC) if decision.cutoff_utc else None,
        "exclusion_reason": eff_reason,
        "prediction_id": valid_pred_id,
        "prediction_run_id": valid_run_id,
        "details_json": _canonical_json(merged_details) if merged_details else None,
    }


def append_paper_trading_exclusions(
    con: duckdb.DuckDBPyConnection,
    rows: list[dict[str, Any]],
) -> int:
    """Append exclusion audit records idempotently by deterministic `exclusion_id`."""
    if not rows:
        return 0
    deduped: dict[str, dict[str, Any]] = {}
    for row in rows:
        deduped.setdefault(str(row["exclusion_id"]), row)
    batch = list(deduped.values())
    inserted = con.execute(
        """
        INSERT INTO paper_trading_exclusions BY NAME
        SELECT item.*
        FROM unnest(?) AS batch(item)
        WHERE NOT EXISTS (
            SELECT 1 FROM paper_trading_exclusions AS stored
            WHERE stored.exclusion_id = item.exclusion_id::UUID
        )
        RETURNING exclusion_id
        """,
        [batch],
    ).fetchall()
    return len(inserted)


def recover_paper_trading_exclusions(
    candidate: duckdb.DuckDBPyConnection,
    local_db: Path,
    repo: str,
) -> int:
    """Merge locally committed exclusion audit rows into a recovered remote snapshot."""
    escaped_path = str(local_db).replace("'", "''")
    candidate.execute(f"ATTACH '{escaped_path}' AS local_excl_history (READ_ONLY)")
    try:
        if not candidate.execute("""
            SELECT 1 FROM information_schema.tables
            WHERE table_catalog = 'local_excl_history' AND table_schema = 'main'
              AND table_name = 'paper_trading_exclusions'
        """).fetchone():
            return 0
        candidate.execute(
            """
            CREATE TEMP TABLE missing_paper_trading_exclusions AS
                SELECT * FROM local_excl_history.main.paper_trading_exclusions
                WHERE storage_repo = ?
                EXCEPT SELECT * FROM paper_trading_exclusions
            """,
            [repo],
        )
        count = int(
            candidate.execute("SELECT count(*) FROM missing_paper_trading_exclusions").fetchone()[0]
        )
        if count:
            if candidate.execute("""
                SELECT 1 FROM missing_paper_trading_exclusions
                SEMI JOIN paper_trading_exclusions USING (exclusion_id)
                LIMIT 1
            """).fetchone():
                raise duckdb.ConstraintException(
                    "La auditoría local de exclusiones difiere de un registro remoto."
                )
            candidate.execute(
                "INSERT INTO paper_trading_exclusions SELECT * FROM missing_paper_trading_exclusions"
            )
        return count
    finally:
        candidate.execute("DETACH local_excl_history")
