import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  Eye,
  FlaskConical,
  HelpCircle,
  Loader2,
  RefreshCw,
  Scale,
  ShieldAlert,
  Table2,
  XCircle,
} from "lucide-react";
import {
  fetchModelRegistry,
  fetchShadowComparisons,
  fetchShadowGrade,
  triggerShadowCapture,
  type ModelRegistrySummary,
  type ShadowByStatItem,
  type ShadowCohortMode,
  type ShadowComparisonRow,
  type ShadowEpochMode,
  type ShadowEvaluationStage,
  type ShadowEvaluationStatus,
  type ShadowGradeResponse,
  type ShadowMarketPicksSummary,
} from "@/lib/api";
import { ShadowCumulativeChart } from "@/components/ShadowCumulativeChart";
import type { OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import { cn } from "@/lib/utils";

const BETTABLE_STAT_ORDER = ["pts", "reb", "ast", "pra", "pr", "pa", "ra"] as const;
const STAT_ORDER = [
  "pts",
  "reb",
  "ast",
  "pra",
  "pr",
  "pa",
  "ra",
  "min",
  "stl",
  "blk",
  "tov",
  "pf",
  "fga",
  "ftm",
] as const;
const INSPECT_STATS = ["pts", "reb", "ast", "pra", "pr", "pa", "ra", "min", "stl", "blk", "tov"] as const;

const COHORT_OPTIONS: { key: ShadowCohortMode; label: string; hint: string }[] = [
  { key: "market_lines", label: "Con línea real", hint: "Solo props con cuota verificada pre-decisión" },
  { key: "rotation", label: "Rotación ≥20m", hint: "Proyección simétrica (Act + Cand)/2 ≥ 20 min" },
  { key: "all", label: "Todo el plantel", hint: "Incluye suplentes y jugadores sin línea" },
];

const EPOCH_OPTIONS: { key: ShadowEpochMode; label: string; hint: string }[] = [
  {
    key: "v2",
    label: "Época V2 · Limpia",
    hint: "Evaluación válida desde 2026-12-09 19:44 UTC (Fase C + paridad B2B/lesiones)",
  },
  {
    key: "v1_legacy",
    label: "Histórico V1 (Pre-paridad)",
    hint: "Registros pre-release (< 2026-12-09 19:44 UTC) bloqueados para promoción",
  },
  {
    key: "all",
    label: "Todo (V1+V2)",
    hint: "Vista combinada solo diagnóstica (promoción bloqueada si incluye V1)",
  },
];

function statusMeta(status: ShadowEvaluationStatus | undefined): {
  label: string;
  badgeClass: string;
  panelClass: string;
  Icon: typeof CheckCircle2;
} {
  switch (status) {
    case "candidate_superior":
      return {
        label: "Candidato superior",
        badgeClass: "border-emerald-500/40 bg-emerald-500/15 text-emerald-400",
        panelClass: "border-emerald-500/35 bg-emerald-500/10",
        Icon: CheckCircle2,
      };
    case "candidate_inferior":
      return {
        label: "Candidato inferior",
        badgeClass: "border-rose-500/40 bg-rose-500/15 text-rose-400",
        panelClass: "border-rose-500/35 bg-rose-500/10",
        Icon: XCircle,
      };
    case "inconclusive":
      return {
        label: "Inconcluso",
        badgeClass: "border-sky-500/40 bg-sky-500/15 text-sky-400",
        panelClass: "border-sky-500/35 bg-sky-500/10",
        Icon: HelpCircle,
      };
    default:
      return {
        label: "Muestra insuficiente",
        badgeClass: "border-amber-500/40 bg-amber-500/15 text-amber-300",
        panelClass: "border-amber-500/35 bg-amber-500/10",
        Icon: ShieldAlert,
      };
  }
}

function stageLabel(stage: ShadowEvaluationStage | null | undefined): { text: string; cls: string } {
  if (stage === "formal") {
    return { text: "Formal", cls: "bg-emerald-500/15 text-emerald-400 border-emerald-500/30" };
  }
  if (stage === "preliminary") {
    return { text: "Preliminar", cls: "bg-sky-500/15 text-sky-400 border-sky-500/30" };
  }
  return { text: "Insuficiente", cls: "bg-amber-500/15 text-amber-300 border-amber-500/30" };
}

function fmtSigned(val: number | null | undefined, digits = 3, suffix = ""): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return `${val > 0 ? "+" : ""}${val.toFixed(digits)}${suffix}`;
}

function fmtPct(val: number | null | undefined, digits = 1): string {
  if (val === null || val === undefined || Number.isNaN(val)) return "—";
  return `${val.toFixed(digits)}%`;
}

function fmtCi(ci: [number, number] | null | undefined, digits = 3, suffix = ""): string {
  if (!ci) return "N/D (<2 part.)";
  return `[${fmtSigned(ci[0], digits, suffix)}, ${fmtSigned(ci[1], digits, suffix)}]`;
}

function fmtMethod(method: string | null | undefined): string {
  if (!method) return "—";
  if (method === "derived_sum_of_components") return "compuesto";
  return method;
}

function disagreementMeta(code: string | null | undefined): { label: string; cls: string } {
  switch (code) {
    case "opposite_sides_picks":
      return { label: "Choque opuesto", cls: "border-amber-500/40 bg-amber-500/15 text-amber-300" };
    case "only_candidate_picks":
      return { label: "Solo Sombra", cls: "border-emerald-500/40 bg-emerald-500/15 text-emerald-400" };
    case "only_active_picks":
      return { label: "Solo Activo", cls: "border-sky-500/40 bg-sky-500/15 text-sky-400" };
    case "opposite_sides_no_pick":
      return { label: "Opuesto s/pick", cls: "border-purple-500/40 bg-purple-500/15 text-purple-300" };
    case "both_same_side_picks":
      return { label: "Acuerdo pick", cls: "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)]" };
    case "agree_no_pick":
      return { label: "Sin pick", cls: "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-muted)]" };
    default:
      return { label: "—", cls: "border-transparent text-[var(--text-muted)]" };
  }
}

function PicksSummaryBox({
  title,
  accentClass,
  summary,
}: {
  title: string;
  accentClass: string;
  summary: ShadowMarketPicksSummary;
}) {
  return (
    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5 space-y-1.5 text-xs">
      <div className="flex items-center justify-between gap-2">
        <span className={cn("font-semibold", accentClass)}>{title}</span>
        <span className="num text-[11px] text-[var(--text-secondary)]">
          {summary.wins}-{summary.losses}-{summary.pushes}
          {summary.voids > 0 ? ` (${summary.voids} void)` : ""} · {summary.picks} picks
        </span>
      </div>
      <div className="grid grid-cols-3 gap-2 num text-[11px]">
        <div>
          <div className="text-[10px] text-[var(--text-muted)]">Win Rate</div>
          <div className="font-semibold text-[var(--text-primary)]">{fmtPct(summary.win_rate_pct, 1)}</div>
          <div className="text-[9px] text-[var(--text-muted)]">{fmtCi(summary.win_rate_pct_ci95, 1, "%")}</div>
        </div>
        <div>
          <div className="text-[10px] text-[var(--text-muted)]">ROI</div>
          <div
            className={cn(
              "font-semibold",
              (summary.roi_pct ?? 0) > 0
                ? "text-emerald-400"
                : (summary.roi_pct ?? 0) < 0
                ? "text-rose-400"
                : "text-[var(--text-primary)]"
            )}
          >
            {fmtSigned(summary.roi_pct, 1, "%")}
          </div>
          <div className="text-[9px] text-[var(--text-muted)]">{fmtCi(summary.roi_pct_ci95, 1, "%")}</div>
        </div>
        <div>
          <div className="text-[10px] text-[var(--text-muted)]">Unidades</div>
          <div
            className={cn(
              "font-semibold",
              summary.net_units > 0
                ? "text-emerald-400"
                : summary.net_units < 0
                ? "text-rose-400"
                : "text-[var(--text-primary)]"
            )}
          >
            {fmtSigned(summary.net_units, 2, "u")}
          </div>
          <div className="text-[9px] text-[var(--text-muted)]">{fmtCi(summary.net_units_ci95, 2, "u")}</div>
        </div>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)]/60 pt-1 text-[10px] text-[var(--text-muted)] num">
        <span>OVER: {summary.over_picks} ({summary.over_record})</span>
        <span>UNDER: {summary.under_picks} ({summary.under_record})</span>
        <span>{summary.over_pct_of_picks !== null ? `${summary.over_pct_of_picks.toFixed(0)}% OVER` : "—"}</span>
      </div>
    </div>
  );
}

