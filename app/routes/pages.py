from __future__ import annotations

import os
import re
from typing import Any
from xml.sax.saxutils import escape

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import FileResponse, PlainTextResponse, RedirectResponse, Response

from app.core.config import get_settings
from app.core.demo_gate import get_visitor, require_live_session
from app.core.rules_ack import (
    RULES_ACK_TTL_SECONDS,
    RULES_COOKIE_NAME,
    issue_rules_cookie,
    rules_ack_ok,
)
from app.core.seo import base_public_url
from app.core.session_service import get_session_id, require_session
from app.core.store import get_store
from app.core.view_format import make_templates
from app.services.ai_service import AIService
from app.services.analysis_service import AnalysisService
from app.services.analytics_service import record_event
from app.services.chart_service import ChartService
from app.services.chat_service import ChatForbiddenError, ChatNotFoundError, ChatService
from app.services.export_service import ExportService
from app.services.file_service import FileReadError, FileService
from app.services.report_service import ReportService

settings = get_settings()
templates = make_templates(str(settings.templates_dir))

file_service = FileService(settings)
analysis_service = AnalysisService(file_service)
chart_service = ChartService(file_service, settings)
report_service = ReportService(file_service, settings)
export_service = ExportService(settings)
ai_service = AIService(settings)
chat_service = ChatService(
    file_service=file_service,
    analysis_service=analysis_service,
    chart_service=chart_service,
    report_service=report_service,
    export_service=export_service,
    ai_service=ai_service,
    settings=settings,
)

router = APIRouter()


def render_page(request: Request, template_name: str, partial_name: str, context: dict[str, Any]):
    if request.headers.get("HX-Request") == "true":
        return templates.TemplateResponse(partial_name, context)
    return templates.TemplateResponse(template_name, context)


def rules_refusal_page(request: Request, message: str, *, status_code: int = 403):
    response = rules_gate_page(request, message)
    response.status_code = status_code
    return response


@router.post("/rules/ack")
async def rules_ack(return_to: str = Form(default="")):
    """Подтверждает ознакомление и возвращает на внутреннюю страницу чата."""
    if return_to != "/start" and re.fullmatch(r"/chat/[0-9a-f]{32}", return_to) is None:
        return_to = "/"
    response = RedirectResponse(url=return_to, status_code=status.HTTP_303_SEE_OTHER)
    response.set_cookie(
        key=RULES_COOKIE_NAME,
        value=issue_rules_cookie(),
        max_age=RULES_ACK_TTL_SECONDS,
        httponly=True,
        samesite="lax",
        path="/",
    )
    return response


def rules_gate_page(request: Request, message: str | None = None):
    context = chat_service.build_page_context(
        request,
        chat_service.draft_conversation(),
        session_id=get_session_id(request),
        visitor_id=get_visitor(request),
    )
    context.update(
        rules_locked=True,
        noindex=request.url.path != "/" or message is not None,
        session_page=True,
        chat_analytics=True,
        error_message=message,
    )
    return render_page(request, "chat.html", "partials/chat_shell.html", context)


@router.get("/")
async def index(request: Request):
    """27.11 (финальное решение владельца): главная = сразу чат.

    Лендинг выведен из рендера (шаблоны index.html/index_content.html и
    schema_landing консервированы — файлы и роут сохранены, нигде больше
    не рендерятся; POST /upload остался — композер чата им не пользуется,
    разбор ошибок загрузки отдаёт страницу правил с текстом ошибки).

    Без валидной rules_ack всегда рендерится gate-страница (чат-оболочка с
    памяткой правил и заблокированным вводом). До принятия не создаются
    чат-файлы и visit-события. С ack — создаётся чат этой сессии и 303 на /chat/{id}
    (повторное открытие «/» — новый чат: осознанно, квоту сообщений
    не трогает). Visit-событие (visit/landing, дедуп session+день) пишется
    только на реальном входе; visitor_id — HMAC-псевдоним (ревью #2).
    """
    if not rules_ack_ok(request):
        return rules_gate_page(request)
    session_id = get_session_id(request) or getattr(request.state, "session_id", None)
    record_event(get_store(), "visit", "landing",
                 visitor_id=get_visitor(request), session_id=session_id)
    conversation = chat_service.create_conversation(require_session(request))
    return RedirectResponse(
        url=f"/chat/{conversation['conversation_id']}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/favicon.ico", include_in_schema=False)
async def favicon():
    return FileResponse(settings.static_dir / "favicon.ico", media_type="image/x-icon")


@router.get("/robots.txt")
async def robots_txt():
    """Этап 8 + условие владельца 26.11: турникет и индексация связаны.

    MAINTENANCE_GATE=1 (прод за турникетом) → хотфикс-вариант `Disallow: /`
    (поисковики не индексируют страницы модернизации); снятие турникета
    (gate=0) → SEO-вариант: публичное открыто, служебное закрыто, sitemap.
    MAINTENANCE_GATE читается на вызове — смена состояния без рестарта.
    Простые строки без Allow-логики (приоритет — порядок строк).
    """
    lines = ["User-agent: *"]
    if os.getenv("MAINTENANCE_GATE", "1") != "0":
        lines += ["Disallow: /"]
        return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain")
    disallow = (
        "/chat/", "/preview/", "/results/", "/lead", "/download/",
        "/actions/", "/upload", "/go/", "/admin/", "/static/vendor/",
        "/start",
    )
    lines += [f"Disallow: {path}" for path in disallow]
    lines += [
        "",
        f"Sitemap: {base_public_url()}/sitemap.xml",
    ]
    return PlainTextResponse("\n".join(lines) + "\n", media_type="text/plain")


