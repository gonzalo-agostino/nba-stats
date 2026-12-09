"""Comprehensive test suite for Fase 0.5: Cache Efficiency, Credit Budget, Concurrency & Copilot Deadlines.

Strictly zero external HTTP / Vertex AI / Hugging Face calls (all mocked with local temp DuckDB).
"""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, call, patch

import duckdb
import pytest
import requests
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from nba_stats.agent.chat import run_copilot_chat
from nba_stats.api.app import create_app
from nba_stats.api.cache_control import (
    OddsCreditBudget,
    SingleFlightGroup,
    SingleFlightTimeoutError,
    extract_llm_token_usage,
    get_usage_telemetry,
)
from nba_stats.api.injuries import InjuryService
from nba_stats.api.odds import ODDS_NO_OFFER_RETRY_SECONDS, SAVER_MARKETS, OddsService
from nba_stats.api.paper_trading import nba_today
from nba_stats.api.slate import SlateService
from nba_stats.config import Settings
from nba_stats.data.schema import init_schema
from nba_stats.simulator.schemas import (
    ScenarioRequest,
    SimulationResult,
    StatProjection,
)


def _init_temp_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_cache_eff.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        con.executemany(
            "INSERT OR REPLACE INTO teams (team_id, abbreviation, full_name, city) VALUES (?, ?, ?, ?)",
            [
                (1610612743, "DEN", "Denver Nuggets", "Denver"),
                (1610612747, "LAL", "Los Angeles Lakers", "Los Angeles"),
                (1610612738, "BOS", "Boston Celtics", "Boston"),
                (1610612748, "MIA", "Miami Heat", "Miami"),
            ],
        )
        con.executemany(
            "INSERT OR REPLACE INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES (?, ?, ?, ?, ?, ?)",
            [
                (203999, "Nikola Jokic", "C", "B", 1610612743, True),
                (1627750, "Jamal Murray", "G", "G", 1610612743, True),
                (2544, "LeBron James", "F", "W", 1610612747, True),
                (203076, "Anthony Davis", "C", "B", 1610612747, True),
            ],
        )
        # Seed recent game logs for Jokic (mix of over/under for chart equivalence tests)
        logs = []
        base_d = nba_today() - timedelta(days=1)
        for i in range(15):
            gdate = base_d - timedelta(days=i * 2)
            pts = 20.0 + (i % 5) * 4.0  # 20, 24, 28, 32, 36
            reb = 10.0 + (i % 3)
            ast = 7.0 + (i % 4)
            logs.append(
                (
                    f"002250{i:04d}",
                    203999,
                    "Nikola Jokic",
                    1610612743,
                    "DEN",
                    "2025-26",
                    "Regular Season",
                    gdate,
                    i % 2 == 0,
                    1610612747,
                    "W",
                    35.0,
                    pts,
                    reb,
                    ast,
                    1.0,
                    0.5,
                    2.0,
                    2.0,
                    18.0,
                    10.0,
                    4.0,
                    2.0,
                    5.0,
                    4.0,
                )
            )
        con.executemany(
            """
            INSERT OR REPLACE INTO player_game_logs (
                game_id, player_id, player_name, team_id, team_abbreviation,
                season, season_type, game_date, is_home, opp_team_id, wl,
                min, pts, reb, ast, stl, blk, tov, pf,
                fga, fgm, fg3a, fg3m, fta, ftm
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            logs,
        )
    return db_path


class _StubSimulator:
    def __init__(self, model_version: str = "m1", data_version: str = "d1") -> None:
        self.model_version = model_version
        self.data_version = data_version
        self.simulate_team_calls = 0
        self.last_kwargs: dict[str, Any] = {}

    def get_team_roster(self, team_id: int, limit: int = 10) -> list[tuple[int, str, str, float]]:
        if team_id == 1610612743:
            return [
                (203999, "Nikola Jokic", "B", 36.0),
                (1627750, "Jamal Murray", "G", 33.0),
            ]
        if team_id == 1610612747:
            return [
                (2544, "LeBron James", "W", 35.0),
                (203076, "Anthony Davis", "B", 34.0),
            ]
        return [(999001, "No Lines Player", "G", 20.0)]

    def simulate_team(
        self,
        team_id: int,
        opponent_team_id: int | None = None,
        out_player_ids: list[int] | None = None,
        opponent_out_player_ids: list[int] | None = None,
        is_back_to_back: bool = False,
        is_home: bool = True,
        limit: int = 10,
        *,
        include_shap: bool = True,
        include_base: bool = True,
        game_date: str | None = None,
    ) -> dict[str, Any]:
        self.simulate_team_calls += 1
        self.last_kwargs = {
            "include_shap": include_shap,
            "include_base": include_base,
            "game_date": game_date,
        }
        out_set = set(out_player_ids or [])
        abbr = "DEN" if team_id == 1610612743 else "LAL" if team_id == 1610612747 else "OTH"
        opp_abbr = "LAL" if opponent_team_id == 1610612747 else "DEN"
        rows = []
        for pid, pname, pgrp, _em in self.get_team_roster(team_id, limit=limit):
            is_out = pid in out_set
            # Boost Jokic slightly if Murray is out so injury invalidation is visible
            pts_boost = 4.0 if (pid == 203999 and 1627750 in out_set) else 0.0
            scen = (
                None
                if is_out
                else StatProjection(
                    min=35.0,
                    pts=27.5 + pts_boost,
                    reb=11.5,
                    ast=8.5,
                    stl=1.2,
                    blk=0.8,
                    tov=2.5,
                    pf=2.2,
                    fga=19.0,
                    ftm=5.0,
                    pra=47.5 + pts_boost,
                    pr=39.0 + pts_boost,
                    pa=36.0 + pts_boost,
                )
            )
            rows.append(
                {
                    "player_id": pid,
                    "player_name": pname,
                    "pos_group": pgrp,
                    "is_out": is_out,
                    "scenario": scen,
                }
            )
        return {
            "team_id": team_id,
            "team_abbreviation": abbr,
            "opponent_team_id": opponent_team_id,
            "opponent_abbreviation": opp_abbr,
            "is_back_to_back": is_back_to_back,
            "opponent_defense": None,
            "rows": rows,
        }


# ---------------------------------------------------------------------------
# 1–5. Single-flight, Cache Hit/Miss, Key Isolation, TTL Expiry
# ---------------------------------------------------------------------------


def test_single_flight_coalesces_concurrent_calls_and_isolates_keys() -> None:
    sf = SingleFlightGroup(wait_timeout_seconds=5.0)
    calls = {"a": 0, "b": 0}
    lock = threading.Lock()

    def _work(k: str) -> str:
        with lock:
            calls[k] += 1
        time.sleep(0.05)
        return f"val:{k}"

    with ThreadPoolExecutor(max_workers=6) as ex:
        futs_a = [ex.submit(sf.do, "key_a", lambda: _work("a")) for _ in range(4)]
        futs_b = [ex.submit(sf.do, "key_b", lambda: _work("b")) for _ in range(2)]
        res_a = [f.result() for f in futs_a]
        res_b = [f.result() for f in futs_b]

    assert calls["a"] == 1
    assert calls["b"] == 1
    assert all(val == "val:a" for val, _ in res_a)
    assert all(val == "val:b" for val, _ in res_b)
    assert sf.deduplicated_count == 4


def test_single_flight_propagates_producer_error_and_handles_wait_timeout() -> None:
    sf = SingleFlightGroup(wait_timeout_seconds=1.0)

    def _boom() -> str:
        time.sleep(0.03)
        raise RuntimeError("upstream_fail")

    with ThreadPoolExecutor(max_workers=2) as ex:
        f1 = ex.submit(sf.do, "err_key", _boom)
        f2 = ex.submit(sf.do, "err_key", _boom)
        with pytest.raises(RuntimeError, match="upstream_fail"):
            f1.result()
        with pytest.raises(RuntimeError, match="upstream_fail"):
            f2.result()

    # Waiter timeout when leader blocks longer than wait_timeout_seconds
    gate = threading.Event()
    sf_short = SingleFlightGroup(wait_timeout_seconds=1.0)
    sf_short.wait_timeout_seconds = 0.08

    def _slow() -> str:
        gate.wait(timeout=1.0)
        return "done"

    t = threading.Thread(target=lambda: sf_short.do("slow_key", _slow))
    t.start()
    time.sleep(0.02)
    with pytest.raises(SingleFlightTimeoutError):
        sf_short.do("slow_key", _slow)
    gate.set()
    t.join(timeout=2.0)


def test_injury_cache_hit_miss_ttl_expiry_and_stale_if_error() -> None:
    svc = InjuryService(ttl_seconds=30, error_backoff_seconds=5)
    fetch_calls = 0

    def _fake_fetch() -> dict[str, Any]:
        nonlocal fetch_calls
        fetch_calls += 1
        return {
            "injuries": [
                {
                    "team": {"abbreviation": "DEN"},
                    "injuries": [
                        {
                            "athlete": {"displayName": "Jamal Murray"},
                            "status": "Out",
                            "shortComment": "Ankle",
                        }
                    ],
                }
            ]
        }

    with patch.object(svc, "_fetch_raw_json", side_effect=_fake_fetch):
        first = svc.get_injuries()
        assert fetch_calls == 1
        assert first["total_out"] == 1
        assert first["stale"] is False
        assert first["freshness"] == "fresh"

        # Cache hit -> 0 external calls
        second = svc.get_injuries()
        assert fetch_calls == 1
        assert second["total_out"] == 1

        # Simulate TTL expiry
        svc._cache_ts -= 60.0
        third = svc.get_injuries()
        assert fetch_calls == 2
        assert third["stale"] is False

    # Now simulate ESPN provider failure after TTL expiry -> stale-if-error preserves valid cache!
    svc._cache_ts -= 60.0
    with patch.object(svc, "_fetch_raw_json", side_effect=requests.ConnectionError("ESPN down")):
        stale_resp = svc.get_injuries()
        assert stale_resp["total_out"] == 1
        assert "jamal murray" in stale_resp["by_name"]
        assert stale_resp["stale"] is True
        assert stale_resp["freshness"] == "stale_if_error"
        assert stale_resp["fallback"] is False


def test_injury_concurrent_requests_deduplicated() -> None:
    svc = InjuryService(ttl_seconds=60)
    calls = 0
    lock = threading.Lock()

    def _slow_fetch() -> dict[str, Any]:
        nonlocal calls
        with lock:
            calls += 1
        time.sleep(0.04)
        return {"injuries": []}

    with (
        patch.object(svc, "_fetch_raw_json", side_effect=_slow_fetch),
        ThreadPoolExecutor(max_workers=5) as ex,
    ):
        results = [f.result() for f in [ex.submit(svc.get_injuries) for _ in range(5)]]

    assert calls == 1
    assert len(results) == 5


def test_slate_unified_cache_key_stale_if_error_and_espn_odds_sharing(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    svc = SlateService(db_path, ttl_seconds=300)
    today = nba_today()
    espn_calls = 0

    def _fake_get(url: str, *args: Any, **kwargs: Any) -> MagicMock:
        nonlocal espn_calls
        espn_calls += 1
        resp = MagicMock()
        resp.status_code = 200
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {
            "events": [
                {
                    "id": "401999",
                    "date": f"{today.isoformat()}T23:30:00Z",
                    "competitions": [
                        {
                            "status": {"type": {"shortDetail": "7:30 PM EDT", "state": "pre"}},
                            "competitors": [
                                {"homeAway": "away", "team": {"abbreviation": "LAL"}},
                                {"homeAway": "home", "team": {"abbreviation": "DEN"}},
                            ],
                            "odds": [{"provider": {"name": "ESPN BET"}, "spread": -5.5, "overUnder": 228.5}],
                        }
                    ],
                }
            ]
        }
        return resp

    with (
        patch.object(svc, "_parse_live_scoreboard", side_effect=RuntimeError("live down")),
        patch("requests.get", side_effect=_fake_get),
    ):
        s1 = svc.get_today_slate(game_date=None)
        assert espn_calls == 1
        assert len(s1["games"]) == 1
        # Explicit ISO date for the same resolved day hits unified cache -> 0 extra ESPN calls!
        s2 = svc.get_today_slate(game_date=s1["game_date"])
        assert espn_calls == 1
        assert s2["cached"] is True

        # Shared ESPN game odds captured during slate fetch
        shared_odds = svc.get_cached_espn_game_odds(today)
        assert shared_odds is not None and len(shared_odds) == 1

    # Provider failure after TTL expiry preserves valid cached slate (stale-if-error)
    with svc._lock:
        for k in list(svc._cache.keys()):
            ts, payload = svc._cache[k]
            svc._cache[k] = (ts - 600.0, payload)

    with (
        patch.object(svc, "_parse_live_scoreboard", side_effect=RuntimeError("live down")),
        patch("requests.get", side_effect=requests.Timeout("ESPN timeout")),
        patch.object(svc, "_fetch_scoreboard_v2_games", side_effect=RuntimeError("stats down")),
    ):
        stale = svc.get_today_slate(game_date=today.isoformat())
        assert len(stale["games"]) == 1
        assert stale["stale"] is True
        assert stale["freshness"] == "stale_if_error"


# ---------------------------------------------------------------------------
# 6–14. Odds API Budget, Headers, Missing Headers, HTTP 429, Partial/Empty Preservation
# ---------------------------------------------------------------------------


def test_odds_credit_budget_headers_missing_headers_and_hard_stop() -> None:
    budget = OddsCreditBudget(min_remaining=25, hard_stop_enabled=True)
    # Missing headers -> unknown status, never invents numbers
    assert budget.status_label() == "unknown"
    budget.update_from_headers({}, operation="no_headers")
    assert budget.requests_remaining is None
    assert budget.requests_used is None
    assert budget.status_label() == "unknown"

    # Real headers parsed accurately
    budget.update_from_headers(
        {"x-requests-remaining": "30", "x-requests-used": "470", "x-requests-last": "3"},
        operation="event_props",
    )
    assert budget.requests_remaining == 30
    assert budget.requests_used == 470
    assert budget.last_request_cost == 3
    assert budget.status_label() == "low"

    # 30 - 3 = 27 >= 25 -> allowed
    ok1, reason1 = budget.try_reserve(3, operation="ev1")
    assert ok1 is True and reason1 is None
    # Concurrent second call while 3 reserved: effective_remaining = 27, 27 - 3 = 24 < 25 -> rejected!
    ok2, reason2 = budget.try_reserve(3, operation="ev2")
    assert ok2 is False and reason2 is not None
    assert budget.rejected_count == 1
    budget.release_reservation(3)


def test_odds_budget_exhausted_blocks_paid_calls_and_preserves_cache(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    svc = OddsService(db_path, api_key="fake-key", min_remaining_credits=25, budget_hard_stop=True)

    # Seed existing valid line in DuckDB
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT INTO prop_lines VALUES (
                ?, 'ev_existing', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
                'Nikola Jokic', 'nikola jokic', 'pts', 26.5, 1.91, 1.91, ?
            )
            """,
            [today, datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=3)],
        )

    # Set known remaining credits right at threshold
    svc.budget.update_from_headers({"x-requests-remaining": "25", "x-requests-used": "475"})
    props_calls = 0

    def _fake_props(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal props_calls
        props_calls += 1
        return {"bookmakers": []}

    with (
        patch.object(
            svc,
            "_fetch_events",
            return_value=[
                {
                    "id": "ev_new",
                    "home_team": "Denver Nuggets",
                    "away_team": "Los Angeles Lakers",
                    "commence_time": f"{today.isoformat()}T23:00:00Z",
                }
            ],
        ),
        patch.object(svc, "_fetch_event_props", side_effect=_fake_props),
    ):
        cnt, used_cache = svc.fetch_and_cache_lines(today, markets=SAVER_MARKETS, force_refresh=True)

    assert props_calls == 0  # Blocked before spending credits!
    assert cnt == 1
    assert used_cache is True  # Preserved existing valid cached line!
    assert svc.get_lines_freshness(today)["budget_blocked"] is True
    assert len(svc.get_lines_for_date(today)) == 1


def test_odds_http_429_stops_immediately_without_loops_and_preserves_cache(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    svc = OddsService(db_path, api_key="fake-key")

    # Seed existing valid line
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT INTO prop_lines VALUES (
                ?, 'ev_old', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
                'Nikola Jokic', 'nikola jokic', 'pts', 26.5, 1.91, 1.91, ?
            )
            """,
            [today, datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)],
        )

    resp_429 = MagicMock()
    resp_429.status_code = 429
    resp_429.headers = {"x-requests-remaining": "0"}
    err_429 = requests.HTTPError("429 Too Many Requests", response=resp_429)

    call_count = 0

    def _fail_429(event_id: str, markets: tuple[str, ...] = SAVER_MARKETS) -> dict[str, Any]:
        nonlocal call_count
        call_count += 1
        raise err_429

    events = [
        {"id": f"ev_{i}", "home_team": "Denver Nuggets", "away_team": "Los Angeles Lakers", "commence_time": f"{today.isoformat()}T23:00:00Z"}
        for i in range(5)
    ]

    with (
        patch.object(svc, "_fetch_events", return_value=events),
        patch.object(svc, "_fetch_event_props", side_effect=_fail_429),
    ):
        cnt, used_cache = svc.fetch_and_cache_lines(today, markets=SAVER_MARKETS, force_refresh=True)

    # Must abort loop immediately on first 429 (1 call, NOT 5!)
    assert call_count == 1
    assert cnt == 1
    assert used_cache is True
    assert svc.get_lines_freshness(today)["rate_limited"] is True
    assert len(svc.get_lines_for_date(today)) == 1


def test_partial_and_empty_odds_responses_preserve_existing_cache(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    svc = OddsService(db_path, api_key="fake-key")

    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT INTO prop_lines VALUES (
                ?, 'ev_2', 'Boston Celtics', 'Miami Heat', 'fanduel',
                'Jayson Tatum', 'jayson tatum', 'pts', 27.5, 1.91, 1.91, ?
            )
            """,
            [today, datetime.now(UTC).replace(tzinfo=None) - timedelta(hours=2)],
        )

    # Event 1 succeeds, Event 2 fails -> partial response must keep Tatum AND add Jokic, marking freshness=partial
    def _partial_props(event_id: str, markets: tuple[str, ...] = SAVER_MARKETS) -> dict[str, Any]:
        if event_id == "ev_2":
            raise requests.Timeout("timeout")
        return {
            "bookmakers": [
                {
                    "key": "fanduel",
                    "markets": [
                        {
                            "key": "player_points",
                            "outcomes": [
                                {"description": "Nikola Jokic", "name": "Over", "point": 26.5, "price": 1.88},
                                {"description": "Nikola Jokic", "name": "Under", "point": 26.5, "price": 1.92},
                            ],
                        }
                    ],
                }
            ]
        }

    events = [
        {"id": "ev_1", "home_team": "Denver Nuggets", "away_team": "Los Angeles Lakers", "commence_time": f"{today.isoformat()}T23:00:00Z"},
        {"id": "ev_2", "home_team": "Boston Celtics", "away_team": "Miami Heat", "commence_time": f"{today.isoformat()}T23:30:00Z"},
    ]
    with (
        patch.object(svc, "_fetch_events", return_value=events),
        patch.object(svc, "_fetch_event_props", side_effect=_partial_props),
    ):
        svc.fetch_and_cache_lines(today, markets=SAVER_MARKETS, force_refresh=True)

    lines = svc.get_lines_for_date(today)
    names = {ln["player_name"] for ln in lines}
    assert {"Nikola Jokic", "Jayson Tatum"}.issubset(names)
    assert svc.get_lines_freshness(today)["freshness"] == "partial"

    # Empty response never deletes valid cached lines
    with (
        patch.object(svc, "_fetch_events", return_value=[]),
    ):
        cnt, used_cache = svc.fetch_and_cache_lines(today, markets=SAVER_MARKETS, force_refresh=True)
    assert cnt >= 2
    assert used_cache is True
    assert len(svc.get_lines_for_date(today)) == 2


# ---------------------------------------------------------------------------
# 15–16. Force Refresh Permissions & Public Endpoints 0 Paid Credits
# ---------------------------------------------------------------------------


def test_force_refresh_requires_auth_and_public_endpoints_spend_zero_credits(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        app_env="production",
        auth_password="super-secret-password",
        auth_token_secret="a" * 40,
        cron_api_token="cron-secret-token-123456",
        the_odds_api_key="fake-odds-key",
        rate_limit_enabled=False,
    )
    odds_svc = OddsService(db_path, api_key="fake-odds-key")
    slate_svc = SlateService(db_path)
    inj_svc = InjuryService()
    sim = _StubSimulator()

    app = create_app(
        settings=cfg,
        simulator=sim,  # type: ignore[arg-type]
        slate_service=slate_svc,
        injury_service=inj_svc,
        odds_service=odds_svc,
    )
    client = TestClient(app)

    # Unauthenticated force_refresh on slate, injuries, and snapshot MUST be rejected (401)
    assert client.get("/api/v1/slate/today?refresh=true").status_code == 401
    assert client.get("/api/v1/injuries?refresh=true").status_code == 401
    assert client.post("/api/v1/props/snapshot?force_refresh=true").status_code == 401
    # Usage diagnostics MUST require user auth (401)
    assert client.get("/api/v1/usage/status").status_code == 401

    # Public reads never invoke The Odds API
    with (
        patch.object(odds_svc, "_fetch_events", side_effect=AssertionError("Must not call Odds API!")),
        patch.object(odds_svc, "_fetch_event_props", side_effect=AssertionError("Must not call Odds API!")),
        patch.object(slate_svc, "get_today_slate", return_value={"game_date": nba_today().isoformat(), "games": [], "fallback": False, "cached": True}),
        patch.object(inj_svc, "get_injuries", return_value={"updated_at": "2026-03-15T00:00:00Z", "by_team": {}, "by_name": {}, "total_out": 0, "total_dtd": 0, "fallback": False, "fingerprint": "empty"}),
    ):
        assert client.get("/api/v1/props/board").status_code == 200
        assert client.get("/api/v1/slate/today").status_code == 200
        assert client.get("/api/v1/injuries").status_code == 200

    # Authenticated user CAN access /api/v1/usage/status and refresh=true
    login_resp = client.post("/api/v1/auth/login", json={"password": "super-secret-password"})
    assert login_resp.status_code == 200
    token = login_resp.json()["access_token"]
    usage_resp = client.get("/api/v1/usage/status", headers={"Authorization": f"Bearer {token}"})
    assert usage_resp.status_code == 200
    body = usage_resp.json()
    assert body["metrics_scope"] == "in_memory_process"
    assert "odds_budget" in body
    assert "providers" in body
    assert "llm" in body
    assert "fake-odds-key" not in str(body)


# ---------------------------------------------------------------------------
# 17–21. Cache Key Identity (Injuries, Model, Date, Team vs Individual) & Props Board Equivalence
# ---------------------------------------------------------------------------


def test_props_board_invalidates_on_injury_model_date_and_preserves_equivalence(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    odds_svc = OddsService(db_path, api_key="fake-key")
    sim = _StubSimulator(model_version="m1", data_version="d1")

    # Seed prop lines for Jokic (one OVER-leaning line, one UNDER-leaning line, one estimated odds)
    with duckdb.connect(str(db_path)) as con:
        now_ts = datetime.now(UTC).replace(tzinfo=None)
        con.executemany(
            "INSERT INTO prop_lines VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (today, "ev_1", "Denver Nuggets", "Los Angeles Lakers", "fanduel", "Nikola Jokic", "nikola jokic", "pts", 22.5, 1.91, 1.91, now_ts),
                (today, "ev_1", "Denver Nuggets", "Los Angeles Lakers", "fanduel", "Nikola Jokic", "nikola jokic", "ast", 12.5, None, None, now_ts),
            ],
        )

    slate_svc = MagicMock()
    slate_svc.get_today_slate.return_value = {
        "game_date": today.isoformat(),
        "games": [
            {
                "game_id": "0022509999",
                "away_team_id": 1610612747,
                "away_abbr": "LAL",
                "home_team_id": 1610612743,
                "home_abbr": "DEN",
                "game_status": "7:00 PM EDT",
                "away_b2b": False,
                "home_b2b": False,
            },
            {
                # Second game has ZERO matched prop lines -> must be skipped!
                "game_id": "0022509998",
                "away_team_id": 1610612738,
                "away_abbr": "BOS",
                "home_team_id": 1610612748,
                "home_abbr": "MIA",
                "game_status": "7:30 PM EDT",
                "away_b2b": False,
                "home_b2b": False,
            },
        ],
        "fallback": False,
        "cached": True,
    }
    slate_svc.get_cached_espn_game_odds.return_value = [
        (today, "LAL@DEN", "DEN", "LAL", "ESPN BET", -4.5, 4.5, 228.5, datetime.now(UTC).replace(tzinfo=None))
    ]

    inj_svc = MagicMock()
    inj_svc.get_injuries.return_value = {
        "updated_at": "2026-03-15T18:00:00Z",
        "by_name": {},
        "by_team": {},
        "total_out": 0,
        "total_dtd": 0,
        "fallback": False,
        "fingerprint": "no_injuries",
    }

    board1 = odds_svc.build_prop_board(sim, slate_svc, inj_svc, game_date_str=today.isoformat())
    assert board1["total_props"] == 2
    assert sim.simulate_team_calls == 2  # Skipped BOS@MIA (0 matched lines)!
    assert sim.last_kwargs["include_shap"] is False
    assert sim.last_kwargs["include_base"] is False

    # Verify estimated odds are explicitly marked ESTIMATED_FALLBACK (never presented as BOOKMAKER)
    by_stat = {it["stat"]: it for it in board1["items"]}
    assert by_stat["pts"]["odds_source"] == "BOOKMAKER"
    assert by_stat["ast"]["odds_source"] == "ESTIMATED_FALLBACK"
    assert by_stat["ast"]["recommended_side"] == "UNDER"

    # Verify _flip_chart_to_under is 100% mathematically equivalent to _build_chart_from_rows(..., side="UNDER")
    logs_by_pid = odds_svc._batch_fetch_recent_logs([203999], limit=20)
    direct_under = odds_svc._build_chart_from_rows(203999, logs_by_pid[203999], "ast", 12.5, side="UNDER")
    flipped_under = odds_svc._flip_chart_to_under(
        odds_svc._build_chart_from_rows(203999, logs_by_pid[203999], "ast", 12.5, side="OVER")
    )
    assert direct_under == flipped_under

    # Injury change invalidates Props Board cache immediately!
    inj_svc.get_injuries.return_value = {
        "updated_at": "2026-03-15T18:05:00Z",
        "by_name": {"jamal murray": {"player_name": "Jamal Murray", "status": "OUT", "comment": "Knee"}},
        "by_team": {"DEN": [{"player_name": "Jamal Murray", "status": "OUT", "comment": "Knee"}]},
        "total_out": 1,
        "total_dtd": 0,
        "fallback": False,
        "fingerprint": "murray_out_fp",
    }
    board2 = odds_svc.build_prop_board(sim, slate_svc, inj_svc, game_date_str=today.isoformat())
    assert sim.simulate_team_calls == 4  # Rebuilt!
    pts2 = next(it for it in board2["items"] if it["stat"] == "pts")
    assert pts2["ml_projection"] == by_stat["pts"]["ml_projection"] + 4.0

    # Model version change invalidates Props Board cache!
    sim.model_version = "m2"
    odds_svc.build_prop_board(sim, slate_svc, inj_svc, game_date_str=today.isoformat())
    assert sim.simulate_team_calls == 6


def test_simulator_cache_isolates_team_vs_individual_injuries_date_and_model(tmp_path: Path) -> None:
    """Verify WhatIfSimulator result cache key includes mode, injuries, date, and model_version."""
    from nba_stats.simulator.what_if import WhatIfSimulator

    sim = WhatIfSimulator.__new__(WhatIfSimulator)
    sim.model_version = "m1"
    sim._data_version_counter = 0
    sim.duckdb_path = tmp_path / "missing.duckdb"
    sim._sim_cache_ttl_seconds = 600.0
    sim._sim_cache_max_entries = 64
    sim._cache_lock = threading.RLock()
    sim._sim_result_cache = {}

    proj = StatProjection(min=35, pts=28, reb=11, ast=9, stl=1, blk=1, tov=2, pf=2, fga=18, ftm=5, pra=48, pr=39, pa=37)
    indiv_res = SimulationResult(
        player_id=203999,
        player_name="Nikola Jokic",
        team_id=1610612743,
        team_abbreviation="DEN",
        opponent_abbreviation="LAL",
        is_home=True,
        is_back_to_back=False,
        rest_days=1,
        base_projection=proj,
        scenario_projection=proj,
        deltas=proj,
    )

    k_indiv = ("individual", "nikola jokic", "lal", (), (), True, False, 1, "2026-03-15", "m1", sim.data_version)
    k_team = ("team", 1610612743, 1610612747, (), (), True, False, 10, True, True, "2026-03-15", "m1", sim.data_version)
    k_other_date = ("individual", "nikola jokic", "lal", (), (), True, False, 1, "2026-03-16", "m1", sim.data_version)
    k_other_model = ("individual", "nikola jokic", "lal", (), (), True, False, 1, "2026-03-15", "m2", sim.data_version)
    k_with_inj = ("individual", "nikola jokic", "lal", ("jamal murray",), (), True, False, 1, "2026-03-15", "m1", sim.data_version)

    sim._sim_cache_set(k_indiv, indiv_res)
    sim._sim_cache_set(k_team, {"team_id": 1610612743, "rows": []})

    assert isinstance(sim._sim_cache_get(k_indiv), SimulationResult)
    assert isinstance(sim._sim_cache_get(k_team), dict)
    assert sim._sim_cache_get(k_other_date) is None
    assert sim._sim_cache_get(k_other_model) is None
    assert sim._sim_cache_get(k_with_inj) is None

    # Confirm ScenarioRequest cache hit returns a copy without touching DB
    req = ScenarioRequest(player_name="Nikola Jokic", opponent_team="LAL", is_home=True, is_back_to_back=False, rest_days=1)
    sim._sim_cache_set((*k_indiv, sim._current_db_sig()), indiv_res)
    cached_hit = sim.simulate(req, game_date="2026-03-15")
    assert cached_hit.player_name == "Nikola Jokic"


# ---------------------------------------------------------------------------
# 22–25. Copilot Global Deadline, LLM Call Limit, Timeout Fallback & Honest Token Telemetry
# ---------------------------------------------------------------------------


def test_extract_llm_token_usage_real_vs_missing_never_invents() -> None:
    msg_with_usage = AIMessage(
        content="Hola",
        usage_metadata={"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
    )
    assert extract_llm_token_usage(msg_with_usage) == {
        "input_tokens": 120,
        "output_tokens": 45,
        "total_tokens": 165,
    }

    msg_without_usage = AIMessage(content="Hola")
    assert extract_llm_token_usage(msg_without_usage) is None


def test_copilot_global_deadline_triggers_deterministic_fallback(tmp_path: Path) -> None:
    get_usage_telemetry().reset()
    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        chat_llm_timeout_seconds=10.0,
        chat_global_deadline_seconds=0.5,
        chat_max_llm_calls=6,
    )

    class _SlowLLM:
        model_name = "gemini-test"

        def bind_tools(self, tools: Any) -> _SlowLLM:
            return self

        def invoke(self, messages: Any) -> AIMessage:
            time.sleep(0.8)
            return AIMessage(content="Demasiado tarde")

    res = run_copilot_chat(
        messages=[{"role": "user", "content": "¿Quién juega hoy?"}],
        simulator=_StubSimulator(),  # type: ignore[arg-type]
        slate_service=MagicMock(),
        injury_service=MagicMock(),
        odds_service=MagicMock(),
        parlay_service=MagicMock(),
        settings=cfg,
        llm=_SlowLLM(),
    )
    assert res["fallback_used"] is True
    assert res["verification_passed"] is False
    assert res["usage"]["timed_out"] is True
    assert res["usage"]["input_tokens"] is None  # Never invented!
    assert get_usage_telemetry().snapshot()["llm"]["timeouts"] >= 1


def test_copilot_respects_max_llm_calls_and_records_real_tokens(tmp_path: Path) -> None:
    get_usage_telemetry().reset()
    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        chat_max_llm_calls=2,
        chat_max_tool_steps=3,
        chat_global_deadline_seconds=15.0,
    )
    invocations = 0

    class _TokenLLM:
        model_name = "gemini-test"

        def bind_tools(self, tools: Any) -> _TokenLLM:
            return self

        def invoke(self, messages: Any) -> AIMessage:
            nonlocal invocations
            invocations += 1
            return AIMessage(
                content="No hay datos cargados para esa consulta.",
                usage_metadata={"input_tokens": 50, "output_tokens": 20, "total_tokens": 70},
            )

    res = run_copilot_chat(
        messages=[{"role": "user", "content": "Hola"}],
        simulator=_StubSimulator(),  # type: ignore[arg-type]
        slate_service=MagicMock(),
        injury_service=MagicMock(),
        odds_service=MagicMock(),
        parlay_service=MagicMock(),
        settings=cfg,
        llm=_TokenLLM(),
    )
    assert invocations <= 2
    assert res["usage"]["input_tokens"] == 50
    assert res["usage"]["output_tokens"] == 20
    assert res["usage"]["total_tokens"] == 70
    snap = get_usage_telemetry().snapshot()
    assert snap["llm"]["total_tokens"] == 70


