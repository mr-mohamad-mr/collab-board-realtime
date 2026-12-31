"""In-process unit tests for ``security.resolve_secret``.

``test_secret.py`` exercises the guard through a subprocess import, which
is accurate but invisible to coverage and slow. These call the function
directly and pin every branch of the decision table.
"""

from __future__ import annotations

import pytest

from app import security


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    monkeypatch.delenv("COLLAB_SECRET", raising=False)
    monkeypatch.delenv("COLLAB_ENV", raising=False)


def test_dev_mode_without_secret_uses_public_default(monkeypatch):
    monkeypatch.setenv("COLLAB_ENV", "dev")
    assert security.resolve_secret() == security.DEV_DEFAULT_SECRET


def test_dev_mode_is_case_and_whitespace_insensitive(monkeypatch):
    monkeypatch.setenv("COLLAB_ENV", "  DEV ")
    assert security.is_dev_mode() is True


def test_dev_mode_prefers_explicit_secret(monkeypatch):
    monkeypatch.setenv("COLLAB_ENV", "dev")
    monkeypatch.setenv("COLLAB_SECRET", "short")
    assert security.resolve_secret() == "short"


def test_missing_secret_outside_dev_is_refused():
    with pytest.raises(security.InsecureConfigError, match="missing"):
        security.resolve_secret()


def test_public_default_outside_dev_is_refused(monkeypatch):
    monkeypatch.setenv("COLLAB_SECRET", security.DEV_DEFAULT_SECRET)
    with pytest.raises(security.InsecureConfigError, match="public dev default"):
        security.resolve_secret()


def test_short_secret_outside_dev_is_refused(monkeypatch):
    monkeypatch.setenv("COLLAB_SECRET", "x" * (security.MIN_SECRET_LENGTH - 1))
    with pytest.raises(security.InsecureConfigError, match="at least"):
        security.resolve_secret()


def test_minimum_length_secret_is_accepted(monkeypatch):
    secret = "x" * security.MIN_SECRET_LENGTH
    monkeypatch.setenv("COLLAB_SECRET", secret)
    assert security.resolve_secret() == secret


@pytest.mark.parametrize("value", ["prod", "production", "development", ""])
def test_only_exact_dev_enables_dev_mode(monkeypatch, value):
    monkeypatch.setenv("COLLAB_ENV", value)
    assert security.is_dev_mode() is False
