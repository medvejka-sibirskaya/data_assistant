from __future__ import annotations

import re

from fastapi import APIRouter, Form, HTTPException, Request, status
from fastapi.responses import FileResponse

from app.core.config import get_settings
from app.core.view_format import make_templates
from app.core.demo_gate import require_live_session
from app.core.session_service import get_session_id, require_session
from app.core.store import get_store
from app.services.analysis_service import AnalysisService
from app.services.analytics_service import record_event
from app.services.chart_service import ChartService
from app.services.chat_service import ChatForbiddenError, ChatNotFoundError
from app.services.file_service import FileReadError, FileService
from app.services.report_service import ReportService


settings = get_settings()
templates = make_templates(str(settings.templates_dir))

file_service = FileService(settings)
analysis_service = AnalysisService(file_service)
chart_service = ChartService(file_service, settings)
report_service = ReportService(file_service, settings)

router = APIRouter()

# Имена артефактов всегда начинаются с file_id (uuid4().hex) + "__".
_FILE_ID_RE = re.compile(r"[a-f0-9]{32}")


def _record_local_op(op: str, session_id: str | None, status_value: str) -> None:
    """Этап 5: событие локальной операции — enum op + ok|error, без данных."""
    record_event(get_store(), "local_op", op, session_id=session_id,
                 meta={"op": op, "status": status_value})


def _panel_context(
    request: Request,
    file_id: str,
    success_message: str | None = None,
    error_message: str | None = None,
):
    stored_file = file_service.get_file_for_session(require_live_session(request), file_id)
    preview_context = file_service.build_preview_context(stored_file)
    analysis = analysis_service.analyze(stored_file)
    artifacts = file_service.get_output_artifacts(file_id)
    return {
        "request": request,
        "preview": preview_context,
        "analysis": analysis,
        "artifacts": artifacts,
        "success_message": success_message,
        "error_message": error_message,
    }


def _error_panel(request: Request, error_message: str):
    """Панель результатов с ошибкой; файл (его preview) недоступен — рендерим без него."""
    return templates.TemplateResponse(
        "partials/result_panel.html",
        {
            "request": request,
            "preview": None,
            "analysis": None,
            "artifacts": {"charts": [], "reports": []},
            "success_message": None,
            "error_message": error_message,
        },
    )


@router.post("/actions/analyze/{file_id}")
async def analyze_action(request: Request, file_id: str):
    session_id = get_session_id(request) or getattr(request.state, "session_id", None)
    try:
        context = _panel_context(request, file_id, success_message="Анализ обновлен.")
    except FileReadError as exc:
        _record_local_op("analyze", session_id, "error")
        return _error_panel(request, str(exc))
    _record_local_op("analyze", session_id, "ok")
    return templates.TemplateResponse("partials/result_panel.html", context)


@router.post("/actions/chart/{file_id}")
async def chart_action(
    request: Request,
    file_id: str,
    chart_type: str = Form(...),
    x_column: str | None = Form(default=None),
    y_column: str | None = Form(default=None),
):
    session_id = get_session_id(request) or getattr(request.state, "session_id", None)
    try:
        stored_file = file_service.get_file_for_session(require_live_session(request), file_id)
        chart_service.generate_chart(stored_file, chart_type, x_column=x_column or None, y_column=y_column or None)
        context = _panel_context(request, file_id, success_message="График построен и сохранен.")
    except FileReadError as exc:
        # Чужой/несуществующий файл или ошибка построения — панель с сообщением (200).
        _record_local_op("chart", session_id, "error")
        return _error_panel(request, str(exc))
    _record_local_op("chart", session_id, "ok")
    return templates.TemplateResponse("partials/result_panel.html", context)


@router.post("/actions/report/{file_id}")
async def report_action(request: Request, file_id: str):
    # session_id берётся внутри require_live_session в try: отказ истёкшей
    # сессии (HTTPException) выходит незакрытым — событие error не пишется (ревью #6).
    try:
        session_id = require_live_session(request)
        stored_file = file_service.get_file_for_session(session_id, file_id)
        preview_context = file_service.build_preview_context(stored_file)
        analysis = analysis_service.analyze(stored_file)
        artifacts = file_service.get_output_artifacts(file_id)

        chart_records = artifacts["charts"]
        if not chart_records:
            chart_records = chart_service.generate_default_charts(stored_file)
            artifacts = file_service.get_output_artifacts(file_id)

        report_service.generate_report(stored_file, analysis, chart_records[:3], preview_context)
        context = _panel_context(request, file_id, success_message="DOCX-отчет сформирован и готов к скачиванию.")
    except FileReadError as exc:
        _record_local_op("report", session_id, "error")
        return _error_panel(request, str(exc))
    _record_local_op("report", session_id, "ok")
    return templates.TemplateResponse("partials/result_panel.html", context)


@router.get("/storage/uploads/{saved_name}")
async def download_upload(request: Request, saved_name: str):
    session_id = require_live_session(request)
    not_found = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Файл не найден.")
    file_id, separator, _ = saved_name.partition("_")
    if not separator or not _FILE_ID_RE.fullmatch(file_id):
        raise not_found
    try:
        stored = file_service.get_file_for_session(session_id, file_id)
    except FileReadError as exc:
        raise not_found from exc

    candidate = (settings.upload_dir / saved_name).resolve()
    if saved_name != stored.saved_name or candidate.parent != settings.upload_dir.resolve() or not candidate.is_file():
        raise not_found

    return FileResponse(
        path=candidate,
        filename=stored.original_name,
        content_disposition_type="inline" if stored.kind == "image" else "attachment",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )


@router.get("/download/{artifact_name}")
@router.get("/storage/outputs/{artifact_name}")
async def download_artifact(request: Request, artifact_name: str):
    """Артефакт привязан к загрузке или к чату для Markdown-сводки."""
    session_id = require_live_session(request)
    not_found = HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Файл не найден.")
    inline = request.url.path.startswith("/storage/outputs/")
    if inline and not artifact_name.endswith(".png"):
        raise not_found

    output_dir = settings.output_dir.resolve()
    candidate = (settings.output_dir / artifact_name).resolve()
    if candidate.parent != output_dir or not candidate.is_file():
        raise not_found

    owner_id, separator, suffix = artifact_name.partition("__")
    if not separator or not _FILE_ID_RE.fullmatch(owner_id):
        raise not_found

    download_name = artifact_name
    try:
        if re.fullmatch(r"summary__[0-9]{14}\.md", suffix):
            from app.routes.pages import chat_service

            conversation = chat_service.get_conversation(owner_id)
            chat_service.ensure_session_owner(conversation, session_id)
        else:
            table = re.match(r"pdf-([0-9]{1,2})__", suffix)
            source_id = f"{owner_id}__pdf-{table.group(1)}" if table else owner_id
            source_file = file_service.get_file_for_session(session_id, source_id)
            _, download_name = file_service.artifact_display(source_file, artifact_name)
    except (FileReadError, ChatNotFoundError, ChatForbiddenError) as exc:
        raise not_found from exc

    return FileResponse(
        path=candidate,
        filename=download_name,
        content_disposition_type="inline" if inline else "attachment",
        headers={"Cache-Control": "private, no-store", "X-Content-Type-Options": "nosniff"},
    )
