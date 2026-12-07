"""Run the existing cross-version matrix in isolated Chromium; fail on any mismatch."""
import json
import re
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from urllib.request import urlopen

from playwright.sync_api import expect, sync_playwright

ROOT = Path(__file__).resolve().parents[1]


def check_update_all(browser):
    context = browser.new_context(service_workers="block")
    page = context.new_page()
    page.clock.set_fixed_time(datetime(2026, 12, 5, 17, tzinfo=UTC))
    game_date = "2026-12-05"
    requests = []
    errors = []
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.add_init_script("""
        localStorage.setItem("nba_props_board_v1", JSON.stringify({
            game_date: "2026-12-04", items: [], games: []
        }));
    """)
    payloads = {
        "/api/v1/auth/status": {"auth_required": False},
        "/api/v1/teams": [],
        "/api/v1/slate/today": {
            "game_date": game_date,
            "games": [{"game_id": "synthetic", "game_state": "pre", "commence_time_utc": "2026-12-06T00:30Z"}],
        },
        "/api/v1/props/board": {"game_date": game_date, "games": [], "items": []},
        "/api/v1/props/performance": {"by_stat": [], "by_edge_bucket": []},
        "/api/v1/props/parlays": {"overall": {"total": 0}, "parlays": []},
        "/api/v1/models/shadow/compare": {"rows": []},
        "/api/v1/sync": {"games_ingested": 2, "graded_picks": {"graded": 1}},
        "/api/v1/models/shadow/capture": {"captured_runs": 0, "skipped_games": [{"reason": "game_finished"}]},
        "/api/v1/props/snapshot": {
            "lines_available": 24,
            "picks_registered": 3,
            "shadow_capture": {"captured_runs": 2},
        },
    }

    def route_page(route):
        url = urlsplit(route.request.url)
        if url.netloc != "update.test":
            route.abort()
        elif url.path.startswith("/api/"):
            params = parse_qs(url.query)
            requests.append((route.request.method, url.path, params))
            payload = payloads.get(url.path, {})
            if url.path in {"/api/v1/slate/today", "/api/v1/props/board"}:
                payload = {**payload, "game_date": params.get("game_date", ["2026-12-04"])[0]}
            route.fulfill(json=payload)
        elif url.path == "/" or url.path.startswith("/assets/"):
            route.fulfill(path=ROOT / "frontend" / "dist" / (url.path.lstrip("/") or "index.html"))
        else:
            route.fulfill(status=404)

    def mutations():
        return [(path, params) for method, path, params in requests if method == "POST"]

    page.route("**/*", route_page)
    page.goto("http://update.test/")
    update = page.get_by_role("button", name="Actualizar todo", exact=True)
    expect(update).to_be_enabled()
    date_picker = page.locator('input[type="date"]').filter(visible=True)
    expect(date_picker).to_have_value(game_date)
    page.get_by_role("button", name="Sombra", exact=True).filter(visible=True).click()
    update.click()
    dialog = page.get_by_role("dialog", name="Opciones de actualización")
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name="Cancelar", exact=True).click()
    expect(dialog).to_have_count(0)
    assert not mutations(), requests

    update.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name=re.compile(r"Solo gratis")).click()
    expect(page.get_by_role("status")).to_contain_text("no tiene partidos elegibles")
    assert mutations() == [
        ("/api/v1/sync", {}),
        ("/api/v1/models/shadow/capture", {"game_date": [game_date]}),
    ], requests
    assert all(params == {"game_date": [game_date]} for _, path, params in requests if path == "/api/v1/slate/today")

    requests.clear()
    update.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name=re.compile(r"Ahorro")).click()
    expect(page.get_by_role("status")).to_contain_text("24 líneas disponibles (ahorro)")
    expect(page.get_by_role("status")).to_contain_text("2 capturas guardadas")
    assert mutations() == [
        ("/api/v1/sync", {}),
        ("/api/v1/props/snapshot", {"game_date": [game_date], "mode": ["saver"], "force_refresh": ["true"]}),
    ], requests

    requests.clear()
    update.click()
    expect(dialog).to_be_visible()
    dialog.get_by_role("button", name=re.compile(r"Completo \(10 stats\)")).click()
    expect(page.get_by_role("status")).to_contain_text("24 líneas disponibles (completo)")
    expect(page.get_by_role("status")).to_contain_text("2 capturas guardadas")
    assert mutations() == [
        ("/api/v1/sync", {}),
        ("/api/v1/props/snapshot", {"game_date": [game_date], "mode": ["full"], "force_refresh": ["true"]}),
    ], requests

    requests.clear()
    page.get_by_role("button", name="Props", exact=True).filter(visible=True).click()
    page.get_by_role("button", name="Día anterior", exact=True).click()
    expect(date_picker).to_have_value("2026-12-04")
    page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
    expect(date_picker).to_have_value(game_date)
    expect(update).to_be_enabled()

    page.clock.set_fixed_time(datetime(2026, 12, 6, 9, tzinfo=UTC))
    with page.expect_request(lambda req: "/props/board?game_date=2026-12-06" in req.url):
        page.evaluate("window.dispatchEvent(new PageTransitionEvent('pageshow', {persisted: true}))")
    expect(date_picker).to_have_value("2026-12-06")
    expect(update).to_be_enabled()
    assert not mutations(), requests
    assert not errors, errors
    context.close()


