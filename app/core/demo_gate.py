"""Правила демо-доступа этапа 3: fail-closed платных операций, идентификация
посетителя, истечение сессии и контекст бейджа «Осталось запросов».

Fail-closed (п. 7 ТЗ этапа 3): без заданных DEMO_VISITOR_SECRET и
DEMO_SESSION_SECRET платные операции (запросы ИИ) отклоняются — лендинг и
статика остаются доступны.

Случайный fallback-секрет (visitor/session) допускается только пока
MAINTENANCE_GATE=1 (прод закрыт турникетом) или APP_DEBUG=1 — в этих режимах
платные операции всё равно недоступны извне. Если прод открыт (гейт снят),
а секрет отсутствует, платная операция отклоняется текстом SERVICE_CLOSED_TEXT
(метод paid_ops_allowed()).
"""
from __future__ import annotations

import hashlib
import hmac
import logging
import os
import threading
from typing import Any

from fastapi import HTTPException, Request, status

from app.core.session_service import get_client_ip, require_session
from app.core.visitor import visitor_id_for_ip, visitor_secret

logger = logging.getLogger(__name__)

# Текст отклонения платных операций (fail-closed прод).
SERVICE_CLOSED_TEXT = "Сервис временно не принимает запросы. Попробуйте позже."

# Ревью (GLM #6): глобальный суточный стоп-кран расходов (DEMO_MODEL_DAILY_BUDGET).
SERVICE_BUDGET_TEXT = (
    "Суточный лимит бесплатных запросов сервиса исчерпан — работа возобновится завтра.\n\n"
    "Для гарантированного доступа свяжитесь с разработчиком: Telegram @example_support | "
    "Email: support@example.com | example.com"
)

# Этап 4: месячный стоп-кран расходов (DEMO_MODEL_MONTHLY_BUDGET).
SERVICE_BUDGET_MONTH_TEXT = (
    "Месячный лимит бесплатных запросов сервиса исчерпан — доступ возобновится в следующем месяце.\n\n"
    "Для гарантированного доступа свяжитесь с разработчиком: Telegram @example_support | "
    "Email: support@example.com | example.com"
)

# Этап 4: превышение входных токенов (эвристическая оценка до вызова модели).
# Валидация, а не квота: слот и бюджет не списываются.
REQUEST_TOO_LARGE_TEXT = (
    "Запрос слишком большой. Попробуйте сократить текст сообщения или загрузить файл меньшего объёма."
)

# Этап 4: превышение параллельных вызовов модели (DEMO_MAX_CONCURRENT_AI).
# Без расхода квоты — попытка пока не засчитана.
SERVER_BUSY_TEXT = (
    "Сервер сейчас обрабатывает другие запросы. Попробуйте ещё раз через минуту."
)

# Сообщение об истёкшей демо-сессии (лимиты не возобновляются).
SESSION_EXPIRED_TEXT = (
    "Сессия истекла. Бесплатный демонстрационный доступ ограничен по времени.\n\n"
    "Для продления доступа или регулярной работы свяжитесь с разработчиком: "
    "Telegram @example_support | Email: support@example.com | example.com"
)

# Понятный отказ на второй документ (env-текст не предусмотрен ТЗ — фиксируем дефолт).
DEMO_DOCUMENT_TEXT = (
    "Бесплатный доступ даёт загрузку одного документа — у вас уже использован доступ.\n\n"
    "Если нужен расширенный доступ или индивидуальное решение, свяжитесь с разработчиком: "
    "Telegram @example_support | Email: support@example.com | example.com"
)

_WARN_LOCK = threading.Lock()


def _gate_enabled() -> bool:
    """Турникет обслуживания: 1/по умолчанию = включён (прод закрыт)."""
    return os.getenv("MAINTENANCE_GATE", "1") != "0"


def ai_kill_switch_active() -> bool:
    """Аварийное отключение API (этап 4): env AI_KILL_SWITCH=1.

    Читается из окружения на каждый вызов (не через кэш настроек) — включается
    сменой переменной в Dokploy без правок кода. При активации все платные
    операции отклоняются (fail-closed), лендинг и статика доступны.
    """
    return os.getenv("AI_KILL_SWITCH", "") == "1"


def _debug_open() -> bool:
    return os.getenv("APP_DEBUG", "") == "1"


