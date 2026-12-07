"""Automated NBA Player Props fetcher (The Odds API), pick tracker, and Win Rate/ROI grader."""

from __future__ import annotations

import hashlib
import inspect
import logging
import threading
import time
import uuid
from collections.abc import Callable
from contextlib import suppress
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import requests

from nba_stats.api.cache_control import (
    OddsCreditBudget,
    OddsQuotaRequest,
    SingleFlightGroup,
    get_usage_telemetry,
    sanitize_secret_text,
)
from nba_stats.api.injuries import (
    ESPN_TO_NBA_ABBR,
    InjuryService,
    compute_injuries_fingerprint,
    normalize_name,
)
from nba_stats.api.paper_trading import (
    EPSILON,
    GRADING_METHOD_AUTO,
    GRADING_METHOD_MANUAL,
    GRADING_METHOD_UNKNOWN,
    PAPER_TRADING_WRITE_LOCK,
    compute_odds_transparency,
    compute_pick_profit,
    event_nba_date,
    extract_stat_value,
    is_dnp,
    is_game_finalized,
    is_synthetic_game_id,
    nba_today,
    record_grading_audit,
    resolve_odds_with_source,
    settle_pick_outcome,
    summarize_performance,
    utc_now,
    utc_now_naive,
)
from nba_stats.api.slate import SlateService
from nba_stats.data.historical_context import HistoryBoundary, warehouse_history
from nba_stats.data.odds_history import (
    append_observations,
    parse_observations,
    publish_availability,
)
from nba_stats.data.prediction_history import (
    STAT_TO_ODDS_MARKET,
    _canonical_json,
    append_prediction_market_bindings,
    deterministic_binding_id,
    resolve_exact_odds_reference,
)
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import (
    IdempotencyContext,
    check_idempotency_in_tx,
    record_idempotency_in_tx,
)
from nba_stats.data.temporal_integrity import (
    append_paper_trading_exclusions,
    build_exclusion_record,
    evaluate_game_pregame_policy,
)
from nba_stats.simulator.what_if import WhatIfSimulator

logger = logging.getLogger(__name__)

ODDS_API_BASE = "https://api.the-odds-api.com/v4/sports/basketball_nba"
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"

MARKET_TO_STAT: dict[str, str] = {
    "player_points": "pts",
    "player_rebounds": "reb",
    "player_assists": "ast",
    "player_rebounds_assists": "ra",
    "player_points_rebounds": "pr",
    "player_points_assists": "pa",
    "player_points_rebounds_assists": "pra",
    "player_threes": "fg3m",
    "player_blocks": "blk",
    "player_turnovers": "tov",
}

# Credit-saver default: 4 core markets (PTS + AST + RA + PRA -> 4 credits/game)
SAVER_MARKETS: tuple[str, ...] = (
    "player_points",
    "player_assists",
    "player_rebounds_assists",
    "player_points_rebounds_assists",
)

FULL_MARKETS: tuple[str, ...] = (
    "player_points",
    "player_rebounds",
    "player_assists",
    "player_rebounds_assists",
    "player_points_rebounds",
    "player_points_assists",
    "player_points_rebounds_assists",
    "player_threes",
    "player_blocks",
    "player_turnovers",
)

DEFAULT_MARKETS: tuple[str, ...] = SAVER_MARKETS
ODDS_EVENTS_TTL_SECONDS = 300
ODDS_NO_OFFER_RETRY_SECONDS = 300

PREFERRED_BOOKMAKERS: tuple[str, ...] = (
    "fanduel",
    "draftkings",
    "betmgm",
    "caesars",
    "betrivers",
)

# Minimum |edge| per stat required to auto-register a pick
DEFAULT_MIN_EDGE_BY_STAT: dict[str, float] = {
    "pra": 3.5,
    "pr": 2.5,
    "pa": 2.8,
    "pts": 1.8,
    "ra": 1.5,
    "reb": 1.2,
    "ast": 1.0,
    "fg3m": 0.6,
    "blk": 0.4,
    "tov": 0.5,
}

# Stats excluded from automated paper-trading tracking (non-ML heuristic or high-noise low-volume)
AUTO_TRACK_EXCLUDED_STATS: frozenset[str] = frozenset({"fg3m", "blk"})


