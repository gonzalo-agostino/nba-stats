"""FastAPI application for nba-stats (Phase 4)."""

from __future__ import annotations

import asyncio
import logging
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import duckdb
from fastapi import Depends, FastAPI, HTTPException, Query, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse

logger = logging.getLogger(__name__)

from nba_stats.agent.chat import run_copilot_chat
from nba_stats.agent.graph import build_prediction_graph, run_agent_query
from nba_stats.agent.nodes import AgentNodes
from nba_stats.api.cache_control import get_usage_telemetry
from nba_stats.api.client_contract import require_parlay_contract
from nba_stats.api.injuries import InjuryService, normalize_name
from nba_stats.api.odds import (
    DEFAULT_MARKETS,
    DEFAULT_MIN_EDGE_BY_STAT,
    FULL_MARKETS,
    SAVER_MARKETS,
    OddsService,
)
from nba_stats.api.paper_trading import (
    PAPER_TRADING_WRITE_LOCK,
    PregameEligibilityError,
    nba_now,
    nba_today,
    resolve_odds_with_source,
    utc_now,
)
from nba_stats.api.parlay import ParlayService, build_parlay_recommendations
from nba_stats.data.historical_context import HistoryBoundary
from nba_stats.data.schema import init_schema
from nba_stats.data.temporal_integrity import append_paper_trading_exclusions
from nba_stats.api.schemas import (
    ActualBoxscorePlayerRow,
    ActualGameAuditSummary,
    ActualGameBoxscoreResponse,
    ActualGamePickAudit,
    AskRequest,
    AskResponse,
    AuthStatusResponse,
    ChatRequest,
    ChatResponse,
    ExplainRequest,
    ExplainResponse,
    GameEdgeOpportunity,
    GameOddsSummary,
    GamePaceSummary,
    GameSimulationRequest,
    GameSimulationResponse,
    LoginRequest,
    LoginResponse,
    ManualGradePickRequest,
    ParlayBuildRequest,
    PlayerGameLogItem,
    PlayerMarketLine,
    PlayerProfileResponse,
    PlayerSearchItem,
    PlayerSplitsSummary,
    RosterPlayerItem,
    SaveParlayRequest,
    TeamItem,
    TeamSimulationRequest,
    TeamSimulationResponse,
    TodaySlateResponse,
)
from nba_stats.api.security import (
    ALLOWED_CORS_HEADERS,
    ALLOWED_CORS_METHODS,
    AuthManager,
    AuthPrincipal,
    InFlightOperationGuard,
    InMemoryRateLimiter,
    get_client_ip,
    resolve_cors_origins,
)
from nba_stats.api.slate import SlateService
from nba_stats.config import Settings, load_ingestion_config
from nba_stats.data.cdn_sync import sync_finished_games_from_cdn
from nba_stats.data.hf_sync import HFStorageSync
from nba_stats.data.ingest import run_ingestion
from nba_stats.data.storage import (
    STORAGE_WRITE_LOCK,
    IdempotencyConflictError,
    IdempotencyContext,
    IdempotencyStore,
    PersistenceState,
    RemoteStorageBackend,
    StorageConflictError,
    StorageWriteDisabledError,
)
from nba_stats.simulator.schemas import ScenarioRequest, SimulationResult
from nba_stats.simulator.what_if import EntityResolutionError, WhatIfSimulator


def run_late_night_sync_and_publish(
    *,
    run_sync: Any,
    odds_service: OddsService,
    parlay_service: ParlayService,
    hf_sync: HFStorageSync,
    today: date,
) -> dict[str, Any]:
    """Publish completed writes even if a later grading step fails."""
    sync_res = run_sync() or {}
    games_ingested = int(sync_res.get("games_ingested", 0))
    if games_ingested > 0:
        hf_sync.mark_dirty("auto_scheduler_late_night_ingest", critical=False)
    has_critical = False
    publication_attempted = False
    published = False
    try:
        grade_res = odds_service.grade_pending_picks(False, None, False, "scheduler")
        if int(grade_res.get("graded", 0)) > 0:
            hf_sync.mark_dirty("auto_scheduler_late_night_picks", critical=True)
            has_critical = True
        parlay_res = parlay_service.grade_pending_parlays(False, None, False, "scheduler")
        if int(parlay_res.get("graded", 0)) > 0 or int(parlay_res.get("legs_graded", 0)) > 0:
            hf_sync.mark_dirty("auto_scheduler_late_night_parlays", critical=True)
            has_critical = True
    finally:
        if games_ingested > 0 or has_critical or (hf_sync.enabled and hf_sync.manager.has_pending_changes):
            publication_attempted = hf_sync.enabled
            durable = hf_sync.push_db(f"Late-night auto-sync & grade ({today})")
            published = publication_attempted and durable
    return {
        "games_ingested": games_ingested,
        "has_critical": has_critical,
        "publication_attempted": publication_attempted,
        "published": published,
        "grade_res": grade_res,
        "parlay_res": parlay_res,
    }


