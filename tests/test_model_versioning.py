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

    cutoff = datetime(2025, 12, 7, 14, 0, tzinfo=UTC)
    tipoff = cutoff + timedelta(hours=4)
    context = PregameContext(
        game_id="G0018",
        boundary=HistoryBoundary.build("2025-12-07", cutoff),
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
            boundary=HistoryBoundary.build("2025-12-07", later_cutoff),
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
            boundary=HistoryBoundary.build("2025-12-07", post_cutoff),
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


def test_shadow_canonical_resolution_dedup_fail_closed_and_coverage(tmp_path: Path) -> None:
    """Verify ESPN->NBA canonical resolution, cross-ID deduplication, fail-closed guards, and coverage."""
    from nba_stats.data.prediction_history import (
        append_prediction_run,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema

    db_path = tmp_path / "shadow_res.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        create_prediction_history(con)

        # Two official finalized games on 2026-12-05 (teams 1 vs 2, and 3 vs 4 — game 2 is missed in shadow!)
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES
              ('0022601201', '2026-27', 'Regular Season', DATE '2026-12-05', 1, 2, 110, 102),
              ('0022601202', '2026-27', 'Regular Season', DATE '2026-12-05', 3, 4, 98, 95),
              -- Rescheduled / mismatched date game
              ('0022601299', '2026-27', 'Regular Season', DATE '2026-12-06', 1, 2, 115, 108)
            """
        )
        # Complete boxscore (>= 235 min) for team 1 in 0022601201
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            ) VALUES
              ('0022601201', '2026-27', 'Regular Season', DATE '2026-12-05', 101, 'Star Center', 1, 2, TRUE, 'W', 120.0, 24.0, 8.0, 6.0, 1.0, 1.0, 2.0, 2.0, 18.0, 4.0),
              ('0022601201', '2026-27', 'Regular Season', DATE '2026-12-05', 102, 'Guard Sidekick', 1, 2, TRUE, 'W', 120.0, 14.0, 4.0, 3.0, 1.0, 0.0, 1.0, 2.0, 11.0, 2.0)
            """
        )

        tipoff = datetime(2026, 12, 6, 0, 30, tzinfo=UTC)
        early_cutoff = datetime(2026, 12, 5, 15, 0, tzinfo=UTC)
        later_cutoff = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
        model_id = "lgbm-v1-phase14-20261123"

        def _insert_shadow_run(
            run_id: str,
            raw_game_id: str,
            game_date_str: str,
            team_id: int,
            opp_id: int,
            cutoff_dt: datetime,
            cand_pts: float,
            active_pts: float,
        ) -> None:
            meta = {
                "experimental": True,
                "not_included_in_official_picks": True,
                "model_id": model_id,
                "active_model_id": "legacy-prod-20261126",
                "rotation_policy": "raw",
                "prospective_eligible": True,
                "retrospective": False,
                "tipoff_utc": tipoff.isoformat(),
                "active_value": active_pts,
                "method": "lgbm_v1",
            }
            run_row = {
                "run_id": run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": raw_game_id,
                "game_date": game_date_str,
                "team_id": team_id,
                "opponent_team_id": opp_id,
                "prediction_cutoff": cutoff_dt,
                "generated_at": cutoff_dt,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps(meta),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "partial",
                "missing_reasons_json": "[]",
            }
            snap = {
                "prediction_id": deterministic_prediction_id(run_id, 1),
                "run_id": run_id,
                "snapshot_ordinal": 1,
                "storage_repo": None,
                "game_id": raw_game_id,
                "nba_player_id": 101,
                "player_name": "Star Center",
                "team_abbreviation": "AAA",
                "opponent_abbreviation": "BBB",
                "stat": "pts",
                "projected_value": cand_pts,
                "projected_minutes": 34.0,
                "intermediate_json": json.dumps(meta),
                "prediction_cutoff": cutoff_dt,
                "generated_at": cutoff_dt,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "features_json": "{}",
                "injury_capture_id": None,
                "injury_observation_ordinal": None,
                "injury_provenance_status": "missing_reference",
                "completeness": "partial",
                "missing_reasons_json": "[]",
            }
            assert append_prediction_run(con, run_row, [snap]) is True
            publish_prediction_availability(con, cutoff_dt, run_ids=[run_id])

        # 1. Early morning capture with synthetic espn_* ID (should resolve & later be superseded by official cutoff)
        _insert_shadow_run(
            "11111111-1111-4111-8111-111111111111",
            "espn_401937103",
            "2026-12-05",
            1,
            2,
            early_cutoff,
            cand_pts=21.0,
            active_pts=19.0,
        )
        # Verify synthetic ESPN capture resolves on its own before official capture arrives
        grade_espn_only = grade_prospective_shadow(con, model_id, bootstrap_replicas=50)
        assert grade_espn_only["strata_counts"]["played"] == 1
        assert grade_espn_only["resolution_diagnostics"]["synthetic_resolved_by_matchup"] == 1
        assert grade_espn_only["capture_coverage"]["official_games_on_finalized_dates"] == 2
        assert grade_espn_only["capture_coverage"]["captured_games_on_finalized_dates"] == 1
        assert grade_espn_only["capture_coverage"]["missed_games_on_finalized_dates"] == 1
        assert grade_espn_only["capture_coverage"]["game_capture_coverage_pct"] == 50.0

        cmp_espn = read_shadow_comparisons(con, model_id=model_id, stat="pts")
        assert cmp_espn["count"] == 1
        assert cmp_espn["rows"][0]["game_id"] == "0022601201"
        assert cmp_espn["rows"][0]["raw_game_id"] == "espn_401937103"
        assert cmp_espn["rows"][0]["actual_value"] == 24.0

        # 2. Later capture with official game_id for the EXACT SAME matchup -> must deduplicate to 1 row!
        _insert_shadow_run(
            "22222222-2222-4222-8222-222222222222",
            "0022601201",
            "2026-12-05",
            1,
            2,
            later_cutoff,
            cand_pts=23.5,
            active_pts=20.0,
        )
        grade_dedup = grade_prospective_shadow(con, model_id, bootstrap_replicas=50)
        assert grade_dedup["counts"]["captured_player_games"] == 1
        assert grade_dedup["strata_counts"]["played"] == 1
        assert grade_dedup["metrics_played"]["pts"]["methods"]["candidate"]["mae"] == pytest.approx(0.5, abs=1e-4)

        # 3. Fail-closed checks: date mismatch (0022601299 played on 12-06, run says 12-05) & team mismatch
        _insert_shadow_run(
            "33333333-3333-4333-8333-333333333333",
            "0022601299",
            "2026-12-05",
            5,
            6,
            later_cutoff,
            cand_pts=18.0,
            active_pts=18.0,
        )
        _insert_shadow_run(
            "44444444-4444-4444-8444-444444444444",
            "espn_mismatch",
            "2026-12-05",
            1,
            99,
            later_cutoff,
            cand_pts=18.0,
            active_pts=18.0,
        )
        grade_fail_closed = grade_prospective_shadow(con, model_id, bootstrap_replicas=50)
        assert grade_fail_closed["strata_counts"]["played"] == 1
        assert grade_fail_closed["strata_counts"]["resolution_rejected"] == 2
        assert grade_fail_closed["resolution_diagnostics"]["date_mismatch_rejected"] == 1
        assert grade_fail_closed["resolution_diagnostics"]["team_mismatch_rejected"] == 1
        # Append-only history untouched: original espn_401937103 row still preserved verbatim
        raw_espn_count = con.execute(
            "SELECT COUNT(*) FROM prediction_runs WHERE game_id = 'espn_401937103'"
        ).fetchone()[0]
        assert raw_espn_count == 1
    finally:
        con.close()


def test_props_snapshot_hook_uses_get_injuries_and_records_shadow_observability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify /api/v1/props/snapshot calls InjuryService.get_injuries and exposes shadow capture telemetry."""
    from nba_stats.api.injuries import InjuryService
    from nba_stats.api.odds import OddsService
    from nba_stats.api.security import create_access_token
    from nba_stats.data.schema import init_schema

    auth_secret = "snapshot-hook-observability-secret-123456"
    settings = Settings(
        project_root=tmp_path,
        nba_stats_data_dir=tmp_path / "data",
        nba_stats_artifacts_dir=tmp_path / "artifacts",
        app_env="test",
        auth_password="test-password",
        auth_token_secret=auth_secret,
        cron_api_token="test-cron-token-1234567890",
        hf_dataset_repo="",
        hf_token="",
        storage_write_enabled=True,
        storage_require_remote_durability=False,
    )
    settings.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(settings.duckdb_path)) as con:
        init_schema(con)
        create_prediction_history(con)

    get_injuries_calls: list[bool] = []

    def _fake_get_injuries(self: InjuryService, force_refresh: bool = False) -> dict[str, object]:
        get_injuries_calls.append(force_refresh)
        return {"by_name": {}, "by_team": {}, "history_provenance": {}}

    from types import SimpleNamespace

    monkeypatch.setattr(InjuryService, "get_injuries", _fake_get_injuries)
    monkeypatch.setattr(
        OddsService,
        "snapshot_and_track_picks",
        lambda self, *_args, **_kwargs: {"game_date": "2026-12-07", "picks_registered": 0},
    )
    monkeypatch.setattr(
        "nba_stats.api.app.WhatIfSimulator",
        lambda *args, **kwargs: SimpleNamespace(),
    )

    app = create_app(settings=settings, enable_scheduler=False)
    token, _, _ = create_access_token(auth_secret, ttl_minutes=60)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        resp = client.post("/api/v1/props/snapshot?game_date=2026-12-07", headers=headers)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        # Must have invoked InjuryService.get_injuries (not missing get_today_injuries)
        assert get_injuries_calls == [False]
        # Candidate artifacts aren't staged in tmp_path, so error is captured with explicit observability
        assert body["shadow_capture"]["ok"] is False
        assert body["shadow_capture"]["reason"] == "shadow_capture_error"
        assert body["shadow_capture"]["error_type"] == "FileNotFoundError"

        usage = client.get("/api/v1/usage/status", headers=headers)
        assert usage.status_code == 200
        obs = usage.json()["shadow_capture"]
        assert obs["total_attempts"] == 1
        assert obs["total_failures"] == 1
        assert obs["last_trigger"] == "props_snapshot"
        assert obs["last_error_type"] == "FileNotFoundError"

        grade = client.get("/api/v1/models/shadow/grade", headers=headers)
        assert grade.status_code == 200
        assert grade.json()["capture_observability"]["last_error_type"] == "FileNotFoundError"


def test_shadow_statistical_protocol_states_bootstrap_holm_and_experiment_separation(tmp_path: Path) -> None:
    """Verify shadow-eval-v1: game-clustered bootstrap, practical 2% gate, Holm-Bonferroni,
    experiment separation, weighted relative core aggregation, cumulative series, and O/U calibration."""
    from datetime import date

    from nba_stats.data.prediction_history import (
        append_prediction_run,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema
    from nba_stats.ml.shadow import (
        CORE_EVAL_STATS,
        _classify_stat_evaluation,
        _holm_bonferroni,
    )

    # 1. Unit checks for Holm-Bonferroni and 2% practical materiality gate
    adj = _holm_bonferroni({"pts": 0.004, "reb": 0.02, "ast": 0.04, "min": 0.50})
    assert adj["pts"] == pytest.approx(0.016)
    assert adj["reb"] == pytest.approx(0.06)
    assert adj["ast"] == pytest.approx(0.08)
    assert adj["min"] == pytest.approx(0.50)

    # Statistically significant (CI < 0, p_holm < 0.05) BUT only +1.2% improvement (< 2% practical gate) -> inconclusive!
    stage, status, reason = _classify_stat_evaluation(
        n_games=35,
        n_paired=350,
        improvement_mae_pct=1.2,
        delta_mae_ci95=[-0.12, -0.02],
        p_holm=0.005,
        min_practical_improvement_pct=2.0,
    )
    assert stage == "formal"
    assert status == "inconclusive"
    assert reason == "below_practical_improvement_threshold"

    # Meets both formal sample, Holm significance, AND >= 2% practical improvement -> candidate_superior
    stage_sup, status_sup, _ = _classify_stat_evaluation(
        n_games=35,
        n_paired=350,
        improvement_mae_pct=4.5,
        delta_mae_ci95=[-0.30, -0.10],
        p_holm=0.008,
        min_practical_improvement_pct=2.0,
    )
    assert (stage_sup, status_sup) == ("formal", "candidate_superior")

    # Fails Holm at formal stage -> inconclusive even if nominal 95% CI < 0
    stage_holm, status_holm, reason_holm = _classify_stat_evaluation(
        n_games=35,
        n_paired=350,
        improvement_mae_pct=3.0,
        delta_mae_ci95=[-0.20, -0.01],
        p_holm=0.12,
        min_practical_improvement_pct=2.0,
    )
    assert (stage_holm, status_holm, reason_holm) == (
        "formal",
        "inconclusive",
        "not_significant_after_holm_adjustment",
    )

    # Regression >= 2% with CI > 0 and p_holm < 0.05 -> candidate_inferior
    stage_inf, status_inf, _ = _classify_stat_evaluation(
        n_games=35,
        n_paired=350,
        improvement_mae_pct=-3.5,
        delta_mae_ci95=[0.08, 0.25],
        p_holm=0.01,
        min_practical_improvement_pct=2.0,
    )
    assert (stage_inf, status_inf) == ("formal", "candidate_inferior")

    # Below preliminary threshold (9 games) -> insufficient_sample
    stage_ins, status_ins, _ = _classify_stat_evaluation(
        n_games=9,
        n_paired=150,
        improvement_mae_pct=10.0,
        delta_mae_ci95=[-1.0, -0.4],
        p_holm=0.001,
        min_practical_improvement_pct=2.0,
    )
    assert (stage_ins, status_ins) == ("insufficient", "insufficient_sample")

    # 2. End-to-end synthetic multi-game DB test: 14 consecutive dates, 30 games, 10 players/game
    #    Also tests experiment separation, missing secondary baseline preservation, cumulative series, and O/U cal.
    db_path = tmp_path / "shadow_protocol.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        create_prediction_history(con)
        model_id = "lgbm-v1-phase14-20261123"
        start_day = date(2026, 11, 1)

        # Seed 14 consecutive dates with 12 games total (preliminary >=10 games, <30 formal; 120 player-games)
        # Candidate consistently beats active by ~10% MAE on all core stats; plus 1 run from a different active_model_id
        for g_idx in range(12):
            gdate = start_day + timedelta(days=g_idx)
            gdate_str = gdate.isoformat()
            gid = f"002260{2000 + g_idx:04d}"
            con.execute(
                """
                INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
                VALUES (?, '2026-27', 'Regular Season', ?, 1, 2, 112, 105)
                """,
                [gid, gdate],
            )
            tipoff = datetime(gdate.year, gdate.month, gdate.day, 23, 0, tzinfo=UTC)
            cutoff = datetime(gdate.year, gdate.month, gdate.day, 18, 0, tzinfo=UTC)
            run_id = str(
                __import__("uuid").uuid5(
                    __import__("uuid").NAMESPACE_DNS, f"shadow-proto-{gid}"
                )
            )
            snaps = []
            ordinal = 0
            for p_idx in range(10):
                pid = 1000 + p_idx
                # Complete team minutes = 10 * 24 = 240
                actual_min = 24.0
                actual_pts = 16.0 + (p_idx % 5) * 3.0 + (g_idx % 3)
                actual_reb = 5.0 + (p_idx % 4)
                actual_ast = 4.0 + (p_idx % 3)
                con.execute(
                    """
                    INSERT INTO player_game_logs (
                        game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                        is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
                    ) VALUES (?, '2026-27', 'Regular Season', ?, ?, ?, 1, 2, TRUE, 'W', ?, ?, ?, ?, 1, 1, 2, 2, 12, 3)
                    """,
                    [gid, gdate, pid, f"Player {pid}", actual_min, actual_pts, actual_reb, actual_ast],
                )
                actuals_map = {
                    "min": actual_min,
                    "pts": actual_pts,
                    "reb": actual_reb,
                    "ast": actual_ast,
                    "pra": actual_pts + actual_reb + actual_ast,
                    "pr": actual_pts + actual_reb,
                    "pa": actual_pts + actual_ast,
                    "ra": actual_reb + actual_ast,
                }
                for stat in CORE_EVAL_STATS:
                    ordinal += 1
                    act_v = actuals_map[stat]
                    # Active has larger error (2.0), Candidate has smaller error (1.0) -> ~50% MAE improvement
                    sign = 1.0 if (g_idx + p_idx) % 2 == 0 else -1.0
                    cand_v = round(act_v + sign * 1.0, 2)
                    active_v = round(act_v + sign * 2.0, 2)
                    meta = {
                        "experimental": True,
                        "not_included_in_official_picks": True,
                        "model_id": model_id,
                        "active_model_id": "legacy-prod-20261126",
                        "rotation_policy": "raw",
                        "prospective_eligible": True,
                        "retrospective": False,
                        "tipoff_utc": tipoff.isoformat(),
                        "active_value": active_v,
                        # Intentionally omit baseline_ewma for p_idx == 0 to verify H2H sample is NOT shrunk!
                        "baseline_ewma": None if p_idx == 0 else active_v,
                        "baseline_median_l10": None if p_idx == 0 else active_v,
                        "method": "lgbm_v1",
                    }
                    # Add synthetic O/U probabilities on pts for half the games
                    if stat == "pts":
                        line = 18.5
                        over_hit = act_v > line
                        meta["market_line"] = line
                        meta["candidate_p_over"] = 0.72 if over_hit else 0.28
                        meta["active_p_over"] = 0.52 if over_hit else 0.48
                    snaps.append({
                        "prediction_id": deterministic_prediction_id(run_id, ordinal),
                        "run_id": run_id,
                        "snapshot_ordinal": ordinal,
                        "storage_repo": None,
                        "game_id": gid,
                        "nba_player_id": pid,
                        "player_name": f"Player {pid}",
                        "team_abbreviation": "AAA",
                        "opponent_abbreviation": "BBB",
                        "stat": stat,
                        "projected_value": cand_v,
                        "projected_minutes": 24.0,
                        "intermediate_json": json.dumps(meta),
                        "prediction_cutoff": cutoff,
                        "generated_at": cutoff,
                        "model_version": model_id,
                        "model_artifact_sha256": "abc",
                        "feature_version": "nba-pregame-v1",
                        "features_json": "{}",
                        "injury_capture_id": None,
                        "injury_observation_ordinal": None,
                        "injury_provenance_status": "missing_reference",
                        "completeness": "partial",
                        "missing_reasons_json": "[]",
                    })
            run_row = {
                "run_id": run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": gid,
                "game_date": gdate_str,
                "team_id": 1,
                "opponent_team_id": 2,
                "prediction_cutoff": cutoff,
                "generated_at": cutoff,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps({"active_model_id": "legacy-prod-20261126", "rotation_policy": "raw"}),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "partial",
                "missing_reasons_json": "[]",
            }
            assert append_prediction_run(con, run_row, snaps) is True
            publish_prediction_availability(con, cutoff, run_ids=[run_id])

        # Insert 1 run from a DIFFERENT experiment cohort (active_model_id='legacy-old', policy='budget')
        other_run_id = "99999999-9999-4999-8999-999999999999"
        other_cutoff = datetime(2026, 11, 1, 17, 0, tzinfo=UTC)
        other_tipoff = datetime(2026, 11, 1, 23, 0, tzinfo=UTC)
        other_meta = {
            "active_model_id": "legacy-old",
            "rotation_policy": "budget",
            "prospective_eligible": True,
            "retrospective": False,
            "tipoff_utc": other_tipoff.isoformat(),
            "active_value": 10.0,
        }
        assert append_prediction_run(
            con,
            {
                "run_id": other_run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": "0022602000",
                "game_date": "2026-11-01",
                "team_id": 1,
                "opponent_team_id": 2,
                "prediction_cutoff": other_cutoff,
                "generated_at": other_cutoff,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps(other_meta),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "partial",
                "missing_reasons_json": "[]",
            },
            [{
                "prediction_id": deterministic_prediction_id(other_run_id, 1),
                "run_id": other_run_id,
                "snapshot_ordinal": 1,
                "storage_repo": None,
                "game_id": "0022602000",
                "nba_player_id": 1000,
                "player_name": "Player 1000",
                "team_abbreviation": "AAA",
                "opponent_abbreviation": "BBB",
                "stat": "pts",
                "projected_value": 50.0,
                "projected_minutes": 24.0,
                "intermediate_json": json.dumps(other_meta),
                "prediction_cutoff": other_cutoff,
                "generated_at": other_cutoff,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "features_json": "{}",
                "injury_capture_id": None,
                "injury_observation_ordinal": None,
                "injury_provenance_status": "missing_reference",
                "completeness": "partial",
                "missing_reasons_json": "[]",
            }],
        ) is True
        publish_prediction_availability(con, other_cutoff, run_ids=[other_run_id])

        # Reproducibility check: two identical calls with seed produce identical CIs
        g1 = grade_prospective_shadow(con, model_id, bootstrap_replicas=200, bootstrap_seed=20261204)
        g2 = grade_prospective_shadow(con, model_id, bootstrap_replicas=200, bootstrap_seed=20261204)
        assert g1 == g2

        assert g1["protocol_version"] == "shadow-eval-v1"
        assert g1["auto_promotion_enabled"] is False
        # Experiment separation: legacy-old/budget cohort MUST NOT be pooled into primary raw cohort
        assert g1["experiment"]["active_model_id"] == "legacy-prod-20261126"
        assert g1["experiment"]["rotation_policy"] == "raw"
        assert g1["experiment"]["excluded_other_experiments_snapshots"] == 1
        assert len(g1["experiment"]["available_experiments"]) == 2

        # H2H sample must include all 120 player-games (NOT shrunk to 108 by missing ewma on p_idx=0)
        pts = g1["by_stat"]["pts"]
        assert pts["n_paired"] == 120
        assert pts["n_games"] == 12
        assert pts["evaluation_stage"] == "preliminary"
        assert pts["evaluation_status"] == "candidate_superior"
        assert pts["comparison"]["improvement_mae_pct"] == pytest.approx(50.0, abs=0.1)
        assert pts["comparison"]["cluster_unit"] == "game_id"
        assert pts["head_to_head"]["candidate_wins"] == 120
        assert pts["head_to_head"]["active_wins"] == 0
        assert pts["head_to_head"]["ties"] == 0

        # Global formal status MUST remain insufficient_sample (12/14 dates, 120/2000 rows),
        # while exploratory_status captures the preliminary signal transparently!
        assert g1["evaluation"]["status"] == "insufficient_sample"
        assert g1["evaluation"]["is_formal_ready"] is False
        assert g1["evaluation"]["formal_stage"] == "preliminary"
        assert g1["evaluation"]["exploratory_status"] == "candidate_superior"
        assert g1["evaluation"]["weighted_core_relative"]["weighted_improvement_mae_pct"] == pytest.approx(50.0, abs=0.1)

        # Cumulative temporal evolution has 12 chronological date points
        assert len(g1["cumulative_evolution"]["by_stat"]["pts"]) == 12
        assert g1["cumulative_evolution"]["by_stat"]["pts"][-1]["n_rows_cum"] == 120
        assert len(g1["cumulative_evolution"]["core_weighted_relative"]) == 12

        # Over/Under calibration enabled when synthetic prospective O/U probs are present
        ou = g1["over_under_calibration"]
        assert ou["available"] is True
        assert ou["cluster_unit"] == "game_id"
        assert ou["n_paired_binary"] == 120
        assert ou["candidate"]["brier"] < ou["active"]["brier"]
        assert ou["delta_brier_candidate_minus_active"] < 0
    finally:
        con.close()
