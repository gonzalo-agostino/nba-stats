"""Comprehensive Point-in-Time Injury History test suite (Fase 0.6b).

Uses synthetic fixtures, isolated temporary DuckDB databases, and mocked providers.
NEVER calls ESPN, Hugging Face, or any external network service.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch

import duckdb
import pytest
import requests

from nba_stats.api.injuries import InjuryService
from nba_stats.data import migrations
from nba_stats.data.historical_context import HistoryBoundary, confirmed_out_by_team
from nba_stats.data.injury_history import (
    append_injury_capture,
    build_error_capture,
    extract_espn_team_abbreviations,
    get_injury_context_as_of,
    get_player_injury_status_as_of,
    latest_injury_capture,
    latest_injury_observation,
    parse_injury_capture,
    publish_injury_availability,
    resolve_injury_players,
)
from nba_stats.data.odds_history import (
    append_observations,
    parse_observations,
    publish_availability,
)
from nba_stats.data.schema import init_schema

NOW = datetime(2026, 1, 15, 19, 0, tzinfo=UTC)
CAP_1 = "10000000-0000-0000-0000-000000000001"
CAP_2 = "10000000-0000-0000-0000-000000000002"
CAP_3 = "10000000-0000-0000-0000-000000000003"
CAP_4 = "10000000-0000-0000-0000-000000000004"


def _espn_payload(
    teams: list[tuple[str, list[dict[str, object]]]],
    *,
    timestamp: str | None = "2026-01-15T18:45:00Z",
) -> dict[str, object]:
    payload: dict[str, object] = {
        "injuries": [
            {
                "team": {"abbreviation": abbr},
                "injuries": items,
            }
            for abbr, items in teams
        ]
    }
    if timestamp is not None:
        payload["timestamp"] = timestamp
    return payload


def _item(
    name: str,
    status: str,
    *,
    player_id: str | None = "espn-1",
    comment: str | None = "Left ankle sprain",
    date_str: str | None = "2026-01-15T18:30:00Z",
) -> dict[str, object]:
    athlete: dict[str, object] = {"displayName": name}
    if player_id is not None:
        athlete["id"] = player_id
    out: dict[str, object] = {"athlete": athlete, "status": status}
    if comment is not None:
        out["shortComment"] = comment
    if date_str is not None:
        out["date"] = date_str
    return out


def test_transitions_exact_cutoff_future_and_unconfirmed_exclusion() -> None:
    """State transitions (DTD -> OUT), exact inclusive cutoff, future & unconfirmed exclusion."""
    with duckdb.connect() as con:
        init_schema(con)
        con.execute(
            "INSERT INTO players (player_id, full_name, is_active) VALUES (201, 'Star Player', TRUE)"
        )

        # Capture 1: DTD at T+0, available at T+2m
        cap1, obs1 = parse_injury_capture(
            _espn_payload([("GS", [_item("Star Player", "Questionable", player_id="p-201")])]),
            capture_id=CAP_1,
            observed_at=NOW,
            storage_repo=None,
        )
        resolve_injury_players(con, obs1)
        assert append_injury_capture(con, cap1, obs1) is True

        # Before availability marker is published, Point-in-Time queries MUST exclude capture 1
        t_avail_1 = NOW + timedelta(minutes=2)
        assert latest_injury_capture(con, cutoff=t_avail_1) is None
        assert latest_injury_observation(con, cutoff=t_avail_1, nba_player_id=201) is None

        # Publish availability at T+2m
        assert publish_injury_availability(con, t_avail_1, capture_ids=[CAP_1]) == 1

        # Exact inclusive cutoff returns DTD
        at_exact = latest_injury_observation(con, cutoff=t_avail_1, nba_player_id=201)
        assert at_exact is not None
        assert at_exact["status"] == "DTD"
        assert at_exact["raw_status"] == "Questionable"
        assert at_exact["team_abbreviation"] == "GSW"
        assert at_exact["raw_team_abbreviation"] == "GS"
        assert at_exact["observed_at"] == NOW
        assert at_exact["available_at"] == t_avail_1
        assert at_exact["identity_status"] == "matched_catalog_name"

        # 1 microsecond before availability excludes it
        assert (
            latest_injury_observation(
                con, cutoff=t_avail_1 - timedelta(microseconds=1), nba_player_id=201
            )
            is None
        )

        # Capture 2: transitions to OUT at T+10m, available at T+11m
        t_obs_2 = NOW + timedelta(minutes=10)
        t_avail_2 = NOW + timedelta(minutes=11)
        cap2, obs2 = parse_injury_capture(
            _espn_payload(
                [("GS", [_item("Star Player", "Out", player_id="p-201", comment="Ruled out")])]
            ),
            capture_id=CAP_2,
            observed_at=t_obs_2,
            storage_repo=None,
        )
        resolve_injury_players(con, obs2)
        assert append_injury_capture(con, cap2, obs2) is True
        assert publish_injury_availability(con, t_avail_2, capture_ids=[CAP_2]) == 1

        # Query at T+10m30s still sees DTD (future observation excluded)
        mid = latest_injury_observation(
            con, cutoff=NOW + timedelta(minutes=10, seconds=30), nba_player_id=201
        )
        assert mid is not None
        assert mid["status"] == "DTD"
        assert str(mid["capture_id"]) == CAP_1

        # Query at exact T+11m sees OUT transition
        after = latest_injury_observation(con, cutoff=t_avail_2, nba_player_id=201)
        assert after is not None
        assert after["status"] == "OUT"
        assert after["description"] == "Ruled out"
        assert str(after["capture_id"]) == CAP_2

        # Naive cutoff is rejected
        with pytest.raises(ValueError, match="zona horaria"):
            latest_injury_observation(con, cutoff=t_avail_2.replace(tzinfo=None), nba_player_id=201)


def test_repeated_responses_idempotent_replay_and_utc_normalization() -> None:
    """Distinct repeated responses are both stored; reordered replay of same capture_id is idempotent."""
    offset = timezone(timedelta(hours=-3))
    item_a = _item(
        "Alpha Guard",
        "Out",
        player_id="espn-a",
        comment="Knee soreness",
        date_str="2026-01-15T15:30:00-03:00",
    )
    item_b = _item(
        "Beta Wing",
        "Day-To-Day",
        player_id="espn-b",
        comment=None,
        date_str="2026-01-15T18:30:00",  # naive -> must become None
    )
    payload_1 = _espn_payload(
        [("NY", [item_a, item_b])],
        timestamp="2026-01-15T15:45:00-03:00",
    )
    payload_reordered = _espn_payload(
        [("NY", [item_b, item_a])],
        timestamp="2026-01-15T15:45:00-03:00",
    )

    cap1, obs1 = parse_injury_capture(
        payload_1,
        capture_id=CAP_1,
        observed_at=NOW.astimezone(offset),
        storage_repo=None,
    )
    cap1_replay, obs1_replay = parse_injury_capture(
        payload_reordered,
        capture_id=CAP_1,
        observed_at=NOW,
        storage_repo=None,
    )
    assert cap1 == cap1_replay
    assert obs1 == obs1_replay
    assert cap1["observed_at"] == NOW
    assert cap1["provider_updated_at"] == datetime(2026, 1, 15, 18, 45, tzinfo=UTC)
    by_pid = {row["provider_player_id"]: row for row in obs1}
    assert by_pid["espn-a"]["provider_updated_at"] == datetime(2026, 1, 15, 18, 30, tzinfo=UTC)
    assert by_pid["espn-b"]["provider_updated_at"] is None
    assert by_pid["espn-b"]["description"] is None  # never invented

    with duckdb.connect() as con:
        init_schema(con)
        assert append_injury_capture(con, cap1, obs1) is True
        # Reprocessing same capture_id is idempotent
        assert append_injury_capture(con, cap1_replay, obs1_replay) is False
        assert publish_injury_availability(con, NOW + timedelta(minutes=1), capture_ids=[CAP_1]) == 1
        assert publish_injury_availability(con, NOW + timedelta(minutes=2), capture_ids=[CAP_1]) == 0

        # A second distinct capture repeating the exact same payload MUST be preserved
        cap2, obs2 = parse_injury_capture(
            payload_1,
            capture_id=CAP_2,
            observed_at=NOW + timedelta(minutes=5),
            storage_repo=None,
        )
        assert append_injury_capture(con, cap2, obs2) is True
        assert publish_injury_availability(con, NOW + timedelta(minutes=6), capture_ids=[CAP_2]) == 1

        assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM injury_observations").fetchone() == (4,)

        # Deterministic tie-break when two captures share exact available_at & observed_at
        cap3, obs3 = parse_injury_capture(
            payload_1, capture_id=CAP_3, observed_at=NOW + timedelta(minutes=5), storage_repo=None
        )
        assert append_injury_capture(con, cap3, obs3) is True
        assert publish_injury_availability(con, NOW + timedelta(minutes=6), capture_ids=[CAP_3]) == 1
        chosen = latest_injury_observation(
            con, cutoff=NOW + timedelta(minutes=6), provider_player_id="espn-a"
        )
        assert chosen is not None
        assert str(chosen["capture_id"]) == CAP_2  # CAP_2 < CAP_3 deterministically


def test_absent_player_is_never_inferred_available() -> None:
    """A player disappearing from a later payload is absent/unknown, NEVER AVAILABLE."""
    with duckdb.connect() as con:
        init_schema(con)
        con.execute(
            "INSERT INTO players (player_id, full_name, is_active) VALUES (301, 'Wing Player', TRUE)"
        )

        # Capture 1: Wing Player is OUT
        cap1, obs1 = parse_injury_capture(
            _espn_payload([("LAL", [_item("Wing Player", "Out", player_id="espn-301")])]),
            capture_id=CAP_1,
            observed_at=NOW,
            storage_repo=None,
        )
        resolve_injury_players(con, obs1)
        append_injury_capture(con, cap1, obs1)
        publish_injury_availability(con, NOW + timedelta(minutes=1), capture_ids=[CAP_1])

        # Capture 2: Complete payload for another player; Wing Player is absent
        cap2, obs2 = parse_injury_capture(
            _espn_payload([("BOS", [_item("Other Player", "Out", player_id="espn-999")])]),
            capture_id=CAP_2,
            observed_at=NOW + timedelta(minutes=15),
            storage_repo=None,
        )
        resolve_injury_players(con, obs2)
        append_injury_capture(con, cap2, obs2)
        publish_injury_availability(con, NOW + timedelta(minutes=16), capture_ids=[CAP_2])

        status = get_player_injury_status_as_of(
            con, cutoff=NOW + timedelta(minutes=20), nba_player_id=301
        )
        assert status["availability_state"] == "absent_from_latest_capture"
        assert status["confirmed_available"] is False
        assert status["in_latest_capture"] is False
        assert str(status["latest_capture"]["capture_id"]) == CAP_2
        assert status["latest_observation"] is not None
        assert str(status["latest_observation"]["capture_id"]) == CAP_1
        assert status["latest_observation"]["status"] == "OUT"

        ctx = get_injury_context_as_of(con, cutoff=NOW + timedelta(minutes=20))
        assert ctx["context_status"] == "available"
        assert ctx["absence_semantics"] == "unknown_not_available"
        assert str(ctx["capture_id"]) == CAP_2
        assert len(ctx["observations"]) == 1
        assert ctx["observations"][0]["player_name"] == "Other Player"


def test_partial_empty_malformed_and_timeout_captures_are_distinguished() -> None:
    """Empty, partial, provider_error, and timeout captures are explicitly distinguished."""
    # Partial payload: one valid entry + one malformed entry
    partial_raw = {
        "timestamp": "2026-01-15T19:00:00Z",
        "injuries": [
            {
                "team": {"abbreviation": "MIA"},
                "injuries": [
                    _item("Valid Player", "Out", player_id="p-valid"),
                    {"athlete": {"displayName": "Broken Player"}, "status": ""},  # malformed
                    "not-a-dict",  # malformed
                ],
            }
        ],
    }
    cap_partial, obs_partial = parse_injury_capture(
        partial_raw, capture_id=CAP_1, observed_at=NOW, storage_repo=None
    )
    assert cap_partial["completeness"] == "partial"
    assert cap_partial["observation_count"] == 1
    assert cap_partial["malformed_entry_count"] == 2
    assert len(obs_partial) == 1

    # Empty payload
    cap_empty, obs_empty = parse_injury_capture(
        {"injuries": []}, capture_id=CAP_2, observed_at=NOW + timedelta(minutes=5), storage_repo=None
    )
    assert cap_empty["completeness"] == "empty"
    assert cap_empty["observation_count"] == 0
    assert obs_empty == []

    # Invalid structure -> provider_error
    cap_bad, obs_bad = parse_injury_capture(
        {"unexpected": True},
        capture_id=CAP_3,
        observed_at=NOW + timedelta(minutes=10),
        storage_repo=None,
    )
    assert cap_bad["completeness"] == "provider_error"
    assert obs_bad == []

    # Timeout capture
    cap_to = build_error_capture(
        capture_id=CAP_4,
        observed_at=NOW + timedelta(minutes=15),
        storage_repo=None,
        timed_out=True,
        error_message="Read timed out",
    )
    assert cap_to["completeness"] == "timeout"

    with duckdb.connect() as con:
        init_schema(con)
        for cap, obs, mins in [
            (cap_partial, obs_partial, 1),
            (cap_empty, obs_empty, 6),
            (cap_bad, obs_bad, 11),
            (cap_to, [], 16),
        ]:
            assert append_injury_capture(con, cap, obs) is True
            assert publish_injury_availability(con, NOW + timedelta(minutes=mins), capture_ids=[cap["capture_id"]]) == 1

        ctx_partial = get_injury_context_as_of(con, cutoff=NOW + timedelta(minutes=2))
        assert ctx_partial["context_status"] == "partial"
        assert ctx_partial["completeness"] == "partial"

        ctx_empty = get_injury_context_as_of(con, cutoff=NOW + timedelta(minutes=7))
        assert ctx_empty["context_status"] == "empty_report"
        assert ctx_empty["absence_semantics"] == "unknown_not_available"

        ctx_timeout = get_injury_context_as_of(con, cutoff=NOW + timedelta(minutes=20))
        assert ctx_timeout["context_status"] == "provider_unavailable"
        assert ctx_timeout["completeness"] == "timeout"

        player_on_timeout = get_player_injury_status_as_of(
            con, cutoff=NOW + timedelta(minutes=20), provider_player_id="p-valid"
        )
        assert player_on_timeout["availability_state"] == "unknown_provider_error"
        assert player_on_timeout["confirmed_available"] is False
        assert player_on_timeout["latest_observation"]["player_name"] == "Valid Player"


def test_ambiguous_identities_and_team_isolation_fail_closed() -> None:
    """Ambiguous catalog names never guess nba_player_id and fail closed on name queries."""
    with duckdb.connect() as con:
        init_schema(con)
        con.execute(
            """
            INSERT INTO players (player_id, full_name, is_active) VALUES
                (401, 'Jalen Williams', TRUE),
                (402, 'Jalen Williams', TRUE),
                (403, 'Unique Star', TRUE)
            """
        )
        payload = _espn_payload(
            [
                ("OKC", [_item("Jalen Williams", "Out", player_id="espn-ambig")]),
                ("DEN", [_item("Unique Star", "Questionable", player_id="espn-uniq")]),
                ("LAL", [_item("Unlisted Player", "Out", player_id=None)]),
            ]
        )
        cap, obs = parse_injury_capture(payload, capture_id=CAP_1, observed_at=NOW, storage_repo=None)
        resolve_injury_players(con, obs)
        by_name = {row["player_name"]: row for row in obs}

        assert by_name["Jalen Williams"]["identity_status"] == "ambiguous_name"
        assert by_name["Jalen Williams"]["nba_player_id"] is None
        assert by_name["Unique Star"]["identity_status"] == "matched_catalog_name"
        assert by_name["Unique Star"]["nba_player_id"] == 403
        assert by_name["Unlisted Player"]["identity_status"] == "name_only"
        assert by_name["Unlisted Player"]["nba_player_id"] is None

        append_injury_capture(con, cap, obs)
        publish_injury_availability(con, NOW + timedelta(minutes=1), capture_ids=[CAP_1])

        cutoff = NOW + timedelta(minutes=2)
        # Name lookup fails closed for ambiguous & name_only players
        assert latest_injury_observation(con, cutoff=cutoff, player_name="Jalen Williams") is None
        assert latest_injury_observation(con, cutoff=cutoff, player_name="Unlisted Player") is None
        # Direct provider_player_id lookup still works deterministically
        by_pid = latest_injury_observation(con, cutoff=cutoff, provider_player_id="espn-ambig")
        assert by_pid is not None
        assert by_pid["identity_status"] == "ambiguous_name"
        assert by_pid["nba_player_id"] is None

        # Team context isolation
        assert (
            latest_injury_observation(con, cutoff=cutoff, nba_player_id=403, team_abbreviation="DEN")
            is not None
        )
        assert (
            latest_injury_observation(con, cutoff=cutoff, nba_player_id=403, team_abbreviation="LAL")
            is None
        )


def test_double_migration_idempotency_and_legacy_data_preservation(tmp_path: Path) -> None:
    """Migration 004 is additive, idempotent on double run, and preserves picks & odds history."""
    db_path = tmp_path / "legacy.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        # Simulate pre-004 DB with existing picks and odds_observations
        con.execute("DELETE FROM schema_migrations WHERE version = '004_injury_history'")
        con.execute("DROP TABLE IF EXISTS injury_capture_availability")
        con.execute("DROP TABLE IF EXISTS injury_observations")
        con.execute("DROP TABLE IF EXISTS injury_captures")

        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, game_date, player_id, player_name, team_abbreviation, opponent_abbreviation,
                stat, bookmaker, side, line, odds_decimal, projected_value, edge, status,
                profit_units, created_at, grading_method, odds_source
            ) VALUES (
                'pick-legacy-1', DATE '2026-01-10', 101, 'Legacy Player', 'LAL', 'BOS',
                'pts', 'fanduel', 'OVER', 20.5, 1.91, 23.0, 2.5, 'WIN',
                0.91, TIMESTAMP '2026-01-10 18:00:00', 'AUTO_BOXSCORE', 'THE_ODDS_API'
            )
            """
        )
        odds_rows = parse_observations(
            {
                "bookmakers": [
                    {
                        "key": "fanduel",
                        "markets": [
                            {
                                "key": "player_points",
                                "outcomes": [
                                    {
                                        "name": "Over",
                                        "point": 20.5,
                                        "price": 1.91,
                                        "description": "Legacy Player",
                                        "player_id": "p-legacy",
                                    }
                                ],
                            }
                        ],
                    }
                ]
            },
            capture_id=CAP_1,
            event_id="evt-1",
            observed_at=NOW,
            storage_repo=None,
        )
        for row in odds_rows:
            row["player_name_norm"] = "legacy player"
            row["nba_player_id"] = 101
            row["identity_status"] = "matched_catalog_name"
        append_observations(con, odds_rows)
        publish_availability(con, NOW + timedelta(seconds=1), capture_ids=[CAP_1])

        first_run = migrations.run_migrations(con)
        second_run = migrations.run_migrations(con)
        assert first_run == ["004_injury_history"]
        assert second_run == []

        # Legacy picks and odds history are untouched
        assert con.execute("SELECT count(*), sum(profit_units) FROM tracked_picks").fetchone() == (
            1,
            0.91,
        )
        assert con.execute("SELECT count(*) FROM odds_observations").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM odds_capture_availability").fetchone() == (1,)


