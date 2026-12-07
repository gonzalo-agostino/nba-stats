"""Offline regression tests for CDN boxscore gap-fill sync."""

from __future__ import annotations

from datetime import date, datetime
from pathlib import Path
from typing import Any

import duckdb
import pytest

from nba_stats.api.odds import OddsService
from nba_stats.data.cdn_sync import _clear_schedule_cache, sync_finished_games_from_cdn
from nba_stats.data.schema import init_schema


def _make_cdn_game(
    *,
    game_id: str,
    game_et: str,
    home_id: int,
    home_abbr: str,
    home_score: int,
    away_id: int,
    away_abbr: str,
    away_score: int,
    home_players: list[dict[str, Any]],
    away_players: list[dict[str, Any]],
) -> dict[str, Any]:
    return {
        "gameId": game_id,
        "gameStatus": 3,
        "gameEt": game_et,
        "homeTeam": {
            "teamId": home_id,
            "teamTricode": home_abbr,
            "score": home_score,
            "statistics": {"points": home_score, "minutes": "PT240M00.00S"},
            "players": home_players,
        },
        "awayTeam": {
            "teamId": away_id,
            "teamTricode": away_abbr,
            "score": away_score,
            "statistics": {"points": away_score, "minutes": "PT240M00.00S"},
            "players": away_players,
        },
    }


def _player(pid: int, name: str, pts: int, reb: int, ast: int) -> dict[str, Any]:
    return {
        "personId": pid,
        "name": name,
        "statistics": {
            "minutes": "PT34M00.00S",
            "points": pts,
            "reboundsTotal": reb,
            "reboundsOffensive": 1,
            "reboundsDefensive": max(0, reb - 1),
            "assists": ast,
            "steals": 1,
            "blocks": 1,
            "turnovers": 2,
            "foulsPersonal": 2,
            "fieldGoalsMade": 8,
            "fieldGoalsAttempted": 16,
            "threePointersMade": 2,
            "threePointersAttempted": 5,
            "freeThrowsMade": 4,
            "freeThrowsAttempted": 5,
            "plusMinusPoints": 4,
        },
    }


