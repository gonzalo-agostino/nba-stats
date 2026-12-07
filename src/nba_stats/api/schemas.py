"""API-specific Pydantic request/response schemas."""

from __future__ import annotations

from datetime import date as _date
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from nba_stats.simulator.schemas import (
    OpponentDefenseContext,
    ScenarioRequest,
    ShapDriver,
    SimulationResult,
    StatProjection,
    WowyContext,
)


class TeamItem(BaseModel):
    team_id: int
    abbreviation: str
    full_name: str


class PlayerSearchItem(BaseModel):
    player_id: int
    full_name: str
    team_id: int
    team_abbreviation: str
    pos_group: str
    avg_min_10: float
    avg_pts_10: float


class RosterPlayerItem(BaseModel):
    player_id: int
    player_name: str
    pos_group: str
    ewma_min: float
    ewma_usg: float
    games_played: int


class AskRequest(BaseModel):
    query: str = Field(
        ...,
        min_length=3,
        max_length=1000,
        description="Consulta en lenguaje natural sobre un escenario NBA.",
    )


class AskResponse(BaseModel):
    query: str
    parsed_scenario: ScenarioRequest | None = None
    ml_result: SimulationResult | None = None
    analysis: str | None = None
    verification_passed: bool = False
    clarification_message: str | None = None
    final_response: str


class TeamSimulationRequest(BaseModel):
    rotation_players: tuple[tuple[int, str], ...] | None = Field(default=None, max_length=15)
    complete_rotation: bool = False
    overtime_periods: int = Field(default=0, ge=0, le=10)
    team_id: int
    opponent_team_id: int | None = None
    out_player_ids: list[int] = Field(default_factory=list)
    opponent_out_player_ids: list[int] = Field(default_factory=list)
    is_back_to_back: bool = False
    is_home: bool = True
    limit: int = Field(default=10, ge=1, le=15)
    include_shap: bool = True


class PlayerMarketLine(BaseModel):
    pick_id: str
    stat: str
    bookmaker: str
    line: float
    over_odds: float | None = None
    under_odds: float | None = None
    odds_decimal: float
    odds_source: str = "BOOKMAKER"
    side: str
    base_projected: float
    projected: float
    base_edge: float
    edge: float
    edge_delta: float
    is_unlocked: bool = False


class PositionDvpRank(BaseModel):
    pos_group: str
    pts_allowed: float
    pts_rank: int
    reb_allowed: float
    reb_rank: int
    ast_allowed: float
    ast_rank: int
    grade: str = "NEUTRAL"


class TeamBoxscoreRow(BaseModel):
    player_id: int
    player_name: str
    pos_group: str
    ewma_min: float
    is_out: bool
    injury_status: str | None = None
    injury_note: str | None = None
    min_trend_5_20: float | None = None
    min_std_10: float | None = None
    is_returning: bool = False
    usg_pct_10: float | None = None
    base: StatProjection | None = None
    scenario: StatProjection | None = None
    deltas: StatProjection | None = None
    top_drivers: list[ShapDriver] = Field(default_factory=list)
    minutes_context: dict[str, Any] | None = None
    wowy_analysis: dict[str, Any] | None = None
    wowy: WowyContext | None = None
    market_lines: dict[str, PlayerMarketLine] = Field(default_factory=dict)


class TeamSimulationResponse(BaseModel):
    team_id: int
    team_abbreviation: str
    opponent_team_id: int | None = None
    opponent_abbreviation: str
    is_home: bool
    is_back_to_back: bool
    opponent_defense: OpponentDefenseContext | None = None
    opp_dvp_by_pos: dict[str, PositionDvpRank] = Field(default_factory=dict)
    rotation: dict[str, Any] | None = None
    rows: list[TeamBoxscoreRow] = Field(default_factory=list)


class GameSimulationRequest(BaseModel):
    away_team_id: int
    home_team_id: int
    game_date: str | None = None
    away_out_player_ids: list[int] | None = None
    home_out_player_ids: list[int] | None = None
    auto_apply_injuries: bool = False
    away_b2b: bool = False
    home_b2b: bool = False
    limit: int = Field(default=10, ge=1, le=15)


class GamePaceSummary(BaseModel):
    expected_pace: float
    pace_label: str
    away_pace_10: float
    away_pace_rank: int | None = None
    away_def_rating_10: float
    away_def_rank: int | None = None
    home_pace_10: float
    home_pace_rank: int | None = None
    home_def_rating_10: float
    home_def_rank: int | None = None


