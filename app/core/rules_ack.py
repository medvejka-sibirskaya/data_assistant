"""Подписанное серверное подтверждение текущей версии памятки на 24 часа."""
from __future__ import annotations

import hashlib
import hmac
import time

from fastapi import Request

from app.core.session_service import session_secret

RULES_COOKIE_NAME = "rules_ack"
RULES_ACK_TTL_SECONDS = 24 * 3600
RULES_ACK_VERSION = "inline-v2"


def _sign(ts: str, secret: str) -> str:
    payload = f"{RULES_ACK_VERSION}:{ts}".encode("utf-8")
    return hmac.new(secret.encode("utf-8"), payload, hashlib.sha256).hexdigest()


def issue_rules_cookie(secret: str | None = None, ts: int | None = None) -> str:
    """Подписанное значение cookie; ts — точка входа для тестов (перемотка)."""
    secret = secret if secret is not None else session_secret()
    ts_s = str(ts if ts is not None else int(time.time()))
    return f"{ts_s}.{_sign(ts_s, secret)}"


def rules_cookie_valid(
    value: str | None, *, secret: str | None = None, now: float | None = None
) -> bool:
    """Истина — это подпись нашего секрета на свежем (≤24 ч, не из будущего) timestamp."""
    if not value:
        return False
    secret = secret if secret is not None else session_secret()
    ts_s, sep, sig = value.rpartition(".")
    if not sep or not ts_s.isdigit() or not sig:
        return False
    if not hmac.compare_digest(sig, _sign(ts_s, secret)):
        return False
    current = time.time() if now is None else now
    elapsed = current - int(ts_s)
    return 0 <= elapsed <= RULES_ACK_TTL_SECONDS


def rules_ack_ok(request: Request) -> bool:
    return rules_cookie_valid(request.cookies.get(RULES_COOKIE_NAME))
