"""Comprehensive Paper Trading integrity tests (Phase 0.2).

Covers:
- Historical pick immutability (ON CONFLICT DO NOTHING, no overwrite on re-snapshot/force_refresh)
- Odds source provenance (BOOKMAKER vs ESTIMATED_FALLBACK vs UNKNOWN)
- Automatic vs manual grading policy, force_regrade preservation, CRON 403 on override_manual, audit log
- Unified settlement rules (OVER, UNDER, PUSH, VOID, DNP vs 0 stat, pending/missing boxscore)
- NBA timezone handling via zoneinfo (UTC midnight, EST, EDT, DST transitions, after-midnight games, B2B)
- ESPN game_id healing & traceability
- Exact Hit Rates for OVER/UNDER/PUSH (no 100 - over_pct bug)
- Unified ROI, Yield, and net units for singles and parlays (with real stake_units)
- Parlay integrity: game_id persistence, PUSH/VOID effective_odds preserving combined_odds,
  lost parlays continuing to grade remaining pending legs
- DuckDB schema migrations: legacy schema compatibility, idempotency (run twice), historical preservation
- Security & API contract compatibility
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import duckdb
import pytest

from nba_stats.api.odds import OddsService
from nba_stats.api.paper_trading import (
    GRADING_METHOD_AUTO,
    GRADING_METHOD_MANUAL,
    GRADING_METHOD_UNKNOWN,
    ODDS_SOURCE_BOOKMAKER,
    ODDS_SOURCE_ESTIMATED,
    ODDS_SOURCE_THEORETICAL,
    ODDS_SOURCE_UNKNOWN,
    compute_pick_profit,
    evaluate_pregame_eligibility,
    event_nba_date,
    nba_today,
    settle_pick_outcome,
    summarize_performance,
)
from nba_stats.api.parlay import ParlayService
from nba_stats.api.schemas import SaveParlayLegInput, SaveParlayRequest
from nba_stats.api.security import create_access_token, hash_password
from nba_stats.config import Settings
from nba_stats.data.migrations import run_migrations
from nba_stats.data.schema import init_schema

TEST_SECRET = "paper-trading-test-secret-key-32-chars-minimum!!"
TEST_CRON_TOKEN = "paper-trading-cron-token-24-chars-min!"
TEST_PASSWORD = "paper-trading-owner-pass!"


# ---------------------------------------------------------------------------
# Helpers & Synthetic Fixtures
# ---------------------------------------------------------------------------


class _FakeSlateService:
    def __init__(self, game_date: str, games: list[dict[str, Any]]) -> None:
        self._payload = {
            "game_date": game_date,
            "games": games,
            "fallback": False,
            "cached": False,
        }
        self._cache: dict[str, Any] = {}

    def get_today_slate(self, game_date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        return self._payload


class _FakeInjuryService:
    def get_injuries(self, force_refresh: bool = False) -> dict[str, Any]:
        return {"by_name": {}, "by_team": {}, "updated_at": None, "fallback": False}


class _FakeSimulator:
    def __init__(self, projected_pts: float = 30.0) -> None:
        self.projected_pts = projected_pts

    def get_team_roster(self, team_id: int, limit: int = 10) -> list[tuple[int, str, str, float]]:
        if team_id == 1:
            return [(101, "Nikola Jokic", "C", 36.0)]
        return [(202, "LeBron James", "F", 35.0)]

    def simulate_team(
        self,
        team_id: int,
        opponent_team_id: int,
        out_player_ids: list[int],
        opponent_out_player_ids: list[int] | None = None,
        is_back_to_back: bool = False,
        is_home: bool = True,
        limit: int = 10,
    ) -> dict[str, Any]:
        if team_id == 1:
            return {
                "team_id": 1,
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "is_back_to_back": is_back_to_back,
                "opponent_defense": None,
                "rows": [
                    {
                        "player_id": 101,
                        "player_name": "Nikola Jokic",
                        "pos_group": "C",
                        "is_out": False,
                        "scenario": SimpleNamespace(
                            min=36.0,
                            pts=self.projected_pts,
                            reb=12.0,
                            ast=10.0,
                            pra=self.projected_pts + 22.0,
                            pr=self.projected_pts + 12.0,
                            pa=self.projected_pts + 10.0,
                            ra=22.0,
                            tov=3.0,
                        ),
                    }
                ],
            }
        return {
            "team_id": 2,
            "team_abbreviation": "LAL",
            "opponent_abbreviation": "DEN",
            "is_back_to_back": is_back_to_back,
            "opponent_defense": None,
            "rows": [],
        }

    def clear_caches(self) -> None:
        pass


def _seed_prop_line(
    db_path: Path,
    *,
    game_date: date,
    player_name: str = "Nikola Jokic",
    player_name_norm: str = "nikola jokic",
    stat: str = "pts",
    line: float = 25.5,
    over_odds: float | None = 1.91,
    under_odds: float | None = 1.89,
    bookmaker: str = "fanduel",
) -> None:
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        con.execute(
            """
            INSERT OR REPLACE INTO prop_lines (
                game_date, event_id, home_team, away_team, bookmaker,
                player_name, player_name_norm, stat, line, over_odds, under_odds, fetched_at
            ) VALUES (?, 'ev1', 'Denver Nuggets', 'Los Angeles Lakers', ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
            """,
            [game_date, bookmaker, player_name, player_name_norm, stat, line, over_odds, under_odds],
        )


def _insert_boxscore(
    con: duckdb.DuckDBPyConnection,
    *,
    game_id: str,
    game_date: date,
    player_id: int,
    player_name: str,
    team_id: int,
    team_abbr: str,
    opp_team_id: int,
    minutes: float,
    pts: float,
    reb: float = 5.0,
    ast: float = 4.0,
) -> None:
    con.execute(
        """
        INSERT OR REPLACE INTO player_game_logs (
            game_id, game_date, season, season_type, player_id, player_name,
            team_id, team_abbreviation, opp_team_id, is_home, wl,
            min, pts, reb, ast, stl, blk, tov, pf, fga, fgm, fg3a, fg3m, fta, ftm, plus_minus
        ) VALUES (
            ?, ?, '2026-27', 'Regular Season', ?, ?,
            ?, ?, ?, true, 'W',
            ?, ?, ?, ?, 1.0, 0.0, 2.0, 2.0, 15.0, 8.0, 3.0, 1.0, 4.0, 3.0, 5.0
        )
        """,
        [game_id, game_date, player_id, player_name, team_id, team_abbr, opp_team_id, minutes, pts, reb, ast],
    )


def _insert_pick(
    con: duckdb.DuckDBPyConnection,
    *,
    pick_id: str,
    game_date: date,
    game_id: str | None,
    player_id: int = 101,
    player_name: str = "Nikola Jokic",
    team_abbr: str = "DEN",
    opp_abbr: str = "LAL",
    stat: str = "pts",
    bookmaker: str = "fanduel",
    line: float = 25.5,
    side: str = "OVER",
    odds_decimal: float = 1.91,
    projected_value: float = 30.0,
    edge: float = 4.5,
    status: str = "PENDING",
    actual_value: float | None = None,
    profit_units: float | None = None,
    grading_method: str | None = None,
    odds_source: str = ODDS_SOURCE_BOOKMAKER,
) -> None:
    con.execute(
        """
        INSERT INTO tracked_picks (
            pick_id, game_date, game_id, player_id, player_name,
            team_abbreviation, opponent_abbreviation, stat, bookmaker,
            line, side, odds_decimal, projected_value, edge,
            status, actual_value, profit_units, created_at, graded_at,
            grading_method, odds_source
        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP, NULL, ?, ?)
        """,
        [
            pick_id,
            game_date,
            game_id,
            player_id,
            player_name,
            team_abbr,
            opp_abbr,
            stat,
            bookmaker,
            line,
            side,
            odds_decimal,
            projected_value,
            edge,
            status,
            actual_value,
            profit_units,
            grading_method,
            odds_source,
        ],
    )


# ---------------------------------------------------------------------------
# 1–6: Immutability of Historical Predictions & Odds Source Provenance
# ---------------------------------------------------------------------------


def test_snapshot_immutability_never_overwrites_original_prediction_or_grade(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Scenarios 1–6:
    1. First snapshot creates pick with BOOKMAKER odds_source.
    2. Second snapshot does NOT overwrite line.
    3. Second snapshot does NOT overwrite odds_decimal.
    4. Second snapshot does NOT overwrite projected_value / edge.
    5. Second snapshot does NOT erase existing grade/status/actual_value/profit_units.
    6. Duplicate snapshot does NOT create duplicate rows.
    """
    db_path = tmp_path / "immutability.duckdb"
    ref_date = date(2026, 11, 20)
    _seed_prop_line(db_path, game_date=ref_date, line=25.5, over_odds=1.91, bookmaker="fanduel")

    svc = OddsService(duckdb_path=db_path)
    monkeypatch.setattr(svc, "fetch_and_cache_game_odds", lambda target_date, force_refresh=False: 0)

    slate = _FakeSlateService(
        ref_date.isoformat(),
        [
            {
                "game_id": "0022600100",
                "away_team_id": 2,
                "home_team_id": 1,
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "game_status": "7:00 pm ET",
                "commence_time_utc": "2026-11-21T00:00:00Z",
                "game_state": "pre",
                "away_b2b": False,
                "home_b2b": False,
            }
        ],
    )
    pregame_now = datetime(2026, 11, 20, 21, 0, tzinfo=UTC)
    sim1 = _FakeSimulator(projected_pts=30.0)
    res1 = svc.snapshot_and_track_picks(
        simulator=sim1,  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        markets=("player_points",),
        force_refresh=False,
        now_utc=pregame_now,
    )
    assert res1["picks_registered"] == 1
    assert res1["picks_skipped_existing"] == 0

    # Before grading (game still pre-game): second snapshot must NOT overwrite original pick!
    _seed_prop_line(db_path, game_date=ref_date, line=28.5, over_odds=2.15, bookmaker="draftkings")
    sim2 = _FakeSimulator(projected_pts=33.5)
    res_pre = svc.snapshot_and_track_picks(
        simulator=sim2,  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        markets=("player_points",),
        force_refresh=False,
        now_utc=pregame_now,
    )
    assert res_pre["picks_registered"] == 0
    assert res_pre["picks_skipped_existing"] == 1

    # Grade the pick as WIN before third snapshot
    with duckdb.connect(str(db_path)) as con:
        _insert_boxscore(
            con,
            game_id="0022600100",
            game_date=ref_date,
            player_id=101,
            player_name="Nikola Jokic",
            team_id=1,
            team_abbr="DEN",
            opp_team_id=2,
            minutes=36.0,
            pts=32.0,
        )
    svc.grade_pending_picks()

    # After boxscore exists: snapshot skips finalized game AND preserves original pick & grade!
    res2 = svc.snapshot_and_track_picks(
        simulator=sim2,  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        markets=("player_points",),
        force_refresh=False,
        now_utc=pregame_now,
    )
    assert res2["picks_registered"] == 0
    assert res2["games_skipped_ineligible"] == 1

    with duckdb.connect(str(db_path)) as con:
        rows = con.execute(
            """
            SELECT pick_id, line, odds_decimal, bookmaker, projected_value, edge,
                   status, actual_value, profit_units, grading_method, odds_source
            FROM tracked_picks
            """
        ).fetchall()
    assert len(rows) == 1
    row = rows[0]
    assert row[0] == "2026-11-20_101_pts"
    assert row[1] == 25.5  # Original line preserved
    assert row[2] == 1.91  # Original odds preserved
    assert row[3] == "fanduel"  # Original bookmaker preserved
    assert row[4] == 30.0  # Original projection preserved
    assert row[5] == 4.5  # Original edge preserved
    assert row[6] == "WIN"  # Existing grade NOT erased
    assert row[7] == 32.0
    assert row[8] == 0.91
    assert row[9] == GRADING_METHOD_AUTO
    assert row[10] == ODDS_SOURCE_BOOKMAKER


def test_snapshot_marks_missing_odds_as_estimated_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db_path = tmp_path / "fallback_odds.duckdb"
    ref_date = date(2026, 11, 21)
    _seed_prop_line(db_path, game_date=ref_date, line=24.5, over_odds=None, under_odds=None)

    svc = OddsService(duckdb_path=db_path)
    monkeypatch.setattr(svc, "fetch_and_cache_game_odds", lambda target_date, force_refresh=False: 0)
    slate = _FakeSlateService(
        ref_date.isoformat(),
        [
            {
                "game_id": "0022600101",
                "away_team_id": 2,
                "home_team_id": 1,
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "game_status": "7:30 pm ET",
                "commence_time_utc": "2026-11-22T00:30:00Z",
                "game_state": "pre",
            }
        ],
    )
    svc.snapshot_and_track_picks(
        simulator=_FakeSimulator(projected_pts=30.0),  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        markets=("player_points",),
        now_utc=datetime(2026, 11, 21, 21, 0, tzinfo=UTC),
    )

    perf = svc.get_performance_summary()
    assert len(perf["picks"]) == 1
    assert perf["picks"][0]["odds_decimal"] == 1.87
    assert perf["picks"][0]["odds_source"] == ODDS_SOURCE_ESTIMATED
    assert any(b["label"] == ODDS_SOURCE_ESTIMATED for b in perf["by_odds_source"])


# ---------------------------------------------------------------------------
# 7–9: Automatic & Manual Grading, Idempotency, CRON Protection, Audit Log
# ---------------------------------------------------------------------------


def test_auto_grading_idempotent_and_preserves_manual_grades(tmp_path: Path) -> None:
    """Scenarios 7 & 8: Auto grading is idempotent; manual grades survive auto & force_regrade."""
    db_path = tmp_path / "grading_policy.duckdb"
    gdate = date(2026, 11, 15)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        _insert_pick(con, pick_id="p_auto", game_date=gdate, game_id="G100", line=25.5, side="OVER")
        _insert_pick(con, pick_id="p_manual", game_date=gdate, game_id="G100", player_id=202, line=20.5, side="OVER")
        _insert_boxscore(
            con, game_id="G100", game_date=gdate, player_id=101, player_name="Nikola Jokic",
            team_id=1, team_abbr="DEN", opp_team_id=2, minutes=35.0, pts=30.0,
        )
        _insert_boxscore(
            con, game_id="G100", game_date=gdate, player_id=202, player_name="LeBron James",
            team_id=2, team_abbr="LAL", opp_team_id=1, minutes=34.0, pts=25.0,
        )

    svc = OddsService(duckdb_path=db_path)

    # First auto-grade
    res1 = svc.grade_pending_picks()
    assert res1["graded"] == 2
    assert res1["wins"] == 2

    # Second auto-grade is a no-op (idempotent)
    res2 = svc.grade_pending_picks()
    assert res2["graded"] == 0

    # User manually overrides p_manual to VOID (e.g. stat correction / house rule)
    manual_out = svc.manual_grade_pick("p_manual", status="VOID", actor_role="user")
    assert manual_out is not None
    assert manual_out["status"] == "VOID"
    assert manual_out["grading_method"] == GRADING_METHOD_MANUAL
    assert manual_out["profit_units"] == 0.0

    # force_regrade=True WITHOUT override_manual MUST preserve p_manual!
    regrade_res = svc.grade_pending_picks(force_regrade=True, override_manual=False)
    assert regrade_res["skipped_manual"] == 1
    assert regrade_res["graded"] == 1

    with duckdb.connect(str(db_path)) as con:
        st, gm = con.execute(
            "SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_manual'"
        ).fetchone()
        audit_count = con.execute(
            "SELECT COUNT(*) FROM grading_audit_log WHERE entity_id = 'p_manual' AND action = 'MANUAL_GRADE'"
        ).fetchone()[0]
    assert st == "VOID"
    assert gm == GRADING_METHOD_MANUAL
    assert audit_count == 1

    # Explicit override_manual=True (authenticated user) CAN regrade it
    override_res = svc.grade_pending_picks(force_regrade=True, override_manual=True, actor_role="user")
    assert override_res["skipped_manual"] == 0
    assert override_res["graded"] == 2
    with duckdb.connect(str(db_path)) as con:
        st2, gm2 = con.execute(
            "SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_manual'"
        ).fetchone()
    assert st2 == "WIN"
    assert gm2 == GRADING_METHOD_AUTO


def test_cron_token_cannot_override_manual_grade_via_api(tmp_path: Path) -> None:
    """Scenarios 9 & 29: CRON cannot pass override_manual=true (403) and force_regrade preserves manual."""
    from fastapi.testclient import TestClient

    from nba_stats.api.app import create_app

    db_path = tmp_path / "warehouse" / "nba.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    gdate = date(2026, 11, 15)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        _insert_pick(con, pick_id="p_man_api", game_date=gdate, game_id="G200", line=20.5, side="OVER")
        _insert_boxscore(
            con, game_id="G200", game_date=gdate, player_id=101, player_name="Nikola Jokic",
            team_id=1, team_abbr="DEN", opp_team_id=2, minutes=36.0, pts=28.0,
        )

    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        app_env="production",
        auth_bypass_local=False,
        auth_token_secret=TEST_SECRET,
        auth_password_hash=hash_password(TEST_PASSWORD, iterations=100_000),
        cron_api_token=TEST_CRON_TOKEN,
        rate_limit_enabled=False,
        the_odds_api_key=None,
        hf_dataset_repo=None,
        hf_token=None,
    )
    app = create_app(settings=cfg)
    client = TestClient(app)
    user_token, _, _ = create_access_token(TEST_SECRET, ttl_minutes=60)
    user_headers = {"Authorization": f"Bearer {user_token}"}
    cron_headers = {"X-Cron-Token": TEST_CRON_TOKEN}

    # User manually grades pick as LOSS
    r_man = client.patch(
        "/api/v1/props/picks/p_man_api/grade",
        json={"status": "LOSS"},
        headers=user_headers,
    )
    assert r_man.status_code == 200
    assert r_man.json()["grading_method"] == GRADING_METHOD_MANUAL

    # CRON attempting override_manual=true -> 403 Forbidden
    r_cron_override = client.post(
        "/api/v1/props/grade?force_regrade=true&override_manual=true&sync_boxscores=false",
        headers=cron_headers,
    )
    assert r_cron_override.status_code == 403

    # CRON calling force_regrade=true (without override_manual) -> 200, but preserves manual grade!
    r_cron_regrade = client.post(
        "/api/v1/props/grade?force_regrade=true&sync_boxscores=false",
        headers=cron_headers,
    )
    assert r_cron_regrade.status_code == 200
    assert r_cron_regrade.json()["skipped_manual"] == 1

    # Verify pick is still LOSS / MANUAL
    r_perf = client.get("/api/v1/props/performance", headers=user_headers)
    assert r_perf.status_code == 200
    assert r_perf.json()["picks"][0]["status"] == "LOSS"
    assert r_perf.json()["picks"][0]["grading_method"] == GRADING_METHOD_MANUAL

    # Public caller still cannot access private Paper Trading performance
    assert client.get("/api/v1/props/performance").status_code == 401


