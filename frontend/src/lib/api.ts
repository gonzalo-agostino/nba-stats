import {
  clearAuthSession,
  getStoredAuthToken,
  notifyAuthRequired,
  saveAuthSession,
  subscribeAuthChange,
} from "@/lib/auth";

export interface TeamItem {
  team_id: number;
  abbreviation: string;
  full_name: string;
}

export interface PlayerSearchItem {
  player_id: number;
  full_name: string;
  team_id: number;
  team_abbreviation: string;
  pos_group: string;
  avg_min_10: number;
  avg_pts_10: number;
}

export interface RosterPlayerItem {
  player_id: number;
  player_name: string;
  pos_group: string;
  ewma_min: number;
  ewma_usg: number;
  games_played: number;
}

export interface ScenarioRequest {
  player_name: string;
  opponent_team: string | null;
  out_players: string[];
  opponent_out_players: string[];
  is_back_to_back: boolean;
  rest_days: number | null;
  is_home: boolean;
  target_stats?: string[];
}

export interface StatProjection {
  min: number;
  pts: number;
  reb: number;
  ast: number;
  pra: number;
  pr: number;
  pa: number;
  ra: number;
  stl: number;
  blk: number;
  tov: number;
  pf: number;
  fga: number;
  ftm: number;
}

export interface OpponentDefenseContext {
  team_abbreviation: string;
  def_rating_10: number;
  def_rating_rank: number | null;
  pace_10: number;
  pace_rank: number | null;
  pts_allowed_10: number;
  reb_allowed_10: number;
  ast_allowed_10: number;
  efg_allowed_10: number;
  fg3a_allowed_10: number;
  tov_forced_10: number;
  dvp_pts_10: number | null;
  net_rating_diff: number;
  opp_missing_minutes: number;
  opp_missing_def_stocks: number;
  opp_star_out: boolean;
}

export interface ShapDriver {
  feature: string;
  value: number | null;
  shap_value: number;
  direction: "+" | "-";
}

export interface WowyContext {
  primary_out_player: string;
  sample_games_without: number;
  sample_games_with: number;
  raw_delta_min: number;
  raw_delta_pts: number;
  raw_delta_reb: number;
  raw_delta_ast: number;
  shrunk_delta_min: number;
  shrunk_delta_pts_p36: number;
}

export interface SimulationResult {
  player_id: number;
  player_name: string;
  team_id: number;
  team_abbreviation: string;
  opponent_abbreviation: string;
  is_home: boolean;
  is_back_to_back: boolean;
  rest_days: number;
  out_players_resolved: string[];
  out_players_unresolved: string[];
  opp_out_players_resolved: string[];
  opp_out_players_unresolved: string[];
  missing_team_minutes: number;
  missing_team_usage_pct: number;
  star_teammate_out: boolean;
  base_projection: StatProjection;
  scenario_projection: StatProjection;
  deltas: StatProjection;
  shap_drivers: Record<string, ShapDriver[]>;
  wowy_context: WowyContext | null;
  opponent_defense: OpponentDefenseContext | null;
}

export interface AskResponse {
  query: string;
  parsed_scenario: ScenarioRequest | null;
  ml_result: SimulationResult | null;
  analysis: string | null;
  verification_passed: boolean;
  clarification_message: string | null;
  final_response: string;
}

export interface TeamSimulationRequest {
  team_id: number;
  opponent_team_id: number | null;
  out_player_ids: number[];
  opponent_out_player_ids?: number[];
  is_back_to_back: boolean;
  is_home: boolean;
  limit?: number;
  include_shap?: boolean;
}

export interface PlayerMarketLine {
  pick_id: string;
  stat: string;
  bookmaker: string;
  line: number;
  over_odds: number | null;
  under_odds: number | null;
  odds_decimal: number;
  side: "OVER" | "UNDER" | string;
  base_projected: number;
  projected: number;
  base_edge: number;
  edge: number;
  edge_delta: number;
  is_unlocked: boolean;
}

export interface PositionDvpRank {
  pos_group: string;
  pts_allowed: number;
  pts_rank: number;
  reb_allowed: number;
  reb_rank: number;
  ast_allowed: number;
  ast_rank: number;
  grade: "FAVORABLE" | "DIFICIL" | "NEUTRAL" | string;
}

export interface TeamBoxscoreRow {
  player_id: number;
  player_name: string;
  pos_group: string;
  ewma_min: number;
  is_out: boolean;
  injury_status: "OUT" | "DTD" | null;
  injury_note: string | null;
  min_trend_5_20?: number | null;
  min_std_10?: number | null;
  is_returning?: boolean;
  usg_pct_10?: number | null;
  base: StatProjection | null;
  scenario: StatProjection | null;
  deltas: StatProjection | null;
  top_drivers: ShapDriver[];
  wowy: WowyContext | null;
  market_lines?: Record<string, PlayerMarketLine>;
}

export interface TeamSimulationResponse {
  team_id: number;
  team_abbreviation: string;
  opponent_team_id: number | null;
  opponent_abbreviation: string;
  is_home: boolean;
  is_back_to_back: boolean;
  opponent_defense: OpponentDefenseContext | null;
  opp_dvp_by_pos?: Record<string, PositionDvpRank>;
  rows: TeamBoxscoreRow[];
}

export interface GameSimulationRequest {
  away_team_id: number;
  home_team_id: number;
  game_date?: string | null;
  away_out_player_ids?: number[] | null;
  home_out_player_ids?: number[] | null;
  auto_apply_injuries?: boolean;
  away_b2b?: boolean;
  home_b2b?: boolean;
  limit?: number;
}

export interface GamePaceSummary {
  expected_pace: number;
  pace_label: string;
  away_pace_10: number;
  away_pace_rank: number | null;
  away_def_rating_10: number;
  away_def_rank: number | null;
  home_pace_10: number;
  home_pace_rank: number | null;
  home_def_rating_10: number;
  home_def_rank: number | null;
}

export interface GameOddsSummary {
  bookmaker: string | null;
  spread_away: number | null;
  spread_home: number | null;
  total_points: number | null;
  implied_away_pts: number | null;
  implied_home_pts: number | null;
  blowout_risk: boolean;
  game_script_label?: string | null;
  game_script_tone?: "over" | "under" | "blowout" | "neutral" | string | null;
}

export interface GameEdgeOpportunity {
  pick_id: string;
  player_id: number;
  player_name: string;
  team_abbreviation: string;
  opponent_abbreviation: string;
  pos_group: string;
  injury_status: string | null;
  stat: string;
  bookmaker: string;
  line: number;
  side: "OVER" | "UNDER" | string;
  odds_decimal: number;
  base_projected: number;
  projected: number;
  base_edge: number;
  edge: number;
  edge_delta: number;
  is_unlocked: boolean;
}

export interface GameSimulationResponse {
  away: TeamSimulationResponse;
  home: TeamSimulationResponse;
  pace_summary: GamePaceSummary;
  game_date?: string | null;
  has_market_lines?: boolean;
  game_odds?: GameOddsSummary | null;
  unlocked_edges?: GameEdgeOpportunity[];
  top_game_edges?: GameEdgeOpportunity[];
  away_out_player_ids: number[];
  home_out_player_ids: number[];
  injuries_updated_at: string | null;
  injuries_fallback: boolean;
}

export interface SlateGameItem {
  game_id: string;
  away_team_id: number;
  away_abbr: string;
  home_team_id: number;
  home_abbr: string;
  game_status: string;
  commence_time_utc?: string | null;
  game_state?: string | null;
  away_b2b: boolean;
  home_b2b: boolean;
}

export interface TodaySlateResponse {
  game_date: string;
  games: SlateGameItem[];
  fallback: boolean;
  cached: boolean;
}

export interface ExplainRequest extends ScenarioRequest {
  game_date?: string | null;
  use_team_context?: boolean;
  selected_stat?: string | null;
  selected_line?: number | null;
  selected_side?: "OVER" | "UNDER" | null;
}

