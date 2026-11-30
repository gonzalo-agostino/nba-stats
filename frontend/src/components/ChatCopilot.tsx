import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  History,
  Loader2,
  MessageSquarePlus,
  Send,
  Sparkles,
  Trash2,
  Wrench,
  X,
} from "lucide-react";
import { sendChatMessages, type ChatMessage } from "@/lib/api";
import { AiAnalysisBlock } from "@/components/AiAnalysisBlock";
import { cn } from "@/lib/utils";

interface ChatCopilotProps {
  activeDate?: string;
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

export function ChatCopilot({ activeDate }: ChatCopilotProps) {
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
    persistSessions(sessions);
  }, [sessions]);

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
      setSessions((prev) => [created, ...prev].slice(0, MAX_SAVED_SESSIONS));
      setActiveId(targetId);
    } else {
      nextHistory = [...messages, userMsg];
      setSessions((prev) => {
        const updated = prev.map((s) =>
          s.id === targetId ? { ...s, updatedAt: nowIso, messages: nextHistory } : s
        );
        const current = updated.find((s) => s.id === targetId);
        const others = updated.filter((s) => s.id !== targetId);
        return current ? [current, ...others] : updated;
      });
    }

    setInput("");
    setLoading(true);
    setError(null);

    try {
      const resp = await sendChatMessages(
        nextHistory.map((m) => ({ role: m.role, content: m.content })),
        activeDate
      );
      const assistantMsg: ChatMessage = {
        role: "assistant",
        content: resp.reply,
        tools_used: resp.tools_used,
      };
      const finalIso = new Date().toISOString();
      setSessions((prev) =>
        prev.map((s) =>
          s.id === targetId
            ? { ...s, updatedAt: finalIso, messages: [...s.messages, assistantMsg] }
            : s
        )
      );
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
              Historial guardado automáticamente en tu dispositivo.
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
                  "max-w-[92%] rounded-xl px-3.5 py-2.5 text-xs sm:max-w-[82%]",
                  msg.role === "user"
                    ? "bg-amber-500 font-medium text-slate-950"
                    : "border border-[var(--border-hairline)] bg-[var(--bg-canvas)] text-[var(--text-primary)]"
                )}
              >
                {msg.role === "user" ? (
                  <p className="whitespace-pre-wrap leading-relaxed">{msg.content}</p>
                ) : (
                  <div className="space-y-2">
                    <AiAnalysisBlock text={msg.content} compact />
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