# ---------------------------------------------------------------------------
# 10–16: Settlement Rules, DNP vs Zero Stat, Pending & Missing Boxscore
# ---------------------------------------------------------------------------


def test_settlement_over_under_push_void_dnp_vs_zero_and_pending(tmp_path: Path) -> None:
    """Scenarios 10–16: OVER, UNDER, PUSH, VOID (DNP), played-with-0, pending, missing boxscore."""
    assert settle_pick_outcome("OVER", 20.0, 21.0) == "WIN"
    assert settle_pick_outcome("OVER", 20.0, 19.0) == "LOSS"
    assert settle_pick_outcome("OVER", 20.0, 20.0) == "PUSH"
    assert settle_pick_outcome("UNDER", 20.0, 19.0) == "WIN"
    assert settle_pick_outcome("UNDER", 20.0, 21.0) == "LOSS"
    assert settle_pick_outcome("UNDER", 20.0, 20.0) == "PUSH"

    assert compute_pick_profit("WIN", 1.90, 1.0) == 0.9
    assert compute_pick_profit("LOSS", 1.90, 1.0) == -1.0
    assert compute_pick_profit("PUSH", 1.90, 1.0) == 0.0
    assert compute_pick_profit("VOID", 1.90, 1.0) == 0.0
    assert compute_pick_profit("PENDING", 1.90, 1.0) is None

    db_path = tmp_path / "settlement_cases.duckdb"
    past_date = date(2026, 11, 10)
    future_date = date(2099, 1, 15)

    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # 1) Played 22 min, scored 0 pts -> NOT DNP, UNDER 0.5 is WIN!
        _insert_pick(con, pick_id="p_zero_stat", game_date=past_date, game_id="G1", player_id=101, stat="pts", line=0.5, side="UNDER")
        # 2) Played 0 min (explicit DNP row) -> VOID, actual_value=None
        _insert_pick(con, pick_id="p_dnp_zero_min", game_date=past_date, game_id="G1", player_id=102, stat="pts", line=10.5, side="OVER")
        # 3) Absent from ingested past game -> VOID (DNP)
        _insert_pick(con, pick_id="p_dnp_absent", game_date=past_date, game_id="G1", player_id=103, stat="pts", line=10.5, side="OVER")
        # 4) Exact PUSH (20.0 on line 20.0)
        _insert_pick(con, pick_id="p_push", game_date=past_date, game_id="G1", player_id=104, stat="pts", line=20.0, side="OVER")
        # 5) Past date whose boxscore is NOT ingested yet -> must stay PENDING (never prematurely VOID!)
        _insert_pick(con, pick_id="p_missing_box", game_date=past_date, game_id="G_UNINGESTED", player_id=105, stat="pts", line=15.5, side="OVER")
        # 6) Future/pending game -> stays PENDING
        _insert_pick(con, pick_id="p_future", game_date=future_date, game_id="G_FUTURE", player_id=106, stat="pts", line=15.5, side="OVER")

        _insert_boxscore(con, game_id="G1", game_date=past_date, player_id=101, player_name="Zero Scorer", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=22.0, pts=0.0)
        _insert_boxscore(con, game_id="G1", game_date=past_date, player_id=102, player_name="DNP ZeroMin", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        _insert_boxscore(con, game_id="G1", game_date=past_date, player_id=104, player_name="Push Player", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=30.0, pts=20.0)

    svc = OddsService(duckdb_path=db_path)
    res = svc.grade_pending_picks()
    assert res["wins"] == 1
    assert res["pushes"] == 1
    assert res["voids"] == 2

    with duckdb.connect(str(db_path)) as con:
        rows = dict(
            con.execute("SELECT pick_id, (status, actual_value, profit_units) FROM tracked_picks").fetchall()
        )
    assert rows["p_zero_stat"] == ("WIN", 0.0, 0.91)
    assert rows["p_dnp_zero_min"] == ("VOID", None, 0.0)
    assert rows["p_dnp_absent"] == ("VOID", None, 0.0)
    assert rows["p_push"] == ("PUSH", 20.0, 0.0)
    assert rows["p_missing_box"] == ("PENDING", None, None)
    assert rows["p_future"] == ("PENDING", None, None)


# ---------------------------------------------------------------------------
# 17–20: Timezones (UTC/ET, EST, EDT, DST), B2B Protection, ESPN ID Healing
# ---------------------------------------------------------------------------


def test_nba_timezones_est_edt_dst_and_midnight_utc() -> None:
    """Scenarios 17 & 18: UTC midnight, EST (-5), EDT (-4), DST spring-forward / fall-back."""
    # Winter (EST, UTC-5): 2026-01-16T03:00:00Z = 2026-01-15 22:00 EST -> Jan 15
    assert event_nba_date("2026-01-16T03:00:00Z") == date(2026, 1, 15)
    # Winter (EST, UTC-5): 2026-01-16T04:30:00Z = 2026-01-15 23:30 EST -> Jan 15
    assert event_nba_date("2026-01-16T04:30:00Z") == date(2026, 1, 15)

    # Summer / Playoffs (EDT, UTC-4): 2026-06-10T04:30:00Z = 2026-06-10 00:30 EDT -> Jun 10!
    # A fixed -5h offset would wrongly return Jun 9.
    assert event_nba_date("2026-06-10T04:30:00Z") == date(2026, 6, 10)
    # EDT: 2026-06-10T00:30:00Z = 2026-06-09 20:30 EDT -> Jun 9
    assert event_nba_date("2026-06-10T00:30:00Z") == date(2026, 6, 9)

    # DST Spring Forward (2026-03-08 02:00 EST -> 03:00 EDT):
    # 2026-03-09T04:30:00Z = 2026-03-09 00:30 EDT -> Mar 9
    assert event_nba_date("2026-03-09T04:30:00Z") == date(2026, 3, 9)

    # Active NBA day rollover (04:00 ET):
    # At 01:30 ET (06:30Z in EST), games finishing after midnight still belong to previous NBA day
    after_midnight_est = datetime(2026, 1, 16, 6, 30, tzinfo=UTC)  # 01:30 EST on Jan 16
    assert nba_today(after_midnight_est) == date(2026, 1, 15)
    # At 05:00 ET (10:00Z in EST), rolled over to Jan 16
    morning_est = datetime(2026, 1, 16, 10, 0, tzinfo=UTC)  # 05:00 EST on Jan 16
    assert nba_today(morning_est) == date(2026, 1, 16)


def test_espn_game_id_healing_and_b2b_protection(tmp_path: Path) -> None:
    """Scenarios 19 & 20: B2B pick not graded with yesterday's boxscore; ESPN ID healed & audited."""
    db_path = tmp_path / "espn_b2b.duckdb"
    day1 = date(2026, 11, 20)
    day2 = date(2026, 11, 21)

    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # Day 1 boxscore exists
        _insert_boxscore(con, game_id="0022600501", game_date=day1, player_id=101, player_name="Nikola Jokic", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=36.0, pts=30.0)
        # Day 1 pick with synthetic espn_ ID -> should heal to 0022600501 and grade WIN
        _insert_pick(con, pick_id="p_espn_day1", game_date=day1, game_id="espn_401700001", player_id=101, line=25.5, side="OVER")
        # Day 2 (B2B) pick with synthetic espn_ ID, no Day 2 boxscore yet -> MUST stay PENDING!
        _insert_pick(con, pick_id="p_espn_day2_b2b", game_date=day2, game_id="espn_401700002", player_id=101, line=25.5, side="OVER")

    svc = OddsService(duckdb_path=db_path)
    res = svc.grade_pending_picks()
    assert res["graded"] == 1
    assert res["wins"] == 1

    with duckdb.connect(str(db_path)) as con:
        r1 = con.execute("SELECT game_id, status, actual_value FROM tracked_picks WHERE pick_id = 'p_espn_day1'").fetchone()
        r2 = con.execute("SELECT game_id, status, actual_value FROM tracked_picks WHERE pick_id = 'p_espn_day2_b2b'").fetchone()
        note = con.execute("SELECT note FROM grading_audit_log WHERE entity_id = 'p_espn_day1'").fetchone()[0]

    assert r1 == ("0022600501", "WIN", 30.0)
    assert r2 == ("espn_401700002", "PENDING", None)
    assert "Healed game_id espn_401700001->0022600501" in note


# ---------------------------------------------------------------------------
# 12 (Hit Rates OVER/UNDER/PUSH)
# ---------------------------------------------------------------------------


def test_hit_rates_over_under_push_exact_without_100_minus_over_bug(tmp_path: Path) -> None:
    """Exact OVER/UNDER/PUSH counts and frequencies: over_pct + under_pct + push_pct == 100."""
    db_path = tmp_path / "hit_rates.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # 10 games vs integer line 20.0: 5 OVER (>20), 3 UNDER (<20), 2 PUSH (==20)
        pts_list = [25, 22, 24, 21, 28, 20, 20, 15, 18, 12]
        for idx, pts_val in enumerate(pts_list, start=1):
            _insert_boxscore(
                con,
                game_id=f"G{idx:03d}",
                game_date=date(2026, 11, idx),
                player_id=101,
                player_name="Nikola Jokic",
                team_id=1,
                team_abbr="DEN",
                opp_team_id=2,
                minutes=34.0,
                pts=float(pts_val),
            )

    svc = OddsService(duckdb_path=db_path)
    chart_over = svc.get_player_chart_data(player_id=101, stat="pts", line=20.0, side="OVER")
    l10_over = chart_over["l10"]
    assert l10_over["total"] == 10
    assert l10_over["over_hits"] == 5
    assert l10_over["under_hits"] == 3
    assert l10_over["pushes"] == 2
    assert l10_over["decided"] == 8
    assert l10_over["over_pct"] == 50.0
    assert l10_over["under_pct"] == 30.0  # NOT 100 - 50 = 50!
    assert l10_over["push_pct"] == 20.0
    assert l10_over["over_pct"] + l10_over["under_pct"] + l10_over["push_pct"] == 100.0
    assert l10_over["pct"] == 50.0
    assert l10_over["pct_excluding_push"] == 62.5  # 5 / 8

    chart_under = svc.get_player_chart_data(player_id=101, stat="pts", line=20.0, side="UNDER")
    l10_under = chart_under["l10"]
    assert l10_under["hits"] == 3
    assert l10_under["pct"] == 30.0
    assert l10_under["pct_excluding_push"] == 37.5  # 3 / 8
    assert sum(1 for g in chart_under["games"] if g["push"]) == 2


# ---------------------------------------------------------------------------
# 21–25: ROI/Yield Normalization & Parlay Integrity
# ---------------------------------------------------------------------------


def test_unified_roi_yield_singles_and_parlays_with_real_stake() -> None:
    """Scenarios 21 & 22: Unified ROI (G/P stake) vs Yield (G/P+PUSH stake), excluding VOID/PENDING."""
    singles = [
        {"status": "WIN", "profit_units": 0.90},
        {"status": "LOSS", "profit_units": -1.00},
        {"status": "WIN", "profit_units": 1.10},
        {"status": "PUSH", "profit_units": 0.00},
        {"status": "VOID", "profit_units": 0.00},
        {"status": "PENDING", "profit_units": None},
    ]
    s = summarize_performance(singles, default_stake=1.0)
    assert s["wins"] == 2
    assert s["losses"] == 1
    assert s["pushes"] == 1
    assert s["voids"] == 1
    assert s["pending"] == 1
    assert s["net_units"] == 1.0
    assert s["stake_win_loss"] == 3.0
    assert s["stake_push"] == 1.0
    assert s["stake_settled"] == 4.0
    assert s["win_rate_pct"] == 66.7
    assert s["roi_pct"] == 33.3  # 1.0 / 3.0
    assert s["yield_pct"] == 25.0  # 1.0 / 4.0

    # Parlays with variable stake_units (2.0u win, 3.0u loss, 5.0u pending ignored)
    parlays = [
        {"status": "WIN", "stake_units": 2.0, "profit_units": 5.0},
        {"status": "LOSS", "stake_units": 3.0, "profit_units": -3.0},
        {"status": "VOID", "stake_units": 2.0, "profit_units": 0.0},
        {"status": "PENDING", "stake_units": 5.0, "profit_units": None},
    ]
    p = summarize_performance(parlays, default_stake=1.0)
    assert p["net_units"] == 2.0
    assert p["stake_win_loss"] == 5.0
    assert p["roi_pct"] == 40.0  # 2.0 / 5.0
    assert p["yield_pct"] == 40.0


def test_parlay_game_id_persistence_push_void_and_lost_parlay_keeps_grading_pending_legs(
    tmp_path: Path,
) -> None:
    """Scenarios 23, 24 & 25:
    - SaveParlayLegInput persists game_id & game_date.
    - PUSH and VOID legs adjust effective_odds while preserving original combined_odds.
    - A lost parlay (leg 1 LOSS) continues grading leg 2 (still PENDING) once leg 2's boxscore arrives!
    - Manual leg grade is preserved across auto regrade.
    """
    db_path = tmp_path / "parlay_integrity.duckdb"
    gdate = date(2026, 11, 18)
    svc = ParlayService(duckdb_path=db_path)

    # Save a 3-leg parlay with explicit game_id and stake_units=2.0
    svc.save_parlay(
        SaveParlayRequest(
            game_date=gdate.isoformat(),
            label="Test 3-leg",
            combined_odds=6.84,
            stake_units=2.0,
            legs=[
                SaveParlayLegInput(
                    pick_id="leg1",
                    game_id="G1",
                    player_id=101,
                    player_name="Player One",
                    team_abbreviation="DEN",
                    opponent_abbreviation="LAL",
                    stat="pts",
                    side="OVER",
                    line=25.5,
                    odds_decimal=1.90,
                ),
                SaveParlayLegInput(
                    pick_id="leg2",
                    game_id="G2",
                    player_id=202,
                    player_name="Player Two",
                    team_abbreviation="BOS",
                    opponent_abbreviation="NYK",
                    stat="pts",
                    side="OVER",
                    line=20.0,
                    odds_decimal=1.90,
                ),
                SaveParlayLegInput(
                    pick_id="leg3",
                    game_id="G3",
                    player_id=303,
                    player_name="Player Three",
                    team_abbreviation="MIA",
                    opponent_abbreviation="PHI",
                    stat="pts",
                    side="OVER",
                    line=18.5,
                    odds_decimal=1.90,
                ),
            ],
        ),
        enforce_pregame=False,
    )

    # Verify game_id persisted on legs
    hist0 = svc.get_parlay_history()
    assert [lg["game_id"] for lg in hist0["parlays"][0]["legs"]] == ["G1", "G2", "G3"]

    # Round 1: Only G1 finishes -> leg1 is LOSS! Parlay becomes LOSS immediately, leg2 & leg3 still PENDING.
    with duckdb.connect(str(db_path)) as con:
        _insert_boxscore(con, game_id="G1", game_date=gdate, player_id=101, player_name="Player One", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=35.0, pts=18.0)

    r1 = svc.grade_pending_parlays()
    assert r1["graded"] == 1
    assert r1["losses"] == 1

    h1 = svc.get_parlay_history()["parlays"][0]
    assert h1["status"] == "LOSS"
    assert h1["profit_units"] == -2.0  # real stake_units
    assert h1["combined_odds"] == 6.84  # original combined_odds untouched
    assert [lg["status"] for lg in h1["legs"]] == ["LOSS", "PENDING", "PENDING"]

    # Round 2: G2 (exact PUSH=20.0) and G3 (WIN=24.0) finish later.
    # Even though parlay is already LOSS, grade_pending_parlays MUST complete leg2 and leg3!
    with duckdb.connect(str(db_path)) as con:
        _insert_boxscore(con, game_id="G2", game_date=gdate, player_id=202, player_name="Player Two", team_id=3, team_abbr="BOS", opp_team_id=4, minutes=34.0, pts=20.0)
        _insert_boxscore(con, game_id="G3", game_date=gdate, player_id=303, player_name="Player Three", team_id=5, team_abbr="MIA", opp_team_id=6, minutes=32.0, pts=24.0)

    r2 = svc.grade_pending_parlays()
    assert r2["legs_graded"] == 2
    assert r2["graded"] == 0  # Parlay status didn't change (already LOSS)

    h2 = svc.get_parlay_history()["parlays"][0]
    assert h2["status"] == "LOSS"
    assert h2["combined_odds"] == 6.84
    assert h2["legs_won"] == 1
    assert h2["legs_lost"] == 1
    assert h2["legs_push"] == 1
    assert h2["legs_void"] == 1
    assert [lg["status"] for lg in h2["legs"]] == ["LOSS", "PUSH", "WIN"]
    # Effective odds excludes PUSH leg2: 1.90 * 1.90 = 3.61
    assert h2["effective_odds"] == 3.61

    # Save a second parlay where all legs end up PUSH/VOID -> parlay status VOID, profit 0.0
    saved_void = svc.save_parlay(
        SaveParlayRequest(
            game_date=gdate.isoformat(),
            label="All Push/Void",
            combined_odds=3.61,
            stake_units=1.5,
            legs=[
                SaveParlayLegInput(
                    pick_id="pv1", game_id="G2", player_id=202, player_name="Player Two",
                    team_abbreviation="BOS", opponent_abbreviation="NYK", stat="pts", side="OVER", line=20.0, odds_decimal=1.90,
                ),
                SaveParlayLegInput(
                    pick_id="pv2", game_id="G1", player_id=999, player_name="DNP Guy",
                    team_abbreviation="DEN", opponent_abbreviation="LAL", stat="pts", side="OVER", line=10.5, odds_decimal=1.90,
                ),
            ],
        ),
        enforce_pregame=False,
    )
    r3 = svc.grade_pending_parlays()
    assert r3["voids"] == 1
    h3 = next(p for p in svc.get_parlay_history()["parlays"] if p["parlay_id"] == saved_void["parlay_id"])
    assert h3["status"] == "VOID"
    assert h3["profit_units"] == 0.0
    assert h3["combined_odds"] == 3.61  # original preserved


# ---------------------------------------------------------------------------
# 26–28: DuckDB Schema Migrations (Legacy Compatibility, Idempotency, Preservation)
# ---------------------------------------------------------------------------


def test_duckdb_migration_preserves_legacy_history_and_is_idempotent(tmp_path: Path) -> None:
    """Scenarios 26, 27 & 28:
    - Creates a DB with the exact pre-Phase-0.2 schema (no grading_method, no odds_source, no grading_audit_log).
    - Inserts historical picks and parlays.
    - Runs migrations twice and asserts zero errors and 100% preservation of all historical data.
    """
    db_path = tmp_path / "legacy_prod_sim.duckdb"
    with duckdb.connect(str(db_path)) as con:
        # Exact legacy DDL (pre-Phase 0.2)
        con.execute(
            """
            CREATE TABLE tracked_picks (
                pick_id VARCHAR PRIMARY KEY,
                game_date DATE NOT NULL,
                game_id VARCHAR,
                player_id BIGINT NOT NULL,
                player_name VARCHAR NOT NULL,
                team_abbreviation VARCHAR NOT NULL,
                opponent_abbreviation VARCHAR NOT NULL,
                stat VARCHAR NOT NULL,
                bookmaker VARCHAR NOT NULL,
                line DOUBLE NOT NULL,
                side VARCHAR NOT NULL,
                odds_decimal DOUBLE NOT NULL,
                projected_value DOUBLE NOT NULL,
                edge DOUBLE NOT NULL,
                status VARCHAR NOT NULL DEFAULT 'PENDING',
                actual_value DOUBLE,
                profit_units DOUBLE,
                created_at TIMESTAMP NOT NULL,
                graded_at TIMESTAMP
            )
            """
        )
        con.execute(
            """
            CREATE TABLE tracked_parlays (
                parlay_id VARCHAR PRIMARY KEY,
                game_date DATE NOT NULL,
                label VARCHAR NOT NULL,
                target_odds DOUBLE,
                combined_odds DOUBLE NOT NULL,
                estimated_prob DOUBLE,
                stake_units DOUBLE NOT NULL DEFAULT 1.0,
                legs_json VARCHAR NOT NULL,
                status VARCHAR NOT NULL DEFAULT 'PENDING',
                legs_won INTEGER NOT NULL DEFAULT 0,
                legs_lost INTEGER NOT NULL DEFAULT 0,
                legs_void INTEGER NOT NULL DEFAULT 0,
                legs_total INTEGER NOT NULL DEFAULT 0,
                effective_odds DOUBLE,
                profit_units DOUBLE,
                created_at TIMESTAMP NOT NULL,
                graded_at TIMESTAMP
            )
            """
        )
        con.execute(
            """
            INSERT INTO tracked_picks VALUES
                ('2026-11-10_101_pts', DATE '2026-11-10', '0022600010', 101, 'Nikola Jokic', 'DEN', 'LAL',
                 'pts', 'fanduel', 25.5, 'OVER', 1.91, 29.8, 4.3, 'WIN', 31.0, 0.91,
                 TIMESTAMP '2026-11-10 18:00:00', TIMESTAMP '2026-11-11 06:00:00'),
                ('2026-11-12_202_ast', DATE '2026-11-12', 'espn_123', 202, 'Jalen Brunson', 'NYK', 'BOS',
                 'ast', 'draftkings', 6.5, 'UNDER', 1.87, 5.1, -1.4, 'PENDING', NULL, NULL,
                 TIMESTAMP '2026-11-12 18:00:00', NULL)
            """
        )
        con.execute(
            """
            INSERT INTO tracked_parlays VALUES (
                'parlay_2026-11-10_abc12345', DATE '2026-11-10', 'Legacy Parlay', 3.5, 3.61, 51.0, 1.0,
                '[{"pick_id":"2026-11-10_101_pts","player_id":101,"stat":"pts","side":"OVER","line":25.5,"odds_decimal":1.90,"status":"WIN"}]',
                'WIN', 1, 0, 0, 1, 3.61, 2.61,
                TIMESTAMP '2026-11-10 18:05:00', TIMESTAMP '2026-11-11 06:00:00'
            )
            """
        )

        before_picks = con.execute(
            """
            SELECT pick_id, game_date, game_id, line, odds_decimal, projected_value, edge, status, actual_value, profit_units
            FROM tracked_picks ORDER BY pick_id
            """
        ).fetchall()
        before_parlays = con.execute(
            "SELECT parlay_id, combined_odds, stake_units, status, profit_units FROM tracked_parlays ORDER BY parlay_id"
        ).fetchall()

        # Run migration first time
        applied_1 = run_migrations(con)
        assert "001_paper_trading_integrity" in applied_1

        # Run migration second time (must be idempotent no-op)
        applied_2 = run_migrations(con)
        assert applied_2 == []

        # Also verify init_schema is safe after migration
        init_schema(con)

        after_picks = con.execute(
            """
            SELECT pick_id, game_date, game_id, line, odds_decimal, projected_value, edge, status, actual_value, profit_units
            FROM tracked_picks ORDER BY pick_id
            """
        ).fetchall()
        after_parlays = con.execute(
            "SELECT parlay_id, combined_odds, stake_units, status, profit_units FROM tracked_parlays ORDER BY parlay_id"
        ).fetchall()

        assert after_picks == before_picks
        assert after_parlays == before_parlays

        # Verify provenance defaults: graded historical pick -> UNKNOWN, pending -> NULL; odds_source -> UNKNOWN
        meta = dict(
            con.execute("SELECT pick_id, (grading_method, odds_source) FROM tracked_picks").fetchall()
        )
        assert meta["2026-11-10_101_pts"] == (GRADING_METHOD_UNKNOWN, ODDS_SOURCE_UNKNOWN)
        assert meta["2026-11-12_202_ast"] == (None, ODDS_SOURCE_UNKNOWN)

        # Verify grading_audit_log exists and is empty
        assert con.execute("SELECT COUNT(*) FROM grading_audit_log").fetchone()[0] == 0


# ---------------------------------------------------------------------------
# Phase 0.2 Final Review: Temporal Integrity, UNKNOWN Protection, Atomicity,
# Game-Finalized Verification, Odds Transparency, and Zero-Denominator Safety
# ---------------------------------------------------------------------------


def test_pregame_temporal_integrity_blocks_started_live_finished_historical_postponed_and_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """snapshot_and_track_picks must ONLY register picks strictly before verifiable UTC start."""
    now = datetime(2026, 11, 25, 23, 0, tzinfo=UTC)  # 18:00 EST on 2026-11-25
    today_d = date(2026, 11, 25)
    past_d = date(2026, 11, 20)

    # 1. Historical date
    assert evaluate_pregame_eligibility(
        {"game_id": "G1", "game_status": "7:00 pm ET", "commence_time_utc": "2026-11-26T01:00:00Z"},
        ref_date=past_d,
        now_utc=now,
    ) == (False, "historical_date")
    # 2. Already started (start_utc <= now)
    assert evaluate_pregame_eligibility(
        {"game_id": "G2", "game_status": "Scheduled", "commence_time_utc": "2026-11-25T22:30:00Z"},
        ref_date=today_d,
        now_utc=now,
    ) == (False, "game_already_started")
    # 3. In progress
    assert evaluate_pregame_eligibility(
        {"game_id": "G3", "game_status": "Q2 05:12", "commence_time_utc": "2026-11-26T02:00:00Z"},
        ref_date=today_d,
        now_utc=now,
    ) == (False, "game_in_progress")
    # 4. Finished
    assert evaluate_pregame_eligibility(
        {"game_id": "G4", "game_status": "Final (112-104)", "commence_time_utc": "2026-11-26T02:00:00Z"},
        ref_date=today_d,
        now_utc=now,
    ) == (False, "game_finished")
    # 5. Postponed / Rescheduled
    assert evaluate_pregame_eligibility(
        {"game_id": "G5", "game_status": "Postponed", "commence_time_utc": "2026-11-26T02:00:00Z"},
        ref_date=today_d,
        now_utc=now,
    ) == (False, "game_postponed_or_suspended")
    # 6. Unknown start time
    assert evaluate_pregame_eligibility(
        {"game_id": "G6", "game_status": "Scheduled", "commence_time_utc": None},
        ref_date=today_d,
        now_utc=now,
    ) == (False, "unknown_start_time")
    # 7. Eligible pre-game (future start_utc)
    assert evaluate_pregame_eligibility(
        {"game_id": "G7", "game_status": "8:00 pm ET", "commence_time_utc": "2026-11-26T01:00:00Z"},
        ref_date=today_d,
        now_utc=now,
    ) == (True, "eligible_pregame")

    # End-to-end verification in snapshot_and_track_picks (including force_refresh=True on historical date)
    db_path = tmp_path / "temporal_guard.duckdb"
    _seed_prop_line(db_path, game_date=past_d, line=25.5, over_odds=1.91)
    svc = OddsService(duckdb_path=db_path)
    monkeypatch.setattr(svc, "fetch_and_cache_game_odds", lambda target_date, force_refresh=False: 0)
    monkeypatch.setattr(svc, "fetch_and_cache_lines", lambda target_date, markets, force_refresh=False: (1, True))

    hist_slate = _FakeSlateService(
        past_d.isoformat(),
        [
            {
                "game_id": "0022600050",
                "away_team_id": 2,
                "home_team_id": 1,
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "game_status": "Final (110-100)",
                "commence_time_utc": "2026-11-21T00:00:00Z",
            }
        ],
    )
    res_hist = svc.snapshot_and_track_picks(
        simulator=_FakeSimulator(projected_pts=30.0),  # type: ignore[arg-type]
        slate_service=hist_slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=past_d.isoformat(),
        markets=("player_points",),
        force_refresh=True,
        now_utc=now,
    )
    assert res_hist["picks_registered"] == 0
    assert res_hist["games_skipped_ineligible"] == 1
    assert res_hist["skipped_games_reasons"]["0022600050"] == "historical_date"

    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_picks").fetchone()[0] == 0


def test_unknown_historical_grades_protected_from_auto_regrade_and_cron_override(
    tmp_path: Path,
) -> None:
    """Historical UNKNOWN settled grades are preserved across auto, force_regrade, and CRON."""
    from fastapi.testclient import TestClient

    from nba_stats.api.app import create_app

    db_path = tmp_path / "warehouse" / "nba.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    gdate = date(2026, 11, 10)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # Historical pick graded as VOID with grading_method='UNKNOWN' even though boxscore says 30 pts
        _insert_pick(
            con,
            pick_id="p_hist_unknown",
            game_date=gdate,
            game_id="G300",
            line=25.5,
            side="OVER",
            status="VOID",
            actual_value=None,
            profit_units=0.0,
            grading_method=GRADING_METHOD_UNKNOWN,
            odds_source=ODDS_SOURCE_UNKNOWN,
        )
        _insert_boxscore(
            con,
            game_id="G300",
            game_date=gdate,
            player_id=101,
            player_name="Nikola Jokic",
            team_id=1,
            team_abbr="DEN",
            opp_team_id=2,
            minutes=36.0,
            pts=30.0,
        )

    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        app_env="production",
        auth_bypass_local=False,
        auth_token_secret=TEST_SECRET,
        auth_password_hash=hash_password(TEST_PASSWORD, iterations=100_000),
        cron_api_token=TEST_CRON_TOKEN,
        rate_limit_enabled=False,
        the_odds_api_key=None,
        hf_dataset_repo=None,
        hf_token=None,
    )
    app = create_app(settings=cfg)
    client = TestClient(app)
    user_token, _, _ = create_access_token(TEST_SECRET, ttl_minutes=60)
    user_headers = {"Authorization": f"Bearer {user_token}"}
    cron_headers = {"X-Cron-Token": TEST_CRON_TOKEN}

    # 1. force_regrade=true without override_unknown preserves UNKNOWN
    r_regrade = client.post(
        "/api/v1/props/grade?force_regrade=true&sync_boxscores=false",
        headers=user_headers,
    )
    assert r_regrade.status_code == 200
    assert r_regrade.json()["skipped_unknown"] == 1
    assert r_regrade.json()["graded"] == 0

    # 2. CRON attempting override_unknown=true -> 403 Forbidden
    r_cron = client.post(
        "/api/v1/props/grade?force_regrade=true&override_unknown=true&sync_boxscores=false",
        headers=cron_headers,
    )
    assert r_cron.status_code == 403

    # 3. Authenticated user dry_run=true + override_unknown=true previews affected picks without mutating DB
    r_dry = client.post(
        "/api/v1/props/grade?force_regrade=true&override_unknown=true&dry_run=true&sync_boxscores=false",
        headers=user_headers,
    )
    assert r_dry.status_code == 200
    assert r_dry.json()["dry_run"] is True
    assert "p_hist_unknown" in r_dry.json()["affected_pick_ids"]
    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_hist_unknown'").fetchone() == (
            "VOID",
            GRADING_METHOD_UNKNOWN,
        )

    # 4. Authenticated user explicit override_unknown=true updates and records audit trail
    r_apply = client.post(
        "/api/v1/props/grade?force_regrade=true&override_unknown=true&sync_boxscores=false",
        headers=user_headers,
    )
    assert r_apply.status_code == 200
    assert r_apply.json()["graded"] == 1
    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_hist_unknown'").fetchone() == (
            "WIN",
            GRADING_METHOD_AUTO,
        )
        aud = con.execute(
            "SELECT prev_status, new_status, prev_grading_method, new_grading_method FROM grading_audit_log WHERE entity_id = 'p_hist_unknown'"
        ).fetchone()
    assert aud == ("VOID", "WIN", GRADING_METHOD_UNKNOWN, GRADING_METHOD_AUTO)


