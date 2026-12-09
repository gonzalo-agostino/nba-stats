import { useState } from "react";
import type { ShadowCoreEvolutionPoint, ShadowCumulativePoint } from "@/lib/api";

interface ShadowCumulativeChartProps {
  mode: "stat_mae" | "bettable_relative" | "core_relative";
  statLabel: string;
  statSeries: ShadowCumulativePoint[];
  coreSeries: ShadowCoreEvolutionPoint[];
  bettableSeries?: ShadowCoreEvolutionPoint[];
  practicalThresholdPct: number;
}

export function ShadowCumulativeChart({
  mode,
  statLabel,
  statSeries,
  coreSeries,
  bettableSeries = [],
  practicalThresholdPct,
}: ShadowCumulativeChartProps) {
  const [hoverIdx, setHoverIdx] = useState<number | null>(null);

  const width = 640;
  const height = 210;
  const padL = 48;
  const padR = 18;
  const padT = 16;
  const padB = 30;
  const plotW = width - padL - padR;
  const plotH = height - padT - padB;

  if (mode === "bettable_relative" || mode === "core_relative") {
    const activeSeries = mode === "bettable_relative" ? bettableSeries : coreSeries;
    const legendText =
      mode === "bettable_relative"
        ? "Mejora relativa ponderada (7 props apostables)"
        : "Mejora relativa ponderada (8 stats core)";
    if (activeSeries.length === 0) {
      return (
        <div className="flex h-44 items-center justify-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-xs text-[var(--text-muted)]">
          Sin jornadas finalizadas suficientes para graficar la evolución relativa ponderada.
        </div>
      );
    }

    const vals = activeSeries.map((p) => p.weighted_improvement_mae_pct_cum);
    const minY = Math.min(-practicalThresholdPct - 1, ...vals) - 0.5;
    const maxY = Math.max(practicalThresholdPct + 1, ...vals) + 0.5;
    const spanY = Math.max(1e-6, maxY - minY);

    const xAt = (idx: number) =>
      activeSeries.length === 1
        ? padL + plotW / 2
        : padL + (idx / (activeSeries.length - 1)) * plotW;
    const yAt = (v: number) => padT + ((maxY - v) / spanY) * plotH;

    const linePath = activeSeries
      .map((p, i) => `${i === 0 ? "M" : "L"} ${xAt(i).toFixed(1)} ${yAt(p.weighted_improvement_mae_pct_cum).toFixed(1)}`)
      .join(" ");

    const activeIdx = hoverIdx !== null && hoverIdx < activeSeries.length ? hoverIdx : activeSeries.length - 1;
    const activePt = activeSeries[activeIdx];
    const zeroY = yAt(0);
    const thrY = yAt(practicalThresholdPct);

    return (
      <div className="space-y-2">
        <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
          <div className="flex items-center gap-3 text-[var(--text-secondary)]">
            <span className="inline-flex items-center gap-1.5">
              <span className="h-2 w-2 rounded-full bg-emerald-400" />
              {legendText}
            </span>
            <span className="inline-flex items-center gap-1.5">
              <span className="h-0.5 w-3 border-t border-dashed border-amber-400" />
              Umbral práctico +{practicalThresholdPct.toFixed(1)}%
            </span>
          </div>
          {activePt && (
            <div className="num flex flex-wrap items-center gap-2 text-[var(--text-primary)]">
              <span className="text-[var(--text-muted)]">{activePt.game_date}</span>
              <span className="text-[var(--text-secondary)]">
                {activePt.n_games_cum} partidos · {activePt.n_player_games_cum} filas
              </span>
              <span
                className={
                  activePt.weighted_improvement_mae_pct_cum >= practicalThresholdPct
                    ? "font-semibold text-emerald-400"
                    : activePt.weighted_improvement_mae_pct_cum < 0
                    ? "font-semibold text-rose-400"
                    : "font-semibold text-amber-300"
                }
              >
                {activePt.weighted_improvement_mae_pct_cum >= 0 ? "+" : ""}
                {activePt.weighted_improvement_mae_pct_cum.toFixed(2)}%
              </span>
            </div>
          )}
        </div>

        <svg
          viewBox={`0 0 ${width} ${height}`}
          className="h-52 w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)]"
          role="img"
          aria-label="Evolución temporal de la mejora relativa ponderada acumulada"
        >
          {/* Horizontal reference lines: 0% and practical threshold */}
          <line
            x1={padL}
            y1={zeroY}
            x2={width - padR}
            y2={zeroY}
            stroke="currentColor"
            strokeOpacity={0.25}
            strokeWidth={1}
          />
          <text x={padL - 6} y={zeroY + 3} textAnchor="end" fontSize="10" fill="var(--text-muted)">
            0%
          </text>
          <line
            x1={padL}
            y1={thrY}
            x2={width - padR}
            y2={thrY}
            stroke="#f59e0b"
            strokeOpacity={0.65}
            strokeDasharray="4 4"
            strokeWidth={1.25}
          />
          <text x={padL - 6} y={thrY + 3} textAnchor="end" fontSize="10" fill="#f59e0b">
            +{practicalThresholdPct.toFixed(0)}%
          </text>
          <text x={padL - 6} y={padT + 8} textAnchor="end" fontSize="10" fill="var(--text-muted)">
            {maxY.toFixed(1)}%
          </text>
          <text x={padL - 6} y={height - padB} textAnchor="end" fontSize="10" fill="var(--text-muted)">
            {minY.toFixed(1)}%
          </text>

          {activeSeries.length > 1 && (
            <path d={linePath} fill="none" stroke="#34d399" strokeWidth={2.25} strokeLinecap="round" strokeLinejoin="round" />
          )}

          {activeSeries.map((pt, i) => {
            const cx = xAt(i);
            const cy = yAt(pt.weighted_improvement_mae_pct_cum);
            const isSel = i === activeIdx;
            return (
              <g
                key={pt.game_date}
                onMouseEnter={() => setHoverIdx(i)}
                onClick={() => setHoverIdx(i)}
                className="cursor-pointer"
              >
                <circle cx={cx} cy={cy} r={isSel ? 5 : 3.5} fill="#34d399" stroke="#090c12" strokeWidth={1.5} />
                <circle cx={cx} cy={cy} r={14} fill="transparent" />
                {(activeSeries.length <= 8 || i === 0 || i === activeSeries.length - 1 || i % Math.ceil(activeSeries.length / 6) === 0) && (
                  <text x={cx} y={height - 10} textAnchor="middle" fontSize="9.5" fill="var(--text-muted)">
                    {pt.game_date.slice(5)}
                  </text>
                )}
              </g>
            );
          })}
        </svg>
      </div>
    );
  }

  // Stat MAE cumulative mode
  if (statSeries.length === 0) {
    return (
      <div className="flex h-44 items-center justify-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-xs text-[var(--text-muted)]">
        Sin datos emparejados resueltos para {statLabel.toUpperCase()} todavía.
      </div>
    );
  }

  const allY = statSeries.flatMap((p) => [p.active_mae_cum, p.candidate_mae_cum]);
  const rawMin = Math.min(...allY);
  const rawMax = Math.max(...allY);
  const padVal = Math.max(0.08, (rawMax - rawMin) * 0.25);
  const minY = Math.max(0, rawMin - padVal);
  const maxY = rawMax + padVal;
  const spanY = Math.max(1e-6, maxY - minY);

  const xAt = (idx: number) =>
    statSeries.length === 1
      ? padL + plotW / 2
      : padL + (idx / (statSeries.length - 1)) * plotW;
  const yAt = (v: number) => padT + ((maxY - v) / spanY) * plotH;

  const activePath = statSeries
    .map((p, i) => `${i === 0 ? "M" : "L"} ${xAt(i).toFixed(1)} ${yAt(p.active_mae_cum).toFixed(1)}`)
    .join(" ");
  const candPath = statSeries
    .map((p, i) => `${i === 0 ? "M" : "L"} ${xAt(i).toFixed(1)} ${yAt(p.candidate_mae_cum).toFixed(1)}`)
    .join(" ");

  const activeIdx = hoverIdx !== null && hoverIdx < statSeries.length ? hoverIdx : statSeries.length - 1;
  const pt = statSeries[activeIdx];
  const midYVal = (minY + maxY) / 2;

  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-2 text-[11px]">
        <div className="flex items-center gap-3 text-[var(--text-secondary)]">
          <span className="inline-flex items-center gap-1.5">
            <span className="h-0.5 w-3 border-t-2 border-dashed border-sky-400" />
            Activo MAE ({statLabel.toUpperCase()})
          </span>
          <span className="inline-flex items-center gap-1.5">
            <span className="h-2 w-2 rounded-full bg-amber-400" />
            Sombra MAE ({statLabel.toUpperCase()})
          </span>
        </div>
        {pt && (
          <div className="num flex flex-wrap items-center gap-2 text-[var(--text-primary)]">
            <span className="text-[var(--text-muted)]">{pt.game_date}</span>
            <span className="text-[var(--text-secondary)]">
              {pt.n_games_cum} part. · {pt.n_rows_cum} obs.
            </span>
            <span className="text-sky-400">Act {pt.active_mae_cum.toFixed(3)}</span>
            <span className="text-amber-300">Cand {pt.candidate_mae_cum.toFixed(3)}</span>
            {pt.improvement_mae_pct_cum !== null && (
              <span
                className={
                  pt.improvement_mae_pct_cum >= 0
                    ? "font-semibold text-emerald-400"
                    : "font-semibold text-rose-400"
                }
              >
                ({pt.improvement_mae_pct_cum >= 0 ? "+" : ""}
                {pt.improvement_mae_pct_cum.toFixed(2)}%)
              </span>
            )}
          </div>
        )}
      </div>

      <svg
        viewBox={`0 0 ${width} ${height}`}
        className="h-52 w-full rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)]"
        role="img"
        aria-label={`Evolución temporal del MAE acumulado para ${statLabel.toUpperCase()}`}
      >
        {[maxY, midYVal, minY].map((yv, idx) => (
          <g key={idx}>
            <line
              x1={padL}
              y1={yAt(yv)}
              x2={width - padR}
              y2={yAt(yv)}
              stroke="currentColor"
              strokeOpacity={0.12}
              strokeWidth={1}
            />
            <text x={padL - 6} y={yAt(yv) + 3} textAnchor="end" fontSize="10" fill="var(--text-muted)">
              {yv.toFixed(2)}
            </text>
          </g>
        ))}

        {statSeries.length > 1 && (
          <>
            <path
              d={activePath}
              fill="none"
              stroke="#38bdf8"
              strokeWidth={2}
              strokeDasharray="5 4"
              strokeLinecap="round"
            />
            <path
              d={candPath}
              fill="none"
              stroke="#fbbf24"
              strokeWidth={2.25}
              strokeLinecap="round"
              strokeLinejoin="round"
            />
          </>
        )}

        {statSeries.map((p, i) => {
          const cx = xAt(i);
          const cyA = yAt(p.active_mae_cum);
          const cyC = yAt(p.candidate_mae_cum);
          const isSel = i === activeIdx;
          return (
            <g
              key={p.game_date}
              onMouseEnter={() => setHoverIdx(i)}
              onClick={() => setHoverIdx(i)}
              className="cursor-pointer"
            >
              <circle cx={cx} cy={cyA} r={isSel ? 4.5 : 3} fill="#38bdf8" stroke="#090c12" strokeWidth={1.2} />
              <circle cx={cx} cy={cyC} r={isSel ? 5 : 3.5} fill="#fbbf24" stroke="#090c12" strokeWidth={1.5} />
              <rect x={cx - 14} y={padT} width={28} height={plotH} fill="transparent" />
              {(statSeries.length <= 8 || i === 0 || i === statSeries.length - 1 || i % Math.ceil(statSeries.length / 6) === 0) && (
                <text x={cx} y={height - 10} textAnchor="middle" fontSize="9.5" fill="var(--text-muted)">
                  {p.game_date.slice(5)}
                </text>
              )}
            </g>
          );
        })}
      </svg>
    </div>
  );
}
