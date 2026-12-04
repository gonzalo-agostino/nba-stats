"""Comprehensive Storage Reliability & Persistence Test Suite (Fase 0.4).

Uses isolated temporary DuckDB databases and a stateful in-memory fake remote backend
that accurately models Git/HF commits, parent_commit CAS, atomic multi-file commits,
network/auth/corruption faults, ambiguous commits, and multi-writer conflicts.
NEVER connects to real Hugging Face or modifies production data.
"""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import duckdb
import pytest
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.api.injuries import InjuryService
from nba_stats.api.odds import OddsService
from nba_stats.api.paper_trading import nba_today, record_grading_audit
from nba_stats.api.parlay import ParlayService
from nba_stats.api.schemas import SaveParlayRequest
from nba_stats.api.security import create_access_token
from nba_stats.config import Settings
from nba_stats.data.hf_sync import HFStorageSync
from nba_stats.data.injury_history import latest_injury_observation
from nba_stats.data.odds_history import latest_observation
from nba_stats.data.prediction_history import (
    append_prediction_run,
    deterministic_prediction_id,
    latest_prediction_snapshot,
    publish_prediction_availability,
)
from nba_stats.data.schema import init_schema
from nba_stats.data.storage import (
    MANIFEST_FORMAT_VERSION,
    REMOTE_DB_PATH,
    REMOTE_MANIFEST_PATH,
    PersistenceState,
    RemoteRepoState,
    StorageAuthError,
    StorageConflictError,
    StorageManager,
    StorageManifest,
    StorageTransientError,
    compute_file_sha256,
    create_consistent_snapshot,
    inspect_duckdb_file,
)

TEST_AUTH_SECRET = "test-storage-reliability-secret-key-at-least-32-chars!"
TEST_CRON_TOKEN = "test-cron-token-at-least-24-characters!"


@pytest.mark.parametrize("retry_path", ["/api/v1/sync", "/api/v1/storage/sync"])
def test_odds_history_only_survives_failed_publication_and_restart(
    tmp_path: Path, retry_path: str,
) -> None:
    seed = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed)
    today = nba_today()
    with duckdb.connect(str(seed)) as con:
        con.execute("""
            INSERT INTO prop_lines VALUES
            (?, 'test-event', 'Home', 'Away', 'fanduel', 'Test Player',
             'test player', 'pts', 20.5, 1.87, 1.96, current_timestamp)
        """, [today])
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)
    cfg = _make_settings(
        tmp_path / "writer", hf_dataset_repo="test/odds-history",
        auto_sync_enabled=False, storage_sync_max_retries=0, storage_require_remote_durability=True,
    )
    slate = MagicMock()
    slate.get_today_slate.return_value = {"game_date": today.isoformat(), "games": []}
    injuries = MagicMock()
    injuries.get_injuries.return_value = {"by_name": {}}
    odds = OddsService(cfg.duckdb_path, api_key="test-key")
    app = create_app(
        settings=cfg, storage_backend=remote, simulator=MagicMock(),
        slate_service=slate, injury_service=injuries, odds_service=odds,
    )
    manager = app.state.hf_sync.manager
    assert manager.initialize_on_startup().ok
    expected_cache = odds.get_lines_for_date(today)
    remote.fail_commit_queue = [StorageTransientError("publication offline")]
    events = [{"id": "test-event", "commence_time": f"{today}T23:00:00Z"}]
    payload = {"bookmakers": [{"key": "fanduel", "markets": [{
        "key": "player_points",
        "outcomes": [{"description": "Test Player", "player_id": "test-player",
                      "name": "Over", "point": 21.5, "price": 1.91}],
    }]}]}
    with (
        patch.object(odds, "_fetch_events", return_value=events) as list_events,
        patch.object(odds, "_fetch_event_props", return_value=payload) as fetch,
        patch.object(odds, "fetch_and_cache_game_odds", return_value=0),
    ):
        client = TestClient(app)
        path = "/api/v1/props/snapshot?force_refresh=true"
        headers = {"X-Cron-Token": TEST_CRON_TOKEN}
        query = {
            "event_id": "test-event", "bookmaker": "fanduel", "market": "player_points", "side": "OVER",
            "provider_player_id": "test-player", "cutoff": datetime.now(UTC),
        }
        with patch("nba_stats.api.odds.publish_availability", side_effect=RuntimeError("interrupted after commit")):
            assert client.post(path, headers=headers).status_code == 500
        with duckdb.connect(str(cfg.duckdb_path)) as con:
            orphan = con.execute("SELECT capture_id FROM odds_observations").fetchone()[0]
            assert con.execute("SELECT count(*) FROM odds_capture_availability").fetchone() == (0,)
            assert latest_observation(con, **(query | {"cutoff": datetime.now(UTC)})) is None
        assert manager.has_pending_changes

        failed = client.post(path, headers=headers)
        assert failed.status_code == 503
        assert fetch.call_count == 2
        assert odds.get_lines_for_date(today) == expected_cache
        with duckdb.connect(str(cfg.duckdb_path)) as con:
            assert con.execute("SELECT count(*) FROM tracked_picks WHERE game_date = ?", [today]).fetchone() == (0,)
            captured = con.execute("""
                SELECT * FROM odds_observations JOIN odds_capture_availability USING (capture_id)
            """).fetchall()
            raw = con.execute("SELECT capture_id FROM odds_observations ORDER BY capture_id").fetchall()
        assert len(raw) == 2
        assert len(captured) == 1
        assert captured[0][0] != orphan
        assert manager.has_pending_changes
        assert remote.fetch_manifest().record_counts["odds_observations"] == 0
        # Keep the local file and simulate process termination before shutdown's best-effort flush.
        restarted_app = create_app(
            settings=cfg, storage_backend=remote, simulator=MagicMock(),
            slate_service=slate, injury_service=injuries, odds_service=odds,
            enable_scheduler=True,
        )
        restarted = restarted_app.state.hf_sync.manager
        assert restarted.initialize_on_startup().ok
        assert restarted.has_pending_changes
        with duckdb.connect(str(cfg.duckdb_path)) as con:
            assert con.execute("""
                SELECT * FROM odds_observations JOIN odds_capture_availability USING (capture_id)
            """).fetchall() == captured
        remote.drop_response_after_commit = True
        with patch(
            "nba_stats.api.app.sync_finished_games_from_cdn",
            return_value={"games_ingested": 0, "player_logs_ingested": 0},
        ):
            retry = TestClient(restarted_app).post(retry_path, headers=headers)
        assert retry.status_code == 200
        assert retry.json()["persistence"]["durable"] is True
        assert not restarted.has_pending_changes
        assert fetch.call_count == 2
        assert list_events.call_count == 2
        assert remote.fetch_manifest().record_counts["odds_observations"] == 2
        assert remote.fetch_manifest().record_counts["odds_capture_availability"] == 1

    restored = StorageManager(cfg, backend=remote)
    assert restored.initialize_on_startup().ok
    assert not restored.has_pending_changes
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert con.execute("""
            SELECT * FROM odds_observations JOIN odds_capture_availability USING (capture_id)
        """).fetchall() == captured
        assert con.execute("SELECT capture_id FROM odds_observations ORDER BY capture_id").fetchall() == raw
        assert latest_observation(con, **query) is None
        assert latest_observation(con, **(query | {"cutoff": datetime.now(UTC)}))["capture_id"] == captured[0][0]


# ---------------------------------------------------------------------------
# Stateful In-Memory Fake HF Dataset Backend
# ---------------------------------------------------------------------------


@dataclass
class FakeCommit:
    sha: str
    parent: str | None
    message: str
    files: dict[str, bytes]