class OddsService:
    """Manages The Odds API prop lines, DuckDB caching, auto-pick snapshots, and grading."""

    def __init__(
        self,
        duckdb_path: Path,
        api_key: str | None = None,
        *,
        min_remaining_credits: int = 25,
        budget_hard_stop: bool = True,
        lines_ttl_today_seconds: int = 3600,
        lines_ttl_upcoming_seconds: int = 10_800,
        game_odds_ttl_today_seconds: int = 1800,
        game_odds_ttl_upcoming_seconds: int = 7200,
        board_cache_ttl_seconds: int = 900,
    ) -> None:
        self.duckdb_path = duckdb_path
        self.api_key = (api_key or "").strip() or None
        self.requests_remaining: int | None = None
        self.requests_used: int | None = None
        self.last_request_cost: int | None = None
        self.lines_ttl_today_seconds = max(60, int(lines_ttl_today_seconds))
        self.lines_ttl_upcoming_seconds = max(60, int(lines_ttl_upcoming_seconds))
        self.game_odds_ttl_today_seconds = max(60, int(game_odds_ttl_today_seconds))
        self.game_odds_ttl_upcoming_seconds = max(60, int(game_odds_ttl_upcoming_seconds))
        self.board_cache_ttl_seconds = max(60, int(board_cache_ttl_seconds))
        self.budget = OddsCreditBudget(
            min_remaining=min_remaining_credits,
            hard_stop_enabled=budget_hard_stop,
        )
        self._board_cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._board_cache_lock = threading.RLock()
        self._lines_flight = SingleFlightGroup(wait_timeout_seconds=45.0)
        self._game_odds_flight = SingleFlightGroup(wait_timeout_seconds=25.0)
        self._board_flight = SingleFlightGroup(wait_timeout_seconds=60.0)
        self._last_lines_meta: dict[date, dict[str, Any]] = {}
        self._events_cache: tuple[float, list[dict[str, Any]]] | None = None
        self._no_offer_until: dict[tuple[date, str, str], float] = {}
        self._lines_cache_lock = threading.Lock()
        self._thread_local = threading.local()
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self.history_storage_repo: str | None = None
        self.on_history_commit: Callable[[], None] | None = None

    def _sanitize_error(self, exc: BaseException) -> str:
        return sanitize_secret_text(str(exc), self.api_key)

    def clear_board_cache(self) -> None:
        with self._board_cache_lock:
            self._board_cache.clear()

    def cache_info(self) -> dict[str, Any]:
        with self._board_cache_lock:
            board_entries = len(self._board_cache)
        return {
            "board_cache_entries": board_entries,
            "board_cache_ttl_seconds": self.board_cache_ttl_seconds,
            "lines_ttl_today_seconds": self.lines_ttl_today_seconds,
            "lines_ttl_upcoming_seconds": self.lines_ttl_upcoming_seconds,
            "game_odds_ttl_today_seconds": self.game_odds_ttl_today_seconds,
            "game_odds_ttl_upcoming_seconds": self.game_odds_ttl_upcoming_seconds,
        }

    def _connect_rw(self) -> duckdb.DuckDBPyConnection:
        con = duckdb.connect(str(self.duckdb_path))
        if not self._schema_ready:
            with self._schema_lock:
                if not self._schema_ready:
                    init_schema(con)
                    self._schema_ready = True
        return con

    def _update_quota_headers(
        self,
        resp: requests.Response,
        *,
        operation: str = "odds_api",
        request: OddsQuotaRequest,
    ) -> None:
        updated = self.budget.update_from_headers(
            resp.headers,
            operation=operation,
            request=request,
        )
        self._update_quota_summary(updated)

    def _update_quota_summary(self, updated: dict[str, int | None]) -> None:
        if updated["requests_remaining"] is not None:
            self.requests_remaining = updated["requests_remaining"]
        if updated["requests_used"] is not None:
            self.requests_used = updated["requests_used"]
        if updated["last_request_cost"] is not None:
            self.last_request_cost = updated["last_request_cost"]

    def _fetch_events(self) -> list[dict[str, Any]]:
        """List upcoming NBA events from The Odds API (costs 0 credits)."""
        if not self.api_key:
            raise ValueError("Falta configurar THE_ODDS_API_KEY en el archivo .env.")
        telemetry = get_usage_telemetry()
        t0 = time.perf_counter()
        quota_request = self.budget.begin_request()
        try:
            resp = requests.get(
                f"{ODDS_API_BASE}/events",
                params={"apiKey": self.api_key},
                timeout=12,
            )
            self._update_quota_headers(resp, operation="list_events", request=quota_request)
            resp.raise_for_status()
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=True,
            )
            data = resp.json()
            return data if isinstance(data, list) else []
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            is_429 = status == 429
            safe_msg = self._sanitize_error(exc)
            if is_429:
                self.budget.record_rate_limited("list_events")
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                rate_limited=is_429,
                error=safe_msg,
            )
            raise requests.HTTPError(safe_msg, response=exc.response) from None
        except requests.Timeout as exc:
            safe_msg = self._sanitize_error(exc)
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out=True,
                error=safe_msg,
            )
            raise requests.Timeout(safe_msg) from None
        except requests.RequestException as exc:
            safe_msg = self._sanitize_error(exc)
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out=False,
                error=safe_msg,
            )
            raise requests.RequestException(safe_msg) from None
        except Exception as exc:  # noqa: BLE001
            safe_msg = self._sanitize_error(exc)
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out=False,
                error=safe_msg,
            )
            raise RuntimeError(safe_msg) from None

    def _fetch_event_props(
        self,
        event_id: str,
        markets: tuple[str, ...] = DEFAULT_MARKETS,
    ) -> dict[str, Any]:
        """Fetch player prop lines for a single NBA event (US books, decimal odds)."""
        if not self.api_key:
            raise ValueError("Falta configurar THE_ODDS_API_KEY en el archivo .env.")
        telemetry = get_usage_telemetry()
        t0 = time.perf_counter()
        self._thread_local.last_response_headers = None
        try:
            resp = requests.get(
                f"{ODDS_API_BASE}/events/{event_id}/odds",
                params={
                    "apiKey": self.api_key,
                    "regions": "us",
                    "markets": ",".join(markets),
                    "oddsFormat": "decimal",
                },
                timeout=15,
            )
            self._thread_local.last_response_headers = resp.headers
            resp.raise_for_status()
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=True,
            )
            return resp.json()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            is_429 = status == 429
            safe_msg = self._sanitize_error(exc)
            if is_429:
                self.budget.record_rate_limited(f"event_props:{event_id}")
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                rate_limited=is_429,
                error=safe_msg,
            )
            raise requests.HTTPError(safe_msg, response=exc.response) from None
        except requests.Timeout as exc:
            safe_msg = self._sanitize_error(exc)
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out=True,
                error=safe_msg,
            )
            raise requests.Timeout(safe_msg) from None
        except requests.RequestException as exc:
            safe_msg = self._sanitize_error(exc)
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out=False,
                error=safe_msg,
            )
            raise requests.RequestException(safe_msg) from None
        except Exception as exc:  # noqa: BLE001
            safe_msg = self._sanitize_error(exc)
            telemetry.record_request(
                "the_odds_api",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out=False,
                error=safe_msg,
            )
            raise RuntimeError(safe_msg) from None

    def _fetch_espn_game_odds(self, target_date: date) -> list[tuple[Any, ...]]:
        """Fetch 100% FREE NBA game spreads & totals from ESPN public scoreboard JSON (0 credits)."""
        resp = requests.get(
            ESPN_SCOREBOARD_URL,
            params={"dates": target_date.strftime("%Y%m%d")},
            timeout=10,
        )
        resp.raise_for_status()
        payload = resp.json()
        now_ts = utc_now_naive()
        rows: list[tuple[Any, ...]] = []

        for ev in payload.get("events") or []:
            comps = ev.get("competitions") or []
            if not comps:
                continue
            comp = comps[0]
            competitors = comp.get("competitors") or []
            home_abbr = ""
            away_abbr = ""
            for c in competitors:
                raw_abbr = str((c.get("team") or {}).get("abbreviation") or "").upper()
                nba_abbr = ESPN_TO_NBA_ABBR.get(raw_abbr, raw_abbr)
                if c.get("homeAway") == "home":
                    home_abbr = nba_abbr
                elif c.get("homeAway") == "away":
                    away_abbr = nba_abbr
            if not home_abbr or not away_abbr:
                continue

            odds_list = comp.get("odds") or []
            if not odds_list:
                continue
            od = odds_list[0]
            provider = str((od.get("provider") or {}).get("name") or "ESPN").strip()
            total_val = od.get("overUnder")
            total_points = float(total_val) if total_val is not None else None

            spread_home: float | None = None
            spread_away: float | None = None
            raw_spread = od.get("spread")
            if raw_spread is not None:
                # ESPN `spread` is from the home team's perspective (negative = home favorite)
                spread_home = float(raw_spread)
                spread_away = round(-spread_home, 1)

            if spread_home is not None or total_points is not None:
                rows.append(
                    (
                        target_date,
                        f"{away_abbr}@{home_abbr}",
                        home_abbr,
                        away_abbr,
                        provider,
                        spread_home,
                        spread_away,
                        total_points,
                        now_ts,
                    )
                )
        return rows

    def _game_odds_ttl_for_date(self, target_date: date) -> int | None:
        today = nba_today()
        if target_date < today:
            return None  # Historical dates: never auto-refresh
        if target_date == today:
            return self.game_odds_ttl_today_seconds
        return self.game_odds_ttl_upcoming_seconds

    def _lines_ttl_for_date(self, target_date: date) -> int | None:
        today = nba_today()
        if target_date < today:
            return None  # Historical dates: never auto-refresh paid lines
        if target_date == today:
            return self.lines_ttl_today_seconds
        return self.lines_ttl_upcoming_seconds

    def _cache_shared_espn_game_odds(self, target_date: date, rows: list[tuple[Any, ...]]) -> int:
        if not rows:
            return 0
        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            con.executemany(
                """
                INSERT OR REPLACE INTO game_odds (
                    game_date, event_id, home_team, away_team, bookmaker,
                    spread_home, spread_away, total_points, fetched_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                rows,
            )
        return len(rows)

    def fetch_and_cache_game_odds(
        self,
        target_date: date,
        force_refresh: bool = False,
    ) -> int:
        """Fetch and cache FREE Vegas spreads & totals from ESPN in DuckDB game_odds (0 credits).

        Uses single-flight coalescing, differentiated TTL, and stale-if-error preservation.
        """
        telemetry = get_usage_telemetry()
        ttl = self._game_odds_ttl_for_date(target_date)
        with self._connect_rw() as con:
            row = con.execute(
                "SELECT COUNT(*), MAX(fetched_at) FROM game_odds WHERE game_date = ?",
                [target_date],
            ).fetchone()
            existing = int(row[0]) if row else 0
            last_fetched = row[1] if row else None

        if existing > 0 and not force_refresh:
            if ttl is None:
                telemetry.record_cache_hit("espn_scoreboard")
                return existing
            if isinstance(last_fetched, datetime):
                age_s = max(0.0, (utc_now_naive() - last_fetched).total_seconds())
                if age_s < ttl:
                    telemetry.record_cache_hit("espn_scoreboard")
                    return existing
            else:
                telemetry.record_cache_hit("espn_scoreboard")
                return existing

        if ttl is None and not force_refresh:
            return existing

        flight_key = f"game_odds:{target_date.isoformat()}:{'force' if force_refresh else 'normal'}"

        def _do_fetch() -> int:
            t0 = time.perf_counter()
            try:
                rows = self._fetch_espn_game_odds(target_date)
                telemetry.record_request(
                    "espn_scoreboard",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    ok=True,
                )
            except Exception as exc:  # noqa: BLE001
                telemetry.record_request(
                    "espn_scoreboard",
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    ok=False,
                    timed_out=isinstance(exc, requests.Timeout),
                    error=str(exc),
                )
                logger.warning("Failed fetching free ESPN game spreads/totals: %s", exc)
                if existing > 0:
                    telemetry.record_stale_served("espn_scoreboard")
                return existing

            if rows:
                with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
                    con.executemany(
                        """
                        INSERT OR REPLACE INTO game_odds (
                            game_date, event_id, home_team, away_team, bookmaker,
                            spread_home, spread_away, total_points, fetched_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows,
                    )
                return len(rows)
            # Empty response never invalidates existing cached spreads/totals
            return existing

        count, _dedup = self._game_odds_flight.do(
            flight_key,
            _do_fetch,
            on_dedup=lambda: telemetry.record_deduplicated("espn_scoreboard"),
        )
        return count

    def get_game_odds_for_date(self, target_date: date) -> dict[str, dict[str, Any]]:
        """Return cached spreads & totals indexed by event_id AND 'AWAY@HOME' abbreviation key."""
        with self._connect_rw() as con:
            rows = con.execute(
                """
                SELECT event_id, home_team, away_team, bookmaker, spread_home, spread_away, total_points
                FROM game_odds
                WHERE game_date = ?
                """,
                [target_date],
            ).fetchall()
        by_key: dict[str, dict[str, Any]] = {}
        for r in rows:
            rec = {
                "event_id": str(r[0]),
                "home_team": str(r[1]),
                "away_team": str(r[2]),
                "bookmaker": str(r[3]),
                "spread_home": float(r[4]) if r[4] is not None else None,
                "spread_away": float(r[5]) if r[5] is not None else None,
                "total_points": float(r[6]) if r[6] is not None else None,
            }
            by_key[rec["event_id"]] = rec
            by_key[f"{rec['away_team']}@{rec['home_team']}"] = rec
        return by_key

    def _event_local_date(self, commence_time_iso: str) -> date | None:
        """Convert UTC ISO commence_time to US Eastern NBA schedule date via zoneinfo (EST/EDT)."""
        return event_nba_date(commence_time_iso)

    def get_lines_freshness(self, target_date: date) -> dict[str, Any]:
        """Inspect DuckDB prop_lines freshness metadata for target_date."""
        with self._connect_rw() as con:
            row = con.execute(
                "SELECT COUNT(*), MAX(fetched_at) FROM prop_lines WHERE game_date = ?",
                [target_date],
            ).fetchone()
        cnt = int(row[0]) if row else 0
        last_fetched = row[1] if row else None
        age_seconds: float | None = None
        fetched_at_iso: str | None = None
        if isinstance(last_fetched, datetime):
            age_seconds = round(max(0.0, (utc_now_naive() - last_fetched).total_seconds()), 1)
            fetched_at_iso = last_fetched.replace(tzinfo=UTC).isoformat()

        ttl = self._lines_ttl_for_date(target_date)
        last_meta = self._last_lines_meta.get(target_date) or {}
        if cnt == 0:
            freshness = "unavailable"
            stale = True
        elif last_meta.get("partial"):
            freshness = "partial"
            stale = bool(ttl is not None and age_seconds is not None and age_seconds >= ttl)
        elif ttl is not None and age_seconds is not None and age_seconds >= ttl:
            freshness = "stale"
            stale = True
        else:
            freshness = "fresh"
            stale = False

        return {
            "count": cnt,
            "fetched_at": fetched_at_iso,
            "age_seconds": age_seconds,
            "ttl_seconds": ttl,
            "freshness": freshness,
            "stale": stale,
            "partial": bool(last_meta.get("partial", False)),
            "budget_blocked": bool(last_meta.get("budget_blocked", False)),
            "rate_limited": bool(last_meta.get("rate_limited", False)),
        }

    def _inspect_cached_market_coverage(
        self, target_date: date,
    ) -> tuple[int, dict[tuple[str, str], datetime]]:
        """Return the row count and latest complete quote per event and stat."""
        with self._connect_rw() as con:
            rows = con.execute(
                """
                SELECT event_id, stat, COUNT(*),
                       MAX(fetched_at) FILTER (WHERE over_odds IS NOT NULL AND under_odds IS NOT NULL)
                FROM prop_lines WHERE game_date = ? GROUP BY event_id, stat
                """,
                [target_date],
            ).fetchall()
        return sum(row[2] for row in rows), {
            (row[0], row[1]): row[3] for row in rows if row[3] is not None
        }

    def _list_prop_events(self, force_refresh: bool) -> list[dict[str, Any]]:
        def fetch() -> list[dict[str, Any]]:
            if not force_refresh and self._events_cache is not None:
                expires_at, cached = self._events_cache
                if time.monotonic() < expires_at:
                    return cached
            events = self._fetch_events()
            self._events_cache = (time.monotonic() + ODDS_EVENTS_TTL_SECONDS, events)
            return events

        events, _ = self._lines_flight.do(f"events:{force_refresh}", fetch)
        return events

    def fetch_and_cache_lines(
        self,
        target_date: date,
        markets: tuple[str, ...] = DEFAULT_MARKETS,
        force_refresh: bool = False,
    ) -> tuple[int, bool]:
        """Fetch prop lines for target_date from The Odds API and persist in DuckDB prop_lines.

        Guarantees (Fase 0.5):
        - Single-flight coalescing avoids duplicate paid calls under concurrency.
        - Per-market coverage & differentiated TTL (e.g. upgrading saver -> full fetches missing markets).
        - Conservative OddsCreditBudget guard with unreconciled-spend tracking on missing headers/timeouts.
        - HTTP 429 aborts the event loop immediately without retry storms.
        - Outcomes grouped per (player, threshold) so quotes never cross thresholds.
        - Partial/empty 200 responses preserve existing valid quotes and their original observation timestamps.
        - All error logs/telemetry/exceptions are sanitized so API keys are never exposed.

        Returns (num_lines_available, used_cache).
        """
        telemetry = get_usage_telemetry()
        ttl = self._lines_ttl_for_date(target_date)
        flight_key = f"lines:{target_date.isoformat()}:{','.join(sorted(markets))}:{force_refresh}"

        def _do_fetch() -> tuple[int, bool]:
            cur_cnt, coverage = self._inspect_cached_market_coverage(target_date)
            if not force_refresh and (ttl is None or (cur_cnt > 0 and not self.api_key)):
                telemetry.record_cache_hit("the_odds_api")
                return cur_cnt, True

            try:
                events = self._list_prop_events(force_refresh)
            except requests.RequestException as exc:
                safe_err = self._sanitize_error(exc)
                logger.warning("Failed listing events from The Odds API: %s", safe_err)
                if cur_cnt > 0:
                    telemetry.record_stale_served("the_odds_api")
                    self._last_lines_meta[target_date] = {
                        "partial": False,
                        "budget_blocked": False,
                        "rate_limited": bool(
                            isinstance(exc, requests.HTTPError)
                            and exc.response is not None
                            and exc.response.status_code == 429
                        ),
                    }
                    return cur_cnt, True
                raise

            now_ts = utc_now_naive()
            now_mono = time.monotonic()
            with self._lines_cache_lock:
                self._no_offer_until = {
                    key: expires for key, expires in self._no_offer_until.items() if expires > now_mono
                }
                no_offer = set(self._no_offer_until)
            event_requests: list[tuple[dict[str, Any], tuple[str, ...]]] = []
            missing_event_markets: set[tuple[str, str]] = set()
            for ev in events:
                event_id = str(ev.get("id") or "")
                if not event_id or self._event_local_date(str(ev.get("commence_time") or "")) != target_date:
                    continue
                needed: list[str] = []
                for market in markets:
                    stat = MARKET_TO_STAT.get(market)
                    if stat is None:
                        continue
                    if not force_refresh and (target_date, event_id, market) in no_offer:
                        missing_event_markets.add((event_id, market))
                        continue
                    observed_at = coverage.get((event_id, stat))
                    if force_refresh or observed_at is None or (
                        ttl is not None and (now_ts - observed_at).total_seconds() >= ttl
                    ):
                        needed.append(market)
                if needed:
                    event_requests.append((ev, tuple(needed)))
            if not force_refresh and not event_requests:
                telemetry.record_cache_hit("the_odds_api")
                return cur_cnt, True

            telemetry.record_cache_miss("the_odds_api")
            candidate_rows: list[tuple[Any, ...]] = []
            observations: list[dict[str, Any]] = []
            events_expected = len(event_requests)
            events_fetched = 0
            events_failed = 0
            budget_blocked = False
            rate_limited = False
            had_incomplete_selection = False

            for ev, fetch_markets in event_requests:
                event_id = str(ev["id"])
                home_team = str(ev.get("home_team") or "")
                away_team = str(ev.get("away_team") or "")
                estimated_cost_per_event = len(fetch_markets)
                allowed, reject_reason = self.budget.try_reserve(
                    estimated_cost_per_event,
                    operation=f"event_props:{event_id}",
                )
                if not allowed:
                    logger.warning(
                        "Stopping Odds API prop fetch for %s (%s): %s",
                        target_date,
                        event_id,
                        reject_reason,
                    )
                    budget_blocked = True
                    break

                self._thread_local.last_response_headers = None
                quota_request = self.budget.begin_request()
                try:
                    odds_payload = self._fetch_event_props(event_id, markets=fetch_markets)
                    received_at = utc_now()
                    capture_id = str(uuid.uuid4())
                    events_fetched += 1
                except requests.HTTPError as exc:
                    events_failed += 1
                    status_code = exc.response.status_code if exc.response is not None else None
                    logger.warning(
                        "HTTP %s fetching props for event %s: %s",
                        status_code,
                        event_id,
                        self._sanitize_error(exc),
                    )
                    if status_code == 429:
                        rate_limited = True
                        break
                    continue
                except requests.RequestException as exc:
                    events_failed += 1
                    logger.warning(
                        "Failed fetching props for event %s: %s",
                        event_id,
                        self._sanitize_error(exc),
                    )
                    continue
                finally:
                    updated = self.budget.reconcile_reservation(
                        estimated_cost_per_event,
                        headers=getattr(self._thread_local, "last_response_headers", None),
                        consumed_uncertain=True,
                        operation=f"event_props:{event_id}",
                        request=quota_request,
                    )
                    self._update_quota_summary(updated)

                bookmakers = odds_payload.get("bookmakers")
                if not isinstance(bookmakers, list):
                    events_failed += 1
                    continue
                event_observations = parse_observations(
                    odds_payload,
                    capture_id=capture_id,
                    event_id=event_id,
                    observed_at=received_at,
                    storage_repo=self.history_storage_repo,
                )
                observations.extend(event_observations)
                obs_ref_by_key: dict[
                    tuple[str, str, str, float, str, float], tuple[str, int]
                ] = {}
                for obs in event_observations:
                    p_obs_name = obs.get("player_name")
                    if not p_obs_name:
                        continue
                    obs_key = (
                        str(obs["bookmaker"]).lower(),
                        str(obs["market"]),
                        normalize_name(str(p_obs_name)),
                        round(float(obs["line"]), 4),
                        str(obs["side"]).upper(),
                        float(obs["decimal_price"]),
                    )
                    obs_ref_by_key.setdefault(
                        obs_key, (str(obs["capture_id"]), int(obs["selection_ordinal"]))
                    )
                observed_at = utc_now_naive()

                bookmakers_sorted = sorted(
                    bookmakers,
                    key=lambda b: (
                        PREFERRED_BOOKMAKERS.index(str(b.get("key") or "").lower())
                        if str(b.get("key") or "").lower() in PREFERRED_BOOKMAKERS
                        else 99
                    ),
                )

                complete_markets: set[str] = set()
                seen_player_stat: set[tuple[str, str]] = set()
                for bm in bookmakers_sorted:
                    bm_key = str(bm.get("key") or "unknown").lower()
                    for market in bm.get("markets") or []:
                        m_key = str(market.get("key") or "")
                        stat = MARKET_TO_STAT.get(m_key)
                        if not stat or m_key not in fetch_markets:
                            continue

                        # Group strictly by (player_norm, exact_threshold) so quotes never mix thresholds
                        by_player_line: dict[tuple[str, float], dict[str, Any]] = {}
                        for out in market.get("outcomes") or []:
                            p_name = str(out.get("description") or "").strip()
                            side = str(out.get("name") or "").strip().lower()
                            point = out.get("point")
                            price = out.get("price")
                            if not p_name or point is None or price is None:
                                continue
                            p_norm = normalize_name(p_name)
                            line_val = round(float(point), 4)
                            price_val = float(price)
                            entry = by_player_line.setdefault(
                                (p_norm, line_val),
                                {
                                    "player_name": p_name,
                                    "line": line_val,
                                    "over_odds": None,
                                    "under_odds": None,
                                    "over_capture_id": None,
                                    "over_selection_ordinal": None,
                                    "under_capture_id": None,
                                    "under_selection_ordinal": None,
                                },
                            )
                            if side == "over":
                                entry["over_odds"] = price_val
                                ref = obs_ref_by_key.get(
                                    (bm_key, m_key, p_norm, line_val, "OVER", price_val)
                                )
                                entry["over_capture_id"] = ref[0] if ref else None
                                entry["over_selection_ordinal"] = ref[1] if ref else None
                            elif side == "under":
                                entry["under_odds"] = price_val
                                ref = obs_ref_by_key.get(
                                    (bm_key, m_key, p_norm, line_val, "UNDER", price_val)
                                )
                                entry["under_capture_id"] = ref[0] if ref else None
                                entry["under_selection_ordinal"] = ref[1] if ref else None

                        # Pick best threshold per player: prefer complete (both sides), else deterministic
                        candidates_by_player: dict[str, list[dict[str, Any]]] = {}
                        for (p_norm, _lv), entry in by_player_line.items():
                            candidates_by_player.setdefault(p_norm, []).append(entry)

                        for p_norm, cands in candidates_by_player.items():
                            if (p_norm, stat) in seen_player_stat:
                                continue
                            cands.sort(
                                key=lambda e: (
                                    1 if (e["over_odds"] is not None and e["under_odds"] is not None) else 0,
                                    -abs(
                                        (e["over_odds"] or 1.91) - (e["under_odds"] or 1.91)
                                    ),
                                    -e["line"],
                                ),
                                reverse=True,
                            )
                            best = cands[0]
                            if best["over_odds"] is None or best["under_odds"] is None:
                                had_incomplete_selection = True
                            else:
                                complete_markets.add(m_key)
                            seen_player_stat.add((p_norm, stat))
                            candidate_rows.append(
                                (
                                    target_date,
                                    event_id,
                                    home_team,
                                    away_team,
                                    bm_key,
                                    best["player_name"],
                                    p_norm,
                                    stat,
                                    best["line"],
                                    best["over_odds"],
                                    best["under_odds"],
                                    observed_at,
                                    best["over_capture_id"],
                                    best["over_selection_ordinal"],
                                    best["under_capture_id"],
                                    best["under_selection_ordinal"],
                                )
                            )
                # An absent offer can reappear. Back off only the affected pair
                # and preserve the previous quote and its observation timestamp.
                with self._lines_cache_lock:
                    for market in fetch_markets:
                        key = (target_date, event_id, market)
                        if market in complete_markets:
                            self._no_offer_until.pop(key, None)
                        else:
                            missing_event_markets.add((event_id, market))
                            self._no_offer_until[key] = time.monotonic() + ODDS_NO_OFFER_RETRY_SECONDS

            # Merge candidate rows against existing DuckDB rows preserving valid quotes,
            # observation timestamps, and per-side (capture_id, selection_ordinal) provenance (DATA-04).
            rows_to_upsert: list[tuple[Any, ...]] = []
            provenance_to_upsert: list[tuple[Any, ...]] = []
            if candidate_rows or observations:
                with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
                    con.begin()
                    existing_rows = con.execute(
                        """
                        SELECT event_id, bookmaker, player_name_norm, stat, line, over_odds, under_odds, fetched_at
                        FROM prop_lines
                        WHERE game_date = ?
                        """,
                        [target_date],
                    ).fetchall()
                    existing_by_pk: dict[tuple[str, str, str, str], dict[str, Any]] = {
                        (str(r[0]), str(r[1]), str(r[2]), str(r[3])): {
                            "line": float(r[4]),
                            "over_odds": float(r[5]) if r[5] is not None else None,
                            "under_odds": float(r[6]) if r[6] is not None else None,
                            "fetched_at": r[7],
                        }
                        for r in existing_rows
                    }
                    existing_prov_rows = con.execute(
                        """
                        SELECT
                            event_id, bookmaker, player_name_norm, stat,
                            line, over_odds, over_capture_id, over_selection_ordinal,
                            under_odds, under_capture_id, under_selection_ordinal
                        FROM prop_line_provenance
                        WHERE game_date = ?
                        """,
                        [target_date],
                    ).fetchall()
                    existing_prov_by_pk: dict[tuple[str, str, str, str], dict[str, Any]] = {
                        (str(r[0]), str(r[1]), str(r[2]), str(r[3])): {
                            "line": float(r[4]),
                            "over_odds": float(r[5]) if r[5] is not None else None,
                            "over_capture_id": str(r[6]) if r[6] is not None else None,
                            "over_selection_ordinal": int(r[7]) if r[7] is not None else None,
                            "under_odds": float(r[8]) if r[8] is not None else None,
                            "under_capture_id": str(r[9]) if r[9] is not None else None,
                            "under_selection_ordinal": int(r[10]) if r[10] is not None else None,
                        }
                        for r in existing_prov_rows
                    }

                    def _matching_old_side_ref(
                        old_row: dict[str, Any],
                        old_prov: dict[str, Any] | None,
                        side_key: str,
                    ) -> tuple[str | None, int | None]:
                        if old_prov is None:
                            return None, None
                        if abs(float(old_prov["line"]) - float(old_row["line"])) > 1e-6:
                            return None, None
                        old_odds = old_row.get(f"{side_key}_odds")
                        prov_odds = old_prov.get(f"{side_key}_odds")
                        if old_odds is None or prov_odds is None:
                            return None, None
                        if abs(float(prov_odds) - float(old_odds)) > 1e-4:
                            return None, None
                        return (
                            old_prov.get(f"{side_key}_capture_id"),
                            old_prov.get(f"{side_key}_selection_ordinal"),
                        )

                    for row in candidate_rows:
                        (
                            gdate,
                            ev_id,
                            h_team,
                            a_team,
                            bm_k,
                            p_name,
                            p_norm,
                            st,
                            new_line,
                            new_over,
                            new_under,
                            obs_ts,
                            new_over_cap,
                            new_over_ord,
                            new_under_cap,
                            new_under_ord,
                        ) = row
                        base_row = (
                            gdate,
                            ev_id,
                            h_team,
                            a_team,
                            bm_k,
                            p_name,
                            p_norm,
                            st,
                            new_line,
                            new_over,
                            new_under,
                            obs_ts,
                        )
                        base_prov = (
                            gdate,
                            ev_id,
                            bm_k,
                            p_norm,
                            st,
                            new_line,
                            new_over,
                            new_over_cap,
                            new_over_ord,
                            new_under,
                            new_under_cap,
                            new_under_ord,
                        )
                        pk = (ev_id, bm_k, p_norm, st)
                        old = existing_by_pk.get(pk)
                        old_prov = existing_prov_by_pk.get(pk)
                        new_complete = (new_over is not None) and (new_under is not None)

                        if old is None:
                            rows_to_upsert.append(base_row)
                            provenance_to_upsert.append(base_prov)
                            continue

                        same_threshold = abs(float(new_line) - float(old["line"])) < 1e-6
                        old_complete = (old["over_odds"] is not None) and (old["under_odds"] is not None)

                        if old["fetched_at"] > obs_ts:
                            continue
                        if new_complete:
                            rows_to_upsert.append(base_row)
                            provenance_to_upsert.append(base_prov)
                        elif same_threshold:
                            preserved_old_side = (
                                (new_over is None and old["over_odds"] is not None)
                                or (new_under is None and old["under_odds"] is not None)
                            )
                            if new_over is not None:
                                merged_over = new_over
                                merged_over_cap = new_over_cap
                                merged_over_ord = new_over_ord
                            else:
                                merged_over = old["over_odds"]
                                merged_over_cap, merged_over_ord = _matching_old_side_ref(
                                    old, old_prov, "over"
                                )
                            if new_under is not None:
                                merged_under = new_under
                                merged_under_cap = new_under_cap
                                merged_under_ord = new_under_ord
                            else:
                                merged_under = old["under_odds"]
                                merged_under_cap, merged_under_ord = _matching_old_side_ref(
                                    old, old_prov, "under"
                                )
                            # Never advance observation timestamp when preserving an older quote
                            eff_ts = old["fetched_at"] if preserved_old_side else obs_ts
                            had_incomplete_selection = True
                            rows_to_upsert.append(
                                (
                                    gdate,
                                    ev_id,
                                    h_team,
                                    a_team,
                                    bm_k,
                                    p_name,
                                    p_norm,
                                    st,
                                    new_line,
                                    merged_over,
                                    merged_under,
                                    eff_ts,
                                )
                            )
                            provenance_to_upsert.append(
                                (
                                    gdate,
                                    ev_id,
                                    bm_k,
                                    p_norm,
                                    st,
                                    new_line,
                                    merged_over,
                                    merged_over_cap,
                                    merged_over_ord,
                                    merged_under,
                                    merged_under_cap,
                                    merged_under_ord,
                                )
                            )
                        else:
                            # Different threshold & incomplete payload: never copy odds across thresholds!
                            had_incomplete_selection = True
                            if old_complete:
                                # Preserve complete existing row at its valid threshold & observation time
                                continue
                            rows_to_upsert.append(base_row)
                            provenance_to_upsert.append(base_prov)

                    if rows_to_upsert:
                        con.executemany(
                            """
                            INSERT OR REPLACE INTO prop_lines (
                                game_date, event_id, home_team, away_team, bookmaker,
                                player_name, player_name_norm, stat, line, over_odds, under_odds, fetched_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            rows_to_upsert,
                        )
                    if provenance_to_upsert:
                        con.executemany(
                            """
                            INSERT OR REPLACE INTO prop_line_provenance (
                                game_date, event_id, bookmaker, player_name_norm, stat,
                                line, over_odds, over_capture_id, over_selection_ordinal,
                                under_odds, under_capture_id, under_selection_ordinal
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            provenance_to_upsert,
                        )

                    if observations:
                        self._resolve_observation_players(con, observations)
                    committed_captures = append_observations(con, observations)
                    con.commit()
                    if committed_captures:
                        try:
                            publish_availability(
                                con, utc_now(), capture_ids=sorted(committed_captures),
                            )
                        finally:
                            # Raw observations still need publication if the availability write failed.
                            if self.on_history_commit is not None:
                                self.on_history_commit()

            is_partial = bool(
                events_failed > 0
                or budget_blocked
                or rate_limited
                or had_incomplete_selection
                or missing_event_markets
                or (events_expected > 0 and events_fetched < events_expected)
            )
            self._last_lines_meta[target_date] = {
                "partial": is_partial,
                "events_expected": events_expected,
                "events_fetched": events_fetched,
                "events_failed": events_failed,
                "budget_blocked": budget_blocked,
                "rate_limited": rate_limited,
                "missing_markets": sorted({market for _, market in missing_event_markets}),
                "missing_event_markets": sorted(missing_event_markets),
            }

            if rows_to_upsert:
                self.clear_board_cache()
                return len(rows_to_upsert), False

            # Empty or fully degraded fetch: preserve existing valid cached lines!
            if cur_cnt > 0:
                telemetry.record_stale_served("the_odds_api")
                return cur_cnt, True
            return 0, False

        result, _dedup = self._lines_flight.do(
            flight_key,
            _do_fetch,
            on_dedup=lambda: telemetry.record_deduplicated("the_odds_api"),
        )
        return result

    @staticmethod
    def _resolve_observation_players(
        con: duckdb.DuckDBPyConnection, observations: list[dict[str, Any]],
    ) -> None:
        players_by_name: dict[str, list[tuple[int, str]]] = {}
        for player_id, name in con.execute("SELECT player_id, full_name FROM players").fetchall():
            players_by_name.setdefault(normalize_name(name), []).append((player_id, name))
        for quote in observations:
            name = quote["player_name"]
            normalized = normalize_name(name) if name else None
            matches = players_by_name.get(normalized, []) if normalized else []
            quote["player_name_norm"] = normalized
            quote["nba_player_id"] = None
            if len(matches) == 1 and name.casefold() == matches[0][1].strip().casefold():
                quote["nba_player_id"] = matches[0][0]
                quote["identity_status"] = "matched_catalog_name"
            elif len(matches) > 1:
                quote["identity_status"] = "ambiguous_name"
            elif quote["provider_player_id"] is not None:
                quote["identity_status"] = "provider_id_only"
            else:
                quote["identity_status"] = "name_only"

    def get_lines_for_date(
        self,
        target_date: date,
        *,
        include_provenance: bool = False,
    ) -> list[dict[str, Any]]:
        """Return latest deduplicated cached prop lines per (player, stat) for a given date.

        When `include_provenance=True`, also attaches verified per-side `(capture_id, selection_ordinal)`
        from `prop_line_provenance` only when stored line and odds match the cached row.
        """
        with self._connect_rw() as con:
            if not include_provenance:
                rows = con.execute(
                    """
                    WITH ranked AS (
                        SELECT
                            game_date, event_id, home_team, away_team, bookmaker,
                            player_name, player_name_norm, stat, line, over_odds, under_odds,
                            ROW_NUMBER() OVER (
                                PARTITION BY player_name_norm, stat
                                ORDER BY fetched_at DESC, bookmaker ASC
                            ) AS rn
                        FROM prop_lines
                        WHERE game_date = ?
                    )
                    SELECT
                        game_date, event_id, home_team, away_team, bookmaker,
                        player_name, player_name_norm, stat, line, over_odds, under_odds
                    FROM ranked
                    WHERE rn = 1
                    ORDER BY player_name ASC, stat ASC
                    """,
                    [target_date],
                ).fetchall()
                return [
                    {
                        "game_date": str(r[0])[:10],
                        "event_id": str(r[1]),
                        "home_team": str(r[2]),
                        "away_team": str(r[3]),
                        "bookmaker": str(r[4]),
                        "player_name": str(r[5]),
                        "player_name_norm": str(r[6]),
                        "stat": str(r[7]),
                        "line": float(r[8]),
                        "over_odds": float(r[9]) if r[9] is not None else None,
                        "under_odds": float(r[10]) if r[10] is not None else None,
                    }
                    for r in rows
                ]

            rows = con.execute(
                """
                WITH ranked AS (
                    SELECT
                        pl.game_date, pl.event_id, pl.home_team, pl.away_team, pl.bookmaker,
                        pl.player_name, pl.player_name_norm, pl.stat, pl.line,
                        pl.over_odds, pl.under_odds,
                        p.line AS prov_line,
                        p.over_odds AS prov_over_odds,
                        p.over_capture_id,
                        p.over_selection_ordinal,
                        p.under_odds AS prov_under_odds,
                        p.under_capture_id,
                        p.under_selection_ordinal,
                        ROW_NUMBER() OVER (
                            PARTITION BY pl.player_name_norm, pl.stat
                            ORDER BY pl.fetched_at DESC, pl.bookmaker ASC
                        ) AS rn
                    FROM prop_lines AS pl
                    LEFT JOIN prop_line_provenance AS p
                      ON p.game_date = pl.game_date
                     AND p.event_id = pl.event_id
                     AND p.bookmaker = pl.bookmaker
                     AND p.player_name_norm = pl.player_name_norm
                     AND p.stat = pl.stat
                    WHERE pl.game_date = ?
                )
                SELECT
                    game_date, event_id, home_team, away_team, bookmaker,
                    player_name, player_name_norm, stat, line, over_odds, under_odds,
                    prov_line, prov_over_odds, over_capture_id, over_selection_ordinal,
                    prov_under_odds, under_capture_id, under_selection_ordinal
                FROM ranked
                WHERE rn = 1
                ORDER BY player_name ASC, stat ASC
                """,
                [target_date],
            ).fetchall()

        out: list[dict[str, Any]] = []
        for r in rows:
            line_val = float(r[8])
            over_val = float(r[9]) if r[9] is not None else None
            under_val = float(r[10]) if r[10] is not None else None
            prov_line = float(r[11]) if r[11] is not None else None
            line_ok = prov_line is not None and abs(prov_line - line_val) <= 1e-6

            over_cap = None
            over_ord = None
            if (
                line_ok
                and over_val is not None
                and r[12] is not None
                and abs(float(r[12]) - over_val) <= 1e-4
                and r[13] is not None
                and r[14] is not None
            ):
                over_cap = str(r[13])
                over_ord = int(r[14])

            under_cap = None
            under_ord = None
            if (
                line_ok
                and under_val is not None
                and r[15] is not None
                and abs(float(r[15]) - under_val) <= 1e-4
                and r[16] is not None
                and r[17] is not None
            ):
                under_cap = str(r[16])
                under_ord = int(r[17])

            out.append(
                {
                    "game_date": str(r[0])[:10],
                    "event_id": str(r[1]),
                    "home_team": str(r[2]),
                    "away_team": str(r[3]),
                    "bookmaker": str(r[4]),
                    "player_name": str(r[5]),
                    "player_name_norm": str(r[6]),
                    "stat": str(r[7]),
                    "line": line_val,
                    "over_odds": over_val,
                    "under_odds": under_val,
                    "over_capture_id": over_cap,
                    "over_selection_ordinal": over_ord,
                    "under_capture_id": under_cap,
                    "under_selection_ordinal": under_ord,
                }
            )
        return out

    @staticmethod
    def _simulate_team_fast(
        simulator: WhatIfSimulator,
        *,
        team_id: int,
        opponent_team_id: int,
        out_player_ids: list[int],
        opponent_out_player_ids: list[int],
        is_back_to_back: bool,
        is_home: bool,
        limit: int = 10,
        game_date_str: str | None = None,
        game_id: str | None = None,
        prediction_cutoff: datetime | None = None,
        injury_context: dict[str, Any] | None = None,
        source: str | None = None,
    ) -> dict[str, Any]:
        """Invoke simulate_team skipping unused TreeSHAP/base projections when supported."""
        kwargs: dict[str, Any] = {
            "team_id": team_id,
            "opponent_team_id": opponent_team_id,
            "out_player_ids": out_player_ids,
            "opponent_out_player_ids": opponent_out_player_ids,
            "is_back_to_back": is_back_to_back,
            "is_home": is_home,
            "limit": limit,
        }
        try:
            sig = inspect.signature(simulator.simulate_team)
            has_varkw = any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
            if has_varkw or "include_shap" in sig.parameters:
                kwargs["include_shap"] = False
            if has_varkw or "include_base" in sig.parameters:
                kwargs["include_base"] = False
            if (has_varkw or "game_date" in sig.parameters) and game_date_str:
                kwargs["game_date"] = game_date_str
            if (has_varkw or "game_id" in sig.parameters) and game_id is not None:
                kwargs["game_id"] = game_id
            if (has_varkw or "prediction_cutoff" in sig.parameters) and prediction_cutoff is not None:
                kwargs["prediction_cutoff"] = prediction_cutoff
            if (has_varkw or "injury_context" in sig.parameters) and injury_context is not None:
                kwargs["injury_context"] = injury_context
            if (has_varkw or "source" in sig.parameters) and source is not None:
                kwargs["source"] = source
        except (TypeError, ValueError):
            pass
        return simulator.simulate_team(**kwargs)

    def _persist_prediction_market_bindings(
        self,
        candidates: list[dict[str, Any]],
        *,
        simulator: Any = None,
    ) -> int:
        """Bind prediction snapshots to concrete market selections without inventing odds references."""
        if not candidates:
            return 0
        if self.history_storage_repo is not None and not self.duckdb_path.exists():
            return 0
        try:
            with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
                rows: list[dict[str, Any]] = []
                for cand in candidates:
                    bound_at = cand["bound_at"]
                    binding_cutoff = cand["binding_cutoff"]
                    stat = str(cand["stat"])
                    market = STAT_TO_ODDS_MARKET.get(stat)
                    ref = resolve_exact_odds_reference(
                        con,
                        event_id=cand.get("event_id"),
                        bookmaker=cand.get("bookmaker"),
                        market=market,
                        side=cand.get("side"),
                        line=cand.get("line"),
                        decimal_price=cand.get("decimal_price"),
                        player_name=cand.get("player_name"),
                        nba_player_id=cand.get("nba_player_id"),
                        cutoff=binding_cutoff,
                        odds_source=cand.get("odds_source"),
                        odds_capture_id=cand.get("odds_capture_id"),
                        odds_selection_ordinal=cand.get("odds_selection_ordinal"),
                    )
                    binding_id = deterministic_binding_id(
                        prediction_id=cand["prediction_id"],
                        binding_source=cand["binding_source"],
                        event_id=cand.get("event_id"),
                        bookmaker=cand.get("bookmaker"),
                        market=market,
                        side=cand.get("side"),
                        line=cand.get("line"),
                        odds_capture_id=ref["odds_capture_id"],
                        odds_selection_ordinal=ref["odds_selection_ordinal"],
                    )
                    rows.append(
                        {
                            "binding_id": binding_id,
                            "prediction_id": cand["prediction_id"],
                            "run_id": cand["run_id"],
                            "storage_repo": self.history_storage_repo,
                            "binding_source": cand["binding_source"],
                            "bound_at": bound_at,
                            "binding_cutoff": binding_cutoff,
                            "odds_capture_id": ref["odds_capture_id"],
                            "odds_selection_ordinal": ref["odds_selection_ordinal"],
                            "odds_provenance_status": ref["odds_provenance_status"],
                            "event_id": cand.get("event_id"),
                            "bookmaker": (
                                str(cand["bookmaker"]).strip().lower()
                                if cand.get("bookmaker")
                                else None
                            ),
                            "market": market,
                            "side": str(cand["side"]).upper() if cand.get("side") else None,
                            "line": float(cand["line"]) if cand.get("line") is not None else None,
                            "decimal_price": (
                                float(cand["decimal_price"])
                                if cand.get("decimal_price") is not None
                                else None
                            ),
                            "edge": float(cand["edge"]) if cand.get("edge") is not None else None,
                            "missing_reasons_json": (
                                _canonical_json(ref["missing_reasons"])
                                if ref["missing_reasons"]
                                else None
                            ),
                        }
                    )
                inserted = append_prediction_market_bindings(con, rows)
                if inserted > 0:
                    con.execute("CHECKPOINT")
                    if self.on_history_commit is not None:
                        self.on_history_commit()
            if simulator is not None and hasattr(simulator, "acknowledge_non_warehouse_db_write"):
                simulator.acknowledge_non_warehouse_db_write()
            return inserted
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed to persist prediction market bindings: %s", exc)
            return 0

    @staticmethod
    def _team_has_matched_lines(
        simulator: WhatIfSimulator,
        team_id: int,
        lines_by_player: dict[str, list[dict[str, Any]]],
        limit: int = 10,
    ) -> bool:
        if not hasattr(simulator, "get_team_roster"):
            return True
        roster = simulator.get_team_roster(team_id=team_id, limit=limit)
        if not roster:
            return True
        return any(normalize_name(str(pname)) in lines_by_player for _pid, pname, _pos, _emin in roster)

    def _resolve_out_player_ids(
        self,
        simulator: WhatIfSimulator,
        team_id: int,
        opponent_team_id: int,
        is_back_to_back: bool,
        is_home: bool,
        by_name: dict[str, dict[str, str]],
        limit: int = 10,
    ) -> list[int]:
        """Fast roster-based ESPN OUT lookup (avoids running full ML simulation twice per team)."""
        if hasattr(simulator, "get_team_roster"):
            roster = simulator.get_team_roster(team_id=team_id, limit=limit)
            return [
                int(pid)
                for pid, pname, _pos, _emin in roster
                if (by_name.get(normalize_name(str(pname))) or {}).get("status") == "OUT"
            ]
        sim_init = simulator.simulate_team(
            team_id=team_id,
            opponent_team_id=opponent_team_id,
            out_player_ids=[],
            is_back_to_back=is_back_to_back,
            is_home=is_home,
            limit=limit,
        )
        return [
            int(r["player_id"])
            for r in sim_init["rows"]
            if (by_name.get(normalize_name(str(r["player_name"]))) or {}).get("status") == "OUT"
        ]

    def snapshot_and_track_picks(
        self,
        simulator: WhatIfSimulator,
        slate_service: SlateService,
        injury_service: InjuryService,
        game_date_str: str | None = None,
        markets: tuple[str, ...] = DEFAULT_MARKETS,
        force_refresh: bool = False,
        min_edge_override: float | None = None,
        now_utc: datetime | None = None,
    ) -> dict[str, Any]:
        """Automated daily workflow: fetch prop lines, run ML projections, register pre-game high-edge picks.

        Temporal integrity guard: only games strictly eligible as pre-game (verifiable future
        UTC commence_time, not started/in-progress/finished/postponed, not historical date)
        can register new picks in tracked_picks.
        """
        ref_now_utc = now_utc if now_utc is not None else utc_now()
        if ref_now_utc.tzinfo is None:
            ref_now_utc = ref_now_utc.replace(tzinfo=UTC)
        now_ts = ref_now_utc.replace(tzinfo=None)

        slate = slate_service.get_today_slate(game_date=game_date_str)
        ref_date = date.fromisoformat(str(slate["game_date"])[:10])
        games = slate.get("games") or []

        lines_count, from_cache = self.fetch_and_cache_lines(
            target_date=ref_date,
            markets=markets,
            force_refresh=force_refresh,
        )
        # Always cache FREE Vegas spreads & totals from ESPN (0 Odds API credits!)
        self.fetch_and_cache_game_odds(target_date=ref_date, force_refresh=force_refresh)
        lines = self.get_lines_for_date(ref_date, include_provenance=True)

        # Index lines by (player_name_norm) -> list[line_dict]
        lines_by_player: dict[str, list[dict[str, Any]]] = {}
        for ln in lines:
            lines_by_player.setdefault(ln["player_name_norm"], []).append(ln)

        inj_data = injury_service.get_injuries()
        by_name: dict[str, dict[str, str]] = inj_data.get("by_name") or {}

        picks_by_id: dict[str, tuple[Any, ...]] = {}
        pick_meta_by_id: dict[str, dict[str, Any]] = {}
        binding_candidates: list[dict[str, Any]] = []
        exclusion_records: list[dict[str, Any]] = []
        matched_players = 0
        eligible_games = 0
        skipped_games_reasons: dict[str, str] = {}
        games_by_id: dict[str, dict[str, Any]] = {}
        slate_meta = {
            "source": slate.get("source"),
            "stale": bool(slate.get("stale", False)),
            "fallback": bool(slate.get("fallback", False)),
            "freshness": slate.get("freshness"),
            "age_seconds": slate.get("age_seconds"),
        }

        with self._connect_rw() as check_con:
            pre_decisions = {
                str(g["game_id"]): evaluate_game_pregame_policy(
                    g,
                    ref_date=ref_date,
                    now_utc=ref_now_utc,
                    slate_meta=slate_meta,
                    con=check_con,
                )
                for g in games
            }

        for g in games:
            game_id = str(g["game_id"])
            games_by_id[game_id] = g
            decision = pre_decisions[game_id]
            if not decision.eligible:
                skipped_games_reasons[game_id] = decision.reason
                exclusion_records.append(
                    build_exclusion_record(
                        operation="props_snapshot",
                        selection_type="GAME",
                        selection_key=f"{ref_date.isoformat()}:{game_id}",
                        decision=decision,
                        storage_repo=self.history_storage_repo,
                        game_id=game_id,
                        game_date=ref_date,
                    )
                )
                continue
            eligible_games += 1
            away_id = int(g["away_team_id"])
            home_id = int(g["home_team_id"])

            # Skip full ML simulations for games with zero matched prop lines
            if not (
                self._team_has_matched_lines(simulator, away_id, lines_by_player, limit=10)
                or self._team_has_matched_lines(simulator, home_id, lines_by_player, limit=10)
            ):
                continue

            # Auto-detect official ESPN OUT players for both teams via fast cached roster lookup
            away_outs = self._resolve_out_player_ids(
                simulator=simulator,
                team_id=away_id,
                opponent_team_id=home_id,
                is_back_to_back=bool(g.get("away_b2b", False)),
                is_home=False,
                by_name=by_name,
                limit=10,
            )
            home_outs = self._resolve_out_player_ids(
                simulator=simulator,
                team_id=home_id,
                opponent_team_id=away_id,
                is_back_to_back=bool(g.get("home_b2b", False)),
                is_home=True,
                by_name=by_name,
                limit=10,
            )

            away_payload = self._simulate_team_fast(
                simulator,
                team_id=away_id,
                opponent_team_id=home_id,
                out_player_ids=away_outs,
                opponent_out_player_ids=home_outs,
                is_back_to_back=bool(g.get("away_b2b", False)),
                is_home=False,
                limit=10,
                game_date_str=ref_date.isoformat(),
                game_id=game_id,
                prediction_cutoff=ref_now_utc,
                injury_context=inj_data,
                source="props_snapshot",
            )
            home_payload = self._simulate_team_fast(
                simulator,
                team_id=home_id,
                opponent_team_id=away_id,
                out_player_ids=home_outs,
                opponent_out_player_ids=away_outs,
                is_back_to_back=bool(g.get("home_b2b", False)),
                is_home=True,
                limit=10,
                game_date_str=ref_date.isoformat(),
                game_id=game_id,
                prediction_cutoff=ref_now_utc,
                injury_context=inj_data,
                source="props_snapshot",
            )

            for payload in (away_payload, home_payload):
                team_abbr = str(payload["team_abbreviation"])
                opp_abbr = str(payload["opponent_abbreviation"])
                run_meta = (
                    simulator.get_run_meta(payload)
                    if hasattr(simulator, "get_run_meta")
                    else None
                )
                pred_ids_map = (run_meta or {}).get("prediction_ids") or {}
                run_id_for_payload = (run_meta or {}).get("run_id")
                for row in payload["rows"]:
                    if row["is_out"] or row["scenario"] is None:
                        continue
                    p_name = str(row["player_name"])
                    p_norm = normalize_name(p_name)
                    p_lines = lines_by_player.get(p_norm)
                    if not p_lines:
                        continue
                    matched_players += 1
                    scen = row["scenario"]
                    for ln in p_lines:
                        stat = ln["stat"]
                        if stat in AUTO_TRACK_EXCLUDED_STATS:
                            continue
                        if hasattr(scen, stat):
                            proj_val = float(getattr(scen, stat))
                        else:
                            continue
                        line_val = float(ln["line"])
                        edge = round(proj_val - line_val, 2)
                        threshold = (
                            min_edge_override
                            if min_edge_override is not None
                            else DEFAULT_MIN_EDGE_BY_STAT.get(stat, 1.5)
                        )
                        if abs(edge) < threshold:
                            continue

                        side = "OVER" if edge > 0 else "UNDER"
                        raw_odds = (
                            ln["over_odds"]
                            if side == "OVER"
                            else ln["under_odds"]
                        )
                        odds, odds_source = resolve_odds_with_source(raw_odds)
                        pred_id = pred_ids_map.get((int(row["player_id"]), stat))
                        if pred_id and run_id_for_payload:
                            bind_now = utc_now()
                            side_cap_id = (
                                ln.get("over_capture_id")
                                if side == "OVER"
                                else ln.get("under_capture_id")
                            )
                            side_sel_ord = (
                                ln.get("over_selection_ordinal")
                                if side == "OVER"
                                else ln.get("under_selection_ordinal")
                            )
                            binding_candidates.append(
                                {
                                    "prediction_id": pred_id,
                                    "run_id": run_id_for_payload,
                                    "binding_source": "props_snapshot",
                                    "bound_at": bind_now,
                                    "binding_cutoff": bind_now,
                                    "event_id": ln.get("event_id"),
                                    "bookmaker": ln.get("bookmaker"),
                                    "stat": stat,
                                    "side": side,
                                    "line": line_val,
                                    "decimal_price": odds,
                                    "edge": edge,
                                    "player_name": p_name,
                                    "nba_player_id": int(row["player_id"]),
                                    "odds_source": odds_source,
                                    "odds_capture_id": side_cap_id,
                                    "odds_selection_ordinal": side_sel_ord,
                                }
                            )

                        pick_id = f"{ref_date.isoformat()}_{row['player_id']}_{stat}"
                        if pick_id not in picks_by_id:
                            picks_by_id[pick_id] = (
                                pick_id,
                                ref_date,
                                game_id,
                                int(row["player_id"]),
                                p_name,
                                team_abbr,
                                opp_abbr,
                                stat,
                                ln["bookmaker"],
                                line_val,
                                side,
                                odds,
                                round(proj_val, 2),
                                edge,
                                "PENDING",
                                None,
                                None,
                                now_ts,
                                None,
                                None,
                                odds_source,
                            )
                            pick_meta_by_id[pick_id] = {
                                "prediction_id": pred_id,
                                "prediction_run_id": run_id_for_payload,
                                "prediction_generated_at": (run_meta or {}).get("generated_at"),
                                "player_id": int(row["player_id"]),
                                "player_name": p_name,
                                "stat": stat,
                                "side": side,
                                "line": line_val,
                                "game_id": game_id,
                            }

        # Re-verify pre-game eligibility at the effective moment of persistence so a pick
        # whose simulation finished after tipoff is never persisted as a pre-game prediction.
        if binding_candidates:
            self._persist_prediction_market_bindings(binding_candidates, simulator=simulator)
        insert_now_utc = now_utc if now_utc is not None else utc_now()
        if insert_now_utc.tzinfo is None:
            insert_now_utc = insert_now_utc.replace(tzinfo=UTC)
        eligible_picks_by_id: dict[str, tuple[Any, ...]] = {}
        with self._connect_rw() as check_con:
            for pid_key, row_tuple in picks_by_id.items():
                gid_for_pick = str(row_tuple[2])
                g_meta = games_by_id.get(gid_for_pick, {"game_id": gid_for_pick})
                pmeta = pick_meta_by_id.get(pid_key) or {}
                still_decision = evaluate_game_pregame_policy(
                    g_meta,
                    ref_date=ref_date,
                    now_utc=insert_now_utc,
                    slate_meta=slate_meta,
                    con=check_con,
                    prediction_generated_at=pmeta.get("prediction_generated_at"),
                )
                if not still_decision.eligible:
                    late_reason = (
                        "started_during_snapshot"
                        if still_decision.reason == "game_already_started"
                        else still_decision.reason
                    )
                    skipped_games_reasons[gid_for_pick] = late_reason
                    exclusion_records.append(
                        build_exclusion_record(
                            operation="props_snapshot",
                            selection_type="PICK",
                            selection_key=pid_key,
                            decision=still_decision,
                            storage_repo=self.history_storage_repo,
                            game_id=gid_for_pick,
                            game_date=ref_date,
                            nba_player_id=pmeta.get("player_id"),
                            player_name=pmeta.get("player_name"),
                            stat=pmeta.get("stat"),
                            side=pmeta.get("side"),
                            line=pmeta.get("line"),
                            prediction_id=pmeta.get("prediction_id"),
                            prediction_run_id=pmeta.get("prediction_run_id"),
                            reason_override=late_reason,
                        )
                    )
                    continue
                eligible_picks_by_id[pid_key] = row_tuple

        picks_candidates = list(eligible_picks_by_id.values())
        picks_inserted = 0
        picks_skipped_existing = 0
        exclusions_recorded = 0

        if picks_candidates or exclusion_records:
            with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
                con.execute("BEGIN TRANSACTION")
                try:
                    if picks_candidates:
                        candidate_ids = list(eligible_picks_by_id.keys())
                        placeholders = ", ".join(["?"] * len(candidate_ids))
                        existing_rows = con.execute(
                            f"SELECT pick_id FROM tracked_picks WHERE pick_id IN ({placeholders})",
                            candidate_ids,
                        ).fetchall()
                        existing_ids = {str(r[0]) for r in existing_rows}
                        new_picks = [row for row in picks_candidates if row[0] not in existing_ids]
                        picks_skipped_existing = len(picks_candidates) - len(new_picks)
                        if new_picks:
                            con.executemany(
                                """
                                INSERT INTO tracked_picks (
                                    pick_id, game_date, game_id, player_id, player_name,
                                    team_abbreviation, opponent_abbreviation, stat, bookmaker,
                                    line, side, odds_decimal, projected_value, edge,
                                    status, actual_value, profit_units, created_at, graded_at,
                                    grading_method, odds_source
                                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                ON CONFLICT (pick_id) DO NOTHING
                                """,
                                new_picks,
                            )
                            picks_inserted = len(new_picks)
                    if exclusion_records:
                        exclusions_recorded = append_paper_trading_exclusions(
                            con, exclusion_records
                        )
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise
                if exclusions_recorded > 0 and self.on_history_commit is not None:
                    self.on_history_commit()

        lines_meta = self._last_lines_meta.get(ref_date) or {}
        return {
            "game_date": ref_date.isoformat(),
            "games_analyzed": eligible_games,
            "games_total": len(games),
            "games_skipped_ineligible": len(skipped_games_reasons),
            "skipped_games_reasons": skipped_games_reasons,
            "exclusions_recorded": exclusions_recorded,
            "lines_available": lines_count,
            "lines_from_cache": from_cache,
            "lines_partial": bool(lines_meta.get("partial", False)),
            "budget_blocked": bool(lines_meta.get("budget_blocked", False)),
            "budget_status": self.budget.status_label(),
            "matched_players": matched_players,
            "picks_registered": picks_inserted,
            "picks_skipped_existing": picks_skipped_existing,
            "picks_candidates": len(picks_candidates),
            "requests_remaining": self.requests_remaining,
            "requests_used": self.requests_used,
        }

    def grade_pending_picks(
        self,
        force_regrade: bool = False,
        game_date_str: str | None = None,
        override_manual: bool = False,
        actor_role: str = "system",
        override_unknown: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Automatically grade PENDING picks (or re-verify when force_regrade=True)
        against finalized NBA boxscores in DuckDB.

        Safety policies:
        - Manual grades (grading_method='MANUAL') are preserved unless override_manual=True.
        - Historical settled grades of unknown origin (grading_method='UNKNOWN' or NULL on non-PENDING)
          are conservatively preserved unless override_unknown=True.
        - A pick is ONLY settled when the game has verifiable finalized evidence (`is_game_finalized`).
        - Each pick update + grading_audit_log insert executes atomically inside a DuckDB transaction.
        """
        now_ts = utc_now_naive()
        graded = 0
        wins = 0
        losses = 0
        pushes = 0
        voids = 0
        reset_to_pending = 0
        skipped_manual = 0
        skipped_unknown = 0
        affected_pick_ids: list[str] = []
        target_date = date.fromisoformat(game_date_str[:10]) if game_date_str else None

        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            finalized_cache: dict[str, bool] = {}

            def _is_finalized_cached(gid_val: str) -> bool:
                if gid_val not in finalized_cache:
                    finalized_cache[gid_val] = is_game_finalized(con, gid_val)
                return finalized_cache[gid_val]

            clauses: list[str] = []
            params: list[Any] = []
            if not force_regrade:
                clauses.append("status = 'PENDING'")
            if target_date is not None:
                clauses.append("game_date = ?")
                params.append(target_date)
            where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

            pending = con.execute(
                f"""
                SELECT
                    pick_id, game_date, game_id, player_id,
                    team_abbreviation, opponent_abbreviation,
                    stat, line, side, odds_decimal, status,
                    actual_value, profit_units, grading_method
                FROM tracked_picks
                {where_sql}
                """,
                params,
            ).fetchall()

            for (
                pick_id,
                gdate,
                game_id,
                pid,
                team_abbr,
                opp_abbr,
                stat,
                line,
                side,
                odds,
                prev_status,
                prev_actual,
                prev_profit,
                prev_method,
            ) in pending:
                if prev_method == GRADING_METHOD_MANUAL and not override_manual:
                    skipped_manual += 1
                    continue
                is_unknown_settled = (
                    str(prev_status or "PENDING") != "PENDING"
                    and (prev_method is None or prev_method == GRADING_METHOD_UNKNOWN)
                )
                if is_unknown_settled and not override_unknown:
                    skipped_unknown += 1
                    continue

                # Match exact official game_id when available; if game_id is missing or
                # synthetic (e.g. 'espn_...'), match exact game_date and heal game_id.
                # Never use a +/- 1 day window: back-to-back games would grade
                # today's unplayed pick with yesterday's boxscore.
                gid = str(game_id).strip() if game_id is not None else ""
                synthetic_gid = is_synthetic_game_id(gid)
                if not synthetic_gid:
                    log_rows = con.execute(
                        """
                        SELECT game_id, min, pts, reb, ast, stl, blk, tov, fg3m
                        FROM player_game_logs
                        WHERE player_id = ?
                          AND game_id = ?
                        LIMIT 1
                        """,
                        [pid, gid],
                    ).fetchall()
                else:
                    log_rows = con.execute(
                        """
                        SELECT game_id, min, pts, reb, ast, stl, blk, tov, fg3m
                        FROM player_game_logs
                        WHERE player_id = ?
                          AND game_date = ?
                        LIMIT 1
                        """,
                        [pid, gdate],
                    ).fetchall()

                if not log_rows:
                    # Only mark DNP (VOID) if that specific game is verifiably finalized in DuckDB.
                    # Never mark VOID solely because gdate < today (postponed/suspended/missing boxscore).
                    resolved_void_gid: str | None = None
                    if not synthetic_gid:
                        candidate_gid = gid
                    else:
                        t_abbr = str(team_abbr or "").strip().upper()
                        o_abbr = str(opp_abbr or "").strip().upper()
                        team_rows: list[tuple[Any, ...]] = []
                        if t_abbr:
                            team_rows = con.execute(
                                """
                                SELECT DISTINCT game_id
                                FROM player_game_logs
                                WHERE game_date = ?
                                  AND UPPER(team_abbreviation) = ?
                                LIMIT 2
                                """,
                                [gdate, t_abbr],
                            ).fetchall()
                        if not team_rows and o_abbr:
                            team_rows = con.execute(
                                """
                                SELECT DISTINCT game_id
                                FROM player_game_logs
                                WHERE game_date = ?
                                  AND UPPER(team_abbreviation) = ?
                                LIMIT 2
                                """,
                                [gdate, o_abbr],
                            ).fetchall()
                        candidate_gid = str(team_rows[0][0]) if len(team_rows) == 1 else ""
                        if candidate_gid:
                            resolved_void_gid = candidate_gid

                    if candidate_gid and _is_finalized_cached(candidate_gid):
                        final_gid = resolved_void_gid or (gid or None)
                        affected_pick_ids.append(str(pick_id))
                        if not dry_run:
                            con.execute("BEGIN TRANSACTION")
                            try:
                                con.execute(
                                    """
                                    UPDATE tracked_picks
                                    SET game_id = ?, status = 'VOID', actual_value = NULL,
                                        profit_units = 0.0, graded_at = ?, grading_method = ?
                                    WHERE pick_id = ?
                                    """,
                                    [final_gid, now_ts, GRADING_METHOD_AUTO, pick_id],
                                )
                                if prev_status != "VOID" or prev_method != GRADING_METHOD_AUTO:
                                    record_grading_audit(
                                        con,
                                        entity_type="PICK",
                                        entity_id=str(pick_id),
                                        action="FORCE_REGRADE" if force_regrade else "AUTO_GRADE",
                                        actor_role=actor_role,
                                        prev_status=str(prev_status) if prev_status else None,
                                        new_status="VOID",
                                        prev_actual_value=float(prev_actual) if prev_actual is not None else None,
                                        new_actual_value=None,
                                        prev_profit_units=float(prev_profit) if prev_profit is not None else None,
                                        new_profit_units=0.0,
                                        prev_grading_method=str(prev_method) if prev_method else None,
                                        new_grading_method=GRADING_METHOD_AUTO,
                                        note=(
                                            f"DNP (absent from finalized boxscore); healed game_id {gid}->{final_gid}"
                                            if synthetic_gid and resolved_void_gid
                                            else "DNP (absent from finalized boxscore)"
                                        ),
                                        created_at=now_ts,
                                    )
                                con.execute("COMMIT")
                            except Exception:
                                con.execute("ROLLBACK")
                                raise
                        graded += 1
                        voids += 1
                    elif force_regrade and prev_status != "PENDING":
                        affected_pick_ids.append(str(pick_id))
                        if not dry_run:
                            con.execute("BEGIN TRANSACTION")
                            try:
                                con.execute(
                                    """
                                    UPDATE tracked_picks
                                    SET status = 'PENDING', actual_value = NULL, profit_units = NULL,
                                        graded_at = NULL, grading_method = NULL
                                    WHERE pick_id = ?
                                    """,
                                    [pick_id],
                                )
                                record_grading_audit(
                                    con,
                                    entity_type="PICK",
                                    entity_id=str(pick_id),
                                    action="FORCE_REGRADE",
                                    actor_role=actor_role,
                                    prev_status=str(prev_status) if prev_status else None,
                                    new_status="PENDING",
                                    prev_actual_value=float(prev_actual) if prev_actual is not None else None,
                                    new_actual_value=None,
                                    prev_profit_units=float(prev_profit) if prev_profit is not None else None,
                                    new_profit_units=None,
                                    prev_grading_method=str(prev_method) if prev_method else None,
                                    new_grading_method=None,
                                    note="Reset to PENDING on force_regrade (game not finalized)",
                                    created_at=now_ts,
                                )
                                con.execute("COMMIT")
                            except Exception:
                                con.execute("ROLLBACK")
                                raise
                        reset_to_pending += 1
                    continue

                resolved_gid = str(log_rows[0][0]).strip() if synthetic_gid else gid
                # Never settle from a partial/in-progress boxscore
                if not _is_finalized_cached(resolved_gid):
                    continue

                m_min, pts, reb, ast, stl, blk, tov, fg3m = [
                    float(x or 0.0) for x in log_rows[0][1:]
                ]
                healed_note = (
                    f"Healed game_id {gid or 'NULL'}->{resolved_gid}"
                    if synthetic_gid and resolved_gid and resolved_gid != gid
                    else None
                )
                if is_dnp(m_min):
                    affected_pick_ids.append(str(pick_id))
                    if not dry_run:
                        con.execute("BEGIN TRANSACTION")
                        try:
                            con.execute(
                                """
                                UPDATE tracked_picks
                                SET game_id = ?, status = 'VOID', actual_value = NULL,
                                    profit_units = 0.0, graded_at = ?, grading_method = ?
                                WHERE pick_id = ?
                                """,
                                [resolved_gid or None, now_ts, GRADING_METHOD_AUTO, pick_id],
                            )
                            if (
                                prev_status != "VOID"
                                or prev_actual is not None
                                or prev_method != GRADING_METHOD_AUTO
                                or healed_note
                            ):
                                record_grading_audit(
                                    con,
                                    entity_type="PICK",
                                    entity_id=str(pick_id),
                                    action="FORCE_REGRADE" if force_regrade else "AUTO_GRADE",
                                    actor_role=actor_role,
                                    prev_status=str(prev_status) if prev_status else None,
                                    new_status="VOID",
                                    prev_actual_value=float(prev_actual) if prev_actual is not None else None,
                                    new_actual_value=None,
                                    prev_profit_units=float(prev_profit) if prev_profit is not None else None,
                                    new_profit_units=0.0,
                                    prev_grading_method=str(prev_method) if prev_method else None,
                                    new_grading_method=GRADING_METHOD_AUTO,
                                    note=f"DNP (0 min played){f'; {healed_note}' if healed_note else ''}",
                                    created_at=now_ts,
                                )
                            con.execute("COMMIT")
                        except Exception:
                            con.execute("ROLLBACK")
                            raise
                    graded += 1
                    voids += 1
                    continue

                actual = extract_stat_value(
                    str(stat),
                    min_played=m_min,
                    pts=pts,
                    reb=reb,
                    ast=ast,
                    stl=stl,
                    blk=blk,
                    tov=tov,
                    fg3m=fg3m,
                )
                status = settle_pick_outcome(str(side), float(line), actual)
                profit = compute_pick_profit(status, float(odds), stake=1.0)
                if status == "PUSH":
                    pushes += 1
                elif status == "WIN":
                    wins += 1
                else:
                    losses += 1

                affected_pick_ids.append(str(pick_id))
                if not dry_run:
                    con.execute("BEGIN TRANSACTION")
                    try:
                        con.execute(
                            """
                            UPDATE tracked_picks
                            SET game_id = ?, status = ?, actual_value = ?, profit_units = ?,
                                graded_at = ?, grading_method = ?
                            WHERE pick_id = ?
                            """,
                            [resolved_gid or None, status, actual, profit, now_ts, GRADING_METHOD_AUTO, pick_id],
                        )
                        changed = (
                            prev_status != status
                            or prev_actual != actual
                            or prev_profit != profit
                            or prev_method != GRADING_METHOD_AUTO
                            or healed_note is not None
                        )
                        if changed:
                            record_grading_audit(
                                con,
                                entity_type="PICK",
                                entity_id=str(pick_id),
                                action="FORCE_REGRADE" if force_regrade else "AUTO_GRADE",
                                actor_role=actor_role,
                                prev_status=str(prev_status) if prev_status else None,
                                new_status=status,
                                prev_actual_value=float(prev_actual) if prev_actual is not None else None,
                                new_actual_value=actual,
                                prev_profit_units=float(prev_profit) if prev_profit is not None else None,
                                new_profit_units=profit,
                                prev_grading_method=str(prev_method) if prev_method else None,
                                new_grading_method=GRADING_METHOD_AUTO,
                                note=healed_note,
                                created_at=now_ts,
                            )
                        con.execute("COMMIT")
                    except Exception:
                        con.execute("ROLLBACK")
                        raise
                graded += 1

        out: dict[str, Any] = {
            "graded": graded,
            "wins": wins,
            "losses": losses,
            "pushes": pushes,
            "voids": voids,
            "reset_to_pending": reset_to_pending,
            "skipped_manual": skipped_manual,
            "skipped_unknown": skipped_unknown,
        }
        if dry_run:
            out["dry_run"] = True
            out["affected_pick_ids"] = affected_pick_ids
        return out

    def manual_grade_pick(
        self,
        pick_id: str,
        status: str | None = None,
        actual_value: float | None = None,
        actor_role: str = "user",
        *,
        idempotency: IdempotencyContext | None = None,
        on_commit: Callable[[], None] | None = None,
    ) -> dict[str, Any] | None:
        """Manually grade or reset a single tracked pick (0 Odds API credits).

        Executes idempotency check + UPDATE + grading_audit_log INSERT + idempotency_keys INSERT
        atomically inside a single DuckDB transaction.
        """
        if status is None and actual_value is None:
            raise ValueError("Debés indicar un estado (WIN/LOSS/PUSH/VOID/PENDING) o un valor real.")

        now_ts = utc_now_naive()
        with PAPER_TRADING_WRITE_LOCK, self._connect_rw() as con:
            con.execute("BEGIN TRANSACTION")
            try:
                cached = check_idempotency_in_tx(con, idempotency)
                if cached is not None:
                    con.execute("ROLLBACK")
                    return {
                        **cached["response"],
                        "_idempotent_replay": True,
                        "_operation_id": cached["operation_id"],
                    }

                row = con.execute(
                    """
                    SELECT
                        pick_id, CAST(game_date AS VARCHAR), game_id, player_id, player_name,
                        team_abbreviation, opponent_abbreviation, stat, bookmaker,
                        line, side, odds_decimal, projected_value, edge,
                        status, actual_value, profit_units, grading_method, odds_source
                    FROM tracked_picks
                    WHERE pick_id = ?
                    LIMIT 1
                    """,
                    [pick_id],
                ).fetchone()
                if row is None:
                    con.execute("ROLLBACK")
                    return None

                line = float(row[9])
                side = str(row[10]).upper()
                odds = float(row[11])
                prev_status = str(row[14]) if row[14] is not None else None
                prev_actual = float(row[15]) if row[15] is not None else None
                prev_profit = float(row[16]) if row[16] is not None else None
                prev_method = str(row[17]) if row[17] is not None else None
                odds_source = str(row[18]) if row[18] is not None else "UNKNOWN"

                clean_actual = round(float(actual_value), 2) if actual_value is not None else None
                if status is not None:
                    new_status = str(status).strip().upper()
                else:
                    assert clean_actual is not None
                    new_status = settle_pick_outcome(side, line, clean_actual)

                profit = compute_pick_profit(new_status, odds, stake=1.0)
                if new_status == "PENDING":
                    clean_actual = None
                    graded_at = None
                    new_method: str | None = None
                else:
                    graded_at = now_ts
                    new_method = GRADING_METHOD_MANUAL

                result_payload = {
                    "pick_id": str(row[0]),
                    "game_date": str(row[1])[:10],
                    "game_id": str(row[2]) if row[2] is not None else None,
                    "player_id": int(row[3]),
                    "player_name": str(row[4]),
                    "team_abbreviation": str(row[5]),
                    "opponent_abbreviation": str(row[6]),
                    "stat": str(row[7]),
                    "bookmaker": str(row[8]),
                    "line": line,
                    "side": side,
                    "odds_decimal": odds,
                    "odds_source": odds_source,
                    "projected_value": float(row[12]),
                    "edge": float(row[13]),
                    "status": new_status,
                    "actual_value": clean_actual,
                    "profit_units": profit,
                    "grading_method": new_method,
                }

                con.execute(
                    """
                    UPDATE tracked_picks
                    SET status = ?, actual_value = ?, profit_units = ?,
                        graded_at = ?, grading_method = ?
                    WHERE pick_id = ?
                    """,
                    [new_status, clean_actual, profit, graded_at, new_method, pick_id],
                )
                record_grading_audit(
                    con,
                    entity_type="PICK",
                    entity_id=str(pick_id),
                    action="MANUAL_GRADE",
                    actor_role=actor_role,
                    prev_status=prev_status,
                    new_status=new_status,
                    prev_actual_value=prev_actual,
                    new_actual_value=clean_actual,
                    prev_profit_units=prev_profit,
                    new_profit_units=profit,
                    prev_grading_method=prev_method,
                    new_grading_method=new_method,
                    created_at=now_ts,
                )
                record_idempotency_in_tx(con, idempotency, result_payload, status_code=200)
                con.execute("COMMIT")
            except Exception:
                con.execute("ROLLBACK")
                raise
            if on_commit is not None:
                on_commit()

        return result_payload

    def get_performance_summary(
        self,
        limit: int = 150,
        game_date_str: str | None = None,
    ) -> dict[str, Any]:
        """Compute live Win Rate, ROI, net units, and breakdowns across ALL tracked picks (or a specific date)."""
        with self._connect_rw() as con:
            rows = con.execute(
                """
                SELECT
                    pick_id, CAST(game_date AS VARCHAR), game_id, player_id, player_name,
                    team_abbreviation, opponent_abbreviation, stat, bookmaker,
                    line, side, odds_decimal, projected_value, edge,
                    status, actual_value, profit_units, grading_method, odds_source
                FROM tracked_picks
                ORDER BY game_date DESC, ABS(edge) DESC
                """
            ).fetchall()

        all_picks = [
            {
                "pick_id": str(r[0]),
                "game_date": str(r[1])[:10],
                "game_id": str(r[2]) if r[2] is not None else None,
                "player_id": int(r[3]),
                "player_name": str(r[4]),
                "team_abbreviation": str(r[5]),
                "opponent_abbreviation": str(r[6]),
                "stat": str(r[7]),
                "bookmaker": str(r[8]),
                "line": float(r[9]),
                "side": str(r[10]),
                "odds_decimal": float(r[11]),
                "projected_value": float(r[12]),
                "edge": float(r[13]),
                "status": str(r[14]),
                "actual_value": float(r[15]) if r[15] is not None else None,
                "profit_units": float(r[16]) if r[16] is not None else None,
                "grading_method": str(r[17]) if r[17] is not None else None,
                "odds_source": str(r[18]) if r[18] is not None else "UNKNOWN",
            }
            for r in rows
        ]

        def _summarize(subset: list[dict[str, Any]]) -> dict[str, Any]:
            return summarize_performance(subset, default_stake=1.0)

        by_date: list[dict[str, Any]] = []
        for dt in sorted({p["game_date"] for p in all_picks}, reverse=True):
            sub = [p for p in all_picks if p["game_date"] == dt]
            by_date.append({"label": dt, **_summarize(sub)})

        selected_date = game_date_str.strip()[:10] if game_date_str and game_date_str.strip() else None
        scoped_picks = (
            [p for p in all_picks if p["game_date"] == selected_date]
            if selected_date
            else all_picks
        )

        overall = _summarize(scoped_picks)

        by_stat: list[dict[str, Any]] = []
        for st in sorted({p["stat"] for p in scoped_picks}):
            sub = [p for p in scoped_picks if p["stat"] == st]
            by_stat.append({"label": st.upper(), **_summarize(sub)})
        by_stat.sort(
            key=lambda b: (
                b["roi_pct"] is not None,
                b["roi_pct"] if b["roi_pct"] is not None else -9999.0,
                b["wins"],
            ),
            reverse=True,
        )

        buckets = [
            ("Edge < 1.0", lambda e: abs(e) < 1.0),
            ("Edge 1.0 – 2.5", lambda e: 1.0 <= abs(e) < 2.5),
            ("Edge 2.5 – 4.0", lambda e: 2.5 <= abs(e) < 4.0),
            ("Edge 4.0+", lambda e: abs(e) >= 4.0),
        ]
        by_edge_bucket: list[dict[str, Any]] = []
        for label, pred in buckets:
            sub = [p for p in scoped_picks if pred(float(p["edge"]))]
            if sub:
                by_edge_bucket.append({"label": label, **_summarize(sub)})

        by_odds_source: list[dict[str, Any]] = []
        for src in sorted({str(p.get("odds_source") or "UNKNOWN") for p in scoped_picks}):
            sub = [p for p in scoped_picks if str(p.get("odds_source") or "UNKNOWN") == src]
            by_odds_source.append({"label": src, **_summarize(sub)})

        settled_scoped = [p for p in scoped_picks if p["status"] in ("WIN", "LOSS", "PUSH", "VOID")]
        odds_transparency = compute_odds_transparency(settled_scoped or scoped_picks)

        return {
            "selected_date": selected_date,
            "overall": overall,
            "by_stat": by_stat,
            "by_edge_bucket": by_edge_bucket,
            "by_date": by_date,
            "by_odds_source": by_odds_source,
            "odds_transparency": odds_transparency,
            "requests_remaining": self.requests_remaining,
            "picks": scoped_picks[:limit],
        }

    @staticmethod
    def _extract_log_stat(row: tuple[Any, ...], stat: str) -> float:
        # row: (game_id, game_date, opp_abbr, is_home, wl, min, pts, reb, ast, stl, blk, tov, fg3m)
        pts = float(row[6] or 0.0)
        reb = float(row[7] or 0.0)
        ast = float(row[8] or 0.0)
        stl = float(row[9] or 0.0)
        blk = float(row[10] or 0.0)
        tov = float(row[11] or 0.0)
        fg3m = float(row[12] or 0.0) if len(row) > 12 else 0.0
        m_min = float(row[5] or 0.0)
        mapping = {
            "min": m_min,
            "pts": pts,
            "reb": reb,
            "ast": ast,
            "pra": pts + reb + ast,
            "pr": pts + reb,
            "pa": pts + ast,
            "ra": reb + ast,
            "stl": stl,
            "blk": blk,
            "tov": tov,
            "fg3m": fg3m,
        }
        return round(mapping.get(stat, 0.0), 1)

    @staticmethod
    def _normalize_without_player_ids(
        without_player_id: int | None = None,
        without_player_ids: list[int] | None = None,
        exclude_player_id: int | None = None,
    ) -> list[int]:
        """Deduplicate and preserve order of excluded player IDs."""
        out: list[int] = []
        seen: set[int] = set()
        raw: list[int] = []
        if without_player_id is not None:
            raw.append(int(without_player_id))
        if without_player_ids:
            raw.extend(int(pid) for pid in without_player_ids)
        for pid in raw:
            if exclude_player_id is not None and pid == int(exclude_player_id):
                continue
            if pid not in seen:
                seen.add(pid)
                out.append(pid)
        return out

    def _build_chart_from_rows(
        self,
        player_id: int,
        rows: list[tuple[Any, ...]],
        stat: str,
        line: float,
        side: str = "OVER",
        without_player_id: int | None = None,
        without_player_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        normalized_without_ids = self._normalize_without_player_ids(
            without_player_id=without_player_id,
            without_player_ids=without_player_ids,
            exclude_player_id=player_id,
        )
        primary_without_id = normalized_without_ids[0] if normalized_without_ids else None
        side_upper = side.upper()
        line_f = float(line)
        games: list[dict[str, Any]] = []
        for r in rows:
            val = self._extract_log_stat(r, stat)
            is_push = abs(val - line_f) < EPSILON
            is_over = (val > line_f) and not is_push
            is_under = (val < line_f) and not is_push
            hit = is_over if side_upper == "OVER" else is_under
            games.append(
                {
                    "game_id": str(r[0]),
                    "game_date": str(r[1])[:10],
                    "opp_abbr": str(r[2]),
                    "is_home": bool(r[3]),
                    "wl": str(r[4]) if r[4] is not None else None,
                    "min": round(float(r[5] or 0.0), 1),
                    "value": val,
                    "hit": hit,
                    "push": is_push,
                    "_is_over": is_over,
                    "_is_under": is_under,
                }
            )

        def _hr(sub: list[dict[str, Any]]) -> dict[str, Any]:
            n = len(sub)
            over_hits = sum(1 for g in sub if g["_is_over"])
            under_hits = sum(1 for g in sub if g["_is_under"])
            pushes = sum(1 for g in sub if g["push"])
            hits = over_hits if side_upper == "OVER" else under_hits
            decided = over_hits + under_hits
            over_pct = round((over_hits / n) * 100.0, 1) if n > 0 else 0.0
            under_pct = round((under_hits / n) * 100.0, 1) if n > 0 else 0.0
            push_pct = round((pushes / n) * 100.0, 1) if n > 0 else 0.0
            pct = over_pct if side_upper == "OVER" else under_pct
            pct_ex_push = round((hits / decided) * 100.0, 1) if decided > 0 else None
            avg_val = round(sum(g["value"] for g in sub) / n, 1) if n > 0 else 0.0
            avg_min = round(sum(g["min"] for g in sub) / n, 1) if n > 0 else 0.0
            return {
                "hits": hits,
                "total": n,
                "pct": pct,
                "over_hits": over_hits,
                "under_hits": under_hits,
                "pushes": pushes,
                "decided": decided,
                "over_pct": over_pct,
                "under_pct": under_pct,
                "push_pct": push_pct,
                "pct_excluding_push": pct_ex_push,
                "avg": avg_val,
                "avg_min": avg_min,
            }

        public_games = [
            {k: v for k, v in g.items() if not k.startswith("_")}
            for g in reversed(games)
        ]

        return {
            "player_id": player_id,
            "stat": stat,
            "line": line_f,
            "side": side_upper,
            "without_player_id": primary_without_id,
            "without_player_ids": normalized_without_ids,
            "l5": _hr(games[:5]),
            "l10": _hr(games[:10]),
            "l15": _hr(games[:15]),
            "l20": _hr(games[:20]),
            "home": _hr([g for g in games if g["is_home"]]),
            "away": _hr([g for g in games if not g["is_home"]]),
            # Chronological order (oldest -> newest) for left-to-right bar chart
            "games": public_games,
        }

    def _batch_fetch_recent_logs(
        self,
        player_ids: list[int],
        limit: int = 20,
        *,
        boundary: HistoryBoundary | None = None,
    ) -> dict[int, list[tuple[Any, ...]]]:
        """Fetch last `limit` played games for many players in ONE single DuckDB query."""
        unique_ids = sorted({int(pid) for pid in player_ids})
        if not unique_ids:
            return {}
        placeholders = ", ".join(["?"] * len(unique_ids))
        with warehouse_history(
            self._connect_rw, boundary, hide_positions=False, tables=("player_game_logs",),
        ) as con:
            rows = con.execute(
                f"""
                WITH ranked AS (
                    SELECT
                        l.player_id,
                        l.game_id,
                        CAST(l.game_date AS VARCHAR) AS game_date,
                        COALESCE(opp.abbreviation, 'OPP') AS opp_abbr,
                        COALESCE(l.is_home, false) AS is_home,
                        l.wl,
                        COALESCE(l.min, 0.0) AS min,
                        COALESCE(l.pts, 0.0) AS pts,
                        COALESCE(l.reb, 0.0) AS reb,
                        COALESCE(l.ast, 0.0) AS ast,
                        COALESCE(l.stl, 0.0) AS stl,
                        COALESCE(l.blk, 0.0) AS blk,
                        COALESCE(l.tov, 0.0) AS tov,
                        COALESCE(l.fg3m, 0.0) AS fg3m,
                        ROW_NUMBER() OVER (
                            PARTITION BY l.player_id
                            ORDER BY l.game_date DESC, l.game_id DESC
                        ) AS rn
                    FROM player_game_logs l
                    LEFT JOIN teams opp ON l.opp_team_id = opp.team_id
                    WHERE l.player_id IN ({placeholders})
                      AND COALESCE(l.min, 0) > 0
                )
                SELECT
                    player_id, game_id, game_date, opp_abbr, is_home, wl,
                    min, pts, reb, ast, stl, blk, tov, fg3m
                FROM ranked
                WHERE rn <= ?
                ORDER BY player_id ASC, rn ASC
                """,
                [*unique_ids, limit],
            ).fetchall()
        by_pid: dict[int, list[tuple[Any, ...]]] = {pid: [] for pid in unique_ids}
        for r in rows:
            by_pid[int(r[0])].append(r[1:])
        return by_pid

    def get_player_chart_data(
        self,
        player_id: int,
        stat: str,
        line: float,
        side: str = "OVER",
        without_player_id: int | None = None,
        limit: int = 20,
        *,
        without_player_ids: list[int] | None = None,
        boundary: HistoryBoundary | None = None,
    ) -> dict[str, Any]:
        """Return recent game logs and exact Hit Rates for a player/stat/line with optional WOWY filter."""
        excluded_ids = self._normalize_without_player_ids(
            without_player_id=without_player_id,
            without_player_ids=without_player_ids,
            exclude_player_id=player_id,
        )
        with warehouse_history(
            self._connect_rw, boundary, hide_positions=False, tables=("player_game_logs",),
        ) as con:
            if excluded_ids:
                placeholders = ", ".join(["?"] * len(excluded_ids))
                if boundary is not None:
                    # Historical replay requires recorded zero minutes for ALL excluded teammates on the same team.
                    rows = con.execute(
                        f"""
                        WITH other_games AS (
                            SELECT game_id, team_id
                            FROM player_game_logs
                            WHERE player_id IN ({placeholders}) AND min = 0
                            GROUP BY game_id, team_id
                            HAVING COUNT(DISTINCT player_id) = ?
                        )
                        SELECT
                            l.game_id,
                            CAST(l.game_date AS VARCHAR),
                            COALESCE(opp.abbreviation, 'OPP'),
                            COALESCE(l.is_home, false),
                            l.wl,
                            COALESCE(l.min, 0.0),
                            COALESCE(l.pts, 0.0),
                            COALESCE(l.reb, 0.0),
                            COALESCE(l.ast, 0.0),
                            COALESCE(l.stl, 0.0),
                            COALESCE(l.blk, 0.0),
                            COALESCE(l.tov, 0.0),
                            COALESCE(l.fg3m, 0.0)
                        FROM player_game_logs l
                        LEFT JOIN teams opp ON l.opp_team_id = opp.team_id
                        INNER JOIN other_games po ON l.game_id = po.game_id AND l.team_id = po.team_id
                        WHERE l.player_id = ?
                          AND COALESCE(l.min, 0) > 0
                        ORDER BY l.game_date DESC, l.game_id DESC
                        LIMIT ?
                        """,
                        [*excluded_ids, len(excluded_ids), player_id, limit],
                    ).fetchall()
                else:
                    # Live charts exclude every game in which ANY selected teammate played.
                    rows = con.execute(
                        f"""
                        WITH other_games AS (
                            SELECT DISTINCT game_id
                            FROM player_game_logs
                            WHERE player_id IN ({placeholders}) AND COALESCE(min, 0) > 0
                        )
                        SELECT
                            l.game_id,
                            CAST(l.game_date AS VARCHAR),
                            COALESCE(opp.abbreviation, 'OPP'),
                            COALESCE(l.is_home, false),
                            l.wl,
                            COALESCE(l.min, 0.0),
                            COALESCE(l.pts, 0.0),
                            COALESCE(l.reb, 0.0),
                            COALESCE(l.ast, 0.0),
                            COALESCE(l.stl, 0.0),
                            COALESCE(l.blk, 0.0),
                            COALESCE(l.tov, 0.0),
                            COALESCE(l.fg3m, 0.0)
                        FROM player_game_logs l
                        LEFT JOIN teams opp ON l.opp_team_id = opp.team_id
                        LEFT JOIN other_games po ON l.game_id = po.game_id
                        WHERE l.player_id = ?
                          AND COALESCE(l.min, 0) > 0
                          AND po.game_id IS NULL
                        ORDER BY l.game_date DESC, l.game_id DESC
                        LIMIT ?
                        """,
                        [*excluded_ids, player_id, limit],
                    ).fetchall()
            else:
                rows = con.execute(
                    """
                    SELECT
                        l.game_id,
                        CAST(l.game_date AS VARCHAR),
                        COALESCE(opp.abbreviation, 'OPP'),
                        COALESCE(l.is_home, false),
                        l.wl,
                        COALESCE(l.min, 0.0),
                        COALESCE(l.pts, 0.0),
                        COALESCE(l.reb, 0.0),
                        COALESCE(l.ast, 0.0),
                        COALESCE(l.stl, 0.0),
                        COALESCE(l.blk, 0.0),
                        COALESCE(l.tov, 0.0),
                        COALESCE(l.fg3m, 0.0)
                    FROM player_game_logs l
                    LEFT JOIN teams opp ON l.opp_team_id = opp.team_id
                    WHERE l.player_id = ?
                      AND COALESCE(l.min, 0) > 0
                    ORDER BY l.game_date DESC, l.game_id DESC
                    LIMIT ?
                    """,
                    [player_id, limit],
                ).fetchall()

        result = self._build_chart_from_rows(
            player_id=player_id,
            rows=rows,
            stat=stat,
            line=line,
            side=side,
            without_player_id=excluded_ids[0] if excluded_ids else None,
            without_player_ids=excluded_ids,
        )
        if boundary is not None:
            result["history_basis"] = "nba_date_approximation"
        return result

    @staticmethod
    def _flip_chart_to_under(over_chart: dict[str, Any]) -> dict[str, Any]:
        """Derive UNDER chart from precomputed OVER chart in O(N) without re-extracting stats."""
        def _flip_hr(hr: dict[str, Any]) -> dict[str, Any]:
            under_hits = int(hr["under_hits"])
            decided = int(hr["decided"])
            pct_ex_push = round((under_hits / decided) * 100.0, 1) if decided > 0 else None
            return {
                **hr,
                "hits": under_hits,
                "pct": hr["under_pct"],
                "pct_excluding_push": pct_ex_push,
            }

        return {
            **over_chart,
            "side": "UNDER",
            "l5": _flip_hr(over_chart["l5"]),
            "l10": _flip_hr(over_chart["l10"]),
            "l15": _flip_hr(over_chart["l15"]),
            "l20": _flip_hr(over_chart["l20"]),
            "home": _flip_hr(over_chart["home"]),
            "away": _flip_hr(over_chart["away"]),
            "games": [
                {**g, "hit": (not g["push"]) and (not g["hit"])}
                for g in over_chart["games"]
            ],
        }


    def build_prop_board(
        self,
        simulator: WhatIfSimulator,
        slate_service: SlateService,
        injury_service: InjuryService,
        game_date_str: str | None = None,
    ) -> dict[str, Any]:
        """Build the visual Outlier-style Prop Board using cached lines, game logs, Spread/Total, and ML.

        Optimizations (Fase 0.5):
        - Single-flight coalescing prevents duplicate concurrent board builds.
        - Complete cache key includes resolved game_date, injury fingerprint, lines fingerprint,
          model_version, and data_version (never serves stale board after injury/line/model change).
        - Reuses ESPN game spreads/totals captured by SlateService (0 extra ESPN HTTP calls).
        - Skips ML simulations for games with zero matched prop lines.
        - Invokes simulate_team in fast board mode (skips unused TreeSHAP & base projections).
        - Eliminates duplicate _build_chart_from_rows work for UNDER recommendations.
        - Never consumes The Odds API credits.
        """
        requested_date = None
        if game_date_str:
            with suppress(ValueError):
                requested_date = date.fromisoformat(game_date_str[:10])
        if requested_date is not None and requested_date < nba_today():
            return {
                "game_date": requested_date.isoformat(),
                "games": [],
                "total_props": 0,
                "requests_remaining": self.requests_remaining,
                "items": [],
                "meta": {"history_basis": "point_in_time_unavailable"},
            }
        telemetry = get_usage_telemetry()
        slate = slate_service.get_today_slate(game_date=game_date_str)
        ref_date = date.fromisoformat(str(slate["game_date"])[:10])
        games = slate.get("games") or []
        inj_data = injury_service.get_injuries()
        by_name: dict[str, dict[str, str]] = inj_data.get("by_name") or {}
        by_team: dict[str, list[dict[str, str]]] = inj_data.get("by_team") or {}
        inj_fp = str(inj_data.get("fingerprint") or compute_injuries_fingerprint(by_name))

        lines_fresh = self.get_lines_freshness(ref_date)
        lines_fp = f"{lines_fresh['count']}:{lines_fresh['fetched_at'] or 'none'}:{lines_fresh['freshness']}"
        model_ver = str(getattr(simulator, "model_version", "v0"))
        data_ver = str(getattr(simulator, "data_version", "v0"))
        slate_fp = hashlib.sha256(
            "|".join(f"{g.get('game_id')}:{g.get('game_status')}" for g in games).encode("utf-8")
        ).hexdigest()[:12]
        cache_key = f"{ref_date.isoformat()}|{inj_fp}|{lines_fp}|{model_ver}|{data_ver}|{slate_fp}"

        def _live_board_meta(*, cache_hit: bool, board_age_s: float) -> dict[str, Any]:
            return {
                "cache_hit": cache_hit,
                "board_cache_age_seconds": round(max(0.0, board_age_s), 1),
                "lines_freshness": lines_fresh["freshness"],
                "lines_fetched_at": lines_fresh["fetched_at"],
                "lines_age_seconds": lines_fresh["age_seconds"],
                "lines_stale": lines_fresh["stale"],
                "injuries_freshness": inj_data.get(
                    "freshness", "fresh" if not inj_data.get("fallback") else "unavailable"
                ),
                "injuries_stale": bool(inj_data.get("stale", False)),
                "injuries_age_seconds": inj_data.get("age_seconds"),
                "injuries_updated_at": inj_data.get("updated_at"),
                "slate_freshness": slate.get(
                    "freshness", "fresh" if not slate.get("fallback") else "fallback"
                ),
                "slate_age_seconds": slate.get("age_seconds"),
                "slate_source": slate.get("source"),
                "budget_status": self.budget.status_label(),
            }

        now = time.monotonic()
        with self._board_cache_lock:
            cached = self._board_cache.get(cache_key)
            if cached is not None:
                c_ts, c_payload = cached
                effective_ttl = 60.0 if c_payload.get("total_props", 0) == 0 else float(self.board_cache_ttl_seconds)
                if (now - c_ts) < effective_ttl:
                    telemetry.record_cache_hit("props_board")
                    return {
                        **c_payload,
                        "requests_remaining": self.requests_remaining,
                        "meta": _live_board_meta(cache_hit=True, board_age_s=now - c_ts),
                    }

        telemetry.record_cache_miss("props_board")

        def _compute_board() -> dict[str, Any]:
            # Re-check cache inside single-flight
            with self._board_cache_lock:
                inner = self._board_cache.get(cache_key)
                if inner is not None:
                    c_ts, c_payload = inner
                    effective_ttl = 60.0 if c_payload.get("total_props", 0) == 0 else float(self.board_cache_ttl_seconds)
                    inner_now = time.monotonic()
                    if (inner_now - c_ts) < effective_ttl:
                        return {
                            **c_payload,
                            "requests_remaining": self.requests_remaining,
                            "meta": _live_board_meta(cache_hit=True, board_age_s=inner_now - c_ts),
                        }

            lines = self.get_lines_for_date(ref_date, include_provenance=True)
            game_odds_by_event = self.get_game_odds_for_date(ref_date)

            # Reuse FREE ESPN spreads/totals captured during SlateService fetch (0 extra HTTP calls!)
            if not game_odds_by_event and games:
                shared_rows = (
                    slate_service.get_cached_espn_game_odds(ref_date)
                    if hasattr(slate_service, "get_cached_espn_game_odds")
                    else None
                )
                if shared_rows:
                    self._cache_shared_espn_game_odds(ref_date, shared_rows)
                    game_odds_by_event = self.get_game_odds_for_date(ref_date)
                else:
                    self.fetch_and_cache_game_odds(target_date=ref_date, force_refresh=False)
                    game_odds_by_event = self.get_game_odds_for_date(ref_date)

            def _team_injuries(abbr: str) -> tuple[list[str], list[str]]:
                recs = by_team.get(abbr.upper()) or []
                outs = [str(r["player_name"]) for r in recs if r.get("status") == "OUT"]
                dtds = [str(r["player_name"]) for r in recs if r.get("status") == "DTD"]
                return outs, dtds

            game_meta_list: list[dict[str, Any]] = []
            for g in games:
                a_abbr = str(g["away_abbr"])
                h_abbr = str(g["home_abbr"])
                ev_od = game_odds_by_event.get(f"{a_abbr}@{h_abbr}")
                sp_home = ev_od.get("spread_home") if ev_od else None
                sp_away = ev_od.get("spread_away") if ev_od else None
                tot_pts = ev_od.get("total_points") if ev_od else None
                a_outs, a_dtd = _team_injuries(a_abbr)
                h_outs, h_dtd = _team_injuries(h_abbr)
                game_meta_list.append(
                    {
                        "game_id": str(g["game_id"]),
                        "away_team_id": int(g["away_team_id"]),
                        "home_team_id": int(g["home_team_id"]),
                        "away_abbr": a_abbr,
                        "home_abbr": h_abbr,
                        "game_status": str(g.get("game_status") or ""),
                        "away_b2b": bool(g.get("away_b2b", False)),
                        "home_b2b": bool(g.get("home_b2b", False)),
                        "spread_home": sp_home,
                        "spread_away": sp_away,
                        "total_points": tot_pts,
                        "blowout_risk": bool(sp_home is not None and abs(float(sp_home)) >= 11.5),
                        "away_outs": a_outs,
                        "home_outs": h_outs,
                        "away_dtd": a_dtd,
                        "home_dtd": h_dtd,
                    }
                )

            board_meta = {
                "cache_hit": False,
                "lines_freshness": lines_fresh["freshness"],
                "lines_fetched_at": lines_fresh["fetched_at"],
                "lines_age_seconds": lines_fresh["age_seconds"],
                "lines_stale": lines_fresh["stale"],
                "injuries_freshness": inj_data.get("freshness", "fresh" if not inj_data.get("fallback") else "unavailable"),
                "injuries_stale": bool(inj_data.get("stale", False)),
                "injuries_age_seconds": inj_data.get("age_seconds"),
                "injuries_updated_at": inj_data.get("updated_at"),
                "slate_freshness": slate.get("freshness", "fresh" if not slate.get("fallback") else "fallback"),
                "slate_source": slate.get("source"),
                "budget_status": self.budget.status_label(),
            }

            # Fast-path: if no prop lines are cached for this date yet, skip ML simulations completely
            if not lines:
                result = {
                    "game_date": ref_date.isoformat(),
                    "games": game_meta_list,
                    "total_props": 0,
                    "requests_remaining": self.requests_remaining,
                    "items": [],
                    "meta": board_meta,
                }
                with self._board_cache_lock:
                    self._board_cache[cache_key] = (time.monotonic(), result)
                return result

            lines_by_player: dict[str, list[dict[str, Any]]] = {}
            for ln in lines:
                lines_by_player.setdefault(ln["player_name_norm"], []).append(ln)

            # 1. Simulate ONLY games with at least one matched prop line (skipping unused games & TreeSHAP)
            game_sims: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = []
            matched_pids: set[int] = set()

            for g in games:
                away_id = int(g["away_team_id"])
                home_id = int(g["home_team_id"])

                if not (
                    self._team_has_matched_lines(simulator, away_id, lines_by_player, limit=10)
                    or self._team_has_matched_lines(simulator, home_id, lines_by_player, limit=10)
                ):
                    continue

                away_outs = self._resolve_out_player_ids(
                    simulator=simulator,
                    team_id=away_id,
                    opponent_team_id=home_id,
                    is_back_to_back=bool(g.get("away_b2b", False)),
                    is_home=False,
                    by_name=by_name,
                    limit=10,
                )
                home_outs = self._resolve_out_player_ids(
                    simulator=simulator,
                    team_id=home_id,
                    opponent_team_id=away_id,
                    is_back_to_back=bool(g.get("home_b2b", False)),
                    is_home=True,
                    by_name=by_name,
                    limit=10,
                )

                board_pred_cutoff = utc_now()
                away_sim = self._simulate_team_fast(
                    simulator,
                    team_id=away_id,
                    opponent_team_id=home_id,
                    out_player_ids=away_outs,
                    opponent_out_player_ids=home_outs,
                    is_back_to_back=bool(g.get("away_b2b", False)),
                    is_home=False,
                    limit=10,
                    game_date_str=ref_date.isoformat(),
                    game_id=str(g["game_id"]),
                    prediction_cutoff=board_pred_cutoff,
                    injury_context=inj_data,
                    source="props_board",
                )
                home_sim = self._simulate_team_fast(
                    simulator,
                    team_id=home_id,
                    opponent_team_id=away_id,
                    out_player_ids=home_outs,
                    opponent_out_player_ids=away_outs,
                    is_back_to_back=bool(g.get("home_b2b", False)),
                    is_home=True,
                    limit=10,
                    game_date_str=ref_date.isoformat(),
                    game_id=str(g["game_id"]),
                    prediction_cutoff=board_pred_cutoff,
                    injury_context=inj_data,
                    source="props_board",
                )
                game_sims.append((g, away_sim, home_sim))

                for payload in (away_sim, home_sim):
                    for row in payload["rows"]:
                        if row["is_out"] or row["scenario"] is None:
                            continue
                        if normalize_name(str(row["player_name"])) in lines_by_player:
                            matched_pids.add(int(row["player_id"]))

            # 2. Fetch last 20 game logs for ALL matched players in ONE single DuckDB query
            logs_by_pid = self._batch_fetch_recent_logs(list(matched_pids), limit=20)

            board_items: list[dict[str, Any]] = []
            board_bindings: list[dict[str, Any]] = []
            for g, away_sim, home_sim in game_sims:
                away_abbr = str(g["away_abbr"])
                home_abbr = str(g["home_abbr"])
                game_id = str(g["game_id"])

                for payload, opp_payload, is_home_side in (
                    (away_sim, home_sim, False),
                    (home_sim, away_sim, True),
                ):
                    team_abbr = str(payload["team_abbreviation"])
                    opp_abbr = str(payload["opponent_abbreviation"])
                    opp_def = payload.get("opponent_defense")
                    run_meta = (
                        simulator.get_run_meta(payload)
                        if hasattr(simulator, "get_run_meta")
                        else None
                    )
                    pred_ids_map = (run_meta or {}).get("prediction_ids") or {}
                    run_id_for_payload = (run_meta or {}).get("run_id")
                    team_id_val = payload.get("team_id") or (
                        g["home_team_id"] if is_home_side else g["away_team_id"]
                    )
                    opp_team_id_val = (
                        opp_payload.get("team_id")
                        or payload.get("opponent_team_id")
                        or (g["away_team_id"] if is_home_side else g["home_team_id"])
                    )
                    teammates = [
                        {
                            "player_id": int(r["player_id"]),
                            "player_name": str(r["player_name"]),
                            "is_out": bool(r["is_out"]),
                        }
                        for r in payload["rows"][:10]
                    ]
                    opponent_players = [
                        {
                            "player_id": int(r["player_id"]),
                            "player_name": str(r["player_name"]),
                            "is_out": bool(r["is_out"]),
                        }
                        for r in opp_payload["rows"][:8]
                    ]
                    out_names = [str(r["player_name"]) for r in payload["rows"] if r.get("is_out")]
                    opp_out_names = [
                        str(r["player_name"]) for r in opp_payload["rows"] if r.get("is_out")
                    ]

                    for row in payload["rows"]:
                        if row["is_out"] or row["scenario"] is None:
                            continue
                        pid = int(row["player_id"])
                        p_name = str(row["player_name"])
                        p_norm = normalize_name(p_name)
                        p_lines = lines_by_player.get(p_norm)
                        if not p_lines:
                            continue

                        inj_rec = by_name.get(p_norm)
                        scen = row["scenario"]
                        player_log_rows = logs_by_pid.get(pid, [])

                        for ln in p_lines:
                            stat = ln["stat"]
                            line_val = float(ln["line"])

                            # Compute real historical Hit Rates ONCE in memory from batched logs
                            over_chart = self._build_chart_from_rows(
                                player_id=pid,
                                rows=player_log_rows,
                                stat=stat,
                                line=line_val,
                                side="OVER",
                            )

                            if hasattr(scen, stat):
                                ml_proj = round(float(getattr(scen, stat)), 1)
                            elif stat == "fg3m":
                                avg_m10 = float(over_chart["l10"]["avg_min"] or 0.0)
                                avg_3m10 = float(over_chart["l10"]["avg"] or 0.0)
                                scale = (float(scen.min) / avg_m10) if avg_m10 > 0 else 1.0
                                ml_proj = round(max(0.0, avg_3m10 * scale), 1)
                            else:
                                continue
                            ml_edge = round(ml_proj - line_val, 1)
                            l10_over_pct = float(over_chart["l10"]["over_pct"])
                            l10_under_pct = float(over_chart["l10"]["under_pct"])

                            if l10_over_pct > l10_under_pct:
                                rec_side = "OVER"
                            elif l10_under_pct > l10_over_pct:
                                rec_side = "UNDER"
                            else:
                                rec_side = "OVER" if ml_edge >= 0 else "UNDER"

                            chart = (
                                over_chart
                                if rec_side == "OVER"
                                else self._flip_chart_to_under(over_chart)
                            )

                            raw_odds = (
                                ln["over_odds"] if rec_side == "OVER" else ln["under_odds"]
                            )
                            odds_dec, odds_source = resolve_odds_with_source(raw_odds)
                            pred_id = pred_ids_map.get((pid, stat))
                            if pred_id and run_id_for_payload:
                                bind_now = utc_now()
                                side_cap_id = (
                                    ln.get("over_capture_id")
                                    if rec_side == "OVER"
                                    else ln.get("under_capture_id")
                                )
                                side_sel_ord = (
                                    ln.get("over_selection_ordinal")
                                    if rec_side == "OVER"
                                    else ln.get("under_selection_ordinal")
                                )
                                board_bindings.append(
                                    {
                                        "prediction_id": pred_id,
                                        "run_id": run_id_for_payload,
                                        "binding_source": "props_board",
                                        "bound_at": bind_now,
                                        "binding_cutoff": bind_now,
                                        "event_id": ln.get("event_id"),
                                        "bookmaker": ln.get("bookmaker"),
                                        "stat": stat,
                                        "side": rec_side,
                                        "line": line_val,
                                        "decimal_price": float(odds_dec),
                                        "edge": ml_edge,
                                        "player_name": p_name,
                                        "nba_player_id": pid,
                                        "odds_source": odds_source,
                                        "odds_capture_id": side_cap_id,
                                        "odds_selection_ordinal": side_sel_ord,
                                    }
                                )

                            ml_agrees = (rec_side == "OVER" and ml_edge > 0.3) or (
                                rec_side == "UNDER" and ml_edge < -0.3
                            )

                            ev_odds = game_odds_by_event.get(
                                f"{away_abbr}@{home_abbr}"
                            ) or game_odds_by_event.get(ln["event_id"])
                            team_spread: float | None = None
                            game_total: float | None = None
                            if ev_odds:
                                team_spread = (
                                    ev_odds["spread_home"] if is_home_side else ev_odds["spread_away"]
                                )
                                game_total = ev_odds["total_points"]
                            blowout_risk = team_spread is not None and abs(team_spread) >= 11.5

                            hr10 = float(chart["l10"]["pct"])
                            hr5 = float(chart["l5"]["pct"])
                            score = 0.55 * hr10 + 0.25 * hr5 + (15.0 if ml_agrees else 0.0)
                            if blowout_risk and rec_side == "OVER":
                                score -= 10.0
                            conviction = round(max(0.0, min(100.0, score)))

                            board_items.append(
                                {
                                    "id": f"{ref_date.isoformat()}_{pid}_{stat}",
                                    "game_id": game_id,
                                    "game_date": ref_date.isoformat(),
                                    "player_id": pid,
                                    "player_name": p_name,
                                    "pos_group": str(row["pos_group"]),
                                    "team_id": int(team_id_val),
                                    "opponent_team_id": int(opp_team_id_val),
                                    "team_abbreviation": team_abbr,
                                    "opponent_abbreviation": opp_abbr,
                                    "is_home": is_home_side,
                                    "is_back_to_back": bool(payload["is_back_to_back"]),
                                    "injury_status": inj_rec["status"] if inj_rec else None,
                                    "injury_note": inj_rec["comment"] if inj_rec else None,
                                    "team_outs": out_names,
                                    "opponent_outs": opp_out_names,
                                    "stat": stat,
                                    "bookmaker": ln["bookmaker"],
                                    "line": line_val,
                                    "recommended_side": rec_side,
                                    "odds_decimal": round(float(odds_dec), 2),
                                    "odds_source": odds_source,
                                    "over_odds": ln["over_odds"],
                                    "under_odds": ln["under_odds"],
                                    "ml_projection": ml_proj,
                                    "ml_edge": ml_edge,
                                    "ml_agrees": ml_agrees,
                                    "conviction_score": conviction,
                                    "team_spread": team_spread,
                                    "game_total": game_total,
                                    "blowout_risk": blowout_risk,
                                    "opp_def_rank": opp_def.def_rating_rank if opp_def else None,
                                    "opp_def_rating_10": opp_def.def_rating_10 if opp_def else None,
                                    "opp_pace_rank": opp_def.pace_rank if opp_def else None,
                                    "l5": chart["l5"],
                                    "l10": chart["l10"],
                                    "l20": chart["l20"],
                                    "home_split": chart["home"],
                                    "away_split": chart["away"],
                                    "games": chart["games"],
                                    "teammates": [t for t in teammates if t["player_id"] != pid],
                                    "opponent_players": opponent_players,
                                }
                            )

            if board_bindings:
                self._persist_prediction_market_bindings(board_bindings, simulator=simulator)
            board_items.sort(
                key=lambda x: (x["conviction_score"], x["l10"]["pct"], abs(x["ml_edge"])),
                reverse=True,
            )

            result = {
                "game_date": ref_date.isoformat(),
                "games": game_meta_list,
                "total_props": len(board_items),
                "requests_remaining": self.requests_remaining,
                "items": board_items,
                "meta": board_meta,
            }
            with self._board_cache_lock:
                # Bound in-memory board cache size
                if len(self._board_cache) >= 16:
                    oldest_k = min(self._board_cache.items(), key=lambda kv: kv[1][0])[0]
                    self._board_cache.pop(oldest_k, None)
                self._board_cache[cache_key] = (time.monotonic(), result)
            return result

        result, _dedup = self._board_flight.do(
            f"board:{cache_key}",
            _compute_board,
            on_dedup=lambda: telemetry.record_deduplicated("props_board"),
        )
        return result
