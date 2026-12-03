"""Centralized Paper Trading domain rules: NBA timezones, settlement, ROI/Yield, odds sources, and audit log.

Conventions documented for NBA Stats Paper Trading (Phase 0.2):
- Timestamps are persisted in UTC (naive UTC TIMESTAMP in DuckDB).
- NBA schedule dates ("jornadas") use America/New_York via stdlib zoneinfo (automatic EST/EDT).
  For "active NBA game day", a 04:00 ET rollover is used so games finishing after midnight ET
  remain associated with their schedule date.
- Single-pick settlement (1u flat stake by default):
  - OVER: actual > line -> WIN, actual < line -> LOSS, abs(actual - line) < 1e-6 -> PUSH
  - UNDER: actual < line -> WIN, actual > line -> LOSS, abs(actual - line) < 1e-6 -> PUSH
  - DNP (minutes <= 0 or player absent from a completed/ingested boxscore): VOID (profit 0.0)
  - Played (minutes > 0) with 0 in a stat: NOT DNP; settled normally as actual = 0.0.
  - Pending / in-progress / missing boxscore: remains PENDING (never prematurely VOID).
- Parlay settlement:
  - Leg outcomes: WIN, LOSS, PUSH, VOID, PENDING.
  - PUSH and VOID legs are excluded from effective_odds (factor 1.0); original combined_odds is preserved.
  - If any leg is LOSS, the parlay is economically LOSS (profit = -stake_units), but remaining
    PENDING legs continue to be graded as their boxscores arrive.
  - If no leg is LOSS and no leg is PENDING: WIN if >= 1 WIN leg (profit = stake * (effective_odds - 1)),
    else VOID (profit = 0.0).
  - Note: Same-Game Parlay (SGP) correlation/void rules vary by sportsbook; this paper-trading
    engine applies standard independent-leg re-pricing (effective_odds) and documents this limitation.
- Unified Performance Metrics:
  - Win Rate = wins / (wins + losses) * 100
  - ROI (economic outcome stake) = net_units / stake_win_loss * 100
  - Yield (settled stake incl. PUSH) = net_units / (stake_win_loss + stake_push) * 100
  - VOID legs/picks have 0.0 profit and are excluded from ROI/Yield/Win Rate denominators.
  - PENDING picks/parlays are excluded from all realized metrics.
"""

from __future__ import annotations

import re
import uuid
from datetime import UTC, date, datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import duckdb

from nba_stats.data.storage import STORAGE_WRITE_LOCK

# Process-wide lock serializing concurrent DuckDB/Paper Trading writes, migrations & snapshot capture.
PAPER_TRADING_WRITE_LOCK = STORAGE_WRITE_LOCK

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

EPSILON = 1e-6
FALLBACK_DECIMAL_ODDS = 1.87

ODDS_SOURCE_BOOKMAKER = "BOOKMAKER"
ODDS_SOURCE_ESTIMATED = "ESTIMATED_FALLBACK"
ODDS_SOURCE_THEORETICAL = "THEORETICAL"
ODDS_SOURCE_UNKNOWN = "UNKNOWN"

GRADING_METHOD_AUTO = "AUTO"
GRADING_METHOD_MANUAL = "MANUAL"
GRADING_METHOD_UNKNOWN = "UNKNOWN"

VALID_PICK_STATUSES = frozenset({"PENDING", "WIN", "LOSS", "PUSH", "VOID"})
VALID_PARLAY_LEG_STATUSES = frozenset({"PENDING", "WIN", "LOSS", "PUSH", "VOID"})
SETTLED_STATUSES = frozenset({"WIN", "LOSS", "PUSH", "VOID"})


# ---------------------------------------------------------------------------
# Timezone & NBA Schedule Date Helpers
# ---------------------------------------------------------------------------


def get_nba_tz() -> ZoneInfo | timezone:
    """Return America/New_York ZoneInfo (handling EST/EDT automatically)."""
    try:
        return ZoneInfo("America/New_York")
    except ZoneInfoNotFoundError:
        return timezone(timedelta(hours=-5))


def utc_now() -> datetime:
    """Return timezone-aware current UTC datetime."""
    return datetime.now(UTC)


def utc_now_naive() -> datetime:
    """Return naive UTC datetime suitable for DuckDB TIMESTAMP columns."""
    return datetime.now(UTC).replace(tzinfo=None)