def test_service_cache_hits_timeout_provider_count_and_consumer_parity(tmp_path: Path) -> None:
    """InjuryService persists on miss only, never on cache hit, makes 0 extra calls, preserves parity."""
    db_path = tmp_path / "injuries.duckdb"
    payload = _espn_payload(
        [
            (
                "GS",
                [
                    _item("Stephen Curry", "Out", player_id="espn-30", comment="Knee"),
                    _item("Draymond Green", "Questionable", player_id="espn-23", comment="Back"),
                ],
            )
        ]
    )
    dirty_calls: list[str] = []

    svc_plain = InjuryService(ttl_seconds=600, error_backoff_seconds=30)
    svc_hist = InjuryService(
        ttl_seconds=600,
        error_backoff_seconds=30,
        duckdb_path=db_path,
        on_history_commit=lambda: dirty_calls.append("dirty"),
    )

    with (
        patch.object(svc_plain, "_fetch_raw_json", return_value=payload) as fetch_plain,
        patch.object(svc_hist, "_fetch_raw_json", return_value=payload) as fetch_hist,
    ):
        res_plain = svc_plain.get_injuries()
        res_hist = svc_hist.get_injuries()

        # Consumer parity: every contract field (except wall-clock updated_at) is identical
        for key in (
            "by_team",
            "by_name",
            "total_out",
            "total_dtd",
            "fallback",
            "stale",
            "freshness",
            "age_seconds",
            "source",
            "fingerprint",
        ):
            assert res_hist[key] == res_plain[key], f"Parity mismatch on key {key!r}"

        # Cache hits MUST NOT call provider again or create artificial observations
        for _ in range(3):
            hit = svc_hist.get_injuries()
            assert hit["freshness"] == "fresh"
            assert hit["stale"] is False

        assert fetch_plain.call_count == 1
        assert fetch_hist.call_count == 1
        assert len(dirty_calls) == 1

    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM injury_observations").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM injury_capture_availability").fetchone() == (1,)

    # Force refresh with timeout: records timeout capture, preserves stale-if-error cache
    with patch.object(
        svc_hist, "_fetch_raw_json", side_effect=requests.Timeout("ESPN timeout")
    ) as fetch_to:
        stale_res = svc_hist.get_injuries(force_refresh=True)
        assert stale_res["stale"] is True
        assert stale_res["freshness"] == "stale_if_error"
        assert stale_res["total_out"] == 1
        assert fetch_to.call_count == 1

    with duckdb.connect(str(db_path)) as con:
        rows = con.execute(
            "SELECT completeness, observation_count FROM injury_captures ORDER BY observed_at ASC"
        ).fetchall()
        assert rows == [("complete", 2), ("timeout", 0)]
        assert con.execute("SELECT count(*) FROM injury_capture_availability").fetchone() == (2,)