# ---------------------------------------------------------------------------
# 29–30. Rebuildable Cache Writes Do Not Trigger HF Remote Sync or Weaken CAS
# ---------------------------------------------------------------------------


def test_rebuildable_cache_writes_do_not_trigger_hf_sync_or_weaken_cas(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        hf_dataset_repo="user/fake-repo",
        hf_token="hf_fake_token_123456",
        storage_write_enabled=True,
        storage_require_remote_durability=True,
        storage_allow_empty_bootstrap=True,
        app_env="test",
        auth_bypass_local=True,
        rate_limit_enabled=False,
    )
    mock_backend = MagicMock()
    mock_backend.get_repo_state.return_value = MagicMock(commit_sha="sha_init", has_db=False, has_manifest=False)

    odds_svc = OddsService(db_path, api_key="fake-key")
    slate_svc = SlateService(db_path)
    inj_svc = InjuryService()

    app = create_app(
        settings=cfg,
        simulator=_StubSimulator(),  # type: ignore[arg-type]
        slate_service=slate_svc,
        injury_service=inj_svc,
        odds_service=odds_svc,
        storage_backend=mock_backend,
    )
    client = TestClient(app)

    # Writing rebuildable cache (game_odds / prop_lines) directly must NOT invoke remote commit_snapshot
    with patch.object(
        odds_svc,
        "_fetch_espn_game_odds",
        return_value=[(today, "LAL@DEN", "DEN", "LAL", "ESPN BET", -4.5, 4.5, 228.5, datetime.now(UTC).replace(tzinfo=None))],
    ):
        written = odds_svc.fetch_and_cache_game_odds(today, force_refresh=True)
    assert written == 1
    mock_backend.commit_snapshot.assert_not_called()

    # Storage status remains CLEAN (no spurious dirty generation from rebuildable cache)
    st = client.get("/api/v1/storage/status").json()
    assert st["has_pending_critical_writes"] is False