def nba_now(now_utc: datetime | None = None) -> datetime:
    """Return current (or given) instant converted to America/New_York."""
    ref = now_utc if now_utc is not None else datetime.now(UTC)
    if ref.tzinfo is None:
        ref = ref.replace(tzinfo=UTC)
    return ref.astimezone(get_nba_tz())


def nba_calendar_date(now_utc: datetime | None = None) -> date:
    """Return the calendar date in America/New_York (no rollover)."""
    return nba_now(now_utc).date()


def nba_today(now_utc: datetime | None = None, rollover_hour_et: int = 4) -> date:
    """Return the active NBA schedule date in America/New_York.

    Shifts back `rollover_hour_et` hours (default 4h) so late-night games
    (e.g. 00:00–03:59 ET) still map to the ongoing NBA game day.
    """
    return (nba_now(now_utc) - timedelta(hours=rollover_hour_et)).date()


def event_nba_date(commence_time_iso: str) -> date | None:
    """Convert an ISO-8601 timestamp (typically UTC) to its NBA schedule date in America/New_York.

    Properly handles EST (-5) and EDT (-4) via zoneinfo instead of fixed offsets.
    """
    raw = (commence_time_iso or "").strip()
    if not raw:
        return None
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(get_nba_tz()).date()
    except ValueError:
        return None


def is_synthetic_game_id(game_id: str | None) -> bool:
    """Return True if a game_id is missing or a synthetic ESPN placeholder."""
    gid = str(game_id or "").strip()
    return (not gid) or gid.lower().startswith("espn_")


def parse_utc_timestamp(iso_str: str | None) -> datetime | None:
    """Parse an ISO-8601 timestamp string into a timezone-aware UTC datetime."""
    raw = (iso_str or "").strip()
    if not raw:
        return None
    try:
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        dt = datetime.fromisoformat(normalized)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except ValueError:
        return None


_IN_PROGRESS_STATUS_RE = re.compile(
    r"(\bq[1-4]\b|\b[1-4](st|nd|rd|th)\b|\bot\d*\b|\bhalf(time)?\b|\bend of\b|\bin progress\b|\blive\b)",
    re.IGNORECASE,
)
_FINISHED_STATUS_RE = re.compile(r"(\bfinal\b|\bft\b|\bcompleted\b)", re.IGNORECASE)
_POSTPONED_STATUS_RE = re.compile(
    r"(\bppd\b|\bpostponed\b|\bsuspended\b|\bcancel(l)?ed\b|\bdelayed\b|\brescheduled\b)",
    re.IGNORECASE,
)


def evaluate_pregame_eligibility(
    game: dict[str, Any],
    ref_date: date,
    now_utc: datetime | None = None,
) -> tuple[bool, str]:
    """Verify whether a game is strictly eligible for pre-game Paper Trading capture.

    Rejects:
    - Historical NBA dates (ref_date < nba_today(now_utc))
    - Finished, in-progress, or postponed/suspended/rescheduled games
    - Games whose verifiable UTC commence_time is missing/unparseable or already passed (now >= start)
    """
    now = now_utc if now_utc is not None else utc_now()
    if now.tzinfo is None:
        now = now.replace(tzinfo=UTC)

    if ref_date < nba_today(now):
        return False, "historical_date"

    game_state = str(game.get("game_state") or "").strip().lower()
    status_text = str(game.get("game_status") or "").strip()

    if game_state == "post" or _FINISHED_STATUS_RE.search(status_text):
        return False, "game_finished"
    if game_state == "in" or _IN_PROGRESS_STATUS_RE.search(status_text):
        return False, "game_in_progress"
    if game_state in ("postponed", "suspended", "canceled", "cancelled") or _POSTPONED_STATUS_RE.search(
        status_text
    ):
        return False, "game_postponed_or_suspended"

    start_utc = parse_utc_timestamp(
        game.get("commence_time_utc") or game.get("commence_time") or game.get("game_time_utc")
    )
    if start_utc is None:
        return False, "unknown_start_time"

    if now >= start_utc:
        return False, "game_already_started"

    return True, "eligible_pregame"