class InMemoryFakeHFBackend:
    """Thread-safe, stateful fake Hugging Face Dataset repository with parent_commit CAS."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.commits: list[FakeCommit] = []
        self.head_sha: str | None = None
        self.files_by_sha: dict[str, dict[str, bytes]] = {}
        self.commit_call_count: int = 0
        self.download_call_count: int = 0

        # Fault injection knobs
        self.fail_repo_state: Exception | None = None
        self.fail_download_exc: Exception | None = None
        self.truncate_download_bytes: int | None = None
        self.fail_commit_queue: list[Exception | str] = []
        self.on_commit_hook: Any | None = None  # optional callable(manifest, db_bytes)
        self.drop_response_after_commit: bool = False

    def seed_files(
        self,
        *,
        db_bytes: bytes,
        manifest: StorageManifest | None = None,
        message: str = "seed",
    ) -> str:
        with self._lock:
            sha = hashlib.sha1(f"{message}:{len(self.commits)}:{uuid.uuid4().hex}".encode()).hexdigest()
            files: dict[str, bytes] = {REMOTE_DB_PATH: db_bytes}
            if manifest is not None:
                files[REMOTE_MANIFEST_PATH] = manifest.to_json_bytes()
            commit = FakeCommit(sha=sha, parent=self.head_sha, message=message, files=files)
            self.commits.append(commit)
            self.files_by_sha[sha] = files
            self.head_sha = sha
            return sha

    def seed_from_db_path(
        self,
        db_path: Path,
        *,
        include_manifest: bool = True,
        corrupt_manifest_sha: bool = False,
        message: str = "seed_db",
    ) -> str:
        db_bytes = db_path.read_bytes()
        manifest: StorageManifest | None = None
        if include_manifest:
            schema_ver, applied, counts = inspect_duckdb_file(db_path, require_core_tables=False)
            sha256 = compute_file_sha256(db_path)
            if corrupt_manifest_sha:
                sha256 = "0" * 64
            manifest = StorageManifest(
                format_version=MANIFEST_FORMAT_VERSION,
                timestamp_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
                snapshot_id=f"snap_seed_{uuid.uuid4().hex[:8]}",
                sha256=sha256,
                size_bytes=len(db_bytes),
                schema_version=schema_ver,
                applied_migrations=applied,
                parent_commit=self.head_sha,
                record_counts=counts,
                writer_id="seed-writer",
                local_generation=0,
            )
        return self.seed_files(db_bytes=db_bytes, manifest=manifest, message=message)

    def get_repo_state(self) -> RemoteRepoState:
        with self._lock:
            if self.fail_repo_state is not None:
                raise self.fail_repo_state
            if not self.head_sha:
                return RemoteRepoState(commit_sha=None, has_db=False, has_manifest=False)
            files = self.files_by_sha[self.head_sha]
            return RemoteRepoState(
                commit_sha=self.head_sha,
                has_db=REMOTE_DB_PATH in files,
                has_manifest=REMOTE_MANIFEST_PATH in files,
            )

    def download_file(
        self,
        path_in_repo: str,
        dest_path: Path,
        *,
        revision: str | None = None,
    ) -> Path:
        with self._lock:
            self.download_call_count += 1
            if self.fail_download_exc is not None:
                raise self.fail_download_exc
            rev = revision or self.head_sha
            if not rev or rev not in self.files_by_sha:
                raise StorageTransientError("404 revision not found")
            files = self.files_by_sha[rev]
            if path_in_repo not in files:
                raise StorageTransientError(f"404 entry not found: {path_in_repo}")
            data = files[path_in_repo]
            if path_in_repo == REMOTE_DB_PATH and self.truncate_download_bytes is not None:
                data = data[: self.truncate_download_bytes]
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        dest_path.write_bytes(data)
        return dest_path

    def fetch_manifest(self, *, revision: str | None = None) -> StorageManifest | None:
        with self._lock:
            rev = revision or self.head_sha
            if not rev or rev not in self.files_by_sha:
                return None
            raw = self.files_by_sha[rev].get(REMOTE_MANIFEST_PATH)
            if raw is None:
                return None
        return StorageManifest.from_json_bytes(raw)

    def commit_snapshot(
        self,
        *,
        db_path: Path,
        manifest: StorageManifest,
        commit_message: str,
        parent_commit: str | None,
    ) -> str:
        db_bytes = db_path.read_bytes()
        manifest_bytes = manifest.to_json_bytes()

        # Run optional concurrency hook OUTSIDE lock to simulate concurrent writes during upload
        if self.on_commit_hook is not None:
            self.on_commit_hook(manifest, db_bytes)

        with self._lock:
            self.commit_call_count += 1
            if self.fail_commit_queue:
                fault = self.fail_commit_queue.pop(0)
                if isinstance(fault, Exception):
                    raise fault

            # Optimistic Concurrency Control (CAS via parent_commit)
            if self.head_sha is not None and parent_commit != self.head_sha:
                raise StorageConflictError(
                    f"HTTP 412 Precondition Failed: expected parent {parent_commit}, head is {self.head_sha}",
                    expected_commit=parent_commit,
                    actual_commit=self.head_sha,
                )

            new_sha = hashlib.sha1(
                f"{commit_message}:{len(self.commits)}:{manifest.snapshot_id}".encode()
            ).hexdigest()
            new_files = {
                REMOTE_DB_PATH: db_bytes,
                REMOTE_MANIFEST_PATH: manifest_bytes,
            }
            self.commits.append(
                FakeCommit(
                    sha=new_sha,
                    parent=self.head_sha,
                    message=commit_message,
                    files=new_files,
                )
            )
            self.files_by_sha[new_sha] = new_files
            self.head_sha = new_sha

            if self.drop_response_after_commit:
                self.drop_response_after_commit = False
                raise StorageTransientError("Simulated dropped HTTP response after remote commit succeeded")

            return new_sha

    def pull_models(self, project_root: Path) -> bool:
        return True


# ---------------------------------------------------------------------------
# Helpers for Seeding Realistic Temporary DuckDBs
# ---------------------------------------------------------------------------


def _build_seed_db(
    db_path: Path,
    *,
    legacy_pre_001: bool = False,
    legacy_only_001: bool = False,
) -> None:
    """Create a realistic temporary DuckDB with historical picks, games, and optional legacy schema."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db_path)) as con:
        if legacy_pre_001:
            # Simulate pre-Phase-0.2 database (no grading_method, no odds_source, no grading_audit_log)
            con.execute("CREATE TABLE teams (team_id BIGINT PRIMARY KEY, abbreviation VARCHAR, full_name VARCHAR)")
            con.execute("CREATE TABLE players (player_id BIGINT PRIMARY KEY, full_name VARCHAR)")
            con.execute(
                "CREATE TABLE games (game_id VARCHAR PRIMARY KEY, season VARCHAR, season_type VARCHAR, "
                "game_date DATE, home_team_id BIGINT, away_team_id BIGINT, home_pts DOUBLE, away_pts DOUBLE)"
            )
            con.execute("CREATE TABLE team_game_logs (game_id VARCHAR, team_id BIGINT)")
            con.execute("CREATE TABLE player_game_logs (game_id VARCHAR, player_id BIGINT, player_name VARCHAR, game_date DATE)")
            con.execute(
                """
                CREATE TABLE tracked_picks (
                    pick_id VARCHAR PRIMARY KEY, game_date DATE, game_id VARCHAR,
                    player_id BIGINT, player_name VARCHAR, team_abbreviation VARCHAR,
                    opponent_abbreviation VARCHAR, stat VARCHAR, bookmaker VARCHAR,
                    line DOUBLE, side VARCHAR, odds_decimal DOUBLE, projected_value DOUBLE,
                    edge DOUBLE, status VARCHAR, actual_value DOUBLE, profit_units DOUBLE,
                    created_at TIMESTAMP, graded_at TIMESTAMP
                )
                """
            )
            con.execute(
                """
                CREATE TABLE tracked_parlays (
                    parlay_id VARCHAR PRIMARY KEY, game_date DATE, label VARCHAR,
                    target_odds DOUBLE, combined_odds DOUBLE, estimated_prob DOUBLE,
                    stake_units DOUBLE, legs_json VARCHAR, status VARCHAR,
                    legs_won INTEGER, legs_lost INTEGER, legs_void INTEGER, legs_total INTEGER,
                    effective_odds DOUBLE, profit_units DOUBLE, created_at TIMESTAMP, graded_at TIMESTAMP
                )
                """
            )
            con.execute(
                """
                INSERT INTO games VALUES ('0022600001', '2026-27', 'Regular Season', DATE '2026-11-20', 1, 2, 112, 105)
                """
            )
            con.execute(
                """
                INSERT INTO tracked_picks VALUES (
                    'pick_hist_001', DATE '2026-11-20', '0022600001', 203999, 'Nikola Jokic',
                    'DEN', 'LAL', 'pts', 'draftkings', 25.5, 'OVER', 1.91, 29.2, 3.7,
                    'WIN', 31.0, 0.91, TIMESTAMP '2026-11-20 18:00:00', TIMESTAMP '2026-11-21 05:00:00'
                )
                """
            )
        else:
            init_schema(con)
            if legacy_only_001:
                con.execute("DELETE FROM schema_migrations WHERE version = '002_storage_reliability_metadata'")
                con.execute("DROP TABLE IF EXISTS idempotency_keys")
            con.execute(
                """
                INSERT INTO teams (team_id, abbreviation, full_name)
                VALUES (1610612743, 'DEN', 'Denver Nuggets'), (1610612747, 'LAL', 'Los Angeles Lakers')
                """
            )
            con.execute(
                """
                INSERT INTO games VALUES (
                    '0022600001', '2026-27', 'Regular Season', DATE '2026-11-20',
                    1610612743, 1610612747, 112.0, 105.0
                )
                """
            )
            con.execute(
                """
                INSERT INTO tracked_picks (
                    pick_id, game_date, game_id, player_id, player_name,
                    team_abbreviation, opponent_abbreviation, stat, bookmaker,
                    line, side, odds_decimal, projected_value, edge,
                    status, actual_value, profit_units, created_at, graded_at,
                    grading_method, odds_source
                ) VALUES
                (
                    'pick_hist_001', DATE '2026-11-20', '0022600001', 203999, 'Nikola Jokic',
                    'DEN', 'LAL', 'pts', 'draftkings', 25.5, 'OVER', 1.91, 29.2, 3.7,
                    'WIN', 31.0, 0.91, TIMESTAMP '2026-11-20 18:00:00', TIMESTAMP '2026-11-21 05:00:00',
                    'UNKNOWN', 'UNKNOWN'
                ),
                (
                    'pick_pend_002', DATE '2026-12-01', '0022600100', 2544, 'LeBron James',
                    'LAL', 'DEN', 'ast', 'fanduel', 7.5, 'OVER', 1.95, 9.1, 1.6,
                    'PENDING', NULL, NULL, TIMESTAMP '2026-12-01 18:00:00', NULL,
                    NULL, 'BOOKMAKER'
                )
                """
            )
            record_grading_audit(
                con,
                entity_type="PICK",
                entity_id="pick_hist_001",
                action="AUTO_GRADE",
                actor_role="system",
                prev_status="PENDING",
                new_status="WIN",
                new_actual_value=31.0,
                new_profit_units=0.91,
                new_grading_method="AUTO",
            )
        con.execute("FORCE CHECKPOINT")


def _make_settings(tmp_path: Path, **overrides: Any) -> Settings:
    data_dir = tmp_path / "data"
    defaults: dict[str, Any] = {
        "project_root": tmp_path,
        "nba_stats_data_dir": data_dir,
        "app_env": "production",
        "auth_token_secret": TEST_AUTH_SECRET,
        "auth_password": "test-password-123",
        "cron_api_token": TEST_CRON_TOKEN,
        "auth_bypass_local": False,
        "rate_limit_enabled": False,
        "auto_sync_enabled": False,
        "storage_sync_max_retries": 2,
        "storage_sync_backoff_base_seconds": 0.0,
        "storage_sync_backoff_max_seconds": 0.0,
    }
    defaults.update(overrides)
    return Settings(**defaults)


