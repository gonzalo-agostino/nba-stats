"""Verifiable bidirectional V1 <-> V2 rollback rehearsal for DEPLOY-02 (100% offline).

Spawns isolated Python subprocesses importing:
- V1: exact code from `ce5b42b` (current `main` extracted via `git archive`)
- V2: current workspace code (`integration/shadow-market-and-risk07`)

Both share an atomic filesystem-backed fake Hugging Face CAS repository (`FileBackedFakeHFBackend`)
that enforces `parent_commit` optimistic concurrency control (HTTP 412), SHA-256 checksums,
manifest validation, and F-STORE-007 preservation checks across versions.
NEVER contacts Hugging Face, Cloud Run, Vercel, or any external/paid API.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
V1_COMMIT = "ce5b42b988a3cc0484c7817c1085829e0ef1fdc8"

_SUBPROCESS_WORKER = r'''
import hashlib
import json
import os
import shutil
import subprocess
import sys
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

repo_dir = Path(sys.argv[2])
action = sys.argv[3]
workdir = Path(sys.argv[4])

os.environ["APP_ENV"] = "test"
for k in ("HF_DATASET_REPO", "HF_TOKEN", "THE_ODDS_API_KEY", "GOOGLE_CLOUD_PROJECT"):
    os.environ.pop(k, None)

from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.config import Settings
from nba_stats.data.injury_history import append_injury_capture, parse_injury_capture, publish_injury_availability, resolve_injury_players
from nba_stats.data.prediction_history import append_prediction_run, deterministic_prediction_id, publish_prediction_availability
from nba_stats.data.preservation import CRITICAL_TABLES, validate_references
from nba_stats.data.storage import (
    MANIFEST_FORMAT_VERSION,
    REMOTE_DB_PATH,
    REMOTE_MANIFEST_PATH,
    PersistenceState,
    RemoteRepoState,
    StorageConflictError,
    StorageManager,
    StorageManifest,
    StorageTransientError,
    compute_file_sha256,
    inspect_duckdb_file,
)
from nba_stats.api.paper_trading import record_grading_audit
import duckdb

try:
    from tests.integral_fixture import build, contents
except ImportError:
    build = None
    contents = None

REPO_NAME = "synthetic/deploy02-rollback"
SYNTHETIC_SECRET = "synthetic-deploy02-rollback-secret-min-32-chars"


class FileBackedFakeHFBackend:
    """Atomic file-backed CAS remote backend shared across V1 & V2 subprocesses."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.meta_path = self.base_dir / "repo_meta.json"
        if not self.meta_path.exists():
            self._save({"head_sha": None, "commits": []})

    def _load(self) -> dict[str, Any]:
        return json.loads(self.meta_path.read_text(encoding="utf-8"))

    def _save(self, data: dict[str, Any]) -> None:
        tmp = self.meta_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        tmp.replace(self.meta_path)

    @property
    def head_sha(self) -> str | None:
        return self._load()["head_sha"]

    def seed_from_db_path(self, db_path: Path, message: str = "seed_v1") -> str:
        meta = self._load()
        db_bytes = db_path.read_bytes()
        schema_ver, applied, counts = inspect_duckdb_file(db_path, require_core_tables=False)
        manifest = StorageManifest(
            format_version=MANIFEST_FORMAT_VERSION,
            timestamp_utc=datetime.now(UTC).isoformat().replace("+00:00", "Z"),
            snapshot_id=f"snap_seed_{uuid.uuid4().hex[:8]}",
            sha256=compute_file_sha256(db_path),
            size_bytes=len(db_bytes),
            schema_version=schema_ver,
            applied_migrations=applied,
            parent_commit=meta["head_sha"],
            record_counts=counts,
            writer_id="v1-seed",
            local_generation=0,
        )
        return self._store_commit(meta, db_bytes, manifest.to_json_bytes(), message)

    def _store_commit(self, meta: dict[str, Any], db_bytes: bytes, manifest_bytes: bytes, msg: str) -> str:
        sha = hashlib.sha1(f"{msg}:{len(meta['commits'])}:{hashlib.sha256(db_bytes).hexdigest()[:12]}".encode()).hexdigest()
        cdir = self.base_dir / "commits" / sha
        (cdir / "data" / "warehouse").mkdir(parents=True, exist_ok=True)
        (cdir / REMOTE_DB_PATH).write_bytes(db_bytes)
        (cdir / REMOTE_MANIFEST_PATH).write_bytes(manifest_bytes)
        meta["commits"].append({"sha": sha, "parent": meta["head_sha"], "message": msg})
        meta["head_sha"] = sha
        self._save(meta)
        return sha

    def get_repo_state(self) -> RemoteRepoState:
        meta = self._load()
        head = meta["head_sha"]
        if not head:
            return RemoteRepoState(commit_sha=None, has_db=False, has_manifest=False)
        cdir = self.base_dir / "commits" / head
        return RemoteRepoState(
            commit_sha=head,
            has_db=(cdir / REMOTE_DB_PATH).is_file(),
            has_manifest=(cdir / REMOTE_MANIFEST_PATH).is_file(),
        )

    def download_file(self, path_in_repo: str, dest_path: Path, *, revision: str | None = None) -> Path:
        meta = self._load()
        rev = revision or meta["head_sha"]
        if not rev:
            raise StorageTransientError("404 empty repo")
        src = self.base_dir / "commits" / rev / path_in_repo
        if not src.is_file():
            raise StorageTransientError(f"404 missing {path_in_repo} at {rev}")
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest_path)
        return dest_path

    def fetch_manifest(self, *, revision: str | None = None) -> StorageManifest | None:
        meta = self._load()
        rev = revision or meta["head_sha"]
        if not rev:
            return None
        p = self.base_dir / "commits" / rev / REMOTE_MANIFEST_PATH
        if not p.is_file():
            return None
        return StorageManifest.from_json_bytes(p.read_bytes())

    def commit_snapshot(
        self,
        *,
        db_path: Path,
        manifest: StorageManifest,
        commit_message: str,
        parent_commit: str | None,
    ) -> str:
        meta = self._load()
        if meta["head_sha"] is not None and parent_commit != meta["head_sha"]:
            raise StorageConflictError(
                f"HTTP 412 CAS mismatch: expected {parent_commit}, head is {meta['head_sha']}",
                expected_commit=parent_commit,
                actual_commit=meta["head_sha"],
            )
        return self._store_commit(meta, db_path.read_bytes(), manifest.to_json_bytes(), commit_message)

    def pull_models(self, project_root: Path) -> bool:
        return True