def test_cdn_sync_backfills_out_of_order_game_id_gaps_below_max(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reproduces 2026-12-03: 0022600339 (Dec 2) and 0022600340 (Dec 3) exist,
    while 0022600337 and 0022600338 (Dec 3) are missing gaps below MAX(game_id)."""
    db_path = tmp_path / "nba.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        # Seed already-ingested games up to 0022600340 with a hole at 0022600337 & 0022600338
        for num, gdate in [
            (335, date(2026, 12, 2)),
            (336, date(2026, 12, 2)),
            (339, date(2026, 12, 2)),
            (340, date(2026, 12, 3)),
        ]:
            gid = f"00226{num:05d}"
            con.execute(
                """
                INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
                VALUES (?, '2026-27', 'Regular Season', ?, 1610612757, 1610612762, 118, 109)
                """,
                [gid, gdate],
            )
            con.execute(
                """
                INSERT INTO player_game_logs (
                    game_id, player_id, player_name, team_id, team_abbreviation,
                    season, season_type, game_date, matchup, is_home, wl,
                    min, pts, reb, ast, stl, blk, tov, fg3m
                )
                VALUES (?, 900001, 'Existing Player', 1610612757, 'POR', '2026-27', 'Regular Season', ?, 'POR vs. UTA', TRUE, 'W', 30, 15, 5, 4, 1, 0, 1, 2)
                """,
                [gid, gdate],
            )

        # Insert PENDING picks with synthetic ESPN IDs for the two missing Dec 3 games
        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, created_at, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker, line, side,
                odds_decimal, projected_value, edge, status
            )
            VALUES
                ('2026-12-03_1628389_pts', ?, DATE '2026-12-03', 'espn_401910086', 1628389, 'Bam Adebayo',
                 'MIA', 'WAS', 'pts', 'fanduel', 19.5, 'UNDER', 1.91, 17.2, 0.20, 'PENDING'),
                ('2026-12-03_1628378_pts', ?, DATE '2026-12-03', 'espn_401910087', 1628378, 'Donovan Mitchell',
                 'CLE', 'CHI', 'pts', 'fanduel', 25.5, 'OVER', 1.91, 28.0, 0.16, 'PENDING')
            """,
            [datetime(2026, 12, 3, 20, 0, 0), datetime(2026, 12, 3, 20, 0, 0)],
        )
    finally:
        con.close()

    probed_ids: list[str] = []
    cdn_payloads = {
        "0022600337": _make_cdn_game(
            game_id="0022600337",
            game_et="2026-12-03T19:30:00-05:00",
            home_id=1610612748,
            home_abbr="MIA",
            home_score=125,
            away_id=1610612764,
            away_abbr="WAS",
            away_score=121,
            home_players=[_player(1628389, "Bam Adebayo", pts=18, reb=9, ast=3)],
            away_players=[_player(203076, "Anthony Davis", pts=24, reb=11, ast=2)],
        ),
        "0022600338": _make_cdn_game(
            game_id="0022600338",
            game_et="2026-12-03T20:00:00-05:00",
            home_id=1610612741,
            home_abbr="CHI",
            home_score=104,
            away_id=1610612739,
            away_abbr="CLE",
            away_score=116,
            home_players=[_player(1630581, "Josh Giddey", pts=12, reb=7, ast=6)],
            away_players=[_player(1628378, "Donovan Mitchell", pts=30, reb=4, ast=5)],
        ),
    }

    _clear_schedule_cache()
    monkeypatch.setattr("nba_stats.data.cdn_sync.nba_today", lambda: date(2026, 12, 4))
    monkeypatch.setattr("nba_stats.data.cdn_sync._discover_live_final_game_ids", list)
    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_cdn_schedule_json", lambda: None)

    def _fake_fetch(gid: str) -> dict[str, Any] | None:
        probed_ids.append(gid)
        return cdn_payloads.get(gid)

    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_single_cdn_boxscore", _fake_fetch)

    res = sync_finished_games_from_cdn(duckdb_path=db_path, season_override="2026-27")
    assert res["games_ingested"] == 2
    assert res["player_logs_ingested"] == 4

    # Already-ingested IDs within the backward window must not be re-fetched
    assert "0022600335" not in probed_ids
    assert "0022600336" not in probed_ids
    assert "0022600339" not in probed_ids
    assert "0022600340" not in probed_ids
    assert "0022600337" in probed_ids
    assert "0022600338" in probed_ids

    # Grading should now settle both picks and heal their synthetic ESPN game_ids
    svc = OddsService(duckdb_path=db_path, api_key="")
    grade_res = svc.grade_pending_picks()
    assert grade_res["graded"] == 2
    assert grade_res["wins"] == 2

    con = duckdb.connect(str(db_path), read_only=True)
    try:
        rows = con.execute(
            "SELECT pick_id, game_id, status, actual_value FROM tracked_picks ORDER BY pick_id"
        ).fetchall()
    finally:
        con.close()
    assert rows == [
        ("2026-12-03_1628378_pts", "0022600338", "WIN", 30.0),
        ("2026-12-03_1628389_pts", "0022600337", "WIN", 18.0),
    ]


