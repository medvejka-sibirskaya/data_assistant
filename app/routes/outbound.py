"""Исходящие переходы (этап 5): GET /go/{target} — логирует outbound_click и
редиректит (302). Только три цели-enum; неизвестный target — 404.

Маршрут готов под будущие блоки лендинга (этап 6); ссылки лендинга можно
не менять. Логируется только enum-цель — никаких личных данных.

Разрешён при MAINTENANCE_GATE=1 (см. middleware в app/main.py): маршрут без
данных, только публичные контакты.
"""
from __future__ import annotations

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse

from app.core.demo_gate import get_visitor
from app.core.session_service import get_session_id
from app.core.store import get_store
from app.services.analytics_service import record_event

router = APIRouter()

# Только enum: неизвестные цели отклоняются (никаких open-redirect).
_TARGETS: dict[str, str] = {
    "telegram": "https://example.com/contact",
    "email": "mailto:support@example.com",
    "site": "https://example.com/",
}


@router.get("/go/{target}")
async def outbound_click(request: Request, target: str):
    url = _TARGETS.get(target)
    if url is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Неизвестная цель перехода.")
    # Раунд 3 (п.3): visitor_id (HMAC-псевдоним) — атрибуция воронки не рвётся.
    session_id = get_session_id(request) or getattr(request.state, "session_id", None)
    record_event(get_store(), "outbound", "click", visitor_id=get_visitor(request),
                 session_id=session_id, meta={"target": target})
    return RedirectResponse(url=url, status_code=status.HTTP_302_FOUND)
