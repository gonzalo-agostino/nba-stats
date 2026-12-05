import { useEffect, useState } from "react";
import { AlertTriangle } from "lucide-react";
import {
  fetchModelRegistry,
  fetchShadowComparisons,
  type ModelRegistrySummary,
  type ShadowComparisonRow,
} from "@/lib/api";

const STAT_OPTIONS = ["pts", "min", "reb", "ast", "pra", "pr", "pa", "ra", "stl", "blk", "tov"] as const;

export function ShadowCompareView({ activeDate, syncVersion }: { activeDate?: string; syncVersion: number }) {
  const [stat, setStat] = useState<string>("pts");
  const [rows, setRows] = useState<ShadowComparisonRow[]>([]);
  const [registry, setRegistry] = useState<ModelRegistrySummary | null>(null);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    let current = true;
    setLoading(true);
    setError(null);
    setRows([]);
    void Promise.all([
      fetchModelRegistry(),
      fetchShadowComparisons({ gameDate: activeDate, stat, limit: 150 }),
    ]).then(([reg, cmp]) => {
      if (!current) return;
      setRegistry(reg);
      setRows(cmp.rows ?? []);
    }).catch((err: unknown) => {
      if (current) setError(err instanceof Error ? err.message : "No se pudieron cargar las comparaciones sombra.");
    }).finally(() => {
      if (current) setLoading(false);
    });
    return () => { current = false; };
  }, [activeDate, stat, syncVersion]);

  return (
    <div className="space-y-4 pb-20 sm:pb-8">
      <div className="rounded-xl border border-amber-500/40 bg-amber-500/10 p-3.5 text-xs text-amber-200 flex items-start gap-2.5">
        <AlertTriangle className="h-4 w-4 shrink-0 text-amber-400 mt-0.5" />
        <div className="space-y-1">
          <div className="font-semibold text-amber-300">
            Modo Sombra Experimental — No mezclado con picks oficiales ni ROI productivo
          </div>
          <div className="text-[var(--text-secondary)]">
            Modelo activo: <span className="font-mono text-[var(--text-primary)]">{registry?.active_model_id ?? "legacy-prod-20261126"}</span>
            {" · "}
            Candidato experimental: <span className="font-mono text-[var(--text-primary)]">{registry?.shadow_model_ids?.[0] ?? "lgbm-v1-phase14-20261123"}</span>
          </div>
        </div>
      </div>

      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex flex-wrap items-center gap-1.5">
          {STAT_OPTIONS.map((opt) => (
            <button
              key={opt}
              type="button"
              onClick={() => setStat(opt)}
              className={
                stat === opt
                  ? "rounded-lg bg-amber-500 px-2.5 py-1 text-xs font-semibold uppercase text-slate-950 cursor-pointer"
                  : "rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 py-1 text-xs uppercase text-[var(--text-secondary)] hover:text-[var(--text-primary)] cursor-pointer"
              }
            >
              {opt}
            </button>
          ))}
        </div>

      </div>

      {error && (
        <div className="rounded-lg border border-rose-500/40 bg-rose-500/10 px-3 py-2 text-xs text-rose-300">
          {error}
        </div>
      )}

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
              <th className="px-3 py-2.5 text-right">Min</th>
              <th className="px-3 py-2.5 text-right">Real</th>
              <th className="px-3 py-2.5">Model ID</th>
            </tr>
          </thead>
          <tbody className="divide-y divide-[var(--border-hairline)]">
            {rows.length === 0 ? (
              <tr>
                <td colSpan={9} className="px-3 py-8 text-center text-[var(--text-muted)]">
                  {loading ? "Cargando comparaciones experimentales..." : "Sin capturas para esta fecha y estadística. Usá «Actualizar todo» antes del inicio de los partidos."}
                </td>
              </tr>
            ) : (
              rows.map((r) => (
                <tr key={`${r.run_id}-${r.player_id}-${r.stat}`} className="hover:bg-white/[0.02]">
                  <td className="px-3 py-2 font-medium text-[var(--text-primary)]">{r.player_name}</td>
                  <td className="px-3 py-2 text-[var(--text-secondary)]">
                    {r.team_abbreviation ?? "?"} vs {r.opponent_abbreviation ?? "?"} ({r.game_date})
                  </td>
                  <td className="px-3 py-2 uppercase font-semibold">{r.stat}</td>
                  <td className="px-3 py-2 text-right font-mono">
                    {r.active_value !== null ? r.active_value.toFixed(2) : "—"}
                  </td>
                  <td className="px-3 py-2 text-right font-mono text-amber-300">
                    {r.candidate_value.toFixed(2)}
                  </td>
                  <td className="px-3 py-2 text-right font-mono">
                    {r.delta_candidate_minus_active !== null
                      ? `${r.delta_candidate_minus_active >= 0 ? "+" : ""}${r.delta_candidate_minus_active.toFixed(2)}`
                      : "—"}
                  </td>
                  <td className="px-3 py-2 text-right font-mono">{r.candidate_minutes.toFixed(1)}</td>
                  <td className="px-3 py-2 text-right font-mono font-semibold text-emerald-400">
                    {r.actual_value !== null ? r.actual_value.toFixed(1) : "Pend."}
                  </td>
                  <td className="px-3 py-2 font-mono text-[11px] text-[var(--text-muted)]">
                    {r.model_id}
                    {r.method ? ` (${r.method})` : ""}
                  </td>
                </tr>
              ))
            )}
          </tbody>
        </table>
      </div>
    </div>
  );
}
