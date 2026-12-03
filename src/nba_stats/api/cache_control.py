"""Process-local concurrency (single-flight), Odds API credit budget, and usage telemetry.

Scope & Guarantees:
- SingleFlightGroup, OddsCreditBudget, and UsageTelemetry operate in-memory within a single
  Cloud Run instance/process (matching maxScale=1). They do NOT coordinate across multiple
  revisions or parallel containers and reset on process restart / cold start.
- Never stores or exposes API keys, secrets, or private conversation transcripts.
"""

from __future__ import annotations

import re
import threading
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Any, TypeVar

T = TypeVar("T")

_QUERY_SECRET_RE = re.compile(
    r"(?i)([?&](?:apiKey|api_key|token|access_token|secret|key)=)([^&\s'\"\)\]]+)"
)


def sanitize_secret_text(text: str, *secrets: str | None) -> str:
    """Redact API keys/tokens from URLs and arbitrary error messages before logging/telemetry/responses."""
    out = _QUERY_SECRET_RE.sub(r"\1[REDACTED]", str(text))
    for secret in secrets:
        if secret and len(secret.strip()) >= 4:
            out = out.replace(secret.strip(), "[REDACTED]")
    return out


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat()


class SingleFlightTimeoutError(TimeoutError):
    """Raised when a follower times out waiting for an in-flight leader."""


class _InFlightCall:
    __slots__ = ("event", "exc", "result")

    def __init__(self) -> None:
        self.event = threading.Event()
        self.result: Any = None
        self.exc: BaseException | None = None


class SingleFlightGroup:
    """Coalesces concurrent calls with the same key into a single leader execution.

    Waiters share the leader's result or exception. Bounded by `wait_timeout_seconds`
    so a hung producer never blocks followers indefinitely.
    """

    def __init__(self, wait_timeout_seconds: float = 60.0) -> None:
        self._lock = threading.Lock()
        self._calls: dict[str, _InFlightCall] = {}
        self.wait_timeout_seconds = max(1.0, float(wait_timeout_seconds))
        self.deduplicated_count = 0

    def do(self, key: str, fn: Callable[[], T], *, on_dedup: Callable[[], None] | None = None) -> tuple[T, bool]:
        """Execute `fn` once per active `key`.

        Returns `(result, was_deduplicated)`.
        """
        with self._lock:
            existing = self._calls.get(key)
            if existing is not None:
                self.deduplicated_count += 1
                is_leader = False
                call = existing
            else:
                call = _InFlightCall()
                self._calls[key] = call
                is_leader = True

        if not is_leader:
            if on_dedup is not None:
                on_dedup()
            completed = call.event.wait(timeout=self.wait_timeout_seconds)
            if not completed:
                raise SingleFlightTimeoutError(
                    f"Single-flight wait timed out after {self.wait_timeout_seconds:.1f}s for key '{key}'"
                )
            if call.exc is not None:
                raise call.exc
            return call.result, True

        try:
            call.result = fn()
            return call.result, False
        except BaseException as exc:
            call.exc = exc
            raise
        finally:
            with self._lock:
                if self._calls.get(key) is call:
                    del self._calls[key]
            call.event.set()


@dataclass
class ProviderStats:
    requests: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    deduplicated: int = 0
    errors: int = 0
    timeouts: int = 0
    stale_served: int = 0
    rate_limited: int = 0
    total_latency_ms: float = 0.0
    last_updated_at: str | None = None
    last_error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        avg_ms = round(self.total_latency_ms / self.requests, 1) if self.requests > 0 else None
        return {
            "requests": self.requests,
            "cache_hits": self.cache_hits,
            "cache_misses": self.cache_misses,
            "deduplicated": self.deduplicated,
            "errors": self.errors,
            "timeouts": self.timeouts,
            "stale_served": self.stale_served,
            "rate_limited": self.rate_limited,
            "avg_latency_ms": avg_ms,
            "last_updated_at": self.last_updated_at,
            "last_error": self.last_error,
        }


