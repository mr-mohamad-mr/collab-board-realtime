"""Regression tests: client input that SQLite cannot store (or that is
not what the schema means) is a clean validation error, never a 500, a
dropped WebSocket or a silently stored bad value.

All three were found by the Hypothesis suite in tests/test_properties.py:

- an integer outside SQLite's signed 64-bit range (``z``, a path id, an
  op's ``item_id`` / ``base_version``) raised ``OverflowError`` inside
  sqlite3;
- an explicit ``null`` in an item patch reached a ``NOT NULL`` column
  and raised ``IntegrityError``;
- ``HEX_COLOR`` ended in ``$``, which also matches before a trailing
  newline, so ``"#aabbcc\n"`` was accepted and stored as a color.
"""

from __future__ import annotations

import pytest

from app import schemas
from tests.conftest import auth_headers, create_item, make_board, register, ws_url

TOO_BIG = 2**63  # one past SQLITE_INT_MAX


def _owner_board_item(client):
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    item = create_item(client, token, board["id"]).json()
    return token, board, item


@pytest.mark.parametrize("z", [TOO_BIG, -(2**63) - 1, schemas.Z_LIMIT + 1])
def test_create_item_rejects_out_of_range_z(client, z):
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    resp = create_item(client, token, board["id"], z=z)
    assert resp.status_code == 422


def test_z_at_js_safe_limit_is_accepted(client):
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    resp = create_item(client, token, board["id"], z=-schemas.Z_LIMIT)
    assert resp.status_code == 201
    assert resp.json()["z"] == -schemas.Z_LIMIT


@pytest.mark.parametrize("field", ["x", "y", "w", "h", "text", "color", "z"])
def test_patch_rejects_explicit_null(client, field):
    token, board, item = _owner_board_item(client)
    resp = client.patch(
        f"/boards/{board['id']}/items/{item['id']}",
        json={field: None},
        headers=auth_headers(token),
    )
    assert resp.status_code == 422
    assert "cannot be null" in resp.text
    # Nothing was written: the item still has its original version.
    items = client.get(f"/boards/{board['id']}/items", headers=auth_headers(token)).json()
    assert items[0]["version"] == item["version"]


@pytest.mark.parametrize(
    "path",
    [
        f"/boards/{TOO_BIG}",
        f"/boards/{TOO_BIG}/items",
        f"/boards/{TOO_BIG}/snapshot",
        f"/boards/1/activity?before_id={TOO_BIG}",
    ],
)
def test_out_of_range_ids_are_422_not_500(client, path):
    token, _board, _item = _owner_board_item(client)
    resp = client.get(path, headers=auth_headers(token))
    assert resp.status_code == 422


def test_out_of_range_item_id_in_path_is_422(client):
    token, board, _item = _owner_board_item(client)
    resp = client.patch(
        f"/boards/{board['id']}/items/{TOO_BIG}",
        json={"x": 1},
        headers=auth_headers(token),
    )
    assert resp.status_code == 422


@pytest.mark.parametrize(
    "op",
    [
        {"kind": "create", "item": {"type": "note", "x": 1, "y": 1, "w": 1, "h": 1, "z": TOO_BIG}},
        {"kind": "update", "item_id": TOO_BIG, "base_version": 1, "patch": {"x": 1}},
        {"kind": "update", "item_id": 1, "base_version": TOO_BIG, "patch": {"x": 1}},
        {"kind": "update", "item_id": 1, "base_version": 1, "patch": {"x": None}},
        {"kind": "delete", "item_id": TOO_BIG, "base_version": 1},
    ],
)
def test_ws_bad_op_gets_error_and_socket_survives(client, op):
    token, board, _item = _owner_board_item(client)
    with client.websocket_connect(ws_url(client, board["id"], token)) as sock:
        assert sock.receive_json()["type"] == "welcome"
        sock.send_json({"type": "op", "op_id": "bad", "op": op})
        assert sock.receive_json()["type"] == "error"
        # The socket is still alive and serving.
        sock.send_json({"type": "ping"})
        assert sock.receive_json() == {"type": "pong"}


@pytest.mark.parametrize("color", ["#aabbcc\n", "#AABBCC\n"])
def test_color_with_trailing_newline_is_rejected(client, color):
    # HEX_COLOR used "$", which also matches just before a final "\n".
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    assert create_item(client, token, board["id"], color=color).status_code == 422
    item = create_item(client, token, board["id"]).json()
    resp = client.patch(
        f"/boards/{board['id']}/items/{item['id']}",
        json={"color": color},
        headers=auth_headers(token),
    )
    assert resp.status_code == 422