def main():
    reports = ROOT / 'reports'
    reports.mkdir(exist_ok=True)
    with (reports / 'browser-server.log').open('w') as log:
        server = subprocess.Popen([sys.executable, 'scripts/check_browser_contract.py'], cwd=ROOT, stdout=log, stderr=log)
        try:
            for _ in range(180):
                if server.poll() is not None:
                    raise RuntimeError('Matrix server exited; inspect reports/browser-server.log')
                try:
                    urlopen('http://127.0.0.1:4191/', timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.5)
            else:
                raise RuntimeError('Matrix startup timeout')
            with sync_playwright() as pw:
                browser = pw.chromium.launch()
                check_update_all(browser)
                context = browser.new_context()
                blocked = []
                def route(request):
                    if request.request.url.startswith(('http://127.0.0.1:', 'http://localhost:')):
                        request.continue_()
                    else:
                        blocked.append(request.request.url)
                        request.abort()
                context.route('**/*', route)
                page = context.new_page()
                errors = []
                page.on('pageerror', lambda error: errors.append(str(error)))
                page.goto('http://127.0.0.1:4191/matrix.html')
                expect(page.locator("#results")).to_contain_text(re.compile(r"/8 passed"), timeout=30000)
                result = page.locator('#results').inner_text()
                (reports / 'chromium.json').write_text(json.dumps({'matrix': result, 'page_errors': errors, 'blocked': blocked}, indent=2))
                page.screenshot(path=str(reports / 'chromium.png'))
                assert result.startswith('8/8 passed'), result
                # Use real builder output, then simulate the structured eligibility rejection.
                payload = context.request.post('http://127.0.0.1:4193/api/v1/props/build-parlay?client_contract=2', data={'target_odds': 3.5}).json()
                saves = []
                def api_route(route):
                    if '/build-parlay' in route.request.url:
                        route.fulfill(json=payload)
                    elif '/props/parlays' in route.request.url:
                        saves.append(route.request.headers.get('idempotency-key'))
                        route.fulfill(status=422, json={'detail': {'code': 'PREGAME_ELIGIBILITY_VIOLATION', 'message': 'Fixture: partido iniciado'}})
                    else:
                        route.fulfill(json={})
                context.route('http://127.0.0.1:4193/**', api_route)
                page.goto('http://127.0.0.1:4191/')
                save = page.get_by_role('button', name='Guardar en Historial')
                expect(save).to_be_enabled()
                save.click()
                expect(page.get_by_text('Fixture: partido iniciado', exact=True)).to_be_visible()
                expect(save).to_be_enabled()
                expect(page.get_by_text('Combinada guardada en tu historial', exact=False)).to_have_count(0)
                save.click()
                expect(save).to_be_enabled()
                assert len(saves) == 2 and saves[0] and saves[0] == saves[1], saves
                # SW registration and controlling the harness after a reload.
                for _ in range(100):
                    if page.evaluate("() => navigator.serviceWorker.controller !== null"):
                        break
                    time.sleep(0.1)
                else:
                    raise AssertionError('Service Worker did not claim the page')
                context.request.post('http://127.0.0.1:4191/__test_update')
                page.evaluate("async () => { const r = await navigator.serviceWorker.getRegistration(); await r.update(); }")
                update = page.get_by_role('button', name='Actualizar y recargar')
                expect(update).to_be_visible(timeout=30000)
                with page.expect_navigation():
                    update.click()
                expect(page.get_by_role('button', name='Guardar en Historial')).to_be_enabled()
                expect(page.get_by_role('button', name='Actualizar y recargar')).to_have_count(0)
                assert not errors, errors
                (reports / 'ui.json').write_text(json.dumps({'eligibility_422': 'passed', 'retry_idempotency': 'passed', 'service_worker_control': 'passed', 'pwa_update_reload': 'passed', 'page_errors': errors}, indent=2))
                browser.close()
                print(result)
                assert result.startswith('8/8 passed'), result
                assert not errors and not blocked, (errors, blocked)
        finally:
            # Parent handles SIGINT and terminates the API children on POSIX.
            if sys.platform == 'win32':
                subprocess.run(['taskkill', '/PID', str(server.pid), '/T', '/F'], capture_output=True, check=False)
            else:
                import signal
                server.send_signal(signal.SIGINT)
                server.wait(timeout=15)


if __name__ == '__main__':
    main()
