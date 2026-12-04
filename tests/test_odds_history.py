from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from unittest.mock import patch

import duckdb
import pytest

from nba_stats.api.cache_control import get_usage_telemetry
from nba_stats.api.odds import OddsService
from nba_stats.api.paper_trading import nba_today
from nba_stats.data import migrations
from nba_stats.data.odds_history import (
    append_observations,
    latest_observation,
    parse_observations,
    publish_availability,
)
from nba_stats.data.schema import init_schema

MARKET = "player_points"
NOW = datetime(2025, 1, 4, 19, tzinfo=UTC)
CAPTURE = "00000000-0000-0000-0000-000000000001"


def _payload(*quotes):
    return {
        "bookmakers": [
            {
                "key": "fanduel",
                "last_update": "2025-01-04T18:00:00Z",
                "markets": [
                    {
                        "key": MARKET,
                        "outcomes": [
                            {
                                "name": side,
                                "point": line,
                                "price": price,
                                "description": "Test Player",
                                "player_id": "provider-player",
                                "id": f"selection-{i}",
                            }
                            for i, (side, line, price) in enumerate(quotes)
                        ],
                    }
                ],
            }
        ]
    }


def _parsed(capture_id, price=1.91, observed_at=NOW):
    return parse_observations(
        _payload(("Over", 20.5, price)),
        capture_id=capture_id,
        event_id="event",
        observed_at=observed_at,
        storage_repo=None,
    )


def test_history_idempotency_and_inclusive_cutoff():
    with duckdb.connect() as con:
        init_schema(con)
        first = _parsed(CAPTURE)
        OddsService._resolve_observation_players(con, first)
        cutoff = NOW + timedelta(minutes=5)
        assert append_observations(con, first) == {CAPTURE}
        query = {
            "event_id": "event",
            "bookmaker": "fanduel",
            "market": MARKET,
            "side": "OVER",
            "provider_player_id": "provider-player",
            "cutoff": cutoff,
        }
        assert latest_observation(con, **query) is None
        assert publish_availability(con, cutoff, capture_ids=[CAPTURE]) == 1
        assert not append_observations(con, first)
        assert publish_availability(con, cutoff + timedelta(minutes=1), capture_ids=[CAPTURE]) == 0
        original = latest_observation(con, **query)
        assert original["available_at"] == cutoff
        assert original["observed_at"] == NOW
        assert original["bookmaker_updated_at"] < NOW
        assert original["provider_selection_id"] == "selection-0"
        assert original["identity_status"] == "provider_id_only"
        assert latest_observation(con, **(query | {"line": 21.5})) is None

        for suffix, observed, available in [
            (2, NOW, cutoff),  # stable tie-break at the same timestamp
            (3, NOW + timedelta(seconds=1), cutoff + timedelta(microseconds=1)),
            (4, cutoff + timedelta(hours=1), cutoff + timedelta(hours=1)),
        ]:
            rows = _parsed(f"00000000-0000-0000-0000-{suffix:012}", observed_at=observed)
            OddsService._resolve_observation_players(con, rows)
            captures = append_observations(con, rows)
            assert len(captures) == 1
            assert publish_availability(con, available, capture_ids=sorted(captures)) == 1
            assert latest_observation(con, **query) == original
        assert con.execute(
            "SELECT count(*) FROM odds_observations WHERE decimal_price=1.91"
        ).fetchone() == (4,)
        with pytest.raises(ValueError, match="zona horaria"):
            latest_observation(con, **(query | {"cutoff": cutoff.replace(tzinfo=None)}))


def test_reordered_replay_uses_the_same_capture_and_normalizes_times():
    offset = timezone(timedelta(hours=-3))
    payload = _payload(("Over", 20.5, 1.91), ("Under", 22.5, 1.89))
    payload["last_update"] = "2025-01-04T15:00:00-03:00"
    market = payload["bookmakers"][0]["markets"][0]
    market["last_update"] = "2025-01-04T18:00:00"
    market["outcomes"][0]["last_update"] = "invalid"
    market["outcomes"][1]["player_id"] = " "
    args = {
        "capture_id": CAPTURE,
        "event_id": "event",
        "observed_at": NOW.astimezone(offset),
        "storage_repo": None,
    }
    original = parse_observations(payload, **args)
    market["outcomes"].reverse()
    assert parse_observations(payload, **args) == original
    assert all(row["observed_at"].tzinfo is UTC for row in original)
    assert next(row for row in original if row["side"] == "UNDER")["provider_player_id"] is None
    with pytest.raises(ValueError, match="zona horaria"):
        parse_observations(payload, **(args | {"observed_at": NOW.replace(tzinfo=None)}))
    with duckdb.connect() as con:
        init_schema(con)
        OddsService._resolve_observation_players(con, original)
        assert append_observations(con, original) == {CAPTURE}
        assert publish_availability(con, NOW - timedelta(seconds=1), capture_ids=[CAPTURE]) == 0
        with pytest.raises(ValueError, match="zona horaria"):
            publish_availability(con, NOW.replace(tzinfo=None), capture_ids=[CAPTURE])
        assert publish_availability(con, NOW.astimezone(offset), capture_ids=[CAPTURE]) == 1

        market["outcomes"].append(market["outcomes"][0] | {"point": 30.5})
        replay = parse_observations(payload, **args)
        OddsService._resolve_observation_players(con, replay)
        assert not append_observations(con, replay)
        assert con.execute("SELECT count(*) FROM odds_observations").fetchone() == (2,)
        quote = latest_observation(
            con,
            event_id="event",
            bookmaker="fanduel",
            market=MARKET,
            side="OVER",
            cutoff=NOW.astimezone(offset),
            provider_player_id="provider-player",
        )
        assert quote["observed_at"] == quote["available_at"] == NOW
        assert (
            quote["event_updated_at"] == quote["bookmaker_updated_at"] == NOW - timedelta(hours=1)
        )
        assert quote["event_updated_at"].tzinfo is UTC
        assert quote["market_updated_at"] is quote["selection_updated_at"] is None


