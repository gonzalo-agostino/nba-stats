"""NBA slate fetcher supporting any date with single-flight, differentiated TTLs, and ESPN odds sharing."""

from __future__ import annotations

import logging
import threading
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb
import requests
from nba_api.live.nba.endpoints import scoreboard as live_scoreboard
from nba_api.stats.endpoints import ScoreboardV2
from nba_api.stats.library.http import STATS_HEADERS

from nba_stats.api.cache_control import SingleFlightGroup, get_usage_telemetry
from nba_stats.api.injuries import ESPN_TO_NBA_ABBR
from nba_stats.api.paper_trading import nba_today, utc_now_naive

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 5 * 60
HISTORICAL_CACHE_TTL_SECONDS = 24 * 60 * 60
FALLBACK_CACHE_TTL_SECONDS = 60
MAX_CACHE_ENTRIES = 64
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"


def _nba_today() -> date:
    """Return the active NBA schedule date in US Eastern Time (America/New_York, 04:00 ET rollover)."""
    return nba_today()


class SlateService:
    """Fetches scheduled NBA games for any date and enriches them with B2B flags from DuckDB.

    Optimizations (Fase 0.5):
    - Single-flight coalescing prevents concurrent thundering-herd requests.
    - Unified cache key linking default upcoming slate to its resolved ISO date.
    - Differentiated TTLs: 5 min for today/upcoming, 24h for finalized historical dates, 60s for fallbacks.
    - Stale-if-error: transient failures never overwrite a valid cached slate.
    - Caches `teams` lookup in memory and shares parsed ESPN spreads/totals with `OddsService`.
    - Avoids slow `ScoreboardV2` fallback on legitimate ESPN 200 OK off-days.
    """

    def __init__(
        self,
        duckdb_path: Path,
        ttl_seconds: int = CACHE_TTL_SECONDS,
        historical_ttl_seconds: int = HISTORICAL_CACHE_TTL_SECONDS,
    ) -> None:
        self.duckdb_path = duckdb_path
        self.ttl_seconds = max(30, int(ttl_seconds))
        self.historical_ttl_seconds = max(self.ttl_seconds, int(historical_ttl_seconds))
        self._lock = threading.RLock()
        self._single_flight = SingleFlightGroup(wait_timeout_seconds=30.0)
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}
        self._default_resolved_key: str | None = None
        self._team_map_cache: dict[int, str] | None = None
        # Shared ESPN spreads/totals parsed while fetching ESPN scoreboard (0 extra HTTP calls for OddsService)
        self._espn_odds_cache: dict[date, tuple[float, list[tuple[Any, ...]]]] = {}

    def clear_cache(self) -> None:
        with self._lock:
            self._cache.clear()
            self._default_resolved_key = None
            self._team_map_cache = None
            self._espn_odds_cache.clear()

    def get_cached_espn_game_odds(self, target_date: date, max_age_seconds: float = 900.0) -> list[tuple[Any, ...]] | None:
        """Return recently parsed ESPN game odds for target_date if captured during a slate fetch."""
        with self._lock:
            entry = self._espn_odds_cache.get(target_date)
            if entry is None:
                return None
            ts, rows = entry
            if (time.monotonic() - ts) <= max_age_seconds and rows:
                return list(rows)
            return None

    def cache_info(self) -> dict[str, Any]:
        with self._lock:
            return {
                "entries": len(self._cache),
                "max_entries": MAX_CACHE_ENTRIES,
                "ttl_today_seconds": self.ttl_seconds,
                "ttl_historical_seconds": self.historical_ttl_seconds,
                "espn_shared_odds_dates": len(self._espn_odds_cache),
            }

    def _effective_ttl(self, payload: dict[str, Any], today: date) -> float:
        if payload.get("fallback"):
            return float(FALLBACK_CACHE_TTL_SECONDS)
        try:
            pdate = date.fromisoformat(str(payload.get("game_date") or "")[:10])
        except ValueError:
            return float(self.ttl_seconds)
        games = payload.get("games") or []
        if pdate < today and games:
            all_final = all("final" in str(g.get("game_status") or "").lower() for g in games)
            if all_final:
                return float(self.historical_ttl_seconds)
        return float(self.ttl_seconds)

    def _evict_if_needed_locked(self) -> None:
        if len(self._cache) <= MAX_CACHE_ENTRIES:
            return
        oldest_key = min(self._cache.items(), key=lambda kv: kv[1][0])[0]
        self._cache.pop(oldest_key, None)

    def _fetch_live_scoreboard_dict(self) -> dict[str, Any]:
        telemetry = get_usage_telemetry()
        t0 = time.perf_counter()
        try:
            sb = live_scoreboard.ScoreBoard(timeout=10)
            data = sb.get_dict()
            telemetry.record_request("nba_cdn", latency_ms=(time.perf_counter() - t0) * 1000.0, ok=True)
            return data
        except Exception as exc:
            telemetry.record_request(
                "nba_cdn",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out="timeout" in str(exc).lower(),
                error=str(exc),
            )
            raise

    def _fetch_scoreboard_v2_games(self, target_date: date) -> list[dict[str, Any]]:
        telemetry = get_usage_telemetry()
        t0 = time.perf_counter()
        try:
            sb = ScoreboardV2(
                game_date=target_date.strftime("%Y-%m-%d"),
                headers=dict(STATS_HEADERS),
                timeout=15,
            )
            frames = sb.get_data_frames()
            telemetry.record_request("nba_stats", latency_ms=(time.perf_counter() - t0) * 1000.0, ok=True)
        except Exception as exc:
            telemetry.record_request(
                "nba_stats",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                ok=False,
                timed_out="timeout" in str(exc).lower(),
                error=str(exc),
            )
            raise

        if not frames or frames[0].empty:
            return []
        header_df = frames[0]
        team_abbr_map = self._team_id_to_abbr()
        games: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        for _, row in header_df.iterrows():
            gid = str(row["GAME_ID"])
            if gid in seen_ids:
                continue
            seen_ids.add(gid)
            away_id = int(row["VISITOR_TEAM_ID"])
            home_id = int(row["HOME_TEAM_ID"])
            games.append(
                {
                    "game_id": gid,
                    "away_team_id": away_id,
                    "away_abbr": team_abbr_map.get(away_id, str(away_id)),
                    "home_team_id": home_id,
                    "home_abbr": team_abbr_map.get(home_id, str(home_id)),
                    "game_status": str(row.get("GAME_STATUS_TEXT") or "Scheduled").strip(),
                    "schedule_source": "nba_stats_scoreboard_v2",
                }
            )
        return games

    def _team_abbr_to_id(self) -> dict[str, int]:
        return {abbr: tid for tid, abbr in self._team_id_to_abbr().items()}

    def _fetch_espn_scoreboard_games_with_status(
        self,
        target_date: date,
    ) -> tuple[list[dict[str, Any]], bool]:
        """Fetch ESPN public scoreboard. Returns (games, request_succeeded)."""
        telemetry = get_usage_telemetry()
        t0 = time.perf_counter()
        try:
            resp = requests.get(
                ESPN_SCOREBOARD_URL,
                params={"dates": target_date.strftime("%Y%m%d")},
                timeout=10,
            )
            resp.raise_for_status()
            payload = resp.json()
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
            logger.warning("ESPN scoreboard fallback failed for %s: %s", target_date, exc)
            return [], False

        abbr_to_id = self._team_abbr_to_id()
        games: list[dict[str, Any]] = []
        odds_rows: list[tuple[Any, ...]] = []
        now_ts = utc_now_naive()
        seen_matchups: set[tuple[int, int]] = set()
        for ev in payload.get("events") or []:
            comps = ev.get("competitions") or []
            if not comps:
                continue
            comp = comps[0]
            home_abbr = ""
            away_abbr = ""
            home_score = ""
            away_score = ""
            for c in comp.get("competitors") or []:
                raw_abbr = str((c.get("team") or {}).get("abbreviation") or "").upper()
                nba_abbr = ESPN_TO_NBA_ABBR.get(raw_abbr, raw_abbr)
                score = str(c.get("score") or "").strip()
                if c.get("homeAway") == "home":
                    home_abbr = nba_abbr
                    home_score = score
                elif c.get("homeAway") == "away":
                    away_abbr = nba_abbr
                    away_score = score

            # Also capture embedded ESPN spreads/totals so OddsService avoids a 2nd identical HTTP request
            odds_list = comp.get("odds") or []
            if odds_list and home_abbr and away_abbr:
                od = odds_list[0]
                provider = str((od.get("provider") or {}).get("name") or "ESPN").strip()
                total_val = od.get("overUnder")
                total_points = float(total_val) if total_val is not None else None
                raw_spread = od.get("spread")
                spread_home = float(raw_spread) if raw_spread is not None else None
                spread_away = round(-spread_home, 1) if spread_home is not None else None
                if spread_home is not None or total_points is not None:
                    odds_rows.append(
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

            away_id = abbr_to_id.get(away_abbr)
            home_id = abbr_to_id.get(home_abbr)
            if not away_id or not home_id or (away_id, home_id) in seen_matchups:
                continue
            seen_matchups.add((away_id, home_id))

            status_type = ((comp.get("status") or {}).get("type") or {})
            short_detail = str(status_type.get("shortDetail") or status_type.get("description") or "Scheduled").strip()
            raw_state = str(status_type.get("state") or "").strip().lower()
            if status_type.get("completed") and away_score and home_score:
                status_text = f"Final ({away_score}-{home_score})"
            elif raw_state == "in" and away_score and home_score:
                status_text = f"{short_detail} ({away_score}-{home_score})"
            else:
                status_text = short_detail

            status_name = str(status_type.get("name") or "").strip() or None
            commence_iso = str(comp.get("date") or ev.get("date") or "").strip() or None
            games.append(
                {
                    "game_id": f"espn_{ev.get('id') or f'{away_abbr}_{home_abbr}'}",
                    "away_team_id": away_id,
                    "away_abbr": away_abbr,
                    "home_team_id": home_id,
                    "home_abbr": home_abbr,
                    "game_status": status_text,
                    "status_name": status_name,
                    "commence_time_utc": commence_iso,
                    "game_state": raw_state or None,
                    "schedule_source": "espn_scoreboard",
                }
            )

        if odds_rows:
            with self._lock:
                self._espn_odds_cache[target_date] = (time.monotonic(), odds_rows)
        return games, True

    def _fetch_espn_scoreboard_games(self, target_date: date) -> list[dict[str, Any]]:
        """Cloud-safe public ESPN NBA scoreboard fallback (works even when stats.nba.com blocks cloud IPs)."""
        games, _ok = self._fetch_espn_scoreboard_games_with_status(target_date)
        return games

    def _fetch_scheduled_games_resilient(self, target_date: date) -> list[dict[str, Any]]:
        """Try ESPN public scoreboard first (fast & cloud-safe); only fall back to ScoreboardV2 if ESPN failed."""
        games, espn_ok = self._fetch_espn_scoreboard_games_with_status(target_date)
        if games or espn_ok:
            return games
        try:
            return self._fetch_scoreboard_v2_games(target_date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ScoreboardV2 fallback also failed for %s: %s", target_date, exc)
            return []

    def _team_id_to_abbr(self) -> dict[int, str]:
        with self._lock:
            if self._team_map_cache:
                return dict(self._team_map_cache)
        if not self.duckdb_path.exists():
            return {}
        try:
            # Match app/service RW connection mode; DuckDB rejects mixed read_only=True/False in one process.
            with duckdb.connect(str(self.duckdb_path)) as con:
                rows = con.execute("SELECT team_id, abbreviation FROM teams").fetchall()
            mapping = {int(r[0]): str(r[1]) for r in rows}
            if mapping:
                with self._lock:
                    self._team_map_cache = mapping
            return mapping
        except duckdb.Error:
            return {}

    def _fetch_duckdb_games_for_date(self, target_date: date) -> list[dict[str, Any]]:
        if not self.duckdb_path.exists():
            return []
        try:
            # Match app/service RW connection mode; DuckDB rejects mixed read_only=True/False in one process.
            with duckdb.connect(str(self.duckdb_path)) as con:
                rows = con.execute(
                    """
                    SELECT
                        g.game_id,
                        g.away_team_id,
                        ta.abbreviation AS away_abbr,
                        g.home_team_id,
                        th.abbreviation AS home_abbr,
                        g.away_pts,
                        g.home_pts
                    FROM games g
                    JOIN teams ta ON g.away_team_id = ta.team_id
                    JOIN teams th ON g.home_team_id = th.team_id
                    WHERE g.game_date = ?
                    ORDER BY g.game_id
                    """,
                    [target_date],
                ).fetchall()
            return [
                {
                    "game_id": str(r[0]),
                    "away_team_id": int(r[1]),
                    "away_abbr": str(r[2]),
                    "home_team_id": int(r[3]),
                    "home_abbr": str(r[4]),
                    "game_status": f"Final ({int(r[5])}-{int(r[6])})"
                    if r[5] is not None and r[6] is not None
                    else "Final",
                    "game_state": "post",
                    "schedule_source": "duckdb_historical",
                }
                for r in rows
            ]
        except duckdb.Error as exc:
            logger.warning("Could not query games for %s from DuckDB: %s", target_date, exc)
            return []

    def _teams_played_yesterday(self, ref_date: date) -> set[int]:
        yesterday = ref_date - timedelta(days=1)
        if not self.duckdb_path.exists():
            return set()
        try:
            # Match app/service RW connection mode; DuckDB rejects mixed read_only=True/False in one process.
            with duckdb.connect(str(self.duckdb_path)) as con:
                rows = con.execute(
                    "SELECT DISTINCT team_id FROM team_game_logs WHERE game_date = ?",
                    [yesterday],
                ).fetchall()
            return {int(r[0]) for r in rows}
        except duckdb.Error as exc:
            logger.warning("Could not query yesterday's games from DuckDB: %s", exc)
            return set()

    def _parse_live_scoreboard(self) -> tuple[date | None, list[dict[str, Any]]]:
        raw = self._fetch_live_scoreboard_dict()
        sb_data = raw.get("scoreboard", {})
        gdate_str = str(sb_data.get("gameDate") or "")
        sb_date: date | None = None
        if gdate_str:
            try:
                sb_date = date.fromisoformat(gdate_str[:10])
            except ValueError:
                sb_date = None

        games: list[dict[str, Any]] = []
        for g in sb_data.get("games") or []:
            away = g.get("awayTeam") or {}
            home = g.get("homeTeam") or {}
            away_id = int(away.get("teamId") or 0)
            home_id = int(home.get("teamId") or 0)
            if away_id and home_id:
                gs_num = int(g.get("gameStatus") or 0)
                g_state = "pre" if gs_num == 1 else "in" if gs_num == 2 else "post" if gs_num == 3 else None
                games.append(
                    {
                        "game_id": str(g.get("gameId") or ""),
                        "away_team_id": away_id,
                        "away_abbr": str(away.get("teamTricode") or "").upper(),
                        "home_team_id": home_id,
                        "home_abbr": str(home.get("teamTricode") or "").upper(),
                        "game_status": str(g.get("gameStatusText") or "Scheduled").strip(),
                        "commence_time_utc": str(g.get("gameTimeUTC") or "").strip() or None,
                        "game_state": g_state,
                        "status_code": gs_num or None,
                        "schedule_source": "nba_cdn_live",
                    }
                )
        return sb_date, games

    def get_today_slate(
        self,
        game_date: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
        telemetry = get_usage_telemetry()
        today = _nba_today()
        explicit_date = bool(game_date)
        target_date = today
        if game_date:
            try:
                target_date = date.fromisoformat(game_date[:10])
            except ValueError:
                target_date = today
                explicit_date = False

        cache_key = target_date.isoformat() if explicit_date else "__default_upcoming__"
        now = time.monotonic()

        with self._lock:
            entry = self._cache.get(cache_key)
            if entry is None and not explicit_date and self._default_resolved_key:
                entry = self._cache.get(self._default_resolved_key)
            if not force_refresh and entry is not None:
                ts, cached_payload = entry
                age = max(0.0, now - ts)
                if age < self._effective_ttl(cached_payload, today):
                    telemetry.record_cache_hit("espn_scoreboard")
                    return {
                        **cached_payload,
                        "cached": True,
                        "stale": False,
                        "freshness": "fresh" if not cached_payload.get("fallback") else "fallback",
                        "age_seconds": round(age, 1),
                    }

        telemetry.record_cache_miss("espn_scoreboard")
        flight_key = f"slate:{cache_key}:{'force' if force_refresh else 'normal'}"

        def _fetch() -> dict[str, Any]:
            fetch_now = time.monotonic()
            source = "unknown"
            try:
                raw_games: list[dict[str, Any]] = []
                ref_date = target_date

                if not explicit_date:
                    sb_date: date | None = None
                    sb_games: list[dict[str, Any]] = []
                    try:
                        sb_date, sb_games = self._parse_live_scoreboard()
                    except Exception as exc:  # noqa: BLE001
                        logger.warning("Live scoreboard fetch failed: %s", exc)

                    if sb_games and sb_date is not None and abs((sb_date - today).days) <= 1:
                        ref_date = sb_date
                        raw_games = sb_games
                        source = "nba_cdn_live"
                    else:
                        for offset in range(4):
                            probe_date = today + timedelta(days=offset)
                            probed = self._fetch_scheduled_games_resilient(probe_date)
                            if probed:
                                ref_date = probe_date
                                raw_games = probed
                                source = "espn_or_stats"
                                break
                        if not raw_games and sb_games and sb_date is not None:
                            ref_date = sb_date
                            raw_games = sb_games
                            source = "nba_cdn_live"
                else:
                    if target_date == today:
                        sb_date = None
                        sb_games = []
                        try:
                            sb_date, sb_games = self._parse_live_scoreboard()
                        except Exception as exc:  # noqa: BLE001
                            logger.debug("Live scoreboard unavailable for %s: %s", target_date, exc)
                        if sb_date == target_date and sb_games:
                            raw_games = sb_games
                            source = "nba_cdn_live"
                        else:
                            raw_games = self._fetch_scheduled_games_resilient(target_date)
                            source = "espn_or_stats"
                    elif target_date < today:
                        raw_games = self._fetch_duckdb_games_for_date(target_date)
                        if raw_games:
                            source = "duckdb_historical"
                        else:
                            raw_games = self._fetch_scheduled_games_resilient(target_date)
                            source = "espn_or_stats"
                    else:
                        raw_games = self._fetch_scheduled_games_resilient(target_date)
                        source = "espn_or_stats"

                played_yesterday = self._teams_played_yesterday(ref_date)
                games = [
                    {
                        **g,
                        "away_b2b": g["away_team_id"] in played_yesterday,
                        "home_b2b": g["home_team_id"] in played_yesterday,
                    }
                    for g in raw_games
                ]

                payload = {
                    "game_date": ref_date.isoformat(),
                    "games": games,
                    "fallback": len(games) == 0,
                    "cached": False,
                    "stale": False,
                    "freshness": "fresh" if games else "fallback",
                    "age_seconds": 0.0,
                    "source": source,
                }
            except Exception as exc:  # noqa: BLE001
                logger.warning("Slate fetch failed for %s, returning fallback: %s", target_date, exc)
                # Stale-if-error: preserve existing non-empty cached slate if available
                with self._lock:
                    prev = self._cache.get(cache_key)
                    if prev is not None and prev[1].get("games"):
                        age = round(max(0.0, fetch_now - prev[0]), 1)
                        telemetry.record_stale_served("espn_scoreboard")
                        return {
                            **prev[1],
                            "cached": True,
                            "stale": True,
                            "freshness": "stale_if_error",
                            "age_seconds": age,
                        }
                payload = {
                    "game_date": target_date.isoformat(),
                    "games": [],
                    "fallback": True,
                    "cached": False,
                    "stale": True,
                    "freshness": "unavailable",
                    "age_seconds": 0.0,
                    "source": "unavailable",
                }

            with self._lock:
                # Never overwrite a valid non-empty cached slate with an empty fallback
                prev = self._cache.get(cache_key)
                if payload["fallback"] and prev is not None and prev[1].get("games"):
                    age = round(max(0.0, fetch_now - prev[0]), 1)
                    telemetry.record_stale_served("espn_scoreboard")
                    return {
                        **prev[1],
                        "cached": True,
                        "stale": True,
                        "freshness": "stale_if_error",
                        "age_seconds": age,
                    }

                stored = {**payload, "cached": True}
                resolved_key = str(payload["game_date"])[:10]
                self._cache[cache_key] = (fetch_now, stored)
                if resolved_key:
                    self._cache[resolved_key] = (fetch_now, stored)
                    if not explicit_date:
                        self._default_resolved_key = resolved_key
                self._evict_if_needed_locked()
            return payload

        result, _dedup = self._single_flight.do(
            flight_key,
            _fetch,
            on_dedup=lambda: telemetry.record_deduplicated("espn_scoreboard"),
        )
        return result
