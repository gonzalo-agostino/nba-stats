import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  CheckCircle2,
  History,
  Layers,
  Loader2,
  MessageSquarePlus,
  Send,
  Sparkles,
  Trash2,
  TrendingUp,
  Trophy,
  Wrench,
  X,
} from "lucide-react";
import { sendChatMessages, type ChatCard, type ChatMessage } from "@/lib/api";
import { subscribeAuthChange } from "@/lib/auth";
import { AiAnalysisBlock } from "@/components/AiAnalysisBlock";
import type { OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import { cn, formatParlayLegOddsSource, formatParlayOddsSource, formatSigned } from "@/lib/utils";

interface ChatCopilotProps {
  activeDate?: string;
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
}

interface SavedChatSession {
  id: string;
  title: string;
  updatedAt: string;
  messages: ChatMessage[];
}

const CHAT_SESSIONS_KEY = "nba_chat_sessions_v1";
const CHAT_ACTIVE_ID_KEY = "nba_chat_active_id_v1";
const MAX_SAVED_SESSIONS = 40;

const SUGGESTED_PROMPTS = [
  "¿Cuáles son los mejores picks recomendables de hoy?",
  "Armame una combinada cuota 4 con PTS y AST",
  "Puntos proyectados de KCP contra Philadelphia 76ers sin Embiid",
  "¿Qué mercados me están dando mejor Win Rate y ROI?",
];

function loadSessions(): SavedChatSession[] {
  try {
    const raw = localStorage.getItem(CHAT_SESSIONS_KEY);
    if (!raw) return [];
    const parsed = JSON.parse(raw);
    if (!Array.isArray(parsed)) return [];
    return parsed.filter(
      (s): s is SavedChatSession =>
        Boolean(s && typeof s.id === "string" && Array.isArray(s.messages))
    );
  } catch {
    return [];
  }
}

function persistSessions(sessions: SavedChatSession[]): void {
  try {
    localStorage.setItem(
      CHAT_SESSIONS_KEY,
      JSON.stringify(sessions.slice(0, MAX_SAVED_SESSIONS))
    );
  } catch {
    // ignore storage quota errors
  }
}

function loadActiveSessionId(sessions: SavedChatSession[]): string | null {
  try {
    const id = localStorage.getItem(CHAT_ACTIVE_ID_KEY);
    if (id && sessions.some((s) => s.id === id)) return id;
    return sessions[0]?.id ?? null;
  } catch {
    return sessions[0]?.id ?? null;
  }
}

function makeSessionTitle(firstMessage: string): string {
  const clean = firstMessage.replace(/\s+/g, " ").trim();
  return clean.length > 54 ? `${clean.slice(0, 54)}…` : clean;
}

function formatShortDate(iso: string): string {
  try {
    const d = new Date(iso);
    return d.toLocaleDateString("es-AR", {
      day: "2-digit",
      month: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  } catch {
    return "";
  }
}

function chatMessageContent(message: ChatMessage): string {
  if (message.role !== "assistant") return message.content;
  const hasLegacyParlayCard = message.cards?.some(
    (card) => card.type === "parlay" && card.parlays.some((parlay) => !parlay.probability_status)
  );
  if (hasLegacyParlayCard) {
    return "Consultá las cuotas teóricas y su procedencia en las tarjetas. La probabilidad conjunta y el EV no están disponibles.";
  }
  const contentWithoutMarkdown = message.content.replace(/[*_`]/g, "");
  const unsupportedEstimate =
    /\b(?:probabilidad conjunta|EV(?:\s+estimado)?|valor esperado)\s*(?:de|es(?: de)?|:|=)?\s*[+-]?\d/i.test(contentWithoutMarkdown) ||
    /\bprobabilidad(?:\s+estimada)?\s*(?:de|es(?: de)?|:|=)?\s*\d+(?:[.,]\d+)?\s*(?:%|por ciento)|\b\d+(?:[.,]\d+)?\s*(?:%|por ciento)\s+de\s+probabilidad\b/i.test(contentWithoutMarkdown);
  if (unsupportedEstimate) {
    return "La probabilidad conjunta y el EV no están disponibles.";
  }
  return message.content;
}

function ChatCardsBlock({
  cards,
  onOpenPlayer,
}: {
  cards: ChatCard[];
  onOpenPlayer?: (req: OpenPlayerCardRequest) => void;
}) {
  if (!cards || cards.length === 0) return null;

  return (
    <div className="space-y-2.5 pt-1">
      {cards.map((card, idx) => {
        if (card.type === "props" && card.items.length > 0) {
          return (
            <div key={idx} className="space-y-1.5">
              <div className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wide text-[var(--text-muted)]">
                <TrendingUp className="h-3 w-3 text-amber-500" />
                <span>Picks recomendados {card.game_date ? `(${card.game_date})` : ""}</span>
              </div>
              <div className="grid grid-cols-1 gap-1.5 sm:grid-cols-2">
                {card.items.map((it, i) => (
                  <button
                    key={i}
                    type="button"
                    onClick={() =>
                      onOpenPlayer?.({
                        playerName: it.player,
                        preferredStat: it.stat,
                      })
                    }
                    className="w-full text-left rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-2.5 space-y-1 hover:border-amber-500/60 transition-colors group cursor-pointer"
                  >
                    <div className="flex items-center justify-between gap-2">
                      <div className="min-w-0">
                        <div className="truncate text-xs font-bold text-[var(--text-primary)] group-hover:text-amber-500 transition-colors">
                          {it.player}
                        </div>
                        <div className="num text-[10px] text-[var(--text-muted)]">
                          {it.team} vs {it.opp}
                        </div>
                      </div>
                      <span
                        className={cn(
                          "num shrink-0 rounded px-1.5 py-0.5 text-[10px] font-bold",
                          it.side === "OVER"
                            ? "bg-emerald-500/15 text-emerald-500"
                            : "bg-sky-500/15 text-sky-400"
                        )}
                      >
                        {it.side} {it.line} {it.stat}
                      </span>
                    </div>
                    <div className="num flex flex-wrap items-center justify-between gap-1 border-t border-[var(--border-hairline)] pt-1 text-[10px]">
                      <span className="text-[var(--text-secondary)]">
                        Cuota <strong className="text-[var(--text-primary)]">{it.odds.toFixed(2)}</strong>
                      </span>
                      <span className="text-amber-500 font-semibold">
                        ML {it.ml_proj.toFixed(1)}
                      </span>
                      <span className="text-emerald-500 font-semibold">
                        L10 {it.l10.split(" ")[0]}
                      </span>
                      {it.ml_agrees ? (
                        <span className="inline-flex items-center gap-0.5 text-emerald-500 font-semibold">
                          <CheckCircle2 className="h-2.5 w-2.5" />
                          ML
                        </span>
                      ) : null}
                    </div>
                  </button>
                ))}
              </div>
            </div>
          );
        }

        if (card.type === "parlay" && card.parlays.length > 0) {
          return (
            <div key={idx} className="space-y-2">
              {card.parlays.map((p, pi) => (
                <div
                  key={pi}
                  className="rounded-lg border border-amber-500/35 bg-[var(--bg-panel)] p-2.5 space-y-2"
                >
                  <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] pb-1.5">
                    <div className="flex items-center gap-1.5">
                      <Layers className="h-3.5 w-3.5 text-amber-500" />
                      <span className="text-xs font-bold text-[var(--text-primary)]">
                        {p.probability_status ? p.strategy : `Combinada #${pi + 1}`}
                      </span>
                    </div>
                    <div className="num flex items-center gap-2 text-[11px]">
                      <span className="rounded bg-amber-500/15 px-1.5 py-0.5 font-bold text-amber-500">
                        Cuota teórica x{p.combined_odds.toFixed(2)}
                      </span>
                    </div>
                  </div>
                  <p className="text-[11px] text-[var(--text-muted)]">
                    {formatParlayOddsSource(p.legs)}
                  </p>
                  <div className="divide-y divide-[var(--border-hairline)]">
                    {p.legs.map((lg, li) => (
                      <div
                        key={li}
                        className="flex items-center justify-between gap-2 py-1 text-[11px]"
                      >
                        <div className="min-w-0">
                          <button
                            type="button"
                            onClick={() =>
                              onOpenPlayer?.({
                                playerId: lg.player_id,
                                playerName: lg.player_name,
                                preferredStat: lg.stat,
                                preferredPickId: lg.pick_id,
                              })
                            }
                            className="font-semibold text-[var(--text-primary)] hover:text-amber-500 transition-colors cursor-pointer"
                          >
                            {lg.player_name}
                          </button>{" "}
                          <span className="num text-[10px] text-[var(--text-muted)]">
                            ({lg.team_abbreviation} vs {lg.opponent_abbreviation})
                          </span>
                        </div>
                        <div className="num flex shrink-0 items-center gap-1.5">
                          <span
                            className={cn(
                              "font-semibold",
                              lg.side === "OVER" ? "text-emerald-500" : "text-sky-400"
                            )}
                          >
                            {lg.side} {lg.line} {lg.stat.toUpperCase()}
                          </span>
                          <span className="text-[var(--text-muted)]">
                            @{lg.odds_decimal.toFixed(2)} ({formatParlayLegOddsSource(lg.odds_source)})
                          </span>
                        </div>
                      </div>
                    ))}
                  </div>
                </div>
              ))}
            </div>
          );
        }

        if (card.type === "simulation" && card.data) {
          const d = card.data;
          return (
            <div
              key={idx}
              className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-2.5 space-y-2"
            >
              <div className="flex flex-wrap items-center justify-between gap-1.5">
                <div className="flex items-center gap-1.5">
                  <Sparkles className="h-3.5 w-3.5 text-amber-500" />
                  <button
                    type="button"
                    onClick={() => onOpenPlayer?.({ playerName: d.player_name })}
                    className="text-xs font-bold text-[var(--text-primary)] hover:text-amber-500 transition-colors cursor-pointer"
                  >
                    {d.player_name}
                  </button>
                  <span className="num text-[10px] text-[var(--text-muted)]">
                    {d.team} {d.is_home ? "vs" : "@"} {d.opponent}
                  </span>
                </div>
                <div className="flex flex-wrap items-center gap-1">
                  {d.teammates_out && d.teammates_out.length > 0 ? (
                    <span className="rounded bg-rose-500/10 px-1.5 py-0.5 text-[10px] text-rose-400">
                      Sin {d.teammates_out.join(", ")}
                    </span>
                  ) : null}
                  {d.opponents_out && d.opponents_out.length > 0 ? (
                    <span className="rounded bg-sky-500/10 px-1.5 py-0.5 text-[10px] text-sky-400">
                      Rival sin {d.opponents_out.join(", ")}
                    </span>
                  ) : null}
                </div>
              </div>
              <div className="num grid grid-cols-5 gap-1.5 text-center">
                {(["min", "pts", "reb", "ast", "pra"] as const).map((k) => {
                  const val = d.scenario_projection[k] ?? 0;
                  const delta = d.deltas[k] ?? 0;
                  return (
                    <div
                      key={k}
                      className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-subtle)] py-1.5"
                    >
                      <div className="text-[9px] uppercase text-[var(--text-muted)]">{k}</div>
                      <div className="text-xs font-bold text-amber-500">{val.toFixed(1)}</div>
                      {Math.abs(delta) >= 0.1 ? (
                        <div
                          className={cn(
                            "text-[9px] font-semibold",
                            delta > 0 ? "text-emerald-500" : "text-rose-500"
                          )}
                        >
                          {formatSigned(delta, 1)}
                        </div>
                      ) : null}
                    </div>
                  );
                })}
              </div>
            </div>
          );
        }

        if (card.type === "performance" && card.data?.singles_overall) {
          const ov = card.data.singles_overall;
          return (
            <div
              key={idx}
              className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-2.5 space-y-1.5"
            >
              <div className="flex items-center gap-1.5 text-[10px] font-semibold uppercase tracking-wide text-[var(--text-muted)]">
                <Trophy className="h-3 w-3 text-amber-500" />
                <span>Tu rendimiento acumulado</span>
              </div>
              <div className="num grid grid-cols-4 gap-1.5 text-center">
                <div className="rounded-md bg-[var(--bg-subtle)] py-1.5">
                  <div className="text-[9px] text-[var(--text-muted)]">Win Rate</div>
                  <div className="text-xs font-bold text-[var(--text-primary)]">
                    {ov.win_rate_pct !== null ? `${ov.win_rate_pct.toFixed(1)}%` : "—"}
                  </div>
                </div>
                <div className="rounded-md bg-[var(--bg-subtle)] py-1.5">
                  <div className="text-[9px] text-[var(--text-muted)]">ROI</div>
                  <div
                    className={cn(
                      "text-xs font-bold",
                      (ov.roi_pct ?? 0) >= 0 ? "text-emerald-500" : "text-rose-500"
                    )}
                  >
                    {ov.roi_pct !== null ? `${formatSigned(ov.roi_pct, 1)}%` : "—"}
                  </div>
                </div>
                <div className="rounded-md bg-[var(--bg-subtle)] py-1.5">
                  <div className="text-[9px] text-[var(--text-muted)]">Unidades</div>
                  <div
                    className={cn(
                      "text-xs font-bold",
                      ov.net_units >= 0 ? "text-emerald-500" : "text-rose-500"
                    )}
                  >
                    {formatSigned(ov.net_units, 1)}u
                  </div>
                </div>
                <div className="rounded-md bg-[var(--bg-subtle)] py-1.5">
                  <div className="text-[9px] text-[var(--text-muted)]">Record</div>
                  <div className="text-xs font-bold text-[var(--text-primary)]">
                    {ov.wins}-{ov.losses}
                  </div>
                </div>
              </div>
            </div>
          );
        }

        return null;
      })}
    </div>
  );
}