def test_cdn_sync_uses_official_schedule_for_out_of_order_and_nba_cup_games(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Official scheduleLeagueV2 lookup resolves both out-of-order regular-season IDs
    (0022600337/338) and NBA Cup jump IDs (0022601202) without blind sequential probes."""
    db_path = tmp_path / "nba.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        # Existing Dec 3 game 0022600340 already ingested
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES ('0022600340', '2026-27', 'Regular Season', DATE '2026-12-03', 1610612757, 1610612762, 118, 109)
            """
        )
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, player_id, player_name, team_id, team_abbreviation,
                season, season_type, game_date, matchup, is_home, wl,
                min, pts, reb, ast, stl, blk, tov, fg3m
            )
            VALUES ('0022600340', 900001, 'Existing Player', 1610612757, 'POR', '2026-27', 'Regular Season', DATE '2026-12-03', 'POR vs. UTA', TRUE, 'W', 30, 15, 5, 4, 1, 0, 1, 2)
            """
        )
        # Synthetic PENDING picks on Dec 3 (regular) and Dec 4 (NBA Cup)
        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, created_at, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker, line, side,
                odds_decimal, projected_value, edge, status
            )
            VALUES
                ('2026-12-03_1628389_pts', ?, DATE '2026-12-03', 'espn_401910086', 1628389, 'Bam Adebayo',
                 'MIA', 'WAS', 'pts', 'fanduel', 19.5, 'UNDER', 1.91, 17.2, 0.20, 'PENDING'),
                ('2026-12-04_1630178_pts', ?, DATE '2026-12-04', 'espn_401910999', 1630178, 'Tyrese Maxey',
                 'PHI', 'ATL', 'pts', 'fanduel', 26.5, 'OVER', 1.91, 29.0, 0.14, 'PENDING')
            """,
            [datetime(2026, 12, 3, 20, 0, 0), datetime(2026, 12, 4, 20, 0, 0)],
        )
    finally:
        con.close()

    fake_schedule = {
        "leagueSchedule": {
            "gameDates": [
                {
                    "gameDate": "12/03/2026 00:00:00",
                    "games": [
                        {"gameId": "0022600337"},
                        {"gameId": "0022600338"},
                        {"gameId": "0022600340"},
                    ],
                },
                {
                    "gameDate": "12/04/2026 00:00:00",
                    "games": [
                        {"gameId": "0022601202"},
                        {"gameId": "0022601203"},
                    ],
                },
            ]
        }
    }

    cdn_payloads = {
        "0022600337": _make_cdn_game(
            game_id="0022600337",
            game_et="2026-12-03T19:30:00-05:00",
            home_id=1610612748,
            home_abbr="MIA",
            home_score=125,
            away_id=1610612764,
            away_abbr="WAS",
            away_score=121,
            home_players=[_player(1628389, "Bam Adebayo", pts=18, reb=9, ast=3)],
            away_players=[_player(203076, "Anthony Davis", pts=24, reb=11, ast=2)],
        ),
        "0022601202": _make_cdn_game(
            game_id="0022601202",
            game_et="2026-12-04T19:00:00-05:00",
            home_id=1610612737,
            home_abbr="ATL",
            home_score=110,
            away_id=1610612755,
            away_abbr="PHI",
            away_score=118,
            home_players=[_player(1629027, "Trae Young", pts=22, reb=3, ast=10)],
            away_players=[_player(1630178, "Tyrese Maxey", pts=31, reb=4, ast=6)],
        ),
    }

    probed_ids: list[str] = []
    _clear_schedule_cache()
    monkeypatch.setattr("nba_stats.data.cdn_sync.nba_today", lambda: date(2026, 12, 5))
    monkeypatch.setattr("nba_stats.data.cdn_sync._discover_live_final_game_ids", list)
    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_cdn_schedule_json", lambda: fake_schedule)

    def _fake_fetch(gid: str) -> dict[str, Any] | None:
        probed_ids.append(gid)
        return cdn_payloads.get(gid)

    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_single_cdn_boxscore", _fake_fetch)

    res = sync_finished_games_from_cdn(duckdb_path=db_path, season_override="2026-27")
    assert res["games_ingested"] == 2
    assert res["player_logs_ingested"] == 4
    # Only the un-ingested schedule game_ids should be probed (no blind 0022600341+ probes)
    assert set(probed_ids) == {"0022600337", "0022600338", "0022601202", "0022601203"}
    assert "0022600340" not in probed_ids
    assert "0022600341" not in probed_ids

    svc = OddsService(duckdb_path=db_path, api_key="")
    grade_res = svc.grade_pending_picks()
    assert grade_res["graded"] == 2
    assert grade_res["wins"] == 2


def test_cdn_sync_sequential_fallback_ignores_nba_cup_id_jump(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When the schedule endpoint is unavailable and an NBA Cup game (0022601202) is
    already ingested, sequential fallback must anchor on regular IDs (< 1200)."""
    db_path = tmp_path / "nba.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        for gid, gdate in [
            ("0022600340", date(2026, 12, 3)),
            ("0022601202", date(2026, 12, 4)),
        ]:
            con.execute(
                """
                INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
                VALUES (?, '2026-27', 'Regular Season', ?, 1610612757, 1610612762, 118, 109)
                """,
                [gid, gdate],
            )
            con.execute(
                """
                INSERT INTO player_game_logs (
                    game_id, player_id, player_name, team_id, team_abbreviation,
                    season, season_type, game_date, matchup, is_home, wl,
                    min, pts, reb, ast, stl, blk, tov, fg3m
                )
                VALUES (?, 900001, 'Existing Player', 1610612757, 'POR', '2026-27', 'Regular Season', ?, 'POR vs. UTA', TRUE, 'W', 30, 15, 5, 4, 1, 0, 1, 2)
                """,
                [gid, gdate],
            )
        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, created_at, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker, line, side,
                odds_decimal, projected_value, edge, status
            )
            VALUES (
                '2026-12-03_1628389_pts', ?, DATE '2026-12-03', 'espn_401910086', 1628389, 'Bam Adebayo',
                'MIA', 'WAS', 'pts', 'fanduel', 19.5, 'UNDER', 1.91, 17.2, 0.20, 'PENDING'
            )
            """,
            [datetime(2026, 12, 3, 20, 0, 0)],
        )
    finally:
        con.close()

    cdn_payloads = {
        "0022600337": _make_cdn_game(
            game_id="0022600337",
            game_et="2026-12-03T19:30:00-05:00",
            home_id=1610612748,
            home_abbr="MIA",
            home_score=125,
            away_id=1610612764,
            away_abbr="WAS",
            away_score=121,
            home_players=[_player(1628389, "Bam Adebayo", pts=18, reb=9, ast=3)],
            away_players=[_player(203076, "Anthony Davis", pts=24, reb=11, ast=2)],
        ),
    }

    _clear_schedule_cache()
    monkeypatch.setattr("nba_stats.data.cdn_sync.nba_today", lambda: date(2026, 12, 5))
    monkeypatch.setattr("nba_stats.data.cdn_sync._discover_live_final_game_ids", list)
    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_cdn_schedule_json", lambda: None)
    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_single_cdn_boxscore", lambda gid: cdn_payloads.get(gid))

    res = sync_finished_games_from_cdn(duckdb_path=db_path, season_override="2026-27")
    assert res["games_ingested"] == 1
    assert res["player_logs_ingested"] == 2


