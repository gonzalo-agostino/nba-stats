"""Reproducible 8-stage offline rehearsal for ADR-0002 safe maintenance & forward-fix recovery.

100% offline: uses synthetic fixtures (migrations 001-007) and InMemoryFakeHFBackend.
NEVER accesses production infrastructure, real Hugging Face datasets, or paid APIs.
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock

# Enforce offline environment before importing app modules.
os.environ["APP_ENV"] = "test"
for _secret_key in (
    "HF_DATASET_REPO",
    "HF_TOKEN",
    "THE_ODDS_API_KEY",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_APPLICATION_CREDENTIALS",
):
    os.environ.pop(_secret_key, None)

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import duckdb
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.data.preservation import validate_references
from nba_stats.data.storage import (
    PersistenceState,
    StorageManager,
    compute_file_sha256,
)
from tests.integral_fixture import build, contents
from tests.test_storage_reliability import InMemoryFakeHFBackend, _make_settings

REPO = "synthetic/adr0002-rehearsal"
SYNTHETIC_SECRET = "synthetic-adr0002-rehearsal-secret-0000000000"


def _insert_audit(db_path: Path, audit_id: str, reason: str) -> None:
    with duckdb.connect(str(db_path)) as con:
        cols = [r[1] for r in con.execute("PRAGMA table_info('grading_audit_log')").fetchall()]
        row = list(con.execute("SELECT * FROM grading_audit_log LIMIT 1").fetchone())
        idx = {c: i for i, c in enumerate(cols)}
        row[idx["audit_id"]] = audit_id
        if "reason" in idx:
            row[idx["reason"]] = reason
        placeholders = ",".join("?" for _ in cols)
        con.execute(f"INSERT INTO grading_audit_log VALUES ({placeholders})", row)


def run_rehearsal() -> dict[str, object]:
    stages: list[dict[str, object]] = []
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)

        # STAGE 0: Seed initial durable HF snapshot (migrations 001-007, 25 tables populated).
        seed_db = root / "seed.duckdb"
        build(seed_db)
        remote = InMemoryFakeHFBackend()
        seed_sha = remote.seed_from_db_path(seed_db)
        seed_contents = contents(seed_db)
        stages.append(
            {
                "stage": "0_seed_durable_head",
                "status": "PASS",
                "tables": len(seed_contents),
                "commits": remote.commit_call_count,
            }
        )

        # Boot an authentic second writer on seed_sha before w1 drains (for Stage 5A CAS check).
        cas_cfg = _make_settings(
            root / "cas-stale",
            hf_dataset_repo=REPO,
            storage_write_enabled=True,
            storage_require_manifest=True,
            storage_sync_max_retries=0,
        )
        cas_mgr = StorageManager(settings=cas_cfg, backend=remote)
        assert cas_mgr.initialize_on_startup().ok

        # STAGE 1: Active writer accumulates pending local mutation (DIRTY).
        w1_cfg = _make_settings(
            root / "writer1",
            hf_dataset_repo=REPO,
            storage_write_enabled=True,
            storage_auto_persist_migrations=True,
            storage_require_remote_durability=True,
            storage_allow_empty_bootstrap=False,
            storage_require_manifest=True,
            auto_sync_enabled=False,
            storage_sync_max_retries=0,
        )
        w1 = StorageManager(settings=w1_cfg, backend=remote)
        assert w1.initialize_on_startup().ok
        _insert_audit(w1_cfg.duckdb_path, "adr0002-audit-1", "ADR-0002 pending drain rehearsal")
        w1.mark_dirty("pending_local_write_before_maintenance")
        w1_status = w1.get_status()
        assert w1.state == PersistenceState.DIRTY
        assert w1_status["has_pending_changes"] is True
        assert w1_status["local_generation"] > w1_status["synced_generation"]
        dirty_contents = contents(w1_cfg.duckdb_path)
        assert dirty_contents != seed_contents
        stages.append(
            {
                "stage": "1_pending_local_changes",
                "status": "PASS",
                "state": w1_status["state"],
                "has_pending_changes": w1_status["has_pending_changes"],
            }
        )

        # STAGE 2A: Maintenance / read-only revision blocks new mutations (HTTP 503) with 0 remote writes.
        ro_api_cfg = _make_settings(
            root / "ro-api",
            hf_dataset_repo=REPO,
            storage_write_enabled=False,
            storage_auto_persist_migrations=False,
            storage_require_remote_durability=True,
            storage_allow_empty_bootstrap=False,
            storage_require_manifest=True,
            auto_sync_enabled=False,
            storage_sync_max_retries=0,
            auth_token_secret=SYNTHETIC_SECRET,
            auth_password="synthetic-password",
        )
        commits_before_ro = remote.commit_call_count
        app_ro = create_app(
            settings=ro_api_cfg,
            simulator=MagicMock(),
            odds_service=MagicMock(),
            slate_service=MagicMock(),
            injury_service=MagicMock(),
            storage_backend=remote,
        )
        with TestClient(app_ro) as client:
            r_login = client.post("/api/v1/auth/login", json={"password": "synthetic-password"})
            assert r_login.status_code == 200, r_login.text
            token = r_login.json()["access_token"]
            headers = {"Authorization": f"Bearer {token}", "X-NBA-Client-Contract": "2"}
            r_health = client.get("/api/v1/health")
            assert r_health.status_code == 200 and r_health.json()["storage_ready"] is True
            r_status = client.get("/api/v1/storage/status", headers=headers)
            assert r_status.status_code == 200 and r_status.json()["writes_enabled"] is False
            r_write = client.post(
                "/api/v1/props/parlays",
                headers=headers,
                json={
                    "game_date": "2026-12-04",
                    "label": "Blocked during maintenance",
                    "target_odds": 3.5,
                    "combined_odds": 3.6,
                    "stake_units": 1.0,
                    "legs": [
                        {
                            "pick_id": "p1",
                            "game_id": "g1",
                            "player_id": 1,
                            "player_name": "P1",
                            "team_abbreviation": "AAA",
                            "opponent_abbreviation": "BBB",
                            "stat": "pts",
                            "line": 20.5,
                            "side": "OVER",
                            "odds_decimal": 1.9,
                        }
                    ],
                },
            )
            assert r_write.status_code == 503, (r_write.status_code, r_write.text)
        assert remote.commit_call_count == commits_before_ro

        # STAGE 2B: STORAGE_AUTO_PERSIST_MIGRATIONS=false against pre-007 (schema 006) -> 0 remote commits.
        pre007_db = root / "pre007.duckdb"
        build(pre007_db, 6)
        pre007_remote = InMemoryFakeHFBackend()
        pre007_head = pre007_remote.seed_from_db_path(pre007_db)
        pre007_cfg = _make_settings(
            root / "rehearsal-pre007",
            hf_dataset_repo=REPO,
            storage_write_enabled=False,
            storage_auto_persist_migrations=False,
            storage_require_remote_durability=True,
            storage_allow_empty_bootstrap=False,
            storage_require_manifest=True,
            auto_sync_enabled=False,
            storage_sync_max_retries=0,
        )
        pre007_mgr = StorageManager(settings=pre007_cfg, backend=pre007_remote)
        assert pre007_mgr.initialize_on_startup().ok
        assert pre007_remote.commit_call_count == 0 and pre007_remote.head_sha == pre007_head
        stages.append(
            {
                "stage": "2_block_mutations_and_no_auto_persist_migrations",
                "status": "PASS",
                "write_http_status": r_write.status_code,
                "pre007_remote_commits": pre007_remote.commit_call_count,
            }
        )

        # STAGE 3: Preserve and drain pending local changes on active writer before stopping it.
        drain_res = w1.sync_to_remote("ADR-0002 drain pending before maintenance")
        assert drain_res.durable is True
        durable_head_sha = remote.head_sha
        assert durable_head_sha != seed_sha
        assert w1.state in (PersistenceState.CLEAN, PersistenceState.SYNCED)
        assert w1.get_status()["has_pending_changes"] is False
        stages.append(
            {
                "stage": "3_drain_and_preserve_pending",
                "status": "PASS",
                "durable": drain_res.durable,
                "state": w1.state.value,
            }
        )

        # STAGE 4: Isolated read_only=True verification of latest durable snapshot + manifest.
        iso_dir = root / "isolated-verify"
        iso_dir.mkdir()
        iso_db = iso_dir / "nba.duckdb"
        iso_manifest = iso_dir / "nba.duckdb.manifest.json"
        remote.download_file("data/warehouse/nba.duckdb", iso_db, revision=durable_head_sha)
        remote.download_file(
            "data/warehouse/nba.duckdb.manifest.json", iso_manifest, revision=durable_head_sha
        )
        manifest = json.loads(iso_manifest.read_text(encoding="utf-8"))
        assert compute_file_sha256(iso_db) == manifest["sha256"]
        assert len(manifest["applied_migrations"]) == 7
        with duckdb.connect(str(iso_db), read_only=True) as con:
            for table, expected_cnt in manifest["record_counts"].items():
                actual_cnt = con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
                assert actual_cnt == expected_cnt, f"{table}: {actual_cnt} != {expected_cnt}"
        validate_references(iso_db)
        assert contents(iso_db) == dirty_contents
        stages.append(
            {
                "stage": "4_isolated_readonly_verification",
                "status": "PASS",
                "migrations": len(manifest["applied_migrations"]),
                "sha256_match": True,
            }
        )

        # STAGE 5A: Concurrent / stale writer blocked by CAS (HTTP 412 -> CONFLICT).
        _insert_audit(cas_cfg.duckdb_path, "adr0002-stale-concurrent", "Stale concurrent writer")
        cas_mgr.mark_dirty("stale_concurrent_writer")
        cas_res = cas_mgr.sync_to_remote("stale concurrent writer publish")
        assert cas_res.durable is False
        assert cas_mgr.state == PersistenceState.CONFLICT
        assert remote.head_sha == durable_head_sha
        stages.append(
            {
                "stage": "5a_concurrent_writer_cas_blocked",
                "status": "PASS",
                "state": cas_mgr.state.value,
                "head_preserved": True,
            }
        )

        # STAGE 5B: Illegal restore of older snapshot over newer durable HEAD blocked by F-STORE-007.
        old_cfg = _make_settings(
            root / "old-snapshot-restore",
            hf_dataset_repo=REPO,
            storage_write_enabled=True,
            storage_require_manifest=True,
            storage_sync_max_retries=0,
        )
        old_mgr = StorageManager(settings=old_cfg, backend=remote)
        assert old_mgr.initialize_on_startup().ok
        shutil.copy2(seed_db, old_cfg.duckdb_path)
        old_mgr.mark_dirty("attempted_old_snapshot_restore")
        old_res = old_mgr.sync_to_remote("illegal rollback to old snapshot")
        assert old_res.durable is False
        assert remote.head_sha == durable_head_sha
        stages.append(
            {
                "stage": "5b_old_snapshot_restore_blocked_f_store_007",
                "status": "PASS",
                "state": old_mgr.state.value,
                "head_preserved": True,
            }
        )

        # STAGE 6: Divergent local core on restart fails closed without overwriting local DB.
        div_cfg = _make_settings(
            root / "divergent-core",
            hf_dataset_repo=REPO,
            storage_write_enabled=True,
            storage_require_manifest=True,
            storage_sync_max_retries=0,
        )
        div_cfg.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(iso_db, div_cfg.duckdb_path)
        _insert_audit(div_cfg.duckdb_path, "adr0002-unreconciled-local", "Unpublished local core")
        local_before_restart = contents(div_cfg.duckdb_path)
        div_mgr = StorageManager(settings=div_cfg, backend=remote)
        div_boot = div_mgr.initialize_on_startup()
        assert div_boot.ok is False
        assert div_mgr.state == PersistenceState.RECOVERY_REQUIRED
        assert contents(div_cfg.duckdb_path) == local_before_restart
        stages.append(
            {
                "stage": "6_divergent_local_core_fail_closed",
                "status": "PASS",
                "state": div_mgr.state.value,
                "local_preserved": True,
            }
        )

        # STAGE 7: Forward-fix read-only rehearsal (0 commits) -> single-writer resume + durable commit.
        ff_ro_cfg = _make_settings(
            root / "forward-fix-rehearsal",
            hf_dataset_repo=REPO,
            storage_write_enabled=False,
            storage_auto_persist_migrations=False,
            storage_require_remote_durability=True,
            storage_allow_empty_bootstrap=False,
            storage_require_manifest=True,
            auto_sync_enabled=False,
            storage_sync_max_retries=0,
        )
        commits_pre_ff = remote.commit_call_count
        ff_ro = StorageManager(settings=ff_ro_cfg, backend=remote)
        assert ff_ro.initialize_on_startup().ok
        assert remote.commit_call_count == commits_pre_ff
        assert contents(ff_ro_cfg.duckdb_path) == dirty_contents

        ff_live_cfg = _make_settings(
            root / "forward-fix-live",
            hf_dataset_repo=REPO,
            storage_write_enabled=True,
            storage_auto_persist_migrations=True,
            storage_require_remote_durability=True,
            storage_allow_empty_bootstrap=False,
            storage_require_manifest=True,
            auto_sync_enabled=False,
            storage_sync_max_retries=0,
        )
        ff_live = StorageManager(settings=ff_live_cfg, backend=remote)
        assert ff_live.initialize_on_startup().ok
        assert contents(ff_live_cfg.duckdb_path) == dirty_contents
        _insert_audit(ff_live_cfg.duckdb_path, "adr0002-post-recovery-1", "Post forward-fix resume")
        ff_live.mark_dirty("post_forward_fix_write")
        ff_sync = ff_live.sync_to_remote("ADR-0002 post forward-fix durable commit")
        assert ff_sync.durable is True
        assert remote.head_sha != durable_head_sha

        final_verify = root / "final-verify.duckdb"
        remote.download_file("data/warehouse/nba.duckdb", final_verify, revision=remote.head_sha)
        final_contents = contents(final_verify)
        for table, rows_map in dirty_contents.items():
            for key, digest in rows_map.items():
                assert final_contents[table].get(key) == digest, f"Mutated/lost {table}:{key}"
        with duckdb.connect(str(final_verify), read_only=True) as con:
            assert (
                con.execute(
                    "SELECT COUNT(*) FROM grading_audit_log WHERE audit_id='adr0002-post-recovery-1'"
                ).fetchone()[0]
                == 1
            )
            assert (
                con.execute(
                    "SELECT COUNT(*) FROM grading_audit_log WHERE audit_id='adr0002-audit-1'"
                ).fetchone()[0]
                == 1
            )
        stages.append(
            {
                "stage": "7_forward_fix_rehearsal_and_resume",
                "status": "PASS",
                "durable": ff_sync.durable,
                "all_prior_rows_intact": True,
            }
        )

    return {
        "adr": "ADR-0002",
        "mode": "offline_synthetic_simulated_hf",
        "stages_passed": len(stages),
        "stages_total": len(stages),
        "stages": stages,
        "limitations": [
            "RISK-01: ephemeral disk loss before remote HF confirmation remains irreversible.",
            "Does not test live Cloud Run traffic draining or real Hugging Face network latency.",
            "Does not close DEPLOY-02 (active rollback between two distinct safe binaries remains NO-GO).",
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run offline 8-stage ADR-0002 recovery rehearsal.")
    parser.add_argument("--output", type=Path, default=None, help="Optional JSON report path.")
    args = parser.parse_args()
    result = run_rehearsal()
    text = json.dumps(result, indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(text + "\n", encoding="utf-8")
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