def make_settings(root_dir: Path, *, write: bool) -> Settings:
    data_dir = root_dir / "data"
    art_dir = root_dir / "artifacts"
    data_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        _env_file=None,
        project_root=root_dir,
        nba_stats_data_dir=data_dir,
        nba_stats_artifacts_dir=art_dir,
        app_env="test",
        hf_dataset_repo=REPO_NAME,
        hf_token="synthetic-token",
        the_odds_api_key="",
        auth_bypass_local=False,
        auth_password="synthetic-password",
        auth_token_secret=SYNTHETIC_SECRET,
        cron_api_token="synthetic-cron-token-minimum-24-chars",
        storage_write_enabled=write,
        storage_auto_persist_migrations=False,
        storage_require_remote_durability=True,
        storage_allow_empty_bootstrap=False,
        storage_require_manifest=True,
        auto_sync_enabled=False,
        storage_sync_max_retries=0,
    )


remote = FileBackedFakeHFBackend(repo_dir)

if action == "v1_seed":
    workdir.mkdir(parents=True, exist_ok=True)
    seed_db = workdir / "seed.duckdb"
    build(seed_db)
    sha0 = remote.seed_from_db_path(seed_db)
    cfg = make_settings(workdir / "v1-writer", write=True)
    mgr = StorageManager(settings=cfg, backend=remote)
    res = mgr.initialize_on_startup()
    assert res.ok, res
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        picks_n = con.execute("SELECT COUNT(*) FROM tracked_picks").fetchone()[0]
    print(json.dumps({"head_sha": sha0, "picks_count": picks_n, "hashes": contents(cfg.duckdb_path)}, default=str))

