"""Request body cap (FastAPI ``max_body_size``): oversized bodies get 413
before they are buffered and parsed; the largest legitimate body fits."""

from __future__ import annotations

import json

from app.main import MAX_BODY_BYTES
from tests.conftest import auth_headers, make_board, register


def _setup(client):
    token = register(client, "alice")["access_token"]
    return token, make_board(client, token)["id"]


def test_largest_legitimate_item_fits(client):
    token, bid = _setup(client)
    # 5000 astral characters, ASCII-escaped: the worst case for item text.
    body = json.dumps({"type": "note", "x": 1, "y": 1, "w": 100, "h": 100,
                       "text": "\U0001F600" * 5000}, ensure_ascii=True)
    assert len(body) < MAX_BODY_BYTES
    resp = client.post(f"/boards/{bid}/items", content=body,
                       headers={**auth_headers(token), "content-type": "application/json"})
    assert resp.status_code == 201, resp.text


def test_oversized_body_is_413(client):
    token, bid = _setup(client)
    body = json.dumps({"type": "note", "x": 1, "y": 1, "w": 100, "h": 100,
                       "text": "a" * (MAX_BODY_BYTES + 1)})
    resp = client.post(f"/boards/{bid}/items", content=body,
                       headers={**auth_headers(token), "content-type": "application/json"})
    assert resp.status_code == 413


def test_oversized_chunked_body_is_413(client):
    """No Content-Length (chunked upload): counted as it is read."""
    token, bid = _setup(client)

    def chunks():
        yield b'{"type": "note", "text": "'
        for _ in range(MAX_BODY_BYTES // 1024 + 2):
            yield b"a" * 1024
        yield b'"}'

    resp = client.post(f"/boards/{bid}/items", content=chunks(),
                       headers={**auth_headers(token), "content-type": "application/json"})
    assert resp.status_code == 413


def test_oversized_login_is_413_not_401(client):
    resp = client.post("/auth/login", content=b'{"username": "' + b"a" * MAX_BODY_BYTES + b'"}',
                       headers={"content-type": "application/json"})
    assert resp.status_code == 413
