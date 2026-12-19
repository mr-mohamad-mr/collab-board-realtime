"""In-memory board rooms: live sockets, presence and outbound queues.

One room per board: the set of connected sockets and the presence
list (one entry per connected user, with a connection count so a
second tab from the same user does not double-announce them).

Slow clients: every socket has its own bounded outbound queue drained
by its own sender task, and each send has a timeout. A broadcast only
enqueues — it never awaits a socket — so one slow or backpressured
client can never delay ops and cursors for the rest of the room. A
socket whose queue overflows, or whose send times out or fails, is
dropped from the room and closed (code 1013, "try again later"); its
client reconnects and resyncs from the snapshot. All messages to a
socket (welcome, replies, broadcasts, close) go through its queue, so
per-socket ordering is preserved.

Single-process by design (one uvicorn worker). A multi-worker deploy
would move this state to Redis pub/sub — see the README scaling note.

Threading rule: ALL room state mutates only on the app's event loop,
so no lock is needed. The WebSocket handler (async) calls the
``async`` methods directly. REST handlers are sync ``def`` running in
a threadpool, so they never touch room state directly — they use the
``*_sync`` wrappers, which schedule the work on the loop with
``loop.call_soon_threadsafe``. The loop is installed by the app
lifespan (``app/main.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from dataclasses import dataclass, field

from fastapi import WebSocket

from . import metrics

# Close codes (4000-4999 are application-defined per RFC 6455).
CLOSE_UNAUTHORIZED = 4401
CLOSE_NOT_FOUND = 4404
CLOSE_FORBIDDEN_ORIGIN = 4403  # browser handshake from a foreign Origin
CLOSE_TRY_AGAIN_LATER = 1013  # RFC 6455: dropped for lagging behind

# Slow-client guards.
OUTBOX_MAX_MESSAGES = 256
SEND_TIMEOUT_SECONDS = 5.0
CLOSE_TIMEOUT_SECONDS = 2.0


@dataclass
class _Close:
    code: int
    reason: str = ""


class Outbox:
    """A socket's bounded outbound queue and the task that drains it."""

    def __init__(self, ws: WebSocket, on_dead) -> None:
        self.ws = ws
        self._on_dead = on_dead
        self.queue: asyncio.Queue = asyncio.Queue(maxsize=OUTBOX_MAX_MESSAGES)
        self.task = asyncio.ensure_future(self._run())

    def put(self, item: str | _Close) -> bool:
        """Enqueue without waiting; False when the socket is lagging."""
        try:
            self.queue.put_nowait(item)
        except asyncio.QueueFull:
            return False
        return True

    async def _run(self) -> None:
        while True:
            item = await self.queue.get()
            if isinstance(item, _Close):
                await _close_quietly(self.ws, item.code, item.reason)
                return
            try:
                await asyncio.wait_for(
                    self.ws.send_text(item), timeout=SEND_TIMEOUT_SECONDS
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - timeout or dead socket: drop it
                self._on_dead(self.ws)
                return

    def cancel(self) -> None:
        if not self.task.done():
            self.task.cancel()


async def _close_quietly(ws: WebSocket, code: int, reason: str = "") -> None:
    with contextlib.suppress(Exception):
        await asyncio.wait_for(
            ws.close(code=code, reason=reason), timeout=CLOSE_TIMEOUT_SECONDS
        )


@dataclass
class PresenceEntry:
    user_id: int
    username: str
    display_name: str
    role: str
    connections: int = 0

    def public(self) -> dict:
        return {
            "user_id": self.user_id,
            "username": self.username,
            "display_name": self.display_name,
            "role": self.role,
        }


@dataclass
class BoardRoom:
    sockets: set[WebSocket] = field(default_factory=set)
    # socket -> user_id, so role changes / kicks can find a user's sockets
    socket_user: dict[WebSocket, int] = field(default_factory=dict)
    presence: dict[int, PresenceEntry] = field(default_factory=dict)


class RoomManager:
    def __init__(self) -> None:
        self._rooms: dict[int, BoardRoom] = {}
        self._outboxes: dict[WebSocket, Outbox] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        # strong refs to fire-and-forget close tasks (asyncio keeps weak ones)
        self._background: set[asyncio.Future] = set()

    def set_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        """Installed by the app lifespan; the loop room work runs on."""
        self._loop = loop

    def reset(self) -> None:
        """Drop all rooms (tests only — each test gets a fresh DB)."""
        for outbox in self._outboxes.values():
            with contextlib.suppress(RuntimeError):
                outbox.cancel()
        self._outboxes.clear()
        self._rooms.clear()

    # -- state helpers (loop thread only) ---------------------------------

    def _room(self, board_id: int) -> BoardRoom:
        return self._rooms.setdefault(board_id, BoardRoom())

    def presence_list(self, board_id: int) -> list[dict]:
        room = self._rooms.get(board_id)
        if room is None:
            return []
        return [entry.public() for entry in room.presence.values()]

    def socket_count(self) -> int:
        """Live sockets across all rooms (read by the metrics gauge)."""
        return len(self._outboxes)

    def active_room_count(self) -> int:
        """Rooms with at least one live socket (read by the metrics gauge)."""
        return sum(1 for room in list(self._rooms.values()) if room.sockets)

    def _detach(self, ws: WebSocket) -> None:
        """Remove a socket from every room's delivery set (presence is
        left to ``leave``, which the socket's handler always runs)."""
        for room in self._rooms.values():
            room.sockets.discard(ws)
            room.socket_user.pop(ws, None)

    def _drop_lagging(self, ws: WebSocket) -> None:
        """A socket fell behind (queue full, send timeout or error):
        stop delivering to it and close it so its client resyncs."""
        metrics.ws_slow_drops.inc()
        self._detach(ws)
        outbox = self._outboxes.pop(ws, None)
        if outbox is not None:
            outbox.cancel()
        task = asyncio.ensure_future(
            _close_quietly(ws, CLOSE_TRY_AGAIN_LATER, "client too slow")
        )
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _enqueue(self, ws: WebSocket, payload: str) -> None:
        outbox = self._outboxes.get(ws)
        if outbox is None:
            return
        if not outbox.put(payload):
            self._drop_lagging(ws)

    # -- per-socket sends (loop thread only) ------------------------------

    def send(self, ws: WebSocket, message: dict) -> None:
        """Queue one message for one socket (never blocks)."""
        self._enqueue(ws, json.dumps(message))

    async def close_socket(
        self, ws: WebSocket, code: int, reason: str = "", message: dict | None = None
    ) -> None:
        """Flush what is queued (plus an optional last ``message``), then
        close. Waits for the flush, bounded by the send/close timeouts."""
        self._detach(ws)
        outbox = self._outboxes.pop(ws, None)
        if outbox is None:
            if message is not None:
                with contextlib.suppress(Exception):
                    await ws.send_text(json.dumps(message))
            await _close_quietly(ws, code, reason)
            return
        if message is not None:
            outbox.put(json.dumps(message))
        if not outbox.put(_Close(code, reason)):
            outbox.cancel()
            await _close_quietly(ws, code, reason)
            return
        with contextlib.suppress(Exception):
            await asyncio.wait_for(
                asyncio.shield(outbox.task),
                timeout=SEND_TIMEOUT_SECONDS + CLOSE_TIMEOUT_SECONDS,
            )
        outbox.cancel()

    # -- join / leave (called from the async WebSocket handler) -----------

    async def join(
        self, board_id: int, ws: WebSocket, user: dict, role: str,
        welcome: dict | None = None,
    ) -> list[dict]:
        """Register a socket; returns the current presence list.

        ``welcome`` (if given) is queued first, with the presence list
        added, so it is always the first message the socket receives.
        Broadcasts a ``presence`` join event to the other members only
        when this is the user's first connection to the board (a second
        tab does not re-announce them).
        """
        room = self._room(board_id)
        self._outboxes[ws] = Outbox(ws, self._drop_lagging)
        room.sockets.add(ws)
        room.socket_user[ws] = user["id"]
        entry = room.presence.get(user["id"])
        newly_present = entry is None
        if newly_present:
            entry = PresenceEntry(
                user_id=user["id"],
                username=user["username"],
                display_name=user["display_name"],
                role=role,
            )
            room.presence[user["id"]] = entry
        entry.connections += 1
        presence = self.presence_list(board_id)
        if welcome is not None:
            self.send(ws, {**welcome, "presence": presence})
        if newly_present:
            await self.broadcast(
                board_id,
                {
                    "type": "presence",
                    "event": "join",
                    "user": entry.public(),
                    "presence": presence,
                },
                exclude=ws,
            )
        return presence

    async def leave(self, board_id: int, ws: WebSocket, user: dict) -> None:
        outbox = self._outboxes.pop(ws, None)
        if outbox is not None:
            outbox.cancel()
        room = self._rooms.get(board_id)
        if room is None:
            return
        room.sockets.discard(ws)
        room.socket_user.pop(ws, None)
        entry = room.presence.get(user["id"])
        if entry is not None:
            entry.connections -= 1
            if entry.connections <= 0:
                del room.presence[user["id"]]
                await self.broadcast(
                    board_id,
                    {
                        "type": "presence",
                        "event": "leave",
                        "user": entry.public(),
                        "presence": self.presence_list(board_id),
                    },
                )
        if not room.sockets and not room.presence:
            self._rooms.pop(board_id, None)

    # -- broadcast (loop thread only) --------------------------------------

    async def broadcast(
        self, board_id: int, message: dict, exclude: WebSocket | None = None
    ) -> None:
        """Queue a JSON message for every socket in the room.

        Never awaits a socket: each socket's own sender task delivers
        it, so a slow client cannot stall the room. A socket that is
        lagging (queue full) is dropped here; one whose send times out
        or fails is dropped by its sender task.
        """
        room = self._rooms.get(board_id)
        if room is None:
            return
        payload = json.dumps(message)
        for ws in list(room.sockets):
            if ws is not exclude:
                self._enqueue(ws, payload)

    async def send_to_user(self, board_id: int, user_id: int, message: dict) -> None:
        """Queue a JSON message for all of one user's sockets in a room."""
        room = self._rooms.get(board_id)
        if room is None:
            return
        payload = json.dumps(message)
        for ws in list(room.sockets):
            if room.socket_user.get(ws) == user_id:
                self._enqueue(ws, payload)

    async def close_user_sockets(
        self, board_id: int, user_id: int, message: dict, code: int
    ) -> None:
        """Tell one user's sockets why they are going, then close them.

        The sockets leave the room's delivery set BEFORE anything is
        queued, so a broadcast scheduled after this one — e.g. the
        activity entry for the removal — can never reach a socket that
        is about to close. The goodbye message and the close go through
        each socket's own queue, after whatever it already had queued.
        """
        room = self._rooms.get(board_id)
        if room is None:
            return
        targets = [
            ws for ws in list(room.sockets)
            if room.socket_user.get(ws) == user_id
        ]
        for ws in targets:
            room.sockets.discard(ws)
            room.socket_user.pop(ws, None)
        payload = json.dumps(message)
        for ws in targets:
            self._enqueue_then_close(ws, payload, code)

    async def close_board(self, board_id: int, message: dict) -> None:
        """Tell every socket in the room the board is gone, close them,
        and drop the room (dropped first, for the same reason as
        ``close_user_sockets``)."""
        room = self._rooms.pop(board_id, None)
        if room is None:
            return
        payload = json.dumps(message)
        for ws in list(room.sockets):
            self._enqueue_then_close(ws, payload, 1000, "board deleted")

    def _enqueue_then_close(
        self, ws: WebSocket, payload: str, code: int, reason: str = ""
    ) -> None:
        outbox = self._outboxes.get(ws)
        if outbox is None or not (outbox.put(payload) and outbox.put(_Close(code, reason))):
            self._drop_lagging(ws)

    # -- sync wrappers (called from sync REST handlers) --------------------

    def _schedule(self, coro) -> None:
        """Schedule a coroutine on the app loop from any thread.

        No-op when no loop is installed yet (e.g. before lifespan runs)
        — REST writes still commit; live clients simply resync on
        their next op via the stale-op path.
        """
        if self._loop is None:
            return
        self._loop.call_soon_threadsafe(
            lambda: asyncio.ensure_future(coro)
        )

    def broadcast_sync(self, board_id: int, message: dict) -> None:
        self._schedule(self.broadcast(board_id, message))

    def notify_role_change_sync(
        self, board_id: int, user_id: int, new_role: str
    ) -> None:
        self._schedule(
            self.send_to_user(
                board_id,
                user_id,
                {"type": "role_changed", "board_id": board_id, "role": new_role},
            )
        )

    def kick_sync(self, board_id: int, user_id: int) -> None:
        self._schedule(
            self.close_user_sockets(
                board_id,
                user_id,
                {"type": "member_removed", "board_id": board_id},
                CLOSE_NOT_FOUND,
            )
        )

    def notify_board_deleted_sync(self, board_id: int) -> None:
        self._schedule(
            self.close_board(
                board_id, {"type": "board_deleted", "board_id": board_id}
            )
        )


rooms = RoomManager()
