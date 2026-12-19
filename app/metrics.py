"""Prometheus metrics, stdlib only (``GET /metrics``).

Instrumentation answers the questions someone running a live board
server actually asks:

1. Is the API healthy? RED per route: request rate, errors (by status
   class), and a latency histogram (never an average).
2. Are edits landing? Every WS op is counted by kind and outcome
   (applied / stale / error / not_member / rate_limited), with the
   time it took to commit.
3. Are clients keeping up? Live sockets and rooms right now, rejected
   handshakes, malformed messages, and slow clients the server dropped.

Labels come only from small fixed sets (route *template*, method,
status class, op kind/outcome), never ids, usernames or raw paths, so
the number of series stays bounded however many boards exist.

The exposition is Prometheus text format 0.0.4, which every scraper
(Prometheus, Grafana Agent, VictoriaMetrics, OpenTelemetry Collector)
reads. Set ``COLLAB_METRICS_TOKEN`` to require
``Authorization: Bearer <token>`` on the endpoint.
"""

from __future__ import annotations

import math
import threading
import time
from collections.abc import Callable, Iterable

_LOCK = threading.Lock()

LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(names: tuple[str, ...], values: tuple[str, ...], extra: str = "") -> str:
    parts = [f'{n}="{_escape(v)}"' for n, v in zip(names, values, strict=True)]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def _num(value: float) -> str:
    if math.isinf(value):
        return "+Inf" if value > 0 else "-Inf"
    return repr(float(value)) if not float(value).is_integer() else str(int(value))


class _Metric:
    kind = ""

    def __init__(self, name: str, help_text: str, labelnames: Iterable[str] = ()) -> None:
        self.name = name
        self.help = help_text
        self.labelnames = tuple(labelnames)
        REGISTRY.append(self)

    def _key(self, labels: dict[str, str]) -> tuple[str, ...]:
        if set(labels) != set(self.labelnames):
            raise ValueError(
                f"{self.name}: expected labels {self.labelnames}, got {sorted(labels)}"
            )
        return tuple(str(labels[n]) for n in self.labelnames)

    def header(self) -> list[str]:
        return [f"# HELP {self.name} {self.help}", f"# TYPE {self.name} {self.kind}"]


class Counter(_Metric):
    kind = "counter"

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self._values: dict[tuple[str, ...], float] = {}

    def inc(self, amount: float = 1.0, **labels: str) -> None:
        if amount < 0:
            raise ValueError("counters only go up")
        key = self._key(labels)
        with _LOCK:
            self._values[key] = self._values.get(key, 0.0) + amount

    def value(self, **labels: str) -> float:
        with _LOCK:
            return self._values.get(self._key(labels), 0.0)

    def render(self) -> list[str]:
        with _LOCK:
            items = sorted(self._values.items())
        return [
            *self.header(),
            *(f"{self.name}{_labels(self.labelnames, k)} {_num(v)}" for k, v in items),
        ]

    def reset(self) -> None:
        with _LOCK:
            self._values.clear()


class Gauge(_Metric):
    """A gauge read at scrape time from a callback (no stored state to
    drift out of sync with the thing it measures)."""

    kind = "gauge"

    def __init__(self, name: str, help_text: str, read: Callable[[], float]) -> None:
        super().__init__(name, help_text)
        self._read = read

    def value(self) -> float:
        return float(self._read())

    def render(self) -> list[str]:
        return [*self.header(), f"{self.name} {_num(self.value())}"]

    def reset(self) -> None:
        pass


