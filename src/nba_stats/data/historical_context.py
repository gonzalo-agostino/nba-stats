"""Temporal boundaries for warehouse readers with date-only boxscores."""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

import duckdb

from nba_stats.data.injury_history import get_injury_context_as_of

NBA_ZONE = ZoneInfo("America/New_York")


@dataclass(frozen=True)
class HistoryBoundary:
    game_date: date
    cutoff: datetime

    @classmethod
    def build(cls, game_date: str, cutoff: datetime | None) -> "HistoryBoundary":
        day = date.fromisoformat(game_date)
        if cutoff is None:
            cutoff = datetime.combine(day, time.min, NBA_ZONE)
        if cutoff.utcoffset() is None:
            raise ValueError("prediction_cutoff must include a timezone")
        return cls(day, cutoff.astimezone(UTC))

    @property
    def before_date(self) -> date:
        return min(self.game_date, self.cutoff.astimezone(NBA_ZONE).date())

    @property
    def injury_cutoff(self) -> datetime:
        # A replay after the target date cannot consume later injury reports. Without
        # archived tipoff, use the beginning of that date for such a request.
        if self.cutoff.astimezone(NBA_ZONE).date() > self.game_date:
            return datetime.combine(self.game_date, time.min, NBA_ZONE).astimezone(UTC)
        return self.cutoff


def install_date_views(
    con: duckdb.DuckDBPyConnection, boundary: HistoryBoundary, *, hide_positions: bool = True,
    tables: tuple[str, ...] = ("player_game_logs", "team_game_logs"),
) -> None:
    """Scope existing SQL to completed NBA dates in this connection only."""
    catalog = con.execute("SELECT current_database()").fetchone()[0].replace('"', '""')
    for table in tables:
        # The table names are internal and the date was parsed as a datetime.date.
        con.execute(f"""
            CREATE TEMP VIEW {table} AS
            SELECT * FROM "{catalog}".main.{table}
            WHERE game_date < DATE '{boundary.before_date.isoformat()}'
        """)
    if hide_positions:
        con.execute(f"""
            CREATE TEMP VIEW players AS
            SELECT * REPLACE (NULL::VARCHAR AS pos_group) FROM "{catalog}".main.players
        """)


@contextmanager
def warehouse_history(
    connect: Callable[[], duckdb.DuckDBPyConnection],
    boundary: HistoryBoundary | None,
    *,
    hide_positions: bool,
    tables: tuple[str, ...] = ("player_game_logs", "team_game_logs"),
) -> Iterator[duckdb.DuckDBPyConnection]:
    with connect() as con:
        if boundary is not None:
            install_date_views(con, boundary, hide_positions=hide_positions, tables=tables)
        yield con


def confirmed_out_by_team(
    con: duckdb.DuckDBPyConnection, boundary: HistoryBoundary
) -> dict[str, dict[int, str]]:
    """Return confirmed OUT observations. Missing or conflicting evidence stays unknown."""
    tables = {row[0] for row in con.execute("SHOW TABLES").fetchall()}
    if not {"injury_captures", "injury_capture_availability", "injury_observations"} <= tables:
        return {}
    cutoff = boundary.injury_cutoff
    context = get_injury_context_as_of(con, cutoff=cutoff)
    observed = context["observed_at"]
    if (
        context["completeness"] not in {"complete", "partial"}
        or observed is None or observed < cutoff - timedelta(hours=24)
        or (context["provider_updated_at"] is not None and context["provider_updated_at"] > observed)
    ):
        return {}
    by_player: dict[tuple[str, int], list[dict]] = {}
    for row in context["observations"]:
        team = row["team_abbreviation"]
        player = row["nba_player_id"]
        if team and player is not None:
            by_player.setdefault((team, int(player)), []).append(row)
    result: dict[str, dict[int, str]] = {}
    for (team, player), rows in by_player.items():
        if len(rows) != 1:
            continue
        row = rows[0]
        if (
            row["player_name"] and row["status"] == "OUT" and row["observed_at"] <= observed
            and (row["provider_updated_at"] is None or row["provider_updated_at"] <= observed)
        ):
            result.setdefault(team, {})[player] = row["player_name"]
    return result