def test_atomic_rollback_on_audit_failure_and_concurrent_grading_safety(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Intermediate failure during audit insert rolls back the grade update completely."""
    import threading

    import nba_stats.api.odds as odds_mod

    db_path = tmp_path / "atomic_tx.duckdb"
    gdate = date(2026, 11, 15)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        _insert_pick(con, pick_id="p_tx", game_date=gdate, game_id="G400", line=20.5, side="OVER")
        _insert_boxscore(
            con,
            game_id="G400",
            game_date=gdate,
            player_id=101,
            player_name="Nikola Jokic",
            team_id=1,
            team_abbr="DEN",
            opp_team_id=2,
            minutes=35.0,
            pts=28.0,
        )

    svc = OddsService(duckdb_path=db_path)

    def _boom(*args: Any, **kwargs: Any) -> str:
        raise RuntimeError("Simulated audit write failure")

    # Test rollback on manual_grade_pick
    monkeypatch.setattr(odds_mod, "record_grading_audit", _boom)
    with pytest.raises(RuntimeError, match="Simulated audit write failure"):
        svc.manual_grade_pick("p_tx", status="WIN")

    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_tx'").fetchone() == (
            "PENDING",
            None,
        )
        assert con.execute("SELECT COUNT(*) FROM grading_audit_log").fetchone()[0] == 0

    # Test rollback on grade_pending_picks
    with pytest.raises(RuntimeError, match="Simulated audit write failure"):
        svc.grade_pending_picks()

    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_tx'").fetchone() == (
            "PENDING",
            None,
        )
        assert con.execute("SELECT COUNT(*) FROM grading_audit_log").fetchone()[0] == 0

    # Restore real audit logger and test concurrent auto + manual grading in same process
    monkeypatch.undo()
    errors: list[Exception] = []

    def _run_auto() -> None:
        try:
            svc.grade_pending_picks()
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    def _run_manual() -> None:
        try:
            svc.manual_grade_pick("p_tx", status="LOSS", actor_role="user")
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    t1 = threading.Thread(target=_run_auto)
    t2 = threading.Thread(target=_run_manual)
    t1.start()
    t2.start()
    t1.join()
    t2.join()
    assert errors == []
    with duckdb.connect(str(db_path)) as con:
        st, gm = con.execute("SELECT status, grading_method FROM tracked_picks WHERE pick_id = 'p_tx'").fetchone()
        aud_cnt = con.execute("SELECT COUNT(*) FROM grading_audit_log WHERE entity_id = 'p_tx'").fetchone()[0]
    assert st in ("WIN", "LOSS")
    assert gm in (GRADING_METHOD_AUTO, GRADING_METHOD_MANUAL)
    assert aud_cnt >= 1


def test_partial_boxscore_and_suspended_game_never_settle_or_void(tmp_path: Path) -> None:
    """Partial boxscores (wl IS NULL) and suspended games (NULL final scores) stay PENDING."""
    db_path = tmp_path / "finalized_check.duckdb"
    past_date = date(2026, 11, 10)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # 1. Partial/in-progress boxscore: wl IS NULL and no finalized `games` row -> must stay PENDING
        _insert_pick(con, pick_id="p_partial", game_date=past_date, game_id="G_PARTIAL", player_id=101, line=20.5, side="OVER")
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, game_date, season, season_type, player_id, player_name,
                team_id, team_abbreviation, opp_team_id, is_home, wl,
                min, pts, reb, ast, stl, blk, tov, pf, fga, fgm, fg3a, fg3m, fta, ftm, plus_minus
            ) VALUES (
                'G_PARTIAL', ?, '2026-27', 'Regular Season', 101, 'Nikola Jokic',
                1, 'DEN', 2, true, NULL,
                18.0, 22.0, 6.0, 4.0, 0.0, 0.0, 1.0, 1.0, 10.0, 8.0, 2.0, 1.0, 5.0, 5.0, 4.0
            )
            """,
            [past_date],
        )

        # 2. Suspended/postponed game in `games` with NULL scores on a past date -> must NOT mark VOID!
        _insert_pick(con, pick_id="p_suspended", game_date=past_date, game_id="G_SUSP", player_id=202, line=15.5, side="OVER")
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES ('G_SUSP', '2026-27', 'Regular Season', ?, 1, 2, NULL, NULL)
            """,
            [past_date],
        )

    svc = OddsService(duckdb_path=db_path)
    res = svc.grade_pending_picks()
    assert res["graded"] == 0
    assert res["voids"] == 0
    with duckdb.connect(str(db_path)) as con:
        rows = dict(con.execute("SELECT pick_id, status FROM tracked_picks").fetchall())
    assert rows["p_partial"] == "PENDING"
    assert rows["p_suspended"] == "PENDING"


def test_zero_denominator_metrics_and_parlay_odds_transparency(tmp_path: Path) -> None:
    """Zero-denominator metrics return None cleanly; parlay history reports odds_source & transparency."""
    empty = summarize_performance([])
    assert empty["win_rate_pct"] is None
    assert empty["roi_pct"] is None
    assert empty["yield_pct"] is None
    assert empty["net_units"] == 0.0

    only_void_pending = summarize_performance([
        {"status": "VOID", "profit_units": 0.0},
        {"status": "PENDING", "profit_units": None},
    ])
    assert only_void_pending["win_rate_pct"] is None
    assert only_void_pending["roi_pct"] is None
    assert only_void_pending["yield_pct"] is None
    assert only_void_pending["net_units"] == 0.0

    db_path = tmp_path / "parlay_odds_src.duckdb"
    svc = ParlayService(duckdb_path=db_path)
    svc.save_parlay(
        SaveParlayRequest(
            game_date="2026-11-20",
            label="Bookmaker Parlay",
            combined_odds=3.61,
            stake_units=1.0,
            legs=[
                SaveParlayLegInput(
                    pick_id="l1", game_id="G1", player_id=101, player_name="P1",
                    team_abbreviation="DEN", opponent_abbreviation="LAL", stat="pts",
                    side="OVER", line=20.5, odds_decimal=1.90, odds_source=ODDS_SOURCE_BOOKMAKER,
                ),
                SaveParlayLegInput(
                    pick_id="l2", game_id="G2", player_id=202, player_name="P2",
                    team_abbreviation="BOS", opponent_abbreviation="NYK", stat="pts",
                    side="OVER", line=18.5, odds_decimal=1.90, odds_source=ODDS_SOURCE_BOOKMAKER,
                ),
            ],
        ),
        enforce_pregame=False,
    )
    svc.save_parlay(
        SaveParlayRequest(
            game_date="2026-11-20",
            label="Fallback Parlay",
            combined_odds=3.55,
            stake_units=1.0,
            legs=[
                SaveParlayLegInput(
                    pick_id="l3", game_id="G3", player_id=303, player_name="P3",
                    team_abbreviation="MIA", opponent_abbreviation="PHI", stat="pts",
                    side="OVER", line=15.5, odds_decimal=1.87, odds_source=ODDS_SOURCE_ESTIMATED,
                ),
            ],
        ),
        enforce_pregame=False,
    )
    hist = svc.get_parlay_history()
    by_label = {p["label"]: p["odds_source"] for p in hist["parlays"]}
    assert by_label["Bookmaker Parlay"] == ODDS_SOURCE_THEORETICAL
    assert by_label["Fallback Parlay"] == ODDS_SOURCE_ESTIMATED
    assert hist["odds_transparency"]["includes_estimated_odds"] is True
    assert hist["odds_transparency"]["theoretical_count"] == 1
    assert hist["odds_transparency"]["estimated_count"] == 1


def test_positive_scores_in_games_with_partial_boxscore_is_not_finalized(tmp_path: Path) -> None:
    """Risk A: Even if `games` has positive scores, partial boxscore rows (wl IS NULL) block settlement."""
    db_path = tmp_path / "risk_a_partial.duckdb"
    past_date = date(2026, 11, 10)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        _insert_pick(con, pick_id="p_risk_a", game_date=past_date, game_id="G_LIVE_SCORE", player_id=101, line=20.5, side="OVER")
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES ('G_LIVE_SCORE', '2026-27', 'Regular Season', ?, 1, 2, 62.0, 58.0)
            """,
            [past_date],
        )
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, game_date, season, season_type, player_id, player_name,
                team_id, team_abbreviation, opp_team_id, is_home, wl,
                min, pts, reb, ast, stl, blk, tov, pf, fga, fgm, fg3a, fg3m, fta, ftm, plus_minus
            ) VALUES (
                'G_LIVE_SCORE', ?, '2026-27', 'Regular Season', 101, 'Nikola Jokic',
                1, 'DEN', 2, true, NULL,
                20.0, 24.0, 7.0, 5.0, 0.0, 0.0, 1.0, 1.0, 11.0, 9.0, 2.0, 1.0, 5.0, 5.0, 4.0
            )
            """,
            [past_date],
        )

    svc = OddsService(duckdb_path=db_path)
    res = svc.grade_pending_picks()
    assert res["graded"] == 0
    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT status FROM tracked_picks WHERE pick_id = 'p_risk_a'").fetchone()[0] == "PENDING"


def test_snapshot_rechecks_tipoff_at_effective_insert_time(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Risk B: A pick whose simulation finishes AFTER tipoff must NOT be persisted as pre-game."""
    import nba_stats.api.odds as odds_mod

    db_path = tmp_path / "risk_b_tipoff.duckdb"
    ref_date = date(2026, 11, 25)
    _seed_prop_line(db_path, game_date=ref_date, line=25.5, over_odds=1.91)

    svc = OddsService(duckdb_path=db_path)
    monkeypatch.setattr(svc, "fetch_and_cache_game_odds", lambda target_date, force_refresh=False: 0)
    monkeypatch.setattr(svc, "fetch_and_cache_lines", lambda target_date, markets, force_refresh=False: (1, True))

    # First call to utc_now() (snapshot start) is 2 min BEFORE tipoff;
    # Second call to utc_now() (effective insert time) is 1 min AFTER tipoff!
    clock_ticks = iter([
        datetime(2026, 11, 25, 23, 58, tzinfo=UTC),
        datetime(2026, 11, 26, 0, 1, tzinfo=UTC),
    ])
    monkeypatch.setattr(odds_mod, "utc_now", lambda: next(clock_ticks))

    slate = _FakeSlateService(
        ref_date.isoformat(),
        [
            {
                "game_id": "0022600250",
                "away_team_id": 2,
                "home_team_id": 1,
                "away_abbr": "LAL",
                "home_abbr": "DEN",
                "game_status": "7:00 pm ET",
                "commence_time_utc": "2026-11-26T00:00:00Z",
                "game_state": "pre",
            }
        ],
    )
    res = svc.snapshot_and_track_picks(
        simulator=_FakeSimulator(projected_pts=30.0),  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        markets=("player_points",),
    )
    assert res["picks_registered"] == 0
    assert res["skipped_games_reasons"]["0022600250"] == "started_during_snapshot"
    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_picks").fetchone()[0] == 0


