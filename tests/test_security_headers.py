"""Security headers on every HTTP response (app/headers.py)."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from app.headers import CSP
from tests.conftest import auth_headers, register

STATIC = Path(__file__).resolve().parent.parent / "app" / "static"


def _assert_base_headers(headers):
    assert headers["x-content-type-options"] == "nosniff"
    assert headers["x-frame-options"] == "DENY"
    assert headers["referrer-policy"] == "no-referrer"
    assert headers["cross-origin-opener-policy"] == "same-origin"
    assert "camera=()" in headers["permissions-policy"]


@pytest.mark.parametrize("path", ["/", "/health", "/static/js/app.js", "/static/css/app.css"])
def test_app_pages_get_the_strict_csp(client, path):
    r = client.get(path)
    assert r.status_code == 200
    _assert_base_headers(r.headers)
    assert r.headers["content-security-policy"] == CSP
    assert "'unsafe-inline'" not in CSP and "'unsafe-eval'" not in CSP
    assert "frame-ancestors 'none'" in CSP


def test_error_responses_get_headers_too(client):
    for r in (client.get("/boards"), client.get("/nope")):  # 401, 404
        assert r.status_code in (401, 403, 404)
        _assert_base_headers(r.headers)
        assert "content-security-policy" in r.headers


def test_token_and_board_responses_are_not_cached(client):
    user = register(client, "alice")
    assert client.post(
        "/auth/login", json={"username": "alice", "password": "password123"}
    ).headers["cache-control"] == "no-store"
    r = client.get("/boards", headers=auth_headers(user["access_token"]))
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    # static assets stay cacheable
    assert "no-store" not in client.get("/static/js/app.js").headers.get("cache-control", "")


def test_docs_keep_working_without_the_strict_csp(client):
    r = client.get("/docs")
    assert r.status_code == 200
    _assert_base_headers(r.headers)
    assert "content-security-policy" not in r.headers


def test_frontend_has_nothing_the_csp_would_block():
    """The strict CSP is only safe while the shell stays inline-free."""
    html = (STATIC / "index.html").read_text()
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", html), "inline <script>"
    assert "<style" not in html, "inline <style>"
    assert not re.search(r"\sstyle=", html), "style= attribute"
    assert not re.search(r"\son[a-z]+=", html), "inline event handler"
    assert not re.search(r"(?:src|href)=\"(?:https?:)?//", html), "third-party asset"
    for js in (STATIC / "js").glob("*.js"):
        src = js.read_text()
        assert "eval(" not in src and "new Function" not in src, js.name
        assert not re.search(r'innerHTML\s*=(?!\s*""\s*;)', src), f"{js.name}: innerHTML with data"
