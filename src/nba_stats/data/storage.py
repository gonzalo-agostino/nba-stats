"""Reliable DuckDB + Hugging Face Dataset persistence, snapshot, and recovery engine (Fase 0.4).

Lock Ordering (strict partial order — deadlock-free):
    1. InFlightOperationGuard (API endpoint level)
    2. StorageManager._sync_lock (serializes remote pull/push network operations)
    3. STORAGE_WRITE_LOCK (serializes local DuckDB mutations, migrations, and brief snapshot capture)
    4. StorageManager._state_lock (leaf lock protecting in-memory persistence state metadata)

Key invariants:
- STORAGE_WRITE_LOCK is NEVER held across network I/O (HF downloads or uploads).
- DuckDB read-only queries are NOT blocked during network transfers.
- Local generation counters ensure that a write committed while generation N is uploading
  keeps the store in DIRTY state after upload N finishes (synced_generation = N < local_generation = N+1).
- Remote publishing uses atomic multi-file commits (nba.duckdb + nba.duckdb.manifest.json)
  with Optimistic Concurrency Control (`parent_commit`) whenever supported by the backend.
- Startup recovery NEVER creates a silent empty authoritative DB when remote recovery fails.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import re
import shutil
import tempfile
import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol

import duckdb

from nba_stats.config import Settings
from nba_stats.data.injury_history import recover_injury_history
from nba_stats.data.migrations import MIGRATIONS, run_migrations
from nba_stats.data.odds_history import recover_observations
from nba_stats.data.prediction_history import recover_prediction_history
from nba_stats.data.schema import init_schema
from nba_stats.data.temporal_integrity import recover_paper_trading_exclusions

logger = logging.getLogger(__name__)

# Process-wide lock serializing local DuckDB writes, migrations, and snapshot capture.
# Shared/aliased with PAPER_TRADING_WRITE_LOCK so all writers participate in one hierarchy.
STORAGE_WRITE_LOCK = threading.RLock()

REMOTE_DB_PATH = "data/warehouse/nba.duckdb"
REMOTE_MANIFEST_PATH = "data/warehouse/nba.duckdb.manifest.json"
MANIFEST_FORMAT_VERSION = 1

CRITICAL_TABLES: tuple[str, ...] = (
    "tracked_picks",
    "tracked_parlays",
    "grading_audit_log",
    "schema_migrations",
    "odds_observations",
    "odds_capture_availability",
    "injury_captures",
    "injury_observations",
    "injury_capture_availability",
    "prediction_runs",
    "prediction_snapshots",
    "prediction_market_bindings",
    "prediction_run_availability",
    "paper_trading_exclusions",
)
ALL_COUNTED_TABLES: tuple[str, ...] = (
    "tracked_picks",
    "tracked_parlays",
    "grading_audit_log",
    "schema_migrations",
    "games",
    "player_game_logs",
    "prop_lines",
    "prop_line_provenance",
    "game_odds",
    "odds_observations",
    "odds_capture_availability",
    "injury_captures",
    "injury_observations",
    "injury_capture_availability",
    "prediction_runs",
    "prediction_snapshots",
    "prediction_market_bindings",
    "prediction_run_availability",
    "paper_trading_exclusions",
)
REQUIRED_CORE_TABLES: frozenset[str] = frozenset(
    {
        "teams",
        "players",
        "games",
        "team_game_logs",
        "player_game_logs",
        "tracked_picks",
        "tracked_parlays",
        "grading_audit_log",
    }
)

_TOKEN_REDACT_RE = re.compile(r"(hf_[A-Za-z0-9]{6,}|Bearer\s+[A-Za-z0-9._-]+)", re.IGNORECASE)
_PATH_REDACT_RE = re.compile(r"([A-Za-z]:\\[^\s'\"]+|/(?:home|tmp|var|app|Users)/[^\s'\"]+)")


def sanitize_error_message(exc: Exception | str, max_len: int = 240) -> str:
    """Redact potential tokens and local filesystem paths from error messages."""
    text = str(exc or "").strip()
    text = _TOKEN_REDACT_RE.sub("[REDACTED]", text)
    text = _PATH_REDACT_RE.sub("[PATH]", text)
    text = re.sub(r"\s+", " ", text)
    if len(text) > max_len:
        text = text[: max_len - 3] + "..."
    return text or "unknown_storage_error"


def compute_file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Compute hex SHA-256 digest of a file using streaming reads."""
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


# ---------------------------------------------------------------------------
# Persistence State Machine & Exceptions
# ---------------------------------------------------------------------------


class PersistenceState(StrEnum):
    CLEAN = "CLEAN"
    DIRTY = "DIRTY"
    SYNCING = "SYNCING"
    SYNCED = "SYNCED"
    ERROR = "ERROR"
    CONFLICT = "CONFLICT"
    RECOVERY_REQUIRED = "RECOVERY_REQUIRED"


class StorageError(RuntimeError):
    """Base error for storage reliability operations."""


class StorageTransientError(StorageError):
    """Retryable network, timeout, HTTP 429, or HTTP 5xx remote error."""


class StorageAuthError(StorageError):
    """Permanent authentication/authorization error (HTTP 401/403) — never retried."""


class StorageConflictError(StorageError):
    """Optimistic concurrency conflict (HTTP 412 / parent_commit mismatch) — never overwritten."""

    def __init__(
        self,
        message: str,
        *,
        expected_commit: str | None = None,
        actual_commit: str | None = None,
    ) -> None:
        super().__init__(message)
        self.expected_commit = expected_commit
        self.actual_commit = actual_commit


class StorageCorruptionError(StorageError):
    """Downloaded or generated DuckDB file failed checksum, open, or schema integrity checks."""


class StorageWriteDisabledError(StorageError):
    """Writes are blocked because storage is in read-only, canary, or recovery-required mode."""


class StorageAmbiguousCommitError(StorageTransientError):
    """Remote commit outcome was ambiguous (e.g. response dropped after server may have committed)."""


# ---------------------------------------------------------------------------
# Manifest & Snapshot Models
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class StorageManifest:
    """Metadata manifest published atomically alongside data/warehouse/nba.duckdb."""

    format_version: int
    timestamp_utc: str
    snapshot_id: str
    sha256: str
    size_bytes: int
    schema_version: str | None
    applied_migrations: list[str]
    parent_commit: str | None
    record_counts: dict[str, int]
    writer_id: str
    local_generation: int

    def to_json_bytes(self) -> bytes:
        return json.dumps(asdict(self), indent=2, sort_keys=True).encode("utf-8")

    @classmethod
    def from_json_bytes(cls, raw: bytes) -> StorageManifest:
        try:
            data = json.loads(raw.decode("utf-8"))
        except Exception as exc:
            raise StorageCorruptionError("Manifiesto remoto corrupto o JSON inválido.") from exc
        if not isinstance(data, dict):
            raise StorageCorruptionError("Manifiesto remoto inválido (no es un objeto JSON).")
        required = ("format_version", "snapshot_id", "sha256", "size_bytes")
        for key in required:
            if key not in data:
                raise StorageCorruptionError(f"Manifiesto remoto incompleto: falta '{key}'.")
        return cls(
            format_version=int(data["format_version"]),
            timestamp_utc=str(data.get("timestamp_utc") or ""),
            snapshot_id=str(data["snapshot_id"]),
            sha256=str(data["sha256"]).lower().strip(),
            size_bytes=int(data["size_bytes"]),
            schema_version=str(data["schema_version"]) if data.get("schema_version") else None,
            applied_migrations=[str(m) for m in (data.get("applied_migrations") or [])],
            parent_commit=str(data["parent_commit"]) if data.get("parent_commit") else None,
            record_counts={
                str(k): int(v) for k, v in (data.get("record_counts") or {}).items()
            },
            writer_id=str(data.get("writer_id") or "unknown"),
            local_generation=int(data.get("local_generation") or 0),
        )


