import { useEffect, useRef, useState } from "react";
import { Calendar, CheckCircle2, Layers, Loader2, Lock, Pencil, RefreshCw, ShieldCheck, Trash2, TrendingUp, X } from "lucide-react";
import {
  createIdempotencyKey,
  deleteTrackedParlay,
  fetchPropsPerformance,
  fetchStorageStatus,
  fetchTrackedParlays,
  fetchUsageStatus,
  gradeTrackedPicks,
  manualGradeParlayLeg,
  manualGradePick,
  snapshotDailyProps,
  type ManualGradePayload,
  type ParlayHistoryResponse,
  type PerformanceSummaryResponse,
  type PropsSnapshotResponse,
  type StorageStatusResponse,
  type UsageStatusResponse,
} from "@/lib/api";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { cn, formatParlayLegOddsSource, formatSigned } from "@/lib/utils";

const PERF_CACHE_KEY = "nba_perf_summary_v1";

function readCachedPerf(): {
  data: PerformanceSummaryResponse;
  parlays: ParlayHistoryResponse;
} | null {
  try {
    const raw = localStorage.getItem(PERF_CACHE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw);
    if (!parsed?.data?.overall || !parsed?.parlays?.overall) return null;
    return parsed;
  } catch {
    return null;
  }
}

function writeCachedPerf(data: PerformanceSummaryResponse, parlays: ParlayHistoryResponse): void {
  try {
    localStorage.setItem(PERF_CACHE_KEY, JSON.stringify({ data, parlays }));
  } catch {
    // ignore quota errors
  }
}

interface PerformanceViewProps {
  activeDate?: string;
  syncVersion?: number;
  canAccessPrivate: boolean;
  onRequestLogin: () => void;
  onLatestGameDateChange?: (latestGameDate: string | null) => void;
}

