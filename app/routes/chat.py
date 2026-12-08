from __future__ import annotations

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile, status

from app.core.demo_gate import get_visitor, require_live_session
from app.core.rules_ack import rules_ack_ok
from app.core.session_service import require_session
from app.routes.pages import chat_service, render_page, rules_refusal_page
from app.services.chat_service import ChatForbiddenError, ChatNotFoundError

router = APIRouter()


@router.post("/chat/{conversation_id}/message")
async def send_message(
    request: Request,
    conversation_id: str,
    message_text: str = Form(default=""),
    data_file: UploadFile | None = File(default=None),
    pdf_page: str = Form(default=""),
    model_provider: str = Form(default="openai"),
):
    # 27.11 (решение владельца): без серверно подтверждённых правил сообщения
    # не обрабатываются — отказ с памяткой в чате.
    if not rules_ack_ok(request):
        return rules_refusal_page(
            request,
            "Сначала ознакомьтесь с правилами использования сервиса — после принятия (кнопка «Ознакомлен») отправка сообщений станет доступна.",
        )
    session_id = require_session(request)
    visitor_id = get_visitor(request)
    goals: list[str] = []
    try:
        conversation = await chat_service.process_turn(
            conversation_id, message_text, data_file, session_id=session_id, visitor_id=visitor_id,
            analytics_goals=goals, pdf_page=pdf_page, model_provider=model_provider,
        )
    except ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Чат не найден.") from exc
    except ChatForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Чат доступен только в вашей сессии."
        ) from exc

    context = chat_service.build_page_context(request, conversation, session_id=session_id, visitor_id=visitor_id)
    context.update(session_page=True, chat_analytics=True, analytics_goals=goals)
    return render_page(request, "chat.html", "partials/chat_shell.html", context)


@router.post("/chat/{conversation_id}/activate/{file_id}")
async def activate_file(request: Request, conversation_id: str, file_id: str):
    # Ревью (#7): активация файла — локальная операция, после истечения блокируется.
    session_id = require_live_session(request)
    visitor_id = get_visitor(request)
    try:
        conversation = chat_service.activate_file(conversation_id, file_id, session_id=session_id)
    except ChatNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Чат не найден.") from exc
    except ChatForbiddenError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN, detail="Чат доступен только в вашей сессии."
        ) from exc

    context = chat_service.build_page_context(request, conversation, session_id=session_id, visitor_id=visitor_id)
    context["rules_locked"] = not rules_ack_ok(request)
    return render_page(request, "chat.html", "partials/chat_shell.html", context)