@dataclass(frozen=True)
class SnapshotArtifact:
    """Immutable, verified temporary snapshot of nba.duckdb ready for upload."""

    snapshot_id: str
    path: Path
    sha256: str
    size_bytes: int
    schema_version: str | None
    applied_migrations: list[str]
    record_counts: dict[str, int]
    local_generation: int
    capture_duration_ms: float
    checksum_duration_ms: float


@dataclass(frozen=True)
class SyncResult:
    """Outcome of a remote synchronization attempt."""

    durable: bool
    status: str  # SYNCED | SKIPPED_UNCHANGED | LOCAL_ONLY | CONFLICT | ERROR | WRITE_DISABLED
    state: PersistenceState
    operation_id: str
    local_generation: int
    synced_generation: int
    remote_commit_sha: str | None = None
    snapshot_id: str | None = None
    sha256: str | None = None
    size_bytes: int | None = None
    duration_ms: float = 0.0
    attempts: int = 0
    error: str | None = None
    conflict_detected: bool = False

    def to_api_dict(self) -> dict[str, Any]:
        mode = (
            "remote_confirmed"
            if self.status in ("SYNCED", "SKIPPED_UNCHANGED")
            else ("local_only" if self.status == "LOCAL_ONLY" else "ephemeral_only")
        )
        return {
            "durable": self.durable,
            "mode": mode,
            "status": self.status,
            "state": self.state.value,
            "operation_id": self.operation_id,
            "local_generation": self.local_generation,
            "synced_generation": self.synced_generation,
            "remote_commit_sha": self.remote_commit_sha,
            "conflict_detected": self.conflict_detected,
            "error": self.error,
        }


@dataclass(frozen=True)
class StartupRecoveryResult:
    """Structured result of startup recovery."""

    ok: bool
    recovery_status: str  # OK | LOCAL_ONLY | BOOTSTRAP_EMPTY | DEGRADED_READ_ONLY | FAILED
    state: PersistenceState
    writes_enabled: bool
    remote_commit_sha: str | None = None
    manifest_present: bool = False
    applied_migrations: list[str] = field(default_factory=list)
    migrations_persisted: bool = False
    error: str | None = None


# ---------------------------------------------------------------------------
# DuckDB Snapshot & Validation Helpers
# ---------------------------------------------------------------------------


def inspect_duckdb_file(
    db_path: Path,
    *,
    require_core_tables: bool = True,
) -> tuple[str | None, list[str], dict[str, int]]:
    """Open a DuckDB file read-only to verify integrity, schema, migrations, and critical counts."""
    if not db_path.exists():
        raise StorageCorruptionError("Archivo DuckDB inexistente.")
    size = db_path.stat().st_size
    if size <= 0:
        raise StorageCorruptionError("Archivo DuckDB vacío (0 bytes).")

    try:
        with duckdb.connect(str(db_path), read_only=True) as con:
            tables = {
                str(r[0]).lower()
                for r in con.execute(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'main'"
                ).fetchall()
            }
            if require_core_tables:
                missing = REQUIRED_CORE_TABLES - tables
                if missing:
                    # Allow legacy DBs before Phase 0.2 (missing grading_audit_log) during startup pull
                    legacy_allowed = {"grading_audit_log"}
                    truly_missing = missing - legacy_allowed
                    if truly_missing:
                        raise StorageCorruptionError(
                            f"Esquema DuckDB incompleto; faltan tablas: {sorted(truly_missing)}"
                        )

            applied_migrations: list[str] = []
            if "schema_migrations" in tables:
                mrows = con.execute(
                    "SELECT version FROM schema_migrations ORDER BY version ASC"
                ).fetchall()
                applied_migrations = [str(r[0]) for r in mrows]
            schema_version = applied_migrations[-1] if applied_migrations else None

            counts: dict[str, int] = {}
            for tbl in ALL_COUNTED_TABLES:
                if tbl in tables:
                    row = con.execute(f"SELECT COUNT(*) FROM {tbl}").fetchone()
                    counts[tbl] = int(row[0]) if row else 0
                else:
                    counts[tbl] = 0
            return schema_version, applied_migrations, counts
    except StorageCorruptionError:
        raise
    except duckdb.Error as exc:
        raise StorageCorruptionError(f"DuckDB corrupto o ilegible: {sanitize_error_message(exc)}") from exc


def create_consistent_snapshot(
    db_path: Path,
    dest_dir: Path,
    *,
    local_generation: int = 0,
    get_generation: Callable[[], int] | None = None,
) -> SnapshotArtifact:
    """Create a verified, immutable snapshot of `db_path` safely coordinated with writers.

    1. Acquires STORAGE_WRITE_LOCK briefly.
    2. Reads `local_generation` (via `get_generation` if provided) under STORAGE_WRITE_LOCK.
    3. Executes FORCE CHECKPOINT and closes the connection cleanly.
    4. Copies the checkpointed DB file to an immutable temp file in `dest_dir`.
    5. Releases STORAGE_WRITE_LOCK before validation and SHA-256 hashing.
    """
    if not db_path.exists():
        raise StorageCorruptionError("No existe archivo DuckDB local para generar snapshot.")

    snapshot_id = f"snap_{datetime.now(UTC).strftime('%Y%m%dT%H%M%SZ')}_{uuid.uuid4().hex[:8]}"
    snap_path = dest_dir / f"{snapshot_id}.duckdb"

    t0 = time.perf_counter()
    with STORAGE_WRITE_LOCK:
        captured_gen = int(get_generation()) if get_generation is not None else int(local_generation)
        # Flush any committed WAL frames into the main DB file before copying
        with duckdb.connect(str(db_path)) as con:
            con.execute("FORCE CHECKPOINT")
        shutil.copy2(db_path, snap_path)
    capture_ms = round((time.perf_counter() - t0) * 1000.0, 2)

    # Validation and SHA-256 run outside STORAGE_WRITE_LOCK on the immutable snapshot
    schema_version, applied_migrations, counts = inspect_duckdb_file(
        snap_path, require_core_tables=True
    )
    t_hash = time.perf_counter()
    sha256 = compute_file_sha256(snap_path)
    checksum_ms = round((time.perf_counter() - t_hash) * 1000.0, 2)
    size_bytes = snap_path.stat().st_size

    return SnapshotArtifact(
        snapshot_id=snapshot_id,
        path=snap_path,
        sha256=sha256,
        size_bytes=size_bytes,
        schema_version=schema_version,
        applied_migrations=applied_migrations,
        record_counts=counts,
        local_generation=captured_gen,
        capture_duration_ms=capture_ms,
        checksum_duration_ms=checksum_ms,
    )


# ---------------------------------------------------------------------------
# Remote Storage Backend Protocol + Hugging Face Hub Adapter
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RemoteRepoState:
    """Summary of remote dataset repository HEAD state."""

    commit_sha: str | None
    has_db: bool
    has_manifest: bool


class RemoteStorageBackend(Protocol):
    """Abstract remote dataset backend (real HF Hub or in-memory test double)."""

    def get_repo_state(self) -> RemoteRepoState: ...

    def download_file(
        self,
        path_in_repo: str,
        dest_path: Path,
        *,
        revision: str | None = None,
    ) -> Path: ...

    def fetch_manifest(self, *, revision: str | None = None) -> StorageManifest | None: ...

    def commit_snapshot(
        self,
        *,
        db_path: Path,
        manifest: StorageManifest,
        commit_message: str,
        parent_commit: str | None,
    ) -> str: ...

    def pull_models(self, project_root: Path) -> bool: ...


