"""In-memory sliding-window rate limits for the auth endpoints (stdlib only).

``/auth/login`` and ``/auth/register`` are the only unauthenticated
write endpoints, so they are the brute-force and sign-up-spam surface.
Limits are per client IP (and, for login, also per username, so one
account cannot be hammered from many addresses). Over the limit the
endpoint answers ``429`` with a ``Retry-After`` header.

Single-process by design, like the rooms: a multi-worker deploy would
move these counters to Redis. Behind a reverse proxy, run uvicorn with
``--proxy-headers`` so ``request.client.host`` is the real client.
"""

from __future__ import annotations

import ipaddress
import math
import threading
import time
from collections import deque

LOGIN_MAX_PER_IP = 20
LOGIN_MAX_PER_USERNAME = 10
REGISTER_MAX_PER_IP = 10
WINDOW_SECONDS = 60.0
_MAX_KEYS = 10_000


class SlidingWindowLimiter:
    """Thread-safe keyed sliding-window counter.

    REST handlers are sync ``def`` functions running in a threadpool,
    so every access goes through one lock.
    """

    def __init__(self, max_events: int, window_seconds: float) -> None:
        self.max_events = max_events
        self.window = window_seconds
        self._events: dict[str, deque[float]] = {}
        self._lock = threading.Lock()

    def hit(self, key: str) -> float:
        """Record one attempt; return 0 if allowed, else seconds to wait."""
        now = time.monotonic()
        with self._lock:
            if len(self._events) > _MAX_KEYS:
                self._sweep(now)
            events = self._events.setdefault(key, deque())
            while events and events[0] <= now - self.window:
                events.popleft()
            if len(events) >= self.max_events:
                return max(events[0] + self.window - now, 0.001)
            events.append(now)
            return 0.0

    def _sweep(self, now: float) -> None:
        for key in [
            k for k, ev in self._events.items() if not ev or ev[-1] <= now - self.window
        ]:
            del self._events[key]

    def reset(self) -> None:
        with self._lock:
            self._events.clear()


login_by_ip = SlidingWindowLimiter(LOGIN_MAX_PER_IP, WINDOW_SECONDS)
login_by_username = SlidingWindowLimiter(LOGIN_MAX_PER_USERNAME, WINDOW_SECONDS)
register_by_ip = SlidingWindowLimiter(REGISTER_MAX_PER_IP, WINDOW_SECONDS)


def client_key(host: str | None) -> str:
    """Normalise a client address into a rate-limit key.

    IPv6 hosts are keyed by their /64: every ISP hands a subscriber at least
    a /64, so keying by the full address lets one client rotate through
    2**64 addresses and never hit the per-IP limit. IPv4-mapped IPv6
    addresses collapse to their IPv4 form so both spellings share a bucket.
    """
    if not host:
        return "unknown"
    try:
        ip = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        return host
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.ipv4_mapped is not None:
            return str(ip.ipv4_mapped)
        return str(ipaddress.ip_network(f"{ip}/64", strict=False))
    return str(ip)


def retry_after_header(wait: float) -> dict[str, str]:
    return {"Retry-After": str(max(1, math.ceil(wait)))}


def reset_all() -> None:
    """Clear every counter (tests only)."""
    for limiter in (login_by_ip, login_by_username, register_by_ip):
        limiter.reset()