def _user_headers() -> dict[str, str]:
    token, _, _ = create_access_token(TEST_AUTH_SECRET, ttl_minutes=60)
    return {"Authorization": f"Bearer {token}"}


def _upcoming_game_date() -> str:
    return (nba_today() + timedelta(days=1)).isoformat()


def _eligible_slate() -> MagicMock:
    slate = MagicMock()

    def _get_slate(game_date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        gdate = (game_date or _upcoming_game_date())[:10]
        return {
            "game_date": gdate,
            "source": "nba_cdn_live",
            "stale": False,
            "fallback": False,
            "freshness": "fresh",
            "age_seconds": 5.0,
            "games": [
                {
                    "game_id": "0022600100",
                    "away_team_id": 1610612747,
                    "away_abbr": "LAL",
                    "home_team_id": 1610612743,
                    "home_abbr": "DEN",
                    "game_status": "8:00 pm ET",
                    "game_state": "pre",
                    "commence_time_utc": f"{gdate}T23:30:00Z",
                    "schedule_source": "nba_cdn_live",
                }
            ],
        }

    slate.get_today_slate.side_effect = _get_slate
    return slate


def _sample_parlay_payload(label: str = "Combinada Segura") -> dict[str, Any]:
    gdate = _upcoming_game_date()
    return {
        "game_date": gdate,
        "label": label,
        "target_odds": 3.5,
        "combined_odds": 3.61,
        "estimated_prob": 42.0,
        "stake_units": 1.0,
        "legs": [
            {
                "pick_id": "leg_1",
                "game_id": "0022600100",
                "game_date": gdate,
                "player_id": 203999,
                "player_name": "Nikola Jokic",
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "stat": "pts",
                "bookmaker": "draftkings",
                "line": 25.5,
                "side": "OVER",
                "odds_decimal": 1.9,
                "odds_source": "BOOKMAKER",
            },
            {
                "pick_id": "leg_2",
                "game_id": "0022600100",
                "game_date": gdate,
                "player_id": 2544,
                "player_name": "LeBron James",
                "team_abbreviation": "LAL",
                "opponent_abbreviation": "DEN",
                "stat": "ast",
                "bookmaker": "fanduel",
                "line": 7.5,
                "side": "OVER",
                "odds_decimal": 1.9,
                "odds_source": "BOOKMAKER",
            },
        ],
    }


# ---------------------------------------------------------------------------
# 1–5: Startup Recovery & Integrity Tests
# ---------------------------------------------------------------------------


def test_01_startup_valid_remote_snapshot(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    sha = backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "inst1")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is True
    assert res.recovery_status == "OK"
    assert res.state == PersistenceState.CLEAN
    assert res.remote_commit_sha == sha
    assert res.manifest_present is True
    assert cfg.duckdb_path.exists()
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_picks").fetchone()[0] == 2


def test_02_startup_offline_degraded_no_empty_db(tmp_path: Path) -> None:
    backend = InMemoryFakeHFBackend()
    backend.fail_repo_state = StorageTransientError("Connection timed out")

    cfg = _make_settings(tmp_path / "inst_offline")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert res.writes_enabled is False
    assert not cfg.duckdb_path.exists()  # NEVER creates silent empty authoritative DB!

    # Writes must be rejected
    sync_res = mgr.sync_to_remote("should fail")
    assert sync_res.durable is False
    assert sync_res.status == "WRITE_DISABLED"


def test_03_startup_corrupted_remote_db(tmp_path: Path) -> None:
    backend = InMemoryFakeHFBackend()
    garbage = b"NOT_A_VALID_DUCKDB_FILE_CORRUPTED_BYTES" * 100
    manifest = StorageManifest(
        format_version=1,
        timestamp_utc="2026-12-01T00:00:00Z",
        snapshot_id="snap_corrupt",
        sha256=hashlib.sha256(garbage).hexdigest(),
        size_bytes=len(garbage),
        schema_version="001_paper_trading_integrity",
        applied_migrations=["001_paper_trading_integrity"],
        parent_commit=None,
        record_counts={"tracked_picks": 1},
        writer_id="seed",
        local_generation=1,
    )
    backend.seed_files(db_bytes=garbage, manifest=manifest)

    cfg = _make_settings(tmp_path / "inst_corrupt")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert res.writes_enabled is False
    assert not cfg.duckdb_path.exists()


def test_04_startup_checksum_mismatch(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True, corrupt_manifest_sha=True)

    cfg = _make_settings(tmp_path / "inst_bad_sha")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert "SHA-256" in (res.error or "")
    assert not cfg.duckdb_path.exists()


def test_05_startup_interrupted_download(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)
    backend.truncate_download_bytes = 512  # truncated partial download

    cfg = _make_settings(tmp_path / "inst_trunc")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert not cfg.duckdb_path.exists()


# ---------------------------------------------------------------------------
# 6–9: Upload Interruptions, Remote Failures, Dirty Detection
# ---------------------------------------------------------------------------


def test_06_interrupted_upload_preserves_remote_and_local(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    initial_sha = backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "inst", storage_sync_max_retries=1)
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    assert mgr.initialize_on_startup().ok is True

    # Mutate locally
    svc = ParlayService(cfg.duckdb_path)
    req = SaveParlayRequest.model_validate(_sample_parlay_payload("Interrupted Upload"))
    svc.save_parlay(req, slate_service=_eligible_slate())
    mgr.mark_dirty("save_parlay", critical=True)

    backend.fail_commit_queue = [
        StorageTransientError("Connection reset by peer"),
        StorageTransientError("Connection reset by peer"),
    ]
    res = mgr.sync_to_remote("Push parlay")

    assert res.durable is False
    assert res.state == PersistenceState.ERROR
    assert backend.head_sha == initial_sha  # Remote untouched!
    assert mgr.has_pending_changes is True
    # Local change still preserved
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_parlays").fetchone()[0] == 1


def test_07_remote_failure_after_local_write_returns_503_not_durable(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "api_fail", storage_sync_max_retries=0)
    app = create_app(settings=cfg, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app) as client:
        backend.fail_commit_queue = [StorageTransientError("HF 503 Service Unavailable")]
        resp = client.post(
            "/api/v1/props/parlays",
            json=_sample_parlay_payload("Fails Remote"),
            headers=_user_headers(),
        )
        # MUST NOT return 200 OK when remote durability failed!
        assert resp.status_code == 503
        detail = resp.json()["detail"]
        assert detail["persistence"]["durable"] is False
        assert detail["persistence"]["state"] == "ERROR"

        # Status endpoint reflects dirty/error state
        st = client.get("/api/v1/storage/status", headers=_user_headers()).json()
        assert st["state"] == "ERROR"
        assert st["has_pending_changes"] is True
        assert st["has_pending_critical_writes"] is True


def test_08_successful_sync_updates_state_and_manifest(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    sha0 = backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "api_ok")
    app = create_app(settings=cfg, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/props/parlays",
            json=_sample_parlay_payload("Durable Parlay"),
            headers=_user_headers(),
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["persistence"]["durable"] is True
        assert body["persistence"]["mode"] == "remote_confirmed"
        assert body["persistence"]["state"] == "SYNCED"
        assert body["persistence"]["remote_commit_sha"] != sha0

        remote_manifest = backend.fetch_manifest()
        assert remote_manifest is not None
        assert remote_manifest.record_counts["tracked_parlays"] == 1
        assert remote_manifest.parent_commit == sha0


def test_09_dirty_detection_and_pending_critical_writes(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "dirty_test")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()
    assert mgr.state == PersistenceState.CLEAN
    assert mgr.has_pending_changes is False

    mgr.mark_dirty("manual_grade", critical=True)
    assert mgr.state == PersistenceState.DIRTY
    assert mgr.has_pending_changes is True
    st = mgr.get_status()
    assert st["local_generation"] == 1
    assert st["synced_generation"] == 0
    assert st["has_pending_critical_writes"] is True


# ---------------------------------------------------------------------------
# 10–14: Concurrency, Conflicts, Stale Base & Empty DB Protection
# ---------------------------------------------------------------------------


def test_10_concurrent_write_during_snapshot_generation(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)

    svc = ParlayService(seed_db)
    errors: list[Exception] = []
    snaps_ok = 0

    def writer_thread() -> None:
        for i in range(6):
            try:
                req = SaveParlayRequest.model_validate(_sample_parlay_payload(f"Concurrent {i}"))
                svc.save_parlay(req, slate_service=_eligible_slate())
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    def snapshot_thread() -> None:
        nonlocal snaps_ok
        for i in range(6):
            try:
                snap_dir = tmp_path / f"snap_{i}"
                snap_dir.mkdir(parents=True, exist_ok=True)
                art = create_consistent_snapshot(seed_db, snap_dir, local_generation=i)
                assert art.size_bytes > 0
                assert len(art.sha256) == 64
                snaps_ok += 1
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

    t1 = threading.Thread(target=writer_thread)
    t2 = threading.Thread(target=snapshot_thread)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert not errors
    assert snaps_ok == 6
    with duckdb.connect(str(seed_db), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_parlays").fetchone()[0] == 6


def test_11_two_simultaneous_syncs_serialized(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    active_uploads = 0
    max_concurrent_uploads = 0
    hook_lock = threading.Lock()

    def slow_hook(_manifest: StorageManifest, _db_bytes: bytes) -> None:
        nonlocal active_uploads, max_concurrent_uploads
        with hook_lock:
            active_uploads += 1
            max_concurrent_uploads = max(max_concurrent_uploads, active_uploads)
        time.sleep(0.05)
        with hook_lock:
            active_uploads -= 1

    backend.on_commit_hook = slow_hook

    cfg = _make_settings(tmp_path / "ser_sync")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Serialize Me")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save_parlay", critical=True)

    results = []

    def do_sync() -> None:
        results.append(mgr.sync_to_remote("concurrent sync"))

    t1 = threading.Thread(target=do_sync)
    t2 = threading.Thread(target=do_sync)
    t1.start()
    t2.start()
    t1.join()
    t2.join()

    assert max_concurrent_uploads == 1  # Strictly serialized!
    assert all(r.durable for r in results)
    statuses = {r.status for r in results}
    assert "SYNCED" in statuses
    assert "SKIPPED_UNCHANGED" in statuses  # Second sync sees identical SHA-256 and skips!


def test_12_remote_commit_conflict_parent_mismatch(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "conflict_inst")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()

    # Another writer commits directly to remote!
    other_db = tmp_path / "other" / "nba.duckdb"
    _build_seed_db(other_db)
    ParlayService(other_db).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Remote Winner")),
        slate_service=_eligible_slate(),
    )
    remote_winner_sha = backend.seed_from_db_path(other_db, include_manifest=True, message="writer B")

    # Local writer tries to push based on stale parent_commit
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Local Pending")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save_parlay", critical=True)
    res = mgr.sync_to_remote("writer A")

    assert res.durable is False
    assert res.status == "CONFLICT"
    assert res.state == PersistenceState.CONFLICT
    assert res.conflict_detected is True
    assert backend.head_sha == remote_winner_sha  # Remote NOT overwritten!
    # Local change NOT wiped!
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        labels = [r[0] for r in con.execute("SELECT label FROM tracked_parlays").fetchall()]
        assert "Local Pending" in labels


def test_13_prevent_overwrite_with_stale_base(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg_old = _make_settings(tmp_path / "old_rev")
    cfg_new = _make_settings(tmp_path / "new_rev")
    mgr_old = StorageManager(cfg_old, backend=backend, sleep_fn=lambda _: None)
    mgr_new = StorageManager(cfg_new, backend=backend, sleep_fn=lambda _: None)
    mgr_old.initialize_on_startup()
    mgr_new.initialize_on_startup()

    # New revision saves a parlay and syncs
    ParlayService(cfg_new.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("New Rev Parlay")),
        slate_service=_eligible_slate(),
    )
    mgr_new.mark_dirty("new_rev_write", critical=True)
    assert mgr_new.sync_to_remote("new rev").durable is True
    head_after_new = backend.head_sha

    # Old revision attempts to push stale base -> MUST fail with CONFLICT
    ParlayService(cfg_old.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Stale Rev Parlay")),
        slate_service=_eligible_slate(),
    )
    mgr_old.mark_dirty("stale_write", critical=True)
    stale_res = mgr_old.sync_to_remote("old rev")
    assert stale_res.status == "CONFLICT"
    assert backend.head_sha == head_after_new


def test_14_prevent_uploading_empty_db_over_nonempty_baseline(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    initial_sha = backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "empty_guard")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()

    # Simulate accidental wipe of tracked_picks in local DB
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DELETE FROM tracked_picks")
        con.execute("FORCE CHECKPOINT")
    mgr.mark_dirty("accidental_wipe", critical=True)

    res = mgr.sync_to_remote("should block empty")
    assert res.durable is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert mgr.writes_enabled is False
    assert backend.head_sha == initial_sha


# ---------------------------------------------------------------------------
# 15–16: Migrations After Restore & Schema Persistence
# ---------------------------------------------------------------------------


def test_15_migrations_applied_after_restore(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy" / "nba.duckdb"
    _build_seed_db(legacy_db, legacy_pre_001=True)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(legacy_db, include_manifest=False)

    # Disable auto-persist so we inspect the local migrated + DIRTY state
    cfg = _make_settings(tmp_path / "mig_inst", storage_auto_persist_migrations=False)
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is True
    assert "001_paper_trading_integrity" in res.applied_migrations
    assert "002_storage_reliability_metadata" in res.applied_migrations
    assert res.migrations_persisted is False
    assert mgr.state == PersistenceState.DIRTY
    assert mgr.has_pending_changes is True

    # Historical pick preserved with UNKNOWN provenance
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        row = con.execute(
            "SELECT status, profit_units, grading_method, odds_source FROM tracked_picks WHERE pick_id = 'pick_hist_001'"
        ).fetchone()
        assert row == ("WIN", 0.91, "UNKNOWN", "UNKNOWN")


def test_16_schema_migration_persisted_when_writes_enabled(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy" / "nba.duckdb"
    _build_seed_db(legacy_db, legacy_only_001=True)
    backend = InMemoryFakeHFBackend()
    sha0 = backend.seed_from_db_path(legacy_db, include_manifest=True)

    cfg = _make_settings(
        tmp_path / "mig_persist",
        storage_write_enabled=True,
        storage_auto_persist_migrations=True,
    )
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is True
    assert "002_storage_reliability_metadata" in res.applied_migrations
    assert res.migrations_persisted is True
    assert backend.head_sha != sha0
    manifest = backend.fetch_manifest()
    assert manifest is not None
    assert "002_storage_reliability_metadata" in manifest.applied_migrations


# ---------------------------------------------------------------------------
# 17–21: Preservation of Historical Picks, Parlays, Manual Grades, Audit, Deletions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("original_game_id", "updated_game_id", "change_line", "durable"),
    [
        ("espn_123", "0022600100", False, True),
        (None, "0022600100", False, True),
        ("0022600100", "0022600101", False, False),
        ("espn_123", "espn_456", False, False),
        ("0022600100", None, False, False),
        ("espn_123", "0022600100", True, False),
    ],
)
def test_pick_game_reference_repair_preserves_durable_history(
    tmp_path: Path,
    original_game_id: str | None,
    updated_game_id: str | None,
    change_line: bool,
    durable: bool,
) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    with duckdb.connect(str(seed_db)) as con:
        con.execute(
            "UPDATE tracked_picks SET game_id = ? WHERE pick_id = 'pick_pend_002'",
            [original_game_id],
        )
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)
    original_head = backend.head_sha
    cfg = _make_settings(tmp_path / "instance")
    manager = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    assert manager.initialize_on_startup().ok
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute(
            "UPDATE tracked_picks SET game_id = ?, line = line + ? WHERE pick_id = 'pick_pend_002'",
            [updated_game_id, int(change_line)],
        )
    manager.mark_dirty("pick grading")
    result = manager.sync_to_remote("Persist pick grading")
    assert result.durable is durable
    assert (backend.head_sha != original_head) is durable
    if durable:
        fresh = _make_settings(tmp_path / "fresh")
        assert StorageManager(fresh, backend=backend).initialize_on_startup().ok
        with duckdb.connect(str(fresh.duckdb_path), read_only=True) as con:
            assert con.execute(
                "SELECT game_id, line FROM tracked_picks WHERE pick_id = 'pick_pend_002'"
            ).fetchone() == (updated_game_id, 7.5)
    else:
        assert manager.get_status()["state"] == "RECOVERY_REQUIRED"


def test_17_to_21_preservation_across_simulated_restart(tmp_path: Path) -> None:
    """Verify picks, parlays, manual grades, grading_audit_log, and deletions survive full restart."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    # Instance 1 performs critical operations via API
    cfg1 = _make_settings(tmp_path / "inst_1")
    app1 = create_app(settings=cfg1, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app1) as client1:
        headers = _user_headers()

        # 18. Save two parlays
        p1 = client1.post("/api/v1/props/parlays", json=_sample_parlay_payload("Keep Me"), headers=headers)
        p2 = client1.post("/api/v1/props/parlays", json=_sample_parlay_payload("Delete Me"), headers=headers)
        assert p1.status_code == 200 and p2.status_code == 200
        keep_id = p1.json()["parlay_id"]
        del_id = p2.json()["parlay_id"]

        # 19 & 20. Manual grade pending pick (creates grading_audit_log entry)
        mg = client1.patch(
            "/api/v1/props/picks/pick_pend_002/grade",
            json={"status": "WIN", "actual_value": 10.0},
            headers=headers,
        )
        assert mg.status_code == 200
        assert mg.json()["persistence"]["durable"] is True

        # 21. Legitimate deletion of parlay 2
        d_resp = client1.delete(f"/api/v1/props/parlays/{del_id}", headers=headers)
        assert d_resp.status_code == 200
        assert d_resp.json()["persistence"]["durable"] is True

    # Instance 2 boots completely fresh (simulates Cloud Run cold start on new container!)
    cfg2 = _make_settings(tmp_path / "inst_2_fresh")
    assert not cfg2.duckdb_path.exists()
    app2 = create_app(settings=cfg2, storage_backend=backend)
    with TestClient(app2) as client2:
        # Verify directly in DuckDB
        with duckdb.connect(str(cfg2.duckdb_path), read_only=True) as con:
            # 17. Historical pick preserved intact
            hist = con.execute(
                "SELECT status, profit_units, odds_source FROM tracked_picks WHERE pick_id = 'pick_hist_001'"
            ).fetchone()
            assert hist == ("WIN", 0.91, "UNKNOWN")

            # 19. Manual grade preserved
            manual = con.execute(
                "SELECT status, actual_value, grading_method FROM tracked_picks WHERE pick_id = 'pick_pend_002'"
            ).fetchone()
            assert manual == ("WIN", 10.0, "MANUAL")

            # 20. Audit preserved: seed + manual grade + explicit deletion receipt.
            aud_count = con.execute("SELECT COUNT(*) FROM grading_audit_log").fetchone()[0]
            assert aud_count == 3
            assert con.execute(
                "SELECT count(*) FROM grading_audit_log WHERE action='DELETE_PARLAY' AND entity_id=?",
                [del_id],
            ).fetchone() == (1,)

            # 18 & 21. Kept parlay exists, deleted parlay does NOT exist
            parlay_ids = [r[0] for r in con.execute("SELECT parlay_id FROM tracked_parlays").fetchall()]
            assert parlay_ids == [keep_id]
            assert del_id not in parlay_ids

        # Also check via API
        hist_resp = client2.get("/api/v1/props/parlays", headers=_user_headers())
        assert hist_resp.status_code == 200
        assert len(hist_resp.json()["parlays"]) == 1


# ---------------------------------------------------------------------------
# 22–28: Retries, Auth Errors, Rollback, Dedup, Concurrent Writes During Upload, Ambiguous Commit
# ---------------------------------------------------------------------------


def test_22_bounded_retries_on_transient_errors(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "retry_inst", storage_sync_max_retries=2)
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Retry OK")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save", critical=True)

    # 2 transient failures followed by success on 3rd attempt
    backend.fail_commit_queue = [
        StorageTransientError("HTTP 429 Too Many Requests"),
        StorageTransientError("HTTP 503 Service Unavailable"),
    ]
    res = mgr.sync_to_remote("retry test")
    assert res.durable is True
    assert res.attempts == 3
    assert backend.commit_call_count == 3


def test_23_permanent_auth_error_never_retried(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "auth_err", storage_sync_max_retries=3)
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Auth Fail")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save", critical=True)

    backend.fail_commit_queue = [StorageAuthError("HTTP 401 Invalid HF_TOKEN")]
    res = mgr.sync_to_remote("auth test")
    assert res.durable is False
    assert res.attempts == 1  # ZERO retries!
    assert backend.commit_call_count == 1
    assert res.state == PersistenceState.ERROR


def test_24_recovery_after_simulated_restart_from_pending_retry(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg1 = _make_settings(tmp_path / "r1", storage_sync_max_retries=0)
    app1 = create_app(settings=cfg1, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app1) as c1:
        backend.fail_commit_queue = [StorageTransientError("Temporary outage")]
        r_fail = c1.post("/api/v1/props/parlays", json=_sample_parlay_payload("Recoverable"), headers=_user_headers())
        assert r_fail.status_code == 503

        # Operator retries /api/v1/storage/sync once HF recovers
        r_sync = c1.post("/api/v1/storage/sync", headers=_user_headers())
        assert r_sync.status_code == 200
        assert r_sync.json()["persistence"]["durable"] is True

    # Restart on fresh container -> parlay is recovered!
    cfg2 = _make_settings(tmp_path / "r2")
    mgr2 = StorageManager(cfg2, backend=backend, sleep_fn=lambda _: None)
    assert mgr2.initialize_on_startup().ok is True
    with duckdb.connect(str(cfg2.duckdb_path), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_parlays WHERE label = 'Recoverable'").fetchone()[0] == 1


def test_25_rollback_compatibility_with_extra_tables(tmp_path: Path) -> None:
    """DB with migration 002 (idempotency_keys) remains fully readable by older schema queries."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    with duckdb.connect(str(seed_db), read_only=True) as con:
        # Queries from Phase 0.2/0.3 continue working identically
        assert con.execute("SELECT COUNT(*) FROM tracked_picks").fetchone()[0] == 2
        assert con.execute("SELECT COUNT(*) FROM schema_migrations").fetchone()[0] >= 2


def test_26_no_duplicate_uploads_when_unchanged(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "dedup")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()

    # Syncing without any data change must skip network upload
    res = mgr.sync_to_remote("noop sync")
    assert res.durable is True
    assert res.status == "SKIPPED_UNCHANGED"
    assert backend.commit_call_count == 0


def test_27_new_writes_during_in_flight_upload_remain_dirty(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "gen_test")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()

    svc = ParlayService(cfg.duckdb_path)
    svc.save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Gen 1")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("gen1", critical=True)

    # Inject a concurrent local write WHILE generation 1 is uploading over the network!
    injected = False

    def concurrent_write_during_upload(_manifest: StorageManifest, _db_bytes: bytes) -> None:
        nonlocal injected
        if not injected:
            injected = True
            svc.save_parlay(
                SaveParlayRequest.model_validate(_sample_parlay_payload("Gen 2")),
                slate_service=_eligible_slate(),
            )
            mgr.mark_dirty("gen2", critical=True)

    backend.on_commit_hook = concurrent_write_during_upload
    res1 = mgr.sync_to_remote("upload gen 1")

    assert res1.durable is True
    assert res1.synced_generation == 1
    assert res1.local_generation == 2
    # CRITICAL INVARIANT: Store MUST remain DIRTY because gen 2 was written during upload of gen 1!
    assert res1.state == PersistenceState.DIRTY
    assert mgr.state == PersistenceState.DIRTY
    assert mgr.has_pending_changes is True

    # Follow-up sync persists gen 2 and marks SYNCED
    res2 = mgr.sync_to_remote("upload gen 2")
    assert res2.durable is True
    assert res2.state == PersistenceState.SYNCED
    assert res2.synced_generation == 2
    assert mgr.has_pending_changes is False


def test_28_ambiguous_lost_response_after_commit_reconciled(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "ambig", storage_sync_max_retries=1)
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Ambiguous OK")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save", critical=True)

    # Backend commits the snapshot, then drops the HTTP response!
    backend.drop_response_after_commit = True
    res = mgr.sync_to_remote("ambiguous commit")

    # StorageManager reconciles via remote manifest snapshot_id + sha256 without duplicating commit!
    assert res.durable is True
    assert res.state == PersistenceState.SYNCED
    assert backend.commit_call_count == 1  # No duplicate commit!
    assert res.remote_commit_sha == backend.head_sha