export function ChatCopilot({ activeDate, onOpenPlayer }: ChatCopilotProps) {
  const [sessions, setSessions] = useState<SavedChatSession[]>(() => loadSessions());
  const [activeId, setActiveId] = useState<string | null>(() =>
    loadActiveSessionId(loadSessions())
  );
  const [historyOpen, setHistoryOpen] = useState(false);
  const [input, setInput] = useState("");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const bottomRef = useRef<HTMLDivElement>(null);

  const activeSession = sessions.find((s) => s.id === activeId) ?? null;
  const messages = activeSession?.messages ?? [];

  useEffect(() => {
    if (sessions.length === 0) {
      try {
        localStorage.removeItem(CHAT_SESSIONS_KEY);
      } catch {
        // ignore storage errors
      }
      return;
    }
    persistSessions(sessions);
  }, [sessions]);

  useEffect(() => {
    return subscribeAuthChange((next) => {
      if (next === null) {
        setSessions([]);
        setActiveId(null);
        setError(null);
      }
    });
  }, []);

  useEffect(() => {
    try {
      if (activeId) {
        localStorage.setItem(CHAT_ACTIVE_ID_KEY, activeId);
      } else {
        localStorage.removeItem(CHAT_ACTIVE_ID_KEY);
      }
    } catch {
      // ignore storage errors
    }
  }, [activeId]);

  useEffect(() => {
    bottomRef.current?.scrollIntoView({ behavior: "smooth" });
  }, [messages.length, loading]);

  function handleNewChat() {
    setActiveId(null);
    setError(null);
    setHistoryOpen(false);
  }

  function handleSelectSession(id: string) {
    setActiveId(id);
    setError(null);
    setHistoryOpen(false);
  }

  function handleDeleteSession(id: string) {
    setSessions((prev) => {
      const next = prev.filter((s) => s.id !== id);
      persistSessions(next);
      if (activeId === id) {
        setActiveId(next[0]?.id ?? null);
      }
      return next;
    });
  }

  async function handleSend(textOverride?: string) {
    const text = (textOverride ?? input).trim();
    if (!text || loading) return;

    const nowIso = new Date().toISOString();
    const userMsg: ChatMessage = { role: "user", content: text };
    let targetId = activeId;
    let nextHistory: ChatMessage[];

    if (!targetId || !sessions.some((s) => s.id === targetId)) {
      targetId = `chat_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
      nextHistory = [userMsg];
      const created: SavedChatSession = {
        id: targetId,
        title: makeSessionTitle(text),
        updatedAt: nowIso,
        messages: nextHistory,
      };
      setSessions((prev) => {
        const next = [created, ...prev].slice(0, MAX_SAVED_SESSIONS);
        persistSessions(next);
        return next;
      });
      setActiveId(targetId);
    } else {
      nextHistory = [...messages, userMsg];
      setSessions((prev) => {
        const updated = prev.map((s) =>
          s.id === targetId ? { ...s, updatedAt: nowIso, messages: nextHistory } : s
        );
        const current = updated.find((s) => s.id === targetId);
        const others = updated.filter((s) => s.id !== targetId);
        const next = current ? [current, ...others] : updated;
        persistSessions(next);
        return next;
      });
    }

    setInput("");
    setLoading(true);
    setError(null);

    try {
      const resp = await sendChatMessages(
        nextHistory.map((m) => ({ role: m.role, content: chatMessageContent(m) })),
        activeDate
      );
      const assistantMsg: ChatMessage = {
        role: "assistant",
        content: resp.reply,
        tools_used: resp.tools_used,
        cards: resp.cards ?? [],
      };
      const finalIso = new Date().toISOString();
      setSessions((prev) => {
        const next = prev.map((s) =>
          s.id === targetId
            ? { ...s, updatedAt: finalIso, messages: [...s.messages, assistantMsg] }
            : s
        );
        persistSessions(next);
        return next;
      });
    } catch (err) {
      setError(err instanceof Error ? err.message : "Error consultando al copiloto IA.");
    } finally {
      setLoading(false);
    }
  }

  function onSubmit(e: FormEvent) {
    e.preventDefault();
    void handleSend();
  }

  return (
    <div className="ui-card flex h-[calc(100dvh-13.5rem)] flex-col overflow-hidden sm:h-[calc(100vh-8.5rem)]">
      {/* Header */}
      <div className="flex flex-wrap items-center justify-between gap-2 border-b border-[var(--border-hairline)] px-3.5 py-2.5 sm:px-4">
        <div className="flex items-center gap-2 min-w-0">
          <div className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-lg bg-amber-500/15 text-amber-500">
            <Sparkles className="h-4 w-4" />
          </div>
          <div className="min-w-0">
            <h2 className="truncate text-xs font-bold text-[var(--text-primary)] sm:text-sm">
              Copiloto IA · NBA Stats
            </h2>
            <p className="truncate text-[10px] text-[var(--text-muted)] sm:text-[11px]">
              Respuestas con tarjetas en vivo e historial guardado automáticamente.
            </p>
          </div>
        </div>

        <div className="flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => setHistoryOpen((v) => !v)}
            className={cn(
              "inline-flex h-8 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors sm:h-7 sm:text-[11px] cursor-pointer",
              historyOpen
                ? "border-amber-500 bg-amber-500/15 text-amber-500"
                : "border-[var(--border-hairline)] bg-[var(--bg-subtle)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
            )}
          >
            <History className="h-3.5 w-3.5" />
            <span>Historial ({sessions.length})</span>
          </button>

          {messages.length > 0 ? (
            <button
              type="button"
              onClick={handleNewChat}
              className="inline-flex h-8 items-center gap-1 rounded-lg bg-amber-500 px-2.5 text-xs font-semibold text-slate-950 hover:opacity-90 sm:h-7 sm:text-[11px] cursor-pointer"
            >
              <MessageSquarePlus className="h-3.5 w-3.5" />
              <span>Nuevo</span>
            </button>
          ) : null}
        </div>
      </div>

      {/* Collapsible Saved Chat History Drawer */}
      {historyOpen ? (
        <div className="max-h-60 overflow-y-auto border-b border-[var(--border-hairline)] bg-[var(--bg-canvas)] p-2.5 space-y-1.5">
          <div className="flex items-center justify-between px-1 pb-1">
            <span className="text-[11px] font-semibold text-[var(--text-secondary)]">
              Conversaciones guardadas ({sessions.length})
            </span>
            <button
              type="button"
              onClick={() => setHistoryOpen(false)}
              aria-label="Cerrar historial"
              className="text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <X className="h-3.5 w-3.5" />
            </button>
          </div>
          {sessions.length === 0 ? (
            <div className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3 py-4 text-center text-xs text-[var(--text-muted)]">
              Todavía no hay chats guardados. Escribí tu primera consulta y se guardará automáticamente.
            </div>
          ) : (
            sessions.map((s) => {
              const isCurrent = s.id === activeId;
              return (
                <div
                  key={s.id}
                  className={cn(
                    "flex items-center justify-between gap-2 rounded-lg border px-2.5 py-2 transition-colors",
                    isCurrent
                      ? "border-amber-500/60 bg-amber-500/10"
                      : "border-[var(--border-hairline)] bg-[var(--bg-panel)] hover:bg-[var(--bg-subtle)]"
                  )}
                >
                  <button
                    type="button"
                    onClick={() => handleSelectSession(s.id)}
                    className="min-w-0 flex-1 text-left cursor-pointer"
                  >
                    <div className="truncate text-xs font-semibold text-[var(--text-primary)]">
                      {s.title}
                    </div>
                    <div className="num mt-0.5 text-[10px] text-[var(--text-muted)]">
                      {formatShortDate(s.updatedAt)} · {s.messages.length} mensajes
                    </div>
                  </button>
                  <button
                    type="button"
                    onClick={() => handleDeleteSession(s.id)}
                    aria-label="Eliminar chat"
                    className="inline-flex h-7 w-7 shrink-0 items-center justify-center rounded-md text-[var(--text-muted)] hover:bg-rose-500/10 hover:text-rose-500 cursor-pointer"
                  >
                    <Trash2 className="h-3.5 w-3.5" />
                  </button>
                </div>
              );
            })
          )}
        </div>
      ) : null}

      {/* Messages area */}
      <div className="flex-1 space-y-3 overflow-y-auto p-3.5 sm:p-4">
        {messages.length === 0 ? (
          <div className="mx-auto flex max-w-xl flex-col items-center justify-center py-6 text-center sm:py-10">
            <div className="inline-flex h-11 w-11 items-center justify-center rounded-full bg-amber-500/15 text-amber-500">
              <Sparkles className="h-5 w-5" />
            </div>
            <h3 className="mt-3 text-sm font-bold text-[var(--text-primary)]">
              Preguntame lo que quieras sobre la jornada NBA
            </h3>
            <p className="mt-1 text-xs text-[var(--text-muted)]">
              Puedo recomendar picks de hoy, armar combinadas por cuota, simular escenarios What-If con bajas o analizar tu Win Rate real.
            </p>

            <div className="mt-5 grid w-full grid-cols-1 gap-2 sm:grid-cols-2">
              {SUGGESTED_PROMPTS.map((prompt) => (
                <button
                  key={prompt}
                  type="button"
                  onClick={() => void handleSend(prompt)}
                  className="rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-2.5 text-left text-xs font-medium text-[var(--text-primary)] transition-colors hover:border-amber-500 hover:bg-[var(--bg-hover)] cursor-pointer"
                >
                  {prompt}
                </button>
              ))}
            </div>
          </div>
        ) : (
          messages.map((msg, idx) => (
            <div
              key={idx}
              className={cn(
                "flex w-full",
                msg.role === "user" ? "justify-end" : "justify-start"
              )}
            >
              <div
                className={cn(
                  "max-w-[95%] rounded-xl px-3.5 py-2.5 text-xs sm:max-w-[85%]",
                  msg.role === "user"
                    ? "bg-amber-500 font-medium text-slate-950"
                    : "border border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[var(--text-primary)]"
                )}
              >
                {msg.role === "user" ? (
                  <p className="whitespace-pre-wrap leading-relaxed">{msg.content}</p>
                ) : (
                  <div className="space-y-2.5">
                    <AiAnalysisBlock text={chatMessageContent(msg)} compact />
                    {msg.cards && msg.cards.length > 0 ? (
                      <ChatCardsBlock cards={msg.cards} onOpenPlayer={onOpenPlayer} />
                    ) : null}
                    {msg.tools_used && msg.tools_used.length > 0 ? (
                      <div className="flex flex-wrap items-center gap-1 border-t border-[var(--border-hairline)] pt-1.5 text-[10px] text-[var(--text-muted)]">
                        <Wrench className="h-2.5 w-2.5" />
                        <span>Datos en vivo:</span>
                        {msg.tools_used.map((tool) => (
                          <span
                            key={tool}
                            className="rounded bg-[var(--bg-subtle)] px-1.5 py-px font-medium text-[var(--text-secondary)]"
                          >
                            {tool}
                          </span>
                        ))}
                      </div>
                    ) : null}
                  </div>
                )}
              </div>
            </div>
          ))
        )}

        {loading ? (
          <div className="flex justify-start">
            <div className="inline-flex items-center gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3.5 py-2.5 text-xs text-[var(--text-muted)]">
              <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" />
              Consultando datos en vivo de la plataforma...
            </div>
          </div>
        ) : null}

        {error ? (
          <div className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-500">
            {error}
          </div>
        ) : null}

        <div ref={bottomRef} />
      </div>

      {/* Input form */}
      <form
        onSubmit={onSubmit}
        className="flex items-center gap-2 border-t border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2.5"
      >
        <input
          type="text"
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={loading}
          placeholder="Ej: Puntos de KCP contra PHI sin Embiid, o mejores picks de hoy..."
          className="h-10 min-w-0 flex-1 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3 text-[13px] text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:border-amber-500 focus:outline-none disabled:opacity-60 sm:h-9 sm:text-xs"
        />
        <button
          type="submit"
          disabled={loading || input.trim().length < 2}
          aria-label="Enviar consulta"
          className="inline-flex h-10 shrink-0 items-center gap-1.5 rounded-lg bg-amber-500 px-3.5 text-xs font-bold text-slate-950 hover:opacity-90 disabled:opacity-40 sm:h-9 cursor-pointer"
        >
          {loading ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Send className="h-3.5 w-3.5" />}
          <span className="hidden sm:inline">Enviar</span>
        </button>
      </form>
    </div>
  );
}
