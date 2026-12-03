"""Live NBA injury report fetcher (ESPN public feed) with single-flight, stale-if-error, and fingerprinting."""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import unicodedata
from datetime import UTC, datetime
from typing import Any

import requests

from nba_stats.api.cache_control import SingleFlightGroup, get_usage_telemetry

logger = logging.getLogger(__name__)

ESPN_INJURIES_URL = "https://site.api.espn.com/apis/site/v2/sports/basketball/nba/injuries"
CACHE_TTL_SECONDS = 10 * 60
ERROR_BACKOFF_SECONDS = 60

# Map ESPN team abbreviations to NBA stats standard abbreviations where they differ
ESPN_TO_NBA_ABBR: dict[str, str] = {
    "GS": "GSW",
    "NO": "NOP",
    "NY": "NYK",
    "SA": "SAS",
    "UTAH": "UTA",
    "WSH": "WAS",
}


_NAME_SUFFIXES = {"jr", "sr", "ii", "iii", "iv", "v"}
_FIRST_NAME_ALIASES: dict[str, str] = {
    "nic": "nicolas",
    "herb": "herbert",
    "cam": "cameron",
    "alex": "alexander",
    "moe": "moritz",
    "gg": "gregory",
    "nahshon": "bones",
    "svi": "sviatoslav",
}


def normalize_name(name: str) -> str:
    """Normalize player names across ESPN and NBA Stats (accents, punctuation, suffixes, aliases)."""
    nfkd = unicodedata.normalize("NFKD", name)
    cleaned = "".join(ch for ch in nfkd if not unicodedata.combining(ch))
    cleaned = cleaned.lower().replace(".", "").replace("'", "").replace("’", "").replace("-", " ")
    tokens = [t for t in cleaned.split() if t]
    while len(tokens) > 2 and tokens[-1] in _NAME_SUFFIXES:
        tokens.pop()
    if tokens and tokens[0] in _FIRST_NAME_ALIASES:
        tokens[0] = _FIRST_NAME_ALIASES[tokens[0]]
    return " ".join(tokens)


def classify_injury_status(raw_status: str) -> str | None:
    """Normalize ESPN injury status into 'OUT', 'DTD', or None."""
    s = raw_status.strip().lower()
    if not s:
        return None
    if any(k in s for k in ("out", "suspended", "suspension", "doubtful")):
        return "OUT"
    if any(k in s for k in ("day-to-day", "questionable", "probable", "gtd")):
        return "DTD"
    return None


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
    ) -> None:
        self.ttl_seconds = max(30, int(ttl_seconds))
        self.error_backoff_seconds = max(5, int(error_backoff_seconds))
        self._lock = threading.RLock()
        self._single_flight = SingleFlightGroup(wait_timeout_seconds=20.0)
        self._cache_ts: float = 0.0
        self._cache_payload: dict[str, Any] | None = None
        self._next_retry_at: float = 0.0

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
            updated_at = datetime.now(UTC).isoformat()
            try:
                raw = self._fetch_raw_json()
                latency_ms = (time.perf_counter() - t0) * 1000.0
                telemetry.record_request("espn_injuries", latency_ms=latency_ms, ok=True)

                by_name: dict[str, dict[str, str]] = {}
                by_team: dict[str, list[dict[str, str]]] = {}
                total_out = 0
                total_dtd = 0

                for team_block in raw.get("injuries") or []:
                    team_info = team_block.get("team") or {}
                    raw_abbr = str(team_info.get("abbreviation") or "").upper()
                    nba_abbr = ESPN_TO_NBA_ABBR.get(raw_abbr, raw_abbr)
                    entries: list[dict[str, str]] = []

                    for item in team_block.get("injuries") or []:
                        athlete = item.get("athlete") or {}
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