def test_single_flight_deduplicates_concurrent_fetches_into_one_capture(tmp_path: Path) -> None:
    """Concurrent misses share one provider request and persist exactly one capture."""
    db_path = tmp_path / "single_flight.duckdb"
    svc = InjuryService(ttl_seconds=600, duckdb_path=db_path)
    gate = Event()
    payload = _espn_payload([("LAL", [_item("LeBron James", "Out", player_id="espn-23")])])

    def slow_fetch() -> dict[str, object]:
        gate.wait(timeout=5)
        return payload

    with patch.object(svc, "_fetch_raw_json", side_effect=slow_fetch) as fetch:
        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [pool.submit(svc.get_injuries) for _ in range(4)]
            gate.set()
            results = [f.result(timeout=5) for f in futs]

        assert fetch.call_count == 1
        assert all(r["total_out"] == 1 for r in results)

    with duckdb.connect(str(db_path)) as con:
        assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (1,)
        assert con.execute("SELECT count(*) FROM injury_observations").fetchone() == (1,)


def test_live_espn_payload_team_abbreviations_confirmed_out_and_append_only_preservation(
    tmp_path: Path,
) -> None:
    """RISK-07 regression: live ESPN schema lacks team_block['team'] and nests team under athlete.team."""
    now_utc = datetime.now(UTC)
    ts_iso = (now_utc - timedelta(minutes=10)).isoformat()
    item_ts_iso = (now_utc - timedelta(minutes=20)).isoformat()
    live_espn_payload: dict[str, object] = {
        "timestamp": ts_iso,
        "status": "success",
        "injuries": [
            {
                "id": "1",
                "displayName": "Atlanta Hawks",
                "injuries": [
                    {
                        "id": "1001",
                        "status": "Out",
                        "shortComment": "Knee",
                        "date": item_ts_iso,
                        "athlete": {
                            "displayName": "Trae Young",
                            "team": {"id": "1", "abbreviation": "ATL", "displayName": "Atlanta Hawks"},
                        },
                    }
                ],
            },
            {
                "id": "9",
                "displayName": "Golden State Warriors",
                "injuries": [
                    {
                        "id": "1002",
                        "status": "Out",
                        "shortComment": "Ankle",
                        "date": item_ts_iso,
                        "athlete": {
                            "displayName": "Stephen Curry",
                            "team": {"id": "9", "abbreviation": "GS", "displayName": "Golden State Warriors"},
                        },
                    }
                ],
            },
            {
                "id": "3",
                "displayName": "New Orleans Pelicans",
                "injuries": [
                    {
                        "status": "Out",
                        "athlete": {
                            "displayName": "Zion Williamson",
                            "team": {"abbreviation": "NO", "displayName": "New Orleans Pelicans"},
                        },
                    }
                ],
            },
            {
                "id": "18",
                "displayName": "New York Knicks",
                "injuries": [
                    {
                        "status": "Questionable",
                        "athlete": {
                            "displayName": "Jalen Brunson",
                            "team": {"abbreviation": "NY", "displayName": "New York Knicks"},
                        },
                    }
                ],
            },
            {
                "id": "24",
                "displayName": "San Antonio Spurs",
                "injuries": [
                    {
                        "status": "Out",
                        "athlete": {
                            "displayName": "Victor Wembanyama",
                            "team": {"abbreviation": "SA", "displayName": "San Antonio Spurs"},
                        },
                    }
                ],
            },
            {
                "id": "26",
                "displayName": "Utah Jazz",
                "injuries": [
                    {
                        "status": "Out",
                        "athlete": {
                            "displayName": "Lauri Markkanen",
                            "team": {"abbreviation": "UTAH", "displayName": "Utah Jazz"},
                        },
                    }
                ],
            },
            {
                "id": "27",
                "displayName": "Washington Wizards",
                "injuries": [
                    {
                        "status": "Out",
                        "athlete": {
                            "displayName": "Jordan Poole",
                            "team": {"abbreviation": "WSH", "displayName": "Washington Wizards"},
                        },
                    }
                ],
            },
            {
                "id": "12",
                "displayName": "LA Clippers",
                "injuries": [
                    {
                        "status": "Out",
                        "athlete": {
                            "displayName": "Kawhi Leonard",
                            "team": {"displayName": "LA Clippers"},  # no abbreviation -> displayName fallback
                        },
                    }
                ],
            },
        ],
    }

    # Direct precedence & edge-case checks for extract_espn_team_abbreviations
    assert extract_espn_team_abbreviations(
        {"team": {"abbreviation": "BOS"}},
        {"athlete": {"team": {"abbreviation": "NY"}}},
    ) == ("NY", "NYK")
    assert extract_espn_team_abbreviations({"abbreviation": "sa"}, None) == ("SA", "SAS")
    assert extract_espn_team_abbreviations({"displayName": "LA Clippers"}, None) == (None, "LAC")
    assert extract_espn_team_abbreviations({"displayName": "Unknown Franchise"}, None) == (None, None)

    cap, obs = parse_injury_capture(
        live_espn_payload, capture_id=CAP_1, observed_at=NOW, storage_repo=None
    )
    assert cap["completeness"] == "complete"
    assert cap["malformed_entry_count"] == 0
    by_player = {row["player_name"]: row for row in obs}
    assert by_player["Trae Young"]["raw_team_abbreviation"] == "ATL"
    assert by_player["Trae Young"]["team_abbreviation"] == "ATL"
    assert by_player["Stephen Curry"]["raw_team_abbreviation"] == "GS"
    assert by_player["Stephen Curry"]["team_abbreviation"] == "GSW"
    assert by_player["Zion Williamson"]["raw_team_abbreviation"] == "NO"
    assert by_player["Zion Williamson"]["team_abbreviation"] == "NOP"
    assert by_player["Jalen Brunson"]["raw_team_abbreviation"] == "NY"
    assert by_player["Jalen Brunson"]["team_abbreviation"] == "NYK"
    assert by_player["Victor Wembanyama"]["raw_team_abbreviation"] == "SA"
    assert by_player["Victor Wembanyama"]["team_abbreviation"] == "SAS"
    assert by_player["Lauri Markkanen"]["raw_team_abbreviation"] == "UTAH"
    assert by_player["Lauri Markkanen"]["team_abbreviation"] == "UTA"
    assert by_player["Jordan Poole"]["raw_team_abbreviation"] == "WSH"
    assert by_player["Jordan Poole"]["team_abbreviation"] == "WAS"
    # displayName fallback resolves NBA abbr without fabricating raw_team_abbreviation
    assert by_player["Kawhi Leonard"]["raw_team_abbreviation"] is None
    assert by_player["Kawhi Leonard"]["team_abbreviation"] == "LAC"

    # Malformed athlete.team triggers partial completeness while preserving valid team_block fallback
    malformed_cap, malformed_obs = parse_injury_capture(
        {
            "injuries": [
                {
                    "displayName": "Boston Celtics",
                    "injuries": [
                        {
                            "status": "Out",
                            "athlete": {"displayName": "Jaylen Brown", "team": "bad-string"},
                        }
                    ],
                }
            ]
        },
        capture_id=CAP_2,
        observed_at=NOW,
        storage_repo=None,
    )
    assert malformed_cap["completeness"] == "partial"
    assert malformed_cap["malformed_entry_count"] == 1
    assert malformed_obs[0]["team_abbreviation"] == "BOS"
    assert malformed_obs[0]["raw_team_abbreviation"] is None

    # End-to-end DuckDB check: historical NULL rows remain append-only untouched & confirmed_out_by_team resolves
    db_path = tmp_path / "live_espn_history.duckdb"
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
        con.execute(
            """
            INSERT INTO players (player_id, full_name, is_active) VALUES
                (1629027, 'Trae Young', TRUE),
                (201939, 'Stephen Curry', TRUE),
                (1641705, 'Victor Wembanyama', TRUE),
                (202695, 'Kawhi Leonard', TRUE)
            """
        )
        # Seed pre-fix historical capture with team_abbreviation = NULL (must remain untouched)
        old_obs_time = now_utc - timedelta(days=1)
        old_cap = {
            "capture_id": CAP_3,
            "storage_repo": None,
            "provider": "espn_injuries",
            "observed_at": old_obs_time,
            "provider_updated_at": old_obs_time,
            "completeness": "complete",
            "team_count": 1,
            "observation_count": 1,
            "malformed_entry_count": 0,
            "error_message": None,
        }
        old_obs = [
            {
                "capture_id": CAP_3,
                "observation_ordinal": 1,
                "storage_repo": None,
                "provider": "espn_injuries",
                "provider_player_id": None,
                "player_name": "Stephen Curry",
                "player_name_norm": "stephen curry",
                "nba_player_id": 201939,
                "identity_status": "matched_catalog_name",
                "team_abbreviation": None,
                "raw_team_abbreviation": None,
                "status": "OUT",
                "raw_status": "Out",
                "description": "Historical NULL row",
                "observed_at": old_obs_time,
                "provider_updated_at": old_obs_time,
            }
        ]
        assert append_injury_capture(con, old_cap, old_obs) is True
        assert publish_injury_availability(con, old_obs_time + timedelta(seconds=5), capture_ids=[CAP_3]) == 1

        # Append new capture via InjuryService using the live ESPN schema
        svc = InjuryService(ttl_seconds=600, duckdb_path=db_path)
        with patch.object(svc, "_fetch_raw_json", return_value=live_espn_payload):
            svc_res = svc.get_injuries()

        assert "GSW" in svc_res["by_team"]
        assert svc_res["by_team"]["GSW"][0]["player_name"] == "Stephen Curry"
        assert "LAC" in svc_res["by_team"]
        assert svc_res["by_team"]["LAC"][0]["player_name"] == "Kawhi Leonard"
        assert svc_res["by_name"]["stephen curry"]["status"] == "OUT"

        # Historical NULL row is strictly untouched (append-only invariant)
        hist_row = con.execute(
            "SELECT team_abbreviation, raw_team_abbreviation FROM injury_observations WHERE capture_id = ?::UUID",
            [CAP_3],
        ).fetchone()
        assert hist_row == (None, None)

        # Latest capture resolves confirmed_out_by_team correctly for downstream WOWY / unified pipeline
        cutoff = datetime.now(UTC) + timedelta(minutes=1)
        boundary = HistoryBoundary.build(cutoff.date().isoformat(), cutoff)
        confirmed = confirmed_out_by_team(con, boundary)
        assert confirmed.get("ATL") == {1629027: "Trae Young"}
        assert confirmed.get("GSW") == {201939: "Stephen Curry"}
        assert confirmed.get("SAS") == {1641705: "Victor Wembanyama"}
        assert confirmed.get("LAC") == {202695: "Kawhi Leonard"}