elif action == "v2_ro_check":
    cfg = make_settings(workdir, write=False)
    commits_before = len(remote._load()["commits"])
    app = create_app(
        settings=cfg,
        simulator=MagicMock(),
        odds_service=MagicMock(),
        slate_service=MagicMock(),
        injury_service=MagicMock(),
        storage_backend=remote,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        h = client.get("/api/v1/health")
        assert h.status_code == 200 and h.json()["storage_ready"] is True
        login = client.post("/api/v1/auth/login", json={"password": "synthetic-password"}).json()
        st = client.get(
            "/api/v1/storage/status",
            headers={"Authorization": f"Bearer {login['access_token']}"},
        )
        assert st.status_code == 200 and st.json()["writes_enabled"] is False
    commits_after = len(remote._load()["commits"])
    assert commits_after == commits_before
    print(json.dumps({"head_sha": remote.head_sha, "remote_commits_delta": commits_after - commits_before, "hashes": contents(cfg.duckdb_path)}, default=str))

elif action == "v2_write_and_publish":
    cfg = make_settings(workdir, write=True)
    mgr = StorageManager(settings=cfg, backend=remote)
    assert mgr.initialize_on_startup().ok
    now_utc = datetime.now(UTC)
    cap_id = str(uuid.uuid4())
    run_id = str(uuid.uuid4())
    payload = {
        "injuries": [
            {
                "id": "1",
                "displayName": "Denver Nuggets",
                "injuries": [
                    {
                        "status": "Out",
                        "shortComment": "DEPLOY-02 V2 rehearsal injury",
                        "athlete": {
                            "displayName": "Nikola Jokic",
                            "team": {"abbreviation": "DEN", "displayName": "Denver Nuggets"},
                        },
                    }
                ],
            }
        ]
    }
    cap, obs = parse_injury_capture(payload, capture_id=cap_id, observed_at=now_utc, storage_repo=REPO_NAME)
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        resolve_injury_players(con, obs)
        assert append_injury_capture(con, cap, obs) is True
        assert publish_injury_availability(con, now_utc, capture_ids=[cap_id]) == 1
        meta = {
            "experimental": True,
            "not_included_in_official_picks": True,
            "model_id": "lgbm-v1-phase14-20261123",
            "active_model_id": "legacy-prod-20261126",
            "rotation_policy": "raw",
            "prospective_eligible": True,
            "retrospective": False,
            "tipoff_utc": (now_utc + timedelta(hours=3)).isoformat(),
            "active_value": 24.0,
            "method": "lgbm_v1",
        }
        assert append_prediction_run(
            con,
            {
                "run_id": run_id,
                "storage_repo": REPO_NAME,
                "source": "shadow_candidate",
                "game_id": "0029900001",
                "game_date": "2026-12-09",
                "team_id": 1610612743,
                "opponent_team_id": 1610612747,
                "prediction_cutoff": now_utc,
                "generated_at": now_utc,
                "model_version": "lgbm-v1-phase14-20261123",
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps(meta),
                "injury_capture_id": cap_id,
                "injury_provenance_status": "verified_capture",
                "injury_context_json": "{}",
                "completeness": "complete",
                "missing_reasons_json": "[]",
            },
            [
                {
                    "prediction_id": deterministic_prediction_id(run_id, 1),
                    "run_id": run_id,
                    "snapshot_ordinal": 1,
                    "storage_repo": REPO_NAME,
                    "game_id": "0029900001",
                    "nba_player_id": 203999,
                    "player_name": "Nikola Jokic",
                    "team_abbreviation": "DEN",
                    "opponent_abbreviation": "LAL",
                    "stat": "pts",
                    "projected_value": 25.5,
                    "projected_minutes": 34.0,
                    "intermediate_json": json.dumps(meta),
                    "prediction_cutoff": now_utc,
                    "generated_at": now_utc,
                    "model_version": "lgbm-v1-phase14-20261123",
                    "model_artifact_sha256": "abc",
                    "feature_version": "nba-pregame-v1",
                    "features_json": "{}",
                    "injury_capture_id": cap_id,
                    "injury_observation_ordinal": None,
                    "injury_provenance_status": "verified_capture",
                    "completeness": "complete",
                    "missing_reasons_json": "[]",
                }
            ],
        ) is True
        assert publish_prediction_availability(con, now_utc, run_ids=[run_id]) == 1
        record_grading_audit(
            con,
            entity_type="pick",
            entity_id="pick-v2",
            action="deploy02_rehearsal",
            actor_role="v2-writer",
            prev_status="PENDING",
            new_status="WIN",
            prev_profit_units=None,
            new_profit_units=0.91,
            note="V2 write before rollback rehearsal",
        )
    mgr.mark_dirty("v2_phase_c_and_phase_a_writes")
    pub = mgr.sync_to_remote("V2 commit before V1 rollback test")
    assert pub.durable is True
    assert mgr.get_status()["has_pending_changes"] is False
    print(json.dumps({"head_sha": remote.head_sha, "durable": pub.durable, "hashes": contents(cfg.duckdb_path)}, default=str))

elif action == "v1_ro_rollback_check":
    cfg = make_settings(workdir, write=False)
    commits_before = len(remote._load()["commits"])
    odds_mock = MagicMock()
    odds_mock.get_performance_summary.return_value = {"total_picks": 0, "picks": [], "summary": {}}
    app = create_app(
        settings=cfg,
        simulator=MagicMock(),
        odds_service=odds_mock,
        slate_service=MagicMock(),
        injury_service=MagicMock(),
        storage_backend=remote,
        enable_scheduler=False,
    )
    with TestClient(app) as client:
        h = client.get("/api/v1/health")
        assert h.status_code == 200 and h.json()["storage_ready"] is True
        login = client.post("/api/v1/auth/login", json={"password": "synthetic-password"}).json()
        hdrs = {"Authorization": f"Bearer {login['access_token']}", "X-NBA-Client-Contract": "2"}
        perf = client.get("/api/v1/props/performance", headers=hdrs)
        assert perf.status_code == 200
        shadow_grade = client.get("/api/v1/models/shadow/grade", headers=hdrs)
        assert shadow_grade.status_code == 200
        shadow_cmp = client.get("/api/v1/models/shadow/compare", headers=hdrs)
        assert shadow_cmp.status_code == 200
    with duckdb.connect(str(cfg.duckdb_path), read_only=True) as con:
        inj_n = con.execute("SELECT COUNT(*) FROM injury_observations WHERE team_abbreviation = 'DEN'").fetchone()[0]
        snap_n = con.execute("SELECT COUNT(*) FROM prediction_snapshots").fetchone()[0]
        assert inj_n >= 1 and snap_n >= 1
    commits_after = len(remote._load()["commits"])
    assert commits_after == commits_before
    print(json.dumps({"head_sha": remote.head_sha, "remote_commits_delta": 0, "hashes": contents(cfg.duckdb_path)}, default=str))

elif action == "v1_promote_and_write":
    cfg = make_settings(workdir, write=True)
    mgr = StorageManager(settings=cfg, backend=remote)
    assert mgr.initialize_on_startup().ok
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        record_grading_audit(
            con,
            entity_type="pick",
            entity_id="pick-v1-rollback",
            action="deploy02_rollback_writer",
            actor_role="v1-writer",
            prev_status="PENDING",
            new_status="LOSS",
            prev_profit_units=None,
            new_profit_units=-1.0,
            note="Post-rollback write from V1 binary",
        )
    mgr.mark_dirty("v1_post_rollback_write")
    pub = mgr.sync_to_remote("V1 rollback writer post-rollback commit")
    assert pub.durable is True
    validate_references(cfg.duckdb_path)
    print(json.dumps({"head_sha": remote.head_sha, "durable": pub.durable, "hashes": contents(cfg.duckdb_path)}, default=str))

elif action == "v2_stale_cas_during_v1_rollback":
    v1_root = Path(sys.argv[5])
    cfg = make_settings(workdir, write=True)
    mgr = StorageManager(settings=cfg, backend=remote)
    assert mgr.initialize_on_startup().ok
    head_before_rollback = remote.head_sha
    assert mgr.remote_commit_sha == head_before_rollback

    # Promote V1 rollback writer in a separate subprocess while V2 holds stale parent_commit in memory
    v1_env = os.environ.copy()
    v1_env["PYTHONPATH"] = f"{v1_root / 'src'}{os.pathsep}{v1_root}"
    v1_env["APP_ENV"] = "test"
    for k in ("HF_DATASET_REPO", "HF_TOKEN", "THE_ODDS_API_KEY"):
        v1_env[k] = ""
    v1_rw_dir = workdir.parent / "s4_v1_rw"
    proc = subprocess.run(
        [sys.executable, str(Path(__file__)), str(v1_root), str(repo_dir), "v1_promote_and_write", str(v1_rw_dir)],
        env=v1_env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"v1_promote_and_write failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    s4_out = json.loads(proc.stdout.strip().splitlines()[-1])

    # Now the stale live V2 writer mutates local DB and attempts publish against outdated parent commit -> must fail HTTP 412 CONFLICT
    with duckdb.connect(str(cfg.duckdb_path)) as con:
        record_grading_audit(
            con,
            entity_type="pick",
            entity_id="pick-v2-stale",
            action="deploy02_stale_v2_attempt",
            actor_role="v2-stale-writer",
            prev_status="PENDING",
            new_status="WIN",
            prev_profit_units=None,
            new_profit_units=1.0,
            note="Stale V2 writer local mutation after V1 rollback",
        )
    mgr.mark_dirty("stale_v2_overwrite_attempt")
    res = mgr.sync_to_remote("Stale V2 writer overwrite attempt")
    assert res.durable is False
    assert res.status == "CONFLICT"
    assert mgr.state == PersistenceState.CONFLICT
    assert mgr.get_status()["conflict_detected"] is True
    assert remote.head_sha == s4_out["head_sha"]
    print(
        json.dumps(
            {
                "v1_rollback_write": s4_out,
                "cas_conflict_detected": True,
                "state": mgr.state.value,
                "head_sha": remote.head_sha,
            }
        )
    )
'''


def _extract_v1_tree(target_dir: Path) -> Path:
    v1_dir = target_dir / "v1_code"
    v1_dir.mkdir(parents=True, exist_ok=True)
    tar_path = target_dir / "v1.tar"
    subprocess.run(
        ["git", "archive", "-o", str(tar_path), V1_COMMIT, "src", "configs", "tests/integral_fixture.py"],
        cwd=ROOT,
        check=True,
    )
    with tarfile.open(tar_path) as tf:
        tf.extractall(v1_dir, filter="data")
    return v1_dir


def _run_worker(
    worker_script: Path,
    pythonpath_root: Path,
    repo_dir: Path,
    action: str,
    workdir: Path,
    extra_args: list[str] | None = None,
) -> dict[str, Any]:
    env = os.environ.copy()
    env["PYTHONPATH"] = f"{pythonpath_root / 'src'}{os.pathsep}{pythonpath_root}"
    env["APP_ENV"] = "test"
    for k in ("HF_DATASET_REPO", "HF_TOKEN", "THE_ODDS_API_KEY"):
        env[k] = ""
    cmd = [sys.executable, str(worker_script), str(pythonpath_root), str(repo_dir), action, str(workdir)]
    if extra_args:
        cmd.extend(extra_args)
    proc = subprocess.run(
        cmd,
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"Action {action} failed ({proc.returncode}):\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
    last_line = proc.stdout.strip().splitlines()[-1]
    return json.loads(last_line)


def run_rehearsal() -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="deploy02-rollback-") as tmp:
        root = Path(tmp)
        v1_dir = _extract_v1_tree(root)
        repo_dir = root / "fake_hf_cas"
        worker_script = root / "worker.py"
        worker_script.write_text(_SUBPROCESS_WORKER, encoding="utf-8")

        stages: list[dict[str, Any]] = []

        # Stage 0: V1 (ce5b42b) seeds durable baseline snapshot
        s0 = _run_worker(worker_script, v1_dir, repo_dir, "v1_seed", root / "s0")
        stages.append({"stage": "0_v1_seed_baseline", "status": "PASS", "head_sha": s0["head_sha"], "picks": s0["picks_count"]})

        # Stage 1: V2 boots RO over V1 durable snapshot (0 commits, storage_ready=True)
        v2_dir = root / "s1_v2_ro"
        s1 = _run_worker(worker_script, ROOT, repo_dir, "v2_ro_check", v2_dir)
        assert s1["hashes"] == s0["hashes"]
        stages.append({"stage": "1_v2_ro_over_v1", "status": "PASS", "remote_commits_delta": s1["remote_commits_delta"]})

        # Stage 2: Promote V2 single-writer -> write Phase C injuries + Phase A shadow + audit
        v2_writer_dir = root / "s2_v2_rw"
        s2 = _run_worker(worker_script, ROOT, repo_dir, "v2_write_and_publish", v2_writer_dir)
        assert s2["head_sha"] != s0["head_sha"]
        assert s2["hashes"]["tracked_picks"] == s0["hashes"]["tracked_picks"]
        stages.append({"stage": "2_v2_writer_phase_c_and_phase_a", "status": "PASS", "head_sha": s2["head_sha"]})

        # Stage 3: Drain V2 -> Rollback to V1 (ce5b42b) in RO mode (reads V2 snapshot cleanly, 0 commits)
        v1_ro_dir = root / "s3_v1_ro"
        s3 = _run_worker(worker_script, v1_dir, repo_dir, "v1_ro_rollback_check", v1_ro_dir)
        assert s3["hashes"] == s2["hashes"]
        stages.append({"stage": "3_v1_ro_rollback_over_v2", "status": "PASS", "remote_commits_delta": s3["remote_commits_delta"]})

        # Stage 4 + 5: Live stale V2 writer holds s2 parent_commit while V1 rollback writer promotes to s4;
        # stale V2 publish is then rejected by CAS (HTTP 412 CONFLICT) preserving 100% of V1+V2 rows.
        v2_stale_dir = root / "s45_v2_stale"
        s45 = _run_worker(
            worker_script,
            ROOT,
            repo_dir,
            "v2_stale_cas_during_v1_rollback",
            v2_stale_dir,
            extra_args=[str(v1_dir)],
        )
        s4 = s45["v1_rollback_write"]
        assert s4["head_sha"] != s2["head_sha"]
        for tbl, v2_hashes in s2["hashes"].items():
            if tbl == "grading_audit_log":
                assert len(s4["hashes"][tbl]) == len(v2_hashes) + 1
                assert all(
                    k in s4["hashes"][tbl] and s4["hashes"][tbl][k]["sha256"] == v2_hashes[k]["sha256"]
                    for k in v2_hashes
                )
            else:
                assert s4["hashes"][tbl] == v2_hashes, f"Parity mismatch on {tbl}"
        assert s45["cas_conflict_detected"] is True
        assert s45["head_sha"] == s4["head_sha"]
        stages.append({"stage": "4_v1_rollback_writer_preserves_v2_and_writes", "status": "PASS", "head_sha": s4["head_sha"]})
        stages.append({"stage": "5_stale_v2_cas_rejected", "status": "PASS", "state": s45["state"]})

        # Stage 6: Forward re-upgrade V1 -> V2 RO over rolled-back head confirms 100% parity
        v2_reup_dir = root / "s6_v2_reup"
        s6 = _run_worker(worker_script, ROOT, repo_dir, "v2_ro_check", v2_reup_dir)
        assert s6["hashes"] == s4["hashes"]
        stages.append({"stage": "6_v2_forward_recovery_parity", "status": "PASS", "remote_commits_delta": 0})

        return {"status": "PASS", "v1_commit": V1_COMMIT, "stages": stages}


if __name__ == "__main__":
    print(json.dumps(run_rehearsal(), indent=2))
