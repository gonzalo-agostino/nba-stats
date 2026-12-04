"""Comprehensive API security tests (auth, fail-closed prod, CORS, rate limiting, safe errors)."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import duckdb
import pytest
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.api.injuries import InjuryService
from nba_stats.api.odds import OddsService
from nba_stats.api.security import (
    InMemoryRateLimiter,
    create_access_token,
    hash_password,
    verify_access_token,
    verify_password_hash,
)
from datetime import timedelta

from nba_stats.api.paper_trading import nba_today
from nba_stats.api.slate import SlateService
from nba_stats.config import Settings
from nba_stats.data.schema import init_schema


def _upcoming_game_date() -> str:
    return (nba_today() + timedelta(days=1)).isoformat()


class _DummySlateService(SlateService):
    def get_today_slate(self, game_date: str | None = None, force_refresh: bool = False) -> dict[str, Any]:
        gdate = (game_date or _upcoming_game_date())[:10]
        return {
            "game_date": gdate,
            "source": "nba_cdn_live",
            "stale": False,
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
            "fallback": False,
            "cached": False,
        }


class _DummyInjuryService(InjuryService):
    def get_injuries(self, force_refresh: bool = False) -> dict[str, Any]:
        return {
            "updated_at": "2026-04-10T12:00:00+00:00",
            "by_team": {},
            "by_name": {},
            "total_out": 0,
            "total_dtd": 0,
            "fallback": False,
        }


def _make_temp_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "warehouse" / "nba.duckdb"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(str(db_path)) as con:
        init_schema(con)
    return db_path


def _sample_parlay_payload() -> dict[str, Any]:
    gdate = _upcoming_game_date()
    return {
        "game_date": gdate,
        "label": "Test Parlay",
        "target_odds": 3.5,
        "combined_odds": 3.6,
        "estimated_prob": 35.0,
        "stake_units": 1.0,
        "legs": [
            {
                "pick_id": "2026-04-10_102_pts",
                "game_id": "0022600100",
                "game_date": gdate,
                "player_id": 102,
                "player_name": "Jamal Murray",
                "team_abbreviation": "DEN",
                "opponent_abbreviation": "LAL",
                "stat": "pts",
                "side": "OVER",
                "line": 20.5,
                "odds_decimal": 1.9,
            }
        ],
    }


def _build_secured_client(
    tmp_path: Path,
    *,
    app_env: str = "production",
    auth_password: str | None = "s3cr3t-pass",
    auth_password_hash: str | None = None,
    auth_token_secret: str | None = "super-secret-signing-key-32-chars!!",
    cron_api_token: str | None = "cron-only-secret-token-24-chars-min",
    cors_origins: str = "https://mi-app-nba.example.com",
    auth_bypass_local: bool = False,
    rate_limit_enabled: bool = True,
    odds_service: OddsService | None = None,
    simulator: Any | None = None,
    agent_nodes: Any | None = None,
    agent_graph: Any | None = None,
) -> tuple[TestClient, Settings, MagicMock]:
    _make_temp_db(tmp_path)
    settings = Settings(
        nba_stats_data_dir=tmp_path,
        app_env=app_env,
        auth_password=auth_password,
        auth_password_hash=auth_password_hash,
        auth_token_secret=auth_token_secret,
        cron_api_token=cron_api_token,
        cors_origins=cors_origins,
        auth_bypass_local=auth_bypass_local,
        rate_limit_enabled=rate_limit_enabled,
        the_odds_api_key=None,
        hf_dataset_repo=None,
        hf_token=None,
    )
    mock_odds = odds_service or MagicMock(spec=OddsService)
    if odds_service is None:
        mock_odds._board_cache = {}
        mock_odds.requests_remaining = 420
        mock_odds.snapshot_and_track_picks.return_value = {
            "game_date": "2026-04-10",
            "games_analyzed": 1,
            "lines_available": 10,
            "lines_from_cache": True,
            "matched_players": 5,
            "picks_registered": 2,
            "requests_remaining": 420,
            "requests_used": 0,
        }
        mock_odds.grade_pending_picks.return_value = {
            "graded": 0,
            "wins": 0,
            "losses": 0,
            "pushes": 0,
            "voids": 0,
        }
        mock_odds.get_lines_for_date.return_value = []
        mock_odds.get_performance_summary.return_value = {
            "selected_date": None,
            "overall": {"total": 0, "wins": 0, "losses": 0, "pushes": 0, "voids": 0, "pending": 0, "win_rate_pct": None, "roi_pct": None, "net_units": 0.0},
            "by_stat": [],
            "by_edge_bucket": [],
            "by_date": [],
            "requests_remaining": 420,
            "picks": [],
        }

    app = create_app(
        settings=settings,
        simulator=simulator or MagicMock(),
        agent_graph=agent_graph or MagicMock(),
        agent_nodes=agent_nodes or MagicMock(),
        slate_service=_DummySlateService(duckdb_path=settings.duckdb_path),
        injury_service=_DummyInjuryService(),
        odds_service=mock_odds,
        enable_scheduler=False,
    )
    return TestClient(app, raise_server_exceptions=False), settings, mock_odds


def test_health_check_is_public_and_safe(tmp_path: Path) -> None:
    client, _, _ = _build_secured_client(tmp_path)
    resp = client.get("/api/v1/health")
    assert resp.status_code == 200
    body = resp.json()
    assert body["status"] == "ok"
    assert "auth_token_secret" not in str(body)
    assert "auth_password" not in str(body)
    assert resp.headers.get("x-content-type-options") == "nosniff"


@pytest.mark.parametrize(
    ("method", "path", "payload"),
    [
        ("POST", "/api/v1/sync", None),
        ("POST", "/api/v1/props/snapshot", None),
        ("POST", "/api/v1/props/grade", None),
        ("POST", "/api/v1/props/parlays/grade", None),
        ("PATCH", "/api/v1/props/picks/pick-123/grade", {"status": "WIN"}),
        ("PATCH", "/api/v1/props/parlays/parlay-123/legs/pick-123/grade", {"status": "VOID"}),
        ("GET", "/api/v1/props/performance", None),
        ("GET", "/api/v1/props/parlays", None),
        ("POST", "/api/v1/props/parlays", _sample_parlay_payload()),
        ("DELETE", "/api/v1/props/parlays/parlay-123", None),
        (
            "POST",
            "/api/v1/explain",
            {"player_name": "Jamal Murray", "opponent_team": "LAL", "out_players": []},
        ),
        ("POST", "/api/v1/ask", {"query": "Como proyecta Murray?"}),
        ("POST", "/api/v1/chat", {"messages": [{"role": "user", "content": "Hola"}]}),
    ],
)
def test_protected_endpoints_reject_missing_and_invalid_credentials_without_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    method: str,
    path: str,
    payload: dict[str, Any] | None,
) -> None:
    sync_spy = MagicMock()
    chat_spy = MagicMock()
    monkeypatch.setattr("nba_stats.api.app.sync_finished_games_from_cdn", sync_spy)
    monkeypatch.setattr("nba_stats.api.app.run_copilot_chat", chat_spy)

    client, settings, mock_odds = _build_secured_client(tmp_path)

    # 1. Missing credentials -> 401
    r_missing = client.request(method, path, json=payload)
    assert r_missing.status_code == 401

    # 2. Invalid Bearer token -> 401
    r_invalid = client.request(
        method,
        path,
        json=payload,
        headers={"Authorization": "Bearer invalid.token.value"},
    )
    assert r_invalid.status_code == 401

    wrong_secret_token, _, _ = create_access_token(
        secret="wrong-secret-key-at-least-32-chars!!",
        ttl_minutes=60,
    )
    r_wrong = client.request(
        method,
        path,
        json=payload,
        headers={"Authorization": f"Bearer {wrong_secret_token}"},
    )
    assert r_wrong.status_code == 401

    # 4. Zero side effects executed
    mock_odds.snapshot_and_track_picks.assert_not_called()
    mock_odds.grade_pending_picks.assert_not_called()
    mock_odds.manual_grade_pick.assert_not_called()
    sync_spy.assert_not_called()
    chat_spy.assert_not_called()
    with duckdb.connect(str(settings.duckdb_path)) as con:
        count = con.execute("SELECT COUNT(*) FROM tracked_parlays").fetchone()[0]
    assert count == 0


def test_authenticated_user_and_cron_least_privilege(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pw_hash = hash_password("hashed-owner-pass", iterations=100_000)
    client, settings, mock_odds = _build_secured_client(
        tmp_path,
        auth_password=None,
        auth_password_hash=pw_hash,
    )

    # Wrong password -> 401
    bad_login = client.post("/api/v1/auth/login", json={"password": "wrong"})
    assert bad_login.status_code == 401

    # Correct password -> 200 with short-lived Bearer token & no-store header
    ok_login = client.post("/api/v1/auth/login", json={"password": "hashed-owner-pass"})
    assert ok_login.status_code == 200
    assert "no-store" in (ok_login.headers.get("cache-control") or "")
    token = ok_login.json()["access_token"]
    user_headers = {"Authorization": f"Bearer {token}"}

    # Auth status reflects authenticated user
    st = client.get("/api/v1/auth/status", headers=user_headers)
    assert st.status_code == 200
    assert st.json()["authenticated"] is True
    assert st.json()["role"] == "user"

    # Authenticated user can create & delete a parlay
    save_r = client.post("/api/v1/props/parlays", json=_sample_parlay_payload(), headers=user_headers)
    assert save_r.status_code == 200
    parlay_id = save_r.json()["parlay_id"]

    del_r = client.delete(f"/api/v1/props/parlays/{parlay_id}", headers=user_headers)
    assert del_r.status_code == 200

    # Cron token CAN run operational snapshot endpoint
    cron_headers = {"X-Cron-Token": settings.cron_api_token or ""}
    snap_r = client.post("/api/v1/props/snapshot?mode=saver", headers=cron_headers)
    assert snap_r.status_code == 200
    mock_odds.snapshot_and_track_picks.assert_called_once()

    # Cron token CANNOT access interactive user-only endpoints (AI / Paper Trading writes) -> 403
    chat_spy = MagicMock()
    monkeypatch.setattr("nba_stats.api.app.run_copilot_chat", chat_spy)
    r_cron_chat = client.post(
        "/api/v1/chat",
        json={"messages": [{"role": "user", "content": "Hola"}]},
        headers=cron_headers,
    )
    assert r_cron_chat.status_code == 403
    chat_spy.assert_not_called()

    r_cron_parlay = client.post(
        "/api/v1/props/parlays",
        json=_sample_parlay_payload(),
        headers=cron_headers,
    )
    assert r_cron_parlay.status_code == 403


def test_production_fail_closed_without_secrets_and_ignores_bypass(tmp_path: Path) -> None:
    client, _, mock_odds = _build_secured_client(
        tmp_path,
        app_env="production",
        auth_password=None,
        auth_password_hash=None,
        auth_token_secret=None,
        cron_api_token=None,
        auth_bypass_local=True,  # MUST be ignored in production!
    )

    st = client.get("/api/v1/auth/status").json()
    assert st["auth_required"] is True
    assert st["authenticated"] is False
    assert st["configured"] is False

    # Login returns 503 (never logs in or crashes with secret leakage)
    login_r = client.post("/api/v1/auth/login", json={"password": "anything"})
    assert login_r.status_code == 503

    # Protected endpoint fails closed with 401 and zero side effects
    snap_r = client.post("/api/v1/props/snapshot")
    assert snap_r.status_code == 401
    mock_odds.snapshot_and_track_picks.assert_not_called()


def test_cors_allows_configured_origin_and_rejects_vercel_wildcard(tmp_path: Path) -> None:
    allowed = "https://mi-app-nba.example.com"
    client, _, _ = _build_secured_client(
        tmp_path,
        app_env="production",
        cors_origins=f"{allowed}, https://*.vercel.app",
    )

    # Allowed origin receives exact Access-Control-Allow-Origin and no credentials wildcard
    r_ok = client.options(
        "/api/v1/health",
        headers={
            "Origin": allowed,
            "Access-Control-Request-Method": "GET",
        },
    )
    assert r_ok.status_code == 200
    assert r_ok.headers.get("access-control-allow-origin") == allowed
    assert r_ok.headers.get("access-control-allow-credentials") != "true"

    # Arbitrary *.vercel.app origin is REJECTED (no ACAO header)
    r_vercel = client.options(
        "/api/v1/health",
        headers={
            "Origin": "https://attacker-clone.vercel.app",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in r_vercel.headers

    # Localhost is NOT allowed in production unless explicitly listed
    r_local = client.options(
        "/api/v1/health",
        headers={
            "Origin": "http://localhost:5173",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in r_local.headers


def test_rate_limiting_protects_login_and_credit_endpoints(tmp_path: Path) -> None:
    client, settings, _ = _build_secured_client(tmp_path, rate_limit_enabled=True)

    # Login brute-force protection: limit is 8 req / 60s
    for _ in range(8):
        r = client.post("/api/v1/auth/login", json={"password": "wrong"})
        assert r.status_code == 401
    r_limited = client.post("/api/v1/auth/login", json={"password": "wrong"})
    assert r_limited.status_code == 429
    assert "retry-after" in r_limited.headers

    # Odds snapshot credit protection: limit is 4 req / 300s (using cron token)
    cron_headers = {"X-Cron-Token": settings.cron_api_token or ""}
    for _ in range(4):
        r = client.post("/api/v1/props/snapshot?mode=saver", headers=cron_headers)
        assert r.status_code == 200
    r_snap_limited = client.post("/api/v1/props/snapshot?mode=saver", headers=cron_headers)
    assert r_snap_limited.status_code == 429
    assert "retry-after" in r_snap_limited.headers


def test_safe_error_handling_hides_internal_details_and_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failing_sim = MagicMock()
    failing_sim.simulate.side_effect = FileNotFoundError(
        "C:\\secret\\internal\\path\\model_pts.lgb not found"
    )
    failing_odds = MagicMock(spec=OddsService)
    failing_odds._board_cache = {}
    failing_odds.snapshot_and_track_picks.side_effect = RuntimeError(
        "Upstream failed: apiKey=SUPER_SECRET_ODDS_KEY_12345 at /srv/app/odds.py"
    )

    client, settings, _ = _build_secured_client(
        tmp_path,
        simulator=failing_sim,
        odds_service=failing_odds,
    )
    login = client.post("/api/v1/auth/login", json={"password": "s3cr3t-pass"})
    assert login.status_code == 200
    user_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}

    # 1. FileNotFoundError on simulate does not leak internal filesystem path
    r_sim = client.post(
        "/api/v1/simulate",
        json={"player_name": "Jamal Murray", "opponent_team": "LAL", "out_players": []},
    )
    assert r_sim.status_code == 503
    assert "C:\\secret" not in r_sim.text
    assert "model_pts.lgb" not in r_sim.text

    # 2. Internal exception on snapshot does not leak API key or stack trace
    r_snap = client.post("/api/v1/props/snapshot", headers=user_headers)
    assert r_snap.status_code == 500
    assert "SUPER_SECRET_ODDS_KEY_12345" not in r_snap.text
    assert "/srv/app/odds.py" not in r_snap.text

    # 3. Internal exception on chat does not leak raw exception details
    monkeypatch.setattr(
        "nba_stats.api.app.run_copilot_chat",
        MagicMock(side_effect=RuntimeError("Vertex credential token=SECRET_GCP_999")),
    )
    r_chat = client.post(
        "/api/v1/chat",
        json={"messages": [{"role": "user", "content": "Hola"}]},
        headers={**user_headers, "X-NBA-Client-Contract": "2"},
    )
    assert r_chat.status_code == 500
    assert "SECRET_GCP_999" not in r_chat.text
    assert "Traceback" not in r_chat.text
    assert settings.app_env == "production"


def _craft_raw_jwt(header: dict[str, Any], payload: dict[str, Any], secret: str) -> str:
    def _b64(obj: dict[str, Any]) -> str:
        raw = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    h = _b64(header)
    p = _b64(payload)
    sig = hmac.new(secret.encode("utf-8"), f"{h}.{p}".encode("ascii"), hashlib.sha256).digest()
    s = base64.urlsafe_b64encode(sig).rstrip(b"=").decode("ascii")
    return f"{h}.{p}.{s}"


def test_jwt_hardening_expired_alg_tampered_malformed_and_oversized(tmp_path: Path) -> None:
    secret = "super-secret-signing-key-32-chars!!"
    now = int(time.time())

    # 1. Expired token -> rejected
    expired = _craft_raw_jwt(
        {"alg": "HS256", "typ": "JWT"},
        {"sub": "owner", "scope": "user", "iat": now - 600, "exp": now - 10},
        secret,
    )
    assert verify_access_token(expired, secret) is None

    # 2. Invalid algorithm ("none" and "RS256") -> rejected even with valid HMAC sig
    alg_none = _craft_raw_jwt(
        {"alg": "none", "typ": "JWT"},
        {"sub": "owner", "scope": "user", "iat": now, "exp": now + 600},
        secret,
    )
    alg_rs256 = _craft_raw_jwt(
        {"alg": "RS256", "typ": "JWT"},
        {"sub": "owner", "scope": "user", "iat": now, "exp": now + 600},
        secret,
    )
    assert verify_access_token(alg_none, secret) is None
    assert verify_access_token(alg_rs256, secret) is None

    # 3. Tampered payload -> rejected
    valid_token, _, _ = create_access_token(secret=secret, ttl_minutes=60)
    h_b64, _, s_b64 = valid_token.split(".")
    tampered_payload = base64.urlsafe_b64encode(
        json.dumps({"sub": "attacker", "scope": "user", "iat": now, "exp": now + 99999}).encode()
    ).rstrip(b"=").decode("ascii")
    assert verify_access_token(f"{h_b64}.{tampered_payload}.{s_b64}", secret) is None

    # 4. Malformed tokens, boolean exp, wrong scope, oversized token -> rejected
    assert verify_access_token("not-a-jwt", secret) is None
    assert verify_access_token("a.b.c.d", secret) is None
    assert verify_access_token("!!!.@@@.###", secret) is None
    assert verify_access_token("a" * 2049, secret) is None
    bool_exp = _craft_raw_jwt(
        {"alg": "HS256", "typ": "JWT"},
        {"sub": "owner", "scope": "user", "iat": now, "exp": True},
        secret,
    )
    assert verify_access_token(bool_exp, secret) is None
    bad_scope = _craft_raw_jwt(
        {"alg": "HS256", "typ": "JWT"},
        {"sub": "owner", "scope": "admin", "iat": now, "exp": now + 600},
        secret,
    )
    assert verify_access_token(bad_scope, secret) is None

    # End-to-end check: expired token receives 401 on protected endpoint
    client, _, _ = _build_secured_client(tmp_path, auth_token_secret=secret)
    r = client.get("/api/v1/props/performance", headers={"Authorization": f"Bearer {expired}"})
    assert r.status_code == 401


def test_weak_secrets_and_weak_pbkdf2_hashes_are_rejected(tmp_path: Path) -> None:
    # Weak PBKDF2 hashes rejected
    assert verify_password_hash("pass", "pbkdf2_sha256$1000$0123456789abcdef$" + "a" * 64) is False
    assert verify_password_hash("pass", "pbkdf2_sha256$150000$short$" + "a" * 64) is False
    assert verify_password_hash("pass", "pbkdf2_sha256$150000$0123456789abcdef$nothex") is False

    # Short AUTH_TOKEN_SECRET (<32 chars) and short CRON_API_TOKEN (<24 chars) fail closed
    client, _, _ = _build_secured_client(
        tmp_path,
        app_env="production",
        auth_password="valid-password",
        auth_token_secret="too-short-secret",
        cron_api_token="short-cron",
    )
    assert client.post("/api/v1/auth/login", json={"password": "valid-password"}).status_code == 503
    assert client.post("/api/v1/props/snapshot", headers={"X-Cron-Token": "short-cron"}).status_code == 401


def test_private_paper_trading_endpoints_require_user_not_cron(tmp_path: Path) -> None:
    client, settings, _ = _build_secured_client(tmp_path)
    cron_headers = {"X-Cron-Token": settings.cron_api_token or ""}

    # Cron token is forbidden on private Paper Trading reads -> 403
    assert client.get("/api/v1/props/performance", headers=cron_headers).status_code == 403
    assert client.get("/api/v1/props/parlays", headers=cron_headers).status_code == 403

    # Authenticated user succeeds -> 200 with Cache-Control: no-store
    login = client.post("/api/v1/auth/login", json={"password": "s3cr3t-pass"})
    user_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    r_perf = client.get("/api/v1/props/performance", headers=user_headers)
    r_parl = client.get("/api/v1/props/parlays", headers=user_headers)
    assert r_perf.status_code == 200
    assert r_parl.status_code == 200
    assert "no-store" in (r_perf.headers.get("cache-control") or "")
    assert "no-store" in (r_parl.headers.get("cache-control") or "")


def test_rate_limiter_resists_xff_spoofing_and_cleans_expired_entries(tmp_path: Path) -> None:
    client, _, _ = _build_secured_client(tmp_path, rate_limit_enabled=True)

    # Spoofing different leading XFF IPs while rightmost GFE IP stays the same still hits 429
    for i in range(8):
        r = client.post(
            "/api/v1/auth/login",
            json={"password": "wrong"},
            headers={"X-Forwarded-For": f"10.0.0.{i}, 203.0.113.42"},
        )
        assert r.status_code == 401
    r_blocked = client.post(
        "/api/v1/auth/login",
        json={"password": "wrong"},
        headers={"X-Forwarded-For": "10.0.0.99, 203.0.113.42"},
    )
    assert r_blocked.status_code == 429

    # Cleanup removes expired entries and bounds memory
    limiter = InMemoryRateLimiter(enabled=True, max_keys=100, cleanup_interval_seconds=1.0)
    for i in range(25):
        limiter.check("test_bucket", f"198.51.100.{i}", max_requests=5, window_seconds=2)
    assert len(limiter._events) == 25
    removed = limiter.cleanup_expired(now=time.monotonic() + 10.0)
    assert removed == 25
    assert len(limiter._events) == 0


def test_manual_grade_patch_endpoints_require_user_not_cron_and_cors_allows_patch(
    tmp_path: Path,
) -> None:
    allowed = "https://mi-app-nba.example.com"
    client, settings, mock_odds = _build_secured_client(
        tmp_path,
        cors_origins=allowed,
    )
    mock_odds.manual_grade_pick.return_value = {
        "pick_id": "2026-04-10_102_pts",
        "status": "WIN",
        "actual_value": 24.0,
        "profit_units": 0.9,
    }

    # CORS preflight allows PATCH on configured origin
    preflight = client.options(
        "/api/v1/props/picks/2026-04-10_102_pts/grade",
        headers={
            "Origin": allowed,
            "Access-Control-Request-Method": "PATCH",
            "Access-Control-Request-Headers": "Authorization, Content-Type",
        },
    )
    assert preflight.status_code == 200
    assert preflight.headers.get("access-control-allow-origin") == allowed
    assert "PATCH" in (preflight.headers.get("access-control-allow-methods") or "")

    # Authenticate as user and create a parlay to test leg manual grading
    login = client.post("/api/v1/auth/login", json={"password": "s3cr3t-pass"})
    user_headers = {"Authorization": f"Bearer {login.json()['access_token']}"}
    cron_headers = {"X-Cron-Token": settings.cron_api_token or ""}

    saved = client.post("/api/v1/props/parlays", json=_sample_parlay_payload(), headers=user_headers)
    assert saved.status_code == 200
    parlay_id = saved.json()["parlay_id"]

    # Cron token is FORBIDDEN (403) on both manual PATCH endpoints
    r_cron_pick = client.patch(
        "/api/v1/props/picks/2026-04-10_102_pts/grade",
        json={"status": "WIN"},
        headers=cron_headers,
    )
    assert r_cron_pick.status_code == 403
    mock_odds.manual_grade_pick.assert_not_called()

    r_cron_leg = client.patch(
        f"/api/v1/props/parlays/{parlay_id}/legs/2026-04-10_102_pts/grade",
        json={"status": "VOID"},
        headers=cron_headers,
    )
    assert r_cron_leg.status_code == 403

    # Authenticated user succeeds on both manual PATCH endpoints
    r_user_pick = client.patch(
        "/api/v1/props/picks/2026-04-10_102_pts/grade",
        json={"status": "WIN"},
        headers=user_headers,
    )
    assert r_user_pick.status_code == 200
    mock_odds.manual_grade_pick.assert_called_once()

    r_user_leg = client.patch(
        f"/api/v1/props/parlays/{parlay_id}/legs/2026-04-10_102_pts/grade",
        json={"status": "VOID"},
        headers=user_headers,
    )
    assert r_user_leg.status_code == 200
    assert r_user_leg.json()["status"] == "VOID"


