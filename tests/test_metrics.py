"""GET /metrics: Prometheus exposition, RED per route template, WS op
outcomes, live socket gauges and optional token protection."""

from __future__ import annotations

import re

import pytest
from fastapi.websockets import WebSocketDisconnect

from app import metrics
from tests.conftest import auth_headers, create_item, make_board, register, ws_url

# One sample line of the Prometheus text format 0.0.4.
SAMPLE = re.compile(
    r'^[a-zA-Z_:][a-zA-Z0-9_:]*(\{[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\]|\\.)*"'
    r'(,[a-zA-Z_][a-zA-Z0-9_]*="(?:[^"\\]|\\.)*")*\})? -?[0-9.e+Inf-]+$'
)


def _scrape(client) -> dict[str, float]:
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain; version=0.0.4")
    samples = {}
    for line in resp.text.splitlines():
        if line.startswith("# HELP ") or line.startswith("# TYPE "):
            continue
        assert SAMPLE.match(line), f"bad exposition line: {line!r}"
        name, value = line.rsplit(" ", 1)
        samples[name] = float(value)
    return samples


def _get(samples, name, **labels) -> float:
    if not labels:
        return samples.get(name, 0.0)
    inner = ",".join(f'{k}="{v}"' for k, v in labels.items())
    return samples.get(f"{name}{{{inner}}}", 0.0)


def test_exposition_is_valid_and_has_every_family(client):
    text = client.get("/metrics").text
    for family in (
        "collab_http_requests_total", "collab_http_request_duration_seconds",
        "collab_ws_handshakes_total", "collab_ws_ops_total", "collab_ws_op_apply_seconds",
        "collab_ws_malformed_messages_total", "collab_ws_slow_client_drops_total",
        "collab_ws_connections", "collab_board_rooms_active",
        "collab_process_start_time_seconds",
    ):
        assert f"# TYPE {family} " in text
    _scrape(client)  # every sample line parses


def test_http_red_uses_route_templates_not_ids(client):
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    before = _scrape(client)
    for _ in range(3):
        resp = client.get(f"/boards/{board['id']}/items", headers=auth_headers(token))
        assert resp.status_code == 200
    client.get("/boards/999999/items", headers=auth_headers(token))  # 404, not a member
    client.get("/no/such/path")
    after = _scrape(client)

    route = "/boards/{board_id}/items"
    labels = {"method": "GET", "route": route}
    assert _get(after, "collab_http_requests_total", **labels, status_class="2xx") - _get(
        before, "collab_http_requests_total", **labels, status_class="2xx"
    ) == 3
    assert _get(after, "collab_http_requests_total", **labels, status_class="4xx") - _get(
        before, "collab_http_requests_total", **labels, status_class="4xx"
    ) == 1
    assert _get(
        after, "collab_http_requests_total",
        method="GET", route="<unmatched>", status_class="4xx",
    ) >= 1
    # Histogram: cumulative buckets end at +Inf == _count.
    count = _get(after, "collab_http_request_duration_seconds_count", **labels)
    inf = _get(after, "collab_http_request_duration_seconds_bucket", **labels, le="+Inf")
    assert count == inf >= 4
    # No raw ids or paths leak into labels.
    assert not any(str(board["id"]) + "/" in name or "999999" in name for name in after)


def test_ws_ops_outcomes_and_live_gauges(client):
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    item = create_item(client, token, board["id"]).json()
    before = _scrape(client)
    with client.websocket_connect(ws_url(client, board["id"], token)) as sock:
        assert sock.receive_json()["type"] == "welcome"
        during = _scrape(client)
        assert _get(during, "collab_ws_connections") == 1
        assert _get(during, "collab_board_rooms_active") == 1

        op = {"kind": "update", "item_id": item["id"], "base_version": item["version"],
              "patch": {"x": 5}}
        sock.send_json({"type": "op", "op_id": "a", "op": op})
        while sock.receive_json()["type"] != "op":
            pass
        sock.send_json({"type": "op", "op_id": "b", "op": op})  # same base: stale
        while sock.receive_json()["type"] != "stale":
            pass
        sock.send_json({"type": "op", "op_id": "c", "op": {
            "kind": "delete", "item_id": 424242, "base_version": 1}})
        while sock.receive_json()["type"] != "error":
            pass
        sock.send_text("{not json")
        assert sock.receive_json()["detail"] == "malformed message"
    after = _scrape(client)

    def delta(name, **labels):
        return _get(after, name, **labels) - _get(before, name, **labels)

    assert delta("collab_ws_handshakes_total", outcome="accepted") == 1
    assert delta("collab_ws_ops_total", kind="update", outcome="applied") == 1
    assert delta("collab_ws_ops_total", kind="update", outcome="stale") == 1
    assert delta("collab_ws_ops_total", kind="delete", outcome="error") == 1
    assert delta("collab_ws_malformed_messages_total") == 1
    assert delta("collab_ws_op_apply_seconds_count", kind="update") == 1
    assert _get(after, "collab_ws_connections") == 0
    assert _get(after, "collab_board_rooms_active") == 0


def test_rejected_handshake_is_counted(client):
    token = register(client, "alice")["access_token"]
    board = make_board(client, token)
    before = metrics.ws_handshakes.value(outcome="bad_ticket")
    with (
        pytest.raises(WebSocketDisconnect),  # closed before accept
        client.websocket_connect(f"/ws/boards/{board['id']}?ticket=nope"),
    ):
        pass
    assert metrics.ws_handshakes.value(outcome="bad_ticket") == before + 1


def test_metrics_token_required_when_configured(client, monkeypatch):
    monkeypatch.setenv("COLLAB_METRICS_TOKEN", "s3cret-scrape-token")
    assert client.get("/metrics").status_code == 401
    assert client.get("/metrics", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/metrics", headers={"Authorization": "Bearer s3cret-scrape-token"})
    assert ok.status_code == 200


def test_histogram_buckets_are_cumulative():
    hist = metrics.Histogram("collab_test_hist_seconds", "test only", ("k",), buckets=(0.1, 1.0))
    try:
        for value in (0.05, 0.5, 0.5, 5.0):
            hist.observe(value, k="a")
        lines = dict(line.rsplit(" ", 1) for line in hist.render() if not line.startswith("#"))
        assert lines['collab_test_hist_seconds_bucket{k="a",le="0.1"}'] == "1"
        assert lines['collab_test_hist_seconds_bucket{k="a",le="1"}'] == "3"
        assert lines['collab_test_hist_seconds_bucket{k="a",le="+Inf"}'] == "4"
        assert lines['collab_test_hist_seconds_count{k="a"}'] == "4"
        assert float(lines['collab_test_hist_seconds_sum{k="a"}']) == pytest.approx(6.05)
    finally:
        metrics.REGISTRY.remove(hist)


def test_label_values_are_escaped():
    counter = metrics.Counter("collab_test_total", "test only", ("v",))
    try:
        counter.inc(v='a"b\\c\nd')
        sample = next(line for line in counter.render() if not line.startswith("#"))
        assert sample == 'collab_test_total{v="a\\"b\\\\c\\nd"} 1'
        assert SAMPLE.match(sample)
    finally:
        metrics.REGISTRY.remove(counter)
