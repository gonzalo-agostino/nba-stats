"""Serve the DEPLOY-01 browser matrix. See browser-contract.md for instructions."""

import os
import socket
import subprocess
import sys
import tarfile
import time
from datetime import UTC, datetime, timedelta
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()
BASELINE = "893237e0a214164ce290a49d7b66f965b85a9d9b"
ORIGIN = "http://127.0.0.1:4191"


def run_api(source: Path, port: int, manual: bool = False) -> None:
    # Uvicorn and Windows' asyncio socket pair need loopback only.
    connect = socket.socket.connect
    connect_ex = socket.socket.connect_ex
    lookup = socket.getaddrinfo

    def local_only(original):
        def checked(sock, address):
            if address[0] not in {"127.0.0.1", "::1"}:
                raise RuntimeError("Browser matrix forbids external connections")
            return original(sock, address)

        return checked

    def local_lookup(host, *args, **kwargs):
        if host not in {None, "127.0.0.1", "::1", "localhost"}:
            raise RuntimeError("Browser matrix forbids external DNS")
        return lookup(host, *args, **kwargs)

    socket.socket.connect = local_only(connect)
    socket.socket.connect_ex = local_only(connect_ex)
    socket.getaddrinfo = local_lookup
    sys.path.insert(0, str(source / "src"))

    import uvicorn

    from nba_stats.api import app as api
    from nba_stats.api.odds import OddsService
    from nba_stats.api.parlay import build_parlay_recommendations
    from nba_stats.api.schemas import ParlayBuildRequest
    from nba_stats.config import Settings

    tipoff = datetime.now(UTC) + timedelta(hours=2)
    fixture_date = tipoff.astimezone(ZoneInfo("America/New_York")).date().isoformat()
    slate = MagicMock()
    slate.get_today_slate.return_value = {
        "game_date": fixture_date,
        "source": "nba_cdn_live", "stale": False, "fallback": False,
        "freshness": "fresh", "age_seconds": 0,
        "games": [{"game_id": f"fixture_{pid}", "game_state": "pre",
                   "away_team_id": 2, "away_abbr": "BBB", "home_team_id": 1,
                   "home_abbr": "AAA",
                   "game_status": "Scheduled", "commence_time_utc": tipoff.isoformat(),
                   "schedule_source": "nba_cdn_live"} for pid in (1, 2)],
    }
    items = [
        {
            "id": f"fixture_{player_id}_pts",
            "game_id": f"fixture_{player_id}",
            "player_id": player_id,
            "player_name": f"Jugador sintético {player_id}",
            "team_abbreviation": "AAA",
            "opponent_abbreviation": "BBB",
            "stat": "pts",
            "recommended_side": "OVER",
            "line": 10.5,
            "odds_decimal": 1.9,
            "bookmaker": "fixture",
            "ml_projection": 12.0,
            "ml_edge": 1.5,
            "ml_agrees": True,
            "conviction_score": 80,
            "l10": {"hits": 6, "total": 10, "pct": 60.0},
        }
        for player_id in (1, 2)
    ]
    summary = {"hits": 6, "total": 10, "pct": 60., "avg": 12., "avg_min": 32.}
    for item in items:
        item.update(game_date=fixture_date, pos_group="G", is_home=True,
                    is_back_to_back=False, injury_status=None, injury_note=None,
                    team_outs=[], opponent_outs=[], over_odds=1.9, under_odds=1.9,
                    team_spread=None, game_total=None, blowout_risk=False,
                    opp_def_rank=None, opp_def_rating_10=None, opp_pace_rank=None,
                    l5=summary, l10=summary, l20=summary, home_split=summary,
                    away_split=summary, games=[], teammates=[])
    recommendations = build_parlay_recommendations(items, ParlayBuildRequest(target_odds=3.5))
    assert recommendations["parlays"], "The synthetic board must yield a parlay"
    odds = (MagicMock(wraps=OddsService(Path.cwd() / "data/warehouse/nba.duckdb", api_key=None))
            if manual else MagicMock())
    odds.build_prop_board.return_value = {
        "game_date": fixture_date, "items": items, "total_props": len(items),
        "games": slate.get_today_slate.return_value["games"], "requests_remaining": None,
        "meta": {"cache_hit": True, "lines_freshness": "fresh", "slate_freshness": "fresh",
                 "slate_source": "synthetic", "budget_status": "synthetic_no_provider"},
    }
    injuries = MagicMock()
    injuries.get_injuries.return_value = {
        "updated_at": datetime.now(UTC).isoformat(), "by_team": {}, "by_name": {},
        "total_out": 0, "total_dtd": 0, "fallback": False, "stale": False,
        "freshness": "fresh", "age_seconds": 0,
    }
    injuries.cache_info.return_value = {"fingerprint": "synthetic"}
    api.run_copilot_chat = MagicMock(return_value={
        "reply": "Respuesta sintética",
        "tools_used": [],
        "cards": [{"type": "parlay", **recommendations}],
    })
    app = api.create_app(
        settings=Settings(
            _env_file=None,
            project_root=Path.cwd(),
            app_env="test",
            auth_bypass_local=not manual,
            auth_password="synthetic-lab-only" if manual else None,
            auth_token_secret="synthetic-lab-session-secret-minimum-32-characters" if manual else None,
            cors_origins=ORIGIN,
            hf_dataset_repo=None,
            the_odds_api_key=None,
        ),
        simulator=MagicMock(),
        odds_service=odds,
        slate_service=slate,
        injury_service=injuries,
    )
    if manual:
        assert app.state.hf_sync.manager.initialize_on_startup().ok
    uvicorn.run(app, host="127.0.0.1", port=port, lifespan="off")


