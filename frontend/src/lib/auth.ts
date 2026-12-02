export interface StoredAuthSession {
  token: string;
  expiresAt: string;
  role: string;
}

const STORAGE_KEY = "nba_stats_auth_session";
const PRIVATE_CACHE_KEYS = [
  "nba_perf_summary_v1",
  "nba_chat_sessions_v1",
  "nba_chat_active_id_v1",
];

type AuthChangeListener = (session: StoredAuthSession | null) => void;
type AuthRequiredListener = (message: string) => void;

const authChangeListeners = new Set<AuthChangeListener>();
const authRequiredListeners = new Set<AuthRequiredListener>();

export function clearPrivateClientCaches(): void {
  try {
    for (const key of PRIVATE_CACHE_KEYS) {
      window.localStorage.removeItem(key);
    }
  } catch {
    // Ignore storage failures
  }
}

function isExpired(expiresAt: string): boolean {
  const ts = Date.parse(expiresAt);
  if (Number.isNaN(ts)) return true;
  // Treat token as expired 15 seconds before actual exp to avoid clock-skew 401s
  return ts <= Date.now() + 15_000;
}

export function getStoredAuthSession(): StoredAuthSession | null {
  try {
    const raw = window.localStorage.getItem(STORAGE_KEY);
    if (!raw) return null;
    const parsed = JSON.parse(raw) as Partial<StoredAuthSession>;
    if (
      typeof parsed?.token !== "string" ||
      !parsed.token ||
      typeof parsed?.expiresAt !== "string"
    ) {
      window.localStorage.removeItem(STORAGE_KEY);
      clearPrivateClientCaches();
      return null;
    }
    if (isExpired(parsed.expiresAt)) {
      window.localStorage.removeItem(STORAGE_KEY);
      clearPrivateClientCaches();
      return null;
    }
    return {
      token: parsed.token,
      expiresAt: parsed.expiresAt,
      role: typeof parsed.role === "string" ? parsed.role : "user",
    };
  } catch {
    return null;
  }
}

export function getStoredAuthToken(): string | null {
  return getStoredAuthSession()?.token ?? null;
}

export function saveAuthSession(session: StoredAuthSession): void {
  try {
    window.localStorage.setItem(STORAGE_KEY, JSON.stringify(session));
  } catch {
    // Ignore storage quota / private mode failures
  }
  for (const listener of authChangeListeners) {
    listener(session);
  }
}

export function clearAuthSession(): void {
  try {
    window.localStorage.removeItem(STORAGE_KEY);
  } catch {
    // Ignore storage failures
  }
  clearPrivateClientCaches();
  for (const listener of authChangeListeners) {
    listener(null);
  }
}

export function notifyAuthRequired(message: string): void {
  for (const listener of authRequiredListeners) {
    listener(message);
  }
}

export function subscribeAuthChange(listener: AuthChangeListener): () => void {
  authChangeListeners.add(listener);
  return () => {
    authChangeListeners.delete(listener);
  };
}

export function subscribeAuthRequired(listener: AuthRequiredListener): () => void {
  authRequiredListeners.add(listener);
  return () => {
    authRequiredListeners.delete(listener);
  };
}
