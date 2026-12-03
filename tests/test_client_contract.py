from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from nba_stats.api.app import create_app
from nba_stats.config import Settings

ORIGIN = "http://localhost:4173"
HEADER = "X-NBA-Client-Contract"
ROUTES = [
    ("/api/v1/props/build-parlay", {"target_odds": 3.5}),
    ("/api/v1/chat", {"messages": [{"role": "user", "content": "Hola"}]}),
]


@pytest.fixture
def contract_api(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    odds = MagicMock()
    odds.build_prop_board.return_value = {"game_date": "2026-11-28", "items": []}
    chat = MagicMock(return_value={"reply": "Respuesta de prueba", "tools_used": []})
    monkeypatch.setattr("nba_stats.api.app.run_copilot_chat", chat)
    app = create_app(
        settings=Settings(
            _env_file=None,
            app_env="test",
            auth_bypass_local=True,
            nba_stats_data_dir=tmp_path,
            hf_dataset_repo=None,
            the_odds_api_key=None,
        ),
        simulator=MagicMock(),
        odds_service=odds,
    )
    return TestClient(app), odds.build_prop_board, chat


@pytest.mark.parametrize(("path", "payload"), ROUTES)
@pytest.mark.parametrize(
    ("version", "query", "expected"),
    [
        (None, "", 409),
        ("1", "", 409),
        ("2", "", 200),
        (None, "?client_contract=2", 200),
        (None, "?client_contract=1", 409),
        ("1", "?client_contract=2", 409),
        (None, "?client_contract=2&client_contract=1", 409),
    ],
)
def test_contract_rejects_before_paid_work(contract_api, path, payload, version, query, expected):
    client, board, chat = contract_api
    headers = {"Origin": ORIGIN}
    if version is not None:
        headers[HEADER] = version
    response = client.post(path + query, json=payload, headers=headers)

    assert response.status_code == expected
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    if expected == 409:
        assert response.json()["detail"].startswith("Actualizá NBA Stats")
        assert response.headers["Cache-Control"] == "no-store"
        board.assert_not_called()
        chat.assert_not_called()
    elif path.endswith("/chat"):
        chat.assert_called_once()
    else:
        board.assert_called_once()


@pytest.mark.parametrize(("path", "_payload"), ROUTES)
def test_contract_preflight(contract_api, path, _payload):
    client, board, chat = contract_api
    headers = {
        "Origin": ORIGIN,
        "Access-Control-Request-Method": "POST",
        "Access-Control-Request-Headers": f"authorization, content-type, {HEADER}",
    }
    response = client.options(path, headers=headers)
    assert response.status_code == 200
    assert response.headers["Access-Control-Allow-Origin"] == ORIGIN
    assert HEADER.lower() in response.headers["Access-Control-Allow-Headers"].lower()
    denied = client.options(path, headers={**headers, "Origin": "https://untrusted.invalid"})
    assert denied.status_code == 400
    assert "Access-Control-Allow-Origin" not in denied.headers
    board.assert_not_called()
    chat.assert_not_called()
