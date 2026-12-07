import { useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronLeft,
  Loader2,
  Minus,
  Plus,
  Sparkles,
  UserRound,
  X,
} from "lucide-react";
import {
  explainScenario,
  fetchPlayerChart,
  runSimulation,
  simulateTeam,
  type ExplainResponse,
  type PlayerChartResponse,
  type PropBoardItem,
  type PropTeammateOption,
  type StatProjection,
} from "@/lib/api";
import { AiAnalysisBlock } from "@/components/AiAnalysisBlock";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { PropBarChart } from "@/components/PropBarChart";
import { cn, formatSigned } from "@/lib/utils";

export const STAT_DISPLAY_ORDER = [
  "pts",
  "reb",
  "ast",
  "ra",
  "pr",
  "pa",
  "pra",
  "fg3m",
  "blk",
  "tov",
  "stl",
];

export function normalizeStatKey(stat?: string | null): string {
  if (!stat) return "";
  const cleaned = stat.trim().toLowerCase();
  if (cleaned === "3pm") return "fg3m";
  if (cleaned === "p+r") return "pr";
  if (cleaned === "p+a") return "pa";
  if (cleaned === "r+a") return "ra";
  return cleaned;
}

export function statLabel(stat: string): string {
  const norm = normalizeStatKey(stat);
  if (norm === "ra") return "RA";
  if (norm === "pr") return "PR";
  if (norm === "pa") return "PA";
  if (norm === "fg3m") return "3PM";
  return norm.toUpperCase();
}

export function sortPlayerProps(items: PropBoardItem[]): PropBoardItem[] {
  return [...items].sort((a, b) => {
    const ia = STAT_DISPLAY_ORDER.indexOf(normalizeStatKey(a.stat));
    const ib = STAT_DISPLAY_ORDER.indexOf(normalizeStatKey(b.stat));
    const oa = ia === -1 ? 99 : ia;
    const ob = ib === -1 ? 99 : ib;
    if (oa !== ob) return oa - ob;
    return b.conviction_score - a.conviction_score;
  });
}

function round1(val: number): number {
  return Math.round(val * 10) / 10;
}

function shortLastName(fullName: string): string {
  const parts = fullName.trim().split(/\s+/);
  return parts.length > 1 ? parts[parts.length - 1] : fullName;
}

function uniqueSortedIds(ids: number[]): number[] {
  return Array.from(new Set(ids)).sort((a, b) => a - b);
}

function sameSortedIds(a: number[], b: number[]): boolean {
  if (a.length !== b.length) return false;
  for (let i = 0; i < a.length; i += 1) {
    if (a[i] !== b[i]) return false;
  }
  return true;
}

const STAT_PROJECTION_KEYS = new Set<keyof StatProjection>([
  "min",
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
  "pf",
  "fga",
  "ftm",
]);

function computeEffectiveMlProjection(
  item: PropBoardItem,
  scenario: StatProjection | null
): number {
  if (!scenario) return item.ml_projection;
  const statKey = normalizeStatKey(item.stat);
  if (STAT_PROJECTION_KEYS.has(statKey as keyof StatProjection)) {
    return round1(scenario[statKey as keyof StatProjection]);
  }
  if (statKey === "fg3m") {
    const avgMin10 = item.l10.avg_min || 0;
    const avg3m10 = item.l10.avg || 0;
    const scale = avgMin10 > 0 ? scenario.min / avgMin10 : 1;
    return round1(Math.max(0, avg3m10 * scale));
  }
  return item.ml_projection;
}

export interface PropDetailPanelProps {
  selected: PropBoardItem;
  allPlayerProps: PropBoardItem[];
  allBoardItems?: PropBoardItem[];
  onSelectProp: (prop: PropBoardItem) => void;
  lockedPickIds: string[];
  onToggleLockPick: (pickId: string) => void;
  onOpenFullProfile?: () => void;
  mobileBackLabel?: string;
  onMobileBack?: () => void;
  isOutsideLeftFilter?: boolean;
  className?: string;
}

