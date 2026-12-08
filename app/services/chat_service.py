from __future__ import annotations

import json
import logging
import re
import time
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from typing import Any
from uuid import uuid4

import anyio
from fastapi import UploadFile

from app.core.config import Settings, demo_limit_text, get_settings
from app.core.demo_gate import (
    DEMO_DOCUMENT_TEXT,
    REQUEST_TOO_LARGE_TEXT,
    SERVER_BUSY_TEXT,
    SERVICE_BUDGET_MONTH_TEXT,
    SERVICE_BUDGET_TEXT,
    SERVICE_CLOSED_TEXT,
    SESSION_EXPIRED_TEXT,
    ai_kill_switch_active,
    demo_quota_context,
    free_access_context,
    is_demo_owner,
    paid_ops_allowed,
)
from app.core.store import Store, get_store
from app.core.view_format import RU_CHART
from app.services.ai_service import (
    AIPlan,
    AIService,
    AIServiceConfigurationError,
    AIServiceRequestError,
    normalize_chart_type,
)
from app.services.analysis_service import AnalysisService
from app.services.analytics_service import record_event
from app.services.chart_service import ChartService
from app.services.export_service import ExportService
from app.services.examples_service import EXAMPLES, example_catalog_view
from app.services.file_service import FileService, FileServiceError, StoredFile
from app.services.report_service import ReportService


from app.services.yandex_service import YandexAIService

logger = logging.getLogger(__name__)

CHAT_WELCOME_TEXT = (
    "Я ИИ-ассистент по данным. Рядом с полем ввода можно выбрать GPT (OpenAI) или Яндекс (YandexGPT). "
    "Отправьте сообщение, загрузите таблицу, PDF, DOCX или изображение. "
    "Я могу проанализировать данные, построить график и сохранить отчёт. Для изображений выберите GPT."
)


class ChatNotFoundError(FileNotFoundError):
    """Raised when a chat transcript does not exist."""


class ChatForbiddenError(PermissionError):
    """Raised when the chat belongs to another (or no) session."""


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


def _time_label(iso_value: str) -> str:
    return datetime.fromisoformat(iso_value).astimezone(UTC).strftime("%H:%M UTC")


