import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronLeft,
  ChevronRight,
  Layers,
  Loader2,
  Plus,
} from "lucide-react";
import {
  fetchPropBoard,
  type PropBoardItem,
  type PropBoardResponse,
} from "@/lib/api";
import { ParlayBuilderModal } from "@/components/ParlayBuilderModal";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import type { OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import {
  PropDetailPanel,
  STAT_DISPLAY_ORDER,
  statLabel,
} from "@/components/PropDetailPanel";
import { cn, formatSigned } from "@/lib/utils";

function hitRateColor(pct: number): string {
  if (pct >= 70) return "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 border-emerald-500/30";
  if (pct >= 50) return "bg-amber-500/15 text-amber-600 dark:text-amber-400 border-amber-500/30";
  return "bg-rose-500/15 text-rose-600 dark:text-rose-400 border-rose-500/30";
}

const PROPS_CACHE_KEY = "nba_props_board_v1";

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

function readCachedBoard(targetDate?: string): PropBoardResponse | null {
  try {
    const raw = localStorage.getItem(PROPS_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as PropBoardResponse;
    if (!parsed || !Array.isArray(parsed.items)) return null;
    if (targetDate && parsed.game_date !== targetDate) return null;
    return parsed;
  } catch {
    return null;
  }
}

function writeCachedBoard(board: PropBoardResponse): void {
  try {
    localStorage.setItem(PROPS_CACHE_KEY, JSON.stringify(board));
  } catch {
    // ignore quota errors
  }
}

interface PropsBoardViewProps {
  activeDate?: string;
  isActive?: boolean;
  syncVersion?: number;
  onDateChange?: (isoDate: string) => void;
  externalGameFilter?: string | null;
  externalSelectedPlayer?: { playerId: number; seq: number } | null;
  lockedPickIds?: string[];
  onToggleLockPick?: (pickId: string) => void;
  onClearLocks?: () => void;
  onBoardLoaded?: (board: PropBoardResponse) => void;
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
}

export function PropsBoardView({
  activeDate,
  isActive = true,
  syncVersion = 0,
  onDateChange,
  externalGameFilter,
  externalSelectedPlayer,
  lockedPickIds: controlledLockedIds,
  onToggleLockPick,
  onClearLocks,
  onBoardLoaded,
  onOpenPlayer,
}: PropsBoardViewProps) {
  const [mobileDetailOpen, setMobileDetailOpen] = useState(false);
  const [localLockedPickIds, setLocalLockedPickIds] = useState<string[]>([]);
  const [parlayOpen, setParlayOpen] = useState(false);

  const lockedPickIds = controlledLockedIds ?? localLockedPickIds;

  function toggleLockPick(pickId: string) {
    if (onToggleLockPick) {
      onToggleLockPick(pickId);
    } else {
      setLocalLockedPickIds((prev) =>
        prev.includes(pickId) ? prev.filter((id) => id !== pickId) : [...prev, pickId]
      );
    }
  }

  function clearAllLocks() {
    if (onClearLocks) {
      onClearLocks();
    } else {
      setLocalLockedPickIds([]);
    }
  }
  const initialCached = readCachedBoard(activeDate);
  const [loadedBoard, setBoard] = useState<PropBoardResponse | null>(initialCached);
  const board = activeDate && loadedBoard?.game_date !== activeDate ? null : loadedBoard;
  const [loading, setLoading] = useState(!initialCached);
  const [visiblePropsCount, setVisiblePropsCount] = useState(50);
  const [error, setError] = useState<string | null>(null);

  // Filters
  const [statFilter, setStatFilter] = useState<string>("ALL");
  const [sideFilter, setSideFilter] = useState<"ALL" | "OVER" | "UNDER">("ALL");
  const [gameFilter, setGameFilter] = useState<string>("ALL");
  const [teamFilter, setTeamFilter] = useState<string>("ALL");
  const [onlyMlAgrees, setOnlyMlAgrees] = useState<boolean>(true);
  const [sortBy, setSortBy] = useState<"conviction" | "l10" | "edge">("conviction");

  // Selected Prop
  const [selectedId, setSelectedId] = useState<string | null>(initialCached?.items[0]?.id ?? null);
  const itemRefs = useRef<Record<string, HTMLButtonElement | null>>({});

  const boardAbortRef = useRef<AbortController | null>(null);
  const boardSeqRef = useRef(0);

  async function loadBoard(targetDate?: string, silent = false) {
    boardAbortRef.current?.abort();
    const controller = new AbortController();
    boardAbortRef.current = controller;
    const seq = ++boardSeqRef.current;

    if (!silent) {
      setLoading(true);
      setError(null);
    }
    try {
      const res = await fetchPropBoard(targetDate, controller.signal);
      if (seq !== boardSeqRef.current || controller.signal.aborted) return;
      setBoard(res);
      onBoardLoaded?.(res);
      writeCachedBoard(res);
      if (res.items.length > 0) {
        setSelectedId((prev) =>
          prev && res.items.some((i) => i.id === prev) ? prev : res.items[0].id
        );
      } else {
        setSelectedId(null);
      }
    } catch (err) {
      if (seq !== boardSeqRef.current || controller.signal.aborted) return;
      if (!silent) {
        setError(err instanceof Error ? err.message : "Error cargando tablero de props.");
      }
    } finally {
      if (seq === boardSeqRef.current && !silent) {
        setLoading(false);
      }
    }
  }

  useEffect(() => {
    if (initialCached) {
      onBoardLoaded?.(initialCached);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (externalGameFilter) {
      setGameFilter(externalGameFilter);
      setTeamFilter("ALL");
      setMobileDetailOpen(false);
    }
  }, [externalGameFilter]);

  useEffect(() => {
    if (!externalSelectedPlayer) return;
    const items = board?.items ?? [];
    const match =
      items.find((it) => it.player_id === externalSelectedPlayer.playerId && it.ml_agrees) ??
      items.find((it) => it.player_id === externalSelectedPlayer.playerId);
    if (!match) return;
    setStatFilter("ALL");
    setSideFilter("ALL");
    setGameFilter("ALL");
    setTeamFilter("ALL");
    if (!match.ml_agrees) {
      setOnlyMlAgrees(false);
    }
    setSelectedId(match.id);
    setMobileDetailOpen(true);
    window.setTimeout(() => {
      itemRefs.current[match.id]?.scrollIntoView({ block: "nearest", behavior: "smooth" });
    }, 60);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [externalSelectedPlayer?.seq]);

  useEffect(() => {
    setVisiblePropsCount(50);
    setGameFilter("ALL");
  }, [activeDate]);

  useEffect(() => {
    void loadBoard(activeDate, Boolean(board) && !loading);
    return () => {
      boardAbortRef.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeDate, syncVersion]);

  useEffect(() => {
    setVisiblePropsCount(50);
  }, [statFilter, sideFilter, gameFilter, teamFilter, onlyMlAgrees, sortBy]);

  const allItems = board?.items ?? [];
  const availableStats = Array.from(new Set(allItems.map((i) => i.stat))).sort((a, b) => {
    const ia = STAT_DISPLAY_ORDER.indexOf(a);
    const ib = STAT_DISPLAY_ORDER.indexOf(b);
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
  });

  const availableTeams = Array.from(
    new Set(
      allItems
        .filter((i) => gameFilter === "ALL" || i.game_id === gameFilter)
        .map((i) => i.team_abbreviation)
    )
  ).sort();

  const favorableEdge = (item: PropBoardItem) =>
    item.recommended_side === "OVER" ? item.ml_edge : -item.ml_edge;

  const filteredItems = allItems
    .filter((i) => {
      if (onlyMlAgrees && !i.ml_agrees) return false;
      if (statFilter !== "ALL" && i.stat !== statFilter) return false;
      if (sideFilter !== "ALL" && i.recommended_side !== sideFilter) return false;
      if (gameFilter !== "ALL" && i.game_id !== gameFilter) return false;
      if (teamFilter !== "ALL" && i.team_abbreviation !== teamFilter) return false;
      return true;
    })
    .sort((a, b) => {
      if (sortBy === "l10") return b.l10.pct - a.l10.pct || b.conviction_score - a.conviction_score;
      if (sortBy === "edge") {
        if (a.ml_agrees !== b.ml_agrees) return a.ml_agrees ? -1 : 1;
        return favorableEdge(b) - favorableEdge(a) || b.conviction_score - a.conviction_score;
      }
      return b.conviction_score - a.conviction_score || b.l10.pct - a.l10.pct;
    });

  const selected: PropBoardItem | null =
    allItems.find((i) => i.id === selectedId) ?? filteredItems[0] ?? null;

  const selectedPlayerProps = useMemo(
    () => (selected ? allItems.filter((i) => i.player_id === selected.player_id) : []),
    [allItems, selected]
  );

  // When the user changes left-list filters/date and the active item is not in filteredItems, snap to first filtered item.
  // (Allows picking any of the same player's other props from PropDetailPanel chips without snapping back.)
  useEffect(() => {
    if (filteredItems.length === 0) return;
    if (!selectedId || !filteredItems.some((i) => i.id === selectedId)) {
      setSelectedId(filteredItems[0].id);
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [statFilter, sideFilter, gameFilter, teamFilter, onlyMlAgrees, activeDate]);

  // Keyboard navigation (ArrowUp / ArrowDown) through the filtered props list
  useEffect(() => {
    if (!isActive) return;
    function onKeyDown(e: KeyboardEvent) {
      if (e.key !== "ArrowDown" && e.key !== "ArrowUp") return;
      const tag = (e.target as HTMLElement | null)?.tagName;
      if (tag === "INPUT" || tag === "TEXTAREA" || tag === "SELECT") return;
      if (filteredItems.length === 0) return;

      e.preventDefault();
      const currIdx = selected ? filteredItems.findIndex((i) => i.id === selected.id) : -1;
      const nextIdx =
        currIdx === -1
          ? 0
          : e.key === "ArrowDown"
          ? Math.min(filteredItems.length - 1, currIdx + 1)
          : Math.max(0, currIdx - 1);
      const nextItem = filteredItems[nextIdx];
      if (nextItem) {
        setSelectedId(nextItem.id);
        itemRefs.current[nextItem.id]?.scrollIntoView({ block: "nearest", behavior: "smooth" });
      }
    }
    window.addEventListener("keydown", onKeyDown);
    return () => window.removeEventListener("keydown", onKeyDown);
  }, [filteredItems, selected, isActive]);

  const displayDate = activeDate || board?.game_date || "";
  const visibleItems = filteredItems.slice(0, visiblePropsCount);
  const hasMoreItems = filteredItems.length > visibleItems.length;

  return (
    <div className="space-y-3">
      {/* Top Filter & Capture Bar (Date selector + Clean mobile grid + sleek desktop bar) */}
      <div className="ui-card space-y-2.5 p-3 sm:p-3.5">
        {/* Row 1: Date selector + Stat chips + Primary actions */}
        <div className="flex flex-col gap-2.5 lg:flex-row lg:items-center lg:justify-between">
          <div className="flex flex-wrap items-center gap-2">
            {/* Inline Date Picker directly in Props */}
            {onDateChange ? (
              <div className="inline-flex h-9 shrink-0 items-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-1 sm:h-8">
                <button
                  type="button"
                  aria-label="Día anterior"
                  onClick={() => onDateChange(shiftIsoDate(displayDate, -1))}
                  className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <ChevronLeft className="h-4 w-4" />
                </button>
                <input
                  type="date"
                  aria-label="Fecha de props"
                  value={displayDate}
                  onChange={(e) => {
                    if (e.target.value) onDateChange(e.target.value);
                  }}
                  className="num h-full bg-transparent px-1 text-xs font-semibold text-[var(--text-primary)] focus:outline-none cursor-pointer"
                />
                <button
                  type="button"
                  aria-label="Día siguiente"
                  onClick={() => onDateChange(shiftIsoDate(displayDate, 1))}
                  className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-hover)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <ChevronRight className="h-4 w-4" />
                </button>
              </div>
            ) : null}

            {/* Stat filter chips (horizontally scrollable on mobile) */}
            <div className="ui-pill-group max-w-full overflow-x-auto no-scrollbar">
            <button
              type="button"
              onClick={() => setStatFilter("ALL")}
              className={cn(
                "h-7 shrink-0 rounded-md px-2.5 text-xs font-medium transition-colors sm:h-6 sm:text-[11px] cursor-pointer",
                statFilter === "ALL"
                  ? "bg-amber-500 text-slate-950 font-semibold"
                  : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              )}
            >
              Todas
            </button>
            {availableStats.map((st) => (
              <button
                key={st}
                type="button"
                onClick={() => setStatFilter(st)}
                className={cn(
                  "h-7 shrink-0 rounded-md px-2.5 text-xs font-medium transition-colors sm:h-6 sm:text-[11px] cursor-pointer",
                  statFilter === st
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                {statLabel(st)}
              </button>
            ))}
          </div>
          </div>

          {/* Primary Actions: clean grid on mobile, inline on desktop */}
          <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:items-center">
            <button
              type="button"
              disabled={allItems.length === 0}
              onClick={() => setParlayOpen(true)}
              title="Armar combinada recomendada por cuota objetivo y picks elegidos"
              className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg bg-amber-500 px-3 text-xs font-bold text-slate-950 hover:opacity-90 disabled:opacity-40 sm:h-8 cursor-pointer"
            >
              <Layers className="h-3.5 w-3.5" />
              <span>
                Combinada{lockedPickIds.length > 0 ? ` (${lockedPickIds.length})` : ""}
              </span>
            </button>

          </div>
        </div>

        {/* Row 2: Structured 2-column mobile grid for all filters & sorting */}
        <div className="grid grid-cols-2 gap-2 border-t border-[var(--border-hairline)] pt-2.5 sm:flex sm:flex-wrap sm:items-center">
          {/* Side filter */}
          <div className="ui-pill-group col-span-2 grid grid-cols-3 sm:inline-flex">
            {(
              [
                { id: "ALL", label: "Over + Under" },
                { id: "OVER", label: "OVER" },
                { id: "UNDER", label: "UNDER" },
              ] as const
            ).map((f) => (
              <button
                key={f.id}
                type="button"
                onClick={() => setSideFilter(f.id)}
                className={cn(
                  "h-7 rounded-md px-2.5 text-xs font-medium transition-colors sm:h-6 sm:text-[11px] cursor-pointer",
                  sideFilter === f.id
                    ? f.id === "OVER"
                      ? "bg-emerald-600 text-white font-semibold"
                      : f.id === "UNDER"
                      ? "bg-sky-600 text-white font-semibold"
                      : "bg-[var(--accent)] text-white font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                {f.label}
              </button>
            ))}
          </div>

          {/* Game filter */}
          {board && board.games.length > 0 ? (
            <select
              aria-label="Filtrar por partido"
              value={gameFilter}
              onChange={(e) => {
                setGameFilter(e.target.value);
                setTeamFilter("ALL");
              }}
              className="ui-select w-full sm:w-auto"
            >
              <option value="ALL">Partidos ({board.games.length})</option>
              {board.games.map((g) => (
                <option key={g.game_id} value={g.game_id}>
                  {g.away_abbr} @ {g.home_abbr}
                </option>
              ))}
            </select>
          ) : null}

          {/* Team filter */}
          {availableTeams.length > 0 ? (
            <select
              aria-label="Filtrar por equipo"
              value={teamFilter}
              onChange={(e) => setTeamFilter(e.target.value)}
              className="ui-select w-full sm:w-auto"
            >
              <option value="ALL">Todos los equipos</option>
              {availableTeams.map((abbr) => (
                <option key={abbr} value={abbr}>
                  {abbr}
                </option>
              ))}
            </select>
          ) : null}

          {/* Sort selector */}
          <select
            aria-label="Ordenar props"
            value={sortBy}
            onChange={(e) => setSortBy(e.target.value as "conviction" | "l10" | "edge")}
            className="ui-select col-span-2 w-full sm:col-span-1 sm:w-auto"
          >
            <option value="conviction">Orden: Mayor Convicción</option>
            <option value="l10">Orden: Mejor Hit Rate L10</option>
            <option value="edge">Orden: Mayor Edge ML</option>
          </select>

          {/* ML Agreement Toggle */}
          <button
            type="button"
            onClick={() => setOnlyMlAgrees((v) => !v)}
            title="Oculta contradicciones (ej. OVER por L10 con Edge ML negativo). Solo muestra props donde L10 y LightGBM coinciden."
            className={cn(
              "col-span-2 inline-flex h-9 items-center justify-center gap-1.5 rounded-lg border px-2.5 text-xs font-semibold transition-colors sm:col-span-1 sm:h-8 cursor-pointer",
              onlyMlAgrees
                ? "border-emerald-500/50 bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            )}
          >
            <CheckCircle2 className="h-3.5 w-3.5" />
            <span>Solo acuerdo ML</span>
          </button>
        </div>
      </div>

      {error ? (
        <div className="rounded-md border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-500">
          {error}
        </div>
      ) : null}

      {/* Loading / Empty State */}
      {loading && !board ? (
        <div className="flex items-center justify-center gap-2 py-16 text-xs text-[var(--text-muted)]">
          <Loader2 className="h-4 w-4 animate-spin text-amber-500" />
          Cargando tablero visual de props...
        </div>
      ) : allItems.length === 0 ? (
        <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-6 py-12 text-center">
          <p className="text-sm font-semibold text-[var(--text-primary)]">
            No hay líneas de mercado cacheadas para {board?.game_date ?? activeDate ?? "hoy"}.
          </p>
          <p className="mt-1 text-xs text-[var(--text-muted)]">
            Usá «Actualizar todo» para cargar las líneas de mercado.
          </p>
        </div>
      ) : (
        /* Main Outlier-Style Split Screen (Master-Detail on mobile, Side-by-Side on desktop) */
        <div className="grid grid-cols-1 gap-4 lg:grid-cols-[370px_1fr]">
          {/* LEFT: Compact Props Feed */}
          <div
            className={cn(
              "overflow-y-auto rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] divide-y divide-[var(--border-hairline)] lg:max-h-[76vh]",
              mobileDetailOpen ? "hidden lg:block" : "block"
            )}
          >
            {filteredItems.length === 0 ? (
              <div className="p-6 text-center text-xs text-[var(--text-muted)]">
                Ningún prop coincide con estos filtros.
              </div>
            ) : (
              <>
              {visibleItems.map((item) => {
                const isSelected = selected?.id === item.id;
                return (
                  <button
                    key={item.id}
                    ref={(el) => {
                      itemRefs.current[item.id] = el;
                    }}
                    type="button"
                    onClick={() => {
                      setSelectedId(item.id);
                      setMobileDetailOpen(true);
                      if (window.innerWidth < 1024) {
                        window.scrollTo({ top: 0, behavior: "smooth" });
                      }
                    }}
                    className={cn(
                      "flex w-full items-center justify-between gap-2 px-3 py-3 text-left transition-colors sm:py-2.5 cursor-pointer",
                      isSelected
                        ? "bg-amber-500/10 border-l-2 border-l-amber-500"
                        : "hover:bg-[var(--bg-subtle)]"
                    )}
                  >
                    <div className="flex items-center gap-2.5 min-w-0">
                      <PlayerAvatar playerId={item.player_id} name={item.player_name} size="md" />
                      <div className="min-w-0">
                        <div className="flex items-center gap-1.5">
                          <span className="truncate text-xs font-semibold text-[var(--text-primary)]">
                            {item.player_name}
                          </span>
                          {item.injury_status === "DTD" ? (
                            <span className="rounded bg-amber-500/15 px-1 py-px text-[9px] font-semibold text-amber-500">
                              DTD
                            </span>
                          ) : null}
                        </div>
                        <div className="mt-0.5 flex items-center gap-1.5 text-[11px]">
                          <span
                            className={cn(
                              "font-semibold",
                              item.recommended_side === "OVER"
                                ? "text-emerald-600 dark:text-emerald-400"
                                : "text-sky-600 dark:text-sky-400"
                            )}
                          >
                            {item.recommended_side === "OVER" ? "O" : "U"} {item.line.toFixed(1)}{" "}
                            {statLabel(item.stat)}
                          </span>
                          <span className="text-[var(--text-muted)]">·</span>
                          <span className="num text-[10px] text-[var(--text-muted)]">
                            {item.team_abbreviation} {item.is_home ? "vs" : "@"}{" "}
                            {item.opponent_abbreviation}
                          </span>
                        </div>
                      </div>
                    </div>

                    <div className="flex flex-col items-end gap-1 shrink-0">
                      <div className="flex items-center gap-1">
                        {item.ml_agrees ? (
                          <span
                            title={`LightGBM coincide: proyecta ${item.ml_projection.toFixed(1)} (${formatSigned(item.ml_edge, 1)})`}
                            className="inline-flex items-center gap-0.5 rounded bg-emerald-500/15 px-1 py-px text-[9px] font-semibold text-emerald-500"
                          >
                            <CheckCircle2 className="h-2.5 w-2.5" />
                            ML
                          </span>
                        ) : (
                          <span
                            title={`El modelo ML discrepa: proyecta ${item.ml_projection.toFixed(1)} (${formatSigned(item.ml_edge, 1)})`}
                            className="inline-flex items-center gap-0.5 rounded bg-rose-500/15 px-1 py-px text-[9px] font-semibold text-rose-500"
                          >
                            <AlertTriangle className="h-2.5 w-2.5" />
                            ML {item.ml_edge >= 0 ? "O" : "U"}
                          </span>
                        )}
                        <span
                          className={cn(
                            "num rounded border px-1.5 py-0.5 text-[11px] font-bold",
                            hitRateColor(item.l10.pct)
                          )}
                        >
                          {item.l10.hits}/{item.l10.total}
                        </span>
                      </div>
                      <span className="num text-[10px] text-[var(--text-muted)]">
                        Cuota {item.odds_decimal.toFixed(2)} · Proy {item.ml_projection.toFixed(1)}
                      </span>
                      <span
                        role="button"
                        tabIndex={0}
                        onClick={(e) => {
                          e.stopPropagation();
                          toggleLockPick(item.id);
                        }}
                        onKeyDown={(e) => {
                          if (e.key === "Enter" || e.key === " ") {
                            e.preventDefault();
                            e.stopPropagation();
                            toggleLockPick(item.id);
                          }
                        }}
                        className={cn(
                          "mt-0.5 inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[9px] font-semibold transition-colors",
                          lockedPickIds.includes(item.id)
                            ? "bg-amber-500 text-slate-950"
                            : "border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:border-amber-500"
                        )}
                      >
                        {lockedPickIds.includes(item.id) ? (
                          <>
                            <Check className="h-2.5 w-2.5" /> En boleto
                          </>
                        ) : (
                          <>
                            <Plus className="h-2.5 w-2.5" /> Boleto
                          </>
                        )}
                      </span>
                    </div>
                  </button>
                );
              })}
              {hasMoreItems ? (
                <div className="flex items-center justify-center gap-2 p-3 text-xs">
                  <button
                    type="button"
                    onClick={() => setVisiblePropsCount((c) => c + 50)}
                    className="inline-flex h-8 items-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 text-xs font-medium text-[var(--text-primary)] hover:border-amber-500 cursor-pointer"
                  >
                    Mostrar 50 más ({filteredItems.length - visibleItems.length} restantes)
                  </button>
                </div>
              ) : null}
              </>
            )}
          </div>

          {/* RIGHT: Visual Evidence Panel */}
          {selected ? (
            <PropDetailPanel
              selected={selected}
              allPlayerProps={selectedPlayerProps}
              allBoardItems={allItems}
              onSelectProp={(prop) => setSelectedId(prop.id)}
              lockedPickIds={lockedPickIds}
              onToggleLockPick={toggleLockPick}
              onOpenFullProfile={
                onOpenPlayer
                  ? () =>
                      onOpenPlayer({
                        playerId: selected.player_id,
                        playerName: selected.player_name,
                        preferredStat: selected.stat,
                        preferredPickId: selected.id,
                        initialTab: "profile",
                      })
                  : undefined
              }
              mobileBackLabel={`Volver (${filteredItems.length})`}
              onMobileBack={() => setMobileDetailOpen(false)}
              isOutsideLeftFilter={
                Boolean(selected && !filteredItems.some((i) => i.id === selected.id))
              }
              className={mobileDetailOpen ? "block" : "hidden lg:block"}
            />
          ) : null}
        </div>
      )}

      {parlayOpen ? (
        <ParlayBuilderModal
          gameDate={board?.game_date ?? activeDate}
          boardItems={allItems}
          lockedPickIds={lockedPickIds}
          onToggleLock={toggleLockPick}
          onClearLocks={clearAllLocks}
          onOpenPlayer={onOpenPlayer}
          onClose={() => setParlayOpen(false)}
        />
      ) : null}
    </div>
  );
}