def _classify_hf_exception(exc: Exception, *, parent_commit: str | None = None) -> StorageError:
    """Map huggingface_hub / requests exceptions into structured StorageError subclasses."""
    if isinstance(exc, StorageError):
        return exc

    status_code: int | None = None
    resp = getattr(exc, "response", None)
    if resp is not None:
        status_code = getattr(resp, "status_code", None)

    msg = sanitize_error_message(exc)
    if status_code in (401, 403):
        return StorageAuthError(f"Error de autenticación/permisos en Hugging Face (HTTP {status_code}): {msg}")
    if status_code in (409, 412) or "precondition failed" in msg.lower() or "parent commit" in msg.lower():
        return StorageConflictError(
            f"Conflicto de versión remota (HTTP {status_code or 412} / parent_commit desactualizado): {msg}",
            expected_commit=parent_commit,
        )
    if status_code == 429 or (status_code is not None and 500 <= status_code < 600):
        return StorageTransientError(f"Error transitorio de Hugging Face (HTTP {status_code}): {msg}")
    if isinstance(exc, (TimeoutError, ConnectionError, OSError)):
        return StorageTransientError(f"Error de red/timeout con Hugging Face: {msg}")
    # Check requests/httpx timeout class names without importing optional modules
    cls_name = type(exc).__name__.lower()
    if "timeout" in cls_name or "connection" in cls_name or "network" in cls_name:
        return StorageTransientError(f"Error de red/timeout con Hugging Face: {msg}")
    return StorageTransientError(f"Error remoto de almacenamiento: {msg}")


class HuggingFaceBackend:
    """Real Hugging Face Hub Dataset backend using atomic commits with parent_commit CAS."""

    def __init__(self, repo_id: str, token: str, *, http_timeout_seconds: float = 20.0) -> None:
        self.repo_id = repo_id
        self.token = token
        self.http_timeout_seconds = max(1.0, float(http_timeout_seconds))

    def _api(self):
        from huggingface_hub import HfApi

        return HfApi(token=self.token)

    def get_repo_state(self) -> RemoteRepoState:
        try:
            api = self._api()
            info = api.dataset_info(
                repo_id=self.repo_id,
                files_metadata=False,
                timeout=self.http_timeout_seconds,
            )
            sha = getattr(info, "sha", None)
            siblings = {getattr(s, "rfilename", "") for s in (getattr(info, "siblings", None) or [])}
            return RemoteRepoState(
                commit_sha=str(sha) if sha else None,
                has_db=REMOTE_DB_PATH in siblings,
                has_manifest=REMOTE_MANIFEST_PATH in siblings,
            )
        except Exception as exc:
            raise _classify_hf_exception(exc) from exc

    def download_file(
        self,
        path_in_repo: str,
        dest_path: Path,
        *,
        revision: str | None = None,
    ) -> Path:
        try:
            from huggingface_hub import hf_hub_download

            dest_path.parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory() as cache_dir:
                downloaded = hf_hub_download(
                    repo_id=self.repo_id,
                    filename=path_in_repo,
                    repo_type="dataset",
                    revision=revision,
                    token=self.token,
                    cache_dir=cache_dir,
                    force_download=True,
                    etag_timeout=min(10.0, self.http_timeout_seconds),
                )
                shutil.copyfile(downloaded, dest_path)
                os.chmod(dest_path, 0o644)
            return dest_path
        except Exception as exc:
            raise _classify_hf_exception(exc) from exc

    def fetch_manifest(self, *, revision: str | None = None) -> StorageManifest | None:
        from huggingface_hub.errors import EntryNotFoundError, RemoteEntryNotFoundError

        with tempfile.TemporaryDirectory() as tmpdir:
            manifest_path = Path(tmpdir) / "manifest.json"
            try:
                from huggingface_hub import hf_hub_download

                with tempfile.TemporaryDirectory() as cache_dir:
                    downloaded = hf_hub_download(
                        repo_id=self.repo_id,
                        filename=REMOTE_MANIFEST_PATH,
                        repo_type="dataset",
                        revision=revision,
                        token=self.token,
                        cache_dir=cache_dir,
                        force_download=True,
                        etag_timeout=min(10.0, self.http_timeout_seconds),
                    )
                    shutil.copy2(downloaded, manifest_path)
            except (EntryNotFoundError, RemoteEntryNotFoundError):
                return None
            except Exception as exc:
                resp = getattr(exc, "response", None)
                if getattr(resp, "status_code", None) == 404:
                    return None
                raise _classify_hf_exception(exc) from exc
            return StorageManifest.from_json_bytes(manifest_path.read_bytes())

    def commit_snapshot(
        self,
        *,
        db_path: Path,
        manifest: StorageManifest,
        commit_message: str,
        parent_commit: str | None,
    ) -> str:
        try:
            from huggingface_hub import CommitOperationAdd

            api = self._api()
            operations = [
                CommitOperationAdd(
                    path_in_repo=REMOTE_DB_PATH,
                    path_or_fileobj=str(db_path),
                ),
                CommitOperationAdd(
                    path_in_repo=REMOTE_MANIFEST_PATH,
                    path_or_fileobj=manifest.to_json_bytes(),
                ),
            ]
            commit_info = api.create_commit(
                repo_id=self.repo_id,
                repo_type="dataset",
                operations=operations,
                commit_message=commit_message,
                parent_commit=parent_commit,
            )
            oid = getattr(commit_info, "oid", None)
            if oid:
                return str(oid)
            # Fallback: query HEAD if oid attribute absent
            state = self.get_repo_state()
            return state.commit_sha or ""
        except Exception as exc:
            raise _classify_hf_exception(exc, parent_commit=parent_commit) from exc

    def pull_models(self, project_root: Path) -> bool:
        try:
            from huggingface_hub import snapshot_download

            snapshot_download(
                repo_id=self.repo_id,
                repo_type="dataset",
                token=self.token,
                local_dir=str(project_root),
                allow_patterns=["artifacts/models/**"],
            )
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning("Failed pulling ML model artifacts from HF: %s", sanitize_error_message(exc))
            return False


# ---------------------------------------------------------------------------
# Idempotency Store (DuckDB-backed)
# ---------------------------------------------------------------------------


class IdempotencyConflictError(ValueError):
    """Raised when an Idempotency-Key is reused with a different request payload."""


@dataclass(frozen=True)
class IdempotencyContext:
    """Transactional idempotency metadata bound to a single DuckDB business transaction."""

    key: str
    endpoint: str
    request_hash: str
    operation_id: str


def check_idempotency_in_tx(
    con: duckdb.DuckDBPyConnection,
    ctx: IdempotencyContext | None,
) -> dict[str, Any] | None:
    """Check idempotency_keys inside an active DuckDB connection/lock.

    Returns cached entry if key + request_hash match; raises IdempotencyConflictError
    if the key was already used with a different payload.
    """
    if ctx is None:
        return None
    row = con.execute(
        """
        SELECT request_hash, operation_id, status_code, response_json
        FROM idempotency_keys
        WHERE idempotency_key = ? AND endpoint = ?
        LIMIT 1
        """,
        [ctx.key, ctx.endpoint],
    ).fetchone()
    if row is None:
        return None
    stored_hash, op_id, status_code, response_json = row
    if str(stored_hash) != ctx.request_hash:
        raise IdempotencyConflictError(
            "La clave Idempotency-Key ya fue utilizada con un payload diferente."
        )
    return {
        "operation_id": str(op_id),
        "status_code": int(status_code),
        "response": json.loads(str(response_json)),
    }