@router.get("/sitemap.xml")
async def sitemap_xml():
    """Карта главной, каталога и открытых демонстрационных примеров."""
    public_url = base_public_url()
    entries: list[tuple[str, str | None]] = [
        (f"{public_url}/", None),
        (f"{public_url}/examples", None),
    ]
    from app.services.examples_service import EXAMPLES, result_for_slug

    for example in EXAMPLES:
        cached = result_for_slug(example.slug, settings.static_dir / "examples_cache")
        lastmod = (cached or {}).get("built_at")
        entries.append((f"{public_url}/examples/{example.slug}", lastmod if isinstance(lastmod, str) else None))
    url_chunks = []
    for loc, lastmod in entries:
        # Ревью 26.11 (п.5): loc/lastmod — только ASCII (слаги из каталога),
        # но экранируем единообразно через xml.sax.saxutils.escape.
        chunk = f"<url><loc>{escape(loc)}</loc>"
        if lastmod:
            chunk += f"<lastmod>{escape(lastmod)}</lastmod>"
        chunk += "</url>"
        url_chunks.append(chunk)
    body = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
        + "".join(url_chunks)
        + "</urlset>"
    )
    return Response(body, media_type="application/xml")


@router.get("/start")
async def start_chat(request: Request):
    """27.11: вход в новый чат (FAB «+ Новый чат» и прямой /start).

    Подтверждённые правила обязательны (как POST /upload и /chat/*/message):
    без валидной rules_ack — gate-страница с памяткой правил (для визитора
    это «единственное представление до принятия»), чат НЕ создаётся ни в
    каком раскладе. С ack — создаётся чат этой сессии и 303 на /chat/{id}
    (повторы /start создают новый чат — осознанно: квоту сообщений чат не
    трогает, ботов сдерживает квота visitor'а).
    """
    if not rules_ack_ok(request):
        return rules_gate_page(request)
    session_id = require_session(request)
    conversation = chat_service.create_conversation(session_id)
    return RedirectResponse(
        url=f"/chat/{conversation['conversation_id']}", status_code=status.HTTP_303_SEE_OTHER
    )


@router.get("/chat/{conversation_id}")
async def chat_page(request: Request, conversation_id: str):
    session_id = require_live_session(request)
    visitor_id = get_visitor(request)
    try:
        conversation = chat_service.get_conversation(conversation_id)
        chat_service.ensure_session_owner(conversation, session_id)
    except ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Чат не найден.") from exc
    except ChatForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Чат доступен только в вашей сессии."
        ) from exc

    # Этап 8: сессионная страница — noindex (canonical/OG без noindex-флага нет).
    chat_context = chat_service.build_page_context(
        request, conversation, session_id=session_id, visitor_id=visitor_id
    )
    chat_context["noindex"] = True
    chat_context["session_page"] = True
    chat_context["chat_analytics"] = True
    chat_context["rules_locked"] = not rules_ack_ok(request)
    return render_page(request, "chat.html", "partials/chat_shell.html", chat_context)


async def pdf_preview_analysis(stored_file):
    """Use the existing table engine and reuse generated charts on pagination."""
    from starlette.concurrency import run_in_threadpool

    analysis = await run_in_threadpool(analysis_service.analyze, stored_file)
    artifacts = file_service.get_output_artifacts(stored_file.file_id)
    if analysis["summary"]["numeric_columns"] and not artifacts["charts"]:
        await run_in_threadpool(chart_service.generate_default_charts, stored_file)
        artifacts = file_service.get_output_artifacts(stored_file.file_id)
    return analysis, artifacts


@router.get("/preview/{file_id}")
async def preview_page(request: Request, file_id: str, table_page: int = 1):
    session_id = require_live_session(request)
    try:
        stored_file = file_service.get_file_for_session(session_id, file_id)
    except FileReadError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Файл не найден."
        ) from exc
    preview_context = file_service.build_preview_context(stored_file, table_page=table_page)
    artifacts = file_service.get_output_artifacts(file_id)
    analysis = None
    if stored_file.extension == ".pdf":
        analysis, artifacts = await pdf_preview_analysis(stored_file)
    return render_page(
        request,
        "preview.html",
        "partials/preview_content.html",
        {
            "request": request,
            "page_title": f"Preview | {stored_file.original_name}",
            "noindex": True,
            "session_page": True,
            "preview": preview_context,
            "artifacts": artifacts,
            "analysis": analysis,
            "error_message": None,
            "success_message": "Файл загружен. Можно запускать анализ и строить графики.",
        },
    )


@router.get("/results/{file_id}")
async def result_page(request: Request, file_id: str):
    session_id = require_live_session(request)
    try:
        stored_file = file_service.get_file_for_session(session_id, file_id)
    except FileReadError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND, detail="Файл не найден."
        ) from exc
    preview_context = file_service.build_preview_context(stored_file)
    analysis = analysis_service.analyze(stored_file)
    artifacts = file_service.get_output_artifacts(file_id)
    if not artifacts["charts"]:
        chart_service.generate_default_charts(stored_file)
        artifacts = file_service.get_output_artifacts(file_id)

    return render_page(
        request,
        "result.html",
        "partials/result_page_content.html",
        {
            "request": request,
            "page_title": f"Results | {stored_file.original_name}",
            "noindex": True,
            "session_page": True,
            "preview": preview_context,
            "analysis": analysis,
            "artifacts": artifacts,
            "error_message": None,
            "success_message": "Собран актуальный аналитический срез по файлу.",
        },
    )