def is_game_finalized(con: duckdb.DuckDBPyConnection, game_id: str) -> bool:
    """Verify that a game in DuckDB has verifiable final-game evidence before settling picks.

    - Checks `player_game_logs` for any partial/unfinalized rows (`wl` not in {'W', 'L'}).
      If partial boxscore rows exist for `game_id`, ALWAYS returns False even if `games`
      contains positive scores.
    - If a row exists in `games` for `game_id`, it MUST have non-null final scores (> 0 combined).
      A row in `games` with NULL scores (e.g. postponed/suspended/in-progress) returns False.
    - If no row exists in `games`, requires at least one boxscore row in `player_game_logs`
      with an official final `wl` ('W' or 'L').
    """
    gid = str(game_id or "").strip()
    if not gid or is_synthetic_game_id(gid):
        return False

    log_stats = con.execute(
        """
        SELECT
            COUNT(*) AS total_rows,
            SUM(CASE WHEN UPPER(COALESCE(wl, '')) IN ('W', 'L') THEN 1 ELSE 0 END) AS final_rows
        FROM player_game_logs
        WHERE game_id = ?
        """,
        [gid],
    ).fetchone()
    total_log_rows = int(log_stats[0] or 0) if log_stats else 0
    final_log_rows = int(log_stats[1] or 0) if log_stats else 0

    # Any boxscore row without an official final W/L indicates a partial/in-progress boxscore
    if total_log_rows > 0 and final_log_rows < total_log_rows:
        return False

    game_row = con.execute(
        """
        SELECT home_pts, away_pts
        FROM games
        WHERE game_id = ?
        LIMIT 1
        """,
        [gid],
    ).fetchone()
    if game_row is not None:
        h_pts, a_pts = game_row[0], game_row[1]
        if h_pts is None or a_pts is None:
            return False
        return (float(h_pts) + float(a_pts)) > 0.0

    return final_log_rows > 0


def classify_parlay_odds_source(legs: list[dict[str, Any]]) -> str:
    """Classify the odds provenance of a parlay from its legs without mutating original odds."""
    if not legs:
        return ODDS_SOURCE_UNKNOWN
    sources = [str(lg.get("odds_source") or "").strip().upper() for lg in legs]
    if any(s == ODDS_SOURCE_ESTIMATED for s in sources):
        return ODDS_SOURCE_ESTIMATED
    if all(s == ODDS_SOURCE_BOOKMAKER for s in sources):
        return ODDS_SOURCE_THEORETICAL
    return ODDS_SOURCE_UNKNOWN


def compute_odds_transparency(records: list[dict[str, Any]]) -> dict[str, Any]:
    """Summarize odds provenance counts and explicit flags for ROI transparency."""
    bookmaker_count = 0
    estimated_count = 0
    theoretical_count = 0
    unknown_count = 0
    for rec in records:
        src = str(rec.get("odds_source") or ODDS_SOURCE_UNKNOWN).upper()
        if src == ODDS_SOURCE_BOOKMAKER:
            bookmaker_count += 1
        elif src == ODDS_SOURCE_ESTIMATED:
            estimated_count += 1
        elif src == ODDS_SOURCE_THEORETICAL:
            theoretical_count += 1
        else:
            unknown_count += 1
    return {
        "bookmaker_count": bookmaker_count,
        "estimated_count": estimated_count,
        "theoretical_count": theoretical_count,
        "unknown_count": unknown_count,
        "includes_estimated_odds": estimated_count > 0,
        "includes_unknown_odds": unknown_count > 0,
    }


# ---------------------------------------------------------------------------
# Odds Source Resolution
# ---------------------------------------------------------------------------


def resolve_odds_with_source(
    raw_odds: float | None,
    fallback: float = FALLBACK_DECIMAL_ODDS,
) -> tuple[float, str]:
    """Return (decimal_odds, odds_source) distinguishing observed bookmaker odds from fallback."""
    if raw_odds is not None:
        try:
            val = float(raw_odds)
            if val > 1.01:
                return round(val, 3), ODDS_SOURCE_BOOKMAKER
        except (TypeError, ValueError):
            pass
    return round(float(fallback), 3), ODDS_SOURCE_ESTIMATED


# ---------------------------------------------------------------------------
# Unified Settlement Logic
# ---------------------------------------------------------------------------