# ---------------------------------------------------------------------------
# CACHE-01: Sanitization of The Odds API errors (HTTP & Timeout)
# ---------------------------------------------------------------------------


def test_cache_01_odds_api_http_and_timeout_errors_sanitize_secret_everywhere(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    get_usage_telemetry().reset()
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    marker = "ODDS_MARKER_SECRET_77441"
    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        app_env="production",
        auth_password="super-secret-password",
        auth_token_secret="a" * 40,
        cron_api_token="cron-secret-token-123456",
        the_odds_api_key=marker,
        rate_limit_enabled=False,
    )
    odds_svc = OddsService(db_path, api_key=marker)
    slate_svc = MagicMock()
    slate_svc.get_today_slate.return_value = {"game_date": today.isoformat(), "games": []}
    inj_svc = MagicMock()
    inj_svc.get_injuries.return_value = {"by_name": {}, "by_team": {}, "fallback": False}

    app = create_app(
        settings=cfg,
        simulator=_StubSimulator(),  # type: ignore[arg-type]
        slate_service=slate_svc,
        injury_service=inj_svc,
        odds_service=odds_svc,
    )
    client = TestClient(app)
    token = client.post("/api/v1/auth/login", json={"password": "super-secret-password"}).json()["access_token"]
    headers = {"Authorization": f"Bearer {token}"}

    # 1. HTTP error carrying ?apiKey=<marker> in exception text
    http_resp = MagicMock()
    http_resp.status_code = 500
    http_resp.headers = {}
    http_resp.raise_for_status.side_effect = requests.HTTPError(
        f"500 Server Error for url: https://api.the-odds-api.com/v4/sports/basketball_nba/events?apiKey={marker}",
        response=http_resp,
    )

    caplog.clear()
    with caplog.at_level("WARNING"), patch("requests.get", return_value=http_resp):
        snap_resp = client.post("/api/v1/props/snapshot?force_refresh=true", headers=headers)
    assert snap_resp.status_code == 500
    assert marker not in snap_resp.text
    assert marker not in caplog.text
    usage_http = client.get("/api/v1/usage/status", headers=headers).json()
    assert marker not in str(usage_http)
    assert "[REDACTED]" in (usage_http["providers"]["the_odds_api"]["last_error"] or "")

    # 2. Timeout error carrying ?apiKey=<marker> in exception text
    caplog.clear()
    timeout_exc = requests.Timeout(
        f"Read timed out for https://api.the-odds-api.com/v4/sports/basketball_nba/events/ev1/odds?apiKey={marker}&regions=us"
    )
    with (
        caplog.at_level("WARNING"),
        patch("requests.get", side_effect=timeout_exc),
        pytest.raises(requests.Timeout) as exc_info,
    ):
        odds_svc._fetch_event_props("ev1", markets=SAVER_MARKETS)
    assert marker not in str(exc_info.value)
    assert "[REDACTED]" in str(exc_info.value)
    assert marker not in caplog.text
    usage_to = client.get("/api/v1/usage/status", headers=headers).json()
    assert marker not in str(usage_to)


