"""Unit tests for the sliding-window limiter and the metrics primitives,
exercised without the HTTP stack (sweep, expiry, label validation)."""

from __future__ import annotations

import pytest

from app import metrics, ratelimit


def test_window_expiry_allows_again(monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: now[0])
    limiter = ratelimit.SlidingWindowLimiter(2, 10.0)
    assert limiter.hit("k") == 0.0
    assert limiter.hit("k") == 0.0
    wait = limiter.hit("k")
    assert 9.9 < wait <= 10.0
    now[0] += 10.5
    assert limiter.hit("k") == 0.0


def test_keys_are_independent():
    limiter = ratelimit.SlidingWindowLimiter(1, 60.0)
    assert limiter.hit("a") == 0.0
    assert limiter.hit("a") > 0
    assert limiter.hit("b") == 0.0


def test_sweep_drops_only_expired_keys(monkeypatch):
    now = [0.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(ratelimit, "_MAX_KEYS", 3)
    limiter = ratelimit.SlidingWindowLimiter(5, 10.0)
    for key in ("old1", "old2"):
        limiter.hit(key)
    now[0] = 20.0
    limiter.hit("fresh1")
    limiter.hit("fresh2")
    # 4 keys > _MAX_KEYS: the next hit sweeps the two expired ones
    limiter.hit("fresh3")
    assert set(limiter._events) == {"fresh1", "fresh2", "fresh3"}


def test_reset_clears_state():
    limiter = ratelimit.SlidingWindowLimiter(1, 60.0)
    limiter.hit("a")
    assert limiter.hit("a") > 0
    limiter.reset()
    assert limiter.hit("a") == 0.0


def test_counter_rejects_negative_and_wrong_labels():
    counter = metrics.Counter("unit_test_total", "unit", ["route"])
    try:
        with pytest.raises(ValueError, match="only go up"):
            counter.inc(-1, route="/x")
        with pytest.raises(ValueError, match="expected labels"):
            counter.inc(method="GET")
        counter.inc(2, route="/x")
        assert counter.value(route="/x") == 2.0
        assert counter.value(route="/never") == 0.0
        counter.reset()
        assert counter.value(route="/x") == 0.0
    finally:
        metrics.REGISTRY.remove(counter)


def test_histogram_renders_cumulative_buckets():
    hist = metrics.Histogram("unit_seconds", "unit", ["route"], buckets=(0.1, 1.0))
    try:
        hist.observe(0.05, route="/a")
        hist.observe(0.5, route="/a")
        hist.observe(5.0, route="/a")
        assert hist.count(route="/a") == 3
        assert hist.count(route="/none") == 0
        lines = hist.render()
        joined = "\n".join(lines)
        assert 'unit_seconds_bucket{route="/a",le="0.1"} 1' in joined
        assert 'unit_seconds_bucket{route="/a",le="1"} 2' in joined
        assert 'unit_seconds_count{route="/a"} 3' in joined
        hist.reset()
        assert hist.count(route="/a") == 0
    finally:
        metrics.REGISTRY.remove(hist)


def test_gauge_reads_callback_at_scrape_time():
    box = [1]
    gauge = metrics.Gauge("unit_gauge", "unit", lambda: box[0])
    try:
        assert "unit_gauge 1" in gauge.render()
        box[0] = 7
        assert "unit_gauge 7" in gauge.render()
        gauge.reset()  # no stored state: must not raise
    finally:
        metrics.REGISTRY.remove(gauge)
