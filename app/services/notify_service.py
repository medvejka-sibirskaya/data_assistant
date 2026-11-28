"""Уведомления о заявках (этап 7): Telegram sendMessage при успешной записи
в leads. Текст БЕЗ персональных данных: тип заявки, время UTC и пометка, что
контакт сохранён в базе заявок (сам контакт — только в leads, не в логи).

env TELEGRAM_BOT_TOKEN + TELEGRAM_LEAD_CHAT_ID: не заданы — уведомление
молча пропускается (INFO один раз на процесс). Сбой вызова — не ломает
поток посетителя: заявка уже сохранена, только WARNING. Выполняется ПОСЛЕ
ответа посетителю (FastAPI BackgroundTasks — ревью GLM-7 п.11: юзер
не ожидает Telegram; синхронный httpx внутри фоновой задачи).

Ключи читаются os.getenv при каждом вызове (не кэш): ключ в env добавляется
без перезапуска процесса.
"""
from __future__ import annotations

import logging
import os
from datetime import UTC, datetime

import httpx

logger = logging.getLogger(__name__)

_TELEGRAM_TIMEOUT_SECONDS = 5.0

# Человекочитаемые метки типов для уведомления (в логи/события — enum).
_TYPE_LABELS = {
    "extended": "расширенный доступ",
    "implementation": "индивидуальное внедрение",
}

_ENV_INFO_SHOWN = False


def _http_post(url: str, data: dict[str, str]):
    """Точка подмены в тестах (стаб httpx)."""
    return httpx.post(url, data=data, timeout=_TELEGRAM_TIMEOUT_SECONDS)


def send_lead_notification(lead_type: str) -> None:
    """SendMessage в Telegram; безопасно при любых вводных (не роняет заявку)."""
    global _ENV_INFO_SHOWN
    token = os.getenv("TELEGRAM_BOT_TOKEN", "")
    chat_id = os.getenv("TELEGRAM_LEAD_CHAT_ID", "")
    if not token or not chat_id:
        if not _ENV_INFO_SHOWN:
            _ENV_INFO_SHOWN = True
            logger.info(
                "TELEGRAM_BOT_TOKEN/TELEGRAM_LEAD_CHAT_ID не заданы — "
                "уведомления о заявках отключены."
            )
        return
    label = _TYPE_LABELS.get(lead_type, lead_type)
    stamp = datetime.now(UTC).strftime("%Y-%m-%d %H:%M UTC")
    # ПД только в leads: в тексте — тип, время и указание на базу заявок.
    text = (
        f"Новая заявка: {label} ({lead_type}).\n"
        f"Время: {stamp}.\n"
        f"Контакт сохранён в базе заявок."
    )
    try:
        response = _http_post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            data={"chat_id": chat_id, "text": text},
        )
        if getattr(response, "status_code", None) != 200:
            logger.warning(
                "Telegram sendMessage ответил %s — уведомление может не пройти.",
                getattr(response, "status_code", "?"),
            )
    except Exception:
        logger.warning(
            "Не удалось отправить Telegram-уведомление о заявке (заявка сохранена).",
            exc_info=True,
        )