# ---------------------------------------------------------------------------
# CACHE-02: Partial payloads per selection/market, thresholds, timestamps & saver->full
# ---------------------------------------------------------------------------


def test_cache_02_partial_selection_thresholds_timestamps_and_saver_to_full(tmp_path: Path) -> None:
    from nba_stats.api.odds import FULL_MARKETS

    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    odds_svc = OddsService(db_path, api_key="fake-key", lines_ttl_today_seconds=3600)
    t1 = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=10)

    # Seed valid complete row at threshold 26.5 with observation time t1
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT INTO prop_lines VALUES (
                ?, 'ev_1', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
                'Nikola Jokic', 'nikola jokic', 'pts', 26.5, 1.90, 1.92, ?
            )
            """,
            [today, t1],
        )

    events = [
        {
            "id": "ev_1",
            "home_team": "Denver Nuggets",
            "away_team": "Los Angeles Lakers",
            "commence_time": f"{today.isoformat()}T23:00:00Z",
        }
    ]

    # Case A: Same key, same threshold (26.5), missing UNDER side -> preserves under=1.92 AND conserves fetched_at=t1
    payload_missing_under = {
        "bookmakers": [
            {
                "key": "fanduel",
                "markets": [
                    {
                        "key": "player_points",
                        "outcomes": [
                            {"description": "Nikola Jokic", "name": "Over", "point": 26.5, "price": 1.85},
                        ],
                    }
                ],
            }
        ]
    }
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", return_value=payload_missing_under),
    ):
        odds_svc.fetch_and_cache_lines(today, markets=("player_points",), force_refresh=True)

    with duckdb.connect(str(db_path)) as con:
        row_a = con.execute(
            "SELECT line, over_odds, under_odds, fetched_at FROM prop_lines WHERE game_date=? AND stat='pts'",
            [today],
        ).fetchone()
    assert row_a is not None
    assert float(row_a[0]) == 26.5
    assert float(row_a[1]) == 1.85
    assert float(row_a[2]) == 1.92  # Preserved!
    assert row_a[3] == t1  # Observation time conserved!
    assert odds_svc.get_lines_freshness(today)["partial"] is True

    # Case B: Different threshold (27.5) with missing UNDER -> NEVER mixes 26.5 under onto 27.5, preserves complete 26.5 row!
    payload_diff_threshold_partial = {
        "bookmakers": [
            {
                "key": "fanduel",
                "markets": [
                    {
                        "key": "player_points",
                        "outcomes": [
                            {"description": "Nikola Jokic", "name": "Over", "point": 27.5, "price": 2.05},
                        ],
                    }
                ],
            }
        ]
    }
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", return_value=payload_diff_threshold_partial),
    ):
        odds_svc.fetch_and_cache_lines(today, markets=("player_points",), force_refresh=True)

    with duckdb.connect(str(db_path)) as con:
        row_b = con.execute(
            "SELECT line, over_odds, under_odds, fetched_at FROM prop_lines WHERE game_date=? AND stat='pts'",
            [today],
        ).fetchone()
    assert row_b is not None
    assert float(row_b[0]) == 26.5
    assert float(row_b[1]) == 1.85
    assert float(row_b[2]) == 1.92
    assert row_b[3] == t1

    # Case C: Mixed thresholds inside a single market payload (Over 27.5 + Under 28.5) -> NEVER paired together!
    # Also test complete update at 27.5 (both Over and Under at 27.5) -> replaces cleanly and advances fetched_at!
    payload_mixed_and_complete = {
        "bookmakers": [
            {
                "key": "fanduel",
                "markets": [
                    {
                        "key": "player_points",
                        "outcomes": [
                            {"description": "Nikola Jokic", "name": "Over", "point": 27.5, "price": 1.91},
                            {"description": "Nikola Jokic", "name": "Under", "point": 27.5, "price": 1.89},
                            {"description": "Nikola Jokic", "name": "Under", "point": 28.5, "price": 1.65},
                        ],
                    },
                    {
                        "key": "player_assists",
                        "outcomes": [
                            {"description": "Nikola Jokic", "name": "Over", "point": 8.5, "price": 1.95},
                            {"description": "Nikola Jokic", "name": "Under", "point": 9.5, "price": 1.55},
                        ],
                    },
                ],
            }
        ]
    }
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", return_value=payload_mixed_and_complete),
    ):
        odds_svc.fetch_and_cache_lines(today, markets=("player_points", "player_assists"), force_refresh=True)

    with duckdb.connect(str(db_path)) as con:
        pts_row = con.execute(
            "SELECT line, over_odds, under_odds, fetched_at FROM prop_lines WHERE game_date=? AND stat='pts'",
            [today],
        ).fetchone()
        ast_row = con.execute(
            "SELECT line, over_odds, under_odds FROM prop_lines WHERE game_date=? AND stat='ast'",
            [today],
        ).fetchone()
    assert pts_row is not None and float(pts_row[0]) == 27.5 and float(pts_row[1]) == 1.91 and float(pts_row[2]) == 1.89
    assert pts_row[3] > t1
    # For assists, Over 8.5 and Under 9.5 had different thresholds so they MUST NOT be combined into one row
    assert ast_row is not None and (ast_row[1] is None or ast_row[2] is None)

    # Case D: Incomplete 200 OK (bookmakers=[]) marks partial and keeps cached rows intact
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", return_value={"bookmakers": []}),
    ):
        cnt, used_cache = odds_svc.fetch_and_cache_lines(today, markets=("player_points",), force_refresh=True)
    assert cnt >= 2 and used_cache is True
    assert odds_svc.get_lines_freshness(today)["partial"] is True

    # Case E: Coverage & TTL per requested markets: saver -> full MUST fetch missing markets only!
    # Verify SAVER_MARKETS order and composition (PTS, AST, RA, PRA)
    assert SAVER_MARKETS == (
        "player_points",
        "player_assists",
        "player_rebounds_assists",
        "player_points_rebounds_assists",
    )
    # Seed fresh RA and PRA so all 4 SAVER_MARKETS (pts, ast, ra, pra) are fresh
    now_naive = datetime.now(UTC).replace(tzinfo=None)
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO prop_lines VALUES (
                ?, 'ev_1', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
                'Nikola Jokic', 'nikola jokic', 'ra', 21.5, 1.90, 1.90, ?
            )
            """,
            [today, now_naive],
        )
        con.execute(
            """
            INSERT OR REPLACE INTO prop_lines VALUES (
                ?, 'ev_1', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
                'Nikola Jokic', 'nikola jokic', 'pra', 47.5, 1.90, 1.90, ?
            )
            """,
            [today, now_naive],
        )

    requested_markets_seen: list[tuple[str, ...]] = []

    def _capture_markets(event_id: str, markets: tuple[str, ...] = SAVER_MARKETS) -> dict[str, Any]:
        requested_markets_seen.append(tuple(markets))
        return {
            "bookmakers": [
                {
                    "key": "fanduel",
                    "markets": [
                        {
                            "key": m,
                            "outcomes": [
                                {"description": "Nikola Jokic", "name": "Over", "point": 10.5, "price": 1.90},
                                {"description": "Nikola Jokic", "name": "Under", "point": 10.5, "price": 1.90},
                            ],
                        }
                        for m in markets
                    ],
                }
            ]
        }

    # Free event discovery checks the expected slate. All saver quotes are current.
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", side_effect=AssertionError("Saver quotes are fresh")),
    ):
        odds_svc._events_cache = None
        _c, hit = odds_svc.fetch_and_cache_lines(today, markets=SAVER_MARKETS, force_refresh=False)
    assert hit is True

    # Upgrading to FULL_MARKETS (force_refresh=False) -> MUST miss and fetch ONLY the 6 missing markets!
    with (
        patch.object(odds_svc, "_fetch_events", return_value=events),
        patch.object(odds_svc, "_fetch_event_props", side_effect=_capture_markets),
    ):
        _c2, hit2 = odds_svc.fetch_and_cache_lines(today, markets=FULL_MARKETS, force_refresh=False)
    assert hit2 is False
    assert len(requested_markets_seen) == 1
    assert set(requested_markets_seen[0]) == set(FULL_MARKETS) - set(SAVER_MARKETS)