def create_app(
    settings: Settings | None = None,
    simulator: WhatIfSimulator | None = None,
    agent_graph: Any | None = None,
    agent_nodes: AgentNodes | None = None,
    slate_service: SlateService | None = None,
    injury_service: InjuryService | None = None,
    odds_service: OddsService | None = None,
    enable_scheduler: bool = False,
    storage_backend: RemoteStorageBackend | None = None,
) -> FastAPI:
    """Create and configure the FastAPI application."""
    cfg = settings or Settings()
    hf_sync = HFStorageSync(settings=cfg, backend=storage_backend)
    idempotency_store = IdempotencyStore(duckdb_path=cfg.duckdb_path)

    state: dict[str, Any] = {
        "simulator": simulator,
        "agent_graph": agent_graph,
        "agent_nodes": agent_nodes,
        "slate_service": slate_service
        or SlateService(
            duckdb_path=cfg.duckdb_path,
            ttl_seconds=cfg.slate_cache_ttl_today_seconds,
            historical_ttl_seconds=cfg.slate_cache_ttl_historical_seconds,
        ),
        "injury_service": injury_service
        or InjuryService(
            ttl_seconds=cfg.injuries_cache_ttl_seconds,
            error_backoff_seconds=cfg.injuries_error_backoff_seconds,
            duckdb_path=cfg.duckdb_path,
        ),
        "odds_service": odds_service
        or OddsService(
            duckdb_path=cfg.duckdb_path,
            api_key=cfg.the_odds_api_key,
            min_remaining_credits=cfg.odds_budget_min_remaining,
            budget_hard_stop=cfg.odds_budget_hard_stop_enabled,
            lines_ttl_today_seconds=cfg.odds_lines_ttl_today_seconds,
            lines_ttl_upcoming_seconds=cfg.odds_lines_ttl_upcoming_seconds,
            game_odds_ttl_today_seconds=cfg.game_odds_ttl_today_seconds,
            game_odds_ttl_upcoming_seconds=cfg.game_odds_ttl_upcoming_seconds,
            board_cache_ttl_seconds=cfg.board_cache_ttl_seconds,
        ),
        "parlay_service": ParlayService(duckdb_path=cfg.duckdb_path),
    }
    if isinstance(state["injury_service"], InjuryService):
        state["injury_service"].history_storage_repo = hf_sync.manager.repo_id if hf_sync.enabled else None
        state["injury_service"].on_history_commit = lambda: hf_sync.mark_dirty("injury_observations")
    if isinstance(state["odds_service"], OddsService):
        state["odds_service"].history_storage_repo = hf_sync.manager.repo_id if hf_sync.enabled else None
        state["odds_service"].on_history_commit = lambda: hf_sync.mark_dirty("odds_observations")
    if isinstance(state["parlay_service"], ParlayService):
        state["parlay_service"].history_storage_repo = (
            hf_sync.manager.repo_id if hf_sync.enabled else None
        )
        state["parlay_service"].on_history_commit = lambda: hf_sync.mark_dirty(
            "paper_trading_exclusions"
        )

    _init_lock = threading.Lock()
    _shadow_telemetry_lock = threading.Lock()
    _shadow_capture_telemetry: dict[str, Any] = {
        "total_attempts": 0,
        "total_successes": 0,
        "total_failures": 0,
        "consecutive_failures": 0,
        "last_attempt_at": None,
        "last_trigger": None,
        "last_status": None,
        "last_game_date": None,
        "last_captured_runs": 0,
        "last_scheduled_games": 0,
        "last_skipped_games": 0,
        "last_error_type": None,
        "last_error_message": None,
    }

    def _record_shadow_capture_event(
        *,
        trigger: str,
        game_date_str: str,
        status: str,
        summary: dict[str, Any] | None = None,
        error: Exception | None = None,
    ) -> None:
        from nba_stats.data.storage import sanitize_error_message

        now_iso = datetime.now(UTC).isoformat()
        with _shadow_telemetry_lock:
            _shadow_capture_telemetry["total_attempts"] += 1
            _shadow_capture_telemetry["last_attempt_at"] = now_iso
            _shadow_capture_telemetry["last_trigger"] = trigger
            _shadow_capture_telemetry["last_status"] = status
            _shadow_capture_telemetry["last_game_date"] = game_date_str[:10]
            if status == "error":
                _shadow_capture_telemetry["total_failures"] += 1
                _shadow_capture_telemetry["consecutive_failures"] += 1
                _shadow_capture_telemetry["last_captured_runs"] = 0
                _shadow_capture_telemetry["last_scheduled_games"] = 0
                _shadow_capture_telemetry["last_skipped_games"] = 0
                _shadow_capture_telemetry["last_error_type"] = type(error).__name__ if error else "RuntimeError"
                _shadow_capture_telemetry["last_error_message"] = (
                    sanitize_error_message(str(error)) if error else "Shadow capture failed"
                )
            else:
                _shadow_capture_telemetry["total_successes"] += 1
                _shadow_capture_telemetry["consecutive_failures"] = 0
                _shadow_capture_telemetry["last_captured_runs"] = int((summary or {}).get("captured_runs", 0))
                _shadow_capture_telemetry["last_scheduled_games"] = int((summary or {}).get("scheduled_games_in_slate", 0))
                _shadow_capture_telemetry["last_skipped_games"] = len((summary or {}).get("skipped_games") or [])
                _shadow_capture_telemetry["last_error_type"] = None
                _shadow_capture_telemetry["last_error_message"] = None

    def _get_shadow_capture_telemetry() -> dict[str, Any]:
        with _shadow_telemetry_lock:
            return dict(_shadow_capture_telemetry)

    def _get_simulator() -> WhatIfSimulator:
        if state["simulator"] is None:
            with _init_lock:
                if state["simulator"] is None:
                    sim = WhatIfSimulator(settings=cfg)
                    sim.record_prediction_history = True
                    sim.history_storage_repo = hf_sync.manager.repo_id if hf_sync.enabled else None
                    sim.on_prediction_commit = lambda: hf_sync.mark_dirty("prediction_history")
                    state["simulator"] = sim
        elif isinstance(state["simulator"], WhatIfSimulator):
            state["simulator"].history_storage_repo = (
                hf_sync.manager.repo_id if hf_sync.enabled else None
            )
            state["simulator"].on_prediction_commit = lambda: hf_sync.mark_dirty(
                "prediction_history"
            )
        return state["simulator"]

    def _get_agent_nodes() -> AgentNodes:
        if state["agent_nodes"] is None:
            with _init_lock:
                if state["agent_nodes"] is None:
                    state["agent_nodes"] = AgentNodes(simulator=_get_simulator(), settings=cfg)
        return state["agent_nodes"]

    def _get_graph() -> Any:
        if state["agent_graph"] is None:
            with _init_lock:
                if state["agent_graph"] is None:
                    state["agent_graph"] = build_prediction_graph(
                        simulator=_get_simulator(),
                        settings=cfg,
                    )
        return state["agent_graph"]

    def _assert_db_available_for_read() -> None:
        if not cfg.duckdb_path.exists() and hf_sync.manager.state == PersistenceState.RECOVERY_REQUIRED:
            raise HTTPException(
                status_code=503,
                detail={
                    "message": "Base de datos no disponible: la recuperación remota inicial falló (RECOVERY_REQUIRED).",
                    "persistence": hf_sync.get_status(),
                },
            )

    def _connect_db() -> duckdb.DuckDBPyConnection:
        _assert_db_available_for_read()
        return duckdb.connect(str(cfg.duckdb_path))

    def _get_latest_game_date() -> str | None:
        if not cfg.duckdb_path.exists():
            return None
        try:
            with _connect_db() as con:
                row = con.execute("SELECT MAX(game_date) FROM player_game_logs").fetchall()
            if row and row[0][0] is not None:
                return str(row[0][0])[:10]
        except duckdb.Error:
            return None
        return None

    def _now_nba_et() -> datetime:
        """Return current time in US Eastern (America/New_York via zoneinfo)."""
        return nba_now()

    def _run_cdn_boxscore_sync() -> dict[str, Any]:
        """Fast (~1-3s), Cloud-Run-safe boxscore sync via official cdn.nba.com live endpoints."""
        ing_cfg = load_ingestion_config(cfg)
        res = sync_finished_games_from_cdn(
            duckdb_path=cfg.duckdb_path,
            season_override=ing_cfg.active_season,
        )
        if res.get("games_ingested", 0) > 0:
            if state["simulator"] is not None:
                state["simulator"].clear_caches()
            if hasattr(state["slate_service"], "clear_cache"):
                state["slate_service"].clear_cache()
            else:
                state["slate_service"]._cache.clear()
            if hasattr(state["odds_service"], "clear_board_cache"):
                state["odds_service"].clear_board_cache()
            else:
                state["odds_service"]._board_cache.clear()
        return {
            "season": ing_cfg.active_season,
            "games_ingested": int(res.get("games_ingested", 0)),
            "player_logs_ingested": int(res.get("player_logs_ingested", 0)),
            "latest_game_date": _get_latest_game_date(),
        }

    def _run_incremental_sync() -> dict[str, Any]:
        """Run fast CDN boxscore sync first (works on Cloud Run without stats.nba.com timeouts)."""
        return _run_cdn_boxscore_sync()

    def _has_ungraded_recent_picks(game_date_str: str | None = None) -> bool:
        """Return True if there are PENDING picks/parlays needing boxscore sync."""
        if not cfg.duckdb_path.exists():
            return False
        latest = _get_latest_game_date()
        today_et = _now_nba_et().date()
        target_date: date | None = None
        if game_date_str:
            try:
                target_date = date.fromisoformat(game_date_str[:10])
            except ValueError:
                target_date = None
        try:
            with _connect_db() as con:
                if target_date is not None:
                    if target_date > today_et:
                        return False
                    pick_cnt = con.execute(
                        """
                        SELECT COUNT(*)
                        FROM tracked_picks
                        WHERE status = 'PENDING'
                          AND game_date = ?
                        """,
                        [target_date],
                    ).fetchone()
                    if pick_cnt and int(pick_cnt[0] or 0) > 0:
                        return True
                    parlay_cnt = con.execute(
                        """
                        SELECT COUNT(*)
                        FROM tracked_parlays
                        WHERE (status = 'PENDING' OR (legs_won + legs_lost + legs_void) < legs_total)
                          AND game_date = ?
                        """,
                        [target_date],
                    ).fetchone()
                    return bool(parlay_cnt and int(parlay_cnt[0] or 0) > 0)

                row = con.execute(
                    """
                    SELECT MAX(game_date)
                    FROM (
                        SELECT game_date FROM tracked_picks
                        WHERE status = 'PENDING' AND game_date <= ?
                        UNION ALL
                        SELECT game_date FROM tracked_parlays
                        WHERE (status = 'PENDING' OR (legs_won + legs_lost + legs_void) < legs_total)
                          AND game_date <= ?
                    ) t
                    """,
                    [today_et, today_et],
                ).fetchone()
            if row and row[0] is not None:
                max_pending = str(row[0])[:10]
                recent_cutoff = (today_et - timedelta(days=7)).isoformat()
                if latest is None or max_pending >= latest or max_pending >= recent_cutoff:
                    return True
            with _connect_db() as con:
                has_pred_runs = con.execute(
                    "SELECT COUNT(*) FROM information_schema.tables WHERE table_name = 'prediction_runs'"
                ).fetchone()
                if has_pred_runs and int(has_pred_runs[0]) > 0:
                    recent_cutoff_dt = today_et - timedelta(days=7)
                    shadow_row = con.execute(
                        """
                        SELECT MAX(r.game_date)
                        FROM prediction_runs r
                        WHERE r.source = 'shadow_candidate'
                          AND r.game_date BETWEEN ? AND ?
                          AND NOT EXISTS (
                              SELECT 1 FROM games g
                              WHERE g.game_date = r.game_date
                                AND g.home_pts IS NOT NULL
                                AND g.away_pts IS NOT NULL
                                AND (g.home_pts + g.away_pts) > 0
                                AND (
                                    g.game_id = r.game_id
                                    OR (
                                        r.team_id IS NOT NULL
                                        AND r.opponent_team_id IS NOT NULL
                                        AND (
                                            (g.home_team_id = r.team_id AND g.away_team_id = r.opponent_team_id)
                                            OR (g.home_team_id = r.opponent_team_id AND g.away_team_id = r.team_id)
                                        )
                                    )
                                )
                          )
                        """,
                        [recent_cutoff_dt, today_et],
                    ).fetchone()
                    if shadow_row and shadow_row[0] is not None:
                        return True
        except duckdb.Error:
            return False
        return False

    async def _auto_scheduler_loop() -> None:
        """Zero-dependency background loop for daily sync/grading and pre-game prop snapshots."""
        last_morning_sync_day: date | None = None
        last_night_sync_day: date | None = None
        last_snapshot_day: date | None = None

        while True:
            try:
                if not hf_sync.manager.writes_enabled:
                    await asyncio.sleep(30 * 60)
                    continue
                now_et = _now_nba_et()
                today = now_et.date()

                # 1. Morning auto-sync & auto-grade (after 06:00 ET, once per day)
                if now_et.hour >= 6 and last_morning_sync_day != today:
                    def _run_morning_job() -> None:
                        with in_flight.acquire("sync", "Sync in progress"):
                            latest = _get_latest_game_date()
                            yesterday_iso = (today - timedelta(days=1)).isoformat()
                            ingested = 0
                            if latest is None or latest < yesterday_iso:
                                logger.info("Auto-scheduler: running morning incremental sync & pick grading...")
                                sres = _run_incremental_sync()
                                ingested = int(sres.get("games_ingested", 0))
                            grade_res = state["odds_service"].grade_pending_picks(
                                False,
                                None,
                                False,
                                "scheduler",
                            )
                            parlay_res = state["parlay_service"].grade_pending_parlays(
                                False,
                                None,
                                False,
                                "scheduler",
                            )
                            has_critical = (
                                grade_res.get("graded", 0) > 0
                                or parlay_res.get("graded", 0) > 0
                                or parlay_res.get("legs_graded", 0) > 0
                            )
                            if grade_res.get("graded", 0) > 0:
                                logger.info("Auto-scheduler: graded %d pending picks.", grade_res["graded"])
                            if has_critical or ingested > 0:
                                hf_sync.mark_dirty("auto_scheduler_morning", critical=has_critical)
                                hf_sync.push_db(f"Auto-sync & grade ({today})")

                    await asyncio.to_thread(_run_morning_job)
                    last_morning_sync_day = today

                # 2. Pre-game auto-snapshot (between 15:00 and 20:00 ET, once per day, 0 duplicate credits)
                if 15 <= now_et.hour <= 20 and last_snapshot_day != today and cfg.the_odds_api_key:
                    def _run_snapshot_job() -> None:
                        with in_flight.acquire("snapshot", "Snapshot in progress"):
                            slate = state["slate_service"].get_today_slate(today.isoformat())
                            if slate.get("games"):
                                logger.info("Auto-scheduler: capturing daily prop lines & tracking picks for %s...", today)
                                snap = state["odds_service"].snapshot_and_track_picks(
                                    _get_simulator(),
                                    state["slate_service"],
                                    state["injury_service"],
                                    today.isoformat(),
                                    DEFAULT_MARKETS,
                                    False,
                                )
                                logger.info(
                                    "Auto-scheduler: %d picks registered (from_cache=%s).",
                                    snap.get("picks_registered", 0),
                                    snap.get("lines_from_cache", False),
                                )
                                if int(snap.get("picks_registered", 0)) > 0:
                                    hf_sync.mark_dirty("auto_scheduler_snapshot", critical=True)

                    await asyncio.to_thread(_run_snapshot_job)
                    last_snapshot_day = today

                # 3. Late-night auto-sync & grade (after 23:00 ET) for finished early games
                publication_attempted = False
                if now_et.hour >= 23 and last_night_sync_day != today and (
                    _has_ungraded_recent_picks() or (hf_sync.enabled and hf_sync.manager.has_pending_changes)
                ):
                    def _run_late_job(job_date: date) -> dict[str, Any]:
                        with in_flight.acquire("sync", "Sync in progress"):
                            logger.info("Auto-scheduler: running late-night sync & grading for finished games...")
                            return run_late_night_sync_and_publish(
                                run_sync=_run_incremental_sync,
                                odds_service=state["odds_service"],
                                parlay_service=state["parlay_service"],
                                hf_sync=hf_sync,
                                today=job_date,
                            )

                    late_result = await asyncio.to_thread(_run_late_job, today)
                    if not hf_sync.enabled or not late_result["publication_attempted"] or late_result["published"]:
                        last_night_sync_day = today
                    publication_attempted = late_result["publication_attempted"]
                if not publication_attempted and hf_sync.enabled and hf_sync.manager.has_pending_changes:
                    await asyncio.to_thread(hf_sync.push_db, f"Publish pending changes ({today})")
            except Exception as exc:  # noqa: BLE001
                logger.warning("Auto-scheduler tick error: %s", exc)

            await asyncio.sleep(30 * 60)

    async def _warm_caches_on_startup() -> None:
        """Pre-warm simulator, slate, and today's Prop Board in background so user requests are instant."""
        try:
            await asyncio.sleep(0.5)
            await asyncio.to_thread(
                state["odds_service"].build_prop_board,
                _get_simulator(),
                state["slate_service"],
                state["injury_service"],
                None,
            )
            logger.info("Startup warmup: today's Prop Board cache is warm.")
        except Exception as exc:  # noqa: BLE001
            logger.debug("Startup warmup skipped: %s", exc)

    @asynccontextmanager
    async def _lifespan(_app: FastAPI) -> AsyncIterator[None]:
        await asyncio.to_thread(hf_sync.initialize_on_startup)
        task: asyncio.Task[None] | None = None
        warm_task: asyncio.Task[None] | None = None
        if enable_scheduler:
            warm_task = asyncio.create_task(_warm_caches_on_startup())
            if cfg.auto_sync_enabled and hf_sync.manager.writes_enabled:
                task = asyncio.create_task(_auto_scheduler_loop())
        try:
            yield
        finally:
            if warm_task is not None:
                warm_task.cancel()
            if task is not None:
                task.cancel()
            if (
                hf_sync.enabled
                and hf_sync.manager.has_pending_changes
                and hf_sync.manager.writes_enabled
            ):
                try:
                    await asyncio.to_thread(hf_sync.sync_to_remote, "Best-effort shutdown flush")
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Best-effort shutdown flush failed: %s", exc)

    app = FastAPI(
        title="NBA Stats Analytics API",
        version="0.4.0",
        description="Real-time What-If NBA player stats simulator (LightGBM + SHAP + WOWY) and LangGraph agent.",
        lifespan=_lifespan,
    )
    app.state.hf_sync = hf_sync

    def _assert_storage_writable() -> None:
        try:
            hf_sync.assert_writes_allowed()
        except StorageConflictError as exc:
            raise HTTPException(
                status_code=409,
                detail={
                    "message": str(exc),
                    "persistence": hf_sync.get_status(),
                },
            ) from exc
        except StorageWriteDisabledError as exc:
            raise HTTPException(
                status_code=503,
                detail={
                    "message": str(exc),
                    "persistence": hf_sync.get_status(),
                },
            ) from exc

    def _confirm_durable_sync(
        commit_message: str,
        *,
        operation_id: str | None = None,
        target_generation: int | None = None,
        critical: bool = True,
    ) -> dict[str, Any]:
        sync_res = hf_sync.sync_to_remote(
            commit_message=commit_message,
            operation_id=operation_id,
            target_generation=target_generation,
        )
        payload = sync_res.to_api_dict()
        if sync_res.status == "CONFLICT":
            raise HTTPException(
                status_code=409,
                detail={
                    "message": (
                        "Conflicto de versión remota: otro escritor publicó una versión más reciente. "
                        "Tus cambios locales se preservaron pero NO se sobrescribió el almacenamiento remoto."
                    ),
                    "persistence": payload,
                },
            )
        if not sync_res.durable and cfg.storage_require_remote_durability and critical:
            raise HTTPException(
                status_code=503,
                detail={
                    "message": (
                        "La operación se guardó en el almacenamiento local efímero, pero NO se pudo "
                        "confirmar en el almacenamiento remoto durable. Reintentá o revisá el estado de persistencia."
                    ),
                    "persistence": payload,
                },
            )
        return payload

    def _extract_idempotency_key(http_request: Request) -> str | None:
        raw = (http_request.headers.get("idempotency-key") or "").strip()
        if not raw:
            return None
        if len(raw) > 128:
            raise HTTPException(status_code=400, detail="Idempotency-Key excede el límite de 128 caracteres.")
        return raw

    def _build_idempotency_ctx(
        *,
        http_request: Request,
        endpoint: str,
        payload_for_hash: Any,
        operation_id: str,
    ) -> IdempotencyContext | None:
        idem_key = _extract_idempotency_key(http_request)
        if not idem_key:
            return None
        return IdempotencyContext(
            key=idem_key,
            endpoint=endpoint,
            request_hash=idempotency_store.hash_payload(payload_for_hash),
            operation_id=operation_id,
        )

    def _finalize_idempotent_replay(
        replay_raw: dict[str, Any],
        *,
        commit_message: str,
    ) -> dict[str, Any]:
        replay_resp = {k: v for k, v in replay_raw.items() if not k.startswith("_")}
        op_id = str(replay_raw.get("_operation_id") or f"op_{uuid.uuid4().hex[:12]}")
        if hf_sync.enabled and hf_sync.manager.has_pending_changes:
            persistence = _confirm_durable_sync(
                commit_message=f"{commit_message} (idempotent retry)",
                operation_id=op_id,
                critical=True,
            )
        else:
            st = hf_sync.get_status()
            persistence = {
                "durable": True,
                "mode": "remote_confirmed" if hf_sync.enabled else "local_only",
                "status": "IDEMPOTENT_REPLAY",
                "state": st["state"],
                "operation_id": op_id,
                "local_generation": st["local_generation"],
                "synced_generation": st["synced_generation"],
                "remote_commit_sha": st["remote_commit_sha"],
                "conflict_detected": st["conflict_detected"],
                "error": None,
            }
        replay_resp["persistence"] = persistence
        replay_resp["idempotent_replay"] = True
        return replay_resp

    auth_manager = AuthManager(settings=cfg)
    rate_limiter = InMemoryRateLimiter(enabled=cfg.rate_limit_enabled)
    in_flight = InFlightOperationGuard()

    require_user_auth = Depends(auth_manager.require_user)
    require_operator_auth = Depends(auth_manager.require_user_or_cron)
    limit_auth_login = Depends(rate_limiter.dependency("auth_login", max_requests=8, window_seconds=60))
    limit_ai_vertex = Depends(rate_limiter.dependency("ai_vertex", max_requests=15, window_seconds=60))
    limit_odds_snapshot = Depends(rate_limiter.dependency("odds_snapshot", max_requests=4, window_seconds=300))
    limit_sync_admin = Depends(rate_limiter.dependency("sync_admin", max_requests=6, window_seconds=300))
    limit_paper_write = Depends(rate_limiter.dependency("paper_write", max_requests=20, window_seconds=60))
    limit_compute = Depends(rate_limiter.dependency("compute_read", max_requests=60, window_seconds=60))
    limit_board = Depends(rate_limiter.dependency("prop_board", max_requests=30, window_seconds=60))

    cors_origins = resolve_cors_origins(cfg)
    app.add_middleware(GZipMiddleware, minimum_size=1000)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=cors_origins,
        allow_credentials=False,
        allow_methods=ALLOWED_CORS_METHODS,
        allow_headers=ALLOWED_CORS_HEADERS,
        max_age=3600,
    )

    @app.middleware("http")
    async def security_headers_middleware(request: Request, call_next: Any) -> Response:
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        has_auth = bool(
            request.headers.get("authorization") or request.headers.get("x-cron-token")
        )
        if request.url.path.startswith("/api/v1/auth/") or has_auth:
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate"
            response.headers["Pragma"] = "no-cache"
        return response

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("Unhandled error on %s %s", request.method, request.url.path, exc_info=exc)
        return JSONResponse(
            status_code=500,
            content={"detail": "Ocurrió un error interno en el servidor."},
        )

    @app.get("/api/v1/health")
    def health() -> dict[str, Any]:
        flags = hf_sync.get_public_health_flags()
        return {
            "status": "ok" if flags["storage_ready"] else "degraded",
            "latest_game_date": _get_latest_game_date(),
            "storage_ready": flags["storage_ready"],
        }

    @app.get(
        "/api/v1/storage/status",
        dependencies=[require_user_auth],
    )
    def storage_status() -> dict[str, Any]:
        """Return sanitized persistence, recovery, and remote sync diagnostics (private)."""
        return hf_sync.get_status()

    @app.get(
        "/api/v1/usage/status",
        dependencies=[require_user_auth],
    )
    def usage_status() -> dict[str, Any]:
        """Return authenticated operational telemetry: Odds API budget, caches, providers, LLM, and storage."""
        odds_svc: OddsService = state["odds_service"]
        slate_svc: SlateService = state["slate_service"]
        inj_svc: InjuryService = state["injury_service"]
        sim_obj = state["simulator"]
        telemetry_snap = get_usage_telemetry().snapshot()
        storage_snap = hf_sync.get_status()
        return {
            **telemetry_snap,
            "odds_budget": odds_svc.budget.snapshot() if hasattr(odds_svc, "budget") else None,
            "caches": {
                "slate": slate_svc.cache_info() if hasattr(slate_svc, "cache_info") else {},
                "injuries": inj_svc.cache_info() if hasattr(inj_svc, "cache_info") else {},
                "odds_board": odds_svc.cache_info() if hasattr(odds_svc, "cache_info") else {},
                "simulator": sim_obj.cache_info() if (sim_obj is not None and hasattr(sim_obj, "cache_info")) else None,
            },
            "storage_persistence": {
                "scope": "persistent_and_remote",
                "state": storage_snap.get("state"),
                "remote_enabled": storage_snap.get("remote_enabled"),
                "last_synced_at": storage_snap.get("last_synced_at"),
                "dirty_generation": storage_snap.get("dirty_generation"),
                "synced_generation": storage_snap.get("synced_generation"),
                "has_pending_changes": storage_snap.get("has_pending_changes"),
            },
            "shadow_capture": _get_shadow_capture_telemetry(),
        }

    @app.post(
        "/api/v1/storage/sync",
        dependencies=[limit_sync_admin],
    )
    def storage_sync_retry(
        principal: AuthPrincipal = require_operator_auth,
    ) -> dict[str, Any]:
        """Manually retry pushing pending local DuckDB changes to durable remote storage."""
        _assert_storage_writable()
        with in_flight.acquire("storage_sync", "Ya hay una sincronización de almacenamiento en curso."):
            persistence = _confirm_durable_sync(
                commit_message=f"Manual storage sync ({principal.role})",
                critical=True,
            )
            return {"status": "ok", "persistence": persistence}

    @app.get("/api/v1/auth/status", response_model=AuthStatusResponse)
    def auth_status(request: Request) -> AuthStatusResponse:
        principal = auth_manager.resolve_optional_principal(request)
        return AuthStatusResponse(
            auth_required=auth_manager.auth_required,
            authenticated=principal is not None,
            role=principal.role if principal else None,
            expires_at=principal.expires_at if principal else None,
            configured=auth_manager.dev_bypass_active or auth_manager.user_auth_configured,
        )

    @app.post(
        "/api/v1/auth/login",
        response_model=LoginResponse,
        dependencies=[limit_auth_login],
    )
    def auth_login(payload: LoginRequest) -> LoginResponse:
        if auth_manager.dev_bypass_active:
            return LoginResponse(
                access_token="local-dev-bypass",
                token_type="bearer",
                expires_at=(datetime.now(UTC) + timedelta(hours=12)).isoformat(),
                expires_in=12 * 3600,
                role="dev",
            )
        if not auth_manager.user_auth_configured:
            logger.error("Login attempted while AUTH_PASSWORD(_HASH) or AUTH_TOKEN_SECRET is missing.")
            raise HTTPException(
                status_code=503,
                detail="Autenticación no configurada en el servidor.",
            )
        if not auth_manager.verify_login_password(payload.password):
            raise HTTPException(
                status_code=401,
                detail="Contraseña incorrecta.",
            )
        token, expires_at, expires_in = auth_manager.issue_user_token()
        return LoginResponse(
            access_token=token,
            token_type="bearer",
            expires_at=expires_at,
            expires_in=expires_in,
            role="user",
        )

    @app.post("/api/v1/auth/logout")
    def auth_logout() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(
        "/api/v1/sync",
        dependencies=[limit_sync_admin],
    )
    def sync_warehouse(
        principal: AuthPrincipal = require_operator_auth,
    ) -> dict[str, Any]:
        """Run incremental ingestion for the active season and invalidate in-memory caches."""
        _assert_storage_writable()
        with in_flight.acquire("sync", "Ya hay una sincronización en curso. Esperá a que finalice."):
            try:
                sync_info = _run_incremental_sync()
            except Exception as exc:
                logger.exception("Error sincronizando datos")
                raise HTTPException(
                    status_code=500,
                    detail="Error interno al sincronizar datos de la NBA.",
                ) from exc

            prev_inj_fp = (
                state["injury_service"].cache_info().get("fingerprint")
                if hasattr(state["injury_service"], "cache_info")
                else None
            )
            new_inj = state["injury_service"].get_injuries(force_refresh=True)
            if new_inj.get("fingerprint") != prev_inj_fp:
                if hasattr(state["odds_service"], "clear_board_cache"):
                    state["odds_service"].clear_board_cache()
                else:
                    state["odds_service"]._board_cache.clear()
            grade_summary = state["odds_service"].grade_pending_picks(
                actor_role=principal.role,
            )
            parlay_grade_summary = state["parlay_service"].grade_pending_parlays(
                actor_role=principal.role,
            )
            has_critical = (
                grade_summary.get("graded", 0) > 0
                or parlay_grade_summary.get("graded", 0) > 0
                or parlay_grade_summary.get("legs_graded", 0) > 0
            )
            has_any_change = has_critical or sync_info.get("games_ingested", 0) > 0
            op_gen: int | None = None
            if has_any_change:
                op_gen = hf_sync.mark_dirty("api_sync_and_grade", critical=has_critical)
            persistence = _confirm_durable_sync(
                commit_message="API sync & grade",
                target_generation=op_gen,
                critical=has_critical or hf_sync.manager.has_pending_changes,
            )

            return {
                "status": "ok",
                **sync_info,
                "graded_picks": grade_summary,
                "graded_parlays": parlay_grade_summary,
                "persistence": persistence,
            }

    @app.get("/api/v1/props/lines")
    def get_prop_lines(
        game_date: str | None = Query(default=None, description="Fecha YYYY-MM-DD."),
    ) -> dict[str, Any]:
        _assert_db_available_for_read()
        svc: OddsService = state["odds_service"]
        try:
            ref_date = date.fromisoformat(game_date[:10]) if game_date else nba_today()
        except ValueError as exc:
            raise HTTPException(status_code=400, detail="Formato de fecha inválido. Usá YYYY-MM-DD.") from exc
        lines = svc.get_lines_for_date(ref_date)
        return {
            "game_date": ref_date.isoformat(),
            "lines": lines,
            "requests_remaining": svc.requests_remaining,
        }

    @app.post(
        "/api/v1/props/snapshot",
        dependencies=[require_operator_auth, limit_odds_snapshot],
    )
    def snapshot_daily_props(
        game_date: str | None = Query(default=None, description="Fecha YYYY-MM-DD opcional."),
        force_refresh: bool = Query(default=False),
        mode: str = Query(default="saver", description="'saver' (PTS+AST+RA+PRA, 4 cred/partido) o 'full' (10 stats)."),
        min_edge: float | None = Query(default=None, ge=0.5, le=10.0),
        include_shadow: bool = Query(
            default=True,
            description="Ejecutar captura sombra integrada (desactivar para ejecutarla en paso separado).",
        ),
    ) -> dict[str, Any]:
        """Auto-fetch market prop lines, run ML projections, and register high-edge picks."""
        _assert_storage_writable()
        svc: OddsService = state["odds_service"]
        markets = FULL_MARKETS if mode.lower() == "full" else SAVER_MARKETS
        # This process-local lock covers the entire capture and publication.
        # The internal scheduler uses the same key. Other revisions do not share it.
        with in_flight.acquire("snapshot", "Ya hay una captura de líneas en curso. Esperá a que finalice."):
            try:
                result = svc.snapshot_and_track_picks(
                    simulator=_get_simulator(),
                    slate_service=state["slate_service"],
                    injury_service=state["injury_service"],
                    game_date_str=game_date,
                    markets=markets,
                    force_refresh=force_refresh,
                    min_edge_override=min_edge,
                )
            except ValueError as exc:
                logger.warning("Snapshot validation/config error: %s", exc)
                raise HTTPException(
                    status_code=400,
                    detail="No se pudieron capturar líneas de mercado con los parámetros o configuración actuales.",
                ) from exc
            except Exception as exc:
                logger.exception("Error capturando líneas")
                raise HTTPException(
                    status_code=500,
                    detail="Error interno al capturar líneas de mercado.",
                ) from exc

            op_gen: int | None = None
            if result.get("picks_registered", 0) > 0:
                op_gen = hf_sync.mark_dirty("props_snapshot", critical=True)

            shadow_summary: dict[str, Any] | None = None
            shadow_date_str = str(result.get("game_date") or game_date or _now_nba_et().date().isoformat())[:10]
            if include_shadow:
                try:
                    with in_flight.acquire(
                        "shadow_capture",
                        "Ya hay una captura sombra en curso. Esperá a que finalice.",
                    ):
                        shadow_summary = _run_shadow_capture_for_date(
                            game_date_str=shadow_date_str,
                            injury_context=state["injury_service"].get_injuries(force_refresh=False),
                        )
                    status_label = "skipped" if shadow_summary.get("skipped") else "ok"
                    _record_shadow_capture_event(
                        trigger="props_snapshot",
                        game_date_str=shadow_date_str,
                        status=status_label,
                        summary=shadow_summary,
                    )
                    if shadow_summary and shadow_summary.get("captured_runs", 0) > 0:
                        shadow_gen = hf_sync.mark_dirty("shadow_capture", critical=False)
                        op_gen = max(op_gen or 0, shadow_gen)
                except HTTPException as exc:
                    if exc.status_code == 409:
                        shadow_summary = {
                            "ok": True,
                            "skipped": True,
                            "reason": "shadow_capture_in_flight",
                        }
                        _record_shadow_capture_event(
                            trigger="props_snapshot",
                            game_date_str=shadow_date_str,
                            status="skipped",
                            summary=shadow_summary,
                        )
                    else:
                        logger.exception(
                            "Non-blocking shadow capture failed during props_snapshot for %s",
                            shadow_date_str,
                        )
                        _record_shadow_capture_event(
                            trigger="props_snapshot",
                            game_date_str=shadow_date_str,
                            status="error",
                            error=exc,
                        )
                        shadow_summary = {
                            "ok": False,
                            "skipped": True,
                            "reason": "shadow_capture_error",
                            "error_type": type(exc).__name__,
                        }
                except Exception as exc:
                    logger.exception(
                        "Non-blocking shadow capture failed during props_snapshot for %s",
                        shadow_date_str,
                    )
                    _record_shadow_capture_event(
                        trigger="props_snapshot",
                        game_date_str=shadow_date_str,
                        status="error",
                        error=exc,
                    )
                    shadow_summary = {
                        "ok": False,
                        "skipped": True,
                        "reason": "shadow_capture_error",
                        "error_type": type(exc).__name__,
                    }

            persistence = _confirm_durable_sync(
                commit_message=f"API snapshot ({result.get('game_date')})",
                target_generation=op_gen,
                critical=True,
            )
            return {**result, "shadow_capture": shadow_summary, "persistence": persistence}

    @app.post(
        "/api/v1/props/grade",
        dependencies=[limit_sync_admin],
    )
    def grade_picks(
        force_regrade: bool = Query(default=False, description="Re-verificar todos los picks contra boxscores exactos."),
        override_manual: bool = Query(default=False, description="Sobrescribir también calificaciones manuales (solo usuario autenticado)."),
        override_unknown: bool = Query(default=False, description="Sobrescribir también calificaciones históricas UNKNOWN (solo usuario autenticado)."),
        dry_run: bool = Query(default=False, description="Simular y listar registros afectados sin modificar la base de datos."),
        game_date: str | None = Query(default=None, description="Fecha opcional YYYY-MM-DD a verificar."),
        sync_boxscores: bool = Query(default=True, description="Sincronizar boxscores nuevos de NBA antes de calificar."),
        principal: AuthPrincipal = require_operator_auth,
    ) -> dict[str, Any]:
        """Sync latest NBA boxscores (when needed) and grade PENDING tracked picks & parlays."""
        if (override_manual or override_unknown) and principal.role == "cron":
            raise HTTPException(
                status_code=403,
                detail="El token de tareas programadas no puede sobrescribir calificaciones manuales ni históricas UNKNOWN.",
            )

        if not dry_run:
            _assert_storage_writable()

        svc: OddsService = state["odds_service"]
        parlay_svc: ParlayService = state["parlay_service"]
        synced_logs = 0
        sync_error: str | None = None

        with in_flight.acquire("grade", "Ya hay una calificación en curso. Esperá a que finalice."):
            if not dry_run and sync_boxscores and (_has_ungraded_recent_picks(game_date) or force_regrade):
                try:
                    sync_info = _run_incremental_sync()
                    synced_logs = int(sync_info.get("player_logs_ingested", 0))
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Pre-grade boxscore sync failed (continuing with local DB): %s", exc)
                    sync_error = "No se pudieron sincronizar los boxscores recientes; se calificó con datos locales."

            res = svc.grade_pending_picks(
                force_regrade=force_regrade,
                game_date_str=game_date,
                override_manual=override_manual,
                actor_role=principal.role,
                override_unknown=override_unknown,
                dry_run=dry_run,
            )
            parlay_res = parlay_svc.grade_pending_parlays(
                force_regrade=force_regrade,
                game_date_str=game_date,
                override_manual=override_manual,
                actor_role=principal.role,
                override_unknown=override_unknown,
                dry_run=dry_run,
            )
            persistence: dict[str, Any] | None = None
            changed = (
                synced_logs > 0
                or res.get("graded", 0) > 0
                or res.get("reset_to_pending", 0) > 0
                or parlay_res.get("graded", 0) > 0
                or parlay_res.get("legs_graded", 0) > 0
                or force_regrade
            )
            if not dry_run and changed:
                op_gen = hf_sync.mark_dirty("props_grade", critical=True)
                persistence = _confirm_durable_sync(
                    commit_message=f"API {'regrade' if force_regrade else 'grade'} ({res['graded']} picks, {parlay_res['graded']} parlays)",
                    target_generation=op_gen,
                    critical=True,
                )
            out_payload: dict[str, Any] = {
                **res,
                "parlays": parlay_res,
                "synced_logs": synced_logs,
                "latest_game_date": _get_latest_game_date(),
                "sync_error": sync_error,
            }
            if persistence is not None:
                out_payload["persistence"] = persistence
            return out_payload

    @app.patch(
        "/api/v1/props/picks/{pick_id}/grade",
        dependencies=[limit_paper_write],
    )
    def manual_grade_tracked_pick(
        pick_id: str,
        request: ManualGradePickRequest,
        http_request: Request,
        principal: AuthPrincipal = require_user_auth,
    ) -> dict[str, Any]:
        """Manually grade or reset a single tracked pick (0 Odds API credits)."""
        _assert_storage_writable()
        endpoint_key = f"PATCH:/api/v1/props/picks/{pick_id}/grade"
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        idem_ctx = _build_idempotency_ctx(
            http_request=http_request,
            endpoint=endpoint_key,
            payload_for_hash={"pick_id": pick_id, **request.model_dump()},
            operation_id=op_id,
        )
        op_gen_box: list[int] = []

        def _on_commit() -> None:
            op_gen_box.append(hf_sync.mark_dirty("manual_grade_pick", critical=True))

        svc: OddsService = state["odds_service"]
        try:
            updated = svc.manual_grade_pick(
                pick_id=pick_id,
                status=request.status,
                actual_value=request.actual_value,
                actor_role=principal.role,
                idempotency=idem_ctx,
                on_commit=_on_commit,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            logger.warning("Manual grade pick validation error: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Pick no encontrado.")
        if updated.get("_idempotent_replay"):
            return _finalize_idempotent_replay(
                updated,
                commit_message=f"Manual grade pick ({pick_id})",
            )
        persistence = _confirm_durable_sync(
            commit_message=f"Manual grade pick ({pick_id} -> {updated['status']})",
            operation_id=op_id,
            target_generation=op_gen_box[0] if op_gen_box else None,
            critical=True,
        )
        return {**updated, "persistence": persistence}

    @app.patch(
        "/api/v1/props/parlays/{parlay_id}/legs/{pick_id}/grade",
        dependencies=[limit_paper_write],
    )
    def manual_grade_parlay_leg(
        parlay_id: str,
        pick_id: str,
        request: ManualGradePickRequest,
        http_request: Request,
        principal: AuthPrincipal = require_user_auth,
    ) -> dict[str, Any]:
        """Manually grade a single leg of a saved parlay and recompute its status/ROI."""
        _assert_storage_writable()
        endpoint_key = f"PATCH:/api/v1/props/parlays/{parlay_id}/legs/{pick_id}/grade"
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        idem_ctx = _build_idempotency_ctx(
            http_request=http_request,
            endpoint=endpoint_key,
            payload_for_hash={"parlay_id": parlay_id, "pick_id": pick_id, **request.model_dump()},
            operation_id=op_id,
        )
        op_gen_box: list[int] = []

        def _on_commit() -> None:
            op_gen_box.append(hf_sync.mark_dirty("manual_grade_parlay_leg", critical=True))

        parlay_svc: ParlayService = state["parlay_service"]
        try:
            updated = parlay_svc.manual_grade_leg(
                parlay_id=parlay_id,
                pick_id=pick_id,
                status=request.status,
                actual_value=request.actual_value,
                actor_role=principal.role,
                idempotency=idem_ctx,
                on_commit=_on_commit,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except ValueError as exc:
            logger.warning("Manual grade parlay leg validation error: %s", exc)
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except KeyError as exc:
            logger.warning("Manual grade parlay leg not found: %s", exc)
            raise HTTPException(status_code=404, detail="Pata no encontrada en la combinada.") from exc
        if updated is None:
            raise HTTPException(status_code=404, detail="Combinada no encontrada.")
        if updated.get("_idempotent_replay"):
            return _finalize_idempotent_replay(
                updated,
                commit_message=f"Manual grade parlay leg ({parlay_id}/{pick_id})",
            )
        persistence = _confirm_durable_sync(
            commit_message=f"Manual grade parlay leg ({parlay_id}/{pick_id} -> {updated['status']})",
            operation_id=op_id,
            target_generation=op_gen_box[0] if op_gen_box else None,
            critical=True,
        )
        return {**updated, "persistence": persistence}

    @app.post(
        "/api/v1/props/build-parlay",
        dependencies=[Depends(require_parlay_contract), limit_board],
    )
    def build_parlay(request: ParlayBuildRequest) -> dict[str, Any]:
        """Build optimal parlay (combinada) suggestions matching target_odds and locked picks."""
        svc: OddsService = state["odds_service"]
        slate_svc: SlateService = state["slate_service"]
        board = svc.build_prop_board(
            simulator=_get_simulator(),
            slate_service=slate_svc,
            injury_service=state["injury_service"],
            game_date_str=request.game_date,
        )
        board_date_str = str(board.get("game_date") or "")[:10]
        slate = slate_svc.get_today_slate(game_date=board_date_str or request.game_date) or {}
        slate_games = slate.get("games") or []
        games_by_id = {str(g["game_id"]): g for g in slate_games if g.get("game_id")}
        slate_meta = {
            "source": slate.get("source"),
            "stale": bool(slate.get("stale", False)),
            "fallback": bool(slate.get("fallback", False)),
            "freshness": slate.get("freshness"),
            "age_seconds": slate.get("age_seconds"),
        }
        ref_d: date | None = None
        if board_date_str:
            try:
                ref_d = date.fromisoformat(board_date_str)
            except ValueError:
                ref_d = None
        build_exclusions: list[dict[str, Any]] = []
        parlay_svc: ParlayService = state["parlay_service"]
        # Use the same connection mode as _connect_db() and service connections;
        # DuckDB rejects mixing read_only=True with an open read-write connection
        # to the same database file in the same process.
        eval_con = (
            duckdb.connect(str(cfg.duckdb_path))
            if cfg.duckdb_path.exists()
            else None
        )
        try:
            result = build_parlay_recommendations(
                board.get("items") or [],
                request,
                games_by_id=games_by_id,
                ref_date=ref_d,
                now_utc=utc_now(),
                slate_meta=slate_meta,
                con=eval_con,
                storage_repo=parlay_svc.history_storage_repo,
                exclusion_out=build_exclusions,
            )
        finally:
            if eval_con is not None:
                eval_con.close()
        if build_exclusions and cfg.duckdb_path.exists():
            try:
                with PAPER_TRADING_WRITE_LOCK, duckdb.connect(str(cfg.duckdb_path)) as rw_con:
                    init_schema(rw_con)
                    inserted = append_paper_trading_exclusions(rw_con, build_exclusions)
                if inserted > 0 and parlay_svc.on_history_commit is not None:
                    parlay_svc.on_history_commit()
            except Exception as exc:  # noqa: BLE001
                logger.warning("Failed to record build_parlay exclusion audit: %s", exc)
        return {
            "game_date": board.get("game_date"),
            **result,
        }

    @app.get(
        "/api/v1/props/parlays",
        dependencies=[require_user_auth],
    )
    def list_tracked_parlays(
        limit: int = Query(default=100, ge=10, le=300),
    ) -> dict[str, Any]:
        """Return saved parlays history, Win Rate, ROI, and net units (private)."""
        _assert_db_available_for_read()
        parlay_svc: ParlayService = state["parlay_service"]
        return parlay_svc.get_parlay_history(limit=limit)

    @app.post(
        "/api/v1/props/parlays",
        dependencies=[require_user_auth, limit_paper_write],
    )
    def save_tracked_parlay(
        request: SaveParlayRequest,
        http_request: Request,
    ) -> dict[str, Any]:
        """Save a parlay to DuckDB for automatic Win Rate/ROI tracking."""
        _assert_storage_writable()
        endpoint_key = "POST:/api/v1/props/parlays"
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        idem_ctx = _build_idempotency_ctx(
            http_request=http_request,
            endpoint=endpoint_key,
            payload_for_hash=request.model_dump(),
            operation_id=op_id,
        )
        op_gen_box: list[int] = []

        def _on_commit() -> None:
            op_gen_box.append(hf_sync.mark_dirty("save_parlay", critical=True))

        parlay_svc: ParlayService = state["parlay_service"]
        try:
            saved = parlay_svc.save_parlay(
                request,
                idempotency=idem_ctx,
                on_commit=_on_commit,
                slate_service=state["slate_service"],
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        except PregameEligibilityError as exc:
            raise HTTPException(
                status_code=422,
                detail={
                    "code": "PREGAME_ELIGIBILITY_VIOLATION",
                    "message": str(exc),
                    "exclusions": exc.exclusions,
                },
            ) from exc
        if saved.get("_idempotent_replay"):
            return _finalize_idempotent_replay(saved, commit_message="Save parlay")
        persistence = _confirm_durable_sync(
            commit_message=f"Save parlay ({saved['parlay_id']})",
            operation_id=op_id,
            target_generation=op_gen_box[0] if op_gen_box else None,
            critical=True,
        )
        return {**saved, "persistence": persistence}

    @app.delete(
        "/api/v1/props/parlays/{parlay_id}",
        dependencies=[require_user_auth, limit_paper_write],
    )
    def delete_tracked_parlay(
        parlay_id: str,
        http_request: Request,
    ) -> dict[str, Any]:
        """Delete a saved parlay from DuckDB."""
        _assert_storage_writable()
        endpoint_key = f"DELETE:/api/v1/props/parlays/{parlay_id}"
        op_id = f"op_{uuid.uuid4().hex[:12]}"
        idem_ctx = _build_idempotency_ctx(
            http_request=http_request,
            endpoint=endpoint_key,
            payload_for_hash={"parlay_id": parlay_id},
            operation_id=op_id,
        )
        op_gen_box: list[int] = []

        def _on_commit() -> None:
            op_gen_box.append(hf_sync.mark_dirty("delete_parlay", critical=True))

        parlay_svc: ParlayService = state["parlay_service"]
        try:
            deleted = parlay_svc.delete_parlay(
                parlay_id,
                idempotency=idem_ctx,
                on_commit=_on_commit,
            )
        except IdempotencyConflictError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        if isinstance(deleted, dict) and deleted.get("_idempotent_replay"):
            return _finalize_idempotent_replay(
                deleted,
                commit_message=f"Delete parlay ({parlay_id})",
            )
        if not deleted:
            raise HTTPException(status_code=404, detail="Combinada no encontrada.")
        resp_body = {"status": "deleted", "parlay_id": parlay_id}
        persistence = _confirm_durable_sync(
            commit_message=f"Delete parlay ({parlay_id})",
            operation_id=op_id,
            target_generation=op_gen_box[0] if op_gen_box else None,
            critical=True,
        )
        return {**resp_body, "persistence": persistence}

    @app.post(
        "/api/v1/props/parlays/grade",
        dependencies=[limit_sync_admin],
    )
    def grade_parlays(
        principal: AuthPrincipal = require_operator_auth,
    ) -> dict[str, Any]:
        """Grade all PENDING saved parlays (and pending legs) against actual NBA boxscores."""
        _assert_storage_writable()
        parlay_svc: ParlayService = state["parlay_service"]
        with in_flight.acquire("grade", "Ya hay una calificación en curso. Esperá a que finalice."):
            res = parlay_svc.grade_pending_parlays(actor_role=principal.role)
            if res.get("graded", 0) > 0 or res.get("legs_graded", 0) > 0:
                op_gen = hf_sync.mark_dirty("grade_parlays", critical=True)
                persistence = _confirm_durable_sync(
                    commit_message=f"Grade parlays ({res['graded']})",
                    target_generation=op_gen,
                    critical=True,
                )
                return {**res, "persistence": persistence}
            return res

    @app.get(
        "/api/v1/props/performance",
        dependencies=[require_user_auth],
    )
    def get_props_performance(
        limit: int = Query(default=1000, ge=10, le=5000),
        game_date: str | None = Query(default=None, description="Filtrar historial y KPIs por fecha YYYY-MM-DD."),
    ) -> dict[str, Any]:
        """Return live Win Rate, ROI, net units, breakdowns, and tracked pick history (private)."""
        _assert_db_available_for_read()
        svc: OddsService = state["odds_service"]
        return svc.get_performance_summary(limit=limit, game_date_str=game_date)

    @app.get(
        "/api/v1/props/board",
        dependencies=[limit_board],
    )
    def get_props_board(
        game_date: str | None = Query(default=None, description="Fecha YYYY-MM-DD opcional."),
    ) -> dict[str, Any]:
        """Return Outlier-style visual Prop Board (cached lines + Hit Rates + Spread/Total + ML)."""
        _assert_db_available_for_read()
        svc: OddsService = state["odds_service"]
        return svc.build_prop_board(
            simulator=_get_simulator(),
            slate_service=state["slate_service"],
            injury_service=state["injury_service"],
            game_date_str=game_date,
        )

    @app.get("/api/v1/props/player-chart")
    def get_player_prop_chart(
        player_id: int = Query(...),
        stat: str = Query(...),
        line: float = Query(...),
        side: str = Query(default="OVER"),
        without_player_id: int | None = Query(default=None),
        without_player_ids: list[str] | None = Query(default=None),
        limit: int = Query(default=20, ge=5, le=30),
        game_date: date | None = None,
        prediction_cutoff: datetime | None = None,
    ) -> dict[str, Any]:
        """Recalculate real historical Hit Rates and bar chart for custom line or WOWY teammate filter."""
        svc: OddsService = state["odds_service"]
        parsed_without_ids: list[int] = []
        if without_player_ids:
            for raw_entry in without_player_ids:
                for token in raw_entry.split(","):
                    cleaned = token.strip()
                    if not cleaned:
                        continue
                    try:
                        parsed_without_ids.append(int(cleaned))
                    except ValueError as exc:
                        raise HTTPException(
                            status_code=422,
                            detail="without_player_ids debe contener enteros válidos.",
                        ) from exc
            if len(parsed_without_ids) > 15:
                raise HTTPException(
                    status_code=422,
                    detail="without_player_ids admite como máximo 15 IDs.",
                )
        try:
            boundary = (
                HistoryBoundary.build((game_date or nba_today()).isoformat(), prediction_cutoff)
                if game_date is not None or prediction_cutoff is not None else None
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return svc.get_player_chart_data(
            player_id=player_id,
            stat=stat,
            line=line,
            side=side,
            without_player_id=without_player_id,
            without_player_ids=parsed_without_ids or None,
            limit=limit,
            **({"boundary": boundary} if boundary is not None else {}),
        )

    @app.get("/api/v1/slate/today", response_model=TodaySlateResponse)
    def get_today_slate(
        request: Request,
        game_date: str | None = Query(default=None, description="Fecha YYYY-MM-DD opcional."),
        refresh: bool = Query(default=False),
    ) -> TodaySlateResponse:
        if refresh:
            auth_manager.require_user_or_cron(request)
            rate_limiter.check("refresh_feed", get_client_ip(request), max_requests=10, window_seconds=60)
        svc: SlateService = state["slate_service"]
        payload = svc.get_today_slate(game_date=game_date, force_refresh=refresh)
        return TodaySlateResponse.model_validate(payload)

    @app.get("/api/v1/teams", response_model=list[TeamItem])
    def list_teams() -> list[TeamItem]:
        with _connect_db() as con:
            rows = con.execute(
                """
                SELECT team_id, abbreviation, full_name
                FROM teams
                ORDER BY abbreviation ASC
                """
            ).fetchall()
        return [TeamItem(team_id=int(r[0]), abbreviation=str(r[1]), full_name=str(r[2])) for r in rows]

    @app.get("/api/v1/players", response_model=list[PlayerSearchItem])
    def search_players(
        q: str = Query(default="", description="Búsqueda parcial por nombre (insensible a tildes)."),
        limit: int = Query(default=12, ge=1, le=50),
    ) -> list[PlayerSearchItem]:
        term = q.strip()
        with _connect_db() as con:
            rows = con.execute(
                """
                WITH ranked AS (
                    SELECT
                        player_id,
                        player_name,
                        team_id,
                        team_abbreviation,
                        min,
                        pts,
                        ROW_NUMBER() OVER (
                            PARTITION BY player_id
                            ORDER BY game_date DESC, game_id DESC
                        ) AS rn
                    FROM player_game_logs
                ),
                recent_10 AS (
                    SELECT
                        player_id,
                        AVG(min) AS avg_min_10,
                        AVG(pts) AS avg_pts_10
                    FROM ranked
                    WHERE rn <= 10
                    GROUP BY player_id
                )
                SELECT
                    l.player_id,
                    l.player_name,
                    l.team_id,
                    l.team_abbreviation,
                    COALESCE(p.pos_group, 'UNK') AS pos_group,
                    COALESCE(r10.avg_min_10, 0.0) AS avg_min_10,
                    COALESCE(r10.avg_pts_10, 0.0) AS avg_pts_10
                FROM ranked l
                LEFT JOIN players p ON l.player_id = p.player_id
                LEFT JOIN recent_10 r10 ON l.player_id = r10.player_id
                WHERE l.rn = 1
                  AND (? = '' OR strip_accents(LOWER(l.player_name)) LIKE strip_accents(LOWER(?)))
                ORDER BY
                    CASE WHEN ? <> '' AND strip_accents(LOWER(l.player_name)) LIKE strip_accents(LOWER(?)) THEN 0 ELSE 1 END,
                    r10.avg_min_10 DESC NULLS LAST,
                    l.player_name ASC
                LIMIT ?
                """,
                [term, f"%{term}%", term, f"{term}%", limit],
            ).fetchall()

        return [
            PlayerSearchItem(
                player_id=int(r[0]),
                full_name=str(r[1]),
                team_id=int(r[2]),
                team_abbreviation=str(r[3]),
                pos_group=str(r[4]),
                avg_min_10=round(float(r[5]), 1),
                avg_pts_10=round(float(r[6]), 1),
            )
            for r in rows
        ]

    @app.get("/api/v1/teams/{team_id}/roster", response_model=list[RosterPlayerItem])
    def get_team_roster(
        team_id: int,
        limit: int = Query(default=14, ge=1, le=25),
    ) -> list[RosterPlayerItem]:
        with _connect_db() as con:
            rows = con.execute(
                """
                WITH team_latest_season AS (
                    SELECT MAX(season) AS max_season
                    FROM team_game_logs
                    WHERE team_id = ?
                ),
                latest_player_team AS (
                    SELECT
                        player_id,
                        player_name,
                        team_id,
                        season,
                        ROW_NUMBER() OVER (
                            PARTITION BY player_id
                            ORDER BY game_date DESC, game_id DESC
                        ) AS rn
                    FROM player_game_logs
                ),
                active_on_team AS (
                    SELECT l.player_id, l.player_name, l.season
                    FROM latest_player_team l
                    CROSS JOIN team_latest_season tls
                    WHERE l.rn = 1
                      AND l.team_id = ?
                      AND (tls.max_season IS NULL OR l.season = tls.max_season)
                ),
                recent_logs AS (
                    SELECT
                        p.player_id,
                        a.player_name,
                        p.min,
                        COALESCE(p.usg_pct, 0.18) AS usg_pct,
                        ROW_NUMBER() OVER (
                            PARTITION BY p.player_id
                            ORDER BY p.game_date DESC, p.game_id DESC
                        ) AS g_rn
                    FROM player_game_logs p
                    JOIN active_on_team a
                      ON p.player_id = a.player_id
                     AND p.team_id = ?
                ),
                weighted AS (
                    SELECT
                        player_id,
                        player_name,
                        COUNT(*) AS games_played,
                        SUM(min * POWER(0.85, g_rn - 1)) / NULLIF(SUM(POWER(0.85, g_rn - 1)), 0) AS ewma_min,
                        SUM(usg_pct * POWER(0.85, g_rn - 1)) / NULLIF(SUM(POWER(0.85, g_rn - 1)), 0) AS ewma_usg
                    FROM recent_logs
                    WHERE g_rn <= 15
                    GROUP BY player_id, player_name
                )
                SELECT
                    w.player_id,
                    w.player_name,
                    COALESCE(pl.pos_group, 'UNK') AS pos_group,
                    COALESCE(w.ewma_min, 0.0) AS ewma_min,
                    COALESCE(w.ewma_usg, 0.18) AS ewma_usg,
                    w.games_played
                FROM weighted w
                LEFT JOIN players pl ON w.player_id = pl.player_id
                ORDER BY w.ewma_min DESC
                LIMIT ?
                """,
                [team_id, team_id, team_id, limit],
            ).fetchall()

        return [
            RosterPlayerItem(
                player_id=int(r[0]),
                player_name=str(r[1]),
                pos_group=str(r[2]),
                ewma_min=round(float(r[3]), 1),
                ewma_usg=round(float(r[4]), 4),
                games_played=int(r[5]),
            )
            for r in rows
        ]

    @app.post(
        "/api/v1/simulate",
        response_model=SimulationResult,
        dependencies=[limit_compute],
    )
    def simulate_scenario(request: ScenarioRequest) -> SimulationResult:
        sim = _get_simulator()
        try:
            return sim.simulate(request)
        except EntityResolutionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            logger.error("Model artifacts missing during simulate: %s", exc)
            raise HTTPException(status_code=503, detail="Los modelos predictivos no están disponibles en este momento.") from exc

    @app.post(
        "/api/v1/simulate-team",
        response_model=TeamSimulationResponse,
        dependencies=[limit_compute],
    )
    def simulate_team_boxscore(request: TeamSimulationRequest) -> TeamSimulationResponse:
        sim = _get_simulator()
        rotation_options = {}
        if request.rotation_players is not None or request.complete_rotation or request.overtime_periods:
            rotation_options = {
                "rotation_players": request.rotation_players,
                "complete_rotation": request.complete_rotation,
                "overtime_periods": request.overtime_periods,
            }
        try:
            payload = sim.simulate_team(
                team_id=request.team_id,
                opponent_team_id=request.opponent_team_id,
                out_player_ids=request.out_player_ids,
                opponent_out_player_ids=request.opponent_out_player_ids,
                is_back_to_back=request.is_back_to_back,
                is_home=request.is_home,
                limit=request.limit,
                include_shap=request.include_shap,
                **rotation_options,
            )
            return TeamSimulationResponse.model_validate(payload)
        except EntityResolutionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            logger.error("Model artifacts missing during simulate-team: %s", exc)
            raise HTTPException(status_code=503, detail="Los modelos predictivos no están disponibles en este momento.") from exc

    @app.get("/api/v1/injuries")
    def get_injuries(
        request: Request,
        refresh: bool = Query(default=False),
    ) -> dict[str, Any]:
        if refresh:
            auth_manager.require_user_or_cron(request)
            rate_limiter.check("refresh_feed", get_client_ip(request), max_requests=10, window_seconds=60)
        svc: InjuryService = state["injury_service"]
        data = svc.get_injuries(force_refresh=refresh)
        return {
            "updated_at": data["updated_at"],
            "by_team": data["by_team"],
            "total_out": data["total_out"],
            "total_dtd": data["total_dtd"],
            "fallback": data["fallback"],
            "stale": data.get("stale", False),
            "freshness": data.get("freshness", "fresh" if not data.get("fallback") else "unavailable"),
            "age_seconds": data.get("age_seconds"),
        }

    @app.post(
        "/api/v1/simulate-game",
        response_model=GameSimulationResponse,
        dependencies=[limit_compute],
    )
    def simulate_full_game(request: GameSimulationRequest) -> GameSimulationResponse:
        sim = _get_simulator()
        inj_svc: InjuryService = state["injury_service"]
        inj_data = inj_svc.get_injuries()
        by_name: dict[str, dict[str, str]] = inj_data.get("by_name") or {}

        def _auto_out_ids_for_team(tid: int) -> list[int]:
            roster = get_team_roster(team_id=tid, limit=request.limit)
            out_ids: list[int] = []
            for item in roster:
                rec = by_name.get(normalize_name(item.player_name))
                if rec and rec.get("status") == "OUT":
                    out_ids.append(item.player_id)
            return out_ids

        away_outs = (
            _auto_out_ids_for_team(request.away_team_id)
            if request.auto_apply_injuries and request.away_out_player_ids is None
            else (request.away_out_player_ids or [])
        )
        home_outs = (
            _auto_out_ids_for_team(request.home_team_id)
            if request.auto_apply_injuries and request.home_out_player_ids is None
            else (request.home_out_player_ids or [])
        )

        try:
            away_payload = sim.simulate_team(
                team_id=request.away_team_id,
                opponent_team_id=request.home_team_id,
                out_player_ids=away_outs,
                opponent_out_player_ids=home_outs,
                is_back_to_back=request.away_b2b,
                is_home=False,
                limit=request.limit,
            )
            home_payload = sim.simulate_team(
                team_id=request.home_team_id,
                opponent_team_id=request.away_team_id,
                out_player_ids=home_outs,
                opponent_out_player_ids=away_outs,
                is_back_to_back=request.home_b2b,
                is_home=True,
                limit=request.limit,
            )
        except EntityResolutionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            logger.error("Model artifacts missing during simulate-game: %s", exc)
            raise HTTPException(status_code=503, detail="Los modelos predictivos no están disponibles en este momento.") from exc

        # Resolve reference date and attach cached real market lines & Vegas game odds (0 API credits)
        try:
            ref_date = (
                date.fromisoformat(request.game_date.strip()[:10])
                if request.game_date and request.game_date.strip()
                else _now_nba_et().date()
            )
        except ValueError:
            ref_date = _now_nba_et().date()
        ref_date_iso = ref_date.isoformat()

        odds_svc: OddsService = state["odds_service"]
        cached_lines = odds_svc.get_lines_for_date(ref_date)
        lines_by_player: dict[str, list[dict[str, Any]]] = {}
        for ln in cached_lines:
            lines_by_player.setdefault(str(ln["player_name_norm"]), []).append(ln)

        has_any_outs = bool(away_outs or home_outs)
        top_roi_stats = {"pts", "ast", "ra", "pr", "reb"}
        unlocked_edges: list[GameEdgeOpportunity] = []
        top_game_edges: list[GameEdgeOpportunity] = []
        matched_any_line = False

        for payload in (away_payload, home_payload):
            team_abbr = str(payload["team_abbreviation"])
            opp_abbr = str(payload["opponent_abbreviation"])
            for row in payload["rows"]:
                p_name = str(row["player_name"])
                p_norm = normalize_name(p_name)
                rec = by_name.get(p_norm)
                if rec:
                    row["injury_status"] = rec["status"]
                    row["injury_note"] = rec["comment"]

                row["market_lines"] = {}
                if row["is_out"] or row["scenario"] is None or row["base"] is None:
                    continue

                p_lines = lines_by_player.get(p_norm)
                if not p_lines:
                    continue

                scen = row["scenario"]
                base = row["base"]
                pid = int(row["player_id"])
                pos_grp = str(row.get("pos_group") or "UNK")
                inj_st = row.get("injury_status")

                for ln in p_lines:
                    stat = str(ln["stat"])
                    if not hasattr(scen, stat) or not hasattr(base, stat):
                        continue
                    matched_any_line = True
                    line_val = float(ln["line"])
                    base_proj = round(float(getattr(base, stat)), 2)
                    scen_proj = round(float(getattr(scen, stat)), 2)
                    base_edge = round(base_proj - line_val, 2)
                    edge = round(scen_proj - line_val, 2)
                    edge_delta = round(edge - base_edge, 2)
                    side = "OVER" if edge >= 0 else "UNDER"
                    raw_odds = ln["over_odds"] if side == "OVER" else ln["under_odds"]
                    odds_dec, odds_src = resolve_odds_with_source(raw_odds)
                    odds_dec = round(odds_dec, 2)
                    pick_id = f"{ref_date_iso}_{pid}_{stat}"

                    stat_thr = max(0.8, 0.8 * DEFAULT_MIN_EDGE_BY_STAT.get(stat, 1.5))
                    is_unlocked = bool(
                        has_any_outs
                        and (
                            (side == "OVER" and edge >= stat_thr and edge_delta >= 0.7)
                            or (side == "UNDER" and edge <= -stat_thr and edge_delta <= -0.7)
                        )
                    )

                    ml_line = PlayerMarketLine(
                        pick_id=pick_id,
                        stat=stat,
                        bookmaker=str(ln["bookmaker"]),
                        line=line_val,
                        over_odds=ln["over_odds"],
                        under_odds=ln["under_odds"],
                        odds_decimal=odds_dec,
                        odds_source=odds_src,
                        side=side,
                        base_projected=base_proj,
                        projected=scen_proj,
                        base_edge=base_edge,
                        edge=edge,
                        edge_delta=edge_delta,
                        is_unlocked=is_unlocked,
                    )
                    row["market_lines"][stat] = ml_line

                    opp_item = GameEdgeOpportunity(
                        pick_id=pick_id,
                        player_id=pid,
                        player_name=p_name,
                        team_abbreviation=team_abbr,
                        opponent_abbreviation=opp_abbr,
                        pos_group=pos_grp,
                        injury_status=inj_st,
                        stat=stat,
                        bookmaker=str(ln["bookmaker"]),
                        line=line_val,
                        side=side,
                        odds_decimal=odds_dec,
                        odds_source=odds_src,
                        base_projected=base_proj,
                        projected=scen_proj,
                        base_edge=base_edge,
                        edge=edge,
                        edge_delta=edge_delta,
                        is_unlocked=is_unlocked,
                    )
                    if is_unlocked:
                        unlocked_edges.append(opp_item)
                    if abs(edge) >= max(0.7, 0.65 * DEFAULT_MIN_EDGE_BY_STAT.get(stat, 1.5)):
                        top_game_edges.append(opp_item)

        unlocked_edges.sort(
            key=lambda x: (
                abs(x.edge_delta) / max(0.5, DEFAULT_MIN_EDGE_BY_STAT.get(x.stat, 1.5)),
                abs(x.edge),
            ),
            reverse=True,
        )
        top_game_edges.sort(
            key=lambda x: (
                1 if x.is_unlocked else 0,
                1 if x.stat in top_roi_stats else 0,
                abs(x.edge) / max(0.5, DEFAULT_MIN_EDGE_BY_STAT.get(x.stat, 1.5)),
            ),
            reverse=True,
        )

        away_resp = TeamSimulationResponse.model_validate(away_payload)
        home_resp = TeamSimulationResponse.model_validate(home_payload)

        # Cached Vegas Spread & Total (free ESPN feed already stored in game_odds)
        game_odds_map = odds_svc.get_game_odds_for_date(ref_date)
        ev_odds = game_odds_map.get(f"{away_resp.team_abbreviation}@{home_resp.team_abbreviation}")
        game_odds_summary: GameOddsSummary | None = None
        if ev_odds:
            sp_home = ev_odds.get("spread_home")
            sp_away = ev_odds.get("spread_away")
            tot_pts = ev_odds.get("total_points")
            imp_home: float | None = None
            imp_away: float | None = None
            if tot_pts is not None and sp_home is not None:
                imp_home = round((float(tot_pts) - float(sp_home)) / 2.0, 1)
                imp_away = round((float(tot_pts) + float(sp_home)) / 2.0, 1)
            blowout = bool(sp_home is not None and abs(float(sp_home)) >= 11.5)
            if blowout:
                script_label = "Riesgo de paliza · cuidado OVERS titulares"
                script_tone = "blowout"
            elif (
                tot_pts is not None
                and float(tot_pts) >= 230.0
                and sp_home is not None
                and abs(float(sp_home)) <= 5.5
            ):
                script_label = "Tiroteo parejo · ideal OVERS / SGP"
                script_tone = "over"
            elif tot_pts is not None and float(tot_pts) <= 215.0:
                script_label = "Ritmo bajo / defensivo · ideal UNDERS"
                script_tone = "under"
            else:
                script_label = "Entorno equilibrado"
                script_tone = "neutral"

            game_odds_summary = GameOddsSummary(
                bookmaker=ev_odds.get("bookmaker"),
                spread_away=sp_away,
                spread_home=sp_home,
                total_points=tot_pts,
                implied_away_pts=imp_away,
                implied_home_pts=imp_home,
                blowout_risk=blowout,
                game_script_label=script_label,
                game_script_tone=script_tone,
            )

        # home_resp.opponent_defense describes AWAY team; away_resp.opponent_defense describes HOME team
        away_profile = home_resp.opponent_defense
        home_profile = away_resp.opponent_defense
        away_pace = away_profile.pace_10 if away_profile else 99.0
        home_pace = home_profile.pace_10 if home_profile else 99.0
        expected_pace = round((away_pace + home_pace) / 2.0, 1)
        pace_label = (
            "Ritmo rápido"
            if expected_pace >= 101.0
            else ("Ritmo lento" if expected_pace <= 97.5 else "Ritmo normal")
        )

        pace_summary = GamePaceSummary(
            expected_pace=expected_pace,
            pace_label=pace_label,
            away_pace_10=round(away_pace, 1),
            away_pace_rank=away_profile.pace_rank if away_profile else None,
            away_def_rating_10=away_profile.def_rating_10 if away_profile else 113.0,
            away_def_rank=away_profile.def_rating_rank if away_profile else None,
            home_pace_10=round(home_pace, 1),
            home_pace_rank=home_profile.pace_rank if home_profile else None,
            home_def_rating_10=home_profile.def_rating_10 if home_profile else 113.0,
            home_def_rank=home_profile.def_rating_rank if home_profile else None,
        )

        return GameSimulationResponse(
            away=away_resp,
            home=home_resp,
            pace_summary=pace_summary,
            game_date=ref_date_iso,
            has_market_lines=matched_any_line,
            game_odds=game_odds_summary,
            unlocked_edges=unlocked_edges[:6],
            top_game_edges=top_game_edges[:8],
            away_out_player_ids=away_outs,
            home_out_player_ids=home_outs,
            injuries_updated_at=inj_data.get("updated_at"),
            injuries_fallback=bool(inj_data.get("fallback", False)),
        )

    @app.get("/api/v1/games/actual-boxscore", response_model=ActualGameBoxscoreResponse)
    def get_actual_game_boxscore(
        request: Request,
        game_id: str | None = Query(default=None),
        game_date: str | None = Query(default=None),
        away_team_id: int | None = Query(default=None),
        home_team_id: int | None = Query(default=None),
    ) -> ActualGameBoxscoreResponse:
        """Return actual NBA boxscore; include private tracked_picks audit only for authenticated users."""
        principal = auth_manager.resolve_optional_principal(request)
        include_private_picks = bool(principal is not None and principal.role in {"user", "dev"})
        with _connect_db() as con:
            game_row = None
            gid_clean = (game_id or "").strip()
            if gid_clean:
                rows = con.execute(
                    """
                    SELECT game_id, CAST(game_date AS VARCHAR), away_team_id, home_team_id, away_pts, home_pts
                    FROM games
                    WHERE game_id = ?
                    LIMIT 1
                    """,
                    [gid_clean],
                ).fetchall()
                if rows:
                    game_row = rows[0]

            if game_row is None and game_date and away_team_id is not None and home_team_id is not None:
                try:
                    ref_d = date.fromisoformat(game_date.strip()[:10])
                    rows = con.execute(
                        """
                        SELECT game_id, CAST(game_date AS VARCHAR), away_team_id, home_team_id, away_pts, home_pts
                        FROM games
                        WHERE game_date = ? AND away_team_id = ? AND home_team_id = ?
                        LIMIT 1
                        """,
                        [ref_d, away_team_id, home_team_id],
                    ).fetchall()
                    if rows:
                        game_row = rows[0]
                except ValueError:
                    pass

            if game_row is None and gid_clean:
                fallback_rows = con.execute(
                    """
                    SELECT
                        game_id,
                        CAST(MAX(game_date) AS VARCHAR) AS gdate,
                        MAX(CASE WHEN NOT is_home THEN team_id END) AS away_tid,
                        MAX(CASE WHEN is_home THEN team_id END) AS home_tid,
                        SUM(CASE WHEN NOT is_home THEN COALESCE(pts, 0.0) ELSE 0.0 END) AS away_pts,
                        SUM(CASE WHEN is_home THEN COALESCE(pts, 0.0) ELSE 0.0 END) AS home_pts
                    FROM player_game_logs
                    WHERE game_id = ?
                    GROUP BY game_id
                    LIMIT 1
                    """,
                    [gid_clean],
                ).fetchall()
                if fallback_rows and fallback_rows[0][2] is not None and fallback_rows[0][3] is not None:
                    game_row = fallback_rows[0]

            if game_row is None and game_date and away_team_id is not None and home_team_id is not None:
                try:
                    ref_d = date.fromisoformat(game_date.strip()[:10])
                    fallback_rows = con.execute(
                        """
                        SELECT
                            game_id,
                            CAST(MAX(game_date) AS VARCHAR) AS gdate,
                            ? AS away_tid,
                            ? AS home_tid,
                            SUM(CASE WHEN team_id = ? THEN COALESCE(pts, 0.0) ELSE 0.0 END) AS away_pts,
                            SUM(CASE WHEN team_id = ? THEN COALESCE(pts, 0.0) ELSE 0.0 END) AS home_pts
                        FROM player_game_logs
                        WHERE game_date = ?
                          AND team_id IN (?, ?)
                        GROUP BY game_id
                        LIMIT 1
                        """,
                        [
                            away_team_id,
                            home_team_id,
                            away_team_id,
                            home_team_id,
                            ref_d,
                            away_team_id,
                            home_team_id,
                        ],
                    ).fetchall()
                    if fallback_rows:
                        game_row = fallback_rows[0]
                except ValueError:
                    pass

            if game_row is None:
                return ActualGameBoxscoreResponse(is_final=False)

            db_gid = str(game_row[0])
            db_date_iso = str(game_row[1])[:10]
            db_away_id = int(game_row[2])
            db_home_id = int(game_row[3])
            db_away_pts = int(round(float(game_row[4]))) if game_row[4] is not None else None
            db_home_pts = int(round(float(game_row[5]))) if game_row[5] is not None else None

            log_rows = con.execute(
                """
                SELECT
                    l.player_id,
                    l.player_name,
                    l.team_id,
                    l.team_abbreviation,
                    COALESCE(p.pos_group, 'UNK') AS pos_group,
                    COALESCE(l.min, 0.0) AS min,
                    COALESCE(l.pts, 0.0) AS pts,
                    COALESCE(l.reb, 0.0) AS reb,
                    COALESCE(l.ast, 0.0) AS ast,
                    COALESCE(l.stl, 0.0) AS stl,
                    COALESCE(l.blk, 0.0) AS blk,
                    COALESCE(l.tov, 0.0) AS tov,
                    COALESCE(l.pf, 0.0) AS pf,
                    COALESCE(l.fgm, 0.0) AS fgm,
                    COALESCE(l.fga, 0.0) AS fga,
                    COALESCE(l.fg3m, 0.0) AS fg3m,
                    COALESCE(l.fg3a, 0.0) AS fg3a,
                    COALESCE(l.ftm, 0.0) AS ftm,
                    COALESCE(l.fta, 0.0) AS fta,
                    COALESCE(l.plus_minus, 0.0) AS plus_minus
                FROM player_game_logs l
                LEFT JOIN players p ON l.player_id = p.player_id
                WHERE l.game_id = ?
                  AND COALESCE(l.min, 0.0) > 0
                ORDER BY l.min DESC, l.pts DESC
                """,
                [db_gid],
            ).fetchall()

            if not log_rows:
                return ActualGameBoxscoreResponse(is_final=False)

            team_abbrs = dict(
                con.execute(
                    "SELECT team_id, abbreviation FROM teams WHERE team_id IN (?, ?)",
                    [db_away_id, db_home_id],
                ).fetchall()
            )
            away_abbr = str(team_abbrs.get(db_away_id, "AWY"))
            home_abbr = str(team_abbrs.get(db_home_id, "HME"))

            if db_away_pts is None:
                db_away_pts = int(round(sum(float(r[6]) for r in log_rows if int(r[2]) == db_away_id)))
            if db_home_pts is None:
                db_home_pts = int(round(sum(float(r[6]) for r in log_rows if int(r[2]) == db_home_id)))

            margin = db_home_pts - db_away_pts
            was_blowout = abs(margin) >= 15

            # Fetch tracked picks belonging to this game ONLY for authenticated users
            if include_private_picks:
                pick_rows = con.execute(
                    """
                    SELECT
                        pick_id, player_id, player_name, team_abbreviation, opponent_abbreviation,
                        stat, side, line, odds_decimal, projected_value, edge,
                        status, actual_value, profit_units
                    FROM tracked_picks
                    WHERE game_id = ?
                       OR (
                           CAST(game_date AS VARCHAR) = ?
                           AND team_abbreviation IN (?, ?)
                           AND opponent_abbreviation IN (?, ?)
                       )
                    ORDER BY ABS(edge) DESC
                    """,
                    [db_gid, db_date_iso, away_abbr, home_abbr, away_abbr, home_abbr],
                ).fetchall()
            else:
                pick_rows = []

        # Index player actual logs by player_id
        log_by_pid: dict[int, dict[str, float]] = {}
        away_rows: list[ActualBoxscorePlayerRow] = []
        home_rows: list[ActualBoxscorePlayerRow] = []
        row_by_pid: dict[int, ActualBoxscorePlayerRow] = {}

        for r in log_rows:
            pid = int(r[0])
            tid = int(r[2])
            m_min, pts, reb, ast, stl, blk, tov, pf = [float(x) for x in r[5:13]]
            fgm, fga, fg3m, fg3a, ftm, fta, pm = [float(x) for x in r[13:20]]
            pra = pts + reb + ast
            pr = pts + reb
            pa = pts + ast
            ra = reb + ast
            log_by_pid[pid] = {
                "min": m_min,
                "pts": pts,
                "reb": reb,
                "ast": ast,
                "pra": pra,
                "pr": pr,
                "pa": pa,
                "ra": ra,
                "stl": stl,
                "blk": blk,
                "tov": tov,
                "pf": pf,
                "fg3m": fg3m,
            }
            item = ActualBoxscorePlayerRow(
                player_id=pid,
                player_name=str(r[1]),
                pos_group=str(r[4]),
                min=round(m_min, 1),
                pts=round(pts, 1),
                reb=round(reb, 1),
                ast=round(ast, 1),
                pra=round(pra, 1),
                pr=round(pr, 1),
                pa=round(pa, 1),
                ra=round(ra, 1),
                stl=round(stl, 1),
                blk=round(blk, 1),
                tov=round(tov, 1),
                pf=round(pf, 1),
                fgm=round(fgm, 1),
                fga=round(fga, 1),
                fg3m=round(fg3m, 1),
                fg3a=round(fg3a, 1),
                ftm=round(ftm, 1),
                fta=round(fta, 1),
                plus_minus=round(pm, 1),
                foul_trouble=pf >= 5.0,
            )
            row_by_pid[pid] = item
            if tid == db_away_id:
                away_rows.append(item)
            elif tid == db_home_id:
                home_rows.append(item)

        audited_picks: list[ActualGamePickAudit] = []
        seen_pick_ids: set[str] = set()
        for pr_row in pick_rows:
            pick_id = str(pr_row[0])
            if pick_id in seen_pick_ids:
                continue
            seen_pick_ids.add(pick_id)

            pid = int(pr_row[1])
            stat = str(pr_row[5])
            side = str(pr_row[6]).upper()
            line_val = float(pr_row[7])
            odds_dec = float(pr_row[8])
            proj_val = float(pr_row[9])
            edge_val = float(pr_row[10])
            stored_status = str(pr_row[11])
            stored_actual = float(pr_row[12]) if pr_row[12] is not None else None
            stored_profit = float(pr_row[13]) if pr_row[13] is not None else None

            plog = log_by_pid.get(pid)
            if stored_actual is not None:
                actual_val: float | None = round(stored_actual, 1)
            elif plog is not None and stat in plog:
                actual_val = round(plog[stat], 1)
            else:
                actual_val = None

            status = stored_status
            profit = stored_profit
            if status == "PENDING" and actual_val is not None:
                if abs(actual_val - line_val) < 1e-6:
                    status = "PUSH"
                    profit = 0.0
                elif (side == "OVER" and actual_val > line_val) or (
                    side == "UNDER" and actual_val < line_val
                ):
                    status = "WIN"
                    profit = round(odds_dec - 1.0, 2)
                else:
                    status = "LOSS"
                    profit = -1.0
            elif status == "PENDING" and plog is None:
                status = "VOID"
                profit = 0.0

            proj_err = round(actual_val - proj_val, 1) if actual_val is not None else None

            # Concise post-mortem diagnostic for LOSS / VOID picks
            diag: str | None = None
            if status == "VOID":
                diag = "DNP (no jugó)"
            elif status == "LOSS" and plog is not None:
                if plog["pf"] >= 5.0 and side == "OVER":
                    diag = f"Foul trouble ({int(plog['pf'])} faltas)"
                elif was_blowout and plog["min"] < 26.0 and side == "OVER":
                    diag = f"Paliza (solo {int(round(plog['min']))}m)"
                elif actual_val is not None and abs(actual_val - line_val) <= 1.0:
                    diag = f"Por {abs(actual_val - line_val):.1f} de la línea"

            audit_item = ActualGamePickAudit(
                pick_id=pick_id,
                player_id=pid,
                player_name=str(pr_row[2]),
                team_abbreviation=str(pr_row[3]),
                opponent_abbreviation=str(pr_row[4]),
                stat=stat,
                side=side,
                line=line_val,
                odds_decimal=round(odds_dec, 2),
                projected_value=round(proj_val, 1),
                edge=round(edge_val, 1),
                actual_value=actual_val,
                proj_error=proj_err,
                status=status,
                profit_units=round(profit, 2) if profit is not None else None,
                diagnostic_note=diag,
            )
            audited_picks.append(audit_item)
            if pid in row_by_pid:
                row_by_pid[pid].picks.append(audit_item)

        wins = sum(1 for p in audited_picks if p.status == "WIN")
        losses = sum(1 for p in audited_picks if p.status == "LOSS")
        pushes = sum(1 for p in audited_picks if p.status == "PUSH")
        voids = sum(1 for p in audited_picks if p.status == "VOID")
        pending = sum(1 for p in audited_picks if p.status == "PENDING")
        decided = wins + losses
        net_u = round(sum(float(p.profit_units or 0.0) for p in audited_picks), 2)
        wr = round((wins / decided) * 100.0, 1) if decided > 0 else None

        return ActualGameBoxscoreResponse(
            is_final=True,
            game_id=db_gid,
            game_date=db_date_iso,
            away_team_id=db_away_id,
            away_abbreviation=away_abbr,
            away_pts=db_away_pts,
            home_team_id=db_home_id,
            home_abbreviation=home_abbr,
            home_pts=db_home_pts,
            margin=margin,
            was_blowout=was_blowout,
            away_rows=away_rows,
            home_rows=home_rows,
            audit_summary=ActualGameAuditSummary(
                total=len(audited_picks),
                wins=wins,
                losses=losses,
                pushes=pushes,
                voids=voids,
                pending=pending,
                win_rate_pct=wr,
                net_units=net_u,
            ),
            picks=audited_picks,
        )

    @app.get("/api/v1/players/{player_id}/profile", response_model=PlayerProfileResponse)
    def get_player_profile(
        player_id: int,
        limit: int = Query(default=15, ge=5, le=30),
    ) -> PlayerProfileResponse:
        with _connect_db() as con:
            meta = con.execute(
                """
                SELECT
                    l.player_id,
                    l.player_name,
                    l.team_id,
                    l.team_abbreviation,
                    COALESCE(p.pos_group, 'UNK') AS pos_group
                FROM player_game_logs l
                LEFT JOIN players p ON l.player_id = p.player_id
                WHERE l.player_id = ?
                ORDER BY l.game_date DESC, l.game_id DESC
                LIMIT 1
                """,
                [player_id],
            ).fetchall()
            if not meta:
                raise HTTPException(status_code=404, detail=f"Jugador {player_id} no encontrado.")

            total_games = int(
                con.execute(
                    "SELECT COUNT(*) FROM player_game_logs WHERE player_id = ?",
                    [player_id],
                ).fetchall()[0][0]
            )

            log_rows = con.execute(
                """
                SELECT
                    l.game_id,
                    CAST(l.game_date AS VARCHAR) AS game_date,
                    COALESCE(opp.abbreviation, 'OPP') AS opp_abbr,
                    COALESCE(l.is_home, false) AS is_home,
                    l.wl,
                    COALESCE(l.min, 0.0),
                    COALESCE(l.pts, 0.0),
                    COALESCE(l.reb, 0.0),
                    COALESCE(l.ast, 0.0),
                    COALESCE(l.stl, 0.0),
                    COALESCE(l.blk, 0.0),
                    COALESCE(l.tov, 0.0),
                    COALESCE(l.pf, 0.0),
                    COALESCE(l.fga, 0.0),
                    COALESCE(l.fg3a, 0.0),
                    COALESCE(l.ftm, 0.0),
                    COALESCE(l.fta, 0.0),
                    COALESCE(l.plus_minus, 0.0),
                    l.usg_pct,
                    l.ts_pct
                FROM player_game_logs l
                LEFT JOIN teams opp ON l.opp_team_id = opp.team_id
                WHERE l.player_id = ?
                ORDER BY l.game_date DESC, l.game_id DESC
                LIMIT ?
                """,
                [player_id, max(limit, 25)],
            ).fetchall()

        all_logs = [
            PlayerGameLogItem(
                game_id=str(r[0]),
                game_date=str(r[1])[:10],
                opponent_abbreviation=str(r[2]),
                is_home=bool(r[3]),
                wl=str(r[4]) if r[4] is not None else None,
                min=round(float(r[5]), 1),
                pts=round(float(r[6]), 1),
                reb=round(float(r[7]), 1),
                ast=round(float(r[8]), 1),
                pra=round(float(r[6]) + float(r[7]) + float(r[8]), 1),
                stl=round(float(r[9]), 1),
                blk=round(float(r[10]), 1),
                tov=round(float(r[11]), 1),
                pf=round(float(r[12]), 1),
                fga=round(float(r[13]), 1),
                fg3a=round(float(r[14]), 1),
                ftm=round(float(r[15]), 1),
                fta=round(float(r[16]), 1),
                plus_minus=round(float(r[17]), 1),
                usg_pct=round(float(r[18]), 3) if r[18] is not None else None,
                ts_pct=round(float(r[19]), 3) if r[19] is not None else None,
            )
            for r in log_rows
        ]

        def _make_split(label: str, subset: list[PlayerGameLogItem]) -> PlayerSplitsSummary | None:
            if not subset:
                return None
            n = len(subset)
            return PlayerSplitsSummary(
                label=label,
                games=n,
                min=round(sum(g.min for g in subset) / n, 1),
                pts=round(sum(g.pts for g in subset) / n, 1),
                reb=round(sum(g.reb for g in subset) / n, 1),
                ast=round(sum(g.ast for g in subset) / n, 1),
                pra=round(sum(g.pra for g in subset) / n, 1),
                stl=round(sum(g.stl for g in subset) / n, 1),
                blk=round(sum(g.blk for g in subset) / n, 1),
                tov=round(sum(g.tov for g in subset) / n, 1),
                fga=round(sum(g.fga for g in subset) / n, 1),
                ftm=round(sum(g.ftm for g in subset) / n, 1),
            )

        splits_candidates = [
            _make_split("Últ. 5", all_logs[:5]),
            _make_split("Últ. 10", all_logs[:10]),
            _make_split("Últ. 20", all_logs[:20]),
            _make_split("Local", [g for g in all_logs[:20] if g.is_home]),
            _make_split("Visitante", [g for g in all_logs[:20] if not g.is_home]),
        ]
        splits = [s for s in splits_candidates if s is not None]

        m = meta[0]
        return PlayerProfileResponse(
            player_id=int(m[0]),
            full_name=str(m[1]),
            team_id=int(m[2]),
            team_abbreviation=str(m[3]),
            pos_group=str(m[4]),
            total_games=total_games,
            splits=splits,
            recent_games=all_logs[:limit],
        )

    @app.post(
        "/api/v1/explain",
        response_model=ExplainResponse,
        dependencies=[require_user_auth, limit_ai_vertex],
    )
    def explain_scenario_direct(request: ExplainRequest) -> ExplainResponse:
        """Fast direct AI explanation for a structured ExplainRequest / ScenarioRequest."""
        sim = _get_simulator()
        projection_source = "individual"
        try:
            sim_result = sim.simulate(request)
            if request.use_team_context:
                try:
                    with sim._connect() as con:
                        opp_tid, _ = sim.resolve_team(con, request.opponent_team)
                        own_out_ids: list[int] = []
                        for name in sim_result.out_players_resolved:
                            try:
                                rp = sim.resolve_player(con, name, team_id_hint=sim_result.team_id)
                                if rp.player_id != sim_result.player_id:
                                    own_out_ids.append(rp.player_id)
                            except EntityResolutionError:
                                continue
                        opp_out_ids: list[int] = []
                        if opp_tid is not None:
                            for name in sim_result.opp_out_players_resolved:
                                try:
                                    rp = sim.resolve_player(con, name, team_id_hint=opp_tid)
                                    opp_out_ids.append(rp.player_id)
                                except EntityResolutionError:
                                    continue

                    team_sim = sim.simulate_team(
                        team_id=sim_result.team_id,
                        opponent_team_id=opp_tid,
                        out_player_ids=own_out_ids,
                        opponent_out_player_ids=opp_out_ids,
                        is_back_to_back=request.is_back_to_back,
                        is_home=request.is_home,
                        limit=15,
                    )
                    matched_row = next(
                        (
                            r
                            for r in team_sim.get("rows", [])
                            if int(r["player_id"]) == sim_result.player_id
                            and not r.get("is_out")
                            and r.get("scenario") is not None
                            and r.get("base") is not None
                            and r.get("deltas") is not None
                        ),
                        None,
                    )
                    if matched_row is not None:
                        sim_result = sim_result.model_copy(
                            update={
                                "base_projection": matched_row["base"],
                                "scenario_projection": matched_row["scenario"],
                                "deltas": matched_row["deltas"],
                            }
                        )
                        projection_source = "team_budget"
                except Exception as exc:  # noqa: BLE001
                    logger.warning("Team-context alignment skipped in /explain: %s", exc)

            extra_context = {
                "game_date": request.game_date,
                "selected_stat": request.selected_stat,
                "selected_line": request.selected_line,
                "selected_side": request.selected_side,
                "projection_source": projection_source,
            }
            nodes = _get_agent_nodes()
            try:
                analysis, passed = nodes.explain_simulation_direct(
                    sim_result,
                    extra_context=extra_context,
                )
            except TypeError:
                analysis, passed = nodes.explain_simulation_direct(sim_result)
        except EntityResolutionError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            logger.error("Model artifacts missing during explain: %s", exc)
            raise HTTPException(status_code=503, detail="Los modelos predictivos no están disponibles en este momento.") from exc
        except Exception as exc:
            logger.exception("Error explicando escenario")
            raise HTTPException(status_code=500, detail="Error interno al generar la explicación IA.") from exc

        return ExplainResponse(
            ml_result=sim_result,
            analysis=analysis,
            verification_passed=passed,
            projection_source=projection_source,
        )

    @app.post(
        "/api/v1/ask",
        response_model=AskResponse,
        dependencies=[require_user_auth, limit_ai_vertex],
    )
    def ask_agent(request: AskRequest) -> AskResponse:
        try:
            graph = _get_graph()
            out = run_agent_query(query=request.query, settings=cfg, graph=graph)
        except FileNotFoundError as exc:
            logger.error("Model artifacts missing during ask: %s", exc)
            raise HTTPException(status_code=503, detail="Los modelos predictivos no están disponibles en este momento.") from exc
        except Exception as exc:
            logger.exception("Error ejecutando agente")
            raise HTTPException(status_code=500, detail="Error interno al procesar la consulta IA.") from exc

        return AskResponse(
            query=request.query,
            parsed_scenario=out.get("parsed_scenario"),
            ml_result=out.get("ml_result"),
            analysis=out.get("draft_analysis"),
            verification_passed=bool(out.get("verification_passed", False)),
            clarification_message=out.get("clarification_message"),
            final_response=str(out.get("final_response", "")),
        )

    def _get_shadow_simulator(model_id: str) -> tuple[WhatIfSimulator, Any]:
        from nba_stats.ml.registry import load_registry, verify_artifact_directory

        registry = load_registry()
        entry = registry.get_model(model_id)
        cand_dir = cfg.artifacts_dir / "candidates" / model_id
        check = verify_artifact_directory(cand_dir, entry) if cand_dir.exists() else {"ok": False}
        if not check["ok"] and cfg.hf_dataset_repo:
            from huggingface_hub import hf_hub_download

            cand_dir.mkdir(parents=True, exist_ok=True)
            prefix = f"artifacts/candidates/{model_id}/"
            for fname in sorted(entry.artifact_sha256):
                cached = Path(
                    hf_hub_download(
                        cfg.hf_dataset_repo,
                        f"{prefix}{fname}",
                        repo_type="dataset",
                        revision=entry.artifact_remote_commit,
                        token=cfg.hf_token or None,
                    )
                )
                import shutil

                shutil.copy2(cached, cand_dir / fname)
            check = verify_artifact_directory(cand_dir, entry)
        if not check["ok"]:
            raise FileNotFoundError(f"Shadow candidate {model_id} artifacts missing or failed SHA-256 verification.")

        cand_settings = Settings(
            project_root=cfg.project_root,
            nba_stats_data_dir=cfg.nba_stats_data_dir,
            nba_stats_artifacts_dir=cand_dir.parent,
        )
        # Point models_dir directly to cand_dir via isolated WhatIfSimulator
        sim = WhatIfSimulator(settings=cand_settings, models_dir=cand_dir)
        return sim, entry

    def _run_shadow_capture_for_date(
        *,
        game_date_str: str,
        injury_context: dict[str, Any] | None = None,
        model_id: str | None = None,
        force: bool = False,
    ) -> dict[str, Any]:
        import duckdb

        from nba_stats.ml.registry import load_registry
        from nba_stats.ml.shadow import capture_slate_shadow_predictions

        registry = load_registry()
        target_id = model_id or (registry.shadow_model_ids[0] if registry.shadow_model_ids else None)
        if not target_id:
            return {"captured_runs": 0, "skipped": True, "reason": "no_shadow_model_configured"}

        cand_sim, cand_entry = _get_shadow_simulator(target_id)
        slate_svc: SlateService = state["slate_service"]
        slate = slate_svc.get_today_slate(game_date=game_date_str[:10])
        games = list(slate.get("games") or [])
        inj_ctx = (
            injury_context
            if injury_context is not None
            else state["injury_service"].get_injuries(force_refresh=False)
        )

        with duckdb.connect(str(cfg.duckdb_path)) as con:
            summary = capture_slate_shadow_predictions(
                con,
                active_simulator=_get_simulator(),
                candidate_simulator=cand_sim,
                candidate_entry=cand_entry,
                active_model_id=registry.active_model_id,
                games=games,
                game_date_str=game_date_str[:10],
                slate_meta=slate,
                injury_context=inj_ctx,
                experimental_variant=None,
                storage_repo=cfg.hf_dataset_repo or None,
                force=force,
            )
            if summary.get("captured_runs", 0) > 0:
                try:
                    with STORAGE_WRITE_LOCK:
                        con.execute("CHECKPOINT")
                except duckdb.Error as exc:
                    logger.debug("Post-shadow capture checkpoint skipped: %s", exc)
            return summary

    @app.get(
        "/api/v1/models/registry",
        dependencies=[require_user_auth],
    )
    def get_model_registry() -> dict[str, Any]:
        """Return registered model metadata, active vs shadow IDs, stat selection and rotation policy."""
        from nba_stats.ml.registry import load_registry

        registry = load_registry()
        return registry.model_dump()

    @app.post(
        "/api/v1/models/shadow/capture",
        dependencies=[require_operator_auth, limit_sync_admin],
    )
    def capture_shadow_predictions(
        game_date: str | None = Query(default=None, description="Fecha YYYY-MM-DD opcional."),
        model_id: str | None = Query(default=None, description="ID del candidato sombra opcional."),
        force: bool = Query(
            default=False,
            description="Recapturar incluso si ya existe captura vigente para el reporte de lesiones actual.",
        ),
    ) -> dict[str, Any]:
        """Capture pregame shadow predictions alongside active model (0 paid API calls)."""
        _assert_storage_writable()
        ref_date = (game_date or nba_today().isoformat())[:10]
        with in_flight.acquire(
            "shadow_capture",
            "Ya hay una captura sombra en curso. Esperá a que finalice.",
        ):
            try:
                summary = _run_shadow_capture_for_date(
                    game_date_str=ref_date,
                    model_id=model_id,
                    force=force,
                )
            except FileNotFoundError as exc:
                _record_shadow_capture_event(
                    trigger="manual_capture",
                    game_date_str=ref_date,
                    status="error",
                    error=exc,
                )
                raise HTTPException(status_code=503, detail=str(exc)) from exc
            except Exception as exc:
                logger.exception("Manual shadow capture failed for %s", ref_date)
                _record_shadow_capture_event(
                    trigger="manual_capture",
                    game_date_str=ref_date,
                    status="error",
                    error=exc,
                )
                raise
            _record_shadow_capture_event(
                trigger="manual_capture",
                game_date_str=ref_date,
                status="skipped" if summary.get("skipped") else "ok",
                summary=summary,
            )
            op_gen = None
            if summary.get("captured_runs", 0) > 0:
                op_gen = hf_sync.mark_dirty("shadow_capture", critical=False)
            persistence = _confirm_durable_sync(
                commit_message=f"Shadow capture ({ref_date})",
                target_generation=op_gen,
                critical=False,
            )
            return {**summary, "persistence": persistence}

    @app.get(
        "/api/v1/models/shadow/compare",
        dependencies=[require_user_auth],
    )
    def get_shadow_comparisons(
        game_date: str | None = None,
        model_id: str | None = None,
        stat: str | None = None,
        prospective_only: bool = False,
        only_with_line: bool = False,
        disagreements_only: bool = False,
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        """Read-only experimental shadow predictions vs active model (never mixed with official picks)."""
        from nba_stats.ml.shadow import read_shadow_comparisons

        if not cfg.duckdb_path.exists():
            return {
                "experimental": True,
                "not_included_in_official_picks": True,
                "available_dates": [],
                "count": 0,
                "rows": [],
            }
        with _connect_db() as con:
            return read_shadow_comparisons(
                con,
                game_date=game_date,
                model_id=model_id,
                stat=stat,
                prospective_only=prospective_only,
                only_with_line=only_with_line,
                disagreements_only=disagreements_only,
                limit=limit,
            )

    @app.get(
        "/api/v1/models/shadow/grade",
        dependencies=[require_operator_auth],
    )
    def get_shadow_grade(
        model_id: str | None = None,
        active_model_id: str | None = None,
        rotation_policy: str | None = None,
        cohort: Literal["market_lines", "rotation", "all"] = Query(default="all"),
        window_start_date: str | None = None,
        window_end_date: str | None = None,
        min_practical_improvement_pct: float = Query(default=2.0, ge=0.0, le=50.0),
    ) -> dict[str, Any]:
        """Read-only prospective grading & statistical evaluation summary for shadow candidate."""
        from nba_stats.ml.registry import load_registry
        from nba_stats.ml.shadow import BOOTSTRAP_REPLICAS, grade_prospective_shadow

        registry = load_registry()
        target_id = model_id or (registry.shadow_model_ids[0] if registry.shadow_model_ids else registry.active_model_id)
        if not cfg.duckdb_path.exists():
            return {
                "model_id": target_id,
                "counts": {"captured_player_games": 0},
                "capture_observability": _get_shadow_capture_telemetry(),
            }
        with _connect_db() as con:
            payload = grade_prospective_shadow(
                con,
                target_id,
                active_model_id=active_model_id,
                rotation_policy=rotation_policy,
                cohort=cohort,
                window_start_date=window_start_date,
                window_end_date=window_end_date,
                bootstrap_replicas=BOOTSTRAP_REPLICAS,
                min_practical_improvement_pct=min_practical_improvement_pct,
            )
            payload["capture_observability"] = _get_shadow_capture_telemetry()
            return payload

    @app.post(
        "/api/v1/chat",
        response_model=ChatResponse,
        dependencies=[require_user_auth, Depends(require_parlay_contract), limit_ai_vertex],
    )
    def chat_copilot(request: ChatRequest) -> ChatResponse:
        """Interactive multi-turn NBA Copilot with live access to ML simulator, props, parlays, injuries & WR."""
        try:
            res = run_copilot_chat(
                messages=[m.model_dump() for m in request.messages],
                simulator=_get_simulator(),
                odds_service=state["odds_service"],
                parlay_service=state["parlay_service"],
                slate_service=state["slate_service"],
                injury_service=state["injury_service"],
                settings=cfg,
                active_date=request.active_date,
            )
            return ChatResponse(
                reply=str(res.get("reply") or ""),
                tools_used=list(res.get("tools_used") or []),
                cards=list(res.get("cards") or []),
                verification_passed=res.get("verification_passed"),
                fallback_used=bool(res.get("fallback_used", False)),
            )
        except Exception as exc:
            logger.exception("Error en el chat IA")
            raise HTTPException(status_code=500, detail="Error interno en el chat IA.") from exc

    return app


app = create_app(enable_scheduler=True)
