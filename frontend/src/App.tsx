import { useEffect, useRef, useState, type FormEvent } from "react";
import {
  AlertTriangle,
  BarChart3,
  Check,
  ChevronLeft,
  ChevronRight,
  Download,
  FlaskConical,
  Layers,
  LayoutGrid,
  Loader2,
  Lock,
  MessageSquare,
  Moon,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  Sun,
  TrendingUp,
  Trophy,
  X,
  Zap,
} from "lucide-react";
import {
  explainScenario,
  fetchActualGameBoxscore,
  fetchAuthStatus,
  fetchHealth,
  fetchTeams,
  fetchTodaySlate,
  fetchUsageStatus,
  searchPlayers,
  simulateGame,
  snapshotDailyProps,
  syncWarehouse,
  triggerShadowCapture,
  type ActualGameBoxscoreResponse,
  type ExplainResponse,
  type GameSimulationResponse,
  type PlayerSearchItem,
  type PropBoardGameMeta,
  type PropBoardItem,
  type SlateGameItem,
  type ShadowCaptureResponse,
  type TeamBoxscoreRow,
  type TeamItem,
  type TeamSimulationResponse,
  type UsageStatusResponse,
} from "@/lib/api";
import {
  clearAuthSession,
  getStoredAuthSession,
  subscribeAuthChange,
  subscribeAuthRequired,
  type StoredAuthSession,
} from "@/lib/auth";
import { ActualGameBoxscoreView } from "@/components/ActualGameBoxscoreView";
import { AuthModal } from "@/components/AuthModal";
import { ChatCopilot } from "@/components/ChatCopilot";
import { ParlayBuilderModal } from "@/components/ParlayBuilderModal";
import { PlayerAvatar } from "@/components/PlayerAvatar";
import { PerformanceView } from "@/components/PerformanceView";
import { PlayerCardModal, type OpenPlayerCardRequest } from "@/components/PlayerCardModal";
import { PropsBoardView } from "@/components/PropsBoardView";
import { ShadowCompareView } from "@/components/ShadowCompareView";
import { SlateRadarView } from "@/components/SlateRadarView";
import { TeamBoxscoreTable, type StatViewMode } from "@/components/TeamBoxscoreTable";
import { cn, formatSigned } from "@/lib/utils";

function shiftIsoDate(isoDate: string, deltaDays: number): string {
  const base = isoDate ? new Date(`${isoDate}T12:00:00Z`) : new Date();
  base.setUTCDate(base.getUTCDate() + deltaDays);
  return base.toISOString().slice(0, 10);
}

function currentNbaDate() {
  const parts = new Intl.DateTimeFormat("en-CA", {
    timeZone: "America/New_York",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    hourCycle: "h23",
  }).formatToParts(new Date());
  const part = (name: string) => parts.find((entry) => entry.type === name)?.value;
  const date = `${part("year")}-${part("month")}-${part("day")}`;
  return Number(part("hour")) < 4 ? shiftIsoDate(date, -1) : date;
}

function describeShadow(result: ShadowCaptureResponse) {
  if (result.reason === "shadow_unavailable") return "Sombra: la captura falló en el servidor.";
  if (result.reason === "no_shadow_model_configured") return "Sombra: falta configurar el candidato.";
  if (result.reason === "shadow_capture_in_flight") return "Sombra: ya había una captura en curso.";
  const freshCount = result.captured_runs ?? 0;
  const existingCount = result.already_captured_runs ?? 0;
  if (freshCount > 0) {
    const existingSuffix = existingCount > 0 ? ` (${existingCount} ya vigentes)` : "";
    return result.persistence?.mode === "ephemeral_only"
      ? `Sombra: ${freshCount} capturas con guardado durable pendiente${existingSuffix}.`
      : `Sombra: ${freshCount} capturas guardadas${existingSuffix}.`;
  }
  if (existingCount > 0) {
    const gamesCount = result.captured_games_count ?? result.eligible_games_in_slate ?? existingCount;
    return `Sombra: al día (${gamesCount} partidos ya capturados con el reporte actual).`;
  }
  if (result.teams_processed) return "Sombra: no se generaron capturas nuevas.";
  const reasons = result.skipped_games?.map((game) => game.reason) ?? [];
  if (reasons.some((reason) => ["stale_schedule_data", "ambiguous_game_status", "unknown_start_time"].includes(reason))) {
    return "Sombra: no se pudo verificar el estado prepartido de la cartelera.";
  }
  if (reasons.length) return "Sombra: la cartelera no tiene partidos elegibles antes del inicio.";
  return "Sombra: no se encontraron partidos o proyecciones para esta fecha.";
}

