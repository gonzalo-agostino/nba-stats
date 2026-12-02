"""NBA slate fetcher supporting any date (today via live ScoreBoard, past via DuckDB, future via ScoreboardV2)."""

from __future__ import annotations

import logging
import time
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import duckdb
import requests
from nba_api.live.nba.endpoints import scoreboard as live_scoreboard
from nba_api.stats.endpoints import ScoreboardV2
from nba_api.stats.library.http import STATS_HEADERS

from nba_stats.api.injuries import ESPN_TO_NBA_ABBR
from nba_stats.api.paper_trading import nba_today

logger = logging.getLogger(__name__)

CACHE_TTL_SECONDS = 5 * 60
ESPN_SCOREBOARD_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard"


def _nba_today() -> date:
    """Return the active NBA schedule date in US Eastern Time (America/New_York, 04:00 ET rollover)."""
    return nba_today()


class SlateService:
    """Fetches scheduled NBA games for any date and enriches them with B2B flags from DuckDB."""

    def __init__(self, duckdb_path: Path, ttl_seconds: int = CACHE_TTL_SECONDS) -> None:
        self.duckdb_path = duckdb_path
        self.ttl_seconds = ttl_seconds
        self._cache: dict[str, tuple[float, dict[str, Any]]] = {}

    def _fetch_live_scoreboard_dict(self) -> dict[str, Any]:
        sb = live_scoreboard.ScoreBoard(timeout=10)
        return sb.get_dict()

    def _fetch_scoreboard_v2_games(self, target_date: date) -> list[dict[str, Any]]:
        sb = ScoreboardV2(
            game_date=target_date.strftime("%Y-%m-%d"),
            headers=dict(STATS_HEADERS),
            timeout=15,
        )
        frames = sb.get_data_frames()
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
                }
            )
        return games

    def _team_abbr_to_id(self) -> dict[str, int]:
        return {abbr: tid for tid, abbr in self._team_id_to_abbr().items()}

    def _fetch_espn_scoreboard_games(self, target_date: date) -> list[dict[str, Any]]:
        """Cloud-safe public ESPN NBA scoreboard fallback (works even when stats.nba.com blocks cloud IPs)."""
        try:
            resp = requests.get(
                ESPN_SCOREBOARD_URL,
                params={"dates": target_date.strftime("%Y%m%d")},
                timeout=10,
            )
            resp.raise_for_status()
            payload = resp.json()
        except Exception as exc:  # noqa: BLE001
            logger.warning("ESPN scoreboard fallback failed for %s: %s", target_date, exc)
            return []

        abbr_to_id = self._team_abbr_to_id()
        games: list[dict[str, Any]] = []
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

            commence_iso = str(comp.get("date") or ev.get("date") or "").strip() or None
            games.append(
                {
                    "game_id": f"espn_{ev.get('id') or f'{away_abbr}_{home_abbr}'}",
                    "away_team_id": away_id,
                    "away_abbr": away_abbr,
                    "home_team_id": home_id,
                    "home_abbr": home_abbr,
                    "game_status": status_text,
                    "commence_time_utc": commence_iso,
                    "game_state": raw_state or None,
                }
            )
        return games

    def _fetch_scheduled_games_resilient(self, target_date: date) -> list[dict[str, Any]]:
        """Try ESPN public scoreboard first (fast & cloud-safe), fall back to ScoreboardV2."""
        games = self._fetch_espn_scoreboard_games(target_date)
        if games:
            return games
        try:
            return self._fetch_scoreboard_v2_games(target_date)
        except Exception as exc:  # noqa: BLE001
            logger.warning("ScoreboardV2 fallback also failed for %s: %s", target_date, exc)
            return []

    def _team_id_to_abbr(self) -> dict[int, str]:
        if not self.duckdb_path.exists():
            return {}
        try:
            with duckdb.connect(str(self.duckdb_path)) as con:
                rows = con.execute("SELECT team_id, abbreviation FROM teams").fetchall()
            return {int(r[0]): str(r[1]) for r in rows}
        except duckdb.Error:
            return {}

    def _fetch_duckdb_games_for_date(self, target_date: date) -> list[dict[str, Any]]:
        if not self.duckdb_path.exists():
            return []
        try:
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
                    }
                )
        return sb_date, games

    def get_today_slate(
        self,
        game_date: str | None = None,
        force_refresh: bool = False,
    ) -> dict[str, Any]:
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
        if not force_refresh and cache_key in self._cache:
            ts, cached_payload = self._cache[cache_key]
            if (now - ts) < self.ttl_seconds:
                return cached_payload

        try:
            raw_games: list[dict[str, Any]] = []
            ref_date = target_date

            if not explicit_date:
                # Default initial load: prefer live NBA scoreboard when it has today's (or active) games;
                # otherwise probe today + next 3 days via ScoreboardV2 / ESPN fallback.
                sb_date: date | None = None
                sb_games: list[dict[str, Any]] = []
                try:
                    sb_date, sb_games = self._parse_live_scoreboard()
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Live scoreboard fetch failed: %s", exc)

                if sb_games and sb_date is not None and abs((sb_date - today).days) <= 1:
                    ref_date = sb_date
                    raw_games = sb_games
                else:
                    for offset in range(4):
                        probe_date = today + timedelta(days=offset)
                        probed = self._fetch_scheduled_games_resilient(probe_date)
                        if probed:
                            ref_date = probe_date
                            raw_games = probed
                            break
                    if not raw_games and sb_games and sb_date is not None:
                        ref_date = sb_date
                        raw_games = sb_games
            else:
                # Explicit date requested: NEVER bounce back to another date!
                if target_date == today:
                    sb_date = None
                    sb_games = []
                    try:
                        sb_date, sb_games = self._parse_live_scoreboard()
                    except Exception:  # noqa: BLE001
                        pass
                    if sb_date == target_date and sb_games:
                        raw_games = sb_games
                    else:
                        raw_games = self._fetch_scheduled_games_resilient(target_date)
                elif target_date < today:
                    raw_games = self._fetch_duckdb_games_for_date(target_date)
                    if not raw_games:
                        raw_games = self._fetch_scheduled_games_resilient(target_date)
                else:
                    raw_games = self._fetch_scheduled_games_resilient(target_date)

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
            }
        except Exception as exc:  # noqa: BLE001
            logger.warning("Slate fetch failed for %s, returning fallback: %s", target_date, exc)
            payload = {
                "game_date": target_date.isoformat(),
                "games": [],
                "fallback": True,
                "cached": False,
            }

        self._cache[cache_key] = (now, {**payload, "cached": True})
        return payload
