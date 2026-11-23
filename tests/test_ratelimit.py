"""Rate limits on the unauthenticated auth endpoints."""

from __future__ import annotations

from app import ratelimit
from tests.conftest import register


def test_login_rate_limited_per_username(client):
    register(client, "alice")
    for _ in range(ratelimit.LOGIN_MAX_PER_USERNAME):
        resp = client.post(
            "/auth/login", json={"username": "alice", "password": "wrong-password"}
        )
        assert resp.status_code == 401
    resp = client.post(
        "/auth/login", json={"username": "alice", "password": "wrong-password"}
    )
    assert resp.status_code == 429
    assert int(resp.headers["Retry-After"]) >= 1
    # even the right password is refused while the limit holds
    resp = client.post(
        "/auth/login", json={"username": "alice", "password": "password123"}
    )
    assert resp.status_code == 429


def test_login_rate_limited_per_ip(client):
    for i in range(ratelimit.LOGIN_MAX_PER_IP):
        resp = client.post(
            "/auth/login", json={"username": f"ghost{i}", "password": "password123"}
        )
        assert resp.status_code == 401
    resp = client.post(
        "/auth/login", json={"username": "someone-new", "password": "password123"}
    )
    assert resp.status_code == 429


def test_register_rate_limited_per_ip(client):
    for i in range(ratelimit.REGISTER_MAX_PER_IP):
        register(client, f"user{i}")
    resp = client.post(
        "/auth/register", json={"username": "one-more", "password": "password123"}
    )
    assert resp.status_code == 429
    assert "Retry-After" in resp.headers


def test_limiter_window_slides(monkeypatch):
    limiter = ratelimit.SlidingWindowLimiter(max_events=2, window_seconds=10)
    now = [1000.0]
    monkeypatch.setattr(ratelimit.time, "monotonic", lambda: now[0])
    assert limiter.hit("k") == 0
    assert limiter.hit("k") == 0
    assert limiter.hit("k") > 0
    assert limiter.hit("other") == 0  # keys are independent
    now[0] += 10.5
    assert limiter.hit("k") == 0