@dataclass
class LLMUsageStats:
    calls: int = 0
    tool_calls: int = 0
    retries: int = 0
    fallbacks: int = 0
    timeouts: int = 0
    errors: int = 0
    total_duration_ms: float = 0.0
    calls_with_token_metadata: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    total_tokens: int = 0
    models_used: dict[str, int] = field(default_factory=dict)
    last_call_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        has_tokens = self.calls_with_token_metadata > 0
        avg_ms = round(self.total_duration_ms / self.calls, 1) if self.calls > 0 else None
        return {
            "calls": self.calls,
            "tool_calls": self.tool_calls,
            "retries": self.retries,
            "fallbacks": self.fallbacks,
            "timeouts": self.timeouts,
            "errors": self.errors,
            "avg_duration_ms": avg_ms,
            "calls_with_token_metadata": self.calls_with_token_metadata,
            "input_tokens": self.input_tokens if has_tokens else None,
            "output_tokens": self.output_tokens if has_tokens else None,
            "total_tokens": self.total_tokens if has_tokens else None,
            "models_used": dict(self.models_used),
            "last_call_at": self.last_call_at,
        }


@dataclass(frozen=True)
class OddsQuotaRequest:
    sequence: int
    started_at: datetime
    uncertain_total: int


class OddsCreditBudget:
    """Conservative, thread-safe tracker & guard for The Odds API quota headers.

    Uses real headers reported by The Odds API:
    - `x-requests-remaining`
    - `x-requests-used`
    - `x-requests-last`

    Does NOT invent plan limits, does NOT assume daily resets, and never exposes API keys.
    """

    def __init__(
        self,
        min_remaining: int = 25,
        hard_stop_enabled: bool = True,
        max_history: int = 50,
    ) -> None:
        self._lock = threading.Lock()
        self.min_remaining = max(0, int(min_remaining))
        self.hard_stop_enabled = bool(hard_stop_enabled)
        self.requests_remaining: int | None = None
        self.requests_used: int | None = None
        self.last_request_cost: int | None = None
        self.updated_at: str | None = None
        self.rejected_count: int = 0
        self.rate_limited_count: int = 0
        self._operations: deque[dict[str, Any]] = deque(maxlen=max_history)
        self._in_flight_reserved: int = 0
        self._uncertain_total = 0
        self._uncertain_confirmed = 0
        self._next_sequence = 0
        self._last_balance_sequence = 0
        self._last_provider_date: datetime | None = None
        self._quota_month: tuple[int, int] | None = None

    def begin_request(self) -> OddsQuotaRequest:
        """Record which uncertain charges predate this provider request."""
        with self._lock:
            self._next_sequence += 1
            return OddsQuotaRequest(self._next_sequence, datetime.now(UTC), self._uncertain_total)

    @property
    def _unreconciled_spend(self) -> int:
        return self._uncertain_total - self._uncertain_confirmed

    @staticmethod
    def _parse_int_header(headers: Any, key: str) -> int | None:
        if not headers:
            return None
        raw = headers.get(key)
        if raw is None:
            return None
        try:
            return int(float(str(raw).strip()))
        except (TypeError, ValueError):
            return None

    def _effective_remaining_locked(self) -> int | None:
        if self.requests_remaining is None:
            return None
        return max(0, self.requests_remaining - self._in_flight_reserved - self._unreconciled_spend)

    def _accept_balance(
        self, headers: Any, remaining: int | None, used: int | None, request: OddsQuotaRequest
    ) -> bool:
        if remaining is None or request.sequence <= self._last_balance_sequence:
            return False
        try:
            provider_date = parsedate_to_datetime(headers.get("Date") or headers.get("date")).astimezone(UTC)
        except (TypeError, ValueError):
            provider_date = None
        if provider_date and self._last_provider_date and provider_date < self._last_provider_date:
            return False
        observed_at = provider_date or request.started_at
        month = (observed_at.year, observed_at.month)
        used_decreased = used is not None and self.requests_used is not None and used < self.requests_used
        remaining_increased = self.requests_remaining is not None and remaining > self.requests_remaining
        # A reset needs evidence of a later provider month plus a lower counter.
        reset = provider_date is not None and self._quota_month is not None and month > self._quota_month and used_decreased
        if not reset and (used_decreased or remaining_increased):
            return False
        self.requests_remaining = remaining
        if used is not None:
            self.requests_used = used
        if self._quota_month is None or reset:
            self._quota_month = month
        if provider_date:
            self._last_provider_date = provider_date
        self._last_balance_sequence = request.sequence
        self._uncertain_confirmed = max(self._uncertain_confirmed, request.uncertain_total)
        return True

    def update_from_headers(
        self,
        headers: Any,
        *,
        operation: str = "odds_api",
        released_reservation: int = 0,
        request: OddsQuotaRequest | None = None,
    ) -> dict[str, int | None]:
        request = request or self.begin_request()
        rem = self._parse_int_header(headers, "x-requests-remaining")
        used = self._parse_int_header(headers, "x-requests-used")
        last_cost = self._parse_int_header(headers, "x-requests-last")
        now_iso = _utc_iso()
        with self._lock:
            if released_reservation > 0:
                self._in_flight_reserved = max(0, self._in_flight_reserved - released_reservation)
            accepted = self._accept_balance(headers, rem, used, request)
            if last_cost is not None:
                self.last_request_cost = last_cost
            if accepted or last_cost is not None:
                self.updated_at = now_iso
            self._operations.append(
                {
                    "at": now_iso,
                    "operation": operation,
                    "cost": last_cost,
                    "remaining": self.requests_remaining,
                    "used": self.requests_used,
                    "status": "ok",
                }
            )
            return {
                "requests_remaining": self.requests_remaining,
                "requests_used": self.requests_used,
                "last_request_cost": self.last_request_cost,
            }

    def reconcile_reservation(
        self,
        reserved_amount: int,
        *,
        headers: Any = None,
        consumed_uncertain: bool = True,
        operation: str = "odds_api",
        request: OddsQuotaRequest | None = None,
    ) -> dict[str, int | None]:
        """Release an in-flight reservation and reconcile actual or conservative uncertain spend.

        An accepted balance reconciles charges known before dispatch. With missing or stale
        headers, keep charging the reservation conservatively until a later balance confirms it.
        """
        amount = max(0, int(reserved_amount))
        request = request or self.begin_request()
        rem = self._parse_int_header(headers, "x-requests-remaining")
        used = self._parse_int_header(headers, "x-requests-used")
        last_cost = self._parse_int_header(headers, "x-requests-last")
        now_iso = _utc_iso()
        with self._lock:
            if amount > 0:
                self._in_flight_reserved = max(0, self._in_flight_reserved - amount)
            if self._accept_balance(headers, rem, used, request):
                self.updated_at = now_iso
            elif consumed_uncertain and amount > 0:
                inferred_spend = last_cost if last_cost is not None else amount
                self._uncertain_total += max(0, inferred_spend)
                self._operations.append(
                    {
                        "at": now_iso,
                        "operation": operation,
                        "cost": inferred_spend,
                        "remaining": self.requests_remaining,
                        "effective_remaining": self._effective_remaining_locked(),
                        "used": self.requests_used,
                        "status": "unreconciled_spend",
                    }
                )
            if last_cost is not None:
                self.last_request_cost = last_cost
                self.updated_at = now_iso
            return {
                "requests_remaining": self.requests_remaining,
                "effective_remaining": self._effective_remaining_locked(),
                "requests_used": self.requests_used,
                "last_request_cost": self.last_request_cost,
                "unreconciled_spend": self._unreconciled_spend,
            }

    def release_reservation(self, amount: int) -> None:
        if amount <= 0:
            return
        with self._lock:
            self._in_flight_reserved = max(0, self._in_flight_reserved - amount)

    def try_reserve(self, estimated_credits: int, *, operation: str) -> tuple[bool, str | None]:
        """Conservatively reserve estimated credits before issuing a paid call.

        When remaining credits are unknown (no headers received yet), allows the call
        and marks status as 'unknown' rather than inventing a limit.
        """
        cost = max(0, int(estimated_credits))
        with self._lock:
            if not self.hard_stop_enabled or cost == 0:
                return True, None
            if self.requests_remaining is None:
                # Unknown quota until first provider response; allow conservatively.
                self._in_flight_reserved += cost
                return True, None
            effective_remaining = self._effective_remaining_locked()
            assert effective_remaining is not None
            if effective_remaining - cost < self.min_remaining:
                self.rejected_count += 1
                reason = (
                    f"budget_protection: effective_remaining={effective_remaining}, "
                    f"estimated_cost={cost}, min_remaining={self.min_remaining}"
                )
                self._operations.append(
                    {
                        "at": _utc_iso(),
                        "operation": operation,
                        "cost": 0,
                        "remaining": self.requests_remaining,
                        "effective_remaining": effective_remaining,
                        "used": self.requests_used,
                        "status": "rejected_budget",
                        "reason": reason,
                    }
                )
                return False, reason
            self._in_flight_reserved += cost
            return True, None

    def record_rate_limited(self, operation: str) -> None:
        with self._lock:
            self.rate_limited_count += 1
            self._operations.append(
                {
                    "at": _utc_iso(),
                    "operation": operation,
                    "cost": 0,
                    "remaining": self.requests_remaining,
                    "used": self.requests_used,
                    "status": "rate_limited_429",
                }
            )

    def status_label(self) -> str:
        with self._lock:
            eff = self._effective_remaining_locked()
            if eff is None:
                return "unknown"
            if eff <= self.min_remaining:
                return "exhausted"
            if eff <= max(self.min_remaining * 2, self.min_remaining + 25):
                return "low"
            return "ok"

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            eff = self._effective_remaining_locked()
            if eff is None:
                status = "unknown"
            elif eff <= self.min_remaining:
                status = "exhausted"
            elif eff <= max(self.min_remaining * 2, self.min_remaining + 25):
                status = "low"
            else:
                status = "ok"
            return {
                "status": status,
                "requests_remaining": self.requests_remaining,
                "effective_remaining": eff,
                "requests_used": self.requests_used,
                "last_request_cost": self.last_request_cost,
                "updated_at": self.updated_at,
                "min_remaining_threshold": self.min_remaining,
                "hard_stop_enabled": self.hard_stop_enabled,
                "in_flight_reserved": self._in_flight_reserved,
                "unreconciled_spend": self._unreconciled_spend,
                "rejected_count": self.rejected_count,
                "rate_limited_count": self.rate_limited_count,
                "recent_operations": list(self._operations)[-15:],
            }


