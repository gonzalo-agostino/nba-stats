"""Run the Betano extension in a disposable browser profile with all traffic mocked."""

from argparse import ArgumentParser
from json import loads
from pathlib import Path
from tempfile import TemporaryDirectory

from playwright.sync_api import expect, sync_playwright

EVENT_ID = "96530133"
EVENT_URL = f"https://www.betano.bet.ar/cuotas-de-partido/equipo-local-equipo-visitante/{EVENT_ID}/"
EXTENSION = Path(__file__).resolve().parent / "betano_capture"
FIXTURE = """
<div class="table-layout-container">
  <span data-qa="market-type-id-1">Puntos Más/Menos</span>
  <div data-qa="player-name-in-table">Jugador de prueba</div>
  <div data-qa="event-selection" data-selnid="11"
       aria-label="Bet on Más de 19.5 with odds 1.85."></div>
  <button data-qa="event-selection" data-selnid="12"
          aria-label="Bet on Menos 19.5 with odds 1.95."></button>
  <button data-qa="event-selection" data-selnid="13" disabled
          aria-label="Bet on Menos 20.5 with odds 1.84."></button>
</div>
<div class="table-layout-container">
  <span data-qa="market-type-id-2">Puntos 1.er período</span>
  <div data-qa="player-name-in-table">Jugador de prueba</div>
  <div data-qa="event-selection" data-selnid="14"
       aria-label="Bet on Más de 5.5 with odds 1.91."></div>
</div>
<div class="table-layout-container">
  <span data-qa="market-type-id-3">Puntos</span>
  <div data-qa="player-name-in-table">Jugador de prueba</div>
  <div data-qa="event-selection" data-selnid="15"
       aria-label="Bet on 20+ with odds 1.85."></div>
</div>
"""


def check(html, expected, browser):
    with TemporaryDirectory() as profile, sync_playwright() as playwright:
        context = playwright.chromium.launch_persistent_context(
            profile,
            executable_path=browser,
            headless=True,
            ignore_default_args=["--disable-extensions"],
            args=[f"--disable-extensions-except={EXTENSION}", f"--load-extension={EXTENSION}"],
        )
        try:

            def serve(route):
                if route.request.url == EVENT_URL:
                    route.fulfill(body=html, content_type="text/html; charset=utf-8")
                else:
                    route.abort()

            context.route("https://**/*", serve)
            page = context.new_page()
            page.goto(EVENT_URL, wait_until="domcontentloaded")
            worker = (
                context.service_workers[0]
                if context.service_workers
                else context.wait_for_event("serviceworker", timeout=10_000)
            )
            popup = context.new_page()
            popup.goto(worker.url.replace("background.js", "popup.html"))
            expect(popup.get_by_role("status")).to_contain_text("1 captura guardada", timeout=8_000)
            captures = worker.evaluate("readHistory(true)")
            snapshot = captures[0]
            assert snapshot["eventId"] == EVENT_ID
            assert len(snapshot["selections"]) == expected
            if html == FIXTURE:
                assert [row["side"] for row in snapshot["selections"]] == [
                    "over",
                    "under",
                    "at_least",
                ]

            first = snapshot["selections"][0]
            page.locator(f'[data-selnid="{first["selectionId"]}"]').first.evaluate(
                """node => node.setAttribute('aria-label', node.getAttribute('aria-label')
                  .replace(/with odds .+\\.$/, 'with odds 2.99.'))"""
            )
            expect(popup.get_by_role("status")).to_contain_text(
                "2 capturas guardadas", timeout=5_000
            )
            with popup.expect_download() as download:
                popup.get_by_role("button", name="Exportar JSON").click()
            report = loads(download.value.path().read_text(encoding="utf-8"))
            assert len(report["captures"]) == 2
            assert any(
                row["selectionId"] == first["selectionId"] and row["oddsDecimal"] == 2.99
                for row in report["captures"][1]["selections"]
            )
            print(f"PASS {expected} selections, market scope, price update, and JSON export")
        finally:
            context.close()


if __name__ == "__main__":
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--browser", type=Path, help="Brave or Chromium executable")
    parser.add_argument("--html", type=Path, help="Optional Betano market HTML saved locally")
    parser.add_argument("--expected-selections", type=int, default=3)
    args = parser.parse_args()
    capture = args.html.read_text(encoding="utf-8-sig") if args.html else FIXTURE
    check(capture, args.expected_selections, args.browser)
