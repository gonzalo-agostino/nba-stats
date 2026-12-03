"""Unit tests for Parlay Builder algorithm and DuckDB persistence/grading."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock

import duckdb
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.api.parlay import ParlayService, build_parlay_recommendations
from nba_stats.api.schemas import ParlayBuildRequest, SaveParlayLegInput, SaveParlayRequest
from nba_stats.config import Settings
from nba_stats.data.schema import init_schema


def _sample_board_items() -> list[dict]:
    return [
        {
            "id": "2026-11-28_101_pts",
            "game_id": "G1",
            "player_id": 101,
            "player_name": "Nikola Jokic",
            "team_abbreviation": "DEN",
            "opponent_abbreviation": "LAL",
            "is_home": True,
            "is_back_to_back": False,
            "injury_status": None,
            "blowout_risk": False,
            "stat": "pts",
            "bookmaker": "fanduel",
            "line": 26.5,
            "recommended_side": "OVER",
            "odds_decimal": 1.90,
            "ml_projection": 29.5,
            "ml_edge": 3.0,
            "ml_agrees": True,
            "conviction_score": 88,
            "l5": {"hits": 4, "total": 5, "pct": 80.0},
            "l10": {"hits": 8, "total": 10, "pct": 80.0},
            "l20": {"hits": 15, "total": 20, "pct": 75.0},
        },
        {
            "id": "2026-11-28_101_ast",
            "game_id": "G1",
            "player_id": 101,
            "player_name": "Nikola Jokic",
            "team_abbreviation": "DEN",
            "opponent_abbreviation": "LAL",
            "is_home": True,
            "is_back_to_back": False,
            "injury_status": None,
            "blowout_risk": False,
            "stat": "ast",
            "bookmaker": "fanduel",
            "line": 9.5,
            "recommended_side": "OVER",
            "odds_decimal": 1.85,
            "ml_projection": 11.2,
            "ml_edge": 1.7,
            "ml_agrees": True,
            "conviction_score": 84,
            "l5": {"hits": 4, "total": 5, "pct": 80.0},
            "l10": {"hits": 7, "total": 10, "pct": 70.0},
            "l20": {"hits": 14, "total": 20, "pct": 70.0},
        },
        {
            "id": "2026-11-28_202_pts",
            "game_id": "G2",
            "player_id": 202,
            "player_name": "Jalen Brunson",
            "team_abbreviation": "NYK",
            "opponent_abbreviation": "BOS",
            "is_home": False,
            "is_back_to_back": False,
            "injury_status": None,
            "blowout_risk": False,
            "stat": "pts",
            "bookmaker": "draftkings",
            "line": 24.5,
            "recommended_side": "OVER",
            "odds_decimal": 1.92,
            "ml_projection": 27.1,
            "ml_edge": 2.6,
            "ml_agrees": True,
            "conviction_score": 82,
            "l5": {"hits": 4, "total": 5, "pct": 80.0},
            "l10": {"hits": 7, "total": 10, "pct": 70.0},
            "l20": {"hits": 13, "total": 20, "pct": 65.0},
        },
        {
            "id": "2026-11-28_303_reb",
            "game_id": "G3",
            "player_id": 303,
            "player_name": "Domantas Sabonis",
            "team_abbreviation": "SAC",
            "opponent_abbreviation": "PHX",
            "is_home": True,
            "is_back_to_back": False,
            "injury_status": "DTD",
            "blowout_risk": True,
            "stat": "reb",
            "bookmaker": "fanduel",
            "line": 12.5,
            "recommended_side": "OVER",
            "odds_decimal": 1.95,
            "ml_projection": 14.0,
            "ml_edge": 1.5,
            "ml_agrees": True,
            "conviction_score": 65,
            "l5": {"hits": 3, "total": 5, "pct": 60.0},
            "l10": {"hits": 6, "total": 10, "pct": 60.0},
            "l20": {"hits": 12, "total": 20, "pct": 60.0},
        },
    ]


def test_build_parlay_allows_same_player_different_stats_and_locks_picks() -> None:
    items = _sample_board_items()
    req = ParlayBuildRequest(
        target_odds=3.5,
        locked_pick_ids=["2026-11-28_101_pts"],
        max_legs=3,
        one_per_player=False,
        exclude_blowout=True,
        exclude_dtd=True,
    )
    out = build_parlay_recommendations(items, req)
    assert len(out["parlays"]) >= 1
    top = out["parlays"][0]
    ids = [lg["pick_id"] for lg in top["legs"]]
    assert "2026-11-28_101_pts" in ids
    # Blowout + DTD player 303 should be excluded
    assert "2026-11-28_303_reb" not in ids
    # Same player (101) with different stat (ast) is allowed
    all_ids_across = {lg["pick_id"] for p in out["parlays"] for lg in p["legs"]}
    assert "2026-11-28_101_ast" in all_ids_across


def test_dependent_legs_expose_only_a_theoretical_price_and_preserve_zero_hit_rate() -> None:
    pts, second, *_ = _sample_board_items()
    pts.update(odds_source="BOOKMAKER", l10={"hits": 0, "total": 10, "pct": 0.0})
    second.update(stat="pra", odds_source="ESTIMATED_FALLBACK", l10={"hits": 0, "total": 0, "pct": 0.0})
    request = ParlayBuildRequest(target_odds=3.5, min_legs=2, max_legs=2)
    parlay, = build_parlay_recommendations([pts, pts.copy(), second], request)["parlays"]

    assert parlay["combined_odds"] == 3.52
    assert parlay["combined_odds_type"] == "THEORETICAL_MULTIPLIED"
    assert parlay["odds_source"] == "ESTIMATED_FALLBACK"
    assert parlay["probability_status"] == "UNAVAILABLE"
    assert parlay["estimated_prob_pct"] is None
    assert parlay["implied_prob_pct"] is None
    assert parlay["ev_pct"] is None
    legs = {leg["stat"]: leg for leg in parlay["legs"]}
    assert legs["pts"]["player_id"] == legs["pra"]["player_id"]
    assert legs["pts"]["l10_pct"] == 0.0
    assert legs["pra"]["l10_pct"] is None
    assert all("est_prob" not in leg for leg in legs.values())


def test_build_route_serializes_unavailable_metrics_as_json_null() -> None:
    from datetime import timedelta

    from nba_stats.api.paper_trading import nba_today

    upcoming = nba_today() + timedelta(days=1)
    items = _sample_board_items()[:2]
    for it in items:
        it["game_date"] = upcoming.isoformat()
    odds = MagicMock()
    odds.build_prop_board.return_value = {
        "game_date": upcoming.isoformat(),
        "items": items,
    }
    slate = MagicMock()
    slate.get_today_slate.return_value = {
        "game_date": upcoming.isoformat(),
        "source": "nba_cdn_live",
        "stale": False,
        "fallback": False,
        "freshness": "fresh",
        "age_seconds": 5.0,
        "games": [
            {
                "game_id": "G1",
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "game_status": "8:00 pm ET",
                "game_state": "pre",
                "commence_time_utc": f"{upcoming.isoformat()}T23:30:00Z",
                "schedule_source": "nba_cdn_live",
            },
            {
                "game_id": "G2",
                "away_abbr": "NYK",
                "home_abbr": "BOS",
                "game_status": "8:00 pm ET",
                "game_state": "pre",
                "commence_time_utc": f"{upcoming.isoformat()}T23:30:00Z",
                "schedule_source": "nba_cdn_live",
            },
        ],
    }
    app = create_app(
        settings=Settings(app_env="test"),
        simulator=MagicMock(),
        odds_service=odds,
        slate_service=slate,
    )
    response = TestClient(app).post(
        "/api/v1/props/build-parlay",
        headers={"X-NBA-Client-Contract": "2"},
        json={"target_odds": 3.5},
    )

    assert response.status_code == 200
    parlay, = response.json()["parlays"]
    assert parlay["estimated_prob_pct"] is None
    assert parlay["implied_prob_pct"] is None
    assert parlay["ev_pct"] is None
    assert parlay["combined_odds_type"] == "THEORETICAL_MULTIPLIED"


def test_parlay_ranks_by_distance_to_target_instead_of_historical_hit_rate() -> None:
    first, second, closest, *_ = _sample_board_items()
    first.update(odds_decimal=2.1, conviction_score=95)
    second.update(odds_decimal=2.2, conviction_score=90)
    closest.update(odds_decimal=1.8, conviction_score=10)
    request = ParlayBuildRequest(target_odds=4.0, min_legs=2, max_legs=2, exact_legs=True)

    parlays = build_parlay_recommendations([first, second, closest], request)["parlays"]

    assert [p["combined_odds"] for p in parlays] == [3.96, 3.78, 4.62]


def test_parlay_persistence_and_automatic_grading(tmp_path: Path) -> None:
    db_path = tmp_path / "test_parlays.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, game_date, season, season_type, player_id, player_name,
                team_id, team_abbreviation, opp_team_id, is_home, wl,
                min, pts, reb, ast, stl, blk, tov, pf, fga, fgm, fg3a, fg3m, fta, ftm, plus_minus
            ) VALUES
                ('G1', ?, '2026-27', 'Regular Season', 101, 'Nikola Jokic', 1, 'DEN', 2, true, 'W',
                 36.0, 31.0, 12.0, 11.0, 1.0, 1.0, 2.0, 2.0, 20.0, 12.0, 4.0, 2.0, 6.0, 5.0, 10.0),
                ('G2', ?, '2026-27', 'Regular Season', 202, 'Jalen Brunson', 3, 'NYK', 4, false, 'W',
                 35.0, 28.0, 3.0, 7.0, 1.0, 0.0, 2.0, 2.0, 19.0, 10.0, 6.0, 3.0, 5.0, 5.0, 6.0)
            """,
            [date(2026, 11, 27), date(2026, 11, 27)],
        )

    svc = ParlayService(duckdb_path=db_path)
    saved = svc.save_parlay(
        SaveParlayRequest(
            game_date="2026-11-27",
            label="Más Segura (2 patas)",
            target_odds=3.5,
            combined_odds=3.65,
            estimated_prob=52.0,
            stake_units=1.0,
            legs=[
                SaveParlayLegInput(
                    pick_id="2026-11-27_101_pts",
                    player_id=101,
                    player_name="Nikola Jokic",
                    team_abbreviation="DEN",
                    opponent_abbreviation="LAL",
                    stat="pts",
                    side="OVER",
                    line=26.5,
                    odds_decimal=1.90,
                    locked=True,
                ),
                SaveParlayLegInput(
                    pick_id="2026-11-27_202_pts",
                    player_id=202,
                    player_name="Jalen Brunson",
                    team_abbreviation="NYK",
                    opponent_abbreviation="BOS",
                    stat="pts",
                    side="OVER",
                    line=24.5,
                    odds_decimal=1.92,
                    locked=False,
                ),
            ],
        ),
        enforce_pregame=False,
    )
    assert saved["status"] == "PENDING"

    with duckdb.connect(str(db_path)) as con:
        assert con.execute(
            "SELECT estimated_prob FROM tracked_parlays WHERE parlay_id = ?", [saved["parlay_id"]]
        ).fetchone() == (None,)

    grade_res = svc.grade_pending_parlays()
    assert grade_res["graded"] == 1
    assert grade_res["wins"] == 1

    history = svc.get_parlay_history()
    assert history["overall"]["wins"] == 1
    assert history["overall"]["win_rate_pct"] == 100.0
    assert history["overall"]["net_units"] == 2.65
    assert history["parlays"][0]["legs_won"] == 2
    assert history["parlays"][0]["effective_odds_type"] == "THEORETICAL_SIMULATION"

    assert history["parlays"][0]["estimated_prob"] is None
    with duckdb.connect(str(db_path)) as con:
        query = "SELECT estimated_prob, status, profit_units FROM tracked_parlays WHERE parlay_id = ?"
        assert con.execute(query, [saved["parlay_id"]]).fetchone() == (None, "WIN", 2.65)
        # Restore a representative historical record and verify history is read-only.
        con.execute(
            "UPDATE tracked_parlays SET estimated_prob = 52.0 WHERE parlay_id = ?", [saved["parlay_id"]]
        )
        original = con.execute(query, [saved["parlay_id"]]).fetchone()
        assert original == (52.0, "WIN", 2.65)
    assert svc.get_parlay_history()["parlays"][0]["estimated_prob"] is None
    with duckdb.connect(str(db_path), read_only=True) as con:
        assert con.execute(query, [saved["parlay_id"]]).fetchone() == original

    # Manual override on a single leg recomputes parlay status & effective odds
    updated = svc.manual_grade_leg(
        parlay_id=saved["parlay_id"],
        pick_id="2026-11-27_202_pts",
        status="VOID",
    )
    assert updated is not None
    assert updated["status"] == "WIN"
    assert updated["legs_won"] == 1
    assert updated["legs_void"] == 1
    assert updated["effective_odds"] == 1.90
    assert updated["profit_units"] == 0.90

    # Manual grade via actual_value auto-derives LOSS
    updated_loss = svc.manual_grade_leg(
        parlay_id=saved["parlay_id"],
        pick_id="2026-11-27_202_pts",
        actual_value=18.0,
    )
    assert updated_loss is not None
    assert updated_loss["status"] == "LOSS"
    assert updated_loss["legs_lost"] == 1
    assert updated_loss["profit_units"] == -1.0
    assert updated_loss["estimated_prob"] is None
    assert updated_loss["effective_odds_type"] == "THEORETICAL_SIMULATION"
    with duckdb.connect(str(db_path)) as con:
        assert con.execute(
            "SELECT estimated_prob FROM tracked_parlays WHERE parlay_id = ?", [saved["parlay_id"]]
        ).fetchone() == (52.0,)



