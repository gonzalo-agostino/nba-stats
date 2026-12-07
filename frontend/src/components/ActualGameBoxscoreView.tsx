import { AlertTriangle, CheckCircle2, Trophy, XCircle } from "lucide-react";
import type {
  ActualBoxscorePlayerRow,
  ActualGameBoxscoreResponse,
  ActualGamePickAudit,
} from "@/lib/api";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import type { OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import { cn, formatSigned } from "@/lib/utils";

interface ActualGameBoxscoreViewProps {
  data: ActualGameBoxscoreResponse;
  awayTeamName?: string;
  homeTeamName?: string;
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
}

function statLabel(stat: string): string {
  if (stat === "fg3m") return "3PM";
  return stat.toUpperCase();
}

function statusPillClass(status: string): string {
  if (status === "WIN") return "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400";
  if (status === "LOSS") return "bg-rose-500/15 text-rose-600 dark:text-rose-400";
  if (status === "PUSH" || status === "VOID") return "bg-[var(--bg-subtle)] text-[var(--text-muted)]";
  return "bg-amber-500/15 text-amber-600 dark:text-amber-400";
}

function ActualStatCell({
  value,
  pick,
  bold,
}: {
  value: number;
  pick?: ActualGamePickAudit;
  bold?: boolean;
}) {
  return (
    <td
      title={
        pick
          ? `${pick.side} ${pick.line.toFixed(1)} ${statLabel(pick.stat)} · Proy ML: ${pick.projected_value.toFixed(1)} · Real: ${value.toFixed(0)} · ${pick.status}${
              pick.diagnostic_note ? ` (${pick.diagnostic_note})` : ""
            }`
          : undefined
      }
      className="num px-2 py-1.5 text-right align-middle whitespace-nowrap"
    >
      <span
        className={cn(
          "text-xs text-[var(--text-primary)]",
          bold && "font-semibold"
        )}
      >
        {value.toFixed(0)}
      </span>
      {pick ? (
        <span
          className={cn(
            "ml-1 inline-flex items-center rounded px-1 py-px text-[9px] font-bold",
            statusPillClass(pick.status)
          )}
        >
          {pick.status === "WIN"
            ? "✓"
            : pick.status === "LOSS"
            ? "✕"
            : pick.status === "VOID"
            ? "V"
            : "="}
        </span>
      ) : null}
    </td>
  );
}

function ActualTeamTable({
  teamName,
  roleLabel,
  pts,
  rows,
  onOpenPlayer,
}: {
  teamName: string;
  roleLabel: "Visitante" | "Local";
  pts: number | null;
  rows: ActualBoxscorePlayerRow[];
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
}) {
  return (
    <div className="min-w-0">
      <div className="mb-2 flex items-baseline justify-between gap-2 px-1">
        <div className="flex items-baseline gap-2">
          <h3 className="text-base font-bold tracking-tight text-[var(--text-primary)]">
            {teamName}
          </h3>
          <span className="text-xs text-[var(--text-muted)]">{roleLabel}</span>
        </div>
        {pts !== null ? (
          <span className="num text-base font-bold text-amber-500">{pts} pts</span>
        ) : null}
      </div>

      <div className="overflow-x-auto">
        <table className="w-full border-collapse">
          <thead>
            <tr className="border-b border-[var(--border-hairline)] text-[10px] font-medium text-[var(--text-muted)]">
              <th className="px-1.5 py-1.5 text-left">Jugador</th>
              <th className="px-2 py-1.5 text-right">MIN</th>
              <th className="px-2 py-1.5 text-right">PTS</th>
              <th className="px-2 py-1.5 text-right">REB</th>
              <th className="px-2 py-1.5 text-right">AST</th>
              <th className="px-2 py-1.5 text-right">PRA</th>
              <th className="px-2 py-1.5 text-right">3PM</th>
              <th className="px-2 py-1.5 text-right">PF</th>
              <th className="px-2 py-1.5 text-right">+/-</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--border-hairline)]">
            {rows.map((row) => {
              const pickByStat: Record<string, ActualGamePickAudit> = {};
              for (const p of row.picks) {
                pickByStat[p.stat] = p;
              }
              return (
                <tr key={row.player_id} className="h-9 hover:bg-[var(--bg-panel)] transition-colors">
                  <td className="sticky left-0 z-10 bg-[var(--bg-canvas)] px-1.5 py-1 align-middle sm:static sm:bg-transparent">
                    <div className="flex items-center gap-1.5">
                      <button
                        type="button"
                        onClick={() =>
                          onOpenPlayer?.({
                            playerId: row.player_id,
                            playerName: row.player_name,
                          })
                        }
                        className="inline-flex items-center gap-1.5 text-left group cursor-pointer"
                      >
                        <PlayerAvatar playerId={row.player_id} name={row.player_name} size="sm" />
                        <span className="truncate max-w-[125px] text-xs font-medium text-[var(--text-primary)] group-hover:text-amber-500 transition-colors">
                          {row.player_name}
                        </span>
                      </button>
                      <span className="num text-[10px] text-[var(--text-muted)]">
                        {row.pos_group}
                      </span>
                      {row.foul_trouble ? (
                        <span
                          title={`Foul trouble: ${row.pf} faltas`}
                          className="rounded bg-rose-500/15 px-1 py-px text-[9px] font-semibold text-rose-500"
                        >
                          {row.pf}F
                        </span>
                      ) : null}
                    </div>
                  </td>
                  <td className="num px-2 py-1.5 text-right text-xs text-[var(--text-secondary)]">
                    {row.min.toFixed(0)}
                  </td>
                  <ActualStatCell value={row.pts} pick={pickByStat.pts} bold />
                  <ActualStatCell value={row.reb} pick={pickByStat.reb} />
                  <ActualStatCell value={row.ast} pick={pickByStat.ast} />
                  <ActualStatCell value={row.pra} pick={pickByStat.pra} bold />
                  <ActualStatCell value={row.fg3m} pick={pickByStat.fg3m} />
                  <td
                    className={cn(
                      "num px-2 py-1.5 text-right text-xs",
                      row.foul_trouble ? "font-semibold text-rose-500" : "text-[var(--text-muted)]"
                    )}
                  >
                    {row.pf.toFixed(0)}
                  </td>
                  <td
                    className={cn(
                      "num px-2 py-1.5 text-right text-xs",
                      row.plus_minus > 0
                        ? "text-emerald-600 dark:text-emerald-400"
                        : row.plus_minus < 0
                        ? "text-rose-500"
                        : "text-[var(--text-muted)]"
                    )}
                  >
                    {formatSigned(row.plus_minus, 0)}
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function ActualGameBoxscoreView({
  data,
  awayTeamName,
  homeTeamName,
  onOpenPlayer,
}: ActualGameBoxscoreViewProps) {
  const summary = data.audit_summary;
  const absMargin = data.margin !== null ? Math.abs(data.margin) : 0;

  return (
    <div className="space-y-4">
      {/* Final Scoreboard & Audit Summary Strip */}
      <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-3 space-y-2.5">
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div className="flex flex-wrap items-center gap-2.5">
            <span className="rounded bg-emerald-500/15 px-2 py-0.5 text-[10px] font-bold uppercase tracking-wide text-emerald-600 dark:text-emerald-400">
              Final · {data.game_date}
            </span>
            <div className="num flex items-center gap-2 text-lg font-bold text-[var(--text-primary)]">
              <span>{data.away_abbreviation}</span>
              <span className="text-amber-500">{data.away_pts}</span>
              <span className="text-xs text-[var(--text-muted)]">–</span>
              <span className="text-amber-500">{data.home_pts}</span>
              <span>{data.home_abbreviation}</span>
            </div>
            {data.was_blowout ? (
              <span className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2 py-0.5 text-[11px] font-semibold text-rose-500">
                <AlertTriangle className="h-3 w-3" />
                Paliza (+{absMargin} pts)
              </span>
            ) : null}
          </div>

          {summary.total > 0 ? (
            <div className="flex flex-wrap items-center gap-2 num text-xs">
              <span className="inline-flex items-center gap-1 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 font-semibold text-[var(--text-primary)]">
                <Trophy className="h-3 w-3 text-amber-500" />
                Picks: {summary.wins}G - {summary.losses}P
                {summary.pushes > 0 ? ` - ${summary.pushes}E` : ""}
              </span>
              {summary.win_rate_pct !== null ? (
                <span className="rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 font-semibold text-[var(--text-secondary)]">
                  WR {summary.win_rate_pct.toFixed(0)}%
                </span>
              ) : null}
              <span
                className={cn(
                  "rounded px-2 py-0.5 font-bold",
                  summary.net_units >= 0
                    ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                    : "bg-rose-500/15 text-rose-500"
                )}
              >
                {formatSigned(summary.net_units, 2)}u
              </span>
            </div>
          ) : (
            <span className="text-xs text-[var(--text-muted)]">
              Sin picks registrados en paper trading para este partido.
            </span>
          )}
        </div>

        {/* Audited Picks Post-Mortem Grid */}
        {data.picks.length > 0 ? (
          <div className="grid grid-cols-1 gap-2 border-t border-[var(--border-hairline)] pt-2.5 sm:grid-cols-2 lg:grid-cols-4">
            {data.picks.map((p) => {
              const isWin = p.status === "WIN";
              const isLoss = p.status === "LOSS";
              return (
                <div
                  key={p.pick_id}
                  className={cn(
                    "rounded-md border px-2.5 py-2 text-xs space-y-1",
                    isWin
                      ? "border-emerald-500/35 bg-emerald-500/6"
                      : isLoss
                      ? "border-rose-500/35 bg-rose-500/6"
                      : "border-[var(--border-hairline)] bg-[var(--bg-subtle)]/70"
                  )}
                >
                  <div className="flex items-center justify-between gap-1.5">
                    <button
                      type="button"
                      onClick={() =>
                        onOpenPlayer?.({
                          playerId: p.player_id,
                          playerName: p.player_name,
                          preferredStat: p.stat,
                          preferredPickId: p.pick_id,
                        })
                      }
                      className="flex items-center gap-1.5 min-w-0 text-left group cursor-pointer"
                    >
                      <PlayerAvatar playerId={p.player_id} name={p.player_name} size="sm" />
                      <span className="truncate font-semibold text-[var(--text-primary)] group-hover:text-amber-500 transition-colors">
                        {p.player_name}
                      </span>
                    </button>
                    <span
                      className={cn(
                        "inline-flex shrink-0 items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] font-bold",
                        statusPillClass(p.status)
                      )}
                    >
                      {isWin ? (
                        <CheckCircle2 className="h-3 w-3" />
                      ) : isLoss ? (
                        <XCircle className="h-3 w-3" />
                      ) : null}
                      {p.status}
                    </span>
                  </div>

                  <div className="num flex items-center justify-between text-[11px]">
                    <span
                      className={cn(
                        "font-bold",
                        p.side === "OVER"
                          ? "text-emerald-600 dark:text-emerald-400"
                          : "text-sky-600 dark:text-sky-400"
                      )}
                    >
                      {p.side} {p.line.toFixed(1)} {statLabel(p.stat)}
                    </span>
                    <span className="text-[var(--text-muted)]">@{p.odds_decimal.toFixed(2)}</span>
                  </div>

                  <div className="num flex items-center justify-between text-[10px] text-[var(--text-muted)]">
                    <span>
                      Proy <strong className="text-amber-500">{p.projected_value.toFixed(1)}</strong> · Real{" "}
                      <strong className="text-[var(--text-primary)]">
                        {p.actual_value !== null ? p.actual_value.toFixed(0) : "DNP"}
                      </strong>
                    </span>
                    {p.profit_units !== null ? (
                      <span
                        className={cn(
                          "font-semibold",
                          p.profit_units >= 0
                            ? "text-emerald-600 dark:text-emerald-400"
                            : "text-rose-500"
                        )}
                      >
                        {formatSigned(p.profit_units, 2)}u
                      </span>
                    ) : null}
                  </div>

                  {p.diagnostic_note ? (
                    <div className="text-[10px] font-medium text-amber-600 dark:text-amber-400">
                      ↳ {p.diagnostic_note}
                    </div>
                  ) : null}
                </div>
              );
            })}
          </div>
        ) : null}
      </div>

      {/* Actual Side-by-Side Boxscore Tables */}
      <div className="grid grid-cols-1 gap-6 xl:grid-cols-2">
        <ActualTeamTable
          teamName={awayTeamName ?? data.away_abbreviation ?? "Visitante"}
          roleLabel="Visitante"
          pts={data.away_pts}
          rows={data.away_rows}
          onOpenPlayer={onOpenPlayer}
        />
        <ActualTeamTable
          teamName={homeTeamName ?? data.home_abbreviation ?? "Local"}
          roleLabel="Local"
          pts={data.home_pts}
          rows={data.home_rows}
          onOpenPlayer={onOpenPlayer}
        />
      </div>
    </div>
  );
}