def _warn_once(flag_attr: str, message: str, *args: Any) -> None:
    """Check-and-set флаг предупреждения под блокировкой (ренью #18)."""
    with _WARN_LOCK:
        if getattr(demo_gate_state, flag_attr, False):
            return
        setattr(demo_gate_state, flag_attr, True)
    logger.warning(message, *args)


class _State:
    """Мутабельные once-флаги предупреждений (управляются под _WARN_LOCK)."""

    _SECRET_WARN_ONCE = False
    _CLOSED_WARN_ONCE = False
    _FALLBACK_WARN_ONCE = False
    _VISITOR_CLOSED_WARN_ONCE = False


demo_gate_state = _State()


def _is_prod_open() -> bool:
    """Прод открыт (гейт снят) и не включён APP_DEBUG."""
    return not _gate_enabled() and not _debug_open()


def paid_ops_allowed() -> bool:
    """Истина, если платные (денежные) операции можно выполнять.

    Оба секрета заданы — разрешено всегда.
    Секреты не заданы: разрешено только пока MAINTENANCE_GATE=1 или
    APP_DEBUG=1 (fallback-секреты допустимы, прод всё равно закрыт);
    в открытом проде — отказ (fail-closed)."""
    missing = [
        name
        for name in ("DEMO_VISITOR_SECRET", "DEMO_SESSION_SECRET")
        if not os.getenv(name, "")
    ]
    if not missing:
        return True
    if not _is_prod_open():
        _warn_once("_SECRET_WARN_ONCE",
                   "DEMO-секреты не заданы (%s) — работает fallback процесса; "
                   "допустимо только при MAINTENANCE_GATE=1 или APP_DEBUG=1.",
                   ", ".join(missing))
        return True
    _warn_once("_CLOSED_WARN_ONCE",
               "Fail-closed: MAINTENANCE_GATE снят, но %s не заданы — "
               "платные операции (запросы ИИ) отклоняются.",
               ", ".join(missing))
    return False


def visitor_gate_ok() -> bool:
    """Истина, если visitor_id можно вычислять на fallback-секрете.

    Ревью (DS #2): DEMO_VISITOR_SECRET не задан при открытом проде —
    идентификация отказана (квота НЕ резервируется на секрет, сбрасывающемся
    перезапуском). Допустимо пока MAINTENANCE_GATE=1 или APP_DEBUG=1.
    """
    if os.getenv("DEMO_VISITOR_SECRET", ""):
        return True
    if not _is_prod_open():
        _warn_once("_FALLBACK_WARN_ONCE",
                   "DEMO_VISITOR_SECRET не задан — работает fallback процесса; "
                   "допустимо только при MAINTENANCE_GATE=1 или APP_DEBUG=1.")
        return True
    # Ренью (раунд 2, п. 5): fail-closed-отказ логируется один раз, не на каждый запрос.
    _warn_once("_VISITOR_CLOSED_WARN_ONCE",
               "Fail-closed: MAINTENANCE_GATE снят, но DEMO_VISITOR_SECRET не задан — "
               "идентификация посетителей и загрузки отклоняются.")
    return False


def warn_fail_closed_at_startup() -> None:
    """Предупреждение при старте приложения, если в проде будут отклоняться платные вызовы."""
    if not _is_prod_open():
        return
    missing = [
        name for name in ("DEMO_VISITOR_SECRET", "DEMO_SESSION_SECRET") if not os.getenv(name, "")
    ]
    if missing:
        logger.warning(
            "Fail-closed при старте: %s не заданы — платные операции (запросы ИИ) "
            "будут отклоняться текстом «%s».",
            ", ".join(missing),
            SERVICE_CLOSED_TEXT,
        )


def _admin_visitor_id() -> str:
    # A server-generated visitor in a separate namespace from normalized IPs.
    return hmac.new(
        visitor_secret().encode("utf-8"), b"data-assistant:authenticated-owner", hashlib.sha256
    ).hexdigest()[:32]


def get_visitor(request: Request) -> str | None:
    """visitor_id = HMAC(client_ip); None при fail-closed (ревью DS #2: без
    DEMO_VISITOR_SECRET при открытом проде) или неразбираемом IP."""
    if not visitor_gate_ok():
        return None
    if "admin_session" in getattr(request, "cookies", {}):
        # Late import avoids a dependency cycle; reuse the real admin-cookie validator.
        from app.routes.admin import is_admin

        if is_admin(request):
            return _admin_visitor_id()
    try:
        return visitor_id_for_ip(get_client_ip(request))
    except ValueError:
        logger.warning("Не удалось вычислить visitor_id по IP клиента — операция отклонена.")
        return None