class UsageTelemetry:
    """In-memory operational metrics for external providers, caches, and LLM usage."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.started_at = _utc_iso()
        self._providers: dict[str, ProviderStats] = {}
        self._llm = LLMUsageStats()

    def _get_provider(self, provider: str) -> ProviderStats:
        stats = self._providers.get(provider)
        if stats is None:
            stats = ProviderStats()
            self._providers[provider] = stats
        return stats

    def record_cache_hit(self, provider: str) -> None:
        with self._lock:
            self._get_provider(provider).cache_hits += 1

    def record_cache_miss(self, provider: str) -> None:
        with self._lock:
            self._get_provider(provider).cache_misses += 1

    def record_deduplicated(self, provider: str) -> None:
        with self._lock:
            self._get_provider(provider).deduplicated += 1

    def record_stale_served(self, provider: str) -> None:
        with self._lock:
            self._get_provider(provider).stale_served += 1

    def record_request(
        self,
        provider: str,
        *,
        latency_ms: float = 0.0,
        ok: bool = True,
        timed_out: bool = False,
        rate_limited: bool = False,
        error: str | None = None,
    ) -> None:
        now_iso = _utc_iso()
        with self._lock:
            st = self._get_provider(provider)
            st.requests += 1
            st.total_latency_ms += max(0.0, float(latency_ms))
            if ok:
                st.last_updated_at = now_iso
            else:
                st.errors += 1
                if timed_out:
                    st.timeouts += 1
                if rate_limited:
                    st.rate_limited += 1
                if error:
                    st.last_error = sanitize_secret_text(str(error))[:200]

    def record_llm_turn(
        self,
        *,
        model: str | None = None,
        calls: int = 0,
        tool_calls: int = 0,
        retries: int = 0,
        fallback_used: bool = False,
        timed_out: bool = False,
        error: bool = False,
        duration_ms: float = 0.0,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        total_tokens: int | None = None,
        calls_with_token_metadata: int = 0,
    ) -> None:
        with self._lock:
            self._llm.calls += max(0, int(calls))
            self._llm.tool_calls += max(0, int(tool_calls))
            self._llm.retries += max(0, int(retries))
            if fallback_used:
                self._llm.fallbacks += 1
            if timed_out:
                self._llm.timeouts += 1
            if error:
                self._llm.errors += 1
            self._llm.total_duration_ms += max(0.0, float(duration_ms))
            if calls_with_token_metadata > 0:
                self._llm.calls_with_token_metadata += int(calls_with_token_metadata)
                if input_tokens is not None:
                    self._llm.input_tokens += int(input_tokens)
                if output_tokens is not None:
                    self._llm.output_tokens += int(output_tokens)
                if total_tokens is not None:
                    self._llm.total_tokens += int(total_tokens)
            if model:
                self._llm.models_used[model] = self._llm.models_used.get(model, 0) + max(1, int(calls))
            self._llm.last_call_at = _utc_iso()

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "metrics_scope": "in_memory_process",
                "started_at": self.started_at,
                "providers": {name: st.to_dict() for name, st in sorted(self._providers.items())},
                "llm": self._llm.to_dict(),
            }

    def reset(self) -> None:
        with self._lock:
            self.started_at = _utc_iso()
            self._providers.clear()
            self._llm = LLMUsageStats()


_GLOBAL_TELEMETRY = UsageTelemetry()


def get_usage_telemetry() -> UsageTelemetry:
    return _GLOBAL_TELEMETRY


def extract_llm_token_usage(ai_msg: Any) -> dict[str, int] | None:
    """Extract real token usage counts from a LangChain / Vertex AI message if present.

    Returns None when the SDK response does not expose real usage metadata
    (never invents or estimates token counts).
    """
    if ai_msg is None:
        return None

    def _as_int(val: Any) -> int | None:
        if val is None or isinstance(val, bool):
            return None
        try:
            iv = int(val)
            return iv if iv >= 0 else None
        except (TypeError, ValueError):
            return None

    usage = getattr(ai_msg, "usage_metadata", None)
    if isinstance(usage, dict):
        inp = _as_int(usage.get("input_tokens"))
        out = _as_int(usage.get("output_tokens"))
        tot = _as_int(usage.get("total_tokens"))
        if inp is not None or out is not None or tot is not None:
            if tot is None and inp is not None and out is not None:
                tot = inp + out
            return {
                "input_tokens": inp or 0,
                "output_tokens": out or 0,
                "total_tokens": tot if tot is not None else (inp or 0) + (out or 0),
            }

    resp_meta = getattr(ai_msg, "response_metadata", None)
    if isinstance(resp_meta, dict):
        meta_usage = resp_meta.get("usage_metadata") or resp_meta.get("token_usage")
        if isinstance(meta_usage, dict):
            inp = _as_int(
                meta_usage.get("prompt_token_count")
                or meta_usage.get("input_tokens")
                or meta_usage.get("prompt_tokens")
            )
            out = _as_int(
                meta_usage.get("candidates_token_count")
                or meta_usage.get("output_tokens")
                or meta_usage.get("completion_tokens")
            )
            tot = _as_int(
                meta_usage.get("total_token_count")
                or meta_usage.get("total_tokens")
            )
            if inp is not None or out is not None or tot is not None:
                if tot is None and inp is not None and out is not None:
                    tot = inp + out
                return {
                    "input_tokens": inp or 0,
                    "output_tokens": out or 0,
                    "total_tokens": tot if tot is not None else (inp or 0) + (out or 0),
                }
    return None
