import { useCallback, useEffect, useMemo, useState } from "react";
import {
  Activity,
  AlertTriangle,
  BarChart3,
  CheckCircle2,
  FlaskConical,
  HelpCircle,
  Loader2,
  RefreshCw,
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
  type ShadowComparisonRow,
  type ShadowEvaluationStage,
  type ShadowEvaluationStatus,
  type ShadowGradeResponse,
} from "@/lib/api";
import { ShadowCumulativeChart } from "@/components/ShadowCumulativeChart";
import type { OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import { cn } from "@/lib/utils";

const STAT_ORDER = [
  "pts",
  "min",
  "reb",
  "ast",
  "pra",
  "pr",
  "pa",
  "ra",
  "stl",
  "blk",
  "tov",
  "pf",
  "fga",
  "ftm",
] as const;

const INSPECT_STATS = ["pts", "min", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov"] as const;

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

function stageLabel(stage: ShadowEvaluationStage | undefined): { text: string; cls: string } {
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

function fmtCi(ci: [number, number] | null | undefined, digits = 3, suffix = ""): string {
  if (!ci) return "N/D (<2 part.)";
  return `[${fmtSigned(ci[0], digits, suffix)}, ${fmtSigned(ci[1], digits, suffix)}]`;
}

function fmtMethod(method: string | null | undefined): string {
  if (!method) return "—";
  if (method === "derived_sum_of_components") return "compuesto";
  return method;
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
  const [selectedStat, setSelectedStat] = useState<string>("pts");
  const [chartMode, setChartMode] = useState<"core_relative" | "stat_mae">("core_relative");
  const [inspectStat, setInspectStat] = useState<string>("pts");
  const [prospectiveOnly, setProspectiveOnly] = useState<boolean>(true);
  const [selectedCohortKey, setSelectedCohortKey] = useState<string>("");

  const [registry, setRegistry] = useState<ModelRegistrySummary | null>(null);
  const [grade, setGrade] = useState<ShadowGradeResponse | null>(null);
  const [rows, setRows] = useState<ShadowComparisonRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [capturing, setCapturing] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [captureNotice, setCaptureNotice] = useState<string | null>(null);

  const parsedCohort = useMemo(() => {
    if (!selectedCohortKey) return { activeModelId: undefined, rotationPolicy: undefined };
    const [activeModelId, rotationPolicy] = selectedCohortKey.split("|");
    return { activeModelId, rotationPolicy };
  }, [selectedCohortKey]);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [reg, grd, cmp] = await Promise.all([
        fetchModelRegistry(),
        fetchShadowGrade({
          activeModelId: parsedCohort.activeModelId,
          rotationPolicy: parsedCohort.rotationPolicy,
        }),
        fetchShadowComparisons({
          gameDate: activeDate,
          stat: inspectStat,
          prospectiveOnly,
          limit: 150,
        }),
      ]);
      setRegistry(reg);
      setGrade(grd);
      setRows(cmp.rows ?? []);
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo cargar la evaluación sombra.");
    } finally {
      setLoading(false);
    }
  }, [activeDate, inspectStat, parsedCohort.activeModelId, parsedCohort.rotationPolicy, prospectiveOnly]);

  useEffect(() => {
    void loadData();
  }, [loadData, syncVersion]);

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
      await loadData();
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

  const focusedStat: ShadowByStatItem | null =
    grade?.by_stat?.[selectedStat] ?? orderedStats[0] ?? null;

  const evalBlock = grade?.evaluation;
  const formalMeta = statusMeta(evalBlock?.status);
  const FormalIcon = formalMeta.Icon;
  const formalStage = stageLabel(evalBlock?.formal_stage);
  const exploratoryMeta = statusMeta(evalBlock?.exploratory_status);

  const counts = grade?.counts;
  const predCounts = counts?.predictions;
  const progress = grade?.progress;
  const coverage = grade?.capture_coverage;
  const protocol = grade?.protocol;
  const experiment = grade?.experiment;
  const ouCal = grade?.over_under_calibration;
  const obs = grade?.capture_observability;
  const practicalThr = protocol?.min_practical_mae_improvement_pct ?? 2.0;

  const coreH2H = evalBlock?.core_head_to_head;
  const coreTotal = coreH2H?.n_paired ?? 0;
  const coreWinPct = coreTotal > 0 ? ((coreH2H?.candidate_wins ?? 0) / coreTotal) * 100 : 0;
  const coreTiePct = coreTotal > 0 ? ((coreH2H?.ties ?? 0) / coreTotal) * 100 : 0;
  const coreLossPct = coreTotal > 0 ? ((coreH2H?.active_wins ?? 0) / coreTotal) * 100 : 0;

  const statH2H = focusedStat?.head_to_head;
  const statTotal = focusedStat?.n_paired ?? 0;
  const statWinPct = statTotal > 0 ? ((statH2H?.candidate_wins ?? 0) / statTotal) * 100 : 0;
  const statTiePct = statTotal > 0 ? ((statH2H?.ties ?? 0) / statTotal) * 100 : 0;
  const statLossPct = statTotal > 0 ? ((statH2H?.active_wins ?? 0) / statTotal) * 100 : 0;

  return (
    <div className="space-y-4 pb-20 sm:pb-8">
      {/* 1. Experiment identity & non-promotion guardrail banner */}
      <div className="rounded-xl border border-amber-500/35 bg-amber-500/10 p-3.5 text-xs flex flex-col gap-2.5 sm:flex-row sm:items-start sm:justify-between">
        <div className="flex items-start gap-2.5">
          <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400 mt-0.5" />
          <div className="space-y-1">
            <div className="font-semibold text-amber-300">
              Evaluación Prospectiva Sombra ({protocol?.version ?? "shadow-eval-v1"}) — Sin autopromoción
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
              <span>Muestra idéntica, corte prepartido estricto, modelo activo intacto</span>
            </div>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-2 shrink-0">
          {experiment && experiment.available_experiments.length > 1 && (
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
            onClick={() => void loadData()}
            className="inline-flex items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3 py-1.5 text-xs font-medium text-[var(--text-primary)] hover:opacity-90 disabled:opacity-50 cursor-pointer"
          >
            <RefreshCw className={loading ? "h-3.5 w-3.5 animate-spin" : "h-3.5 w-3.5"} />
            Actualizar
          </button>
        </div>
      </div>

      {/* Sub-tabs: Evaluation Dashboard vs Individual Inspection */}
      <div className="flex flex-wrap items-center justify-between gap-2">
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
                    Estado formal: {formalMeta.label}
                  </span>
                  <span className={cn("rounded-full border px-2 py-0.5 text-[11px] font-medium", formalStage.cls)}>
                    Etapa: {formalStage.text}
                  </span>
                  {evalBlock && !evalBlock.is_formal_ready && (
                    <span
                      className={cn(
                        "rounded-full border px-2 py-0.5 text-[11px] font-medium",
                        exploratoryMeta.badgeClass
                      )}
                    >
                      Seguimiento exploratorio diario: {exploratoryMeta.label}
                    </span>
                  )}
                </div>
                <p className="text-xs text-[var(--text-secondary)]">
                  Bootstrap emparejado por partido ({protocol?.bootstrap_replicas ?? 2000} réplicas, semilla{" "}
                  <span className="num">{protocol?.bootstrap_seed ?? 20261204}</span>, IC 95%) · Control Holm-Bonferroni
                  en 8 stats core · Umbral práctico MAE:{" "}
                  <span className="num font-semibold text-[var(--text-primary)]">
                    ≥ {practicalThr.toFixed(1)}%
                  </span>
                  .
                </p>
              </div>
              <div className="text-right text-[11px] text-[var(--text-muted)]">
                <div>Preliminar por stat: ≥ {protocol?.preliminary_stat_threshold.min_games ?? 10} part. / {protocol?.preliminary_stat_threshold.min_paired_rows ?? 100} obs.</div>
                <div>Formal por stat: ≥ {protocol?.formal_stat_threshold.min_games ?? 30} part. / {protocol?.formal_stat_threshold.min_paired_rows ?? 300} obs.</div>
              </div>
            </div>

            {/* Dual protocol progress bars */}
            <div className="grid grid-cols-1 gap-3 sm:grid-cols-3 pt-1">
              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)]/85 p-2.5 space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="text-[var(--text-secondary)]">Jornadas consecutivas NBA</span>
                  <span className="num font-semibold text-[var(--text-primary)]">
                    {progress?.consecutive_nba_dates ?? 0} / {protocol?.global_formal_threshold.min_consecutive_dates ?? 14}
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div
                    className="h-full rounded-full bg-amber-400 transition-all"
                    style={{ width: `${Math.min(100, progress?.consecutive_dates_pct ?? 0)}%` }}
                  />
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  Observadas distintas: {progress?.observed_distinct_dates ?? 0} jornadas
                </div>
              </div>

              <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)]/85 p-2.5 space-y-1.5">
                <div className="flex items-center justify-between text-[11px]">
                  <span className="text-[var(--text-secondary)]">Player-games evaluables</span>
                  <span className="num font-semibold text-[var(--text-primary)]">
                    {(counts?.evaluable_player_games ?? 0).toLocaleString()} /{" "}
                    {(protocol?.global_formal_threshold.target_player_game_rows ?? 2000).toLocaleString()}
                  </span>
                </div>
                <div className="h-1.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div
                    className="h-full rounded-full bg-emerald-400 transition-all"
                    style={{ width: `${Math.min(100, progress?.evaluable_rows_pct ?? 0)}%` }}
                  />
                </div>
                <div className="text-[10px] text-[var(--text-muted)]">
                  Jugados con boxscore: {counts?.played_player_games ?? grade?.strata_counts?.played ?? 0} · Ausentes/DNP:{" "}
                  {(grade?.strata_counts?.confirmed_dnp ?? 0) + (grade?.strata_counts?.unknown_absence ?? 0)}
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
              <div className="text-[11px] text-[var(--text-muted)]">Elegibles emparejadas</div>
              <div className="num mt-1 text-lg font-bold text-emerald-400">
                {(predCounts?.eligible_paired ?? 0).toLocaleString()}
              </div>
              <div className="text-[10px] text-[var(--text-secondary)]">
                {counts?.distinct_games_eligible ?? 0} partidos · mismo corte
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

          {/* 4. Weighted Core Relative Improvement + Focused Stat Head-to-Head */}
          <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
            {/* Core Weighted Relative Card */}
            <div className="ui-card p-4 space-y-3">
              <div className="flex items-start justify-between gap-2">
                <div>
                  <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                    Resumen Relativo Ponderado (8 Stats Core)
                  </h3>
                  <p className="text-[11px] text-[var(--text-muted)]">
                    Mejora relativa % por estadística con pesos explícitos (12,5% c/u · sin mezclar escalas)
                  </p>
                </div>
                <span className="num rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[11px] text-[var(--text-secondary)]">
                  {evalBlock?.weighted_core_relative.n_games ?? 0} partidos
                </span>
              </div>

              <div className="grid grid-cols-2 gap-3">
                <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">Mejora MAE relativa ponderada</div>
                  <div
                    className={cn(
                      "num mt-1 text-2xl font-bold",
                      (evalBlock?.weighted_core_relative.weighted_improvement_mae_pct ?? 0) >= practicalThr
                        ? "text-emerald-400"
                        : (evalBlock?.weighted_core_relative.weighted_improvement_mae_pct ?? 0) < 0
                        ? "text-rose-400"
                        : "text-amber-300"
                    )}
                  >
                    {fmtSigned(evalBlock?.weighted_core_relative.weighted_improvement_mae_pct, 2, "%")}
                  </div>
                  <div className="num mt-1 text-[11px] text-[var(--text-secondary)]">
                    IC 95%: {fmtCi(evalBlock?.weighted_core_relative.weighted_improvement_mae_pct_ci95, 2, "%")}
                  </div>
                </div>

                <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-3">
                  <div className="text-[11px] text-[var(--text-muted)]">Victorias / Derrotas / Empates (Core)</div>
                  <div className="num mt-1 text-lg font-bold text-[var(--text-primary)]">
                    <span className="text-emerald-400">{coreH2H?.candidate_wins ?? 0}V</span>
                    {" · "}
                    <span className="text-rose-400">{coreH2H?.active_wins ?? 0}D</span>
                    {" · "}
                    <span className="text-[var(--text-muted)]">{coreH2H?.ties ?? 0}E</span>
                  </div>
                  <div className="num mt-1 text-[11px] text-[var(--text-secondary)]">
                    Win rate candidato:{" "}
                    {coreH2H?.candidate_win_rate_excl_ties_pct !== null &&
                    coreH2H?.candidate_win_rate_excl_ties_pct !== undefined
                      ? `${coreH2H.candidate_win_rate_excl_ties_pct.toFixed(1)}%`
                      : "—"}{" "}
                    ({coreTotal} comp.)
                  </div>
                </div>
              </div>

              {/* Core W/T/L Visual Bar */}
              <div className="space-y-1">
                <div className="flex h-2.5 w-full overflow-hidden rounded-full bg-[var(--bg-subtle)]">
                  <div className="bg-emerald-500" style={{ width: `${coreWinPct}%` }} title={`Candidato gana: ${coreWinPct.toFixed(1)}%`} />
                  <div className="bg-slate-400" style={{ width: `${coreTiePct}%` }} title={`Empates: ${coreTiePct.toFixed(1)}%`} />
                  <div className="bg-rose-500" style={{ width: `${coreLossPct}%` }} title={`Activo gana: ${coreLossPct.toFixed(1)}%`} />
                </div>
                <div className="flex justify-between text-[10px] text-[var(--text-muted)]">
                  <span>Candidato más cerca ({coreWinPct.toFixed(1)}%)</span>
                  <span>Activo más cerca ({coreLossPct.toFixed(1)}%)</span>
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
                      IC 95% Δ MAE (por partido):{" "}
                      <strong className="text-[var(--text-primary)]">
                        {fmtCi(focusedStat.comparison.delta_mae_ci95, 4)}
                      </strong>
                      {" · "}p(Holm):{" "}
                      <strong className="text-[var(--text-primary)]">
                        {focusedStat.p_value_holm !== null ? focusedStat.p_value_holm.toFixed(4) : "—"}
                      </strong>
                    </span>
                    <div className="flex items-center gap-1.5">
                      <span className={cn("rounded-full border px-2 py-0.5 text-[10px] font-medium", stageLabel(focusedStat.evaluation_stage).cls)}>
                        {stageLabel(focusedStat.evaluation_stage).text}
                      </span>
                      <span className={cn("rounded-full border px-2 py-0.5 text-[10px] font-semibold", statusMeta(focusedStat.evaluation_status).badgeClass)}>
                        {statusMeta(focusedStat.evaluation_status).label}
                      </span>
                    </div>
                  </div>

                  {/* Per-stat W/T/L bar */}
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
                        Win rate candidato:{" "}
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
                  Sin observaciones resueltas emparejadas para esta estadística todavía.
                </div>
              )}
            </div>
          </div>

          {/* 5. Cumulative Temporal Evolution Chart */}
          <div className="ui-card p-4 space-y-3">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Evolución Temporal del Error Acumulado
                </h3>
                <p className="text-[11px] text-[var(--text-muted)]">
                  Seguimiento cronológico acumulado por jornada NBA (pasá el cursor o tocá un punto para inspeccionar)
                </p>
              </div>
              <div className="ui-pill-group text-[11px]">
                <button
                  type="button"
                  onClick={() => setChartMode("core_relative")}
                  className={cn(
                    "rounded px-2.5 py-1 font-medium cursor-pointer",
                    chartMode === "core_relative"
                      ? "bg-amber-500 text-slate-950 font-semibold"
                      : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  Mejora relativa core (%)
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
              mode={chartMode}
              statLabel={selectedStat}
              statSeries={grade?.cumulative_evolution?.by_stat?.[selectedStat] ?? []}
              coreSeries={grade?.cumulative_evolution?.core_weighted_relative ?? []}
              practicalThresholdPct={practicalThr}
            />
          </div>

          {/* 6. Full Per-Stat Breakdown Table */}
          <div className="ui-card overflow-hidden">
            <div className="border-b border-[var(--border-hairline)] px-4 py-3 flex flex-wrap items-center justify-between gap-2">
              <div>
                <h3 className="text-sm font-semibold text-[var(--text-primary)]">
                  Rendimiento Desglosado por Estadística
                </h3>
                <p className="text-[11px] text-[var(--text-muted)]">
                  Hacé clic en una fila para enfocar esa estadística en el resumen y gráfico acumulado.
                </p>
              </div>
              <span className="text-[11px] text-[var(--text-muted)]">
                * Core (8): peso 12,5% c/u en mejora relativa global · IC 95% agrupado por partido
              </span>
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
                  {orderedStats.length === 0 ? (
                    <tr>
                      <td colSpan={12} className="px-3 py-8 text-center text-[var(--text-muted)]">
                        {loading
                          ? "Calculando métricas comparativas y bootstrap por partido..."
                          : "Sin observaciones prospectivas resueltas todavía."}
                      </td>
                    </tr>
                  ) : (
                    orderedStats.map((item) => {
                      const sm = statusMeta(item.evaluation_status);
                      const stg = stageLabel(item.evaluation_stage);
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
                              {item.is_core && (
                                <span className="rounded bg-amber-500/15 px-1 py-px text-[9px] font-semibold text-amber-300">
                                  CORE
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
                            {item.p_value_holm !== null ? item.p_value_holm.toFixed(3) : "—"}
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

          {/* 7. Over/Under Probabilities & Calibration + Capture Coverage by Date */}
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
                    Próximo paso independiente: conectar{" "}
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
              {coverage && coverage.by_date.length > 0 ? (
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

            <label className="inline-flex items-center gap-2 text-xs text-[var(--text-secondary)] cursor-pointer select-none">
              <input
                type="checkbox"
                checked={prospectiveOnly}
                onChange={(e) => setProspectiveOnly(e.target.checked)}
                className="accent-amber-500"
              />
              Solo prospectivas elegibles
            </label>
          </div>

          <div className="overflow-x-auto rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-panel)]">
            <table className="w-full text-left text-xs">
              <thead className="border-b border-[var(--border-hairline)] text-[11px] uppercase text-[var(--text-muted)]">
                <tr>
                  <th className="px-3 py-2.5">Jugador</th>
                  <th className="px-3 py-2.5">Partido</th>
                  <th className="px-3 py-2.5">Stat</th>
                  <th className="px-3 py-2.5 text-right">Activa</th>
                  <th className="px-3 py-2.5 text-right">Candidata</th>
                  <th className="px-3 py-2.5 text-right">Dif.</th>
                  <th className="px-3 py-2.5 text-right">Real</th>
                  <th className="px-3 py-2.5 text-right">Ganador</th>
                  <th className="px-3 py-2.5">Estado / Método</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--border-hairline)]">
                {rows.length === 0 ? (
                  <tr>
                    <td colSpan={9} className="px-3 py-8 text-center text-[var(--text-muted)]">
                      {loading
                        ? "Cargando predicciones individuales..."
                        : "Sin capturas sombra registradas para esta fecha/estadística."}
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
                        </td>
                        <td className="px-3 py-2 text-[var(--text-secondary)]">
                          {r.team_abbreviation ?? "?"} vs {r.opponent_abbreviation ?? "?"} ({r.game_date})
                        </td>
                        <td className="px-3 py-2 uppercase font-semibold">{r.stat}</td>
                        <td className="px-3 py-2 text-right num">
                          {r.active_value !== null ? r.active_value.toFixed(2) : "—"}
                        </td>
                        <td className="px-3 py-2 text-right num text-amber-300">
                          {r.candidate_value.toFixed(2)}
                        </td>
                        <td className="px-3 py-2 text-right num">
                          {r.delta_candidate_minus_active !== null
                            ? fmtSigned(r.delta_candidate_minus_active, 2)
                            : "—"}
                        </td>
                        <td className="px-3 py-2 text-right num font-semibold text-emerald-400">
                          {r.actual_value !== null ? r.actual_value.toFixed(1) : "Pend."}
                        </td>
                        <td className={cn("px-3 py-2 text-right", winnerCls)}>{winner}</td>
                        <td className="px-3 py-2 font-mono text-[10px] text-[var(--text-muted)]">
                          {r.prospective_eligible ? "prosp." : "excl."} · {fmtMethod(r.method)}
                        </td>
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
