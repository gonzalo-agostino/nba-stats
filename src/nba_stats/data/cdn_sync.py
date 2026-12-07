"""Cloud-Run-safe NBA boxscore sync via official cdn.nba.com live endpoints (no stats.nba.com)."""

from __future__ import annotations

import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date
from pathlib import Path
from typing import Any

import duckdb
from nba_api.live.nba.endpoints import boxscore as live_boxscore
from nba_api.live.nba.endpoints import scoreboard as live_scoreboard

from nba_stats.api.paper_trading import event_nba_date, nba_today
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import STORAGE_WRITE_LOCK

logger = logging.getLogger(__name__)

_ISO_MIN_RE = re.compile(r"PT(?:(\d+)M)?(?:(\d+(?:\.\d+)?)S)?")


def parse_iso_minutes(raw: Any) -> float:
    """Parse NBA CDN ISO-8601 duration like 'PT30M21.00S' into decimal minutes."""
    if raw is None:
        return 0.0
    text = str(raw).strip()
    if not text:
        return 0.0
    m = _ISO_MIN_RE.fullmatch(text)
    if m:
        mins = float(m.group(1) or 0.0)
        secs = float(m.group(2) or 0.0)
        return round(mins + secs / 60.0, 2)
    try:
        return round(float(text), 2)
    except ValueError:
        return 0.0


def _infer_nba_season(game_date: date) -> str:
    """Infer NBA season string (e.g. '2026-27') from game_date."""
    start_year = game_date.year if game_date.month >= 9 else game_date.year - 1
    end_two = str((start_year + 1) % 100).zfill(2)
    return f"{start_year}-{end_two}"


def _fetch_single_cdn_boxscore(game_id: str) -> dict[str, Any] | None:
    try:
        payload = live_boxscore.BoxScore(game_id=game_id, timeout=8).get_dict()
        game = payload.get("game")
        return game if isinstance(game, dict) else None
    except Exception as exc:  # noqa: BLE001
        logger.debug("CDN BoxScore fetch failed for %s: %s", game_id, exc)
        return None


def _discover_live_final_game_ids() -> list[str]:
    """Return game_ids of finished games on the current NBA live scoreboard."""
    try:
        raw = live_scoreboard.ScoreBoard(timeout=8).get_dict()
        games = (raw.get("scoreboard") or {}).get("games") or []
        out: list[str] = []
        for g in games:
            gid = str(g.get("gameId") or "").strip()
            status = int(g.get("gameStatus") or 0)
            if gid and status == 3:
                out.append(gid)
        return out
    except Exception as exc:  # noqa: BLE001
        logger.debug("Live scoreboard discovery failed: %s", exc)
        return []


