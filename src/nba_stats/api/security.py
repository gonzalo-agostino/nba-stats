"""Centralized API security: authentication, CORS policy, rate limiting, and concurrency guards.

Design notes:
- Stateless short-lived HS256 Bearer tokens signed with AUTH_TOKEN_SECRET (min 32 chars).
- Independent CRON_API_TOKEN (min 24 chars) for scheduled tasks (least privilege: operational endpoints only).
- Fail-closed by default in production: missing or weak secrets NEVER disable authentication.
- Explicit local development bypass requires BOTH APP_ENV in {development, dev, local, test}
  AND AUTH_BYPASS_LOCAL=true.
- Rate limiting and in-flight operation locks are stored in process memory (single-instance)
  with bounded key count and periodic expiration cleanup. On Cloud Run with multiple instances
  or container restarts, counters reset per instance.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal

from fastapi import HTTPException, Request, status

from nba_stats.api.client_contract import CLIENT_CONTRACT_HEADER
from nba_stats.config import Settings

logger = logging.getLogger(__name__)

LOCAL_DEV_ENVS = frozenset({"development", "dev", "local", "test"})
LOCAL_DEV_ORIGINS = (
    "http://localhost:5173",
    "http://127.0.0.1:5173",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
)
ALLOWED_CORS_METHODS = ["GET", "POST", "PATCH", "DELETE", "OPTIONS"]
ALLOWED_CORS_HEADERS = [
    "Authorization", "Content-Type", "X-Cron-Token", "Idempotency-Key", CLIENT_CONTRACT_HEADER
]

MIN_TOKEN_SECRET_LENGTH = 32
MIN_CRON_TOKEN_LENGTH = 24
MAX_TOKEN_LENGTH = 2048
MIN_PBKDF2_ITERATIONS = 100_000
MAX_PBKDF2_ITERATIONS = 2_000_000
MIN_PBKDF2_SALT_LENGTH = 16
SHA256_HEX_LENGTH = 64


@dataclass(frozen=True)
class AuthPrincipal:
    """Authenticated caller identity attached to protected requests."""

    subject: str
    role: Literal["user", "cron", "dev"]
    expires_at: str | None = None


def _b64url_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def hash_password(password: str, iterations: int = 210_000) -> str:
    """Generate a PBKDF2-SHA256 password hash suitable for AUTH_PASSWORD_HASH."""
    if not (MIN_PBKDF2_ITERATIONS <= iterations <= MAX_PBKDF2_ITERATIONS):
        raise ValueError(
            f"iterations must be between {MIN_PBKDF2_ITERATIONS} and {MAX_PBKDF2_ITERATIONS}"
        )
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
    return f"pbkdf2_sha256${iterations}${salt}${dk.hex()}"


def verify_password_hash(password: str, encoded_hash: str) -> bool:
    """Verify a plaintext password against a pbkdf2_sha256$<iters>$<salt>$<hex> hash."""
    parts = encoded_hash.strip().split("$")
    if len(parts) != 4 or parts[0] != "pbkdf2_sha256":
        return False
    try:
        iterations = int(parts[1])
        salt = parts[2]
        expected_hex = parts[3].lower()
    except ValueError:
        return False
    if not (MIN_PBKDF2_ITERATIONS <= iterations <= MAX_PBKDF2_ITERATIONS):
        return False
    if len(salt) < MIN_PBKDF2_SALT_LENGTH or len(expected_hex) != SHA256_HEX_LENGTH:
        return False
    try:
        bytes.fromhex(expected_hex)
    except ValueError:
        return False
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("ascii"), iterations)
    return hmac.compare_digest(dk.hex(), expected_hex)


def create_access_token(
    secret: str,
    ttl_minutes: int,
    subject: str = "owner",
    scope: str = "user",
) -> tuple[str, str, int]:
    """Create a short-lived HS256 signed Bearer token."""
    if len(secret) < MIN_TOKEN_SECRET_LENGTH:
        raise ValueError(f"AUTH_TOKEN_SECRET must be at least {MIN_TOKEN_SECRET_LENGTH} characters.")
    ttl_seconds = max(300, int(ttl_minutes) * 60)
    now = int(time.time())
    exp = now + ttl_seconds
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": subject,
        "scope": scope,
        "iat": now,
        "exp": exp,
    }
    header_b64 = _b64url_encode(json.dumps(header, separators=(",", ":")).encode("utf-8"))
    payload_b64 = _b64url_encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    token = f"{header_b64}.{payload_b64}.{_b64url_encode(sig)}"
    expires_at = datetime.fromtimestamp(exp, tz=UTC).isoformat()
    return token, expires_at, ttl_seconds


def verify_access_token(token: str, secret: str) -> AuthPrincipal | None:
    """Validate an HS256 Bearer token strictly and return its AuthPrincipal if valid and unexpired."""
    if (
        not token
        or not secret
        or len(token) > MAX_TOKEN_LENGTH
        or len(secret) < MIN_TOKEN_SECRET_LENGTH
    ):
        return None
    parts = token.split(".")
    if len(parts) != 3 or any(not p for p in parts):
        return None
    header_b64, payload_b64, sig_b64 = parts
    try:
        signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    except UnicodeEncodeError:
        return None
    expected_sig = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    try:
        provided_sig = _b64url_decode(sig_b64)
    except Exception:  # noqa: BLE001
        return None
    if not hmac.compare_digest(provided_sig, expected_sig):
        return None

    try:
        header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
        payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    except Exception:  # noqa: BLE001
        return None

    if not isinstance(header, dict) or not isinstance(payload, dict):
        return None
    if header.get("alg") != "HS256" or header.get("typ") != "JWT":
        return None

    exp = payload.get("exp")
    iat = payload.get("iat")
    if isinstance(exp, bool) or not isinstance(exp, (int, float)):
        return None
    if isinstance(iat, bool) or not isinstance(iat, (int, float)):
        return None

    now = time.time()
    if now >= float(exp) or float(exp) <= float(iat) or float(iat) > now + 60.0:
        return None

    scope = payload.get("scope")
    subject = payload.get("sub")
    if scope != "user" or not isinstance(subject, str) or not (1 <= len(subject.strip()) <= 128):
        return None

    expires_at = datetime.fromtimestamp(int(exp), tz=UTC).isoformat()
    return AuthPrincipal(subject=subject.strip(), role="user", expires_at=expires_at)


def resolve_cors_origins(cfg: Settings) -> list[str]:
    """Return explicitly allowed CORS origins (never wildcards)."""
    origins: list[str] = []
    seen: set[str] = set()

    def _add(origin: str) -> None:
        cleaned = origin.strip().rstrip("/")
        if not cleaned:
            return
        if "*" in cleaned:
            logger.warning("Ignoring wildcard CORS origin entry: %s", cleaned)
            return
        if not cleaned.startswith(("http://", "https://")):
            logger.warning("Ignoring invalid CORS origin (must include scheme): %s", cleaned)
            return
        if cleaned not in seen:
            seen.add(cleaned)
            origins.append(cleaned)

    if cfg.app_env.strip().lower() in LOCAL_DEV_ENVS:
        for local_origin in LOCAL_DEV_ORIGINS:
            _add(local_origin)

    for raw in (cfg.cors_origins or "").split(","):
        _add(raw)

    return origins


class AuthManager:
    """Centralized authentication validator enforcing fail-closed defaults in production."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.env = (settings.app_env or "production").strip().lower()
        self._is_local_env = self.env in LOCAL_DEV_ENVS

        if settings.auth_bypass_local and not self._is_local_env:
            logger.error(
                "AUTH_BYPASS_LOCAL=true is ignored because APP_ENV=%s is not a local dev environment.",
                self.env,
            )

        raw_secret = (settings.auth_token_secret or "").strip()
        if raw_secret and len(raw_secret) < MIN_TOKEN_SECRET_LENGTH:
            logger.error(
                "AUTH_TOKEN_SECRET is shorter than %d characters and will be treated as unconfigured.",
                MIN_TOKEN_SECRET_LENGTH,
            )

        raw_cron = (settings.cron_api_token or "").strip()
        if raw_cron and len(raw_cron) < MIN_CRON_TOKEN_LENGTH:
            logger.error(
                "CRON_API_TOKEN is shorter than %d characters and will be rejected.",
                MIN_CRON_TOKEN_LENGTH,
            )

        if not self.dev_bypass_active and not self.user_auth_configured:
            logger.warning(
                "Authentication is active (fail-closed) but AUTH_TOKEN_SECRET (min 32 chars) and/or "
                "AUTH_PASSWORD(_HASH) are not configured. Protected endpoints will reject requests."
            )

    @property
    def dev_bypass_active(self) -> bool:
        return bool(self._is_local_env and self.settings.auth_bypass_local)

    @property
    def auth_required(self) -> bool:
        return not self.dev_bypass_active

    @property
    def user_auth_configured(self) -> bool:
        secret = (self.settings.auth_token_secret or "").strip()
        has_secret = len(secret) >= MIN_TOKEN_SECRET_LENGTH
        has_password = bool(
            (self.settings.auth_password_hash or "").strip()
            or (self.settings.auth_password or "").strip()
        )
        return has_secret and has_password

    @property
    def cron_auth_configured(self) -> bool:
        return len((self.settings.cron_api_token or "").strip()) >= MIN_CRON_TOKEN_LENGTH

    def verify_login_password(self, password: str) -> bool:
        if not password:
            return False
        pw_hash = (self.settings.auth_password_hash or "").strip()
        if pw_hash:
            return verify_password_hash(password, pw_hash)
        pw_plain = (self.settings.auth_password or "").strip()
        if pw_plain:
            return hmac.compare_digest(password.encode("utf-8"), pw_plain.encode("utf-8"))
        return False

    def issue_user_token(self) -> tuple[str, str, int]:
        secret = (self.settings.auth_token_secret or "").strip()
        if len(secret) < MIN_TOKEN_SECRET_LENGTH:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Autenticación no configurada en el servidor.",
            )
        return create_access_token(
            secret=secret,
            ttl_minutes=self.settings.auth_token_ttl_minutes,
            subject="owner",
            scope="user",
        )

    def _extract_bearer(self, request: Request) -> str | None:
        auth_header = (request.headers.get("authorization") or "").strip()
        if not auth_header or len(auth_header) > MAX_TOKEN_LENGTH + 32:
            return None
        parts = auth_header.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        token = parts[1].strip()
        if not token or len(token) > MAX_TOKEN_LENGTH:
            return None
        return token

    def _matches_cron_token(self, candidate: str) -> bool:
        expected = (self.settings.cron_api_token or "").strip()
        if len(expected) < MIN_CRON_TOKEN_LENGTH or not candidate or len(candidate) > MAX_TOKEN_LENGTH:
            return False
        return hmac.compare_digest(candidate.encode("utf-8"), expected.encode("utf-8"))

    def resolve_optional_principal(self, request: Request) -> AuthPrincipal | None:
        if self.dev_bypass_active:
            return AuthPrincipal(subject="local-dev", role="dev", expires_at=None)

        cron_header = (request.headers.get("x-cron-token") or "").strip()
        if cron_header and self._matches_cron_token(cron_header):
            return AuthPrincipal(subject="scheduler", role="cron", expires_at=None)

        bearer = self._extract_bearer(request)
        if not bearer:
            return None
        if self._matches_cron_token(bearer):
            return AuthPrincipal(subject="scheduler", role="cron", expires_at=None)

        secret = (self.settings.auth_token_secret or "").strip()
        if len(secret) < MIN_TOKEN_SECRET_LENGTH:
            return None
        return verify_access_token(bearer, secret)

    def require_user(self, request: Request) -> AuthPrincipal:
        """FastAPI dependency: require an authenticated interactive user session."""
        if self.dev_bypass_active:
            return AuthPrincipal(subject="local-dev", role="dev", expires_at=None)

        cron_header = (request.headers.get("x-cron-token") or "").strip()
        bearer = self._extract_bearer(request)

        if cron_header or (bearer and self._matches_cron_token(bearer)):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="El token de tareas programadas no tiene permisos para este endpoint.",
            )

        if not bearer:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Autenticación requerida. Iniciá sesión para continuar.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        secret = (self.settings.auth_token_secret or "").strip()
        if len(secret) < MIN_TOKEN_SECRET_LENGTH:
            logger.error("Rejected request to %s: AUTH_TOKEN_SECRET is missing or too short.", request.url.path)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Autenticación no configurada en el servidor.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        principal = verify_access_token(bearer, secret)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sesión inválida o expirada. Volvé a iniciar sesión.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        if principal.role != "user":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tenés permisos para realizar esta acción.",
            )
        return principal

    def require_user_or_cron(self, request: Request) -> AuthPrincipal:
        """FastAPI dependency: require either a user session or the independent CRON_API_TOKEN."""
        if self.dev_bypass_active:
            return AuthPrincipal(subject="local-dev", role="dev", expires_at=None)

        cron_header = (request.headers.get("x-cron-token") or "").strip()
        if cron_header:
            if self._matches_cron_token(cron_header):
                return AuthPrincipal(subject="scheduler", role="cron", expires_at=None)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Credenciales de automatización inválidas.",
            )

        bearer = self._extract_bearer(request)
        if not bearer:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Autenticación requerida. Iniciá sesión para continuar.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        if self._matches_cron_token(bearer):
            return AuthPrincipal(subject="scheduler", role="cron", expires_at=None)

        secret = (self.settings.auth_token_secret or "").strip()
        if len(secret) < MIN_TOKEN_SECRET_LENGTH:
            logger.error("Rejected request to %s: AUTH_TOKEN_SECRET is missing or too short.", request.url.path)
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Autenticación no configurada en el servidor.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        principal = verify_access_token(bearer, secret)
        if principal is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sesión inválida o expirada. Volvé a iniciar sesión.",
                headers={"WWW-Authenticate": "Bearer"},
            )
        return principal


