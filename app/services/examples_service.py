"""Каталог демо-примеров (этап 6): три сценария с готовыми результатами.

Страницы примеров рендерятся из кэша (static/examples_cache/<slug>/result.json
+ PNG графиков), который собирает скрипт scripts/build_examples.py реальным
локальным пайплайном (analysis_service/chart_service/report_service) без
вызовов модели. Просмотр не касается демо-квоты: ни demo_sessions, ни reserve.

Тексты ответов ассистента («answers») приходят из файла ответов владельца (генерация
владельца на модели) и вшиваются тем же скриптом; пока их нет — страницы
показывают честный placeholder, не имитирующий ответ LLM.
"""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ExampleInfo:
    slug: str
    title: str
    blurb: str  # одна строка для карточки в правой колонке
    task: str  # описание задачи на странице примера
    file_name: str  # имя исходного файла (для скачивания)
    questions: tuple[str, ...]

    @property
    def folder(self) -> str:
        return f"demo_{self.slug}"


EXAMPLES: tuple[ExampleInfo, ...] = (
    ExampleInfo(
        slug="prodazhi",
        title="Анализ продаж",
        blurb="Excel: продажи интернет-магазина за 3 месяца",
        task=(
            "Интернет-магазин, выручка по товарам за три месяца 2026 года. "
            "Колонки: Месяц, Категория, Товар, Шт, Цена_₽, Сумма_₽. "
            "Задача: посмотреть динамику продаж, лидеров по выручке и распределение по категориям."
        ),
        file_name="prodazhi_2026.xlsx",
        questions=(
            "Как изменились продажи за три месяца? Какие категории растут?",
            "Кто лидеры продаж по выручке?",
            "Построй диаграмму выручки по категориям.",
        ),
    ),
    ExampleInfo(
        slug="rashody",
        title="Анализ расходов",
        blurb="CSV: расходы компании по статьям за полгода",
        task=(
            "Компания, ежемесячные расходы по статьям за 6 месяцев 2026 года. "
            "Колонки: Месяц, Статья, Сумма_₽. "
            "Задача: увидеть структуру расходов и статьи, которые растут быстрее всего."
        ),
        file_name="rashody_2026.csv",
        questions=(
            "Как распределяются расходы по статьям?",
            "Какие статьи растут быстрее всего?",
            "Построй диаграмму структуры расходов за последний месяц.",
        ),
    ),
    ExampleInfo(
        slug="opros",
        title="Опрос сотрудников",
        blurb="DOCX: анкета о препятствиях в работе",
        task=(
            "Анкета «Что мешает вам работать эффективнее?», октябрь 2026 года, ответы анонимные "
            "(12 текстовых ответов в документе). "
            "Задача: собрать частые темы и сформировать выводы для руководителя."
        ),
        file_name="opros_sotrudnikov.docx",
        questions=(
            "Какие проблемы чаще всего упоминают сотрудники?",
            "Сгруппируй предложения по темам.",
            "Сформируй выводы и рекомендации для руководителя.",
        ),
    ),
)

EXAMPLES_BY_SLUG = {example.slug: example for example in EXAMPLES}


def get_example(slug: str) -> ExampleInfo | None:
    return EXAMPLES_BY_SLUG.get(slug)


def example_catalog_view(example: ExampleInfo) -> dict[str, Any]:
    """Словарь для шаблонов: карточки в правой колонке и страницы примеров."""
    return {
        "slug": example.slug,
        "title": example.title,
        "blurb": example.blurb,
        "task": example.task,
        "file_name": example.file_name,
        "questions": list(example.questions),
        "detail_url": f"/examples/{example.slug}",
        "download_url": f"/examples/{example.slug}/download",
    }


def result_for_slug(slug: str, cache_dir: Path) -> dict[str, Any] | None:
    """Кэшированный результат примера (result.json) или None, если не собран."""
    example = get_example(slug)
    if example is None:
        return None
    result_path = cache_dir / example.folder / "result.json"
    try:
        return json.loads(result_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        logger.info("Кэш примера %s отсутствует или повреждён: %s", slug, result_path)
        return None


def source_file_path(example: ExampleInfo, examples_dir: Path) -> Path:
    return examples_dir / example.folder / example.file_name