# ---------------------------------------------------------------------------
# CACHE-03: Budget reservation reconciliation on missing headers/timeouts & concurrency
# ---------------------------------------------------------------------------


def test_cache_03_budget_reconciliation_28_min25_cost3_and_concurrency() -> None:
    budget = OddsCreditBudget(min_remaining=25, hard_stop_enabled=True)
    budget.update_from_headers({"x-requests-remaining": "28", "x-requests-used": "472"})

    # Call 1 (cost 3): 28 - 3 = 25 >= 25 -> allowed
    ok1, _ = budget.try_reserve(3, operation="ev1")
    assert ok1 is True

    # Call 1 finishes WITHOUT headers (uncertain spend) -> unreconciled_spend becomes 3, effective=25
    rec = budget.reconcile_reservation(3, headers={}, consumed_uncertain=True, operation="ev1")
    assert rec["unreconciled_spend"] == 3
    assert rec["effective_remaining"] == 25

    # Call 2 (cost 3): effective=25, 25 - 3 = 22 < 25 -> REJECTED conservatively!
    ok2, reason2 = budget.try_reserve(3, operation="ev2")
    assert ok2 is False and reason2 is not None
    assert budget.status_label() == "exhausted"

    # Later reconciliation: provider reports actual remaining=28 (Call 1 was not charged) -> clears unreconciled_spend
    budget.update_from_headers({"x-requests-remaining": "28"}, operation="list_events")
    assert budget.snapshot()["unreconciled_spend"] == 0
    assert budget.snapshot()["effective_remaining"] == 28

    # Concurrency test: 8 threads simultaneously attempt cost-3 reservation with balance=28, min=25 -> EXACTLY 1 allowed!
    barrier = threading.Barrier(8)
    results: list[bool] = []
    res_lock = threading.Lock()

    def _worker(idx: int) -> None:
        barrier.wait()
        ok, _ = budget.try_reserve(3, operation=f"conc_{idx}")
        with res_lock:
            results.append(ok)

    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(_worker, i) for i in range(8)]
        for f in futs:
            f.result()

    assert results.count(True) == 1
    assert results.count(False) == 7

    # Reconciling with provider header x-requests-remaining=25 keeps blocking further cost-3 calls
    budget.reconcile_reservation(3, headers={"x-requests-remaining": "25"}, operation="conc_winner")
    ok3, _ = budget.try_reserve(3, operation="after_reconcile")
    assert ok3 is False