def is_dnp(minutes_played: float | None) -> bool:
    """Return True if a player did not participate (minutes <= 0 or missing)."""
    if minutes_played is None:
        return True
    return float(minutes_played) <= 0.0


def extract_stat_value(
    stat: str,
    *,
    min_played: float = 0.0,
    pts: float = 0.0,
    reb: float = 0.0,
    ast: float = 0.0,
    stl: float = 0.0,
    blk: float = 0.0,
    tov: float = 0.0,
    fg3m: float = 0.0,
) -> float:
    """Extract and round the target stat value from boxscore components."""
    stat_key = str(stat).strip().lower()
    mapping = {
        "min": float(min_played),
        "pts": float(pts),
        "reb": float(reb),
        "ast": float(ast),
        "pra": float(pts) + float(reb) + float(ast),
        "pr": float(pts) + float(reb),
        "pa": float(pts) + float(ast),
        "ra": float(reb) + float(ast),
        "stl": float(stl),
        "blk": float(blk),
        "tov": float(tov),
        "fg3m": float(fg3m),
    }
    return round(mapping.get(stat_key, 0.0), 2)


def settle_pick_outcome(side: str, line: float, actual_value: float) -> str:
    """Settle a single OVER/UNDER outcome given an observed stat value (for a player who played).

    Returns 'WIN', 'LOSS', or 'PUSH'.
    """
    side_u = str(side).strip().upper()
    line_f = float(line)
    actual_f = float(actual_value)

    if abs(actual_f - line_f) < EPSILON:
        return "PUSH"
    if side_u == "OVER":
        return "WIN" if actual_f > line_f else "LOSS"
    if side_u == "UNDER":
        return "WIN" if actual_f < line_f else "LOSS"
    raise ValueError(f"Lado inválido: {side}")


def compute_pick_profit(
    status: str,
    odds_decimal: float,
    stake: float = 1.0,
) -> float | None:
    """Compute realized profit_units for a single pick."""
    st = str(status).strip().upper()
    stake_f = float(stake)
    odds_f = float(odds_decimal)

    if st == "PENDING":
        return None
    if st == "WIN":
        return round(stake_f * (odds_f - 1.0), 4)
    if st == "LOSS":
        return round(-stake_f, 4)
    if st in ("PUSH", "VOID"):
        return 0.0
    raise ValueError(f"Estado inválido: {status}")


def evaluate_parlay_legs(
    legs: list[dict[str, Any]],
    stake_units: float,
) -> dict[str, Any]:
    """Compute aggregate parlay counts, effective odds, status, and profit from leg states.

    - PUSH and VOID legs both reduce effective_odds (factor 1.0) and count toward legs_void
      for backwards compatibility with tracked_parlays.legs_void, while legs_push is also reported.
    - Original combined_odds on the parlay record is never mutated.
    - If any leg is LOSS, parlay status is LOSS and profit is -stake_units even while other legs
      are still PENDING.
    """
    l_won = sum(1 for lg in legs if lg.get("status") == "WIN")
    l_lost = sum(1 for lg in legs if lg.get("status") == "LOSS")
    l_push = sum(1 for lg in legs if lg.get("status") == "PUSH")
    l_void_only = sum(1 for lg in legs if lg.get("status") == "VOID")
    l_void_compat = l_void_only + l_push
    l_pending = sum(1 for lg in legs if lg.get("status") in (None, "PENDING"))

    eff_odds = 1.0
    for lg in legs:
        if lg.get("status") not in ("VOID", "PUSH"):
            eff_odds *= max(1.01, float(lg["odds_decimal"]))
    eff_odds = round(eff_odds, 2)

    stake = float(stake_units or 1.0)
    status = "PENDING"
    profit: float | None = None

    if l_lost > 0:
        status = "LOSS"
        profit = round(-stake, 2)
    elif l_pending == 0:
        if l_won > 0:
            status = "WIN"
            profit = round(stake * (eff_odds - 1.0), 2)
        else:
            status = "VOID"
            profit = 0.0

    return {
        "status": status,
        "legs_won": l_won,
        "legs_lost": l_lost,
        "legs_push": l_push,
        "legs_void": l_void_compat,
        "legs_pending": l_pending,
        "legs_total": len(legs),
        "effective_odds": eff_odds,
        "profit_units": profit,
    }