export function PropDetailPanel({
  selected,
  allPlayerProps,
  allBoardItems,
  onSelectProp,
  lockedPickIds,
  onToggleLockPick,
  onOpenFullProfile,
  mobileBackLabel,
  onMobileBack,
  isOutsideLeftFilter = false,
  className,
}: PropDetailPanelProps) {
  const scopeKey = `${selected.player_id}:${selected.game_id}`;

  const [windowSize, setWindowSize] = useState<5 | 10 | 15 | 20>(10);

  // Per-prop line/side overrides (reset automatically when switching prop.id)
  const [lineOverride, setLineOverride] = useState<{
    propId: string;
    line: number | null;
    side: "OVER" | "UNDER" | null;
  }>({ propId: selected.id, line: null, side: null });

  const customLine = lineOverride.propId === selected.id ? lineOverride.line : null;
  const customSide = lineOverride.propId === selected.id ? lineOverride.side : null;

  // Multi-absence scenario state (preserved across picks of the same player in the same game)
  const [absenceState, setAbsenceState] = useState<{
    scopeKey: string;
    teammateIds: number[];
    opponentIds: number[];
  }>({ scopeKey, teammateIds: [], opponentIds: [] });

  const withoutTeammateIds =
    absenceState.scopeKey === scopeKey ? absenceState.teammateIds : [];
  const withoutOpponentIds =
    absenceState.scopeKey === scopeKey ? absenceState.opponentIds : [];

  // Historical chart response
  const [chartState, setChartState] = useState<{
    propId: string;
    chart: PlayerChartResponse | null;
  }>({ propId: selected.id, chart: null });
  const [chartLoading, setChartLoading] = useState(false);

  // Live ML simulation response
  const [simState, setSimState] = useState<{
    scopeKey: string;
    scenario: StatProjection | null;
    error: string | null;
  }>({ scopeKey, scenario: null, error: null });
  const [simLoading, setSimLoading] = useState(false);

  // On-demand AI explanation
  const [aiState, setAiState] = useState<{
    propId: string;
    resp: ExplainResponse | null;
    error: string | null;
  }>({ propId: selected.id, resp: null, error: null });
  const [aiLoading, setAiLoading] = useState(false);
  const explainSeqRef = useRef(0);

  useEffect(() => {
    explainSeqRef.current += 1;
    setAiLoading(false);
  }, [selected.id]);

  const orderedPlayerProps = useMemo(
    () => (allPlayerProps.length > 0 ? sortPlayerProps(allPlayerProps) : [selected]),
    [allPlayerProps, selected]
  );

  const teammateOptions = useMemo(
    () => selected.teammates.slice(0, 8),
    [selected.teammates]
  );

  const opponentOptions = useMemo<PropTeammateOption[]>(() => {
    if (selected.opponent_players && selected.opponent_players.length > 0) {
      return selected.opponent_players.slice(0, 8);
    }
    if (!allBoardItems || allBoardItems.length === 0) return [];
    const oppMap = new Map<number, PropTeammateOption>();
    const oppOutNorms = new Set(
      (selected.opponent_outs ?? []).map((n) => n.trim().toLowerCase())
    );
    for (const item of allBoardItems) {
      if (
        item.game_id === selected.game_id &&
        item.team_abbreviation === selected.opponent_abbreviation
      ) {
        if (!oppMap.has(item.player_id)) {
          oppMap.set(item.player_id, {
            player_id: item.player_id,
            player_name: item.player_name,
            is_out: oppOutNorms.has(item.player_name.trim().toLowerCase()),
          });
        }
        for (const tm of item.teammates) {
          if (!oppMap.has(tm.player_id)) {
            oppMap.set(tm.player_id, tm);
          }
        }
      }
    }
    return Array.from(oppMap.values()).slice(0, 8);
  }, [selected, allBoardItems]);

  const officialTeamOutIds = useMemo(
    () => uniqueSortedIds(selected.teammates.filter((t) => t.is_out).map((t) => t.player_id)),
    [selected.teammates]
  );
  const officialOppOutIds = useMemo(
    () => uniqueSortedIds(opponentOptions.filter((o) => o.is_out).map((o) => o.player_id)),
    [opponentOptions]
  );

  const effectiveMlTeamOutIds = useMemo(
    () => uniqueSortedIds([...officialTeamOutIds, ...withoutTeammateIds]),
    [officialTeamOutIds, withoutTeammateIds]
  );
  const effectiveMlOppOutIds = useMemo(
    () => uniqueSortedIds([...officialOppOutIds, ...withoutOpponentIds]),
    [officialOppOutIds, withoutOpponentIds]
  );

  const mlScenarioChanged = useMemo(
    () =>
      !sameSortedIds(effectiveMlTeamOutIds, officialTeamOutIds) ||
      !sameSortedIds(effectiveMlOppOutIds, officialOppOutIds),
    [effectiveMlTeamOutIds, officialTeamOutIds, effectiveMlOppOutIds, officialOppOutIds]
  );

  const effectiveTeamOutNames = useMemo(() => {
    const names = [...selected.team_outs];
    const seen = new Set(names.map((n) => n.toLowerCase()));
    for (const id of withoutTeammateIds) {
      const tm = selected.teammates.find((t) => t.player_id === id);
      if (tm && !seen.has(tm.player_name.toLowerCase())) {
        seen.add(tm.player_name.toLowerCase());
        names.push(tm.player_name);
      }
    }
    return names;
  }, [selected.team_outs, selected.teammates, withoutTeammateIds]);

  const effectiveOppOutNames = useMemo(() => {
    const names = [...(selected.opponent_outs ?? [])];
    const seen = new Set(names.map((n) => n.toLowerCase()));
    for (const id of withoutOpponentIds) {
      const op = opponentOptions.find((o) => o.player_id === id);
      if (op && !seen.has(op.player_name.toLowerCase())) {
        seen.add(op.player_name.toLowerCase());
        names.push(op.player_name);
      }
    }
    return names;
  }, [selected.opponent_outs, opponentOptions, withoutOpponentIds]);

  const effectiveLine = customLine ?? selected.line;
  const effectiveSide = customSide ?? selected.recommended_side;
  const chartModified =
    customLine !== null || customSide !== null || withoutTeammateIds.length > 0;

  // Recalculate historical chart whenever line, side, or selected teammates change
  const withoutTeammateKey = withoutTeammateIds.join(",");
  useEffect(() => {
    if (!chartModified) {
      setChartState({ propId: selected.id, chart: null });
      setChartLoading(false);
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setChartLoading(true);
    void fetchPlayerChart(
      {
        playerId: selected.player_id,
        stat: selected.stat,
        line: effectiveLine,
        side: effectiveSide,
        withoutPlayerIds: withoutTeammateIds,
        limit: 20,
      },
      controller.signal
    )
      .then((res) => {
        if (!cancelled) setChartState({ propId: selected.id, chart: res });
      })
      .catch((err: unknown) => {
        if (
          !cancelled &&
          !(err instanceof DOMException && err.name === "AbortError") &&
          !(err instanceof Error && err.name === "AbortError")
        ) {
          setChartState({ propId: selected.id, chart: null });
        }
      })
      .finally(() => {
        if (!cancelled) setChartLoading(false);
      });
    return () => {
      cancelled = true;
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selected.id, selected.player_id, selected.stat, effectiveLine, effectiveSide, withoutTeammateKey, chartModified]);

  // Recalculate live ML projection whenever user toggles extra teammates or opponents OUT
  const mlTeamKey = effectiveMlTeamOutIds.join(",");
  const mlOppKey = effectiveMlOppOutIds.join(",");
  useEffect(() => {
    if (!mlScenarioChanged) {
      setSimState({ scopeKey, scenario: null, error: null });
      setSimLoading(false);
      return;
    }
    const controller = new AbortController();
    let cancelled = false;
    setSimLoading(true);
    setSimState((prev) => ({
      scopeKey,
      scenario: prev.scopeKey === scopeKey ? prev.scenario : null,
      error: null,
    }));

    const run = async () => {
      if (selected.team_id) {
        const res = await simulateTeam(
          {
            team_id: selected.team_id,
            opponent_team_id: selected.opponent_team_id ?? null,
            out_player_ids: effectiveMlTeamOutIds,
            opponent_out_player_ids: effectiveMlOppOutIds,
            is_back_to_back: selected.is_back_to_back,
            is_home: selected.is_home,
            limit: 10,
            include_shap: false,
          },
          controller.signal
        );
        const match = res.rows.find((r) => r.player_id === selected.player_id);
        if (match?.scenario) {
          return match.scenario;
        }
      }
      const single = await runSimulation(
        {
          player_name: selected.player_name,
          opponent_team: selected.opponent_abbreviation,
          out_players: effectiveTeamOutNames,
          opponent_out_players: effectiveOppOutNames,
          is_back_to_back: selected.is_back_to_back,
          rest_days: selected.is_back_to_back ? 0 : null,
          is_home: selected.is_home,
        },
        controller.signal
      );
      return single.scenario_projection;
    };

    void run()
      .then((scenario) => {
        if (!cancelled) {
          setSimState({ scopeKey, scenario, error: null });
        }
      })
      .catch((err: unknown) => {
        if (
          !cancelled &&
          !(err instanceof DOMException && err.name === "AbortError") &&
          !(err instanceof Error && err.name === "AbortError")
        ) {
          setSimState({
            scopeKey,
            scenario: null,
            error: err instanceof Error ? err.message : "No se pudo recalcular ML.",
          });
        }
      })
      .finally(() => {
        if (!cancelled) setSimLoading(false);
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [scopeKey, selected.player_id, selected.team_id, selected.opponent_team_id, mlScenarioChanged, mlTeamKey, mlOppKey]);

  function toggleTeammate(playerId: number) {
    setAbsenceState((prev) => {
      const curr = prev.scopeKey === scopeKey ? prev.teammateIds : [];
      const currOpp = prev.scopeKey === scopeKey ? prev.opponentIds : [];
      const next = curr.includes(playerId)
        ? curr.filter((id) => id !== playerId)
        : [...curr, playerId];
      return { scopeKey, teammateIds: next, opponentIds: currOpp };
    });
  }

  function toggleOpponent(playerId: number) {
    setAbsenceState((prev) => {
      const currTeam = prev.scopeKey === scopeKey ? prev.teammateIds : [];
      const curr = prev.scopeKey === scopeKey ? prev.opponentIds : [];
      const next = curr.includes(playerId)
        ? curr.filter((id) => id !== playerId)
        : [...curr, playerId];
      return { scopeKey, teammateIds: currTeam, opponentIds: next };
    });
  }

  function clearAllAbsences() {
    setAbsenceState({ scopeKey, teammateIds: [], opponentIds: [] });
  }

  async function handleExplain() {
    if (aiLoading) return;
    const seq = ++explainSeqRef.current;
    const targetPropId = selected.id;
    setAiLoading(true);
    setAiState({ propId: targetPropId, resp: null, error: null });
    try {
      const resp = await explainScenario({
        player_name: selected.player_name,
        opponent_team: selected.opponent_abbreviation,
        out_players: effectiveTeamOutNames,
        opponent_out_players: effectiveOppOutNames,
        is_back_to_back: selected.is_back_to_back,
        rest_days: selected.is_back_to_back ? 0 : null,
        is_home: selected.is_home,
        game_date: selected.game_date,
        use_team_context: true,
        selected_stat: selected.stat,
        selected_line: effectiveLine,
        selected_side: effectiveSide,
      });
      if (seq !== explainSeqRef.current) return;
      setAiState({ propId: targetPropId, resp, error: null });
    } catch (err) {
      if (seq !== explainSeqRef.current) return;
      setAiState({
        propId: targetPropId,
        resp: null,
        error: err instanceof Error ? err.message : "Error explicando con IA.",
      });
    } finally {
      if (seq === explainSeqRef.current) {
        setAiLoading(false);
      }
    }
  }

  const customChart =
    chartState.propId === selected.id && chartModified ? chartState.chart : null;
  const effectiveL5 = customChart?.l5 ?? selected.l5;
  const effectiveL10 = customChart?.l10 ?? selected.l10;
  const effectiveL20 = customChart?.l20 ?? selected.l20;
  const effectiveLocSplit = selected.is_home
    ? customChart?.home ?? selected.home_split
    : customChart?.away ?? selected.away_split;
  const effectiveGames = customChart?.games ?? selected.games ?? [];

  const simScenario =
    simState.scopeKey === scopeKey && mlScenarioChanged ? simState.scenario : null;
  const simError = simState.scopeKey === scopeKey && mlScenarioChanged ? simState.error : null;

  const effectiveMlProjection = computeEffectiveMlProjection(selected, simScenario);
  const mlDeltaFromBase = round1(effectiveMlProjection - selected.ml_projection);
  const effectiveEdge = round1(effectiveMlProjection - effectiveLine);

  const aiResp = aiState.propId === selected.id ? aiState.resp : null;
  const aiError = aiState.propId === selected.id ? aiState.error : null;

  const isLocked = lockedPickIds.includes(selected.id);
  const hasAnyAbsenceFilter = withoutTeammateIds.length > 0 || withoutOpponentIds.length > 0;

  const selectedTeammateLabels = withoutTeammateIds
    .map((id) => teammateOptions.find((t) => t.player_id === id)?.player_name)
    .filter((n): n is string => Boolean(n))
    .map((n) => `Sin ${shortLastName(n)}`);

  const selectedOpponentLabels = withoutOpponentIds
    .map((id) => opponentOptions.find((o) => o.player_id === id)?.player_name)
    .filter((n): n is string => Boolean(n))
    .map((n) => `Rival sin ${shortLastName(n)}`);

  return (
    <div
      className={cn(
        "space-y-3.5 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-3.5 sm:p-4",
        className
      )}
    >
      {/* Mobile back to list bar (when rendered in PropsBoardView mobile view) */}
      {onMobileBack ? (
        <div className="flex items-center justify-between gap-2 border-b border-[var(--border-hairline)] pb-2.5 lg:hidden">
          <button
            type="button"
            onClick={onMobileBack}
            className="inline-flex items-center gap-1 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 py-1.5 text-xs font-semibold text-[var(--text-primary)] cursor-pointer"
          >
            <ChevronLeft className="h-4 w-4" />
            {mobileBackLabel ?? "Volver"}
          </button>
          <button
            type="button"
            onClick={() => onToggleLockPick(selected.id)}
            className={cn(
              "inline-flex items-center gap-1 rounded-md px-2.5 py-1.5 text-xs font-semibold cursor-pointer",
              isLocked
                ? "bg-amber-500 text-slate-950"
                : "border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-primary)]"
            )}
          >
            {isLocked ? (
              <>
                <Check className="h-3.5 w-3.5" /> En boleto
              </>
            ) : (
              <>
                <Plus className="h-3.5 w-3.5" /> Sumar a combinada
              </>
            )}
          </button>
        </div>
      ) : null}

      {/* Header: Avatar + Matchup + Vegas Spread/Total + Boleto & Line Adjuster */}
      <div className="flex flex-wrap items-start justify-between gap-3 border-b border-[var(--border-hairline)] pb-3">
        <div className="flex items-center gap-3">
          {onOpenFullProfile ? (
            <button
              type="button"
              onClick={onOpenFullProfile}
              title={`Abrir carta completa de ${selected.player_name}`}
              className="shrink-0 rounded-full transition-transform hover:scale-105 cursor-pointer"
            >
              <PlayerAvatar playerId={selected.player_id} name={selected.player_name} size="lg" />
            </button>
          ) : (
            <PlayerAvatar playerId={selected.player_id} name={selected.player_name} size="lg" />
          )}
          <div>
            <div className="flex flex-wrap items-center gap-2">
              {onOpenFullProfile ? (
                <button
                  type="button"
                  onClick={onOpenFullProfile}
                  className="text-left text-lg font-bold text-[var(--text-primary)] hover:text-amber-500 transition-colors cursor-pointer"
                >
                  {selected.player_name}
                </button>
              ) : (
                <h2 className="text-lg font-bold text-[var(--text-primary)]">
                  {selected.player_name}
                </h2>
              )}
              <span className="num rounded bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-semibold text-[var(--text-secondary)]">
                {selected.team_abbreviation} · {selected.pos_group}
              </span>
              {selected.is_back_to_back ? (
                <span className="rounded bg-amber-500/15 px-1.5 py-0.5 text-[10px] font-semibold text-amber-500">
                  B2B
                </span>
              ) : null}
              {onOpenFullProfile ? (
                <button
                  type="button"
                  onClick={onOpenFullProfile}
                  className="inline-flex items-center gap-1 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-1.5 py-0.5 text-[10px] font-medium text-[var(--text-secondary)] hover:border-amber-500 hover:text-amber-500 cursor-pointer"
                >
                  <UserRound className="h-2.5 w-2.5" />
                  Ficha y últimos 15
                </button>
              ) : null}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-[var(--text-secondary)]">
              <span>
                {selected.is_home ? "Local vs" : "Visitante @"}{" "}
                <strong className="text-[var(--text-primary)]">
                  {selected.opponent_abbreviation}
                </strong>
              </span>
              {selected.opp_def_rank ? (
                <span className="num text-[11px] text-[var(--text-muted)]">
                  · Defensa rival #{selected.opp_def_rank} (DefRtg{" "}
                  {selected.opp_def_rating_10?.toFixed(1)})
                </span>
              ) : null}
              {selected.opp_pace_rank ? (
                <span className="num text-[11px] text-[var(--text-muted)]">
                  · Ritmo #{selected.opp_pace_rank}
                </span>
              ) : null}
            </div>

            {/* Vegas Spread / Total + Blowout warning */}
            {selected.team_spread !== null || selected.game_total !== null ? (
              <div className="mt-1.5 flex flex-wrap items-center gap-2 text-[11px]">
                <span className="num rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[var(--text-secondary)]">
                  Vegas:{" "}
                  {selected.team_spread !== null
                    ? `Spread ${formatSigned(selected.team_spread, 1)}`
                    : ""}
                  {selected.team_spread !== null && selected.game_total !== null ? " · " : ""}
                  {selected.game_total !== null ? `Total ${selected.game_total.toFixed(1)}` : ""}
                </span>
                {selected.blowout_risk ? (
                  <span className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2 py-0.5 font-semibold text-rose-500">
                    <AlertTriangle className="h-3 w-3" />
                    Riesgo de paliza (titulares pueden descansar 4Q)
                  </span>
                ) : null}
              </div>
            ) : null}
          </div>
        </div>

        {/* Interactive Line Adjuster (Match Betano exact line!) + Boleto button */}
        <div className="flex flex-col items-end gap-1.5">
          <div className="flex flex-wrap items-center justify-end gap-1.5">
            <button
              type="button"
              onClick={() => onToggleLockPick(selected.id)}
              className={cn(
                "inline-flex h-7 items-center gap-1 rounded px-2.5 text-[11px] font-semibold transition-colors cursor-pointer",
                onMobileBack ? "hidden lg:inline-flex" : "inline-flex",
                isLocked
                  ? "bg-amber-500 text-slate-950"
                  : "border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-primary)] hover:border-amber-500"
              )}
            >
              {isLocked ? (
                <>
                  <Check className="h-3 w-3 stroke-[3]" /> En boleto
                </>
              ) : (
                <>
                  <Plus className="h-3 w-3" /> Sumar a combinada
                </>
              )}
            </button>

            <div className="inline-flex h-7 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-0.5 text-[11px]">
              {(["OVER", "UNDER"] as const).map((s) => (
                <button
                  key={s}
                  type="button"
                  onClick={() =>
                    setLineOverride({
                      propId: selected.id,
                      line: customLine,
                      side: s,
                    })
                  }
                  className={cn(
                    "rounded px-2 font-semibold cursor-pointer",
                    effectiveSide === s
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
                aria-label="Bajar línea 0.5"
                onClick={() =>
                  setLineOverride({
                    propId: selected.id,
                    line: Math.max(0.5, effectiveLine - 0.5),
                    side: customSide,
                  })
                }
                className="flex h-full w-6 items-center justify-center text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
              >
                <Minus className="h-3 w-3" />
              </button>
              <span className="num px-2 text-xs font-bold text-amber-500">
                {effectiveLine.toFixed(1)} {statLabel(selected.stat)}
              </span>
              <button
                type="button"
                aria-label="Subir línea 0.5"
                onClick={() =>
                  setLineOverride({
                    propId: selected.id,
                    line: effectiveLine + 0.5,
                    side: customSide,
                  })
                }
                className="flex h-full w-6 items-center justify-center text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
              >
                <Plus className="h-3 w-3" />
              </button>
            </div>
          </div>
          <div className="num text-[10px] text-[var(--text-muted)]">
            Ajustá ±0.5 para igualar la línea exacta · Casa: {selected.bookmaker} · Cuota{" "}
            {selected.odds_decimal.toFixed(2)}
          </div>
        </div>
      </div>

      {/* Multi-Pick Navigation Strip for the same player */}
      {orderedPlayerProps.length > 1 ? (
        <div className="space-y-1.5 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)]/55 p-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
            <span className="font-semibold text-[var(--text-secondary)]">
              Todos los picks de {selected.player_name} ({orderedPlayerProps.length})
            </span>
            {isOutsideLeftFilter ? (
              <span className="rounded bg-amber-500/15 px-1.5 py-px text-[10px] font-medium text-amber-600 dark:text-amber-400">
                Fuera del filtro de la lista izquierda
              </span>
            ) : null}
          </div>
          <div className="flex items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5">
            {orderedPlayerProps.map((prop) => {
              const active = prop.id === selected.id;
              const propLocked = lockedPickIds.includes(prop.id);
              return (
                <button
                  key={prop.id}
                  type="button"
                  onClick={() => onSelectProp(prop)}
                  className={cn(
                    "num inline-flex shrink-0 items-center gap-1.5 rounded-md border px-2 py-1 text-[11px] transition-colors cursor-pointer",
                    active
                      ? "border-amber-500 bg-amber-500/15 text-[var(--text-primary)] font-semibold"
                      : "border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:border-amber-500/60 hover:text-[var(--text-primary)]"
                  )}
                >
                  <span className="font-bold text-[var(--text-primary)]">
                    {statLabel(prop.stat)}
                  </span>
                  <span
                    className={cn(
                      "font-semibold",
                      prop.recommended_side === "OVER"
                        ? "text-emerald-600 dark:text-emerald-400"
                        : "text-sky-600 dark:text-sky-400"
                    )}
                  >
                    {prop.recommended_side === "OVER" ? "O" : "U"} {prop.line.toFixed(1)}
                  </span>
                  <span className="text-[10px] text-[var(--text-muted)]">
                    {prop.l10.hits}/{prop.l10.total}
                  </span>
                  {prop.ml_agrees ? (
                    <CheckCircle2 className="h-3 w-3 text-emerald-500" />
                  ) : (
                    <span className="text-[10px] font-bold text-rose-500">≠</span>
                  )}
                  {propLocked ? (
                    <span
                      title="En boleto"
                      className="inline-flex h-3.5 w-3.5 items-center justify-center rounded-full bg-amber-500 text-slate-950"
                    >
                      <Check className="h-2.5 w-2.5 stroke-[3]" />
                    </span>
                  ) : null}
                </button>
              );
            })}
          </div>
        </div>
      ) : null}

      {/* Hit Rate & ML Confirmation Strip */}
      <div className="grid grid-cols-2 gap-2 sm:grid-cols-5">
        {[
          { label: "Últimos 5", data: effectiveL5 },
          { label: "Últimos 10", data: effectiveL10 },
          { label: "Últimos 20", data: effectiveL20 },
          {
            label: selected.is_home ? "De Local" : "De Visitante",
            data: effectiveLocSplit,
          },
        ].map((card) => (
          <div
            key={card.label}
            className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-2"
          >
            <div className="text-[10px] text-[var(--text-muted)]">{card.label}</div>
            <div className="mt-0.5 flex items-baseline justify-between">
              <span className="num text-base font-bold text-[var(--text-primary)]">
                {card.data ? `${card.data.hits}/${card.data.total}` : "—"}
              </span>
              <span
                className={cn(
                  "num text-xs font-semibold",
                  (card.data?.pct ?? 0) >= 70
                    ? "text-emerald-500"
                    : (card.data?.pct ?? 0) >= 50
                    ? "text-amber-500"
                    : "text-rose-500"
                )}
              >
                {card.data ? `${card.data.pct.toFixed(0)}%` : ""}
              </span>
            </div>
            <div className="num text-[10px] text-[var(--text-muted)]">
              Prom: {card.data ? card.data.avg.toFixed(1) : "—"} ·{" "}
              {card.data ? `${card.data.avg_min.toFixed(0)}m` : ""}
            </div>
          </div>
        ))}

        {/* ML Projection Card (live-updated when custom absences are toggled) */}
        {(() => {
          const effMlAgrees =
            (effectiveSide === "OVER" && effectiveEdge > 0.3) ||
            (effectiveSide === "UNDER" && effectiveEdge < -0.3);
          const effMlOpposes =
            (effectiveSide === "OVER" && effectiveEdge < -0.3) ||
            (effectiveSide === "UNDER" && effectiveEdge > 0.3);
          return (
            <div
              className={cn(
                "rounded-md border px-3 py-2",
                effMlOpposes
                  ? "border-rose-500/40 bg-rose-500/8"
                  : "border-amber-500/35 bg-amber-500/8"
              )}
            >
              <div className="flex items-center justify-between gap-1 text-[10px] font-semibold">
                <span
                  className={cn(
                    "inline-flex items-center gap-1",
                    effMlOpposes
                      ? "text-rose-600 dark:text-rose-400"
                      : "text-amber-600 dark:text-amber-400"
                  )}
                >
                  <span>Proyección ML</span>
                  {simLoading ? <Loader2 className="h-2.5 w-2.5 animate-spin" /> : null}
                </span>
                {effMlOpposes ? (
                  <span className="text-[9px] text-rose-500">En contra</span>
                ) : effMlAgrees ? (
                  <span className="text-[9px] text-emerald-500">Coincide</span>
                ) : null}
              </div>
              <div className="mt-0.5 flex items-baseline justify-between">
                <span className="num text-base font-bold text-amber-500">
                  {effectiveMlProjection.toFixed(1)}
                </span>
                <span
                  className={cn(
                    "num text-xs font-semibold",
                    effMlAgrees
                      ? "text-emerald-500"
                      : effMlOpposes
                      ? "text-rose-500"
                      : "text-[var(--text-muted)]"
                  )}
                >
                  {formatSigned(effectiveEdge, 1)}
                </span>
              </div>
              <div className="num text-[10px] text-[var(--text-muted)]">
                {simScenario && Math.abs(mlDeltaFromBase) >= 0.1 ? (
                  <span
                    className={cn(
                      "font-semibold",
                      mlDeltaFromBase > 0 ? "text-emerald-500" : "text-rose-500"
                    )}
                  >
                    Base {selected.ml_projection.toFixed(1)} ({formatSigned(mlDeltaFromBase, 1)})
                  </span>
                ) : effMlOpposes ? (
                  <span className="font-sans font-medium text-rose-500">
                    ML apunta a {effectiveEdge >= 0 ? "OVER" : "UNDER"}
                  </span>
                ) : (
                  <span className="font-sans">
                    Convicción: <strong>{selected.conviction_score}/100</strong>
                  </span>
                )}
              </div>
            </div>
          );
        })()}
      </div>

      {simError ? (
        <div className="rounded border border-rose-500/30 bg-rose-500/10 px-2.5 py-1.5 text-[11px] text-rose-500">
          {simError}
        </div>
      ) : null}

      {/* Window Selector + Multi-Select WOWY Filter (Teammates + Opponent OUT for ML) */}
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-medium text-[var(--text-muted)]">
              Combinar bajas ({selected.team_abbreviation}):
            </span>
            <button
              type="button"
              onClick={clearAllAbsences}
              className={cn(
                "h-6 rounded border px-2 text-[11px] font-medium cursor-pointer",
                !hasAnyAbsenceFilter
                  ? "border-amber-500 bg-amber-500/15 text-amber-500"
                  : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
              )}
            >
              Todos
            </button>
            {teammateOptions.map((tm) => {
              const active = withoutTeammateIds.includes(tm.player_id);
              return (
                <button
                  key={tm.player_id}
                  type="button"
                  onClick={() => toggleTeammate(tm.player_id)}
                  className={cn(
                    "h-6 rounded border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                    active
                      ? "border-rose-500 bg-rose-500/15 text-rose-500 font-semibold"
                      : tm.is_out
                      ? "border-rose-500/40 bg-rose-500/5 text-rose-400 hover:border-rose-500"
                      : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  Sin {shortLastName(tm.player_name)}
                  {tm.is_out ? " (OUT)" : ""}
                </button>
              );
            })}
            {chartLoading ? <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" /> : null}
          </div>

          <div className="inline-flex h-6 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] p-0.5 text-[10px]">
            {([5, 10, 15, 20] as const).map((w) => (
              <button
                key={w}
                type="button"
                onClick={() => setWindowSize(w)}
                className={cn(
                  "rounded px-2 font-semibold cursor-pointer",
                  windowSize === w
                    ? "bg-[var(--accent)] text-white"
                    : "text-[var(--text-secondary)]"
                )}
              >
                L{w}
              </button>
            ))}
          </div>
        </div>

        {/* Opponent Absences Strip (for Live ML Projection) */}
        {opponentOptions.length > 0 ? (
          <div className="flex flex-wrap items-center gap-1.5">
            <span className="text-[11px] font-medium text-[var(--text-muted)]">
              Rival sin ({selected.opponent_abbreviation}) · ML:
            </span>
            {opponentOptions.map((op) => {
              const active = withoutOpponentIds.includes(op.player_id);
              return (
                <button
                  key={op.player_id}
                  type="button"
                  onClick={() => toggleOpponent(op.player_id)}
                  className={cn(
                    "h-6 rounded border px-2 text-[11px] font-medium transition-colors cursor-pointer",
                    active
                      ? "border-sky-500 bg-sky-500/15 text-sky-600 dark:text-sky-400 font-semibold"
                      : op.is_out
                      ? "border-sky-500/40 bg-sky-500/5 text-sky-500 hover:border-sky-500"
                      : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                  )}
                >
                  Sin {shortLastName(op.player_name)}
                  {op.is_out ? " (OUT)" : ""}
                </button>
              );
            })}
          </div>
        ) : null}

        {/* Active Combined Scenario Banner */}
        {hasAnyAbsenceFilter ? (
          <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-amber-500/30 bg-amber-500/8 px-2.5 py-1.5 text-[11px]">
            <div className="space-y-0.5">
              <div className="font-semibold text-[var(--text-primary)]">
                Escenario activo: {[...selectedTeammateLabels, ...selectedOpponentLabels].join(" + ")}
              </div>
              {withoutOpponentIds.length > 0 ? (
                <div className="text-[10px] text-[var(--text-muted)]">
                  Las bajas del rival recalculan la Proyección ML (los partidos históricos filtran solo por compañeros del mismo equipo).
                </div>
              ) : null}
              {withoutTeammateIds.length > 0 && effectiveGames.length > 0 && effectiveGames.length < 5 ? (
                <div className="text-[10px] text-amber-600 dark:text-amber-400">
                  Muestra chica: solo {effectiveGames.length}{" "}
                  {effectiveGames.length === 1 ? "partido real" : "partidos reales"} con esta combinación.
                </div>
              ) : null}
            </div>
            <button
              type="button"
              onClick={clearAllAbsences}
              className="inline-flex h-6 shrink-0 items-center gap-1 rounded border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2 text-[10px] font-medium text-[var(--text-secondary)] hover:text-rose-500 cursor-pointer"
            >
              <X className="h-3 w-3" />
              Limpiar
            </button>
          </div>
        ) : null}
      </div>

      {/* HERO: Interactive Bar Chart vs Market Line */}
      <PropBarChart
        games={effectiveGames}
        line={effectiveLine}
        side={effectiveSide}
        windowSize={windowSize}
      />

      {/* Bottom On-Demand AI Explanation */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-t border-[var(--border-hairline)] pt-2.5">
        <span className="text-[11px] text-[var(--text-muted)]">
          {effectiveTeamOutNames.length > 0
            ? `Bajas en ${selected.team_abbreviation}: ${effectiveTeamOutNames.join(", ")}`
            : `Sin bajas confirmadas en ${selected.team_abbreviation}`}
          {effectiveOppOutNames.length > 0
            ? ` · Rival (${selected.opponent_abbreviation}) sin: ${effectiveOppOutNames.join(", ")}`
            : ""}
        </span>
        <button
          type="button"
          disabled={aiLoading}
          onClick={() => void handleExplain()}
          className="inline-flex h-7 items-center gap-1.5 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 text-xs font-medium text-[var(--text-primary)] hover:border-[var(--accent)] hover:text-[var(--accent)] disabled:opacity-50 cursor-pointer"
        >
          {aiLoading ? (
            <Loader2 className="h-3.5 w-3.5 animate-spin" />
          ) : (
            <Sparkles className="h-3.5 w-3.5 text-[var(--accent)]" />
          )}
          Explicar este spot con IA
        </button>
      </div>

      {aiError ? <div className="text-xs text-rose-500">{aiError}</div> : null}
      {aiResp ? (
        <AiAnalysisBlock
          text={aiResp.analysis}
          verified={aiResp.verification_passed}
          compact
        />
      ) : null}
    </div>
  );
}
