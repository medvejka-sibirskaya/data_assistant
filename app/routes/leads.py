"""Форма заявки (этап 7): GET/POST /lead — контакт, тип заявки, согласие.

ОТКЛЮЧЕНО (решение владельца 27.11, «заливай»-раунд): оба метода ПЕРВОЙ
строкой возвращают 410 со страницей «Форма заявок отключена» — при ЛЮБОМ
состоянии MAINTENANCE_GATE. Модуль консервируется целиком: роуты, шаблон
lead.html, Store.insert_lead, notify_service — код сохранён и никуда не
удален; повторное открытие заявок = вернуть из ручек тело
`lead_form_impl`/`lead_submit_impl` (см. комментарии на месте) и убрать
заглушку.

Схема формы (консервировано): тип (extended|implementation — radio),
контакт (Telegram @username или email), необязательный комментарий,
обязательное согласие, honeypot-поле company_website. Проверки записи
(дубль по contact+type за час, лимит 3 попытки в час на visitor_hash) —
в Store.insert_lead.

Никаких личных данных в events: контакт/комментарий пишутся ТОЛЬКО в leads,
в события — enum-тип заявки. Уведомление в Telegram — без ПД и БЕЗ ожидания
в ответе: FastAPI BackgroundTasks (ревью GLM-7 п.11).
"""
from __future__ import annotations

import logging
import re
from urllib.parse import urlparse

from fastapi import APIRouter, BackgroundTasks, Request
from fastapi.responses import HTMLResponse

from app.core.config import get_settings
from app.core.demo_gate import get_visitor
from app.core.session_service import get_session_id
from app.core.store import get_store
from app.core.view_format import make_templates
from app.services.analytics_service import record_event

logger = logging.getLogger(__name__)

settings = get_settings()
templates = make_templates(str(settings.templates_dir))

router = APIRouter()

_LEAD_TYPES = ("extended", "implementation")
_DEFAULT_LEAD_TYPE = "extended"
CONTACT_MAX_LENGTH = 120
COMMENT_MAX_LENGTH = 500

# Контакт: Telegram «@username» (буквы/цифры/подчёркивания, от 3 символов)
# или email «что-то@домен.зона» (точка в домене, без пробелов).
_TELEGRAM_RE = re.compile(r"^@[A-Za-z0-9_-]{3,}$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]{2,}$")

_PAGE_SOURCE_LABELS = {"landing": "лендинг", "chat": "чат"}
_TYPE_LABELS = {
    "extended": "Расширенный доступ (подписка, тариф в стадии подготовки)",
    "implementation": "Индивидуальное внедрение",
}

# 27.11: заглушка в стилистике хотфикс-страницы (та же гамма, noindex).
_LEADS_DISABLED_PAGE = (
    "<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\">"
    "<meta name=\"robots\" content=\"noindex, nofollow\">"
    "<title>Форма заявок отключена — AI Data Assistant</title>"
    "<style>body{font-family:sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem;line-height:1.6}"
    "a{color:#8b5e3c}</style>"
    "<h1>Форма заявок отключена</h1>"
    "<p>Приём заявок приостановлен. Коммерческий модуль законсервирован — "
    "свяжитесь с разработчиком напрямую: "
    "<a href=\"/go/telegram\">Telegram @example_support</a>, "
    "<a href=\"/go/email\">support@example.com</a>, "
    "<a href=\"/go/site\">example.com</a>.</p>"
    "<p><a href=\"/\">На главную</a></p>"
    "</html>"
)


def _leads_disabled_response() -> HTMLResponse:
    return HTMLResponse(content=_LEADS_DISABLED_PAGE, status_code=410)


def _normalize_lead_type(raw: str | None) -> str:
    return raw if raw in _LEAD_TYPES else _DEFAULT_LEAD_TYPE


def _validate_contact(contact: str) -> str | None:
    if not contact:
        return "Укажите контакт: Telegram (@username) или email."
    if len(contact) > CONTACT_MAX_LENGTH:
        return f"Контакт длиннее {CONTACT_MAX_LENGTH} символов."
    if _TELEGRAM_RE.match(contact) or _EMAIL_RE.match(contact):
        return None
    return "Контакт должен быть Telegram (@username) или email (например, name@example.com)."


def _page_source(request: Request) -> str:
    """Откуда пришли: referer без запроса; /chat* — «chat», иначе «landing»."""
    raw = request.headers.get("referer", "")
    path = urlparse(raw).path if raw else ""
    return "chat" if path.startswith("/chat") else "landing"


def _context(request: Request, **extra) -> dict:
    context = {
        "request": request,
        "page_title": "Заявка — AI Data Assistant",
        # Этап 8: форма — служебная страница (noindex, без canonical/OG).
        "noindex": True,
        "selected_type": _DEFAULT_LEAD_TYPE,
        "contact_value": "",
        "comment_value": "",
        "success_message": None,
        # Этап 8 + ревью 26.11 (п.3): цель lead_submit Метрики — только по
        # успешной записи вставшей; маркер [data-lead-success] в lead.html.
        "lead_success": False,
        "error_message": None,
        "type_labels": _TYPE_LABELS,
        "contact_max": CONTACT_MAX_LENGTH,
        "comment_max": COMMENT_MAX_LENGTH,
    }
    context.update(extra)
    return context


