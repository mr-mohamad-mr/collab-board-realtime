"""Regression tests for the smoke-script harness (scripts/_smokeutil.py).

The old smoke scripts trusted any 200 from ``/health`` on a fixed port.
With a stale server already on that port, their own uvicorn failed to
bind and exited, the stale server answered, and the first real request
failed (the "register OK, next request non-201" flake).
"""

from __future__ import annotations

import socket
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _smokeutil import SmokeServerError, listen_socket, wait_healthy


class _Healthy(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b'{"status":"ok"}')

    def log_message(self, *args):  # keep pytest output quiet
        pass


@pytest.fixture
def foreign_server():
    """A *different* server already answering /health on a port."""
    srv = HTTPServer(("127.0.0.1", 0), _Healthy)
    thread = threading.Thread(target=srv.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_foreign_health_is_rejected_when_our_server_died(foreign_server):
    # Our "server" exits at once, like uvicorn after a failed bind.
    proc = subprocess.Popen([sys.executable, "-c", "import sys; sys.exit(1)"])
    proc.wait(timeout=10)
    with pytest.raises(SmokeServerError, match="exited with code 1"):
        wait_healthy(proc, foreign_server, timeout=5)


def test_listen_socket_holds_a_free_port(monkeypatch):
    monkeypatch.delenv("SMOKE_PORT", raising=False)
    with listen_socket() as sock:
        port = sock.getsockname()[1]
        # While the run holds it, nobody else can listen on that port.
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as other, pytest.raises(OSError):
            other.bind(("127.0.0.1", port))


def test_taken_smoke_port_is_refused(monkeypatch, foreign_server):
    # The exact flake: a stale server already listening on the port.
    monkeypatch.setenv("SMOKE_PORT", foreign_server.rsplit(":", 1)[1])
    with pytest.raises(SmokeServerError, match="already in use"):
        listen_socket()


def test_smoke_server_answers_on_the_held_socket(monkeypatch, tmp_path):
    """End to end: start_server serves on the inherited socket."""
    import os
    import secrets

    from _smokeutil import start_server

    monkeypatch.delenv("SMOKE_PORT", raising=False)
    sock = listen_socket()
    port = sock.getsockname()[1]
    env = dict(os.environ, COLLAB_ENV="dev", COLLAB_DB_PATH=str(tmp_path / "s.db"),
               COLLAB_SECRET=secrets.token_urlsafe(48))
    proc = start_server(sock, env)
    try:
        wait_healthy(proc, f"http://127.0.0.1:{port}", timeout=30)
    finally:
        proc.terminate()
        proc.wait(timeout=10)


def test_keep_alive_requests_are_not_held_back_by_nagle(monkeypatch, tmp_path):
    """uvicorn treats an inherited --fd as AF_UNIX and never sets
    TCP_NODELAY on accepted connections; with Nagle + delayed ACK every
    request after the first on a keep-alive connection took ~40 ms.
    listen_socket sets TCP_NODELAY on the listener (Linux passes it on
    to accepted sockets)."""
    import os
    import secrets
    import statistics
    import time

    import httpx
    from _smokeutil import start_server

    monkeypatch.delenv("SMOKE_PORT", raising=False)
    sock = listen_socket()
    assert sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY)
    port = sock.getsockname()[1]
    env = dict(os.environ, COLLAB_ENV="dev", COLLAB_DB_PATH=str(tmp_path / "s.db"),
               COLLAB_SECRET=secrets.token_urlsafe(48))
    proc = start_server(sock, env)
    try:
        base = f"http://127.0.0.1:{port}"
        wait_healthy(proc, base, timeout=30)
        with httpx.Client(base_url=base, trust_env=False) as http:
            http.get("/health")
            samples = []
            for _ in range(15):
                t0 = time.perf_counter()
                http.get("/health").raise_for_status()
                samples.append(time.perf_counter() - t0)
        # Nagle-bound requests sit at >= 40 ms; healthy ones are a few ms.
        assert statistics.median(samples) < 0.030, samples
    finally:
        proc.terminate()
        proc.wait(timeout=10)