def test_coverage_refreshes_only_expired_event_markets_and_backs_off_missing_offer(
    tmp_path: Path,
) -> None:
    db_path = _init_temp_db(tmp_path)
    svc = OddsService(db_path, api_key="fake-key")
    today = nba_today()
    now = datetime.now(UTC).replace(tzinfo=None)
    expired = now - timedelta(hours=2)
    markets = ("player_points", "player_assists")
    with duckdb.connect(str(db_path)) as con:
        con.executemany(
            "INSERT INTO prop_lines VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [
                (today, event, "Denver Nuggets", "Los Angeles Lakers", "fanduel",
                 name, name.lower(), stat, 10.5, 1.91, 1.91, ts)
                for event, name, ts in (("fresh", "Player A", now), ("expired", "Player B", expired))
                for stat in ("pts", "ast")
            ],
        )
    events = [
        {"id": event, "commence_time": f"{today}T23:00:00Z"}
        for event in ("fresh", "expired")
    ]
    only_points = {"bookmakers": [{"key": "fanduel", "markets": [{
        "key": "player_points",
        "outcomes": [
            {"description": "Player B", "name": side, "point": 10.5, "price": 1.92}
            for side in ("Over", "Under")
        ],
    }]}]}
    with (
        patch.object(svc, "_fetch_events", return_value=events) as event_fetch,
        patch.object(svc, "_fetch_event_props", side_effect=[only_points, {"bookmakers": []}]) as paid_fetch,
    ):
        svc.fetch_and_cache_lines(today, markets=markets)
        assert paid_fetch.call_args_list == [call("expired", markets=markets)]
        assert svc.get_lines_freshness(today)["freshness"] == "partial"
        assert svc._last_lines_meta[today]["missing_event_markets"] == [("expired", "player_assists")]
        expires = svc._no_offer_until[today, "expired", "player_assists"]
        assert time.monotonic() < expires <= time.monotonic() + ODDS_NO_OFFER_RETRY_SECONDS

        svc.fetch_and_cache_lines(today, markets=markets)
        assert paid_fetch.call_count == 1
        assert event_fetch.call_count == 1

        svc._no_offer_until[today, "expired", "player_assists"] = 0.0
        svc.fetch_and_cache_lines(today, markets=markets)
        assert paid_fetch.call_args_list[-1] == call("expired", markets=("player_assists",))

    with duckdb.connect(str(db_path)) as con:
        row = con.execute(
            "SELECT under_odds, fetched_at FROM prop_lines WHERE event_id = 'expired' AND stat = 'ast'"
        ).fetchone()
    assert row == (1.91, expired)


def test_budget_ignores_out_of_order_balance_and_preserves_later_uncertain_spend() -> None:
    budget = OddsCreditBudget(min_remaining=25)
    current = {"Date": "Mon, 30 Nov 2026 23:59:57 GMT", "x-requests-remaining": "31", "x-requests-used": "469"}
    budget.update_from_headers(current)
    older_poll = budget.begin_request()
    newer_poll = budget.begin_request()
    assert budget.try_reserve(3, operation="timeout")[0]
    paid = budget.begin_request()
    budget.reconcile_reservation(3, request=paid)
    budget.update_from_headers(
        {**current, "x-requests-remaining": "28", "x-requests-used": "472"},
        request=newer_poll,
    )
    budget.update_from_headers(current, request=older_poll)
    assert budget.snapshot()["requests_remaining"] == 28
    assert budget.snapshot()["unreconciled_spend"] == 3
    assert not budget.try_reserve(3, operation="blocked")[0]

    # A later dispatch may still return an earlier provider observation.
    budget.update_from_headers({**current, "Date": "Mon, 30 Nov 2026 23:59:56 GMT"})
    assert budget.snapshot()["effective_remaining"] == 25
    budget.update_from_headers(
        {**current, "Date": "Mon, 30 Nov 2026 23:59:59 GMT",
         "x-requests-remaining": "28", "x-requests-used": "472"},
    )
    assert budget.snapshot()["unreconciled_spend"] == 0

    previous_cycle = budget.begin_request()
    budget.update_from_headers(
        {"Date": "Tue, 01 Dec 2026 00:00:01 GMT", "x-requests-remaining": "499", "x-requests-used": "1"},
    )
    budget.update_from_headers(current, request=previous_cycle)
    assert budget.snapshot()["effective_remaining"] == 499
    assert budget.snapshot()["requests_used"] == 1


# ---------------------------------------------------------------------------
# CACHE-04: Late-night scheduler publish matrix (4 combinations of ingest x grade)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("games_ingested", "picks_graded", "expect_publish", "expect_critical"),
    [
        (0, 0, False, False),
        (2, 0, True, False),
        (0, 3, True, True),
        (2, 3, True, True),
    ],
)
def test_cache_04_late_night_scheduler_publish_matrix(
    games_ingested: int,
    picks_graded: int,
    expect_publish: bool,
    expect_critical: bool,
) -> None:
    from nba_stats.api.app import run_late_night_sync_and_publish

    odds_mock = MagicMock()
    odds_mock.grade_pending_picks.return_value = {"graded": picks_graded}
    parlay_mock = MagicMock()
    parlay_mock.grade_pending_parlays.return_value = {"graded": 0, "legs_graded": 0}
    hf_mock = MagicMock(enabled=True)
    hf_mock.manager.has_pending_changes = False
    hf_mock.push_db.return_value = True

    out = run_late_night_sync_and_publish(
        run_sync=lambda: {"games_ingested": games_ingested},
        odds_service=odds_mock,
        parlay_service=parlay_mock,
        hf_sync=hf_mock,
        today=nba_today(),
    )
    assert out["published"] is expect_publish
    assert out["publication_attempted"] is expect_publish
    assert out["has_critical"] is expect_critical
    if expect_publish:
        expected = []
        if games_ingested:
            expected.append(call("auto_scheduler_late_night_ingest", critical=False))
        if picks_graded:
            expected.append(call("auto_scheduler_late_night_picks", critical=True))
        assert hf_mock.mark_dirty.call_args_list == expected
        hf_mock.push_db.assert_called_once()
    else:
        hf_mock.mark_dirty.assert_not_called()
        hf_mock.push_db.assert_not_called()


