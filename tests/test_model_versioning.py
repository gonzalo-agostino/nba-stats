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


def test_shadow_phase_a_cohorts_bettable_separation_and_no_silent_fallback(tmp_path: Path) -> None:
    """Verify bettable-vs-auxiliary separation, symmetric >=20m rotation cohort, and zero silent fallback."""
    from nba_stats.data.prediction_history import (
        append_prediction_run,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema
    from nba_stats.ml.shadow import BETTABLE_CORE_STATS, ROTATION_MIN_PROJECTED_MINUTES

    db_path = tmp_path / "phase_a_cohorts.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        create_prediction_history(con)

        con.execute(
            """
            INSERT INTO teams VALUES
                (1, 'DEN', 'Denver Nuggets', 'Nuggets', 'Denver', 'CO', 1976),
                (2, 'LAL', 'Los Angeles Lakers', 'Lakers', 'Los Angeles', 'CA', 1948),
                (3, 'BOS', 'Boston Celtics', 'Celtics', 'Boston', 'MA', 1946),
                (4, 'MIA', 'Miami Heat', 'Heat', 'Miami', 'FL', 1988)
            """
        )
        con.execute(
            """
            INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES
                (101, 'Starter Wing', 'F', 'F', 1, TRUE),
                (102, 'Threshold Guard', 'G', 'G', 1, TRUE),
                (103, 'Deep Bench', 'G', 'G', 1, TRUE),
                (104, 'Boxscore Filler', 'C', 'C', 1, TRUE)
            """
        )
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES
                ('0022602001', '2026-27', 'Regular Season', DATE '2026-12-05', 1, 2, 112, 104),
                ('0022602002', '2026-27', 'Regular Season', DATE '2026-12-06', 1, 3, 108, 101),
                ('0022602003', '2026-27', 'Regular Season', DATE '2026-12-07', 1, 4, 115, 109)
            """
        )

        # Complete team boxscores (>= 235 min) across 3 dates
        for gid, gdate, opp in [
            ("0022602001", "2026-12-05", 2),
            ("0022602002", "2026-12-06", 3),
            ("0022602003", "2026-12-07", 4),
        ]:
            con.execute(
                """
                INSERT INTO player_game_logs (
                    game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                    is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
                ) VALUES
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 101, 'Starter Wing', 1, ?, TRUE, 'W', 33.0, 20.0, 6.0, 4.0, 1.0, 1.0, 2.0, 2.0, 15.0, 3.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 102, 'Threshold Guard', 1, ?, TRUE, 'W', 21.0, 14.0, 4.0, 5.0, 1.0, 0.0, 1.0, 2.0, 11.0, 2.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 103, 'Deep Bench', 1, ?, TRUE, 'W', 12.0, 8.0, 2.0, 2.0, 0.0, 0.0, 1.0, 1.0, 6.0, 1.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 104, 'Boxscore Filler', 1, ?, TRUE, 'W', 176.0, 60.0, 28.0, 14.0, 5.0, 3.0, 8.0, 12.0, 45.0, 10.0)
                """,
                [gid, gdate, opp] * 4,
            )

        model_id = "lgbm-v1-phase14-20261123"
        stats_list = [
            "pts", "reb", "ast", "pra", "pr", "pa", "ra",
            "min", "stl", "blk", "tov", "pf", "fga", "ftm",
        ]
        # Starter avg=(29+33)/2=31 >= 20, Threshold avg=(19+21)/2=20 >= 20, Bench avg=(14+16)/2=15 < 20
        player_specs = [
            (101, "Starter Wing", 29.0, 33.0, {"min": 33.0, "pts": 20.0, "reb": 6.0, "ast": 4.0, "stl": 1.0, "blk": 1.0, "tov": 2.0, "pf": 2.0, "fga": 15.0, "ftm": 3.0}),
            (102, "Threshold Guard", 19.0, 21.0, {"min": 21.0, "pts": 14.0, "reb": 4.0, "ast": 5.0, "stl": 1.0, "blk": 0.0, "tov": 1.0, "pf": 2.0, "fga": 11.0, "ftm": 2.0}),
            (103, "Deep Bench", 14.0, 16.0, {"min": 12.0, "pts": 8.0, "reb": 2.0, "ast": 2.0, "stl": 0.0, "blk": 0.0, "tov": 1.0, "pf": 1.0, "fga": 6.0, "ftm": 1.0}),
        ]

        games_meta = [
            ("11111111-1111-4111-8111-111111111101", "0022602001", "2026-12-05", 2, "LAL"),
            ("11111111-1111-4111-8111-111111111102", "0022602002", "2026-12-06", 3, "BOS"),
            ("11111111-1111-4111-8111-111111111103", "0022602003", "2026-12-07", 4, "MIA"),
        ]
        for g_idx, (run_id, gid, gdate, opp_id, opp_abbr) in enumerate(games_meta):
            base_day = datetime(2026, 12, 5 + g_idx, tzinfo=UTC)
            cutoff_dt = base_day + timedelta(hours=20)
            tipoff_dt = base_day + timedelta(hours=23)
            run_row = {
                "run_id": run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": gid,
                "game_date": gdate,
                "team_id": 1,
                "opponent_team_id": opp_id,
                "prediction_cutoff": cutoff_dt,
                "generated_at": cutoff_dt,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps({
                    "experimental": True,
                    "not_included_in_official_picks": True,
                    "model_id": model_id,
                    "active_model_id": "legacy-prod-20261126",
                    "rotation_policy": "raw",
                    "prospective_eligible": True,
                    "retrospective": False,
                    "tipoff_utc": tipoff_dt.isoformat(),
                }),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "complete",
                "missing_reasons_json": "[]",
            }
            snaps = []
            ordinal = 0
            for pid, pname, act_min, cand_min, actuals in player_specs:
                actuals_full = {
                    **actuals,
                    "pra": actuals["pts"] + actuals["reb"] + actuals["ast"],
                    "pr": actuals["pts"] + actuals["reb"],
                    "pa": actuals["pts"] + actuals["ast"],
                    "ra": actuals["reb"] + actuals["ast"],
                }
                for st in stats_list:
                    ordinal += 1
                    act_y = actuals_full[st]
                    if st == "min":
                        act_pred, cand_pred = act_min, cand_min
                    elif st in {"stl", "blk"}:
                        # Candidate crushes non-bettable defensive props; Active is far off
                        act_pred = act_y + 4.0
                        cand_pred = act_y + 0.1
                    elif pid == 103:
                        # On deep bench (<20m), Candidate crushes Active -> inflates "all" vs "rotation"
                        act_pred = act_y + 10.0
                        cand_pred = act_y + 0.1
                    else:
                        # On rotation players' bettable props, Active is closer than Candidate!
                        act_pred = act_y - 0.5
                        cand_pred = act_y + 2.0 + 0.1 * g_idx
                    meta = {
                        "experimental": True,
                        "not_included_in_official_picks": True,
                        "model_id": model_id,
                        "active_model_id": "legacy-prod-20261126",
                        "rotation_policy": "raw",
                        "prospective_eligible": True,
                        "retrospective": False,
                        "tipoff_utc": tipoff_dt.isoformat(),
                        "active_value": act_pred,
                        "baseline_ewma": act_y + 1.0,
                        "baseline_median_l10": act_y + 1.0,
                        "method": "lgbm_v1",
                    }
                    snaps.append({
                        "prediction_id": deterministic_prediction_id(run_id, ordinal),
                        "run_id": run_id,
                        "snapshot_ordinal": ordinal,
                        "storage_repo": None,
                        "game_id": gid,
                        "nba_player_id": pid,
                        "player_name": pname,
                        "team_abbreviation": "DEN",
                        "opponent_abbreviation": opp_abbr,
                        "stat": st,
                        "projected_value": cand_pred,
                        "projected_minutes": cand_min,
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
                        "completeness": "complete",
                        "missing_reasons_json": "[]",
                    })
            assert append_prediction_run(con, run_row, snaps) is True
            publish_prediction_availability(con, cutoff_dt, run_ids=[run_id])

        g_all = grade_prospective_shadow(con, model_id, cohort="all", bootstrap_replicas=120, bootstrap_seed=42)
        g_rot = grade_prospective_shadow(con, model_id, cohort="rotation", bootstrap_replicas=120, bootstrap_seed=42)
        g_mkt = grade_prospective_shadow(con, model_id, cohort="market_lines", bootstrap_replicas=120, bootstrap_seed=42)

        assert g_all["counts"]["played_player_games"] == 9
        assert g_all["cohort_info"]["counts"]["player_games"] == 9

        # Symmetric >= 20.0 projected minutes filter: includes 101 (avg 32) and 102 (avg 20), excludes 103 (avg 15)
        assert g_rot["cohort_info"]["cohort_requested"] == "rotation"
        assert g_rot["cohort_info"]["cohort_applied"] == "rotation"
        assert g_rot["cohort_info"]["silent_fallback_occurred"] is False
        assert g_rot["cohort_info"]["rotation_min_projected_minutes"] == ROTATION_MIN_PROJECTED_MINUTES == 20.0
        assert g_rot["cohort_info"]["counts"]["player_games"] == 6
        assert g_rot["cohort_info"]["cohort_evaluable_player_games"] == 6
        assert g_rot["cohort_info"]["cohort_consecutive_nba_dates"] == 3
        assert g_rot["by_stat"]["pts"]["n_paired"] == 6

        # Primary 7-prop bettable summary excludes MIN, STL, BLK completely
        bet_rel = g_rot["evaluation"]["weighted_bettable_relative"]
        assert set(bet_rel["stats_included"]) == set(BETTABLE_CORE_STATS)
        assert "min" not in bet_rel["stats_included"]
        assert "stl" not in bet_rel["stats_included"]
        assert "blk" not in bet_rel["stats_included"]
        assert bet_rel["weighted_improvement_mae_pct"] < 0.0
        assert len(g_rot["cumulative_evolution"]["bettable_weighted_relative"]) == 3

        # Auxiliary stats live in by_stat / minutes_diagnostic without polluting bettable Holm family
        assert g_rot["by_stat"]["stl"]["is_bettable"] is False
        assert g_rot["by_stat"]["stl"]["p_value_holm_bettable"] is None
        assert g_rot["by_stat"]["stl"]["bettable_evaluation_status"] is None
        assert g_rot["by_stat"]["stl"]["comparison"]["improvement_mae_pct"] > 50.0
        assert g_rot["by_stat"]["blk"]["is_bettable"] is False
        assert g_rot["by_stat"]["min"]["is_bettable"] is False
        assert g_rot["evaluation"]["minutes_diagnostic"] is not None
        assert g_rot["evaluation"]["minutes_diagnostic"]["comparison"]["improvement_mae_pct"] > 50.0

        # Zero silent fallback when market_lines cohort has 0 matched lines
        assert g_mkt["cohort_info"]["cohort_requested"] == "market_lines"
        assert g_mkt["cohort_info"]["cohort_applied"] == "market_lines"
        assert g_mkt["cohort_info"]["silent_fallback_occurred"] is False
        assert g_mkt["cohort_info"]["counts"]["player_games"] == 0
        assert g_mkt["cohort_info"]["cohort_evaluable_player_games"] == 0
        assert g_mkt["evaluation"]["weighted_bettable_relative"]["n_games"] == 0
        assert g_mkt["evaluation"]["bettable_evaluation"]["status"] == "insufficient_sample"
        assert g_mkt["evaluation"]["bettable_evaluation"]["is_formal_ready"] is False
    finally:
        con.close()


def test_shadow_phase_a_causal_market_evaluation_disagreements_bootstrap_and_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify causal odds matching, deterministic line selection, disagreement buckets, bootstrap CIs, DNP VOID, and API contracts."""
    from nba_stats.api.odds import AUTO_TRACK_EXCLUDED_STATS, DEFAULT_MIN_EDGE_BY_STAT, OddsService
    from nba_stats.api.security import create_access_token
    from nba_stats.data.odds_history import (
        append_observations,
        parse_observations,
        publish_availability,
    )
    from nba_stats.data.prediction_history import (
        append_prediction_run,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema
    from nba_stats.ml.shadow import MARKET_LINE_SELECTION_POLICY, MARKET_PROTOCOL_VERSION

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("HF_DATASET_REPO", "")
    monkeypatch.setenv("HF_TOKEN", "")
    monkeypatch.setenv("THE_ODDS_API_KEY", "")

    auth_secret = "phase-a-market-secret-1234567890-secure"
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
    con = duckdb.connect(str(settings.duckdb_path))
    try:
        init_schema(con)
        create_prediction_history(con)

        con.execute(
            """
            INSERT INTO teams VALUES
                (1, 'DEN', 'Denver Nuggets', 'Nuggets', 'Denver', 'CO', 1976),
                (2, 'LAL', 'Los Angeles Lakers', 'Lakers', 'Los Angeles', 'CA', 1948)
            """
        )
        con.execute(
            """
            INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES
                (101, 'Star Center', 'C', 'C', 1, TRUE),
                (102, 'Guard Sidekick', 'G', 'G', 1, TRUE),
                (103, 'Wing Scorer', 'F', 'F', 1, TRUE),
                (104, 'Stretch Four', 'F', 'F', 1, TRUE),
                (105, 'Excluded Prop', 'G', 'G', 1, TRUE),
                (106, 'Minutes Filler', 'C', 'C', 1, TRUE),
                (107, 'DNP Bench', 'G', 'G', 1, TRUE),
                (201, 'Twin Player', 'G', 'G', 1, TRUE),
                (202, 'Twin Player', 'F', 'F', 2, TRUE)
            """
        )
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES
                ('0022603001', '2026-27', 'Regular Season', DATE '2026-12-05', 1, 2, 118, 109),
                ('0022603002', '2026-27', 'Regular Season', DATE '2026-12-06', 1, 2, 114, 107),
                ('0022603003', '2026-27', 'Regular Season', DATE '2026-12-07', 1, 2, 111, 103)
            """
        )

        # Complete team boxscores (>=235m), including DNP player 107 with min=0.0
        for gid, gdate in [
            ("0022603001", "2026-12-05"),
            ("0022603002", "2026-12-06"),
            ("0022603003", "2026-12-07"),
        ]:
            con.execute(
                """
                INSERT INTO player_game_logs (
                    game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                    is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
                ) VALUES
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 101, 'Star Center', 1, 2, TRUE, 'W', 32.0, 25.0, 9.0, 5.0, 1.0, 1.0, 2.0, 2.0, 16.0, 4.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 102, 'Guard Sidekick', 1, 2, TRUE, 'W', 30.0, 18.0, 4.0, 6.0, 1.0, 0.0, 1.0, 2.0, 13.0, 2.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 103, 'Wing Scorer', 1, 2, TRUE, 'W', 29.0, 17.0, 5.0, 3.0, 1.0, 0.0, 1.0, 2.0, 12.0, 2.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 104, 'Stretch Four', 1, 2, TRUE, 'W', 28.0, 15.0, 6.0, 2.0, 0.0, 1.0, 1.0, 2.0, 11.0, 2.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 105, 'Excluded Prop', 1, 2, TRUE, 'W', 16.0, 10.0, 5.0, 4.0, 0.0, 0.0, 1.0, 1.0, 8.0, 1.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 106, 'Minutes Filler', 1, 2, TRUE, 'W', 100.0, 20.0, 10.0, 5.0, 2.0, 1.0, 2.0, 4.0, 14.0, 3.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 107, 'DNP Bench', 1, 2, TRUE, 'W', 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0),
                    (?, '2026-27', 'Regular Season', CAST(? AS DATE), 201, 'Twin Player', 1, 2, TRUE, 'W', 24.0, 12.0, 3.0, 2.0, 0.0, 0.0, 1.0, 1.0, 9.0, 1.0)
                """,
                [gid, gdate] * 8,
            )

        # Link canonical events evt_m1..m3 via prop_lines (quotes read solely from odds_observations)
        for ev_id, gdate, fetched_at in [
            ("evt_m1", "2026-12-05", datetime(2026, 12, 5, 20, 0, tzinfo=UTC)),
            ("evt_m2", "2026-12-06", datetime(2026, 12, 6, 20, 0, tzinfo=UTC)),
            ("evt_m3", "2026-12-07", datetime(2026, 12, 7, 20, 0, tzinfo=UTC)),
        ]:
            con.execute(
                """
                INSERT INTO prop_lines VALUES
                    (CAST(? AS DATE), ?, 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel', 'Star Center', 'star center', 'pts', 21.5, 1.91, 1.90, ?)
                """,
                [gdate, ev_id, fetched_at],
            )

        # Seed causal + non-causal odds captures across evt_m1..m3
        d1_cutoff = datetime(2026, 12, 5, 22, 0, tzinfo=UTC)
        d2_cutoff = datetime(2026, 12, 6, 22, 0, tzinfo=UTC)
        d3_cutoff = datetime(2026, 12, 7, 22, 0, tzinfo=UTC)

        def _seed_odds(
            cap_id: str,
            ev_id: str,
            bm_key: str,
            observed_at: datetime,
            available_at: datetime | None,
            markets: list[dict[str, object]],
        ) -> None:
            rows = parse_observations(
                {"bookmakers": [{"key": bm_key, "last_update": (observed_at - timedelta(minutes=2)).isoformat(), "markets": markets}]},
                capture_id=cap_id,
                event_id=ev_id,
                observed_at=observed_at,
                storage_repo=None,
            )
            OddsService._resolve_observation_players(con, rows)
            append_observations(con, rows)
            if available_at is not None:
                publish_availability(con, available_at, capture_ids=[cap_id])

        # evt_m1: earlier draftkings (20.5) MUST lose to newer/preferred fanduel main line (21.5, 1.91/1.90),
        # while alt line (24.5, 2.80/1.45) and post-decision/pre-tipoff capture (23:30Z) MUST be ignored!
        _seed_odds(
            "aaaa0001-0000-4000-8000-000000000001",
            "evt_m1",
            "draftkings",
            datetime(2026, 12, 5, 18, 0, tzinfo=UTC),
            datetime(2026, 12, 5, 18, 5, tzinfo=UTC),
            [
                {
                    "key": "player_points",
                    "outcomes": [
                        {"name": "Over", "point": 20.5, "price": 1.92, "description": "Star Center"},
                        {"name": "Under", "point": 20.5, "price": 1.88, "description": "Star Center"},
                    ],
                }
            ],
        )
        _seed_odds(
            "aaaa0001-0000-4000-8000-000000000002",
            "evt_m1",
            "fanduel",
            datetime(2026, 12, 5, 20, 0, tzinfo=UTC),
            datetime(2026, 12, 5, 20, 5, tzinfo=UTC),
            [
                {
                    "key": "player_points",
                    "outcomes": [
                        # Alt line (more skewed) vs balanced main line (21.5: 1.91 vs 1.90)
                        {"name": "Over", "point": 24.5, "price": 2.80, "description": "Star Center"},
                        {"name": "Under", "point": 24.5, "price": 1.45, "description": "Star Center"},
                        {"name": "Over", "point": 21.5, "price": 1.91, "description": "Star Center"},
                        {"name": "Under", "point": 21.5, "price": 1.90, "description": "Star Center"},
                        {"name": "Over", "point": 15.5, "price": 1.95, "description": "Guard Sidekick"},
                        {"name": "Under", "point": 15.5, "price": 1.85, "description": "Guard Sidekick"},
                        {"name": "Over", "point": 12.5, "price": 1.91, "description": "Stretch Four"},
                        {"name": "Under", "point": 12.5, "price": 1.91, "description": "Stretch Four"},
                        {"name": "Over", "point": 8.5, "price": 1.91, "description": "DNP Bench"},
                        {"name": "Under", "point": 8.5, "price": 1.91, "description": "DNP Bench"},
                        {"name": "Over", "point": 10.5, "price": 1.91, "description": "Twin Player"},
                        {"name": "Under", "point": 10.5, "price": 1.91, "description": "Twin Player"},
                    ],
                },
                {
                    "key": "player_assists",
                    "outcomes": [
                        # Single-sided OVER only -> excluded without synthetic 1.87!
                        {"name": "Over", "point": 5.5, "price": 1.91, "description": "Excluded Prop"},
                    ],
                },
            ],
        )
        # Post-decision / pre-tipoff capture (23:30Z > cutoff 22:00Z, still < tipoff 01:00Z+1d)
        _seed_odds(
            "aaaa0001-0000-4000-8000-000000000003",
            "evt_m1",
            "fanduel",
            datetime(2026, 12, 5, 23, 25, tzinfo=UTC),
            datetime(2026, 12, 5, 23, 30, tzinfo=UTC),
            [
                {
                    "key": "player_points",
                    "outcomes": [
                        {"name": "Over", "point": 22.5, "price": 1.95, "description": "Star Center"},
                        {"name": "Under", "point": 22.5, "price": 1.85, "description": "Star Center"},
                        {"name": "Over", "point": 11.5, "price": 1.91, "description": "Excluded Prop"},
                        {"name": "Under", "point": 11.5, "price": 1.91, "description": "Excluded Prop"},
                    ],
                }
            ],
        )
        # Missing availability marker (available_at=None) for Excluded Prop reb
        _seed_odds(
            "aaaa0001-0000-4000-8000-000000000004",
            "evt_m1",
            "fanduel",
            datetime(2026, 12, 5, 19, 0, tzinfo=UTC),
            None,
            [
                {
                    "key": "player_rebounds",
                    "outcomes": [
                        {"name": "Over", "point": 6.5, "price": 1.91, "description": "Excluded Prop"},
                        {"name": "Under", "point": 6.5, "price": 1.91, "description": "Excluded Prop"},
                    ],
                }
            ],
        )

        # evt_m2 & evt_m3 valid pre-cutoff captures
        _seed_odds(
            "aaaa0002-0000-4000-8000-000000000001",
            "evt_m2",
            "fanduel",
            datetime(2026, 12, 6, 20, 0, tzinfo=UTC),
            datetime(2026, 12, 6, 20, 5, tzinfo=UTC),
            [
                {
                    "key": "player_points",
                    "outcomes": [
                        {"name": "Over", "point": 21.5, "price": 1.91, "description": "Star Center"},
                        {"name": "Under", "point": 21.5, "price": 1.90, "description": "Star Center"},
                        {"name": "Over", "point": 15.5, "price": 1.95, "description": "Guard Sidekick"},
                        {"name": "Under", "point": 15.5, "price": 1.85, "description": "Guard Sidekick"},
                        {"name": "Over", "point": 14.5, "price": 1.91, "description": "Wing Scorer"},
                        {"name": "Under", "point": 14.5, "price": 1.91, "description": "Wing Scorer"},
                    ],
                }
            ],
        )
        _seed_odds(
            "aaaa0003-0000-4000-8000-000000000001",
            "evt_m3",
            "fanduel",
            datetime(2026, 12, 7, 20, 0, tzinfo=UTC),
            datetime(2026, 12, 7, 20, 5, tzinfo=UTC),
            [
                {
                    "key": "player_points",
                    "outcomes": [
                        {"name": "Over", "point": 14.5, "price": 1.91, "description": "Wing Scorer"},
                        {"name": "Under", "point": 14.5, "price": 1.91, "description": "Wing Scorer"},
                        {"name": "Over", "point": 12.5, "price": 1.91, "description": "Stretch Four"},
                        {"name": "Under", "point": 12.5, "price": 1.91, "description": "Stretch Four"},
                    ],
                }
            ],
        )

        model_id = "lgbm-v1-phase14-20261123"
        pts_edge = float(DEFAULT_MIN_EDGE_BY_STAT["pts"])

        def _insert_game_shadow(
            run_id: str,
            gid: str,
            gdate: str,
            cutoff_dt: datetime,
            entries: list[tuple[int, str, str, float, float, float]],
        ) -> None:
            tipoff_dt = cutoff_dt + timedelta(hours=3)
            run_row = {
                "run_id": run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": gid,
                "game_date": gdate,
                "team_id": 1,
                "opponent_team_id": 2,
                "prediction_cutoff": cutoff_dt,
                "generated_at": cutoff_dt,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps({
                    "experimental": True,
                    "not_included_in_official_picks": True,
                    "model_id": model_id,
                    "active_model_id": "legacy-prod-20261126",
                    "rotation_policy": "raw",
                    "prospective_eligible": True,
                    "retrospective": False,
                    "tipoff_utc": tipoff_dt.isoformat(),
                }),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "complete",
                "missing_reasons_json": "[]",
            }
            snaps = []
            for idx, (pid, pname, st, proj_min, act_v, cand_v) in enumerate(entries, start=1):
                meta = {
                    "experimental": True,
                    "not_included_in_official_picks": True,
                    "model_id": model_id,
                    "active_model_id": "legacy-prod-20261126",
                    "rotation_policy": "raw",
                    "prospective_eligible": True,
                    "retrospective": False,
                    "tipoff_utc": tipoff_dt.isoformat(),
                    "active_value": act_v,
                    "method": "lgbm_v1",
                }
                snaps.append({
                    "prediction_id": deterministic_prediction_id(run_id, idx),
                    "run_id": run_id,
                    "snapshot_ordinal": idx,
                    "storage_repo": None,
                    "game_id": gid,
                    "nba_player_id": pid,
                    "player_name": pname,
                    "team_abbreviation": "DEN",
                    "opponent_abbreviation": "LAL",
                    "stat": st,
                    "projected_value": cand_v,
                    "projected_minutes": proj_min,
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
                    "completeness": "complete",
                    "missing_reasons_json": "[]",
                })
            assert append_prediction_run(con, run_row, snaps) is True
            publish_prediction_availability(con, cutoff_dt, run_ids=[run_id])

        _insert_game_shadow(
            "bbbb0001-0000-4000-8000-000000000001",
            "0022603001",
            "2026-12-05",
            d1_cutoff,
            [
                # Include min rows for symmetric rotation cohort check (105 has 16.0 < 20.0)
                (101, "Star Center", "min", 30.0, 30.0, 30.0),
                (102, "Guard Sidekick", "min", 30.0, 30.0, 30.0),
                (104, "Stretch Four", "min", 30.0, 30.0, 30.0),
                (105, "Excluded Prop", "min", 16.0, 16.0, 16.0),
                (107, "DNP Bench", "min", 22.0, 22.0, 22.0),
                (201, "Twin Player", "min", 24.0, 24.0, 24.0),
                # Star Center: opposite picks (Cand OVER 24.0 WIN vs Act UNDER 19.0 LOSS on 21.5)
                (101, "Star Center", "pts", 30.0, 19.0, 24.0),
                # Guard Sidekick: only Cand picks OVER 18.0 WIN; Act 15.0 leans slightly UNDER (<min_edge -> abstains!)
                (102, "Guard Sidekick", "pts", 30.0, 15.0, 18.0),
                # Stretch Four: both same side OVER WIN
                (104, "Stretch Four", "pts", 30.0, 14.5, 15.0),
                # DNP Bench: Candidate OVER 11.0 on 8.5 -> settled VOID
                (107, "DNP Bench", "pts", 22.0, 8.6, 11.0),
                # Causal exclusion cases on 105 & 201
                (105, "Excluded Prop", "pts", 16.0, 10.0, 14.0),
                (105, "Excluded Prop", "reb", 16.0, 5.0, 8.0),
                (105, "Excluded Prop", "ast", 16.0, 4.0, 7.0),
                (201, "Twin Player", "pts", 24.0, 11.0, 13.0),
            ],
        )
        _insert_game_shadow(
            "bbbb0002-0000-4000-8000-000000000002",
            "0022603002",
            "2026-12-06",
            d2_cutoff,
            [
                (101, "Star Center", "min", 30.0, 30.0, 30.0),
                (102, "Guard Sidekick", "min", 30.0, 30.0, 30.0),
                (103, "Wing Scorer", "min", 30.0, 30.0, 30.0),
                # opposite picks (Cand OVER 24.0 WIN vs Act UNDER 19.0 LOSS)
                (101, "Star Center", "pts", 30.0, 19.0, 24.0),
                # only Cand picks OVER 18.0 WIN; Act 16.0 leans OVER (<min_edge -> abstains!)
                (102, "Guard Sidekick", "pts", 30.0, 16.0, 18.0),
                # only Act picks UNDER 12.0 LOSS; Cand 14.6 leans OVER (<min_edge -> abstains!)
                (103, "Wing Scorer", "pts", 30.0, 12.0, 14.6),
            ],
        )
        _insert_game_shadow(
            "bbbb0003-0000-4000-8000-000000000003",
            "0022603003",
            "2026-12-07",
            d3_cutoff,
            [
                (103, "Wing Scorer", "min", 30.0, 30.0, 30.0),
                (104, "Stretch Four", "min", 30.0, 30.0, 30.0),
                # only Act picks UNDER 12.0 LOSS; Cand 14.6 leans OVER (<min_edge)
                (103, "Wing Scorer", "pts", 30.0, 12.0, 14.6),
                # both same side OVER WIN
                (104, "Stretch Four", "pts", 30.0, 14.5, 15.0),
            ],
        )
        con.commit()

        g1 = grade_prospective_shadow(con, model_id, cohort="market_lines", bootstrap_replicas=150, bootstrap_seed=20261204)
        g2 = grade_prospective_shadow(con, model_id, cohort="market_lines", bootstrap_replicas=150, bootstrap_seed=20261204)
        g_rot = grade_prospective_shadow(con, model_id, cohort="rotation", bootstrap_replicas=150, bootstrap_seed=20261204)

        mkt = g1["market_evaluation"]
        assert mkt["protocol"]["version"] == MARKET_PROTOCOL_VERSION
        assert mkt["protocol"]["line_selection_policy"] == MARKET_LINE_SELECTION_POLICY
        assert mkt["protocol"]["no_synthetic_fallback_odds"] is True
        assert mkt["protocol"]["auto_promotion_enabled"] is False
        assert mkt["protocol"]["cohort_scope"] == "all_bettable"
        assert mkt["protocol"]["edge_thresholds_used"]["pts"] == pts_edge
        assert mkt["protocol"]["auto_track_excluded_stats"] == sorted(AUTO_TRACK_EXCLUDED_STATS)

        # Coverage & causal exclusions (including post-decision/pre-tipoff, missing availability, single-sided, ambiguous)
        cov = mkt["coverage"]
        assert cov["matched_verified_rows"] == 8
        assert cov["dnp_matched_void_picks"] == 1
        assert cov["by_bookmaker"] == {"fanduel": 8}
        assert cov["exclusions"]["odds_available_after_decision_cutoff"] == 1
        assert cov["exclusions"]["odds_missing_availability_marker"] == 1
        assert cov["exclusions"]["single_sided_or_incomplete_odds"] == 1
        assert cov["exclusions"]["ambiguous_player_or_event_identity"] == 1

        # Rotation scope filters out 105 (16m < 20m) from market exclusions too
        assert g_rot["market_evaluation"]["protocol"]["cohort_scope"] == "rotation"
        assert g_rot["market_evaluation"]["coverage"]["exclusions"]["odds_available_after_decision_cutoff"] == 0
        assert g_rot["market_evaluation"]["coverage"]["exclusions"]["single_sided_or_incomplete_odds"] == 0

        # Paper Trading H2H + DNP VOID exclusion from decided WR/ROI
        h2h = mkt["paper_trading_h2h"]
        assert h2h["candidate"]["picks"] == 7  # 6 played WINs + 1 DNP VOID
        assert h2h["candidate"]["wins"] == 6
        assert h2h["candidate"]["losses"] == 0
        assert h2h["candidate"]["voids"] == 1
        assert h2h["candidate"]["decided"] == 6
        assert h2h["candidate"]["win_rate_pct"] == 100.0
        assert h2h["active"]["wins"] == 2
        assert h2h["active"]["losses"] == 4
        assert h2h["active"]["voids"] == 0
        assert h2h["comparison"]["n_games"] == 3
        assert h2h["comparison"]["delta_win_rate_pct_ci95"] is not None
        assert h2h["comparison"]["delta_roi_pct_ci95"] is not None
        assert h2h["comparison"]["delta_net_units_ci95"] is not None

        # Seed reproducibility
        assert h2h["comparison"] == g2["market_evaluation"]["paper_trading_h2h"]["comparison"]

        # Disagreement buckets strictly separated
        dis = mkt["disagreements"]
        assert dis["opposite_sides_all_lines"]["n"] == 5
        assert dis["opposite_sides_picks"]["n"] == 2
        assert dis["opposite_sides_picks"]["candidate"]["wins"] == 2
        assert dis["opposite_sides_picks"]["active"]["losses"] == 2
        assert dis["only_candidate_picks"]["n"] == 3  # 102 x2 (WIN) + 107 DNP (VOID)
        assert dis["only_candidate_picks"]["candidate"]["wins"] == 2
        assert dis["only_candidate_picks"]["candidate"]["voids"] == 1
        assert dis["only_active_picks"]["n"] == 2  # 103 x2 (LOSS)
        assert dis["only_active_picks"]["active"]["losses"] == 2
        assert dis["both_same_side_picks"]["n"] == 2  # 104 x2 (WIN)
        assert dis["both_same_side_picks"]["summary"]["wins"] == 2

        # Fail-closed bootstrap CI = None when filtered to a single game
        g_single = grade_prospective_shadow(
            con,
            model_id,
            cohort="market_lines",
            window_start_date="2026-12-07",
            window_end_date="2026-12-07",
            bootstrap_replicas=150,
            bootstrap_seed=20261204,
        )
        single_cmp = g_single["market_evaluation"]["paper_trading_h2h"]["comparison"]
        assert single_cmp["delta_win_rate_pct_ci95"] is None
        assert single_cmp["delta_roi_pct_ci95"] is None
        assert single_cmp["delta_net_units_ci95"] is None

        # Individual comparison query + DNP VOID marker + disagreement/line filters
        cmp_dnp = read_shadow_comparisons(con, game_date="2026-12-05", model_id=model_id, stat="pts", only_with_line=True)
        assert cmp_dnp["available_dates"] == ["2026-12-07", "2026-12-06", "2026-12-05"]
        by_pid_d1 = {r["player_id"]: r for r in cmp_dnp["rows"]}
        assert set(by_pid_d1.keys()) == {101, 102, 104, 107}  # 105 & 201 excluded cleanly
        assert by_pid_d1[101]["market_bookmaker"] == "fanduel"
        assert by_pid_d1[101]["market_line"] == 21.5
        assert by_pid_d1[101]["market_over_odds"] == 1.91
        assert by_pid_d1[101]["market_under_odds"] == 1.90
        assert by_pid_d1[101]["disagreement_type"] == "opposite_sides_picks"
        assert by_pid_d1[107]["market_ou_winner"] == "VOID"

        cmp_dis = read_shadow_comparisons(
            con,
            model_id=model_id,
            stat="pts",
            only_with_line=True,
            disagreements_only=True,
        )
        assert all(
            r["disagreement_type"] in {"opposite_sides_picks", "only_candidate_picks", "only_active_picks", "opposite_sides_no_pick"}
            for r in cmp_dis["rows"]
        )
        assert all(r["player_id"] != 104 for r in cmp_dis["rows"])

        # Tracked picks and active model remain completely untouched
        assert con.execute("SELECT COUNT(*) FROM tracked_picks").fetchone()[0] == 0
    finally:
        con.close()

    # FastAPI endpoint contracts + fail-closed invalid cohort
    app = create_app(settings=settings, enable_scheduler=False)
    token, _, _ = create_access_token(auth_secret, ttl_minutes=60)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        r_grade = client.get("/api/v1/models/shadow/grade?cohort=market_lines", headers=headers)
        assert r_grade.status_code == 200, r_grade.text
        body = r_grade.json()
        assert body["cohort_info"]["cohort_applied"] == "market_lines"
        assert body["auto_promotion_enabled"] is False
        assert body["market_evaluation"]["coverage"]["matched_verified_rows"] == 8

        r_bad = client.get("/api/v1/models/shadow/grade?cohort=bogus", headers=headers)
        assert r_bad.status_code == 422

        r_cmp = client.get(
            "/api/v1/models/shadow/compare?stat=pts&only_with_line=true&disagreements_only=true",
            headers=headers,
        )
        assert r_cmp.status_code == 200, r_cmp.text
        cmp_body = r_cmp.json()
        assert cmp_body["available_dates"] == ["2026-12-07", "2026-12-06", "2026-12-05"]
        assert cmp_body["count"] == 7  # 2 opp + 3 only_cand (incl. 107 DNP) + 2 only_act

    reg = load_registry()
    assert reg.active_model_id == "legacy-prod-20261126"
    assert DEFAULT_MIN_EDGE_BY_STAT["pts"] == 1.8


def test_phase_c_and_phase_a_shadow_capture_injury_and_b2b_parity(tmp_path: Path) -> None:
    """Verify Phase C + Phase A integration gives Active and Shadow identical PIT injury & B2B context."""
    from unittest.mock import patch

    from nba_stats.api.injuries import InjuryService
    from nba_stats.data.injury_history import append_injury_capture, publish_injury_availability
    from nba_stats.ml.registry import ModelRegistryEntry
    from nba_stats.ml.shadow import capture_slate_shadow_predictions

    settings = Settings(project_root=tmp_path, nba_stats_data_dir=tmp_path / "data")
    settings.ensure_dirs()
    features = FeaturesConfig()
    with duckdb.connect(str(settings.duckdb_path)) as con:
        _seed_synthetic_warehouse(con, n_games=20)
        con.execute("UPDATE player_game_logs SET stl=1, blk=1, tov=1, pf=2, fga=10, ftm=2")
        create_injury_history(con)
        create_prediction_history(con)

        # Keep an existing tracked pick and an old append-only NULL injury row untouched
        con.execute(
            """
            INSERT INTO tracked_picks (
                pick_id, game_date, game_id, player_id, player_name,
                team_abbreviation, opponent_abbreviation, stat, bookmaker,
                line, side, odds_decimal, projected_value, edge, status, created_at
            ) VALUES (
                'official-pick-keep', '2025-12-05', 'G0018', 102, 'Guard Sidekick',
                'DEN', 'LAL', 'pts', 'testbook',
                14.5, 'OVER', 1.91, 16.5, 2.0, 'PENDING', CURRENT_TIMESTAMP
            )
            """
        )
        old_time = datetime.now(UTC) - timedelta(days=2)
        old_cap_id = "cccccccc-0000-4000-8000-000000000001"
        assert append_injury_capture(
            con,
            {
                "capture_id": old_cap_id,
                "storage_repo": None,
                "provider": "espn_injuries",
                "observed_at": old_time,
                "provider_updated_at": old_time,
                "completeness": "complete",
                "team_count": 1,
                "observation_count": 1,
                "malformed_entry_count": 0,
                "error_message": None,
            },
            [
                {
                    "capture_id": old_cap_id,
                    "observation_ordinal": 1,
                    "storage_repo": None,
                    "provider": "espn_injuries",
                    "provider_player_id": None,
                    "player_name": "Star Center",
                    "player_name_norm": "star center",
                    "nba_player_id": 101,
                    "identity_status": "matched_catalog_name",
                    "team_abbreviation": None,
                    "raw_team_abbreviation": None,
                    "status": "OUT",
                    "raw_status": "Out",
                    "description": "Legacy NULL row",
                    "observed_at": old_time,
                    "provider_updated_at": old_time,
                }
            ],
        ) is True
        assert publish_injury_availability(con, old_time + timedelta(seconds=5), capture_ids=[old_cap_id]) == 1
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

    # Ingest live-schema ESPN payload via Phase C parser BEFORE shadow capture
    live_espn_payload = {
        "injuries": [
            {
                "id": "7",
                "displayName": "Denver Nuggets",
                "injuries": [
                    {
                        "status": "Out",
                        "shortComment": "Knee soreness",
                        "athlete": {
                            "displayName": "Star Center",
                            "team": {"abbreviation": "DEN", "displayName": "Denver Nuggets"},
                        },
                    }
                ],
            }
        ]
    }
    inj_svc = InjuryService(ttl_seconds=600, duckdb_path=settings.duckdb_path)
    with patch.object(inj_svc, "_fetch_raw_json", return_value=live_espn_payload):
        inj_data = inj_svc.get_injuries()
    assert inj_data["by_team"].get("DEN")
    assert inj_data["by_team"]["DEN"][0]["player_name"] == "Star Center"

    active_sim = WhatIfSimulator(settings=settings, features_config=features)
    cand_sim = WhatIfSimulator(settings=settings, features_config=features)
    cand_entry = ModelRegistryEntry(
        model_id="lgbm-v1-parity-test",
        status="shadow",
        data_snapshot_commit="offline",
        data_snapshot_sha256="0" * 64,
        feature_contract="nba-pregame-v1",
        artifact_location="local://models",
        artifact_sha256={"metadata.json": "0" * 64},
    )

    recorded_calls: list[dict[str, object]] = []
    orig_sim_team = active_sim.simulate_team

    def _spy_simulate_team(*args: object, **kwargs: object) -> dict[str, object]:
        res = orig_sim_team(*args, **kwargs)
        recorded_calls.append({
            "team_id": kwargs.get("team_id"),
            "prediction_cutoff": kwargs.get("prediction_cutoff"),
            "is_back_to_back": kwargs.get("is_back_to_back"),
            "rows": res.get("rows") or [],
        })
        return res

    active_sim.simulate_team = _spy_simulate_team  # type: ignore[method-assign]

    tipoff_future = datetime.now(UTC) + timedelta(hours=3)
    slate_date = (tipoff_future.astimezone(ZoneInfo("America/New_York")) - timedelta(hours=4)).date().isoformat()
    games = [
        {
            "game_id": "G-PARITY-01",
            "home_team_id": 1,
            "away_team_id": 2,
            "home_abbr": "DEN",
            "away_abbr": "LAL",
            "home_b2b": True,
            "away_b2b": False,
            "game_status": "7:30 PM EST",
            "status_name": "STATUS_SCHEDULED",
            "commence_time_utc": tipoff_future.isoformat(),
            "game_state": "pre",
            "schedule_source": "espn_scoreboard",
        }
    ]

    with duckdb.connect(str(settings.duckdb_path)) as con:
        cap_res = capture_slate_shadow_predictions(
            con,
            active_simulator=active_sim,
            candidate_simulator=cand_sim,
            candidate_entry=cand_entry,
            active_model_id="legacy-prod-20261126",
            games=games,
            game_date_str=slate_date,
            injury_context=inj_data,
        )
        assert cap_res["captured_runs"] == 2
        assert len(recorded_calls) == 2

        by_tid_call = {c["team_id"]: c for c in recorded_calls}
        # Parity assertions: BOTH prediction_cutoff and team B2B passed to Active simulator
        assert by_tid_call[1]["prediction_cutoff"] is not None
        assert by_tid_call[2]["prediction_cutoff"] is not None
        assert by_tid_call[1]["is_back_to_back"] is True
        assert by_tid_call[2]["is_back_to_back"] is False

        # Active team 1 marked Star Center OUT identically to Candidate's confirmed_out
        den_rows = {int(r["player_id"]): r for r in by_tid_call[1]["rows"]}
        assert den_rows[101]["is_out"] is True
        assert den_rows[101]["scenario"] is None or float(den_rows[101]["scenario"].pts) == 0.0
        assert den_rows[102]["is_out"] is False
        assert den_rows[102]["scenario"] is not None

        # Persisted shadow snapshots reflect confirmed_out for Star Center and populated active_value for Guard Sidekick
        snap_rows = con.execute(
            """
            SELECT nba_player_id, intermediate_json
            FROM prediction_snapshots
            WHERE game_id = 'G-PARITY-01' AND stat = 'pts'
            """
        ).fetchall()
        snap_by_pid = {int(r[0]): json.loads(r[1]) for r in snap_rows}
        assert snap_by_pid[101]["availability"] == "confirmed_out"
        assert snap_by_pid[101]["active_value"] == 0.0
        assert snap_by_pid[102]["availability"] != "confirmed_out"
        assert snap_by_pid[102]["active_value"] is not None

        # Historical NULL row and tracked_picks untouched (append-only & production immutability)
        hist_null = con.execute(
            "SELECT team_abbreviation, raw_team_abbreviation FROM injury_observations WHERE capture_id = ?::UUID",
            [old_cap_id],
        ).fetchone()
        assert hist_null == (None, None)
        picks = con.execute("SELECT pick_id, status FROM tracked_picks").fetchall()
        assert picks == [("official-pick-keep", "PENDING")]

        # Settle G-PARITY-01 as finalized with pre-decision FanDuel quote for Star Center (DNP 0 min)
        # and confirm grade_prospective_shadow keeps confirmed_out in VOID accounting without breaking paired stats
        from nba_stats.api.odds import OddsService
        from nba_stats.data.odds_history import (
            append_observations,
            parse_observations,
            publish_availability,
        )
        from nba_stats.ml.shadow import grade_prospective_shadow

        quote_ts = datetime.now(UTC) - timedelta(minutes=15)
        avail_ts = quote_ts + timedelta(minutes=1)
        odds_cap = "dddd1111-0000-4000-8000-000000000001"
        con.execute(
            "INSERT INTO games VALUES ('G-PARITY-01', '2026-27', 'Regular Season', CAST(? AS DATE), 1, 2, 114, 108)",
            [slate_date],
        )
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            ) VALUES
                ('G-PARITY-01', '2026-27', 'Regular Season', CAST(? AS DATE), 102, 'Guard Sidekick', 1, 2, TRUE, 'W', 240.0, 22.0, 6.0, 7.0, 1.0, 0.0, 2.0, 2.0, 15.0, 3.0),
                ('G-PARITY-01', '2026-27', 'Regular Season', CAST(? AS DATE), 101, 'Star Center', 1, 2, TRUE, 'W', 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
            """,
            [slate_date, slate_date],
        )
        con.execute(
            """
            INSERT INTO prop_lines VALUES (
                CAST(? AS DATE), 'evt_parity_01', 'Denver Nuggets', 'Los Angeles Lakers',
                'fanduel', 'Star Center', 'star center', 'pts', 22.5, 1.91, 1.91, ?
            )
            """,
            [slate_date, quote_ts],
        )
        odds_rows = parse_observations(
            {
                "bookmakers": [
                    {
                        "key": "fanduel",
                        "last_update": quote_ts.isoformat(),
                        "markets": [
                            {
                                "key": "player_points",
                                "outcomes": [
                                    {"name": "Over", "point": 22.5, "price": 1.91, "description": "Star Center"},
                                    {"name": "Under", "point": 22.5, "price": 1.91, "description": "Star Center"},
                                ],
                            }
                        ],
                    }
                ]
            },
            capture_id=odds_cap,
            event_id="evt_parity_01",
            observed_at=quote_ts,
            storage_repo=None,
        )
        OddsService._resolve_observation_players(con, odds_rows)
        append_observations(con, odds_rows)
        publish_availability(con, avail_ts, capture_ids=[odds_cap])

        grade_dnp = grade_prospective_shadow(
            con,
            cand_entry.model_id,
            active_model_id="legacy-prod-20261126",
            cohort="all",
            bootstrap_replicas=50,
            bootstrap_seed=7,
        )
        assert grade_dnp["strata_counts"]["confirmed_dnp"] >= 1
        assert grade_dnp["market_evaluation"]["coverage"]["dnp_matched_void_picks"] >= 1


