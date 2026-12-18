"""Slow clients: one lagging socket must never stall the room.

These drive ``RoomManager`` directly with fake sockets so the slow
socket can be made as slow as needed (a TestClient socket never is).
"""

from __future__ import annotations

import asyncio
import json
import time

from app import metrics, rooms

ALICE = {"id": 1, "username": "alice", "display_name": "Alice"}
BOB = {"id": 2, "username": "bob", "display_name": "Bob"}
CAROL = {"id": 3, "username": "carol", "display_name": "Carol"}


class FastSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed_with: int | None = None

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self, code: int = 1000, reason: str = "") -> None:
        self.closed_with = code

    def ops(self) -> list[int]:
        return [m["n"] for m in self.sent if m.get("type") == "op"]


class SlowSocket(FastSocket):
    """Accepts a write and then never finishes it (a stalled client)."""

    async def send_text(self, text: str) -> None:
        await asyncio.sleep(3600)


class BrokenSocket(FastSocket):
    async def send_text(self, text: str) -> None:
        raise RuntimeError("connection reset")


async def _settle(predicate, wait: float = 3.0) -> None:
    deadline = time.monotonic() + wait
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("condition not reached in time")
        await asyncio.sleep(0.01)


def test_broadcast_does_not_wait_for_a_slow_socket(monkeypatch):
    monkeypatch.setattr(rooms, "SEND_TIMEOUT_SECONDS", 0.3)

    async def scenario():
        mgr = rooms.RoomManager()
        fast, slow = FastSocket(), SlowSocket()
        await mgr.join(1, fast, ALICE, "editor", welcome={"type": "welcome"})
        await mgr.join(1, slow, BOB, "editor", welcome={"type": "welcome"})

        started = time.monotonic()
        for n in range(20):
            await mgr.broadcast(1, {"type": "op", "n": n})
        # enqueue only: 20 broadcasts return at once despite the stalled socket
        assert time.monotonic() - started < 0.1

        await _settle(lambda: fast.ops() == list(range(20)))
        # the fast client got everything long before the slow send timed out
        assert slow in mgr._rooms[1].sockets
        # after the send timeout the slow socket is dropped and closed
        await _settle(lambda: slow not in mgr._rooms[1].sockets)
        await _settle(lambda: slow.closed_with == rooms.CLOSE_TRY_AGAIN_LATER)
        # and the room keeps working for everyone else
        await mgr.broadcast(1, {"type": "op", "n": 99})
        await _settle(lambda: fast.ops()[-1] == 99)

    asyncio.run(scenario())


def test_overflowing_queue_drops_the_lagging_socket(monkeypatch):
    monkeypatch.setattr(rooms, "SEND_TIMEOUT_SECONDS", 60.0)
    monkeypatch.setattr(rooms, "OUTBOX_MAX_MESSAGES", 5)

    async def scenario():
        mgr = rooms.RoomManager()
        fast, slow = FastSocket(), SlowSocket()
        drops_before = metrics.ws_slow_drops.value()
        await mgr.join(1, fast, ALICE, "editor")
        await mgr.join(1, slow, BOB, "editor")
        for n in range(50):
            await mgr.broadcast(1, {"type": "op", "n": n})
            await asyncio.sleep(0)  # let the fast sender drain
        # the slow socket overflowed its 5-message queue: dropped at once,
        # no 60 s wait
        assert slow not in mgr._rooms[1].sockets
        assert metrics.ws_slow_drops.value() == drops_before + 1  # visible on /metrics
        await _settle(lambda: slow.closed_with == rooms.CLOSE_TRY_AGAIN_LATER)
        await _settle(lambda: fast.ops() == list(range(50)))

    asyncio.run(scenario())


def test_failing_socket_is_dropped_without_breaking_delivery():
    async def scenario():
        mgr = rooms.RoomManager()
        fast, broken, other = FastSocket(), BrokenSocket(), FastSocket()
        await mgr.join(1, fast, ALICE, "editor")
        await mgr.join(1, broken, BOB, "editor")
        await mgr.join(1, other, CAROL, "editor")
        await mgr.broadcast(1, {"type": "op", "n": 1})
        await _settle(lambda: fast.ops() == [1] and other.ops() == [1])
        await _settle(lambda: broken not in mgr._rooms[1].sockets)

    asyncio.run(scenario())


def test_per_socket_order_is_preserved():
    async def scenario():
        mgr = rooms.RoomManager()
        ws = FastSocket()
        await mgr.join(1, ws, ALICE, "editor", welcome={"type": "welcome"})
        for n in range(10):
            mgr.send(ws, {"type": "op", "n": n})
            await mgr.broadcast(1, {"type": "op", "n": 100 + n})
        await mgr.close_socket(ws, 1000, "bye", message={"type": "bye"})
        assert ws.sent[0]["type"] == "welcome"
        expected = [x for n in range(10) for x in (n, 100 + n)]
        assert ws.ops() == expected
        assert ws.sent[-1] == {"type": "bye"}
        assert ws.closed_with == 1000

    asyncio.run(scenario())