class Histogram(_Metric):
    kind = "histogram"

    def __init__(self, *args, buckets: tuple[float, ...] = LATENCY_BUCKETS, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.buckets = (*sorted(buckets), math.inf)
        # key -> (per-bucket counts, sum, count)
        self._values: dict[tuple[str, ...], tuple[list[int], float, int]] = {}

    def observe(self, value: float, **labels: str) -> None:
        key = self._key(labels)
        with _LOCK:
            counts, total, n = self._values.get(key, ([0] * len(self.buckets), 0.0, 0))
            for i, bound in enumerate(self.buckets):
                if value <= bound:
                    counts[i] += 1
                    break
            self._values[key] = (counts, total + value, n + 1)

    def count(self, **labels: str) -> int:
        with _LOCK:
            entry = self._values.get(self._key(labels))
        return entry[2] if entry else 0

    def render(self) -> list[str]:
        with _LOCK:
            items = sorted((k, (list(c), s, n)) for k, (c, s, n) in self._values.items())
        lines = self.header()
        for key, (counts, total, n) in items:
            running = 0
            for bound, c in zip(self.buckets, counts, strict=True):
                running += c  # Prometheus buckets are cumulative
                le = f'le="{_num(bound)}"'
                lines.append(
                    f"{self.name}_bucket{_labels(self.labelnames, key, le)} {running}"
                )
            lines.append(f"{self.name}_sum{_labels(self.labelnames, key)} {_num(total)}")
            lines.append(f"{self.name}_count{_labels(self.labelnames, key)} {n}")
        return lines

    def reset(self) -> None:
        with _LOCK:
            self._values.clear()


REGISTRY: list[_Metric] = []
_STARTED = time.time()

# --- HTTP (RED) ---------------------------------------------------------------

http_requests = Counter(
    "collab_http_requests_total",
    "HTTP requests by route template, method and status class.",
    ("method", "route", "status_class"),
)
http_duration = Histogram(
    "collab_http_request_duration_seconds",
    "HTTP request latency by route template and method.",
    ("method", "route"),
)

# --- WebSocket sync -------------------------------------------------------------

ws_handshakes = Counter(
    "collab_ws_handshakes_total",
    "WebSocket handshakes by outcome (accepted, bad_origin, bad_ticket, not_member).",
    ("outcome",),
)
ws_ops = Counter(
    "collab_ws_ops_total",
    "WebSocket ops by kind and outcome"
    " (applied, stale, error, not_member, rate_limited).",
    ("kind", "outcome"),
)
ws_op_apply = Histogram(
    "collab_ws_op_apply_seconds",
    "Time to validate and commit one WebSocket op to SQLite.",
    ("kind",),
)
ws_malformed = Counter(
    "collab_ws_malformed_messages_total",
    "WebSocket frames rejected as malformed (socket kept open).",
)
ws_slow_drops = Counter(
    "collab_ws_slow_client_drops_total",
    "Sockets dropped for falling behind (outbox full, send timeout or error).",
)


def _rooms_snapshot() -> tuple[int, int]:
    from . import rooms  # local import: rooms imports this module

    return rooms.rooms.socket_count(), rooms.rooms.active_room_count()


Gauge(
    "collab_ws_connections",
    "WebSocket connections open right now.",
    lambda: _rooms_snapshot()[0],
)
Gauge(
    "collab_board_rooms_active",
    "Boards with at least one live socket right now.",
    lambda: _rooms_snapshot()[1],
)
Gauge(
    "collab_process_start_time_seconds",
    "Unix time the server process started.",
    lambda: _STARTED,
)


def status_class(code: int) -> str:
    return f"{code // 100}xx"


def render() -> str:
    lines: list[str] = []
    for metric in REGISTRY:
        lines.extend(metric.render())
    return "\n".join(lines) + "\n"


def reset() -> None:
    """Zero every stored series (tests only)."""
    for metric in REGISTRY:
        metric.reset()


class HTTPMetricsMiddleware:
    """Pure-ASGI middleware: counts and times every HTTP request.

    The ``route`` label is the matched route's template
    (``/boards/{board_id}/items``), read after routing, so ids never
    become labels; anything unmatched (404s, scanners) shares one
    ``<unmatched>`` series. WebSocket scopes pass straight through.
    """

    def __init__(self, app) -> None:
        self.app = app

    async def __call__(self, scope, receive, send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        start = time.perf_counter()
        status_holder = {"code": 500}

        async def _send(message) -> None:
            if message["type"] == "http.response.start":
                status_holder["code"] = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, _send)
        finally:
            route = scope.get("route")
            template = getattr(route, "path", None) or "<unmatched>"
            method = scope.get("method", "GET")
            http_requests.inc(
                method=method, route=template,
                status_class=status_class(status_holder["code"]),
            )
            http_duration.observe(
                time.perf_counter() - start, method=method, route=template
            )
