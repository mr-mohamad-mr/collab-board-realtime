"""Signing-secret guard: the public dev secret can never sign a usable token
outside dev mode, and the app refuses to start without a real secret."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import subprocess
import sys
import time
from pathlib import Path

from app import security
from tests.conftest import register

ROOT = Path(__file__).resolve().parent.parent
STRONG_SECRET = "s" * 48


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _forge(secret: str, user_id: int, username: str) -> str:
    header = _b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    payload = _b64(
        json.dumps(
            {"sub": user_id, "username": username, "exp": int(time.time()) + 3600}
        ).encode()
    )
    sig = _b64(
        hmac.new(secret.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest()
    )
    return f"{header}.{payload}.{sig}"


def _import_app(env_overrides: dict[str, str | None]) -> subprocess.CompletedProcess:
    env = {k: v for k, v in os.environ.items() if not k.startswith("COLLAB_")}
    for key, value in env_overrides.items():
        if value is not None:
            env[key] = value
    return subprocess.run(
        [sys.executable, "-c", "import app.main"],
        cwd=ROOT, env=env, capture_output=True, text=True, timeout=60, check=False,
    )


def test_token_forged_with_default_secret_is_rejected(client, monkeypatch):
    """With a real secret configured, a token hand-signed with the
    published default secret must not authenticate anyone."""
    monkeypatch.setattr(security, "SECRET_KEY", STRONG_SECRET)
    victim = register(client, "victim")
    forged = _forge(security.DEV_DEFAULT_SECRET, victim["user"]["id"], "victim")
    resp = client.get("/auth/me", headers={"Authorization": f"Bearer {forged}"})
    assert resp.status_code == 401
    # a token from the real secret still works
    real = security.create_token(victim["user"]["id"], "victim")
    resp = client.get("/auth/me", headers={"Authorization": f"Bearer {real}"})
    assert resp.status_code == 200


def test_app_refuses_to_start_with_default_secret():
    result = _import_app({"COLLAB_SECRET": security.DEV_DEFAULT_SECRET})
    assert result.returncode != 0
    assert "InsecureConfigError" in result.stderr


def test_app_refuses_to_start_without_secret():
    result = _import_app({})
    assert result.returncode != 0
    assert "InsecureConfigError" in result.stderr


def test_app_refuses_short_secret():
    result = _import_app({"COLLAB_SECRET": "too-short"})
    assert result.returncode != 0
    assert "at least 32 characters" in result.stderr


def test_app_starts_with_strong_secret_or_explicit_dev_flag():
    assert _import_app({"COLLAB_SECRET": STRONG_SECRET}).returncode == 0
    assert _import_app({"COLLAB_ENV": "dev"}).returncode == 0