# ---------------------------------------------------------------------------
# 29–35: Idempotency, Multi-Writer Conflict, Legacy Restore, Atomic Publish, Canary, No Real HF, Security
# ---------------------------------------------------------------------------


def test_29_idempotent_replay_of_critical_write_no_duplicates(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "idem", storage_sync_max_retries=0)
    app = create_app(settings=cfg, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app) as client:
        headers = {**_user_headers(), "Idempotency-Key": "parlay-key-001"}
        payload = _sample_parlay_payload("Idempotent Parlay")

        # First attempt: local write succeeds, remote sync fails (503)
        backend.fail_commit_queue = [StorageTransientError("Network blip")]
        r1 = client.post("/api/v1/props/parlays", json=payload, headers=headers)
        assert r1.status_code == 503

        # Client retries with SAME Idempotency-Key -> MUST NOT create duplicate parlay, and syncs to remote!
        r2 = client.post("/api/v1/props/parlays", json=payload, headers=headers)
        assert r2.status_code == 200
        assert r2.json()["idempotent_replay"] is True
        assert r2.json()["persistence"]["durable"] is True

        # Replaying again returns same parlay_id with 0 duplicates
        r3 = client.post("/api/v1/props/parlays", json=payload, headers=headers)
        assert r3.status_code == 200
        assert r3.json()["parlay_id"] == r2.json()["parlay_id"]

        with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
            assert con.execute("SELECT COUNT(*) FROM tracked_parlays").fetchone()[0] == 1