export function PerformanceView({
  activeDate,
  syncVersion = 0,
  canAccessPrivate,
  onRequestLogin,
  onLatestGameDateChange,
}: PerformanceViewProps) {
  const initialCached = canAccessPrivate ? readCachedPerf() : null;
  const [subTab, setSubTab] = useState<"singles" | "parlays">("singles");
  const [data, setData] = useState<PerformanceSummaryResponse | null>(initialCached?.data ?? null);
  const [parlayData, setParlayData] = useState<ParlayHistoryResponse | null>(
    initialCached?.parlays ?? null
  );
  const [loading, setLoading] = useState(canAccessPrivate && !initialCached);
  const [snapLoading, setSnapLoading] = useState(false);
  const [gradeLoading, setGradeLoading] = useState(false);
  const [banner, setBanner] = useState<string | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [statusFilter, setStatusFilter] = useState<"ALL" | "PENDING" | "GRADED">("ALL");
  const [sideFilter, setSideFilter] = useState<"ALL" | "OVER" | "UNDER">("ALL");
  const [statFilter, setStatFilter] = useState<string>("ALL");
  const [oddsSourceFilter, setOddsSourceFilter] = useState<string>("ALL");
  const [selectedDate, setSelectedDate] = useState<string>("ALL");
  const [visibleCount, setVisibleCount] = useState<number>(100);
  const [editingPickId, setEditingPickId] = useState<string | null>(null);
  const [editingParlayLegKey, setEditingParlayLegKey] = useState<string | null>(null);
  const [manualActualInput, setManualActualInput] = useState<string>("");
  const [manualSavingKey, setManualSavingKey] = useState<string | null>(null);
  const [storageStatus, setStorageStatus] = useState<StorageStatusResponse | null>(null);
  const [usageStatus, setUsageStatus] = useState<UsageStatusResponse | null>(null);
  const [usageOpen, setUsageOpen] = useState(false);
  const [usageLoading, setUsageLoading] = useState(false);
  const intentKeysRef = useRef<Map<string, string>>(new Map());
  const perfAbortRef = useRef<AbortController | null>(null);
  const perfSeqRef = useRef(0);
  const lastSyncVersionRef = useRef(syncVersion);

  function getOrCreateIntentKey(intentSig: string, prefix: string): string {
    const existing = intentKeysRef.current.get(intentSig);
    if (existing) return existing;
    const created = createIdempotencyKey(prefix);
    intentKeysRef.current.set(intentSig, created);
    return created;
  }

  async function loadUsageDiagnostics() {
    if (!canAccessPrivate || usageLoading) return;
    setUsageLoading(true);
    try {
      const u = await fetchUsageStatus();
      setUsageStatus(u);
    } catch {
      // Non-critical diagnostic panel
    } finally {
      setUsageLoading(false);
    }
  }

  async function loadPerformance(dateOverride?: string, silent = false) {
    if (!canAccessPrivate) return;
    perfAbortRef.current?.abort();
    const controller = new AbortController();
    perfAbortRef.current = controller;
    const seq = ++perfSeqRef.current;

    if (!silent) {
      setLoading(true);
      setError(null);
    }
    const effDate = dateOverride ?? selectedDate;
    try {
      const [res, parlays, st] = await Promise.all([
        fetchPropsPerformance(2000, effDate === "ALL" ? undefined : effDate, controller.signal),
        fetchTrackedParlays(200, controller.signal),
        fetchStorageStatus(controller.signal).catch(() => null),
      ]);
      if (seq !== perfSeqRef.current || controller.signal.aborted) return;
      setData(res);
      setParlayData(parlays);
      if (st) setStorageStatus(st);
      if (effDate === "ALL") {
        writeCachedPerf(res, parlays);
      }
    } catch (err) {
      if (seq !== perfSeqRef.current || controller.signal.aborted) return;
      if (!silent) {
        setError(err instanceof Error ? err.message : "Error cargando historial de Win Rate.");
      }
    } finally {
      if (seq === perfSeqRef.current && !silent) {
        setLoading(false);
      }
    }
  }

  async function handleDeleteParlay(parlayId: string) {
    const intentSig = `delete_parlay:${parlayId}`;
    const idemKey = getOrCreateIntentKey(intentSig, "parlay_del");
    try {
      await deleteTrackedParlay(parlayId, idemKey);
      intentKeysRef.current.delete(intentSig);
      await loadPerformance();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Error eliminando combinada.");
    }
  }

  function openPickEditor(pickId: string, currentActual: number | null) {
    if (editingPickId === pickId) {
      setEditingPickId(null);
      setManualActualInput("");
      return;
    }
    setEditingParlayLegKey(null);
    setEditingPickId(pickId);
    setManualActualInput(currentActual !== null ? String(currentActual) : "");
  }

  function openParlayLegEditor(parlayId: string, pickId: string, currentActual?: number | null) {
    const key = `${parlayId}::${pickId}`;
    if (editingParlayLegKey === key) {
      setEditingParlayLegKey(null);
      setManualActualInput("");
      return;
    }
    setEditingPickId(null);
    setEditingParlayLegKey(key);
    setManualActualInput(
      currentActual !== null && currentActual !== undefined ? String(currentActual) : ""
    );
  }

  async function handleManualGradePick(pickId: string, payload: ManualGradePayload) {
    if (manualSavingKey) return;
    setManualSavingKey(pickId);
    setError(null);
    const intentSig = `grade_pick:${pickId}:${payload.status ?? ""}:${payload.actual_value ?? ""}`;
    const idemKey = getOrCreateIntentKey(intentSig, "pick_grade");
    try {
      const updated = await manualGradePick(pickId, payload, idemKey);
      intentKeysRef.current.delete(intentSig);
      setEditingPickId(null);
      setManualActualInput("");
      const statusLabel =
        updated.status === "WIN"
          ? "GANADO"
          : updated.status === "LOSS"
          ? "PERDIDO"
          : updated.status === "PENDING"
          ? "PENDIENTE"
          : updated.status;
      const syncLabel =
        updated.persistence?.mode === "remote_confirmed"
          ? " · Persistencia remota confirmada"
          : updated.persistence?.mode === "local_only"
          ? " · Guardado local"
          : " · Pendiente de sincronización remota";
      setBanner(
        `Pick calificado manualmente (0 créditos): ${updated.player_name} ${updated.side} ${updated.line.toFixed(1)} ${updated.stat.toUpperCase()} → ${statusLabel}${
          updated.actual_value !== null ? ` (Real: ${updated.actual_value})` : ""
        }${syncLabel}.`
      );
      await loadPerformance(selectedDate, true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Error calificando pick manualmente.");
    } finally {
      setManualSavingKey(null);
    }
  }

  async function handleManualGradeParlayLeg(
    parlayId: string,
    pickId: string,
    payload: ManualGradePayload
  ) {
    const key = `${parlayId}::${pickId}`;
    if (manualSavingKey) return;
    setManualSavingKey(key);
    setError(null);
    const intentSig = `grade_leg:${parlayId}:${pickId}:${payload.status ?? ""}:${payload.actual_value ?? ""}`;
    const idemKey = getOrCreateIntentKey(intentSig, "leg_grade");
    try {
      const updated = await manualGradeParlayLeg(parlayId, pickId, payload, idemKey);
      intentKeysRef.current.delete(intentSig);
      setEditingParlayLegKey(null);
      setManualActualInput("");
      const syncLabel =
        updated.persistence?.mode === "remote_confirmed"
          ? " · Persistencia remota confirmada"
          : updated.persistence?.mode === "local_only"
          ? " · Guardado local"
          : " · Pendiente de sincronización remota";
      setBanner(
        `Pata calificada manualmente (0 créditos) · Combinada "${updated.label}": ${updated.status}${syncLabel}.`
      );
      await loadPerformance(selectedDate, true);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Error calificando pata manualmente.");
    } finally {
      setManualSavingKey(null);
    }
  }

  useEffect(() => {
    if (!canAccessPrivate) {
      perfAbortRef.current?.abort();
      perfSeqRef.current += 1;
      intentKeysRef.current.clear();
      setData(null);
      setParlayData(null);
      setStorageStatus(null);
      setUsageStatus(null);
      setUsageOpen(false);
      setLoading(false);
      setBanner(null);
      setError(null);
      return;
    }
    setVisibleCount(100);
    lastSyncVersionRef.current = syncVersion;
    const hasWarm = Boolean(data && selectedDate === "ALL");
    void loadPerformance(selectedDate, hasWarm);
    return () => {
      perfAbortRef.current?.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedDate, canAccessPrivate]);

  useEffect(() => {
    if (syncVersion !== lastSyncVersionRef.current) {
      lastSyncVersionRef.current = syncVersion;
      if (syncVersion > 0 && canAccessPrivate) {
        void loadPerformance(selectedDate, true);
      }
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [syncVersion, canAccessPrivate]);

  useEffect(() => {
    setVisibleCount(100);
  }, [statusFilter, sideFilter, statFilter]);

  async function handleSnapshot(forceRefresh = false) {
    if (snapLoading) return;
    setSnapLoading(true);
    setError(null);
    setBanner(null);
    try {
      const res: PropsSnapshotResponse = await snapshotDailyProps(
        activeDate || undefined,
        forceRefresh
      );
      setBanner(
        `Fecha ${res.game_date}: ${res.lines_available} líneas ${
          res.lines_from_cache ? "(caché local, 0 créditos)" : "descargadas"
        } · ${res.picks_registered} picks con Edge registrados automáticamente.`
      );
      await loadPerformance();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Error capturando líneas de The Odds API.");
    } finally {
      setSnapLoading(false);
    }
  }

  async function handleGrade(forceRegrade = false) {
    if (gradeLoading) return;
    setGradeLoading(true);
    setError(null);
    setBanner(null);
    try {
      const res = await gradeTrackedPicks(
        forceRegrade,
        selectedDate === "ALL" ? undefined : selectedDate
      );
      if (res.latest_game_date) {
        onLatestGameDateChange?.(res.latest_game_date);
      }
      const syncTxt =
        res.synced_logs && res.synced_logs > 0
          ? ` (${res.synced_logs} boxscores sincronizados al ${res.latest_game_date ?? "hoy"})`
          : "";
      const resetTxt =
        res.reset_to_pending && res.reset_to_pending > 0
          ? ` · ${res.reset_to_pending} devueltos a PENDIENTE (partido aún sin boxscore)`
          : "";
      const skippedManualTxt =
        res.skipped_manual && res.skipped_manual > 0
          ? ` · ${res.skipped_manual} manuales preservados`
          : "";
      const skippedUnknownTxt =
        res.skipped_unknown && res.skipped_unknown > 0
          ? ` · ${res.skipped_unknown} históricos UNKNOWN preservados`
          : "";
      const syncErrTxt = res.sync_error ? ` · Aviso sync NBA: ${res.sync_error}` : "";
      setBanner(
        `${forceRegrade ? "Re-verificación" : "Calificación"} completada${syncTxt}: ${res.graded} picks verificados (${res.wins}G - ${res.losses}P - ${res.pushes}E - ${res.voids} anulados)${resetTxt}${skippedManualTxt}${skippedUnknownTxt}${syncErrTxt}.`
      );
      await loadPerformance();
    } catch (err) {
      setError(err instanceof Error ? err.message : "Error calificando picks.");
    } finally {
      setGradeLoading(false);
    }
  }

  const oddsBuckets = data?.by_odds_source ?? [];
  const activeOddsBucket =
    oddsSourceFilter !== "ALL"
      ? oddsBuckets.find((b) => b.label === oddsSourceFilter) ?? null
      : null;
  const overall = activeOddsBucket ?? data?.overall;
  const oddsTransparency = data?.odds_transparency;
  const showsMixedOddsWarning =
    oddsSourceFilter === "ALL" &&
    Boolean(oddsTransparency?.includes_estimated_odds || oddsTransparency?.includes_unknown_odds);
  const allPicks = data?.picks ?? [];
  const overCount = allPicks.filter((p) => p.side === "OVER").length;
  const underCount = allPicks.filter((p) => p.side === "UNDER").length;
  const STAT_ORDER = ["pts", "reb", "ast", "ra", "pr", "pa", "pra", "fg3m", "blk", "tov", "stl"];
  const availableStats = Array.from(new Set(allPicks.map((p) => p.stat))).sort((a, b) => {
    const ia = STAT_ORDER.indexOf(a);
    const ib = STAT_ORDER.indexOf(b);
    return (ia === -1 ? 99 : ia) - (ib === -1 ? 99 : ib);
  });

  const filteredPicks = allPicks
    .filter((p) => {
      if (statusFilter === "PENDING" && p.status !== "PENDING") return false;
      if (statusFilter === "GRADED" && p.status === "PENDING") return false;
      if (sideFilter !== "ALL" && p.side !== sideFilter) return false;
      if (statFilter !== "ALL" && p.stat !== statFilter) return false;
      if (oddsSourceFilter !== "ALL" && (p.odds_source || "UNKNOWN") !== oddsSourceFilter) return false;
      return true;
    })
    .sort((a, b) => b.game_date.localeCompare(a.game_date) || Math.abs(b.edge) - Math.abs(a.edge));

  const visiblePicks = filteredPicks.slice(0, visibleCount);
  const hasMorePicks = filteredPicks.length > visiblePicks.length;

  if (!canAccessPrivate) {
    return (
      <div className="ui-card flex flex-col items-center justify-center gap-3 p-8 text-center">
        <div className="flex h-11 w-11 items-center justify-center rounded-full border border-amber-500/35 bg-amber-500/10 text-amber-400">
          <Lock className="h-5 w-5" />
        </div>
        <div className="space-y-1">
          <h2 className="text-sm font-bold text-[var(--text-primary)]">
            Historial privado de Paper Trading
          </h2>
          <p className="max-w-sm text-xs text-[var(--text-muted)]">
            Iniciá sesión para ver tu Win Rate, ROI, picks registrados y combinadas guardadas.
          </p>
        </div>
        <button
          type="button"
          onClick={onRequestLogin}
          className="inline-flex h-9 items-center gap-1.5 rounded-lg bg-amber-500 px-4 text-xs font-semibold text-slate-950 hover:opacity-90 cursor-pointer"
        >
          <Lock className="h-3.5 w-3.5" />
          Iniciar sesión
        </button>
      </div>
    );
  }

  return (
    <div className="space-y-4">
      {/* Action Header */}
      <div className="ui-card space-y-3 p-3.5 sm:flex sm:flex-wrap sm:items-center sm:justify-between sm:space-y-0 sm:gap-3">
        <div className="space-y-0.5">
          <div className="flex flex-wrap items-center gap-2">
            <h2 className="text-sm font-bold text-[var(--text-primary)]">
              Paper Trading · Win Rate & ROI
            </h2>
            {data?.requests_remaining !== null && data?.requests_remaining !== undefined ? (
              <span className="num rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--text-muted)]">
                Créditos: <strong className="text-[var(--text-primary)]">{data.requests_remaining}</strong>
              </span>
            ) : null}
            {storageStatus && storageStatus.remote_enabled ? (
              <span
                title={storageStatus.last_error || `Estado de persistencia: ${storageStatus.state}`}
                className={cn(
                  "rounded-md border px-2 py-0.5 text-[11px] font-medium",
                  storageStatus.state === "CONFLICT" || storageStatus.state === "RECOVERY_REQUIRED"
                    ? "border-rose-500/40 bg-rose-500/10 text-rose-400"
                    : storageStatus.state === "ERROR" || storageStatus.has_pending_changes
                    ? "border-amber-500/40 bg-amber-500/10 text-amber-400"
                    : "border-emerald-500/35 bg-emerald-500/10 text-emerald-400"
                )}
              >
                {storageStatus.state === "CONFLICT"
                  ? "Conflicto remoto"
                  : storageStatus.state === "RECOVERY_REQUIRED"
                  ? "Recuperación requerida"
                  : storageStatus.state === "ERROR"
                  ? "Error de sync"
                  : storageStatus.has_pending_changes
                  ? "Sync pendiente"
                  : "Nube sincronizada"}
              </span>
            ) : null}
            <button
              type="button"
              onClick={() => {
                const next = !usageOpen;
                setUsageOpen(next);
                if (next && !usageStatus) {
                  void loadUsageDiagnostics();
                }
              }}
              className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] font-medium text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              {usageOpen ? "Ocultar diagnóstico" : "Diagnóstico API"}
            </button>
          </div>
          <p className="text-xs text-[var(--text-muted)]">
            Registra picks con Edge y los califica contra los boxscores oficiales de la NBA.
          </p>
        </div>

        <div className="grid grid-cols-2 gap-2 sm:flex sm:flex-wrap sm:items-center">
          <button
            type="button"
            disabled={snapLoading}
            onClick={() => void handleSnapshot(false)}
            className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg bg-[var(--accent)] px-3 text-xs font-semibold text-white hover:opacity-90 disabled:opacity-50 sm:h-8 cursor-pointer"
          >
            {snapLoading ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <TrendingUp className="h-3.5 w-3.5" />
            )}
            <span>Capturar{activeDate ? ` (${activeDate.slice(5)})` : ""}</span>
          </button>

          <button
            type="button"
            disabled={gradeLoading}
            onClick={() => void handleGrade(false)}
            className="inline-flex h-9 items-center justify-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 text-xs font-semibold text-[var(--text-primary)] hover:border-emerald-500 disabled:opacity-50 sm:h-8 cursor-pointer"
          >
            {gradeLoading ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <CheckCircle2 className="h-3.5 w-3.5 text-emerald-500" />
            )}
            <span>Calificar</span>
          </button>

          <div className="col-span-2 flex items-center gap-2 sm:col-span-1">
            <button
              type="button"
              disabled={gradeLoading}
              onClick={() => void handleGrade(true)}
              title="Sincroniza boxscores y vuelve a verificar TODOS los picks contra DuckDB"
              className="inline-flex h-9 flex-1 items-center justify-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 text-xs font-medium text-[var(--text-primary)] hover:border-amber-500 disabled:opacity-50 sm:h-8 sm:flex-none cursor-pointer"
            >
              <ShieldCheck className="h-3.5 w-3.5 text-amber-500" />
              <span>Re-verificar{selectedDate !== "ALL" ? ` (${selectedDate.slice(5)})` : ""}</span>
            </button>

            <button
              type="button"
              onClick={() => void loadPerformance()}
              aria-label="Recargar"
              className="inline-flex h-9 w-9 shrink-0 items-center justify-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)] sm:h-8 sm:w-8 cursor-pointer"
            >
              <RefreshCw className={cn("h-3.5 w-3.5", loading && "animate-spin")} />
            </button>
          </div>
        </div>
      </div>

      {/* Discreet on-demand API Usage & Cache Diagnostics (0 polling, real values only) */}
      {usageOpen ? (
        <div className="ui-card space-y-2.5 p-3 text-xs">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex items-center gap-2">
              <span className="font-semibold text-[var(--text-primary)]">
                Consumo y frescura de APIs
              </span>
              <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] text-[var(--text-muted)]">
                En memoria del proceso
              </span>
            </div>
            <button
              type="button"
              disabled={usageLoading}
              onClick={() => void loadUsageDiagnostics()}
              className="inline-flex items-center gap-1 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer disabled:opacity-50"
            >
              <RefreshCw className={cn("h-3 w-3", usageLoading && "animate-spin")} />
              <span>Actualizar</span>
            </button>
          </div>

          {usageStatus ? (
            <div className="grid gap-2 sm:grid-cols-3">
              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5 space-y-1">
                <div className="text-[11px] font-semibold text-[var(--text-primary)]">
                  The Odds API (Presupuesto)
                </div>
                <div className="text-[11px] text-[var(--text-secondary)]">
                  Estado:{" "}
                  <strong className="uppercase">
                    {usageStatus.odds_budget?.status ?? "unknown"}
                  </strong>
                </div>
                <div className="text-[11px] text-[var(--text-muted)] num">
                  Restantes:{" "}
                  {usageStatus.odds_budget?.requests_remaining !== null &&
                  usageStatus.odds_budget?.requests_remaining !== undefined
                    ? usageStatus.odds_budget.requests_remaining
                    : "sin datos"}
                  {" · "}Umbral: {usageStatus.odds_budget?.min_remaining_threshold ?? 25}
                </div>
                {usageStatus.odds_budget?.rejected_count ? (
                  <div className="text-[11px] text-amber-400">
                    Bloqueadas por presupuesto: {usageStatus.odds_budget.rejected_count}
                  </div>
                ) : null}
              </div>

              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5 space-y-1">
                <div className="text-[11px] font-semibold text-[var(--text-primary)]">
                  Cachés y proveedores
                </div>
                {Object.keys(usageStatus.providers).length > 0 ? (
                  <div className="space-y-0.5 text-[11px] text-[var(--text-muted)] num">
                    {Object.entries(usageStatus.providers).map(([name, st]) => (
                      <div key={name} className="flex justify-between gap-2">
                        <span className="truncate">{name}</span>
                        <span>
                          req {st.requests} · hit {st.cache_hits} · dedup {st.deduplicated}
                          {st.stale_served > 0 ? ` · stale ${st.stale_served}` : ""}
                        </span>
                      </div>
                    ))}
                  </div>
                ) : (
                  <div className="text-[11px] text-[var(--text-muted)]">Sin tráfico registrado aún.</div>
                )}
              </div>

              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5 space-y-1">
                <div className="text-[11px] font-semibold text-[var(--text-primary)]">
                  Copiloto IA (Vertex AI)
                </div>
                <div className="text-[11px] text-[var(--text-muted)] num">
                  Llamadas: {usageStatus.llm.calls} · Tools: {usageStatus.llm.tool_calls} · Fallbacks:{" "}
                  {usageStatus.llm.fallbacks}
                </div>
                <div className="text-[11px] text-[var(--text-muted)] num">
                  Tokens:{" "}
                  {usageStatus.llm.total_tokens !== null
                    ? `${usageStatus.llm.total_tokens} (in ${usageStatus.llm.input_tokens ?? 0} / out ${usageStatus.llm.output_tokens ?? 0})`
                    : "no reportados aún"}
                </div>
              </div>
            </div>
          ) : (
            <div className="text-[11px] text-[var(--text-muted)]">
              {usageLoading ? "Cargando diagnóstico..." : "No se pudo cargar el diagnóstico."}
            </div>
          )}
        </div>
      ) : null}

      {banner ? (
        <div className="rounded-md border border-emerald-500/30 bg-emerald-500/10 px-3.5 py-2 text-xs text-emerald-600 dark:text-emerald-400">
          {banner}
        </div>
      ) : null}

      {error ? (
        <div className="rounded-md border border-rose-500/30 bg-rose-500/10 px-3.5 py-2 text-xs text-rose-600 dark:text-rose-400">
          {error}
        </div>
      ) : null}

      {/* Sub-tab Switcher: Picks Individuales vs Combinadas + Date Filter */}
      <div className="flex flex-col gap-2 sm:flex-row sm:flex-wrap sm:items-center sm:justify-between">
        <div className="ui-pill-group grid grid-cols-2 sm:inline-flex">
          <button
            type="button"
            onClick={() => setSubTab("singles")}
            className={cn(
              "h-8 rounded-md px-3 text-xs font-medium transition-colors sm:h-7 cursor-pointer",
              subTab === "singles"
                ? "bg-amber-500 text-slate-950 font-semibold"
                : "text-[var(--text-secondary)]"
            )}
          >
            Picks ({overall?.total ?? 0})
          </button>
          <button
            type="button"
            onClick={() => setSubTab("parlays")}
            className={cn(
              "inline-flex h-8 items-center justify-center gap-1.5 rounded-md px-3 text-xs font-medium transition-colors sm:h-7 cursor-pointer",
              subTab === "parlays"
                ? "bg-amber-500 text-slate-950 font-semibold"
                : "text-[var(--text-secondary)]"
            )}
          >
            <Layers className="h-3.5 w-3.5" />
            Combinadas ({parlayData?.overall.total ?? 0})
          </button>
        </div>

        {subTab === "singles" && data?.by_date && data.by_date.length > 0 ? (
          <div className="flex items-center gap-2">
            <Calendar className="h-4 w-4 shrink-0 text-[var(--text-muted)]" />
            <select
              aria-label="Filtrar historial por fecha"
              value={selectedDate}
              onChange={(e) => setSelectedDate(e.target.value)}
              className="ui-select flex-1 sm:w-auto"
            >
              <option value="ALL">
                Todas las fechas (Total acumulado)
              </option>
              {data.by_date.map((d) => (
                <option key={d.label} value={d.label}>
                  {d.label} ({d.total} picks · {d.wins}-{d.losses}
                  {d.pending > 0 ? ` · ${d.pending} pend.` : ""})
                </option>
              ))}
            </select>
            {selectedDate !== "ALL" ? (
              <button
                type="button"
                onClick={() => setSelectedDate("ALL")}
                className="h-9 shrink-0 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 text-xs font-medium text-amber-500 hover:border-amber-500 sm:h-8 cursor-pointer"
              >
                Ver total
              </button>
            ) : null}
          </div>
        ) : null}
      </div>

      {subTab === "parlays" ? (
        <div className="space-y-4">
          {parlayData ? (
            <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-5">
              <div className="col-span-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5 sm:col-span-1">
                <div className="text-[11px] text-[var(--text-muted)]">Win Rate Combinadas</div>
                <div className="num mt-0.5 text-xl font-bold text-[var(--text-primary)]">
                  {parlayData.overall.win_rate_pct !== null
                    ? `${parlayData.overall.win_rate_pct.toFixed(1)}%`
                    : "—"}
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  Cuota prom.{" "}
                  {parlayData.overall.avg_odds !== null
                    ? `x${parlayData.overall.avg_odds.toFixed(2)}`
                    : "—"}
                </div>
              </div>
              <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
                <div className="text-[11px] text-[var(--text-muted)]">ROI Combinadas</div>
                <div
                  className={cn(
                    "num mt-0.5 text-xl font-bold",
                    parlayData.overall.roi_pct === null
                      ? "text-[var(--text-primary)]"
                      : parlayData.overall.roi_pct >= 0
                      ? "text-emerald-600 dark:text-emerald-400"
                      : "text-rose-600 dark:text-rose-400"
                  )}
                >
                  {parlayData.overall.roi_pct !== null
                    ? `${formatSigned(parlayData.overall.roi_pct, 1)}%`
                    : "—"}
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  {parlayData.odds_transparency?.includes_estimated_odds ||
                  parlayData.odds_transparency?.includes_unknown_odds
                    ? "Incluye cuotas est./históricas"
                    : "Sobre cuota teórica efectiva"}
                </div>
              </div>
              <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
                <div className="text-[11px] text-[var(--text-muted)]">Unidades Netas</div>
                <div
                  className={cn(
                    "num mt-0.5 text-xl font-bold",
                    parlayData.overall.net_units >= 0
                      ? "text-emerald-600 dark:text-emerald-400"
                      : "text-rose-600 dark:text-rose-400"
                  )}
                >
                  {formatSigned(parlayData.overall.net_units, 2)}u
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">Sobre stake registrado</div>
              </div>
              <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
                <div className="text-[11px] text-[var(--text-muted)]">Record (G - P)</div>
                <div className="num mt-0.5 text-xl font-bold text-[var(--text-primary)]">
                  {parlayData.overall.wins}-{parlayData.overall.losses}
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  {parlayData.overall.voids} anuladas
                </div>
              </div>
              <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
                <div className="text-[11px] text-[var(--text-muted)]">Pendientes</div>
                <div className="num mt-0.5 text-xl font-bold text-amber-500">
                  {parlayData.overall.pending}
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  {parlayData.overall.total} boletos guardados
                </div>
              </div>
            </div>
          ) : null}

          {!parlayData || parlayData.parlays.length === 0 ? (
            <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-10 text-center text-xs text-[var(--text-muted)]">
              Todavía no guardaste ninguna combinada. Andá a la pestaña{" "}
              <strong className="text-[var(--text-primary)]">Props → Combinada</strong> para armar y
              guardar tu primer boleto.
            </div>
          ) : (
            <div className="space-y-3">
              {parlayData.parlays.map((parlay) => (
                <div
                  key={parlay.parlay_id}
                  className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5 space-y-2.5"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] pb-2">
                    <div>
                      <div className="flex flex-wrap items-center gap-2">
                        <span className="text-xs font-bold text-[var(--text-primary)]">
                          {parlay.label}
                        </span>
                        <span className="num text-[11px] text-[var(--text-muted)]">
                          {parlay.game_date}
                        </span>
                        <span
                          className={cn(
                            "rounded px-1.5 py-0.5 text-[10px] font-semibold",
                            parlay.status === "WIN"
                              ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                              : parlay.status === "LOSS"
                              ? "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                              : parlay.status === "PENDING"
                              ? "bg-amber-500/15 text-amber-600 dark:text-amber-400"
                              : "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                          )}
                        >
                          {parlay.status === "WIN"
                            ? "GANADA"
                            : parlay.status === "LOSS"
                            ? "PERDIDA"
                            : parlay.status === "PENDING"
                            ? "PENDIENTE"
                            : "ANULADA"}
                        </span>
                      </div>
                    </div>

                    <div className="flex items-center gap-2.5 num text-xs">
                      <span className="font-bold text-amber-500">
                        Cuota teórica simulada x{parlay.effective_odds.toFixed(2)}
                      </span>
                      <span className="text-[11px] text-[var(--text-muted)]">
                        {parlay.legs_won}/{parlay.legs_total} patas ✓
                      </span>
                      {parlay.profit_units !== null ? (
                        <span
                          className={cn(
                            "font-bold",
                            parlay.profit_units >= 0
                              ? "text-emerald-600 dark:text-emerald-400"
                              : "text-rose-500"
                          )}
                        >
                          {formatSigned(parlay.profit_units, 2)}u
                        </span>
                      ) : null}
                      <button
                        type="button"
                        onClick={() => void handleDeleteParlay(parlay.parlay_id)}
                        aria-label="Eliminar combinada"
                        className="text-[var(--text-muted)] hover:text-rose-500 cursor-pointer"
                      >
                        <Trash2 className="h-3.5 w-3.5" />
                      </button>
                    </div>
                  </div>

                  <div className="divide-y divide-[var(--border-hairline)]">
                    {parlay.legs.map((lg) => {
                      const legKey = `${parlay.parlay_id}::${lg.pick_id}`;
                      const isEditingLeg = editingParlayLegKey === legKey;
                      const isSavingLeg = manualSavingKey === legKey;
                      return (
                      <div key={lg.pick_id} className="py-1.5 text-xs">
                        <div className="flex items-center justify-between gap-2">
                          <div className="flex items-center gap-2 min-w-0">
                            <PlayerAvatar playerId={lg.player_id} name={lg.player_name} size="sm" />
                            <div className="min-w-0">
                              <span className="font-medium text-[var(--text-primary)]">
                                {lg.player_name}
                              </span>{" "}
                              <span className="num text-[10px] text-[var(--text-muted)]">
                                ({lg.team_abbreviation} vs {lg.opponent_abbreviation})
                              </span>
                              <div className="num text-[11px]">
                                <span
                                  className={cn(
                                    "font-semibold",
                                    lg.side === "OVER"
                                      ? "text-emerald-600 dark:text-emerald-400"
                                      : "text-sky-600 dark:text-sky-400"
                                  )}
                                >
                                  {lg.side} {lg.line.toFixed(1)}{" "}
                                  {lg.stat === "fg3m" ? "3PM" : lg.stat.toUpperCase()}
                                </span>{" "}
                                <span className="text-[var(--text-muted)]">
                                  @{lg.odds_decimal.toFixed(2)} ({formatParlayLegOddsSource(lg.odds_source)})
                                </span>
                              </div>
                            </div>
                          </div>

                          <div className="flex items-center gap-2 num text-[11px] shrink-0">
                            {lg.actual_value !== null && lg.actual_value !== undefined ? (
                              <span className="font-semibold text-[var(--text-primary)]">
                                Real: {lg.actual_value.toFixed(0)}
                              </span>
                            ) : null}
                            <button
                              type="button"
                              onClick={() =>
                                openParlayLegEditor(parlay.parlay_id, lg.pick_id, lg.actual_value)
                              }
                              title="Calificar pata manualmente (0 créditos)"
                              className={cn(
                                "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold cursor-pointer hover:opacity-80",
                                lg.status === "WIN"
                                  ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                                  : lg.status === "LOSS"
                                  ? "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                                  : lg.status === "VOID" || lg.status === "PUSH"
                                  ? "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                                  : "bg-amber-500/15 text-amber-600 dark:text-amber-400"
                              )}
                            >
                              <span>
                                {lg.status === "WIN"
                                  ? "✓"
                                  : lg.status === "LOSS"
                                  ? "✕"
                                  : lg.status === "PUSH"
                                  ? "PUSH"
                                  : lg.status === "VOID"
                                  ? "VOID"
                                  : "PEND"}
                              </span>
                              <Pencil className="h-2.5 w-2.5 opacity-70" />
                            </button>
                          </div>
                        </div>

                        {isEditingLeg ? (
                          <div className="mt-2 flex flex-wrap items-center justify-end gap-1.5 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 py-1.5">
                            <form
                              onSubmit={(e) => {
                                e.preventDefault();
                                const parsed = Number(manualActualInput.replace(",", "."));
                                if (!Number.isFinite(parsed) || parsed < 0) {
                                  setError("Ingresá un valor numérico válido (ej. 24).");
                                  return;
                                }
                                void handleManualGradeParlayLeg(parlay.parlay_id, lg.pick_id, {
                                  actual_value: parsed,
                                });
                              }}
                              className="flex items-center gap-1"
                            >
                              <input
                                type="number"
                                step="any"
                                min="0"
                                value={manualActualInput}
                                onChange={(e) => setManualActualInput(e.target.value)}
                                placeholder="Real"
                                aria-label="Valor real de la pata"
                                className="num h-6 w-16 rounded border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-1.5 text-[11px] text-[var(--text-primary)]"
                              />
                              <button
                                type="submit"
                                disabled={isSavingLeg}
                                className="h-6 rounded bg-[var(--accent)] px-2 text-[10px] font-semibold text-white hover:opacity-90 disabled:opacity-50 cursor-pointer"
                              >
                                OK
                              </button>
                            </form>
                            <span className="text-[10px] text-[var(--text-muted)]">o</span>
                            {(
                              [
                                { st: "WIN", label: "✓", cls: "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/25" },
                                { st: "LOSS", label: "✕", cls: "bg-rose-500/15 text-rose-600 dark:text-rose-400 hover:bg-rose-500/25" },
                                { st: "VOID", label: "VOID", cls: "bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:bg-[var(--border-hairline)]" },
                                { st: "PENDING", label: "PEND", cls: "bg-amber-500/15 text-amber-600 dark:text-amber-400 hover:bg-amber-500/25" },
                              ] as const
                            ).map((opt) => (
                              <button
                                key={opt.st}
                                type="button"
                                disabled={isSavingLeg}
                                onClick={() =>
                                  void handleManualGradeParlayLeg(parlay.parlay_id, lg.pick_id, {
                                    status: opt.st,
                                  })
                                }
                                className={cn(
                                  "h-6 rounded px-2 text-[10px] font-semibold disabled:opacity-50 cursor-pointer",
                                  opt.cls
                                )}
                              >
                                {opt.label}
                              </button>
                            ))}
                            <button
                              type="button"
                              onClick={() => {
                                setEditingParlayLegKey(null);
                                setManualActualInput("");
                              }}
                              aria-label="Cerrar editor"
                              className="inline-flex h-6 w-6 items-center justify-center rounded text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                            >
                              <X className="h-3 w-3" />
                            </button>
                          </div>
                        ) : null}
                      </div>
                      );
                    })}
                  </div>
                </div>
              ))}
            </div>
          )}
        </div>
      ) : (
      <>
      {/* Odds Source Filter (reusing by_odds_source for ROI transparency) */}
      {oddsBuckets.length > 1 ? (
        <div className="flex flex-wrap items-center gap-1.5 text-[11px]">
          <span className="text-[var(--text-muted)]">Procedencia de cuota:</span>
          {[
            { key: "ALL", label: "Todas" },
            ...oddsBuckets.map((b) => ({
              key: b.label ?? "UNKNOWN",
              label:
                b.label === "BOOKMAKER"
                  ? `Bookmaker (${b.total})`
                  : b.label === "ESTIMATED_FALLBACK"
                  ? `Estimada (${b.total})`
                  : b.label === "UNKNOWN"
                  ? `Histórica/Desc. (${b.total})`
                  : `${b.label} (${b.total})`,
            })),
          ].map((opt) => (
            <button
              key={opt.key}
              type="button"
              onClick={() => {
                setOddsSourceFilter(opt.key);
                setVisibleCount(100);
              }}
              className={cn(
                "rounded border px-2 py-0.5 text-[10px] font-medium cursor-pointer transition-colors",
                oddsSourceFilter === opt.key
                  ? "border-amber-500/50 bg-amber-500/15 text-amber-600 dark:text-amber-400"
                  : "border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              )}
            >
              {opt.label}
            </button>
          ))}
        </div>
      ) : null}

      {/* Top KPI Cards */}
      {overall ? (
        <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-5">
          <div className="col-span-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5 sm:col-span-1">
            <div className="text-[11px] text-[var(--text-muted)]">Win Rate</div>
            <div className="num mt-0.5 text-xl font-bold text-[var(--text-primary)]">
              {overall.win_rate_pct !== null ? `${overall.win_rate_pct.toFixed(1)}%` : "—"}
            </div>
            <div className="text-[10px] text-[var(--text-muted)]">Meta rentable &gt; 53%</div>
          </div>

          <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
            <div className="text-[11px] text-[var(--text-muted)]">ROI Simulado</div>
            <div
              className={cn(
                "num mt-0.5 text-xl font-bold",
                overall.roi_pct === null
                  ? "text-[var(--text-primary)]"
                  : overall.roi_pct >= 0
                  ? "text-emerald-600 dark:text-emerald-400"
                  : "text-rose-600 dark:text-rose-400"
              )}
            >
              {overall.roi_pct !== null ? `${formatSigned(overall.roi_pct, 1)}%` : "—"}
            </div>
            <div className="text-[10px] text-[var(--text-muted)]">
              {overall.yield_pct !== undefined &&
              overall.yield_pct !== null &&
              overall.pushes > 0
                ? `ROI G/P · Yield ${formatSigned(overall.yield_pct, 1)}%`
                : "Sobre stake G/P"}
              {showsMixedOddsWarning ? " · Incl. cuotas est./desc." : ""}
            </div>
          </div>

          <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
            <div className="text-[11px] text-[var(--text-muted)]">Unidades Netas</div>
            <div
              className={cn(
                "num mt-0.5 text-xl font-bold",
                overall.net_units >= 0
                  ? "text-emerald-600 dark:text-emerald-400"
                  : "text-rose-600 dark:text-rose-400"
              )}
            >
              {formatSigned(overall.net_units, 2)}u
            </div>
            <div className="text-[10px] text-[var(--text-muted)]">1 unidad plana por pick</div>
          </div>

          <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
            <div className="text-[11px] text-[var(--text-muted)]">Record (G - P - E)</div>
            <div className="num mt-0.5 text-xl font-bold text-[var(--text-primary)]">
              {overall.wins}-{overall.losses}-{overall.pushes}
            </div>
            <div className="text-[10px] text-[var(--text-muted)]">{overall.voids} anulados (DNP)</div>
          </div>

          <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3.5 py-2.5">
            <div className="text-[11px] text-[var(--text-muted)]">Pendientes</div>
            <div className="num mt-0.5 text-xl font-bold text-amber-500">{overall.pending}</div>
            <div className="text-[10px] text-[var(--text-muted)]">{overall.total} picks totales</div>
          </div>
        </div>
      ) : null}

      {/* Breakdowns: By Stat & By Edge */}
      {data && (data.by_stat.length > 0 || data.by_edge_bucket.length > 0) ? (
        <div className="grid grid-cols-1 gap-4 md:grid-cols-2">
          <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5">
            <h3 className="mb-2 text-xs font-semibold text-[var(--text-secondary)]">
              Rendimiento por estadística
            </h3>
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="border-b border-[var(--border-hairline)] text-[10px] text-[var(--text-muted)]">
                  <th className="py-1.5 text-left">Stat</th>
                  <th className="py-1.5 text-right">Record</th>
                  <th className="py-1.5 text-right">Pend.</th>
                  <th className="py-1.5 text-right">Win Rate</th>
                  <th className="py-1.5 text-right">ROI</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)] num">
                {data.by_stat.map((b) => (
                  <tr key={b.label}>
                    <td className="py-1.5 font-sans font-semibold">{b.label}</td>
                    <td className="py-1.5 text-right">
                      {b.wins}-{b.losses}
                    </td>
                    <td className="py-1.5 text-right text-[var(--text-muted)]">{b.pending}</td>
                    <td className="py-1.5 text-right font-semibold">
                      {b.win_rate_pct !== null ? `${b.win_rate_pct.toFixed(1)}%` : "—"}
                    </td>
                    <td
                      className={cn(
                        "py-1.5 text-right font-semibold",
                        b.roi_pct === null
                          ? "text-[var(--text-muted)]"
                          : b.roi_pct >= 0
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-rose-600 dark:text-rose-400"
                      )}
                    >
                      {b.roi_pct !== null ? `${formatSigned(b.roi_pct, 1)}%` : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>

          <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5">
            <h3 className="mb-2 text-xs font-semibold text-[var(--text-secondary)]">
              Rendimiento por tamaño de Edge
            </h3>
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="border-b border-[var(--border-hairline)] text-[10px] text-[var(--text-muted)]">
                  <th className="py-1.5 text-left">Rango</th>
                  <th className="py-1.5 text-right">Record</th>
                  <th className="py-1.5 text-right">Pend.</th>
                  <th className="py-1.5 text-right">Win Rate</th>
                  <th className="py-1.5 text-right">ROI</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)] num">
                {data.by_edge_bucket.map((b) => (
                  <tr key={b.label}>
                    <td className="py-1.5 font-sans font-medium">{b.label}</td>
                    <td className="py-1.5 text-right">
                      {b.wins}-{b.losses}
                    </td>
                    <td className="py-1.5 text-right text-[var(--text-muted)]">{b.pending}</td>
                    <td className="py-1.5 text-right font-semibold">
                      {b.win_rate_pct !== null ? `${b.win_rate_pct.toFixed(1)}%` : "—"}
                    </td>
                    <td
                      className={cn(
                        "py-1.5 text-right font-semibold",
                        b.roi_pct === null
                          ? "text-[var(--text-muted)]"
                          : b.roi_pct >= 0
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-rose-600 dark:text-rose-400"
                      )}
                    >
                      {b.roi_pct !== null ? `${formatSigned(b.roi_pct, 1)}%` : "—"}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {/* Daily History Breakdown */}
      {data?.by_date && data.by_date.length > 0 ? (
        <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5">
          <h3 className="mb-2 text-xs font-semibold text-[var(--text-secondary)]">
            Historial acumulado por jornada ({data.by_date.length}{" "}
            {data.by_date.length === 1 ? "día" : "días"})
          </h3>
          <div className="overflow-x-auto">
            <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="border-b border-[var(--border-hairline)] text-[10px] text-[var(--text-muted)]">
                  <th className="py-1.5 text-left">Fecha</th>
                  <th className="py-1.5 text-right">Picks</th>
                  <th className="py-1.5 text-right">Record</th>
                  <th className="py-1.5 text-right">Pend.</th>
                  <th className="py-1.5 text-right">Win Rate</th>
                  <th className="py-1.5 text-right">Unidades</th>
                  <th className="py-1.5 text-right">ROI</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)] num">
                {data.by_date.map((b) => {
                  const isRowSelected = selectedDate === b.label;
                  return (
                  <tr
                    key={b.label}
                    onClick={() => setSelectedDate(isRowSelected ? "ALL" : (b.label ?? "ALL"))}
                    className={cn(
                      "cursor-pointer transition-colors hover:bg-[var(--bg-subtle)]",
                      isRowSelected && "bg-amber-500/10"
                    )}
                  >
                    <td className="py-1.5 font-sans font-medium">
                      {b.label}
                      {isRowSelected ? (
                        <span className="ml-1.5 rounded bg-amber-500/20 px-1 py-px text-[9px] font-semibold text-amber-500">
                          Filtrado
                        </span>
                      ) : null}
                    </td>
                    <td className="py-1.5 text-right text-[var(--text-muted)]">{b.total}</td>
                    <td className="py-1.5 text-right">
                      {b.wins}-{b.losses}
                    </td>
                    <td className="py-1.5 text-right text-[var(--text-muted)]">{b.pending}</td>
                    <td className="py-1.5 text-right font-semibold">
                      {b.win_rate_pct !== null ? `${b.win_rate_pct.toFixed(1)}%` : "—"}
                    </td>
                    <td
                      className={cn(
                        "py-1.5 text-right font-semibold",
                        b.net_units >= 0
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-rose-600 dark:text-rose-400"
                      )}
                    >
                      {formatSigned(b.net_units, 2)}u
                    </td>
                    <td
                      className={cn(
                        "py-1.5 text-right font-semibold",
                        b.roi_pct === null
                          ? "text-[var(--text-muted)]"
                          : b.roi_pct >= 0
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-rose-600 dark:text-rose-400"
                      )}
                    >
                      {b.roi_pct !== null ? `${formatSigned(b.roi_pct, 1)}%` : "—"}
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      ) : null}

      {/* Picks Table */}
      <div className="ui-card overflow-hidden">
        <div className="space-y-2.5 border-b border-[var(--border-hairline)] px-3.5 py-3 sm:flex sm:flex-wrap sm:items-center sm:justify-between sm:space-y-0 sm:gap-2">
          <h3 className="text-xs font-semibold text-[var(--text-secondary)]">
            Historial de picks ({filteredPicks.length}
            {overall && overall.total > allPicks.length
              ? ` · mostrando últimos ${allPicks.length} de ${overall.total}`
              : ""}
            )
          </h3>
          <div className="flex w-full flex-col gap-2 sm:w-auto sm:flex-row sm:flex-wrap sm:items-center">
            {availableStats.length > 1 ? (
              <div className="ui-pill-group max-w-full overflow-x-auto no-scrollbar">
                <button
                  type="button"
                  onClick={() => setStatFilter("ALL")}
                  className={cn(
                    "h-7 shrink-0 rounded-md px-2.5 text-[11px] font-medium sm:h-6 sm:text-[10px] cursor-pointer",
                    statFilter === "ALL"
                      ? "bg-[var(--accent)] text-white font-semibold"
                      : "text-[var(--text-secondary)]"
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
                      "h-7 shrink-0 rounded-md px-2 text-[11px] font-medium uppercase sm:h-6 sm:text-[10px] cursor-pointer",
                      statFilter === st
                        ? "bg-[var(--accent)] text-white font-semibold"
                        : "text-[var(--text-secondary)]"
                    )}
                  >
                    {st === "fg3m" ? "3PM" : st.toUpperCase()}
                  </button>
                ))}
              </div>
            ) : null}
            <div className="ui-pill-group grid grid-cols-3 sm:inline-flex">
              {(
                [
                  { id: "ALL", label: "Over + Under" },
                  { id: "OVER", label: `OVER (${overCount})` },
                  { id: "UNDER", label: `UNDER (${underCount})` },
                ] as const
              ).map((f) => (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setSideFilter(f.id)}
                  className={cn(
                    "h-7 rounded-md px-2 text-[11px] font-medium sm:h-6 sm:text-[10px] cursor-pointer",
                    sideFilter === f.id
                      ? f.id === "OVER"
                        ? "bg-emerald-600 text-white font-semibold"
                        : f.id === "UNDER"
                        ? "bg-sky-600 text-white font-semibold"
                        : "bg-[var(--accent)] text-white font-semibold"
                      : "text-[var(--text-secondary)]"
                  )}
                >
                  {f.label}
                </button>
              ))}
            </div>

            <div className="ui-pill-group grid grid-cols-3 sm:inline-flex">
              {(
                [
                  { id: "ALL", label: "Todos" },
                  { id: "PENDING", label: "Pendientes" },
                  { id: "GRADED", label: "Calificados" },
                ] as const
              ).map((f) => (
                <button
                  key={f.id}
                  type="button"
                  onClick={() => setStatusFilter(f.id)}
                  className={cn(
                    "h-7 rounded-md px-2 text-[11px] font-medium sm:h-6 sm:text-[10px] cursor-pointer",
                    statusFilter === f.id
                      ? "bg-[var(--accent)] text-white font-semibold"
                      : "text-[var(--text-secondary)]"
                  )}
                >
                  {f.label}
                </button>
              ))}
            </div>
          </div>
        </div>

        {filteredPicks.length === 0 ? (
          <div className="px-4 py-10 text-center text-xs text-[var(--text-muted)]">
            Todavía no hay picks registrados. Hacé clic en{" "}
            <strong className="text-[var(--text-primary)]">Capturar líneas y picks</strong> para analizar la cartelera con líneas reales de mercado.
          </div>
        ) : (
          <>
            {/* Mobile Pick Cards (< md) */}
            <div className="divide-y divide-[var(--border-hairline)] md:hidden">
              {visiblePicks.map((p) => {
                const isEditing = editingPickId === p.pick_id;
                const isSaving = manualSavingKey === p.pick_id;
                return (
                <div key={p.pick_id} className="space-y-2 px-3.5 py-3">
                  <div className="flex items-center justify-between gap-2">
                    <div className="flex items-center gap-2 min-w-0">
                      <PlayerAvatar playerId={p.player_id} name={p.player_name} size="sm" />
                      <div className="min-w-0">
                        <div className="truncate text-xs font-semibold text-[var(--text-primary)]">
                          {p.player_name}
                        </div>
                        <div className="num text-[10px] text-[var(--text-muted)]">
                          {p.game_date} · {p.team_abbreviation} vs {p.opponent_abbreviation}
                        </div>
                      </div>
                    </div>
                    <button
                      type="button"
                      onClick={() => openPickEditor(p.pick_id, p.actual_value)}
                      title="Calificar manualmente (0 créditos)"
                      className={cn(
                        "inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold cursor-pointer hover:opacity-80",
                        p.status === "WIN"
                          ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                          : p.status === "LOSS"
                          ? "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                          : p.status === "PENDING"
                          ? "bg-amber-500/15 text-amber-600 dark:text-amber-400"
                          : "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                      )}
                    >
                      <span>
                        {p.status === "WIN"
                          ? "GANADO"
                          : p.status === "LOSS"
                          ? "PERDIDO"
                          : p.status === "PENDING"
                          ? "PENDIENTE"
                          : p.status}
                      </span>
                      <Pencil className="h-2.5 w-2.5 opacity-70" />
                    </button>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px] num">
                    <div className="flex items-center gap-1.5">
                      <span
                        className={cn(
                          "rounded px-1.5 py-0.5 text-[10px] font-semibold",
                          p.side === "OVER"
                            ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                            : "bg-sky-500/15 text-sky-600 dark:text-sky-400"
                        )}
                      >
                        {p.side}
                      </span>
                      <span className="font-semibold text-[var(--text-primary)]">
                        {p.line.toFixed(1)} {p.stat.toUpperCase()}
                      </span>
                      <span className="text-[var(--text-muted)]">@{p.odds_decimal.toFixed(2)}</span>
                    </div>

                    <div className="flex items-center gap-2">
                      <span className="text-amber-600 dark:text-amber-400 font-semibold">
                        ML {p.projected_value.toFixed(1)}
                      </span>
                      <span
                        className={cn(
                          "font-semibold",
                          p.edge >= 0
                            ? "text-emerald-600 dark:text-emerald-400"
                            : "text-rose-600 dark:text-rose-400"
                        )}
                      >
                        ({formatSigned(p.edge, 1)})
                      </span>
                      {p.actual_value !== null ? (
                        <span className="rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 font-semibold text-[var(--text-primary)]">
                          Real: {p.actual_value.toFixed(0)}
                        </span>
                      ) : null}
                    </div>
                  </div>

                  {isEditing ? (
                    <div className="flex flex-wrap items-center justify-between gap-1.5 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 py-2">
                      <form
                        onSubmit={(e) => {
                          e.preventDefault();
                          const parsed = Number(manualActualInput.replace(",", "."));
                          if (!Number.isFinite(parsed) || parsed < 0) {
                            setError("Ingresá un valor numérico válido (ej. 24).");
                            return;
                          }
                          void handleManualGradePick(p.pick_id, { actual_value: parsed });
                        }}
                        className="flex items-center gap-1"
                      >
                        <input
                          type="number"
                          step="any"
                          min="0"
                          value={manualActualInput}
                          onChange={(e) => setManualActualInput(e.target.value)}
                          placeholder="Valor real"
                          aria-label="Valor real del jugador"
                          className="num h-7 w-20 rounded border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2 text-xs text-[var(--text-primary)]"
                        />
                        <button
                          type="submit"
                          disabled={isSaving}
                          className="h-7 rounded bg-[var(--accent)] px-2.5 text-[11px] font-semibold text-white hover:opacity-90 disabled:opacity-50 cursor-pointer"
                        >
                          {isSaving ? "..." : "OK"}
                        </button>
                      </form>
                      <div className="flex flex-wrap items-center gap-1">
                        {(
                          [
                            { st: "WIN", label: "G", cls: "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400" },
                            { st: "LOSS", label: "P", cls: "bg-rose-500/15 text-rose-600 dark:text-rose-400" },
                            { st: "PUSH", label: "E", cls: "bg-[var(--bg-panel)] text-[var(--text-secondary)]" },
                            { st: "VOID", label: "VOID", cls: "bg-[var(--bg-panel)] text-[var(--text-muted)]" },
                            { st: "PENDING", label: "PEND", cls: "bg-amber-500/15 text-amber-600 dark:text-amber-400" },
                          ] as const
                        ).map((opt) => (
                          <button
                            key={opt.st}
                            type="button"
                            disabled={isSaving}
                            onClick={() => void handleManualGradePick(p.pick_id, { status: opt.st })}
                            className={cn(
                              "h-7 rounded px-2 text-[10px] font-semibold disabled:opacity-50 cursor-pointer",
                              opt.cls
                            )}
                          >
                            {opt.label}
                          </button>
                        ))}
                        <button
                          type="button"
                          onClick={() => {
                            setEditingPickId(null);
                            setManualActualInput("");
                          }}
                          aria-label="Cerrar"
                          className="inline-flex h-7 w-7 items-center justify-center rounded text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                        >
                          <X className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    </div>
                  ) : null}
                </div>
                );
              })}
            </div>

            {/* Desktop Table (>= md) */}
            <div className="hidden overflow-x-auto md:block">
              <table className="w-full border-collapse text-xs">
              <thead>
                <tr className="border-b border-[var(--border-hairline)] text-[10px] font-medium text-[var(--text-muted)]">
                  <th className="px-3 py-2 text-left">Fecha</th>
                  <th className="px-2 py-2 text-left">Jugador</th>
                  <th className="px-2 py-2 text-left">Partido</th>
                  <th className="px-2 py-2 text-center">Stat</th>
                  <th className="px-2 py-2 text-center">Pick</th>
                  <th className="px-2 py-2 text-right">Línea</th>
                  <th className="px-2 py-2 text-right">Proy. ML</th>
                  <th className="px-2 py-2 text-right">Edge</th>
                  <th className="px-2 py-2 text-right">Cuota</th>
                  <th className="px-2 py-2 text-right">Real</th>
                  <th className="px-3 py-2 text-center">Estado (manual)</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)] num">
                {visiblePicks.map((p) => {
                  const isEditing = editingPickId === p.pick_id;
                  const isSaving = manualSavingKey === p.pick_id;
                  return (
                  <tr key={p.pick_id} className="hover:bg-[var(--bg-subtle)]">
                    <td className="px-3 py-2 text-[var(--text-muted)]">{p.game_date}</td>
                    <td className="px-2 py-2 font-sans">
                      <div className="flex items-center gap-1.5">
                        <PlayerAvatar playerId={p.player_id} name={p.player_name} size="sm" />
                        <span className="font-medium text-[var(--text-primary)]">{p.player_name}</span>
                      </div>
                    </td>
                    <td className="px-2 py-2 text-[var(--text-secondary)]">
                      {p.team_abbreviation} vs {p.opponent_abbreviation}
                    </td>
                    <td className="px-2 py-2 text-center font-semibold uppercase">{p.stat}</td>
                    <td className="px-2 py-2 text-center">
                      <span
                        className={cn(
                          "rounded px-1.5 py-0.5 text-[10px] font-semibold",
                          p.side === "OVER"
                            ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                            : "bg-sky-500/15 text-sky-600 dark:text-sky-400"
                        )}
                      >
                        {p.side}
                      </span>
                    </td>
                    <td className="px-2 py-2 text-right">{p.line.toFixed(1)}</td>
                    <td className="px-2 py-2 text-right font-semibold text-amber-600 dark:text-amber-400">
                      {p.projected_value.toFixed(1)}
                    </td>
                    <td
                      className={cn(
                        "px-2 py-2 text-right font-semibold",
                        p.edge >= 0
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-rose-600 dark:text-rose-400"
                      )}
                    >
                      {formatSigned(p.edge, 1)}
                    </td>
                    <td className="px-2 py-2 text-right text-[var(--text-secondary)]">
                      {p.odds_decimal.toFixed(2)}
                    </td>
                    <td className="px-2 py-2 text-right font-semibold">
                      {p.actual_value !== null ? p.actual_value.toFixed(0) : "—"}
                    </td>
                    <td className="px-3 py-2 text-center">
                      {isEditing ? (
                        <div className="inline-flex flex-wrap items-center justify-center gap-1 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-1.5 py-1">
                          <form
                            onSubmit={(e) => {
                              e.preventDefault();
                              const parsed = Number(manualActualInput.replace(",", "."));
                              if (!Number.isFinite(parsed) || parsed < 0) {
                                setError("Ingresá un valor numérico válido (ej. 24).");
                                return;
                              }
                              void handleManualGradePick(p.pick_id, { actual_value: parsed });
                            }}
                            className="inline-flex items-center gap-1"
                          >
                            <input
                              type="number"
                              step="any"
                              min="0"
                              value={manualActualInput}
                              onChange={(e) => setManualActualInput(e.target.value)}
                              placeholder="Real"
                              aria-label="Valor real"
                              className="num h-6 w-14 rounded border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-1 text-[11px] text-[var(--text-primary)]"
                            />
                            <button
                              type="submit"
                              disabled={isSaving}
                              className="h-6 rounded bg-[var(--accent)] px-1.5 text-[10px] font-semibold text-white hover:opacity-90 disabled:opacity-50 cursor-pointer"
                            >
                              OK
                            </button>
                          </form>
                          {(
                            [
                              { st: "WIN", label: "G", title: "Marcar GANADO", cls: "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400 hover:bg-emerald-500/25" },
                              { st: "LOSS", label: "P", title: "Marcar PERDIDO", cls: "bg-rose-500/15 text-rose-600 dark:text-rose-400 hover:bg-rose-500/25" },
                              { st: "PUSH", label: "E", title: "Marcar PUSH (Empate)", cls: "bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:bg-[var(--border-hairline)]" },
                              { st: "VOID", label: "V", title: "Marcar VOID (Anulado/DNP)", cls: "bg-[var(--bg-panel)] text-[var(--text-muted)] hover:bg-[var(--border-hairline)]" },
                              { st: "PENDING", label: "?", title: "Volver a PENDIENTE", cls: "bg-amber-500/15 text-amber-600 dark:text-amber-400 hover:bg-amber-500/25" },
                            ] as const
                          ).map((opt) => (
                            <button
                              key={opt.st}
                              type="button"
                              title={opt.title}
                              disabled={isSaving}
                              onClick={() => void handleManualGradePick(p.pick_id, { status: opt.st })}
                              className={cn(
                                "h-6 min-w-5 rounded px-1.5 text-[10px] font-semibold disabled:opacity-50 cursor-pointer",
                                opt.cls
                              )}
                            >
                              {opt.label}
                            </button>
                          ))}
                          <button
                            type="button"
                            onClick={() => {
                              setEditingPickId(null);
                              setManualActualInput("");
                            }}
                            aria-label="Cerrar editor"
                            className="inline-flex h-6 w-5 items-center justify-center text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                          >
                            <X className="h-3 w-3" />
                          </button>
                        </div>
                      ) : (
                        <button
                          type="button"
                          onClick={() => openPickEditor(p.pick_id, p.actual_value)}
                          title="Clic para calificar o corregir manualmente (0 créditos)"
                          className={cn(
                            "inline-flex items-center gap-1 rounded px-1.5 py-0.5 text-[10px] font-semibold cursor-pointer hover:opacity-80",
                            p.status === "WIN"
                              ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                              : p.status === "LOSS"
                              ? "bg-rose-500/15 text-rose-600 dark:text-rose-400"
                              : p.status === "PENDING"
                              ? "bg-amber-500/15 text-amber-600 dark:text-amber-400"
                              : "bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                          )}
                        >
                          <span>
                            {p.status === "WIN"
                              ? "GANADO"
                              : p.status === "LOSS"
                              ? "PERDIDO"
                              : p.status === "PENDING"
                              ? "PENDIENTE"
                              : p.status}
                          </span>
                          <Pencil className="h-2.5 w-2.5 opacity-60" />
                        </button>
                      )}
                    </td>
                  </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
          {hasMorePicks ? (
            <div className="flex flex-wrap items-center justify-center gap-2 border-t border-[var(--border-hairline)] px-4 py-3 text-xs">
              <span className="num text-[11px] text-[var(--text-muted)]">
                Mostrando {visiblePicks.length} de {filteredPicks.length} picks
              </span>
              <button
                type="button"
                onClick={() => setVisibleCount((c) => c + 100)}
                className="inline-flex h-7 items-center rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 text-[11px] font-medium text-[var(--text-primary)] hover:border-amber-500 cursor-pointer"
              >
                Mostrar 100 más
              </button>
              <button
                type="button"
                onClick={() => setVisibleCount(filteredPicks.length)}
                className="inline-flex h-7 items-center rounded bg-amber-500/15 px-3 text-[11px] font-semibold text-amber-600 dark:text-amber-400 hover:bg-amber-500/25 cursor-pointer"
              >
                Mostrar todos ({filteredPicks.length})
              </button>
            </div>
          ) : null}
          </>
        )}
      </div>
      </>
      )}
    </div>
  );
}
