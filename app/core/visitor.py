"""Идентификация посетителя по IP (этап 2): visitor_id = HMAC-SHA256(секрет, IP)[:32].

Нормализация IP: IPv4 как есть; IPv6 усекается до /64 (первые 8 байт) —
все адресы одного абонента дают один visitor_id; IPv4-mapped (::ffff:a.b.c.d)
нормализуются как обычный IPv4.

Секрет: env DEMO_VISITOR_SECRET. Пусто — временный случайный секрет процесса
с WARNING (никаких предсказуемых дефолтов). Без фиксированного секрета
идентификация не переживает перезапуск: демо-лимиты обнуляются. Этап 3:
fail-closed для платных операций реализован в app/core/demo_gate.py —
платную операцию без заданного секрета сервис не примет.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import logging
import os
import secrets
import threading

logger = logging.getLogger(__name__)

# Минимально разумная длина секрета; короче — повышенный риск перебора HMAC.
_MIN_SECRET_LENGTH = 32

_SECRET_WARNING_SHOWN = False
_SHORT_WARNING_SHOWN = False
_FALLBACK_SECRET = ""
_SECRET_LOCK = threading.Lock()


def visitor_secret() -> str:
    global _SECRET_WARNING_SHOWN, _SHORT_WARNING_SHOWN, _FALLBACK_SECRET
    secret = os.getenv("DEMO_VISITOR_SECRET", "")
    if secret:
        with _SECRET_LOCK:
            show_short_warning = (
                len(secret) < _MIN_SECRET_LENGTH and not _SHORT_WARNING_SHOWN
            )
            if show_short_warning:
                _SHORT_WARNING_SHOWN = True
        if show_short_warning:
            logger.warning(
                "DEMO_VISITOR_SECRET короче %d символов — слабый против перебора; "
                "рекомендуется случайный hex на 64 символа.",
                _MIN_SECRET_LENGTH,
            )
        return secret
    # Check-then-set под блокировкой: конкурентные вызовы получают один и тот же секрет.
    with _SECRET_LOCK:
        if not _FALLBACK_SECRET:
            _FALLBACK_SECRET = secrets.token_hex(32)
        if not _SECRET_WARNING_SHOWN:
            logger.warning(
                "DEMO_VISITOR_SECRET не задан — используется временный случайный секрет "
                "процесса; идентификация посетителей не переживёт перезапуск "
                "(демо-лимиты обнулятся). Этап 3: fail-closed для платных операций."
            )
            _SECRET_WARNING_SHOWN = True
    return _FALLBACK_SECRET


def _normalize_ip(ip: str) -> str:
    """Приводит IP к каноническому виду для HMAC (см. докстринг модуля)."""
    addr = ipaddress.ip_address(ip.strip())
    if isinstance(addr, ipaddress.IPv6Address):
        if addr.ipv4_mapped is not None:
            return str(addr.ipv4_mapped)
        return str(ipaddress.IPv6Address(addr.packed[:8] + b"\x00" * 8))
    return str(addr)


def visitor_id_for_ip(ip: str) -> str:
    """Стабильный идентификатор посетителя для нормализованного IP.

    Поднимает ValueError, если IP не разбирается (мусор вместо адреса).
    """
    try:
        normalized = _normalize_ip(ip)
    except ValueError:
        raise ValueError(f"Не удалось разобрать IP-адрес для идентификации: {ip!r}")
    digest = hmac.new(
        visitor_secret().encode("utf-8"), normalized.encode("utf-8"), hashlib.sha256
    ).hexdigest()
    return digest[:32]
