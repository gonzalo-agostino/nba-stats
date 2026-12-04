"""Strict anti-data-leakage tests verifying that target-game stats never leak into features."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from uuid import uuid4

import duckdb
import numpy as np
import pandas as pd

from nba_stats.data.historical_context import (
    HistoryBoundary,
    confirmed_out_by_team,
    install_date_views,
)
from nba_stats.data.injury_history import create_injury_history
from nba_stats.data.schema import init_schema
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS, build_feature_dataframe


def _seed_synthetic_warehouse(con: duckdb.DuckDBPyConnection, n_games: int = 12) -> None:
    init_schema(con)
    con.execute(
        """
        INSERT INTO teams VALUES
            (1, 'DEN', 'Denver Nuggets', 'Nuggets', 'Denver', 'CO', 1976),
            (2, 'LAL', 'Los Angeles Lakers', 'Lakers', 'Los Angeles', 'CA', 1948)
        """
    )
    con.execute(
        """
        INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES
            (101, 'Star Center', 'C', 'C', 1, TRUE),
            (102, 'Guard Sidekick', 'G', 'G', 1, TRUE),
            (201, 'Opp Guard', 'G', 'G', 2, TRUE)
        """
    )

    start = date(2025, 11, 1)
    for idx in range(n_games):
        gid = f"G{idx:04d}"
        gdate = start + timedelta(days=idx * 2)
        is_home_1 = idx % 2 == 0
        con.execute(
            """
            INSERT INTO team_game_logs
                (game_id, team_id, season, season_type, game_date, matchup, is_home, opp_team_id,
                 wl, min, pts, reb, ast, fta, off_rating, def_rating, pace)
            VALUES
                (?, 1, '2025-26', 'Regular Season', ?, 'DEN vs. LAL', ?, 2, 'W', 240, ?, 44, 28, 20, 115, 108, 99),
                (?, 2, '2025-26', 'Regular Season', ?, 'LAL @ DEN', ?, 1, 'L', 240, ?, 40, 22, 18, 108, 115, 99)
            """,
            [gid, gdate, is_home_1, 110 + idx, gid, gdate, not is_home_1, 102 + idx],
        )

        # Star Center skips game 5 and game 9 to create WOWY history
        if idx not in (5, 9):
            con.execute(
                """
                INSERT INTO player_game_logs
                    (game_id, player_id, player_name, team_id, team_abbreviation, season, season_type,
                     game_date, matchup, is_home, opp_team_id, wl, min, pts, reb, ast, fga, fta, ftm,
                     usg_pct, ts_pct, ast_pct, reb_pct)
                VALUES (?, 101, 'Star Center', 1, 'DEN', '2025-26', 'Regular Season',
                        ?, 'DEN vs. LAL', ?, 2, 'W', 35.0, 28.0, 12.0, 8.0, 18.0, 6.0, 5.0, 0.31, 0.65, 0.35, 0.20)
                """,
                [gid, gdate, is_home_1],
            )

        # Guard Sidekick plays every game, scoring more when Star Center is out
        sidekick_pts = 26.0 if idx in (5, 9) else 16.0
        sidekick_min = 36.0 if idx in (5, 9) else 30.0
        con.execute(
            """
            INSERT INTO player_game_logs
                (game_id, player_id, player_name, team_id, team_abbreviation, season, season_type,
                 game_date, matchup, is_home, opp_team_id, wl, min, pts, reb, ast, fga, fta, ftm,
                 usg_pct, ts_pct, ast_pct, reb_pct)
            VALUES (?, 102, 'Guard Sidekick', 1, 'DEN', '2025-26', 'Regular Season',
                    ?, 'DEN vs. LAL', ?, 2, 'W', ?, ?, 4.0, 6.0, 14.0, 4.0, 3.0, 0.22, 0.58, 0.24, 0.08)
            """,
            [gid, gdate, is_home_1, sidekick_min, sidekick_pts],
        )
        con.execute(
            """
            INSERT INTO player_game_logs
                (game_id, player_id, player_name, team_id, team_abbreviation, season, season_type,
                 game_date, matchup, is_home, opp_team_id, wl, min, pts, reb, ast, fga, fta, ftm,
                 usg_pct, ts_pct, ast_pct, reb_pct)
            VALUES (?, 201, 'Opp Guard', 2, 'LAL', '2025-26', 'Regular Season',
                    ?, 'LAL @ DEN', ?, 1, 'L', 32.0, 20.0, 5.0, 5.0, 15.0, 5.0, 4.0, 0.25, 0.56, 0.20, 0.10)
            """,
            [gid, gdate, not is_home_1],
        )


def test_no_data_leakage_from_target_game() -> None:
    """Mutating target-game boxscore stats must leave all features for that game 100% unchanged."""
    con1 = duckdb.connect(":memory:")
    con2 = duckdb.connect(":memory:")
    _seed_synthetic_warehouse(con1)
    _seed_synthetic_warehouse(con2)

    # Corrupt all boxscore stats on the final game G0011 in con2
    con2.execute(
        """
        UPDATE player_game_logs
        SET pts = 999.0, reb = 999.0, ast = 999.0, min = 48.0, fga = 999.0, usg_pct = 0.99
        WHERE game_id = 'G0011'
        """
    )
    con2.execute(
        """
        UPDATE team_game_logs
        SET pts = 999.0, pace = 200.0, def_rating = 200.0, off_rating = 200.0
        WHERE game_id = 'G0011'
        """
    )

    df1 = build_feature_dataframe(con1)
    df2 = build_feature_dataframe(con2)

    row1 = df1[(df1["game_id"] == "G0011") & (df1["player_id"] == 102)].iloc[0]
    row2 = df2[(df2["game_id"] == "G0011") & (df2["player_id"] == 102)].iloc[0]

    # Targets MUST differ
    assert row1["target_pts"] != row2["target_pts"]

    # Every single feature MUST be identical
    for col in BASE_FEATURE_COLUMNS:
        v1, v2 = row1[col], row2[col]
        if pd.isna(v1) and pd.isna(v2):
            continue
        assert np.isclose(float(v1), float(v2), atol=1e-9), f"Leakage detected in feature '{col}': {v1} != {v2}"


def _injury(con, observed, available, status="OUT", player_name="Star Center"):
    capture = str(uuid4())
    con.execute(
        """INSERT INTO injury_captures (capture_id, provider, observed_at, completeness)
           VALUES (?, 'espn_injuries', ?, 'complete')""",
        [capture, observed],
    )
    con.execute("INSERT INTO injury_capture_availability VALUES (?, ?)", [capture, available])
    con.execute(
        """INSERT INTO injury_observations
           (capture_id, observation_ordinal, provider, player_name, nba_player_id, identity_status,
            team_abbreviation, status, raw_status, observed_at)
           VALUES (?, 0, 'espn_injuries', ?, 101, 'matched_catalog_name', 'DEN', ?, ?, ?)""",
        [capture, player_name, status, status, observed],
    )


def test_wowy_uses_confirmed_out_and_only_prior_participation() -> None:
    con = duckdb.connect()
    _seed_synthetic_warehouse(con)
    create_injury_history(con)
    for day in (11, 19):
        t = datetime(2025, 11, day, 4, tzinfo=UTC)
        _injury(con, t, t + timedelta(minutes=1))

    def row(game):
        df = build_feature_dataframe(con)
        return df.loc[(df["game_id"] == game) & (df["player_id"] == 102)].iloc[0]

    assert row("G0004")["team_injury_evidence"] == "unknown"
    first = row("G0005")
    assert first["star_teammate_out"] == 1
    assert first["missing_team_minutes"] == 35.0
    assert pd.isna(first["wowy_delta_pts_p36"])
    later = row("G0009")
    assert later["star_teammate_out"] == 1
    assert later["wowy_sample_games"] == 1
    assert later["wowy_delta_pts_p36"] > 0.0
    con.execute("""
        INSERT INTO player_game_logs
        SELECT * REPLACE ('G0009' AS game_id, DATE '2025-11-19' AS game_date)
          FROM player_game_logs WHERE game_id = 'G0008' AND player_id = 101
    """)
    pd.testing.assert_series_equal(row("G0009")[BASE_FEATURE_COLUMNS], later[BASE_FEATURE_COLUMNS], check_names=False)


def test_intraday_late_injury_correction_cannot_rewrite_early_cutoff() -> None:
    con = duckdb.connect()
    create_injury_history(con)
    observed = datetime(2025, 11, 11, 15, tzinfo=UTC)
    early = HistoryBoundary.build("2025-11-11", observed + timedelta(minutes=2))
    late = HistoryBoundary.build("2025-11-11", observed + timedelta(hours=4))
    _injury(con, observed, observed + timedelta(minutes=1))
    assert confirmed_out_by_team(con, early) == {"DEN": {101: "Star Center"}}
    _injury(con, observed + timedelta(minutes=1), observed + timedelta(hours=3), "DTD")
    assert confirmed_out_by_team(con, early) == {"DEN": {101: "Star Center"}}
    assert confirmed_out_by_team(con, late) == {}


def test_same_date_games_cannot_feed_their_siblings() -> None:
    con = duckdb.connect()
    _seed_synthetic_warehouse(con)
    for table in ("player_game_logs", "team_game_logs"):
        con.execute(f"UPDATE {table} SET game_date = DATE '2025-11-23' WHERE game_id = 'G0010'")
    before = build_feature_dataframe(con)
    con.execute("UPDATE player_game_logs SET min = 47, pts = 88 WHERE game_id = 'G0010'")
    con.execute("UPDATE team_game_logs SET pts = 200, pace = 140 WHERE game_id = 'G0010'")
    con.execute("UPDATE players SET pos_group = 'C', team_id = 2 WHERE player_id = 102")
    after = build_feature_dataframe(con)
    pd.testing.assert_frame_equal(
        before.loc[before.game_id == "G0011", BASE_FEATURE_COLUMNS],
        after.loc[after.game_id == "G0011", BASE_FEATURE_COLUMNS],
    )


def test_history_views_exclude_target_day_and_later_transfers() -> None:
    con = duckdb.connect()
    _seed_synthetic_warehouse(con)
    con.execute("UPDATE player_game_logs SET team_id = 2 WHERE player_id = 102 AND game_id = 'G0011'")
    con.execute("UPDATE players SET team_id = 2, pos_group = 'F' WHERE player_id = 102")
    boundary = HistoryBoundary.build("2025-11-21", datetime(2025, 11, 21, 23, tzinfo=UTC))
    install_date_views(con, boundary)
    assert con.execute("""
        SELECT game_id, team_id FROM player_game_logs WHERE player_id = 102
        ORDER BY game_date DESC LIMIT 1
    """).fetchone() == ("G0009", 1)
    assert con.execute("SELECT max(game_date) FROM team_game_logs").fetchone()[0] == date(2025, 11, 19)
    assert con.execute("SELECT pos_group FROM players WHERE player_id = 102").fetchone() == (None,)