def test_shadow_compare_incomplete_boxscore_and_missing_log_dnp_void(tmp_path: Path) -> None:
    """Verify read_shadow_comparisons enforces >=235m boxscore completeness and marks missing-log DNPs as VOID."""
    from nba_stats.api.odds import OddsService
    from nba_stats.data.odds_history import (
        append_observations,
        parse_observations,
        publish_availability,
    )
    from nba_stats.data.prediction_history import (
        append_prediction_run,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema

    db_path = tmp_path / "shadow_cmp_completeness.duckdb"
    con = duckdb.connect(str(db_path))
    try:
        init_schema(con)
        create_prediction_history(con)

        con.execute(
            """
            INSERT INTO teams VALUES
                (1, 'DEN', 'Denver Nuggets', 'Nuggets', 'Denver', 'CO', 1976),
                (2, 'LAL', 'Los Angeles Lakers', 'Lakers', 'Los Angeles', 'CA', 1948)
            """
        )
        con.execute(
            """
            INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES
                (101, 'Star Center', 'C', 'C', 1, TRUE),
                (102, 'Absentee Guard', 'G', 'G', 1, TRUE)
            """
        )
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES
                ('0022604001', '2026-27', 'Regular Season', DATE '2026-12-05', 1, 2, 112, 104),
                ('0022604002', '2026-27', 'Regular Season', DATE '2026-12-06', 1, 2, 108, 100)
            """
        )
        # Game 1: complete boxscore (>= 235m) for Star Center ONLY (102 Absentee Guard has NO log row)
        # Game 2: incomplete boxscore (< 235m) even though wl='W' and scores exist
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            ) VALUES
                ('0022604001', '2026-27', 'Regular Season', DATE '2026-12-05', 101, 'Star Center', 1, 2, TRUE, 'W', 240.0, 26.0, 9.0, 5.0, 1.0, 1.0, 2.0, 2.0, 16.0, 4.0),
                ('0022604002', '2026-27', 'Regular Season', DATE '2026-12-06', 101, 'Star Center', 1, 2, TRUE, 'W', 120.0, 18.0, 6.0, 3.0, 1.0, 0.0, 1.0, 1.0, 11.0, 2.0)
            """
        )
        for ev_id, gdate, ts in [
            ("evt_c1", "2026-12-05", datetime(2026, 12, 5, 19, 0, tzinfo=UTC)),
            ("evt_c2", "2026-12-06", datetime(2026, 12, 6, 19, 0, tzinfo=UTC)),
        ]:
            con.execute(
                """
                INSERT INTO prop_lines VALUES
                    (CAST(? AS DATE), ?, 'Denver Nuggets', 'Los Angeles Lakers', 'fanduel', 'Absentee Guard', 'absentee guard', 'pts', 15.5, 1.91, 1.91, ?)
                """,
                [gdate, ev_id, ts],
            )
            cap_id = f"dddd000{ev_id[-1]}-0000-4000-8000-000000000001"
            rows = parse_observations(
                {
                    "bookmakers": [
                        {
                            "key": "fanduel",
                            "last_update": ts.isoformat(),
                            "markets": [
                                {
                                    "key": "player_points",
                                    "outcomes": [
                                        {"name": "Over", "point": 15.5, "price": 1.91, "description": "Absentee Guard"},
                                        {"name": "Under", "point": 15.5, "price": 1.91, "description": "Absentee Guard"},
                                        {"name": "Over", "point": 20.5, "price": 1.91, "description": "Star Center"},
                                        {"name": "Under", "point": 20.5, "price": 1.91, "description": "Star Center"},
                                    ],
                                }
                            ],
                        }
                    ]
                },
                capture_id=cap_id,
                event_id=ev_id,
                observed_at=ts,
                storage_repo=None,
            )
            OddsService._resolve_observation_players(con, rows)
            append_observations(con, rows)
            publish_availability(con, ts + timedelta(minutes=2), capture_ids=[cap_id])

        model_id = "lgbm-v1-phase14-20261123"
        for idx, (gid, gdate, pid, pname) in enumerate([
            ("0022604001", "2026-12-05", 102, "Absentee Guard"),
            ("0022604002", "2026-12-06", 101, "Star Center"),
        ], start=1):
            base_day = datetime.fromisoformat(gdate).replace(tzinfo=UTC)
            cutoff_dt = base_day + timedelta(hours=21)
            tipoff_dt = base_day + timedelta(hours=23)
            run_id = f"eeee000{idx}-0000-4000-8000-000000000001"
            meta = {
                "experimental": True,
                "not_included_in_official_picks": True,
                "model_id": model_id,
                "active_model_id": "legacy-prod-20261126",
                "rotation_policy": "raw",
                "prospective_eligible": True,
                "retrospective": False,
                "tipoff_utc": tipoff_dt.isoformat(),
                "active_value": 16.0,
                "method": "lgbm_v1",
            }
            assert append_prediction_run(
                con,
                {
                    "run_id": run_id,
                    "storage_repo": None,
                    "source": "shadow_candidate",
                    "game_id": gid,
                    "game_date": gdate,
                    "team_id": 1,
                    "opponent_team_id": 2,
                    "prediction_cutoff": cutoff_dt,
                    "generated_at": cutoff_dt,
                    "model_version": model_id,
                    "model_artifact_sha256": "abc",
                    "feature_version": "nba-pregame-v1",
                    "config_json": json.dumps(meta),
                    "injury_capture_id": None,
                    "injury_provenance_status": "missing_reference",
                    "injury_context_json": "{}",
                    "completeness": "complete",
                    "missing_reasons_json": "[]",
                },
                [
                    {
                        "prediction_id": deterministic_prediction_id(run_id, 1),
                        "run_id": run_id,
                        "snapshot_ordinal": 1,
                        "storage_repo": None,
                        "game_id": gid,
                        "nba_player_id": pid,
                        "player_name": pname,
                        "team_abbreviation": "DEN",
                        "opponent_abbreviation": "LAL",
                        "stat": "pts",
                        "projected_value": 19.0,
                        "projected_minutes": 28.0,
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
                        "completeness": "complete",
                        "missing_reasons_json": "[]",
                    }
                ],
            ) is True
            publish_prediction_availability(con, cutoff_dt, run_ids=[run_id])

        cmp_res = read_shadow_comparisons(con, model_id=model_id, stat="pts")
        by_game = {r["game_id"]: r for r in cmp_res["rows"]}
        # Finalized complete boxscore with absent player log -> VOID (matches grader!)
        assert by_game["0022604001"]["actual_value"] is None
        assert by_game["0022604001"]["market_ou_winner"] == "VOID"
        # Incomplete boxscore (<235m) -> actual hidden and ou_winner is None
        assert by_game["0022604002"]["actual_value"] is None
        assert by_game["0022604002"]["market_ou_winner"] is None

        grade_res = grade_prospective_shadow(con, model_id, bootstrap_replicas=50, bootstrap_seed=7)
        assert grade_res["strata_counts"]["unknown_absence"] == 1
        assert grade_res["strata_counts"]["incomplete_boxscore"] == 1
        assert grade_res["market_evaluation"]["coverage"]["dnp_matched_void_picks"] == 1
    finally:
        con.close()


