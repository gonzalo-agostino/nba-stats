"""Comprehensive Stage D (Fase 0.6d) Paper Trading Temporal Integrity test suite.

Uses synthetic fixtures, isolated temporary DuckDB databases, and mocked providers.
NEVER connects to Hugging Face, ESPN, The Odds API, or production data.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.api.odds import OddsService
from nba_stats.api.paper_trading import (
    PregameEligibilityError,
    evaluate_pregame_eligibility,
    nba_today,
)
from nba_stats.api.parlay import ParlayService, build_parlay_recommendations
from nba_stats.api.schemas import ParlayBuildRequest, SaveParlayLegInput, SaveParlayRequest
from nba_stats.api.security import create_access_token
from nba_stats.config import Settings
from nba_stats.data import migrations
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import StorageManager, StorageTransientError
from nba_stats.data.temporal_integrity import (
    append_paper_trading_exclusions,
    build_exclusion_record,
    evaluate_game_pregame_policy,
)
from nba_stats.simulator.schemas import StatProjection
from tests.test_storage_reliability import InMemoryFakeHFBackend, _build_seed_db

TEST_AUTH_SECRET = "test-stage-d-temporal-integrity-secret-32-chars!!"
TEST_CRON_TOKEN = "test-stage-d-cron-token-24-chars-min!"


def _user_headers(extra: dict[str, str] | None = None) -> dict[str, str]:
    token, _, _ = create_access_token(TEST_AUTH_SECRET, ttl_minutes=60)
    hdrs = {"Authorization": f"Bearer {token}"}
    if extra:
        hdrs.update(extra)
    return hdrs


class _FakeSlate:
    def __init__(self, payload_by_date: dict[str, dict[str, Any]]) -> None:
        self.payload_by_date = payload_by_date
        self.calls = 0

    def get_today_slate(
        self, game_date: str | None = None, force_refresh: bool = False
    ) -> dict[str, Any]:
        self.calls += 1
        key = (game_date or next(iter(self.payload_by_date)))[:10]
        return self.payload_by_date.get(
            key,
            {
                "game_date": key,
                "source": "nba_cdn_live",
                "stale": False,
                "fallback": False,
                "freshness": "fresh",
                "age_seconds": 10.0,
                "games": [],
            },
        )


class _FakeInjuryService:
    def get_injuries(self, force_refresh: bool = False) -> dict[str, Any]:
        return {"by_name": {}, "by_team": {}, "fingerprint": "empty"}


class _FakeSimulator:
    def __init__(self, projected_pts: float = 30.0, run_meta: dict[str, Any] | None = None) -> None:
        self.projected_pts = projected_pts
        self._run_meta = run_meta

    def get_team_roster(self, team_id: int, limit: int = 10) -> list[tuple[int, str, str, float]]:
        if team_id == 1:
            return [(101, "Nikola Jokic", "C", 36.0)]
        return [(201, "LeBron James", "F", 34.0)]

    def get_run_meta(self, payload: Any) -> dict[str, Any] | None:
        return self._run_meta

    def simulate_team(
        self,
        team_id: int,
        opponent_team_id: int,
        out_player_ids: list[int],
        is_back_to_back: bool,
        is_home: bool,
        limit: int = 10,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        proj = StatProjection(
            min=35.0,
            pts=self.projected_pts,
            reb=11.0,
            ast=9.0,
            stl=1.2,
            blk=0.8,
            tov=3.0,
            pf=2.5,
            fga=19.0,
            ftm=5.0,
            pra=self.projected_pts + 20.0,
            pr=self.projected_pts + 11.0,
            pa=self.projected_pts + 9.0,
        )
        if team_id == 1:
            return {
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "is_back_to_back": is_back_to_back,
                "rows": [
                    {
                        "player_id": 101,
                        "player_name": "Nikola Jokic",
                        "pos_group": "C",
                        "is_out": False,
                        "scenario": proj,
                    }
                ],
            }
        return {
            "team_abbreviation": "LAL",
            "opponent_abbreviation": "DEN",
            "is_back_to_back": is_back_to_back,
            "rows": [],
        }


def _seed_prop_line(db_path: Path, game_date: date, line: float = 25.5) -> None:
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        con.execute(
            """
            INSERT OR REPLACE INTO prop_lines (
                game_date, event_id, home_team, away_team, bookmaker,
                player_name, player_name_norm, stat, line, over_odds, under_odds, fetched_at
            ) VALUES (?, 'ev_1', 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel',
                      'Nikola Jokic', 'nikola jokic', 'pts', ?, 1.91, 1.89, TIMESTAMP '2026-11-25 18:00:00')
            """,
            [game_date, line],
        )


def test_centralized_policy_differentiates_all_game_states_cutoff_dst_and_provenance() -> None:
    """Covers scheduled, exact cutoff, started, live, finished, postponed, canceled,
    unknown schedule, ambiguous status, stale data, schedule changes, DST/timezones,
    and insufficient prediction/odds provenance.
    """
    # Winter (EST = UTC-5): 2026-11-25 20:00 EST == 2026-11-26 01:00 UTC
    ref_winter = date(2026, 11, 25)
    tipoff_winter = datetime(2026, 11, 26, 1, 0, 0, tzinfo=UTC)
    base_game = {
        "game_id": "0022600300",
        "game_state": "pre",
        "game_status": "8:00 pm ET",
        "commence_time_utc": tipoff_winter.isoformat(),
        "schedule_source": "nba_cdn_live",
    }

    # 1. Strictly before tipoff (1 second before cutoff) -> eligible
    d_ok = evaluate_game_pregame_policy(
        base_game, ref_date=ref_winter, now_utc=tipoff_winter - timedelta(seconds=1)
    )
    assert d_ok.eligible is True
    assert d_ok.game_state_category == "scheduled"
    assert d_ok.reason == "eligible_pregame"

    # 2. Exact cutoff (now == tipoff) -> NOT eligible
    d_exact = evaluate_game_pregame_policy(base_game, ref_date=ref_winter, now_utc=tipoff_winter)
    assert d_exact.eligible is False
    assert d_exact.game_state_category == "started"
    assert d_exact.reason == "game_already_started"

    # 3. After tipoff -> started
    d_after = evaluate_game_pregame_policy(
        base_game, ref_date=ref_winter, now_utc=tipoff_winter + timedelta(minutes=5)
    )
    assert d_after.eligible is False
    assert d_after.game_state_category == "started"

    # 4. Live game -> live (even if tipoff clock claims future)
    d_live = evaluate_game_pregame_policy(
        {**base_game, "game_state": "in", "game_status": "Q1 08:22"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_live.eligible is False
    assert d_live.game_state_category == "live"
    assert d_live.reason == "game_in_progress"

    # 5. Finished game -> finished
    d_fin = evaluate_game_pregame_policy(
        {**base_game, "game_state": "post", "game_status": "Final (110-104)"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_fin.eligible is False
    assert d_fin.game_state_category == "finished"
    assert d_fin.reason == "game_finished"

    # 6. Postponed game -> postponed
    d_ppd = evaluate_game_pregame_policy(
        {**base_game, "game_state": "postponed", "game_status": "PPD"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_ppd.eligible is False
    assert d_ppd.game_state_category == "postponed"
    assert d_ppd.reason == "game_postponed_or_suspended"

    # 7. Canceled game -> canceled
    d_can = evaluate_game_pregame_policy(
        {**base_game, "status_name": "STATUS_CANCELED", "game_status": "Canceled"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_can.eligible is False
    assert d_can.game_state_category == "canceled"
    assert d_can.reason == "game_canceled"

    # 8. Unknown schedule (missing or naive timestamp without tzinfo) -> unknown_schedule
    d_unk = evaluate_game_pregame_policy(
        {**base_game, "commence_time_utc": None},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_unk.eligible is False
    assert d_unk.game_state_category == "unknown_schedule"
    assert d_unk.reason == "unknown_start_time"

    d_naive = evaluate_game_pregame_policy(
        {**base_game, "commence_time_utc": "2026-11-26T01:00:00"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_naive.eligible is False
    assert d_naive.game_state_category == "unknown_schedule"

    # 9. Ambiguous status (TBD / unrecognized game_state) -> ambiguous_status
    d_tbd = evaluate_game_pregame_policy(
        {**base_game, "game_status": "TBD"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_tbd.eligible is False
    assert d_tbd.game_state_category == "ambiguous_status"
    assert d_tbd.reason == "ambiguous_game_status"

    d_unrec = evaluate_game_pregame_policy(
        {**base_game, "game_state": "mystery_state"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_unrec.eligible is False
    assert d_unrec.game_state_category == "ambiguous_status"

    # 10. Stale / fallback slate data -> stale_status
    d_stale = evaluate_game_pregame_policy(
        base_game,
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
        slate_meta={"stale": True, "freshness": "stale_if_error", "age_seconds": 900.0},
    )
    assert d_stale.eligible is False
    assert d_stale.game_state_category == "stale_status"
    assert d_stale.reason == "stale_schedule_data"

    # 11. Schedule change (rescheduled to next day -> schedule_date_mismatch)
    d_moved = evaluate_game_pregame_policy(
        {**base_game, "commence_time_utc": "2026-11-27T01:00:00Z"},
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(hours=1),
    )
    assert d_moved.eligible is False
    assert d_moved.reason == "schedule_date_mismatch"

    # 12. DST (EDT = UTC-4 in April): 2026-04-10 23:00 EDT == 2026-04-11 03:00 UTC
    # Still maps to NBA schedule date 2026-04-10 (NOT 2026-04-11)
    ref_edt = date(2026, 4, 10)
    tipoff_edt = datetime(2026, 4, 11, 3, 0, 0, tzinfo=UTC)
    now_edt = datetime(2026, 4, 11, 2, 30, 0, tzinfo=UTC)  # 22:30 EDT on 2026-04-10
    d_edt = evaluate_game_pregame_policy(
        {
            "game_id": "0022501200",
            "game_state": "pre",
            "game_status": "11:00 pm ET",
            "commence_time_utc": tipoff_edt.isoformat(),
            "schedule_source": "nba_cdn_live",
        },
        ref_date=ref_edt,
        now_utc=now_edt,
    )
    assert d_edt.eligible is True

    # 13. Prediction & odds provenance checks
    d_late_pred = evaluate_game_pregame_policy(
        base_game,
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(minutes=5),
        prediction_generated_at=tipoff_winter + timedelta(seconds=1),
    )
    assert d_late_pred.eligible is False
    assert d_late_pred.reason == "prediction_generated_after_cutoff"

    d_missing_pred = evaluate_game_pregame_policy(
        base_game,
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(minutes=5),
        require_prediction_provenance=True,
        prediction_generated_at=None,
    )
    assert d_missing_pred.eligible is False
    assert d_missing_pred.reason == "insufficient_prediction_provenance"

    d_bad_odds = evaluate_game_pregame_policy(
        base_game,
        ref_date=ref_winter,
        now_utc=tipoff_winter - timedelta(minutes=5),
        require_odds_provenance=True,
        odds_provenance_status="cached_without_capture",
    )
    assert d_bad_odds.eligible is False
    assert d_bad_odds.reason == "insufficient_odds_provenance"

    # Legacy tuple wrapper stays backwards-compatible
    assert evaluate_pregame_eligibility(
        base_game, ref_date=ref_winter, now_utc=tipoff_winter - timedelta(minutes=1)
    ) == (True, "eligible_pregame")


def test_snapshot_audits_exclusions_idempotently_and_checks_prediction_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """snapshot_and_track_picks blocks ineligible games & late predictions, persists audit rows
    idempotently (0 duplicates on retries), and spends 0 paid API credits.
    """
    db_path = tmp_path / "snap_stage_d.duckdb"
    ref_date = date(2026, 11, 25)
    tipoff_ok = datetime(2026, 11, 26, 1, 0, 0, tzinfo=UTC)
    tipoff_started = datetime(2026, 11, 25, 22, 0, 0, tzinfo=UTC)
    now_eval = datetime(2026, 11, 25, 23, 0, 0, tzinfo=UTC)
    _seed_prop_line(db_path, game_date=ref_date, line=25.5)

    svc = OddsService(duckdb_path=db_path, api_key=None)
    monkeypatch.setattr(svc, "fetch_and_cache_game_odds", lambda target_date, force_refresh=False: 0)
    monkeypatch.setattr(svc, "fetch_and_cache_lines", lambda target_date, markets, force_refresh=False: (1, True))
    monkeypatch.setattr(svc, "_fetch_events", lambda: (_ for _ in ()).throw(AssertionError("0 paid calls")))

    slate = _FakeSlate(
        {
            ref_date.isoformat(): {
                "game_date": ref_date.isoformat(),
                "source": "nba_cdn_live",
                "stale": False,
                "fallback": False,
                "freshness": "fresh",
                "age_seconds": 12.0,
                "games": [
                    {
                        "game_id": "0022600401",
                        "away_team_id": 2,
                        "home_team_id": 1,
                        "away_abbr": "LAL",
                        "home_abbr": "DEN",
                        "game_status": "Scheduled",
                        "game_state": "pre",
                        "commence_time_utc": tipoff_started.isoformat(),
                        "schedule_source": "nba_cdn_live",
                    },
                    {
                        "game_id": "0022600402",
                        "away_team_id": 4,
                        "home_team_id": 3,
                        "away_abbr": "BOS",
                        "home_abbr": "NYK",
                        "game_status": "Canceled",
                        "game_state": "canceled",
                        "commence_time_utc": tipoff_ok.isoformat(),
                        "schedule_source": "nba_cdn_live",
                    },
                ],
            }
        }
    )

    res1 = svc.snapshot_and_track_picks(
        simulator=_FakeSimulator(),  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        now_utc=now_eval,
    )
    assert res1["picks_registered"] == 0
    assert res1["games_skipped_ineligible"] == 2
    assert res1["exclusions_recorded"] == 2

    # Idempotent retry: MUST NOT create duplicate audit rows!
    res2 = svc.snapshot_and_track_picks(
        simulator=_FakeSimulator(),  # type: ignore[arg-type]
        slate_service=slate,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        now_utc=now_eval,
    )
    assert res2["exclusions_recorded"] == 0

    # Also verify prediction generated_at >= cutoff blocks pick registration and audits prediction_id
    pred_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    slate_eligible = _FakeSlate(
        {
            ref_date.isoformat(): {
                "game_date": ref_date.isoformat(),
                "source": "nba_cdn_live",
                "stale": False,
                "fallback": False,
                "freshness": "fresh",
                "age_seconds": 5.0,
                "games": [
                    {
                        "game_id": "0022600403",
                        "away_team_id": 2,
                        "home_team_id": 1,
                        "away_abbr": "LAL",
                        "home_abbr": "DEN",
                        "game_status": "8:00 pm ET",
                        "game_state": "pre",
                        "commence_time_utc": tipoff_ok.isoformat(),
                        "schedule_source": "nba_cdn_live",
                    }
                ],
            }
        }
    )
    sim_late_pred = _FakeSimulator(
        projected_pts=30.0,
        run_meta={
            "run_id": run_id,
            "generated_at": tipoff_ok + timedelta(seconds=3),
            "prediction_ids": {(101, "pts"): pred_id},
        },
    )
    res3 = svc.snapshot_and_track_picks(
        simulator=sim_late_pred,  # type: ignore[arg-type]
        slate_service=slate_eligible,  # type: ignore[arg-type]
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
        game_date_str=ref_date.isoformat(),
        now_utc=now_eval,
    )
    assert res3["picks_registered"] == 0
    assert res3["exclusions_recorded"] == 1

    with duckdb.connect(str(db_path)) as con:
        rows = con.execute(
            """
            SELECT operation, selection_type, game_id, exclusion_reason, schedule_source, prediction_id
            FROM paper_trading_exclusions
            ORDER BY game_id
            """
        ).fetchall()
        assert len(rows) == 3
        by_gid = {r[2]: r for r in rows}
        assert by_gid["0022600401"][3] == "game_already_started"
        assert by_gid["0022600402"][3] == "game_canceled"
        assert by_gid["0022600403"][1] == "PICK"
        assert by_gid["0022600403"][3] == "prediction_generated_after_cutoff"
        assert str(by_gid["0022600403"][5]) == pred_id


def test_parlay_server_validation_rejects_partial_invalid_locked_and_spoofed_client_requests(
    tmp_path: Path,
) -> None:
    """Server-side validation of POST /api/v1/props/parlays & POST /api/v1/props/build-parlay:
    - Rejects parlay (HTTP 422) if ANY leg is ineligible (live/started/postponed/spoofed future date).
    - Validates locked picks on build-parlay and excludes ineligible locked picks with audit log.
    - Preserves STAT-01/STAT-02 (no unvalidated estimated_prob / EV).
    - Preserves existing historical parlays & idempotent replay after tipoff.
    """
    db_path = tmp_path / "warehouse" / "nba.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    upcoming = nba_today() + timedelta(days=1)
    past = nba_today() - timedelta(days=3)

    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # Seed a finalized historical game in DuckDB to catch client date-spoofing
        con.execute(
            """
            INSERT INTO games VALUES (
                '0022600999', '2026-27', 'Regular Season', ?, 1, 2, 114.0, 108.0
            )
            """,
            [past],
        )
        # Seed a legacy historical parlay that MUST remain untouched
        con.execute(
            """
            INSERT INTO tracked_parlays (
                parlay_id, game_date, label, target_odds, combined_odds, estimated_prob,
                stake_units, legs_json, status, legs_won, legs_lost, legs_void, legs_total,
                effective_odds, profit_units, created_at, graded_at
            ) VALUES (
                'parlay_legacy_001', ?, 'Legacy Historical', 3.5, 3.6, 48.5,
                1.0, '[]', 'WIN', 2, 0, 0, 2, 3.6, 2.6, TIMESTAMP '2026-11-01 18:00:00',
                TIMESTAMP '2026-11-02 05:00:00'
            )
            """,
            [past],
        )

    slate = _FakeSlate(
        {
            upcoming.isoformat(): {
                "game_date": upcoming.isoformat(),
                "source": "nba_cdn_live",
                "stale": False,
                "fallback": False,
                "freshness": "fresh",
                "age_seconds": 5.0,
                "games": [
                    {
                        "game_id": "0022600501",
                        "away_abbr": "LAL",
                        "home_abbr": "DEN",
                        "game_status": "8:00 pm ET",
                        "game_state": "pre",
                        "commence_time_utc": f"{upcoming.isoformat()}T23:30:00Z",
                        "schedule_source": "nba_cdn_live",
                    },
                    {
                        "game_id": "0022600502",
                        "away_abbr": "BOS",
                        "home_abbr": "NYK",
                        "game_status": "Q2 04:10",
                        "game_state": "in",
                        "commence_time_utc": f"{upcoming.isoformat()}T23:30:00Z",
                        "schedule_source": "nba_cdn_live",
                    },
                ],
            }
        }
    )

    odds_mock = MagicMock(spec=OddsService)
    odds_mock.build_prop_board.return_value = {
        "game_date": upcoming.isoformat(),
        "items": [
            {
                "id": f"{upcoming.isoformat()}_101_pts",
                "game_id": "0022600501",
                "game_date": upcoming.isoformat(),
                "player_id": 101,
                "player_name": "Nikola Jokic",
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "stat": "pts",
                "bookmaker": "fanduel",
                "line": 25.5,
                "recommended_side": "OVER",
                "odds_decimal": 1.9,
                "odds_source": "BOOKMAKER",
                "ml_projection": 29.0,
                "ml_edge": 3.5,
                "ml_agrees": True,
                "conviction_score": 85,
                "l10": {"pct": 80.0, "hits": 8, "total": 10},
            },
            {
                "id": f"{upcoming.isoformat()}_202_pts",
                "game_id": "0022600502",  # LIVE game -> ineligible locked pick!
                "game_date": upcoming.isoformat(),
                "player_id": 202,
                "player_name": "Jalen Brunson",
                "team_abbreviation": "NYK",
                "opponent_abbreviation": "BOS",
                "stat": "pts",
                "bookmaker": "fanduel",
                "line": 24.5,
                "recommended_side": "OVER",
                "odds_decimal": 1.9,
                "odds_source": "BOOKMAKER",
                "ml_projection": 27.5,
                "ml_edge": 3.0,
                "ml_agrees": True,
                "conviction_score": 82,
                "l10": {"pct": 70.0, "hits": 7, "total": 10},
            },
        ],
    }

    cfg = Settings(
        nba_stats_data_dir=tmp_path,
        app_env="production",
        auth_token_secret=TEST_AUTH_SECRET,
        auth_password="test-password",
        cron_api_token=TEST_CRON_TOKEN,
        rate_limit_enabled=False,
        auto_sync_enabled=False,
    )
    app = create_app(
        settings=cfg,
        simulator=MagicMock(),
        slate_service=slate,
        odds_service=odds_mock,
        injury_service=_FakeInjuryService(),  # type: ignore[arg-type]
    )

    with TestClient(app) as client:
        # 1. build-parlay with locked pick from LIVE game -> excluded & audited, STAT-01 preserved
        build_resp = client.post(
            "/api/v1/props/build-parlay",
            headers={"X-NBA-Client-Contract": "2"},
            json={
                "game_date": upcoming.isoformat(),
                "target_odds": 3.5,
                "min_legs": 1,
                "max_legs": 2,
                "locked_pick_ids": [f"{upcoming.isoformat()}_202_pts"],
            },
        )
        assert build_resp.status_code == 200
        bbody = build_resp.json()
        assert len(bbody["excluded_locked_picks"]) == 1
        assert bbody["excluded_locked_picks"][0]["reason"] == "game_in_progress"
        for p in bbody["parlays"]:
            assert p["estimated_prob_pct"] is None
            assert p["ev_pct"] is None
            assert p["probability_status"] == "UNAVAILABLE"
            assert all(lg["game_id"] != "0022600502" for lg in p["legs"])

        # 2. save-parlay with 1 valid leg + 1 LIVE leg -> HTTP 422, 0 rows inserted!
        mixed_payload = {
            "game_date": upcoming.isoformat(),
            "label": "Mixed Invalid Parlay",
            "combined_odds": 3.61,
            "estimated_prob": 55.0,
            "stake_units": 1.0,
            "legs": [
                {
                    "pick_id": f"{upcoming.isoformat()}_101_pts",
                    "game_id": "0022600501",
                    "game_date": upcoming.isoformat(),
                    "player_id": 101,
                    "player_name": "Nikola Jokic",
                    "team_abbreviation": "DEN",
                    "opponent_abbreviation": "LAL",
                    "stat": "pts",
                    "side": "OVER",
                    "line": 25.5,
                    "odds_decimal": 1.9,
                    "locked": True,
                },
                {
                    "pick_id": f"{upcoming.isoformat()}_202_pts",
                    "game_id": "0022600502",
                    "game_date": upcoming.isoformat(),
                    "player_id": 202,
                    "player_name": "Jalen Brunson",
                    "team_abbreviation": "NYK",
                    "opponent_abbreviation": "BOS",
                    "stat": "pts",
                    "side": "OVER",
                    "line": 24.5,
                    "odds_decimal": 1.9,
                    "locked": True,
                },
            ],
        }
        r_reject = client.post("/api/v1/props/parlays", json=mixed_payload, headers=_user_headers())
        assert r_reject.status_code == 422
        detail = r_reject.json()["detail"]
        assert detail["code"] == "PREGAME_ELIGIBILITY_VIOLATION"
        assert detail["exclusions"][0]["reason"] == "game_in_progress"

        # 3. Client spoofing future game_date for already-finished DuckDB game_id '0022600999' -> HTTP 422!
        spoof_payload = {
            "game_date": upcoming.isoformat(),
            "label": "Spoofed Future Date",
            "combined_odds": 1.9,
            "stake_units": 1.0,
            "legs": [
                {
                    "pick_id": f"{upcoming.isoformat()}_101_pts",
                    "game_id": "0022600999",
                    "game_date": upcoming.isoformat(),
                    "player_id": 101,
                    "player_name": "Nikola Jokic",
                    "team_abbreviation": "DEN",
                    "opponent_abbreviation": "LAL",
                    "stat": "pts",
                    "side": "OVER",
                    "line": 25.5,
                    "odds_decimal": 1.9,
                }
            ],
        }
        r_spoof = client.post("/api/v1/props/parlays", json=spoof_payload, headers=_user_headers())
        assert r_spoof.status_code == 422
        assert r_spoof.json()["detail"]["exclusions"][0]["reason"] == "game_finished"

        # 4. Valid pre-game parlay succeeds with Idempotency-Key & STAT-01 (estimated_prob=None)
        valid_payload = {
            "game_date": upcoming.isoformat(),
            "label": "Valid Pre-Game Parlay",
            "combined_odds": 1.9,
            "estimated_prob": 61.0,
            "stake_units": 1.0,
            "legs": [mixed_payload["legs"][0]],
        }
        hdrs = _user_headers({"Idempotency-Key": "idem-stage-d-001"})
        r_ok = client.post("/api/v1/props/parlays", json=valid_payload, headers=hdrs)
        assert r_ok.status_code == 200
        # Replay with same Idempotency-Key returns same parlay_id without duplicating
        r_replay = client.post("/api/v1/props/parlays", json=valid_payload, headers=hdrs)
        assert r_replay.status_code == 200
        assert r_replay.json()["parlay_id"] == r_ok.json()["parlay_id"]

    with duckdb.connect(str(db_path)) as con:
        # Legacy parlay 100% preserved including its historical estimated_prob=48.5 & profit_units=2.6
        legacy = con.execute(
            "SELECT estimated_prob, status, profit_units FROM tracked_parlays WHERE parlay_id = 'parlay_legacy_001'"
        ).fetchone()
        assert legacy == (48.5, "WIN", 2.6)
        # New valid parlay has estimated_prob=NULL (STAT-01 preserved) and only 2 total rows exist
        assert con.execute("SELECT count(*) FROM tracked_parlays").fetchone() == (2,)
        assert con.execute(
            "SELECT estimated_prob FROM tracked_parlays WHERE parlay_id <> 'parlay_legacy_001'"
        ).fetchone() == (None,)
        # Exclusion audit recorded build_parlay + save_parlay rejections
        excl_ops = {
            (r[0], r[1])
            for r in con.execute(
                "SELECT operation, exclusion_reason FROM paper_trading_exclusions"
            ).fetchall()
        }
        assert ("build_parlay", "game_in_progress") in excl_ops
        assert ("save_parlay", "game_in_progress") in excl_ops
        assert ("save_parlay", "game_finished") in excl_ops


def test_double_migration_007_and_storage_recovery_for_paper_trading_exclusions(
    tmp_path: Path,
) -> None:
    """Migration 007 is additive & idempotent; paper_trading_exclusions integrates with
    StorageManager manifest, CAS, failed publication recovery, and anti-truncation.
    """
    # 1. Double migration 007
    db_mig = tmp_path / "pre007.duckdb"
    pre_007 = tuple(
        m for m in migrations.MIGRATIONS if m[0] < "007_paper_trading_temporal_integrity"
    )
    with duckdb.connect(str(db_mig)) as con:
        with patch.object(migrations, "MIGRATIONS", pre_007):
            init_schema(con)
        first = migrations.run_migrations(con)
        second = migrations.run_migrations(con)
        assert first == ["007_paper_trading_temporal_integrity"]
        assert second == []
        assert con.execute("SELECT count(*) FROM paper_trading_exclusions").fetchone() == (0,)

    # 2. Failed publication + restart recovery in StorageManager
    seed = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed, include_manifest=True)

    cfg = Settings(
        project_root=tmp_path / "writer",
        nba_stats_data_dir=tmp_path / "writer" / "data",
        app_env="production",
        hf_dataset_repo="test/stage-d-exclusions",
        hf_token="hf_test_token",
        auth_token_secret=TEST_AUTH_SECRET,
        auth_password="test-password",
        cron_api_token=TEST_CRON_TOKEN,
        auto_sync_enabled=False,
        storage_sync_max_retries=0,
        storage_require_remote_durability=True,
    )
    mgr = StorageManager(cfg, backend=remote, sleep_fn=lambda _: None)
    assert mgr.initialize_on_startup().ok

    # Write a local exclusion audit row with repo_id, then fail remote sync
    decision = evaluate_game_pregame_policy(
        {"game_id": "0022600888", "game_state": "postponed", "game_status": "PPD"},
        ref_date=nba_today() + timedelta(days=1),
        now_utc=datetime.now(UTC),
    )
    rec = build_exclusion_record(
        operation="save_parlay",
        selection_type="PARLAY_LEG",
        selection_key="excl_recovery_leg_1",
        decision=decision,
        storage_repo=mgr.repo_id,
        game_id="0022600888",
        game_date=nba_today() + timedelta(days=1),
    )
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert append_paper_trading_exclusions(con, [rec]) == 1
        con.execute("FORCE CHECKPOINT")
    mgr.mark_dirty("paper_trading_exclusions", critical=True)

    remote.fail_commit_queue = [StorageTransientError("remote offline")]
    failed_sync = mgr.sync_to_remote("failed exclusion sync")
    assert failed_sync.durable is False
    assert remote.fetch_manifest().record_counts["paper_trading_exclusions"] == 0

    # Simulate restart -> StorageManager recovers local exclusion row and marks DIRTY
    mgr_restarted = StorageManager(cfg, backend=remote, sleep_fn=lambda _: None)
    assert mgr_restarted.initialize_on_startup().ok
    assert mgr_restarted.has_pending_changes is True

    # Retry sync -> publishes exclusion audit durably to remote manifest
    ok_sync = mgr_restarted.sync_to_remote("recovered exclusion sync")
    assert ok_sync.durable is True
    assert remote.fetch_manifest().record_counts["paper_trading_exclusions"] == 1
    assert not mgr_restarted.has_pending_changes


def test_build_parlay_recommendations_direct_unit_still_compatible() -> None:
    """Direct unit call without games_by_id keeps backwards compatibility and STAT-01."""
    items = [
        {
            "id": "p1",
            "game_id": "G1",
            "player_id": 1,
            "player_name": "A",
            "team_abbreviation": "DEN",
            "opponent_abbreviation": "LAL",
            "stat": "pts",
            "line": 20.5,
            "recommended_side": "OVER",
            "odds_decimal": 1.9,
            "odds_source": "BOOKMAKER",
            "ml_projection": 24.0,
            "ml_edge": 3.5,
            "ml_agrees": True,
            "conviction_score": 80,
            "l10": {"pct": 80.0, "hits": 8, "total": 10},
        }
    ]
    out = build_parlay_recommendations(
        items, ParlayBuildRequest(target_odds=1.9, min_legs=1, max_legs=1, exact_legs=True)
    )
    assert len(out["parlays"]) == 1
    assert out["parlays"][0]["estimated_prob_pct"] is None
    assert "excluded_locked_picks" not in out


def test_parlay_service_without_slate_fails_closed() -> None:
    """Calling ParlayService.save_parlay with enforce_pregame=True and no slate_service fails closed."""
    svc = ParlayService(duckdb_path=Path(":memory:"))
    req = SaveParlayRequest(
        game_date=(nba_today() + timedelta(days=1)).isoformat(),
        label="No Slate Fail Closed",
        combined_odds=1.9,
        stake_units=1.0,
        legs=[
            SaveParlayLegInput(
                pick_id="leg_no_slate",
                game_id="0022600111",
                player_id=101,
                player_name="Nikola Jokic",
                team_abbreviation="DEN",
                opponent_abbreviation="LAL",
                stat="pts",
                side="OVER",
                line=25.5,
                odds_decimal=1.9,
            )
        ],
    )
    with pytest.raises(PregameEligibilityError) as exc_info:
        svc.save_parlay(req, slate_service=None, enforce_pregame=True)
    assert exc_info.value.exclusions[0]["reason"] == "unknown_schedule_source"