def sync_finished_games_from_cdn(
    duckdb_path: Path,
    extra_game_ids: list[str] | None = None,
    season_override: str | None = None,
) -> dict[str, Any]:
    """Fetch official FINAL boxscores from cdn.nba.com and upsert into DuckDB.

    Works reliably on Google Cloud Run (where stats.nba.com blocks cloud IPs) and
    completes in ~1-3 seconds for a full slate of games.
    """
    con = duckdb.connect(str(duckdb_path))
    try:
        init_schema(con)

        candidate_ids: set[str] = set()
        if extra_game_ids:
            for gid in extra_game_ids:
                g = str(gid).strip()
                if g and g.isdigit():
                    candidate_ids.add(g)

        # 1. Include numeric game_ids from PENDING tracked_picks, and detect
        #    synthetic (e.g. 'espn_*') or missing game_ids on uningested dates.
        pending_rows = con.execute(
            """
            SELECT DISTINCT game_id, game_date
            FROM tracked_picks
            WHERE status = 'PENDING'
            """
        ).fetchall()
        has_synthetic_pending_on_missing_date = False
        today_nba = nba_today()
        for gid_raw, gdate_val in pending_rows:
            g = str(gid_raw or "").strip()
            if g and g.isdigit():
                candidate_ids.add(g)
            elif gdate_val is not None and gdate_val <= today_nba:
                has_synthetic_pending_on_missing_date = True

        # Also include numeric game_ids from parlays that still have PENDING legs
        parlay_rows = con.execute(
            """
            SELECT legs_json, game_date
            FROM tracked_parlays
            WHERE status = 'PENDING' OR (legs_won + legs_lost + legs_void) < legs_total
            """
        ).fetchall()
        for legs_raw, p_gdate in parlay_rows:
            try:
                legs = json.loads(legs_raw)
            except (TypeError, ValueError):
                continue
            for lg in legs:
                if lg.get("status") not in (None, "PENDING"):
                    continue
                g = str(lg.get("game_id") or "").strip()
                if g and g.isdigit():
                    candidate_ids.add(g)
                elif p_gdate is not None and p_gdate <= today_nba:
                    has_synthetic_pending_on_missing_date = True

        # Also include unresolved shadow_candidate prediction runs (official numeric IDs or synthetic espn_* IDs)
        has_pred_runs = con.execute(
            """
            SELECT COUNT(*) FROM information_schema.tables
            WHERE table_name = 'prediction_runs'
            """
        ).fetchone()
        if has_pred_runs and int(has_pred_runs[0]) > 0:
            shadow_rows = con.execute(
                """
                SELECT DISTINCT r.game_id, r.game_date, r.team_id, r.opponent_team_id
                FROM prediction_runs r
                WHERE r.source = 'shadow_candidate'
                  AND r.game_date IS NOT NULL
                  AND r.game_date <= ?
                """,
                [today_nba],
            ).fetchall()
            for sgid_raw, sgdate, stid, sopp_id in shadow_rows:
                sg = str(sgid_raw or "").strip()
                if sg and sg.isdigit():
                    candidate_ids.add(sg)
                else:
                    # Synthetic (e.g. espn_*) or missing game_id: check whether the team's game on
                    # that exact date is already finalized in `games`; if not, trigger CDN gap-fill.
                    finalized_match = None
                    if stid is not None and sopp_id is not None:
                        finalized_match = con.execute(
                            """
                            SELECT 1 FROM games
                            WHERE game_date = ?
                              AND ((home_team_id = ? AND away_team_id = ?) OR (home_team_id = ? AND away_team_id = ?))
                              AND home_pts IS NOT NULL AND away_pts IS NOT NULL AND (home_pts + away_pts) > 0
                            LIMIT 1
                            """,
                            [sgdate, int(stid), int(sopp_id), int(sopp_id), int(stid)],
                        ).fetchone()
                    elif stid is not None:
                        finalized_match = con.execute(
                            """
                            SELECT 1 FROM games
                            WHERE game_date = ?
                              AND (home_team_id = ? OR away_team_id = ?)
                              AND home_pts IS NOT NULL AND away_pts IS NOT NULL AND (home_pts + away_pts) > 0
                            LIMIT 1
                            """,
                            [sgdate, int(stid), int(stid)],
                        ).fetchone()
                    if finalized_match is None:
                        has_synthetic_pending_on_missing_date = True

        # 2. Include finished games currently on the NBA live scoreboard
        live_final_ids = _discover_live_final_game_ids()
        for gid in live_final_ids:
            if gid.isdigit():
                candidate_ids.add(gid)

        # 3. Fallback gap-fill for PENDING picks captured with synthetic ESPN IDs:
        #    probe the next sequential NBA regular-season game_ids after the latest
        #    ingested regular-season game AND recent missing gaps below it (NBA
        #    schedules occasionally assign out-of-order game_ids across dates, so a
        #    finished game from yesterday can have a lower game_id than an already-
        #    ingested game from an earlier date).
        if has_synthetic_pending_on_missing_date:
            max_row = con.execute(
                """
                SELECT MAX(game_id)
                FROM games
                WHERE LENGTH(game_id) = 10
                  AND game_id LIKE '002%'
                """
            ).fetchone()
            max_gid = str(max_row[0]).strip() if max_row and max_row[0] else ""
            if max_gid.isdigit():
                prefix = max_gid[:5]
                base_num = int(max_gid[5:])
                for offset in range(1, 21):
                    candidate_ids.add(f"{prefix}{base_num + offset:05d}")
                low_num = max(1, base_num - 30)
                for num in range(low_num, base_num):
                    candidate_ids.add(f"{prefix}{num:05d}")

        if not candidate_ids:
            return {"games_ingested": 0, "player_logs_ingested": 0, "checked": 0}

        # Filter out games already ingested in player_game_logs
        placeholders = ", ".join(["?"] * len(candidate_ids))
        existing_rows = con.execute(
            f"SELECT DISTINCT game_id FROM player_game_logs WHERE game_id IN ({placeholders})",
            sorted(candidate_ids),
        ).fetchall()
        already_ingested = {str(r[0]) for r in existing_rows}
        to_fetch = sorted(candidate_ids - already_ingested)

        if not to_fetch:
            return {"games_ingested": 0, "player_logs_ingested": 0, "checked": len(candidate_ids)}

        # 3. Fetch official CDN boxscores in parallel (~0.25s each)
        fetched_games: list[dict[str, Any]] = []
        with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
            futures = {pool.submit(_fetch_single_cdn_boxscore, gid): gid for gid in to_fetch}
            for fut in as_completed(futures):
                game = fut.result()
                if game and int(game.get("gameStatus") or 0) == 3:
                    fetched_games.append(game)

        if not fetched_games:
            return {"games_ingested": 0, "player_logs_ingested": 0, "checked": len(to_fetch)}

        games_rows: list[tuple[Any, ...]] = []
        team_log_rows: list[tuple[Any, ...]] = []
        player_log_rows: list[tuple[Any, ...]] = []
        max_date: date | None = None

        for g in fetched_games:
            gid = str(g.get("gameId") or "").strip()
            game_et = str(g.get("gameEt") or "").strip()
            game_utc = str(g.get("gameTimeUTC") or "").strip()
            gdate: date | None = None
            if game_et:
                try:
                    gdate = date.fromisoformat(game_et[:10])
                except ValueError:
                    gdate = None
            if gdate is None and game_utc:
                gdate = event_nba_date(game_utc)
            if gdate is None:
                continue

            if max_date is None or gdate > max_date:
                max_date = gdate

            season = season_override or _infer_nba_season(gdate)
            season_type = "Regular Season"

            home = g.get("homeTeam") or {}
            away = g.get("awayTeam") or {}
            home_id = int(home.get("teamId") or 0)
            away_id = int(away.get("teamId") or 0)
            home_abbr = str(home.get("teamTricode") or "").upper()
            away_abbr = str(away.get("teamTricode") or "").upper()
            home_pts = float(home.get("score") or 0.0)
            away_pts = float(away.get("score") or 0.0)
            if not gid or not home_id or not away_id:
                continue

            games_rows.append(
                (gid, season, season_type, gdate, home_id, away_id, home_pts, away_pts)
            )

            sides = (
                (home, True, away_id, away_abbr, f"{home_abbr} vs. {away_abbr}", "W" if home_pts > away_pts else "L", away_pts),
                (away, False, home_id, home_abbr, f"{away_abbr} @ {home_abbr}", "W" if away_pts > home_pts else "L", home_pts),
            )

            for team_obj, is_home, opp_id, _opp_abbr, matchup, wl, opp_pts in sides:
                tid = int(team_obj.get("teamId") or 0)
                tabbr = str(team_obj.get("teamTricode") or "").upper()
                tstats = team_obj.get("statistics") or {}
                t_pts = float(team_obj.get("score") or tstats.get("points") or 0.0)
                t_fgm = float(tstats.get("fieldGoalsMade") or 0.0)
                t_fga = float(tstats.get("fieldGoalsAttempted") or 0.0)
                t_fg3m = float(tstats.get("threePointersMade") or 0.0)
                t_fg3a = float(tstats.get("threePointersAttempted") or 0.0)
                t_ftm = float(tstats.get("freeThrowsMade") or 0.0)
                t_fta = float(tstats.get("freeThrowsAttempted") or 0.0)
                t_oreb = float(tstats.get("reboundsOffensive") or 0.0)
                t_dreb = float(tstats.get("reboundsDefensive") or 0.0)
                t_reb = float(tstats.get("reboundsTotal") or (t_oreb + t_dreb))
                t_ast = float(tstats.get("assists") or 0.0)
                t_stl = float(tstats.get("steals") or 0.0)
                t_blk = float(tstats.get("blocks") or 0.0)
                t_tov = float(tstats.get("turnoversTotal") or tstats.get("turnovers") or 0.0)
                t_pf = float(tstats.get("foulsPersonal") or 0.0)
                t_min = parse_iso_minutes(tstats.get("minutes")) or 240.0
                poss = max(1.0, t_fga + 0.44 * t_fta - t_oreb + t_tov)
                off_rtg = round((t_pts / poss) * 100.0, 2)
                def_rtg = round((opp_pts / poss) * 100.0, 2)
                net_rtg = round(off_rtg - def_rtg, 2)
                pace = round(poss * (240.0 / max(240.0, t_min)), 2)
                ts_denom = 2.0 * (t_fga + 0.44 * t_fta)
                ts_pct = round(t_pts / ts_denom, 4) if ts_denom > 0 else None
                efg_pct = round((t_fgm + 0.5 * t_fg3m) / t_fga, 4) if t_fga > 0 else None

                team_log_rows.append(
                    (
                        gid, tid, season, season_type, gdate, matchup, is_home, opp_id, wl,
                        round(t_min / 5.0, 1), t_pts, t_fgm, t_fga, t_fg3m, t_fg3a, t_ftm, t_fta,
                        t_oreb, t_dreb, t_reb, t_ast, t_stl, t_blk, t_tov, t_pf,
                        round(t_pts - opp_pts, 1), off_rtg, def_rtg, net_rtg, pace, round(poss, 1),
                        ts_pct, efg_pct,
                    )
                )

                for p in team_obj.get("players") or []:
                    pid = int(p.get("personId") or 0)
                    pname = str(p.get("name") or "").strip()
                    if not pid or not pname:
                        continue
                    ps = p.get("statistics") or {}
                    p_min = parse_iso_minutes(ps.get("minutes"))
                    # Only record players who actually stepped on the court (DNP stays absent -> VOID)
                    if p_min <= 0.0:
                        continue
                    p_pts = float(ps.get("points") or 0.0)
                    p_reb = float(ps.get("reboundsTotal") or 0.0)
                    p_oreb = float(ps.get("reboundsOffensive") or 0.0)
                    p_dreb = float(ps.get("reboundsDefensive") or 0.0)
                    p_ast = float(ps.get("assists") or 0.0)
                    p_stl = float(ps.get("steals") or 0.0)
                    p_blk = float(ps.get("blocks") or 0.0)
                    p_tov = float(ps.get("turnovers") or 0.0)
                    p_pf = float(ps.get("foulsPersonal") or 0.0)
                    p_fgm = float(ps.get("fieldGoalsMade") or 0.0)
                    p_fga = float(ps.get("fieldGoalsAttempted") or 0.0)
                    p_fg3m = float(ps.get("threePointersMade") or 0.0)
                    p_fg3a = float(ps.get("threePointersAttempted") or 0.0)
                    p_ftm = float(ps.get("freeThrowsMade") or 0.0)
                    p_fta = float(ps.get("freeThrowsAttempted") or 0.0)
                    p_pm = float(ps.get("plusMinusPoints") or 0.0)
                    p_ts_d = 2.0 * (p_fga + 0.44 * p_fta)
                    p_ts = round(p_pts / p_ts_d, 4) if p_ts_d > 0 else None
                    p_efg = round((p_fgm + 0.5 * p_fg3m) / p_fga, 4) if p_fga > 0 else None
                    p_poss = p_fga + 0.44 * p_fta + p_tov
                    team_on_court_poss = poss * (p_min / max(1.0, t_min / 5.0))
                    p_usg = (
                        round(min(0.6, p_poss / team_on_court_poss), 4)
                        if team_on_court_poss > 0
                        else None
                    )

                    player_log_rows.append(
                        (
                            gid, pid, pname, tid, tabbr, season, season_type, gdate, matchup,
                            is_home, opp_id, wl, p_min, p_pts, p_reb, p_oreb, p_dreb, p_ast,
                            p_stl, p_blk, p_tov, p_pf, p_fgm, p_fga, p_fg3m, p_fg3a, p_ftm,
                            p_fta, p_pm, p_usg, p_ts, p_efg, None, None, off_rtg, def_rtg,
                            pace, round(p_poss, 1),
                        )
                    )

        if games_rows or team_log_rows or player_log_rows:
            with STORAGE_WRITE_LOCK:
                con.execute("BEGIN TRANSACTION")
                try:
                    if games_rows:
                        con.executemany(
                            """
                            INSERT OR REPLACE INTO games (
                                game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            games_rows,
                        )
                    if team_log_rows:
                        con.executemany(
                            """
                            INSERT OR REPLACE INTO team_game_logs (
                                game_id, team_id, season, season_type, game_date, matchup, is_home, opp_team_id, wl,
                                min, pts, fgm, fga, fg3m, fg3a, ftm, fta, oreb, dreb, reb, ast, stl, blk, tov, pf,
                                plus_minus, off_rating, def_rating, net_rating, pace, possessions, ts_pct, efg_pct
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            team_log_rows,
                        )
                    if player_log_rows:
                        con.executemany(
                            """
                            INSERT OR REPLACE INTO player_game_logs (
                                game_id, player_id, player_name, team_id, team_abbreviation, season, season_type,
                                game_date, matchup, is_home, opp_team_id, wl, min, pts, reb, oreb, dreb, ast,
                                stl, blk, tov, pf, fgm, fga, fg3m, fg3a, ftm, fta, plus_minus, usg_pct, ts_pct,
                                efg_pct, ast_pct, reb_pct, off_rating, def_rating, pace, possessions
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            player_log_rows,
                        )
                    con.execute("COMMIT")
                except Exception:
                    con.execute("ROLLBACK")
                    raise

        logger.info(
            "CDN boxscore sync ingested %d games and %d player logs (max_date=%s).",
            len(games_rows),
            len(player_log_rows),
            max_date,
        )
        return {
            "games_ingested": len(games_rows),
            "player_logs_ingested": len(player_log_rows),
            "checked": len(to_fetch),
            "max_game_date": max_date.isoformat() if max_date else None,
        }
    finally:
        con.close()