def test_30_two_simulated_writers_conflict_detection(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    app_a = create_app(
        settings=_make_settings(tmp_path / "writer_a", storage_writer_id="rev-a"),
        storage_backend=backend,
        slate_service=_eligible_slate(),
    )
    app_b = create_app(
        settings=_make_settings(tmp_path / "writer_b", storage_writer_id="rev-b"),
        storage_backend=backend,
        slate_service=_eligible_slate(),
    )

    with TestClient(app_a) as client_a, TestClient(app_b) as client_b:
        headers = _user_headers()
        # Writer A commits first -> 200 OK
        ra = client_a.post("/api/v1/props/parlays", json=_sample_parlay_payload("From A"), headers=headers)
        assert ra.status_code == 200

        # Writer B (still on old parent_commit) tries to commit -> 409 Conflict!
        rb = client_b.post("/api/v1/props/parlays", json=_sample_parlay_payload("From B"), headers=headers)
        assert rb.status_code == 409
        assert rb.json()["detail"]["persistence"]["conflict_detected"] is True


def test_31_restore_legacy_dataset_without_manifest(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    sha = backend.seed_from_db_path(seed_db, include_manifest=False)

    cfg = _make_settings(tmp_path / "legacy_restore")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()

    assert res.ok is True
    assert res.manifest_present is False
    assert res.remote_commit_sha == sha
    assert mgr.state == PersistenceState.CLEAN


def test_32_db_and_manifest_published_atomically(tmp_path: Path) -> None:
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=False)

    cfg = _make_settings(tmp_path / "atomic_pub")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Atomic")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save", critical=True)
    res = mgr.sync_to_remote("atomic commit")

    assert res.durable is True
    last_commit = backend.commits[-1]
    assert REMOTE_DB_PATH in last_commit.files
    assert REMOTE_MANIFEST_PATH in last_commit.files
    manifest = StorageManifest.from_json_bytes(last_commit.files[REMOTE_MANIFEST_PATH])
    actual_db_sha = hashlib.sha256(last_commit.files[REMOTE_DB_PATH]).hexdigest()
    assert manifest.sha256 == actual_db_sha
    assert manifest.size_bytes == len(last_commit.files[REMOTE_DB_PATH])


