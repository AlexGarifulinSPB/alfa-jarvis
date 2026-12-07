"""TDD-тесты без-VPN авторизации владельца и защиты magic-ссылок от Telegram preview (`jarvis/auth.py`)."""
from __future__ import annotations

import pytest

from jarvis.auth import AuthError, AuthManager


def test_magic_token_survives_preview_and_allows_ios_double_exchange():
    am = AuthManager("s" * 32)
    tok = am.issue_magic_token(card_id="card-1", ttl_sec=90)
    # GET оболочки не вызывает exchange_magic_token — первый вызов идёт из JS iPhone Safari:
    c1 = am.exchange_magic_token(tok, user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)")
    # Повторный рендер iOS Safari в окне 15 сек проходит идемпотентно:
    c2 = am.exchange_magic_token(tok, user_agent="Mozilla/5.0 (iPhone; CPU iPhone OS 18_0)")
    assert am.verify_request_auth(c1.value, None) is True
    assert am.verify_request_auth(c2.value, None) is True
    # Попытка перехвата другим клиентом отклоняется:
    with pytest.raises(AuthError, match="token_already_bound"):
        am.exchange_magic_token(tok, user_agent="curl/8.5.0")


def test_expired_magic_token_rejected():
    now = [1000.0]
    am = AuthManager("s" * 32, clock=lambda: now[0])
    tok = am.issue_magic_token(card_id="card-exp", ttl_sec=90)
    now[0] = 1095.0
    with pytest.raises(AuthError, match="token_expired"):
        am.exchange_magic_token(tok, user_agent="Mozilla/5.0")


def test_empty_or_short_secret_fails_closed():
    am_empty = AuthManager("")
    assert am_empty.is_configured is False
    assert am_empty.verify_request_auth("anything", "anything") is False

    am_short = AuthManager("too-short-key")
    assert am_short.is_configured is False
    assert am_short.verify_request_auth("too-short-key", "too-short-key") is False


def test_direct_owner_key_login_issues_valid_cookie():
    secret = "alfa-owner-super-secret-key-2026-prod"
    am = AuthManager(secret)
    cookie = am.login_with_owner_secret(secret)
    assert am.verify_request_auth(cookie.value, None) is True
    assert am.verify_request_auth("tampered." + cookie.value, None) is False
    with pytest.raises(AuthError, match="invalid_secret"):
        am.login_with_owner_secret("wrong-secret")