def test_shadow_epoch_v2_separation_promotion_guard_and_api(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify strict Epoch V2 separation, append-only V1 preservation, promotion blocking on V1 rows, and API filters."""
    from fastapi.testclient import TestClient

    from nba_stats.api.app import create_app
    from nba_stats.api.security import create_access_token
    from nba_stats.config import Settings
    from nba_stats.data.prediction_history import (
        append_prediction_run,
        deterministic_prediction_id,
        publish_prediction_availability,
    )
    from nba_stats.data.schema import init_schema
    from nba_stats.ml.registry import load_registry
    from nba_stats.ml.shadow import (
        CORE_EVAL_STATS,
        SHADOW_EPOCH_V1_ID,
        SHADOW_EPOCH_V2_ID,
        SHADOW_EPOCH_V2_START_UTC,
        SHADOW_STATS,
        _classify_snapshot_epoch,
        _evaluate_weighted_group_status,
        grade_prospective_shadow,
        read_shadow_comparisons,
        run_shadow_comparison,
    )

    monkeypatch.setenv("APP_ENV", "test")
    monkeypatch.setenv("HF_DATASET_REPO", "")
    monkeypatch.setenv("HF_TOKEN", "")
    monkeypatch.setenv("THE_ODDS_API_KEY", "")

    auth_secret = "test-secret-epoch-v2-32chars-minimum!!"
    settings = Settings(
        project_root=Path.cwd(),
        nba_stats_data_dir=tmp_path / "data",
        app_env="test",
        auth_bypass_local=False,
        auth_password="test-password",
        auth_token_secret=auth_secret,
        cron_api_token="test-cron-token-1234567890",
        hf_dataset_repo="",
        hf_token="",
        storage_write_enabled=True,
        storage_require_remote_durability=False,
        cors_origins="https://nba-stats-blond-phi.vercel.app",
    )
    settings.duckdb_path.parent.mkdir(parents=True, exist_ok=True)
    con = duckdb.connect(str(settings.duckdb_path))
    model_id = "lgbm-v1-phase14-20261123"
    try:
        init_schema(con)
        create_prediction_history(con)
        con.execute(
            """
            INSERT INTO teams VALUES
                (1, 'AAA', 'Alpha A', 'Alpha', 'CityA', 'CA', 1976),
                (2, 'BBB', 'Beta B', 'Beta', 'CityB', 'NY', 1948)
            """
        )
        con.execute(
            """
            INSERT INTO players (player_id, full_name, position, pos_group, team_id, is_active) VALUES
                (501, 'Epoch Star', 'G', 'G', 1, TRUE),
                (502, 'Epoch Teammate', 'F', 'F', 1, TRUE)
            """
        )

        # 1. Seed legacy V1 game (2026-12-08 < 2026-12-09T19:44:57Z, no evaluation_epoch key)
        v1_cutoff = datetime(2026, 12, 8, 21, 0, tzinfo=UTC)
        v1_tipoff = datetime(2026, 12, 9, 0, 0, tzinfo=UTC)
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES (?, '2026-27', 'Regular Season', ?::DATE, ?, ?, ?, ?)
            """,
            ["0022605001", "2026-12-08", 2, 1, 108, 105],
        )
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            ) VALUES
                (?, '2026-27', 'Regular Season', ?::DATE, 501, 'Epoch Star', 1, 2, FALSE, 'L', 34.0, 22.0, 6.0, 5.0, 1.0, 0.0, 2.0, 2.0, 16.0, 4.0),
                (?, '2026-27', 'Regular Season', ?::DATE, 502, 'Epoch Teammate', 1, 2, FALSE, 'L', 206.0, 83.0, 34.0, 18.0, 6.0, 4.0, 10.0, 15.0, 70.0, 14.0)
            """,
            ["0022605001", "2026-12-08", "0022605001", "2026-12-08"],
        )
        v1_meta = {
            "experimental": True,
            "not_included_in_official_picks": True,
            "model_id": model_id,
            "active_model_id": "legacy-prod-20261126",
            "rotation_policy": "raw",
            "prospective_eligible": True,
            "retrospective": False,
            "tipoff_utc": v1_tipoff.isoformat(),
            "active_value": 15.0,
            "method": "lgbm_v1",
        }
        v1_run_id = "eeee0001-0000-4000-8000-000000000001"
        assert append_prediction_run(
            con,
            {
                "run_id": v1_run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": "0022605001",
                "game_date": "2026-12-08",
                "team_id": 1,
                "opponent_team_id": 2,
                "prediction_cutoff": v1_cutoff,
                "generated_at": v1_cutoff,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps(v1_meta),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "complete",
                "missing_reasons_json": "[]",
            },
            [
                {
                    "prediction_id": deterministic_prediction_id(v1_run_id, idx),
                    "run_id": v1_run_id,
                    "snapshot_ordinal": idx,
                    "storage_repo": None,
                    "game_id": "0022605001",
                    "nba_player_id": 501,
                    "player_name": "Epoch Star",
                    "team_abbreviation": "AAA",
                    "opponent_abbreviation": "BBB",
                    "stat": st,
                    "projected_value": 21.0 if st != "min" else 34.0,
                    "projected_minutes": 34.0,
                    "intermediate_json": json.dumps(v1_meta),
                    "prediction_cutoff": v1_cutoff,
                    "generated_at": v1_cutoff,
                    "model_version": model_id,
                    "model_artifact_sha256": "abc",
                    "feature_version": "nba-pregame-v1",
                    "features_json": "{}",
                    "injury_capture_id": None,
                    "injury_observation_ordinal": None,
                    "injury_provenance_status": "missing_reference",
                    "completeness": "complete",
                    "missing_reasons_json": "[]",
                }
                for idx, st in enumerate(["min", "pts", "reb", "ast", "pra", "pr", "pa", "ra"], start=1)
            ],
        ) is True
        publish_prediction_availability(con, v1_cutoff, run_ids=[v1_run_id])

        # 2. Seed clean V2 game (2026-12-10 >= 2026-12-09T19:44:57Z)
        v2_cutoff = datetime(2026, 12, 10, 21, 0, tzinfo=UTC)
        v2_tipoff = datetime(2026, 12, 11, 0, 0, tzinfo=UTC)
        con.execute(
            """
            INSERT INTO games (game_id, season, season_type, game_date, home_team_id, away_team_id, home_pts, away_pts)
            VALUES (?, '2026-27', 'Regular Season', ?::DATE, ?, ?, ?, ?)
            """,
            ["0022605002", "2026-12-10", 2, 1, 112, 110],
        )
        con.execute(
            """
            INSERT INTO player_game_logs (
                game_id, season, season_type, game_date, player_id, player_name, team_id, opp_team_id,
                is_home, wl, min, pts, reb, ast, stl, blk, tov, pf, fga, ftm
            ) VALUES
                (?, '2026-27', 'Regular Season', ?::DATE, 501, 'Epoch Star', 1, 2, FALSE, 'L', 35.0, 24.0, 7.0, 6.0, 1.0, 0.0, 2.0, 2.0, 18.0, 4.0),
                (?, '2026-27', 'Regular Season', ?::DATE, 502, 'Epoch Teammate', 1, 2, FALSE, 'L', 206.0, 86.0, 35.0, 19.0, 6.0, 4.0, 10.0, 15.0, 72.0, 14.0)
            """,
            ["0022605002", "2026-12-10", "0022605002", "2026-12-10"],
        )
        v2_meta = {
            **v1_meta,
            "evaluation_epoch": SHADOW_EPOCH_V2_ID,
            "tipoff_utc": v2_tipoff.isoformat(),
            "active_value": 18.0,
        }
        v2_run_id = "eeee0002-0000-4000-8000-000000000002"
        assert append_prediction_run(
            con,
            {
                "run_id": v2_run_id,
                "storage_repo": None,
                "source": "shadow_candidate",
                "game_id": "0022605002",
                "game_date": "2026-12-10",
                "team_id": 1,
                "opponent_team_id": 2,
                "prediction_cutoff": v2_cutoff,
                "generated_at": v2_cutoff,
                "model_version": model_id,
                "model_artifact_sha256": "abc",
                "feature_version": "nba-pregame-v1",
                "config_json": json.dumps(v2_meta),
                "injury_capture_id": None,
                "injury_provenance_status": "missing_reference",
                "injury_context_json": "{}",
                "completeness": "complete",
                "missing_reasons_json": "[]",
            },
            [
                {
                    "prediction_id": deterministic_prediction_id(v2_run_id, idx),
                    "run_id": v2_run_id,
                    "snapshot_ordinal": idx,
                    "storage_repo": None,
                    "game_id": "0022605002",
                    "nba_player_id": 501,
                    "player_name": "Epoch Star",
                    "team_abbreviation": "AAA",
                    "opponent_abbreviation": "BBB",
                    "stat": st,
                    "projected_value": 23.0 if st != "min" else 35.0,
                    "projected_minutes": 35.0,
                    "intermediate_json": json.dumps(v2_meta),
                    "prediction_cutoff": v2_cutoff,
                    "generated_at": v2_cutoff,
                    "model_version": model_id,
                    "model_artifact_sha256": "abc",
                    "feature_version": "nba-pregame-v1",
                    "features_json": "{}",
                    "injury_capture_id": None,
                    "injury_observation_ordinal": None,
                    "injury_provenance_status": "missing_reference",
                    "completeness": "complete",
                    "missing_reasons_json": "[]",
                }
                for idx, st in enumerate(["min", "pts", "reb", "ast", "pra", "pr", "pa", "ra"], start=1)
            ],
        ) is True
        publish_prediction_availability(con, v2_cutoff, run_ids=[v2_run_id])

        # Verify classifier determinism around exact boundary
        assert _classify_snapshot_epoch({}, v1_cutoff) == SHADOW_EPOCH_V1_ID
        assert _classify_snapshot_epoch({}, SHADOW_EPOCH_V2_START_UTC) == SHADOW_EPOCH_V2_ID
        assert _classify_snapshot_epoch({"evaluation_epoch": "v2"}, v1_cutoff) == SHADOW_EPOCH_V2_ID

        # Epoch V2 grading excludes all V1 rows with zero fallback and stays promotion-eligible
        g_v2 = grade_prospective_shadow(con, model_id, epoch="v2", bootstrap_replicas=40, bootstrap_seed=7)
        assert g_v2["epoch_info"]["epoch_requested"] == "v2"
        assert g_v2["epoch_info"]["epoch_applied"] == "v2"
        assert g_v2["epoch_info"]["silent_fallback_occurred"] is False
        assert g_v2["epoch_info"]["v1_legacy_prospective_snapshots"] == 8
        assert g_v2["epoch_info"]["v2_prospective_snapshots"] == 8
        assert g_v2["epoch_info"]["excluded_other_epoch_snapshots"] == 8
        assert g_v2["epoch_info"]["includes_contaminated_v1_history"] is False
        assert g_v2["epoch_info"]["promotion_eligible"] is True
        assert g_v2["counts"]["played_player_games"] == 1
        assert g_v2["by_stat"]["pts"]["n_paired"] == 1

        # Legacy V1 & Combined 'all' mark V1 contamination and block formal promotion
        for legacy_epoch in ("v1_legacy", "all"):
            g_leg = grade_prospective_shadow(
                con, model_id, epoch=legacy_epoch, bootstrap_replicas=40, bootstrap_seed=7
            )
            assert g_leg["epoch_info"]["epoch_applied"] == legacy_epoch
            assert g_leg["epoch_info"]["includes_contaminated_v1_history"] is True
            assert g_leg["epoch_info"]["promotion_eligible"] is False
            assert g_leg["epoch_info"]["promotion_blocked_reason"] == "contains_v1_pre_parity_history"
            assert g_leg["evaluation"]["promotion_eligible"] is False
            assert g_leg["evaluation"]["bettable_evaluation"]["promotion_eligible"] is False

        # Direct unit check: even with >=14 consecutive dates & >=2000 player-games, allow_formal_promotion=False blocks candidate_superior
        full_by_stat = {
            st: {"evaluation_stage": "formal", "evaluation_status": "candidate_superior"}
            for st in CORE_EVAL_STATS
        }
        blocked_res = _evaluate_weighted_group_status(
            stats_tuple=CORE_EVAL_STATS,
            flagship_stats=("pts", "pra", "min"),
            by_stat=full_by_stat,
            weighted_relative={
                "weighted_improvement_mae_pct": 8.0,
                "weighted_improvement_mae_pct_ci95": [4.0, 12.0],
            },
            consecutive_dates=16,
            evaluable_pg=2500,
            min_practical_improvement_pct=2.0,
            allow_formal_promotion=False,
            promotion_blocked_reason="contains_v1_pre_parity_history",
        )
        assert blocked_res["is_formal_ready"] is False
        assert blocked_res["promotion_eligible"] is False
        assert blocked_res["status"] == "insufficient_sample"
        assert blocked_res["status_reason"] == "promotion_blocked:contains_v1_pre_parity_history"

        # Compare endpoint helper filters by epoch cleanly and preserves V1 rows in DB
        cmp_v2 = read_shadow_comparisons(con, model_id=model_id, stat="pts", epoch="v2")
        assert cmp_v2["epoch_applied"] == "v2"
        assert cmp_v2["available_dates"] == ["2026-12-10"]
        assert [r["game_id"] for r in cmp_v2["rows"]] == ["0022605002"]
        assert cmp_v2["rows"][0]["evaluation_epoch"] == "v2"

        cmp_v1 = read_shadow_comparisons(con, model_id=model_id, stat="pts", epoch="v1_legacy")
        assert cmp_v1["epoch_applied"] == "v1_legacy"
        assert cmp_v1["available_dates"] == ["2026-12-08"]
        assert [r["game_id"] for r in cmp_v1["rows"]] == ["0022605001"]
        assert cmp_v1["rows"][0]["evaluation_epoch"] == "v1_legacy"

        # Verify V1 rows remained strictly immutable in DuckDB
        assert con.execute("SELECT COUNT(*) FROM prediction_snapshots").fetchone()[0] == 16

        # Verify run_shadow_comparison stamps evaluation_epoch="v2" automatically
        from types import SimpleNamespace

        import pandas as pd

        class _StubCandSim:
            def project_rotation(self, _ctx: PregameContext, _opts: object) -> SimpleNamespace:
                proj = SimpleNamespace(model_dump=lambda: {s: 20.0 for s in SHADOW_STATS})
                return SimpleNamespace(
                    allocation=SimpleNamespace(projections={501: proj}),
                    features=pd.DataFrame([{"pred_min": 34.0, "games_played_prior": 10.0}], index=[501]),
                    availability={501: "unknown"},
                    roles={501: "starter"},
                )

        cand_entry = load_registry().get_model(model_id)
        fake_sim = _StubCandSim()
        ctx = PregameContext(
            game_id="0022605003",
            boundary=HistoryBoundary.build("2026-12-11", datetime(2026, 12, 11, 20, 0, tzinfo=UTC)),
            season="2026-27",
            team_id=1,
            opponent_id=2,
            is_home=True,
            players=((501, "Epoch Star"),),
        )
        run_shadow_comparison(
            con,
            fake_sim,  # type: ignore[arg-type]
            cand_entry,
            ctx,
            tipoff_utc=datetime(2026, 12, 12, 0, 0, tzinfo=UTC),
            game_status="SCHEDULED",
            experimental_variant=None,
            persist=True,
        )
        stamped = con.execute(
            "SELECT intermediate_json FROM prediction_snapshots WHERE game_id = '0022605003' LIMIT 1"
        ).fetchone()
        assert stamped is not None
        assert json.loads(stamped[0])["evaluation_epoch"] == "v2"
    finally:
        con.close()

    # FastAPI endpoint check for ?epoch=v2 / ?epoch=v1_legacy / invalid 422
    app = create_app(settings=settings, enable_scheduler=False)
    token, _, _ = create_access_token(auth_secret, ttl_minutes=60)
    headers = {"Authorization": f"Bearer {token}"}
    with TestClient(app) as client:
        r_v2 = client.get("/api/v1/models/shadow/grade?epoch=v2", headers=headers)
        assert r_v2.status_code == 200, r_v2.text
        assert r_v2.json()["epoch_info"]["epoch_applied"] == "v2"
        assert r_v2.json()["counts"]["played_player_games"] == 1

        r_cmp_v1 = client.get(
            "/api/v1/models/shadow/compare?stat=pts&epoch=v1_legacy", headers=headers
        )
        assert r_cmp_v1.status_code == 200, r_cmp_v1.text
        assert r_cmp_v1.json()["epoch_applied"] == "v1_legacy"
        assert r_cmp_v1.json()["count"] == 1
        assert r_cmp_v1.json()["rows"][0]["game_id"] == "0022605001"

        r_bad = client.get("/api/v1/models/shadow/grade?epoch=bogus", headers=headers)
        assert r_bad.status_code == 422
