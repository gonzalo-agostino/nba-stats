import { useState, type FormEvent } from "react";
import { Loader2, Lock, LogOut, ShieldCheck, X } from "lucide-react";
import { loginSession, logoutSession } from "@/lib/api";
import type { StoredAuthSession } from "@/lib/auth";

interface AuthModalProps {
  open: boolean;
  reason?: string | null;
  session: StoredAuthSession | null;
  authRequired: boolean;
  onClose: () => void;
  onAuthenticated: () => void;
}

export function AuthModal({
  open,
  reason,
  session,
  authRequired,
  onClose,
  onAuthenticated,
}: AuthModalProps) {
  const [password, setPassword] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  if (!open) return null;

  async function handleSubmit(e: FormEvent) {
    e.preventDefault();
    if (!password.trim() || submitting) return;
    setSubmitting(true);
    setError(null);
    try {
      await loginSession(password);
      setPassword("");
      onAuthenticated();
      onClose();
    } catch (err) {
      setError(err instanceof Error ? err.message : "No se pudo iniciar sesión.");
    } finally {
      setSubmitting(false);
    }
  }

  async function handleLogout() {
    setSubmitting(true);
    setError(null);
    try {
      await logoutSession();
      onClose();
    } finally {
      setSubmitting(false);
    }
  }

  const expiresLabel = session?.expiresAt
    ? new Date(session.expiresAt).toLocaleString("es-AR", {
        day: "2-digit",
        month: "2-digit",
        hour: "2-digit",
        minute: "2-digit",
      })
    : null;

  return (
    <div
      className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-xs"
      role="dialog"
      aria-modal="true"
      aria-label="Autenticación de sesión"
    >
      <div className="w-full max-w-sm rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-5 shadow-2xl">
        <div className="flex items-start justify-between gap-3">
          <div className="flex items-center gap-2">
            {session ? (
              <ShieldCheck className="h-5 w-5 text-emerald-500" />
            ) : (
              <Lock className="h-5 w-5 text-amber-500" />
            )}
            <h2 className="text-sm font-semibold text-[var(--text-primary)]">
              {session ? "Sesión activa" : "Iniciar sesión"}
            </h2>
          </div>
          <button
            type="button"
            onClick={onClose}
            aria-label="Cerrar"
            className="rounded-md p-1 text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
          >
            <X className="h-4 w-4" />
          </button>
        </div>

        {!authRequired ? (
          <p className="mt-3 text-xs text-[var(--text-secondary)]">
            El backend está ejecutándose en modo desarrollo local sin autenticación obligatoria.
          </p>
        ) : session ? (
          <div className="mt-4 space-y-4">
            <div className="rounded-xl border border-emerald-500/25 bg-emerald-500/10 p-3 text-xs text-[var(--text-secondary)]">
              <p className="font-medium text-emerald-400">Acceso habilitado</p>
              <p className="mt-1">
                Podés sincronizar datos, capturar líneas, guardar combinadas y usar las herramientas
                de IA.
              </p>
              {expiresLabel ? (
                <p className="mt-2 text-[11px] text-[var(--text-muted)]">
                  Vence: <span className="num font-medium">{expiresLabel}</span>
                </p>
              ) : null}
            </div>
            <button
              type="button"
              onClick={() => void handleLogout()}
              disabled={submitting}
              className="inline-flex w-full items-center justify-center gap-2 rounded-xl border border-rose-500/40 bg-rose-500/10 px-4 py-2.5 text-xs font-semibold text-rose-400 hover:bg-rose-500/20 disabled:opacity-50 cursor-pointer"
            >
              <LogOut className="h-3.5 w-3.5" />
              Cerrar sesión
            </button>
          </div>
        ) : (
          <form onSubmit={handleSubmit} className="mt-3 space-y-3">
            <p className="text-xs text-[var(--text-secondary)]">
              {reason ||
                "Ingresá tu clave de acceso para habilitar sincronización, captura de líneas, Paper Trading e IA."}
            </p>
            <div>
              <label
                htmlFor="auth-password-input"
                className="mb-1 block text-[11px] font-medium text-[var(--text-muted)]"
              >
                Contraseña
              </label>
              <input
                id="auth-password-input"
                type="password"
                autoComplete="current-password"
                autoFocus
                value={password}
                onChange={(e) => setPassword(e.target.value)}
                placeholder="••••••••••••"
                className="w-full rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-canvas)] px-3 py-2.5 text-sm text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:border-amber-500 focus:outline-none"
              />
            </div>

            {error ? (
              <p className="rounded-lg border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-400">
                {error}
              </p>
            ) : null}

            <button
              type="submit"
              disabled={submitting || !password.trim()}
              className="inline-flex w-full items-center justify-center gap-2 rounded-xl bg-amber-500 px-4 py-2.5 text-xs font-semibold text-slate-950 hover:opacity-90 disabled:opacity-50 cursor-pointer"
            >
              {submitting ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Lock className="h-3.5 w-3.5" />}
              {submitting ? "Verificando..." : "Desbloquear"}
            </button>
          </form>
        )}
      </div>
    </div>
  );
}