export function App() {
  const [darkMode, setDarkMode] = useState(true);
  const [activeTab, setActiveTab] = useState<"props" | "games" | "performance" | "chat" | "shadow">("props");
  const [syncVersion, setSyncVersion] = useState(0);
  const [installPrompt, setInstallPrompt] = useState<
    (Event & { prompt: () => Promise<void>; userChoice: Promise<{ outcome: string }> }) | null
  >(null);
  const [teams, setTeams] = useState<TeamItem[]>([]);
  const [latestGameDate, setLatestGameDate] = useState<string | null>(null);
  const [syncing, setSyncing] = useState(false);
  const [updateStatus, setUpdateStatus] = useState<string | null>(null);
  const [updateModalOpen, setUpdateModalOpen] = useState(false);
  const [usageBudget, setUsageBudget] = useState<UsageStatusResponse["odds_budget"] | null | undefined>(
    undefined
  );
  const updateInFlight = useRef(false);
  const manualSlateDate = useRef<string | undefined>(undefined);

  // Session authentication state (short-lived Bearer token)
  const [authSession, setAuthSession] = useState<StoredAuthSession | null>(() =>
    getStoredAuthSession()
  );
  const [authRequired, setAuthRequired] = useState(true);
  const [authModalOpen, setAuthModalOpen] = useState(false);
  const [authReason, setAuthReason] = useState<string | null>(null);

  // Slate & date navigation
  const [slateDate, setSlateDate] = useState(currentNbaDate);
  const [slateGames, setSlateGames] = useState<SlateGameItem[]>([]);
  const [slateLoading, setSlateLoading] = useState(false);
  const [selectedGameId, setSelectedGameId] = useState<string | null>(null);
  const slateReqSeqRef = useRef(0);

  // Unified top player search bar
  const [topInput, setTopInput] = useState("");
  const [playerMatches, setPlayerMatches] = useState<PlayerSearchItem[]>([]);
  const [dropdownOpen, setDropdownOpen] = useState(false);
  const topSearchRef = useRef<HTMLDivElement>(null);

  // Active matchup (Away @ Home)
  const [awayTeamId, setAwayTeamId] = useState<number | null>(null);
  const [homeTeamId, setHomeTeamId] = useState<number | null>(null);
  const [awayB2B, setAwayB2B] = useState(false);
  const [homeB2B, setHomeB2B] = useState(false);
  // null = auto-apply official ESPN injuries on first load of a matchup
  const [awayOutIds, setAwayOutIds] = useState<number[] | null>(null);
  const [homeOutIds, setHomeOutIds] = useState<number[] | null>(null);
  const [autoApplyInjuries, setAutoApplyInjuries] = useState(true);

  // Full game simulation result & post-game actual boxscore audit
  const [gameData, setGameData] = useState<GameSimulationResponse | null>(null);
  const [actualBoxscore, setActualBoxscore] = useState<ActualGameBoxscoreResponse | null>(null);
  const [gameViewMode, setGameViewMode] = useState<"sim" | "actual">("sim");
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState<string | null>(null);

  // Shared Boleto (locked picks across Props & Partidos) + Slate Radar navigation
  const [lockedPickIds, setLockedPickIds] = useState<string[]>([]);
  const [boardGames, setBoardGames] = useState<PropBoardGameMeta[]>([]);
  const [boardItems, setBoardItems] = useState<PropBoardItem[]>([]);
  const [propsGameFilter, setPropsGameFilter] = useState<string | null>(null);
  const [gameDetailOpen, setGameDetailOpen] = useState(false);
  const [sgpModalGame, setSgpModalGame] = useState<{ gameId: string; label: string } | null>(null);
  const [boxscoreParlayOpen, setBoxscoreParlayOpen] = useState(false);

  function toggleLockPick(pickId: string) {
    setLockedPickIds((prev) =>
      prev.includes(pickId) ? prev.filter((id) => id !== pickId) : [...prev, pickId]
    );
  }

  // Per-row expandable details, stat view, universal player card modal & fast AI
  const [statView, setStatView] = useState<StatViewMode>("main");
  const [expandedPlayerId, setExpandedPlayerId] = useState<number | null>(null);
  const [playerCardRequest, setPlayerCardRequest] = useState<OpenPlayerCardRequest | null>(null);
  const [aiLoadingId, setAiLoadingId] = useState<number | null>(null);

  function openPlayerCard(req: OpenPlayerCardRequest) {
    setPlayerCardRequest(req);
  }
  const [aiByPlayer, setAiByPlayer] = useState<Record<number, ExplainResponse>>({});
  const [aiError, setAiError] = useState<string | null>(null);

  useEffect(() => {
    document.documentElement.classList.toggle("dark", darkMode);
  }, [darkMode]);

  useEffect(() => {
    function onBeforeInstall(e: Event) {
      e.preventDefault();
      setInstallPrompt(
        e as Event & { prompt: () => Promise<void>; userChoice: Promise<{ outcome: string }> }
      );
    }
    window.addEventListener("beforeinstallprompt", onBeforeInstall);
    return () => window.removeEventListener("beforeinstallprompt", onBeforeInstall);
  }, []);

  async function handleInstallPwa() {
    if (!installPrompt) return;
    await installPrompt.prompt();
    await installPrompt.userChoice;
    setInstallPrompt(null);
  }

  useEffect(() => {
    function onDocClick(e: MouseEvent) {
      if (topSearchRef.current && !topSearchRef.current.contains(e.target as Node)) {
        setDropdownOpen(false);
      }
    }
    document.addEventListener("mousedown", onDocClick);
    return () => document.removeEventListener("mousedown", onDocClick);
  }, []);

  function selectSlateGame(game: SlateGameItem) {
    setSelectedGameId(game.game_id);
    setAwayTeamId(game.away_team_id);
    setHomeTeamId(game.home_team_id);
    setAwayB2B(game.away_b2b);
    setHomeB2B(game.home_b2b);
    setAwayOutIds(null);
    setHomeOutIds(null);
    setAutoApplyInjuries(true);
    setExpandedPlayerId(null);
    setAiByPlayer({});
  }

  function clearSlateGame() {
    setSelectedGameId(null);
    setAwayTeamId(null);
    setHomeTeamId(null);
    setGameData(null);
  }

  async function loadSlateForDate(targetDate: string, keepGame = false) {
    const reqId = ++slateReqSeqRef.current;
    if (targetDate !== slateDate) {
      setSlateGames([]);
      clearSlateGame();
      setPropsGameFilter(null);
      setBoardGames([]);
      setBoardItems([]);
    }
    setSlateDate(targetDate);
    setSlateLoading(true);
    try {
      const slate = await fetchTodaySlate(targetDate);
      if (reqId !== slateReqSeqRef.current) return;
      setSlateGames(slate.games);
      setSlateDate(slate.game_date);

      if (!slate.fallback && slate.games.length > 0) {
        if (!keepGame || !slate.games.some((game) => game.game_id === selectedGameId)) {
          selectSlateGame(slate.games[0]);
        }
      } else {
        clearSlateGame();
      }
      return slate;
    } catch {
      if (reqId !== slateReqSeqRef.current) return;
      setError(
        "No se pudo conectar con la API del servidor."
      );
    } finally {
      if (reqId === slateReqSeqRef.current) {
        setSlateLoading(false);
      }
    }
  }

  function navigateToSlate(date: string) {
    manualSlateDate.current = date;
    void loadSlateForDate(date);
  }

  // Keep local session state in sync with storage & 401/403 triggers
  useEffect(() => {
    const unsubChange = subscribeAuthChange((next) => setAuthSession(next));
    const unsubRequired = subscribeAuthRequired((message) => {
      setAuthReason(message);
      setAuthModalOpen(true);
    });
    return () => {
      unsubChange();
      unsubRequired();
    };
  }, []);

  // Initial bootstrap: health + auth status + teams + today's slate
  useEffect(() => {
    void fetchHealth()
      .then((h) => setLatestGameDate(h.latest_game_date))
      .catch(() => setLatestGameDate(null));

    void fetchAuthStatus()
      .then((st) => {
        setAuthRequired(st.auth_required);
        if (st.auth_required && !st.authenticated && getStoredAuthSession()) {
          clearAuthSession();
        }
      })
      .catch(() => {
        // Keep conservative default (authRequired = true)
      });

    void loadSlateForDate(currentNbaDate());
    void fetchTeams()
      .then(setTeams)
      .catch(() => {
        setError(
          "No se pudo conectar con la API del servidor."
        );
      });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  useEffect(() => {
    if (!updateModalOpen) return;
    const controller = new AbortController();
    void fetchUsageStatus(controller.signal)
      .then((res) => {
        if (!controller.signal.aborted) {
          setUsageBudget(res.odds_budget ?? null);
        }
      })
      .catch(() => {
        // Non-blocking: modal still works even if usage telemetry fails to load
      });
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === "Escape") setUpdateModalOpen(false);
    };
    window.addEventListener("keydown", onKeyDown);
    return () => {
      controller.abort();
      window.removeEventListener("keydown", onKeyDown);
    };
  }, [updateModalOpen]);

  function handleOpenUpdateModal() {
    if (updateInFlight.current) return;
    if (authRequired && !getStoredAuthSession()) {
      setAuthReason("Iniciá sesión para actualizar los datos y las capturas.");
      setAuthModalOpen(true);
      return;
    }
    setUpdateModalOpen(true);
  }

  async function handleUpdateAll(linesChoice: "free" | "saver" | "full") {
    setUpdateModalOpen(false);
    if (updateInFlight.current) return;
    if (authRequired && !getStoredAuthSession()) {
      setAuthReason("Iniciá sesión para actualizar los datos y las capturas.");
      setAuthModalOpen(true);
      return;
    }
    updateInFlight.current = true;
    setSyncing(true);
    setError(null);
    setUpdateStatus("Sincronizando resultados, lesiones y picks…");
    const selectedDate = manualSlateDate.current;
    const targetDate = selectedDate ?? currentNbaDate();
    const messages: string[] = [];
    let step = "Sincronización";
    try {
      const res = await syncWarehouse();
      setLatestGameDate(res.latest_game_date);
      messages.push(`${res.games_ingested} partidos incorporados · ${res.graded_picks?.graded ?? 0} picks calificados.`);
      step = "Cartelera";
      const slate = manualSlateDate.current === selectedDate && targetDate === (selectedDate ?? currentNbaDate())
        ? await loadSlateForDate(targetDate, targetDate === slateDate)
        : await fetchTodaySlate(targetDate);
      if (!slate) throw new Error("No se pudo cargar la fecha seleccionada.");
      const upcoming = slate.games.filter((game) =>
        game.game_state === "pre" && Date.parse(game.commence_time_utc ?? "") > Date.now()
      );
      let shadow: ShadowCaptureResponse | null | undefined;
      let linesTimedOut = false;
      if (linesChoice !== "free") {
        if (!slate.fallback && upcoming.length) {
          const modeLabel = linesChoice === "full" ? "completo (10 stats)" : "ahorro";
          setUpdateStatus(`Actualizando líneas de mercado (${modeLabel})…`);
          try {
            const snapshot = await snapshotDailyProps(targetDate, true, linesChoice, false);
            messages.push(
              `${snapshot.lines_available} líneas disponibles (${linesChoice === "full" ? "completo" : "ahorro"}) · ${snapshot.picks_registered} picks nuevos.`
            );
            shadow = snapshot.shadow_capture;
          } catch (err) {
            const msg = err instanceof Error ? err.message : "falló la captura.";
            linesTimedOut = /504|timeout|gateway|timed out/i.test(msg);
            messages.push(`Líneas: ${msg}`);
          }
        } else {
          messages.push("Líneas: sin partidos prepartido elegibles (0 créditos).");
        }
      }
      step = "Sombra";
      if (linesTimedOut) {
        messages.push("Sombra: omitida por timeout previo; reintentá en unos segundos.");
      } else {
        if (!shadow) {
          setUpdateStatus("Capturando Sombra…");
          shadow = await triggerShadowCapture(targetDate);
        }
        messages.push(describeShadow(shadow));
      }
    } catch (err) {
      messages.push(`${step}: ${err instanceof Error ? err.message : "no se pudo completar."}`);
    } finally {
      setUpdateStatus(`${targetDate} · ${messages.join(" ")}`);
      setSyncVersion((v) => v + 1);
      setSyncing(false);
      updateInFlight.current = false;
    }
  }

  // Debounced player autocomplete with AbortController to prevent stale overwrites
  useEffect(() => {
    const q = topInput.trim();
    if (q.length < 2) {
      setPlayerMatches([]);
      return;
    }
    const controller = new AbortController();
    const timer = setTimeout(() => {
      void searchPlayers(q, 8, controller.signal)
        .then((res) => {
          if (!controller.signal.aborted) setPlayerMatches(res);
        })
        .catch(() => {
          if (!controller.signal.aborted) setPlayerMatches([]);
        });
    }, 150);
    return () => {
      clearTimeout(timer);
      controller.abort();
    };
  }, [topInput]);

  // A PWA can reopen on the same document and a browser can restore it from the back/forward cache.
  const lastRefreshAtRef = useRef<number>(Date.now());
  useEffect(() => {
    const triggerBackgroundRefresh = () => {
      if (document.visibilityState !== "visible") return;

      const now = Date.now();
      const today = currentNbaDate();
      const refreshDue = now - lastRefreshAtRef.current >= 3 * 60 * 1000;
      if (!manualSlateDate.current && (today !== slateDate || refreshDue)) {
        void loadSlateForDate(today, today === slateDate);
      }
      if (!refreshDue) return;

      lastRefreshAtRef.current = now;
      void fetchHealth()
        .then((h) => setLatestGameDate(h.latest_game_date))
        .catch(() => {});
      setSyncVersion((v) => v + 1);
    };

    const intervalId = window.setInterval(triggerBackgroundRefresh, 5 * 60 * 1000);
    const onVisibility = () => {
      if (document.visibilityState === "visible") {
        manualSlateDate.current = undefined;
        triggerBackgroundRefresh();
      }
    };
    const onPageShow = (event: PageTransitionEvent) => {
      if (event.persisted) onVisibility();
    };
    document.addEventListener("visibilitychange", onVisibility);
    window.addEventListener("pageshow", onPageShow);
    return () => {
      window.clearInterval(intervalId);
      document.removeEventListener("visibilitychange", onVisibility);
      window.removeEventListener("pageshow", onPageShow);
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [slateDate, selectedGameId]);

  // Guard against duplicate simulateGame call when syncing resolved auto-injuries into state
  const skipNextAutoInjurySimRef = useRef(false);

  // Simulate full game only when Boxscore tab is active (avoids wasted background calls on Props tab)
  useEffect(() => {
    if (activeTab !== "games") return;
    if (awayTeamId === null || homeTeamId === null || awayTeamId === homeTeamId) return;
    if (skipNextAutoInjurySimRef.current) {
      skipNextAutoInjurySimRef.current = false;
      return;
    }
    const controller = new AbortController();
    let cancelled = false;

    setLoading(true);
    setError(null);

    void simulateGame(
      {
        away_team_id: awayTeamId,
        home_team_id: homeTeamId,
        game_date: slateDate || undefined,
        away_out_player_ids: awayOutIds,
        home_out_player_ids: homeOutIds,
        auto_apply_injuries: autoApplyInjuries,
        away_b2b: awayB2B,
        home_b2b: homeB2B,
        limit: 10,
      },
      controller.signal
    )
      .then((res) => {
        if (!cancelled) {
          setGameData(res);
          // Sync resolved auto-injuries into controlled state WITHOUT triggering a 2nd identical simulation
          const needsSync = awayOutIds === null || homeOutIds === null || autoApplyInjuries;
          if (needsSync) {
            skipNextAutoInjurySimRef.current = true;
            if (awayOutIds === null) setAwayOutIds(res.away_out_player_ids);
            if (homeOutIds === null) setHomeOutIds(res.home_out_player_ids);
            if (autoApplyInjuries) setAutoApplyInjuries(false);
          }
        }
      })
      .catch((err: Error) => {
        if (!cancelled && err.name !== "AbortError") setError(err.message);
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });

    return () => {
      cancelled = true;
      controller.abort();
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [activeTab, awayTeamId, homeTeamId, slateDate, awayOutIds, homeOutIds, autoApplyInjuries, awayB2B, homeB2B, syncVersion]);

  // Check if selected game already has final boxscore in DuckDB (auto-switch to Post-Partido Audit)
  useEffect(() => {
    if (awayTeamId === null || homeTeamId === null) {
      setActualBoxscore(null);
      setGameViewMode("sim");
      return;
    }
    let cancelled = false;
    void fetchActualGameBoxscore({
      gameId: selectedGameId,
      gameDate: slateDate || undefined,
      awayTeamId,
      homeTeamId,
    })
      .then((res) => {
        if (cancelled) return;
        if (res.is_final) {
          setActualBoxscore(res);
          setGameViewMode("actual");
        } else {
          setActualBoxscore(null);
          setGameViewMode("sim");
        }
      })
      .catch(() => {
        if (!cancelled) {
          setActualBoxscore(null);
          setGameViewMode("sim");
        }
      });
    return () => {
      cancelled = true;
    };
  }, [selectedGameId, slateDate, awayTeamId, homeTeamId, syncVersion]);

  function handleSelectPlayerFromSearch(player: PlayerSearchItem) {
    setDropdownOpen(false);
    setTopInput("");
    setPlayerMatches([]);
    setError(null);
    openPlayerCard({
      playerId: player.player_id,
      playerName: player.full_name,
    });
  }

  function handleTopFormSubmit(e: FormEvent) {
    e.preventDefault();
    if (playerMatches.length > 0) {
      handleSelectPlayerFromSearch(playerMatches[0]);
    }
  }

  function toggleOut(side: "away" | "home", playerId: number) {
    setAutoApplyInjuries(false);
    setAiByPlayer({});
    if (expandedPlayerId === playerId) setExpandedPlayerId(null);

    if (side === "away") {
      const curr = awayOutIds ?? [];
      setAwayOutIds(
        curr.includes(playerId) ? curr.filter((id) => id !== playerId) : [...curr, playerId]
      );
    } else {
      const curr = homeOutIds ?? [];
      setHomeOutIds(
        curr.includes(playerId) ? curr.filter((id) => id !== playerId) : [...curr, playerId]
      );
    }
  }

  async function handleExplainWithAI(row: TeamBoxscoreRow, teamData: TeamSimulationResponse) {
    if (!gameData || aiLoadingId !== null) return;
    setAiLoadingId(row.player_id);
    setAiError(null);

    const ownOuts = teamData.rows.filter((r) => r.is_out).map((r) => r.player_name);
    const otherTeam = teamData.is_home ? gameData.away : gameData.home;
    const oppOuts = otherTeam.rows.filter((r) => r.is_out).map((r) => r.player_name);

    try {
      const resp = await explainScenario({
        player_name: row.player_name,
        opponent_team: teamData.opponent_abbreviation,
        out_players: ownOuts,
        opponent_out_players: oppOuts,
        is_back_to_back: teamData.is_back_to_back,
        rest_days: teamData.is_back_to_back ? 0 : null,
        is_home: teamData.is_home,
        game_date: gameData.game_date ?? (slateDate || null),
        use_team_context: true,
      });
      setAiByPlayer((prev) => ({ ...prev, [row.player_id]: resp }));
    } catch (err) {
      setAiError(err instanceof Error ? err.message : "Error explicando con IA.");
    } finally {
      setAiLoadingId(null);
    }
  }

  const activeGame = slateGames.find((g) => g.game_id === selectedGameId) ?? null;
  const awayTeamObj = teams.find((t) => t.team_id === awayTeamId);
  const homeTeamObj = teams.find((t) => t.team_id === homeTeamId);

  const allOutLabels: string[] = [];
  if (gameData) {
    for (const r of gameData.away.rows) {
      if (r.is_out) allOutLabels.push(`${r.player_name} (${gameData.away.team_abbreviation})`);
    }
    for (const r of gameData.home.rows) {
      if (r.is_out) allOutLabels.push(`${r.player_name} (${gameData.home.team_abbreviation})`);
    }
  }

  return (
    <div className="min-h-screen bg-[var(--bg-canvas)] text-[var(--text-primary)]">
      <div className="mx-auto max-w-7xl px-3 pt-3 pb-24 sm:p-4 sm:py-5">
        {/* 1. Top Unified Bar: Brand + Player Search / LangGraph AI + Theme */}
        <div ref={topSearchRef} className="relative mb-3">
          <div className="flex flex-wrap items-center gap-2 sm:flex-nowrap">
            <button
              type="button"
              onClick={() => setActiveTab("props")}
              className="inline-flex shrink-0 items-center gap-2 cursor-pointer group"
              title="NBA Stats"
            >
              <svg
                xmlns="http://www.w3.org/2000/svg"
                viewBox="0 0 32 32"
                fill="none"
                className="h-7 w-7 shrink-0 transition-transform duration-200 group-hover:rotate-12"
                aria-hidden="true"
              >
                <defs>
                  <linearGradient id="nbaLogoBall" x1="4" y1="3" x2="28" y2="29" gradientUnits="userSpaceOnUse">
                    <stop offset="0%" stopColor="#F59E0B" />
                    <stop offset="100%" stopColor="#EA580C" />
                  </linearGradient>
                  <clipPath id="nbaLogoClip">
                    <circle cx="16" cy="16" r="14" />
                  </clipPath>
                </defs>
                <circle cx="16" cy="16" r="14" fill="url(#nbaLogoBall)" />
                <g clipPath="url(#nbaLogoClip)" stroke="#0B0E14" strokeWidth="1.8" strokeLinecap="round">
                  <path d="M2 16 H30" />
                  <path d="M16 2 V30" />
                  <path d="M6.2 5.2 C11.5 10.5 11.5 21.5 6.2 26.8" />
                  <path d="M25.8 5.2 C20.5 10.5 20.5 21.5 25.8 26.8" />
                </g>
              </svg>
              <span className="text-sm font-bold tracking-tight text-[var(--text-primary)]">
                NBA<span className="text-amber-500">Stats</span>
              </span>
            </button>

            {/* Mobile right-side quick actions (Install PWA, Session, Theme) */}
            <div className="ml-auto flex items-center gap-1.5 sm:hidden">
              {installPrompt ? (
                <button
                  type="button"
                  onClick={() => void handleInstallPwa()}
                  className="inline-flex h-8 items-center gap-1 rounded-md bg-amber-500 px-2 text-[11px] font-semibold text-slate-950 cursor-pointer"
                >
                  <Download className="h-3 w-3" />
                  App
                </button>
              ) : null}
              <button
                type="button"
                onClick={() => {
                  setAuthReason(null);
                  setAuthModalOpen(true);
                }}
                aria-label={authSession ? "Sesión activa" : "Iniciar sesión"}
                className={cn(
                  "inline-flex h-8 w-8 items-center justify-center rounded-md border bg-[var(--bg-panel)] cursor-pointer",
                  authSession || !authRequired
                    ? "border-emerald-500/40 text-emerald-400"
                    : "border-amber-500/40 text-amber-400"
                )}
              >
                {authSession || !authRequired ? (
                  <ShieldCheck className="h-3.5 w-3.5" />
                ) : (
                  <Lock className="h-3.5 w-3.5" />
                )}
              </button>
              <button
                type="button"
                onClick={() => setDarkMode((d) => !d)}
                aria-label="Cambiar tema"
                className="inline-flex h-8 w-8 items-center justify-center rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] cursor-pointer"
              >
                {darkMode ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
              </button>
            </div>

            {/* Desktop primary tabs (mobile uses fixed bottom nav bar) */}
            <div className="hidden h-9 shrink-0 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-0.5 text-xs sm:inline-flex">
              <button
                type="button"
                onClick={() => setActiveTab("props")}
                className={cn(
                  "rounded px-2.5 font-medium transition-colors cursor-pointer",
                  activeTab === "props"
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                Props
              </button>
              <button
                type="button"
                onClick={() => {
                  setActiveTab("games");
                  setGameDetailOpen(false);
                }}
                className={cn(
                  "rounded px-2.5 font-medium transition-colors cursor-pointer",
                  activeTab === "games"
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                Partidos
              </button>
              <button
                type="button"
                onClick={() => setActiveTab("performance")}
                className={cn(
                  "rounded px-2.5 font-medium transition-colors cursor-pointer",
                  activeTab === "performance"
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                Win Rate
              </button>
              <button
                type="button"
                onClick={() => setActiveTab("chat")}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2.5 font-medium transition-colors cursor-pointer",
                  activeTab === "chat"
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                <MessageSquare className="h-3 w-3" />
                Chat IA
              </button>
              <button
                type="button"
                onClick={() => setActiveTab("shadow")}
                className={cn(
                  "inline-flex items-center gap-1 rounded px-2.5 font-medium transition-colors cursor-pointer",
                  activeTab === "shadow"
                    ? "bg-amber-500 text-slate-950 font-semibold"
                    : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                )}
              >
                <FlaskConical className="h-3 w-3" />
                Sombra
              </button>
            </div>

            {/* Clean single Player Search input (jumps straight to Props / Game) */}
            <form
              onSubmit={handleTopFormSubmit}
              className="flex h-10 w-full min-w-0 items-center gap-2 rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-3 focus-within:border-amber-500/70 focus-within:ring-2 focus-within:ring-amber-500/15 sm:h-9 sm:w-auto sm:flex-1"
            >
              <Search className="h-4 w-4 shrink-0 text-[var(--text-muted)]" />
              <input
                type="text"
                value={topInput}
                onFocus={() => setDropdownOpen(true)}
                onChange={(e) => {
                  setTopInput(e.target.value);
                  setDropdownOpen(true);
                }}
                placeholder="Buscar jugador (ej. Jokic, Brunson)..."
                className="h-full min-w-0 flex-1 bg-transparent text-[13px] text-[var(--text-primary)] placeholder:text-[var(--text-muted)] focus:outline-none sm:text-xs"
              />
              {topInput ? (
                <button
                  type="button"
                  onClick={() => {
                    setTopInput("");
                    setPlayerMatches([]);
                  }}
                  aria-label="Limpiar"
                  className="text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <X className="h-3.5 w-3.5" />
                </button>
              ) : null}
            </form>

            {installPrompt ? (
              <button
                type="button"
                onClick={() => void handleInstallPwa()}
                className="hidden h-9 shrink-0 items-center gap-1.5 rounded-md bg-amber-500 px-2.5 text-[11px] font-semibold text-slate-950 hover:opacity-90 sm:inline-flex cursor-pointer"
              >
                <Download className="h-3.5 w-3.5" />
                Instalar
              </button>
            ) : null}

            <button
              type="button"
              onClick={() => {
                setAuthReason(null);
                setAuthModalOpen(true);
              }}
              title={
                !authRequired
                  ? "Modo desarrollo local (autenticación desactivada)"
                  : authSession
                  ? "Sesión activa · Clic para ver o cerrar sesión"
                  : "Iniciar sesión para acciones protegidas"
              }
              aria-label={authSession ? "Sesión activa" : "Iniciar sesión"}
              className={cn(
                "hidden h-9 w-9 shrink-0 items-center justify-center rounded-md border bg-[var(--bg-panel)] transition-colors sm:inline-flex cursor-pointer",
                authSession || !authRequired
                  ? "border-emerald-500/40 text-emerald-400 hover:border-emerald-400"
                  : "border-amber-500/40 text-amber-400 hover:border-amber-400"
              )}
            >
              {authSession || !authRequired ? (
                <ShieldCheck className="h-4 w-4" />
              ) : (
                <Lock className="h-4 w-4" />
              )}
            </button>

            <button
              type="button"
              onClick={() => setDarkMode((d) => !d)}
              aria-label="Cambiar tema"
              className="hidden h-9 w-9 shrink-0 items-center justify-center rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] transition-colors hover:text-[var(--text-primary)] sm:inline-flex cursor-pointer"
            >
              {darkMode ? <Sun className="h-3.5 w-3.5" /> : <Moon className="h-3.5 w-3.5" />}
            </button>
          </div>

          {dropdownOpen && playerMatches.length > 0 ? (
            <div className="absolute left-0 right-0 z-30 mt-1 max-h-64 overflow-y-auto rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] py-1 shadow-lg">
              {playerMatches.map((p) => {
                const hasProp = boardItems.some((it) => it.player_id === p.player_id);
                return (
                  <button
                    key={p.player_id}
                    type="button"
                    onClick={() => handleSelectPlayerFromSearch(p)}
                    className="flex h-10 w-full items-center justify-between px-3 text-left text-xs transition-colors hover:bg-[var(--bg-subtle)] cursor-pointer"
                  >
                    <span className="flex items-center gap-2 font-medium text-[var(--text-primary)]">
                      <PlayerAvatar playerId={p.player_id} name={p.full_name} size="sm" />
                      <span>{p.full_name}</span>
                      <span className="num text-[11px] text-[var(--text-muted)]">
                        {p.team_abbreviation} · {p.pos_group}
                      </span>
                      {hasProp ? (
                        <span className="rounded bg-amber-500/15 px-1.5 py-px text-[9px] font-semibold text-amber-500">
                          Prop hoy
                        </span>
                      ) : null}
                    </span>
                    <span className="num text-[11px] text-[var(--text-secondary)]">
                      {p.avg_min_10.toFixed(1)}m · {p.avg_pts_10.toFixed(1)} pts
                    </span>
                  </button>
                );
              })}
            </div>
          ) : null}
        </div>

        <div className="mb-3 flex flex-wrap items-center gap-2">
          <button
            type="button"
            onClick={handleOpenUpdateModal}
            disabled={syncing || slateLoading}
            title={latestGameDate ? `Últimos resultados al ${latestGameDate}` : undefined}
            className="inline-flex h-9 shrink-0 items-center gap-1.5 rounded-md bg-[var(--accent)] px-3 text-xs font-semibold text-white hover:opacity-90 disabled:opacity-50 cursor-pointer"
          >
            <RefreshCw className={cn("h-3.5 w-3.5", syncing && "animate-spin")} />
            {syncing ? "Actualizando…" : "Actualizar todo"}
          </button>
          {updateStatus && (
            <p role="status" className="text-xs text-[var(--text-secondary)]">{updateStatus}</p>
          )}
        </div>

        {/* Main Content: Keep Props & Performance preloaded and mounted for instant tab switching */}
        <div className={activeTab === "props" ? "" : "hidden"}>
          <PropsBoardView
            activeDate={slateDate || undefined}
            isActive={activeTab === "props"}
            syncVersion={syncVersion}
            onDateChange={navigateToSlate}
            externalGameFilter={propsGameFilter}
            lockedPickIds={lockedPickIds}
            onToggleLockPick={toggleLockPick}
            onClearLocks={() => setLockedPickIds([])}
            onBoardLoaded={(b) => {
              setBoardGames(b.games);
              setBoardItems(b.items);
            }}
            onOpenPlayer={openPlayerCard}
          />
        </div>

        <div className={activeTab === "performance" ? "" : "hidden"}>
          <PerformanceView
            syncVersion={syncVersion}
            canAccessPrivate={!authRequired || Boolean(authSession)}
            onRequestLogin={() => {
              setAuthReason(
                "Iniciá sesión para ver tu historial privado de Paper Trading y combinadas."
              );
              setAuthModalOpen(true);
            }}
            onLatestGameDateChange={(d) => {
              if (d) setLatestGameDate(d);
            }}
            onOpenPlayer={openPlayerCard}
          />
        </div>

        {activeTab === "games" ? (
        !gameDetailOpen ? (
          <SlateRadarView
            slateDate={slateDate}
            slateLoading={slateLoading}
            slateGames={slateGames}
            boardGames={boardGames}
            boardItems={boardItems}
            teams={teams}
            lockedPickIds={lockedPickIds}
            onDateChange={navigateToSlate}
            onToggleLockPick={toggleLockPick}
            onOpenPlayer={openPlayerCard}
            onOpenPropsForGame={(gid) => {
              setPropsGameFilter(gid);
              setActiveTab("props");
              window.scrollTo({ top: 0, behavior: "smooth" });
            }}
            onOpenSgpForGame={(gid, label) => {
              setSgpModalGame({ gameId: gid, label });
            }}
            onOpenGameDetail={(g) => {
              selectSlateGame(g);
              setGameDetailOpen(true);
              window.scrollTo({ top: 0, behavior: "smooth" });
            }}
            onGoToProps={() => setActiveTab("props")}
          />
        ) : (
        <>
        {/* Back to Partidos Radar + Date Picker + Real NBA Slate Games Strip */}
        <div className="mb-2.5 flex items-center justify-between gap-2">
          <button
            type="button"
            onClick={() => setGameDetailOpen(false)}
            className="inline-flex h-8 items-center gap-1.5 rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-2.5 text-xs font-semibold text-[var(--text-primary)] hover:border-amber-500 cursor-pointer"
          >
            <ChevronLeft className="h-4 w-4" />
            Volver a Partidos
          </button>
          {selectedGameId ? (
            <button
              type="button"
              onClick={() => {
                setPropsGameFilter(selectedGameId);
                setActiveTab("props");
              }}
              className="inline-flex h-8 items-center gap-1 rounded-lg bg-amber-500 px-3 text-xs font-semibold text-slate-950 hover:opacity-90 cursor-pointer"
            >
              Ver props de este partido
            </button>
          ) : null}
        </div>

        {/* 2. Date Picker + Real NBA Slate Games Strip */}
        <section className="mb-4 flex flex-col gap-2 sm:flex-row sm:items-center">
          <div className="inline-flex h-9 w-fit shrink-0 items-center rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-1 sm:h-8">
            <button
              type="button"
              aria-label="Día anterior"
              onClick={() => navigateToSlate(shiftIsoDate(slateDate, -1))}
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <ChevronLeft className="h-4 w-4" />
            </button>
            <input
              type="date"
              aria-label="Fecha de partidos"
              value={slateDate}
              onChange={(e) => {
                if (e.target.value) navigateToSlate(e.target.value);
              }}
              className="num h-full bg-transparent px-1.5 text-xs font-semibold text-[var(--text-primary)] focus:outline-none cursor-pointer"
            />
            <button
              type="button"
              aria-label="Día siguiente"
              onClick={() => navigateToSlate(shiftIsoDate(slateDate, 1))}
              className="flex h-7 w-7 items-center justify-center rounded-md text-[var(--text-secondary)] hover:bg-[var(--bg-subtle)] hover:text-[var(--text-primary)] cursor-pointer"
            >
              <ChevronRight className="h-4 w-4" />
            </button>
          </div>

          <div className="flex min-w-0 flex-1 items-center gap-1.5 overflow-x-auto no-scrollbar pb-0.5">
            {slateLoading ? (
              <span className="inline-flex items-center gap-1.5 text-xs text-[var(--text-muted)] py-1">
                <Loader2 className="h-3.5 w-3.5 animate-spin text-amber-500" />
                Cargando partidos...
              </span>
            ) : slateGames.length === 0 ? (
              <span className="shrink-0 text-xs text-[var(--text-muted)] py-1">
                Sin partidos reales programados para esta fecha
              </span>
            ) : (
              slateGames.map((g) => {
                const isActive = selectedGameId === g.game_id;
                const hasB2B = g.away_b2b || g.home_b2b;
                return (
                  <button
                    key={g.game_id}
                    type="button"
                    title={g.game_status}
                    onClick={() => selectSlateGame(g)}
                    className={cn(
                      "inline-flex h-9 shrink-0 items-center gap-1.5 rounded-lg border px-2.5 text-xs font-medium transition-colors sm:h-8 cursor-pointer",
                      isActive
                        ? "border-amber-500 bg-amber-500/15 text-amber-500 font-semibold"
                        : "border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    )}
                  >
                    <span className="num font-semibold">
                      {g.away_abbr} @ {g.home_abbr}
                    </span>
                    {isActive && loading ? (
                      <Loader2 className="h-3 w-3 animate-spin text-amber-500" />
                    ) : hasB2B ? (
                      <span className="rounded bg-amber-500/15 px-1 text-[9px] font-bold text-amber-500">
                        B2B
                      </span>
                    ) : null}
                  </button>
                );
              })
            )}
          </div>
        </section>

        {/* 3. Matchup Headline (LudoProps style: AWAY | time | HOME) */}
        {awayTeamObj && homeTeamObj ? (
          <div className="mb-3 flex items-center justify-between px-1">
            <div>
              <div className="num text-xl font-bold tracking-tight text-[var(--text-primary)]">
                {awayTeamObj.abbreviation}
              </div>
              <div className="text-xs text-[var(--text-muted)]">{awayTeamObj.full_name}</div>
            </div>

            <div className="flex flex-col items-center gap-1">
              <span className="num text-xs font-medium text-[var(--text-secondary)]">
                {actualBoxscore?.is_final ? "Final" : activeGame?.game_status ?? ""}
              </span>
              {actualBoxscore?.is_final ? (
                <div className="inline-flex h-7 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-0.5 text-[11px]">
                  <button
                    type="button"
                    onClick={() => setGameViewMode("actual")}
                    className={cn(
                      "rounded px-2 font-semibold transition-colors cursor-pointer",
                      gameViewMode === "actual"
                        ? "bg-emerald-600 text-white"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    )}
                  >
                    Boxscore Real
                  </button>
                  <button
                    type="button"
                    onClick={() => setGameViewMode("sim")}
                    className={cn(
                      "rounded px-2 font-semibold transition-colors cursor-pointer",
                      gameViewMode === "sim"
                        ? "bg-amber-500 text-slate-950"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    )}
                  >
                    Simulador
                  </button>
                </div>
              ) : loading ? (
                <span className="mt-0.5 inline-flex items-center gap-1 text-[10px] text-amber-500">
                  <Loader2 className="h-3 w-3 animate-spin" />
                  Actualizando
                </span>
              ) : null}
            </div>

            <div className="text-right">
              <div className="num text-xl font-bold tracking-tight text-[var(--text-primary)]">
                {homeTeamObj.abbreviation}
              </div>
              <div className="text-xs text-[var(--text-muted)]">{homeTeamObj.full_name}</div>
            </div>
          </div>
        ) : null}

        {error ? (
          <div className="mb-3 rounded-md border border-rose-500/30 bg-rose-500/10 px-3 py-2 text-xs text-rose-600 dark:text-rose-400">
            {error}
          </div>
        ) : null}

        {/* 4. Post-Partido Actual Boxscore Audit OR Pre-Partido What-If Simulator */}
        {gameViewMode === "actual" && actualBoxscore?.is_final ? (
          <ActualGameBoxscoreView
            data={actualBoxscore}
            awayTeamName={awayTeamObj?.full_name}
            homeTeamName={homeTeamObj?.full_name}
            onOpenPlayer={openPlayerCard}
          />
        ) : gameData ? (
          <div className="relative mb-4">
            {loading &&
            (gameData.away.team_id !== awayTeamId || gameData.home.team_id !== homeTeamId) ? (
              <div className="absolute inset-0 z-20 flex items-start justify-center pt-16 bg-[var(--bg-canvas)]/55 backdrop-blur-[1px]">
                <div className="inline-flex items-center gap-2.5 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-2.5 text-xs font-medium text-[var(--text-primary)] shadow-lg">
                  <Loader2 className="h-4 w-4 animate-spin text-amber-500" />
                  <span>
                    Cargando{" "}
                    <span className="num font-semibold">
                      {awayTeamObj?.abbreviation ?? ""} @ {homeTeamObj?.abbreviation ?? ""}
                    </span>
                    ...
                  </span>
                </div>
              </div>
            ) : null}
            <div
              className={cn(
                "space-y-2.5 transition-opacity duration-150",
                loading &&
                  (gameData.away.team_id !== awayTeamId || gameData.home.team_id !== homeTeamId) &&
                  "opacity-35 pointer-events-none select-none"
              )}
            >
            {/* Ritmo, Defensa y Vegas del partido */}
            <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-3 space-y-2">
              <div className="flex flex-wrap items-center justify-between gap-2">
                <div className="flex flex-wrap items-baseline gap-2">
                  <span className="text-xs text-[var(--text-muted)]">Ritmo del partido</span>
                  <span className="text-sm font-bold text-[var(--text-primary)]">
                    {gameData.pace_summary.pace_label}
                  </span>
                  <span className="num text-xs text-[var(--text-secondary)]">
                    {gameData.pace_summary.expected_pace.toFixed(1)} posesiones esperadas
                  </span>
                </div>

                {gameData.game_odds ? (
                  <div className="flex flex-wrap items-center gap-1.5 text-[11px] num">
                    {gameData.game_odds.total_points !== null ? (
                      <span className="rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[var(--text-secondary)]">
                        Total <strong className="text-[var(--text-primary)]">{gameData.game_odds.total_points.toFixed(1)}</strong>
                      </span>
                    ) : null}
                    {gameData.game_odds.spread_home !== null ? (
                      <span className="rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[var(--text-secondary)]">
                        Spread{" "}
                        <strong className="text-[var(--text-primary)]">
                          {gameData.home.team_abbreviation} {formatSigned(gameData.game_odds.spread_home, 1)}
                        </strong>
                      </span>
                    ) : null}
                    {gameData.game_odds.implied_away_pts !== null &&
                    gameData.game_odds.implied_home_pts !== null ? (
                      <span className="rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2 py-0.5 text-[var(--text-muted)]">
                        Implícito {gameData.away.team_abbreviation} {gameData.game_odds.implied_away_pts.toFixed(1)} –{" "}
                        {gameData.home.team_abbreviation} {gameData.game_odds.implied_home_pts.toFixed(1)}
                      </span>
                    ) : null}
                    {gameData.game_odds.game_script_label ? (
                      <span
                        className={cn(
                          "inline-flex items-center gap-1 rounded px-2 py-0.5 font-sans font-semibold",
                          gameData.game_odds.game_script_tone === "blowout"
                            ? "bg-rose-500/15 text-rose-500"
                            : gameData.game_odds.game_script_tone === "over"
                            ? "bg-emerald-500/15 text-emerald-600 dark:text-emerald-400"
                            : gameData.game_odds.game_script_tone === "under"
                            ? "bg-sky-500/15 text-sky-600 dark:text-sky-400"
                            : "bg-[var(--bg-subtle)] text-[var(--text-secondary)]"
                        )}
                      >
                        {gameData.game_odds.game_script_tone === "blowout" ? (
                          <AlertTriangle className="h-3 w-3" />
                        ) : null}
                        {gameData.game_odds.game_script_label}
                      </span>
                    ) : gameData.game_odds.blowout_risk ? (
                      <span className="inline-flex items-center gap-1 rounded bg-rose-500/15 px-2 py-0.5 font-sans font-semibold text-rose-500">
                        <AlertTriangle className="h-3 w-3" />
                        Riesgo de paliza
                      </span>
                    ) : null}
                  </div>
                ) : null}
              </div>

              <div className="grid grid-cols-1 gap-2 text-xs sm:grid-cols-2">
                <div className="num text-[var(--text-secondary)]">
                  <span className="font-semibold text-[var(--text-primary)]">
                    {gameData.away.team_abbreviation}
                  </span>{" "}
                  · Pace {gameData.pace_summary.away_pace_10.toFixed(1)}{" "}
                  {gameData.pace_summary.away_pace_rank
                    ? `(#${gameData.pace_summary.away_pace_rank})`
                    : ""}{" "}
                  · DefRtg {gameData.pace_summary.away_def_rating_10.toFixed(1)}{" "}
                  {gameData.pace_summary.away_def_rank
                    ? `(#${gameData.pace_summary.away_def_rank})`
                    : ""}
                </div>
                <div className="num text-[var(--text-secondary)] sm:text-right">
                  <span className="font-semibold text-[var(--text-primary)]">
                    {gameData.home.team_abbreviation}
                  </span>{" "}
                  · Pace {gameData.pace_summary.home_pace_10.toFixed(1)}{" "}
                  {gameData.pace_summary.home_pace_rank
                    ? `(#${gameData.pace_summary.home_pace_rank})`
                    : ""}{" "}
                  · DefRtg {gameData.pace_summary.home_def_rating_10.toFixed(1)}{" "}
                  {gameData.pace_summary.home_def_rank
                    ? `(#${gameData.pace_summary.home_def_rank})`
                    : ""}
                </div>
              </div>
            </div>

            {/* Si no juegan (unified absences bar across both teams) */}
            <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-2.5">
              <div className="space-y-0.5 text-xs">
                <div className="font-semibold text-[var(--text-primary)]">Si no juegan</div>
                <div className="text-[var(--text-secondary)]">
                  {allOutLabels.length > 0 ? (
                    <>Sin {allOutLabels.join(", ")}. Ambas tablas ya recalculan las bajas propias y rivales.</>
                  ) : (
                    <>Sin bajas activas. Tildá OUT en cualquier jugador de ambos equipos para simular.</>
                  )}
                </div>
              </div>

              <div className="flex items-center gap-1.5">
                <button
                  type="button"
                  onClick={() => {
                    setAwayOutIds(null);
                    setHomeOutIds(null);
                    setAutoApplyInjuries(true);
                  }}
                  className="inline-flex h-7 items-center gap-1 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 text-[11px] font-medium text-[var(--text-secondary)] transition-colors hover:text-[var(--text-primary)] cursor-pointer"
                >
                  <RefreshCw className="h-3 w-3" />
                  Pre-cargar lesiones
                </button>
                {allOutLabels.length > 0 ? (
                  <button
                    type="button"
                    onClick={() => {
                      setAutoApplyInjuries(false);
                      setAwayOutIds([]);
                      setHomeOutIds([]);
                      setAiByPlayer({});
                    }}
                    className="h-7 rounded border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-2.5 text-[11px] font-medium text-rose-500 transition-colors hover:border-rose-500/40 cursor-pointer"
                  >
                    Quitar bajas
                  </button>
                ) : null}
              </div>
            </div>

            {/* Edges en vivo vs Mercado Real & Desbloqueados por Bajas */}
            {gameData.has_market_lines ? (
              <div className="rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] px-4 py-3 space-y-2.5">
                <div className="flex flex-wrap items-center justify-between gap-2">
                  <div className="flex flex-wrap items-center gap-2">
                    <span className="inline-flex items-center gap-1.5 text-xs font-bold text-[var(--text-primary)]">
                      <Zap className="h-3.5 w-3.5 text-amber-500" />
                      {(gameData.unlocked_edges?.length ?? 0) > 0
                        ? `Edges desbloqueados por bajas (${gameData.unlocked_edges!.length}) y Top del partido`
                        : "Mejores Edges del partido vs. líneas reales"}
                    </span>
                    <span className="text-[11px] text-[var(--text-muted)]">
                      Tildá cualquier DTD como OUT para ver qué líneas quedan desfasadas al instante.
                    </span>
                  </div>

                  <button
                    type="button"
                    onClick={() => setBoxscoreParlayOpen(true)}
                    className="inline-flex h-7 items-center gap-1.5 rounded-md bg-amber-500 px-2.5 text-[11px] font-bold text-slate-950 hover:opacity-90 cursor-pointer"
                  >
                    <Layers className="h-3.5 w-3.5" />
                    <span>
                      Combinada SGP{lockedPickIds.length > 0 ? ` (${lockedPickIds.length})` : ""}
                    </span>
                  </button>
                </div>

                {(gameData.top_game_edges?.length ?? 0) > 0 ? (
                  <div className="grid grid-cols-1 gap-2 sm:grid-cols-2 lg:grid-cols-4">
                    {(gameData.top_game_edges ?? []).slice(0, 8).map((opp) => {
                      const isLocked = lockedPickIds.includes(opp.pick_id);
                      const isOver = opp.side === "OVER";
                      return (
                        <div
                          key={opp.pick_id}
                          className={cn(
                            "flex flex-col justify-between gap-1.5 rounded-md border px-2.5 py-2 text-xs transition-colors",
                            opp.is_unlocked
                              ? "border-emerald-500/45 bg-emerald-500/8"
                              : "border-[var(--border-hairline)] bg-[var(--bg-subtle)]/70"
                          )}
                        >
                          <div className="flex items-start justify-between gap-1.5">
                            <button
                              type="button"
                              onClick={() =>
                                openPlayerCard({
                                  playerId: opp.player_id,
                                  playerName: opp.player_name,
                                  preferredStat: opp.stat,
                                  preferredPickId: opp.pick_id,
                                })
                              }
                              className="flex items-center gap-1.5 min-w-0 text-left group cursor-pointer"
                            >
                              <PlayerAvatar playerId={opp.player_id} name={opp.player_name} size="sm" />
                              <div className="min-w-0">
                                <div className="truncate font-semibold text-[var(--text-primary)] group-hover:text-amber-500 transition-colors">
                                  {opp.player_name}
                                </div>
                                <div className="num text-[10px] text-[var(--text-muted)]">
                                  {opp.team_abbreviation} · {opp.pos_group} · @{opp.odds_decimal.toFixed(2)}
                                </div>
                              </div>
                            </button>
                            {opp.is_unlocked ? (
                              <span
                                title={`Salto por bajas: Edge ${formatSigned(opp.base_edge, 1)} → ${formatSigned(opp.edge, 1)}`}
                                className="inline-flex shrink-0 items-center gap-0.5 rounded bg-emerald-500/20 px-1.5 py-0.5 text-[9px] font-bold text-emerald-600 dark:text-emerald-400"
                              >
                                <Zap className="h-2.5 w-2.5" />
                                Baja
                              </span>
                            ) : null}
                          </div>

                          <div className="flex items-center justify-between gap-1.5 pt-0.5">
                            <div className="num leading-tight">
                              <span
                                className={cn(
                                  "text-[11px] font-bold",
                                  isOver
                                    ? "text-emerald-600 dark:text-emerald-400"
                                    : "text-sky-600 dark:text-sky-400"
                                )}
                              >
                                {isOver ? "OVER" : "UNDER"} {opp.line.toFixed(1)}{" "}
                                {opp.stat.toUpperCase()}
                              </span>
                              <div className="text-[10px] text-[var(--text-muted)]">
                                Proy <strong className="text-amber-500">{opp.projected.toFixed(1)}</strong> · Edge{" "}
                                <strong className={isOver ? "text-emerald-500" : "text-sky-500"}>
                                  {formatSigned(opp.edge, 1)}
                                </strong>
                                {Math.abs(opp.edge_delta) >= 0.4 ? (
                                  <span className="ml-1 text-emerald-500">
                                    ({formatSigned(opp.edge_delta, 1)})
                                  </span>
                                ) : null}
                              </div>
                            </div>

                            <button
                              type="button"
                              onClick={() => toggleLockPick(opp.pick_id)}
                              className={cn(
                                "inline-flex h-6 shrink-0 items-center gap-0.5 rounded px-2 text-[10px] font-semibold transition-colors cursor-pointer",
                                isLocked
                                  ? "bg-amber-500 text-slate-950"
                                  : "border border-[var(--border-hairline)] bg-[var(--bg-panel)] text-[var(--text-secondary)] hover:border-amber-500 hover:text-[var(--text-primary)]"
                              )}
                            >
                              {isLocked ? (
                                <>
                                  <Check className="h-3 w-3 stroke-[3]" /> En boleto
                                </>
                              ) : (
                                <>
                                  <Plus className="h-3 w-3" /> Boleto
                                </>
                              )}
                            </button>
                          </div>
                        </div>
                      );
                    })}
                  </div>
                ) : (
                  <p className="text-[11px] text-[var(--text-muted)]">
                    Hay líneas cacheadas en las tablas de abajo, pero ninguna supera el umbral mínimo de Edge con el escenario actual.
                  </p>
                )}
              </div>
            ) : (
              <div className="flex flex-wrap items-center justify-between gap-2 rounded-md border border-dashed border-[var(--border-hairline)] bg-[var(--bg-panel)]/60 px-4 py-2.5 text-xs">
                <span className="text-[var(--text-muted)]">
                  Sin líneas de mercado cacheadas para {gameData.game_date ?? slateDate ?? "esta fecha"}. Usá <strong className="text-[var(--text-primary)]">Actualizar todo</strong> para cargar las líneas.
                </span>
                <button
                  type="button"
                  onClick={() => setActiveTab("props")}
                  className="inline-flex h-7 shrink-0 items-center gap-1 rounded-md border border-amber-500/40 bg-amber-500/10 px-2.5 text-[11px] font-semibold text-amber-600 dark:text-amber-400 hover:bg-amber-500/20 cursor-pointer"
                >
                  <TrendingUp className="h-3 w-3" />
                  Ir a Props
                </button>
              </div>
            )}

            {/* Stat Columns View Toggle */}
            <div className="flex flex-wrap items-center justify-between gap-2 px-1 pt-1">
              <span className="text-[11px] text-[var(--text-muted)]">
                Hacé clic en cualquier jugador para ver su foto, todas las estadísticas y últimos 15 partidos.
              </span>
              <div className="inline-flex h-7 rounded-md border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-0.5 text-[11px]">
                {(
                  [
                    { id: "main", label: "Principales" },
                    { id: "extras", label: "Combos y Defensa" },
                    { id: "all", label: "Todas (14)" },
                  ] as const
                ).map((tab) => (
                  <button
                    key={tab.id}
                    type="button"
                    onClick={() => setStatView(tab.id)}
                    className={cn(
                      "rounded px-2.5 font-medium transition-colors cursor-pointer",
                      statView === tab.id
                        ? "bg-[var(--accent)] text-white"
                        : "text-[var(--text-secondary)] hover:text-[var(--text-primary)]"
                    )}
                  >
                    {tab.label}
                  </button>
                ))}
              </div>
            </div>

            {/* 5. Side-by-Side Boxscore Tables (Visitante | Local) */}
            <div
              className={cn(
                "grid grid-cols-1 gap-6",
                statView === "all" ? "xl:grid-cols-1" : "xl:grid-cols-2"
              )}
            >
              <TeamBoxscoreTable
                teamFullName={awayTeamObj?.full_name ?? gameData.away.team_abbreviation}
                roleLabel="Visitante"
                data={gameData.away}
                statView={statView}
                isB2B={awayB2B}
                onToggleB2B={() => setAwayB2B((v) => !v)}
                onToggleOut={(pid) => toggleOut("away", pid)}
                expandedPlayerId={expandedPlayerId}
                onToggleExpand={(pid) =>
                  setExpandedPlayerId((curr) => (curr === pid ? null : pid))
                }
                onOpenPlayer={(row) =>
                  openPlayerCard({
                    playerId: row.player_id,
                    playerName: row.player_name,
                    simRow: row,
                    simTeamData: gameData.away,
                    simTeamFullName: awayTeamObj?.full_name ?? gameData.away.team_abbreviation,
                  })
                }
                lockedPickIds={lockedPickIds}
                onToggleLockPick={toggleLockPick}
                aiLoadingId={aiLoadingId}
                aiByPlayer={aiByPlayer}
                aiError={aiError}
                onExplainWithAI={handleExplainWithAI}
              />

              <TeamBoxscoreTable
                teamFullName={homeTeamObj?.full_name ?? gameData.home.team_abbreviation}
                roleLabel="Local"
                data={gameData.home}
                statView={statView}
                isB2B={homeB2B}
                onToggleB2B={() => setHomeB2B((v) => !v)}
                onToggleOut={(pid) => toggleOut("home", pid)}
                expandedPlayerId={expandedPlayerId}
                onToggleExpand={(pid) =>
                  setExpandedPlayerId((curr) => (curr === pid ? null : pid))
                }
                onOpenPlayer={(row) =>
                  openPlayerCard({
                    playerId: row.player_id,
                    playerName: row.player_name,
                    simRow: row,
                    simTeamData: gameData.home,
                    simTeamFullName: homeTeamObj?.full_name ?? gameData.home.team_abbreviation,
                  })
                }
                lockedPickIds={lockedPickIds}
                onToggleLockPick={toggleLockPick}
                aiLoadingId={aiLoadingId}
                aiByPlayer={aiByPlayer}
                aiError={aiError}
                onExplainWithAI={handleExplainWithAI}
              />
            </div>
            </div>
          </div>
        ) : (
          <div className="flex items-center justify-center gap-2 py-12 text-xs text-[var(--text-muted)]">
            {loading ? (
              <>
                <Loader2 className="h-4 w-4 animate-spin text-amber-500" />
                <span>Cargando partido y reporte oficial de lesiones...</span>
              </>
            ) : slateGames.length === 0 ? (
              "No hay partidos reales de la NBA programados para esta fecha."
            ) : (
              "Seleccioná un partido."
            )}
          </div>
        )}
        </>
        )
        ) : null}

        {/* Interactive AI Chat Copilot (kept mounted so conversation persists across tabs) */}
        <div className={cn(activeTab === "chat" ? "block" : "hidden")}>
          <ChatCopilot activeDate={slateDate || undefined} onOpenPlayer={openPlayerCard} />
        </div>

        {activeTab === "shadow" && (
          <ShadowCompareView
            activeDate={slateDate || undefined}
            syncVersion={syncVersion}
            onOpenPlayer={openPlayerCard}
          />
        )}
      </div>

      {/* Universal Player Card Modal (all picks, chart, multi-WOWY, 14 stats, splits, last 15 games) */}
      {playerCardRequest ? (
        <PlayerCardModal
          request={playerCardRequest}
          boardItems={boardItems}
          gameData={gameData}
          teams={teams}
          lockedPickIds={lockedPickIds}
          onToggleLockPick={toggleLockPick}
          aiLoadingId={aiLoadingId}
          aiByPlayer={aiByPlayer}
          aiError={aiError}
          onExplainWithAI={handleExplainWithAI}
          onClose={() => setPlayerCardRequest(null)}
        />
      ) : null}

      {/* Boxscore / Partidos SGP Modal */}
      {boxscoreParlayOpen || sgpModalGame ? (
        <ParlayBuilderModal
          gameDate={gameData?.game_date ?? (slateDate || undefined)}
          gameId={sgpModalGame?.gameId ?? selectedGameId}
          gameLabel={
            sgpModalGame?.label ??
            (awayTeamObj && homeTeamObj
              ? `${awayTeamObj.abbreviation} @ ${homeTeamObj.abbreviation}`
              : null)
          }
          boardItems={boardItems}
          lockedPickIds={lockedPickIds}
          onToggleLock={toggleLockPick}
          onClearLocks={() => setLockedPickIds([])}
          onOpenPlayer={openPlayerCard}
          onClose={() => {
            setBoxscoreParlayOpen(false);
            setSgpModalGame(null);
          }}
        />
      ) : null}

      {updateModalOpen
        ? (() => {
            const modalTargetDate = manualSlateDate.current ?? currentNbaDate();
            const upcomingCount =
              slateDate === modalTargetDate
                ? slateGames.filter(
                    (g) => g.game_state === "pre" && Date.parse(g.commence_time_utc ?? "") > Date.now()
                  ).length
                : 0;
            const remainingCredits = usageBudget?.requests_remaining ?? null;
            const floorCredits = usageBudget?.min_remaining_threshold ?? 25;
            const spendableCredits =
              remainingCredits !== null ? Math.max(0, remainingCredits - floorCredits) : null;
            const saverNeeded = upcomingCount * 4;
            const fullNeeded = upcomingCount * 10;
            const saverShort =
              upcomingCount > 0 && spendableCredits !== null && spendableCredits < saverNeeded;
            const fullShort =
              upcomingCount > 0 && spendableCredits !== null && spendableCredits < fullNeeded;
            return (
              <div
                className="fixed inset-0 z-50 flex items-center justify-center bg-black/65 p-4 backdrop-blur-xs"
                role="dialog"
                aria-modal="true"
                aria-label="Opciones de actualización"
                onClick={() => setUpdateModalOpen(false)}
              >
                <div
                  className="w-full max-w-sm rounded-2xl border border-[var(--border-hairline)] bg-[var(--bg-panel)] p-5 shadow-2xl"
                  onClick={(e) => e.stopPropagation()}
                >
                  <div className="flex items-start justify-between gap-3">
                    <div className="flex items-center gap-2">
                      <RefreshCw className="h-4 w-4 text-[var(--accent)]" />
                      <h2 className="text-sm font-semibold text-[var(--text-primary)]">
                        Actualizar todo ({modalTargetDate})
                      </h2>
                    </div>
                    <button
                      type="button"
                      onClick={() => setUpdateModalOpen(false)}
                      aria-label="Cerrar"
                      className="rounded-md p-1 text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                    >
                      <X className="h-4 w-4" />
                    </button>
                  </div>

                  <p className="mt-2.5 text-xs leading-relaxed text-[var(--text-secondary)]">
                    Sincroniza resultados, lesiones, calificación de picks y captura Sombra. Elegí cómo querés
                    actualizar las líneas de The Odds API:
                  </p>

                  {remainingCredits !== null && spendableCredits !== null ? (
                    <div className="mt-2.5 flex items-center justify-between rounded-lg border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3 py-1.5 text-[11px] text-[var(--text-secondary)]">
                      <span>
                        Créditos Odds API:{" "}
                        <strong className="text-[var(--text-primary)]">{remainingCredits}</strong>{" "}
                        <span className="text-[var(--text-muted)]">(piso {floorCredits})</span>
                      </span>
                      <span className="font-medium text-[var(--text-primary)]">
                        {spendableCredits} disponibles
                      </span>
                    </div>
                  ) : null}

                  <div className="mt-4 flex flex-col gap-2">
                    <button
                      type="button"
                      onClick={() => void handleUpdateAll("saver")}
                      className="flex flex-col items-start rounded-xl border border-[var(--accent)]/40 bg-[var(--accent)]/10 px-3.5 py-2.5 text-left transition-colors hover:bg-[var(--accent)]/20 cursor-pointer"
                    >
                      <span className="text-xs font-semibold text-[var(--text-primary)]">
                        Ahorro (PTS + AST + RA + PRA)
                      </span>
                      <span className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                        4 créd/partido{upcomingCount > 0 ? ` · ~${saverNeeded} créd.` : ""} · Líneas principales + Sombra
                      </span>
                      {saverShort ? (
                        <span className="mt-1 text-[10px] font-medium text-amber-400">
                          Créditos insuficientes para jornada completa · frenará en el piso de {floorCredits}
                        </span>
                      ) : null}
                    </button>

                    <button
                      type="button"
                      onClick={() => void handleUpdateAll("full")}
                      className="flex flex-col items-start rounded-xl border border-amber-500/40 bg-amber-500/10 px-3.5 py-2.5 text-left transition-colors hover:bg-amber-500/20 cursor-pointer"
                    >
                      <span className="text-xs font-semibold text-[var(--text-primary)]">
                        Completo (10 stats)
                      </span>
                      <span className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                        10 créd/partido{upcomingCount > 0 ? ` · ~${fullNeeded} créd.` : ""} · Todas las estadísticas + Sombra
                      </span>
                      {fullShort ? (
                        <span className="mt-1 text-[10px] font-medium text-amber-400">
                          Créditos insuficientes para jornada completa · frenará en el piso de {floorCredits}
                        </span>
                      ) : null}
                    </button>

                    <button
                      type="button"
                      onClick={() => void handleUpdateAll("free")}
                      className="flex flex-col items-start rounded-xl border border-[var(--border-hairline)] bg-[var(--bg-subtle)] px-3.5 py-2.5 text-left transition-colors hover:border-[var(--text-muted)] cursor-pointer"
                    >
                      <span className="text-xs font-semibold text-[var(--text-primary)]">
                        Solo gratis (sin líneas)
                      </span>
                      <span className="mt-0.5 text-[11px] text-[var(--text-secondary)]">
                        0 créditos · Sincroniza resultados, picks y Sombra
                      </span>
                    </button>
                  </div>

                  <div className="mt-3 flex justify-end">
                    <button
                      type="button"
                      onClick={() => setUpdateModalOpen(false)}
                      className="rounded-lg px-3 py-1.5 text-xs font-medium text-[var(--text-muted)] hover:text-[var(--text-primary)] cursor-pointer"
                    >
                      Cancelar
                    </button>
                  </div>
                </div>
              </div>
            );
          })()
        : null}

      <AuthModal
        open={authModalOpen}
        reason={authReason}
        session={authSession}
        authRequired={authRequired}
        onClose={() => setAuthModalOpen(false)}
        onAuthenticated={() => {
          setAuthReason(null);
          setError(null);
        }}
      />

      {/* Mobile Fixed Bottom Navigation Bar */}
      <nav
        aria-label="Navegación principal"
        className="fixed inset-x-0 bottom-0 z-40 border-t border-[var(--border-hairline)] bg-[var(--bg-panel)]/95 backdrop-blur-md pb-[env(safe-area-inset-bottom)] sm:hidden"
      >
        <div className="grid h-14 grid-cols-5">
          {(
            [
              { id: "props", label: "Props", icon: BarChart3 },
              { id: "games", label: "Partidos", icon: LayoutGrid },
              { id: "performance", label: "Win Rate", icon: Trophy },
              { id: "chat", label: "Chat IA", icon: MessageSquare },
              { id: "shadow", label: "Sombra", icon: FlaskConical },
            ] as const
          ).map((tab) => {
            const Icon = tab.icon;
            const active = activeTab === tab.id;
            return (
              <button
                key={tab.id}
                type="button"
                onClick={() => {
                  setActiveTab(tab.id);
                  if (tab.id === "games") setGameDetailOpen(false);
                  window.scrollTo({ top: 0, behavior: "smooth" });
                }}
                className={cn(
                  "flex flex-col items-center justify-center gap-0.5 text-[11px] font-medium transition-colors cursor-pointer",
                  active ? "text-amber-500 font-semibold" : "text-[var(--text-muted)]"
                )}
              >
                <Icon className={cn("h-5 w-5", active && "text-amber-500")} />
                <span>{tab.label}</span>
              </button>
            );
          })}
        </div>
      </nav>
    </div>
  );
}

export default App;
