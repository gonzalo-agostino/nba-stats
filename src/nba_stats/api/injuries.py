"""Live NBA injury report fetcher (ESPN public feed) with single-flight, stale-if-error, and fingerprinting."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import requests

from nba_stats.api.cache_control import SingleFlightGroup, get_usage_telemetry
from nba_stats.data.injury_history import (
    ESPN_TO_NBA_ABBR,
    append_injury_capture,
    build_error_capture,
    classify_injury_status,
    normalize_name,
    parse_injury_capture,
    publish_injury_availability,
    resolve_injury_players,
)
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import STORAGE_WRITE_LOCK, sanitize_error_message

logger = logging.getLogger(__name__)

ESPN_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
CACHE_TTL_SECONDS = 10 * 60
ERROR_BACKOFF_SECONDS = 60

def compute_injuries_fingerprint(by_name: dict[str, dict[str, str]]) -> str:
    """Deterministic fingerprint of current OUT/DTD statuses for cache invalidation."""
    if not by_name:
        return "empty"
    parts = sorted(f"{k}:{v.get('status', '')}" for k, v in by_name.items())
    return hashlib.sha256("|".join(parts).encode("utf-8")).hexdigest()[:16]


class InjuryService:
    """Fetches and caches current NBA injuries from ESPN's public API.

    Guarantees:
    - Single-flight coalescing prevents duplicate concurrent ESPN requests.
    - Transient errors NEVER overwrite a previously valid cached injury report (stale-if-error).
    - Empty/error fallback when no valid cache exists uses a short backoff (60s), never 10-15m.
    - Exposes a deterministic `fingerprint` so Props Board / simulations invalidate on status change.
    """

    def __init__(
        self,
        ttl_seconds: int = CACHE_TTL_SECONDS,
        error_backoff_seconds: int = ERROR_BACKOFF_SECONDS,
        duckdb_path: Path | None = None,
        history_storage_repo: str | None = None,
        on_history_commit: Callable[[], None] | None = None,
    ) -> None:
        self.ttl_seconds = max(30, int(ttl_seconds))
        self.error_backoff_seconds = max(5, int(error_backoff_seconds))
        self.duckdb_path = Path(duckdb_path) if duckdb_path is not None else None
        self.history_storage_repo = history_storage_repo
        self.on_history_commit = on_history_commit
        self._lock = threading.RLock()
        self._schema_lock = threading.Lock()
        self._schema_ready = False
        self._single_flight = SingleFlightGroup(wait_timeout_seconds=20.0)
        self._cache_ts: float = 0.0
        self._cache_payload: dict[str, Any] | None = None
        self._next_retry_at: float = 0.0

    def _persist_history_capture(
        self,
        capture: dict[str, Any],
        observations: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Persist an injury capture append-only without breaking live serving or creating empty remote DBs."""
        ordinals_by_name = {
            str(obs["player_name_norm"]): int(obs["observation_ordinal"])
            for obs in observations
            if obs.get("player_name_norm")
        }
        provenance: dict[str, Any] = {
            "capture_id": str(capture["capture_id"]),
            "observed_at": capture.get("observed_at"),
            "available_at": None,
            "completeness": capture.get("completeness"),
            "persisted": False,
            "availability_confirmed": False,
            "persistence_error": None,
            "observation_ordinals_by_name": ordinals_by_name,
        }
        if self.duckdb_path is None:
            provenance["capture_id"] = None
            return provenance
        if self.history_storage_repo is not None and not self.duckdb_path.exists():
            provenance["persistence_error"] = "local_db_unavailable_pending_recovery"
            return provenance
        try:
            with STORAGE_WRITE_LOCK:
                self.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
                with duckdb.connect(str(self.duckdb_path)) as con:
                    with self._schema_lock:
                        if not self._schema_ready:
                            init_schema(con)
                            self._schema_ready = True
                    con.begin()
                    try:
                        if observations:
                            resolve_injury_players(con, observations)
                        inserted = append_injury_capture(con, capture, observations)
                        con.commit()
                    except Exception:
                        con.rollback()
                        raise
                    provenance["persisted"] = True
                    if inserted:
                        try:
                            avail_ts = datetime.now(UTC)
                            stamped = publish_injury_availability(
                                con,
                                avail_ts,
                                capture_ids=[str(capture["capture_id"])],
                            )
                            if stamped > 0:
                                provenance["available_at"] = avail_ts
                                provenance["availability_confirmed"] = True
                        finally:
                            if self.on_history_commit is not None:
                                self.on_history_commit()
                        con.execute("CHECKPOINT")
                    else:
                        row = con.execute(
                            "SELECT available_at FROM injury_capture_availability WHERE capture_id = ?::UUID",
                            [str(capture["capture_id"])],
                        ).fetchone()
                        if row is not None and isinstance(row[0], datetime):
                            provenance["available_at"] = row[0].astimezone(UTC)
                            provenance["availability_confirmed"] = True
        except Exception as exc:  # noqa: BLE001
            err_text = sanitize_error_message(exc)
            provenance["persistence_error"] = err_text
            logger.warning(
                "Failed to persist injury history capture %s: %s",
                capture.get("capture_id"),
                err_text,
            )
        return provenance

    def _fetch_raw_json(self) -> dict[str, Any]:
        resp = requests.get(ESPN_INJURIES_URL, timeout=8)
        resp.raise_for_status()
        return resp.json()

    def cache_info(self) -> dict[str, Any]:
        with self._lock:
            now = time.monotonic()
            has_valid = self._cache_payload is not None and not self._cache_payload.get("fallback", False)
            age = round(max(0.0, now - self._cache_ts), 1) if self._cache_payload is not None else None
            return {
                "has_valid_cache": has_valid,
                "ttl_seconds": self.ttl_seconds,
                "age_seconds": age,
                "stale": bool(age is not None and age >= self.ttl_seconds),
                "fingerprint": (self._cache_payload or {}).get("fingerprint"),
                "updated_at": (self._cache_payload or {}).get("updated_at"),
            }

    def get_injuries(self, force_refresh: bool = False) -> dict[str, Any]:
        telemetry = get_usage_telemetry()
        now = time.monotonic()

        with self._lock:
            if not force_refresh and self._cache_payload is not None:
                age = max(0.0, now - self._cache_ts)
                is_valid = not bool(self._cache_payload.get("fallback", False))
                if is_valid and age < self.ttl_seconds:
                    telemetry.record_cache_hit("espn_injuries")
                    return {
                        **self._cache_payload,
                        "stale": False,
                        "freshness": "fresh",
                        "age_seconds": round(age, 1),
                    }
                if now < self._next_retry_at:
                    telemetry.record_stale_served("espn_injuries")
                    return {
                        **self._cache_payload,
                        "stale": True,
                        "freshness": "stale_if_error" if is_valid else "unavailable",
                        "age_seconds": round(age, 1),
                    }

        telemetry.record_cache_miss("espn_injuries")
        flight_key = "injuries:force" if force_refresh else "injuries:normal"

        def _refresh() -> dict[str, Any]:
            t0 = time.perf_counter()
            observed_at = datetime.now(UTC)
            updated_at = observed_at.isoformat()
            capture_id = str(uuid.uuid4())
            history_capture: dict[str, Any] | None = None
            history_observations: list[dict[str, Any]] = []
            try:
                raw = self._fetch_raw_json()
                observed_at = datetime.now(UTC)
                updated_at = observed_at.isoformat()
                latency_ms = (time.perf_counter() - t0) * 1000.0
                telemetry.record_request("espn_injuries", latency_ms=latency_ms, ok=True)

                if self.duckdb_path is not None:
                    history_capture, history_observations = parse_injury_capture(
                        raw,
                        capture_id=capture_id,
                        observed_at=observed_at,
                        storage_repo=self.history_storage_repo,
                    )

                by_name: dict[str, dict[str, str]] = {}
                by_team: dict[str, list[dict[str, str]]] = {}
                total_out = 0
                total_dtd = 0

                for team_block in raw.get("injuries") or []:
                    if not isinstance(team_block, dict):
                        continue
                    team_info = team_block.get("team") or {}
                    if not isinstance(team_info, dict):
                        team_info = {}
                    raw_abbr = str(team_info.get("abbreviation") or "").upper()
                    nba_abbr = ESPN_TO_NBA_ABBR.get(raw_abbr, raw_abbr)
                    entries: list[dict[str, str]] = []

                    team_items = team_block.get("injuries") or []
                    if not isinstance(team_items, list):
                        continue
                    for item in team_items:
                        if not isinstance(item, dict):
                            continue
                        athlete = item.get("athlete") or {}
                        if not isinstance(athlete, dict):
                            athlete = {}
                        full_name = str(athlete.get("displayName") or "").strip()
                        raw_status = str(item.get("status") or "").strip()
                        status = classify_injury_status(raw_status)
                        if not full_name or status is None:
                            continue

                        short_comment = str(item.get("shortComment") or raw_status).strip()
                        record = {
                            "player_name": full_name,
                            "status": status,
                            "raw_status": raw_status,
                            "comment": short_comment,
                        }
                        entries.append(record)
                        by_name[normalize_name(full_name)] = record
                        if status == "OUT":
                            total_out += 1
                        elif status == "DTD":
                            total_dtd += 1

                    if nba_abbr and entries:
                        by_team[nba_abbr] = entries

                history_provenance: dict[str, Any] | None = None
                if history_capture is not None:
                    history_provenance = self._persist_history_capture(
                        history_capture, history_observations
                    )

                payload = {
                    "updated_at": updated_at,
                    "by_team": by_team,
                    "by_name": by_name,
                    "total_out": total_out,
                    "total_dtd": total_dtd,
                    "fallback": False,
                    "stale": False,
                    "freshness": "fresh",
                    "age_seconds": 0.0,
                    "source": "espn_injuries",
                    "fingerprint": compute_injuries_fingerprint(by_name),
                    "history_provenance": history_provenance,
                }
                with self._lock:
                    self._cache_payload = payload
                    self._cache_ts = time.monotonic()
                    self._next_retry_at = 0.0
                return payload
            except Exception as exc:  # noqa: BLE001
                latency_ms = (time.perf_counter() - t0) * 1000.0
                is_timeout = isinstance(exc, requests.Timeout)
                telemetry.record_request(
                    "espn_injuries",
                    latency_ms=latency_ms,
                    ok=False,
                    timed_out=is_timeout,
                    error=str(exc),
                )
                logger.warning("Failed to fetch ESPN injuries feed: %s", exc)
                if self.duckdb_path is not None:
                    err_capture = build_error_capture(
                        capture_id=capture_id,
                        observed_at=datetime.now(UTC),
                        storage_repo=self.history_storage_repo,
                        timed_out=is_timeout,
                        error_message=sanitize_error_message(exc),
                    )
                    self._persist_history_capture(err_capture, [])
                err_now = time.monotonic()
                with self._lock:
                    self._next_retry_at = err_now + self.error_backoff_seconds
                    # Preserve previously valid cache on transient provider failure (stale-if-error)
                    if self._cache_payload is not None and not self._cache_payload.get("fallback", False):
                        age = round(max(0.0, err_now - self._cache_ts), 1)
                        telemetry.record_stale_served("espn_injuries")
                        return {
                            **self._cache_payload,
                            "stale": True,
                            "freshness": "stale_if_error",
                            "age_seconds": age,
                        }
                    empty_payload = {
                        "updated_at": updated_at,
                        "by_team": {},
                        "by_name": {},
                        "total_out": 0,
                        "total_dtd": 0,
                        "fallback": True,
                        "stale": True,
                        "freshness": "unavailable",
                        "age_seconds": 0.0,
                        "source": "espn_injuries_unavailable",
                        "fingerprint": "empty",
                    }
                    self._cache_payload = empty_payload
                    self._cache_ts = err_now
                    return empty_payload

        result, _dedup = self._single_flight.do(
            flight_key,
            _refresh,
            on_dedup=lambda: telemetry.record_deduplicated("espn_injuries"),
        )
        return result