export interface ExplainResponse {
  ml_result: SimulationResult;
  analysis: string;
  verification_passed: boolean;
  projection_source?: string;
}

export interface PlayerGameLogItem {
  game_id: string;
  game_date: string;
  opponent_abbreviation: string;
  is_home: boolean;
  wl: string | null;
  min: number;
  pts: number;
  reb: number;
  ast: number;
  pra: number;
  stl: number;
  blk: number;
  tov: number;
  pf: number;
  fga: number;
  fg3a: number;
  ftm: number;
  fta: number;
  plus_minus: number;
  usg_pct: number | null;
  ts_pct: number | null;
}

export interface PlayerSplitsSummary {
  label: string;
  games: number;
  min: number;
  pts: number;
  reb: number;
  ast: number;
  pra: number;
  stl: number;
  blk: number;
  tov: number;
  fga: number;
  ftm: number;
}

export interface PlayerProfileResponse {
  player_id: number;
  full_name: string;
  team_id: number;
  team_abbreviation: string;
  pos_group: string;
  total_games: number;
  splits: PlayerSplitsSummary[];
  recent_games: PlayerGameLogItem[];
}

export function playerHeadshotUrl(playerId: number): string {
  return `https://cdn.nba.com/headshots/nba/latest/260x190/${playerId}.png`;
}

const API_BASE = (import.meta.env.VITE_API_BASE_URL ?? "").replace(/\/+$/, "");

const RETRYABLE_HTTP_STATUS = new Set([502, 503, 504]);

// Process-local in-flight GET deduplication (eliminates StrictMode/mount/concurrent duplicate GETs)
const inflightGets = new Map<string, Promise<unknown>>();
let authSessionEpoch = 0;

export function clearInMemoryApiCache(): void {
  inflightGets.clear();
}

subscribeAuthChange(() => {
  authSessionEpoch += 1;
  clearInMemoryApiCache();
});

function isAbortError(err: unknown): boolean {
  return (
    (typeof DOMException !== "undefined" && err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

function abortableSleep(ms: number, signal?: AbortSignal | null): Promise<void> {
  if (!signal) {
    return new Promise((r) => setTimeout(r, ms));
  }
  if (signal.aborted) {
    return Promise.reject(new DOMException("Aborted", "AbortError"));
  }
  return new Promise((resolve, reject) => {
    const onAbort = () => {
      clearTimeout(timer);
      reject(new DOMException("Aborted", "AbortError"));
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
  });
}

function raceWithSignal<T>(promise: Promise<T>, signal?: AbortSignal | null): Promise<T> {
  if (!signal) return promise;
  if (signal.aborted) {
    return Promise.reject(new DOMException("Aborted", "AbortError"));
  }
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(new DOMException("Aborted", "AbortError"));
    signal.addEventListener("abort", onAbort, { once: true });
    promise.then(
      (val) => {
        signal.removeEventListener("abort", onAbort);
        resolve(val);
      },
      (err) => {
        signal.removeEventListener("abort", onAbort);
        reject(err);
      }
    );
  });
}

const PARLAY_CONTRACT_PATHS = new Set(["/api/v1/props/build-parlay", "/api/v1/chat"]);

async function executeRequestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  const isIdempotentRead =
    method === "GET" ||
    url.startsWith("/api/v1/simulate") ||
    url === "/api/v1/props/build-parlay";
  // Never auto-retry non-idempotent POST/PATCH/DELETE calls (avoids duplicate writes or credit burn)
  const maxAttempts = isIdempotentRead ? 4 : 1;
  const isLoginRequest = url === "/api/v1/auth/login";
  const signal = init?.signal ?? null;
  const requestEpoch = authSessionEpoch;
  const token = isLoginRequest ? null : getStoredAuthToken();
  const sessionIsCurrent = () =>
    authSessionEpoch === requestEpoch && getStoredAuthToken() === token;
  let lastErr: unknown;

  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    if (signal?.aborted || (method === "GET" && !sessionIsCurrent())) {
      throw new DOMException("Aborted", "AbortError");
    }
    try {
      const headers: Record<string, string> = {
        "Content-Type": "application/json",
        ...((init?.headers as Record<string, string> | undefined) ?? {}),
      };
      if (token && !headers.Authorization && !headers.authorization) {
        headers.Authorization = `Bearer ${token}`;
      }

      // The previous API ignores this parameter and already allows the existing request headers.
      const apiPath = PARLAY_CONTRACT_PATHS.has(url) ? `${url}?client_contract=2` : url;
      const res = await fetch(`${API_BASE}${apiPath}`, {
        ...init,
        cache: token || url.startsWith("/api/v1/auth/") ? "no-store" : init?.cache,
        headers,
      });
      if (method === "GET" && !sessionIsCurrent()) {
        throw new DOMException("Aborted", "AbortError");
      }
      if (!res.ok) {
        if (isIdempotentRead && RETRYABLE_HTTP_STATUS.has(res.status) && attempt < maxAttempts) {
          await abortableSleep(attempt * 1800, signal);
          continue;
        }
        let detail = `HTTP ${res.status}`;
        try {
          const body = await res.json();
          if (typeof body?.detail === "string") {
            detail = body.detail;
          } else if (
            body?.detail &&
            typeof body.detail === "object" &&
            !Array.isArray(body.detail) &&
            typeof (body.detail as { message?: unknown }).message === "string"
          ) {
            detail = String((body.detail as { message: string }).message);
          } else if (Array.isArray(body?.detail)) {
            detail = body.detail
              .map((d: { msg?: string; loc?: unknown[] }) =>
                d?.msg ? String(d.msg) : JSON.stringify(d)
              )
              .join(" · ");
          } else if (body?.detail) {
            detail = JSON.stringify(body.detail);
          }
        } catch {
          // ignore non-json error body
        }
        // Guard against late 401 from an old/previous session wiping out a newly established session
        const sessionUnchanged = sessionIsCurrent();
        if (res.status === 401 && !isLoginRequest && sessionUnchanged) {
          clearAuthSession();
          notifyAuthRequired(
            detail || "Sesión expirada o no autenticada. Iniciá sesión para continuar."
          );
        } else if (
          res.status === 403 &&
          !isLoginRequest &&
          sessionUnchanged &&
          !getStoredAuthToken()
        ) {
          notifyAuthRequired(detail || "No tenés permisos para realizar esta acción.");
        }
        throw new Error(detail);
      }
      const data = (await res.json()) as T;
      if (method === "GET" && !sessionIsCurrent()) {
        throw new DOMException("Aborted", "AbortError");
      }
      return data;
    } catch (err) {
      if (isAbortError(err)) {
        throw err;
      }
      lastErr = err;
      const msg = err instanceof Error ? err.message : "";
      const isNetworkErr =
        err instanceof TypeError || /load failed|failed to fetch|network/i.test(msg);
      if (isIdempotentRead && attempt < maxAttempts && isNetworkErr) {
        await abortableSleep(attempt * 1800, signal);
        continue;
      }
      throw err;
    }
  }
  throw lastErr instanceof Error ? lastErr : new Error("Error de conexión con el servidor.");
}

async function requestJson<T>(url: string, init?: RequestInit): Promise<T> {
  const method = (init?.method ?? "GET").toUpperCase();
  if (method !== "GET") {
    return executeRequestJson<T>(url, init);
  }

  const token = getStoredAuthToken();
  const dedupKey = `e${authSessionEpoch}:${token ? "auth" : "pub"}:${url}`;
  const existing = inflightGets.get(dedupKey) as Promise<T> | undefined;
  if (existing) {
    return raceWithSignal(existing, init?.signal);
  }

  // Run the shared GET without binding it to a single caller's AbortSignal so other waiters survive
  const sharedInit: RequestInit | undefined = init ? { ...init, signal: undefined } : undefined;
  const sharedPromise = executeRequestJson<T>(url, sharedInit).finally(() => {
    if (inflightGets.get(dedupKey) === sharedPromise) {
      inflightGets.delete(dedupKey);
    }
  });
  inflightGets.set(dedupKey, sharedPromise);
  return raceWithSignal(sharedPromise, init?.signal);
}

