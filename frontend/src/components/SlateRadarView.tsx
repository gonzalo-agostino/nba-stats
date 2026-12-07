import { useMemo, useState } from "react";
import {
  AlertTriangle,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Flame,
  Layers,
  Loader2,
  Plus,
  SlidersHorizontal,
  TrendingUp,
} from "lucide-react";
import type {
  PropBoardGameMeta,
  PropBoardItem,
  SlateGameItem,
  TeamItem,
} from "@/lib/api";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import type { OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import { cn, formatSigned } from "@/lib/utils";

interface SlateRadarViewProps {
  slateDate: string;
  slateLoading: boolean;
  slateGames: SlateGameItem[];
  boardGames: PropBoardGameMeta[];
  boardItems: PropBoardItem[];
  teams: TeamItem[];
  lockedPickIds: string[];
  onDateChange: (isoDate: string) => void;
  onToggleLockPick: (pickId: string) => void;
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
  onOpenPropsForGame: (gameId: string) => void;
  onOpenSgpForGame: (gameId: string, label: string) => void;
  onOpenGameDetail: (game: SlateGameItem) => void;
  onGoToProps: () => void;
}

type RadarFilter = "all" | "shootout" | "injuries" | "no_blowout";
type RadarSort = "value" | "edge" | "total";

const TOP_ROI_STATS = new Set(["pts", "ast", "ra", "pr", "reb"]);

function shiftIsoDate(isoDate: string, deltaDays: number): string {
  const ref =
    isoDate ||
    new Intl.DateTimeFormat("en-CA", {
      timeZone: "America/New_York",
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
    }).format(new Date());
  const [y, m, d] = ref.slice(0, 10).split("-").map(Number);
  const shifted = new Date(Date.UTC(y, m - 1, d + deltaDays));
  return shifted.toISOString().slice(0, 10);
}

function statLabel(stat: string): string {
  if (stat === "fg3m") return "3PM";
  return stat.toUpperCase();
}

function shortLastName(fullName: string): string {
  const parts = fullName.trim().split(/\s+/);
  return parts.length > 1 ? parts[parts.length - 1] : fullName;
}

export function SlateRadarView({
  slateDate,
  slateLoading,
  slateGames,
  boardGames,
  boardItems,
  teams,
  lockedPickIds,
  onDateChange,
  onToggleLockPick,
  onOpenPlayer,
  onOpenPropsForGame,
  onOpenSgpForGame,
  onOpenGameDetail,
  onGoToProps,
}: SlateRadarViewProps) {
  const [filter, setFilter] = useState<RadarFilter>("all");
  const [sortBy, setSortBy] = useState<RadarSort>("value");
  const [onlyMlAgrees, setOnlyMlAgrees] = useState<boolean>(true);
  const [picksPerGame, setPicksPerGame] = useState<number>(3);
  const [expandedGameIds, setExpandedGameIds] = useState<Record<string, boolean>>({});

  function toggleExpandGame(gameId: string) {
    setExpandedGameIds((prev) => ({ ...prev, [gameId]: !prev[gameId] }));
  }

  const teamNameById = useMemo(() => {
    const map = new Map<number, string>();
    for (const t of teams) map.set(t.team_id, t.full_name);
    return map;
  }, [teams]);

  const enrichedGames = useMemo(() => {
    const metaById = new Map<string, PropBoardGameMeta>();
    for (const bg of boardGames) metaById.set(bg.game_id, bg);

    const propsByGame = new Map<string, PropBoardItem[]>();
    for (const item of boardItems) {
      const list = propsByGame.get(item.game_id) ?? [];
      list.push(item);
      propsByGame.set(item.game_id, list);
    }

    return slateGames.map((sg) => {
      const meta = metaById.get(sg.game_id);
      const gameProps = propsByGame.get(sg.game_id) ?? [];

      // Fallback spread/total from first prop item if board meta wasn't populated yet
      const firstProp = gameProps[0];
      const totalPoints =
        meta?.total_points ?? firstProp?.game_total ?? null;
      const spreadHome =
        meta?.spread_home ??
        (firstProp?.team_spread !== null && firstProp?.team_spread !== undefined
          ? firstProp.is_home
            ? firstProp.team_spread
            : -firstProp.team_spread
          : null);
      const blowoutRisk =
        meta?.blowout_risk ??
        (spreadHome !== null ? Math.abs(spreadHome) >= 11.5 : false);
      const isShootout =
        !blowoutRisk &&
        totalPoints !== null &&
        totalPoints >= 228 &&
        (spreadHome === null || Math.abs(spreadHome) <= 6.5);
      const isLowTotal =
        !blowoutRisk && totalPoints !== null && totalPoints <= 216;

      // Key injuries (combine meta OUT/DTD or fallback from board items)
      const awayOuts = meta?.away_outs ?? [];
      const homeOuts = meta?.home_outs ?? [];
      const awayDtd = meta?.away_dtd ?? [];
      const homeDtd = meta?.home_dtd ?? [];

      // Filter by ML agreement if enabled, then rank by selected sort (always putting ML agrees first)
      const eligibleProps = onlyMlAgrees
        ? gameProps.filter((p) => p.ml_agrees)
        : gameProps;

      const rankedProps = [...eligibleProps].sort((a, b) => {
        if (a.ml_agrees !== b.ml_agrees) return a.ml_agrees ? -1 : 1;
        if (sortBy === "edge") {
          return Math.abs(b.ml_edge) - Math.abs(a.ml_edge) || b.conviction_score - a.conviction_score;
        }
        const aScore =
          a.conviction_score +
          (TOP_ROI_STATS.has(a.stat) ? 6 : 0) +
          Math.min(8, Math.abs(a.ml_edge) * 1.5) -
          (a.blowout_risk && a.recommended_side === "OVER" ? 15 : 0);
        const bScore =
          b.conviction_score +
          (TOP_ROI_STATS.has(b.stat) ? 6 : 0) +
          Math.min(8, Math.abs(b.ml_edge) * 1.5) -
          (b.blowout_risk && b.recommended_side === "OVER" ? 15 : 0);
        return bScore - aScore;
      });

      const primaryPicks: PropBoardItem[] = [];
      const extraPicks: PropBoardItem[] = [];
      const usedPlayers = new Set<number>();
      for (const p of rankedProps) {
        if (!usedPlayers.has(p.player_id)) {
          usedPlayers.add(p.player_id);
          primaryPicks.push(p);
        } else {
          extraPicks.push(p);
        }
      }
      const orderedPicks = [...primaryPicks, ...extraPicks];

      const bestConviction = orderedPicks[0]?.conviction_score ?? 0;
      const bestEdge = orderedPicks[0] ? Math.abs(orderedPicks[0].ml_edge) : 0;
      const hasInjuries =
        awayOuts.length + homeOuts.length + awayDtd.length + homeDtd.length > 0;

      return {
        game: sg,
        awayName: teamNameById.get(sg.away_team_id) ?? sg.away_abbr,
        homeName: teamNameById.get(sg.home_team_id) ?? sg.home_abbr,
        totalPoints,
        spreadHome,
        blowoutRisk,
        isShootout,
        isLowTotal,
        awayOuts,
        homeOuts,
        awayDtd,
        homeDtd,
        hasInjuries,
        propsCount: gameProps.length,
        orderedPicks,
        bestConviction,
        bestEdge,
      };
    });
  }, [slateGames, boardGames, boardItems, teamNameById, onlyMlAgrees, sortBy]);

  const visibleGames = useMemo(() => {
    const filtered = enrichedGames.filter((g) => {
      if (filter === "shootout") return g.isShootout;
      if (filter === "injuries") return g.hasInjuries;
      if (filter === "no_blowout") return !g.blowoutRisk;
      return true;
    });
    return filtered.sort((a, b) => {
      if (sortBy === "total") {
        return (b.totalPoints ?? 0) - (a.totalPoints ?? 0);
      }
      if (sortBy === "edge") {
        return b.bestEdge - a.bestEdge || b.bestConviction - a.bestConviction;
      }
      return (
        b.bestConviction - a.bestConviction ||
        (b.totalPoints ?? 0) - (a.totalPoints ?? 0)
      );
    });
  }, [enrichedGames, filter, sortBy]);

  return (
    <div className="space-y-4">
      {/* Slim Top Controls: Date + Clean Filters + Sort */}
      <div className="flex flex-col gap-2.5 sm:flex-row sm:items-center sm:justify-between">
        <div className="flex flex-wrap items-center gap-2">
          <div className="inline-flex h-9 shrink-0 items-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-1 sm:h-8">
            <button
              type="button"
              aria-label="Día anterior"
              onClick={() => onDateChange(shiftIsoDate(slateDate, -1))}
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <ChevronLeft className="h-4 w-4" />
            </button>
            <input
              type="date"
              aria-label="Fecha de partidos"
              value={slateDate}
              onChange={(e) => {
                if (e.target.value) onDateChange(e.target.value);
              }}
              className="num h-full bg-transparent px-1.5 text-xs font-semibold text-[var(--text-primary)] focus:outline-none cursor-pointer"
            />
            <button
              type="button"
              aria-label="Día siguiente"
              onClick={() => onDateChange(shiftIsoDate(slateDate, 1))}
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <ChevronRight className="h-4 w-4" />
            </button>
          </div>

          <div className="ui-pill-group">
            {(
              [
                { id: "all", label: `Todos (${enrichedGames.length})` },
                { id: "shootout", label: "Tiroteos" },
                { id: "injuries", label: "Con bajas" },
                { id: "no_blowout", label: "Sin paliza" },
              ] as const
            ).map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setFilter(f.id)}
                className={cn(
                  "h-7 rounded-md px-2.5 text-xs font-medium transition-colors sm:h-6 sm:text-[11px] cursor-pointer",
                  filter === f.id
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                {f.label}
              </button>
            ))}
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={() => setOnlyMlAgrees((v) => !v)}
            title="Mostrar solo picks donde la proyección LightGBM coincide con la racha L10"
            className={cn(
              "inline-flex h-8 items-center gap-1 rounded-lg border px-2.5 text-xs font-semibold transition-colors cursor-pointer",
              onlyMlAgrees
                ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                : "border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-muted)] hover:text-[var(--text-primary)]"
            )}
          >
            <CheckCircle2 className="h-3.5 w-3.5" />
            <span>Solo ML ✓</span>
          </button>

          <div className="inline-flex h-8 items-center gap-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2 text-xs">
            <span className="text-[11px] text-[var(--text-muted)]">Picks:</span>
            {[2, 3, 4, 5, 6, 99].map((n) => (
              <button
                key={n}
                type="button"
                onClick={() => setPicksPerGame(n)}
                className={cn(
                  "num h-6 rounded px-1.5 text-[11px] font-semibold transition-colors cursor-pointer",
                  picksPerGame === n
                    ? "bg-amber-500 text-slate-950"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                {n === 99 ? "Todos" : n}
              </button>
            ))}
          </div>

          <select
            aria-label="Ordenar partidos"
            value={sortBy}
            onChange={(e) => setSortBy(e.target.value as RadarSort)}
            className="ui-select h-8 text-xs"
          >
            <option value="value">Orden: Mejor valor</option>
            <option value="edge">Orden: Mayor Edge ML</option>
            <option value="total">Orden: Mayor Total O/U</option>
          </select>
        </div>
      </div>

      {/* Main Games Grid */}
      {slateLoading ? (
        <div className="flex items-center justify-center gap-2 py-16 text-xs text-[var(--text-muted)]">
          <Loader2 className="h-4 w-4 animate-spin text-amber-500" />
          Cargando partidos de la jornada...
        </div>
      ) : visibleGames.length === 0 ? (
        <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-6 py-12 text-center">
          <p className="text-sm font-semibold text-[var(--text-primary)]">
            {enrichedGames.length === 0
              ? `No hay partidos programados para ${slateDate || "esta fecha"}.`
              : "Ningún partido coincide con este filtro."}
          </p>
          {filter !== "all" ? (
            <button
              type="button"
              onClick={() => setFilter("all")}
              className="mt-3 text-xs font-semibold text-amber-500 hover:underline cursor-pointer"
            >
              Ver todos los partidos
            </button>
          ) : null}
        </div>
      ) : (
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
          {visibleGames.map((entry) => {
            const { game } = entry;
            const label = `${game.away_abbr} @ ${game.home_abbr}`;
            const outTags = [
              ...entry.awayOuts.map((n) => `${shortLastName(n)} (${game.away_abbr})`),
              ...entry.homeOuts.map((n) => `${shortLastName(n)} (${game.home_abbr})`),
            ];
            const dtdTags = [
              ...entry.awayDtd.map((n) => `${shortLastName(n)} (${game.away_abbr})`),
              ...entry.homeDtd.map((n) => `${shortLastName(n)} (${game.home_abbr})`),
            ];

            return (
              <article
                key={game.game_id}
                className="flex flex-col justify-between rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-4 transition-colors hover:border-[var(--text-muted)]/40"
              >
                <div className="space-y-3">
                  {/* 1. Clean Matchup + Vegas Header */}
                  <div className="flex items-start justify-between gap-3">
                    <div>
                      <div className="flex items-center gap-2">
                        <h3 className="num text-base font-bold tracking-tight text-[var(--text-primary)]">
                          {game.away_abbr}{" "}
                          <span className="font-normal text-[var(--text-muted)]">@</span>{" "}
                          {game.home_abbr}
                        </h3>
                        {game.away_b2b || game.home_b2b ? (
                          <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-500">
                            B2B {game.away_b2b && game.home_b2b ? "ambos" : game.away_b2b ? game.away_abbr : game.home_abbr}
                          </span>
                        ) : null}
                      </div>
                      <p className="mt-0.5 text-xs text-[var(--text-muted)]">
                        {game.game_status || slateDate}
                      </p>
                    </div>

                    {/* Vegas + Single Game Script Indicator */}
                    <div className="flex flex-col items-end gap-1">
                      {entry.totalPoints !== null || entry.spreadHome !== null ? (
                        <div className="num text-xs font-semibold text-[var(--text-primary)]">
                          {entry.totalPoints !== null ? `O/U ${entry.totalPoints.toFixed(1)}` : ""}
                          {entry.totalPoints !== null && entry.spreadHome !== null ? " · " : ""}
                          {entry.spreadHome !== null
                            ? `${game.home_abbr} ${formatSigned(entry.spreadHome, 1)}`
                            : ""}
                        </div>
                      ) : null}

                      {entry.blowoutRisk ? (
                        <span className="inline-flex items-center gap-1 rounded-full bg-rose-500/15 px-2 py-0.5 text-[10px] font-semibold text-rose-500">
                          <AlertTriangle className="h-3 w-3" />
                          Riesgo de paliza
                        </span>
                      ) : entry.isShootout ? (
                        <span className="inline-flex items-center gap-1 rounded-full bg-emerald-500/15 px-2 py-0.5 text-[10px] font-semibold text-emerald-600 dark:text-emerald-400">
                          <Flame className="h-3 w-3" />
                          Tiroteo parejo
                        </span>
                      ) : entry.isLowTotal ? (
                        <span className="inline-flex items-center rounded-full bg-sky-500/15 px-2 py-0.5 text-[10px] font-semibold text-sky-600 dark:text-sky-400">
                          Ritmo defensivo
                        </span>
                      ) : null}
                    </div>
                  </div>

                  {/* 2. Key Injuries (Single calm line, only if any exist) */}
                  {outTags.length > 0 || dtdTags.length > 0 ? (
                    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] leading-snug text-[var(--text-secondary)]">
                      {outTags.length > 0 ? (
                        <span>
                          <span className="font-semibold text-rose-500">OUT:</span>{" "}
                          {outTags.slice(0, 3).join(", ")}
                          {outTags.length > 3 ? ` +${outTags.length - 3}` : ""}
                        </span>
                      ) : null}
                      {dtdTags.length > 0 ? (
                        <span>
                          <span className="font-semibold text-amber-500">DTD:</span>{" "}
                          {dtdTags.slice(0, 3).join(", ")}
                          {dtdTags.length > 3 ? ` +${dtdTags.length - 3}` : ""}
                        </span>
                      ) : null}
                    </div>
                  ) : null}

                  {/* 3. Top N Picks of this Game (user-configurable count + per-card expand) */}
                  {(() => {
                    const isExpanded = Boolean(expandedGameIds[game.game_id]);
                    const shownPicks = isExpanded
                      ? entry.orderedPicks
                      : entry.orderedPicks.slice(0, picksPerGame);
                    const remainingCount = entry.orderedPicks.length - shownPicks.length;
                    return (
                      <div className="divide-y divide-[var(--border-hairline)] rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)]/50">
                        {shownPicks.length > 0 ? (
                          <>
                            {shownPicks.map((pick) => {
                              const isLocked = lockedPickIds.includes(pick.id);
                              const isOver = pick.recommended_side === "OVER";
                              return (
                                <div
                                  key={pick.id}
                                  className="flex items-center justify-between gap-2 px-3 py-2.5"
                                >
                                  <button
                                    type="button"
                                    onClick={() =>
                                      onOpenPlayer?.({
                                        playerId: pick.player_id,
                                        playerName: pick.player_name,
                                        preferredStat: pick.stat,
                                        preferredPickId: pick.id,
                                      })
                                    }
                                    className="flex flex-1 items-center gap-2.5 min-w-0 text-left group cursor-pointer"
                                  >
                                    <PlayerAvatar
                                      playerId={pick.player_id}
                                      name={pick.player_name}
                                      size="sm"
                                    />
                                    <div className="min-w-0">
                                      <div className="truncate text-xs font-semibold text-[var(--text-primary)] group-hover:text-amber-500 transition-colors">
                                        {pick.player_name}
                                      </div>
                                      <div className="num mt-0.5 flex items-center gap-1.5 text-[11px]">
                                        <span
                                          className={cn(
                                            "font-bold",
                                            isOver
                                              ? "text-emerald-600 dark:text-emerald-400"
                                              : "text-sky-600 dark:text-sky-400"
                                          )}
                                        >
                                          {isOver ? "OVER" : "UNDER"} {pick.line.toFixed(1)}{" "}
                                          {statLabel(pick.stat)}
                                        </span>
                                        <span className="text-[var(--text-muted)]">
                                          @{pick.odds_decimal.toFixed(2)}
                                        </span>
                                      </div>
                                    </div>
                                  </button>

                                  <div className="flex items-center gap-2 shrink-0">
                                    <div className="num text-right">
                                      <div className="flex items-center justify-end gap-1">
                                        {pick.ml_agrees ? (
                                          <span
                                            title="LightGBM coincide con la racha L10"
                                            className="inline-flex items-center gap-0.5 rounded bg-emerald-500/15 px-1 py-px text-[9px] font-semibold text-emerald-500"
                                          >
                                            ML ✓
                                          </span>
                                        ) : (
                                          <span
                                            title="Ojo: la proyección ML va en sentido contrario a la racha L10"
                                            className="rounded bg-amber-500/15 px-1 py-px text-[9px] font-semibold text-amber-500"
                                          >
                                            ML ≠
                                          </span>
                                        )}
                                        <span
                                          className={cn(
                                            "text-[11px] font-bold",
                                            pick.l10.pct >= 70
                                              ? "text-emerald-500"
                                              : pick.l10.pct >= 50
                                              ? "text-amber-500"
                                              : "text-[var(--text-secondary)]"
                                          )}
                                        >
                                          {pick.l10.hits}/{pick.l10.total} L10
                                        </span>
                                      </div>
                                      <div className="text-[10px] text-[var(--text-muted)]">
                                        ML {pick.ml_projection.toFixed(1)}{" "}
                                        <span
                                          className={cn(
                                            "font-semibold",
                                            pick.ml_agrees
                                              ? "text-emerald-500"
                                              : "text-amber-500"
                                          )}
                                        >
                                          ({formatSigned(pick.ml_edge, 1)})
                                        </span>
                                      </div>
                                    </div>

                                    <button
                                      type="button"
                                      onClick={() => onToggleLockPick(pick.id)}
                                      className={cn(
                                        "inline-flex h-7 items-center gap-1 rounded-md px-2 text-[11px] font-semibold transition-colors cursor-pointer",
                                        isLocked
                                          ? "bg-amber-500 text-slate-950"
                                          : "border border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:border-amber-500 hover:text-[var(--text-primary)]"
                                      )}
                                    >
                                      {isLocked ? (
                                        <Check className="h-3.5 w-3.5 stroke-[3]" />
                                      ) : (
                                        <Plus className="h-3.5 w-3.5" />
                                      )}
                                      <span className="hidden sm:inline">
                                        {isLocked ? "Listo" : "Boleto"}
                                      </span>
                                    </button>
                                  </div>
                                </div>
                              );
                            })}
                            {remainingCount > 0 || isExpanded ? (
                              <button
                                type="button"
                                onClick={() => toggleExpandGame(game.game_id)}
                                className="w-full py-1.5 text-center text-[11px] font-semibold text-amber-600 dark:text-amber-400 hover:bg-[var(--bg-subtle)] cursor-pointer"
                              >
                                {isExpanded
                                  ? "Mostrar menos"
                                  : `Ver ${remainingCount} picks más de este partido`}
                              </button>
                            ) : null}
                          </>
                        ) : entry.propsCount > 0 && onlyMlAgrees ? (
                          <div className="flex items-center justify-between gap-2 px-3 py-3 text-xs text-[var(--text-muted)]">
                            <span>Ningún prop de este partido tiene coincidencia ML ✓ + L10.</span>
                            <button
                              type="button"
                              onClick={() => setOnlyMlAgrees(false)}
                              className="shrink-0 font-semibold text-amber-500 hover:underline cursor-pointer"
                            >
                              Ver todos ({entry.propsCount})
                            </button>
                          </div>
                        ) : (
                          <div className="flex items-center justify-between gap-2 px-3 py-3 text-xs text-[var(--text-muted)]">
                            <span>Sin líneas de props cacheadas para este partido.</span>
                            <button
                              type="button"
                              onClick={onGoToProps}
                              className="inline-flex shrink-0 items-center gap-1 font-semibold text-amber-500 hover:underline cursor-pointer"
                            >
                              <TrendingUp className="h-3 w-3" />
                              Capturar en Props
                            </button>
                          </div>
                        )}
                      </div>
                    );
                  })()}
                </div>

                {/* 4. Clean Action Footer */}
                <div className="mt-3.5 flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-3">
                  <button
                    type="button"
                    onClick={() => onOpenGameDetail(game)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md px-2 text-xs font-medium text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] cursor-pointer"
                  >
                    <SlidersHorizontal className="h-3.5 w-3.5" />
                    <span>Simular bajas / Planilla</span>
                  </button>

                  <div className="flex items-center gap-1.5">
                    {entry.propsCount > 0 ? (
                      <>
                        <button
                          type="button"
                          onClick={() => onOpenSgpForGame(game.game_id, label)}
                          className="inline-flex h-7 items-center gap-1 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 text-xs font-medium text-[var(--text-primary)] hover:border-amber-500 cursor-pointer"
                        >
                          <Layers className="h-3 w-3 text-amber-500" />
                          SGP
                        </button>
                        <button
                          type="button"
                          onClick={() => onOpenPropsForGame(game.game_id)}
                          className="inline-flex h-7 items-center gap-1 rounded-md bg-amber-500 px-2.5 text-xs font-semibold text-slate-950 hover:opacity-90 cursor-pointer"
                        >
                          <span>Ver props ({entry.propsCount})</span>
                          <ArrowRight className="h-3.5 w-3.5" />
                        </button>
                      </>
                    ) : null}
                  </div>
                </div>
              </article>
            );
          })}
        </div>
      )}
    </div>
  );
}