def is_demo_owner(visitor_id: str | None) -> bool:
    if not visitor_id:
        return False
    if hmac.compare_digest(visitor_id, _admin_visitor_id()):
        return True
    owner_ip = os.getenv("DEMO_OWNER_IP", "").strip()
    if not owner_ip:
        return False
    try:
        return hmac.compare_digest(visitor_id, visitor_id_for_ip(owner_ip))
    except ValueError:
        return False


def require_live_session(request: Request) -> str:
    """Сессия из cookie, при этом демо-сессия не истекла; иначе 403 «Сессия истекла».

    Локальные операции (preview/results/analyze/chart/report) после expires_at
    недоступны: данные уже удалены очисткой — смысловой доступ невозможен.
    """
    session_id = require_session(request)
    from app.core.store import get_store  # локальный импорт: store не зависит от fastapi

    if get_store().is_session_expired(session_id) and not is_demo_owner(get_visitor(request)):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=SESSION_EXPIRED_TEXT,
        )
    return session_id


def demo_quota_context(
    store: Any,
    session_id: str | None,
    visitor_id: str | None,
    demo_message_limit: int,
) -> dict[str, Any]:
    """Контекст бейджа «Осталось запросов: N из 5» (шаблон chat_shell).

    Ревью (#13): истёкшая сессия (в т.ч. с неиспользованным кворумом) и
    limit_reached показывают «0 из N», а не устаревшее значение.
    """
    context = {"demo_requests_left": None, "demo_requests_limit": None}
    if demo_message_limit <= 0:
        return context  # безлимит — бейдж скрыт
    context["demo_requests_limit"] = demo_message_limit
    left = demo_message_limit
    row = store.get_demo_session(session_id) if session_id else None
    if row is not None:
        # Бейдж (ренью, п. 7): restored-сессия при первом же обращении
        # переоткрывается с нуля — показываем полный кворум, а не «0 из 5»;
        # после истечения переоткрытого TTL — честный «0».
        if row["status"] == "limit_reached" or store.is_session_expired(session_id):
            left = 0
        elif row["status"] == "restored" and not row["requests_used"]:
            left = demo_message_limit
        else:
            left = max(0, demo_message_limit - int(row["requests_used"]))
    elif visitor_id is not None:
        visitor = store.get_visitor(visitor_id)
        if visitor is not None and visitor["demo_used"]:
            # Демо занято другой (обычно истёкшей) cookie-сессией — мест нет.
            left = 0
    context["demo_requests_left"] = left
    return context


def free_access_context(
    store: Any,
    session_id: str | None,
    visitor_id: str | None,
    demo_message_limit: int,
    max_documents: int,
) -> dict[str, Any]:
    """Контекст блока «Бесплатный доступ» (этап 6): только СЕРВЕРНЫЕ данные.

    Документы — из кворума демо-сессии (demo_sessions.document_id) или
    visitors.demo_used, если слот занят другой cookie-сессией; запросы —
    из demo_quota_context; срок действия — expires_at активной сессии
    (ISO UTC; страница показывает локальное время через JS). Срок вычисляется из данных сессии, отдельного аргумента не требуется (ревью GLM-8). Квоты не
    списываются и не резервируются — только чтение.
    """
    from app.core.store import load_document_ids  # локальный импорт: store не зависит от fastapi

    requests = demo_quota_context(store, session_id, visitor_id, demo_message_limit)
    context = {
        "documents_left": max_documents,
        "documents_limit": max_documents,
        "requests_left": requests["demo_requests_left"],
        "requests_limit": requests["demo_requests_limit"],
        "expires_at_iso": None,
    }

    row = store.get_demo_session(session_id) if session_id else None
    if row is not None:
        documents_used = len(load_document_ids(row["document_id"]))
        context["documents_left"] = max(0, max_documents - documents_used)
        if store.is_session_expired(session_id) or row["status"] in ("finished", "blocked", "limit_reached"):
            context["documents_left"] = 0
            context["requests_left"] = 0
        else:
            context["expires_at_iso"] = row["expires_at"]
    elif visitor_id is not None and (visitor := store.get_visitor(visitor_id)) is not None:
        # Демо занято другой (обычно истёкшей) cookie-сессией — мест нет.
        if visitor["demo_used"]:
            context["documents_left"] = 0
            context["requests_left"] = 0

    if demo_message_limit <= 0:
        context["requests_limit"] = None
        context["requests_left"] = None
    return context
