"""Unit tests for the stage-2 op layer in app/sync.py: message validation,
``apply_op`` conflict handling and the per-socket ``RateLimiter``.

These run against a throwaway SQLite file without the HTTP/WebSocket layer,
so each rule is pinned down in isolation.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from app import database, sync

ITEM = {"type": "note", "x": 10, "y": 20, "w": 100, "h": 50, "text": "hi"}


@pytest.fixture()
def conn(tmp_path):
    c = database.connect(tmp_path / "sync.db")
    for uid, name in ((1, "owner"), (2, "viewer"), (3, "stranger")):
        c.execute(
            "INSERT INTO users (id, username, display_name, password_hash) VALUES (?, ?, ?, 'x')",
            (uid, name, name),
        )
    c.execute("INSERT INTO boards (id, owner_id, title) VALUES (1, 1, 'b')")
    c.execute("INSERT INTO board_members (board_id, user_id, role) VALUES (1, 1, 'owner')")
    c.execute("INSERT INTO board_members (board_id, user_id, role) VALUES (1, 2, 'viewer')")
    c.commit()
    yield c
    c.close()


def _msg(op: dict, op_id: str = "op-1") -> sync.ClientMessage:
    return sync.ClientMessage.model_validate({"type": "op", "op_id": op_id, "op": op})


def _create(conn, user_id=1):
    return sync.apply_op(conn, 1, user_id, _msg({"kind": "create", "item": ITEM}))


@pytest.mark.parametrize(
    "payload",
    [
        {"type": "op", "op_id": "a"},  # op missing
        {"type": "op", "op": {"kind": "create", "item": ITEM}},  # op_id missing
        {"type": "op", "op_id": "a", "op": {"kind": "create"}},  # item missing
        {"type": "op", "op_id": "a", "op": {"kind": "update", "item_id": 1, "base_version": 1}},
        {"type": "op", "op_id": "a", "op": {"kind": "delete", "item_id": 1}},  # no base_version
        {"type": "op", "op_id": "a", "op": {"kind": "delete", "base_version": 1}},  # no item_id
        {"type": "cursor", "x": 1},
        {"type": "cursor", "x": -1, "y": 5},
        {"type": "cursor", "x": 5, "y": 10_001},
        {"type": "op", "op_id": "x" * 65, "op": {"kind": "create", "item": ITEM}},
    ],
)
def test_client_message_rejects_malformed(payload):
    with pytest.raises(ValidationError):
        sync.ClientMessage.model_validate(payload)


def test_client_message_accepts_valid_forms():
    assert sync.ClientMessage.model_validate({"type": "ping"}).type == "ping"
    cur = sync.ClientMessage.model_validate({"type": "cursor", "x": 0, "y": 10_000})
    assert (cur.x, cur.y) == (0, 10_000)


def test_create_bumps_revision_and_records_activity(conn):
    result = _create(conn)
    assert result["revision"] == 1
    assert result["op"]["item"]["version"] == 1
    assert result["activity"]["kind"] == "item_created"
    assert conn.execute("SELECT revision FROM boards WHERE id = 1").fetchone()[0] == 1


def test_update_with_current_version_increments_version(conn):
    item = _create(conn)["op"]["item"]
    result = sync.apply_op(
        conn,
        1,
        1,
        _msg(
            {
                "kind": "update",
                "item_id": item["id"],
                "base_version": item["version"],
                "patch": {"text": "edited"},
            }
        ),
    )
    assert result["op"]["item"]["text"] == "edited"
    assert result["op"]["item"]["version"] == item["version"] + 1
    assert result["revision"] == 2


def test_update_with_stale_version_raises_with_current_item(conn):
    item = _create(conn)["op"]["item"]
    update = {"kind": "update", "item_id": item["id"], "base_version": 1}
    sync.apply_op(conn, 1, 1, _msg({**update, "patch": {"text": "first"}}))
    with pytest.raises(sync.StaleOpError) as exc:
        sync.apply_op(conn, 1, 1, _msg({**update, "patch": {"text": "second"}}))
    assert exc.value.item["text"] == "first"
    assert exc.value.item["version"] == 2
    assert exc.value.current_revision == 2


def test_update_empty_patch_is_rejected(conn):
    item = _create(conn)["op"]["item"]
    with pytest.raises(sync.OpError, match="empty patch"):
        sync.apply_op(
            conn,
            1,
            1,
            _msg({"kind": "update", "item_id": item["id"], "base_version": 1, "patch": {}}),
        )


def test_update_missing_item_is_an_error_not_a_conflict(conn):
    with pytest.raises(sync.OpError, match="item not found") as exc:
        sync.apply_op(
            conn,
            1,
            1,
            _msg({"kind": "update", "item_id": 999, "base_version": 1, "patch": {"text": "x"}}),
        )
    assert not isinstance(exc.value, sync.StaleOpError)


def test_delete_stale_then_current(conn):
    item = _create(conn)["op"]["item"]
    sync.apply_op(
        conn,
        1,
        1,
        _msg({"kind": "update", "item_id": item["id"], "base_version": 1, "patch": {"text": "v2"}}),
    )
    with pytest.raises(sync.StaleOpError):
        sync.apply_op(
            conn, 1, 1, _msg({"kind": "delete", "item_id": item["id"], "base_version": 1})
        )
    result = sync.apply_op(
        conn, 1, 1, _msg({"kind": "delete", "item_id": item["id"], "base_version": 2})
    )
    assert result["op"] == {"kind": "delete", "item_id": item["id"]}
    assert result["activity"]["kind"] == "item_deleted"
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0


def test_viewer_and_non_member_cannot_edit(conn):
    with pytest.raises(sync.OpError, match="viewers cannot edit"):
        _create(conn, user_id=2)
    with pytest.raises(sync.NotMemberError):
        _create(conn, user_id=3)
    assert conn.execute("SELECT COUNT(*) FROM items").fetchone()[0] == 0
    assert conn.execute("SELECT revision FROM boards WHERE id = 1").fetchone()[0] == 0


def test_role_removal_takes_effect_on_next_op(conn):
    _create(conn)
    conn.execute("DELETE FROM board_members WHERE board_id = 1 AND user_id = 1")
    conn.commit()
    with pytest.raises(sync.NotMemberError):
        _create(conn)


def test_rate_limiter_sliding_window(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(sync.time, "monotonic", lambda: now[0])
    limiter = sync.RateLimiter(max_events=2, window_seconds=1.0)
    assert limiter.allow() and limiter.allow()
    assert not limiter.allow()
    now[0] += 0.99
    assert not limiter.allow()
    now[0] += 0.02  # first two events have now left the window
    assert limiter.allow()
