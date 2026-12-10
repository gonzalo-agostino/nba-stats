"""Deterministic real-time What-If ML simulator backed by DuckDB and LightGBM."""

from __future__ import annotations

import hashlib
import json
import logging
import math
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import duckdb
import joblib
import lightgbm as lgb
import numpy as np
import pandas as pd

from nba_stats.api.paper_trading import nba_today
from nba_stats.config import FeaturesConfig, Settings, load_features_config
from nba_stats.data.historical_context import (
    HistoryBoundary,
    confirmed_out_by_team,
    warehouse_history,
)
from nba_stats.data.injury_history import normalize_name
from nba_stats.data.prediction_history import (
    _canonical_json,
    append_prediction_run,
    compute_artifact_sha256,
    compute_feature_version,
    deterministic_prediction_id,
    publish_prediction_availability,
    validate_injury_context_for_run,
)
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import STORAGE_WRITE_LOCK, sanitize_error_message
from nba_stats.features.pipeline import POS_GROUP_MAP
from nba_stats.features.unified import (
    FEATURE_CONTRACT,
    PregameContext,
    model_contract,
    model_matrix,
    pregame_frame,
)
from nba_stats.ml.explain import explain_prediction
from nba_stats.simulator.rotation import (
    ROTATION_POLICY,
    PositionEvidence,
    ProjectedRotation,
    RotationOptions,
    RotationPlayer,
    allocate_rotation,
    balanced_wowy,
)
from nba_stats.simulator.schemas import (
    ALL_STAT_KEYS,
    OpponentDefenseContext,
    ScenarioRequest,
    ShapDriver,
    SimulationResult,
    StatProjection,
    WowyContext,
)

logger = logging.getLogger(__name__)


class EntityResolutionError(ValueError):
    """Raised when a requested player or team cannot be uniquely resolved."""

    def __init__(self, message: str, candidates: list[str] | None = None) -> None:
        super().__init__(message)
        self.candidates = candidates or []


@dataclass
class ResolvedPlayer:
    player_id: int
    full_name: str
    team_id: int
    team_abbreviation: str
    pos_group: str