def test_late_night_retries_pending_publication_and_preserves_ingest_on_grading_error() -> None:
    from nba_stats.api.app import run_late_night_sync_and_publish

    hf = MagicMock(enabled=True)
    hf.manager.has_pending_changes = False
    hf.push_db.return_value = False
    odds = MagicMock()
    parr = MagicMock()
    odds.grade_pending_picks.return_value = {"graded": 0}
    parr.grade_pending_parlays.return_value = {"graded": 0, "legs_graded": 0}
    args = {"odds_service": odds, "parlay_service": parr, "hf_sync": hf, "today": nba_today()}

    result = run_late_night_sync_and_publish(run_sync=lambda: {"games_ingested": 1}, **args)
    assert result["publication_attempted"] is True
    assert result["published"] is False

    hf.manager.has_pending_changes = True
    hf.push_db.return_value = True
    retry = run_late_night_sync_and_publish(run_sync=lambda: {"games_ingested": 0}, **args)
    assert retry["published"] is True

    hf.enabled = False
    local = run_late_night_sync_and_publish(run_sync=lambda: {"games_ingested": 1}, **args)
    assert local["publication_attempted"] is False
    assert local["published"] is False

    hf.reset_mock()
    hf.enabled = True
    hf.push_db.return_value = False
    odds.grade_pending_picks.side_effect = RuntimeError("grading failed")
    with pytest.raises(RuntimeError, match="grading failed"):
        run_late_night_sync_and_publish(run_sync=lambda: {"games_ingested": 1}, **args)
    hf.mark_dirty.assert_called_once_with("auto_scheduler_late_night_ingest", critical=False)
    hf.push_db.assert_called_once()


# ---------------------------------------------------------------------------
# Review regressions: live age on board cache hit, /ask global deadline, field-by-field equivalence
# ---------------------------------------------------------------------------


def test_board_cache_hit_returns_live_age_seconds(tmp_path: Path) -> None:
    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    odds_svc = OddsService(db_path, api_key="fake-key")
    sim = _StubSimulator()

    with duckdb.connect(str(db_path)) as con:
        con.execute(
            "INSERT INTO prop_lines VALUES (?, 'ev_1', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel', 'Nikola Jokic', 'nikola jokic', 'pts', 22.5, 1.91, 1.91, ?)",
            [today, datetime.now(UTC).replace(tzinfo=None) - timedelta(seconds=120)],
        )

    slate_svc = MagicMock()
    slate_svc.get_today_slate.return_value = {
        "game_date": today.isoformat(),
        "games": [
            {
                "game_id": "0022509999",
                "away_team_id": 1610612747,
                "away_abbr": "LAL",
                "home_team_id": 1610612743,
                "home_abbr": "DEN",
                "game_status": "7:00 PM EDT",
                "away_b2b": False,
                "home_b2b": False,
            }
        ],
        "fallback": False,
        "cached": True,
        "age_seconds": 15.0,
    }
    slate_svc.get_cached_espn_game_odds.return_value = []
    inj_svc = MagicMock()
    inj_svc.get_injuries.return_value = {
        "updated_at": "2026-03-15T18:00:00Z",
        "by_name": {},
        "by_team": {},
        "total_out": 0,
        "total_dtd": 0,
        "fallback": False,
        "fingerprint": "fp0",
        "age_seconds": 42.5,
        "stale": False,
    }

    b1 = odds_svc.build_prop_board(sim, slate_svc, inj_svc, game_date_str=today.isoformat())
    assert b1["meta"]["cache_hit"] is False
    # Age the in-memory board cache entry by 12.5 seconds and bump live injury age
    with odds_svc._board_cache_lock:
        for k in list(odds_svc._board_cache.keys()):
            ts, payload = odds_svc._board_cache[k]
            odds_svc._board_cache[k] = (ts - 12.5, payload)
    inj_svc.get_injuries.return_value = {**inj_svc.get_injuries.return_value, "age_seconds": 55.0}

    b2 = odds_svc.build_prop_board(sim, slate_svc, inj_svc, game_date_str=today.isoformat())
    assert b2["meta"]["cache_hit"] is True
    assert b2["meta"]["board_cache_age_seconds"] >= 12.0
    assert b2["meta"]["injuries_age_seconds"] == 55.0
    assert b2["meta"]["lines_age_seconds"] >= 119.0


def test_ask_graph_enforces_global_deadline_across_parse_and_explain(tmp_path: Path) -> None:
    from nba_stats.agent.graph import build_prediction_graph, run_agent_query

    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        agent_global_deadline_seconds=0.5,
        chat_llm_timeout_seconds=10.0,
    )

    # 1. Slow parser exceeds global deadline -> clean clarification message, no hang
    class _SlowParser:
        model_name = "gemini-test"

        def with_structured_output(self, schema: Any) -> _SlowParser:
            return self

        def invoke(self, msgs: Any) -> ScenarioRequest:
            time.sleep(0.8)
            return ScenarioRequest(player_name="Nikola Jokic")

    g1 = build_prediction_graph(
        simulator=_StubSimulator(),  # type: ignore[arg-type]
        parser_llm=_SlowParser(),
        analyst_llm=MagicMock(),
        settings=cfg,
    )
    r1 = run_agent_query("Proyección de Jokic", settings=cfg, graph=g1)
    assert r1.get("deadline_exceeded") is True
    assert "tiempo límite" in str(r1.get("final_response", "")).lower()

    # 2. Fast parser + slow analyst exceeding deadline -> falls back immediately without retry!
    analyst_calls = 0

    class _FastParser:
        model_name = "gemini-test"

        def with_structured_output(self, schema: Any) -> _FastParser:
            return self

        def invoke(self, msgs: Any) -> ScenarioRequest:
            return ScenarioRequest(player_name="Nikola Jokic", opponent_team="LAL")

    class _SlowAnalyst:
        model_name = "gemini-test"

        def invoke(self, msgs: Any) -> AIMessage:
            nonlocal analyst_calls
            analyst_calls += 1
            time.sleep(0.8)
            return AIMessage(content="late")

    sim_mock = MagicMock()
    proj = StatProjection(min=35, pts=28, reb=11, ast=9, stl=1, blk=1, tov=2, pf=2, fga=18, ftm=5, pra=48, pr=39, pa=37)
    sim_mock.simulate.return_value = SimulationResult(
        player_id=203999,
        player_name="Nikola Jokic",
        team_id=1610612743,
        team_abbreviation="DEN",
        opponent_abbreviation="LAL",
        is_home=True,
        is_back_to_back=False,
        rest_days=1,
        base_projection=proj,
        scenario_projection=proj,
        deltas=proj,
    )

    g2 = build_prediction_graph(
        simulator=sim_mock,
        parser_llm=_FastParser(),
        analyst_llm=_SlowAnalyst(),
        settings=cfg,
    )
    r2 = run_agent_query("Proyección de Jokic vs LAL", settings=cfg, graph=g2)
    assert analyst_calls == 1  # No retry after deadline exceeded!
    assert r2.get("deadline_exceeded") is True
    assert "Nikola Jokic" in str(r2.get("final_response", ""))