# ---------------------------------------------------------------------------
# Unified Performance Metrics (Single Picks & Parlays)
# ---------------------------------------------------------------------------


def summarize_performance(
    records: list[dict[str, Any]],
    *,
    default_stake: float = 1.0,
) -> dict[str, Any]:
    """Compute unified Win Rate, ROI, Yield, stakes, and net units for picks or parlays.

    Definitions:
    - Excludes PENDING records from all realized metrics (including net_units).
    - VOID records have 0 profit and 0 risk stake (excluded from Win Rate, ROI, and Yield denominators).
    - Win Rate = wins / (wins + losses) * 100
    - ROI = net_units / stake_win_loss * 100  (economic outcome stake)
    - Yield = net_units / (stake_win_loss + stake_push) * 100  (settled stake incl. PUSH)
    """
    wins = 0
    losses = 0
    pushes = 0
    voids = 0
    pending = 0
    stake_win_loss = 0.0
    stake_push = 0.0
    net_units_raw = 0.0

    for rec in records:
        st = str(rec.get("status") or "PENDING").upper()
        stake = float(rec.get("stake_units") if rec.get("stake_units") is not None else default_stake)
        if st == "WIN":
            wins += 1
            stake_win_loss += stake
            net_units_raw += float(rec.get("profit_units") or 0.0)
        elif st == "LOSS":
            losses += 1
            stake_win_loss += stake
            net_units_raw += float(rec.get("profit_units") or 0.0)
        elif st == "PUSH":
            pushes += 1
            stake_push += stake
            net_units_raw += float(rec.get("profit_units") or 0.0)
        elif st == "VOID":
            voids += 1
            net_units_raw += float(rec.get("profit_units") or 0.0)
        else:
            pending += 1

    decided = wins + losses
    stake_wl_r = round(stake_win_loss, 2)
    stake_push_r = round(stake_push, 2)
    stake_settled_r = round(stake_win_loss + stake_push, 2)
    net_units = round(net_units_raw, 2)

    win_rate = round((wins / decided) * 100.0, 1) if decided > 0 else None
    roi_pct = round((net_units_raw / stake_win_loss) * 100.0, 1) if stake_win_loss > 0 else None
    yield_pct = (
        round((net_units_raw / (stake_win_loss + stake_push)) * 100.0, 1)
        if (stake_win_loss + stake_push) > 0
        else None
    )

    return {
        "total": len(records),
        "wins": wins,
        "losses": losses,
        "pushes": pushes,
        "voids": voids,
        "pending": pending,
        "stake_win_loss": stake_wl_r,
        "stake_push": stake_push_r,
        "stake_settled": stake_settled_r,
        "win_rate_pct": win_rate,
        "roi_pct": roi_pct,
        "yield_pct": yield_pct,
        "net_units": net_units,
    }


# ---------------------------------------------------------------------------
# Append-Only Grading Audit Log
# ---------------------------------------------------------------------------


def record_grading_audit(
    con: duckdb.DuckDBPyConnection,
    *,
    entity_type: str,
    entity_id: str,
    action: str,
    actor_role: str,
    prev_status: str | None,
    new_status: str | None,
    prev_actual_value: float | None = None,
    new_actual_value: float | None = None,
    prev_profit_units: float | None = None,
    new_profit_units: float | None = None,
    prev_grading_method: str | None = None,
    new_grading_method: str | None = None,
    sub_entity_id: str | None = None,
    note: str | None = None,
    created_at: datetime | None = None,
) -> str:
    """Append an immutable audit record to grading_audit_log."""
    audit_id = f"aud_{uuid.uuid4().hex[:16]}"
    ts = created_at if created_at is not None else utc_now_naive()
    con.execute(
        """
        INSERT INTO grading_audit_log (
            audit_id, entity_type, entity_id, sub_entity_id, action, actor_role,
            prev_status, new_status, prev_actual_value, new_actual_value,
            prev_profit_units, new_profit_units, prev_grading_method, new_grading_method,
            note, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        [
            audit_id,
            entity_type,
            entity_id,
            sub_entity_id,
            action,
            actor_role,
            prev_status,
            new_status,
            prev_actual_value,
            new_actual_value,
            prev_profit_units,
            new_profit_units,
            prev_grading_method,
            new_grading_method,
            note,
            ts,
        ],
    )
    return audit_id