def test_point_in_time_isolates_identity_and_market_dimensions():
    with duckdb.connect() as con:
        init_schema(con)
        con.execute("""
            INSERT INTO players (player_id, full_name) VALUES
            (1, 'Test Player'), (2, 'Same Name'), (3, 'Same Name')
        """)
        variations = [
            {},
            {"event_id": "other-event"},
            {"bookmaker": "other-book"},
            {"market": "player_assists"},
            {"side": "UNDER"},
            {"line": 22.5},
            {"provider_player_id": "another-player"},
            {"player_name": "Same Name", "provider_player_id": None},
            {"player_name": "Unknown Player", "provider_player_id": None},
            {"provider_player_id": None},
            {"player_name": "Test Player Jr.", "provider_player_id": None},
        ]
        for i, changes in enumerate(variations, 1):
            rows = _parsed(f"00000000-0000-0000-0000-{i:012}", price=1 + i / 10)
            rows[0].update(changes)
            OddsService._resolve_observation_players(con, rows)
            captures = append_observations(con, rows)
            assert (
                publish_availability(con, NOW + timedelta(seconds=i), capture_ids=sorted(captures))
                == 1
            )

        query = {
            "event_id": "event",
            "bookmaker": "fanduel",
            "market": MARKET,
            "side": "OVER",
            "line": 20.5,
            "cutoff": NOW + timedelta(seconds=11),
        }
        assert (
            latest_observation(con, **query, provider_player_id="provider-player")["decimal_price"]
            == 1.1
        )
        assert (
            latest_observation(con, **query, provider_player_id="another-player")["decimal_price"]
            == 1.7
        )
        assert latest_observation(con, **query, player_name="Test Player") is None
        assert latest_observation(con, **query, nba_player_id=1) is None
        assert latest_observation(con, **query, player_name="Same Name") is None
        assert latest_observation(con, **query, player_name="Unknown Player") is None
        assert latest_observation(con, **query, player_name="Test Player Jr.") is None
        assert con.execute("""
            SELECT nba_player_id, identity_status FROM odds_observations WHERE player_name = 'Test Player Jr.'
        """).fetchone() == (None, "name_only")
        earlier = query | {"cutoff": NOW + timedelta(seconds=6)}
        assert latest_observation(con, **earlier, player_name="Test Player")["decimal_price"] == 1.1
        assert latest_observation(con, **earlier, nba_player_id=1)["decimal_price"] == 1.1
        assert (
            latest_observation(con, **(earlier | {"line": None}), nba_player_id=1)["line"] == 22.5
        )


def test_partial_capture_keeps_each_side_and_legacy_projection(tmp_path: Path):
    path = tmp_path / "test.duckdb"
    today = nba_today()
    service = OddsService(path, api_key="test-key")
    events = [{"id": "event", "commence_time": f"{today}T23:00:00Z"}]
    full = _payload(("Over", 20.5, 1.86), ("Under", 20.5, 1.97))
    full["bookmakers"] += _payload(("Over", 20.5, 1.83))["bookmakers"]
    full["bookmakers"][1]["key"] = "draftkings"
    partial = _payload(("Over", 21.5, 1.88), ("Under", 22.5, 1.94))
    with service._connect_rw() as con:
        con.execute(
            "INSERT INTO players (player_id, full_name) VALUES (1, 'Test Player'), (2, 'Test Player')"
        )
    with (
        patch.object(service, "_fetch_events", return_value=events),
        patch.object(service, "_fetch_event_props", side_effect=[full, partial, partial]) as fetch,
    ):
        assert service.fetch_and_cache_lines(today, (MARKET,)) == (1, False)
        cached = service.get_lines_for_date(today)
        assert service.fetch_and_cache_lines(today, (MARKET,)) == (1, True)
        assert fetch.call_count == 1
        for _ in range(2):
            assert service.fetch_and_cache_lines(today, (MARKET,), force_refresh=True) == (1, True)
        assert fetch.call_count == 3

    assert service.get_lines_for_date(today) == cached
    assert [
        (row["bookmaker"], row["line"], row["over_odds"], row["under_odds"]) for row in cached
    ] == [("fanduel", 20.5, 1.86, 1.97)]
    with duckdb.connect(str(path)) as con:
        assert con.execute("""
            SELECT side, line, decimal_price, count(*) FROM odds_observations
            GROUP BY ALL ORDER BY line, side, decimal_price
        """).fetchall() == [
            ("OVER", 20.5, 1.83, 1),
            ("OVER", 20.5, 1.86, 1),
            ("UNDER", 20.5, 1.97, 1),
            ("OVER", 21.5, 1.88, 2),
            ("UNDER", 22.5, 1.94, 2),
        ]
        assert con.execute(
            "SELECT DISTINCT identity_status, nba_player_id FROM odds_observations"
        ).fetchall() == [("ambiguous_name", None)]


