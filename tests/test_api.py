"""API endpoint tests using FastAPI TestClient over a temporary DuckDB + trained models."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fastapi.testclient import TestClient

from nba_stats.agent.graph import build_prediction_graph
from nba_stats.agent.nodes import AgentNodes
from nba_stats.api.app import create_app
from nba_stats.api.injuries import InjuryService
from nba_stats.api.slate import SlateService
from nba_stats.simulator.schemas import ScenarioRequest
from nba_stats.simulator.what_if import WhatIfSimulator
from tests.test_simulator import _build_temp_warehouse_and_models


@dataclass
class _Msg:
    content: str


class _FakeParser:
    def with_structured_output(self, schema: Any) -> Any:
        class _Runner:
            def invoke(self, messages: Any) -> ScenarioRequest:
                return ScenarioRequest(
                    player_name="Jamal Murray",
                    opponent_team="LAL",
                    out_players=["Nikola Jokic"],
                    is_back_to_back=True,
                    is_home=True,
                )

        return _Runner()


class _FakeAnalyst:
    def invoke(self, messages: Any) -> _Msg:
        return _Msg(content="- Proyección ajustada por la ausencia de Nikola Jokić y B2B.")


class _FakeSlateService(SlateService):
    def _fetch_live_scoreboard_dict(self) -> dict[str, Any]:
        from datetime import date

        return {
            "scoreboard": {
                "gameDate": date.today().isoformat(),
                "games": [
                    {
                        "gameId": "0022500999",
                        "gameStatusText": "7:30 pm ET",
                        "awayTeam": {"teamId": 1, "teamTricode": "DEN"},
                        "homeTeam": {"teamId": 2, "teamTricode": "LAL"},
                    }
                ],
            }
        }

    def _fetch_scoreboard_v2_games(self, target_date: Any) -> list[dict[str, Any]]:
        return []


class _FakeInjuryService(InjuryService):
    def _fetch_raw_json(self) -> dict[str, Any]:
        return {
            "injuries": [
                {
                    "team": {"abbreviation": "DEN"},
                    "injuries": [
                        {
                            "athlete": {"displayName": "Nikola Jokic"},
                            "status": "Out",
                            "shortComment": "Ankle",
                        }
                    ],
                }
            ]
        }


def test_api_endpoints_end_to_end(tmp_path: Path) -> None:
    settings = _build_temp_warehouse_and_models(tmp_path)
    settings.app_env = "test"
    settings.auth_password = "test-owner-password"
    settings.auth_token_secret = "test-signing-secret-32-bytes-minimum-key"
    settings.cron_api_token = "test-cron-secret-token-24-chars-min"
    settings.hf_dataset_repo = None
    settings.hf_token = None
    sim = WhatIfSimulator(settings=settings)
    graph = build_prediction_graph(
        simulator=sim,
        parser_llm=_FakeParser(),
        analyst_llm=_FakeAnalyst(),
        settings=settings,
    )
    app = create_app(
        settings=settings,
        simulator=sim,
        agent_graph=graph,
        agent_nodes=AgentNodes(simulator=sim, analyst_llm=_FakeAnalyst(), settings=settings),
        slate_service=_FakeSlateService(duckdb_path=settings.duckdb_path),
        injury_service=_FakeInjuryService(),
    )
    client = TestClient(app)

    login_resp = client.post("/api/v1/auth/login", json={"password": "test-owner-password"})
    assert login_resp.status_code == 200
    auth_headers = {"Authorization": f"Bearer {login_resp.json()['access_token']}"}

    # Health & Today's Slate
    health = client.get("/api/v1/health").json()
    assert health["status"] == "ok"
    assert health["latest_game_date"] is not None

    # ESPN name normalization handles suffixes & aliases
    from nba_stats.api.injuries import normalize_name

    assert normalize_name("Jaren Jackson Jr.") == "jaren jackson"
    assert normalize_name("Trey Murphy III") == "trey murphy"
    assert normalize_name("Nic Claxton") == "nicolas claxton"
    assert normalize_name("Nikola Jokić") == "nikola jokic"
    slate = client.get("/api/v1/slate/today").json()
    assert slate["fallback"] is False
    assert len(slate["games"]) == 1
    assert slate["games"][0]["away_abbr"] == "DEN"
    assert slate["games"][0]["home_abbr"] == "LAL"
    # Second call uses 15m cache
    assert client.get("/api/v1/slate/today").json()["cached"] is True

    # Teams
    teams = client.get("/api/v1/teams").json()
    assert len(teams) == 2
    assert {t["abbreviation"] for t in teams} == {"DEN", "LAL"}

    # Players search (accent-insensitive)
    players = client.get("/api/v1/players", params={"q": "Jokic"}).json()
    assert len(players) == 1
    assert players[0]["full_name"] == "Nikola Jokić"

    # Team roster with EWMA min & usg
    roster = client.get("/api/v1/teams/1/roster").json()
    assert len(roster) == 2
    assert roster[0]["ewma_min"] > 0
    assert roster[0]["ewma_usg"] > 0

    # Simulate What-If
    sim_resp = client.post(
        "/api/v1/simulate",
        json={
            "player_name": "Jamal Murray",
            "opponent_team": "LAL",
            "out_players": ["Nikola Jokic"],
            "is_back_to_back": True,
            "is_home": True,
        },
    )
    assert sim_resp.status_code == 200
    data = sim_resp.json()
    assert data["player_name"] == "Jamal Murray"
    assert data["star_teammate_out"] is True
    assert data["out_players_resolved"] == ["Nikola Jokić"]

    # Simulate Team Boxscore (marking Jokic OUT)
    team_sim = client.post(
        "/api/v1/simulate-team",
        json={
            "team_id": 1,
            "opponent_team_id": 2,
            "out_player_ids": [101],
            "is_back_to_back": False,
            "is_home": True,
        },
    )
    assert team_sim.status_code == 200
    ts_data = team_sim.json()
    assert ts_data["team_abbreviation"] == "DEN"
    assert ts_data["opponent_abbreviation"] == "LAL"
    assert len(ts_data["rows"]) == 2
    by_id = {r["player_id"]: r for r in ts_data["rows"]}
    assert by_id[101]["is_out"] is True
    assert by_id[102]["is_out"] is False
    assert by_id[102]["scenario"]["pra"] > 0
    assert len(by_id[102]["top_drivers"]) == 3

    # Simulate Team Boxscore with opponent OUT + include_shap=False
    team_sim_opp = client.post(
        "/api/v1/simulate-team",
        json={
            "team_id": 1,
            "opponent_team_id": 2,
            "out_player_ids": [101],
            "opponent_out_player_ids": [201],
            "is_back_to_back": False,
            "is_home": True,
            "include_shap": False,
        },
    )
    assert team_sim_opp.status_code == 200
    tso_by_id = {r["player_id"]: r for r in team_sim_opp.json()["rows"]}
    assert tso_by_id[102]["scenario"]["pts"] > 0
    assert tso_by_id[102]["top_drivers"] == []

    # Full Game Simulation with automatic injury pre-loading + cached market lines & Vegas game odds
    from datetime import UTC, date as _date, datetime as _dt
    import duckdb as _duckdb

    today_iso = _date.today().isoformat()
    now_ts = _dt.now(UTC).replace(tzinfo=None)
    with _duckdb.connect(str(settings.duckdb_path)) as con:
        from nba_stats.data.schema import init_schema

        init_schema(con)
        con.execute(
            """
            INSERT OR REPLACE INTO prop_lines (
                game_date, event_id, home_team, away_team, bookmaker,
                player_name, player_name_norm, stat, line, over_odds, under_odds, fetched_at
            ) VALUES (?, 'ev_1', 'Los Angeles Lakers', 'Denver Nuggets', 'fanduel',
                      'Jamal Murray', 'jamal murray', 'pts', 12.5, 1.91, 1.87, ?)
            """,
            [_date.today(), now_ts],
        )
        con.execute(
            """
            INSERT OR REPLACE INTO game_odds (
                game_date, event_id, home_team, away_team, bookmaker,
                spread_home, spread_away, total_points, fetched_at
            ) VALUES (?, 'DEN@LAL', 'LAL', 'DEN', 'ESPN', -3.5, 3.5, 228.5, ?)
            """,
            [_date.today(), now_ts],
        )

    game_sim = client.post(
        "/api/v1/simulate-game",
        json={
            "away_team_id": 1,
            "home_team_id": 2,
            "game_date": today_iso,
            "auto_apply_injuries": True,
            "away_b2b": False,
            "home_b2b": False,
        },
    )
    assert game_sim.status_code == 200
    gs = game_sim.json()
    assert gs["away_out_player_ids"] == [101]
    assert gs["pace_summary"]["expected_pace"] > 0
    assert gs["has_market_lines"] is True
    assert gs["game_odds"]["total_points"] == 228.5
    assert gs["game_odds"]["implied_home_pts"] == 116.0
    assert gs["game_odds"]["implied_away_pts"] == 112.5
    assert gs["game_odds"]["game_script_label"] is not None
    assert isinstance(gs["away"]["opp_dvp_by_pos"], dict)
    away_by_id = {r["player_id"]: r for r in gs["away"]["rows"]}
    assert away_by_id[101]["is_out"] is True
    assert away_by_id[101]["injury_status"] == "OUT"
    assert away_by_id[102]["min_std_10"] is not None
    assert away_by_id[102]["min_trend_5_20"] is not None
    assert "pts" in away_by_id[102]["market_lines"]
    assert away_by_id[102]["market_lines"]["pts"]["line"] == 12.5
    assert len(gs["top_game_edges"]) >= 1

    # Post-Partido Actual Boxscore & Picks Audit endpoint
    with _duckdb.connect(str(settings.duckdb_path)) as con:
        sample_game = con.execute(
            """
            SELECT game_id, CAST(game_date AS VARCHAR)
            FROM player_game_logs
            WHERE player_id = 102
            ORDER BY game_date DESC
            LIMIT 1
            """
        ).fetchone()
        assert sample_game is not None
        sample_gid = str(sample_game[0])
        sample_gdate = str(sample_game[1])[:10]
        con.execute(
            """
            INSERT OR REPLACE INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker,
                line, side, odds_decimal, projected_value, edge,
                status, actual_value, profit_units, created_at, graded_at
            ) VALUES ('audit_test_1', ?, ?, 102, 'Jamal Murray', 'DEN', 'LAL',
                      'pts', 'fanduel', 10.5, 'OVER', 1.90, 18.0, 7.5,
                      'PENDING', NULL, NULL, ?, NULL)
            """,
            [sample_gdate, sample_gid, now_ts],
        )

    # Unauthenticated actual-boxscore hides private tracked_picks audit
    public_actual = client.get(
        "/api/v1/games/actual-boxscore",
        params={"game_id": sample_gid},
    )
    assert public_actual.status_code == 200
    assert public_actual.json()["is_final"] is True
    assert public_actual.json()["picks"] == []
    assert public_actual.json()["audit_summary"]["total"] == 0

    # Authenticated user receives actual boxscore + tracked_picks post-mortem audit
    actual_resp = client.get(
        "/api/v1/games/actual-boxscore",
        params={"game_id": sample_gid},
        headers=auth_headers,
    )
    assert actual_resp.status_code == 200
    act = actual_resp.json()
    assert act["is_final"] is True
    assert act["away_pts"] is not None and act["home_pts"] is not None
    assert len(act["away_rows"]) + len(act["home_rows"]) > 0
    assert act["audit_summary"]["total"] >= 1
    assert len(act["picks"]) >= 1

    # Non-existent future game returns is_final=False cleanly
    not_final = client.get(
        "/api/v1/games/actual-boxscore",
        params={"game_id": "0099999999"},
    )
    assert not_final.status_code == 200
    assert not_final.json()["is_final"] is False

    # Player profile (splits + recent game logs)
    prof_resp = client.get("/api/v1/players/102/profile")
    assert prof_resp.status_code == 200
    prof = prof_resp.json()
    assert prof["full_name"] == "Jamal Murray"
    assert prof["total_games"] > 0
    assert len(prof["recent_games"]) > 0
    assert len(prof["splits"]) > 0

    # Fast direct AI explain endpoint (no parse_query LLM call; requires user auth)
    exp_resp = client.post(
        "/api/v1/explain",
        headers=auth_headers,
        json={
            "player_name": "Jamal Murray",
            "opponent_team": "LAL",
            "out_players": ["Nikola Jokic"],
            "is_back_to_back": True,
            "is_home": True,
        },
    )
    assert exp_resp.status_code == 200
    exp_data = exp_resp.json()
    assert exp_data["verification_passed"] is True
    assert "Nikola Jokić" in exp_data["analysis"]

    # Visual Prop Board & Player Chart (with WOWY teammate filter)
    board_resp = client.get("/api/v1/props/board")
    assert board_resp.status_code == 200
    board_items = board_resp.json()["items"]
    assert len(board_items) >= 1
    assert board_items[0]["team_id"] == 1
    assert board_items[0]["opponent_team_id"] == 2
    assert any(op["player_id"] == 201 for op in board_items[0]["opponent_players"])

    chart_resp = client.get(
        "/api/v1/props/player-chart",
        params={"player_id": 102, "stat": "pts", "line": 15.5, "side": "OVER"},
    )
    assert chart_resp.status_code == 200
    chart_data = chart_resp.json()
    assert chart_data["l10"]["total"] > 0
    assert len(chart_data["games"]) > 0
    assert chart_data["without_player_ids"] == []

    wowy_chart = client.get(
        "/api/v1/props/player-chart",
        params={
            "player_id": 102,
            "stat": "pts",
            "line": 15.5,
            "side": "OVER",
            "without_player_id": 101,
        },
    )
    assert wowy_chart.status_code == 200
    assert wowy_chart.json()["without_player_id"] == 101
    assert wowy_chart.json()["without_player_ids"] == [101]

    multi_wowy_csv = client.get(
        "/api/v1/props/player-chart",
        params={
            "player_id": 102,
            "stat": "pts",
            "line": 15.5,
            "side": "OVER",
            "without_player_ids": "101,102,999999",
        },
    )
    assert multi_wowy_csv.status_code == 200
    assert multi_wowy_csv.json()["without_player_id"] == 101
    # Self (102) is filtered out automatically
    assert multi_wowy_csv.json()["without_player_ids"] == [101, 999999]
    assert len(multi_wowy_csv.json()["games"]) == len(wowy_chart.json()["games"])

    multi_wowy_rep = client.get(
        "/api/v1/props/player-chart",
        params=[
            ("player_id", "102"),
            ("stat", "pts"),
            ("line", "15.5"),
            ("side", "OVER"),
            ("without_player_ids", "101"),
            ("without_player_ids", "999999"),
        ],
    )
    assert multi_wowy_rep.status_code == 200
    assert multi_wowy_rep.json()["without_player_ids"] == [101, 999999]

    bad_wowy = client.get(
        "/api/v1/props/player-chart",
        params={
            "player_id": 102,
            "stat": "pts",
            "line": 15.5,
            "without_player_ids": "101,abc",
        },
    )
    assert bad_wowy.status_code == 422

    too_many_wowy = client.get(
        "/api/v1/props/player-chart",
        params={
            "player_id": 102,
            "stat": "pts",
            "line": 15.5,
            "without_player_ids": ",".join(str(500 + i) for i in range(16)),
        },
    )
    assert too_many_wowy.status_code == 422

    # Ask LangGraph agent (requires user auth)
    ask_resp = client.post(
        "/api/v1/ask",
        headers=auth_headers,
        json={"query": "Cómo proyecta Jamal Murray contra LAL en B2B sin Jokic?"},
    )
    assert ask_resp.status_code == 200
    ask_data = ask_resp.json()
    assert ask_data["ml_result"]["player_name"] == "Jamal Murray"
    assert ask_data["verification_passed"] is True

    # Auto-grading heals synthetic 'espn_*' game_id using exact (player_id, game_date)
    with _duckdb.connect(str(settings.duckdb_path)) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker,
                line, side, odds_decimal, projected_value, edge,
                status, actual_value, profit_units, created_at, graded_at
            ) VALUES ('espn_heal_test_1', ?, 'espn_999999', 102, 'Jamal Murray', 'DEN', 'LAL',
                      'pts', 'fanduel', 10.5, 'OVER', 1.90, 18.0, 7.5,
                      'PENDING', NULL, NULL, ?, NULL)
            """,
            [sample_gdate, now_ts],
        )

    grade_resp = client.post(
        "/api/v1/props/grade",
        params={"sync_boxscores": "false"},
        headers=auth_headers,
    )
    assert grade_resp.status_code == 200
    assert grade_resp.json()["graded"] >= 1

    with _duckdb.connect(str(settings.duckdb_path)) as con:
        healed = con.execute(
            "SELECT game_id, status, actual_value FROM tracked_picks WHERE pick_id = 'espn_heal_test_1'"
        ).fetchone()
    assert healed is not None
    assert healed[0] == sample_gid
    assert healed[1] in ("WIN", "LOSS", "PUSH")
    assert healed[2] is not None

    # Manual grading endpoint (0 credits): by actual_value, by explicit status, and reset to PENDING
    man_val = client.patch(
        "/api/v1/props/picks/espn_heal_test_1/grade",
        json={"actual_value": 25.0},
        headers=auth_headers,
    )
    assert man_val.status_code == 200
    assert man_val.json()["status"] == "WIN"
    assert man_val.json()["actual_value"] == 25.0
    assert man_val.json()["profit_units"] == 0.9

    man_void = client.patch(
        "/api/v1/props/picks/espn_heal_test_1/grade",
        json={"status": "VOID"},
        headers=auth_headers,
    )
    assert man_void.status_code == 200
    assert man_void.json()["status"] == "VOID"
    assert man_void.json()["profit_units"] == 0.0

    man_pend = client.patch(
        "/api/v1/props/picks/espn_heal_test_1/grade",
        json={"status": "PENDING"},
        headers=auth_headers,
    )
    assert man_pend.status_code == 200
    assert man_pend.json()["status"] == "PENDING"
    assert man_pend.json()["actual_value"] is None
    assert man_pend.json()["profit_units"] is None
