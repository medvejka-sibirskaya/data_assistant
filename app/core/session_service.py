from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets

from fastapi import HTTPException, Request, status

logger = logging.getLogger(__name__)

SESSION_COOKIE_NAME = "data_session"

# Идентификатор сессии — 32 hex-символа (secrets.token_hex(16)). Проверка формата
# отсекает мусорные cookie до вычисления подписи.
_SESSION_TOKEN_RE = re.compile(r"[0-9a-f]{32}")

# Fallback-секрет живёт только в памяти процесса (сессии сбросятся при рестарте).
# Инфраструктура обязана задавать DEMO_SESSION_SECRET в переменных окружения.
_SECRET_WARNING_SHOWN = False
_FALLBACK_SECRET = ""


def session_secret() -> str:
    global _SECRET_WARNING_SHOWN, _FALLBACK_SECRET
    secret = os.getenv("DEMO_SESSION_SECRET", "")
    if secret:
        return secret
    if not _FALLBACK_SECRET:
        _FALLBACK_SECRET = secrets.token_hex(32)
    if not _SECRET_WARNING_SHOWN:
        logger.warning(
            "DEMO_SESSION_SECRET не задан — используется временный секрет процесса; "
            "сессии не переживут перезапуск."
        )
        _SECRET_WARNING_SHOWN = True
    return _FALLBACK_SECRET


def _sign(value: str, secret: str) -> str:
    digest = hmac.new(secret.encode("utf-8"), value.encode("utf-8"), hashlib.sha256).hexdigest()[:32]
    return f"{value}.{digest}"


def new_session_cookie(secret: str) -> str:
    return _sign(secrets.token_hex(16), secret)


def verify_session_cookie(cookie: str | None, secret: str) -> str | None:
    """Возвращает идентификатор сессии из подписанной cookie или None."""
    if not cookie:
        return None
    value, sep, _digest = cookie.rpartition(".")
    if not sep or not value or not _SESSION_TOKEN_RE.fullmatch(value):
        return None
    if hmac.compare_digest(_sign(value, secret), cookie):
        return value
    return None


def get_session_id(request: Request) -> str | None:
    return verify_session_cookie(request.cookies.get(SESSION_COOKIE_NAME), session_secret())


def require_session(request: Request) -> str:
    """Идентификатор сессии из cookie; иначе — из request.state первого запроса.

    Middleware `session_cookie` генерирует cookie для нового клиента ещё до
    обработки запроса и кладёт идентификатор в request.state, поэтому самый
    первый запрос (например, POST /upload без захода на лендинг) тоже видит
    свою сессию, а cookie уезжает в ответе.
    Поднимает 403, если сессии нет вовсе.
    """
    session_id = get_session_id(request)
    if not session_id:
        session_id = getattr(request.state, "session_id", None)
    if not session_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Сессия не найдена или устарела. Обновите страницу.",
        )
    return session_id


def trusted_networks() -> list:
    raw = os.getenv("TRUSTED_PROXY_CIDRS", "127.0.0.1/32,10.0.0.0/8,172.16.0.0/12,192.168.0.0/16")
    networks = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            networks.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            logger.warning("Некорректная запись в TRUSTED_PROXY_CIDRS: %s", part)
    return networks


def get_client_ip(request: Request) -> str:
    """IP клиента: заголовкам прокси (X-Forwarded-For) верим только с доверенных сетей.

    За доверенным обратным прокси берём крайний правый адрес из X-Forwarded-For:
    клиентская подмена (свой XFF перед прокси) этим отсекается.
    """
    host = request.client.host if request.client else ""
    try:
        direct = ipaddress.ip_address(host)
    except ValueError:
        return host
    if any(direct in network for network in trusted_networks()):
        forwarded = request.headers.get("x-forwarded-for")
        if forwarded:
            return forwarded.split(",")[-1].strip()
    return host