class ChatService:
    def __init__(
        self,
        file_service: FileService,
        analysis_service: AnalysisService,
        chart_service: ChartService,
        report_service: ReportService,
        export_service: ExportService,
        ai_service: AIService,
        settings: Settings | None = None,
        store: Store | None = None,
    ) -> None:
        self.file_service = file_service
        self.analysis_service = analysis_service
        self.chart_service = chart_service
        self.report_service = report_service
        self.export_service = export_service
        self.ai_service = ai_service
        self.settings = settings or get_settings()
        self.store = store or get_store()
        self.chat_dir = self.settings.storage_dir / "chats"

    def ensure_storage(self) -> None:
        self.chat_dir.mkdir(parents=True, exist_ok=True)

    def create_conversation(self, session_id: str | None = None) -> dict[str, Any]:
        self.ensure_storage()
        conversation = self.draft_conversation()
        conversation["conversation_id"] = uuid4().hex
        conversation["session_id"] = session_id
        self._save_conversation(conversation)
        return conversation

    def draft_conversation(self) -> dict[str, Any]:
        """Build a chat preview without creating a stored conversation."""
        created_at = _utc_now()
        return {
            "conversation_id": None,
            "session_id": None,
            "title": "AI Data Chat",
            "created_at": created_at,
            "updated_at": created_at,
            "active_file_id": None,
            "files": [],
            "messages": [self._new_message("assistant", CHAT_WELCOME_TEXT)],
        }

    def get_conversation(self, conversation_id: str) -> dict[str, Any]:
        self.ensure_storage()
        path = self._chat_path(conversation_id)
        if not path.exists():
            raise ChatNotFoundError(f"Chat {conversation_id} not found.")
        return json.loads(path.read_text(encoding="utf-8"))

    def ensure_session_owner(self, conversation: dict[str, Any], session_id: str | None) -> None:
        """Чат доступен только владеющей сессии; legacy-чаты (без session_id) закрыты."""
        if not session_id or conversation.get("session_id") != session_id:
            raise ChatForbiddenError("Чат доступен только в вашей сессии.")

    async def process_turn(
        self,
        conversation_id: str,
        message_text: str,
        upload: UploadFile | None = None,
        *,
        session_id: str | None = None,
        visitor_id: str | None = None,
        analytics_goals: list[str] | None = None,
        pdf_page: str = "",
        model_provider: str = "openai",
    ) -> dict[str, Any]:
        conversation = self.get_conversation(conversation_id)
        self.ensure_session_owner(conversation, session_id)
        if model_provider not in {"openai", "yandex"}:
            conversation["messages"].append(self._new_message("assistant", "Выберите GPT или Яндекс."))
            return self._persist(conversation)
        conversation["model_provider"] = model_provider
        # Этап 4 (ревью #6): kill-кран — самое начало цепочки платной обработки,
        # до проверок токенов/одновременности; лендинг и статика не затронуты.
        # Ревью (раунд 3 #7): отказ пишется ПАРОЙ (user-сообщение + ответ) —
        # в истории не остаётся «ответа без вопроса».
        if ai_kill_switch_active():
            # Этап 5: активный kill-кран — бюджетное событие scope='kill'
            # (enum-цель, без данных запроса).
            record_event(self.store, "demo", "budget_block",
                         visitor_id=visitor_id, session_id=session_id, meta={"scope": "kill"})
            if (message_text or "").strip():
                conversation["messages"].append(
                    self._new_message("user", message_text.strip())
                )
            conversation["messages"].append(self._new_message("assistant", SERVICE_CLOSED_TEXT))
            return self._persist(conversation)
        # Этап 3: истёкшая демо-сессия закрывает и чат, и загрузку;
        # лимиты не возобновляются (сообщение — вместо продолжения обработки).
        if session_id and self.store.is_session_expired(session_id) and not is_demo_owner(visitor_id):
            conversation["messages"].append(self._new_message("assistant", SESSION_EXPIRED_TEXT))
            return self._persist(conversation)

        text = (message_text or "").strip()
        uploaded_file: StoredFile | None = None
        user_attachments: list[dict[str, Any]] = []

        if upload and upload.filename:
            try:
                uploaded_file = await self.file_service.save_upload(upload, session_id=session_id, pdf_page=pdf_page)
            except FileServiceError as exc:
                if text:
                    conversation["messages"].append(self._new_message("user", text))
                conversation["messages"].append(
                    self._new_message("assistant", f"Не удалось обработать загрузку: {exc}")
                )
                return self._persist(conversation)

            # Документ-кворум: валидация уже прошла, резерв — после неё, поэтому
            # ошибка валидации/загрузки не расходует кворум.
            verdict = self._ensure_document_slot(visitor_id, session_id, uploaded_file)
            if verdict not in ("ok", "created"):
                self._discard_stored_file(uploaded_file)
                # Этап 5 (ревью #7): отказ по документ-кворуму — событие исчерпания
                # ('refused'); fail-closed/истечение — не исчерпание, событие не пишем.
                if verdict == "refused":
                    self._queue_events(conversation, [{
                        "category": "demo", "name": "limit_exhausted",
                        "visitor_id": visitor_id, "session_id": session_id,
                        "meta": {"scope": "documents"},
                    }])
                text_by_verdict = {
                    "closed": SERVICE_CLOSED_TEXT,
                    "expired": SESSION_EXPIRED_TEXT,
                }
                conversation["messages"].append(
                    self._new_message(
                        "assistant",
                        text_by_verdict.get(verdict, DEMO_DOCUMENT_TEXT),
                    )
                )
                return self._persist(conversation)

            # Этап 5 (ревью #8): воронка — события ставятся в очередь и пишутся
            # ТОЛЬКО после успешного persist чата (см. _save_conversation):
            # сбой хода не оставит ложное событие. kind — enum файла, никаких
            # имён файлов.
            pending_events = []
            if verdict == "created":
                pending_events.append({
                    "category": "demo", "name": "session_started",
                    "visitor_id": visitor_id, "session_id": session_id, "meta": None,
                })
            pending_events.append({
                "category": "demo", "name": "document_uploaded",
                "visitor_id": visitor_id, "session_id": session_id,
                "meta": {"kind": uploaded_file.kind},
            })
            self._queue_events(conversation, pending_events)
            if analytics_goals is not None:
                analytics_goals.append("file_uploaded")

            conversation["files"] = self._upsert_file_record(conversation.get("files", []), uploaded_file)
            conversation["active_file_id"] = uploaded_file.file_id
            user_attachments.append(self._file_chip(uploaded_file))

        if not text and not user_attachments:
            conversation["messages"].append(
                self._new_message("assistant", "Сообщение пустое. Напишите запрос или прикрепите файл.")
            )
            return self._persist(conversation)

        user_text = text or "Загрузил файл для обработки."
        conversation["messages"].append(self._new_message("user", user_text, attachments=user_attachments))

        # Ревью (GLM #5): локальная подготовка контекста (preview/анализ) — ДО
        # резерва кворума: если там падает наш код, попытка не списывается.
        active_file = uploaded_file or self._get_active_file(conversation)
        raw_preview_context = self.file_service.build_preview_context(active_file) if active_file else None
        prefetched_analysis: dict[str, Any] | None = None
        if active_file:
            active_file_context, prefetched_analysis = self._build_ai_file_context(active_file, raw_preview_context)
        else:
            active_file_context = None

        if uploaded_file and uploaded_file.pdf_table and (not text or uploaded_file.pdf_extra_tables):
            views = self.file_service.pdf_table_views(uploaded_file)
            for index, view in enumerate(views):
                first = index == 0
                preview = raw_preview_context if first else self.file_service.build_preview_context(view)
                metrics = prefetched_analysis if first else await anyio.to_thread.run_sync(self.analysis_service.analyze, view)
                number = view.pdf_table.get("number", 1)
                description = ("Таблица из PDF загружена. Базовые метрики рассчитаны без обращения к ИИ."
                               if len(views) == 1 else
                               f"Таблица {number} из PDF (стр. {view.pdf_table['page']}). Базовые метрики рассчитаны без обращения к ИИ.")
                if first and uploaded_file.pdf_warnings:
                    description += "\n" + "\n".join(uploaded_file.pdf_warnings)
                message = self._new_message("assistant", description)
                if first:
                    self._attach_uploaded_file(message, view, preview)
                else:
                    message["preview"] = self._compact_preview(preview)
                message["analysis"] = self._compact_analysis(metrics)
                if preview["numeric_columns"]:
                    # Большие PDF не заставляют весь чат ждать десятки графиков: для
                    # остальных таблиц те же графики доступны в полном предпросмотре.
                    if first:
                        charts = await anyio.to_thread.run_sync(self.chart_service.generate_default_charts, view)
                        message["attachments"].extend(self._artifact_chip(chart, "chart") for chart in charts)
                    else:
                        message["pdf_charts_on_preview"] = True
                message["local_pdf_import"] = True
                conversation["messages"].append(message)
            if not text:
                return self._persist(conversation)

        selected_ai = self.ai_service
        if model_provider == "yandex":
            selected_ai = YandexAIService(self.settings)
            reason = None
            if not selected_ai.enabled:
                reason = "YandexGPT ещё не подключён на сервере. Выберите GPT или обратитесь к администратору."
            elif active_file and active_file.kind == "image":
                reason = "В этой версии YandexGPT обрабатывает текст и таблицы. Для изображения выберите GPT."
            if reason:
                message = self._new_message("assistant", reason)
                if uploaded_file:
                    self._attach_uploaded_file(message, uploaded_file, raw_preview_context)
                conversation["messages"].append(message)
                return self._persist(conversation)

        # Этап 4 (ревью GLM #8): входной payload собирается ОДИН раз на ход —
        # эвристика токенов и сам запрос используют один и тот же payload.
        ai_input_payload = self.ai_service.build_ai_input(
            conversation_messages=conversation.get("messages", []),
            user_text=user_text,
            active_file=active_file,
            active_file_context=active_file_context,
        )
        # Этап 4: валидация объёма запроса ДО резерва — это валидация, а не
        # квота: отказ не списывает ни слот, ни бюджет.
        if self._input_tokens_too_large(ai_input_payload):
            conversation["messages"].append(self._new_message("assistant", REQUEST_TOO_LARGE_TEXT))
            return self._persist(conversation)

        # Этап 4: параллельные вызовы модели (DEMO_MAX_CONCURRENT_AI). Захват
        # in-flight-слота строго до резерва квоты; освобождение — в finally
        # (обязателен при любом исходе, включая ранние return ниже).
        if not self.store.begin_ai_concurrent(self.settings.demo_max_concurrent_ai):
            conversation["messages"].append(self._new_message("assistant", SERVER_BUSY_TEXT))
            return self._persist(conversation)

        try:
            # Этап 3: квота ИИ — резерв строго ДО вызова модели (попытка = списание).
            quota_message = self._reserve_ai_turn_quota(session_id, visitor_id)
            if quota_message is not None:
                conversation["messages"].append(self._new_message("assistant", quota_message))
                return self._persist(conversation)

            # Ревью (раунд 3, п. 3): release только один раз за оборот — guard-флаг;
            # и п. 2: после успешного plan_response слот не возвращается.
            model_called = False
            released = False

            def _release_slot() -> None:
                nonlocal released
                if not released and session_id and visitor_id:
                    released = True
                    self.store.release_ai_request(visitor_id, session_id, demo_exempt=is_demo_owner(visitor_id))

            def _plan_in_thread() -> AIPlan:
                nonlocal model_called
                plan = (self._plan_and_record(ai_input_payload, visitor_id, session_id)
                        if model_provider == "openai"
                        else self._plan_and_record(ai_input_payload, visitor_id, session_id, selected_ai=selected_ai))
                # Ревью (раунд 3 #5): флаг устанавливается ВНУТРИ потока сразу
                # после успешного возврата модели — никакой сбой записи/обработки
                # ниже не «вернёт» слот: деньги уже потрачены.
                model_called = True
                return plan

            try:
                # Ревью #1: план_response синхронный (секунды): вызов идёт в
                # threadpool — event loop не блокируется, лендинг живёт, лимит
                # одновременных вызовов в проде достижим.
                plan = await anyio.to_thread.run_sync(_plan_in_thread)
            except AIServiceConfigurationError as exc:
                # Конфигурационный сбой ДО вызова API — это наш сбой, а не попытка
                # посетителя: списанный слот возвращаем (release_ai_request); строка
                # api_usage НЕ создаётся — модель не вызывалась.
                _release_slot()
                logger.warning("OpenAI is not configured: %s", exc)
                assistant_message = self._new_message(
                    "assistant",
                    f"OpenAI сейчас не настроен: {exc} Добавьте ключ в `.env`, и чат начнёт отвечать через модель.",
                )
                if uploaded_file:
                    self._attach_uploaded_file(assistant_message, uploaded_file, raw_preview_context)
                conversation["messages"].append(assistant_message)
                return self._persist(conversation)
            except AIServiceRequestError as exc:
                # Запрос к API ушёл (ревью GLM #1): слот НЕ возвращается, попытка
                # уже записана в api_usage (result='error') в thread.
                if model_provider == "yandex":
                    message = self._new_message("assistant", "YandexGPT не ответил. На GPT не переключал. Повторите запрос или выберите GPT вручную.")
                    if uploaded_file:
                        self._attach_uploaded_file(message, uploaded_file, raw_preview_context)
                    conversation["messages"].append(message)
                    return self._persist(conversation)
                logger.warning("OpenAI request failed, switching to local fallback: %s", exc)
                fallback_message = self._handle_local_prompt(conversation, user_text, active_file)
                fallback_message["text"] = (
                    "OpenAI временно недоступен, поэтому я выполнил резервный локальный сценарий.\n\n"
                    + fallback_message["text"]
                )
                if uploaded_file and not fallback_message.get("preview"):
                    self._attach_uploaded_file(fallback_message, uploaded_file, raw_preview_context)
                conversation["messages"].append(fallback_message)
                return self._persist(conversation)
            except Exception:
                # Ревью (GLM #5, раунд 3 п. 2): случайный сбой после резерва — слот
                # возвращается ТОЛЬКО до фактического вызова модели; после plan_response
                # расход понесён, исключение уходит наружу без возврата.
                # Ревью GLM #1: сбои ПОСЛЕ фактического вызова API (usage/парсинг)
                # не попадают сюда — ai_service маппит их в AIServiceRequestError
                # (запрос уже ушёл: без release, с записью api_usage). Сюда доходят
                # только pre-create сбои — release корректен.
                if not model_called:
                    _release_slot()
                raise

            # Модель ответила (model_called уже выставлен в потоке): сбои
            # _apply_actions/_persist не возмещают расход.
            assistant_message = self._new_message("assistant", plan.assistant_message)
            assistant_message["model_provider_label"] = "Яндекс" if model_provider == "yandex" else "GPT"
            if uploaded_file:
                self._attach_uploaded_file(assistant_message, uploaded_file, raw_preview_context)
            self._apply_actions(
                assistant_message=assistant_message,
                actions=plan.actions,
                conversation=conversation,
                active_file=active_file,
                preview_context=raw_preview_context,
                analysis_cache=prefetched_analysis,
            )
            if active_file and active_file.kind == "table" and prefetched_analysis and not assistant_message.get("analysis"):
                assistant_message["analysis"] = self._compact_analysis(prefetched_analysis)
            if assistant_message.get("analysis") and raw_preview_context and not assistant_message.get("preview"):
                assistant_message["preview"] = self._compact_preview(raw_preview_context)
            conversation["messages"].append(assistant_message)
            if analytics_goals is not None:
                analytics_goals.append("answer_received")
            return self._persist(conversation)
        finally:
            self.store.end_ai_concurrent()

    def _input_tokens_too_large(self, ai_input_payload: list[dict[str, Any]]) -> bool:
        """Этап 4: эвристическая оценка входных токенов до вызова API.

        DEMO_MAX_INPUT_TOKENS <= 0 — проверка выключена. Оценка — по готовому
        payload (ASCII /4, кириллица /2.5, base64-изображение /4 — ревью
        GLM #3, DS #2). История уже обрезана OPENAI_MAX_HISTORY_MESSAGES;
        контекст файла ограничен preview-контекстом, но тяжёлый документ
        или крупная картинка всё равно могут превысить лимит.
        """
        max_input_tokens = self.settings.demo_max_input_tokens
        if max_input_tokens <= 0:
            return False
        estimated = self.ai_service.estimate_input_tokens(payload=ai_input_payload)
        return estimated > max_input_tokens

    def _plan_and_record(
        self,
        ai_input_payload: list[dict[str, Any]],
        visitor_id: str,
        session_id: str,
        *,
        selected_ai=None,
    ) -> AIPlan:
        """Синхронная часть хода (выполняется в threadpool, ревью #1):
        вызов модели и запись usage/стоимости сразу — success или request-error.

        Ошибки: AIServiceConfigurationError пробрасывается (слот возвращает
        caller — это наш сбой ДО вызова API); AIServiceRequestError — запрос
        уже ушёл: попытка записана здесь, слот НЕ возвращается.
        """
        started_at = time.perf_counter()
        try:
            plan = (selected_ai or self.ai_service).plan_response(input_payload=ai_input_payload)
        except AIServiceRequestError as exc:
            # Попытка к API состоялась: строка api_usage; месячный стоп-кран
            # считает такие записи. Ревью (раунд 3 #2): usage известен — значит
            # сбой случился при разборе ответа (error_kind='parse_error') и
            # фактические токены/стоимость не теряются.
            input_tokens = getattr(exc, "input_tokens", None)
            output_tokens = getattr(exc, "output_tokens", None)
            error_kind = "parse_error" if input_tokens is not None else "request_error"
            self._record_ai_usage(
                visitor_id,
                session_id,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                duration_ms=int((time.perf_counter() - started_at) * 1000),
                result="error",
                error_kind=error_kind,
                selected_ai=selected_ai,
            )
            raise
        # Фактический usage/стоимость попытки — в api_usage и budget_counters.
        self._record_ai_usage(
            visitor_id,
            session_id,
            input_tokens=getattr(plan, "input_tokens", None),
            output_tokens=getattr(plan, "output_tokens", None),
            duration_ms=int((time.perf_counter() - started_at) * 1000),
            result="ok",
            selected_ai=selected_ai,
        )
        return plan

    def _record_ai_usage(
        self,
        visitor_id: str | None,
        session_id: str | None,
        *,
        input_tokens: int | None,
        output_tokens: int | None,
        duration_ms: int,
        result: str,
        error_kind: str | None = None,
        selected_ai=None,
    ) -> None:
        """Этап 4: строка api_usage + суммарная стоимость в budget_counters.

        Стоимость — по тарифам ProxyAPI из настроек (₽/1K фактического
        usage); при отсутствующем usage — None/NULL. Ошибка записи НЕ ломает
        ход посетителя, но логируется ERROR (ревью #4): месячный стоп-кран и
        учёт стоимости «глушатся» молча — это системный сбой, не рутина.
        """
        if not visitor_id or not session_id:
            return
        cost_amount: float | None = None
        cost_currency = self.settings.proxyapi_price_currency
        if isinstance(selected_ai, YandexAIService):
            price_in = self.settings.yandex_price_input_per_1k
            price_out = self.settings.yandex_price_output_per_1k
            cost_currency = "RUB"
        else:
            price_in = self.settings.proxyapi_price_input_per_1k
            price_out = self.settings.proxyapi_price_output_per_1k
        if input_tokens is not None and output_tokens is not None and price_in is not None and price_out is not None:
            cost_amount = round(
                input_tokens / 1000 * price_in + output_tokens / 1000 * price_out,
                6,
            )
        try:
            self.store.record_ai_usage(
                visitor_id=visitor_id,
                session_id=session_id,
                model=(selected_ai or self.ai_service).model_name,
                op_type="chat_plan",
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                cost_currency=cost_currency,
                cost_amount=cost_amount,
                duration_ms=duration_ms,
                result=result,
                error_kind=error_kind,
            )
        except Exception:
            logger.warning("Не удалось записать api_usage для сессии %s", session_id, exc_info=True)

    def _ensure_document_slot(
        self,
        visitor_id: str | None,
        session_id: str | None,
        uploaded_file: StoredFile,
    ) -> str:
        """Документ-кворум; без visitor_id (разобрать IP не удалось) — 'closed'
        (ревью #14: SERVICE_CLOSED-семантика, а не «лимит исчерпан»)."""
        if not visitor_id or not session_id:
            return "closed"
        if is_demo_owner(visitor_id):
            return "ok"
        return self.store.ensure_document_slot(
            visitor_id,
            session_id,
            ttl_hours=self.settings.demo_session_ttl_hours,
            max_documents=self.settings.demo_max_documents,
            document_id=uploaded_file.file_id,
        )

    def _reserve_ai_turn_quota(self, session_id: str | None, visitor_id: str | None) -> str | None:
        """Резерв запроса ИИ перед plan_response; текст отказа — если квоты нет.

        None — можно вызывать модель (слот списан). Конфигурационный fail-closed
        (секреты не заданы) не списывает ничего: операции отклоняются заранее.
        Проверки по порядку: kill-switch (AI_KILL_SWITCH) → fail-closed секретов
        → резерв в Store (сессия + суточный и месячный стоп-краны).
        """
        if ai_kill_switch_active():
            return SERVICE_CLOSED_TEXT
        if not paid_ops_allowed():
            return SERVICE_CLOSED_TEXT
        if not session_id or not visitor_id:
            return SERVICE_CLOSED_TEXT
        verdict = self.store.reserve_ai_request(
            visitor_id,
            session_id,
            limit=self.settings.demo_message_limit,
            ttl_hours=self.settings.demo_session_ttl_hours,
            daily_budget=self.settings.demo_model_daily_budget,
            monthly_budget=self.settings.demo_model_monthly_budget,
            demo_exempt=is_demo_owner(visitor_id),
        )
        # Этап 5: отказы воронки — enum-причины, без текстов запросов.
        if verdict == "limit":
            # Раунд 3 (п.2): ИИ-отказ — scope 'messages' (документный отказ
            # пишется при загрузке со scope 'documents'; воронка различает их).
            record_event(self.store, "demo", "limit_exhausted",
                         visitor_id=visitor_id, session_id=session_id,
                         meta={"scope": "messages"})
        elif verdict == "budget":
            record_event(self.store, "demo", "budget_block",
                         visitor_id=visitor_id, session_id=session_id, meta={"scope": "daily"})
        elif verdict == "budget_month":
            record_event(self.store, "demo", "budget_block",
                         visitor_id=visitor_id, session_id=session_id, meta={"scope": "monthly"})
        if verdict == "ok":
            return None
        if verdict == "expired":
            return SESSION_EXPIRED_TEXT
        if verdict == "budget":
            return SERVICE_BUDGET_TEXT
        if verdict == "budget_month":
            return SERVICE_BUDGET_MONTH_TEXT
        return demo_limit_text()

    def activate_file(
        self,
        conversation_id: str,
        file_id: str,
        *,
        session_id: str | None = None,
    ) -> dict[str, Any]:
        conversation = self.get_conversation(conversation_id)
        self.ensure_session_owner(conversation, session_id)
        parent_id = file_id.split("__pdf-", 1)[0]
        file_record = next((item for item in conversation.get("files", []) if item["file_id"] == parent_id), None)
        view = None
        if file_record and parent_id != file_id:
            try:
                view = self.file_service.get_file_for_session(session_id, file_id)
            except FileServiceError:
                file_record = None
        if not file_record:
            conversation["messages"].append(
                self._new_message("assistant", "Не нашёл этот файл в текущем чате.")
            )
            return self._persist(conversation)

        conversation["active_file_id"] = file_id
        conversation["messages"].append(
            self._new_message(
                "assistant",
                (f"Выбрана таблица {view.pdf_table['number']} из PDF. Новые запросы будут по ней." if view else
                 f"Сделал активным файл «{file_record['original_name']}». Теперь новые AI-запросы будут применяться к нему."),
            )
        )
        return self._persist(conversation)

    def _discard_stored_file(self, stored_file: StoredFile) -> None:
        """Кворум не выдан — сохранённый после валидации файл не оставляем."""
        try:
            stored_file.path.unlink(missing_ok=True)
            (self.settings.upload_dir / f"{stored_file.file_id}.json").unlink(missing_ok=True)
            logger.info("Загрузка %s отклонена кворумом демо-доступа (файл удалён).", stored_file.file_id)
        except OSError:
            logger.warning("Не удалось удалить отклонённую загрузку %s", stored_file.file_id, exc_info=True)

    def build_page_context(
        self,
        request: Any,
        conversation: dict[str, Any],
        *,
        session_id: str | None = None,
        visitor_id: str | None = None,
    ) -> dict[str, Any]:
        active_preview = None
        active_file_id = conversation.get("active_file_id")
        if active_file_id:
            try:
                active_preview = self.file_service.build_preview_context(self.file_service.get_file(active_file_id))
            except FileServiceError:
                active_preview = None

        files = [{**item, "is_active": item["file_id"] == (active_file_id or "").split("__pdf-", 1)[0]} for item in reversed(conversation.get("files", []))]
        context = {
            "request": request,
            "page_title": "AI Data Assistant",
            "conversation": conversation,
            "messages": conversation.get("messages", []),
            "welcome_text": CHAT_WELCOME_TEXT,
            "active_preview": active_preview,
            "files": files,
            "saved_artifacts": self._collect_saved_artifacts(conversation),
            "ai_enabled": self.ai_service.enabled,
            "ai_model": self.ai_service.model_name,
            "model_provider": conversation.get("model_provider", "openai"),
            "demo_owner": is_demo_owner(visitor_id),
        }
        # Этап 3: бейдж «Осталось запросов: N из 5» в шапке чата.
        context.update(
            demo_quota_context(
                self.store,
                session_id,
                visitor_id,
                self.settings.demo_message_limit,
            )
        )
        # Этап 6: блок «Бесплатный доступ» — только серверные данные; каталог
        # примеров для правой колонки (страницы примеров живут на /examples).
        context["free_access"] = free_access_context(
            self.store,
            session_id,
            visitor_id,
            self.settings.demo_message_limit,
            self.settings.demo_max_documents,
        )
        context["examples"] = [example_catalog_view(example) for example in EXAMPLES]
        return context

    def _apply_actions(
        self,
        *,
        assistant_message: dict[str, Any],
        actions: list[dict[str, Any]],
        conversation: dict[str, Any],
        active_file: StoredFile | None,
        preview_context: dict[str, Any] | None,
        analysis_cache: dict[str, Any] | None = None,
    ) -> None:
        if not active_file:
            return

        notes: list[str] = []
        # analysis_cache может прийти уже заполненным из _build_ai_file_context —
        # тогда повторно анализ не считаем (устраняет дубль чтения .docx).
        preview_cache = preview_context

        for action in actions:
            action_type = action["type"]
            try:
                if action_type == "preview":
                    if preview_cache:
                        assistant_message["preview"] = self._compact_preview(preview_cache)
                elif action_type == "analyze":
                    if analysis_cache is None:
                        analysis_cache = self.analysis_service.analyze(active_file)
                    assistant_message["analysis"] = self._compact_analysis(analysis_cache)
                elif action_type == "generate_chart":
                    chart = self.chart_service.generate_chart(
                        active_file,
                        action.get("chart_type", "bar"),
                        x_column=action.get("x_column"),
                        y_column=action.get("y_column"),
                    )
                    assistant_message["attachments"].append(self._artifact_chip(chart, "chart"))
                elif action_type == "generate_report":
                    if preview_cache is None:
                        preview_cache = self.file_service.build_preview_context(active_file)
                    if analysis_cache is None:
                        analysis_cache = self.analysis_service.analyze(active_file)
                    chart_records = self.file_service.get_output_artifacts(active_file.file_id)["charts"]
                    # Графики строятся только по табличным данным; для документа отчёт идёт без них.
                    if not chart_records and active_file.kind != "document":
                        self.chart_service.generate_default_charts(active_file)
                        chart_records = self.file_service.get_output_artifacts(active_file.file_id)["charts"]
                    report = self.report_service.generate_report(
                        active_file,
                        analysis_cache,
                        chart_records[:3],
                        preview_cache,
                        ai_text=assistant_message.get("text") if assistant_message.get("model_provider_label") else None,
                        ai_label=assistant_message.get("model_provider_label"),
                    )
                    assistant_message["attachments"].append(self._artifact_chip(report, "report"))
                elif action_type == "save_summary":
                    if analysis_cache is None:
                        analysis_cache = self.analysis_service.analyze(active_file)
                    charts = self.file_service.get_output_artifacts(active_file.file_id)["charts"]
                    export_record = self.export_service.generate_markdown_summary(
                        conversation["conversation_id"],
                        [*conversation.get("messages", []), assistant_message],
                        stored_file=active_file,
                        analysis=analysis_cache,
                        charts=charts[:3],
                    )
                    assistant_message["attachments"].append(self._artifact_chip(export_record, "export"))
                    # Этап 5: локальная операция экспорта (в чате это save_summary).
                    record_event(self.store, "local_op", "export",
                                 session_id=conversation.get("session_id"),
                                 meta={"op": "export", "status": "ok"})
            except FileServiceError as exc:
                notes.append(f"Не удалось выполнить действие `{action_type}`: {exc}")
                if action_type == "save_summary":
                    record_event(self.store, "local_op", "export",
                                 session_id=conversation.get("session_id"),
                                 meta={"op": "export", "status": "error"})

        if notes:
            assistant_message["text"] = assistant_message["text"].rstrip() + "\n\n" + "\n".join(notes)

    def _attach_uploaded_file(
        self,
        assistant_message: dict[str, Any],
        stored_file: StoredFile,
        preview_context: dict[str, Any] | None,
    ) -> None:
        assistant_message["attachments"].append(self._stored_file_attachment(stored_file))
        if preview_context:
            assistant_message["preview"] = self._compact_preview(preview_context)

    def _build_ai_file_context(
        self,
        stored_file: StoredFile | None,
        preview_context: dict[str, Any] | None = None,
    ) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
        """Возвращает (context_for_ai, full_analysis).

        full_analysis переиспользуется в _apply_actions, чтобы не считать
        анализ дважды за один оборот (был дубль «Completed ... analysis»).
        Для изображений анализа здесь нет — возвращаем None, он посчитается
        один раз уже в _apply_actions.
        """
        if not stored_file:
            return None, None

        # Переиспользуем уже построенный preview, чтобы не читать файл дважды.
        preview = preview_context or self.file_service.build_preview_context(stored_file)
        context: dict[str, Any] = {
            "file_id": stored_file.file_id,
            "original_name": stored_file.original_name,
            "kind": stored_file.kind,
            "created_at": stored_file.created_at,
        }

        if preview["kind"] == "table":
            context.update(
                {
                    "preview_kind": "table",
                    "row_count": preview["row_count"],
                    "column_count": preview["column_count"],
                    "headers": preview["table_headers"][:10],
                    "rows": preview["table_rows"][:6],
                    "columns": preview["columns"][:10],
                    "numeric_columns": preview["numeric_columns"][:10],
                    "dimension_columns": preview["dimension_columns"][:10],
                }
            )
            analysis = self.analysis_service.analyze(stored_file)
            context["analysis_summary"] = analysis["summary"]
            context["analysis_stats"] = analysis["stats"][:6]
            context["insights"] = analysis["insights"][:5]
            return context, analysis

        if preview["kind"] == "document":
            context.update(
                {
                    "preview_kind": "document",
                    "paragraph_count": preview["paragraph_count"],
                    "table_count": preview["table_count"],
                    "word_count": preview["word_count"],
                    "paragraphs": preview["paragraphs"][:25],
                    "text_excerpt": preview["text_excerpt"],
                    "tables": preview["tables"][:2],
                }
            )
            analysis = self.analysis_service.analyze(stored_file)
            context["analysis_summary"] = analysis["summary"]
            context["insights"] = analysis["insights"][:5]
            return context, analysis

        context.update(
            {
                "preview_kind": "image",
                "width": preview["image_width"],
                "height": preview["image_height"],
                "mode": preview["image_mode"],
                "format": preview["image_format"],
                "channel_means": preview["channel_means"],
                "storage_url": preview["storage_url"],
            }
        )
        return context, None

    def _handle_local_prompt(
        self,
        conversation: dict[str, Any],
        text: str,
        active_file: StoredFile | None,
    ) -> dict[str, Any]:
        normalized = text.lower()
        action = self._detect_action(normalized)

        if action == "help":
            if not active_file:
                return self._new_message(
                    "assistant",
                    "Пока нет активного файла. Загрузите CSV, Excel, JSON, документ DOCX или изображение. После этого можно попросить анализ, график, отчёт или сохранение в файл.",
                )

            return self._new_message(
                "assistant",
                "Для активного файла могу показать предпросмотр, собрать анализ, построить гистограмму, "
                "столбчатую или линейную диаграмму, сделать DOCX-отчёт и сохранить краткую markdown-сводку. "
                "Для документов доступны анализ, отчёт и сводка (графики — только по таблицам). "
                "Для выбора колонок напишите, например: `Построй линейный график x: date y: revenue`.",
            )

        if not active_file:
            return self._new_message(
                "assistant",
                "Сначала нужен файл, документ или изображение. После загрузки я смогу строить графики и сохранять результаты.",
            )

        if action == "preview":
            preview = self.file_service.build_preview_context(active_file)
            return self._new_message(
                "assistant",
                f"Показываю текущий файл «{active_file.original_name}».",
                preview=self._compact_preview(preview),
            )

        if action == "analyze":
            analysis = self.analysis_service.analyze(active_file)
            return self._new_message(
                "assistant",
                self._analysis_message_text(active_file, analysis),
                analysis=self._compact_analysis(analysis),
            )

        if action == "chart":
            try:
                chart_type = self._detect_chart_type(normalized)
                x_column, y_column = self._extract_chart_columns(text)
                chart = self.chart_service.generate_chart(
                    active_file,
                    chart_type,
                    x_column=x_column,
                    y_column=y_column,
                )
            except FileServiceError as exc:
                return self._new_message("assistant", f"Не удалось построить график: {exc}")

            return self._new_message(
                "assistant",
                f"Готово: построил {RU_CHART[chart_type]} для файла «{active_file.original_name}» и сохранил его на сервере.",
                attachments=[self._artifact_chip(chart, "chart")],
            )

        if action == "report":
            try:
                preview = self.file_service.build_preview_context(active_file)
                analysis = self.analysis_service.analyze(active_file)
                chart_records = self.file_service.get_output_artifacts(active_file.file_id)["charts"]
                if not chart_records and active_file.kind != "document":
                    self.chart_service.generate_default_charts(active_file)
                    chart_records = self.file_service.get_output_artifacts(active_file.file_id)["charts"]
                report = self.report_service.generate_report(active_file, analysis, chart_records[:3], preview)
            except FileServiceError as exc:
                return self._new_message("assistant", f"Не удалось собрать отчёт: {exc}")

            return self._new_message(
                "assistant",
                f"DOCX-отчёт для файла «{active_file.original_name}» готов. Его можно открыть или скачать.",
                attachments=[self._artifact_chip(report, "report")],
            )

        analysis = self.analysis_service.analyze(active_file)
        charts = self.file_service.get_output_artifacts(active_file.file_id)["charts"]
        export_record = self.export_service.generate_markdown_summary(
            conversation["conversation_id"],
            conversation.get("messages", []),
            stored_file=active_file,
            analysis=analysis,
            charts=charts[:3],
        )
        return self._new_message(
            "assistant",
            "Сохранил краткую сводку в markdown-файл. Туда вошли ключевые выводы, параметры файла и последние сообщения чата.",
            attachments=[self._artifact_chip(export_record, "export")],
        )

    def _new_message(
        self,
        role: str,
        text: str,
        attachments: list[dict[str, Any]] | None = None,
        preview: dict[str, Any] | None = None,
        analysis: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        created_at = _utc_now()
        return {
            "message_id": uuid4().hex,
            "role": role,
            "text": text,
            "created_at": created_at,
            "time_label": _time_label(created_at),
            "attachments": attachments or [],
            "preview": preview,
            "analysis": analysis,
        }

    def _persist(self, conversation: dict[str, Any]) -> dict[str, Any]:
        conversation["updated_at"] = _utc_now()
        self._save_conversation(conversation)
        return conversation

    def _queue_events(self, conversation: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """Этап 5 (ревью #8): события ставятся в отложенную очередь разговора и
        реально пишутся в events ТОЛЬКО ПОСЛЕ успешного persist (первый вызов
        _save_conversation после постановки) — сбой хода до persist не оставит
        ложных событий в аналитике."""
        conversation["_pending_events"] = list(conversation.get("_pending_events", [])) + events

    def _save_conversation(self, conversation: dict[str, Any]) -> None:
        pending_events = conversation.pop("_pending_events", None) or []
        self._chat_path(conversation["conversation_id"]).write_text(
            json.dumps(conversation, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        for event in pending_events:
            if isinstance(event, dict):
                record_event(
                    self.store,
                    str(event.get("category", "")),
                    str(event.get("name", "")),
                    visitor_id=event.get("visitor_id"),
                    session_id=event.get("session_id"),
                    meta=event.get("meta"),
                )

    def _chat_path(self, conversation_id: str) -> Path:
        return self.chat_dir / f"{conversation_id}.json"

    def _get_active_file(self, conversation: dict[str, Any]) -> StoredFile | None:
        file_id = conversation.get("active_file_id")
        if not file_id:
            return None
        try:
            return self.file_service.get_file(file_id)
        except FileServiceError:
            return None

    def _upsert_file_record(self, records: list[dict[str, Any]], stored_file: StoredFile) -> list[dict[str, Any]]:
        filtered = [item for item in records if item.get("file_id") != stored_file.file_id]
        filtered.append(
            {
                "file_id": stored_file.file_id,
                "original_name": stored_file.original_name,
                "kind": stored_file.kind,
                "created_at": stored_file.created_at,
                "time_label": _time_label(stored_file.created_at),
                "size_kb": round(stored_file.size_bytes / 1024, 2),
                "storage_url": f"/storage/{stored_file.relative_path}",
            }
        )
        return filtered

    def _file_chip(self, stored_file: StoredFile) -> dict[str, Any]:
        from app.core.view_format import RU_KIND

        return {
            "title": "Вложение",
            "kind": "file",
            "name": stored_file.original_name,
            "description": f"{RU_KIND.get(stored_file.kind, stored_file.kind)} · {round(stored_file.size_bytes / 1024, 2)} KB",
        }

    def _stored_file_attachment(self, stored_file: StoredFile) -> dict[str, Any]:
        payload = self._file_chip(stored_file)
        payload.update(
            {
                "download_url": f"/storage/{stored_file.relative_path}",
                "storage_url": f"/storage/{stored_file.relative_path}",
                "preview_url": f"/storage/{stored_file.relative_path}",
            }
        )
        return payload

    def _artifact_chip(self, artifact: dict[str, Any], kind: str) -> dict[str, Any]:
        return {
            "title": artifact.get("title", artifact.get("file_name", "Файл")),
            "kind": kind,
            "name": artifact.get("display_name", artifact["file_name"]),
            "display_name": artifact.get("display_name"),
            "description": artifact.get("description", ""),
            "storage_url": artifact.get("storage_url"),
            "download_url": artifact.get("download_url"),
            "preview_url": artifact.get("storage_url") if kind == "chart" else None,
        }

    def _compact_preview(self, preview: dict[str, Any]) -> dict[str, Any]:
        if preview["kind"] == "table":
            return {
                "kind": "table",
                "headers": preview["table_headers"][:6],
                "report_name": preview["file"].original_name + (f" — таблица {preview['pdf_table_number']}" if len(preview.get("pdf_table_choices", [])) > 1 else ""),
                **({"full_table_url": f"/preview/{preview['file'].file_id}",
                    "pdf_source_page": preview["pdf_source_page"], "pdf_view_id": preview["file"].file_id,
                    "pdf_table_number": preview["pdf_table_number"], "pdf_table_total": len(preview["pdf_table_choices"])}
                    if "pdf_source_page" in preview else {}),
                "rows": [row[:6] for row in preview["table_rows"][:6]],
                "meta": [
                    f"{preview['row_count']} строк",
                    f"{preview['column_count']} колонок",
                    f"{len(preview['numeric_columns'])} numeric",
                ],
            }
        if preview["kind"] == "document":
            return {
                "kind": "document",
                "paragraphs": preview["paragraphs"][:12],
                "meta": [
                    f"{preview['paragraph_count']} параграфов",
                    f"{preview['table_count']} таблиц",
                    f"{preview['word_count']} слов",
                ],
            }
        return {
            "kind": "image",
            "image_url": preview["storage_url"],
            "meta": [
                f"{preview['image_width']}x{preview['image_height']}",
                preview["image_mode"],
                preview["image_format"],
            ],
        }

    def _compact_analysis(self, analysis: dict[str, Any]) -> dict[str, Any]:
        return {
            "summary": analysis["summary"],
            "insights": analysis.get("insights", [])[:4],
            "stats": analysis.get("stats", [])[:6],
        }

    def _analysis_message_text(self, stored_file: StoredFile, analysis: dict[str, Any]) -> str:
        summary = analysis["summary"]
        return (
            f"Анализ для «{stored_file.original_name}» готов. "
            f"База: {summary['rows']} x {summary['columns']}, "
            f"числовых метрик: {summary['numeric_columns']}, "
            f"пропусков: {summary['missing_cells']}."
        )

    def _detect_action(self, normalized: str) -> str:
        if any(token in normalized for token in ("граф", "chart", "plot", "hist", "bar", "line", "диаграм")):
            return "chart"
        if any(token in normalized for token in ("отч", "report", "docx")):
            return "report"
        if any(token in normalized for token in ("сохран", "экспорт", "markdown", ".md", "txt")):
            return "save"
        if any(token in normalized for token in ("анализ", "проанализ", "статист", "summary", "свод")):
            return "analyze"
        if any(token in normalized for token in ("preview", "предпрос", "покажи", "просмотр")):
            return "preview"
        return "help"

    def _detect_chart_type(self, normalized: str) -> str:
        # Этап 6: русские названия графиков понимаются так же, как английские
        # (mapping в ai_service.CHART_TYPE_ALIASES); по умолчанию — столбчатая.
        return normalize_chart_type(normalized) or "bar"

    def _extract_chart_columns(self, text: str) -> tuple[str | None, str | None]:
        x_match = re.search(r"(?:x|x_column|ось x)\s*[:=]\s*[\"'«]?([^,\n;»\"]+)", text, flags=re.IGNORECASE)
        y_match = re.search(r"(?:y|y_column|ось y)\s*[:=]\s*[\"'«]?([^,\n;»\"]+)", text, flags=re.IGNORECASE)
        x_column = x_match.group(1).strip() if x_match else None
        y_column = y_match.group(1).strip() if y_match else None
        return x_column, y_column

    def _collect_saved_artifacts(self, conversation: dict[str, Any]) -> list[dict[str, Any]]:
        saved: list[dict[str, Any]] = []
        seen: set[str] = set()
        for message in reversed(conversation.get("messages", [])):
            for attachment in message.get("attachments", []):
                download_url = attachment.get("download_url")
                if not download_url or download_url in seen:
                    continue
                if attachment.get("kind") not in {"chart", "report", "export"}:
                    continue
                saved.append(attachment)
                seen.add(download_url)
        return saved