def test_cdn_sync_backfills_pending_shadow_runs_without_tracked_picks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Shadow captures with synthetic espn_* IDs must trigger CDN schedule discovery even with 0 tracked_picks."""
    from datetime import UTC

    from nba_stats.data.prediction_history import create_prediction_history

    db_path = tmp_path / "shadow_cdn.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        create_prediction_history(con)
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES ('0022601206', '2026-27', 'Regular Season', DATE '2026-12-06', 1610612748, 1610612754, 110, 100)
            """
        )
        con.execute(
            """
            INSERT INTO player_game_logs (game_id, season, season_type, game_date, player_id, player_name, team_id, is_home, min, pts)
            VALUES ('0022601206', '2026-27', 'Regular Season', DATE '2026-12-06', 1628389, 'Bam Adebayo', 1610612748, TRUE, 32.0, 20.0)
            """
        )
        now_utc = datetime(2026, 12, 7, 12, 0, tzinfo=UTC)
        con.execute(
            """
            INSERT INTO prediction_runs (
                run_id, source, game_id, game_date, team_id, opponent_team_id,
                prediction_cutoff, generated_at, model_version, model_artifact_sha256,
                feature_version, config_json, injury_provenance_status, completeness
            ) VALUES (
                'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa', 'shadow_candidate', 'espn_401937103',
                DATE '2026-12-07', 1610612748, 1610612754,
                ?, ?, 'lgbm-v1-phase14-20261123', 'abc',
                'nba-pregame-v1', '{}', 'missing_reference', 'partial'
            )
            """,
            [now_utc, now_utc],
        )
    finally:
        con.close()

    fake_schedule = {
        "leagueSchedule": {
            "gameDates": [
                {
                    "gameDate": "12/07/2026 00:00:00",
                    "games": [{"gameId": "0022601207"}],
                }
            ]
        }
    }
    probed_ids: list[str] = []
    cdn_payloads = {
        "0022601207": _make_cdn_game(
            game_id="0022601207",
            game_et="2026-12-07T19:00:00-05:00",
            home_id=1610612754,
            home_abbr="IND",
            home_score=112,
            away_id=1610612748,
            away_abbr="MIA",
            away_score=109,
            home_players=[_player(1630169, "Tyrese Haliburton", pts=22, reb=5, ast=11)],
            away_players=[_player(1628389, "Bam Adebayo", pts=20, reb=10, ast=4)],
        )
    }
    _clear_schedule_cache()
    monkeypatch.setattr("nba_stats.data.cdn_sync.nba_today", lambda: date(2026, 12, 7))
    monkeypatch.setattr("nba_stats.data.cdn_sync._discover_live_final_game_ids", list)
    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_cdn_schedule_json", lambda: fake_schedule)

    def _fake_fetch(gid: str) -> dict[str, Any] | None:
        probed_ids.append(gid)
        return cdn_payloads.get(gid)

    monkeypatch.setattr("nba_stats.data.cdn_sync._fetch_single_cdn_boxscore", _fake_fetch)

    res = sync_finished_games_from_cdn(duckdb_path=db_path, season_override="2026-27")
    assert "0022601207" in probed_ids
    assert res["games_ingested"] == 1
    assert res["player_logs_ingested"] == 2
