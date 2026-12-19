"""WebSocket endpoint: ``WS /ws/boards/{board_id}?ticket=<ticket>``.

The client first trades its JWT for a short-lived, single-use ticket
(``POST /boards/{id}/ws-ticket``), so the long-lived JWT never appears
in a URL (and so never in access or proxy logs).

Auth happens BEFORE the socket is accepted: the ticket is redeemed and
board membership is checked in a worker thread with a fresh SQLite
connection, and the socket is closed with an application close code
when auth fails — 4401 bad/missing/used/expired ticket, 4404 not a
member (the same code for a missing board, so existence is never
leaked, mirroring the REST 404 rule).

Before anything else the handshake's ``Origin`` is checked (cross-site
WebSocket hijacking defence, close code 4403): a browser always sends
``Origin`` on a WebSocket handshake and the browser does NOT apply CORS
to it, so the server has to. Allowed: the same host the request was
sent to (the app serves its own frontend), plus any origin listed in
``COLLAB_ALLOWED_ORIGINS`` (comma-separated, e.g. a separate frontend
host). A handshake with no ``Origin`` is not from a browser page and
is allowed; the ticket is what authenticates it. The check runs before
the ticket is redeemed, so a refused handshake does not burn a ticket.

The socket inherits the session's expiry (the JWT ``exp`` the ticket
was minted from). A watchdog closes it with ``session_expired`` +
4401 when the session ends, so an open socket cannot outlive its
token; every incoming frame re-checks the expiry too.

After accept the handler loops on incoming frames:

- ``ping`` -> ``pong``
- ``cursor`` -> relayed to the other room members (rate-limited,
  dropped silently when over the limit; never stored)
- ``op`` -> applied via ``sync.apply_op`` in a worker thread (fresh
  connection per op, mirroring the REST one-connection-per-request
  rule), then broadcast to the whole room including the sender.
  A stale edit of an item gets a ``stale`` reply carrying that
  item's current state; the client rebases and retries.

DB work never runs on the event loop thread: every op/authorize call
goes through ``anyio.to_thread.run_sync`` with a connection opened
inside the worker thread, so a connection is never shared across
threads.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from urllib.parse import urlsplit

import anyio
from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError

from . import database, metrics, rooms, security, sync

router = APIRouter()


def _allowed_origins() -> set[str]:
    raw = os.environ.get("COLLAB_ALLOWED_ORIGINS", "")
    return {o.strip().rstrip("/").lower() for o in raw.split(",") if o.strip()}


def origin_allowed(origin: str | None, host: str | None) -> bool:
    """Same-host or explicitly allowed Origin; a missing Origin passes."""
    if origin is None:
        return True
    origin = origin.strip().rstrip("/").lower()
    if origin in _allowed_origins():
        return True
    parts = urlsplit(origin)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        return False  # includes the opaque "null" origin
    return bool(host) and parts.netloc == host.strip().lower()


def _authorize(
    db_path, board_id: int, ticket: str | None
) -> tuple[dict, str, int, int]:
    """Redeem the ticket + check membership; returns (user, role, board
    revision, session expiry as a unix timestamp)."""
    if not ticket:
        raise security.AuthError("missing ticket")
    entry = security.tickets.redeem(ticket, board_id)
    conn = database.connect(db_path)
    try:
        user = conn.execute(
            "SELECT * FROM users WHERE id = ?", (entry["user_id"],)
        ).fetchone()
        if user is None:
            raise security.AuthError("unknown user")
        member = conn.execute(
            "SELECT * FROM board_members WHERE board_id = ? AND user_id = ?",
            (board_id, user["id"]),
        ).fetchone()
        if member is None:
            raise sync.NotMemberError("not a member of this board")
        board = conn.execute(
            "SELECT revision FROM boards WHERE id = ?", (board_id,)
        ).fetchone()
        if board is None:
            raise sync.NotMemberError("board not found")
        return dict(user), member["role"], board["revision"], entry["session_exp"]
    finally:
        conn.close()


def _apply_op(db_path, board_id: int, user_id: int, msg: sync.ClientMessage) -> dict:
    conn = database.connect(db_path)
    try:
        return sync.apply_op(conn, board_id, user_id, msg)
    finally:
        conn.close()


@router.websocket("/ws/boards/{board_id}")
async def board_socket(websocket: WebSocket, board_id: int) -> None:
    db_path = websocket.scope["app"].state.db_path
    if not origin_allowed(websocket.headers.get("origin"), websocket.headers.get("host")):
        metrics.ws_handshakes.inc(outcome="bad_origin")
        await websocket.close(code=rooms.CLOSE_FORBIDDEN_ORIGIN, reason="origin not allowed")
        return
    ticket = websocket.query_params.get("ticket")
    try:
        user, role, revision, session_exp = await anyio.to_thread.run_sync(
            _authorize, db_path, board_id, ticket
        )
    except security.AuthError:
        metrics.ws_handshakes.inc(outcome="bad_ticket")
        await websocket.close(code=rooms.CLOSE_UNAUTHORIZED, reason="invalid ticket")
        return
    except sync.NotMemberError:
        metrics.ws_handshakes.inc(outcome="not_member")
        await websocket.close(code=rooms.CLOSE_NOT_FOUND, reason="board not found")
        return

    await websocket.accept()
    metrics.ws_handshakes.inc(outcome="accepted")
    # From here on every message to this socket goes through its
    # bounded outbound queue (rooms.send / close_socket), so a slow
    # client never blocks this handler or the rest of the room.
    await rooms.rooms.join(
        board_id, websocket, user, role,
        welcome={
            "type": "welcome",
            "board_id": board_id,
            "revision": revision,
            "role": role,
        },
    )
    send = rooms.rooms.send

    op_limiter = sync.RateLimiter(sync.MAX_OPS_PER_WINDOW, sync.OP_WINDOW_SECONDS)
    cursor_limiter = sync.RateLimiter(sync.MAX_CURSORS_PER_SECOND, 1.0)
    watchdog = asyncio.ensure_future(_expire_session(websocket, session_exp))
    try:
        while True:
            try:
                text = await websocket.receive_text()
            except WebSocketDisconnect:
                break
            if time.time() >= session_exp:
                await _close_expired(websocket)
                break
            if len(text.encode("utf-8")) > sync.MAX_MESSAGE_BYTES:
                await rooms.rooms.close_socket(
                    websocket, 1008, "message too large",
                    message={"type": "error", "detail": "message too large"},
                )
                break
            try:
                msg = sync.ClientMessage.model_validate_json(text)
            except (ValidationError, ValueError):
                metrics.ws_malformed.inc()
                send(websocket, {"type": "error", "detail": "malformed message"})
                continue
            if msg.type == "ping":
                send(websocket, {"type": "pong"})
                continue
            if msg.type == "cursor":
                if cursor_limiter.allow():
                    await rooms.rooms.broadcast(
                        board_id,
                        {
                            "type": "cursor",
                            "user_id": user["id"],
                            "username": user["username"],
                            "x": msg.x,
                            "y": msg.y,
                        },
                        exclude=websocket,
                    )
                continue
            # --- op ------------------------------------------------------
            kind = msg.op.kind
            if not op_limiter.allow():
                metrics.ws_ops.inc(kind=kind, outcome="rate_limited")
                await rooms.rooms.close_socket(
                    websocket, 1008, "rate limit",
                    message={
                        "type": "error",
                        "op_id": msg.op_id,
                        "detail": "too many ops",
                    },
                )
                break
            started = time.perf_counter()
            try:
                result = await anyio.to_thread.run_sync(
                    _apply_op, db_path, board_id, user["id"], msg
                )
            except sync.StaleOpError as exc:
                metrics.ws_ops.inc(kind=kind, outcome="stale")
                send(
                    websocket,
                    {
                        "type": "stale",
                        "op_id": msg.op_id,
                        "item_id": exc.item["id"],
                        "current_version": exc.current_version,
                        "current_revision": exc.current_revision,
                        "item": exc.item,
                        "hint": "another edit to this item landed first;"
                        " rebase on 'item' and retry",
                    }
                )
                continue
            except sync.NotMemberError:
                metrics.ws_ops.inc(kind=kind, outcome="not_member")
                await rooms.rooms.close_socket(
                    websocket, rooms.CLOSE_NOT_FOUND, "no longer a member",
                    message={
                        "type": "error",
                        "op_id": msg.op_id,
                        "detail": "no longer a member of this board",
                    },
                )
                break
            except sync.OpError as exc:
                metrics.ws_ops.inc(kind=kind, outcome="error")
                send(
                    websocket,
                    {"type": "error", "op_id": msg.op_id, "detail": exc.detail},
                )
                continue
            metrics.ws_ops.inc(kind=kind, outcome="applied")
            metrics.ws_op_apply.observe(time.perf_counter() - started, kind=kind)
            await rooms.rooms.broadcast(
                board_id,
                {
                    "type": "op",
                    "op_id": msg.op_id,
                    "revision": result["revision"],
                    "by": {
                        "user_id": user["id"],
                        "username": user["username"],
                        "display_name": user["display_name"],
                    },
                    "op": result["op"],
                },
            )
            # Stage 4: the feed entry recorded with the op, live.
            if result.get("activity") is not None:
                await rooms.rooms.broadcast(
                    board_id,
                    {"type": "activity", "activity": result["activity"]},
                )
    finally:
        watchdog.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await watchdog
        await rooms.rooms.leave(board_id, websocket, user)


async def _close_expired(websocket: WebSocket) -> None:
    await rooms.rooms.close_socket(
        websocket, rooms.CLOSE_UNAUTHORIZED, "session expired",
        message={"type": "session_expired"},
    )


async def _expire_session(websocket: WebSocket, session_exp: int) -> None:
    """Close the socket when the session it was opened with expires."""
    await asyncio.sleep(max(0.0, session_exp - time.time()))
    await _close_expired(websocket)