class GameOddsSummary(BaseModel):
    bookmaker: str | None = None
    spread_away: float | None = None
    spread_home: float | None = None
    total_points: float | None = None
    implied_away_pts: float | None = None
    implied_home_pts: float | None = None
    blowout_risk: bool = False
    game_script_label: str | None = None
    game_script_tone: str | None = None


class GameEdgeOpportunity(BaseModel):
    pick_id: str
    player_id: int
    player_name: str
    team_abbreviation: str
    opponent_abbreviation: str
    pos_group: str
    injury_status: str | None = None
    stat: str
    bookmaker: str
    line: float
    side: str
    odds_decimal: float
    odds_source: str = "BOOKMAKER"
    base_projected: float
    projected: float
    base_edge: float
    edge: float
    edge_delta: float
    is_unlocked: bool = False


class GameSimulationResponse(BaseModel):
    away: TeamSimulationResponse
    home: TeamSimulationResponse
    pace_summary: GamePaceSummary
    game_date: str | None = None
    has_market_lines: bool = False
    game_odds: GameOddsSummary | None = None
    unlocked_edges: list[GameEdgeOpportunity] = Field(default_factory=list)
    top_game_edges: list[GameEdgeOpportunity] = Field(default_factory=list)
    away_out_player_ids: list[int] = Field(default_factory=list)
    home_out_player_ids: list[int] = Field(default_factory=list)
    injuries_updated_at: str | None = None
    injuries_fallback: bool = False


class ActualGamePickAudit(BaseModel):
    pick_id: str
    player_id: int
    player_name: str
    team_abbreviation: str
    opponent_abbreviation: str
    stat: str
    side: str
    line: float
    odds_decimal: float
    projected_value: float
    edge: float
    actual_value: float | None = None
    proj_error: float | None = None
    status: str
    profit_units: float | None = None
    diagnostic_note: str | None = None


class ActualBoxscorePlayerRow(BaseModel):
    player_id: int
    player_name: str
    pos_group: str
    min: float
    pts: float
    reb: float
    ast: float
    pra: float
    pr: float
    pa: float
    ra: float
    stl: float
    blk: float
    tov: float
    pf: float
    fgm: float
    fga: float
    fg3m: float
    fg3a: float
    ftm: float
    fta: float
    plus_minus: float
    foul_trouble: bool = False
    picks: list[ActualGamePickAudit] = Field(default_factory=list)


class ActualGameAuditSummary(BaseModel):
    total: int = 0
    wins: int = 0
    losses: int = 0
    pushes: int = 0
    voids: int = 0
    pending: int = 0
    win_rate_pct: float | None = None
    net_units: float = 0.0


class ActualGameBoxscoreResponse(BaseModel):
    is_final: bool = False
    game_id: str | None = None
    game_date: str | None = None
    away_team_id: int | None = None
    away_abbreviation: str | None = None
    away_pts: int | None = None
    home_team_id: int | None = None
    home_abbreviation: str | None = None
    home_pts: int | None = None
    margin: int | None = None
    was_blowout: bool = False
    away_rows: list[ActualBoxscorePlayerRow] = Field(default_factory=list)
    home_rows: list[ActualBoxscorePlayerRow] = Field(default_factory=list)
    audit_summary: ActualGameAuditSummary = Field(default_factory=ActualGameAuditSummary)
    picks: list[ActualGamePickAudit] = Field(default_factory=list)


class SlateGameItem(BaseModel):
    game_id: str
    away_team_id: int
    away_abbr: str
    home_team_id: int
    home_abbr: str
    game_status: str
    commence_time_utc: str | None = None
    game_state: str | None = None
    away_b2b: bool = False
    home_b2b: bool = False


class TodaySlateResponse(BaseModel):
    game_date: str
    games: list[SlateGameItem] = Field(default_factory=list)
    fallback: bool = False
    cached: bool = False