class WhatIfSimulator:
    """Runs Base vs What-If predictions using saved two-stage LightGBM models."""

    def __init__(
        self,
        settings: Settings | None = None,
        features_config: FeaturesConfig | None = None,
        duckdb_path: Path | None = None,
        models_dir: Path | None = None,
    ) -> None:
        self.settings = settings or Settings()
        self.features_config = features_config or load_features_config(self.settings)
        self.duckdb_path = duckdb_path or self.settings.duckdb_path
        self.models_dir = models_dir or self.settings.models_dir

        meta_path = self.models_dir / "metadata.json"
        if not meta_path.exists():
            raise FileNotFoundError(
                f"Model metadata not found at {meta_path}. Run `nba-stats train` first."
            )
        with meta_path.open("r", encoding="utf-8") as fh:
            self.metadata: dict[str, Any] = json.load(fh)

        self.feature_contract = model_contract(self.metadata, self.features_config)

        self.stage1_features: list[str] = list(self.metadata["stage1_features"])
        self.stage2_features: list[str] = list(self.metadata["stage2_features"])
        self.stage2_targets: list[str] = list(
            self.metadata.get("stage2_targets", ["pts", "reb", "ast"])
        )
        self.residual_anchors: dict[str, str] = dict(self.metadata.get("residual_anchors", {}))
        self.min_model: lgb.LGBMRegressor = joblib.load(self.models_dir / "min_model.joblib")
        self.stage2_models: dict[str, lgb.LGBMRegressor] = {
            t: joblib.load(self.models_dir / f"{t}_model.joblib")
            for t in self.stage2_targets
            if (self.models_dir / f"{t}_model.joblib").exists()
        }

        if self.feature_contract == FEATURE_CONTRACT and (
            list(self.min_model.feature_name_) != self.stage1_features
            or any(
                t not in self.stage2_models
                or list(self.stage2_models[t].feature_name_) != self.stage2_features
                for t in self.stage2_targets
            )
        ):
            raise ValueError("LightGBM artifact columns do not match its declared feature contract.")

        # Model & data version fingerprints for safe simulation cache identity (Fase 0.5 & 0.6c)
        self.model_version: str = self._compute_model_version(meta_path)
        self.model_artifact_sha256: str = compute_artifact_sha256(
            [
                meta_path,
                self.models_dir / "min_model.joblib",
                *(self.models_dir / f"{t}_model.joblib" for t in self.stage2_targets),
            ]
        )
        self.feature_version: str = compute_feature_version(
            self.stage1_features,
            self.stage2_features,
            list(self.stage2_models.keys()),
            self.residual_anchors,
        )
        if self.feature_contract == FEATURE_CONTRACT:
            self.feature_version = hashlib.sha256(
                f"{self.feature_version}:{self.feature_contract}:{self.metadata['features_config_sha256']}".encode()
            ).hexdigest()[:16]
        self.record_prediction_history: bool = False
        self.history_storage_repo: str | None = None
        self.on_prediction_commit: Callable[[], None] | None = None
        self._history_schema_lock = threading.Lock()
        self._history_schema_ready: bool = False
        self._last_self_write_sig: str | None = None
        self._last_self_write_size: int | None = None
        self._last_checked_db_sig: str | None = None
        self._effective_db_sig: str | None = None
        self._run_meta_by_result_id: dict[int, dict[str, Any]] = {}
        self._data_version_counter: int = 0
        self._sim_cache_ttl_seconds: float = float(
            max(30, int(getattr(self.settings, "simulation_cache_ttl_seconds", 600)))
        )
        self._sim_cache_max_entries: int = max(
            16, int(getattr(self.settings, "simulation_cache_max_entries", 256))
        )
        self._cache_lock = threading.RLock()

        # In-memory caches for sub-100ms What-If toggles (read-only DuckDB warehouse)
        self._team_abbr_cache: dict[int, str] = {}
        self._roster_cache: dict[tuple[int, int], list[tuple[int, str, str, float]]] = {}
        self._player_feats_cache: dict[int, dict[str, float]] = {}
        self._out_profile_cache: dict[int, tuple[str, str, float, float, float]] = {}
        self._matchup_cache: dict[
            tuple[int, int | None, str], tuple[dict[str, float], OpponentDefenseContext]
        ] = {}
        self._wowy_cache: dict[tuple[int, int, int], tuple[dict[str, float], WowyContext | None]] = {}
        self._base_proj_cache: dict[tuple[int, int | None, bool, int], dict[int, StatProjection]] = {}
        self._dvp_ranks_cache: dict[int, dict[str, dict[str, Any]]] | None = None
        self._sim_result_cache: dict[tuple[Any, ...], tuple[float, Any]] = {}

    def _compute_model_version(self, meta_path: Path) -> str:
        parts = [
            f"meta:{meta_path.stat().st_mtime_ns}:{meta_path.stat().st_size}",
            f"trained:{self.metadata.get('trained_at') or ''}",
        ]
        for fname in ("min_model.joblib", *(f"{t}_model.joblib" for t in self.stage2_targets)):
            fpath = self.models_dir / fname
            if fpath.exists():
                st = fpath.stat()
                parts.append(f"{fname}:{st.st_mtime_ns}:{st.st_size}")
        return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]

    def _current_db_sig(self) -> str:
        if self.duckdb_path is None or not self.duckdb_path.exists():
            return "missing"
        try:
            st = self.duckdb_path.stat()
            return f"{st.st_size}:{st.st_mtime_ns}"
        except OSError:
            return "err"

    def _read_warehouse_fingerprint(self) -> str | None:
        if self.duckdb_path is None or not self.duckdb_path.exists():
            return None
        try:
            # Match app/service RW connection mode; DuckDB rejects mixed read_only=True/False in one process.
            with duckdb.connect(str(self.duckdb_path)) as con:
                row = con.execute(
                    """
                    SELECT
                        (SELECT count(*) FROM player_game_logs),
                        (SELECT max(game_date) FROM player_game_logs),
                        (SELECT count(*) FROM games),
                        (SELECT count(*) FROM players)
                    """
                ).fetchone()
            if row is None:
                return None
            return f"{row[0]}:{row[1]}:{row[2]}:{row[3]}"
        except Exception:  # noqa: BLE001
            return None

    @property
    def data_version(self) -> str:
        lock = getattr(self, "_cache_lock", None)
        if lock is None:
            return f"v{getattr(self, '_data_version_counter', 0)}:{self._current_db_sig()}"
        with lock:
            current_sig = self._current_db_sig()
            last_self = getattr(self, "_last_self_write_sig", None)
            last_checked = getattr(self, "_last_checked_db_sig", None)
            eff = getattr(self, "_effective_db_sig", None)
            if eff is not None and (current_sig == last_checked or current_sig == last_self):
                return f"v{self._data_version_counter}:{eff}"
            wh_fp = self._read_warehouse_fingerprint()
            self._last_checked_db_sig = current_sig
            self._effective_db_sig = wh_fp if wh_fp is not None else current_sig
            return f"v{self._data_version_counter}:{self._effective_db_sig}"

    def acknowledge_non_warehouse_db_write(self) -> None:
        """Record a history-only DuckDB write so append-only metadata does not invalidate simulation caches."""
        lock = getattr(self, "_cache_lock", None)
        if lock is None:
            return
        with lock:
            if self.duckdb_path is not None and self.duckdb_path.exists():
                try:
                    st = self.duckdb_path.stat()
                    new_sig = f"{st.st_size}:{st.st_mtime_ns}"
                    if getattr(self, "_effective_db_sig", None) is None:
                        wh_fp = self._read_warehouse_fingerprint()
                        self._effective_db_sig = wh_fp if wh_fp is not None else new_sig
                    self._last_self_write_sig = new_sig
                    self._last_checked_db_sig = new_sig
                    self._last_self_write_size = st.st_size
                except OSError:
                    pass

    def get_run_meta(self, result_obj: Any) -> dict[str, Any] | None:
        """Return prediction history run metadata associated with a simulation result object."""
        with self._cache_lock:
            return self._run_meta_by_result_id.get(id(result_obj))

    def _remember_run_meta(self, result_obj: Any, meta: dict[str, Any] | None) -> None:
        if meta is None:
            return
        with self._cache_lock:
            if len(self._run_meta_by_result_id) >= self._sim_cache_max_entries * 2:
                oldest_id = next(iter(self._run_meta_by_result_id))
                self._run_meta_by_result_id.pop(oldest_id, None)
            self._run_meta_by_result_id[id(result_obj)] = meta

    def _extract_model_features(self, row: dict[str, float], pred_min: float) -> dict[str, float | None]:
        """Extract exact stage-1 and stage-2 feature values delivered to LightGBM without recomputing."""
        pred_min = row.get("pred_min", pred_min)
        out: dict[str, float | None] = {}
        for col in self.stage1_features:
            val = row.get(col)
            if val is None or (isinstance(val, float) and not math.isfinite(val)):
                out[col] = None
            else:
                out[col] = float(val)
        for col in self.stage2_features:
            if col == "pred_min":
                out[col] = float(pred_min)
            elif col not in out:
                val = row.get(col)
                if val is None or (isinstance(val, float) and not math.isfinite(val)):
                    out[col] = None
                else:
                    out[col] = float(val)
        return out

    def _persist_prediction_run(
        self,
        *,
        run_id: str,
        source: str,
        game_id: str | None,
        game_date_str: str | None,
        team_id: int | None,
        opponent_team_id: int | None,
        prediction_cutoff: datetime | None,
        generated_at: datetime,
        config_dict: dict[str, Any],
        injury_context: dict[str, Any] | None,
        player_entries: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Persist one append-only prediction run and its per-stat snapshots safely."""
        if not self.record_prediction_history or self.duckdb_path is None:
            return None
        if self.history_storage_repo is not None and not self.duckdb_path.exists():
            return None
        eff_cutoff = (
            prediction_cutoff.astimezone(UTC)
            if prediction_cutoff is not None and prediction_cutoff.utcoffset() is not None
            else generated_at.astimezone(UTC)
        )
        gen_utc = generated_at.astimezone(UTC)
        parsed_game_date: date | None = None
        if game_date_str:
            try:
                parsed_game_date = date.fromisoformat(game_date_str[:10])
            except ValueError:
                parsed_game_date = None

        try:
            with STORAGE_WRITE_LOCK:
                self.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
                with duckdb.connect(str(self.duckdb_path)) as con:
                    with self._history_schema_lock:
                        if not self._history_schema_ready:
                            init_schema(con)
                            self._history_schema_ready = True
                    inj_val = validate_injury_context_for_run(
                        con,
                        injury_context=injury_context,
                        prediction_cutoff=eff_cutoff,
                    )
                    run_missing: list[str] = list(inj_val["missing_reasons"])
                    if not game_id:
                        run_missing.append("game_id_unavailable")
                    run_completeness = "partial" if run_missing else "complete"

                    run_row = {
                        "run_id": run_id,
                        "storage_repo": self.history_storage_repo,
                        "source": source,
                        "game_id": game_id,
                        "game_date": parsed_game_date,
                        "team_id": int(team_id) if team_id is not None else None,
                        "opponent_team_id": (
                            int(opponent_team_id) if opponent_team_id is not None else None
                        ),
                        "prediction_cutoff": eff_cutoff,
                        "generated_at": gen_utc,
                        "model_version": self.model_version,
                        "model_artifact_sha256": self.model_artifact_sha256,
                        "feature_version": self.feature_version,
                        "config_json": _canonical_json(config_dict),
                        "injury_capture_id": inj_val["injury_capture_id"],
                        "injury_provenance_status": inj_val["injury_provenance_status"],
                        "injury_context_json": (
                            _canonical_json(inj_val["context_summary"])
                            if inj_val["context_summary"] is not None
                            else None
                        ),
                        "completeness": run_completeness,
                        "missing_reasons_json": (
                            _canonical_json(run_missing) if run_missing else None
                        ),
                    }

                    ordinals_by_name: dict[str, int] = inj_val["observation_ordinals_by_name"]
                    snapshots: list[dict[str, Any]] = []
                    prediction_ids: dict[tuple[int, str], str] = {}
                    ordinal = 0

                    for entry in player_entries:
                        pid = int(entry["player_id"])
                        pname = str(entry["player_name"])
                        p_norm = normalize_name(pname)
                        scen_proj: StatProjection = entry["scenario"]
                        base_proj: StatProjection | None = entry.get("base")
                        deltas_proj: StatProjection | None = entry.get("deltas")
                        features_json = _canonical_json(entry["features"])
                        inj_ord = (
                            ordinals_by_name.get(p_norm)
                            if inj_val["injury_capture_id"] is not None
                            else None
                        )
                        wowy_ctx = entry.get("wowy")
                        wowy_dict = wowy_ctx.model_dump() if wowy_ctx is not None else None

                        for stat in ALL_STAT_KEYS:
                            ordinal += 1
                            pred_id = deterministic_prediction_id(run_id, ordinal)
                            prediction_ids[(pid, stat)] = pred_id
                            inter = {
                                "base_value": (
                                    float(getattr(base_proj, stat))
                                    if base_proj is not None
                                    else None
                                ),
                                "delta_value": (
                                    float(getattr(deltas_proj, stat))
                                    if deltas_proj is not None
                                    else None
                                ),
                                "residual_anchor_col": self.residual_anchors.get(stat),
                                "wowy": wowy_dict,
                            }
                            snapshots.append(
                                {
                                    "prediction_id": pred_id,
                                    "run_id": run_id,
                                    "snapshot_ordinal": ordinal,
                                    "storage_repo": self.history_storage_repo,
                                    "game_id": game_id,
                                    "nba_player_id": pid,
                                    "player_name": pname,
                                    "team_abbreviation": entry.get("team_abbreviation"),
                                    "opponent_abbreviation": entry.get("opponent_abbreviation"),
                                    "stat": stat,
                                    "projected_value": float(getattr(scen_proj, stat)),
                                    "projected_minutes": float(scen_proj.min),
                                    "intermediate_json": _canonical_json(inter),
                                    "prediction_cutoff": eff_cutoff,
                                    "generated_at": gen_utc,
                                    "model_version": self.model_version,
                                    "model_artifact_sha256": self.model_artifact_sha256,
                                    "feature_version": self.feature_version,
                                    "features_json": features_json,
                                    "injury_capture_id": inj_val["injury_capture_id"],
                                    "injury_observation_ordinal": inj_ord,
                                    "injury_provenance_status": inj_val["injury_provenance_status"],
                                    "completeness": run_completeness,
                                    "missing_reasons_json": (
                                        _canonical_json(run_missing) if run_missing else None
                                    ),
                                }
                            )

                    con.begin()
                    try:
                        inserted = append_prediction_run(con, run_row, snapshots)
                        con.commit()
                    except Exception:
                        con.rollback()
                        raise
                    if inserted:
                        try:
                            publish_prediction_availability(
                                con,
                                datetime.now(UTC),
                                run_ids=[run_id],
                            )
                        finally:
                            if self.on_prediction_commit is not None:
                                self.on_prediction_commit()
                    if source != "shadow_active_ref":
                        con.execute("CHECKPOINT")
                self.acknowledge_non_warehouse_db_write()
                return {
                    "run_id": run_id,
                    "generated_at": gen_utc,
                    "prediction_cutoff": eff_cutoff,
                    "prediction_ids": prediction_ids,
                }
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Failed to persist prediction history run %s: %s",
                run_id,
                sanitize_error_message(exc),
            )
            return None

    def _sim_cache_get(self, key: tuple[Any, ...]) -> Any | None:
        now = time.monotonic()
        with self._cache_lock:
            entry = self._sim_result_cache.get(key)
            if entry is None:
                return None
            ts, value = entry
            if (now - ts) >= self._sim_cache_ttl_seconds:
                self._sim_result_cache.pop(key, None)
                return None
            return value

    def _sim_cache_set(self, key: tuple[Any, ...], value: Any) -> None:
        now = time.monotonic()
        with self._cache_lock:
            if len(self._sim_result_cache) >= self._sim_cache_max_entries:
                oldest_key = min(self._sim_result_cache.items(), key=lambda kv: kv[1][0])[0]
                self._sim_result_cache.pop(oldest_key, None)
            self._sim_result_cache[key] = (now, value)

    def cache_info(self) -> dict[str, Any]:
        with self._cache_lock:
            return {
                "model_version": self.model_version,
                "data_version": self.data_version,
                "sim_result_entries": len(self._sim_result_cache),
                "sim_result_max_entries": self._sim_cache_max_entries,
                "sim_result_ttl_seconds": self._sim_cache_ttl_seconds,
                "roster_entries": len(self._roster_cache),
                "player_feats_entries": len(self._player_feats_cache),
                "wowy_entries": len(self._wowy_cache),
                "base_proj_entries": len(self._base_proj_cache),
            }

    def clear_caches(self) -> None:
        """Invalidate all in-memory feature/roster/projection/simulation caches (e.g. after data sync)."""
        with self._cache_lock:
            self._data_version_counter += 1
            self._last_self_write_sig = None
            self._last_checked_db_sig = None
            self._effective_db_sig = None
            self._team_abbr_cache.clear()
            self._roster_cache.clear()
            self._player_feats_cache.clear()
            self._out_profile_cache.clear()
            self._matchup_cache.clear()
            self._wowy_cache.clear()
            self._base_proj_cache.clear()
            self._dvp_ranks_cache = None
            self._sim_result_cache.clear()

    def _connect(self) -> duckdb.DuckDBPyConnection:
        return duckdb.connect(str(self.duckdb_path))

    def resolve_player(
        self,
        con: duckdb.DuckDBPyConnection,
        name_query: str,
        team_id_hint: int | None = None,
    ) -> ResolvedPlayer:
        q = name_query.strip()
        if not q:
            raise EntityResolutionError("El nombre del jugador está vacío.")

        rows = con.execute(
            """
            WITH latest_log AS (
                SELECT
                    player_id,
                    player_name,
                    team_id,
                    team_abbreviation,
                    ROW_NUMBER() OVER (
                        PARTITION BY player_id
                        ORDER BY game_date DESC, game_id DESC
                    ) AS rn
                FROM player_game_logs
            )
            SELECT
                l.player_id,
                l.player_name,
                l.team_id,
                l.team_abbreviation,
                COALESCE(p.pos_group, 'UNK') AS pos_group
            FROM latest_log l
            LEFT JOIN players p ON l.player_id = p.player_id
            WHERE l.rn = 1
              AND strip_accents(LOWER(l.player_name)) LIKE strip_accents(LOWER(?))
            ORDER BY
                CASE WHEN strip_accents(LOWER(l.player_name)) = strip_accents(LOWER(?)) THEN 0 ELSE 1 END,
                CASE WHEN ? IS NOT NULL AND l.team_id = ? THEN 0 ELSE 1 END,
                l.player_name ASC
            LIMIT 10
            """,
            [f"%{q}%", q, team_id_hint, team_id_hint],
        ).fetchall()

        if not rows:
            raise EntityResolutionError(f"No se encontró ningún jugador que coincida con '{name_query}'.")

        exact = [r for r in rows if r[1].lower() == q.lower()]
        if len(exact) == 1:
            r = exact[0]
            return ResolvedPlayer(int(r[0]), str(r[1]), int(r[2]), str(r[3]), str(r[4]))

        if team_id_hint is not None:
            same_team = [r for r in rows if int(r[2]) == team_id_hint]
            if len(same_team) == 1:
                r = same_team[0]
                return ResolvedPlayer(int(r[0]), str(r[1]), int(r[2]), str(r[3]), str(r[4]))

        if len(rows) == 1:
            r = rows[0]
            return ResolvedPlayer(int(r[0]), str(r[1]), int(r[2]), str(r[3]), str(r[4]))

        norm_rows = con.execute(
            """
            SELECT player_id FROM (
                SELECT DISTINCT player_id, player_name
                FROM player_game_logs
                WHERE strip_accents(LOWER(player_name)) = strip_accents(LOWER(?))
            )
            """,
            [q],
        ).fetchall()
        if len(norm_rows) == 1:
            pid = int(norm_rows[0][0])
            for r in rows:
                if int(r[0]) == pid:
                    return ResolvedPlayer(int(r[0]), str(r[1]), int(r[2]), str(r[3]), str(r[4]))

        candidates = [f"{r[1]} ({r[3]})" for r in rows[:5]]
        raise EntityResolutionError(
            f"El nombre '{name_query}' es ambiguo. Candidatos: {', '.join(candidates)}",
            candidates=candidates,
        )

    def resolve_team(
        self,
        con: duckdb.DuckDBPyConnection,
        team_query: str | None,
    ) -> tuple[int | None, str]:
        if not team_query or not team_query.strip():
            return None, "AVG"

        q = team_query.strip()
        rows = con.execute(
            """
            SELECT team_id, abbreviation, full_name
            FROM teams
            WHERE LOWER(abbreviation) = LOWER(?)
               OR LOWER(full_name) LIKE LOWER(?)
               OR LOWER(nickname) LIKE LOWER(?)
               OR LOWER(city) LIKE LOWER(?)
            ORDER BY
                CASE WHEN LOWER(abbreviation) = LOWER(?) THEN 0 ELSE 1 END,
                full_name ASC
            LIMIT 5
            """,
            [q, f"%{q}%", f"%{q}%", f"%{q}%", q],
        ).fetchall()

        if not rows:
            raise EntityResolutionError(f"No se encontró el equipo rival '{team_query}'.")
        if len(rows) > 1 and rows[0][1].lower() != q.lower():
            candidates = [f"{r[2]} ({r[1]})" for r in rows]
            raise EntityResolutionError(
                f"El equipo '{team_query}' es ambiguo. Candidatos: {', '.join(candidates)}",
                candidates=candidates,
            )
        return int(rows[0][0]), str(rows[0][1])

    def _fetch_player_recent_features(
        self,
        con: duckdb.DuckDBPyConnection,
        player: ResolvedPlayer,
        boundary: HistoryBoundary | None = None,
    ) -> dict[str, float]:
        logs = con.execute(
            """
            SELECT
                game_date, min, pts, reb, oreb, dreb, ast, stl, blk, tov, pf,
                fga, fg3a, fta, ftm, plus_minus, usg_pct, ts_pct, ast_pct, reb_pct
            FROM player_game_logs
            WHERE player_id = ?
            ORDER BY game_date DESC, game_id DESC
            LIMIT 25
            """,
            [player.player_id],
        ).fetchdf()

        if logs.empty:
            raise ValueError(f"No hay game logs históricos para {player.full_name}.")

        total_games = con.execute(
            "SELECT COUNT(*) FROM player_game_logs WHERE player_id = ?",
            [player.player_id],
        ).fetchall()[0][0]

        team_latest_rows = con.execute(
            "SELECT MAX(game_date) FROM team_game_logs WHERE team_id = ?",
            [player.team_id],
        ).fetchall()
        team_latest_date = pd.to_datetime(team_latest_rows[0][0]) if team_latest_rows and team_latest_rows[0][0] is not None else None
        player_last_date = pd.to_datetime(logs.iloc[0]["game_date"])
        if boundary is not None and (boundary.game_date < nba_today() or boundary.before_date < nba_today()):
            real_player_rest_days = float(max(0, min(14, (
                boundary.game_date - player_last_date.date()
            ).days - 1)))
        elif team_latest_date is not None and pd.notna(player_last_date):
            # Estimate rest days relative to the next scheduled game after the team's latest logged game
            gap_days = int((team_latest_date - player_last_date).days) + 1
            real_player_rest_days = float(min(14, max(0, gap_days)))
        else:
            real_player_rest_days = 1.0

        asc = logs.iloc[::-1].reset_index(drop=True)
        last5 = logs.head(5)
        last10 = logs.head(10)
        last20 = logs.head(20)

        min_sum_10 = float(last10["min"].sum())
        span = int(self.features_config.ewma_span)

        feats: dict[str, float] = {
            "pos_group_code": float(POS_GROUP_MAP.get(player.pos_group, -1)),
            "games_played_prior": float(total_games),
            "player_rest_days": real_player_rest_days,
            "is_returning_from_absence": 1.0 if real_player_rest_days >= 7.0 else 0.0,
            "min_last_game": float(logs.iloc[0]["min"]),
            # Rolling 5
            "min_avg_5": float(last5["min"].mean()),
            "pts_avg_5": float(last5["pts"].mean()),
            "reb_avg_5": float(last5["reb"].mean()),
            "ast_avg_5": float(last5["ast"].mean()),
            "fga_avg_5": float(last5["fga"].mean()),
            "fg3a_avg_5": float(last5["fg3a"].mean()),
            "fta_avg_5": float(last5["fta"].mean()),
            "usg_pct_avg_5": float(last5["usg_pct"].mean()),
            "ts_pct_avg_5": float(last5["ts_pct"].mean()),
            # Rolling 10
            "min_avg_10": float(last10["min"].mean()),
            "pts_avg_10": float(last10["pts"].mean()),
            "reb_avg_10": float(last10["reb"].mean()),
            "ast_avg_10": float(last10["ast"].mean()),
            "fga_avg_10": float(last10["fga"].mean()),
            "fg3a_avg_10": float(last10["fg3a"].mean()),
            "fta_avg_10": float(last10["fta"].mean()),
            "ftm_avg_10": float(last10["ftm"].mean()),
            "oreb_avg_10": float(last10["oreb"].mean()),
            "dreb_avg_10": float(last10["dreb"].mean()),
            "stl_avg_10": float(last10["stl"].mean()),
            "blk_avg_10": float(last10["blk"].mean()),
            "tov_avg_10": float(last10["tov"].mean()),
            "pf_avg_10": float(last10["pf"].mean()),
            "plus_minus_avg_10": float(last10["plus_minus"].mean()),
            "usg_pct_avg_10": float(last10["usg_pct"].mean()),
            "ts_pct_avg_10": float(last10["ts_pct"].mean()),
            "ast_pct_avg_10": float(last10["ast_pct"].mean()),
            "reb_pct_avg_10": float(last10["reb_pct"].mean()),
            "min_std_10": float(last10["min"].std()) if len(last10) > 1 else 0.0,
            "pts_std_10": float(last10["pts"].std()) if len(last10) > 1 else 0.0,
            "reb_std_10": float(last10["reb"].std()) if len(last10) > 1 else 0.0,
            "ast_std_10": float(last10["ast"].std()) if len(last10) > 1 else 0.0,
            "pts_per36_10": 36.0 * float(last10["pts"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "reb_per36_10": 36.0 * float(last10["reb"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "ast_per36_10": 36.0 * float(last10["ast"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "fga_per36_10": 36.0 * float(last10["fga"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "stl_per36_10": 36.0 * float(last10["stl"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "blk_per36_10": 36.0 * float(last10["blk"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "fta_per36_10": 36.0 * float(last10["fta"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            "tov_per36_10": 36.0 * float(last10["tov"].sum()) / min_sum_10 if min_sum_10 > 0 else 0.0,
            # Rolling 20
            "min_avg_20": float(last20["min"].mean()),
            "pts_avg_20": float(last20["pts"].mean()),
            "reb_avg_20": float(last20["reb"].mean()),
            "ast_avg_20": float(last20["ast"].mean()),
            "fga_avg_20": float(last20["fga"].mean()),
            "usg_pct_avg_20": float(last20["usg_pct"].mean()),
            "ts_pct_avg_20": float(last20["ts_pct"].mean()),
        }
        feats["min_trend_5_20"] = feats["min_avg_5"] - feats["min_avg_20"]
        feats["pts_trend_5_20"] = feats["pts_avg_5"] - feats["pts_avg_20"]
        feats["reb_trend_5_20"] = feats["reb_avg_5"] - feats["reb_avg_20"]
        feats["ast_trend_5_20"] = feats["ast_avg_5"] - feats["ast_avg_20"]
        feats["min_ewma_3"] = float(
            asc["min"].ewm(span=3, adjust=False, min_periods=1).mean().iloc[-1]
        )

        for col in ["min", "pts", "reb", "ast", "fga", "usg_pct"]:
            feats[f"{col}_ewma_{span}"] = float(
                asc[col].ewm(span=span, adjust=False, min_periods=1).mean().iloc[-1]
            )

        return feats

    def _fetch_matchup_features(
        self,
        con: duckdb.DuckDBPyConnection,
        team_id: int,
        opp_team_id: int | None,
        opp_abbr: str,
        pos_group: str,
    ) -> tuple[dict[str, float], OpponentDefenseContext]:
        team_row = con.execute(
            """
            SELECT
                AVG(pace),
                AVG(off_rating),
                AVG(def_rating),
                AVG(COALESCE(net_rating, off_rating - def_rating))
            FROM (
                SELECT pace, off_rating, def_rating, net_rating
                FROM team_game_logs
                WHERE team_id = ?
                ORDER BY game_date DESC, game_id DESC
                LIMIT 10
            )
            """,
            [team_id],
        ).fetchall()[0]

        def_rank: int | None = None
        pace_rank: int | None = None

        if opp_team_id is not None:
            opp_row = con.execute(
                """
                SELECT
                    AVG(t.pace),
                    AVG(t.off_rating),
                    AVG(t.def_rating),
                    AVG(COALESCE(t.net_rating, t.off_rating - t.def_rating)),
                    AVG(o.pts),
                    AVG(o.reb),
                    AVG(o.ast),
                    AVG(o.fta),
                    AVG(o.efg_pct),
                    AVG(o.fg3a),
                    AVG(o.tov),
                    AVG(o.oreb)
                FROM (
                    SELECT game_id, opp_team_id, pace, off_rating, def_rating, net_rating
                    FROM team_game_logs
                    WHERE team_id = ?
                    ORDER BY game_date DESC, game_id DESC
                    LIMIT 10
                ) t
                LEFT JOIN team_game_logs o
                  ON t.game_id = o.game_id AND t.opp_team_id = o.team_id
                """,
                [opp_team_id],
            ).fetchall()[0]

            rank_rows = con.execute(
                """
                WITH recent_team AS (
                    SELECT
                        team_id,
                        def_rating,
                        pace,
                        ROW_NUMBER() OVER (PARTITION BY team_id ORDER BY game_date DESC, game_id DESC) AS rn
                    FROM team_game_logs
                ),
                team_avgs AS (
                    SELECT
                        team_id,
                        AVG(def_rating) AS avg_def,
                        AVG(pace) AS avg_pace
                    FROM recent_team
                    WHERE rn <= 10
                    GROUP BY team_id
                ),
                ranked AS (
                    SELECT
                        team_id,
                        RANK() OVER (ORDER BY avg_def ASC) AS def_rank,
                        RANK() OVER (ORDER BY avg_pace DESC) AS pace_rank
                    FROM team_avgs
                )
                SELECT def_rank, pace_rank
                FROM ranked
                WHERE team_id = ?
                """,
                [opp_team_id],
            ).fetchall()
            if rank_rows:
                def_rank = int(rank_rows[0][0])
                pace_rank = int(rank_rows[0][1])

            dvp_row = (None, None, None)
            if pos_group != "UNK":
                dvp_row = con.execute(
                    """
                    SELECT AVG(pos_pts), AVG(pos_reb), AVG(pos_ast)
                    FROM (
                        SELECT p.game_id, SUM(p.pts) AS pos_pts, SUM(p.reb) AS pos_reb, SUM(p.ast) AS pos_ast
                        FROM player_game_logs p
                        LEFT JOIN players pl ON p.player_id = pl.player_id
                        WHERE p.opp_team_id = ? AND COALESCE(pl.pos_group, 'UNK') = ?
                        GROUP BY p.game_id, p.game_date
                        ORDER BY p.game_date DESC, p.game_id DESC
                        LIMIT 10
                    )
                    """,
                    [opp_team_id, pos_group],
                ).fetchall()[0]
        else:
            opp_row = con.execute(
                """
                SELECT
                    AVG(pace),
                    AVG(off_rating),
                    AVG(def_rating),
                    AVG(COALESCE(net_rating, off_rating - def_rating)),
                    AVG(pts),
                    AVG(reb),
                    AVG(ast),
                    AVG(fta),
                    AVG(efg_pct),
                    AVG(fg3a),
                    AVG(tov),
                    AVG(oreb)
                FROM team_game_logs
                """
            ).fetchall()[0]
            dvp_row = (np.nan, np.nan, np.nan)

        team_pace = float(team_row[0]) if team_row[0] is not None else 99.0
        team_off = float(team_row[1]) if team_row[1] is not None else 113.0
        team_def = float(team_row[2]) if team_row[2] is not None else 113.0
        team_net = float(team_row[3]) if team_row[3] is not None else (team_off - team_def)

        opp_pace = float(opp_row[0]) if opp_row[0] is not None else 99.0
        opp_off = float(opp_row[1]) if opp_row[1] is not None else 113.0
        opp_def = float(opp_row[2]) if opp_row[2] is not None else 113.0
        opp_net = float(opp_row[3]) if opp_row[3] is not None else (opp_off - opp_def)
        margin_proxy = team_net - opp_net

        opp_pts_allowed = float(opp_row[4]) if opp_row[4] is not None else 113.0
        opp_reb_allowed = float(opp_row[5]) if opp_row[5] is not None else 44.0
        opp_ast_allowed = float(opp_row[6]) if opp_row[6] is not None else 26.0
        opp_fta_allowed = float(opp_row[7]) if opp_row[7] is not None else 22.0
        opp_efg_allowed = float(opp_row[8]) if opp_row[8] is not None else 0.54
        opp_fg3a_allowed = float(opp_row[9]) if opp_row[9] is not None else 36.0
        opp_tov_forced = float(opp_row[10]) if opp_row[10] is not None else 14.0
        opp_oreb_allowed = float(opp_row[11]) if opp_row[11] is not None else 10.5
        dvp_pts = float(dvp_row[0]) if dvp_row[0] is not None and not pd.isna(dvp_row[0]) else None

        feats = {
            "team_pace_10": team_pace,
            "team_off_rating_10": team_off,
            "team_def_rating_10": team_def,
            "team_net_rating_10": team_net,
            "opp_pace_10": opp_pace,
            "opp_off_rating_10": opp_off,
            "opp_def_rating_10": opp_def,
            "opp_net_rating_10": opp_net,
            "expected_margin_proxy": margin_proxy,
            "abs_expected_margin": abs(margin_proxy),
            "expected_game_pace": (team_pace + opp_pace) / 2.0,
            "opp_pts_allowed_10": opp_pts_allowed,
            "opp_reb_allowed_10": opp_reb_allowed,
            "opp_ast_allowed_10": opp_ast_allowed,
            "opp_fta_allowed_10": opp_fta_allowed,
            "opp_efg_allowed_10": opp_efg_allowed,
            "opp_fg3a_allowed_10": opp_fg3a_allowed,
            "opp_tov_forced_10": opp_tov_forced,
            "opp_oreb_allowed_10": opp_oreb_allowed,
            "opp_dvp_pts_10": dvp_pts if dvp_pts is not None else np.nan,
            "opp_dvp_reb_10": float(dvp_row[1]) if dvp_row[1] is not None else np.nan,
            "opp_dvp_ast_10": float(dvp_row[2]) if dvp_row[2] is not None else np.nan,
        }

        opp_ctx = OpponentDefenseContext(
            team_abbreviation=opp_abbr,
            def_rating_10=round(opp_def, 1),
            def_rating_rank=def_rank,
            pace_10=round(opp_pace, 1),
            pace_rank=pace_rank,
            pts_allowed_10=round(opp_pts_allowed, 1),
            reb_allowed_10=round(opp_reb_allowed, 1),
            ast_allowed_10=round(opp_ast_allowed, 1),
            efg_allowed_10=round(opp_efg_allowed, 3),
            fg3a_allowed_10=round(opp_fg3a_allowed, 1),
            tov_forced_10=round(opp_tov_forced, 1),
            dvp_pts_10=round(dvp_pts, 1) if dvp_pts is not None else None,
            net_rating_diff=round(margin_proxy, 1),
        )
        return feats, opp_ctx

    def _compute_wowy_override(
        self,
        con: duckdb.DuckDBPyConnection,
        player: ResolvedPlayer,
        out_player_names: list[str],
        confirmed_ids: set[int] | None = None,
    ) -> tuple[dict[str, float], list[str], list[str], WowyContext | None]:
        overrides: dict[str, float] = {
            "missing_team_minutes": 0.0,
            "missing_team_usage_pct": 0.0,
            "star_teammate_out": 0.0,
            "num_rotation_players_out": 0.0,
            "missing_same_pos_minutes": 0.0,
            "missing_same_pos_usage": 0.0,
            "wowy_sample_games": 0.0,
            "wowy_delta_min": 0.0,
            "wowy_delta_usg": 0.0,
            "wowy_delta_pts_p36": 0.0,
            "wowy_delta_reb_p36": 0.0,
            "wowy_delta_ast_p36": 0.0,
        }
        resolved_out: list[ResolvedPlayer] = []
        unresolved: list[str] = []

        for raw_name in out_player_names:
            try:
                rp = self.resolve_player(con, raw_name, team_id_hint=player.team_id)
                if confirmed_ids is not None and rp.player_id not in confirmed_ids:
                    unresolved.append(raw_name)
                elif rp.player_id != player.player_id:
                    resolved_out.append(rp)
            except EntityResolutionError:
                unresolved.append(raw_name)

        if not resolved_out:
            return overrides, [], unresolved, None

        star_usg = float(self.features_config.rotation.star_usg_threshold)
        star_min = float(self.features_config.rotation.star_min_threshold)
        shrinkage_k = float(self.features_config.wowy.shrinkage_k)

        out_profiles: list[tuple[ResolvedPlayer, float, float]] = []
        for rp in resolved_out:
            row = con.execute(
                """
                SELECT AVG(min), AVG(COALESCE(usg_pct, 0.18))
                FROM (
                    SELECT min, usg_pct
                    FROM player_game_logs
                    WHERE player_id = ?
                    ORDER BY game_date DESC, game_id DESC
                    LIMIT 15
                )
                """,
                [rp.player_id],
            ).fetchall()[0]
            avg_min = float(row[0]) if row[0] is not None else 0.0
            avg_usg = float(row[1]) if row[1] is not None else 0.18
            out_profiles.append((rp, avg_min, avg_usg))

            overrides["missing_team_minutes"] += avg_min
            overrides["missing_team_usage_pct"] += (avg_usg * avg_min) / 240.0
            overrides["num_rotation_players_out"] += 1.0
            if avg_usg >= star_usg or avg_min >= star_min:
                overrides["star_teammate_out"] = 1.0
            if rp.pos_group == player.pos_group and player.pos_group != "UNK":
                overrides["missing_same_pos_minutes"] += avg_min
                overrides["missing_same_pos_usage"] += (avg_usg * avg_min) / 240.0

        primary_rp, _, _ = max(out_profiles, key=lambda x: x[1] * x[2])

        wowy_row = con.execute(
            """
            WITH played_star AS (
                SELECT DISTINCT game_id
                FROM player_game_logs
                WHERE player_id = ? AND team_id = ? AND COALESCE(min, 0) > 0
            ),
            hist AS (
                SELECT
                    CASE WHEN ps.game_id IS NULL THEN 1 ELSE 0 END AS star_out,
                    p.min,
                    p.pts,
                    p.reb,
                    p.ast,
                    COALESCE(p.usg_pct, 0.18) AS usg_pct,
                    CASE WHEN p.min > 0 THEN 36.0 * p.pts / p.min END AS pts_p36,
                    CASE WHEN p.min > 0 THEN 36.0 * p.reb / p.min END AS reb_p36,
                    CASE WHEN p.min > 0 THEN 36.0 * p.ast / p.min END AS ast_p36
                FROM player_game_logs p
                LEFT JOIN played_star ps ON p.game_id = ps.game_id
                WHERE p.player_id = ? AND p.team_id = ?
            )
            SELECT
                SUM(CASE WHEN star_out = 1 THEN 1 ELSE 0 END) AS n_out,
                SUM(CASE WHEN star_out = 0 THEN 1 ELSE 0 END) AS n_in,
                AVG(CASE WHEN star_out = 1 THEN min END) AS min_out,
                AVG(CASE WHEN star_out = 0 THEN min END) AS min_in,
                AVG(CASE WHEN star_out = 1 THEN pts END) AS pts_out,
                AVG(CASE WHEN star_out = 0 THEN pts END) AS pts_in,
                AVG(CASE WHEN star_out = 1 THEN reb END) AS reb_out,
                AVG(CASE WHEN star_out = 0 THEN reb END) AS reb_in,
                AVG(CASE WHEN star_out = 1 THEN ast END) AS ast_out,
                AVG(CASE WHEN star_out = 0 THEN ast END) AS ast_in,
                AVG(CASE WHEN star_out = 1 THEN usg_pct END) AS usg_out,
                AVG(CASE WHEN star_out = 0 THEN usg_pct END) AS usg_in,
                AVG(CASE WHEN star_out = 1 THEN pts_p36 END) AS pts_p36_out,
                AVG(CASE WHEN star_out = 0 THEN pts_p36 END) AS pts_p36_in,
                AVG(CASE WHEN star_out = 1 THEN reb_p36 END) AS reb_p36_out,
                AVG(CASE WHEN star_out = 0 THEN reb_p36 END) AS reb_p36_in,
                AVG(CASE WHEN star_out = 1 THEN ast_p36 END) AS ast_p36_out,
                AVG(CASE WHEN star_out = 0 THEN ast_p36 END) AS ast_p36_in
            FROM hist
            """,
            [primary_rp.player_id, player.team_id, player.player_id, player.team_id],
        ).fetchall()[0]

        n_out = int(wowy_row[0] or 0)
        n_in = int(wowy_row[1] or 0)
        wowy_ctx: WowyContext | None = None
        if n_out > 0 and n_in > 0:
            shrink = n_out / (n_out + shrinkage_k)
            raw_d_min = float(wowy_row[2] - wowy_row[3])
            raw_d_pts = float(wowy_row[4] - wowy_row[5])
            raw_d_reb = float(wowy_row[6] - wowy_row[7])
            raw_d_ast = float(wowy_row[8] - wowy_row[9])
            d_usg = float(wowy_row[10] - wowy_row[11])
            d_pts_p36 = float(wowy_row[12] - wowy_row[13])
            d_reb_p36 = float(wowy_row[14] - wowy_row[15])
            d_ast_p36 = float(wowy_row[16] - wowy_row[17])

            overrides["wowy_sample_games"] = float(n_out)
            overrides["wowy_delta_min"] = shrink * raw_d_min
            overrides["wowy_delta_usg"] = shrink * d_usg
            overrides["wowy_delta_pts_p36"] = shrink * d_pts_p36
            overrides["wowy_delta_reb_p36"] = shrink * d_reb_p36
            overrides["wowy_delta_ast_p36"] = shrink * d_ast_p36

            wowy_ctx = WowyContext(
                primary_out_player=primary_rp.full_name,
                sample_games_without=n_out,
                sample_games_with=n_in,
                raw_delta_min=round(raw_d_min, 2),
                raw_delta_pts=round(raw_d_pts, 2),
                raw_delta_reb=round(raw_d_reb, 2),
                raw_delta_ast=round(raw_d_ast, 2),
                shrunk_delta_min=round(overrides["wowy_delta_min"], 2),
                shrunk_delta_pts_p36=round(overrides["wowy_delta_pts_p36"], 2),
            )

        return overrides, [rp.full_name for rp in resolved_out], unresolved, wowy_ctx

    def _compute_opponent_out_override(
        self,
        con: duckdb.DuckDBPyConnection,
        player: ResolvedPlayer,
        opp_team_id: int | None,
        opp_out_names: list[str],
        confirmed_ids: set[int] | None = None,
    ) -> tuple[dict[str, float], list[str], list[str]]:
        overrides: dict[str, float] = {
            "opp_missing_team_minutes": 0.0,
            "opp_missing_team_usage_pct": 0.0,
            "opp_star_out": 0.0,
            "opp_missing_center_minutes": 0.0,
            "opp_missing_def_stocks": 0.0,
            "opp_missing_same_pos_minutes": 0.0,
        }
        if not opp_out_names:
            return overrides, [], []

        star_usg = float(self.features_config.rotation.star_usg_threshold)
        star_min = float(self.features_config.rotation.star_min_threshold)

        resolved: list[str] = []
        unresolved: list[str] = []
        for raw_name in opp_out_names:
            try:
                rp = self.resolve_player(con, raw_name, team_id_hint=opp_team_id)
            except EntityResolutionError:
                unresolved.append(raw_name)
                continue

            if confirmed_ids is not None and rp.player_id not in confirmed_ids:
                unresolved.append(raw_name)
                continue

            row = con.execute(
                """
                SELECT AVG(min), AVG(COALESCE(usg_pct, 0.18)), AVG(COALESCE(stl, 0.0) + COALESCE(blk, 0.0))
                FROM (
                    SELECT min, usg_pct, stl, blk
                    FROM player_game_logs
                    WHERE player_id = ?
                    ORDER BY game_date DESC, game_id DESC
                    LIMIT 15
                )
                """,
                [rp.player_id],
            ).fetchall()[0]
            avg_min = float(row[0]) if row[0] is not None else 0.0
            avg_usg = float(row[1]) if row[1] is not None else 0.18
            avg_stocks = float(row[2]) if row[2] is not None else 0.0

            resolved.append(rp.full_name)
            overrides["opp_missing_team_minutes"] += avg_min
            overrides["opp_missing_team_usage_pct"] += (avg_usg * avg_min) / 240.0
            overrides["opp_missing_def_stocks"] += avg_stocks
            if avg_usg >= star_usg or avg_min >= star_min:
                overrides["opp_star_out"] = 1.0
            if rp.pos_group == "C":
                overrides["opp_missing_center_minutes"] += avg_min
            if rp.pos_group == player.pos_group and player.pos_group != "UNK":
                overrides["opp_missing_same_pos_minutes"] += avg_min

        return overrides, resolved, unresolved

    def _predict_row(
        self,
        row_dict: dict[str, float],
        with_shap: bool = False,
    ) -> tuple[StatProjection, dict[str, list[ShapDriver]]]:
        x1 = pd.DataFrame([{c: row_dict.get(c, np.nan) for c in self.stage1_features}])
        pred_min = float(np.clip(self.min_model.predict(x1)[0], 0.0, 48.0))

        if getattr(self, "feature_contract", None) == FEATURE_CONTRACT:
            row_dict["pred_min"] = pred_min

        x2 = x1.copy()
        x2["pred_min"] = pred_min
        x2 = x2[self.stage2_features]

        preds: dict[str, float] = {"min": round(pred_min, 2)}
        for target in ["pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm"]:
            model = self.stage2_models.get(target)
            if model is not None:
                raw_pred = float(model.predict(x2)[0])
                anchor_col = self.residual_anchors.get(target)
                if anchor_col:
                    anchor_val = row_dict.get(anchor_col, 0.0)
                    raw_pred += 0.0 if pd.isna(anchor_val) else float(anchor_val)
                val = float(np.clip(raw_pred, 0.0, None))
                preds[target] = round(val, 2)
            else:
                preds[target] = 0.0

        preds["pra"] = round(preds["pts"] + preds["reb"] + preds["ast"], 2)
        preds["pr"] = round(preds["pts"] + preds["reb"], 2)
        preds["pa"] = round(preds["pts"] + preds["ast"], 2)
        preds["ra"] = round(preds["reb"] + preds["ast"], 2)

        drivers: dict[str, list[ShapDriver]] = {}
        if with_shap:
            drivers["min"] = [
                ShapDriver(**d) for d in explain_prediction(self.min_model, x1, top_k=5)
            ]
            for target, model in self.stage2_models.items():
                drivers[target] = [
                    ShapDriver(**d) for d in explain_prediction(model, x2, top_k=5)
                ]

        return StatProjection(**preds), drivers

    def predict_scheduled(self, context: PregameContext) -> tuple[list[StatProjection], pd.DataFrame]:
        """Evaluate a scheduled cohort with the versioned contract, without recording predictions."""
        if self.feature_contract != FEATURE_CONTRACT:
            raise ValueError("Scheduled feature evaluation requires a versioned LightGBM artifact.")
        with self._connect() as con:
            frame = pregame_frame(con, context, self.features_config)
        matrix = model_matrix(frame)
        predictions, _ = self._predict_batch(matrix.to_dict("records"), with_pts_shap=False)
        return predictions, matrix

    def project_rotation(
        self,
        context: PregameContext,
        options: RotationOptions | None = None,
        *,
        positions: Mapping[int, PositionEvidence] | None = None,
        rest_override: int | None = None,
        include_shap: bool = False,
    ) -> ProjectedRotation:
        """Build a read-only projection over an explicitly supplied rotation universe."""
        if self.feature_contract != FEATURE_CONTRACT:
            raise ValueError("Rotation projections require a versioned LightGBM artifact.")
        options = options or RotationOptions()
        if rest_override is not None and not 0 <= rest_override <= 7:
            raise ValueError("A hypothetical rest override must be between 0 and 7 days.")
        with self._connect() as con:
            archived = {} if options.neutral else confirmed_out_by_team(con, context.boundary)
            archived_by_id = {
                int(team_id): set(archived.get(abbr, {})) for team_id, abbr in con.execute(
                    "SELECT team_id, abbreviation FROM teams WHERE team_id IN (?, ?)",
                    [context.team_id, context.opponent_id],
                ).fetchall()
            }
            manual = {} if options.neutral else context.hypothetical_out
            if manual is not None:
                if set(manual) - {context.team_id, context.opponent_id}:
                    raise ValueError("Hypothetical absences must belong to the scheduled teams.")
                merged = {
                    team_id: sorted(set(manual.get(team_id, ())) | archived_by_id.get(team_id, set()))
                    for team_id in set(manual) | set(archived_by_id)
                }
                context = replace(context, hypothetical_out=merged)
            frame = pregame_frame(con, context, self.features_config)
            last_teams = dict(con.execute("""
                SELECT player_id, team_id FROM player_game_logs
                WHERE game_date < ? AND game_id <> ? AND player_id IN (SELECT unnest(?::BIGINT[]))
                QUALIFY row_number() OVER (
                    PARTITION BY player_id ORDER BY game_date DESC, game_id DESC
                ) = 1
            """, [context.boundary.before_date, context.game_id, list(frame.index)]).fetchall())
        matrix = model_matrix(frame)
        if rest_override is not None:
            matrix = matrix.assign(rest_days=float(min(3, rest_override)), is_back_to_back=float(rest_override == 0))
        if not options.include_wowy:
            matrix.loc[:, [col for col in matrix if col.startswith("wowy_")]] = np.nan
        if not options.include_absence_features:
            absence_cols = [
                col for col in matrix
                if col.startswith(("missing_", "opp_missing_"))
                or col in {"num_rotation_players_out", "star_teammate_out", "opp_star_out"}
            ]
            matrix.loc[:, absence_cols] = np.nan
        vectors = matrix.to_dict("records")
        predicted, explanations = self._predict_batch(vectors, with_pts_shap=include_shap)
        matrix["pred_min"] = [row["pred_min"] for row in vectors]
        conditional = dict(zip(matrix.index, predicted, strict=True))
        team_out = archived_by_id.get(context.team_id, set())
        hypothetical = set((manual or {}).get(context.team_id, ()))
        roles, availability, diagnostics = {}, {}, {}
        players = []
        for pid, row in frame.iterrows():
            role = (
                "transfer" if pid in last_teams and last_teams[pid] != context.team_id
                else "returning" if pd.notna(row["is_returning_from_absence"]) and row["is_returning_from_absence"] == 1
                else "cold_start" if row["games_played_prior"] < 5
                else "established"
            )
            state = "confirmed_out" if pid in team_out else "hypothetical_out" if pid in hypothetical else "unknown"
            proof = (positions or {}).get(pid)
            players.append(RotationPlayer(
                pid, conditional[pid], state if options.enforce_out else "unknown", role,
                proof.position if proof and proof.applies(context.team_id, context.boundary.injury_cutoff) else None,
            ))
            roles[pid], availability[pid] = role, state
            n_in = 0 if pd.isna(row["wowy_n_with"]) else int(row["wowy_n_with"])
            n_out = 0 if pd.isna(row["wowy_sample_games"]) else int(row["wowy_sample_games"])
            raw = {stat: None if pd.isna(row[f"wowy_raw_{stat}"]) else float(row[f"wowy_raw_{stat}"])
                   for stat in ("min", "usg", "pts_p36", "reb_p36", "ast_p36", "fga_p36")}
            diagnostics[pid] = {
                "n_with": n_in, "n_without": n_out, "kind": "historical_association",
                "observed_difference": raw,
                "balanced_neutral_prior": {
                    stat: balanced_wowy(value, n_in, n_out, self.features_config.wowy.shrinkage_k)
                    for stat, value in raw.items()
                },
                "rate_differences_per_minute": {
                    stat.removesuffix("_p36"): value / 36 if value is not None else None
                    for stat, value in raw.items() if stat.endswith("_p36")
                },
            }
        allocation = allocate_rotation(
            players, complete=options.complete, overtime_periods=options.overtime_periods,
            apply_budget=options.apply_budget, role_bias=options.role_bias,
        )
        return ProjectedRotation(
            allocation, conditional, availability, roles, matrix, diagnostics,
            dict(zip(matrix.index, explanations, strict=True)),
        )

    @staticmethod
    def _scheduled_rotation_context(
        game_id: str | None, boundary: HistoryBoundary, team_id: int,
        opponent_id: int | None, is_home: bool, players: tuple[tuple[int, str], ...],
        hypothetical: dict[int, list[int]] | None = None,
    ) -> PregameContext:
        day = boundary.game_date
        first_year = day.year if day.month >= 7 else day.year - 1
        return PregameContext(
            game_id or "__scheduled_matchup__", boundary, f"{first_year}-{(first_year + 1) % 100:02d}",
            team_id, opponent_id, is_home, players, hypothetical,
        )

    def simulate(
        self,
        request: ScenarioRequest,
        *,
        game_date: str | None = None,
        game_id: str | None = None,
        prediction_cutoff: datetime | None = None,
        injury_context: dict[str, Any] | None = None,
        source: str = "simulate",
        run_id: str | None = None,
        rotation_players: tuple[tuple[int, str], ...] | None = None,
        complete_rotation: bool = False,
        overtime_periods: int = 0,
    ) -> SimulationResult:
        """Run Base (rested, healthy teams) vs What-If (B2B / team OUT / opponent OUT) simulation."""
        rotation_players = request.rotation_players if rotation_players is None else rotation_players
        complete_rotation = complete_rotation or request.complete_rotation
        overtime_periods = overtime_periods or request.overtime_periods
        eff_date = (game_date or nba_today().isoformat())[:10]
        boundary = (
            HistoryBoundary.build(eff_date, prediction_cutoff)
            if game_date is not None or prediction_cutoff is not None else None
        )
        historical = boundary is not None and (
            boundary.game_date < nba_today() or boundary.before_date < nba_today()
        )
        live_injuries = not historical and source in {"props_board", "props_snapshot"}
        replay = historical or (prediction_cutoff is not None and not live_injuries)
        replay_injuries = replay and (prediction_cutoff is not None or injury_context is not None)
        unified = getattr(self, "feature_contract", None) == FEATURE_CONTRACT
        if not unified and (rotation_players is not None or complete_rotation or overtime_periods):
            raise ValueError("Explicit rotation and overtime require a versioned model.")
        if unified and complete_rotation and not rotation_players:
            raise ValueError("A complete allocation requires an explicit full rotation universe.")
        if unified and not replay:
            boundary = HistoryBoundary.build(eff_date, prediction_cutoff or datetime.now(UTC))
        if not replay and not unified:
            # Existing artifacts keep the original live feature readers until a
            # versioned contract has an evaluated candidate.
            boundary = None

        sim_key = (
            "individual",
            request.player_name.strip().lower(),
            (request.opponent_team or "").strip().lower(),
            tuple(sorted(p.strip().lower() for p in request.out_players)),
            tuple(sorted(p.strip().lower() for p in request.opponent_out_players)),
            bool(request.is_home),
            bool(request.is_back_to_back),
            request.rest_days,
            eff_date,
            self.model_version,
            self.data_version,
        )
        if unified or prediction_cutoff is not None or injury_context is not None or game_id is not None or run_id is not None:
            sim_key += (boundary, game_id, _canonical_json(injury_context), source, run_id)
        if replay:
            sim_key += (self._current_db_sig(),)
        if unified:
            sim_key += (rotation_players, complete_rotation, overtime_periods)
        cached = self._sim_cache_get(sim_key)
        if cached is not None:
            return cached.model_copy(deep=True)

        with warehouse_history(self._connect, boundary, hide_positions=historical) as con:
            player = self.resolve_player(con, request.player_name)
            opp_team_id, opp_abbr = self.resolve_team(con, request.opponent_team)

            player_feats = self._fetch_player_recent_features(con, player, boundary)
            team_rest = self._team_rest_as_of(con, player.team_id, boundary) if historical else None
            own_out_names = request.out_players
            opp_out_names = request.opponent_out_players
            own_confirmed = opp_confirmed = None
            if replay_injuries:
                confirmed = confirmed_out_by_team(con, boundary)
                own_confirmed = confirmed.get(player.team_abbreviation, {})
                opp_confirmed = confirmed.get(opp_abbr, {})
                own_out_names = list(own_confirmed.values())
                opp_out_names = list(opp_confirmed.values())
                injury_context = None
            matchup_feats, opp_def_ctx = self._fetch_matchup_features(
                con,
                team_id=player.team_id,
                opp_team_id=opp_team_id,
                opp_abbr=opp_abbr,
                pos_group=player.pos_group,
            )
            wowy_overrides, resolved_out, unresolved_out, wowy_ctx = self._compute_wowy_override(
                con,
                player=player,
                out_player_names=own_out_names,
                confirmed_ids=set(own_confirmed) if own_confirmed is not None else None,
            )
            opp_overrides, opp_resolved_out, opp_unresolved_out = self._compute_opponent_out_override(
                con,
                player=player,
                opp_team_id=opp_team_id,
                opp_out_names=opp_out_names,
                confirmed_ids=set(opp_confirmed) if opp_confirmed is not None else None,
            )

        base_row: dict[str, float] = {
            **player_feats,
            **matchup_feats,
            "is_home": 1.0 if request.is_home else 0.0,
            "rest_days": 1.0,
            "is_back_to_back": 0.0,
            "player_rest_days": float(player_feats.get("player_rest_days", 1.0)),
            "is_returning_from_absence": float(player_feats.get("is_returning_from_absence", 0.0)),
            "games_in_last_7_days": 3.0,
            "games_in_last_14_days": 6.0,
            "road_trip_game_num": 0.0 if request.is_home else 1.0,
            "missing_team_minutes": 0.0,
            "missing_team_usage_pct": 0.0,
            "star_teammate_out": 0.0,
            "num_rotation_players_out": 0.0,
            "missing_same_pos_minutes": 0.0,
            "missing_same_pos_usage": 0.0,
            "opp_missing_team_minutes": 0.0,
            "opp_missing_team_usage_pct": 0.0,
            "opp_star_out": 0.0,
            "opp_missing_center_minutes": 0.0,
            "opp_missing_def_stocks": 0.0,
            "opp_missing_same_pos_minutes": 0.0,
            "wowy_sample_games": 0.0,
            "wowy_delta_min": 0.0,
            "wowy_delta_usg": 0.0,
            "wowy_delta_pts_p36": 0.0,
            "wowy_delta_reb_p36": 0.0,
            "wowy_delta_ast_p36": 0.0,
        }

        effective_b2b = team_rest == 0 if team_rest is not None else request.is_back_to_back
        effective_rest = (
            max(0, team_rest) if team_rest is not None
            else 0 if effective_b2b else request.rest_days if request.rest_days is not None else 1
        )
        scenario_row = dict(base_row)
        scenario_row.update(wowy_overrides)
        scenario_row.update(opp_overrides)
        scenario_row["is_back_to_back"] = 1.0 if effective_b2b else 0.0
        scenario_row["rest_days"] = float(min(3, effective_rest))
        if effective_b2b or request.rest_days is not None:
            scenario_row["player_rest_days"] = float(effective_rest)
            scenario_row["is_returning_from_absence"] = 1.0 if effective_rest >= 7 else 0.0
        if effective_b2b:
            scenario_row["games_in_last_7_days"] = 4.0

        forecast = None
        if unified:
            names = rotation_players or ((player.player_id, player.full_name),)
            if player.player_id not in dict(names):
                raise ValueError("The requested player is outside the supplied rotation.")
            hypothetical = None
            if not live_injuries and (request.out_players or request.opponent_out_players):
                with warehouse_history(self._connect, boundary, hide_positions=True) as con:
                    hypothetical = {}
                    for tid, requested in (
                        (player.team_id, request.out_players), (opp_team_id, request.opponent_out_players),
                    ):
                        if tid is None:
                            continue
                        ids = []
                        for name in requested:
                            try:
                                out = self.resolve_player(con, name, tid)
                            except EntityResolutionError:
                                continue
                            if out.team_id == tid:
                                ids.append(out.player_id)
                        hypothetical[tid] = ids
            context = self._scheduled_rotation_context(
                game_id, boundary, player.team_id, opp_team_id, request.is_home, names, hypothetical,
            )
            options = RotationOptions(complete=complete_rotation, overtime_periods=overtime_periods)
            rest = (0 if request.is_back_to_back else request.rest_days) if not live_injuries else None
            baseline = self.project_rotation(context, replace(options, neutral=True))
            forecast = self.project_rotation(context, options, rest_override=rest, include_shap=True)
            base_proj = baseline.allocation.projections[player.player_id]
            scen_proj = forecast.allocation.projections[player.player_id]
            scenario_row = forecast.features.loc[player.player_id].to_dict()
            pts_drivers = forecast.drivers[player.player_id]
            shap_drivers = {"pts": pts_drivers} if pts_drivers else {}
        else:
            base_proj, _ = self._predict_row(base_row, with_shap=False)
            scen_proj, shap_drivers = self._predict_row(scenario_row, with_shap=True)

        deltas = StatProjection(
            **{
                k: round(getattr(scen_proj, k) - getattr(base_proj, k), 2)
                for k in ALL_STAT_KEYS
            }
        )

        opp_def_ctx.opp_missing_minutes = round(opp_overrides["opp_missing_team_minutes"], 1)
        opp_def_ctx.opp_missing_def_stocks = round(opp_overrides["opp_missing_def_stocks"], 2)
        opp_def_ctx.opp_star_out = bool(opp_overrides["opp_star_out"] >= 1.0)

        result = SimulationResult(
            player_id=player.player_id,
            player_name=player.full_name,
            team_id=player.team_id,
            team_abbreviation=player.team_abbreviation,
            opponent_abbreviation=opp_abbr,
            is_home=request.is_home,
            is_back_to_back=effective_b2b,
            rest_days=effective_rest,
            out_players_resolved=resolved_out,
            out_players_unresolved=unresolved_out,
            opp_out_players_resolved=opp_resolved_out,
            opp_out_players_unresolved=opp_unresolved_out,
            missing_team_minutes=round(wowy_overrides["missing_team_minutes"], 1),
            missing_team_usage_pct=round(wowy_overrides["missing_team_usage_pct"], 4),
            star_teammate_out=bool(wowy_overrides["star_teammate_out"] >= 1.0),
            base_projection=base_proj,
            scenario_projection=scen_proj,
            deltas=deltas,
            shap_drivers=shap_drivers,
            history_basis="nba_date_approximation" if boundary is not None else "live",
            injury_evidence=(
                "observed_plus_hypothetical" if forecast and (request.out_players or request.opponent_out_players)
                else "observed" if forecast else "confirmed_out_only" if replay_injuries else "scenario"
            ),
            rotation={
                **forecast.allocation.summary(), "base_mode": "neutral_counterfactual",
                "projection_mode": "hypothetical" if (
                    request.out_players or request.opponent_out_players
                    or request.is_back_to_back or request.rest_days is not None or overtime_periods
                ) else "observed",
            } if forecast else None,
            minutes_context=forecast.player_minutes(player.player_id) if forecast else None,
            wowy_analysis=forecast.wowy[player.player_id] if forecast else None,
            wowy_context=None if forecast else wowy_ctx,
            opponent_defense=opp_def_ctx,
        )
        hypothetical_run = not live_injuries and bool(
            request.out_players or request.opponent_out_players
            or request.is_back_to_back or request.rest_days is not None
            or overtime_periods or rotation_players is not None
        )
        run_meta = None if replay or hypothetical_run or (unified and not live_injuries) else self._persist_prediction_run(
            run_id=run_id or str(uuid.uuid4()),
            source=source,
            game_id=game_id,
            game_date_str=eff_date,
            team_id=player.team_id,
            opponent_team_id=opp_team_id,
            prediction_cutoff=boundary.cutoff if unified else prediction_cutoff,
            generated_at=datetime.now(UTC),
            config_dict={
                "is_home": bool(request.is_home),
                "is_back_to_back": bool(effective_b2b),
                "rest_days": int(effective_rest),
                "out_players_resolved": list(resolved_out),
                "opp_out_players_resolved": list(opp_resolved_out),
                "apply_team_minutes_budget": False,
                "history_basis": result.history_basis,
                "feature_contract": self.feature_contract if unified else "legacy-unversioned",
            },
            injury_context={"source": "archived_feature_context"} if unified else injury_context,
            player_entries=[
                {
                    "player_id": player.player_id,
                    "player_name": player.full_name,
                    "team_abbreviation": player.team_abbreviation,
                    "opponent_abbreviation": opp_abbr,
                    "scenario": scen_proj,
                    "base": base_proj,
                    "deltas": deltas,
                    "wowy": wowy_ctx,
                    "features": self._extract_model_features(scenario_row, float(scen_proj.min)),
                }
            ],
        )
        self._sim_cache_set(sim_key, result)
        out_copy = result.model_copy(deep=True)
        self._remember_run_meta(result, run_meta)
        self._remember_run_meta(out_copy, run_meta)
        return out_copy

    def _fast_top_drivers(
        self,
        model: lgb.LGBMRegressor,
        x_row: pd.DataFrame,
        top_k: int = 3,
    ) -> list[ShapDriver]:
        """Exact LightGBM native TreeSHAP via pred_contrib=True (~1ms per row)."""
        contrib = np.asarray(model.predict(x_row, pred_contrib=True)).reshape(-1)[:-1]
        feature_names = list(x_row.columns)
        values = x_row.iloc[0].to_dict()
        order = np.argsort(np.abs(contrib))[::-1][:top_k]
        drivers: list[ShapDriver] = []
        for idx in order:
            fname = feature_names[int(idx)]
            sv = float(contrib[int(idx)])
            raw_val = values[fname]
            val = None if pd.isna(raw_val) else round(float(raw_val), 4)
            drivers.append(
                ShapDriver(
                    feature=fname,
                    value=val,
                    shap_value=round(sv, 4),
                    direction="+" if sv >= 0 else "-",
                )
            )
        return drivers

    def _history_key(self, boundary: HistoryBoundary | None) -> tuple[date, date, str, date] | None:
        if boundary is None:
            return None
        return boundary.game_date, boundary.before_date, self._current_db_sig(), nba_today()

    @staticmethod
    def _team_rest_as_of(con, team_id: int, boundary: HistoryBoundary) -> int | None:
        previous = con.execute(
            "SELECT MAX(game_date) FROM team_game_logs WHERE team_id = ?", [team_id]
        ).fetchone()[0]
        return max(0, (boundary.game_date - previous).days - 1) if previous is not None else None

    def _get_player_recent_features_cached(
        self,
        con: duckdb.DuckDBPyConnection,
        player: ResolvedPlayer,
        boundary: HistoryBoundary | None = None,
    ) -> dict[str, float]:
        key = player.player_id, player.team_id, self._history_key(boundary)
        cached = self._player_feats_cache.get(key)
        if cached is not None:
            return cached
        feats = self._fetch_player_recent_features(con, player, boundary)
        self._player_feats_cache[key] = feats
        return feats

    def _get_matchup_features_cached(
        self,
        con: duckdb.DuckDBPyConnection,
        team_id: int,
        opp_team_id: int | None,
        opp_abbr: str,
        pos_group: str,
        boundary: HistoryBoundary | None = None,
    ) -> tuple[dict[str, float], OpponentDefenseContext]:
        key = (team_id, opp_team_id, pos_group, self._history_key(boundary))
        cached = self._matchup_cache.get(key)
        if cached is not None:
            return cached[0], cached[1].model_copy(deep=True)
        feats, ctx = self._fetch_matchup_features(
            con,
            team_id=team_id,
            opp_team_id=opp_team_id,
            opp_abbr=opp_abbr,
            pos_group=pos_group,
        )
        self._matchup_cache[key] = (feats, ctx)
        return feats, ctx.model_copy(deep=True)

    def _get_team_dvp_ranks_cached(
        self,
        con: duckdb.DuckDBPyConnection,
        opp_team_id: int | None,
        boundary: HistoryBoundary | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Return league-wide Defense-vs-Position (G/F/C) ranks for opp_team_id (1=toughest, 30=softest)."""
        if opp_team_id is None or (
            boundary is not None and (boundary.game_date < nba_today() or boundary.before_date < nba_today())
        ):
            return {}
        if boundary is not None or self._dvp_ranks_cache is None:
            rows = con.execute(
                """
                WITH recent_games AS (
                    SELECT
                        team_id AS opp_team_id,
                        game_id,
                        ROW_NUMBER() OVER (
                            PARTITION BY team_id
                            ORDER BY game_date DESC, game_id DESC
                        ) AS rn
                    FROM team_game_logs
                ),
                last10_games AS (
                    SELECT opp_team_id, game_id
                    FROM recent_games
                    WHERE rn <= 10
                ),
                per_game_pos AS (
                    SELECT
                        p.opp_team_id,
                        p.game_id,
                        COALESCE(pl.pos_group, 'UNK') AS pos_group,
                        SUM(COALESCE(p.pts, 0.0)) AS pos_pts,
                        SUM(COALESCE(p.reb, 0.0)) AS pos_reb,
                        SUM(COALESCE(p.ast, 0.0)) AS pos_ast
                    FROM player_game_logs p
                    JOIN last10_games lg
                      ON p.opp_team_id = lg.opp_team_id AND p.game_id = lg.game_id
                    LEFT JOIN players pl ON p.player_id = pl.player_id
                    WHERE COALESCE(pl.pos_group, 'UNK') IN ('G', 'F', 'C')
                    GROUP BY p.opp_team_id, p.game_id, COALESCE(pl.pos_group, 'UNK')
                ),
                team_pos_avg AS (
                    SELECT
                        opp_team_id,
                        pos_group,
                        AVG(pos_pts) AS avg_pts,
                        AVG(pos_reb) AS avg_reb,
                        AVG(pos_ast) AS avg_ast
                    FROM per_game_pos
                    GROUP BY opp_team_id, pos_group
                ),
                ranked AS (
                    SELECT
                        opp_team_id,
                        pos_group,
                        avg_pts,
                        avg_reb,
                        avg_ast,
                        RANK() OVER (PARTITION BY pos_group ORDER BY avg_pts ASC) AS pts_rank,
                        RANK() OVER (PARTITION BY pos_group ORDER BY avg_reb ASC) AS reb_rank,
                        RANK() OVER (PARTITION BY pos_group ORDER BY avg_ast ASC) AS ast_rank,
                        COUNT(*) OVER (PARTITION BY pos_group) AS team_cnt
                    FROM team_pos_avg
                )
                SELECT
                    opp_team_id, pos_group, avg_pts, pts_rank, avg_reb, reb_rank, avg_ast, ast_rank, team_cnt
                FROM ranked
                """
            ).fetchall()

            cache: dict[int, dict[str, dict[str, Any]]] = {}
            for tid, pg, pts_v, pts_r, reb_v, reb_r, ast_v, ast_r, t_cnt in rows:
                t_int = int(tid)
                pr = int(pts_r)
                total = max(1, int(t_cnt))
                if total >= 10:
                    grade = (
                        "FAVORABLE"
                        if pr >= round(0.73 * total)
                        else ("DIFICIL" if pr <= round(0.30 * total) else "NEUTRAL")
                    )
                else:
                    grade = "NEUTRAL"
                cache.setdefault(t_int, {})[str(pg)] = {
                    "pos_group": str(pg),
                    "pts_allowed": round(float(pts_v or 0.0), 1),
                    "pts_rank": pr,
                    "reb_allowed": round(float(reb_v or 0.0), 1),
                    "reb_rank": int(reb_r),
                    "ast_allowed": round(float(ast_v or 0.0), 1),
                    "ast_rank": int(ast_r),
                    "grade": grade,
                }
            if boundary is not None:
                return cache.get(int(opp_team_id), {})
            self._dvp_ranks_cache = cache

        return self._dvp_ranks_cache.get(int(opp_team_id), {})

    def _get_out_profile_by_id(
        self,
        con: duckdb.DuckDBPyConnection,
        player_id: int,
        boundary: HistoryBoundary | None = None,
    ) -> tuple[str, str, float, float, float]:
        """Return cached (full_name, pos_group, avg_min_15, avg_usg_15, avg_stocks_15) by player_id."""
        key = player_id, self._history_key(boundary)
        cached = self._out_profile_cache.get(key)
        if cached is not None:
            return cached
        row = con.execute(
            """
            WITH recent AS (
                SELECT player_name, min, COALESCE(usg_pct, 0.18) AS usg_pct,
                       COALESCE(stl, 0.0) + COALESCE(blk, 0.0) AS stocks
                FROM player_game_logs
                WHERE player_id = ?
                ORDER BY game_date DESC, game_id DESC
                LIMIT 15
            )
            SELECT
                MAX(r.player_name),
                COALESCE(MAX(p.pos_group), 'UNK'),
                AVG(r.min),
                AVG(r.usg_pct),
                AVG(r.stocks)
            FROM recent r
            LEFT JOIN players p ON p.player_id = ?
            """,
            [player_id, player_id],
        ).fetchall()[0]
        profile = (
            str(row[0] or ""),
            str(row[1] or "UNK"),
            float(row[2]) if row[2] is not None else 0.0,
            float(row[3]) if row[3] is not None else 0.18,
            float(row[4]) if row[4] is not None else 0.0,
        )
        self._out_profile_cache[key] = profile
        return profile

    def _get_wowy_for_pair_cached(
        self,
        con: duckdb.DuckDBPyConnection,
        player_id: int,
        team_id: int,
        primary_out_id: int,
        primary_out_name: str,
        boundary: HistoryBoundary | None = None,
    ) -> tuple[dict[str, float], WowyContext | None]:
        key = (player_id, team_id, primary_out_id, self._history_key(boundary))
        cached = self._wowy_cache.get(key)
        if cached is not None:
            return cached

        shrinkage_k = float(self.features_config.wowy.shrinkage_k)
        wowy_row = con.execute(
            """
            WITH played_star AS (
                SELECT DISTINCT game_id
                FROM player_game_logs
                WHERE player_id = ? AND team_id = ? AND COALESCE(min, 0) > 0
            ),
            hist AS (
                SELECT
                    CASE WHEN ps.game_id IS NULL THEN 1 ELSE 0 END AS star_out,
                    p.min,
                    p.pts,
                    p.reb,
                    p.ast,
                    COALESCE(p.usg_pct, 0.18) AS usg_pct,
                    CASE WHEN p.min > 0 THEN 36.0 * p.pts / p.min END AS pts_p36,
                    CASE WHEN p.min > 0 THEN 36.0 * p.reb / p.min END AS reb_p36,
                    CASE WHEN p.min > 0 THEN 36.0 * p.ast / p.min END AS ast_p36
                FROM player_game_logs p
                LEFT JOIN played_star ps ON p.game_id = ps.game_id
                WHERE p.player_id = ? AND p.team_id = ?
            )
            SELECT
                SUM(CASE WHEN star_out = 1 THEN 1 ELSE 0 END) AS n_out,
                SUM(CASE WHEN star_out = 0 THEN 1 ELSE 0 END) AS n_in,
                AVG(CASE WHEN star_out = 1 THEN min END) AS min_out,
                AVG(CASE WHEN star_out = 0 THEN min END) AS min_in,
                AVG(CASE WHEN star_out = 1 THEN pts END) AS pts_out,
                AVG(CASE WHEN star_out = 0 THEN pts END) AS pts_in,
                AVG(CASE WHEN star_out = 1 THEN reb END) AS reb_out,
                AVG(CASE WHEN star_out = 0 THEN reb END) AS reb_in,
                AVG(CASE WHEN star_out = 1 THEN ast END) AS ast_out,
                AVG(CASE WHEN star_out = 0 THEN ast END) AS ast_in,
                AVG(CASE WHEN star_out = 1 THEN usg_pct END) AS usg_out,
                AVG(CASE WHEN star_out = 0 THEN usg_pct END) AS usg_in,
                AVG(CASE WHEN star_out = 1 THEN pts_p36 END) AS pts_p36_out,
                AVG(CASE WHEN star_out = 0 THEN pts_p36 END) AS pts_p36_in,
                AVG(CASE WHEN star_out = 1 THEN reb_p36 END) AS reb_p36_out,
                AVG(CASE WHEN star_out = 0 THEN reb_p36 END) AS reb_p36_in,
                AVG(CASE WHEN star_out = 1 THEN ast_p36 END) AS ast_p36_out,
                AVG(CASE WHEN star_out = 0 THEN ast_p36 END) AS ast_p36_in
            FROM hist
            """,
            [primary_out_id, team_id, player_id, team_id],
        ).fetchall()[0]

        n_out = int(wowy_row[0] or 0)
        n_in = int(wowy_row[1] or 0)
        deltas: dict[str, float] = {
            "wowy_sample_games": 0.0,
            "wowy_delta_min": 0.0,
            "wowy_delta_usg": 0.0,
            "wowy_delta_pts_p36": 0.0,
            "wowy_delta_reb_p36": 0.0,
            "wowy_delta_ast_p36": 0.0,
        }
        wowy_ctx: WowyContext | None = None
        if n_out > 0 and n_in > 0:
            shrink = n_out / (n_out + shrinkage_k)
            raw_d_min = float(wowy_row[2] - wowy_row[3])
            raw_d_pts = float(wowy_row[4] - wowy_row[5])
            raw_d_reb = float(wowy_row[6] - wowy_row[7])
            raw_d_ast = float(wowy_row[8] - wowy_row[9])
            d_usg = float(wowy_row[10] - wowy_row[11])
            d_pts_p36 = float(wowy_row[12] - wowy_row[13])
            d_reb_p36 = float(wowy_row[14] - wowy_row[15])
            d_ast_p36 = float(wowy_row[16] - wowy_row[17])

            deltas["wowy_sample_games"] = float(n_out)
            deltas["wowy_delta_min"] = shrink * raw_d_min
            deltas["wowy_delta_usg"] = shrink * d_usg
            deltas["wowy_delta_pts_p36"] = shrink * d_pts_p36
            deltas["wowy_delta_reb_p36"] = shrink * d_reb_p36
            deltas["wowy_delta_ast_p36"] = shrink * d_ast_p36

            wowy_ctx = WowyContext(
                primary_out_player=primary_out_name,
                sample_games_without=n_out,
                sample_games_with=n_in,
                raw_delta_min=round(raw_d_min, 2),
                raw_delta_pts=round(raw_d_pts, 2),
                raw_delta_reb=round(raw_d_reb, 2),
                raw_delta_ast=round(raw_d_ast, 2),
                shrunk_delta_min=round(deltas["wowy_delta_min"], 2),
                shrunk_delta_pts_p36=round(deltas["wowy_delta_pts_p36"], 2),
            )

        self._wowy_cache[key] = (deltas, wowy_ctx)
        return deltas, wowy_ctx

    @staticmethod
    def _apply_team_minutes_budget(
        pred_mins: np.ndarray,
        target_total: float = 232.0,
        min_cap: float = 41.0,
    ) -> np.ndarray:
        """Redistribute missing rotation minutes upward when starters are OUT (never trims healthy stars)."""
        n = len(pred_mins)
        if n < 6:
            return pred_mins
        adjusted = pred_mins.astype(float).copy()
        raw_sum = float(adjusted.sum())
        # Only boost upward when absences leave the active rotation significantly short of ~232 min
        if raw_sum <= 0.0 or raw_sum >= 224.0:
            return adjusted

        # Cap target if roster is short (e.g. 6 active players max ~228 min)
        effective_target = min(target_total, n * 38.0)
        # Water-filling redistribution respecting individual max cap (41.0 min)
        for _ in range(4):
            diff = effective_target - float(adjusted.sum())
            if diff < 0.5:
                break
            headroom = np.maximum(0.0, min_cap - adjusted)
            if float(headroom.sum()) <= 1e-6:
                break
            weights = adjusted * headroom
            w_sum = float(weights.sum())
            if w_sum <= 1e-6:
                weights = headroom
                w_sum = float(weights.sum())
            adjusted = np.minimum(min_cap, adjusted + diff * (weights / w_sum))
        return np.clip(adjusted, 0.0, min_cap)

    def _predict_batch(
        self,
        rows: list[dict[str, float]],
        with_pts_shap: bool = False,
        top_k: int = 3,
        apply_team_minutes_budget: bool = False,
    ) -> tuple[list[StatProjection], list[list[ShapDriver]]]:
        """Vectorized batch inference for N players using raw NumPy arrays (zero pandas overhead)."""
        if not rows:
            return [], []

        n = len(rows)
        x1_np = np.empty((n, len(self.stage1_features)), dtype=np.float64)
        for i, r in enumerate(rows):
            for j, c in enumerate(self.stage1_features):
                v = r.get(c, np.nan)
                x1_np[i, j] = np.nan if v is None else float(v)

        min_booster = getattr(self.min_model, "booster_", None)
        raw_mins = (
            min_booster.predict(x1_np) if min_booster is not None else self.min_model.predict(x1_np)
        )
        pred_mins = np.clip(np.asarray(raw_mins, dtype=float), 0.0, 48.0)
        if apply_team_minutes_budget and getattr(self, "feature_contract", None) != FEATURE_CONTRACT:
            pred_mins = self._apply_team_minutes_budget(pred_mins)

        if getattr(self, "feature_contract", None) == FEATURE_CONTRACT:
            for row, minutes in zip(rows, pred_mins, strict=True):
                row["pred_min"] = float(minutes)

        s1_idx = {c: j for j, c in enumerate(self.stage1_features)}
        s2_idx = {c: j for j, c in enumerate(self.stage2_features)}
        x2_np = np.empty((n, len(self.stage2_features)), dtype=np.float64)
        for j, c in enumerate(self.stage2_features):
            if c == "pred_min":
                x2_np[:, j] = pred_mins
            elif c in s1_idx:
                x2_np[:, j] = x1_np[:, s1_idx[c]]
            else:
                x2_np[:, j] = np.nan

        stage2_preds: dict[str, np.ndarray] = {}
        for target in ["pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm"]:
            model = self.stage2_models.get(target)
            if model is not None:
                booster = getattr(model, "booster_", None)
                raw_pred = booster.predict(x2_np) if booster is not None else model.predict(x2_np)
                raw_arr = np.asarray(raw_pred, dtype=float)
                anchor_col = self.residual_anchors.get(target)
                if anchor_col and anchor_col in s2_idx:
                    anchor_vals = np.nan_to_num(x2_np[:, s2_idx[anchor_col]], nan=0.0)
                    raw_arr = raw_arr + anchor_vals
                stage2_preds[target] = np.clip(raw_arr, 0.0, None)
            else:
                stage2_preds[target] = np.zeros(n, dtype=float)

        projections: list[StatProjection] = []
        for i in range(n):
            p: dict[str, float] = {"min": round(float(pred_mins[i]), 2)}
            for target, arr in stage2_preds.items():
                p[target] = round(float(arr[i]), 2)
            p["pra"] = round(p["pts"] + p["reb"] + p["ast"], 2)
            p["pr"] = round(p["pts"] + p["reb"], 2)
            p["pa"] = round(p["pts"] + p["ast"], 2)
            p["ra"] = round(p["reb"] + p["ast"], 2)
            projections.append(StatProjection(**p))

        drivers_batch: list[list[ShapDriver]] = [[] for _ in range(n)]
        if with_pts_shap:
            pts_model = self.stage2_models.get("pts", self.min_model)
            is_s2 = pts_model is not self.min_model
            x_shap_np = x2_np if is_s2 else x1_np
            feature_names = self.stage2_features if is_s2 else self.stage1_features
            booster = getattr(pts_model, "booster_", None)
            contribs = np.asarray(
                booster.predict(x_shap_np, pred_contrib=True)
                if booster is not None
                else pts_model.predict(x_shap_np, pred_contrib=True)
            )
            for i in range(n):
                contrib = contribs[i, :-1]
                order = np.argsort(np.abs(contrib))[::-1][:top_k]
                row_drivers: list[ShapDriver] = []
                for idx in order:
                    col_i = int(idx)
                    fname = feature_names[col_i]
                    sv = float(contrib[col_i])
                    raw_val = x_shap_np[i, col_i]
                    val = None if np.isnan(raw_val) else round(float(raw_val), 4)
                    row_drivers.append(
                        ShapDriver(
                            feature=fname,
                            value=val,
                            shap_value=round(sv, 4),
                            direction="+" if sv >= 0 else "-",
                        )
                    )
                drivers_batch[i] = row_drivers

        return projections, drivers_batch

    def get_team_roster(
        self,
        team_id: int,
        limit: int = 10,
        con: duckdb.DuckDBPyConnection | None = None,
        *,
        boundary: HistoryBoundary | None = None,
    ) -> list[tuple[int, str, str, float]]:
        """Return cached (player_id, player_name, pos_group, ewma_min) for a team's active rotation."""
        roster_key = (team_id, limit, self._history_key(boundary))
        cached = self._roster_cache.get(roster_key)
        if cached is not None:
            return cached

        def _query(conn: duckdb.DuckDBPyConnection) -> list[tuple[int, str, str, float]]:
            raw_roster = conn.execute(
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
                    SELECT l.player_id, l.player_name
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
                        SUM(min * POWER(0.85, g_rn - 1)) / NULLIF(SUM(POWER(0.85, g_rn - 1)), 0) AS ewma_min
                    FROM recent_logs
                    WHERE g_rn <= 15
                    GROUP BY player_id, player_name
                )
                SELECT
                    w.player_id,
                    w.player_name,
                    COALESCE(pl.pos_group, 'UNK') AS pos_group,
                    COALESCE(w.ewma_min, 0.0) AS ewma_min
                FROM weighted w
                LEFT JOIN players pl ON w.player_id = pl.player_id
                ORDER BY w.ewma_min DESC
                LIMIT ?
                """,
                [team_id, team_id, team_id, limit],
            ).fetchall()
            return [
                (int(r[0]), str(r[1]), str(r[2]), round(float(r[3]), 1)) for r in raw_roster
            ]

        if con is not None:
            roster_rows = _query(con)
        else:
            with warehouse_history(
                self._connect, boundary, hide_positions=boundary is not None and boundary.game_date < nba_today(),
            ) as own_con:
                roster_rows = _query(own_con)
        self._roster_cache[roster_key] = roster_rows
        return roster_rows

    def simulate_team(
        self,
        team_id: int,
        opponent_team_id: int | None = None,
        out_player_ids: list[int] | None = None,
        opponent_out_player_ids: list[int] | None = None,
        is_back_to_back: bool = False,
        is_home: bool = True,
        limit: int = 10,
        *,
        include_shap: bool = True,
        include_base: bool = True,
        game_date: str | None = None,
        game_id: str | None = None,
        prediction_cutoff: datetime | None = None,
        injury_context: dict[str, Any] | None = None,
        source: str = "simulate_team",
        run_id: str | None = None,
        rotation_players: tuple[tuple[int, str], ...] | None = None,
        complete_rotation: bool = False,
        overtime_periods: int = 0,
    ) -> dict[str, Any]:
        """Ultra-fast vectorized batch boxscore simulation with in-memory feature & result caching."""
        out_id_set = set(out_player_ids or [])
        opp_out_id_set = set(opponent_out_player_ids or [])
        requested_out, requested_opp_out = sorted(out_id_set), sorted(opp_out_id_set)
        eff_date = (game_date or nba_today().isoformat())[:10]
        boundary = (
            HistoryBoundary.build(eff_date, prediction_cutoff)
            if game_date is not None or prediction_cutoff is not None else None
        )
        historical = boundary is not None and (
            boundary.game_date < nba_today() or boundary.before_date < nba_today()
        )
        live_injuries = not historical and source in {"props_board", "props_snapshot"}
        replay = historical or (prediction_cutoff is not None and not live_injuries)
        replay_injuries = replay and (prediction_cutoff is not None or injury_context is not None)
        unified = getattr(self, "feature_contract", None) == FEATURE_CONTRACT
        if not unified and (rotation_players is not None or complete_rotation or overtime_periods):
            raise ValueError("Explicit rotation and overtime require a versioned model.")
        if unified and complete_rotation and not rotation_players:
            raise ValueError("A complete allocation requires an explicit full rotation universe.")
        if unified and not replay:
            boundary = HistoryBoundary.build(eff_date, prediction_cutoff or datetime.now(UTC))
        if not replay and not unified:
            # Existing artifacts keep the original live feature readers until a
            # versioned contract has an evaluated candidate.
            boundary = None

        team_sim_key = (
            "team",
            int(team_id),
            int(opponent_team_id) if opponent_team_id is not None else None,
            tuple(sorted(out_id_set)),
            tuple(sorted(opp_out_id_set)),
            bool(is_home),
            bool(is_back_to_back),
            int(limit),
            bool(include_shap),
            bool(include_base),
            eff_date,
            self.model_version,
            self.data_version,
        )
        if unified or prediction_cutoff is not None or injury_context is not None or game_id is not None or run_id is not None:
            team_sim_key += (boundary, game_id, _canonical_json(injury_context), source, run_id)
        if replay:
            team_sim_key += (self._current_db_sig(),)
        if unified:
            team_sim_key += (rotation_players, complete_rotation, overtime_periods)
        cached_team_sim = self._sim_cache_get(team_sim_key)
        if cached_team_sim is not None:
            return cached_team_sim

        star_usg = float(self.features_config.rotation.star_usg_threshold)
        star_min = float(self.features_config.rotation.star_min_threshold)

        with warehouse_history(self._connect, boundary, hide_positions=historical) as con:
            if team_id in self._team_abbr_cache:
                team_abbr = self._team_abbr_cache[team_id]
            else:
                team_rows = con.execute(
                    "SELECT abbreviation FROM teams WHERE team_id = ?",
                    [team_id],
                ).fetchall()
                if not team_rows:
                    raise EntityResolutionError(f"No se encontró el equipo con team_id={team_id}.")
                team_abbr = str(team_rows[0][0])
                self._team_abbr_cache[team_id] = team_abbr

            opp_abbr = "AVG"
            if opponent_team_id is not None:
                if opponent_team_id in self._team_abbr_cache:
                    opp_abbr = self._team_abbr_cache[opponent_team_id]
                else:
                    opp_rows = con.execute(
                        "SELECT abbreviation FROM teams WHERE team_id = ?",
                        [opponent_team_id],
                    ).fetchall()
                    if not opp_rows:
                        raise EntityResolutionError(
                            f"No se encontró el equipo rival con team_id={opponent_team_id}."
                        )
                    opp_abbr = str(opp_rows[0][0])
                    self._team_abbr_cache[opponent_team_id] = opp_abbr

            roster_rows = self.get_team_roster(team_id=team_id, limit=limit, con=con, boundary=boundary)
            if unified and rotation_players is not None:
                roster_rows = [(pid, name, "UNK", 0.0) for pid, name in rotation_players]
            team_rest = self._team_rest_as_of(con, team_id, boundary) if historical else None
            if team_rest is not None:
                is_back_to_back = team_rest == 0
            if replay_injuries or unified:
                confirmed = confirmed_out_by_team(con, boundary)
                out_id_set = set(confirmed.get(team_abbr, {}))
                opp_out_id_set = set(confirmed.get(opp_abbr, {}))
                if unified and not live_injuries:
                    out_id_set.update(requested_out)
                    opp_out_id_set.update(requested_opp_out)
                injury_context = None

            # Precompute out player profiles once per team (cached by player_id)
            own_out_profiles: list[tuple[int, str, str, float, float]] = []
            for oid in out_id_set:
                name, pgrp, avg_m, avg_u, _ = self._get_out_profile_by_id(con, oid, boundary)
                if name:
                    own_out_profiles.append((oid, name, pgrp, avg_m, avg_u))

            opp_out_profiles: list[tuple[int, str, str, float, float, float]] = []
            for oid in opp_out_id_set:
                name, pgrp, avg_m, avg_u, avg_s = self._get_out_profile_by_id(con, oid, boundary)
                if name:
                    opp_out_profiles.append((oid, name, pgrp, avg_m, avg_u, avg_s))

            primary_own_out = (
                max(own_out_profiles, key=lambda x: x[3] * x[4]) if own_out_profiles else None
            )

            team_opp_defense: OpponentDefenseContext | None = None
            team_base_key = (team_id, opponent_team_id, is_home, limit, self._history_key(boundary))
            cached_team_base = None if unified else self._base_proj_cache.get(team_base_key)
            all_base_pids: list[int] = []
            all_base_rows: list[dict[str, float]] = []

            active_meta: list[tuple[int, str, str, float, WowyContext | None]] = []
            scenario_rows: list[dict[str, float]] = []
            out_entries: dict[int, dict[str, Any]] = {}

            for pid, pname, pgroup, ewma_min in roster_rows:
                rp = ResolvedPlayer(
                    player_id=pid,
                    full_name=pname,
                    team_id=team_id,
                    team_abbreviation=team_abbr,
                    pos_group=pgroup,
                )
                matchup_feats, opp_def_ctx = self._get_matchup_features_cached(
                    con,
                    team_id=team_id,
                    opp_team_id=opponent_team_id,
                    opp_abbr=opp_abbr,
                    pos_group=pgroup,
                    boundary=boundary,
                )
                if team_opp_defense is None:
                    team_opp_defense = opp_def_ctx

                player_feats = {} if unified else self._get_player_recent_features_cached(con, rp, boundary)
                base_row: dict[str, float] = {
                    **player_feats,
                    **matchup_feats,
                    "is_home": 1.0 if is_home else 0.0,
                    "rest_days": 1.0,
                    "is_back_to_back": 0.0,
                    "player_rest_days": float(player_feats.get("player_rest_days", 1.0)),
                    "is_returning_from_absence": float(
                        player_feats.get("is_returning_from_absence", 0.0)
                    ),
                    "games_in_last_7_days": 3.0,
                    "games_in_last_14_days": 6.0,
                    "road_trip_game_num": 0.0 if is_home else 1.0,
                    "missing_team_minutes": 0.0,
                    "missing_team_usage_pct": 0.0,
                    "star_teammate_out": 0.0,
                    "num_rotation_players_out": 0.0,
                    "missing_same_pos_minutes": 0.0,
                    "missing_same_pos_usage": 0.0,
                    "opp_missing_team_minutes": 0.0,
                    "opp_missing_team_usage_pct": 0.0,
                    "opp_star_out": 0.0,
                    "opp_missing_center_minutes": 0.0,
                    "opp_missing_def_stocks": 0.0,
                    "opp_missing_same_pos_minutes": 0.0,
                    "wowy_sample_games": 0.0,
                    "wowy_delta_min": 0.0,
                    "wowy_delta_usg": 0.0,
                    "wowy_delta_pts_p36": 0.0,
                    "wowy_delta_reb_p36": 0.0,
                    "wowy_delta_ast_p36": 0.0,
                }
                if cached_team_base is None:
                    all_base_pids.append(pid)
                    all_base_rows.append(base_row)

                if pid in out_id_set:
                    out_entries[pid] = {
                        "player_id": pid,
                        "player_name": pname,
                        "pos_group": pgroup,
                        "ewma_min": ewma_min,
                        "is_out": True,
                        "base": None,
                        "scenario": None,
                        "deltas": None,
                        "top_drivers": [],
                        "wowy": None,
                    }
                    continue

                # Compute own-team absence overrides directly from cached profiles
                wowy_overrides: dict[str, float] = {
                    "missing_team_minutes": 0.0,
                    "missing_team_usage_pct": 0.0,
                    "star_teammate_out": 0.0,
                    "num_rotation_players_out": 0.0,
                    "missing_same_pos_minutes": 0.0,
                    "missing_same_pos_usage": 0.0,
                    "wowy_sample_games": 0.0,
                    "wowy_delta_min": 0.0,
                    "wowy_delta_usg": 0.0,
                    "wowy_delta_pts_p36": 0.0,
                    "wowy_delta_reb_p36": 0.0,
                    "wowy_delta_ast_p36": 0.0,
                }
                wowy_ctx: WowyContext | None = None
                for oid, _oname, opgrp, avg_m, avg_u in own_out_profiles:
                    if oid == pid:
                        continue
                    wowy_overrides["missing_team_minutes"] += avg_m
                    wowy_overrides["missing_team_usage_pct"] += (avg_u * avg_m) / 240.0
                    wowy_overrides["num_rotation_players_out"] += 1.0
                    if avg_u >= star_usg or avg_m >= star_min:
                        wowy_overrides["star_teammate_out"] = 1.0
                    if opgrp == pgroup and pgroup != "UNK":
                        wowy_overrides["missing_same_pos_minutes"] += avg_m
                        wowy_overrides["missing_same_pos_usage"] += (avg_u * avg_m) / 240.0

                if primary_own_out is not None and primary_own_out[0] != pid:
                    pair_deltas, wowy_ctx = self._get_wowy_for_pair_cached(
                        con,
                        player_id=pid,
                        team_id=team_id,
                        primary_out_id=primary_own_out[0],
                        primary_out_name=primary_own_out[1],
                        boundary=boundary,
                    )
                    wowy_overrides.update(pair_deltas)

                # Compute opponent absence overrides directly from cached profiles
                opp_overrides: dict[str, float] = {
                    "opp_missing_team_minutes": 0.0,
                    "opp_missing_team_usage_pct": 0.0,
                    "opp_star_out": 0.0,
                    "opp_missing_center_minutes": 0.0,
                    "opp_missing_def_stocks": 0.0,
                    "opp_missing_same_pos_minutes": 0.0,
                }
                for _oid, _oname, opgrp, avg_m, avg_u, avg_s in opp_out_profiles:
                    opp_overrides["opp_missing_team_minutes"] += avg_m
                    opp_overrides["opp_missing_team_usage_pct"] += (avg_u * avg_m) / 240.0
                    opp_overrides["opp_missing_def_stocks"] += avg_s
                    if avg_u >= star_usg or avg_m >= star_min:
                        opp_overrides["opp_star_out"] = 1.0
                    if opgrp == "C":
                        opp_overrides["opp_missing_center_minutes"] += avg_m
                    if opgrp == pgroup and pgroup != "UNK":
                        opp_overrides["opp_missing_same_pos_minutes"] += avg_m

                scenario_row = dict(base_row)
                scenario_row.update(wowy_overrides)
                scenario_row.update(opp_overrides)
                scenario_row["is_back_to_back"] = 1.0 if is_back_to_back else 0.0
                scenario_row["rest_days"] = float(min(3, team_rest)) if team_rest is not None else (0.0 if is_back_to_back else 1.0)
                if is_back_to_back:
                    scenario_row["player_rest_days"] = 0.0
                    scenario_row["is_returning_from_absence"] = 0.0
                    scenario_row["games_in_last_7_days"] = 4.0

                active_meta.append((pid, pname, pgroup, ewma_min, wowy_ctx, player_feats))
                scenario_rows.append(scenario_row)

            opp_dvp_by_pos = (
                self._get_team_dvp_ranks_cached(con, opponent_team_id, boundary)
                if (include_base or include_shap)
                else {}
            )

        forecast = None
        if unified and roster_rows:
            names = tuple((pid, name) for pid, name, _, _ in roster_rows)
            hypothetical = None
            if not live_injuries and (requested_out or requested_opp_out):
                hypothetical = {team_id: requested_out}
                if opponent_team_id is not None:
                    hypothetical[opponent_team_id] = requested_opp_out
            context = self._scheduled_rotation_context(
                game_id, boundary, team_id, opponent_team_id, is_home, names, hypothetical,
            )
            options = RotationOptions(complete=complete_rotation, overtime_periods=overtime_periods)
            forecast = self.project_rotation(
                context, options, include_shap=include_shap,
                rest_override=0 if is_back_to_back and not live_injuries and team_rest is None else None,
            )
            if include_base:
                baseline = self.project_rotation(context, replace(options, neutral=True))
                cached_team_base = baseline.allocation.projections
            scenario_rows = [forecast.features.loc[row[0]].to_dict() for row in active_meta]
            scen_projs = [forecast.allocation.projections[row[0]] for row in active_meta]
            scen_drivers = [forecast.drivers[row[0]] for row in active_meta]
        else:
            if include_base and cached_team_base is None:
                new_base_projs, _ = self._predict_batch(
                    all_base_rows, with_pts_shap=False, apply_team_minutes_budget=True,
                )
                cached_team_base = dict(zip(all_base_pids, new_base_projs, strict=True))
                with self._cache_lock:
                    self._base_proj_cache[team_base_key] = cached_team_base
            scen_projs, scen_drivers = self._predict_batch(
                scenario_rows, with_pts_shap=include_shap, top_k=3, apply_team_minutes_budget=True,
            )

        active_entries: dict[int, dict[str, Any]] = {}
        for idx, (pid, pname, pgroup, ewma_min, wowy_ctx, pfeats) in enumerate(active_meta):
            base_proj = cached_team_base[pid] if (include_base and cached_team_base is not None) else None
            scen_proj = scen_projs[idx]
            deltas = (
                StatProjection(
                    **{
                        k: round(getattr(scen_proj, k) - getattr(base_proj, k), 2)
                        for k in ALL_STAT_KEYS
                    }
                )
                if base_proj is not None
                else None
            )
            if forecast:
                pfeats = forecast.features.loc[pid].to_dict()
            usg_val = pfeats.get("usg_pct_avg_10")
            active_entries[pid] = {
                "player_id": pid,
                "player_name": pname,
                "pos_group": pgroup,
                "ewma_min": ewma_min,
                "is_out": False,
                "min_trend_5_20": round(float(pfeats.get("min_trend_5_20", 0.0)), 1),
                "min_std_10": round(float(pfeats.get("min_std_10", 0.0)), 1),
                "is_returning": bool(float(pfeats.get("is_returning_from_absence", 0.0)) >= 1.0),
                "usg_pct_10": round(float(usg_val) * 100.0, 1) if usg_val is not None and not pd.isna(usg_val) else None,
                "base": base_proj,
                "scenario": scen_proj,
                "deltas": deltas,
                "top_drivers": scen_drivers[idx] if include_shap else [],
                "wowy": wowy_ctx,
            }

        # Preserve original roster ordering
        result_rows = [
            out_entries[pid] if pid in out_entries else active_entries[pid]
            for pid, _, _, _ in roster_rows
        ]

        if forecast:
            for entry in result_rows:
                pid = entry["player_id"]
                entry["minutes_context"] = forecast.player_minutes(pid)
                entry["wowy_analysis"] = forecast.wowy[pid]
                entry["wowy"] = None
                entry["scenario"] = forecast.allocation.projections[pid]
                entry["is_out"] = forecast.availability[pid] in {"confirmed_out", "hypothetical_out"}

        team_result = {
            "team_id": team_id,
            "team_abbreviation": team_abbr,
            "opponent_team_id": opponent_team_id,
            "opponent_abbreviation": opp_abbr,
            "is_home": is_home,
            "is_back_to_back": is_back_to_back,
            "opponent_defense": team_opp_defense,
            "opp_dvp_by_pos": opp_dvp_by_pos,
            "rows": result_rows,
            "rotation": {
                **forecast.allocation.summary(), "base_mode": "neutral_counterfactual",
                "projection_mode": "hypothetical" if (
                    (not live_injuries and (requested_out or requested_opp_out or team_rest is None and is_back_to_back))
                    or overtime_periods
                ) else "observed",
            } if forecast else None,
            "history_basis": "nba_date_approximation" if boundary is not None else "live",
            "injury_evidence": (
                "observed_plus_hypothetical" if forecast and not live_injuries and (requested_out or requested_opp_out)
                else "observed" if forecast else "confirmed_out_only" if replay_injuries else "scenario"
            ),
        }
        hypothetical_run = not live_injuries and bool(
            out_id_set or opp_out_id_set or is_back_to_back
        )
        if active_meta and not replay and not hypothetical_run and (
            not unified or (live_injuries and not overtime_periods and rotation_players is None)
        ):
            run_meta = self._persist_prediction_run(
                run_id=run_id or str(uuid.uuid4()),
                source=source,
                game_id=game_id,
                game_date_str=eff_date,
                team_id=team_id,
                opponent_team_id=opponent_team_id,
                prediction_cutoff=boundary.cutoff if unified else prediction_cutoff,
                generated_at=datetime.now(UTC),
                config_dict={
                    "is_home": bool(is_home),
                    "is_back_to_back": bool(is_back_to_back),
                    "limit": int(limit),
                    "include_shap": bool(include_shap),
                    "include_base": bool(include_base),
                    "out_player_ids": sorted(int(x) for x in out_id_set),
                    "opponent_out_player_ids": sorted(int(x) for x in opp_out_id_set),
                    "apply_team_minutes_budget": True,
                    "rotation_policy": ROTATION_POLICY if unified else None,
                    "history_basis": team_result["history_basis"],
                    "feature_contract": self.feature_contract if unified else "legacy-unversioned",
                },
                injury_context={"source": "archived_feature_context"} if unified else injury_context,
                player_entries=[
                    {
                        "player_id": int(pid),
                        "player_name": str(pname),
                        "team_abbreviation": team_abbr,
                        "opponent_abbreviation": opp_abbr,
                        "scenario": scen_projs[idx],
                        "base": (
                            cached_team_base[pid]
                            if (include_base and cached_team_base is not None)
                            else None
                        ),
                        "deltas": active_entries[pid]["deltas"],
                        "wowy": wowy_ctx,
                        "features": self._extract_model_features(
                            scenario_rows[idx], float(scen_projs[idx].min)
                        ),
                    }
                    for idx, (pid, pname, _pgroup, _ewma, wowy_ctx, _pfeats) in enumerate(
                        active_meta
                    )
                ],
            )
            self._remember_run_meta(team_result, run_meta)
        self._sim_cache_set(team_sim_key, team_result)
        return team_result