def test_player_chart_multi_without_player_ids_live_and_replay(tmp_path: Path) -> None:
    """Multi-teammate WOWY filter excludes games where ANY teammate played (live) or requires ALL min=0 (replay)."""
    from nba_stats.data.historical_context import HistoryBoundary

    db_path = tmp_path / "multi_wowy_chart.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # G1: 102 played, 101 played, 103 absent (min=0)
        _insert_boxscore(con, game_id="G001", game_date=date(2026, 11, 1), player_id=102, player_name="Jamal Murray", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=34.0, pts=21.0)
        _insert_boxscore(con, game_id="G001", game_date=date(2026, 11, 1), player_id=101, player_name="Nikola Jokic", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=36.0, pts=28.0)
        _insert_boxscore(con, game_id="G001", game_date=date(2026, 11, 1), player_id=103, player_name="Aaron Gordon", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        # G2: 102 played, 101 min=0, 103 played
        _insert_boxscore(con, game_id="G002", game_date=date(2026, 11, 3), player_id=102, player_name="Jamal Murray", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=36.0, pts=26.0)
        _insert_boxscore(con, game_id="G002", game_date=date(2026, 11, 3), player_id=101, player_name="Nikola Jokic", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        _insert_boxscore(con, game_id="G002", game_date=date(2026, 11, 3), player_id=103, player_name="Aaron Gordon", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=31.0, pts=14.0)
        # G3: 102 played, BOTH 101 and 103 recorded min=0 on team 1
        _insert_boxscore(con, game_id="G003", game_date=date(2026, 11, 5), player_id=102, player_name="Jamal Murray", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=39.0, pts=33.0)
        _insert_boxscore(con, game_id="G003", game_date=date(2026, 11, 5), player_id=101, player_name="Nikola Jokic", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        _insert_boxscore(con, game_id="G003", game_date=date(2026, 11, 5), player_id=103, player_name="Aaron Gordon", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        # G4: 102 played, 101 min=0, 103 has no log row at all (live excludes; replay requires recorded 0)
        _insert_boxscore(con, game_id="G004", game_date=date(2026, 11, 7), player_id=102, player_name="Jamal Murray", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=35.0, pts=29.0)
        _insert_boxscore(con, game_id="G004", game_date=date(2026, 11, 7), player_id=101, player_name="Nikola Jokic", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        # G5 (future after boundary): 102 played, both min=0
        _insert_boxscore(con, game_id="G005", game_date=date(2026, 11, 12), player_id=102, player_name="Jamal Murray", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=37.0, pts=31.0)
        _insert_boxscore(con, game_id="G005", game_date=date(2026, 11, 12), player_id=101, player_name="Nikola Jokic", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)
        _insert_boxscore(con, game_id="G005", game_date=date(2026, 11, 12), player_id=103, player_name="Aaron Gordon", team_id=1, team_abbr="DEN", opp_team_id=2, minutes=0.0, pts=0.0)

    svc = OddsService(duckdb_path=db_path)

    # Live mode: G1 (101 played) and G2 (103 played) are excluded; G3, G4, G5 remain
    live_both = svc.get_player_chart_data(
        player_id=102,
        stat="pts",
        line=25.5,
        side="OVER",
        without_player_ids=[101, 103],
    )
    assert live_both["without_player_id"] == 101
    assert live_both["without_player_ids"] == [101, 103]
    assert [g["game_id"] for g in live_both["games"]] == ["G003", "G004", "G005"]
    assert live_both["l10"]["total"] == 3
    assert live_both["l10"]["hits"] == 3

    # Replay mode before 2026-11-10: excludes G5 (future) and G4 (103 lacked recorded min=0) -> only G3
    cutoff = datetime(2026, 11, 10, 12, 0, tzinfo=UTC)
    replay_both = svc.get_player_chart_data(
        player_id=102,
        stat="pts",
        line=25.5,
        side="OVER",
        without_player_ids=[101, 103],
        boundary=HistoryBoundary.build("2026-11-10", cutoff),
    )
    assert replay_both["without_player_ids"] == [101, 103]
    assert [g["game_id"] for g in replay_both["games"]] == ["G003"]
    assert replay_both["l10"]["total"] == 1
    assert replay_both["history_basis"] == "nba_date_approximation"