def record_idempotency_in_tx(
    con: duckdb.DuckDBPyConnection,
    ctx: IdempotencyContext | None,
    response: dict[str, Any],
    *,
    status_code: int = 200,
) -> None:
    """Persist idempotency_keys row inside the SAME DuckDB transaction as the business mutation."""
    if ctx is None:
        return
    now_ts = datetime.now(UTC).replace(tzinfo=None)
    con.execute(
        """
        INSERT INTO idempotency_keys (
            idempotency_key, endpoint, request_hash, operation_id,
            status_code, response_json, created_at
        ) VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        [
            ctx.key,
            ctx.endpoint,
            ctx.request_hash,
            ctx.operation_id,
            int(status_code),
            json.dumps(response, ensure_ascii=False, default=str),
            now_ts,
        ],
    )


class IdempotencyStore:
    """Stores deterministic responses for critical write endpoints keyed by Idempotency-Key."""

    def __init__(self, duckdb_path: Path) -> None:
        self.duckdb_path = duckdb_path

    @staticmethod
    def hash_payload(payload: Any) -> str:
        raw = json.dumps(payload, sort_keys=True, default=str, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    def lookup(
        self,
        *,
        idempotency_key: str,
        endpoint: str,
        request_hash: str,
    ) -> dict[str, Any] | None:
        """Return cached entry if key exists; raises ValueError if reused with different payload."""
        if not self.duckdb_path.exists():
            return None
        with STORAGE_WRITE_LOCK, duckdb.connect(str(self.duckdb_path)) as con:
            init_schema(con)
            row = con.execute(
                """
                SELECT request_hash, operation_id, status_code, response_json
                FROM idempotency_keys
                WHERE idempotency_key = ? AND endpoint = ?
                LIMIT 1
                """,
                [idempotency_key, endpoint],
            ).fetchone()
            if row is None:
                return None
            stored_hash, op_id, status_code, response_json = row
            if str(stored_hash) != request_hash:
                raise ValueError(
                    "La clave Idempotency-Key ya fue utilizada con un payload diferente."
                )
            return {
                "operation_id": str(op_id),
                "status_code": int(status_code),
                "response": json.loads(str(response_json)),
            }

    def store(
        self,
        *,
        idempotency_key: str,
        endpoint: str,
        request_hash: str,
        operation_id: str,
        status_code: int,
        response: dict[str, Any],
    ) -> None:
        now_ts = datetime.now(UTC).replace(tzinfo=None)
        with STORAGE_WRITE_LOCK, duckdb.connect(str(self.duckdb_path)) as con:
            init_schema(con)
            con.execute(
                """
                INSERT OR REPLACE INTO idempotency_keys (
                    idempotency_key, endpoint, request_hash, operation_id,
                    status_code, response_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    idempotency_key,
                    endpoint,
                    request_hash,
                    operation_id,
                    int(status_code),
                    json.dumps(response, ensure_ascii=False, default=str),
                    now_ts,
                ],
            )


# ---------------------------------------------------------------------------
# StorageManager — Central Persistence Coordinator
# ---------------------------------------------------------------------------