class ExplainRequest(ScenarioRequest):
    """Structured request for /api/v1/explain (backward-compatible superset of ScenarioRequest)."""

    game_date: str | None = Field(
        default=None,
        description="Fecha opcional YYYY-MM-DD de la jornada explicada.",
    )
    use_team_context: bool = Field(
        default=False,
        description="Si es True, alinea la proyección con simulate_team() (presupuesto de 240 min del equipo).",
    )
    selected_stat: str | None = Field(
        default=None,
        max_length=16,
        description="Stat enfocada en el tablero (opcional, ej. 'pts', 'pra').",
    )
    selected_line: float | None = Field(
        default=None,
        ge=0.0,
        le=200.0,
        description="Línea de mercado seleccionada en el tablero (opcional).",
    )
    selected_side: Literal["OVER", "UNDER"] | None = Field(
        default=None,
        description="Dirección recomendada en el tablero (opcional).",
    )

    @field_validator("game_date")
    @classmethod
    def _validate_game_date(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        cleaned = v.strip()
        if len(cleaned) != 10:
            raise ValueError("Formato de fecha inválido. Usá YYYY-MM-DD.")
        _date.fromisoformat(cleaned)
        return cleaned


class ExplainResponse(BaseModel):
    ml_result: SimulationResult
    analysis: str
    verification_passed: bool = False
    projection_source: str = "individual"


class PlayerGameLogItem(BaseModel):
    game_id: str
    game_date: str
    opponent_abbreviation: str
    is_home: bool
    wl: str | None = None
    min: float
    pts: float
    reb: float
    ast: float
    pra: float
    stl: float
    blk: float
    tov: float
    pf: float
    fga: float
    fg3a: float
    ftm: float
    fta: float
    plus_minus: float
    usg_pct: float | None = None
    ts_pct: float | None = None


class PlayerSplitsSummary(BaseModel):
    label: str
    games: int
    min: float
    pts: float
    reb: float
    ast: float
    pra: float
    stl: float
    blk: float
    tov: float
    fga: float
    ftm: float


class PlayerProfileResponse(BaseModel):
    player_id: int
    full_name: str
    team_id: int
    team_abbreviation: str
    pos_group: str
    total_games: int
    splits: list[PlayerSplitsSummary] = Field(default_factory=list)
    recent_games: list[PlayerGameLogItem] = Field(default_factory=list)


class ParlayBuildRequest(BaseModel):
    game_date: str | None = None
    game_id: str | None = None
    target_odds: float = Field(default=3.5, ge=1.2, le=100.0)
    exact_legs: bool = False
    locked_pick_ids: list[str] = Field(default_factory=list)
    excluded_pick_ids: list[str] = Field(default_factory=list)
    min_legs: int = Field(default=2, ge=1, le=10)
    max_legs: int = Field(default=5, ge=1, le=10)
    allowed_stats: list[str] | None = None
    require_ml_agrees: bool = True
    exclude_blowout: bool = True
    exclude_dtd: bool = True
    one_per_player: bool = False
    one_per_game: bool = False
    max_results: int = Field(default=3, ge=1, le=5)


class SaveParlayLegInput(BaseModel):
    pick_id: str
    game_id: str | None = None
    game_date: str | None = None
    player_id: int
    player_name: str
    team_abbreviation: str
    opponent_abbreviation: str
    stat: str
    side: str
    line: float
    odds_decimal: float
    odds_source: str | None = None
    ml_projection: float | None = None
    ml_edge: float | None = None
    l10_pct: float | None = None
    conviction_score: int | None = None
    locked: bool = False


class SaveParlayRequest(BaseModel):
    game_date: str
    label: str = "Combinada"
    target_odds: float | None = None
    combined_odds: float = Field(gt=1.0)
    estimated_prob: float | None = Field(default=None, description="Campo legado. El guardado descarta este valor.")
    stake_units: float = Field(default=1.0, gt=0.0, le=100.0)
    legs: list[SaveParlayLegInput] = Field(min_length=1, max_length=15)


class ManualGradePickRequest(BaseModel):
    status: Literal["WIN", "LOSS", "PUSH", "VOID", "PENDING"] | None = None
    actual_value: float | None = Field(default=None, ge=0.0, le=300.0)


class ChatMessageItem(BaseModel):
    role: str = Field(pattern="^(user|assistant)$")
    content: str = Field(min_length=1, max_length=4000)


class ChatRequest(BaseModel):
    messages: list[ChatMessageItem] = Field(min_length=1, max_length=24)
    active_date: str | None = None

    @field_validator("active_date")
    @classmethod
    def _validate_active_date(cls, v: str | None) -> str | None:
        if v is None or not v.strip():
            return None
        cleaned = v.strip()
        if len(cleaned) != 10:
            raise ValueError("Formato de active_date inválido. Usá YYYY-MM-DD.")
        _date.fromisoformat(cleaned)
        return cleaned


class ChatResponse(BaseModel):
    reply: str
    tools_used: list[str] = Field(default_factory=list)
    cards: list[dict[str, Any]] = Field(default_factory=list)
    verification_passed: bool | None = None
    fallback_used: bool = False


class LoginRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


class LoginResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    expires_at: str
    expires_in: int
    role: str = "user"


class AuthStatusResponse(BaseModel):
    auth_required: bool
    authenticated: bool
    role: str | None = None
    expires_at: str | None = None
    configured: bool = True