def get_client_ip(request: Request, trust_proxy_headers: bool = True) -> str:
    """Resolve client IP safely behind Google Cloud Run (GFE).

    Google Cloud Run's load balancer appends the true client IP as the rightmost hop
    of X-Forwarded-For, so taking the rightmost entry prevents clients from spoofing
    arbitrary leading X-Forwarded-For values to bypass rate limits.
    """
    if trust_proxy_headers:
        xff = (request.headers.get("x-forwarded-for") or "").strip()
        if xff:
            hops = [h.strip() for h in xff.split(",") if h.strip()]
            if hops:
                return hops[-1]
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


class InMemoryRateLimiter:
    """Bounded, thread-safe sliding-window rate limiter stored in process memory."""

    def __init__(
        self,
        enabled: bool = True,
        max_keys: int = 10_000,
        cleanup_interval_seconds: float = 60.0,
        trust_proxy_headers: bool = True,
    ) -> None:
        self.enabled = enabled
        self.max_keys = max(100, int(max_keys))
        self.cleanup_interval_seconds = max(1.0, float(cleanup_interval_seconds))
        self.trust_proxy_headers = trust_proxy_headers
        self._lock = threading.Lock()
        self._events: dict[tuple[str, str], tuple[int, deque[float]]] = {}
        self._last_cleanup = time.monotonic()

    def _cleanup_unlocked(self, now: float) -> int:
        removed = 0
        stale_keys: list[tuple[str, str]] = []
        for key, (win_sec, q) in self._events.items():
            cutoff = now - float(win_sec)
            while q and q[0] <= cutoff:
                q.popleft()
            if not q:
                stale_keys.append(key)
        for key in stale_keys:
            del self._events[key]
            removed += 1
        # Hard cap to prevent unbounded memory growth under distributed IP floods
        if len(self._events) > self.max_keys:
            overflow = len(self._events) - self.max_keys
            oldest_keys = sorted(
                self._events.keys(),
                key=lambda k: self._events[k][1][-1] if self._events[k][1] else 0.0,
            )[:overflow]
            for key in oldest_keys:
                del self._events[key]
                removed += 1
        self._last_cleanup = now
        return removed

    def cleanup_expired(self, now: float | None = None) -> int:
        """Purge expired rate-limit entries and return count of removed keys."""
        ts = time.monotonic() if now is None else now
        with self._lock:
            return self._cleanup_unlocked(ts)

    def check(self, bucket: str, client_key: str, max_requests: int, window_seconds: int) -> None:
        if not self.enabled:
            return
        now = time.monotonic()
        cutoff = now - float(window_seconds)
        key = (bucket, client_key)
        with self._lock:
            if (
                now - self._last_cleanup >= self.cleanup_interval_seconds
                or len(self._events) >= self.max_keys
            ):
                self._cleanup_unlocked(now)

            entry = self._events.get(key)
            if entry is None:
                q: deque[float] = deque()
                self._events[key] = (window_seconds, q)
            else:
                _, q = entry
            while q and q[0] <= cutoff:
                q.popleft()
            if len(q) >= max_requests:
                retry_after = max(1, int(window_seconds - (now - q[0])) + 1)
                raise HTTPException(
                    status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                    detail="Demasiadas solicitudes. Esperá unos segundos antes de reintentar.",
                    headers={"Retry-After": str(retry_after)},
                )
            q.append(now)

    def dependency(
        self,
        bucket: str,
        max_requests: int,
        window_seconds: int,
    ) -> Callable[[Request], None]:
        """Return a FastAPI dependency enforcing the specified rate limit."""

        def _enforce(request: Request) -> None:
            self.check(
                bucket=bucket,
                client_key=get_client_ip(request, trust_proxy_headers=self.trust_proxy_headers),
                max_requests=max_requests,
                window_seconds=window_seconds,
            )

        return _enforce


class InFlightOperationGuard:
    """Prevents concurrent duplicate executions of expensive operations (sync, snapshot, grade)."""

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._meta_lock = threading.Lock()

    def _get_lock(self, op_name: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._locks.get(op_name)
            if lock is None:
                lock = threading.Lock()
                self._locks[op_name] = lock
            return lock

    @contextmanager
    def acquire(self, op_name: str, conflict_detail: str) -> Iterator[None]:
        lock = self._get_lock(op_name)
        acquired = lock.acquire(blocking=False)
        if not acquired:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail=conflict_detail,
            )
        try:
            yield
        finally:
            lock.release()