@router.get("/lead", response_class=HTMLResponse)
async def lead_form(request: Request):
    """27.11 (решение владельца): форма отключена при ЛЮБОМ турникете — 410."""
    return _leads_disabled_response()


@router.post("/lead", response_class=HTMLResponse)
async def lead_submit(request: Request, background_tasks: BackgroundTasks):
    """27.11 (решение владельца): форма отключена при ЛЮБОМ турникете — 410."""
    return _leads_disabled_response()


# --- Консерв: исходные ручки формы (27.11 отключены заглушкой).
# Повторное открытие заявок: вернуть вызов lead_form_impl/lead_submit_impl
# из ручек выше (сохранив signature BackgroundTasks) и убрать заглушку;
# GET/POST /lead снова в whitelist турникета — решение владельца.


async def lead_form_impl(request: Request):
    """Открытие формы: события interest (клик по кнопке с ?type=) и lead/started;
    дедупы по (identity, тип, день) в analytics_service."""
    lead_type = request.query_params.get("type")
    effective = _normalize_lead_type(lead_type)
    session_id = get_session_id(request) or getattr(request.state, "session_id", None)
    visitor_id = get_visitor(request)
    if lead_type in _LEAD_TYPES:
        record_event(
            get_store(), "interest", f"{effective}_interest",
            visitor_id=visitor_id, session_id=session_id,
            meta={"lead_type": effective},
        )
    record_event(
        get_store(), "lead", "started",
        visitor_id=visitor_id, session_id=session_id,
        meta={"lead_type": effective},
    )
    return templates.TemplateResponse(
        "lead.html", _context(request, selected_type=effective)
    )


async def lead_submit_impl(request: Request, background_tasks: BackgroundTasks):
    form = await request.form()
    lead_type = _normalize_lead_type(str(form.get("lead_type") or ""))
    contact = str(form.get("contact") or "").strip()
    comment = str(form.get("comment") or "").strip()
    consent = str(form.get("consent") or "")
    # Honeypot: челночные боты заполняют скрытое поле. Тихий успех БЕЗ записи.
    honeypot = str(form.get("company_website") or "").strip()

    echo = {"selected_type": lead_type, "contact_value": contact, "comment_value": comment}
    if honeypot:
        logger.info(
            "POST /lead: honeypot company_website заполнен — заявка не записана "
            "(посетителю показан тихий успех)."
        )
        return templates.TemplateResponse(
            "lead.html",
            _context(request, success_message="Заявка отправлена. Свяжусь с вами по указанному контакту."),
        )

    # Все проверки — и серверные, и клиентские (HTML required — только UX,
    # ревью GLM-7 п.12): контакт, длина, consent, identity.
    if contact_error := _validate_contact(contact):
        return templates.TemplateResponse(
            "lead.html", _context(request, error_message=contact_error, **echo)
        )
    if len(comment) > COMMENT_MAX_LENGTH:
        return templates.TemplateResponse(
            "lead.html",
            _context(request, error_message=f"Комментарий длиннее {COMMENT_MAX_LENGTH} символов.", **echo),
        )
    if consent != "1":
        return templates.TemplateResponse(
            "lead.html",
            _context(request, error_message="Отправить заявку можно только с согласием на обработку данных.", **echo),
        )
    visitor_id = get_visitor(request)
    if not visitor_id:
        # Ревью п.2: без идентичности лимит бессилен — отклоняем запрос,
        # а не «безлимит». Честный текст (это не «слишком много заявок»).
        return templates.TemplateResponse(
            "lead.html",
            _context(
                request,
                error_message="Не удалось подтвердить посетителя — попробуйте позже.",
                **echo,
            ),
        )

    source = _page_source(request)
    verdict = get_store().insert_lead(
        lead_type=lead_type,
        contact=contact,
        comment=comment,
        page_source=source,
        visitor_id=visitor_id,
    )
    if verdict == "rate_limited":
        return templates.TemplateResponse(
            "lead.html",
            _context(
                request,
                error_message="Слишком много заявок, попробуйте позже.",
                **echo,
            ),
        )
    if verdict == "inserted":
        session_id = get_session_id(request) or getattr(
            getattr(request, "state", None), "session_id", None
        )
        record_event(
            get_store(), "lead", "submitted",
            visitor_id=visitor_id, session_id=session_id,
            meta={"lead_type": lead_type},
        )
        # Уведомление ПОСЛЕ ответа посетителю (BackgroundTasks), без ПД;
        # сбой гасится внутри notify_service (WARNING), заявка уже сохранена.
        background_tasks.add_task(_notify_safely, lead_type)

    # inserted и duplicate — посетителю один и тот же тихий успех (дубль по часу не пишет вторую строку).
    # lead_success=True — обе реальные записи (цель Метрики lead_submit, ревью 26.11 п.3:
    # по успешному ответу роута, не по попытке отправки; honeypot-«успех» — без цели).
    return templates.TemplateResponse(
        "lead.html",
        _context(
            request,
            success_message="Заявка отправлена. Свяжусь с вами по указанному контакту.",
            lead_success=True,
        ),
    )


def _notify_safely(lead_type: str) -> None:
    """Импорт здесь: сбой импорта notify_service не должен ломать роут."""
    from app.services.notify_service import send_lead_notification

    send_lead_notification(lead_type)
