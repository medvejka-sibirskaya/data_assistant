"""Единые Jinja-фильтры для русификации отображаемых надписей (этап 6).

Внутренние идентификаторы (kind: table|document|image, chart_type: line|bar|
histogram|pie|scatter, ключи статистики mean/median/std) остаются в данных
как есть — фильтры применяются только к надписям, которые показывает
пользователь в шаблонах.
"""
from __future__ import annotations

import html
import re
from typing import Any

from fastapi.templating import Jinja2Templates

from app.core.seo import (
    base_public_url,
    google_verification,
    page_is_public,
    yandex_metrika_id,
    yandex_verification,
)

# Внутренние kind файла → надпись.
RU_KIND = {
    "table": "таблица",
    "document": "документ",
    "image": "изображение",
}

# Внутренние chart_type → пользовательское название графика.
RU_CHART = {
    "histogram": "гистограмма",
    "line": "линейный график",
    "bar": "столбчатая диаграмма",
    "pie": "круговая диаграмма",
    "scatter": "точечная диаграмма",
}

# Заголовки столбцов таблицы статистики (внутренние ключи) → надписи.
RU_STAT_HEADER = {
    "column": "Колонка",
    "channel": "Канал",
    "term": "Термин",
    "theme": "Тема",
    "answers": "Ответы №",
    "mean": "Среднее",
    "median": "Медиана",
    "std": "Ст. отклонение",
    "min": "Минимум",
    "max": "Максимум",
    "count": "Сколько",
}


def _mapped(value: Any, mapping: dict[str, str]) -> str:
    key = str(value)
    return mapping.get(key, key)


def ru_kind(value: Any) -> str:
    return _mapped(value, RU_KIND)


def ru_chart(value: Any) -> str:
    return _mapped(value, RU_CHART)


def ru_stat_header(value: Any) -> str:
    return _mapped(value, RU_STAT_HEADER)


def tiny_md(value: Any) -> str:
    """Мини-разметка для выхлопных текстов: экранируем HTML, затем
    разрешённое оформление — **жирный**, переносы строк и маркеры «- ».
    """
    text = html.escape(str(value))
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    text = text.replace("\r\n", "\n")
    text = re.sub(r"(?m)^\s*-\s+", "• ", text)
    text = re.sub(r"(?m)^\s*(\d+)\.\s+", r"<em>\1.</em> ", text)
    return text.replace("\n", "<br>")


def make_templates(directory: str) -> Jinja2Templates:
    """Единая точка создания Jinja2Templates с фильтрами русификации."""
    templates = Jinja2Templates(directory=directory)
    templates.env.filters["ru_kind"] = ru_kind
    templates.env.filters["ru_chart"] = ru_chart
    templates.env.filters["ru_stat_header"] = ru_stat_header
    templates.env.filters["tiny_md"] = tiny_md
    # Этап 8: SEO-глобалы для партиалов (функции читают env на каждом
    # вызове — monkeypatch env в тестах работает без перезапуска приложения).
    templates.env.globals["base_public_url"] = base_public_url
    templates.env.globals["page_is_public"] = page_is_public
    templates.env.globals["yandex_metrika_id"] = yandex_metrika_id
    templates.env.globals["yandex_verification"] = yandex_verification
    templates.env.globals["google_verification"] = google_verification
    return templates
