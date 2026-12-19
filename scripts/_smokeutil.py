"""Shared helpers for the live smoke scripts.

Root cause of the old "first request after register is not 201" flake:
each script used a fixed port (8142/8143/8144) and only waited for
``GET /health`` to answer 200. When another server already held that
port (a leftover from an earlier run, or another run in parallel), the
script's own uvicorn failed to bind and exited silently, ``/health``
answered from the *foreign* server, and the next requests hit a server
with a different secret and database (500 / 401 / 409 instead of 201).
Reproduced by starting a second server on 8142 before ``ws_smoke.py``.

The fix: the script binds and listens on the socket itself (a free
ephemeral port, or ``SMOKE_PORT``) and hands it to uvicorn with
``--fd``. From the moment the port is chosen until the run ends nothing
else can listen on it, so ``/health`` can only be answered by the server
this run started. ``wait_healthy`` also fails fast if that server exits.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
ROOT = Path(__file__).resolve().parent.parent


class SmokeServerError(RuntimeError):
    """The smoke test's own server did not come up."""


def listen_socket() -> socket.socket:
    """Bind and listen on 127.0.0.1: a free port, or ``SMOKE_PORT``.

    A pinned port that is already taken raises ``SmokeServerError``
    instead of letting the run talk to whatever holds it.
    """
    pinned = os.environ.get("SMOKE_PORT")
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.bind(("127.0.0.1", int(pinned) if pinned else 0))
    except OSError as exc:
        sock.close()
        raise SmokeServerError(
            f"SMOKE_PORT={pinned} is already in use by another process"
        ) from exc
    # uvicorn wraps an inherited --fd as AF_UNIX, so asyncio never sets
    # TCP_NODELAY on the connections it accepts; Nagle + delayed ACK then
    # added ~40 ms to every keep-alive request. Linux copies TCP_NODELAY
    # from the listening socket to accepted ones, so set it here.
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    sock.listen(128)
    return sock


def start_server(sock: socket.socket, env: dict, stderr=subprocess.DEVNULL) -> subprocess.Popen:
    """Run the app with uvicorn serving on ``sock`` (inherited fd)."""
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--fd", str(sock.fileno())],
        cwd=ROOT, env=env, pass_fds=(sock.fileno(),),
        stdout=subprocess.DEVNULL, stderr=stderr,
    )
    sock.close()  # the child holds its own copy of the listening socket
    return proc


def wait_healthy(proc: subprocess.Popen, base: str, timeout: float = 20.0) -> None:
    """Poll ``{base}/health`` until our server answers 200.

    Raises ``SmokeServerError`` as soon as ``proc`` exits, or when
    ``timeout`` passes.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        code = proc.poll()
        if code is not None:
            raise SmokeServerError(f"smoke server exited with code {code} before it was healthy")
        try:
            with _NO_PROXY_OPENER.open(f"{base}/health", timeout=2) as resp:
                if resp.status == 200:
                    return
        except OSError:
            pass
        time.sleep(0.1)
    raise SmokeServerError(f"smoke server did not become healthy within {timeout}s")
