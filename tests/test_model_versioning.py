"""Offline tests for Phase 1.5 model registry, packaging, per-stat selection, and shadow mode."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import duckdb
import pytest
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.config import FeaturesConfig, Settings, TrainingConfig, ValidationConfig
from nba_stats.data.historical_context import HistoryBoundary
from nba_stats.data.injury_history import create_injury_history
from nba_stats.data.prediction_history import create_prediction_history
from nba_stats.features.unified import PregameContext, training_frame
from nba_stats.ml.registry import (
    load_registry,
    resolve_stat_policy,
    verify_artifact_directory,
)
from nba_stats.ml.shadow import (
    apply_per_stat_selection,
    grade_prospective_shadow,
    read_shadow_comparisons,
    run_shadow_comparison,
)
from nba_stats.ml.train import train_and_backtest
from nba_stats.simulator.what_if import WhatIfSimulator
from scripts.package_candidate_model import publish_bundle_to_hf, stage_candidate_bundle
from tests.test_leakage import _seed_synthetic_warehouse


def test_default_model_registry_schema_and_policies() -> None:
    registry = load_registry()
    assert registry.active_model_id == "legacy-prod-20261126"
    assert "lgbm-v1-phase14-20261123" in registry.shadow_model_ids

    active = registry.get_active()
    assert active.status == "active"
    assert active.feature_contract == "legacy-unversioned"

    cand = registry.get_model("lgbm-v1-phase14-20261123")
    assert cand.status == "shadow"
    assert cand.feature_contract == "nba-pregame-v1"
    assert cand.rotation_policy.primary_reference == "raw"
    assert cand.rotation_policy.role_multipliers_enabled_by_default is False
    assert cand.rotation_policy.ex_post_inputs_forbidden is True
    assert len(cand.artifact_sha256) == 11

    # Explicit per-stat policies
    assert resolve_stat_policy(cand, "pts").method == "lgbm_v1"
    assert resolve_stat_policy(cand, "stl").method == "median_l10"
    assert resolve_stat_policy(cand, "stl").is_median_not_mean is True
    assert resolve_stat_policy(cand, "blk").method == "median_l10"
    assert resolve_stat_policy(cand, "tov").decision_status == "uncertain_within_95ci"
    assert resolve_stat_policy(cand, "fg3m").method == "not_evaluated_legacy_only"
    assert resolve_stat_policy(cand, "3pm").method == "not_evaluated_legacy_only"


def test_per_stat_selection_keeps_composites_coherent_and_uses_median_for_stl_blk() -> None:
    cand = load_registry().get_model("lgbm-v1-phase14-20261123")
    lgbm_raw = {
        "min": 31.2, "pts": 22.4, "reb": 6.1, "ast": 5.5,
        "stl": 1.35, "blk": 0.88, "tov": 2.4, "pf": 2.1, "fga": 17.2, "ftm": 4.3,
    }
    medians = {"stl": 1.0, "blk": 0.0, "pts": 99.0}
    selected, methods = apply_per_stat_selection(lgbm_raw, medians, cand)

    assert selected["pts"] == pytest.approx(22.4)
    assert methods["pts"] == "lgbm_v1"
    assert selected["stl"] == pytest.approx(1.0)
    assert methods["stl"] == "median_l10"
    assert selected["blk"] == pytest.approx(0.0)
    assert methods["blk"] == "median_l10"
    # Composites strictly coherent with selected components
    assert selected["pra"] == pytest.approx(22.4 + 6.1 + 5.5)
    assert selected["pr"] == pytest.approx(22.4 + 6.1)
    assert selected["pa"] == pytest.approx(22.4 + 5.5)
    assert selected["ra"] == pytest.approx(6.1 + 5.5)
    assert methods["pra"] == "derived_sum_of_components"


def test_verify_artifact_directory_and_package_staging_dry_run(tmp_path: Path) -> None:
    model_dir = tmp_path / "cand_models"
    model_dir.mkdir()
    reg_data = json.loads(load_registry().model_dump_json())
    cand_hashes: dict[str, str] = {}
    for fname in ("metadata.json", "min_model.joblib", "pts_model.joblib"):
        p = model_dir / fname
        p.write_text(f"synthetic-{fname}", encoding="utf-8")
        cand_hashes[fname] = hashlib.file_digest(p.open("rb"), "sha256").hexdigest()
    reg_data["models"]["lgbm-v1-phase14-20261123"]["artifact_sha256"] = cand_hashes
    reg_data["models"]["lgbm-v1-phase14-20261123"]["evaluation_manifest_sha256"] = None
    reg_path = tmp_path / "registry.json"
    reg_path.write_text(json.dumps(reg_data), encoding="utf-8")

    entry = load_registry(reg_path).get_model("lgbm-v1-phase14-20261123")
    ok_check = verify_artifact_directory(model_dir, entry)
    assert ok_check["ok"] is True
    assert ok_check["verified_count"] == 3

    # Tamper detection (fail-closed)
    (model_dir / "pts_model.joblib").write_text("tampered", encoding="utf-8")
    bad_check = verify_artifact_directory(model_dir, entry)
    assert bad_check["ok"] is False
    assert "pts_model.joblib" in bad_check["mismatched"]

    # Restore and stage bundle in dry-run mode
    (model_dir / "pts_model.joblib").write_text("synthetic-pts_model.joblib", encoding="utf-8")
    staging = tmp_path / "staged"
    bundle = stage_candidate_bundle(
        "lgbm-v1-phase14-20261123", model_dir, staging, registry_path=reg_path
    )
    assert bundle["overwrites_production_files"] is False
    assert (staging / "candidate_manifest.json").exists()
    assert (staging / "SHA256SUMS.txt").exists()

    pub = publish_bundle_to_hf(
        staging, "lgbm-v1-phase14-20261123", confirm_hf_write=False, registry_path=reg_path
    )
    assert pub["published"] is False
    assert pub["dry_run"] is True


def test_shadow_mode_persists_in_pit_history_grades_strata_and_serves_readonly_api(tmp_path: Path) -> None:
    settings = Settings(project_root=tmp_path, nba_stats_data_dir=tmp_path / "data")
    settings.ensure_dirs()
    features = FeaturesConfig()
    with duckdb.connect(str(settings.duckdb_path)) as con:
        _seed_synthetic_warehouse(con, n_games=20)
        con.execute("UPDATE player_game_logs SET stl=1, blk=1, tov=1, pf=2, fga=10, ftm=2")
        create_injury_history(con)
        create_prediction_history(con)
        train = training_frame(con, features)

    train_and_backtest(
        train,
        settings,
        TrainingConfig(
            stage2_targets=["pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm"],
            derived_targets={"pra": ["pts", "reb", "ast"], "pr": ["pts", "reb"], "pa": ["pts", "ast"]},
            validation=ValidationConfig(n_splits=3, min_train_fraction=0.5, min_prior_games=2),
            lightgbm={"n_estimators": 6, "min_child_samples": 2, "n_jobs": 1, "verbosity": -1},
        ),
    )
    sim = WhatIfSimulator(settings=settings, features_config=features)
    cand_entry = load_registry().get_model("lgbm-v1-phase14-20261123")

    cutoff = datetime(2025, 12, 5, 14, 0, tzinfo=UTC)
    tipoff = cutoff + timedelta(hours=4)
    context = PregameContext(
        game_id="G0018",
        boundary=HistoryBoundary.build("2025-12-05", cutoff),
        season="2025-26",
        team_id=1,
        opponent_id=2,
        is_home=True,
        players=((101, "Star Center"), (102, "Guard Sidekick"), (999999, "DNP Bench")),
    )
    with duckdb.connect(str(settings.duckdb_path)) as con:
        # Make team total minutes >= 235 for G0018 team 1 so boxscore is complete
        con.execute("UPDATE player_game_logs SET min = 120.0 WHERE game_id = 'G0018' AND team_id = 1")
        # 1. Valid prospective run before tipoff
        res1 = run_shadow_comparison(
            con,
            sim,
            cand_entry,
            context,
            active_projections={
                101: {"min": 32.0, "pts": 20.0, "pra": 35.0},
                102: {"min": 28.0, "pts": 15.0, "pra": 25.0},
            },
            tipoff_utc=tipoff,
            game_status="SCHEDULED",
            retrospective=False,
            experimental_variant="budget",
            persist=True,
            generated_at_override=cutoff,
        )
        assert res1["experimental"] is True
        assert res1["not_included_in_official_picks"] is True
        assert res1["prospective_eligible"] is True
        assert res1["persisted"] is True
        assert res1["rotation_policy"] == "raw"

        # 2. Replay at same cutoff is idempotent
        res2 = run_shadow_comparison(
            con,
            sim,
            cand_entry,
            context,
            tipoff_utc=tipoff,
            game_status="SCHEDULED",
            experimental_variant="budget",
            persist=True,
            generated_at_override=cutoff,
        )
        assert res2["persisted"] is False
        assert res2["run_id"] == res1["run_id"]

        # 3. Second valid pregame cutoff (later before tipoff) must be deduplicated deterministically
        later_cutoff = cutoff + timedelta(hours=1)
        ctx_later = PregameContext(
            game_id="G0018",
            boundary=HistoryBoundary.build("2025-12-05", later_cutoff),
            season="2025-26",
            team_id=1,
            opponent_id=2,
            is_home=True,
            players=((101, "Star Center"), (102, "Guard Sidekick"), (999999, "DNP Bench")),
        )
        res_later = run_shadow_comparison(
            con,
            sim,
            cand_entry,
            ctx_later,
            active_projections={
                101: {"min": 32.0, "pts": 20.0, "pra": 35.0},
                102: {"min": 28.0, "pts": 15.0, "pra": 25.0},
            },
            tipoff_utc=tipoff,
            game_status="SCHEDULED",
            persist=True,
            generated_at_override=later_cutoff,
        )
        assert res_later["persisted"] is True

        # 4. Post-tipoff / retrospective run must NEVER be counted as prospective
        post_cutoff = tipoff + timedelta(hours=1)
        ctx_post = PregameContext(
            game_id="G0018",
            boundary=HistoryBoundary.build("2025-12-05", post_cutoff),
            season="2025-26",
            team_id=1,
            opponent_id=2,
            is_home=True,
            players=((101, "Star Center"),),
        )
        res_post = run_shadow_comparison(
            con,
            sim,
            cand_entry,
            ctx_post,
            tipoff_utc=tipoff,
            game_status="FINAL",
            retrospective=True,
            injury_capture_id="00000000-0000-0000-0000-000000000001",
            persist=True,
            generated_at_override=post_cutoff,
        )
        assert res_post["prospective_eligible"] is False
        assert res_post["injury_capture_verified"] is False
        assert res_post["injury_capture_id"] is None

        # Read back deduplicated shadow comparisons
        view = read_shadow_comparisons(con, model_id=cand_entry.model_id)
        assert view["experimental"] is True
        assert view["count"] > 0

        # Grade prospective shadow: deduplicated, excludes post-tipoff, separates played vs unknown_absence, paired + bootstrap
        grade = grade_prospective_shadow(con, cand_entry.model_id, bootstrap_replicas=50)
        assert grade["counts"]["excluded_non_prospective_snapshots"] > 0
        assert grade["counts"]["deduplicated_prospective_snapshots"] < grade["counts"]["raw_snapshots"]
        assert grade["strata_counts"]["played"] >= 2
        assert grade["strata_counts"]["unknown_absence"] >= 1
        assert grade["progress"]["consecutive_nba_dates"] >= 1
        assert "pts" in grade["metrics_played"]
        assert "candidate" in grade["metrics_played"]["pts"]["methods"]
        assert "active" in grade["metrics_played"]["pts"]["methods"]
        assert grade["metrics_played"]["pts"]["methods"]["candidate"]["mae_ci95"] is not None

    # Verify authenticated read-only & capture endpoints in FastAPI app
    app = create_app(settings=settings, enable_scheduler=False)
    client = TestClient(app)
    assert client.get("/api/v1/models/registry").status_code == 401
    assert client.get("/api/v1/models/shadow/compare").status_code == 401
    assert client.get("/api/v1/models/shadow/grade").status_code == 401
    assert client.post("/api/v1/models/shadow/capture").status_code == 401


def test_shadow_capture_endpoint_downloads_loads_and_persists_without_modifying_official_picks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """End-to-end offline regression test for POST /api/v1/models/shadow/capture (exercises _get_shadow_simulator)."""
    import shutil

    from nba_stats.api import app as api_app
    from nba_stats.api.security import create_access_token
    from nba_stats.data.schema import init_schema
    from nba_stats.data.storage import REMOTE_DB_PATH
    from nba_stats.ml.registry import ModelRegistry, ModelRegistryEntry
    from tests.test_storage_reliability import InMemoryFakeHFBackend

    data_dir = tmp_path / "data"
    artifacts_dir = tmp_path / "artifacts"
    origin = "https://example.test"
    auth_secret = "shadow-test-auth-signing-secret-123456789"
    settings = Settings(
        project_root=tmp_path,
        nba_stats_data_dir=data_dir,
        nba_stats_artifacts_dir=artifacts_dir,
        app_env="test",
        auth_password="offline-shadow-password",
        auth_token_secret=auth_secret,
        cors_origins=origin,
        cron_api_token="test-cron-token-1234567890",
        hf_dataset_repo="offline-test/nba-stats-data",
        hf_token="",
        storage_write_enabled=True,
        storage_require_remote_durability=True,
    )
    settings.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
    settings.models_dir.mkdir(parents=True, exist_ok=True)

    with duckdb.connect(str(settings.duckdb_path)) as con:
        init_schema(con)
        _seed_synthetic_warehouse(con, n_games=20)
        con.execute("UPDATE player_game_logs SET stl=1, blk=1, tov=1, pf=2, fga=10, ftm=2")
        create_injury_history(con)
        create_prediction_history(con)
        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker,
                line, side, odds_decimal, projected_value, edge, status, created_at
            ) VALUES (
                'official-pick-1', '2025-12-05', 'G0018', 101, 'Star Center',
                'AAA', 'BBB', 'pts', 'testbook',
                19.5, 'OVER', 1.91, 21.0, 1.5, 'PENDING', CURRENT_TIMESTAMP
            )
            """
        )
        df = training_frame(con, FeaturesConfig())

    train_and_backtest(
        df,
        settings,
        TrainingConfig(
            stage2_targets=["pts", "reb", "ast", "stl", "blk", "tov", "pf", "fga", "ftm"],
            derived_targets={"pra": ["pts", "reb", "ast"], "pr": ["pts", "reb"], "pa": ["pts", "ast"]},
            validation=ValidationConfig(n_splits=3, min_train_fraction=0.5, min_prior_games=2),
            lightgbm={"n_estimators": 6, "min_child_samples": 2, "n_jobs": 1, "verbosity": -1},
        ),
    )

    # Place candidate bundle in a separate offline "remote" folder; leave artifacts/candidates/<id> empty
    # so _get_shadow_simulator MUST execute the hf_hub_download -> Path(...) -> SHA-256 verification path.
    remote_src = tmp_path / "offline_hf_remote"
    remote_src.mkdir()
    artifact_hashes: dict[str, str] = {}
    for p in sorted(settings.models_dir.iterdir()):
        if p.is_file():
            dst = remote_src / p.name
            shutil.copy2(p, dst)
            artifact_hashes[p.name] = hashlib.sha256(dst.read_bytes()).hexdigest()

    cand_id = "lgbm-v1-offline-shadow-test"
    registry = ModelRegistry(
        schema_version="1.0",
        active_model_id="legacy-prod-test",
        shadow_model_ids=[cand_id],
        models={
            "legacy-prod-test": ModelRegistryEntry(
                model_id="legacy-prod-test",
                status="active",
                data_snapshot_commit="offline-snap",
                data_snapshot_sha256="0" * 64,
                feature_contract="nba-pregame-v1",
                artifact_location="local://models",
                artifact_sha256=artifact_hashes,
            ),
            cand_id: ModelRegistryEntry(
                model_id=cand_id,
                status="shadow",
                data_snapshot_commit="offline-snap",
                data_snapshot_sha256="0" * 64,
                feature_contract="nba-pregame-v1",
                artifact_location=f"hf://datasets/offline-test/nba-stats-data/artifacts/candidates/{cand_id}/",
                artifact_remote_commit="offline-rev-0001",
                artifact_sha256=artifact_hashes,
            ),
        },
    )

    # Stub ONLY external network/HF boundaries; do NOT mock _get_shadow_simulator or _run_shadow_capture_for_date
    import huggingface_hub

    import nba_stats.ml.registry as reg_mod
    from nba_stats.api.injuries import InjuryService
    from nba_stats.api.slate import SlateService

    download_calls: list[str] = []

    def _offline_hf_download(repo_id: str, filename: str, **kwargs: object) -> str:
        download_calls.append(filename)
        fname = Path(filename).name
        return str(remote_src / fname)

    tipoff_future = datetime.now(UTC) + timedelta(hours=3)
    slate_date = tipoff_future.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    pregame = {
        "game_id": "G-FUTURE",
        "home_team_id": 1,
        "home_abbr": "AAA",
        "away_team_id": 2,
        "away_abbr": "BBB",
        "game_status": "7:30 PM EST",
        "status_name": "STATUS_SCHEDULED",
        "commence_time_utc": tipoff_future.isoformat(),
        "game_state": "pre",
        "schedule_source": "espn_scoreboard",
    }
    monkeypatch.setattr(huggingface_hub, "hf_hub_download", _offline_hf_download)
    monkeypatch.setattr(reg_mod, "load_registry", lambda *_a, **_kw: registry)
    monkeypatch.setattr(
        SlateService,
        "get_today_slate",
        lambda _self, game_date=None, force_refresh=False: {
            "games": [pregame, {**pregame, "game_id": "G-POSTPONED", "status_name": "STATUS_POSTPONED"}]
        },
    )
    monkeypatch.setattr(
        InjuryService,
        "get_injuries",
        lambda _self, force_refresh=False: {
            "out_by_team": {},
            "questionable_by_team": {},
            "capture_id": None,
        },
    )
    backend = InMemoryFakeHFBackend()
    initial_head = backend.seed_from_db_path(settings.duckdb_path, include_manifest=True)
    app = create_app(settings=settings, enable_scheduler=False, storage_backend=backend)
    monkeypatch.setattr(api_app, "nba_today", lambda: date.fromisoformat(slate_date))
    cron_headers = {"X-Cron-Token": "test-cron-token-1234567890"}
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/models/shadow/capture",
            headers=cron_headers,
        )
        assert resp.status_code == 200, resp.text
        token, _, _ = create_access_token(auth_secret, ttl_minutes=60)
        headers = {"Authorization": f"Bearer {token}", "Origin": origin}
        # Both routes must coexist with an open writer on the live warehouse.
        with duckdb.connect(str(settings.duckdb_path)):
            comparison = client.get(
                f"/api/v1/models/shadow/compare?game_date={slate_date}&stat=pts&limit=150",
                headers=headers,
            )
            grade = client.get("/api/v1/models/shadow/grade", headers=headers)
        assert comparison.status_code == 200, comparison.text
        assert comparison.headers["access-control-allow-origin"] == origin
        assert comparison.json()["rows"]
        assert all(row["prospective_eligible"] for row in comparison.json()["rows"])
        assert grade.status_code == 200, grade.text
        assert grade.headers["access-control-allow-origin"] == origin
        assert grade.json()["counts"]["captured_player_games"] > 0
        assert client.get("/api/v1/models/shadow/grade", headers=cron_headers).json() == grade.json()
        assert client.get("/api/v1/models/shadow/compare", headers=cron_headers).status_code == 403
    body = resp.json()
    assert body["game_date"] == slate_date
    assert body["captured_runs"] >= 1
    assert all(team["prospective_eligible"] for team in body["teams"])
    assert body["skipped_games"] == [
        {"game_id": "G-POSTPONED", "reason": "game_postponed_or_suspended"}
    ]
    assert body["persistence"]["durable"] is True
    assert backend.head_sha != initial_head
    assert len(download_calls) == len(artifact_hashes)
    assert (settings.artifacts_dir / "candidates" / cand_id / "min_model.joblib").is_file()

    # Verify shadow predictions persisted AND official tracked_picks untouched
    published_db = backend.download_file(REMOTE_DB_PATH, tmp_path / "published.duckdb")
    with duckdb.connect(str(published_db), read_only=True) as con:
        shadow_runs = con.execute(
            "SELECT COUNT(*) FROM prediction_runs WHERE source = 'shadow_candidate'"
        ).fetchone()[0]
        assert shadow_runs >= 1
        picks = con.execute(
            "SELECT pick_id, status, projected_value, edge FROM tracked_picks"
        ).fetchall()
        assert picks == [("official-pick-1", "PENDING", 21.0, 1.5)]