export interface AuthStatusResponse {
  auth_required: boolean;
  authenticated: boolean;
  role: string | null;
  expires_at: string | null;
  configured: boolean;
}

export interface LoginResponse {
  access_token: string;
  token_type: string;
  expires_at: string;
  expires_in: number;
  role: string;
}

export function fetchAuthStatus(): Promise<AuthStatusResponse> {
  return requestJson<AuthStatusResponse>("/api/v1/auth/status");
}

export async function loginSession(password: string): Promise<LoginResponse> {
  const res = await requestJson<LoginResponse>("/api/v1/auth/login", {
    method: "POST",
    body: JSON.stringify({ password }),
  });
  saveAuthSession({
    token: res.access_token,
    expiresAt: res.expires_at,
    role: res.role,
  });
  return res;
}

export async function logoutSession(): Promise<void> {
  try {
    await requestJson<{ status: string }>("/api/v1/auth/logout", {
      method: "POST",
    });
  } catch {
    // Stateless logout: always clear local session even if offline
  } finally {
    clearAuthSession();
  }
}

export interface HealthResponse {
  status: string;
  latest_game_date: string | null;
}

export interface SyncResponse {
  status: string;
  season: string;
  games_ingested: number;
  player_logs_ingested: number;
  latest_game_date: string | null;
  graded_picks?: { graded: number };
  graded_parlays?: { graded: number; legs_graded: number };
  persistence?: PersistenceConfirmation;
}

export function fetchHealth(): Promise<HealthResponse> {
  return requestJson<HealthResponse>("/api/v1/health");
}

export function syncWarehouse(): Promise<SyncResponse> {
  return requestJson<SyncResponse>("/api/v1/sync", { method: "POST" });
}

export function fetchTeams(): Promise<TeamItem[]> {
  return requestJson<TeamItem[]>("/api/v1/teams");
}

export function searchPlayers(
  q: string,
  limit = 10,
  signal?: AbortSignal
): Promise<PlayerSearchItem[]> {
  const params = new URLSearchParams({ q, limit: String(limit) });
  return requestJson<PlayerSearchItem[]>(`/api/v1/players?${params.toString()}`, { signal });
}

export function fetchTeamRoster(teamId: number): Promise<RosterPlayerItem[]> {
  return requestJson<RosterPlayerItem[]>(`/api/v1/teams/${teamId}/roster`);
}

