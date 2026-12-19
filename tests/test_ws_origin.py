"""WebSocket Origin check (cross-site WebSocket hijacking defence).

Browsers send ``Origin`` on every WebSocket handshake and do not apply
CORS to it, so the server refuses foreign origins itself (4403). The
TestClient talks to host ``testserver``.
"""

from __future__ import annotations

import pytest
from fastapi.websockets import WebSocketDisconnect

from app.websocket import origin_allowed
from tests.conftest import make_board, register, ws_ticket


def _closed_with(client, url, headers, code):
    with pytest.raises(WebSocketDisconnect) as exc, client.websocket_connect(
        url, headers=headers
    ):
        pass
    assert exc.value.code == code


def _board(client):
    alice = register(client, "alice")
    bid = make_board(client, alice["access_token"])["id"]
    return alice["access_token"], bid


def test_same_origin_handshake_is_accepted(client):
    token, bid = _board(client)
    url = f"/ws/boards/{bid}?ticket={ws_ticket(client, token, bid)}"
    with client.websocket_connect(url, headers={"origin": "http://testserver"}) as ws:
        assert ws.receive_json()["type"] == "welcome"


def test_foreign_origin_is_refused_without_burning_the_ticket(client):
    token, bid = _board(client)
    ticket = ws_ticket(client, token, bid)
    url = f"/ws/boards/{bid}?ticket={ticket}"
    _closed_with(client, url, {"origin": "https://evil.example"}, 4403)
    _closed_with(client, url, {"origin": "null"}, 4403)
    # the refused handshakes never reached ticket redemption
    with client.websocket_connect(url, headers={"origin": "http://testserver"}) as ws:
        assert ws.receive_json()["type"] == "welcome"


def test_no_origin_header_is_allowed(client):
    """Non-browser clients (CLI, smoke scripts) send no Origin; the
    ticket still authenticates them."""
    token, bid = _board(client)
    with client.websocket_connect(f"/ws/boards/{bid}?ticket={ws_ticket(client, token, bid)}") as ws:
        assert ws.receive_json()["type"] == "welcome"


def test_configured_extra_origin_is_allowed(client, monkeypatch):
    monkeypatch.setenv("COLLAB_ALLOWED_ORIGINS", "https://board.example.org, https://x.test")
    token, bid = _board(client)
    url = f"/ws/boards/{bid}?ticket={ws_ticket(client, token, bid)}"
    with client.websocket_connect(url, headers={"origin": "https://board.example.org/"}) as ws:
        assert ws.receive_json()["type"] == "welcome"


@pytest.mark.parametrize(
    ("origin", "host", "ok"),
    [
        (None, "a.test", True),
        ("http://a.test", "a.test", True),
        ("HTTPS://A.TEST:8443", "a.test:8443", True),
        ("http://a.test.evil.com", "a.test", False),
        ("http://evil.com", "a.test", False),
        ("http://a.test", None, False),
        ("null", "a.test", False),
        ("file://", "a.test", False),
        ("chrome-extension://abc", "a.test", False),
    ],
)
def test_origin_allowed_rules(origin, host, ok, monkeypatch):
    monkeypatch.delenv("COLLAB_ALLOWED_ORIGINS", raising=False)
    assert origin_allowed(origin, host) is ok
