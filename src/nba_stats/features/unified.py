"""Shared batch and pregame construction for the versioned LightGBM feature contract."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

import duckdb
import pandas as pd

from nba_stats.config import FeaturesConfig
from nba_stats.data.historical_context import NBA_ZONE, HistoryBoundary
from nba_stats.features.pipeline import BASE_FEATURE_COLUMNS, build_feature_dataframe
from nba_stats.features.sql_features import compute_base_sql_features

FEATURE_CONTRACT = "nba-pregame-v1"
LEGACY_CONTRACT = "legacy-unversioned"


def config_fingerprint(config: FeaturesConfig) -> str:
    return hashlib.sha256(config.model_dump_json().encode()).hexdigest()


@dataclass(frozen=True)
class PregameContext:
    game_id: str
    boundary: HistoryBoundary
    season: str
    team_id: int
    opponent_id: int | None
    is_home: bool
    players: tuple[tuple[int, str], ...]
    hypothetical_out: Mapping[int, Sequence[int]] | None = None


def training_frame(
    con: duckdb.DuckDBPyConnection,
    config: FeaturesConfig,
    contexts: Sequence[PregameContext] | None = None,
) -> pd.DataFrame:
    """Attach labels only after constructing the observed pregame vectors.

    The all-history batch uses the default NBA-midnight cutoff. Explicit
    schedules use the same bounded build as serving and may set intraday cutoffs.
    """
    _check_config(config)
    if contexts is None:
        frame = build_feature_dataframe(con, config)
        frame["prediction_cutoff"] = (
            pd.to_datetime(frame["game_date"]).dt.tz_localize(NBA_ZONE).dt.tz_convert("UTC")
        )
    else:
        if not contexts or any(not context.players or context.hypothetical_out is not None for context in contexts):
            raise ValueError("Training requires nonempty observed schedules.")
        frame = pd.concat(
            [pregame_frame(con, context, config).reset_index() for context in contexts], ignore_index=True,
        )
        keys = ["game_id", "player_id", "game_date", "team_id", "opp_team_id", "is_home"]
        labels = compute_base_sql_features(con)
        target_cols = [col for col in labels.columns if col.startswith("target_")]
        frame = frame.drop(columns=target_cols).merge(
            labels[[*keys, *target_cols]], on=keys, how="left", validate="one_to_one",
        )
    frame["injury_context_mode"] = "observed"
    frame["feature_contract"] = FEATURE_CONTRACT
    frame["features_config_sha256"] = config_fingerprint(config)
    return frame


def _check_config(config: FeaturesConfig) -> None:
    if config.ewma_span != 10:
        raise ValueError("nba-pregame-v1 requires a 10-game EWMA span.")


def pregame_frame(
    con: duckdb.DuckDBPyConnection, context: PregameContext, config: FeaturesConfig
) -> pd.DataFrame:
    """Use the training SQL with outcome-free rows for one scheduled matchup.

    Keep temporary relations on a dedicated cursor. Caller standings, rosters
    and the actual boxscore of this game never enter the historic input views.
    """
    _check_config(config)
    if not context.players:
        raise ValueError("A scheduled feature build requires at least one player.")
    if len({pid for pid, _ in context.players}) != len(context.players):
        raise ValueError("Duplicate scheduled player IDs.")
    if context.opponent_id == context.team_id:
        raise ValueError("A scheduled matchup requires distinct teams.")
    with con.cursor() as scoped:
        scoped.begin()
        catalog = scoped.execute("SELECT current_database()").fetchone()[0].replace('"', '""')
        for table in ("player_game_logs", "team_game_logs"):
            scoped.execute(f'CREATE TEMP TABLE target_{table} AS SELECT * FROM "{catalog}".main.{table} WHERE FALSE')
            # quote() is not needed for the validated Python date; target game ID
            # is compared via the parameterized target rows.
            scoped.execute(f"""
                CREATE TEMP VIEW {table} AS
                SELECT * FROM "{catalog}".main.{table}
                WHERE game_date < DATE '{context.boundary.before_date.isoformat()}'
                  AND game_id NOT IN (SELECT game_id FROM target_{table})
                UNION ALL SELECT * FROM target_{table}
            """)
        common = (context.game_id, context.season, context.boundary.game_date)
        teams = [(context.team_id, context.is_home, context.opponent_id)]
        if context.opponent_id is not None:
            teams.append((context.opponent_id, not context.is_home, context.team_id))
        scoped.executemany("""
            INSERT INTO target_team_game_logs
                (game_id, season, game_date, team_id, is_home, opp_team_id, season_type)
            VALUES (?, ?, ?, ?, ?, ?, 'Regular Season')
        """, [(*common, *team) for team in teams])
        scoped.executemany("""
            INSERT INTO target_player_game_logs
                (game_id, season, game_date, player_id, player_name, team_id,
                 is_home, opp_team_id, season_type)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'Regular Season')
        """, [
            (*common, player_id, name, context.team_id, context.is_home, context.opponent_id)
            for player_id, name in context.players
        ])
        scoped.execute("CREATE TEMP TABLE feature_cutoffs (game_id VARCHAR, cutoff TIMESTAMPTZ)")
        scoped.execute("INSERT INTO feature_cutoffs VALUES (?, ?)", [
            context.game_id, context.boundary.injury_cutoff,
        ])
        overrides = context.hypothetical_out
        if overrides is not None:
            scoped.execute("CREATE TEMP TABLE feature_out_overrides (game_id VARCHAR, team_id BIGINT, player_id BIGINT)")
            ids = [
                (context.game_id, team_id, player_id)
                for team_id, players in overrides.items()
                for player_id in set(players)
            ]
            if ids:
                scoped.executemany("INSERT INTO feature_out_overrides VALUES (?, ?, ?)", ids)
        frame = build_feature_dataframe(scoped, config)
        frame = frame.loc[frame.game_id == context.game_id].set_index("player_id")
        if not frame.index.is_unique:
            raise ValueError("Duplicate scheduled player IDs.")
        frame["prediction_cutoff"] = context.boundary.injury_cutoff
        frame["feature_contract"] = FEATURE_CONTRACT
        frame["features_config_sha256"] = config_fingerprint(config)
        frame["injury_context_mode"] = "observed" if overrides is None else "hypothetical"
        return frame.reindex([player_id for player_id, _ in context.players])


def model_matrix(frame: pd.DataFrame) -> pd.DataFrame:
    """Return the ordered numeric vector while preserving unknown values."""
    return frame.loc[:, BASE_FEATURE_COLUMNS].astype("float64")


def model_contract(metadata: dict, config: FeaturesConfig) -> str:
    version = metadata.get("feature_contract", LEGACY_CONTRACT)
    if version == LEGACY_CONTRACT:
        return version
    _check_config(config)
    if (
        version != FEATURE_CONTRACT
        or metadata.get("features_config_sha256") != config_fingerprint(config)
        or metadata.get("stage1_features") != BASE_FEATURE_COLUMNS
        or metadata.get("stage2_features") != [*BASE_FEATURE_COLUMNS, "pred_min"]
    ):
        raise ValueError(f"Incompatible LightGBM feature contract: {version!r}.")
    return version
