"""Latency benchmark against a real uvicorn server (no invented numbers).

Starts the app on its own socket (see ``_smokeutil``) with a throwaway
database, seeds one board with 50 items, then measures, sequentially
from one client:

- ``GET /boards/{id}/snapshot`` (read path: auth + membership + items),
- ``PATCH /boards/{id}/items/{item}`` (write path: transaction,
  revision bump, activity row, broadcast),
- a WebSocket ``op`` round trip (send an update, wait for its echo).

Prints count, mean, p50, p95 and p99 in milliseconds per scenario.
Numbers depend on the machine; compare runs on the same machine only.

Usage: ``python scripts/bench.py [--n 500]``
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import statistics
import tempfile
import time
from pathlib import Path

import httpx
from _smokeutil import listen_socket, start_server, wait_healthy
from websockets.asyncio.client import connect as ws_connect

OPS_PER_SOCKET = 25  # stays under the per-socket op limit (30 / 10 s)


def summary(name: str, samples: list[float]) -> str:
    ms = sorted(s * 1000 for s in samples)

    def pct(p: float) -> float:
        return ms[min(len(ms) - 1, round(p / 100 * (len(ms) - 1)))]

    return (f"{name:<22} n={len(ms):<5} mean={statistics.fmean(ms):6.2f}  "
            f"p50={pct(50):6.2f}  p95={pct(95):6.2f}  p99={pct(99):6.2f} ms")


async def ws_round_trips(base: str, token: str, bid: int, item: dict, n: int) -> list[float]:
    samples: list[float] = []
    version = item["version"]
    ws_base = base.replace("http://", "ws://")
    async with httpx.AsyncClient(base_url=base, trust_env=False) as http:
        done = 0
        while done < n:
            r = await http.post(f"/boards/{bid}/ws-ticket",
                                headers={"Authorization": f"Bearer {token}"})
            r.raise_for_status()
            async with ws_connect(f"{ws_base}/ws/boards/{bid}?ticket={r.json()['ticket']}",
                                  proxy=None) as ws:
                while json.loads(await ws.recv())["type"] != "welcome":
                    pass
                for _ in range(min(OPS_PER_SOCKET, n - done)):
                    op_id = f"b{done}"
                    t0 = time.perf_counter()
                    await ws.send(json.dumps({
                        "type": "op", "op_id": op_id,
                        "op": {"kind": "update", "item_id": item["id"],
                               "base_version": version, "patch": {"x": done % 500}},
                    }))
                    while True:
                        msg = json.loads(await ws.recv())
                        if msg.get("type") == "op" and msg.get("op_id") == op_id:
                            break
                    samples.append(time.perf_counter() - t0)
                    version = msg["op"]["item"]["version"]
                    done += 1
    return samples


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--n", type=int, default=500, help="requests per scenario")
    args = parser.parse_args()

    sock = listen_socket()
    base = f"http://127.0.0.1:{sock.getsockname()[1]}"
    tmp = Path(tempfile.mkdtemp(prefix="collab-bench-"))
    env = dict(os.environ, COLLAB_DB_PATH=str(tmp / "bench.db"),
               COLLAB_SECRET=secrets.token_urlsafe(48))
    proc = start_server(sock, env)
    try:
        wait_healthy(proc, base)
        with httpx.Client(base_url=base, trust_env=False) as http:
            r = http.post("/auth/register", json={"username": "bench", "password": "password123"})
            r.raise_for_status()
            token = r.json()["access_token"]
            auth = {"Authorization": f"Bearer {token}"}
            bid = http.post("/boards", json={"title": "Bench"}, headers=auth).json()["id"]
            items = [
                http.post(f"/boards/{bid}/items", headers=auth, json={
                    "type": "note", "x": i * 10, "y": i * 10, "w": 100, "h": 80,
                    "text": f"note {i}"}).json()
                for i in range(50)
            ]
            for _ in range(20):  # warm-up
                http.get(f"/boards/{bid}/snapshot", headers=auth).raise_for_status()

            reads: list[float] = []
            for _ in range(args.n):
                t0 = time.perf_counter()
                http.get(f"/boards/{bid}/snapshot", headers=auth).raise_for_status()
                reads.append(time.perf_counter() - t0)

            writes: list[float] = []
            target = items[0]["id"]
            for i in range(args.n):
                t0 = time.perf_counter()
                http.patch(f"/boards/{bid}/items/{target}", headers=auth,
                           json={"x": i % 500}).raise_for_status()
                writes.append(time.perf_counter() - t0)
            item = http.get(f"/boards/{bid}/items", headers=auth).json()[1]

        ws = asyncio.run(ws_round_trips(base, token, bid, item, args.n))
        print(summary("REST GET snapshot", reads))
        print(summary("REST PATCH item", writes))
        print(summary("WS op round trip", ws))
        return 0
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except Exception:
            proc.kill()


if __name__ == "__main__":
    raise SystemExit(main())
