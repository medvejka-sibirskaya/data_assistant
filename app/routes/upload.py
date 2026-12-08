from __future__ import annotations

import logging

from fastapi import APIRouter, File, Form, Request, UploadFile, status
from fastapi.responses import RedirectResponse

from app.core.config import get_settings
from app.core.demo_gate import (
    DEMO_DOCUMENT_TEXT,
    SERVICE_CLOSED_TEXT,
    SESSION_EXPIRED_TEXT,
    get_visitor,
    is_demo_owner,
)
from app.core.rules_ack import rules_ack_ok
from app.core.session_service import require_session
from app.core.store import get_store
from app.core.view_format import make_templates
from app.routes.pages import pdf_preview_analysis, render_page, rules_refusal_page
from app.services.analytics_service import record_event
from app.services.file_service import (
    EmptyFileError,
    FileReadError,
    FileService,
    FileTooLargeError,
    UnsupportedFileError,
)

settings = get_settings()
logger = logging.getLogger(__name__)
templates = make_templates(str(settings.templates_dir))
file_service = FileService(settings)

router = APIRouter()


def _error_response(request: Request, message: str, status_code: int):
    """Ошибки валидации/кворума — страница правил.

    Разворот владельца 27.11: лендинг выведен из рендера, поэтому ошибки
    /upload (роут законсервирован, композер чата им не пользуется) рендерят
    существующую страницу правил: с подтверждёнными правилами модал закрыт
    серверно, текст ошибки остаётся виден."""
    response = render_page(
        request,
        "rules_required.html",
        "partials/rules_required.html",
        {
            "request": request,
            "page_title": "Правила — AI Data Assistant",
            "error_message": message,
            "success_message": None,
            "rules_ack": rules_ack_ok(request),
            "noindex": True,
        },
    )
    response.status_code = status_code
    return response


def _discard_upload(stored_file) -> None:
    """Кворум не выдан (истёк/израсходован) — сохранённый файл не оставляем."""
    try:
        stored_file.path.unlink(missing_ok=True)
        (settings.upload_dir / f"{stored_file.file_id}.json").unlink(missing_ok=True)
    except OSError:
        # Ревью (#10): OSError не глотается молча.
        logger.warning("Не удалось удалить отклонённую загрузку %s", stored_file.file_id, exc_info=True)


@router.post("/upload")
async def upload_file(request: Request, data_file: UploadFile = File(...), pdf_page: str = Form(default="")):
    # 27.11 (решение владельца): без серверно подтверждённых правил обработка
    # не выполняется — отказ с открытым модалом, ДО резерва квоты и записи файла.
    if not rules_ack_ok(request):
        return rules_refusal_page(
            request,
            "Сначала ознакомьтесь с правилами использования сервиса — после принятия (кнопка «Ознакомлен») загрузка файлов станет доступна.",
        )
    try:
        session_id = require_session(request)
        # Этап 3: visitor_id = HMAC(ip). Fail-closed (ревью DS #2): без
        # DEMO_VISITOR_SECRET при открытом проде квота не резервируется — отказ.
        visitor_id = get_visitor(request)
        if visitor_id is None:
            return _error_response(
                request,
                "Сервис временно не принимает файлы. Попробуйте позже.",
                status.HTTP_400_BAD_REQUEST,
            )
        stored_file = await file_service.save_upload(data_file, session_id=session_id, pdf_page=pdf_page)
        preview_context = file_service.build_preview_context(stored_file)
        artifacts = file_service.get_output_artifacts(stored_file.file_id)
    except (UnsupportedFileError, FileTooLargeError, EmptyFileError, FileReadError) as exc:
        return _error_response(request, str(exc), status.HTTP_400_BAD_REQUEST)

    # Резерв демо-слота — строго ПОСЛЕ успешной валидации (ошибка валидации ничего
    # не расходует). Второй документ тем же visitor'ом — понятное сообщение, не 500.
    verdict = "ok" if is_demo_owner(visitor_id) else get_store().ensure_document_slot(
        visitor_id,
        session_id,
        ttl_hours=settings.demo_session_ttl_hours,
        max_documents=settings.demo_max_documents,
        document_id=stored_file.file_id,
    )
    if verdict not in ("ok", "created"):
        _discard_upload(stored_file)
        # Этап 5 (ревью #7): отказ по документ-кворуму — событие исчерпания
        # ('refused'); fail-closed/истечение — не исчерпание, событие не пишем.
        if verdict == "refused":
            record_event(get_store(), "demo", "limit_exhausted",
                         visitor_id=visitor_id, session_id=session_id,
                         meta={"scope": "documents"})
        # Ревью #14: fail-closed (IP/секрет) — SERVICE_CLOSED-семантика,
        # квота документа — «лимит», время — «истекла».
        text_by_verdict = {
            "closed": SERVICE_CLOSED_TEXT,
            "expired": SESSION_EXPIRED_TEXT,
        }
        message = text_by_verdict.get(verdict, DEMO_DOCUMENT_TEXT)
        return _error_response(request, message, status.HTTP_400_BAD_REQUEST)

    # Этап 5: события воронки — после успешной загрузки (метаданные файла уже
    # на диске = persist-эквивалент, ревью #8); kind это enum файла
    # (table|image|document), а не имя файла.
    if verdict == "created":
        record_event(get_store(), "demo", "session_started",
                     visitor_id=visitor_id, session_id=session_id)
    record_event(get_store(), "demo", "document_uploaded",
                 visitor_id=visitor_id, session_id=session_id,
                 meta={"kind": stored_file.kind})

    if request.headers.get("HX-Request") != "true":
        return RedirectResponse(url=f"/preview/{stored_file.file_id}", status_code=status.HTTP_303_SEE_OTHER)

    analysis = None
    if stored_file.extension == ".pdf":
        analysis, artifacts = await pdf_preview_analysis(stored_file)
    response = templates.TemplateResponse(
        "partials/preview_content.html",
        {
            "request": request,
            "page_title": f"Preview | {stored_file.original_name}",
            "preview": preview_context,
            "artifacts": artifacts,
            "analysis": analysis,
            "error_message": None,
            "success_message": "Файл загружен. Preview подготовлен без перезагрузки страницы.",
        },
    )
    response.headers["HX-Push-Url"] = f"/preview/{stored_file.file_id}"
    return response