class MatrixHandler(SimpleHTTPRequestHandler):
    def do_POST(self):
        if self.path != "/__test_update":
            self.send_error(404)
            return
        with (Path(self.directory) / "sw.js").open("a") as worker:
            worker.write("\n// Synthetic update for browser regression\n")
        self.send_response(204)
        self.end_headers()

    def end_headers(self):
        self.send_header("Cache-Control", "no-store")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; connect-src 'self' http://127.0.0.1:4192 http://127.0.0.1:4193",
        )
        super().end_headers()


def serve_matrix() -> None:
    with TemporaryDirectory(prefix="nba-browser-contract-") as temp:
        work = Path(temp)
        old = work / "old"
        old.mkdir()
        archive = work / "old.tar"
        subprocess.run(
            ["git", "archive", "-o", str(archive), BASELINE, "src", "frontend/src/lib"],
            cwd=ROOT,
            check=True,
        )
        with tarfile.open(archive) as source:
            source.extractall(old, filter="data")
        web = work / "web"
        web.mkdir()
        subprocess.run(
            ["node", str(SCRIPT.with_name("browser_contract.mjs")), str(old), str(web)],
            cwd=ROOT,
            check=True,
        )
        # Serve a production SW and actual UI components with synthetic API responses.
        matrix_index = (web / "index.html").read_bytes()
        import shutil
        shutil.copytree(ROOT / "frontend/dist", web, dirs_exist_ok=True)
        (web / "matrix.html").write_bytes(matrix_index)
        subprocess.run(["node", str(SCRIPT.with_name("browser_ui_harness.mjs")), str(web)], cwd=ROOT, check=True)
        (web / "index.html").write_text('<!doctype html><html><body><div id="root"></div><script src="/harness.js"></script></body></html>')
        # Whitelist OS settings needed by the interpreter. In particular, omit app settings,
        # credentials and PYTHONPATH inherited from the developer's shell.
        env = {
            key: value for key, value in os.environ.items()
            if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "HOME",
                               "USERPROFILE", "LOCALAPPDATA"}
        }
        server = partial(MatrixHandler, directory=web)
        children = []
        with ThreadingHTTPServer(("127.0.0.1", 4191), server) as http:
            try:
                for revision, port in ((old, 4192), (ROOT, 4193)):
                    children.append(subprocess.Popen(
                        [sys.executable, str(SCRIPT), str(revision), str(port)],
                        cwd=work,
                        env=env,
                    ))
                for port in (4192, 4193):
                    for _ in range(100):
                        try:
                            with socket.create_connection(("127.0.0.1", port), timeout=0.1):
                                break
                        except OSError:
                            if any(child.poll() is not None for child in children):
                                raise RuntimeError("A matrix backend exited during startup")
                            time.sleep(0.1)
                    else:
                        raise RuntimeError(f"Backend on port {port} did not start")
                print(f"Open {ORIGIN}/ in a browser. Ctrl+C stops the matrix.", flush=True)
                http.serve_forever()
            except KeyboardInterrupt:
                pass
            finally:
                for child in children:
                    child.terminate()
                for child in children:
                    child.wait()


if __name__ == "__main__":
    if len(sys.argv) in {3, 4}:
        run_api(Path(sys.argv[1]), int(sys.argv[2]), len(sys.argv) == 4 and sys.argv[3] == "--manual")
    else:
        serve_matrix()