export function ShadowCompareView({
  activeDate,
  syncVersion = 0,
  onOpenPlayer,
}: {
  activeDate?: string;
  syncVersion?: number;
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
}) {
  const [subTab, setSubTab] = useState<"dashboard" | "inspect">("dashboard");
  const [epoch, setEpoch] = useState<ShadowEpochMode>("v2");
  const [cohort, setCohort] = useState<ShadowCohortMode>("market_lines");
  const [showAuxiliaryStats, setShowAuxiliaryStats] = useState<boolean>(false);
  const [selectedStat, setSelectedStat] = useState<string>("pts");
  const [chartMode, setChartMode] = useState<"bettable_relative" | "stat_mae">("bettable_relative");

  const [inspectDate, setInspectDate] = useState<string>(activeDate ?? "");
  const [inspectDateTouched, setInspectDateTouched] = useState<boolean>(false);
  const [inspectStat, setInspectStat] = useState<string>("pts");
  const [prospectiveOnly, setProspectiveOnly] = useState<boolean>(true);
  const [onlyWithLine, setOnlyWithLine] = useState<boolean>(false);
  const [disagreementsOnly, setDisagreementsOnly] = useState<boolean>(false);
  const [availableDates, setAvailableDates] = useState<string[]>([]);
  const [selectedCohortKey, setSelectedCohortKey] = useState<string>("");

  const [registry, setRegistry] = useState<ModelRegistrySummary | null>(null);
  const [grade, setGrade] = useState<ShadowGradeResponse | null>(null);
  const [rows, setRows] = useState<ShadowComparisonRow[]>([]);
  const [loadingGrade, setLoadingGrade] = useState(false);
  const [loadingRows, setLoadingRows] = useState(false);
  const [capturing, setCapturing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [captureNotice, setCaptureNotice] = useState<string | null>(null);

  useEffect(() => {
    if (!inspectDateTouched && activeDate) {
      setInspectDate(activeDate);
    }
  }, [activeDate, inspectDateTouched]);

  const parsedCohort = useMemo(() => {
    if (!selectedCohortKey) return { activeModelId: undefined, rotationPolicy: undefined };
    const [activeModelId, rotationPolicy] = selectedCohortKey.split("|");
    return { activeModelId, rotationPolicy };
  }, [selectedCohortKey]);

  const loadGrade = useCallback(async () => {
    setLoadingGrade(true);
    setError(null);
    try {
      const [reg, grd] = await Promise.all([
        fetchModelRegistry(),
        fetchShadowGrade({
          activeModelId: parsedCohort.activeModelId,
          rotationPolicy: parsedCohort.rotationPolicy,
          cohort,
          epoch,
        }),
      ]);
      setRegistry(reg);
      setGrade(grd);
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo cargar la evaluación sombra.");
    } finally {
      setLoadingGrade(false);
    }
  }, [cohort, epoch, parsedCohort.activeModelId, parsedCohort.rotationPolicy]);

  const loadComparisons = useCallback(async () => {
    setLoadingRows(true);
    try {
      const cmp = await fetchShadowComparisons({
        gameDate: inspectDate && inspectDate !== "ALL" ? inspectDate : undefined,
        stat: inspectStat,
        epoch,
        prospectiveOnly,
        onlyWithLine,
        disagreementsOnly,
        limit: 150,
      });
      const avail = cmp.available_dates ?? [];
      setAvailableDates(avail);
      const fetchedRows = cmp.rows ?? [];
      if (
        !inspectDateTouched &&
        fetchedRows.length === 0 &&
        avail.length > 0 &&
        inspectDate !== avail[0]
      ) {
        setInspectDate(avail[0]);
      } else {
        setRows(fetchedRows);
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudieron cargar las filas de inspección.");
    } finally {
      setLoadingRows(false);
    }
  }, [disagreementsOnly, epoch, inspectDate, inspectDateTouched, inspectStat, onlyWithLine, prospectiveOnly]);

  useEffect(() => {
    void loadGrade();
  }, [loadGrade, syncVersion]);

  useEffect(() => {
    void loadComparisons();
  }, [loadComparisons, syncVersion]);

  const handleCapture = async () => {
    setCapturing(true);
    setError(null);
    setCaptureNotice(null);
    try {
      const res = await triggerShadowCapture(activeDate);
      const runs = Number(res.captured_runs ?? 0);
      const sched = Number(res.scheduled_games_in_slate ?? 0);
      const elig = Number(res.eligible_games_in_slate ?? 0);
      setCaptureNotice(
        `Captura ejecutada: ${runs} corridas nuevas (${elig}/${sched || elig} partidos prepartido elegibles).`
      );
      await Promise.all([loadGrade(), loadComparisons()]);
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo ejecutar la captura sombra.");
    } finally {
      setCapturing(false);
    }
  };

  const orderedStats: ShadowByStatItem[] = useMemo(() => {
    if (!grade?.by_stat) return [];
    const seen = new Set<string>();
    const out: ShadowByStatItem[] = [];
    for (const s of STAT_ORDER) {
      if (grade.by_stat[s]) {
        out.push(grade.by_stat[s]);
        seen.add(s);
      }
    }
    for (const [k, v] of Object.entries(grade.by_stat)) {
      if (!seen.has(k)) out.push(v);
    }
    return out;
  }, [grade?.by_stat]);

  const visibleStats: ShadowByStatItem[] = useMemo(() => {
    if (showAuxiliaryStats) return orderedStats;
    const bettableSet = new Set<string>(BETTABLE_STAT_ORDER);
    return orderedStats.filter((item) => item.is_bettable ?? bettableSet.has(item.stat));
  }, [orderedStats, showAuxiliaryStats]);

  const focusedStat: ShadowByStatItem | null =
    grade?.by_stat?.[selectedStat] ?? visibleStats[0] ?? orderedStats[0] ?? null;

  const evalBlock = grade?.evaluation;
  const bettableEval = evalBlock?.bettable_evaluation;
  const formalStatusVal = bettableEval?.status ?? evalBlock?.status;
  const formalStageVal = bettableEval?.formal_stage ?? evalBlock?.formal_stage;
  const exploratoryStatusVal = bettableEval?.exploratory_status ?? evalBlock?.exploratory_status;
  const isFormalReady = bettableEval?.is_formal_ready ?? evalBlock?.is_formal_ready ?? false;

  const formalMeta = statusMeta(formalStatusVal);
  const FormalIcon = formalMeta.Icon;
  const formalStage = stageLabel(formalStageVal);
  const exploratoryMeta = statusMeta(exploratoryStatusVal);

  const counts = grade?.counts;
  const predCounts = counts?.predictions;
  const progress = grade?.progress;
  const coverage = grade?.capture_coverage;
  const protocol = grade?.protocol;
  const experiment = grade?.experiment;
  const ouCal = grade?.over_under_calibration;
  const obs = grade?.capture_observability;
  const mkt = grade?.market_evaluation;
  const minutesDiag = evalBlock?.minutes_diagnostic ?? grade?.by_stat?.min ?? null;
  const cohortCounts = grade?.cohort_summary_counts;
  const practicalThr = protocol?.min_practical_mae_improvement_pct ?? 2.0;

  const bettableWeighted = evalBlock?.weighted_bettable_relative ?? evalBlock?.weighted_core_relative;
  const bettableH2H = evalBlock?.bettable_head_to_head ?? evalBlock?.core_head_to_head;
  const h2hTotal = bettableH2H?.n_paired ?? 0;
  const h2hWinPct = h2hTotal > 0 ? ((bettableH2H?.candidate_wins ?? 0) / h2hTotal) * 100 : 0;
  const h2hTiePct = h2hTotal > 0 ? ((bettableH2H?.ties ?? 0) / h2hTotal) * 100 : 0;
  const h2hLossPct = h2hTotal > 0 ? ((bettableH2H?.active_wins ?? 0) / h2hTotal) * 100 : 0;

  const statH2H = focusedStat?.head_to_head;
  const statTotal = focusedStat?.n_paired ?? 0;
  const statWinPct = statTotal > 0 ? ((statH2H?.candidate_wins ?? 0) / statTotal) * 100 : 0;
  const statTiePct = statTotal > 0 ? ((statH2H?.ties ?? 0) / statTotal) * 100 : 0;
  const statLossPct = statTotal > 0 ? ((statH2H?.active_wins ?? 0) / statTotal) * 100 : 0;

  const loading = loadingGrade || loadingRows;
  const hasCohortSupport = Boolean(grade?.cohort_info);
  const epochInfo = grade?.epoch_info;
  const hasEpochSupport = Boolean(epochInfo);
  const hasBettableSupport = Boolean(evalBlock?.weighted_bettable_relative);
  const hasBettableChart = Boolean(grade?.cumulative_evolution?.bettable_weighted_relative);
  const cohortApplied = grade?.cohort_info?.cohort_applied ?? cohort;
  const epochEmptyV2 =
    !loadingGrade && hasEpochSupport && epoch === "v2" && (epochInfo?.v2_prospective_snapshots ?? 0) === 0;
  const epochShowsV1 =
    hasEpochSupport && (Boolean(epochInfo?.includes_contaminated_v1_history) || (epochInfo?.epoch_applied ?? epoch) !== "v2");
  const cohortEmpty = !loadingGrade && grade !== null && !epochEmptyV2 && (bettableWeighted?.n_games ?? 0) === 0;
  const displayConsecutiveDates =
    grade?.cohort_info?.cohort_consecutive_nba_dates ?? progress?.consecutive_nba_dates ?? 0;
  const displayEvaluablePg =
    grade?.cohort_info?.cohort_evaluable_player_games ?? counts?.evaluable_player_games ?? 0;
  const targetMinDates = protocol?.global_formal_threshold?.min_consecutive_dates ?? 14;
  const targetEvaluableRows = protocol?.global_formal_threshold?.target_player_game_rows ?? 2000;
  const displayConsecutivePct = Math.min(100, (displayConsecutiveDates / Math.max(1, targetMinDates)) * 100);
  const displayEvaluablePct = Math.min(100, (displayEvaluablePg / Math.max(1, targetEvaluableRows)) * 100);

  return (
    <div className="space-y-4 pb-20 sm:pb-8">
      {/* 1. Experiment identity & non-promotion guardrail banner */}
      <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3.5 text-xs flex flex-col gap-2.5 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex items-start gap-2.5">
          <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400 mt-0.5" />
          <div className="space-y-1">
            <div className="font-semibold text-amber-300">
              Evaluación Prospectiva Sombra ({protocol?.version ?? "shadow-eval-v1"} ·{" "}
              {protocol?.market_protocol_version ?? "shadow-market-v1"}) — Sin autopromoción
            </div>
            <div className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[var(--text-secondary)]">
              <span>
                Activo:{" "}
                <span className="font-mono text-[var(--text-primary)]">
                  {experiment?.active_model_id ?? registry?.active_model_id ?? "legacy-prod-20261126"}
                </span>
              </span>
              <span>·</span>
              <span>
                Sombra:{" "}
                <span className="font-mono text-amber-300">
                  {experiment?.candidate_model_id ?? registry?.shadow_model_ids?.[0] ?? "lgbm-v1-phase14-20261123"}
                </span>
              </span>
              <span>·</span>
              <span>
                Política:{" "}
                <span className="font-mono text-[var(--text-primary)]">
                  {experiment?.rotation_policy ?? "raw"}
                </span>
              </span>
              <span>·</span>
              <span>Universo idéntico, corte pre-decisión estricto, modelo activo intacto</span>
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {experiment && (experiment.available_experiments?.length ?? 0) > 1 && (
            <select
              aria-label="Seleccionar experimento"
              value={selectedCohortKey}
              onChange={(e) => setSelectedCohortKey(e.target.value)}
              className="ui-select text-[11px]"
            >
              <option value="">Experimento principal ({experiment.active_model_id} · {experiment.rotation_policy})</option>
              {experiment.available_experiments.map((c) => {
                const key = `${c.active_model_id}|${c.rotation_policy}`;
                return (
                  <option key={key} value={key}>
                    {c.active_model_id} · {c.rotation_policy} ({c.prospective_snapshots} snaps)
                  </option>
                );
              })}
            </select>
          )}
          <button
            type="button"
            disabled={capturing}
            onClick={() => void handleCapture()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-amber-500/40 bg-amber-500/15 px-3 py-1.5 text-xs font-medium text-amber-300 hover:bg-amber-500/25 disabled:opacity-50 cursor-pointer"
          >
            {capturing ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <FlaskConical className="h-3.5 w-3.5" />}
            Capturar sombra (0 créditos)
          </button>
          <button
            type="button"
            disabled={loading}
            onClick={() => void Promise.all([loadGrade(), loadComparisons()])}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:opacity-90 disabled:opacity-50 cursor-pointer"
          >
            <RefreshCw className={loading ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"} />
            Actualizar
          </button>
        </div>
      </div>

      {/* Sub-tabs + Cohort Universe Selector */}
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-2">
          <div className="ui-pill-group text-xs">
            <button
              type="button"
              onClick={() => setSubTab("dashboard")}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition-colors cursor-pointer",
                subTab === "dashboard"
                  ? "bg-amber-500 text-slate-950 font-semibold"
                  : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              )}
            >
              <BarChart3 className="h-3.5 w-3.5" />
              Dashboard de Evaluación
            </button>
            <button
              type="button"
              onClick={() => setSubTab("inspect")}
              className={cn(
                "inline-flex items-center gap-1.5 rounded-md px-3 py-1.5 font-medium transition-colors cursor-pointer",
                subTab === "inspect"
                  ? "bg-amber-500 text-slate-950 font-semibold"
                  : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              )}
            >
              <Table2 className="h-3.5 w-3.5" />
              Inspección Individual ({rows.length})
            </button>
          </div>

          {subTab === "dashboard" && (
            <div className="ui-pill-group text-xs" role="group" aria-label="Cohorte de evaluación">
              {COHORT_OPTIONS.map((opt) => {
                const cnt = cohortCounts?.[opt.key]?.bettable_paired_rows;
                const active = cohort === opt.key;
                return (
                  <button
                    key={opt.key}
                    type="button"
                    title={opt.hint}
                    onClick={() => setCohort(opt.key)}
                    className={cn(
                      "rounded-md px-2.5 py-1.5 font-medium transition-colors cursor-pointer",
                      active
                        ? "bg-[var(--accent)] text-white font-semibold"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    )}
                  >
                    {opt.label}
                    {cnt !== undefined ? ` (${cnt.toLocaleString()})` : ""}
                  </button>
                );
              })}
            </div>
          )}

          {hasEpochSupport && (
            <div className="ui-pill-group text-xs" role="group" aria-label="Época de evaluación">
              {EPOCH_OPTIONS.map((opt) => {
                const snapCnt =
                  opt.key === "v2"
                    ? epochInfo?.v2_prospective_snapshots
                    : opt.key === "v1_legacy"
                    ? epochInfo?.v1_legacy_prospective_snapshots
                    : (epochInfo?.v2_prospective_snapshots ?? 0) + (epochInfo?.v1_legacy_prospective_snapshots ?? 0);
                const active = epoch === opt.key;
                return (
                  <button
                    key={opt.key}
                    type="button"
                    title={opt.hint}
                    onClick={() => setEpoch(opt.key)}
                    className={cn(
                      "rounded-md px-2.5 py-1.5 font-medium transition-colors cursor-pointer",
                      active
                        ? opt.key === "v2"
                          ? "bg-emerald-500 text-slate-950 font-semibold"
                          : "bg-rose-500 text-white font-semibold"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    )}
                  >
                    {opt.label}
                    {snapCnt !== undefined ? ` (${snapCnt.toLocaleString()})` : ""}
                  </button>
                );
              })}
            </div>
          )}
        </div>

        {obs && obs.total_attempts > 0 && (
          <div className="text-[11px] text-[var(--text-muted)] flex items-center gap-1.5">
            <Activity className="h-3.5 w-3.5 text-emerald-400" />
            Última captura ({obs.last_trigger ?? "n/a"}):{" "}
            <span className={obs.last_status === "error" ? "text-rose-400 font-semibold" : "text-emerald-400"}>
              {obs.last_status}
            </span>
            {obs.last_error_type ? ` (${obs.last_error_type})` : ` · ${obs.last_captured_runs} runs`}
          </div>
        )}
      </div>

      {captureNotice && (
        <div className="rounded-lg border border-emerald-500/35 bg-emerald-500/10 px-3 py-2 text-xs text-emerald-300">
          {captureNotice}
        </div>
      )}

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
          {error}
        </div>
      )}

      {subTab === "dashboard" ? (
        <div className="space-y-4">
          {/* 2. Evaluation Status Hero + Protocol Progress */}
          <div className={cn("rounded-xl border p-4 space-y-3", formalMeta.panelClass)}>
            <div className="flex flex-wrap items-start justify-between gap-3">
              <div className="space-y-1">
                <div className="flex flex-wrap items-center gap-2">
                  <span
                    className={cn(
                      "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-xs font-semibold",
                      formalMeta.badgeClass
                    )}
                  >
                    <FormalIcon className="h-3.5 w-3.5" />
                    Estado formal (7 Props Apostables): {formalMeta.label}
                  </span>
                  <span className={cn("rounded-full border px-2 py-0.5 text-[11px] font-medium", formalStage.cls)}>
                    Etapa: {formalStage.text}
                  </span>
                  {!isFormalReady && (
                    <span
                      className={cn(
                        "rounded-full border px-2 py-0.5 text-[11px] font-medium",
                        exploratoryMeta.badgeClass
                      )}
                    >
                      Seguimiento exploratorio diario: {exploratoryMeta.label}
                    </span>
                  )}
                  <span className="rounded-full border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2 py-0.5 text-[10px] text-[var(--text-secondary)]">
                    {grade !== null && !hasCohortSupport ? (
                      <>
                        Cohorte aplicada: <strong>Todo el plantel (backend heredado)</strong>
                      </>
                    ) : (
                      <>
                        Cohorte aplicada: <strong>{COHORT_OPTIONS.find((c) => c.key === cohortApplied)?.label}</strong> · sin fallback
                      </>
                    )}
                  </span>
                  <span className="rounded-full border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2 py-0.5 text-[10px] text-[var(--text-secondary)]">
                    {hasEpochSupport ? (
                      <>
                        Época:{" "}
                        <strong>
                          {EPOCH_OPTIONS.find((o) => o.key === (epochInfo?.epoch_applied ?? epoch))?.label}
                        </strong>
                        {epochInfo?.promotion_eligible === false ? " · promoción bloqueada" : " · limpia V2"}
                      </>
                    ) : (
                      <>
                        Época: <strong>Backend sin filtro (todo el historial)</strong>
                      </>
                    )}
                  </span>
                </div>
                <p className="text-xs text-[var(--text-secondary)]">
                  Evalúa solo las <strong>7 props apostables</strong> (PTS, REB, AST, PRA, PR, PA, RA · 14,3% c/u, sin MIN/STL/BLK).
                  Bootstrap por partido ({protocol?.bootstrap_replicas ?? 2000} réplicas, IC 95%) · Holm-Bonferroni · Umbral práctico MAE:{" "}
                  <span className="num font-semibold text-[var(--text-primary)]">≥ {practicalThr.toFixed(1)}%</span>.
                </p>
              </div>
              <div className="text-right text-[11px] text-[var(--text-muted)]">
                <div>Preliminar por stat: ≥ {protocol?.preliminary_stat_threshold?.min_games ?? 10} part. / {protocol?.preliminary_stat_threshold?.min_paired_rows ?? 100} obs.</div>
                <div>Formal por stat: ≥ {protocol?.formal_stat_threshold?.min_games ?? 30} part. / {protocol?.formal_stat_threshold?.min_paired_rows ?? 300} obs.</div>
              </div>
            </div>

            {/* Dual protocol progress bars */}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3 pt-1">
              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)]/85 p-2.5 space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="text-[var(--text-secondary)]">Jornadas consecutivas NBA</span>
                  <span className="num font-semibold text-[var(--text-primary)]">
                    {displayConsecutiveDates} / {targetMinDates}
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div
                    className="h-full rounded-full bg-amber-400 transition-all"
                    style={{ width: `${displayConsecutivePct}%` }}
                  />
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  Observadas distintas: {progress?.observed_distinct_dates ?? 0} jornadas
                  {hasCohortSupport && cohortApplied !== "all" ? ` · Global: ${progress?.consecutive_nba_dates ?? 0}` : ""}
                </div>
              </div>

              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)]/85 p-2.5 space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="text-[var(--text-secondary)]">Player-games evaluables</span>
                  <span className="num font-semibold text-[var(--text-primary)]">
                    {displayEvaluablePg.toLocaleString()} / {targetEvaluableRows.toLocaleString()}
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div
                    className="h-full rounded-full bg-emerald-400 transition-all"
                    style={{ width: `${displayEvaluablePct}%` }}
                  />
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  Jugados: {counts?.played_player_games ?? grade?.strata_counts?.played ?? 0} · Ausentes/DNP:{" "}
                  {(grade?.strata_counts?.confirmed_dnp ?? 0) + (grade?.strata_counts?.unknown_absence ?? 0)}
                  {hasCohortSupport && cohortApplied !== "all" ? ` · Global: ${(counts?.evaluable_player_games ?? 0).toLocaleString()}` : ""}
                </div>
              </div>

              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)]/85 p-2.5 space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="text-[var(--text-secondary)]">Cobertura de partidos</span>
                  <span className="num font-semibold text-[var(--text-primary)]">
                    {coverage?.game_capture_coverage_pct !== null && coverage?.game_capture_coverage_pct !== undefined
                      ? `${coverage.game_capture_coverage_pct.toFixed(1)}%`
                      : "—"}
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div
                    className="h-full rounded-full bg-sky-400 transition-all"
                    style={{ width: `${Math.min(100, coverage?.game_capture_coverage_pct ?? 0)}%` }}
                  />
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  {coverage?.captured_games_on_finalized_dates ?? 0}/{coverage?.official_games_on_finalized_dates ?? 0}{" "}
                  partidos en fechas finalizadas · {coverage?.missed_games_on_finalized_dates ?? 0} omitidos
                </div>
              </div>
            </div>
          </div>

          {/* Explicit Epoch V2 empty notice & Contaminated V1 Warning */}
          {epochEmptyV2 && (
            <div className="rounded-xl border border-sky-500/40 bg-sky-500/10 p-4 text-xs space-y-2">
              <div className="font-semibold text-sky-300">
                Época V2 iniciada el {epochInfo?.epoch_v2_start_date ?? "2026-12-09"} (19:44 UTC): 0 snapshots prospectivos aún (sin fallback al histórico V1).
              </div>
              <p className="text-[var(--text-secondary)]">
                Los {(epochInfo?.v1_legacy_prospective_snapshots ?? 0).toLocaleString()} snapshots V1 previos a la paridad de lesiones/B2B permanecen conservados append-only como referencia histórica y quedan excluidos de decisiones de promoción.
              </p>
              {(epochInfo?.v1_legacy_prospective_snapshots ?? 0) > 0 && (
                <div className="flex flex-wrap gap-2">
                  <button
                    type="button"
                    onClick={() => setEpoch("v1_legacy")}
                    className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1 font-medium text-[var(--text-primary)] hover:border-sky-400 cursor-pointer"
                  >
                    Inspeccionar histórico V1 (solo referencia · {epochInfo?.v1_legacy_prospective_snapshots?.toLocaleString()})
                  </button>
                </div>
              )}
            </div>
          )}

          {epochShowsV1 && (
            <div className="rounded-xl border border-rose-500/40 bg-rose-500/10 p-3.5 text-xs flex flex-col gap-2 sm:flex-row sm:items-center sm:justify-between">
              <div className="space-y-1">
                <div className="font-semibold text-rose-300">
                  Histórico V1 pre-paridad incluido — solo trazabilidad, promoción formal bloqueada (promotion_eligible: false)
                </div>
                <p className="text-[var(--text-secondary)]">
                  {epochInfo?.contamination_note ??
                    "La época V1 (< 2026-12-09 19:44 UTC) carece de team_abbreviation en lesiones y paridad B2B/lesiones en shadow_active_ref; se conserva inmutable pero no es válida para promover el candidato."}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setEpoch("v2")}
                className="shrink-0 rounded-md border border-emerald-500/40 bg-emerald-500/15 px-3 py-1.5 font-medium text-emerald-300 hover:bg-emerald-500/25 cursor-pointer"
              >
                Volver a Época V2 · Limpia
              </button>
            </div>
          )}

          {/* Explicit Empty-Cohort Notice (Zero silent fallback) */}
          {cohortEmpty && (
            <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-4 text-xs space-y-2">
              <div className="font-semibold text-amber-300">
                La cohorte «{COHORT_OPTIONS.find((c) => c.key === cohort)?.label}» tiene 0 observaciones resueltas emparejadas (sin fallback automático).
              </div>
              {cohort === "market_lines" && mkt?.coverage && (
                <p className="text-[var(--text-secondary)]">
                  De {mkt.coverage.total_bettable_played_rows} filas apostables jugadas: {mkt.coverage.exclusions.no_market_line_for_stat} sin oferta de mercado,{" "}
                  {mkt.coverage.exclusions.odds_available_after_decision_cutoff} post-decisión,{" "}
                  {mkt.coverage.exclusions.odds_missing_availability_marker} sin marca de disponibilidad,{" "}
                  {mkt.coverage.exclusions.single_sided_or_incomplete_odds} de un solo lado y{" "}
                  {mkt.coverage.exclusions.ambiguous_player_or_event_identity} ambiguas.
                </p>
              )}
              <div className="flex flex-wrap gap-2">
                <button
                  type="button"
                  onClick={() => setCohort("rotation")}
                  className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1 font-medium text-[var(--text-primary)] hover:border-amber-400 cursor-pointer"
                >
                  Ver Rotación ≥20m ({cohortCounts?.rotation?.bettable_paired_rows ?? 0})
                </button>
                <button
                  type="button"
                  onClick={() => setCohort("all")}
                  className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1 font-medium text-[var(--text-primary)] hover:border-amber-400 cursor-pointer"
                >
                  Ver Todo el plantel ({cohortCounts?.all?.bettable_paired_rows ?? 0})
                </button>
              </div>
            </div>
          )}

          {/* 3. Sample Counts Funnel KPIs */}
          <div className="grid grid-cols-2 gap-2.5 sm:grid-cols-5">
            <div className="ui-card p-3">
              <div className="text-[11px] text-[var(--text-muted)]">Capturadas prospectivas</div>
              <div className="num mt-1 text-lg font-bold text-[var(--text-primary)]">
                {(predCounts?.captured_prospective ?? counts?.deduplicated_prospective_snapshots ?? 0).toLocaleString()}
              </div>
              <div className="text-[10px] text-[var(--text-secondary)]">
                {counts?.captured_player_games ?? 0} player-games (dedup.)
              </div>
            </div>
            <div className="ui-card p-3">
              <div className="text-[11px] text-[var(--text-muted)]">Pendientes</div>
              <div className="num mt-1 text-lg font-bold text-amber-300">
                {(predCounts?.pending ?? 0).toLocaleString()}
              </div>
              <div className="text-[10px] text-[var(--text-secondary)]">
                {counts?.pending_settlement_player_games ?? 0} player-games sin boxscore final
              </div>
            </div>
            <div className="ui-card p-3">
              <div className="text-[11px] text-[var(--text-muted)]">Resueltas</div>
              <div className="num mt-1 text-lg font-bold text-sky-400">
                {(predCounts?.resolved ?? 0).toLocaleString()}
              </div>
              <div className="text-[10px] text-[var(--text-secondary)]">
                {counts?.evaluable_player_games ?? 0} player-games resueltos
              </div>
            </div>
            <div className="ui-card p-3">
              <div className="text-[11px] text-[var(--text-muted)]">Elegibles (Cohorte)</div>
              <div className="num mt-1 text-lg font-bold text-emerald-400">
                {(grade?.cohort_info?.counts?.bettable_paired_rows ?? predCounts?.eligible_paired ?? 0).toLocaleString()}
              </div>
              <div className="text-[10px] text-[var(--text-secondary)]">
                {grade?.cohort_info?.counts?.games ?? 0} part. · {grade?.cohort_info?.counts?.player_games ?? 0} jug-part.
              </div>
            </div>
            <div className="ui-card p-3 col-span-2 sm:col-span-1">
              <div className="text-[11px] text-[var(--text-muted)]">Excluidas / Rechazadas</div>
              <div className="num mt-1 text-lg font-bold text-[var(--text-secondary)]">
                {((counts?.excluded_non_prospective_snapshots ?? 0) + (predCounts?.resolution_rejected ?? 0)).toLocaleString()}
              </div>
              <div className="text-[10px] text-[var(--text-muted)]">
                {counts?.excluded_non_prospective_snapshots ?? 0} no prosp. · {counts?.resolution_rejected_player_games ?? 0} fail-closed
              </div>
            </div>
          </div>

          {/* 4. Weighted Bettable Relative Improvement + Focused Stat Head-to-Head */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {/* Bettable Weighted Relative Card */}
            <div className="ui-card p-4 space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                    {grade !== null && !hasBettableSupport
                      ? "Resumen Relativo Ponderado (8 Stats Core · backend heredado)"
                      : "Resumen Relativo Ponderado (7 Props Apostables)"}
                  </h3>
                  <p className="text-[11px] text-[var(--text-muted)]">
                    {grade !== null && !hasBettableSupport
                      ? "Incluye PTS, REB, AST, PRA, STL, BLK, TOV y MIN desde API heredada"
                      : "Solo PTS, REB, AST, PRA, PR, PA, RA (14,3% c/u · excluye MIN, STL y BLK)"}
                  </p>
                </div>
                <span className="num rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)]">
                  {bettableWeighted?.n_games ?? 0} partidos
                </span>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">Mejora MAE relativa (7 props)</div>
                  <div
                    className={cn(
                      "num mt-1 text-2xl font-bold",
                      (bettableWeighted?.weighted_improvement_mae_pct ?? 0) >= practicalThr
                        ? "text-emerald-400"
                        : (bettableWeighted?.weighted_improvement_mae_pct ?? 0) < 0
                        ? "text-rose-400"
                        : "text-amber-300"
                    )}
                  >
                    {fmtSigned(bettableWeighted?.weighted_improvement_mae_pct, 2, "%")}
                  </div>
                  <div className="num mt-1 text-[11px] text-[var(--text-secondary)]">
                    IC 95%: {fmtCi(bettableWeighted?.weighted_improvement_mae_pct_ci95, 2, "%")}
                  </div>
                </div>

                <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">Victorias / Derrotas / Empates</div>
                  <div className="num mt-1 text-lg font-bold text-[var(--text-primary)]">
                    <span className="text-emerald-400">{bettableH2H?.candidate_wins ?? 0}V</span>
                    {" · "}
                    <span className="text-rose-400">{bettableH2H?.active_wins ?? 0}D</span>
                    {" · "}
                    <span className="text-[var(--text-muted)]">{bettableH2H?.ties ?? 0}E</span>
                  </div>
                  <div className="num mt-1 text-[11px] text-[var(--text-secondary)]">
                    Más cerca del real:{" "}
                    {bettableH2H?.candidate_win_rate_excl_ties_pct !== null &&
                    bettableH2H?.candidate_win_rate_excl_ties_pct !== undefined
                      ? `${bettableH2H.candidate_win_rate_excl_ties_pct.toFixed(1)}%`
                      : "—"}{" "}
                    ({h2hTotal} comp.)
                  </div>
                </div>
              </div>

              <div className="space-y-1">
                <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div className="bg-emerald-500" style={{ width: `${h2hWinPct}%` }} />
                  <div className="bg-slate-400" style={{ width: `${h2hTiePct}%` }} />
                  <div className="bg-rose-500" style={{ width: `${h2hLossPct}%` }} />
                </div>
                <div className="flex justify-between text-[10px] text-[var(--text-muted)]">
                  <span>Candidato más cerca ({h2hWinPct.toFixed(1)}%)</span>
                  <span>Activo más cerca ({h2hLossPct.toFixed(1)}%)</span>
                </div>
              </div>
            </div>

            {/* Selected Stat Head-to-Head Card */}
            <div className="ui-card p-4 space-y-3">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                    Detalle Comparativo · {focusedStat ? focusedStat.stat.toUpperCase() : selectedStat.toUpperCase()}
                  </h3>
                  <p className="text-[11px] text-[var(--text-muted)]">
                    Método candidato: <span className="font-mono">{fmtMethod(focusedStat?.policy_method)}</span> ·{" "}
                    {focusedStat?.n_paired ?? 0} obs. en {focusedStat?.n_games ?? 0} partidos
                  </p>
                </div>
                <select
                  aria-label="Seleccionar estadística"
                  value={selectedStat}
                  onChange={(e) => setSelectedStat(e.target.value)}
                  className="ui-select uppercase font-semibold"
                >
                  {STAT_ORDER.map((s) => (
                    <option key={s} value={s}>
                      {s.toUpperCase()}
                    </option>
                  ))}
                </select>
              </div>

              {focusedStat && focusedStat.active && focusedStat.candidate && focusedStat.comparison ? (
                <>
                  <div className="grid grid-cols-3 gap-2 text-xs">
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5">
                      <div className="text-[10px] uppercase text-[var(--text-muted)]">MAE (↓ mejor)</div>
                      <div className="mt-1 space-y-0.5 num">
                        <div className="text-sky-400">Act: {focusedStat.active.mae.toFixed(3)}</div>
                        <div className="font-bold text-amber-300">Cand: {focusedStat.candidate.mae.toFixed(3)}</div>
                        <div className="text-[10px] text-emerald-400">
                          Mejora: {fmtSigned(focusedStat.comparison.improvement_mae_pct, 2, "%")}
                        </div>
                      </div>
                    </div>
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5">
                      <div className="text-[10px] uppercase text-[var(--text-muted)]">RMSE (↓ mejor)</div>
                      <div className="mt-1 space-y-0.5 num">
                        <div className="text-sky-400">Act: {focusedStat.active.rmse.toFixed(3)}</div>
                        <div className="font-bold text-amber-300">Cand: {focusedStat.candidate.rmse.toFixed(3)}</div>
                        <div className="text-[10px] text-[var(--text-secondary)]">
                          Δ: {fmtSigned(focusedStat.comparison.delta_rmse, 3)}
                        </div>
                      </div>
                    </div>
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5">
                      <div className="text-[10px] uppercase text-[var(--text-muted)]">Bias (→ 0 mejor)</div>
                      <div className="mt-1 space-y-0.5 num">
                        <div className="text-sky-400">Act: {fmtSigned(focusedStat.active.bias, 3)}</div>
                        <div className="font-bold text-amber-300">Cand: {fmtSigned(focusedStat.candidate.bias, 3)}</div>
                        <div className="text-[10px] text-[var(--text-secondary)]">
                          Δ|Bias|: {fmtSigned(focusedStat.comparison.delta_abs_bias, 3)}
                        </div>
                      </div>
                    </div>
                  </div>

                  <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
                    <span className="num text-[var(--text-secondary)]">
                      IC 95% Δ MAE:{" "}
                      <strong className="text-[var(--text-primary)]">
                        {fmtCi(focusedStat.comparison.delta_mae_ci95, 4)}
                      </strong>
                      {" · "}p(Holm):{" "}
                      <strong className="text-[var(--text-primary)]">
                        {(focusedStat.p_value_holm_bettable ?? focusedStat.p_value_holm) !== null &&
                        (focusedStat.p_value_holm_bettable ?? focusedStat.p_value_holm) !== undefined
                          ? (focusedStat.p_value_holm_bettable ?? focusedStat.p_value_holm)!.toFixed(4)
                          : "—"}
                      </strong>
                    </span>
                    <div className="flex items-center gap-1.5">
                      <span
                        className={cn(
                          "rounded-full border px-2 py-0.5 text-[10px] font-medium",
                          stageLabel(focusedStat.bettable_evaluation_stage ?? focusedStat.evaluation_stage).cls
                        )}
                      >
                        {stageLabel(focusedStat.bettable_evaluation_stage ?? focusedStat.evaluation_stage).text}
                      </span>
                      <span
                        className={cn(
                          "rounded-full border px-2 py-0.5 text-[10px] font-semibold",
                          statusMeta(focusedStat.bettable_evaluation_status ?? focusedStat.evaluation_status).badgeClass
                        )}
                      >
                        {statusMeta(focusedStat.bettable_evaluation_status ?? focusedStat.evaluation_status).label}
                      </span>
                    </div>
                  </div>

                  <div className="space-y-1">
                    <div className="flex h-2 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                      <div className="bg-emerald-500" style={{ width: `${statWinPct}%` }} />
                      <div className="bg-slate-400" style={{ width: `${statTiePct}%` }} />
                      <div className="bg-rose-500" style={{ width: `${statLossPct}%` }} />
                    </div>
                    <div className="num flex justify-between text-[10px] text-[var(--text-muted)]">
                      <span>
                        {statH2H?.candidate_wins ?? 0}V - {statH2H?.active_wins ?? 0}D - {statH2H?.ties ?? 0}E
                      </span>
                      <span>
                        Más cerca:{" "}
                        {statH2H?.candidate_win_rate_excl_ties_pct !== null &&
                        statH2H?.candidate_win_rate_excl_ties_pct !== undefined
                          ? `${statH2H.candidate_win_rate_excl_ties_pct.toFixed(1)}%`
                          : "—"}
                      </span>
                    </div>
                  </div>
                </>
              ) : (
                <div className="py-6 text-center text-xs text-[var(--text-muted)]">
                  Sin observaciones resueltas emparejadas para esta estadística en la cohorte seleccionada.
                </div>
              )}
            </div>
          </div>

          {/* 4b. Separate Minutes Diagnostic Card (MIN excluded from bettable summary) */}
          {minutesDiag && minutesDiag.active && minutesDiag.candidate && minutesDiag.comparison && (
            <div className="rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-2.5 text-xs flex flex-wrap items-center justify-between gap-2">
              <div className="flex flex-wrap items-center gap-2">
                <span className="rounded bg-[var(--bg-subtle)] px-2 py-0.5 text-[10px] font-semibold uppercase text-[var(--text-secondary)]">
                  Diagnóstico MIN
                </span>
                <span className="text-[var(--text-muted)]">
                  Driver interno del motor (excluido del índice de 7 props apostables)
                </span>
              </div>
              <div className="num flex flex-wrap items-center gap-3 text-[11px]">
                <span className="text-sky-400">Act MAE: {minutesDiag.active.mae.toFixed(3)}</span>
                <span className="text-amber-300 font-semibold">Cand MAE: {minutesDiag.candidate.mae.toFixed(3)}</span>
                <span className="text-emerald-400 font-semibold">
                  Mejora: {fmtSigned(minutesDiag.comparison.improvement_mae_pct, 2, "%")}
                </span>
                <span className="text-[var(--text-secondary)]">
                  Bias: {fmtSigned(minutesDiag.active.bias, 2)} → {fmtSigned(minutesDiag.candidate.bias, 2)}
                </span>
                <span className="text-[var(--text-muted)]">
                  IC 95%: {fmtCi(minutesDiag.comparison.delta_mae_ci95, 3)}
                </span>
              </div>
            </div>
          )}

          {/* 5. Real Market Evaluation Block (Causal, H2H, Disagreements) */}
          {mkt && mkt.protocol && mkt.coverage && mkt.directional_accuracy && mkt.paper_trading_h2h && mkt.disagreements && (
            <div className="ui-card p-4 space-y-4">
              <div className="flex flex-wrap items-start justify-between gap-2 border-b border-[var(--border-hairline)] pb-3">
                <div className="space-y-1">
                  <div className="flex flex-wrap items-center gap-2">
                    <Scale className="h-4 w-4 text-amber-400" />
                    <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                      Evaluación Real contra el Mercado (Paper Trading Sombra H2H)
                    </h3>
                    {mkt.protocol.is_exploratory && (
                      <span className="rounded-full border border-amber-500/40 bg-amber-500/15 px-2 py-0.5 text-[10px] font-semibold text-amber-300">
                        Exploratorio (&lt; {mkt.protocol.exploratory_min_games} part. o &lt; {mkt.protocol.exploratory_min_decided_picks} picks)
                      </span>
                    )}
                  </div>
                  <p className="text-[11px] text-[var(--text-muted)]">
                    Corte causal estricto al momento de decisión (<code className="text-[var(--text-secondary)]">observed_at ≤ available_at ≤ prediction_cutoff &lt; tipoff</code>) · Umbrales de Edge fijos de producción · Cero cuotas estimadas (sin 1.87).
                  </p>
                </div>
                <div className="text-right text-[11px] num text-[var(--text-secondary)]">
                  <div>
                    Cobertura real:{" "}
                    <strong className="text-[var(--text-primary)]">
                      {mkt.coverage.matched_verified_rows} / {mkt.coverage.total_bettable_played_rows}
                    </strong>{" "}
                    ({fmtPct(mkt.coverage.coverage_pct, 1)})
                  </div>
                  <div className="text-[10px] text-[var(--text-muted)]">
                    {mkt.coverage.matched_games}/{mkt.coverage.total_games} partidos · {mkt.coverage.matched_player_games} jug-part.
                    {mkt.coverage.dnp_matched_void_picks > 0 ? ` · ${mkt.coverage.dnp_matched_void_picks} VOID DNP` : ""}
                  </div>
                </div>
              </div>

              {/* Coverage & Causal Exclusions Strip */}
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-2 text-[11px]">
                <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[var(--text-secondary)]">
                  <span>
                    Exclusiones ({mkt.coverage.total_bettable_played_rows - mkt.coverage.matched_verified_rows}):
                  </span>
                  <span className="num">Sin oferta: {mkt.coverage.exclusions.no_market_line_for_stat}</span>
                  <span className="num">Post-decisión: {mkt.coverage.exclusions.odds_available_after_decision_cutoff}</span>
                  <span className="num">Sin disponibilidad: {mkt.coverage.exclusions.odds_missing_availability_marker}</span>
                  <span className="num">Un lado/incompleta: {mkt.coverage.exclusions.single_sided_or_incomplete_odds}</span>
                  <span className="num">Identidad/evento ambiguo: {mkt.coverage.exclusions.ambiguous_player_or_event_identity}</span>
                </div>
                {Object.keys(mkt.coverage?.by_bookmaker ?? {}).length > 0 && (
                  <div className="num text-[10px] text-[var(--text-muted)]">
                    Books:{" "}
                    {Object.entries(mkt.coverage?.by_bookmaker ?? {})
                      .map(([bm, n]) => `${bm}:${n}`)
                      .join(" · ")}
                  </div>
                )}
              </div>

              {mkt.coverage.matched_verified_rows === 0 && mkt.paper_trading_h2h.active.picks === 0 && mkt.paper_trading_h2h.candidate.picks === 0 ? (
                <div className="py-6 text-center text-xs text-[var(--text-muted)]">
                  Todavía no hay observaciones apostables emparejadas con cuotas pre-decisión verificadas en DuckDB.
                </div>
              ) : (
                <>
                  {/* Directional Accuracy vs Paper Trading H2H */}
                  <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
                    {/* Directional Accuracy */}
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)]/60 p-3 space-y-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <div>
                          <h4 className="text-xs font-semibold text-[var(--text-primary)]">
                            Acierto Direccional (Todas las líneas reales)
                          </h4>
                          <p className="text-[10px] text-[var(--text-muted)]">
                            Lado correcto OVER/UNDER sin exigir Edge mínimo ({mkt.directional_accuracy.n_non_push} no-push · {mkt.directional_accuracy.pushes} push)
                          </p>
                        </div>
                        <span className="num text-[11px] text-[var(--text-secondary)]">
                          {mkt.directional_accuracy.n_games} part.
                        </span>
                      </div>
                      <div className="grid grid-cols-3 gap-2 num text-xs">
                        <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-2">
                          <div className="text-[10px] text-[var(--text-muted)]">Activo</div>
                          <div className="text-base font-bold text-sky-400">
                            {fmtPct(mkt.directional_accuracy.active_acc_pct, 1)}
                          </div>
                          <div className="text-[9px] text-[var(--text-muted)]">
                            {mkt.directional_accuracy.active_correct}/{mkt.directional_accuracy.n_non_push} ·{" "}
                            {fmtCi(mkt.directional_accuracy.active_acc_pct_ci95, 1, "%")}
                          </div>
                        </div>
                        <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-2">
                          <div className="text-[10px] text-[var(--text-muted)]">Sombra</div>
                          <div className="text-base font-bold text-amber-300">
                            {fmtPct(mkt.directional_accuracy.candidate_acc_pct, 1)}
                          </div>
                          <div className="text-[9px] text-[var(--text-muted)]">
                            {mkt.directional_accuracy.candidate_correct}/{mkt.directional_accuracy.n_non_push} ·{" "}
                            {fmtCi(mkt.directional_accuracy.candidate_acc_pct_ci95, 1, "%")}
                          </div>
                        </div>
                        <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-2">
                          <div className="text-[10px] text-[var(--text-muted)]">Δ (Sombra − Act)</div>
                          <div
                            className={cn(
                              "text-base font-bold",
                              (mkt.directional_accuracy.delta_acc_pct ?? 0) > 0
                                ? "text-emerald-400"
                                : (mkt.directional_accuracy.delta_acc_pct ?? 0) < 0
                                ? "text-rose-400"
                                : "text-[var(--text-primary)]"
                            )}
                          >
                            {fmtSigned(mkt.directional_accuracy.delta_acc_pct, 2, "%")}
                          </div>
                          <div className="text-[9px] text-[var(--text-muted)]">
                            IC 95%: {fmtCi(mkt.directional_accuracy.delta_acc_pct_ci95, 2, "%")}
                          </div>
                        </div>
                      </div>
                    </div>

                    {/* Paper Trading H2H */}
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)]/60 p-3 space-y-2.5">
                      <div className="flex items-center justify-between gap-2">
                        <div>
                          <h4 className="text-xs font-semibold text-[var(--text-primary)]">
                            Paper Trading Sombra H2H (Edge ≥ umbral fijo, 1u)
                          </h4>
                          <p className="text-[10px] text-[var(--text-muted)]">
                            Mismas líneas, cuotas reales y umbrales de producción para ambos modelos
                          </p>
                        </div>
                        <span className="num text-[11px] text-[var(--text-secondary)]">
                          {mkt.paper_trading_h2h.comparison.n_games} part.
                        </span>
                      </div>
                      <div className="grid grid-cols-1 gap-2 sm:grid-cols-2">
                        <PicksSummaryBox
                          title="Activo (Legacy)"
                          accentClass="text-sky-400"
                          summary={mkt.paper_trading_h2h.active}
                        />
                        <PicksSummaryBox
                          title="Sombra (Candidato)"
                          accentClass="text-amber-300"
                          summary={mkt.paper_trading_h2h.candidate}
                        />
                      </div>
                      <div className="num flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1.5 text-[11px]">
                        <span>
                          Δ WR:{" "}
                          <strong className={(mkt.paper_trading_h2h.comparison.delta_win_rate_pct ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"}>
                            {fmtSigned(mkt.paper_trading_h2h.comparison.delta_win_rate_pct, 2, "%")}
                          </strong>{" "}
                          <span className="text-[10px] text-[var(--text-muted)]">
                            {fmtCi(mkt.paper_trading_h2h.comparison.delta_win_rate_pct_ci95, 1, "%")}
                          </span>
                        </span>
                        <span>
                          Δ ROI:{" "}
                          <strong className={(mkt.paper_trading_h2h.comparison.delta_roi_pct ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"}>
                            {fmtSigned(mkt.paper_trading_h2h.comparison.delta_roi_pct, 2, "%")}
                          </strong>{" "}
                          <span className="text-[10px] text-[var(--text-muted)]">
                            {fmtCi(mkt.paper_trading_h2h.comparison.delta_roi_pct_ci95, 1, "%")}
                          </span>
                        </span>
                        <span>
                          Δ Unid.:{" "}
                          <strong className={mkt.paper_trading_h2h.comparison.delta_net_units >= 0 ? "text-emerald-400" : "text-rose-400"}>
                            {fmtSigned(mkt.paper_trading_h2h.comparison.delta_net_units, 2, "u")}
                          </strong>{" "}
                          <span className="text-[10px] text-[var(--text-muted)]">
                            {fmtCi(mkt.paper_trading_h2h.comparison.delta_net_units_ci95, 2, "u")}
                          </span>
                        </span>
                      </div>
                    </div>
                  </div>

                  {/* Separated Disagreement Buckets */}
                  <div className="space-y-2">
                    <div className="flex flex-wrap items-center justify-between gap-2">
                      <h4 className="text-xs font-semibold text-[var(--text-secondary)]">
                        Desacuerdos Separados (Lados opuestos vs Abstención selectiva)
                      </h4>
                      <span className="num text-[11px] text-[var(--text-muted)]">
                        Acuerdo en mismo lado (ambos disparan pick):{" "}
                        {mkt.disagreements.both_same_side_picks.n} picks (
                        {mkt.disagreements.both_same_side_picks.summary.wins}-
                        {mkt.disagreements.both_same_side_picks.summary.losses} ·{" "}
                        {fmtPct(mkt.disagreements.both_same_side_picks.summary.win_rate_pct, 1)} ·{" "}
                        {fmtSigned(mkt.disagreements.both_same_side_picks.summary.net_units, 2, "u")})
                      </span>
                    </div>

                    <div className="grid grid-cols-1 gap-3 md:grid-cols-2 xl:grid-cols-4">
                      {/* 1. Opposite sides all lines */}
                      <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-3 space-y-1.5 text-xs">
                        <div className="flex items-center justify-between">
                          <span className="font-semibold text-purple-300">Lados opuestos (todas)</span>
                          <span className="num text-[10px] text-[var(--text-muted)]">
                            {mkt.disagreements.opposite_sides_all_lines.n} ({mkt.disagreements.opposite_sides_all_lines.n_games} part.)
                          </span>
                        </div>
                        <div className="num text-[11px] space-y-0.5">
                          <div>Act: {fmtPct(mkt.disagreements.opposite_sides_all_lines.active_acc_pct, 1)} ({mkt.disagreements.opposite_sides_all_lines.active_correct}/{mkt.disagreements.opposite_sides_all_lines.n_non_push})</div>
                          <div className="font-semibold text-amber-300">
                            Cand: {fmtPct(mkt.disagreements.opposite_sides_all_lines.candidate_acc_pct, 1)} ({mkt.disagreements.opposite_sides_all_lines.candidate_correct}/{mkt.disagreements.opposite_sides_all_lines.n_non_push})
                          </div>
                          <div className="text-[10px] text-[var(--text-muted)]">
                            Δ: {fmtSigned(mkt.disagreements.opposite_sides_all_lines.delta_acc_pct, 1, "%")} ·{" "}
                            {fmtCi(mkt.disagreements.opposite_sides_all_lines.delta_acc_pct_ci95, 1, "%")}
                          </div>
                        </div>
                      </div>

                      {/* 2. Opposite sides picks */}
                      <div className="rounded-lg border border-amber-500/30 bg-amber-500/5 p-3 space-y-1.5 text-xs">
                        <div className="flex items-center justify-between">
                          <span className="font-semibold text-amber-300">Choque de Picks (Edge)</span>
                          <span className="num text-[10px] text-[var(--text-muted)]">
                            {mkt.disagreements.opposite_sides_picks.n} ({mkt.disagreements.opposite_sides_picks.n_games} part.)
                          </span>
                        </div>
                        <div className="num text-[11px] space-y-0.5">
                          <div>
                            Act: {mkt.disagreements.opposite_sides_picks.active.wins}-{mkt.disagreements.opposite_sides_picks.active.losses} ·{" "}
                            {fmtSigned(mkt.disagreements.opposite_sides_picks.active.net_units, 2, "u")} ({fmtSigned(mkt.disagreements.opposite_sides_picks.active.roi_pct, 1, "%")})
                          </div>
                          <div className="font-semibold text-emerald-400">
                            Cand: {mkt.disagreements.opposite_sides_picks.candidate.wins}-{mkt.disagreements.opposite_sides_picks.candidate.losses} ·{" "}
                            {fmtSigned(mkt.disagreements.opposite_sides_picks.candidate.net_units, 2, "u")} ({fmtSigned(mkt.disagreements.opposite_sides_picks.candidate.roi_pct, 1, "%")})
                          </div>
                          <div className="text-[10px] text-[var(--text-muted)]">
                            Δ Unid: {fmtSigned(mkt.disagreements.opposite_sides_picks.comparison.delta_net_units, 2, "u")} ·{" "}
                            {fmtCi(mkt.disagreements.opposite_sides_picks.comparison.delta_net_units_ci95, 2, "u")}
                          </div>
                        </div>
                      </div>

                      {/* 3. Only Candidate fires pick */}
                      <PicksSummaryBox
                        title={`Solo Sombra (${mkt.disagreements.only_candidate_picks.n})`}
                        accentClass="text-emerald-400"
                        summary={mkt.disagreements.only_candidate_picks.candidate}
                      />

                      {/* 4. Only Active fires pick */}
                      <PicksSummaryBox
                        title={`Solo Activo (${mkt.disagreements.only_active_picks.n})`}
                        accentClass="text-sky-400"
                        summary={mkt.disagreements.only_active_picks.active}
                      />
                    </div>
                  </div>

                  {/* Per-Bettable Stat Market Breakdown Table */}
                  <div className="overflow-x-auto rounded-lg border border-[var(--border-hairline)]">
                    <table className="w-full text-left text-xs">
                      <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-subtle)]/70 text-[10px] uppercase text-[var(--text-muted)]">
                        <tr>
                          <th className="px-3 py-2">Stat</th>
                          <th className="px-2 py-2 text-right">Con línea / Cobert.</th>
                          <th className="px-2 py-2 text-right">MAE Mercado (Act / Cand)</th>
                          <th className="px-2 py-2 text-right">Bias Mercado</th>
                          <th className="px-2 py-2 text-right">Direccional (Act / Cand / Δ)</th>
                          <th className="px-2 py-2 text-right">Picks Activo</th>
                          <th className="px-3 py-2 text-right">Picks Sombra</th>
                        </tr>
                      </thead>
                      <tbody className="divide-y divide-[var(--border-hairline)] num">
                        {(mkt.by_stat ?? []).map((row) => (
                          <tr key={row.stat} className="hover:bg-white/[0.02]">
                            <td className="px-3 py-2 font-sans font-semibold uppercase text-[var(--text-primary)]">
                              {row.stat}
                            </td>
                            <td className="px-2 py-2 text-right text-[var(--text-secondary)]">
                              {row.n_with_line}/{row.n_played_total} ({fmtPct(row.line_coverage_pct, 0)})
                            </td>
                            <td className="px-2 py-2 text-right">
                              {row.mae_active !== null && row.mae_candidate !== null ? (
                                <span>
                                  <span className="text-sky-400">{row.mae_active.toFixed(2)}</span> /{" "}
                                  <span className="text-amber-300 font-semibold">{row.mae_candidate.toFixed(2)}</span>{" "}
                                  <span className={(row.improvement_mae_pct ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"}>
                                    ({fmtSigned(row.improvement_mae_pct, 1, "%")})
                                  </span>
                                </span>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td className="px-2 py-2 text-right text-[var(--text-secondary)]">
                              {row.bias_active !== null && row.bias_candidate !== null
                                ? `${fmtSigned(row.bias_active, 2)} / ${fmtSigned(row.bias_candidate, 2)}`
                                : "—"}
                            </td>
                            <td className="px-2 py-2 text-right">
                              {row.directional_active_pct !== null ? (
                                <span>
                                  {fmtPct(row.directional_active_pct, 1)} / {fmtPct(row.directional_candidate_pct, 1)}{" "}
                                  <span className={(row.delta_directional_pct ?? 0) >= 0 ? "text-emerald-400" : "text-rose-400"}>
                                    ({fmtSigned(row.delta_directional_pct, 1, "%")})
                                  </span>
                                </span>
                              ) : (
                                "—"
                              )}
                            </td>
                            <td className="px-2 py-2 text-right text-[11px] text-[var(--text-secondary)]">
                              {row.active_picks.picks > 0
                                ? `${row.active_picks.wins}-${row.active_picks.losses} (${fmtPct(row.active_picks.win_rate_pct, 0)} · ${fmtSigned(row.active_picks.net_units, 2, "u")})`
                                : "0 picks"}
                            </td>
                            <td className="px-3 py-2 text-right text-[11px] text-[var(--text-primary)]">
                              {row.candidate_picks.picks > 0
                                ? `${row.candidate_picks.wins}-${row.candidate_picks.losses} (${fmtPct(row.candidate_picks.win_rate_pct, 0)} · ${fmtSigned(row.candidate_picks.net_units, 2, "u")})`
                                : "0 picks"}
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </>
              )}
            </div>
          )}

          {/* 6. Cumulative Temporal Evolution Chart */}
          <div className="ui-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Evolución Temporal del Error Acumulado
                </h3>
                <p className="text-[11px] text-[var(--text-muted)]">
                  Seguimiento cronológico acumulado por jornada NBA en la cohorte activa (pasá el cursor o tocá un punto)
                </p>
              </div>
              <div className="ui-pill-group text-[11px]">
                <button
                  type="button"
                  onClick={() => setChartMode("bettable_relative")}
                  className={cn(
                    "rounded px-2.5 py-1 font-medium cursor-pointer",
                    chartMode === "bettable_relative"
                      ? "bg-amber-500 text-slate-950 font-semibold"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  Mejora 7 props apostables (%)
                </button>
                <button
                  type="button"
                  onClick={() => setChartMode("stat_mae")}
                  className={cn(
                    "rounded px-2.5 py-1 font-medium cursor-pointer",
                    chartMode === "stat_mae"
                      ? "bg-amber-500 text-slate-950 font-semibold"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  MAE acumulado ({selectedStat.toUpperCase()})
                </button>
              </div>
            </div>

            <ShadowCumulativeChart
              mode={chartMode === "bettable_relative" && grade !== null && !hasBettableChart ? "core_relative" : chartMode}
              statLabel={selectedStat}
              statSeries={grade?.cumulative_evolution?.by_stat?.[selectedStat] ?? []}
              coreSeries={grade?.cumulative_evolution?.core_weighted_relative ?? []}
              bettableSeries={grade?.cumulative_evolution?.bettable_weighted_relative ?? []}
              practicalThresholdPct={practicalThr}
            />
          </div>

          {/* 7. Full Per-Stat Breakdown Table */}
          <div className="ui-card overflow-hidden">
            <div className="border-b border-[var(--border-hairline)] px-4 py-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Rendimiento Desglosado por Estadística ({visibleStats.length})
                </h3>
                <p className="text-[11px] text-[var(--text-muted)]">
                  Hacé clic en una fila para enfocar esa estadística en el detalle y gráfico acumulado.
                </p>
              </div>
              <button
                type="button"
                onClick={() => setShowAuxiliaryStats((v) => !v)}
                className={cn(
                  "inline-flex items-center gap-1.5 rounded-lg border px-2.5 py-1 text-[11px] font-medium cursor-pointer transition-colors",
                  showAuxiliaryStats
                    ? "border-amber-500/40 bg-amber-500/15 text-amber-300"
                    : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                <Eye className="h-3.5 w-3.5" />
                {showAuxiliaryStats
                  ? "Ocultar auxiliares (MIN, STL, BLK, TOV, PF, FGA, FTM)"
                  : "Mostrar auxiliares (MIN, STL, BLK, TOV, PF, FGA, FTM)"}
              </button>
            </div>

            <div className="overflow-x-auto">
              <table className="w-full text-left text-xs">
                <thead className="border-b border-[var(--border-hairline)] bg-[var(--bg-subtle)]/50 text-[10px] uppercase text-[var(--text-muted)]">
                  <tr>
                    <th className="px-3 py-2.5">Stat</th>
                    <th className="px-2 py-2.5">Etapa</th>
                    <th className="px-2 py-2.5 text-right">N / Part.</th>
                    <th className="px-2 py-2.5 text-right">Act MAE</th>
                    <th className="px-2 py-2.5 text-right">Cand MAE</th>
                    <th className="px-2 py-2.5 text-right">Mejora %</th>
                    <th className="px-2 py-2.5 text-right">IC 95% Δ MAE</th>
                    <th className="px-2 py-2.5 text-right">Act / Cand RMSE</th>
                    <th className="px-2 py-2.5 text-right">Act / Cand Bias</th>
                    <th className="px-2 py-2.5 text-right">V-D-E</th>
                    <th className="px-2 py-2.5 text-right">p (Holm)</th>
                    <th className="px-3 py-2.5">Estado</th>
                  </tr>
                </thead>
                <tbody className="divide-y divide-[var(--border-hairline)]">
                  {visibleStats.length === 0 ? (
                    <tr>
                      <td colSpan={12} className="px-3 py-8 text-center text-[var(--text-muted)]">
                        {loadingGrade
                          ? "Calculando métricas comparativas y bootstrap por partido..."
                          : "Sin observaciones prospectivas resueltas para esta cohorte."}
                      </td>
                    </tr>
                  ) : (
                    visibleStats.map((item) => {
                      const isBet = item.is_bettable ?? BETTABLE_STAT_ORDER.includes(item.stat as (typeof BETTABLE_STAT_ORDER)[number]);
                      const effStatus = item.bettable_evaluation_status ?? item.evaluation_status;
                      const effStage = item.bettable_evaluation_stage ?? item.evaluation_stage;
                      const effHolm = item.p_value_holm_bettable ?? item.p_value_holm;
                      const sm = statusMeta(effStatus);
                      const stg = stageLabel(effStage);
                      const isSel = item.stat === selectedStat;
                      const impr = item.comparison?.improvement_mae_pct;
                      return (
                        <tr
                          key={item.stat}
                          onClick={() => {
                            setSelectedStat(item.stat);
                            setChartMode("stat_mae");
                          }}
                          className={cn(
                            "cursor-pointer transition-colors hover:bg-white/[0.03]",
                            isSel && "bg-amber-500/10"
                          )}
                        >
                          <td className="px-3 py-2">
                            <div className="flex items-center gap-1.5">
                              <span className="font-semibold uppercase text-[var(--text-primary)]">
                                {item.stat}
                              </span>
                              {isBet ? (
                                <span className="rounded bg-emerald-500/15 px-1 py-px text-[9px] font-semibold text-emerald-400">
                                  PROP
                                </span>
                              ) : (
                                <span className="rounded bg-slate-500/20 px-1 py-px text-[9px] font-medium text-[var(--text-muted)]">
                                  AUX
                                </span>
                              )}
                            </div>
                            <div className="font-mono text-[10px] text-[var(--text-muted)]">
                              {fmtMethod(item.policy_method)}
                            </div>
                          </td>
                          <td className="px-2 py-2">
                            <span className={cn("rounded-full border px-1.5 py-0.5 text-[10px]", stg.cls)}>
                              {stg.text}
                            </span>
                          </td>
                          <td className="px-2 py-2 text-right num text-[var(--text-secondary)]">
                            {item.n_paired} / {item.n_games}
                          </td>
                          <td className="px-2 py-2 text-right num text-sky-400">
                            {item.active ? item.active.mae.toFixed(3) : "—"}
                          </td>
                          <td className="px-2 py-2 text-right num font-semibold text-amber-300">
                            {item.candidate ? item.candidate.mae.toFixed(3) : "—"}
                          </td>
                          <td
                            className={cn(
                              "px-2 py-2 text-right num font-semibold",
                              impr !== null && impr !== undefined && impr >= practicalThr
                                ? "text-emerald-400"
                                : impr !== null && impr !== undefined && impr < 0
                                ? "text-rose-400"
                                : "text-[var(--text-secondary)]"
                            )}
                          >
                            {fmtSigned(impr, 2, "%")}
                          </td>
                          <td className="px-2 py-2 text-right num text-[11px] text-[var(--text-secondary)]">
                            {fmtCi(item.comparison?.delta_mae_ci95, 3)}
                          </td>
                          <td className="px-2 py-2 text-right num text-[11px] text-[var(--text-secondary)]">
                            {item.active && item.candidate
                              ? `${item.active.rmse.toFixed(2)} / ${item.candidate.rmse.toFixed(2)}`
                              : "—"}
                          </td>
                          <td className="px-2 py-2 text-right num text-[11px] text-[var(--text-secondary)]">
                            {item.active && item.candidate
                              ? `${fmtSigned(item.active.bias, 2)} / ${fmtSigned(item.candidate.bias, 2)}`
                              : "—"}
                          </td>
                          <td className="px-2 py-2 text-right num text-[11px]">
                            {item.head_to_head ? (
                              <span>
                                <span className="text-emerald-400">{item.head_to_head.candidate_wins}</span>-
                                <span className="text-rose-400">{item.head_to_head.active_wins}</span>-
                                <span className="text-[var(--text-muted)]">{item.head_to_head.ties}</span>
                              </span>
                            ) : (
                              "—"
                            )}
                          </td>
                          <td className="px-2 py-2 text-right num text-[11px] text-[var(--text-secondary)]">
                            {effHolm !== null && effHolm !== undefined ? effHolm.toFixed(3) : "—"}
                          </td>
                          <td className="px-3 py-2">
                            <span className={cn("inline-flex rounded-full border px-2 py-0.5 text-[10px] font-semibold whitespace-nowrap", sm.badgeClass)}>
                              {sm.label}
                            </span>
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </div>

          {/* 8. Over/Under Probabilities & Calibration + Capture Coverage by Date */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {/* Over/Under Calibration Card */}
            <div className="ui-card p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Probabilidades y Calibración Over/Under
                </h3>
                <span
                  className={cn(
                    "rounded-full border px-2 py-0.5 text-[10px] font-medium",
                    ouCal?.available
                      ? "border-emerald-500/35 bg-emerald-500/15 text-emerald-400"
                      : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-muted)]"
                  )}
                >
                  {ouCal?.available ? `Disponible (${ouCal.n_paired_binary ?? 0} obs.)` : "No disponible aún"}
                </span>
              </div>

              {ouCal?.available && ouCal.candidate && ouCal.active ? (
                <div className="space-y-3 text-xs">
                  <div className="grid grid-cols-3 gap-2">
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5">
                      <div className="text-[10px] text-[var(--text-muted)]">Brier Score (↓)</div>
                      <div className="num mt-1">
                        <div className="text-sky-400">Act: {ouCal.active.brier?.toFixed(4) ?? "—"}</div>
                        <div className="font-bold text-amber-300">Cand: {ouCal.candidate.brier?.toFixed(4) ?? "—"}</div>
                      </div>
                    </div>
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5">
                      <div className="text-[10px] text-[var(--text-muted)]">Log Loss (↓)</div>
                      <div className="num mt-1">
                        <div className="text-sky-400">Act: {ouCal.active.log_loss?.toFixed(4) ?? "—"}</div>
                        <div className="font-bold text-amber-300">Cand: {ouCal.candidate.log_loss?.toFixed(4) ?? "—"}</div>
                      </div>
                    </div>
                    <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-2.5">
                      <div className="text-[10px] text-[var(--text-muted)]">ECE 10-bin (↓)</div>
                      <div className="num mt-1">
                        <div className="text-sky-400">Act: {ouCal.active.ece_10bin?.toFixed(4) ?? "—"}</div>
                        <div className="font-bold text-amber-300">Cand: {ouCal.candidate.ece_10bin?.toFixed(4) ?? "—"}</div>
                      </div>
                    </div>
                  </div>
                  <div className="num text-[11px] text-[var(--text-secondary)]">
                    Δ Brier (Cand − Act): {fmtSigned(ouCal.delta_brier_candidate_minus_active, 4)} · IC 95% (por partido):{" "}
                    {fmtCi(ouCal.delta_brier_ci95, 4)}
                  </div>
                </div>
              ) : (
                <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-3 text-xs text-[var(--text-secondary)] space-y-1.5">
                  <p>
                    {ouCal?.note ??
                      "Los modelos puntuales actuales no emiten probabilidades Over/Under prospectivas. No se sintetizan probabilidades heurísticas."}
                  </p>
                  <p className="text-[11px] text-[var(--text-muted)]">
                    Próximo paso independiente (Fase B): conectar{" "}
                    <span className="font-mono text-[var(--text-primary)]">lgbm-v1-prob-phase17-20261123</span> con
                    líneas prepartido verificadas para medir Brier Score, Log Loss y ECE sobre la misma muestra.
                  </p>
                </div>
              )}
            </div>

            {/* Capture Coverage by Date Card */}
            <div className="ui-card p-4 space-y-3">
              <div className="flex items-center justify-between gap-2">
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Cobertura de Capturas por Jornada
                </h3>
                <span className="num text-[11px] text-[var(--text-muted)]">
                  Resolución fail-closed · sin mutar historial
                </span>
              </div>
              {coverage && (coverage.by_date?.length ?? 0) > 0 ? (
                <div className="overflow-x-auto">
                  <table className="w-full text-left text-xs">
                    <thead className="border-b border-[var(--border-hairline)] text-[10px] uppercase text-[var(--text-muted)]">
                      <tr>
                        <th className="py-1.5 pr-2">Fecha</th>
                        <th className="py-1.5 px-2 text-right">Capturados</th>
                        <th className="py-1.5 px-2 text-right">Oficiales DB</th>
                        <th className="py-1.5 px-2 text-right">Omitidos</th>
                        <th className="py-1.5 pl-2 text-right">Cobertura</th>
                      </tr>
                    </thead>
                    <tbody className="divide-y divide-[var(--border-hairline)]">
                      {coverage.by_date.map((d) => (
                        <tr key={d.game_date}>
                          <td className="py-1.5 pr-2 num text-[var(--text-primary)]">{d.game_date}</td>
                          <td className="py-1.5 px-2 text-right num text-[var(--text-secondary)]">{d.captured_games}</td>
                          <td className="py-1.5 px-2 text-right num text-[var(--text-secondary)]">
                            {d.status === "pending_date" ? "Pend." : d.official_games_in_db}
                          </td>
                          <td className="py-1.5 px-2 text-right num text-[var(--text-secondary)]">
                            {d.status === "pending_date" ? "—" : d.missed_games}
                          </td>
                          <td className="py-1.5 pl-2 text-right num font-semibold">
                            {d.coverage_pct !== null ? (
                              <span className={d.coverage_pct >= 90 ? "text-emerald-400" : "text-amber-300"}>
                                {d.coverage_pct.toFixed(1)}%
                              </span>
                            ) : (
                              <span className="text-amber-300">Pendiente</span>
                            )}
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="py-4 text-center text-xs text-[var(--text-muted)]">
                  Sin jornadas prospectivas registradas aún.
                </div>
              )}
            </div>
          </div>
        </div>
      ) : (
        /* Individual Prediction Inspection Tab */
        <div className="space-y-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="flex flex-wrap items-center gap-1.5">
              {INSPECT_STATS.map((opt) => (
                <button
                  key={opt}
                  type="button"
                  onClick={() => setInspectStat(opt)}
                  className={
                    inspectStat === opt
                      ? "rounded-lg bg-amber-500 px-2.5 py-1 text-xs font-semibold uppercase text-slate-950 cursor-pointer"
                      : "rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1 text-xs uppercase text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
                  }
                >
                  {opt}
                </button>
              ))}
            </div>

            <div className="flex flex-wrap items-center gap-3 text-xs text-[var(--text-secondary)]">
              <select
                aria-label="Fecha de inspección"
                value={inspectDate}
                onChange={(e) => {
                  setInspectDateTouched(true);
                  setInspectDate(e.target.value);
                }}
                className="ui-select text-xs num"
              >
                <option value="ALL">Todas las fechas ({availableDates.length})</option>
                {activeDate && !availableDates.includes(activeDate) && (
                  <option value={activeDate}>{activeDate} (sin capturas)</option>
                )}
                {availableDates.map((d) => (
                  <option key={d} value={d}>
                    {d}
                  </option>
                ))}
              </select>

              <label className="inline-flex items-center gap-1.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={onlyWithLine}
                  onChange={(e) => setOnlyWithLine(e.target.checked)}
                  className="accent-amber-500"
                />
                Solo con línea real
              </label>

              <label className="inline-flex items-center gap-1.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={disagreementsOnly}
                  onChange={(e) => setDisagreementsOnly(e.target.checked)}
                  className="accent-amber-500"
                />
                Solo desacuerdos
              </label>

              <label className="inline-flex items-center gap-1.5 cursor-pointer select-none">
                <input
                  type="checkbox"
                  checked={prospectiveOnly}
                  onChange={(e) => setProspectiveOnly(e.target.checked)}
                  className="accent-amber-500"
                />
                Solo prospectivas
              </label>
            </div>
          </div>

          <div className="overflow-x-auto rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-panel)]">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-hairline)] text-[11px] uppercase text-[var(--text-muted)]">
                <tr>
                  <th className="px-3 py-2.5">Jugador</th>
                  <th className="px-2 py-2.5">Partido</th>
                  <th className="px-2 py-2.5">Stat</th>
                  <th className="px-2 py-2.5 text-right">Activa</th>
                  <th className="px-2 py-2.5 text-right">Candidata</th>
                  <th className="px-2 py-2.5 text-right">Línea / Book</th>
                  <th className="px-2 py-2.5">Lado Act / Cand</th>
                  <th className="px-2 py-2.5">Desacuerdo</th>
                  <th className="px-2 py-2.5 text-right">Real / O/U</th>
                  <th className="px-2 py-2.5 text-right">MAE Gan.</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)]">
                {rows.length === 0 ? (
                  <tr>
                    <td colSpan={10} className="px-3 py-8 text-center text-[var(--text-muted)]">
                      {loadingRows
                        ? "Cargando predicciones individuales..."
                        : "Sin capturas sombra que coincidan con los filtros elegidos."}
                    </td>
                  </tr>
                ) : (
                  rows.map((r) => {
                    const errAct =
                      r.actual_value !== null && r.active_value !== null
                        ? Math.abs(r.active_value - r.actual_value)
                        : null;
                    const errCand =
                      r.actual_value !== null ? Math.abs(r.candidate_value - r.actual_value) : null;
                    let winner = "—";
                    let winnerCls = "text-[var(--text-muted)]";
                    if (errAct !== null && errCand !== null) {
                      if (errCand < errAct - 1e-9) {
                        winner = "Sombra";
                        winnerCls = "text-emerald-400 font-semibold";
                      } else if (errCand > errAct + 1e-9) {
                        winner = "Activo";
                        winnerCls = "text-sky-400 font-semibold";
                      } else {
                        winner = "Empate";
                        winnerCls = "text-[var(--text-secondary)]";
                      }
                    }
                    const dMeta = disagreementMeta(r.disagreement_type);
                    return (
                      <tr key={`${r.run_id}-${r.player_id}-${r.stat}`} className="hover:bg-white/[0.02]">
                        <td className="px-3 py-2 font-medium text-[var(--text-primary)]">
                          <button
                            type="button"
                            onClick={() =>
                              onOpenPlayer?.({
                                playerId: r.player_id,
                                playerName: r.player_name,
                                preferredStat: r.stat,
                              })
                            }
                            className="text-left hover:text-amber-400 transition-colors cursor-pointer"
                          >
                            {r.player_name}
                          </button>
                          <div className="font-mono text-[9px] text-[var(--text-muted)]">
                            {r.prospective_eligible ? "prosp." : "excl."} · {fmtMethod(r.method)}
                          </div>
                        </td>
                        <td className="px-2 py-2 text-[var(--text-secondary)]">
                          {r.team_abbreviation ?? "?"} vs {r.opponent_abbreviation ?? "?"} ({r.game_date})
                        </td>
                        <td className="px-2 py-2 uppercase font-semibold">{r.stat}</td>
                        <td className="px-2 py-2 text-right num">
                          {r.active_value !== null ? r.active_value.toFixed(2) : "—"}
                        </td>
                        <td className="px-2 py-2 text-right num text-amber-300 font-semibold">
                          {r.candidate_value.toFixed(2)}
                        </td>
                        <td className="px-2 py-2 text-right num">
                          {r.market_line !== null && r.market_line !== undefined ? (
                            <div>
                              <span className="font-semibold text-[var(--text-primary)]">{r.market_line.toFixed(1)}</span>
                              <div className="text-[9px] text-[var(--text-muted)]">
                                {r.market_bookmaker} ({r.market_over_odds?.toFixed(2)} / {r.market_under_odds?.toFixed(2)})
                              </div>
                            </div>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td className="px-2 py-2 num text-[11px]">
                          {r.market_line !== null && r.market_line !== undefined ? (
                            <div className="space-y-0.5">
                              <div className="text-sky-400">
                                A: {r.active_side ?? "—"} ({fmtSigned(r.active_edge, 1)})
                                {r.active_fires_pick ? " ★" : ""}
                              </div>
                              <div className="text-amber-300">
                                S: {r.candidate_side ?? "—"} ({fmtSigned(r.candidate_edge, 1)})
                                {r.candidate_fires_pick ? " ★" : ""}
                              </div>
                            </div>
                          ) : (
                            "—"
                          )}
                        </td>
                        <td className="px-2 py-2">
                          <span className={cn("inline-flex rounded border px-1.5 py-0.5 text-[10px] font-medium", dMeta.cls)}>
                            {dMeta.label}
                          </span>
                        </td>
                        <td className="px-2 py-2 text-right num">
                          <span className="font-semibold text-emerald-400">
                            {r.actual_value !== null
                              ? r.actual_value.toFixed(1)
                              : r.market_ou_winner === "VOID"
                              ? "DNP"
                              : "Pend."}
                          </span>
                          {r.market_ou_winner && (
                            <div className="text-[9px] font-semibold text-[var(--text-secondary)]">
                              {r.market_ou_winner}
                            </div>
                          )}
                        </td>
                        <td className={cn("px-2 py-2 text-right", winnerCls)}>{winner}</td>
                      </tr>
                    );
                  })
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