def test_grading_does_not_use_previous_day_back_to_back_boxscore(tmp_path: Path) -> None:
    from datetime import datetime

    from nba_stats.api.odds import OddsService

    db_path = tmp_path / "b2b_grade.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # Only 2026-11-27 boxscore exists (e.g. player played yesterday on a B2B)
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, game_date, season, season_type, player_id, player_name,
                team_id, team_abbreviation, opp_team_id, is_home, wl,
                min, pts, reb, ast, stl, blk, tov, pf, fga, fgm, fg3a, fg3m, fta, ftm, plus_minus
            ) VALUES
                ('0022600065', ?, '2026-27', 'Regular Season', 101, 'Myles Turner', 1, 'MIL', 2, false, 'W',
                 34.0, 22.0, 12.0, 2.0, 1.0, 2.0, 1.0, 2.0, 15.0, 9.0, 5.0, 2.0, 2.0, 2.0, 8.0)
            """,
            [date(2026, 11, 27)],
        )
        # Unplayed pick scheduled for 2026-11-28 with a different game_id
        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker,
                line, side, odds_decimal, projected_value, edge,
                status, actual_value, profit_units, created_at, graded_at
            ) VALUES (
                '2026-11-28_101_reb', ?, '0022600300', 101, 'Myles Turner',
                'MIL', 'OKC', 'reb', 'fanduel',
                7.5, 'OVER', 1.90, 9.5, 2.0,
                'PENDING', NULL, NULL, ?, NULL
            )
            """,
            [date(2026, 11, 28), datetime(2026, 11, 28, 12, 0, 0)],
        )

    odds_svc = OddsService(duckdb_path=db_path)
    res = odds_svc.grade_pending_picks()
    assert res["graded"] == 0

    perf = odds_svc.get_performance_summary()
    assert perf["overall"]["pending"] == 1
    assert perf["overall"]["wins"] == 0
    assert perf["overall"]["losses"] == 0

    parlay_svc = ParlayService(duckdb_path=db_path)
    parlay_svc.save_parlay(
        SaveParlayRequest(
            game_date="2026-11-28",
            label="B2B Test",
            target_odds=1.9,
            combined_odds=1.9,
            estimated_prob=60.0,
            stake_units=1.0,
            legs=[
                SaveParlayLegInput(
                    pick_id="2026-11-28_101_reb",
                    player_id=101,
                    player_name="Myles Turner",
                    team_abbreviation="MIL",
                    opponent_abbreviation="OKC",
                    stat="reb",
                    side="OVER",
                    line=7.5,
                    odds_decimal=1.90,
                    locked=True,
                ),
            ],
        ),
        enforce_pregame=False,
    )
    parlay_res = parlay_svc.grade_pending_parlays()
    assert parlay_res["graded"] == 0
    history = parlay_svc.get_parlay_history()
    assert history["overall"]["pending"] == 1
    assert history["overall"]["wins"] == 0