class StorageManager:
    """Central coordinator for DuckDB persistence, state machine, locking, and remote HF sync."""

    def __init__(
        self,
        settings: Settings,
        *,
        backend: RemoteStorageBackend | None = None,
        sleep_fn=time.sleep,
    ) -> None:
        self.settings = settings
        self._sleep = sleep_fn
        self._sync_lock = threading.Lock()
        self._state_lock = threading.Lock()

        self.repo_id = (settings.hf_dataset_repo or "").strip() or None
        self.token = (settings.hf_token or "").strip() or None

        if backend is not None:
            self._backend: RemoteStorageBackend | None = backend
        elif self._should_enable_hf_backend():
            assert self.repo_id is not None and self.token is not None
            self._backend = HuggingFaceBackend(
                repo_id=self.repo_id,
                token=self.token,
                http_timeout_seconds=settings.storage_http_timeout_seconds,
            )
        else:
            self._backend = None

        self.writer_id = (
            (settings.storage_writer_id or "").strip()
            or os.environ.get("K_REVISION", "").strip()
            or f"local-{os.getpid()}"
        )

        # Persistence state machine fields (protected by _state_lock)
        self._state: PersistenceState = PersistenceState.CLEAN
        self._recovery_status: str = "PENDING" if self.remote_enabled else "LOCAL_ONLY"
        self._writes_enabled: bool = bool(settings.storage_write_enabled)
        self._local_generation: int = 0
        self._synced_generation: int = 0
        self._pending_critical_writes: bool = False
        self._remote_commit_sha: str | None = None
        self._manifest_present: bool = False
        self._schema_version: str | None = None
        self._pending_migrations: list[str] = []
        self._last_sync_at: str | None = None
        self._last_sync_duration_ms: float | None = None
        self._last_snapshot_size_bytes: int | None = None
        self._last_snapshot_sha256: str | None = None
        self._baseline_counts: dict[str, int] = {}
        self._consecutive_failures: int = 0
        self._last_error: str | None = None
        self._conflict_detected: bool = False

    def _should_enable_hf_backend(self) -> bool:
        if (self.settings.app_env or "").strip().lower() == "test":
            return False
        return bool(self.repo_id and self.token)

    @property
    def remote_enabled(self) -> bool:
        return self._backend is not None

    @property
    def writes_enabled(self) -> bool:
        with self._state_lock:
            return self._writes_enabled

    @property
    def state(self) -> PersistenceState:
        with self._state_lock:
            return self._state

    @property
    def remote_commit_sha(self) -> str | None:
        with self._state_lock:
            return self._remote_commit_sha

    @property
    def has_pending_changes(self) -> bool:
        with self._state_lock:
            return self._local_generation > self._synced_generation

    def assert_writes_allowed(self) -> None:
        """Raise StorageWriteDisabledError or StorageConflictError if local/remote writes are blocked."""
        with self._state_lock:
            if self._state == PersistenceState.CONFLICT:
                raise StorageConflictError(
                    "Existe un conflicto de versión remota pendiente de resolución. "
                    "Se bloquearon nuevas escrituras para evitar pérdida de datos."
                )
            if not self._writes_enabled or self._state == PersistenceState.RECOVERY_REQUIRED:
                raise StorageWriteDisabledError(
                    "El almacenamiento está en modo solo lectura o requiere recuperación antes de aceptar escrituras."
                )

    def mark_dirty(self, reason: str, *, critical: bool = True) -> int:
        """Record that local DuckDB state advanced by one generation."""
        with self._state_lock:
            self._local_generation += 1
            if critical:
                self._pending_critical_writes = True
            if self._state in (PersistenceState.CLEAN, PersistenceState.SYNCED, PersistenceState.ERROR):
                self._state = PersistenceState.DIRTY
            gen = self._local_generation
        logger.debug("Storage marked DIRTY (gen=%d, critical=%s, reason=%s)", gen, critical, reason)
        return gen

    def _compute_backoff(self, attempt: int) -> float:
        base = max(0.0, float(self.settings.storage_sync_backoff_base_seconds))
        cap = max(base, float(self.settings.storage_sync_backoff_max_seconds))
        delay = min(cap, base * (2 ** max(0, attempt - 1)))
        jitter = random.uniform(0.0, delay * 0.25) if delay > 0 else 0.0
        return delay + jitter

    def _run_with_retries(
        self,
        fn,
        *,
        operation_name: str,
        deadline: float | None = None,
    ):
        max_retries = max(0, int(self.settings.storage_sync_max_retries))
        attempts = 0
        last_exc: Exception | None = None
        for attempt in range(1, max_retries + 2):
            attempts = attempt
            try:
                return fn(), attempts
            except (StorageAuthError, StorageConflictError, StorageCorruptionError):
                raise
            except StorageTransientError as exc:
                last_exc = exc
                if attempt <= max_retries:
                    delay = self._compute_backoff(attempt)
                    if deadline is not None:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0:
                            raise StorageTransientError(
                                f"Presupuesto temporal agotado en {operation_name}: {sanitize_error_message(exc)}"
                            ) from exc
                        delay = min(delay, max(0.0, remaining))
                    logger.warning(
                        "Storage %s transient error (attempt %d/%d): %s — retrying in %.2fs",
                        operation_name,
                        attempt,
                        max_retries + 1,
                        sanitize_error_message(exc),
                        delay,
                    )
                    if delay > 0:
                        self._sleep(delay)
                    continue
                raise
        assert last_exc is not None
        raise last_exc

    # -----------------------------------------------------------------------
    # Startup Recovery
    # -----------------------------------------------------------------------

    def initialize_on_startup(self) -> StartupRecoveryResult:
        """Safely recover DuckDB from remote storage, verify integrity, and run migrations."""
        self.settings.ensure_dirs()
        db_path = self.settings.duckdb_path

        if not self.remote_enabled:
            newly_applied: list[str] = []
            with STORAGE_WRITE_LOCK:
                if db_path.exists():
                    with duckdb.connect(str(db_path)) as con:
                        newly_applied = run_migrations(con)
                    schema_ver, _, counts = inspect_duckdb_file(db_path, require_core_tables=False)
                else:
                    schema_ver, counts = None, {}
            with self._state_lock:
                self._recovery_status = "LOCAL_ONLY"
                self._state = PersistenceState.CLEAN
                self._writes_enabled = bool(self.settings.storage_write_enabled)
                self._schema_version = schema_ver
                self._baseline_counts = counts
                self._pending_migrations = []
            return StartupRecoveryResult(
                ok=True,
                recovery_status="LOCAL_ONLY",
                state=PersistenceState.CLEAN,
                writes_enabled=self.writes_enabled,
                applied_migrations=newly_applied,
                migrations_persisted=False,
            )

        assert self._backend is not None
        with self._sync_lock:
            try:
                repo_state, _ = self._run_with_retries(
                    self._backend.get_repo_state,
                    operation_name="startup_inspect",
                )
            except Exception as exc:  # noqa: BLE001
                return self._enter_recovery_required(
                    f"No se pudo consultar el estado remoto al iniciar: {sanitize_error_message(exc)}"
                )

            # Case 1: Remote repo has no nba.duckdb yet
            if not repo_state.has_db:
                if not self.settings.storage_allow_empty_bootstrap:
                    return self._enter_recovery_required(
                        "No se encontró nba.duckdb en el dataset remoto y STORAGE_ALLOW_EMPTY_BOOTSTRAP=false."
                    )
                # Explicit bootstrap of brand-new empty DB
                with STORAGE_WRITE_LOCK:
                    with duckdb.connect(str(db_path)) as con:
                        init_schema(con)
                    schema_ver, _, counts = inspect_duckdb_file(db_path, require_core_tables=True)
                    sha = compute_file_sha256(db_path)
                    size = db_path.stat().st_size
                with self._state_lock:
                    self._recovery_status = "BOOTSTRAP_EMPTY"
                    self._remote_commit_sha = repo_state.commit_sha
                    self._manifest_present = False
                    self._schema_version = schema_ver
                    self._baseline_counts = counts
                    self._last_snapshot_sha256 = sha
                    self._last_snapshot_size_bytes = size
                    self._writes_enabled = bool(self.settings.storage_write_enabled)
                    self._state = PersistenceState.DIRTY if self._writes_enabled else PersistenceState.CLEAN
                    if self._writes_enabled:
                        self._local_generation = 1
                        self._pending_critical_writes = True
                return StartupRecoveryResult(
                    ok=True,
                    recovery_status="BOOTSTRAP_EMPTY",
                    state=self.state,
                    writes_enabled=self.writes_enabled,
                    remote_commit_sha=repo_state.commit_sha,
                    manifest_present=False,
                )

            # Case 2: Remote DB exists -> download to temp dir, verify manifest + checksum + DuckDB open
            if not repo_state.has_manifest and (
                self.settings.storage_require_manifest or self._manifest_present
            ):
                return self._enter_recovery_required(
                    "Falta el manifiesto remoto obligatorio (nba.duckdb.manifest.json); "
                    "se bloquea la degradación silenciosa."
                )

            with tempfile.TemporaryDirectory() as tmpdir:
                tmp_path = Path(tmpdir)
                manifest: StorageManifest | None = None
                if repo_state.has_manifest:
                    try:
                        manifest, _ = self._run_with_retries(
                            lambda: self._backend.fetch_manifest(revision=repo_state.commit_sha),
                            operation_name="startup_manifest",
                        )
                    except Exception as exc:  # noqa: BLE001
                        return self._enter_recovery_required(
                            f"Error descargando o validando manifiesto remoto: {sanitize_error_message(exc)}"
                        )

                staged_db = tmp_path / "nba.duckdb.download"
                try:
                    self._run_with_retries(
                        lambda: self._backend.download_file(
                            REMOTE_DB_PATH,
                            staged_db,
                            revision=repo_state.commit_sha,
                        ),
                        operation_name="startup_download_db",
                    )
                except Exception as exc:  # noqa: BLE001
                    return self._enter_recovery_required(
                        f"Error descargando nba.duckdb remoto: {sanitize_error_message(exc)}"
                    )

                # Integrity checks BEFORE touching local live DB path
                try:
                    actual_size = staged_db.stat().st_size if staged_db.exists() else 0
                    if actual_size <= 0:
                        raise StorageCorruptionError("Descarga interrumpida: archivo remoto vacío (0 bytes).")
                    actual_sha = compute_file_sha256(staged_db)

                    if manifest is not None:
                        if actual_size != manifest.size_bytes:
                            raise StorageCorruptionError(
                                f"Tamaño de archivo descargado ({actual_size}) no coincide con manifiesto ({manifest.size_bytes})."
                            )
                        if actual_sha != manifest.sha256:
                            raise StorageCorruptionError(
                                "Checksum SHA-256 de nba.duckdb descargado no coincide con el manifiesto remoto."
                            )

                    # Verify DuckDB can open cleanly and contains valid schema
                    schema_ver, _, counts = inspect_duckdb_file(
                        staged_db, require_core_tables=True
                    )
                except Exception as exc:  # noqa: BLE001
                    return self._enter_recovery_required(
                        f"Validación de integridad falló al restaurar nba.duckdb: {sanitize_error_message(exc)}"
                    )

                # Prepare the replacement before discarding the live DB or its WAL.
                with STORAGE_WRITE_LOCK:
                    db_path.parent.mkdir(parents=True, exist_ok=True)
                    staging_live = db_path.parent / f".nba.duckdb.staging.{uuid.uuid4().hex[:8]}"
                    recovered_quotes = 0
                    recovered_injuries = 0
                    recovered_predictions = 0
                    recovered_exclusions = 0
                    try:
                        shutil.copyfile(staged_db, staging_live)
                        os.chmod(staging_live, 0o644)
                        if db_path.exists():
                            with duckdb.connect(str(db_path)) as local:
                                local.execute("FORCE CHECKPOINT")
                        with duckdb.connect(str(staging_live)) as con:
                            init_schema(con)
                            if db_path.exists() and self.repo_id:
                                recovered_quotes = recover_observations(con, db_path, self.repo_id)
                                recovered_injuries = recover_injury_history(con, db_path, self.repo_id)
                                recovered_predictions = recover_prediction_history(
                                    con, db_path, self.repo_id
                                )
                                recovered_exclusions = recover_paper_trading_exclusions(
                                    con, db_path, self.repo_id
                                )
                            post_migrations = [
                                str(r[0])
                                for r in con.execute(
                                    "SELECT version FROM schema_migrations ORDER BY version ASC"
                                ).fetchall()
                            ]
                            con.execute("FORCE CHECKPOINT")
                        os.replace(staging_live, db_path)
                    except (duckdb.Error, OSError) as exc:
                        return self._enter_recovery_required(
                            f"No se pudo preparar la restauración: {sanitize_error_message(exc)}"
                        )
                    finally:
                        staging_live.unlink(missing_ok=True)
                        Path(f"{staging_live}.wal").unlink(missing_ok=True)

                # Pull models best-effort (non-fatal)
                self._backend.pull_models(self.settings.project_root)

                pre_migrations = set(manifest.applied_migrations) if manifest else set()
                # Also detect migrations applied on legacy DBs (manifest is None)
                newly_applied = (
                    [m for m in post_migrations if m not in pre_migrations]
                    if manifest is not None
                    else (
                        [m for m in post_migrations if m not in ([schema_ver] if schema_ver else [])]
                        if schema_ver != (post_migrations[-1] if post_migrations else None)
                        else []
                    )
                )

                post_schema_ver, _, _ = inspect_duckdb_file(
                    db_path, require_core_tables=True
                )

                with self._state_lock:
                    self._recovery_status = "OK"
                    self._remote_commit_sha = repo_state.commit_sha
                    self._manifest_present = manifest is not None
                    self._schema_version = post_schema_ver
                    self._baseline_counts = counts
                    self._last_snapshot_size_bytes = db_path.stat().st_size
                    self._last_snapshot_sha256 = actual_sha
                    self._writes_enabled = bool(self.settings.storage_write_enabled)
                    self._consecutive_failures = 0
                    self._last_error = None
                    self._conflict_detected = False

                    if (
                        newly_applied
                        or recovered_quotes
                        or recovered_injuries
                        or recovered_predictions
                        or recovered_exclusions
                    ):
                        self._pending_migrations = list(newly_applied)
                        self._local_generation += 1
                        self._pending_critical_writes = True
                        self._state = PersistenceState.DIRTY
                    else:
                        self._pending_migrations = []
                        self._state = PersistenceState.CLEAN

        # Outside _sync_lock: if migrations were applied locally AND writes are allowed (not canary),
        # optionally persist them right away so HF stays in sync with migrated schema.
        migrations_persisted = False
        if newly_applied:
            if self.writes_enabled and self.settings.storage_auto_persist_migrations:
                sync_res = self.sync_to_remote(
                    commit_message=f"Apply DuckDB migrations ({', '.join(newly_applied)})",
                    force=True,
                )
                migrations_persisted = sync_res.durable
                if migrations_persisted:
                    with self._state_lock:
                        self._pending_migrations = []
            else:
                logger.info(
                    "Migrations %s applied locally but NOT pushed (writes_enabled=%s, auto_persist=%s).",
                    newly_applied,
                    self.writes_enabled,
                    self.settings.storage_auto_persist_migrations,
                )

        return StartupRecoveryResult(
            ok=True,
            recovery_status="OK",
            state=self.state,
            writes_enabled=self.writes_enabled,
            remote_commit_sha=self.remote_commit_sha,
            manifest_present=self._manifest_present,
            applied_migrations=newly_applied,
            migrations_persisted=migrations_persisted,
        )

    def _enter_recovery_required(self, reason: str) -> StartupRecoveryResult:
        logger.error("Storage startup recovery FAILED: %s", reason)
        with self._state_lock:
            self._state = PersistenceState.RECOVERY_REQUIRED
            self._recovery_status = "DEGRADED_READ_ONLY"
            self._writes_enabled = False
            self._last_error = reason
            self._consecutive_failures += 1

        if self.settings.storage_fail_closed_on_startup:
            raise StorageError(f"Arranque abortado (fail-closed): {reason}")

        return StartupRecoveryResult(
            ok=False,
            recovery_status="DEGRADED_READ_ONLY",
            state=PersistenceState.RECOVERY_REQUIRED,
            writes_enabled=False,
            error=reason,
        )

    # -----------------------------------------------------------------------
    # Remote Synchronization (Atomic Snapshot + Manifest + CAS)
    # -----------------------------------------------------------------------

    def sync_to_remote(
        self,
        commit_message: str = "Sync nba.duckdb",
        *,
        operation_id: str | None = None,
        target_generation: int | None = None,
        force: bool = False,
    ) -> SyncResult:
        """Create a consistent snapshot and atomically publish DB + manifest to HF Hub.

        - Serialized by `_sync_lock` (never two concurrent uploads).
        - Holds `STORAGE_WRITE_LOCK` only briefly during generation capture + checkpoint + copy.
        - Uses `parent_commit` optimistic concurrency control to detect conflicts without overwriting.
        - Reconciles ambiguous commit failures by inspecting remote manifest before retrying.
        - Enforces a global time budget (`storage_sync_budget_seconds`).
        - Guarantees `durable=True` ONLY when `synced_generation >= target_generation` (or snapshot gen).
        - Preserves DIRTY state if new local writes arrived while this upload was in flight.
        """
        op_id = operation_id or f"op_{uuid.uuid4().hex[:12]}"
        t_start = time.perf_counter()
        budget_s = max(0.05, float(self.settings.storage_sync_budget_seconds))
        deadline = time.monotonic() + budget_s

        if not self.remote_enabled:
            with self._state_lock:
                self._synced_generation = self._local_generation
                self._pending_critical_writes = False
                self._state = PersistenceState.CLEAN
                gen = self._local_generation
            return SyncResult(
                durable=True,
                status="LOCAL_ONLY",
                state=PersistenceState.CLEAN,
                operation_id=op_id,
                local_generation=gen,
                synced_generation=gen,
                duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
            )

        # Pre-check write authorization and conflict state
        try:
            self.assert_writes_allowed()
        except StorageConflictError as exc:
            with self._state_lock:
                return SyncResult(
                    durable=False,
                    status="CONFLICT",
                    state=self._state,
                    operation_id=op_id,
                    local_generation=self._local_generation,
                    synced_generation=self._synced_generation,
                    remote_commit_sha=self._remote_commit_sha,
                    error=sanitize_error_message(exc),
                    conflict_detected=True,
                )
        except StorageWriteDisabledError as exc:
            with self._state_lock:
                return SyncResult(
                    durable=False,
                    status="WRITE_DISABLED",
                    state=self._state,
                    operation_id=op_id,
                    local_generation=self._local_generation,
                    synced_generation=self._synced_generation,
                    remote_commit_sha=self._remote_commit_sha,
                    error=sanitize_error_message(exc),
                )

        assert self._backend is not None
        with self._sync_lock:
            # Re-check under _sync_lock in case state changed while waiting
            with self._state_lock:
                if self._state == PersistenceState.CONFLICT:
                    return SyncResult(
                        durable=False,
                        status="CONFLICT",
                        state=self._state,
                        operation_id=op_id,
                        local_generation=self._local_generation,
                        synced_generation=self._synced_generation,
                        remote_commit_sha=self._remote_commit_sha,
                        error=self._last_error or "Conflicto de versión remota pendiente.",
                        conflict_detected=True,
                    )
                if not self._writes_enabled or self._state == PersistenceState.RECOVERY_REQUIRED:
                    return SyncResult(
                        durable=False,
                        status="WRITE_DISABLED",
                        state=self._state,
                        operation_id=op_id,
                        local_generation=self._local_generation,
                        synced_generation=self._synced_generation,
                        remote_commit_sha=self._remote_commit_sha,
                        error="Escrituras deshabilitadas en esta instancia.",
                    )
                # Fast-path: if target_generation was already durably persisted by a prior sync
                if (
                    not force
                    and target_generation is not None
                    and self._synced_generation >= target_generation
                    and self._manifest_present
                ):
                    return SyncResult(
                        durable=True,
                        status="SYNCED",
                        state=self._state,
                        operation_id=op_id,
                        local_generation=self._local_generation,
                        synced_generation=self._synced_generation,
                        remote_commit_sha=self._remote_commit_sha,
                        sha256=self._last_snapshot_sha256,
                        size_bytes=self._last_snapshot_size_bytes,
                        duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                        attempts=0,
                    )
                expected_parent = self._remote_commit_sha
                last_synced_sha = self._last_snapshot_sha256
                baseline_counts = dict(self._baseline_counts)
                self._state = PersistenceState.SYNCING

            def _read_current_generation() -> int:
                with self._state_lock:
                    return self._local_generation

            with tempfile.TemporaryDirectory() as tmpdir:
                try:
                    snap = create_consistent_snapshot(
                        self.settings.duckdb_path,
                        Path(tmpdir),
                        get_generation=_read_current_generation,
                    )
                except Exception as exc:  # noqa: BLE001
                    err_msg = sanitize_error_message(exc)
                    with self._state_lock:
                        self._state = PersistenceState.ERROR
                        self._consecutive_failures += 1
                        self._last_error = err_msg
                        return SyncResult(
                            durable=False,
                            status="ERROR",
                            state=self._state,
                            operation_id=op_id,
                            local_generation=self._local_generation,
                            synced_generation=self._synced_generation,
                            remote_commit_sha=self._remote_commit_sha,
                            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                            error=err_msg,
                        )

                # Safety guard: NEVER allow an empty DB or truncated append-only audit log to overwrite remote
                audit_truncated = (
                    baseline_counts.get("grading_audit_log", 0) > 0
                    and snap.record_counts.get("grading_audit_log", 0)
                    < baseline_counts.get("grading_audit_log", 0)
                )
                if (
                    (
                        baseline_counts.get("tracked_picks", 0) > 0
                        and snap.record_counts.get("tracked_picks", 0) == 0
                    )
                    or (
                        baseline_counts.get("games", 0) > 0
                        and snap.record_counts.get("games", 0) == 0
                    )
                    or audit_truncated
                    or snap.record_counts.get("odds_observations", 0)
                    < baseline_counts.get("odds_observations", 0)
                    or snap.record_counts.get("odds_capture_availability", 0)
                    < baseline_counts.get("odds_capture_availability", 0)
                    or snap.record_counts.get("injury_captures", 0)
                    < baseline_counts.get("injury_captures", 0)
                    or snap.record_counts.get("injury_observations", 0)
                    < baseline_counts.get("injury_observations", 0)
                    or snap.record_counts.get("injury_capture_availability", 0)
                    < baseline_counts.get("injury_capture_availability", 0)
                    or snap.record_counts.get("prediction_runs", 0)
                    < baseline_counts.get("prediction_runs", 0)
                    or snap.record_counts.get("prediction_snapshots", 0)
                    < baseline_counts.get("prediction_snapshots", 0)
                    or snap.record_counts.get("prediction_market_bindings", 0)
                    < baseline_counts.get("prediction_market_bindings", 0)
                    or snap.record_counts.get("prediction_run_availability", 0)
                    < baseline_counts.get("prediction_run_availability", 0)
                ):
                    err_msg = (
                        "Se bloqueó la subida porque el snapshot local aparece vacío o con "
                        "truncamiento de tablas append-only (grading_audit_log, odds_observations, "
                        "injury_history o prediction_history) respecto al baseline remoto."
                    )
                    logger.error(err_msg)
                    with self._state_lock:
                        self._state = PersistenceState.RECOVERY_REQUIRED
                        self._writes_enabled = False
                        self._last_error = err_msg
                        self._consecutive_failures += 1
                        return SyncResult(
                            durable=False,
                            status="ERROR",
                            state=self._state,
                            operation_id=op_id,
                            local_generation=self._local_generation,
                            synced_generation=self._synced_generation,
                            remote_commit_sha=self._remote_commit_sha,
                            duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                            error=err_msg,
                        )

                # Optimization: skip duplicate upload if exact binary SHA-256 already persisted remotely
                if (
                    not force
                    and last_synced_sha is not None
                    and snap.sha256 == last_synced_sha
                    and self._manifest_present
                ):
                    duration_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                    with self._state_lock:
                        self._synced_generation = max(self._synced_generation, snap.local_generation)
                        still_dirty = self._local_generation > self._synced_generation
                        if not still_dirty:
                            self._pending_critical_writes = False
                            self._state = PersistenceState.SYNCED
                        else:
                            self._state = PersistenceState.DIRTY
                        required_gen = target_generation if target_generation is not None else snap.local_generation
                        is_durable = self._synced_generation >= required_gen
                        return SyncResult(
                            durable=is_durable,
                            status="SKIPPED_UNCHANGED",
                            state=self._state,
                            operation_id=op_id,
                            local_generation=self._local_generation,
                            synced_generation=self._synced_generation,
                            remote_commit_sha=self._remote_commit_sha,
                            snapshot_id=snap.snapshot_id,
                            sha256=snap.sha256,
                            size_bytes=snap.size_bytes,
                            duration_ms=duration_ms,
                            attempts=0,
                        )

                manifest = StorageManifest(
                    format_version=MANIFEST_FORMAT_VERSION,
                    timestamp_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                    snapshot_id=snap.snapshot_id,
                    sha256=snap.sha256,
                    size_bytes=snap.size_bytes,
                    schema_version=snap.schema_version,
                    applied_migrations=snap.applied_migrations,
                    parent_commit=expected_parent,
                    record_counts=snap.record_counts,
                    writer_id=self.writer_id,
                    local_generation=snap.local_generation,
                )

                new_sha: str | None = None
                attempts = 0
                max_retries = max(0, int(self.settings.storage_sync_max_retries))

                for attempt in range(1, max_retries + 2):
                    attempts = attempt
                    try:
                        new_sha = self._backend.commit_snapshot(
                            db_path=snap.path,
                            manifest=manifest,
                            commit_message=commit_message,
                            parent_commit=expected_parent,
                        )
                        break
                    except StorageConflictError as exc:
                        # Check if our OWN snapshot actually landed earlier (ambiguous commit recovery)
                        reconciled_sha = self._reconcile_if_already_published(snap.snapshot_id, snap.sha256)
                        if reconciled_sha:
                            new_sha = reconciled_sha
                            break
                        err_msg = sanitize_error_message(exc)
                        logger.error("Storage conflict detected during commit: %s", err_msg)
                        with self._state_lock:
                            self._state = PersistenceState.CONFLICT
                            self._conflict_detected = True
                            self._consecutive_failures += 1
                            self._last_error = err_msg
                            return SyncResult(
                                durable=False,
                                status="CONFLICT",
                                state=self._state,
                                operation_id=op_id,
                                local_generation=self._local_generation,
                                synced_generation=self._synced_generation,
                                remote_commit_sha=self._remote_commit_sha,
                                snapshot_id=snap.snapshot_id,
                                sha256=snap.sha256,
                                size_bytes=snap.size_bytes,
                                duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                                attempts=attempts,
                                error=err_msg,
                                conflict_detected=True,
                            )
                    except StorageAuthError as exc:
                        err_msg = sanitize_error_message(exc)
                        logger.error("Storage permanent auth error (no retry): %s", err_msg)
                        with self._state_lock:
                            self._state = PersistenceState.ERROR
                            self._consecutive_failures += 1
                            self._last_error = err_msg
                            return SyncResult(
                                durable=False,
                                status="ERROR",
                                state=self._state,
                                operation_id=op_id,
                                local_generation=self._local_generation,
                                synced_generation=self._synced_generation,
                                remote_commit_sha=self._remote_commit_sha,
                                snapshot_id=snap.snapshot_id,
                                sha256=snap.sha256,
                                size_bytes=snap.size_bytes,
                                duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                                attempts=attempts,
                                error=err_msg,
                            )
                    except StorageTransientError as exc:
                        # Before retrying after an ambiguous failure/timeout, check if our snapshot already landed!
                        reconciled_sha = self._reconcile_if_already_published(snap.snapshot_id, snap.sha256)
                        if reconciled_sha:
                            logger.info(
                                "Reconciled ambiguous commit: snapshot %s already present at remote %s.",
                                snap.snapshot_id,
                                reconciled_sha[:12],
                            )
                            new_sha = reconciled_sha
                            break
                        if attempt <= max_retries:
                            remaining = deadline - time.monotonic()
                            if remaining <= 0:
                                err_msg = (
                                    f"Presupuesto temporal de sincronización agotado ({budget_s:.1f}s): "
                                    f"{sanitize_error_message(exc)}"
                                )
                                with self._state_lock:
                                    self._state = PersistenceState.ERROR
                                    self._consecutive_failures += 1
                                    self._last_error = err_msg
                                    return SyncResult(
                                        durable=False,
                                        status="ERROR",
                                        state=self._state,
                                        operation_id=op_id,
                                        local_generation=self._local_generation,
                                        synced_generation=self._synced_generation,
                                        remote_commit_sha=self._remote_commit_sha,
                                        snapshot_id=snap.snapshot_id,
                                        sha256=snap.sha256,
                                        size_bytes=snap.size_bytes,
                                        duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                                        attempts=attempts,
                                        error=err_msg,
                                    )
                            delay = min(self._compute_backoff(attempt), max(0.0, remaining))
                            logger.warning(
                                "Storage upload transient error (attempt %d/%d): %s — retrying in %.2fs",
                                attempt,
                                max_retries + 1,
                                sanitize_error_message(exc),
                                delay,
                            )
                            if delay > 0:
                                self._sleep(delay)
                            continue
                        err_msg = sanitize_error_message(exc)
                        with self._state_lock:
                            self._state = PersistenceState.ERROR
                            self._consecutive_failures += 1
                            self._last_error = err_msg
                            return SyncResult(
                                durable=False,
                                status="ERROR",
                                state=self._state,
                                operation_id=op_id,
                                local_generation=self._local_generation,
                                synced_generation=self._synced_generation,
                                remote_commit_sha=self._remote_commit_sha,
                                snapshot_id=snap.snapshot_id,
                                sha256=snap.sha256,
                                size_bytes=snap.size_bytes,
                                duration_ms=round((time.perf_counter() - t_start) * 1000.0, 2),
                                attempts=attempts,
                                error=err_msg,
                            )

                # Upload succeeded! Update state carefully with respect to concurrent local writes.
                duration_ms = round((time.perf_counter() - t_start) * 1000.0, 2)
                now_iso = datetime.now(UTC).isoformat().replace("+00:00", "Z")
                with self._state_lock:
                    self._remote_commit_sha = new_sha
                    self._manifest_present = True
                    self._schema_version = snap.schema_version
                    self._baseline_counts = dict(snap.record_counts)
                    self._last_snapshot_sha256 = snap.sha256
                    self._last_snapshot_size_bytes = snap.size_bytes
                    self._last_sync_at = now_iso
                    self._last_sync_duration_ms = duration_ms
                    self._consecutive_failures = 0
                    self._last_error = None
                    self._conflict_detected = False
                    self._synced_generation = max(self._synced_generation, snap.local_generation)
                    self._pending_migrations = []

                    # CRITICAL INVARIANT: if local_generation advanced during upload, stay DIRTY!
                    still_dirty = self._local_generation > self._synced_generation
                    if still_dirty:
                        self._state = PersistenceState.DIRTY
                    else:
                        self._pending_critical_writes = False
                        self._state = PersistenceState.SYNCED

                    required_gen = target_generation if target_generation is not None else snap.local_generation
                    is_durable = self._synced_generation >= required_gen
                    return SyncResult(
                        durable=is_durable,
                        status="SYNCED",
                        state=self._state,
                        operation_id=op_id,
                        local_generation=self._local_generation,
                        synced_generation=self._synced_generation,
                        remote_commit_sha=self._remote_commit_sha,
                        snapshot_id=snap.snapshot_id,
                        sha256=snap.sha256,
                        size_bytes=snap.size_bytes,
                        duration_ms=duration_ms,
                        attempts=attempts,
                    )

    def _reconcile_if_already_published(self, snapshot_id: str, sha256: str) -> str | None:
        """Check remote manifest to see if our snapshot actually committed despite a dropped response."""
        if not self._backend:
            return None
        try:
            repo_state = self._backend.get_repo_state()
            if not repo_state.has_manifest or not repo_state.commit_sha:
                return None
            remote_manifest = self._backend.fetch_manifest(revision=repo_state.commit_sha)
            if (
                remote_manifest is not None
                and remote_manifest.snapshot_id == snapshot_id
                and remote_manifest.sha256 == sha256
            ):
                return repo_state.commit_sha
        except Exception as exc:  # noqa: BLE001
            logger.debug("Reconciliation check skipped: %s", sanitize_error_message(exc))
        return None

    # -----------------------------------------------------------------------
    # Observability
    # -----------------------------------------------------------------------

    def get_status(self) -> dict[str, Any]:
        """Return sanitized storage status suitable for authenticated GET /api/v1/storage/status."""
        with self._state_lock:
            return {
                "state": self._state.value,
                "recovery_status": self._recovery_status,
                "remote_enabled": self.remote_enabled,
                "writes_enabled": self._writes_enabled,
                "has_pending_changes": self._local_generation > self._synced_generation,
                "has_pending_critical_writes": self._pending_critical_writes,
                "local_generation": self._local_generation,
                "synced_generation": self._synced_generation,
                "remote_commit_sha": self._remote_commit_sha,
                "manifest_present": self._manifest_present,
                "schema_version": self._schema_version,
                "expected_latest_migration": MIGRATIONS[-1][0] if MIGRATIONS else None,
                "pending_migrations": list(self._pending_migrations),
                "last_sync_at": self._last_sync_at,
                "last_sync_duration_ms": self._last_sync_duration_ms,
                "last_snapshot_size_bytes": self._last_snapshot_size_bytes,
                "last_snapshot_sha256": self._last_snapshot_sha256,
                "consecutive_failures": self._consecutive_failures,
                "last_error": self._last_error,
                "conflict_detected": self._conflict_detected,
                "writer_id": self.writer_id,
            }

    def get_public_health_flags(self) -> dict[str, Any]:
        """Return minimal non-sensitive storage readiness flags for public /api/v1/health."""
        with self._state_lock:
            degraded = self._state in (PersistenceState.RECOVERY_REQUIRED, PersistenceState.CONFLICT)
            return {
                "storage_ready": not degraded,
            }
