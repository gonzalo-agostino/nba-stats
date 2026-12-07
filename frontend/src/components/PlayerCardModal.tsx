import { useEffect, useMemo, useState } from "react";
import { BarChart3, Check, Loader2, Minus, Plus, Sparkles, UserRound, X } from "lucide-react";
import {
  fetchPlayerProfile,
  searchPlayers,
  type ExplainResponse,
  type GameSimulationResponse,
  type PlayerGameLogItem,
  type PlayerProfileResponse,
  type PropBoardItem,
  type PropGamePoint,
  type StatProjection,
  type TeamBoxscoreRow,
  type TeamItem,
  type TeamSimulationResponse,
} from "@/lib/api";
import { AiAnalysisBlock } from "@/components/AiAnalysisBlock";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { PropBarChart } from "@/components/PropBarChart";
import {
  PropDetailPanel,
  normalizeStatKey,
  sortPlayerProps,
  statLabel,
} from "@/components/PropDetailPanel";
import { cn, formatSigned, humanizeFeature } from "@/lib/utils";

type StatKey = keyof StatProjection;
type QuickChartStat =
  | "pts"
  | "reb"
  | "ast"
  | "pra"
  | "pr"
  | "pa"
  | "ra"
  | "stl"
  | "blk"
  | "tov"
  | "min";

const ALL_STATS_META: { key: StatKey; label: string; group: "primary" | "combo" | "extra" }[] = [
  { key: "min", label: "MIN", group: "primary" },
  { key: "pts", label: "PTS", group: "primary" },
  { key: "reb", label: "REB", group: "primary" },
  { key: "ast", label: "AST", group: "primary" },
  { key: "pra", label: "PRA", group: "combo" },
  { key: "pr", label: "P+R", group: "combo" },
  { key: "pa", label: "P+A", group: "combo" },
  { key: "ra", label: "R+A", group: "combo" },
  { key: "stl", label: "STL", group: "extra" },
  { key: "blk", label: "BLK", group: "extra" },
  { key: "tov", label: "TOV", group: "extra" },
  { key: "pf", label: "PF", group: "extra" },
  { key: "fga", label: "FGA", group: "extra" },
  { key: "ftm", label: "FTM", group: "extra" },
];

const EDGE_STAT_OPTIONS: StatKey[] = [
  "pts",
  "reb",
  "ast",
  "pra",
  "pr",
  "pa",
  "ra",
  "stl",
  "blk",
  "tov",
  "min",
];

const QUICK_CHART_STATS: QuickChartStat[] = [
  "pts",
  "reb",
  "ast",
  "pra",
  "pr",
  "pa",
  "ra",
  "stl",
  "blk",
  "tov",
  "min",
];

function normalizeNameForMatch(name: string): string {
  return name
    .normalize("NFD")
    .replace(/[\u0300-\u036f]/g, "")
    .trim()
    .toLowerCase();
}

function extractLogStat(g: PlayerGameLogItem, stat: QuickChartStat): number {
  if (stat === "pr") return Number((g.pts + g.reb).toFixed(1));
  if (stat === "pa") return Number((g.pts + g.ast).toFixed(1));
  if (stat === "ra") return Number((g.reb + g.ast).toFixed(1));
  return Number(g[stat] ?? 0);
}

export interface OpenPlayerCardRequest {
  playerId?: number;
  playerName: string;
  preferredStat?: string;
  preferredPickId?: string;
  initialTab?: "props" | "profile";
  simRow?: TeamBoxscoreRow;
  simTeamData?: TeamSimulationResponse;
  simTeamFullName?: string;
}

interface PlayerCardModalProps {
  request: OpenPlayerCardRequest;
  boardItems: PropBoardItem[];
  gameData: GameSimulationResponse | null;
  teams: TeamItem[];
  lockedPickIds: string[];
  onToggleLockPick: (pickId: string) => void;
  aiLoadingId: number | null;
  aiByPlayer: Record<number, ExplainResponse>;
  aiError: string | null;
  onExplainWithAI: (row: TeamBoxscoreRow, teamData: TeamSimulationResponse) => Promise<void>;
  onClose: () => void;
}