def test_field_by_field_equivalence_board_and_snapshot_fast_vs_full(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Compare board/capture plumbing with stub projections. Model parity is tested separately."""
    db_fast = _init_temp_db(tmp_path / "fast") if (tmp_path / "fast").mkdir() is None else tmp_path / "fast" / "db"
    db_full = _init_temp_db(tmp_path / "full") if (tmp_path / "full").mkdir() is None else tmp_path / "full" / "db"
    fixed_now = datetime(2026, 12, 3, 21, tzinfo=UTC)
    today = nba_today(fixed_now)
    now_ts = fixed_now.replace(tzinfo=None)
    future_tipoff = (fixed_now + timedelta(hours=3)).isoformat()
    monkeypatch.setattr("nba_stats.api.odds.utc_now", lambda: fixed_now)
    monkeypatch.setattr("nba_stats.api.odds.utc_now_naive", lambda: now_ts)
    monkeypatch.setattr("nba_stats.api.odds.nba_today", lambda: today)

    for dbp in (db_fast, db_full):
        with duckdb.connect(str(dbp)) as con:
            con.executemany(
                "INSERT INTO prop_lines VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                [
                    (today, "ev_1", "Denver Nuggets", "Los Angeles Lakers", "fanduel", "Nikola Jokic", "nikola jokic", "pts", 22.5, 1.91, 1.91, now_ts),
                    (today, "ev_1", "Denver Nuggets", "Los Angeles Lakers", "fanduel", "Nikola Jokic", "nikola jokic", "ast", 12.5, 1.88, 1.94, now_ts),
                    (today, "ev_1", "Denver Nuggets", "Los Angeles Lakers", "fanduel", "Nikola Jokic", "nikola jokic", "ra", 21.5, 1.90, 1.90, now_ts),
                    (today, "ev_1", "Denver Nuggets", "Los Angeles Lakers", "fanduel", "Nikola Jokic", "nikola jokic", "pra", 41.5, 1.90, 1.90, now_ts),
                ],
            )

    slate_payload = {
        "game_date": today.isoformat(),
        "games": [
            {
                "game_id": "0022509999",
                "away_team_id": 1610612747,
                "away_abbr": "LAL",
                "home_team_id": 1610612743,
                "home_abbr": "DEN",
                "game_status": "7:00 PM EDT",
                "commence_time_utc": future_tipoff,
                "game_state": "pre",
                "away_b2b": False,
                "home_b2b": False,
            }
        ],
        "fallback": False,
        "cached": True,
    }
    slate_svc = MagicMock()
    slate_svc.get_today_slate.return_value = slate_payload
    slate_svc.get_cached_espn_game_odds.return_value = [
        (today, "LAL@DEN", "DEN", "LAL", "ESPN BET", -4.5, 4.5, 228.5, now_ts)
    ]
    inj_svc = MagicMock()
    inj_svc.get_injuries.return_value = {
        "updated_at": now_ts.isoformat(),
        "by_name": {},
        "by_team": {},
        "total_out": 0,
        "total_dtd": 0,
        "fallback": False,
        "fingerprint": "fp_eq",
    }

    class _FullOnlyStub(_StubSimulator):
        # Signature WITHOUT include_shap/include_base to exercise legacy full path
        def simulate_team(  # type: ignore[override]
            self,
            team_id: int,
            opponent_team_id: int | None = None,
            out_player_ids: list[int] | None = None,
            opponent_out_player_ids: list[int] | None = None,
            is_back_to_back: bool = False,
            is_home: bool = True,
            limit: int = 10,
        ) -> dict[str, Any]:
            return super().simulate_team(
                team_id=team_id,
                opponent_team_id=opponent_team_id,
                out_player_ids=out_player_ids,
                opponent_out_player_ids=opponent_out_player_ids,
                is_back_to_back=is_back_to_back,
                is_home=is_home,
                limit=limit,
                include_shap=True,
                include_base=True,
            )

    svc_fast = OddsService(db_fast, api_key="fake-key")
    svc_full = OddsService(db_full, api_key="fake-key")
    sim_fast = _StubSimulator()
    sim_full = _FullOnlyStub()

    # Exercise capture and the same legacy projection with history recording suppressed.
    events = [{"id": "ev_1", "commence_time": future_tipoff}]
    quotes = {"bookmakers": [
        {"key": "fanduel", "markets": [{
            "key": "player_points",
            "outcomes": [
                {"description": "Nikola Jokic", "name": side, "point": 22.5, "price": price}
                for side, price in (("Over", 1.93), ("Under", 1.86))
            ],
        }]},
        {"key": "draftkings", "markets": [{
            "key": "player_points",
            "outcomes": [{"description": "Nikola Jokic", "name": "Under", "point": 23.5, "price": 1.97}],
        }]},
    ]}
    for service, record_history in ((svc_fast, True), (svc_full, False)):
        with (
            patch.object(service, "_fetch_events", return_value=events),
            patch.object(service, "_fetch_event_props", return_value=quotes) as request,
        ):
            if record_history:
                service.fetch_and_cache_lines(today, ("player_points",), force_refresh=True)
            else:
                with patch("nba_stats.api.odds.append_observations", return_value=set()):
                    service.fetch_and_cache_lines(today, ("player_points",), force_refresh=True)
            request.assert_called_once_with("ev_1", markets=("player_points",))
        with duckdb.connect(str(service.duckdb_path)) as con:
            assert con.execute("SELECT count(*) FROM odds_observations").fetchone() == (
                3 if record_history else 0,
            )

    # Compare Props Board field by field (excluding volatile age_seconds in meta)
    board_fast = svc_fast.build_prop_board(sim_fast, slate_svc, inj_svc, game_date_str=today.isoformat())
    board_full = svc_full.build_prop_board(sim_full, slate_svc, inj_svc, game_date_str=today.isoformat())
    assert board_fast["game_date"] == board_full["game_date"]
    assert board_fast["games"] == board_full["games"]
    assert board_fast["total_props"] == board_full["total_props"] == 4
    assert board_fast["items"] == board_full["items"]

    # Compare Snapshot + tracked_picks rows field by field
    with (
        patch.object(OddsService, "_fetch_events", return_value=events),
        patch.object(OddsService, "_fetch_event_props", side_effect=AssertionError("Quotes are fresh")),
    ):
        snap_fast = svc_fast.snapshot_and_track_picks(
            sim_fast, slate_svc, inj_svc, game_date_str=today.isoformat(), now_utc=fixed_now
        )
        snap_full = svc_full.snapshot_and_track_picks(
            sim_full, slate_svc, inj_svc, game_date_str=today.isoformat(), now_utc=fixed_now
        )
    assert snap_fast == snap_full

    with duckdb.connect(str(db_fast)) as c1, duckdb.connect(str(db_full)) as c2:
        rows_fast = c1.execute("SELECT * FROM tracked_picks ORDER BY pick_id").fetchall()
        rows_full = c2.execute("SELECT * FROM tracked_picks ORDER BY pick_id").fetchall()
    assert len(rows_fast) > 0
    assert rows_fast == rows_full


def test_slate_and_simulator_reads_do_not_collide_with_open_rw_connection(tmp_path: Path) -> None:
    """SlateService and WhatIfSimulator reads succeed while an RW DuckDB connection is open."""
    from nba_stats.simulator.what_if import WhatIfSimulator

    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    yesterday = today - timedelta(days=1)
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO games (
                game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ["0022509999", "2025-26", "Regular Season", yesterday, 1610612743, 1610612747, 118.0, 110.0],
        )
        con.execute(
            """
            INSERT OR REPLACE INTO team_game_logs (
                game_id, team_id, season, season_type, game_date, matchup, is_home, opp_team_id, wl, min, pts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ["0022509999", 1610612743, "2025-26", "Regular Season", yesterday, "DEN vs. LAL", True, 1610612747, "W", 240.0, 118.0],
        )

    slate_svc = SlateService(duckdb_path=db_path)
    sim = WhatIfSimulator.__new__(WhatIfSimulator)
    sim.duckdb_path = db_path

    # Hold an RW connection open in the same process (mirrors /api/v1/sync + startup warmup overlap).
    with duckdb.connect(str(db_path)):
        team_map = slate_svc._team_id_to_abbr()
        assert team_map[1610612743] == "DEN"
        games = slate_svc._fetch_duckdb_games_for_date(yesterday)
        assert len(games) == 1
        assert games[0]["game_id"] == "0022509999"
        played_yday = slate_svc._teams_played_yesterday(today)
        assert played_yday == {1610612743}
        fp = sim._read_warehouse_fingerprint()
        assert isinstance(fp, str) and len(fp) > 0


def test_concurrent_warmup_reads_and_sync_writes_no_duckdb_config_mismatch(tmp_path: Path) -> None:
    """Concurrent SlateService/simulator reads and sync/injury writes never raise mixed RO/RW DuckDB errors."""
    from nba_stats.simulator.what_if import WhatIfSimulator

    db_path = _init_temp_db(tmp_path)
    today = nba_today()
    yesterday = today - timedelta(days=1)
    with duckdb.connect(str(db_path)) as con:
        con.execute(
            """
            INSERT OR REPLACE INTO games (
                game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ["0022508888", "2025-26", "Regular Season", yesterday, 1610612743, 1610612747, 112.0, 105.0],
        )
        con.execute(
            """
            INSERT OR REPLACE INTO team_game_logs (
                game_id, team_id, season, season_type, game_date, matchup, is_home, opp_team_id, wl, min, pts
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            ["0022508888", 1610612743, "2025-26", "Regular Season", yesterday, "DEN vs. LAL", True, 1610612747, "W", 240.0, 112.0],
        )

    slate_svc = SlateService(duckdb_path=db_path)
    sim = WhatIfSimulator.__new__(WhatIfSimulator)
    sim.duckdb_path = db_path
    inj_svc = InjuryService(duckdb_path=db_path)
    odds_svc = OddsService(duckdb_path=db_path, api_key="")

    espn_payload = {
        "injuries": [
            {
                "displayName": "Denver Nuggets",
                "injuries": [
                    {
                        "status": "Out",
                        "shortComment": "Ankle",
                        "athlete": {
                            "id": "101",
                            "displayName": "Jamal Murray",
                            "position": {"abbreviation": "G"},
                        },
                    }
                ],
            }
        ]
    }
    start_barrier = threading.Barrier(2)

    def _reader_loop() -> list[set[int]]:
        start_barrier.wait(timeout=5.0)
        b2b_sets: list[set[int]] = []
        for _ in range(20):
            with slate_svc._lock:
                slate_svc._team_map_cache = None
            assert slate_svc._team_id_to_abbr()[1610612743] == "DEN"
            assert len(slate_svc._fetch_duckdb_games_for_date(yesterday)) == 1
            b2b_sets.append(slate_svc._teams_played_yesterday(today))
            assert sim._read_warehouse_fingerprint() is not None
        return b2b_sets

    def _writer_loop() -> None:
        start_barrier.wait(timeout=5.0)
        for _ in range(20):
            with patch.object(inj_svc, "_fetch_raw_json", return_value=espn_payload):
                inj_res = inj_svc.get_injuries(force_refresh=True)
            assert inj_res.get("history_provenance", {}).get("persisted") is True
            odds_svc.grade_pending_picks(actor_role="scheduler")
            with duckdb.connect(str(db_path)) as rw_con:
                assert rw_con.execute("SELECT 1").fetchone() == (1,)

    with ThreadPoolExecutor(max_workers=2) as pool:
        f_read = pool.submit(_reader_loop)
        f_write = pool.submit(_writer_loop)
        b2b_results = f_read.result(timeout=30.0)
        f_write.result(timeout=30.0)

    assert all(b2b == {1610612743} for b2b in b2b_results)
    with duckdb.connect(str(db_path)) as con:
        captures = con.execute("SELECT COUNT(*) FROM injury_captures").fetchone()[0]
    assert int(captures) == 20
