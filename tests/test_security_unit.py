"""Unit tests for app.security: password hashing, JWT expiry and tickets."""

from __future__ import annotations

import pytest

from app import security


def test_hash_password_is_salted_and_verifies():
    first = security.hash_password("correct horse")
    second = security.hash_password("correct horse")
    assert first != second  # random salt
    assert security.verify_password("correct horse", first)
    assert security.verify_password("correct horse", second)
    assert not security.verify_password("wrong", first)


@pytest.mark.parametrize("stored", ["", "nodollar"])
def test_verify_password_rejects_stored_hash_without_separator(stored):
    assert security.verify_password("x", stored) is False


def test_token_round_trip():
    payload = security.decode_token(security.create_token(7, "ada"))
    assert payload["sub"] == 7
    assert payload["username"] == "ada"


def test_expired_token_is_rejected(monkeypatch):
    token = security.create_token(1, "ada")
    real_time = security.time.time
    monkeypatch.setattr(security.time, "time", lambda: real_time() + security.TOKEN_TTL_SECONDS + 5)
    with pytest.raises(security.AuthError, match="expired"):
        security.decode_token(token)


@pytest.mark.parametrize("token", ["", "a.b", "a.b.c.d", "not-a-token"])
def test_malformed_token_is_rejected(token):
    with pytest.raises(security.AuthError):
        security.decode_token(token)


def test_ticket_is_single_use():
    store = security.TicketStore()
    exp = int(security.time.time()) + 3600
    ticket = store.issue(user_id=1, board_id=2, session_exp=exp)
    assert store.redeem(ticket, 2)["user_id"] == 1
    with pytest.raises(security.AuthError, match="already used"):
        store.redeem(ticket, 2)


def test_ticket_for_another_board_is_rejected():
    store = security.TicketStore()
    ticket = store.issue(1, 2, int(security.time.time()) + 3600)
    with pytest.raises(security.AuthError, match="another board"):
        store.redeem(ticket, 3)


def test_expired_ticket_and_expired_session(monkeypatch):
    store = security.TicketStore()
    now = security.time.time()
    expired_session = store.issue(1, 2, int(now) - 1)
    with pytest.raises(security.AuthError, match="expired session"):
        store.redeem(expired_session, 2)

    stale = store.issue(1, 2, int(now) + 3600)
    monkeypatch.setattr(security.time, "time", lambda: now + security.WS_TICKET_TTL_SECONDS + 1)
    with pytest.raises(security.AuthError, match="expired ticket"):
        store.redeem(stale, 2)


def test_issue_purges_expired_tickets(monkeypatch):
    store = security.TicketStore()
    now = security.time.time()
    old = store.issue(1, 2, int(now) + 3600)
    monkeypatch.setattr(security.time, "time", lambda: now + security.WS_TICKET_TTL_SECONDS + 1)
    store.issue(1, 2, int(now) + 3600)
    assert old not in store._tickets
    assert len(store._tickets) == 1


@pytest.mark.parametrize("stored", ["zz$abcd", "not-hex$00", "aa$é"])
def test_verify_password_rejects_corrupt_stored_hash(stored):
    assert security.verify_password("x", stored) is False


@pytest.mark.parametrize("token", ["a.b.é", "a.b.\u202e", "e30.e30.sig\u00ff"])
def test_non_ascii_signature_is_auth_error_not_type_error(token):
    with pytest.raises(security.AuthError):
        security.decode_token(token)


def test_non_object_payload_is_rejected():
    import base64
    import hashlib
    import hmac

    def b64(b: bytes) -> str:
        return base64.urlsafe_b64encode(b).rstrip(b"=").decode()

    head, body = b64(b'{"alg":"HS256"}'), b64(b"[1, 2]")
    sig = b64(
        hmac.new(security.SECRET_KEY.encode(), f"{head}.{body}".encode(), hashlib.sha256).digest()
    )
    with pytest.raises(security.AuthError, match="malformed"):
        security.decode_token(f"{head}.{body}.{sig}")