export function PlayerCardModal({
  request,
  boardItems,
  gameData,
  teams,
  lockedPickIds,
  onToggleLockPick,
  aiLoadingId,
  aiByPlayer,
  aiError,
  onExplainWithAI,
  onClose,
}: PlayerCardModalProps) {
  const reqNormName = normalizeNameForMatch(request.playerName);

  // Resolve player_id locally from boardItems/gameData, or search backend when only name is known
  const [searchedPlayerId, setSearchedPlayerId] = useState<number | null>(null);
  const [resolvingId, setResolvingId] = useState(false);

  const localPlayerId = useMemo<number | null>(() => {
    if (request.playerId) return request.playerId;
    if (request.simRow?.player_id) return request.simRow.player_id;
    const boardMatch = boardItems.find(
      (it) => normalizeNameForMatch(it.player_name) === reqNormName
    );
    if (boardMatch) return boardMatch.player_id;
    if (gameData) {
      for (const r of [...gameData.away.rows, ...gameData.home.rows]) {
        if (normalizeNameForMatch(r.player_name) === reqNormName) return r.player_id;
      }
    }
    return null;
  }, [request.playerId, request.simRow?.player_id, boardItems, gameData, reqNormName]);

  useEffect(() => {
    setSearchedPlayerId(null);
    if (localPlayerId !== null || !request.playerName.trim()) {
      setResolvingId(false);
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setResolvingId(true);
    void searchPlayers(request.playerName.trim(), 5, controller.signal)
      .then((matches) => {
        if (cancelled) return;
        const exact = matches.find(
          (m) => normalizeNameForMatch(m.full_name) === reqNormName
        );
        const picked = exact ?? matches[0] ?? null;
        setSearchedPlayerId(picked ? picked.player_id : null);
      })
      .catch(() => {
        if (!cancelled) setSearchedPlayerId(null);
      })
      .finally(() => {
        if (!cancelled) setResolvingId(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [localPlayerId, request.playerName, reqNormName]);

  const resolvedPlayerId = localPlayerId ?? searchedPlayerId;

  // All today's board props for this player
  const playerProps = useMemo(() => {
    const matches = boardItems.filter((it) => {
      if (resolvedPlayerId !== null) return it.player_id === resolvedPlayerId;
      return normalizeNameForMatch(it.player_name) === reqNormName;
    });
    return sortPlayerProps(matches);
  }, [boardItems, resolvedPlayerId, reqNormName]);

  // Simulation row & team data (passed in or matched in active gameData)
  const { simRow, simTeamData } = useMemo(() => {
    if (request.simRow && request.simTeamData) {
      return { simRow: request.simRow, simTeamData: request.simTeamData };
    }
    if (!gameData) return { simRow: null, simTeamData: null };
    const sides = [gameData.away, gameData.home] as const;
    for (const teamData of sides) {
      const found = teamData.rows.find((r) =>
        resolvedPlayerId !== null
          ? r.player_id === resolvedPlayerId
          : normalizeNameForMatch(r.player_name) === reqNormName
      );
      if (found) {
        return { simRow: found, simTeamData: teamData };
      }
    }
    return { simRow: null, simTeamData: null };
  }, [request.simRow, request.simTeamData, gameData, resolvedPlayerId, reqNormName]);

  const defaultProp = useMemo(() => {
    if (playerProps.length === 0) return null;
    if (request.preferredPickId) {
      const byId = playerProps.find((p) => p.id === request.preferredPickId);
      if (byId) return byId;
    }
    const prefStat = normalizeStatKey(request.preferredStat);
    if (prefStat) {
      const byStat = playerProps.find((p) => normalizeStatKey(p.stat) === prefStat);
      if (byStat) return byStat;
    }
    return playerProps[0];
  }, [playerProps, request.preferredPickId, request.preferredStat]);

  const [selectedPropId, setSelectedPropId] = useState<string | null>(defaultProp?.id ?? null);
  useEffect(() => {
    setSelectedPropId(defaultProp?.id ?? null);
  }, [defaultProp?.id]);

  const activeProp = useMemo(
    () =>
      (selectedPropId ? playerProps.find((p) => p.id === selectedPropId) : null) ??
      defaultProp,
    [playerProps, selectedPropId, defaultProp]
  );

  const [activeTab, setActiveTab] = useState<"props" | "profile">(() =>
    playerProps.length > 0 ? request.initialTab ?? "props" : "profile"
  );

  useEffect(() => {
    if (playerProps.length === 0) {
      setActiveTab("profile");
    } else if (request.initialTab) {
      setActiveTab(request.initialTab);
    } else {
      setActiveTab("props");
    }
  }, [resolvedPlayerId, request.initialTab, playerProps.length]);

  // Historical profile & splits (last 15 games)
  const [profile, setProfile] = useState<PlayerProfileResponse | null>(null);
  const [profileLoading, setProfileLoading] = useState(false);
  const [profileError, setProfileError] = useState<string | null>(null);

  useEffect(() => {
    if (resolvedPlayerId === null) {
      setProfile(null);
      setProfileLoading(false);
      setProfileError(null);
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setProfileLoading(true);
    setProfileError(null);
    void fetchPlayerProfile(resolvedPlayerId, 15, controller.signal)
      .then((data) => {
        if (!cancelled) setProfile(data);
      })
      .catch((err: unknown) => {
        if (
          !cancelled &&
          !(err instanceof DOMException && err.name === "AbortError") &&
          !(err instanceof Error && err.name === "AbortError")
        ) {
          setProfileError(err instanceof Error ? err.message : "No se pudo cargar el perfil.");
        }
      })
      .finally(() => {
        if (!cancelled) setProfileLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
  }, [resolvedPlayerId]);

  // Capture-phase Escape closes ONLY this top-most modal
  useEffect(() => {
    function onKeyDown(e: KeyboardEvent) {
      if (e.key === "Escape") {
        e.stopPropagation();
        onClose();
      }
    }
    window.addEventListener("keydown", onKeyDown, true);
    return () => window.removeEventListener("keydown", onKeyDown, true);
  }, [onClose]);

  // Profile tab edge comparator
  const [edgeStat, setEdgeStat] = useState<StatKey>("pts");
  const [edgeLineInput, setEdgeLineInput] = useState("");
  const parsedLine = Number.parseFloat(edgeLineInput);
  const hasValidLine = !Number.isNaN(parsedLine) && edgeLineInput.trim() !== "";
  const projectedForEdge = simRow?.scenario ? simRow.scenario[edgeStat] : 0;
  const edgeValue = hasValidLine ? projectedForEdge - parsedLine : null;

  // Quick interactive bar chart when no board props exist for this player
  const initialQuickStat = useMemo<QuickChartStat>(() => {
    const norm = normalizeStatKey(request.preferredStat);
    if (QUICK_CHART_STATS.includes(norm as QuickChartStat)) {
      return norm as QuickChartStat;
    }
    return "pts";
  }, [request.preferredStat]);

  const [quickStat, setQuickStat] = useState<QuickChartStat>(initialQuickStat);
  const [quickSide, setQuickSide] = useState<"OVER" | "UNDER">("OVER");
  const [quickLineOverride, setQuickLineOverride] = useState<number | null>(null);

  useEffect(() => {
    setQuickStat(initialQuickStat);
    setQuickLineOverride(null);
  }, [initialQuickStat, resolvedPlayerId]);

  const quickChronoLogs = useMemo(() => {
    if (!profile?.recent_games?.length) return [];
    return [...profile.recent_games].slice(0, 15).reverse();
  }, [profile]);

  const quickDefaultLine = useMemo(() => {
    if (quickChronoLogs.length === 0) return 10.5;
    const recent10 = quickChronoLogs.slice(-10);
    const avg =
      recent10.reduce((sum, g) => sum + extractLogStat(g, quickStat), 0) / recent10.length;
    return Math.max(0.5, Math.floor(avg) + 0.5);
  }, [quickChronoLogs, quickStat]);

  const effectiveQuickLine = quickLineOverride ?? quickDefaultLine;

  const quickChartGames = useMemo<PropGamePoint[]>(() => {
    return quickChronoLogs.map((g) => {
      const value = extractLogStat(g, quickStat);
      const push = Math.abs(value - effectiveQuickLine) < 1e-6;
      const hit =
        !push && (quickSide === "OVER" ? value > effectiveQuickLine : value < effectiveQuickLine);
      return {
        game_id: g.game_id,
        game_date: g.game_date,
        opp_abbr: g.opponent_abbreviation,
        is_home: g.is_home,
        wl: g.wl,
        min: g.min,
        value,
        hit,
        push,
      };
    });
  }, [quickChronoLogs, quickStat, effectiveQuickLine, quickSide]);

  const displayName =
    activeProp?.player_name ?? simRow?.player_name ?? profile?.full_name ?? request.playerName;
  const displayTeamAbbr =
    activeProp?.team_abbreviation ??
    simTeamData?.team_abbreviation ??
    profile?.team_abbreviation ??
    "";
  const displayPos = activeProp?.pos_group ?? simRow?.pos_group ?? profile?.pos_group ?? "";
  const displayTeamFullName =
    request.simTeamFullName ??
    teams.find(
      (t) =>
        t.team_id === (simTeamData?.team_id ?? activeProp?.team_id ?? profile?.team_id) ||
        t.abbreviation === displayTeamAbbr
    )?.full_name ??
    displayTeamAbbr;

  const avatarId = resolvedPlayerId ?? activeProp?.player_id ?? simRow?.player_id ?? 0;
  const aiResponse = simRow ? aiByPlayer[simRow.player_id] : undefined;
  const aiLoading = simRow ? aiLoadingId === simRow.player_id : false;

  const marketLineEntries = useMemo(
    () => (simRow?.market_lines ? Object.values(simRow.market_lines) : []),
    [simRow?.market_lines]
  );

  return (
    <div
      className="fixed inset-0 z-[60] flex items-end justify-center bg-black/65 p-0 sm:items-center sm:p-5 backdrop-blur-[2px]"
      role="dialog"
      aria-modal="true"
      aria-label={`Carta de ${displayName}`}
      onClick={onClose}
    >
      <div
        className="relative max-h-[94dvh] w-full max-w-5xl overflow-y-auto rounded-t-2xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[var(--text-primary)] shadow-2xl sm:max-h-[92vh] sm:rounded-xl"
        onClick={(e) => e.stopPropagation()}
      >
        {/* Top Sticky Header */}
        <div className="sticky top-0 z-20 flex flex-wrap items-center justify-between gap-3 border-b border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-3 sm:px-5">
          <div className="flex items-center gap-3 min-w-0">
            <PlayerAvatar playerId={avatarId} name={displayName} size="md" />
            <div className="min-w-0">
              <div className="flex flex-wrap items-center gap-1.5">
                <h2 className="truncate text-base font-bold tracking-tight text-[var(--text-primary)] sm:text-lg">
                  {displayName}
                </h2>
                {displayPos ? (
                  <span className="num rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-semibold text-[var(--text-secondary)]">
                    {displayPos}
                  </span>
                ) : null}
                {simRow?.injury_status === "OUT" ? (
                  <span
                    title={simRow.injury_note ?? "Fuera"}
                    className="rounded bg-rose-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-rose-500"
                  >
                    Fuera
                  </span>
                ) : (simRow?.injury_status ?? activeProp?.injury_status) === "DTD" ? (
                  <span
                    title={simRow?.injury_note ?? activeProp?.injury_note ?? "Día a día"}
                    className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-500"
                  >
                    Día a día
                  </span>
                ) : null}
              </div>
              <div className="flex flex-wrap items-center gap-1.5 text-[11px] text-[var(--text-secondary)]">
                {displayTeamFullName ? (
                  <span className="font-medium text-[var(--text-primary)]">
                    {displayTeamFullName}
                  </span>
                ) : null}
                {activeProp ? (
                  <span>
                    {activeProp.is_home ? "vs" : "@"} {activeProp.opponent_abbreviation}
                  </span>
                ) : simTeamData ? (
                  <span>
                    {simTeamData.is_home ? "vs" : "@"} {simTeamData.opponent_abbreviation}
                  </span>
                ) : null}
                {simTeamData?.is_back_to_back || activeProp?.is_back_to_back ? (
                  <span className="rounded bg-amber-500/15 px-1.5 py-px text-[10px] font-semibold text-amber-500">
                    B2B
                  </span>
                ) : null}
              </div>
            </div>
          </div>

          <div className="flex items-center gap-2 ml-auto">
            {playerProps.length > 0 ? (
              <div className="inline-flex h-8 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-0.5 text-xs">
                <button
                  type="button"
                  onClick={() => setActiveTab("props")}
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-md px-2.5 font-medium transition-colors cursor-pointer",
                    activeTab === "props"
                      ? "bg-amber-500 text-slate-950 font-semibold"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  <BarChart3 className="h-3.5 w-3.5" />
                  <span>Picks y Gráfico ({playerProps.length})</span>
                </button>
                <button
                  type="button"
                  onClick={() => setActiveTab("profile")}
                  className={cn(
                    "inline-flex items-center gap-1.5 rounded-md px-2.5 font-medium transition-colors cursor-pointer",
                    activeTab === "profile"
                      ? "bg-amber-500 text-slate-950 font-semibold"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  <UserRound className="h-3.5 w-3.5" />
                  <span>Ficha y Últimos 15</span>
                </button>
              </div>
            ) : null}

            <button
              type="button"
              onClick={onClose}
              aria-label="Cerrar carta del jugador"
              className="inline-flex h-8 w-8 shrink-0 items-center justify-center rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <X className="h-4 w-4" />
            </button>
          </div>
        </div>

        {/* Body */}
        <div className="p-4 sm:p-5">
          {resolvingId ? (
            <div className="flex items-center justify-center gap-2 py-12 text-xs text-[var(--text-muted)]">
              <Loader2 className="h-4 w-4 animate-spin text-amber-500" />
              Buscando carta de {request.playerName}...
            </div>
          ) : activeTab === "props" && activeProp ? (
            <PropDetailPanel
              selected={activeProp}
              allPlayerProps={playerProps}
              allBoardItems={boardItems}
              onSelectProp={(prop) => setSelectedPropId(prop.id)}
              lockedPickIds={lockedPickIds}
              onToggleLockPick={onToggleLockPick}
              className="border-0 bg-transparent p-0 sm:p-0"
            />
          ) : (
            <div className="space-y-5">
              {/* 1. Full 14-Stat Projection Grid (when team simulation is available) */}
              {simRow && simTeamData ? (
                simRow.base && simRow.scenario && simRow.deltas ? (
                  <section>
                    <div className="mb-2 flex items-center justify-between">
                      <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                        Proyección completa del modelo (14 estadísticas)
                      </h3>
                      <span className="text-[11px] text-[var(--text-muted)]">
                        Base vs Escenario actual
                      </span>
                    </div>
                    <div className="grid grid-cols-3 gap-2 sm:grid-cols-5 md:grid-cols-7">
                      {ALL_STATS_META.map((stat) => {
                        const baseVal = simRow.base![stat.key];
                        const scenVal = simRow.scenario![stat.key];
                        const deltaVal = simRow.deltas![stat.key];
                        const showDelta = Math.abs(deltaVal) >= 0.1;
                        return (
                          <div
                            key={stat.key}
                            className={cn(
                              "rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-2",
                              stat.key === "pra" && "border-amber-500/40"
                            )}
                          >
                            <div className="flex items-center justify-between text-[10px] font-semibold text-[var(--text-muted)]">
                              <span>{stat.label}</span>
                              {showDelta ? (
                                <span
                                  className={cn(
                                    "num",
                                    deltaVal > 0
                                      ? "text-emerald-600 dark:text-emerald-400"
                                      : "text-rose-600 dark:text-rose-400"
                                  )}
                                >
                                  {formatSigned(deltaVal, 1)}
                                </span>
                              ) : null}
                            </div>
                            <div className="num mt-0.5 text-base font-bold text-amber-600 dark:text-amber-400">
                              {scenVal.toFixed(1)}
                            </div>
                            <div className="num text-[10px] text-[var(--text-muted)]">
                              Base {baseVal.toFixed(1)}
                            </div>
                          </div>
                        );
                      })}
                    </div>
                  </section>
                ) : (
                  <div className="rounded-md border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-500">
                    Este jugador está marcado como BAJA (OUT) en el escenario actual.
                  </div>
                )
              ) : null}

              {/* Market lines from simulation row (if any) */}
              {marketLineEntries.length > 0 ? (
                <section className="space-y-2">
                  <h3 className="text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                    Líneas de mercado ({marketLineEntries.length})
                  </h3>
                  <div className="flex flex-wrap gap-2">
                    {marketLineEntries.map((ml) => {
                      const isLocked = lockedPickIds.includes(ml.pick_id);
                      const matchingProp = playerProps.find(
                        (p) =>
                          p.id === ml.pick_id ||
                          normalizeStatKey(p.stat) === normalizeStatKey(ml.stat)
                      );
                      return (
                        <div
                          key={ml.pick_id}
                          className="num inline-flex items-center gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1.5 text-xs"
                        >
                          <button
                            type="button"
                            onClick={() => {
                              if (matchingProp) {
                                setSelectedPropId(matchingProp.id);
                                setActiveTab("props");
                              }
                            }}
                            disabled={!matchingProp}
                            className={cn(
                              "flex items-center gap-1.5 text-left",
                              matchingProp ? "cursor-pointer hover:text-amber-500" : "cursor-default"
                            )}
                          >
                            <span className="font-bold">{statLabel(ml.stat)}</span>
                            <span
                              className={cn(
                                "font-semibold",
                                ml.side === "OVER"
                                  ? "text-emerald-600 dark:text-emerald-400"
                                  : "text-sky-600 dark:text-sky-400"
                              )}
                            >
                              {ml.side} {ml.line.toFixed(1)}
                            </span>
                            <span className="text-[11px] text-[var(--text-muted)]">
                              @{ml.odds_decimal.toFixed(2)} · Edge {formatSigned(ml.edge, 1)}
                            </span>
                          </button>
                          <button
                            type="button"
                            onClick={() => onToggleLockPick(ml.pick_id)}
                            className={cn(
                              "inline-flex h-6 items-center gap-1 rounded px-2 text-[10px] font-semibold cursor-pointer",
                              isLocked
                                ? "bg-amber-500 text-slate-950"
                                : "border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:border-amber-500"
                            )}
                          >
                            {isLocked ? (
                              <>
                                <Check className="h-3 w-3 stroke-[3]" /> En boleto
                              </>
                            ) : (
                              <>
                                <Plus className="h-3 w-3" /> Boleto
                              </>
                            )}
                          </button>
                        </div>
                      );
                    })}
                  </div>
                </section>
              ) : null}

              {/* 2. Line Edge Comparator + Fast AI Explanation (from simulation) */}
              {simRow && simTeamData && !simRow.is_out && simRow.scenario ? (
                <section className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5 space-y-3">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="text-xs font-medium text-[var(--text-secondary)]">
                      Comparar línea:
                    </span>
                    <select
                      aria-label="Stat para línea"
                      value={edgeStat}
                      onChange={(e) => setEdgeStat(e.target.value as StatKey)}
                      className="h-7 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 text-xs font-semibold uppercase text-[var(--text-primary)]"
                    >
                      {EDGE_STAT_OPTIONS.map((k) => (
                        <option key={k} value={k}>
                          {k.toUpperCase()}
                        </option>
                      ))}
                    </select>
                    <input
                      type="number"
                      step="0.5"
                      value={edgeLineInput}
                      onChange={(e) => setEdgeLineInput(e.target.value)}
                      placeholder={projectedForEdge.toFixed(1)}
                      className="num h-7 w-20 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 text-xs text-[var(--text-primary)] focus:border-[var(--accent)] focus:outline-none"
                    />
                    {edgeValue !== null ? (
                      <span
                        className={cn(
                          "num rounded px-2 py-0.5 text-xs font-semibold",
                          edgeValue >= 0
                            ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                            : "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                        )}
                      >
                        {edgeValue >= 0 ? "OVER" : "UNDER"} · Edge {formatSigned(edgeValue, 1)}
                      </span>
                    ) : null}

                    <button
                      type="button"
                      disabled={aiLoading}
                      onClick={() => void onExplainWithAI(simRow, simTeamData)}
                      className="ml-auto inline-flex h-7 items-center gap-1.5 rounded bg-[var(--accent)] px-3 text-xs font-medium text-white transition-opacity hover:opacity-90 disabled:opacity-50 cursor-pointer"
                    >
                      {aiLoading ? (
                        <Loader2 className="h-3.5 w-3.5 animate-spin" />
                      ) : (
                        <Sparkles className="h-3.5 w-3.5" />
                      )}
                      Explicar con IA
                    </button>
                  </div>

                  {aiError ? <div className="text-xs text-rose-500">{aiError}</div> : null}

                  {aiResponse ? (
                    <div className="border-t border-[var(--border-hairline)] pt-2.5">
                      <AiAnalysisBlock
                        text={aiResponse.analysis}
                        verified={aiResponse.verification_passed}
                        compact
                      />
                    </div>
                  ) : null}
                </section>
              ) : null}

              {/* 3. SHAP Drivers + WOWY History */}
              {simRow && !simRow.is_out ? (
                <section className="grid grid-cols-1 gap-3 sm:grid-cols-2">
                  <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5">
                    <h3 className="mb-2 text-xs font-semibold text-[var(--text-secondary)]">
                      Factores clave del modelo (SHAP · PTS)
                    </h3>
                    <div className="space-y-1.5">
                      {simRow.top_drivers.map((d) => (
                        <div key={d.feature} className="flex items-center justify-between gap-2 text-xs">
                          <span className="truncate text-[var(--text-primary)]">
                            {humanizeFeature(d.feature)}
                          </span>
                          <span
                            className={cn(
                              "num shrink-0 font-semibold",
                              d.shap_value >= 0
                                ? "text-emerald-600 dark:text-emerald-400"
                                : "text-rose-600 dark:text-rose-400"
                            )}
                          >
                            {formatSigned(d.shap_value, 2)}
                          </span>
                        </div>
                      ))}
                    </div>
                  </div>

                  <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5">
                    <h3 className="mb-2 text-xs font-semibold text-[var(--text-secondary)]">
                      Historial WOWY (con vs. sin compañero OUT)
                    </h3>
                    {simRow.wowy ? (
                      <div className="space-y-1 text-xs">
                        <div className="text-[var(--text-muted)]">
                          Sin{" "}
                          <span className="font-medium text-[var(--text-primary)]">
                            {simRow.wowy.primary_out_player}
                          </span>{" "}
                          ({simRow.wowy.sample_games_without} partidos sin vs.{" "}
                          {simRow.wowy.sample_games_with} con)
                        </div>
                        <div className="num grid grid-cols-4 gap-2 pt-1">
                          <div>
                            <div className="text-[10px] text-[var(--text-muted)]">MIN</div>
                            <div className="font-semibold">
                              {formatSigned(simRow.wowy.raw_delta_min, 1)}
                            </div>
                          </div>
                          <div>
                            <div className="text-[10px] text-[var(--text-muted)]">PTS</div>
                            <div className="font-semibold">
                              {formatSigned(simRow.wowy.raw_delta_pts, 1)}
                            </div>
                          </div>
                          <div>
                            <div className="text-[10px] text-[var(--text-muted)]">REB</div>
                            <div className="font-semibold">
                              {formatSigned(simRow.wowy.raw_delta_reb, 1)}
                            </div>
                          </div>
                          <div>
                            <div className="text-[10px] text-[var(--text-muted)]">AST</div>
                            <div className="font-semibold">
                              {formatSigned(simRow.wowy.raw_delta_ast, 1)}
                            </div>
                          </div>
                        </div>
                      </div>
                    ) : (
                      <p className="text-xs text-[var(--text-muted)]">
                        No hay compañeros marcados como OUT o no existe muestra histórica WOWY previa.
                      </p>
                    )}
                  </div>
                </section>
              ) : null}

              {/* 4. Historical Splits, Quick Chart (when no board props) & Recent 15 Game Logs */}
              <section className="space-y-4">
                {profileLoading ? (
                  <div className="flex items-center justify-center gap-2 py-8 text-xs text-[var(--text-muted)]">
                    <Loader2 className="h-4 w-4 animate-spin text-[var(--accent)]" />
                    Cargando historial y splits de {displayName}...
                  </div>
                ) : profileError ? (
                  <div className="text-xs text-rose-500">{profileError}</div>
                ) : profile ? (
                  <>
                    {/* Quick Bar Chart when player has no board props today */}
                    {playerProps.length === 0 && quickChartGames.length > 0 ? (
                      <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5 space-y-3">
                        <div className="flex flex-wrap items-center justify-between gap-2">
                          <div className="flex flex-wrap items-center gap-1.5">
                            <span className="text-xs font-semibold text-[var(--text-secondary)]">
                              Gráfico rápido (últimos {quickChartGames.length}):
                            </span>
                            <select
                              aria-label="Stat del gráfico rápido"
                              value={quickStat}
                              onChange={(e) => {
                                setQuickStat(e.target.value as QuickChartStat);
                                setQuickLineOverride(null);
                              }}
                              className="h-7 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 text-xs font-semibold uppercase text-[var(--text-primary)]"
                            >
                              {QUICK_CHART_STATS.map((st) => (
                                <option key={st} value={st}>
                                  {statLabel(st)}
                                </option>
                              ))}
                            </select>
                          </div>

                          <div className="flex items-center gap-1.5">
                            <div className="inline-flex h-7 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-0.5 text-[11px]">
                              {(["OVER", "UNDER"] as const).map((s) => (
                                <button
                                  key={s}
                                  type="button"
                                  onClick={() => setQuickSide(s)}
                                  className={cn(
                                    "rounded px-2 font-semibold cursor-pointer",
                                    quickSide === s
                                      ? s === "OVER"
                                        ? "bg-emerald-600 text-white"
                                        : "bg-sky-600 text-white"
                                      : "text-[var(--text-secondary)]"
                                  )}
                                >
                                  {s}
                                </button>
                              ))}
                            </div>

                            <div className="inline-flex h-7 items-center rounded border border-amber-500/50 bg-[var(--bg-subtle)]">
                              <button
                                type="button"
                                aria-label="Bajar línea rápida 0.5"
                                onClick={() =>
                                  setQuickLineOverride(Math.max(0.5, effectiveQuickLine - 0.5))
                                }
                                className="flex h-full w-6 items-center justify-center text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
                              >
                                <Minus className="h-3 w-3" />
                              </button>
                              <span className="num px-2 text-xs font-bold text-amber-500">
                                {effectiveQuickLine.toFixed(1)} {statLabel(quickStat)}
                              </span>
                              <button
                                type="button"
                                aria-label="Subir línea rápida 0.5"
                                onClick={() => setQuickLineOverride(effectiveQuickLine + 0.5)}
                                className="flex h-full w-6 items-center justify-center text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
                              >
                                <Plus className="h-3 w-3" />
                              </button>
                            </div>
                          </div>
                        </div>

                        <PropBarChart
                          games={quickChartGames}
                          line={effectiveQuickLine}
                          side={quickSide}
                          windowSize={15}
                        />
                      </div>
                    ) : null}

                    {/* Splits */}
                    {profile.splits.length > 0 ? (
                      <div>
                        <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                          Promedios recientes y splits ({profile.total_games} partidos en base)
                        </h3>
                        <div className="overflow-x-auto rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)]">
                          <table className="w-full border-collapse text-xs">
                            <thead>
                              <tr className="border-b border-[var(--border-hairline)] text-[10px] font-medium text-[var(--text-muted)]">
                                <th className="px-2.5 py-2 text-left">Split</th>
                                <th className="px-2 py-2 text-right">PJ</th>
                                <th className="px-2 py-2 text-right">MIN</th>
                                <th className="px-2 py-2 text-right">PTS</th>
                                <th className="px-2 py-2 text-right">REB</th>
                                <th className="px-2 py-2 text-right">AST</th>
                                <th className="px-2 py-2 text-right">PRA</th>
                                <th className="px-2 py-2 text-right">STL</th>
                                <th className="px-2 py-2 text-right">BLK</th>
                                <th className="px-2 py-2 text-right">TOV</th>
                                <th className="px-2 py-2 text-right">FGA</th>
                                <th className="px-2 py-2 text-right">FTM</th>
                              </tr>
                            </thead>
                            <tbody className="divide-y divide-[var(--border-hairline)] num">
                              {profile.splits.map((s) => (
                                <tr key={s.label} className="hover:bg-[var(--bg-subtle)]">
                                  <td className="px-2.5 py-1.5 font-sans font-medium text-[var(--text-primary)]">
                                    {s.label}
                                  </td>
                                  <td className="px-2 py-1.5 text-right text-[var(--text-muted)]">
                                    {s.games}
                                  </td>
                                  <td className="px-2 py-1.5 text-right">{s.min.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right font-semibold">
                                    {s.pts.toFixed(1)}
                                  </td>
                                  <td className="px-2 py-1.5 text-right">{s.reb.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right">{s.ast.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right font-semibold text-amber-600 dark:text-amber-400">
                                    {s.pra.toFixed(1)}
                                  </td>
                                  <td className="px-2 py-1.5 text-right">{s.stl.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right">{s.blk.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right">{s.tov.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right">{s.fga.toFixed(1)}</td>
                                  <td className="px-2 py-1.5 text-right">{s.ftm.toFixed(1)}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    ) : null}

                    {/* Recent Game Logs */}
                    <div>
                      <h3 className="mb-2 text-xs font-semibold uppercase tracking-wider text-[var(--text-muted)]">
                        Últimos {profile.recent_games.length} partidos
                      </h3>
                      <div className="overflow-x-auto rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)]">
                        <table className="w-full border-collapse text-xs">
                          <thead>
                            <tr className="border-b border-[var(--border-hairline)] text-[10px] font-medium text-[var(--text-muted)]">
                              <th className="px-2.5 py-2 text-left">Fecha</th>
                              <th className="px-2 py-2 text-left">Rival</th>
                              <th className="px-1.5 py-2 text-center">Res</th>
                              <th className="px-2 py-2 text-right">MIN</th>
                              <th className="px-2 py-2 text-right">PTS</th>
                              <th className="px-2 py-2 text-right">REB</th>
                              <th className="px-2 py-2 text-right">AST</th>
                              <th className="px-2 py-2 text-right">PRA</th>
                              <th className="px-2 py-2 text-right">STL</th>
                              <th className="px-2 py-2 text-right">BLK</th>
                              <th className="px-2 py-2 text-right">TOV</th>
                              <th className="px-2 py-2 text-right">FGA</th>
                              <th className="px-2 py-2 text-right">FTM</th>
                              <th className="px-2 py-2 text-right">+/-</th>
                            </tr>
                          </thead>
                          <tbody className="divide-y divide-[var(--border-hairline)] num">
                            {profile.recent_games.map((g) => (
                              <tr key={g.game_id} className="hover:bg-[var(--bg-subtle)]">
                                <td className="px-2.5 py-1.5 text-[var(--text-muted)]">
                                  {g.game_date}
                                </td>
                                <td className="px-2 py-1.5 font-sans font-medium">
                                  {g.is_home ? "vs" : "@"} {g.opponent_abbreviation}
                                </td>
                                <td className="px-1.5 py-1.5 text-center">
                                  {g.wl ? (
                                    <span
                                      className={cn(
                                        "rounded px-1 py-px text-[10px] font-semibold",
                                        g.wl === "W"
                                          ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                                          : "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                                      )}
                                    >
                                      {g.wl}
                                    </span>
                                  ) : (
                                    "—"
                                  )}
                                </td>
                                <td className="px-2 py-1.5 text-right">{g.min.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right font-semibold">
                                  {g.pts.toFixed(0)}
                                </td>
                                <td className="px-2 py-1.5 text-right">{g.reb.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right">{g.ast.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right font-semibold text-amber-600 dark:text-amber-400">
                                  {g.pra.toFixed(0)}
                                </td>
                                <td className="px-2 py-1.5 text-right">{g.stl.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right">{g.blk.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right">{g.tov.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right">{g.fga.toFixed(0)}</td>
                                <td className="px-2 py-1.5 text-right">{g.ftm.toFixed(0)}</td>
                                <td
                                  className={cn(
                                    "px-2 py-1.5 text-right",
                                    g.plus_minus > 0
                                      ? "text-emerald-600 dark:text-emerald-400"
                                      : g.plus_minus < 0
                                      ? "text-rose-600 dark:text-rose-400"
                                      : "text-[var(--text-muted)]"
                                  )}
                                >
                                  {formatSigned(g.plus_minus, 0)}
                                </td>
                              </tr>
                            ))}
                          </tbody>
                        </table>
                      </div>
                    </div>
                  </>
                ) : (
                  <div className="py-8 text-center text-xs text-[var(--text-muted)]">
                    No se encontraron registros históricos recientes para {displayName}.
                  </div>
                )}
              </section>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