def test_interrupted_request_batch_does_not_commit_earlier_responses(tmp_path: Path) -> None:
    path = tmp_path / "test.duckdb"
    service = OddsService(path, api_key="test-key")
    today = nba_today()
    events = [
        {"id": event_id, "commence_time": f"{today}T23:00:00Z"}
        for event_id in ("first", "second")
    ]
    first_response = _payload(("Over", 20.5, 1.91), ("Under", 20.5, 1.90))
    with (
        patch.object(service, "_fetch_events", return_value=events),
        patch.object(
            service, "_fetch_event_props",
            side_effect=[first_response, RuntimeError("interrupted before commit")],
        ) as fetch,
        pytest.raises(RuntimeError, match="interrupted before commit"),
    ):
        service.fetch_and_cache_lines(today, (MARKET,), force_refresh=True)

    assert fetch.call_count == 2
    with duckdb.connect(str(path)) as con:
        assert con.execute("SELECT count(*) FROM prop_lines").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM odds_observations").fetchone() == (0,)
        assert con.execute("SELECT count(*) FROM odds_capture_availability").fetchone() == (0,)


def test_migration_preserves_previous_data():
    pre_003 = tuple(m for m in migrations.MIGRATIONS if m[0] < "003_odds_observations")
    up_to_003 = tuple(m for m in migrations.MIGRATIONS if m[0] <= "003_odds_observations")
    with duckdb.connect() as con:
        with patch.object(migrations, "MIGRATIONS", pre_003):
            init_schema(con)
        con.execute("""
            INSERT INTO prop_lines VALUES
            ('2025-01-04', 'event', 'Home', 'Away', 'fanduel', 'Test Player',
             'test player', 'pts', 20.5, 1.91, NULL, '2025-01-04 19:00:00')
        """)
        con.execute("""
            INSERT INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker, line,
                side, projected_value, edge, odds_decimal, odds_source, created_at
            ) VALUES ('legacy', '2025-01-04', 'game', 1, 'Test Player', 'DEN', 'LAL', 'pts',
                      'fanduel', 20.5, 'OVER', 24.0, 3.5, 1.91, 'UNKNOWN', '2025-01-04 19:00:00')
        """)
        tables = ("tracked_picks", "prop_lines", "schema_migrations")
        before = {table: con.execute(f"SELECT * FROM {table}").fetchall() for table in tables}
        with patch.object(migrations, "MIGRATIONS", up_to_003):
            assert migrations.run_migrations(con) == ["003_odds_observations"]
            assert migrations.run_migrations(con) == []
        for table in tables:
            where = (
                "WHERE version <> '003_odds_observations'" if table == "schema_migrations" else ""
            )
            assert con.execute(f"SELECT * FROM {table} {where}").fetchall() == before[table]
        assert con.execute("SELECT count(*) FROM odds_observations").fetchone() == (0,)


def test_concurrent_refresh_has_one_paid_response_and_one_capture(tmp_path: Path):
    path = tmp_path / "test.duckdb"
    service = OddsService(path, api_key="test-key")
    today = nba_today()
    events = [{"id": "event", "commence_time": f"{today}T23:00:00Z"}]
    leader_started = Event()
    follower_joined = Event()

    def paid_response(*args, **kwargs):
        leader_started.set()
        assert follower_joined.wait(timeout=10)
        return _payload(("Over", 20.5, 1.91), ("Under", 20.5, 1.90))

    with (
        patch.object(service, "_fetch_events", return_value=events),
        patch.object(service, "_fetch_event_props", side_effect=paid_response) as fetch,
        patch.object(
            get_usage_telemetry(),
            "record_deduplicated",
            side_effect=lambda _: follower_joined.set(),
        ),
        ThreadPoolExecutor(max_workers=2) as executor,
    ):
        leader = executor.submit(
            service.fetch_and_cache_lines, today, (MARKET,), force_refresh=True
        )
        assert leader_started.wait(timeout=10)
        follower = executor.submit(
            service.fetch_and_cache_lines, today, (MARKET,), force_refresh=True
        )
        assert leader.result(timeout=15) == follower.result(timeout=15) == (1, False)
        fetch.assert_called_once_with("event", markets=(MARKET,))

    with duckdb.connect(str(path)) as con:
        assert con.execute(
            "SELECT count(DISTINCT capture_id), count(*) FROM odds_observations"
        ).fetchone() == (1, 2)
