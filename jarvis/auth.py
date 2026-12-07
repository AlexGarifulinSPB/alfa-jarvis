"""Fail-Closed авторизация владельца без VPN и защита magic-ссылок от Telegram preview (`jarvis/auth.py`).

Свойства:
- Ключ короче 24 символов приводит к `is_configured == False` (ни один запрос не проходит).
- `issue_magic_token` выдаёт криптостойкий одноразовый токен на `ttl_sec` (по умолчанию 90 с).
- `GET` HTML-оболочки НЕ вызывает `exchange_magic_token` (поэтому бот предпросмотра ссылок iOS/Telegram его не сжигает).
- Первый `exchange_magic_token` привязывает токен к хэшу `User-Agent` на 15-секундное окно идемпотентности
  (чтобы двойной рендер iOS Safari не уронил сессию), а любой чужой `User-Agent` получает `token_already_bound`.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass

COOKIE_NAME = "alfa_jarvis_session"
SESSION_TTL_SEC = 30 * 86400
IDEMPOTENT_EXCHANGE_WINDOW_SEC = 15.0
MIN_SECRET_LEN = 24


class AuthError(Exception):
    """Безопасная ошибка авторизации (никогда не содержит секретов)."""


@dataclass(slots=True)
class SessionCookie:
    name: str
    value: str
    max_age: int
    card_id: str = ""


@dataclass(slots=True)
class _MagicEntry:
    card_id: str
    expires_at: float
    bound_ua_hash: str = ""
    first_exchanged_at: float = 0.0


class AuthManager:
    def __init__(self, secret_key: str, clock: Callable[[], float] = time.time) -> None:
        clean = (secret_key or "").strip()
        self._secret_bytes = clean.encode("utf-8") if len(clean) >= MIN_SECRET_LEN else b""
        self._secret_str = clean if len(clean) >= MIN_SECRET_LEN else ""
        self._clock = clock
        self._magic_store: dict[str, _MagicEntry] = {}

    @property
    def is_configured(self) -> bool:
        return bool(self._secret_bytes)

    def _require_configured(self) -> None:
        if not self._secret_bytes:
            raise AuthError("auth_misconfigured")

    def _sign_cookie(self, card_id: str = "") -> SessionCookie:
        self._require_configured()
        now = int(self._clock())
        payload = {"sub": "owner", "iat": now, "exp": now + SESSION_TTL_SEC, "cid": card_id[:64]}
        raw_b64 = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii").rstrip("=")
        sig = hmac.new(self._secret_bytes, raw_b64.encode("ascii"), hashlib.sha256).hexdigest()
        return SessionCookie(name=COOKIE_NAME, value=f"{raw_b64}.{sig}", max_age=SESSION_TTL_SEC, card_id=card_id)

    def login_with_owner_secret(self, candidate_secret: str) -> SessionCookie:
        self._require_configured()
        cand = (candidate_secret or "").strip()
        if not cand or not hmac.compare_digest(cand.encode("utf-8"), self._secret_bytes):
            raise AuthError("invalid_secret")
        return self._sign_cookie()

    def _gc_magic(self, now: float) -> None:
        expired = [k for k, v in self._magic_store.items() if v.expires_at < now]
        for k in expired:
            self._magic_store.pop(k, None)

    def issue_magic_token(self, card_id: str = "", ttl_sec: int = 90) -> str:
        self._require_configured()
        now = self._clock()
        self._gc_magic(now)
        tok = secrets.token_urlsafe(24)
        self._magic_store[tok] = _MagicEntry(card_id=card_id, expires_at=now + max(10, ttl_sec))
        return tok

    def exchange_magic_token(self, token: str, user_agent: str) -> SessionCookie:
        self._require_configured()
        now = self._clock()
        self._gc_magic(now)
        tok = (token or "").strip()
        entry = self._magic_store.get(tok)
        if entry is None:
            raise AuthError("token_expired")
        if now > entry.expires_at:
            self._magic_store.pop(tok, None)
            raise AuthError("token_expired")

        ua_hash = hashlib.sha256((user_agent or "unknown").encode("utf-8", errors="ignore")).hexdigest()[:24]
        if not entry.bound_ua_hash:
            entry.bound_ua_hash = ua_hash
            entry.first_exchanged_at = now
            return self._sign_cookie(card_id=entry.card_id)

        if hmac.compare_digest(entry.bound_ua_hash, ua_hash) and (now - entry.first_exchanged_at) <= IDEMPOTENT_EXCHANGE_WINDOW_SEC:
            return self._sign_cookie(card_id=entry.card_id)

        raise AuthError("token_already_bound")

    def verify_request_auth(self, cookie_val: str | None, bearer_val: str | None) -> bool:
        if not self._secret_bytes:
            return False
        if bearer_val:
            cand = bearer_val.removeprefix("Bearer ").strip()
            if cand and hmac.compare_digest(cand.encode("utf-8"), self._secret_bytes):
                return True
        if not cookie_val or "." not in cookie_val:
            return False
        raw_b64, _, sig = cookie_val.strip().partition(".")
        if not raw_b64 or not sig:
            return False
        expected_sig = hmac.new(self._secret_bytes, raw_b64.encode("ascii", errors="ignore"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig, expected_sig):
            return False
        try:
            padded = raw_b64 + "=" * (-len(raw_b64) % 4)
            data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
            exp = int(data.get("exp") or 0)
            return data.get("sub") == "owner" and exp > int(self._clock())
        except Exception:
            return False