export function runSimulation(
  payload: ScenarioRequest,
  signal?: AbortSignal
): Promise<SimulationResult> {
  return requestJson<SimulationResult>("/api/v1/simulate", {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export function askAgent(query: string): Promise<AskResponse> {
  return requestJson<AskResponse>("/api/v1/ask", {
    method: "POST",
    body: JSON.stringify({ query }),
  });
}

export function simulateTeam(
  payload: TeamSimulationRequest,
  signal?: AbortSignal
): Promise<TeamSimulationResponse> {
  return requestJson<TeamSimulationResponse>("/api/v1/simulate-team", {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export function simulateGame(
  payload: GameSimulationRequest,
  signal?: AbortSignal
): Promise<GameSimulationResponse> {
  return requestJson<GameSimulationResponse>("/api/v1/simulate-game", {
    method: "POST",
    body: JSON.stringify(payload),
    signal,
  });
}

export interface ActualGamePickAudit {
  pick_id: string;
  player_id: number;
  player_name: string;
  team_abbreviation: string;
  opponent_abbreviation: string;
  stat: string;
  side: "OVER" | "UNDER" | string;
  line: number;
  odds_decimal: number;
  projected_value: number;
  edge: number;
  actual_value: number | null;
  proj_error: number | null;
  status: "WIN" | "LOSS" | "PUSH" | "VOID" | "PENDING" | string;
  profit_units: number | null;
  diagnostic_note: string | null;
}

export interface ActualBoxscorePlayerRow {
  player_id: number;
  player_name: string;
  pos_group: string;
  min: number;
  pts: number;
  reb: number;
  ast: number;
  pra: number;
  pr: number;
  pa: number;
  ra: number;
  stl: number;
  blk: number;
  tov: number;
  pf: number;
  fgm: number;
  fga: number;
  fg3m: number;
  fg3a: number;
  ftm: number;
  fta: number;
  plus_minus: number;
  foul_trouble: boolean;
  picks: ActualGamePickAudit[];
}

export interface ActualGameAuditSummary {
  total: number;
  wins: number;
  losses: number;
  pushes: number;
  voids: number;
  pending: number;
  win_rate_pct: number | null;
  net_units: number;
}

export interface ActualGameBoxscoreResponse {
  is_final: boolean;
  game_id: string | null;
  game_date: string | null;
  away_team_id: number | null;
  away_abbreviation: string | null;
  away_pts: number | null;
  home_team_id: number | null;
  home_abbreviation: string | null;
  home_pts: number | null;
  margin: number | null;
  was_blowout: boolean;
  away_rows: ActualBoxscorePlayerRow[];
  home_rows: ActualBoxscorePlayerRow[];
  audit_summary: ActualGameAuditSummary;
  picks: ActualGamePickAudit[];
}

export function fetchActualGameBoxscore(params: {
  gameId?: string | null;
  gameDate?: string | null;
  awayTeamId?: number | null;
  homeTeamId?: number | null;
}): Promise<ActualGameBoxscoreResponse> {
  const sp = new URLSearchParams();
  if (params.gameId) sp.set("game_id", params.gameId);
  if (params.gameDate) sp.set("game_date", params.gameDate);
  if (params.awayTeamId !== null && params.awayTeamId !== undefined) {
    sp.set("away_team_id", String(params.awayTeamId));
  }
  if (params.homeTeamId !== null && params.homeTeamId !== undefined) {
    sp.set("home_team_id", String(params.homeTeamId));
  }
  return requestJson<ActualGameBoxscoreResponse>(
    `/api/v1/games/actual-boxscore?${sp.toString()}`
  );
}

export function fetchTodaySlate(gameDate?: string): Promise<TodaySlateResponse> {
  const query = gameDate ? `?game_date=${encodeURIComponent(gameDate)}` : "";
  return requestJson<TodaySlateResponse>(`/api/v1/slate/today${query}`);
}

export function explainScenario(payload: ExplainRequest): Promise<ExplainResponse> {
  return requestJson<ExplainResponse>("/api/v1/explain", {
    method: "POST",
    body: JSON.stringify(payload),
  });
}

export interface TrackedPickItem {
  pick_id: string;
  game_date: string;
  game_id: string | null;
  player_id: number;
  player_name: string;
  team_abbreviation: string;
  opponent_abbreviation: string;
  stat: string;
  bookmaker: string;
  line: number;
  side: "OVER" | "UNDER";
  odds_decimal: number;
  odds_source?: "BOOKMAKER" | "ESTIMATED_FALLBACK" | "THEORETICAL" | "UNKNOWN" | string;
  projected_value: number;
  edge: number;
  status: "PENDING" | "WIN" | "LOSS" | "PUSH" | "VOID";
  actual_value: number | null;
  profit_units: number | null;
  grading_method?: "AUTO" | "MANUAL" | "UNKNOWN" | string | null;
}

export interface PerformanceBucket {
  label?: string;
  total: number;
  wins: number;
  losses: number;
  pushes: number;
  voids: number;
  pending: number;
  stake_win_loss?: number;
  stake_push?: number;
  stake_settled?: number;
  win_rate_pct: number | null;
  roi_pct: number | null;
  yield_pct?: number | null;
  net_units: number;
}

export interface OddsTransparency {
  bookmaker_count: number;
  estimated_count: number;
  theoretical_count: number;
  unknown_count: number;
  includes_estimated_odds: boolean;
  includes_unknown_odds: boolean;
}

export interface PerformanceSummaryResponse {
  selected_date?: string | null;
  overall: PerformanceBucket;
  by_stat: PerformanceBucket[];
  by_edge_bucket: PerformanceBucket[];
  by_date?: PerformanceBucket[];
  by_odds_source?: PerformanceBucket[];
  odds_transparency?: OddsTransparency;
  requests_remaining: number | null;
  picks: TrackedPickItem[];
}

export interface PropsSnapshotResponse {
  game_date: string;
  games_analyzed: number;
  games_total?: number;
  games_skipped_ineligible?: number;
  skipped_games_reasons?: Record<string, string>;
  lines_available: number;
  lines_from_cache: boolean;
  matched_players: number;
  picks_registered: number;
  picks_skipped_existing?: number;
  picks_candidates?: number;
  requests_remaining: number | null;
  requests_used: number | null;
  shadow_capture?: ShadowCaptureResponse | null;
  persistence?: PersistenceConfirmation;
}

export interface ShadowCaptureResponse {
  captured_runs?: number;
  teams_processed?: number;
  scheduled_games_in_slate?: number;
  eligible_games_in_slate?: number;
  captured_games_count?: number;
  capture_coverage_pct?: number;
  skipped_games?: { game_id: string; reason: string }[];
  reason?: string;
  persistence?: PersistenceConfirmation;
}

export function fetchPropsPerformance(
  limit = 1500,
  gameDate?: string,
  signal?: AbortSignal
): Promise<PerformanceSummaryResponse> {
  const sp = new URLSearchParams({ limit: String(limit) });
  if (gameDate) sp.set("game_date", gameDate);
  return requestJson<PerformanceSummaryResponse>(`/api/v1/props/performance?${sp.toString()}`, {
    signal,
  });
}

export function snapshotDailyProps(
  gameDate?: string,
  forceRefresh = false,
  mode: "saver" | "full" = "saver"
): Promise<PropsSnapshotResponse> {
  const params = new URLSearchParams();
  if (gameDate) params.set("game_date", gameDate);
  if (forceRefresh) params.set("force_refresh", "true");
  params.set("mode", mode);
  const qs = params.toString() ? `?${params.toString()}` : "";
  return requestJson<PropsSnapshotResponse>(`/api/v1/props/snapshot${qs}`, {
    method: "POST",
  });
}

export function gradeTrackedPicks(
  forceRegrade = false,
  gameDate?: string
): Promise<{
  graded: number;
  wins: number;
  losses: number;
  pushes: number;
  voids: number;
  reset_to_pending?: number;
  skipped_manual?: number;
  skipped_unknown?: number;
  synced_logs?: number;
  latest_game_date?: string | null;
  sync_error?: string | null;
}> {
  const sp = new URLSearchParams();
  if (forceRegrade) sp.set("force_regrade", "true");
  if (gameDate) sp.set("game_date", gameDate);
  const qs = sp.toString() ? `?${sp.toString()}` : "";
  return requestJson(`/api/v1/props/grade${qs}`, { method: "POST" });
}

export interface PersistenceConfirmation {
  durable: boolean;
  mode: "remote_confirmed" | "local_only" | "ephemeral_only";
  status: string;
  state: "CLEAN" | "DIRTY" | "SYNCING" | "SYNCED" | "ERROR" | "CONFLICT" | "RECOVERY_REQUIRED";
  operation_id: string;
  local_generation: number;
  synced_generation: number;
  remote_commit_sha?: string | null;
  conflict_detected?: boolean;
  error?: string | null;
}

export interface StorageStatusResponse {
  state: "CLEAN" | "DIRTY" | "SYNCING" | "SYNCED" | "ERROR" | "CONFLICT" | "RECOVERY_REQUIRED";
  recovery_status: string;
  remote_enabled: boolean;
  writes_enabled: boolean;
  has_pending_changes: boolean;
  has_pending_critical_writes: boolean;
  local_generation: number;
  synced_generation: number;
  remote_commit_sha: string | null;
  manifest_present: boolean;
  schema_version: string | null;
  pending_migrations: string[];
  last_sync_at: string | null;
  last_sync_duration_ms: number | null;
  last_snapshot_size_bytes: number | null;
  consecutive_failures: number;
  last_error: string | null;
  conflict_detected: boolean;
}

export function createIdempotencyKey(prefix: string): string {
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 12)}`;
  return `${prefix}_${rand}`.slice(0, 120);
}

export function fetchStorageStatus(signal?: AbortSignal): Promise<StorageStatusResponse> {
  return requestJson<StorageStatusResponse>("/api/v1/storage/status", { signal });
}

export interface UsageStatusResponse {
  metrics_scope: string;
  started_at: string;
  odds_budget?: {
    status: "ok" | "low" | "exhausted" | "unknown";
    requests_remaining: number | null;
    requests_used: number | null;
    last_request_cost: number | null;
    updated_at: string | null;
    min_remaining_threshold: number;
    hard_stop_enabled: boolean;
    rejected_count: number;
    rate_limited_count: number;
  } | null;
  providers: Record<
    string,
    {
      requests: number;
      cache_hits: number;
      cache_misses: number;
      deduplicated: number;
      errors: number;
      timeouts: number;
      stale_served: number;
      rate_limited: number;
      avg_latency_ms: number | null;
      last_updated_at: string | null;
      last_error: string | null;
    }
  >;
  llm: {
    calls: number;
    tool_calls: number;
    retries: number;
    fallbacks: number;
    timeouts: number;
    errors: number;
    avg_duration_ms: number | null;
    calls_with_token_metadata: number;
    input_tokens: number | null;
    output_tokens: number | null;
    total_tokens: number | null;
    models_used: Record<string, number>;
    last_call_at: string | null;
  };
  caches: Record<string, unknown>;
  storage_persistence: {
    scope: string;
    state: string | null;
    remote_enabled: boolean | null;
    last_synced_at: string | null;
    dirty_generation: number | null;
    synced_generation: number | null;
    has_pending_changes: boolean | null;
  };
}

export function fetchUsageStatus(signal?: AbortSignal): Promise<UsageStatusResponse> {
  return requestJson<UsageStatusResponse>("/api/v1/usage/status", { signal });
}

export function triggerStorageSync(): Promise<{
  status: string;
  persistence: PersistenceConfirmation;
}> {
  return requestJson("/api/v1/storage/sync", { method: "POST" });
}

export interface ManualGradePayload {
  status?: "WIN" | "LOSS" | "PUSH" | "VOID" | "PENDING" | null;
  actual_value?: number | null;
}

export function manualGradePick(
  pickId: string,
  payload: ManualGradePayload,
  idempotencyKey?: string
): Promise<TrackedPickItem & { persistence?: PersistenceConfirmation }> {
  return requestJson<TrackedPickItem & { persistence?: PersistenceConfirmation }>(
    `/api/v1/props/picks/${encodeURIComponent(pickId)}/grade`,
    {
      method: "PATCH",
      headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
      body: JSON.stringify(payload),
    }
  );
}

export function manualGradeParlayLeg(
  parlayId: string,
  pickId: string,
  payload: ManualGradePayload,
  idempotencyKey?: string
): Promise<TrackedParlayItem & { persistence?: PersistenceConfirmation }> {
  return requestJson<TrackedParlayItem & { persistence?: PersistenceConfirmation }>(
    `/api/v1/props/parlays/${encodeURIComponent(parlayId)}/legs/${encodeURIComponent(pickId)}/grade`,
    {
      method: "PATCH",
      headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
      body: JSON.stringify(payload),
    }
  );
}

export interface HitRateSummary {
  hits: number;
  total: number;
  pct: number;
  over_hits?: number;
  under_hits?: number;
  pushes?: number;
  decided?: number;
  over_pct?: number;
  under_pct?: number;
  push_pct?: number;
  pct_excluding_push?: number | null;
  avg: number;
  avg_min: number;
}

export interface PropGamePoint {
  game_id: string;
  game_date: string;
  opp_abbr: string;
  is_home: boolean;
  wl: string | null;
  min: number;
  value: number;
  hit: boolean;
  push?: boolean;
}

export interface PropTeammateOption {
  player_id: number;
  player_name: string;
  is_out: boolean;
}

export interface PropBoardItem {
  id: string;
  game_id: string;
  game_date: string;
  player_id: number;
  player_name: string;
  pos_group: string;
  team_id?: number;
  opponent_team_id?: number;
  team_abbreviation: string;
  opponent_abbreviation: string;
  is_home: boolean;
  is_back_to_back: boolean;
  injury_status: "OUT" | "DTD" | null;
  injury_note: string | null;
  team_outs: string[];
  opponent_outs?: string[];
  stat: string;
  bookmaker: string;
  line: number;
  recommended_side: "OVER" | "UNDER";
  odds_decimal: number;
  over_odds: number | null;
  under_odds: number | null;
  ml_projection: number;
  ml_edge: number;
  ml_agrees: boolean;
  conviction_score: number;
  team_spread: number | null;
  game_total: number | null;
  blowout_risk: boolean;
  opp_def_rank: number | null;
  opp_def_rating_10: number | null;
  opp_pace_rank: number | null;
  l5: HitRateSummary;
  l10: HitRateSummary;
  l20: HitRateSummary;
  home_split: HitRateSummary;
  away_split: HitRateSummary;
  games: PropGamePoint[];
  teammates: PropTeammateOption[];
  opponent_players?: PropTeammateOption[];
}

export interface PropBoardGameMeta {
  game_id: string;
  away_team_id?: number;
  home_team_id?: number;
  away_abbr: string;
  home_abbr: string;
  game_status: string;
  away_b2b?: boolean;
  home_b2b?: boolean;
  spread_home?: number | null;
  spread_away?: number | null;
  total_points?: number | null;
  blowout_risk?: boolean;
  away_outs?: string[];
  home_outs?: string[];
  away_dtd?: string[];
  home_dtd?: string[];
}

export interface PropBoardMeta {
  cache_hit?: boolean;
  lines_freshness?: string;
  lines_fetched_at?: string | null;
  lines_age_seconds?: number | null;
  lines_stale?: boolean;
  injuries_freshness?: string;
  injuries_stale?: boolean;
  injuries_age_seconds?: number | null;
  injuries_updated_at?: string | null;
  slate_freshness?: string;
  slate_source?: string | null;
  budget_status?: string;
}

export interface PropBoardResponse {
  game_date: string;
  games: PropBoardGameMeta[];
  total_props: number;
  requests_remaining: number | null;
  items: PropBoardItem[];
  meta?: PropBoardMeta;
}

export interface PlayerChartResponse {
  player_id: number;
  stat: string;
  line: number;
  side: "OVER" | "UNDER";
  without_player_id: number | null;
  without_player_ids?: number[];
  l5: HitRateSummary;
  l10: HitRateSummary;
  l20: HitRateSummary;
  home: HitRateSummary;
  away: HitRateSummary;
  games: PropGamePoint[];
}

export function fetchPropBoard(gameDate?: string, signal?: AbortSignal): Promise<PropBoardResponse> {
  const qs = gameDate ? `?game_date=${encodeURIComponent(gameDate)}` : "";
  return requestJson<PropBoardResponse>(`/api/v1/props/board${qs}`, { signal });
}

export function fetchPlayerChart(
  params: {
    playerId: number;
    stat: string;
    line: number;
    side: "OVER" | "UNDER";
    withoutPlayerId?: number | null;
    withoutPlayerIds?: number[];
    limit?: number;
  },
  signal?: AbortSignal
): Promise<PlayerChartResponse> {
  const sp = new URLSearchParams({
    player_id: String(params.playerId),
    stat: params.stat,
    line: String(params.line),
    side: params.side,
    limit: String(params.limit ?? 20),
  });
  const ids: number[] = [];
  const seen = new Set<number>();
  if (params.withoutPlayerIds) {
    for (const id of params.withoutPlayerIds) {
      if (Number.isFinite(id) && !seen.has(id)) {
        seen.add(id);
        ids.push(id);
      }
    }
  }
  if (params.withoutPlayerId && !seen.has(params.withoutPlayerId)) {
    seen.add(params.withoutPlayerId);
    ids.unshift(params.withoutPlayerId);
  }
  if (ids.length > 0) {
    sp.set("without_player_id", String(ids[0]));
    for (const id of ids) {
      sp.append("without_player_ids", String(id));
    }
  }
  return requestJson<PlayerChartResponse>(`/api/v1/props/player-chart?${sp.toString()}`, {
    signal,
  });
}

export function fetchPlayerProfile(
  playerId: number,
  limit = 15,
  signal?: AbortSignal
): Promise<PlayerProfileResponse> {
  return requestJson<PlayerProfileResponse>(`/api/v1/players/${playerId}/profile?limit=${limit}`, {
    signal,
  });
}

export interface ParlayLeg {
  pick_id: string;
  game_id?: string | null;
  game_date?: string | null;
  player_id: number;
  player_name: string;
  team_abbreviation: string;
  opponent_abbreviation: string;
  is_home?: boolean;
  is_back_to_back?: boolean;
  injury_status?: string | null;
  blowout_risk?: boolean;
  stat: string;
  bookmaker?: string;
  line: number;
  side: "OVER" | "UNDER" | string;
  odds_decimal: number;
  odds_source?: string | null;
  ml_projection: number | null;
  ml_edge: number | null;
  ml_agrees?: boolean;
  l10_pct: number | null;
  l10_hits?: number;
  l10_total?: number;
  conviction_score: number | null;
  locked: boolean;
  status?: "PENDING" | "WIN" | "LOSS" | "PUSH" | "VOID" | string;
  actual_value?: number | null;
  grading_method?: string | null;
  graded_at?: string | null;
}

export interface ParlaySuggestion {
  strategy: string;
  legs: ParlayLeg[];
  num_legs: number;
  combined_odds: number;
  target_odds: number;
  odds_diff: number;
  combined_odds_type?: "THEORETICAL_MULTIPLIED";
  odds_source?: string | null;
  probability_status?: "UNAVAILABLE";
  avg_conviction: number;
  warnings: string[];
}

export interface ParlayBuildRequest {
  game_date?: string;
  game_id?: string | null;
  target_odds: number;
  exact_legs?: boolean;
  locked_pick_ids: string[];
  excluded_pick_ids?: string[];
  min_legs?: number;
  max_legs?: number;
  allowed_stats?: string[] | null;
  require_ml_agrees?: boolean;
  exclude_blowout?: boolean;
  exclude_dtd?: boolean;
  one_per_player?: boolean;
  one_per_game?: boolean;
  max_results?: number;
}

export interface ParlayBuildResponse {
  game_date: string;
  target_odds: number;
  locked_count: number;
  candidates_evaluated: number;
  parlays: ParlaySuggestion[];
  note: string | null;
}

export interface TrackedParlayItem {
  parlay_id: string;
  game_date: string;
  label: string;
  target_odds: number | null;
  combined_odds: number;
  odds_source?: "THEORETICAL" | "ESTIMATED_FALLBACK" | "UNKNOWN" | string;
  stake_units: number;
  legs: ParlayLeg[];
  status: "PENDING" | "WIN" | "LOSS" | "VOID" | string;
  legs_won: number;
  legs_lost: number;
  legs_push?: number;
  legs_void: number;
  legs_total: number;
  effective_odds: number;
  profit_units: number | null;
  created_at: string;
}

export interface ParlayHistoryResponse {
  overall: {
    total: number;
    wins: number;
    losses: number;
    pushes?: number;
    voids: number;
    pending: number;
    stake_win_loss?: number;
    stake_settled?: number;
    win_rate_pct: number | null;
    roi_pct: number | null;
    yield_pct?: number | null;
    net_units: number;
    avg_odds: number | null;
  };
  odds_transparency?: OddsTransparency;
  parlays: TrackedParlayItem[];
}

export function buildParlay(
  req: ParlayBuildRequest,
  signal?: AbortSignal
): Promise<ParlayBuildResponse> {
  return requestJson<ParlayBuildResponse>("/api/v1/props/build-parlay", {
    method: "POST",
    body: JSON.stringify(req),
    signal,
  });
}

export function saveTrackedParlay(
  payload: {
    game_date: string;
    label: string;
    target_odds?: number | null;
    combined_odds: number;
    stake_units?: number;
    legs: ParlayLeg[];
  },
  idempotencyKey?: string
): Promise<{ parlay_id: string; status: string; persistence?: PersistenceConfirmation }> {
  return requestJson("/api/v1/props/parlays", {
    method: "POST",
    headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
    body: JSON.stringify(payload),
  });
}

export function fetchTrackedParlays(
  limit = 100,
  signal?: AbortSignal
): Promise<ParlayHistoryResponse> {
  return requestJson<ParlayHistoryResponse>(`/api/v1/props/parlays?limit=${limit}`, { signal });
}

export function deleteTrackedParlay(
  parlayId: string,
  idempotencyKey?: string
): Promise<{ status: string; persistence?: PersistenceConfirmation }> {
  return requestJson(`/api/v1/props/parlays/${encodeURIComponent(parlayId)}`, {
    method: "DELETE",
    headers: idempotencyKey ? { "Idempotency-Key": idempotencyKey } : undefined,
  });
}

export type ChatCard =
  | {
      type: "props";
      game_date?: string | null;
      items: {
        player: string;
        team: string;
        opp: string;
        stat: string;
        side: string;
        line: number;
        odds: number;
        ml_proj: number;
        ml_edge: number;
        ml_agrees: boolean;
        l5: string;
        l10: string;
        conviction: number;
        blowout_risk?: boolean;
        b2b?: boolean;
        injury?: string | null;
      }[];
    }
  | {
      type: "parlay";
      game_date?: string | null;
      parlays: ParlaySuggestion[];
    }
  | {
      type: "simulation";
      data: {
        player_name: string;
        team: string;
        opponent: string;
        is_home: boolean;
        is_back_to_back: boolean;
        teammates_out?: string[];
        opponents_out?: string[];
        scenario_projection: Record<string, number>;
        deltas: Record<string, number>;
      };
    }
  | {
      type: "performance";
      data: {
        singles_overall?: PerformanceBucket | null;
        parlays_overall?: ParlayHistoryResponse["overall"] | null;
      };
    };

export interface ChatMessage {
  role: "user" | "assistant";
  content: string;
  tools_used?: string[];
  cards?: ChatCard[];
}

export interface ChatResponse {
  reply: string;
  tools_used: string[];
  cards?: ChatCard[];
  verification_passed?: boolean | null;
  fallback_used?: boolean;
}

export function sendChatMessages(
  messages: { role: "user" | "assistant"; content: string }[],
  activeDate?: string
): Promise<ChatResponse> {
  return requestJson<ChatResponse>("/api/v1/chat", {
    method: "POST",
    body: JSON.stringify({
      messages,
      active_date: activeDate ?? null,
    }),
  });
}


export interface ShadowComparisonRow {
  run_id: string;
  game_id: string;
  raw_game_id?: string;
  game_resolution_status?: string;
  game_date: string;
  player_id: number;
  player_name: string;
  team_abbreviation: string | null;
  opponent_abbreviation: string | null;
  stat: string;
  candidate_value: number;
  candidate_minutes: number;
  active_value: number | null;
  delta_candidate_minus_active: number | null;
  model_id: string;
  active_model_id?: string | null;
  feature_contract: string;
  prediction_cutoff: string;
  tipoff_utc?: string | null;
  evaluation_epoch?: string | null;
  prospective_eligible: boolean;
  injury_capture_verified: boolean;
  method: string | null;
  is_median_not_mean: boolean;
  rotation_policy: string;
  actual_value: number | null;
  actual_minutes: number | null;
  market_line?: number | null;
  market_bookmaker?: string | null;
  market_over_odds?: number | null;
  market_under_odds?: number | null;
  active_side?: "OVER" | "UNDER" | null;
  candidate_side?: "OVER" | "UNDER" | null;
  active_edge?: number | null;
  candidate_edge?: number | null;
  active_fires_pick?: boolean | null;
  candidate_fires_pick?: boolean | null;
  disagreement_type?: string | null;
  market_ou_winner?: "OVER" | "UNDER" | "PUSH" | "VOID" | null;
}

export type ShadowEpochMode = "v2" | "v1_legacy" | "all";

export interface ShadowEpochInfo {
  current_epoch: string;
  epoch_requested: ShadowEpochMode;
  epoch_applied: ShadowEpochMode;
  silent_fallback_occurred: boolean;
  epoch_v2_start_utc: string;
  epoch_v2_start_date: string;
  epoch_v2_release_commit?: string;
  epoch_v2_merge_commit?: string;
  promotion_eligible_epoch: string;
  v1_legacy_prospective_snapshots: number;
  v2_prospective_snapshots: number;
  excluded_other_epoch_snapshots: number;
  includes_contaminated_v1_history: boolean;
  promotion_eligible: boolean;
  promotion_blocked_reason: string | null;
  contamination_note?: string;
}

export interface ShadowCompareResponse {
  experimental: boolean;
  not_included_in_official_picks: boolean;
  dedup_rule?: string;
  epoch_requested?: ShadowEpochMode;
  epoch_applied?: ShadowEpochMode;
  epoch_v2_start_utc?: string;
  available_dates?: string[];
  count: number;
  rows: ShadowComparisonRow[];
}

export type ShadowCohortMode = "market_lines" | "rotation" | "all";

export interface ShadowCohortSummaryCount {
  bettable_paired_rows: number;
  all_paired_rows: number;
  player_games: number;
  games: number;
}

export interface ShadowMarketPicksSummary {
  picks: number;
  wins: number;
  losses: number;
  pushes: number;
  voids: number;
  decided: number;
  stake_win_loss: number;
  win_rate_pct: number | null;
  win_rate_pct_ci95: [number, number] | null;
  roi_pct: number | null;
  roi_pct_ci95: [number, number] | null;
  yield_pct: number | null;
  net_units: number;
  net_units_ci95: [number, number] | null;
  over_picks: number;
  under_picks: number;
  over_pct_of_picks: number | null;
  over_record: string;
  under_record: string;
}

export interface ShadowMarketH2HComparison {
  n_games: number;
  delta_win_rate_pct: number | null;
  delta_win_rate_pct_ci95: [number, number] | null;
  delta_roi_pct: number | null;
  delta_roi_pct_ci95: [number, number] | null;
  delta_net_units: number;
  delta_net_units_ci95: [number, number] | null;
}

export interface ShadowDirectionalSummary {
  n_total_with_line: number;
  n_non_push: number;
  pushes: number;
  n_games: number;
  active_correct: number;
  active_acc_pct: number | null;
  active_acc_pct_ci95: [number, number] | null;
  candidate_correct: number;
  candidate_acc_pct: number | null;
  candidate_acc_pct_ci95: [number, number] | null;
  delta_acc_pct: number | null;
  delta_acc_pct_ci95: [number, number] | null;
}

export interface ShadowMarketByStatItem {
  stat: string;
  n_played_total: number;
  n_with_line: number;
  line_coverage_pct: number;
  n_games_with_line: number;
  mae_active: number | null;
  mae_candidate: number | null;
  improvement_mae_pct: number | null;
  delta_mae_ci95: [number, number] | null;
  bias_active: number | null;
  bias_candidate: number | null;
  directional_active_pct: number | null;
  directional_candidate_pct: number | null;
  delta_directional_pct: number | null;
  delta_directional_pct_ci95: [number, number] | null;
  active_picks: ShadowMarketPicksSummary;
  candidate_picks: ShadowMarketPicksSummary;
}

export interface ShadowMarketEvaluation {
  protocol: {
    version: string;
    cohort_scope?: string;
    causality_rule: string;
    decision_cutoff_field: string;
    line_selection_policy: string;
    bookmaker_priority: string[];
    bettable_stats: string[];
    edge_thresholds_used: Record<string, number>;
    edge_thresholds_source: string;
    auto_track_excluded_stats: string[];
    no_synthetic_fallback_odds: boolean;
    is_exploratory: boolean;
    exploratory_min_games: number;
    exploratory_min_decided_picks: number;
    auto_promotion_enabled: boolean;
  };
  coverage: {
    total_bettable_played_rows: number;
    matched_verified_rows: number;
    coverage_pct: number;
    matched_games: number;
    total_games: number;
    matched_player_games: number;
    dnp_matched_void_picks: number;
    by_bookmaker: Record<string, number>;
    exclusions: {
      odds_available_after_decision_cutoff: number;
      odds_missing_availability_marker: number;
      single_sided_or_incomplete_odds: number;
      ambiguous_player_or_event_identity: number;
      no_market_line_for_stat: number;
    };
  };
  directional_accuracy: ShadowDirectionalSummary;
  paper_trading_h2h: {
    active: ShadowMarketPicksSummary;
    candidate: ShadowMarketPicksSummary;
    comparison: ShadowMarketH2HComparison;
  };
  disagreements: {
    opposite_sides_all_lines: {
      n: number;
      n_non_push: number;
      pushes: number;
      n_games: number;
      active_correct: number;
      active_acc_pct: number | null;
      candidate_correct: number;
      candidate_acc_pct: number | null;
      delta_acc_pct: number | null;
      delta_acc_pct_ci95: [number, number] | null;
    };
    opposite_sides_picks: {
      n: number;
      n_games: number;
      active: ShadowMarketPicksSummary;
      candidate: ShadowMarketPicksSummary;
      comparison: ShadowMarketH2HComparison;
    };
    only_candidate_picks: {
      n: number;
      n_games: number;
      candidate: ShadowMarketPicksSummary;
    };
    only_active_picks: {
      n: number;
      n_games: number;
      active: ShadowMarketPicksSummary;
    };
    both_same_side_picks: {
      n: number;
      n_games: number;
      summary: ShadowMarketPicksSummary;
    };
  };
  by_stat: ShadowMarketByStatItem[];
}

export type ShadowEvaluationStatus =
  | "insufficient_sample"
  | "inconclusive"
  | "candidate_superior"
  | "candidate_inferior";

export type ShadowEvaluationStage = "insufficient" | "preliminary" | "formal";

export interface ShadowExperimentCohort {
  active_model_id: string;
  candidate_model_id: string;
  rotation_policy: string;
  protocol_version: string;
  prospective_snapshots: number;
  latest_cutoff: string;
}

export interface ShadowModelMetricBlock {
  mae: number;
  mae_ci95: [number, number] | null;
  rmse: number;
  bias: number;
}

export interface ShadowByStatItem {
  stat: string;
  is_core: boolean;
  is_flagship: boolean;
  policy_method: string;
  n_played_total: number;
  n_paired: number;
  n_games: number;
  n_dates: number;
  active: ShadowModelMetricBlock | null;
  candidate: ShadowModelMetricBlock | null;
  comparison: {
    delta_mae: number;
    delta_mae_ci95: [number, number] | null;
    improvement_mae_pct: number | null;
    improvement_mae_pct_ci95: [number, number] | null;
    delta_rmse: number;
    delta_rmse_ci95: [number, number] | null;
    improvement_rmse_pct: number | null;
    delta_abs_bias: number;
    ci_valid: boolean;
    cluster_unit: string;
  } | null;
  head_to_head: {
    candidate_wins: number;
    active_wins: number;
    ties: number;
    candidate_win_rate_excl_ties_pct: number | null;
    candidate_win_rate_all_pct: number;
  } | null;
  p_value_two_sided: number | null;
  p_value_holm: number | null;
  p_value_holm_bettable?: number | null;
  p_value_holm_all_stats?: number | null;
  is_bettable?: boolean;
  stat_group?: "bettable_core" | "auxiliary_driver" | "auxiliary_secondary" | string;
  multiple_testing_family?: string;
  evaluation_stage: ShadowEvaluationStage;
  evaluation_status: ShadowEvaluationStatus;
  status_reason: string;
  bettable_evaluation_stage?: ShadowEvaluationStage | null;
  bettable_evaluation_status?: ShadowEvaluationStatus | null;
  bettable_status_reason?: string | null;
}

export interface ShadowCumulativePoint {
  game_date: string;
  n_games_day: number;
  n_rows_day: number;
  n_games_cum: number;
  n_rows_cum: number;
  active_mae_cum: number;
  candidate_mae_cum: number;
  delta_mae_cum: number;
  improvement_mae_pct_cum: number | null;
  active_bias_cum: number;
  candidate_bias_cum: number;
  candidate_wins_cum: number;
  active_wins_cum: number;
  ties_cum: number;
}

export interface ShadowCoreEvolutionPoint {
  game_date: string;
  n_games_cum: number;
  n_player_games_cum: number;
  weighted_improvement_mae_pct_cum: number;
  stats_included: string[];
}

export interface ShadowReliabilityBin {
  bin: string;
  n: number;
  mean_pred: number | null;
  empirical_rate: number | null;
  gap: number | null;
}

export interface ShadowCalibrationBlock {
  n: number;
  n_dates?: number;
  base_rate?: number;
  mean_pred_prob?: number;
  prob_bias?: number;
  brier?: number;
  brier_ci95?: [number, number] | null;
  log_loss?: number;
  log_loss_ci95?: [number, number] | null;
  ece_10bin?: number;
  calibration_slope?: number | null;
  calibration_intercept?: number | null;
  reliability_bins?: ShadowReliabilityBin[];
}

export interface ShadowOverUnderCalibration {
  available: boolean;
  reason?: string;
  note?: string;
  cluster_unit?: string;
  n_paired?: number;
  n_paired_total?: number;
  n_paired_binary?: number;
  n_games?: number;
  candidate?: ShadowCalibrationBlock;
  active?: ShadowCalibrationBlock;
  delta_brier_candidate_minus_active?: number | null;
  delta_brier_ci95?: [number, number] | null;
  brier_improvement_pct?: number | null;
  delta_log_loss_candidate_minus_active?: number | null;
  delta_log_loss_ci95?: [number, number] | null;
}

export interface ShadowCaptureCoverageDate {
  game_date: string;
  official_games_in_db: number;
  captured_games: number;
  resolved_games: number;
  missed_games: number;
  coverage_pct: number | null;
  status: "finalized_date" | "pending_date" | string;
}

export interface ShadowCaptureObservability {
  total_attempts: number;
  total_successes: number;
  total_failures: number;
  consecutive_failures: number;
  last_attempt_at: string | null;
  last_trigger: string | null;
  last_status: string | null;
  last_game_date: string | null;
  last_captured_runs: number;
  last_scheduled_games: number;
  last_skipped_games: number;
  last_error_type: string | null;
  last_error_message: string | null;
}

export interface ShadowGradeResponse {
  model_id: string;
  protocol_version?: string;
  market_protocol_version?: string;
  auto_promotion_enabled?: boolean;
  dedup_rule?: string;
  cohort_info?: {
    cohort_requested: ShadowCohortMode;
    cohort_applied: ShadowCohortMode;
    silent_fallback_occurred: boolean;
    rotation_min_projected_minutes: number;
    counts: Partial<ShadowCohortSummaryCount>;
    cohort_evaluable_player_games?: number;
    cohort_consecutive_nba_dates?: number;
  };
  epoch_info?: ShadowEpochInfo;
  cohort_summary_counts?: Record<ShadowCohortMode, ShadowCohortSummaryCount>;
  experiment?: {
    active_model_id: string;
    candidate_model_id: string;
    rotation_policy: string;
    protocol_version: string;
    excluded_other_experiments_snapshots: number;
    available_experiments: ShadowExperimentCohort[];
  };
  protocol?: {
    version: string;
    market_protocol_version?: string;
    bootstrap_cluster_unit: string;
    bootstrap_replicas: number;
    bootstrap_seed: number;
    confidence_level: number;
    min_practical_mae_improvement_pct: number;
    multiple_comparison_method: string;
    preliminary_stat_threshold: { min_games: number; min_paired_rows: number };
    formal_stat_threshold: { min_games: number; min_paired_rows: number };
    global_formal_threshold: {
      min_consecutive_dates: number;
      target_player_game_rows: number;
      require_all_core_stats_formal: boolean;
    };
    core_stats: string[];
    flagship_stats: string[];
    core_stat_weights: Record<string, number>;
    bettable_core_stats?: string[];
    bettable_flagship_stats?: string[];
    bettable_stat_weights?: Record<string, number>;
    auxiliary_driver_stats?: string[];
    auxiliary_secondary_stats?: string[];
    rotation_min_projected_minutes?: number;
    edge_thresholds_used?: Record<string, number>;
    aggregation_rule: string;
  };
  evaluation?: {
    formal_stage: ShadowEvaluationStage;
    status: ShadowEvaluationStatus;
    status_reason: string;
    is_formal_ready: boolean;
    promotion_eligible?: boolean;
    promotion_blocked_reason?: string | null;
    exploratory_status: ShadowEvaluationStatus;
    exploratory_reason: string;
    weighted_core_relative: {
      stats_included: string[];
      weights_used: Record<string, number>;
      n_games: number;
      weighted_improvement_mae_pct: number | null;
      weighted_improvement_mae_pct_ci95: [number, number] | null;
      p_value_two_sided: number | null;
    };
    core_stats_superior: string[];
    core_stats_inferior: string[];
    flagship_stats_inferior: string[];
    core_head_to_head: {
      candidate_wins: number;
      active_wins: number;
      ties: number;
      n_paired: number;
      candidate_win_rate_excl_ties_pct: number | null;
    };
    weighted_bettable_relative?: {
      stats_included: string[];
      weights_used: Record<string, number>;
      n_games: number;
      weighted_improvement_mae_pct: number | null;
      weighted_improvement_mae_pct_ci95: [number, number] | null;
      p_value_two_sided: number | null;
    };
    bettable_head_to_head?: {
      candidate_wins: number;
      active_wins: number;
      ties: number;
      n_paired: number;
      candidate_win_rate_excl_ties_pct: number | null;
    };
    bettable_evaluation?: {
      formal_stage: ShadowEvaluationStage;
      status: ShadowEvaluationStatus;
      status_reason: string;
      is_formal_ready: boolean;
      promotion_eligible?: boolean;
      promotion_blocked_reason?: string | null;
      exploratory_status: ShadowEvaluationStatus;
      exploratory_reason: string;
      bettable_stats_superior: string[];
      bettable_stats_inferior: string[];
      bettable_flagship_inferior: string[];
      stats_present: string[];
      stats_missing: string[];
    };
    minutes_diagnostic?: ShadowByStatItem | null;
    all_stats_head_to_head: {
      candidate_wins: number;
      active_wins: number;
      ties: number;
      n_paired: number;
      candidate_win_rate_excl_ties_pct: number | null;
    };
  };
  counts?: {
    raw_snapshots: number;
    excluded_non_prospective_snapshots: number;
    excluded_other_epoch_snapshots?: number;
    excluded_other_experiments_snapshots?: number;
    deduplicated_prospective_snapshots: number;
    captured_player_games: number;
    pending_settlement_player_games: number;
    resolution_rejected_player_games?: number;
    evaluable_player_games: number;
    played_player_games?: number;
    distinct_games_eligible?: number;
    predictions?: {
      captured_prospective: number;
      pending: number;
      resolution_rejected: number;
      resolved: number;
      eligible_paired: number;
    };
  };
  resolution_diagnostics?: Record<string, number>;
  capture_coverage?: {
    finalized_dates_count: number;
    pending_dates_count: number;
    official_games_on_finalized_dates: number;
    captured_games_on_finalized_dates: number;
    missed_games_on_finalized_dates: number;
    game_capture_coverage_pct: number | null;
    by_date: ShadowCaptureCoverageDate[];
  };
  progress?: {
    observed_distinct_dates: number;
    consecutive_nba_dates: number;
    consecutive_dates_pct?: number;
    evaluable_rows_pct?: number;
    meets_minimum_consecutive_dates: boolean;
    meets_target_rows: boolean;
    verified_injury_capture_coverage: number;
    wowy_signal_coverage: number;
  };
  strata_counts?: Record<string, number>;
  by_stat?: Record<string, ShadowByStatItem>;
  cumulative_evolution?: {
    core_weighted_relative: ShadowCoreEvolutionPoint[];
    bettable_weighted_relative?: ShadowCoreEvolutionPoint[];
    by_stat: Record<string, ShadowCumulativePoint[]>;
  };
  market_evaluation?: ShadowMarketEvaluation;
  over_under_calibration?: ShadowOverUnderCalibration;
  capture_observability?: ShadowCaptureObservability;
}

export interface ModelRegistrySummary {
  schema_version: number;
  active_model_id: string;
  shadow_model_ids: string[];
  models: Record<string, { model_id: string; status: string; feature_contract: string }>;
}

export function fetchModelRegistry(): Promise<ModelRegistrySummary> {
  return requestJson<ModelRegistrySummary>("/api/v1/models/registry");
}

export function fetchShadowComparisons(params?: {
  gameDate?: string;
  stat?: string;
  epoch?: ShadowEpochMode;
  prospectiveOnly?: boolean;
  onlyWithLine?: boolean;
  disagreementsOnly?: boolean;
  limit?: number;
}): Promise<ShadowCompareResponse> {
  const qs = new URLSearchParams();
  if (params?.gameDate) qs.set("game_date", params.gameDate);
  if (params?.stat) qs.set("stat", params.stat);
  if (params?.epoch) qs.set("epoch", params.epoch);
  if (params?.prospectiveOnly) qs.set("prospective_only", "true");
  if (params?.onlyWithLine) qs.set("only_with_line", "true");
  if (params?.disagreementsOnly) qs.set("disagreements_only", "true");
  if (params?.limit) qs.set("limit", String(params.limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return requestJson<ShadowCompareResponse>(`/api/v1/models/shadow/compare${suffix}`);
}

export function fetchShadowGrade(params?: {
  modelId?: string;
  activeModelId?: string;
  rotationPolicy?: string;
  cohort?: ShadowCohortMode;
  epoch?: ShadowEpochMode;
  windowStartDate?: string;
  windowEndDate?: string;
  minPracticalImprovementPct?: number;
}): Promise<ShadowGradeResponse> {
  const qs = new URLSearchParams();
  if (params?.modelId) qs.set("model_id", params.modelId);
  if (params?.activeModelId) qs.set("active_model_id", params.activeModelId);
  if (params?.rotationPolicy) qs.set("rotation_policy", params.rotationPolicy);
  if (params?.cohort) qs.set("cohort", params.cohort);
  if (params?.epoch) qs.set("epoch", params.epoch);
  if (params?.windowStartDate) qs.set("window_start_date", params.windowStartDate);
  if (params?.windowEndDate) qs.set("window_end_date", params.windowEndDate);
  if (params?.minPracticalImprovementPct !== undefined) {
    qs.set("min_practical_improvement_pct", String(params.minPracticalImprovementPct));
  }
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return requestJson<ShadowGradeResponse>(`/api/v1/models/shadow/grade${suffix}`);
}

export function triggerShadowCapture(gameDate?: string): Promise<ShadowCaptureResponse> {
  const suffix = gameDate ? `?game_date=${encodeURIComponent(gameDate)}` : "";
  return requestJson<ShadowCaptureResponse>(`/api/v1/models/shadow/capture${suffix}`, {
    method: "POST",
  });
}