def test_33_canary_revision_never_publishes_migrations_or_writes(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy" / "nba.duckdb"
    _build_seed_db(legacy_db, legacy_only_001=True)
    backend = InMemoryFakeHFBackend()
    initial_sha = backend.seed_from_db_path(legacy_db, include_manifest=True)

    # Canary revision configured with STORAGE_WRITE_ENABLED=false
    cfg_canary = _make_settings(
        tmp_path / "canary",
        storage_write_enabled=False,
        storage_auto_persist_migrations=True,
        storage_writer_id="nba-stats-api-canary",
    )
    app_canary = create_app(settings=cfg_canary, storage_backend=backend)
    with TestClient(app_canary) as client:
        # Startup applied migration locally, MUST NOT push to remote!
        assert backend.head_sha == initial_sha
        assert backend.commit_call_count == 0

        # Critical write endpoint MUST be rejected with 503
        r = client.post("/api/v1/props/parlays", json=_sample_parlay_payload("Canary Write"), headers=_user_headers())
        assert r.status_code == 503
        assert backend.commit_call_count == 0


def test_34_no_real_huggingface_calls_in_test_env(tmp_path: Path) -> None:
    """In APP_ENV=test, even if HF_DATASET_REPO and HF_TOKEN are set, HFStorageSync MUST stay disabled."""
    cfg = _make_settings(
        tmp_path / "no_real_hf",
        app_env="test",
        hf_dataset_repo="gonzalo-agostino/nba-stats-data",
        hf_token="hf_fake_token_never_used",
    )
    sync = HFStorageSync(settings=cfg)
    assert sync.enabled is False
    assert sync.manager.remote_enabled is False


def test_35_security_regressions_storage_status_and_health(tmp_path: Path) -> None:
    """Verify /api/v1/storage/status requires user auth (blocks anon & cron) and /health leaks nothing sensitive."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    sha = backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "sec_test")
    app = create_app(settings=cfg, storage_backend=backend)
    with TestClient(app) as client:
        # Public /health exposes only minimal non-sensitive fields
        h = client.get("/api/v1/health")
        assert h.status_code == 200
        h_body = h.json()
        assert h_body["status"] == "ok"
        assert h_body["storage_ready"] is True
        assert sha not in json.dumps(h_body)
        assert "remote_commit_sha" not in h_body

        # Anonymous access to /storage/status -> 401
        r_anon = client.get("/api/v1/storage/status")
        assert r_anon.status_code == 401

        # CRON token access to /storage/status -> 403 (user-only)
        r_cron = client.get("/api/v1/storage/status", headers={"X-Cron-Token": TEST_CRON_TOKEN})
        assert r_cron.status_code == 403

        # Authenticated user access -> 200 with sanitized diagnostics (no tokens, no local paths)
        r_user = client.get("/api/v1/storage/status", headers=_user_headers())
        assert r_user.status_code == 200
        st = r_user.json()
        assert st["state"] == "CLEAN"
        assert st["remote_commit_sha"] == sha
        raw_st = json.dumps(st)
        assert TEST_AUTH_SECRET not in raw_st
        assert TEST_CRON_TOKEN not in raw_st
        assert str(tmp_path) not in raw_st


# ---------------------------------------------------------------------------
# 36–43: Phase 0.4b Targeted Verification Tests (Deterministic Concurrency,
#         Transactional Idempotency, Generation Binding, SHA Pinning, Timeouts, Rollback)
# ---------------------------------------------------------------------------


def test_36_idempotency_concurrent_same_key_single_tx_no_duplicate(tmp_path: Path) -> None:
    """Two concurrent requests with the same Idempotency-Key execute atomically without duplicates."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "idem_concurrent")
    app = create_app(settings=cfg, storage_backend=backend, slate_service=_eligible_slate())
    barrier = threading.Barrier(2)
    responses: list[Any] = []
    errors: list[Exception] = []

    with TestClient(app) as client:
        headers = {**_user_headers(), "Idempotency-Key": "concurrent-key-xyz"}
        payload = _sample_parlay_payload("Concurrent Idempotent")

        def worker() -> None:
            try:
                barrier.wait(timeout=5.0)
                r = client.post("/api/v1/props/parlays", json=payload, headers=headers)
                responses.append(r)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        t1 = threading.Thread(target=worker)
        t2 = threading.Thread(target=worker)
        t1.start()
        t2.start()
        t1.join(timeout=10.0)
        t2.join(timeout=10.0)

        assert not errors
        assert len(responses) == 2
        assert all(r.status_code == 200 for r in responses)
        bodies = [r.json() for r in responses]
        # Both callers receive the exact same parlay_id and durable confirmation
        assert bodies[0]["parlay_id"] == bodies[1]["parlay_id"]
        assert all(b["persistence"]["durable"] is True for b in bodies)
        assert sum(1 for b in bodies if b.get("idempotent_replay")) == 1

        with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
            assert con.execute("SELECT COUNT(*) FROM tracked_parlays").fetchone()[0] == 1
            assert con.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 1


def test_37_idempotency_payload_mismatch_returns_409_and_tx_rollback(
    tmp_path: Path,
    monkeypatch,
) -> None:
    """Payload mismatch returns 409; failure during idempotency insert rolls back business mutation."""
    from nba_stats.api import parlay as parlay_mod
    from nba_stats.data.storage import IdempotencyContext

    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    # 1. Verify full DuckDB transaction rollback if record_idempotency_in_tx fails
    svc = ParlayService(seed_db)
    original_record = parlay_mod.record_idempotency_in_tx

    def _boom(*_args, **_kwargs):
        raise RuntimeError("Simulated crash before idempotency insert")

    monkeypatch.setattr(parlay_mod, "record_idempotency_in_tx", _boom)
    ctx = IdempotencyContext(
        key="rollback-key",
        endpoint="POST:/api/v1/props/parlays",
        request_hash="abc123",
        operation_id="op_rb",
    )
    try:
        svc.save_parlay(
            SaveParlayRequest.model_validate(_sample_parlay_payload("Must Rollback")),
            idempotency=ctx,
            slate_service=_eligible_slate(),
        )
        raise AssertionError("Expected RuntimeError")
    except RuntimeError:
        pass
    monkeypatch.setattr(parlay_mod, "record_idempotency_in_tx", original_record)

    with duckdb.connect(str(seed_db), read_only=True) as con:
        assert con.execute("SELECT COUNT(*) FROM tracked_parlays").fetchone()[0] == 0
        assert con.execute("SELECT COUNT(*) FROM idempotency_keys").fetchone()[0] == 0

    # 2. Verify reusing same key with different payload returns HTTP 409
    cfg = _make_settings(tmp_path / "idem_mismatch")
    app = create_app(settings=cfg, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app) as client:
        headers = {**_user_headers(), "Idempotency-Key": "reuse-key-01"}
        r1 = client.post("/api/v1/props/parlays", json=_sample_parlay_payload("Payload A"), headers=headers)
        assert r1.status_code == 200
        r2 = client.post("/api/v1/props/parlays", json=_sample_parlay_payload("Payload B"), headers=headers)
        assert r2.status_code == 409


def test_38_generation_bound_durability_deterministic_barrier(tmp_path: Path) -> None:
    """Upload of gen 1 NEVER marks gen 2 durable; deterministic synchronization via threading.Event."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "gen_barrier")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    mgr.initialize_on_startup()

    svc = ParlayService(cfg.duckdb_path)
    upload1_in_flight = threading.Event()
    allow_upload1_finish = threading.Event()
    hook_triggered = False

    def controlled_hook(_manifest: StorageManifest, _db_bytes: bytes) -> None:
        nonlocal hook_triggered
        if not hook_triggered:
            hook_triggered = True
            upload1_in_flight.set()
            assert allow_upload1_finish.wait(timeout=5.0)

    backend.on_commit_hook = controlled_hook

    # Commit gen 1
    gen1_box: list[int] = []
    svc.save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Op Gen 1")),
        on_commit=lambda: gen1_box.append(mgr.mark_dirty("gen1", critical=True)),
        slate_service=_eligible_slate(),
    )
    assert gen1_box == [1]

    res1_box: list[Any] = []
    t1 = threading.Thread(
        target=lambda: res1_box.append(mgr.sync_to_remote("upload gen 1", target_generation=1))
    )
    t1.start()

    # Wait deterministically until gen 1 upload is in flight (outside STORAGE_WRITE_LOCK)
    assert upload1_in_flight.wait(timeout=5.0)

    # Commit gen 2 while gen 1 is uploading
    gen2_box: list[int] = []
    svc.save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Op Gen 2")),
        on_commit=lambda: gen2_box.append(mgr.mark_dirty("gen2", critical=True)),
        slate_service=_eligible_slate(),
    )
    assert gen2_box == [2]

    # Release upload 1
    allow_upload1_finish.set()
    t1.join(timeout=5.0)

    res1 = res1_box[0]
    assert res1.durable is True  # gen 1 WAS persisted
    assert res1.synced_generation == 1
    assert res1.local_generation == 2
    assert res1.state == PersistenceState.DIRTY  # gen 2 is NOT persisted yet!

    # Now sync gen 2 with target_generation=2
    res2 = mgr.sync_to_remote("upload gen 2", target_generation=2)
    assert res2.durable is True
    assert res2.synced_generation == 2
    assert res2.state == PersistenceState.SYNCED


def test_39_startup_pinned_to_single_sha_and_manifest_downgrade_blocked(tmp_path: Path) -> None:
    """Startup downloads manifest and DB from the exact same pinned SHA; HTTP 409 classified as conflict."""
    from nba_stats.data.storage import _classify_hf_exception

    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    sha1 = backend.seed_from_db_path(seed_db, include_manifest=True, message="v1")

    seen_revisions: list[tuple[str, str | None]] = []
    orig_fetch = backend.fetch_manifest
    orig_dl = backend.download_file

    def tracked_fetch(*, revision: str | None = None):
        seen_revisions.append(("manifest", revision))
        # Advance remote HEAD right after manifest fetch to prove DB download stays pinned to sha1!
        other_db = tmp_path / "v2" / "nba.duckdb"
        _build_seed_db(other_db)
        backend.seed_from_db_path(other_db, include_manifest=True, message="v2")
        return orig_fetch(revision=revision)

    def tracked_dl(path_in_repo: str, dest_path: Path, *, revision: str | None = None):
        seen_revisions.append(("db", revision))
        return orig_dl(path_in_repo, dest_path, revision=revision)

    backend.fetch_manifest = tracked_fetch  # type: ignore[method-assign]
    backend.download_file = tracked_dl  # type: ignore[method-assign]

    cfg = _make_settings(tmp_path / "pinned")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()
    assert res.ok is True
    assert seen_revisions == [("manifest", sha1), ("db", sha1)]

    # Verify HTTP 409 and HTTP 412 both map to StorageConflictError
    class _FakeResp:
        def __init__(self, code: int) -> None:
            self.status_code = code

    class _FakeHttpErr(Exception):
        def __init__(self, code: int) -> None:
            super().__init__(f"HTTP {code}")
            self.response = _FakeResp(code)

    assert isinstance(_classify_hf_exception(_FakeHttpErr(409)), StorageConflictError)
    assert isinstance(_classify_hf_exception(_FakeHttpErr(412)), StorageConflictError)

    # Verify storage_require_manifest=True blocks silent downgrade on legacy repo without manifest
    legacy_backend = InMemoryFakeHFBackend()
    legacy_backend.seed_from_db_path(seed_db, include_manifest=False)
    cfg_strict = _make_settings(tmp_path / "strict_manifest", storage_require_manifest=True)
    mgr_strict = StorageManager(cfg_strict, backend=legacy_backend, sleep_fn=lambda _: None)
    strict_res = mgr_strict.initialize_on_startup()
    assert strict_res.ok is False
    assert strict_res.state == PersistenceState.RECOVERY_REQUIRED


def test_40_recovery_required_blocks_read_endpoints_from_creating_empty_db(tmp_path: Path) -> None:
    """When startup recovery fails, read endpoints MUST return 503 and NEVER create an empty DB file."""
    backend = InMemoryFakeHFBackend()
    backend.fail_repo_state = StorageTransientError("HF unreachable")

    cfg = _make_settings(tmp_path / "no_empty_on_read")
    app = create_app(settings=cfg, storage_backend=backend)
    with TestClient(app) as client:
        assert not cfg.duckdb_path.exists()
        assert client.get("/api/v1/teams").status_code == 503
        assert client.get("/api/v1/props/lines").status_code == 503
        assert client.get("/api/v1/props/performance", headers=_user_headers()).status_code == 503
        assert client.get("/api/v1/props/parlays", headers=_user_headers()).status_code == 503
        assert not cfg.duckdb_path.exists()


def test_41_audit_log_truncation_blocked_and_legitimate_parlay_deletion_allowed(tmp_path: Path) -> None:
    """Deleting all parlays legitimately succeeds, while truncating append-only grading_audit_log is blocked."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(tmp_path / "guard_test")
    app = create_app(settings=cfg, storage_backend=backend, slate_service=_eligible_slate())
    with TestClient(app) as client:
        headers = _user_headers()
        # Create and then legitimately delete the only parlay -> 200 OK durable
        p = client.post("/api/v1/props/parlays", json=_sample_parlay_payload("Temp"), headers=headers)
        assert p.status_code == 200
        pid = p.json()["parlay_id"]
        d = client.delete(f"/api/v1/props/parlays/{pid}", headers=headers)
        assert d.status_code == 200
        assert d.json()["persistence"]["durable"] is True

        # Now simulate illegitimate truncation of append-only grading_audit_log
        with duckdb.connect(str(cfg.duckdb_path)) as con:
            con.execute("DELETE FROM grading_audit_log")
            con.execute("FORCE CHECKPOINT")
        app.state.hf_sync.mark_dirty("corrupt_audit", critical=True)
        res = app.state.hf_sync.sync_to_remote("should block audit truncation")
        assert res.durable is False
        assert res.state == PersistenceState.RECOVERY_REQUIRED


def test_42_sync_time_budget_exhausted_releases_locks(tmp_path: Path) -> None:
    """Exhausting storage_sync_budget_seconds aborts cleanly and releases all locks."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    backend.seed_from_db_path(seed_db, include_manifest=True)

    cfg = _make_settings(
        tmp_path / "budget_test",
        storage_sync_max_retries=5,
        storage_sync_budget_seconds=0.05,
        storage_sync_backoff_base_seconds=0.01,
    )
    mgr = StorageManager(cfg, backend=backend)
    mgr.initialize_on_startup()
    ParlayService(cfg.duckdb_path).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Budget")),
        slate_service=_eligible_slate(),
    )
    mgr.mark_dirty("save", critical=True)

    def slow_fail(_manifest, _db_bytes):
        time.sleep(0.06)

    backend.on_commit_hook = slow_fail
    backend.fail_commit_queue = [
        StorageTransientError("slow transient 1"),
        StorageTransientError("slow transient 2"),
    ]
    res = mgr.sync_to_remote("budget sync")
    assert res.durable is False
    assert res.attempts == 1  # Aborted due to budget exhaustion without further retries
    assert "Presupuesto temporal" in (res.error or "")

    # Locks MUST be released so a subsequent sync succeeds cleanly
    backend.on_commit_hook = None
    backend.fail_commit_queue = []
    res_ok = mgr.sync_to_remote("recovery sync")
    assert res_ok.durable is True
    assert res_ok.state == PersistenceState.SYNCED


def test_43_rollback_old_writer_without_manifest_update_detected(tmp_path: Path) -> None:
    """If an older revision (e.g. 00022-cog) uploads nba.duckdb without updating manifest, 0.4 detects mismatch."""
    seed_db = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed_db)
    backend = InMemoryFakeHFBackend()
    sha1 = backend.seed_from_db_path(seed_db, include_manifest=True, message="phase 0.4 commit")
    old_manifest = backend.fetch_manifest(revision=sha1)
    assert old_manifest is not None

    # Simulate legacy code (00022-cog) overwriting nba.duckdb while leaving stale manifest untouched
    mutated_db = tmp_path / "mutated" / "nba.duckdb"
    _build_seed_db(mutated_db)
    ParlayService(mutated_db).save_parlay(
        SaveParlayRequest.model_validate(_sample_parlay_payload("Old Rev Write")),
        slate_service=_eligible_slate(),
    )
    backend.seed_files(
        db_bytes=mutated_db.read_bytes(),
        manifest=old_manifest,  # stale manifest from sha1!
        message="legacy upload_file without manifest update",
    )

    cfg = _make_settings(tmp_path / "detect_stale_manifest")
    mgr = StorageManager(cfg, backend=backend, sleep_fn=lambda _: None)
    res = mgr.initialize_on_startup()
    assert res.ok is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert "SHA-256" in (res.error or "") or "Tamaño" in (res.error or "")


@pytest.mark.parametrize("retry_path", ["/api/v1/sync", "/api/v1/storage/sync"])
def test_injury_history_only_survives_failed_publication_and_restart(
    tmp_path: Path, retry_path: str
) -> None:
    """Injury history survives remote publish failure & restart with AUTO_SYNC_ENABLED=false and zero picks."""
    seed = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)

    cfg = _make_settings(
        tmp_path / "writer",
        hf_dataset_repo="test/injury-history",
        auto_sync_enabled=False,
        storage_sync_max_retries=0,
        storage_require_remote_durability=True,
    )
    injuries = InjuryService(duckdb_path=cfg.duckdb_path)
    app = create_app(
        settings=cfg,
        storage_backend=remote,
        simulator=MagicMock(),
        injury_service=injuries,
    )
    manager = app.state.hf_sync.manager
    assert manager.initialize_on_startup().ok

    payload = {
        "timestamp": "2026-01-15T18:45:00Z",
        "injuries": [
            {
                "team": {"abbreviation": "GS"},
                "injuries": [
                    {
                        "athlete": {"displayName": "Test Injury Player", "id": "espn-555"},
                        "status": "Out",
                        "shortComment": "Ankle",
                        "date": "2026-01-15T18:30:00Z",
                    }
                ],
            }
        ],
    }

    with patch.object(injuries, "_fetch_raw_json", return_value=payload):
        # 1. Simulate crash/interruption during publish_injury_availability -> no invented timestamp
        with patch(
            "nba_stats.api.injuries.publish_injury_availability",
            side_effect=RuntimeError("interrupted after commit"),
        ):
            injuries.get_injuries(force_refresh=True)

        with duckdb.connect(str(cfg.duckdb_path)) as con:
            orphan_cap = con.execute("SELECT capture_id FROM injury_captures").fetchone()[0]
            assert con.execute("SELECT count(*) FROM injury_capture_availability").fetchone() == (0,)
            assert (
                latest_injury_observation(
                    con, provider_player_id="espn-555", cutoff=datetime.now(UTC)
                )
                is None
            )
        assert manager.has_pending_changes

        # 2. Second fetch commits with availability, then remote push fails transiently
        injuries.get_injuries(force_refresh=True)
        remote.fail_commit_queue = [StorageTransientError("remote offline")]
        failed_sync = manager.sync_to_remote("injury sync attempt")
        assert failed_sync.durable is False

        with duckdb.connect(str(cfg.duckdb_path)) as con:
            assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (2,)
            assert con.execute("SELECT count(*) FROM injury_capture_availability").fetchone() == (1,)
            confirmed = con.execute(
                "SELECT capture_id, available_at FROM injury_capture_availability"
            ).fetchone()
            assert confirmed is not None
            confirmed_id, confirmed_avail = confirmed

    # 3. Simulated restart with local file present and AUTO_SYNC_ENABLED=false, zero new picks
    remote.fail_commit_queue = []
    restarted_injuries = MagicMock()
    restarted_injuries.cache_info.return_value = {"fingerprint": "noop"}
    restarted_injuries.get_injuries.return_value = {"by_name": {}, "fingerprint": "noop"}
    restarted_app = create_app(
        settings=cfg,
        storage_backend=remote,
        simulator=MagicMock(),
        injury_service=restarted_injuries,
    )
    restarted_mgr = restarted_app.state.hf_sync.manager
    assert restarted_mgr.initialize_on_startup().ok
    assert restarted_mgr.has_pending_changes

    # Recovery MUST NOT invent available_at for the orphaned capture
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM injury_observations").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM injury_capture_availability").fetchone() == (1,)
        assert (
            con.execute(
                "SELECT count(*) FROM injury_capture_availability WHERE capture_id = ?",
                [orphan_cap],
            ).fetchone()
            == (0,)
        )

    # Publish via existing sync endpoint without any new picks
    client = TestClient(restarted_app)
    with patch(
        "nba_stats.api.app.sync_finished_games_from_cdn",
        return_value={"games_ingested": 0, "player_logs_ingested": 0},
    ):
        resp = client.post(retry_path, headers={"X-Cron-Token": TEST_CRON_TOKEN})
    assert resp.status_code == 200
    assert not restarted_mgr.has_pending_changes

    # Fresh reader booting from remote receives both captures and exact original availability marker
    reader_cfg = _make_settings(
        tmp_path / "reader",
        hf_dataset_repo="test/injury-history",
        auto_sync_enabled=False,
    )
    reader_mgr = StorageManager(reader_cfg, backend=remote, sleep_fn=lambda _: None)
    assert reader_mgr.initialize_on_startup().ok
    with duckdb.connect(str(reader_cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM injury_captures").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM injury_observations").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM injury_capture_availability").fetchone() == (1,)
        restored = con.execute(
            "SELECT capture_id, available_at FROM injury_capture_availability"
        ).fetchone()
        assert restored == (confirmed_id, confirmed_avail)
        obs = latest_injury_observation(
            con, provider_player_id="espn-555", cutoff=datetime.now(UTC)
        )
        assert obs is not None
        assert obs["capture_id"] == confirmed_id
        assert obs["status"] == "OUT"


def test_injury_history_truncation_blocked(tmp_path: Path) -> None:
    """StorageManager blocks upload if append-only injury history shrinks below remote baseline."""
    seed = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed)
    svc = InjuryService(duckdb_path=seed)
    payload = {
        "injuries": [
            {
                "team": {"abbreviation": "BOS"},
                "injuries": [
                    {
                        "athlete": {"displayName": "Baseline Player", "id": "espn-777"},
                        "status": "Out",
                    }
                ],
            }
        ]
    }
    with patch.object(svc, "_fetch_raw_json", return_value=payload):
        svc.get_injuries(force_refresh=True)

    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed, include_manifest=True)

    cfg = _make_settings(tmp_path / "trunc_test", storage_sync_max_retries=0)
    mgr = StorageManager(cfg, backend=remote, sleep_fn=lambda _: None)
    assert mgr.initialize_on_startup().ok

    # Maliciously/accidentally truncate injury_observations locally
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DELETE FROM injury_observations")
        con.execute("FORCE CHECKPOINT")

    mgr.mark_dirty("test_truncation", critical=True)
    res = mgr.sync_to_remote("should block truncation")
    assert res.durable is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert "truncamiento" in (res.error or "").lower()


@pytest.mark.parametrize("retry_path", ["/api/v1/sync", "/api/v1/storage/sync"])
def test_prediction_history_survives_failed_publication_and_restart(
    tmp_path: Path, retry_path: str
) -> None:
    """Prediction history survives remote failure & restart with AUTO_SYNC_ENABLED=false and zero picks."""
    seed = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed)
    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed)

    cfg = _make_settings(
        tmp_path / "writer",
        hf_dataset_repo="test/prediction-history",
        auto_sync_enabled=False,
        storage_sync_max_retries=0,
        storage_require_remote_durability=True,
    )
    restarted_injuries = MagicMock()
    restarted_injuries.cache_info.return_value = {"fingerprint": "noop"}
    restarted_injuries.get_injuries.return_value = {"by_name": {}, "fingerprint": "noop"}
    app = create_app(
        settings=cfg,
        storage_backend=remote,
        simulator=MagicMock(),
        injury_service=restarted_injuries,
    )
    manager = app.state.hf_sync.manager
    assert manager.initialize_on_startup().ok

    orphan_run = "50000000-0000-0000-0000-000000000001"
    confirmed_run = "50000000-0000-0000-0000-000000000002"
    gen_ts = datetime(2026, 1, 15, 19, 0, tzinfo=UTC)
    avail_ts = datetime(2026, 1, 15, 19, 1, tzinfo=UTC)

    def _make_run_and_snap(rid: str) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        pid = deterministic_prediction_id(rid, 1)
        run = {
            "run_id": rid,
            "storage_repo": "test/prediction-history",
            "source": "simulate",
            "game_id": "G-REC",
            "game_date": nba_today(),
            "team_id": 1,
            "opponent_team_id": 2,
            "prediction_cutoff": gen_ts,
            "generated_at": gen_ts,
            "model_version": "mv-1",
            "model_artifact_sha256": "a" * 64,
            "feature_version": "fv-1",
            "config_json": "{}",
            "injury_capture_id": None,
            "injury_provenance_status": "not_applicable",
            "injury_context_json": None,
            "completeness": "complete",
            "missing_reasons_json": None,
        }
        snap = {
            "prediction_id": pid,
            "run_id": rid,
            "snapshot_ordinal": 1,
            "storage_repo": "test/prediction-history",
            "game_id": "G-REC",
            "nba_player_id": 102,
            "player_name": "Jamal Murray",
            "team_abbreviation": "DEN",
            "opponent_abbreviation": "LAL",
            "stat": "pts",
            "projected_value": 24.5,
            "projected_minutes": 34.0,
            "intermediate_json": "{}",
            "prediction_cutoff": gen_ts,
            "generated_at": gen_ts,
            "model_version": "mv-1",
            "model_artifact_sha256": "a" * 64,
            "feature_version": "fv-1",
            "features_json": '{"pred_min":34.0}',
            "injury_capture_id": None,
            "injury_observation_ordinal": None,
            "injury_provenance_status": "not_applicable",
            "completeness": "complete",
            "missing_reasons_json": None,
        }
        return run, [snap]

    with duckdb.connect(str(cfg.duckdb_path)) as con:
        r1, s1 = _make_run_and_snap(orphan_run)
        r2, s2 = _make_run_and_snap(confirmed_run)
        assert append_prediction_run(con, r1, s1) is True
        assert append_prediction_run(con, r2, s2) is True
        # Only confirmed_run gets an availability marker; orphan_run simulates interrupted publish
        assert publish_prediction_availability(con, avail_ts, run_ids=[confirmed_run]) == 1
        con.execute("FORCE CHECKPOINT")

    manager.mark_dirty("prediction_history")
    remote.fail_commit_queue = [StorageTransientError("remote offline")]
    assert manager.sync_to_remote("prediction sync attempt").durable is False

    # Simulated restart with local file intact, AUTO_SYNC_ENABLED=false, zero new picks
    remote.fail_commit_queue = []
    restarted_app = create_app(
        settings=cfg,
        storage_backend=remote,
        simulator=MagicMock(),
        injury_service=restarted_injuries,
    )
    restarted_mgr = restarted_app.state.hf_sync.manager
    assert restarted_mgr.initialize_on_startup().ok
    assert restarted_mgr.has_pending_changes

    # Recovery MUST NOT invent available_at for orphan_run
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM prediction_snapshots").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM prediction_run_availability").fetchone() == (1,)
        assert (
            con.execute(
                "SELECT count(*) FROM prediction_run_availability WHERE run_id = ?::UUID",
                [orphan_run],
            ).fetchone()
            == (0,)
        )

    client = TestClient(restarted_app)
    with patch(
        "nba_stats.api.app.sync_finished_games_from_cdn",
        return_value={"games_ingested": 0, "player_logs_ingested": 0},
    ):
        resp = client.post(retry_path, headers={"X-Cron-Token": TEST_CRON_TOKEN})
    assert resp.status_code == 200
    assert not restarted_mgr.has_pending_changes

    # Fresh reader confirms remote durability and exact original availability timestamp
    reader_cfg = _make_settings(
        tmp_path / "reader",
        hf_dataset_repo="test/prediction-history",
        auto_sync_enabled=False,
    )
    reader_mgr = StorageManager(reader_cfg, backend=remote, sleep_fn=lambda _: None)
    assert reader_mgr.initialize_on_startup().ok
    with duckdb.connect(str(reader_cfg.duckdb_path)) as con:
        assert con.execute("SELECT count(*) FROM prediction_runs").fetchone() == (2,)
        assert con.execute("SELECT count(*) FROM prediction_run_availability").fetchone() == (1,)
        snap = latest_prediction_snapshot(con, nba_player_id=102, stat="pts", cutoff=avail_ts)
        assert snap is not None
        assert str(snap["run_id"]) == confirmed_run
        assert snap["available_at"] == avail_ts


def test_prediction_history_truncation_blocked(tmp_path: Path) -> None:
    """StorageManager blocks upload if append-only prediction history shrinks below remote baseline."""
    seed = tmp_path / "seed" / "nba.duckdb"
    _build_seed_db(seed)
    gen_ts = datetime(2026, 1, 15, 19, 0, tzinfo=UTC)
    rid = "50000000-0000-0000-0000-000000000009"
    with duckdb.connect(str(seed)) as con:
        append_prediction_run(
            con,
            {
                "run_id": rid,
                "storage_repo": None,
                "source": "simulate",
                "game_id": "G-BASE",
                "game_date": nba_today(),
                "team_id": 1,
                "opponent_team_id": 2,
                "prediction_cutoff": gen_ts,
                "generated_at": gen_ts,
                "model_version": "mv-1",
                "model_artifact_sha256": "b" * 64,
                "feature_version": "fv-1",
                "config_json": "{}",
                "injury_capture_id": None,
                "injury_provenance_status": "not_applicable",
                "injury_context_json": None,
                "completeness": "complete",
                "missing_reasons_json": None,
            },
            [],
        )
        publish_prediction_availability(con, gen_ts, run_ids=[rid])
        con.execute("FORCE CHECKPOINT")

    remote = InMemoryFakeHFBackend()
    remote.seed_from_db_path(seed, include_manifest=True)

    cfg = _make_settings(tmp_path / "pred_trunc", storage_sync_max_retries=0)
    mgr = StorageManager(cfg, backend=remote, sleep_fn=lambda _: None)
    assert mgr.initialize_on_startup().ok

    with duckdb.connect(str(cfg.duckdb_path)) as con:
        con.execute("DELETE FROM prediction_runs")
        con.execute("FORCE CHECKPOINT")

    mgr.mark_dirty("test_pred_truncation", critical=True)
    res = mgr.sync_to_remote("should block prediction truncation")
    assert res.durable is False
    assert res.state == PersistenceState.RECOVERY_REQUIRED
    assert "truncamiento" in (res.error or "").lower()
