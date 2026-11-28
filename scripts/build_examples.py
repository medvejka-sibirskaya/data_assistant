"""Сборка демо-примеров (этап 6): синтетические файлы + кэшированные результаты.

Что делает (запуск из корня проекта): python scripts/build_examples.py
  1. Создаёт examples/demo_prodazhi/prodazhi_2026.xlsx,
     examples/demo_rashody/rashody_2026.csv, examples/demo_opros/opros_sotrudnikov.docx
     — данные РОВНО из спецификации владельца «ДАННЫЕ_ПРИМЕРОВ.md» (внешний файл, не в репозитории).
  2. Проверяет «Контроль целостности» спецификации (суммы, итоги, рост +80%).
  3. Прогоняет РЕАЛЬНЫЙ локальный пайплайн приложения (analysis_service,
     chart_service, report_service) на этих файлах — без вызовов модели.
  4. Пишет static/examples_cache/<slug>/ (PNG графиков, DOCX-отчёт, result.json).
     Кэш коммитится; результат.answеры (answers) — None, пока владелец не
     отдаст генерацию модели (файл ответов владельца); с --answers <файл> — вшивает
     тексты ответов (вербатим, плейсхолдеры [График: …] заменяются на пометку).

Опционально: python scripts/build_examples.py --answers <файл ответов владельца.md>
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))

import os

# Сборка живёт в ОТДЕЛЬНОМ временном хранилище: не трогаем реальный
# storage/uploads и storage/outputs приложения (и env, если он задан, — не
# переопределяет сборку).
os.environ["UPLOAD_DIR"] = str(PROJECT_ROOT / "storage" / "build_tmp" / "uploads")
os.environ["OUTPUT_DIR"] = str(PROJECT_ROOT / "storage" / "build_tmp" / "outputs")

import openpyxl
import pandas as pd
from docx import Document

from app.core.config import get_settings
from app.core.view_format import RU_CHART
from app.services.analysis_service import AnalysisService
from app.services.chart_service import ChartService
from app.services.file_service import FileService, StoredFile
from app.services.report_service import ReportService

HONESTY_NOTE = (
    "Демонстрационные результаты рассчитаны локальным движком AI Data Assistant на этом же файле; "
    "с подпиской/внедрением ответы генерирует модель по запросу."
)
ANSWER_PLACEHOLDER = None  # None = показать честный слот вместо ответа

# ---- Данные примера 1: продажи (36 строк, спецификация) ----
SALES_ROWS = [
    ("2026-07", "Электроника", "Умная колонка", 32, 2500, 80000),
    ("2026-07", "Электроника", "Фитнес-браслет", 15, 3900, 58500),
    ("2026-07", "Электроника", "Зарядное устройство", 40, 1200, 48000),
    ("2026-07", "Дом", "Набор посуды", 6, 3400, 20400),
    ("2026-07", "Дом", "Свеча декоративная", 60, 350, 21000),
    ("2026-07", "Дом", "Лампа настольная", 10, 1900, 19000),
    ("2026-07", "Одежда", "Футболка", 30, 1200, 36000),
    ("2026-07", "Одежда", "Худи", 12, 2900, 34800),
    ("2026-07", "Одежда", "Набор носков", 25, 600, 15000),
    ("2026-07", "Книги", "Книга «Продажи в малом бизнесе»", 14, 950, 13300),
    ("2026-07", "Книги", "Книга «Фантастика: сборник»", 20, 780, 15600),
    ("2026-07", "Книги", "Книга «Психология привычек»", 10, 850, 8500),
    ("2026-08", "Электроника", "Умная колонка", 38, 2500, 95000),
    ("2026-08", "Электроника", "Фитнес-браслет", 18, 3900, 70200),
    ("2026-08", "Электроника", "Зарядное устройство", 44, 1200, 52800),
    ("2026-08", "Дом", "Набор посуды", 7, 3400, 23800),
    ("2026-08", "Дом", "Свеча декоративная", 55, 350, 19250),
    ("2026-08", "Дом", "Лампа настольная", 12, 1900, 22800),
    ("2026-08", "Одежда", "Футболка", 28, 1200, 33600),
    ("2026-08", "Одежда", "Худи", 14, 2900, 40600),
    ("2026-08", "Одежда", "Набор носков", 22, 600, 13200),
    ("2026-08", "Книги", "Книга «Продажи в малом бизнесе»", 12, 950, 11400),
    ("2026-08", "Книги", "Книга «Фантастика: сборник»", 18, 780, 14040),
    ("2026-08", "Книги", "Книга «Психология привычек»", 9, 850, 7650),
    ("2026-09", "Электроника", "Умная колонка", 47, 2500, 117500),
    ("2026-09", "Электроника", "Фитнес-браслет", 22, 3900, 85800),
    ("2026-09", "Электроника", "Зарядное устройство", 50, 1200, 60000),
    ("2026-09", "Дом", "Набор посуды", 6, 3400, 20400),
    ("2026-09", "Дом", "Свеча декоративная", 62, 350, 21700),
    ("2026-09", "Дом", "Лампа настольная", 11, 1900, 20900),
    ("2026-09", "Одежда", "Футболка", 33, 1200, 39600),
    ("2026-09", "Одежда", "Худи", 15, 2900, 43500),
    ("2026-09", "Одежда", "Набор носков", 26, 600, 15600),
    ("2026-09", "Книги", "Книга «Продажи в малом бизнесе»", 15, 950, 14250),
    ("2026-09", "Книги", "Книга «Фантастика: сборник»", 22, 780, 17160),
    ("2026-09", "Книги", "Книга «Психология привычек»", 11, 850, 9350),
]

# ---- Данные примера 2: расходы (36 строк, спецификация) ----
EXPENSE_ROWS = [
    ("2026-06", "Аренда", 120000), ("2026-07", "Аренда", 120000), ("2026-08", "Аренда", 120000),
    ("2026-09", "Аренда", 120000), ("2026-10", "Аренда", 120000), ("2026-11", "Аренда", 120000),
    ("2026-06", "Зарплаты", 480000), ("2026-07", "Зарплаты", 480000), ("2026-08", "Зарплаты", 495000),
    ("2026-09", "Зарплаты", 495000), ("2026-10", "Зарплаты", 505000), ("2026-11", "Зарплаты", 505000),
    ("2026-06", "Маркетинг", 60000), ("2026-07", "Маркетинг", 85000), ("2026-08", "Маркетинг", 78000),
    ("2026-09", "Маркетинг", 95000), ("2026-10", "Маркетинг", 120000), ("2026-11", "Маркетинг", 108000),
    ("2026-06", "Логистика", 45000), ("2026-07", "Логистика", 52000), ("2026-08", "Логистика", 48000),
    ("2026-09", "Логистика", 56000), ("2026-10", "Логистика", 61000), ("2026-11", "Логистика", 64000),
    ("2026-06", "Софт и сервисы", 24000), ("2026-07", "Софт и сервисы", 24000), ("2026-08", "Софт и сервисы", 27000),
    ("2026-09", "Софт и сервисы", 27000), ("2026-10", "Софт и сервисы", 29500), ("2026-11", "Софт и сервисы", 29500),
    ("2026-06", "Прочее", 15000), ("2026-07", "Прочее", 18000), ("2026-08", "Прочее", 16000),
    ("2026-09", "Прочее", 21000), ("2026-10", "Прочее", 19000), ("2026-11", "Прочее", 22000),
]

# ---- Данные примера 3: опрос (12 ответов, спецификация) ----
SURVEY_ANSWERS = [
    "Основная проблема — задачи прилетают вечером без сроков, приходится сидеть до ночи. Хочется, чтобы дедлайны ставили заранее",
    "Нечёткие приоритеты: одновременно горят три проекта, непонятно, что делать в первую очередь",
    "Статусы проектов нигде не видны — каждый день уточняю у коллег в переписке, у нас что с задачей",
    "Отпуска планируются вручную в таблице, дважды за год пересекались отпуска всей команды",
    "Не хватает времени на обучение: новые инструменты осваиваю в личное время",
    "Работы по-хорошему на полтора человека, переработки по вечерам стали нормой",
    "Заявки на отпуск обрабатываются долго, руководитель узнаёт об одобрении задним числом",
    "Проектные статусы выясняются на планёрках, можно было бы автоматизировать дашбордом",
    "Хочется курс по анализу данных — задачи приходят, а инструментов не показали",
    "Старый принтер часто заминается, тратим время",
    "Дедлайны сдвигаются в последний момент, из-за этого ломаются планы всей команды",
    "Обучение бы организовать: раз в квартал вебинар или подборку материалов",
]

# Ключевые слова тем опроса (локальный честный подсчёт; группы согласованы
# со спецификацией и файлом ответов: 1,2,6,11 — дедлайны/переработки и т.д.).
SURVEY_THEMES = [
    ("Дедлайны, приоритеты и переработки", ["дедлайн", "срок", "вечер", "приоритет", "переработ", "ноч"]),
    ("Обучение", ["обучени", "курс", "вебинар", "инструмент"]),
    ("Статусы проектов", ["статус", "переписк", "планёрк", "планерк"]),
    ("Отпускной процесс", ["отпуск"]),
    ("Оргтехника", ["принтер"]),
]


def _sales_integrity_check() -> None:
    """Контроль целостности спецификации: сумма = Шт × Цена, итоги, лидер."""
    for row in SALES_ROWS:
        _month, _category, _product, qty, price, amount = row
        assert qty * price == amount, f"Строка продаж не сходится: {row}"
    frame = pd.DataFrame(SALES_ROWS, columns=["Месяц", "Категория", "Товар", "Шт", "Цена_₽", "Сумма_₽"])
    pivot = frame.pivot_table(index="Категория", columns="Месяц", values="Сумма_₽", aggfunc="sum")
    expected = {"Электроника": (186500, 218000, 263300), "Дом": (60400, 65850, 63000),
                "Одежда": (85800, 87400, 98700), "Книги": (37400, 33090, 40760)}
    for category, totals in expected.items():
        actual = tuple(int(pivot.loc[category, month] or 0) for month in ("2026-07", "2026-08", "2026-09"))
        assert actual == tuple(totals), f"Итог по «{category}»: {actual} ≠ {totals}"
    columnka = frame[frame["Товар"] == "Умная колонка"]["Сумма_₽"].sum()
    assert columnka == 292500, f"Лидер по выручке: {columnka} ≠ 292500"


def _expenses_integrity_check() -> None:
    frame = pd.DataFrame(EXPENSE_ROWS, columns=["Месяц", "Статья", "Сумма_₽"])
    rent = frame[frame["Статья"] == "Аренда"]["Сумма_₽"].unique()
    assert list(rent) == [120000], "Аренда должна быть неизменной (120000)"
    salaries = frame[frame["Статья"] == "Зарплаты"].sort_values("Месяц")["Сумма_₽"].tolist()
    assert salaries[0] == 480000 and salaries[-1] == 505000, "Зарплаты 480→505 тыс"
    marketing = frame[frame["Статья"] == "Маркетинг"].sort_values("Месяц")["Сумма_₽"].tolist()
    assert marketing[0] == 60000 and marketing[-1] == 108000, "Маркетинг 60→108 тыс"
    growth = round((marketing[-1] - marketing[0]) / marketing[0] * 100)
    assert growth == 80, f"Рост маркетинга {growth}% ≠ 80%"


def build_xlsx(path: Path) -> None:
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    sheet.title = "Продажи"
    sheet.append(["Месяц", "Категория", "Товар", "Шт", "Цена_₽", "Сумма_₽"])
    for row in SALES_ROWS:
        sheet.append(list(row))
    workbook.save(path)


def build_csv(path: Path) -> None:
    frame = pd.DataFrame(EXPENSE_ROWS, columns=["Месяц", "Статья", "Сумма_₽"])
    # Без BOM: read_dataframe приложения читает CSV как utf-8 — BOM испортил бы имя первой колонки.
    frame.to_csv(path, index=False, encoding="utf-8")


def build_docx(path: Path) -> None:
    document = Document()
    document.add_heading("Анкета «Что мешает вам работать эффективнее?»", level=0)
    document.add_paragraph("Октябрь 2026 года. Ответы анонимные, 12 респондентов.")
    for index, text in enumerate(SURVEY_ANSWERS, start=1):
        document.add_paragraph(f"{index}. «{text}».")
    document.save(path)


def _deterministic_id(path: Path) -> str:
    """Стабильный file_id (32 hex) по имени файла: сборка воспроизводима (ревью GLM-12)."""
    import hashlib

    return hashlib.md5(path.name.encode("utf-8")).hexdigest()


def _stored_file(settings, path: Path, kind: str) -> StoredFile:
    content_types = {"table": "application/octet-stream", "document": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}
    extension = path.suffix.lower()
    if extension == ".csv":
        content_type = "text/csv"
    elif extension == ".xlsx":
        content_type = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    else:
        content_type = content_types[kind]
    return StoredFile(
        file_id=_deterministic_id(path),
        original_name=path.name,
        saved_name=f"example_{path.name}",
        extension=extension,
        content_type=content_type,
        size_bytes=path.stat().st_size,
        kind=kind,
        created_at=datetime.now(tz=UTC).isoformat(),
        absolute_path=str(path),
        relative_path=f"uploads/example_{path.name}",
    )


def _derivative_file(settings, name: str, rows: list[tuple], columns: list[str]) -> StoredFile:
    """Честная производная от демо-файла (агрегация pandas) для графика,
    который базовый chart_service на «сырых» строках не строит."""
    directory = PROJECT_ROOT / "storage" / "build_tmp" / "derivatives"
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / name
    pd.DataFrame(rows, columns=columns).to_csv(path, index=False, encoding="utf-8")
    return _stored_file(settings, path, "table")


def _chart_records(chart_service, stored_file, requests) -> list[dict[str, str]]:
    """Строит запрошенные графики честным chart_service; сбой одного графика не роняет сборку."""
    records = []
    for chart_type, x_column, y_column, suffix, description in requests:
        try:
            record = chart_service.generate_chart(
                stored_file, chart_type, x_column=x_column, y_column=y_column,
                title_suffix=(suffix or None),
            )
            records.append((chart_type, record, description))
        except Exception as exc:  # noqa: BLE001 — сборка примеров не должна падать целиком
            print(f"  ! график {chart_type} не построен: {exc}")
    return records


def _survey_conclusions() -> tuple[list[dict[str, str]], list[str]]:
    """Локальный честный подсчёт тем по ключевым словам (без модели)."""
    assignments: dict[str, list[str]] = {}
    for index, text in enumerate(SURVEY_ANSWERS, start=1):
        low = text.lower()
        for theme, keywords in SURVEY_THEMES:
            if any(keyword in low for keyword in keywords):
                assignments.setdefault(theme, []).append(str(index))
    stats = [
        {"theme": theme, "answers": ", ".join(answers), "count": len(answers)}
        for theme, answers in sorted(assignments.items(), key=lambda item: -len(item[1]))
    ]
    deadlines = sum(len(v) for k, v in assignments.items() if "переработ" in k.lower())
    conclusions = [
        f"Самая частая тема — дедлайны, приоритеты и переработки: {deadlines} из 12 ответов.",
        (f"Статусы проектов нигде не фиксируются — их ищут в переписке и на планёрках "
        f"({len(assignments.get('Статусы проектов', []))} ответа), в ответах предлагается дашборд."),
        f"Отпускной процесс ведётся вручную — пересечения отпусков и долгие заявки ({len(assignments.get('Отпускной процесс', []))} ответа).",
        f"Обучение просят {len(assignments.get('Обучение', []))} из 12 сотрудников (курс анализа данных, регулярные вебинары).",
        "Оргтехника (принтер) — единственная «железная» жалоба, 1 ответ.",
    ]
    return stats, conclusions, assignments


def _fmt_int(value: int) -> str:
    """Числа с пробелами-разделителями; замена запятых на пробелы — только
    по отформатированному числу, не по всей строке (ревью GLM-7)."""
    return f"{value:,}".replace(",", " ")


def _kpi_prodazhi(frame: pd.DataFrame) -> dict:
    """KPI-карточки страницы примера — рассчитаны pandas-ом (честно, без модели)."""
    total = int(frame["Сумма_₽"].sum())
    by_month = frame.groupby("Месяц")["Сумма_₽"].sum().sort_values(ascending=True)
    growth = (by_month.iloc[-1] - by_month.iloc[0]) / by_month.iloc[0] * 100
    by_category = frame.groupby("Категория")["Сумма_₽"].sum().sort_values(ascending=False)
    leader = by_category.index[0]
    leader_share = by_category.iloc[0] / total * 100
    by_product = frame.groupby("Товар", as_index=False).agg(summa=("Сумма_₽", "sum"), qty=("Шт", "sum"))
    lead = by_product.sort_values("summa", ascending=False).iloc[0]
    top5 = [
        {"name": row["Товар"], "value": f"{int(row['summa']):,} ₽".replace(",", " "), "extra": f"{int(row['qty'])} шт"}
        for _, row in by_product.sort_values("summa", ascending=False).head(5).iterrows()
    ]
    return {
        "cards": [
            {"label": "Общая выручка", "value": f"{total:,} ₽".replace(",", " "), "hint": "за квартал"},
            {"label": "Рост за квартал", "value": f"+{growth:.1f} %".replace(".", ","), "hint": "июль → сентябрь"},
            {"label": "Лидер категории", "value": leader, "hint": f"{leader_share:.1f} % выручки".replace(".", ",")},
            {"label": "Топ-товар", "value": lead["Товар"], "hint": f"{int(lead['summa']):,} ₽".replace(",", " ")},
        ],
        "top5_title": "Топ-5 товаров по выручке (за квартал)",
        "top5": top5,
        "key_insight": (
            f"Выручка выросла на +{str(round(growth, 1)).replace('.', ',')} % за квартал; "
            f"главный драйвер — {leader}: {str(round(leader_share, 1)).replace('.', ',')} % выручки "
            "(pandas-расчёт по файлу)."
        ),
    }


def _kpi_rashody(frame: pd.DataFrame) -> dict:
    """KPI по расходам: полугодие, структура, темп роста."""
    total = int(frame["Сумма_₽"].sum())
    by_month = frame.groupby("Месяц")["Сумма_₽"].sum().sort_values(ascending=True)
    growth = (by_month.iloc[-1] - by_month.iloc[0]) / by_month.iloc[0] * 100
    by_article = frame.groupby("Статья")["Сумма_₽"].sum().sort_values(ascending=False)
    leader = by_article.index[0]
    leader_share = by_article.iloc[0] / total * 100
    marketing = frame[frame["Статья"] == "Маркетинг"].sort_values("Месяц")["Сумма_₽"].tolist()
    marketing_growth = (marketing[-1] - marketing[0]) / marketing[0] * 100
    top5 = [
        {"name": article, "value": f"{int(value):,} ₽".replace(",", " "), "extra": f"за полгода ({value / total * 100:.1f} %)".replace(".", ","), }
        for article, value in by_article.head(5).items()
    ]
    return {
        "cards": [
            {"label": "Расходы за полгода", "value": f"{total:,} ₽".replace(",", " "), "hint": "июнь–ноябрь"},
            {"label": "Рост за полугодие", "value": f"+{growth:.1f} %".replace(".", ","), "hint": "июнь → ноябрь"},
            {"label": "Лидер расходов", "value": leader, "hint": f"{leader_share:.1f} % бюджета".replace(".", ",")},
            {"label": "Быстрее всех", "value": "Маркетинг", "hint": f"+{marketing_growth:.0f} %"},
        ],
        "top5_title": "Топ-5 статей расходов (за полгода)",
        "top5": top5,
        "key_insight": (
            f"Маркетинг растёт быстрее всех (+{marketing_growth:.0f} %, максимум "
            f"{_fmt_int(int(max(marketing)))} ₽ в октябре) — стоит проверить окупаемость динамики (pandas-расчёт)."
        ),
    }


def _kpi_opros(assignments: dict[str, list[str]]) -> dict:
    """KPI по опросу: темы, счётчики, ключевой вывод."""
    stats = sorted(assignments.items(), key=lambda item: -len(item[1]))
    most_theme, most_answers = stats[0]
    top5 = [
        {"name": theme, "value": f"{len(answers)} из 12", "extra": "ответов № " + ", ".join(answers)}
        for theme, answers in stats
    ]
    return {
        "cards": [
            {"label": "Ответов в анкете", "value": "12", "hint": "анонимно, октябрь 2026"},
            {"label": "Тема-лидер", "value": most_theme, "hint": f"{len(most_answers)} из 12"},
            {"label": "Тем в опросе", "value": str(len(stats)), "hint": "по ключевым словам"},
            {"label": "Быстрая победа", "value": "Оргтехника", "hint": "1 ответ (принтер)"},
        ],
        "top5_title": "Темы ответов сотрудников",
        "top5": top5,
        "key_insight": (
           f"Самая частая тема — дедлайны, приоритеты и переработки ({len(most_answers)} из 12); "
            "прозрачность статусов и отпускной процесс требуют системных решений, а не разовых мер."
        ),
    }


def _sales_conclusions(frame: pd.DataFrame) -> list[str]:
    pivot = frame.pivot_table(index="Категория", columns="Месяц", values="Сумма_₽", aggfunc="sum")
    months = list(pivot.columns)
    lines = []
    for category in pivot.sort_values(by=months[-1], ascending=False).index:
        first, last = int(pivot.loc[category].iloc[0]), int(pivot.loc[category].iloc[-1])
        trend = "рост" if last > first else ("падение" if last < first else "без изменений")
        lines.append(
            f"{category}: {_fmt_int(first)} → {_fmt_int(last)} ₽ за три месяца ({trend} {abs(last - first) / first * 100:.0f}%)."
        )
    product = frame.groupby("Товар")["Сумма_₽"].sum().sort_values(ascending=False)
    lines.append(f"Лидер по выручке за квартал — «{product.index[0]}»: {_fmt_int(int(product.iloc[0]))} ₽.")
    last_month_leader = frame[frame["Месяц"] == months[-1]].groupby("Категория")["Сумма_₽"].sum().sort_values(ascending=False)
    lines.append(f"Категория-лидер последнего месяца — «{last_month_leader.index[0]}» ({_fmt_int(int(last_month_leader.iloc[0]))} ₽).")
    return lines


def _expenses_conclusions(frame: pd.DataFrame) -> list[str]:
    months = sorted(frame["Месяц"].unique())
    total = int(frame["Сумма_₽"].sum())
    by_article = frame.groupby("Статья")["Сумма_₽"].sum().sort_values(ascending=False)
    lines = []
    for article, revenue in by_article.items():
        revenue = int(revenue)
        lines.append(f"{article}: {_fmt_int(revenue)} ₽ за полгода ({revenue / total * 100:.0f}% всех расходов).")
    for article in ("Маркетинг", "Зарплаты"):
        series = frame[frame["Статья"] == article].sort_values("Месяц")["Сумма_₽"].tolist()
        growth = (series[-1] - series[0]) / series[0] * 100
        lines.append(f"{article}: {_fmt_int(int(series[0]))} → {_fmt_int(int(series[-1]))} ₽ с июня по ноябрь ({growth:+.0f}%).")
    lines.append(
        f"Первый месяц {months[0]}, последний {months[-1]}; всего расходов за полгода {_fmt_int(total)} ₽."
    )
    return lines


def _parse_answers(answers_path: Path) -> dict[str, dict[str, Any]]:
    """Разбор файла ответов владельца: ## Пример N → ### В<к> / ### Итоговые выводы."""
    raw = answers_path.read_text(encoding="utf-8")
    sections: dict[int, str] = {}
    current: int | None = None
    for line in raw.splitlines():
        heading = re.match(r"^##\s*Пример\s*(\d+)", line)
        if heading:
            current = int(heading.group(1))
            sections[current] = ""
            continue
        if current is not None:
            sections[current] += line + "\n"
    parsed: dict[str, dict[str, Any]] = {}
    for number, body in sections.items():
        keys = {f"В{i}": None for i in (1, 2, 3)}
        positions: list[tuple[str, int]] = []
        for key in keys:
            match = re.search(rf"^###\s*{key}\b.*$", body, flags=re.MULTILINE)
            if match:
                positions.append((key, match.start()))
        final_match = re.search(r"^###\s*Итоговые выводы.*$", body, flags=re.MULTILINE)
        positions.sort(key=lambda item: item[1])
        for index, (key, start) in enumerate(positions):
            end = positions[index + 1][1] if index + 1 < len(positions) else (
                final_match.start() if final_match else len(body)
            )
            text = body[start:end]
            text = re.sub(r"^###.*\n", "", text, count=1).strip()
            keys[key] = text
        conclusions = None
        if final_match:
            conclusions = body[final_match.start():].strip()
            conclusions = re.sub(r"^###.*$", "", conclusions, count=1).strip()
        parsed[str(number)] = {"answers": keys, "conclusions": conclusions}
    return parsed


def _clean_answer_text(text: str, chart_titles: list[str]) -> str:
    """[График: …] плейсхолдеры → честная пометка (сам график уже на странице)."""
    cleaned = re.sub(
        r"^\[График[^\]]*\][^\n]*$",
        "(соответствующий график приведён в блоке «Графики» на этой странице)",
        text,
        flags=re.MULTILINE,
    )
    return cleaned.strip()


# Арифметика ответов сверена с демо-файлом (pandas). В ОТВЕТЫ_АССИСТЕНТА_ФИНАЛ.md
# найдены расхождения с данными спецификации — правятся ТОЧЕЧНО перед вшиванием
# (каждая замена проверена по демо-файлу; полный список — в отчёте этапа 6).
# Пример 1: Дом = 60 400+65 850+63 000 = 189 250 (не 216 350); итого квартала
# = 1 240 200 (не 1 267 300); август = 404 340 (не 401 250); доли 53,8/21,9/15,3/9,0 %.
# Пример 2: июль = 779 000 (не 777 000); сентябрь = 814 000 (не 816 000);
# октябрь = 854 500 (не 856 500); период наблюдения — июнь..ноябрь.
ANSWER_CORRECTIONS: dict[str, tuple[tuple[str, str], ...]] = {
    "1": (
        ("(+8,9 % за квартал)", "(+9,0 % за квартал)"),
        # Ревью 6 (GLM-2): количество штук по колонке «Умная колонка» = 32+38+47 = 117.
        ("**Умная колонка** — 292 500 ₽ (32 шт)", "**Умная колонка** — 292 500 ₽ (117 шт: 32+38+47 по месяцам)"),
        # Раунд владельца (графики/KPI): 5-е место топ-5 — Футболка 109 200 ₽/91 шт
        # (Свеча 61 950 — 6-е); проверено pandas по демо-файлу.
        ("5. **Свеча декоративная** — 61 950 ₽ (177 шт).", "5. **Футболка** — 109 200 ₽ (91 шт)."),
        ("Дом — 216 350 ₽, Книги — 111 250 ₽ от общей выручки квартала 1 267 300 ₽",
         "Дом — 189 250 ₽, Книги — 111 250 ₽ от общей выручки квартала 1 240 200 ₽"),
        ("Электроника — 667 800 ₽ (52,7 %), Одежда — 271 900 ₽ (21,5 %), Дом — 216 350 ₽ (17,1 %), Книги — 111 250 ₽ (8,8 %)",
         "Электроника — 667 800 ₽ (53,8 %), Одежда — 271 900 ₽ (21,9 %), Дом — 189 250 ₽ (15,3 %), Книги — 111 250 ₽ (9,0 %)"),
        ("370 100 → 401 250 → 465 760 ₽", "370 100 → 404 340 → 465 760 ₽"),
        ("+41,2 % и 52,7 % всей выручки", "+41,2 % и 53,8 % всей выручки"),
    ),
    "2": (
        ("777 000 → 784 000", "779 000 → 784 000"),
        ("784 000 → 816 000 → 856 500 → 848 500 ₽", "784 000 → 814 000 → 854 500 → 848 500 ₽"),
        ("за декабрь-ноябрь период наблюдения", "с июня по ноябрь"),
    ),
    "3": (),
}


def _apply_answer_corrections(number: str, text: str) -> str:
    for old, new in ANSWER_CORRECTIONS.get(number, ()):
        if old in text:
            text = text.replace(old, new)
        else:
            print(f"  ! правка ответа не применилась (пример {number}): «{old[:60]}…»")
    return text


def main() -> None:
    parser = argparse.ArgumentParser(description="Сборка демо-примеров и кэша страниц.")
    parser.add_argument("--answers", type=Path, default=None, help="markdown-файл с готовыми ответами модели (от владельца)")
    args = parser.parse_args()

    _sales_integrity_check()
    _expenses_integrity_check()
    print("Контроль целостности спецификации: OK (36 строк продаж, 36 строк расходов, опрос 12 ответов)")

    settings = get_settings()
    examples_dir = settings.examples_dir
    cache_dir = settings.static_dir / "examples_cache"
    examples_dir.mkdir(parents=True, exist_ok=True)
    cache_dir.mkdir(parents=True, exist_ok=True)

    file_service = FileService(settings)
    analysis_service = AnalysisService(file_service)
    chart_service = ChartService(file_service, settings)
    report_service = ReportService(file_service, settings)

    answers: dict[str, dict[str, Any]] | None = None
    if args.answers:
        if args.answers.is_file():
            answers = _parse_answers(args.answers)
            print(f"Ответы модели: разобран {args.answers} ({len(answers)} примера)")
        else:
            print(f"! файл ответов не найден: {args.answers} — оставляю placeholders")

    # Детерминированная сборка (ревью GLM-12 + С1 контрольного ревью): метка
    # фиксирована И в result.json, И в содержимом DOCX-отчётов (generated_at) —
    # содержимое кэша не «плавает» между запусками. NOTE: zip-метки ВНУТРИ
    # архивов xlsx/docx всё ещё берутся из файловой системы — побайтовой
    # воспроизводимости архивов нет (и не требуется: кэш версионируется git-ом).
    now_iso = "2026-11-25T12:00:00+00:00"
    built = []

    # ---- Пример 1: продажи (XLSX) ----
    sales_path = examples_dir / "demo_prodazhi" / "prodazhi_2026.xlsx"
    sales_path.parent.mkdir(parents=True, exist_ok=True)
    build_xlsx(sales_path)
    sales_df = pd.read_excel(sales_path)
    stored = _stored_file(settings, sales_path, "table")
    analysis = analysis_service.analyze(stored)
    by_category = (sales_df.groupby("Категория", as_index=False)["Сумма_₽"].sum()
                   .sort_values("Сумма_₽", ascending=False))
    by_month = sales_df.groupby("Месяц", as_index=False)["Сумма_₽"].sum()
    category_chart_file = _derivative_file(settings, "sales_by_category.csv",
                                           [tuple(row) for row in by_category.values], ["Категория", "Сумма_₽"])
    dynamics_chart_file = _derivative_file(settings, "sales_by_month.csv",
                                           [tuple(row) for row in by_month.values], ["Месяц", "Сумма_₽"])
    charts = _chart_records(chart_service, category_chart_file, [
        ("bar", "Категория", "Сумма_₽", ", июль–сентябрь 2026",
         "Столбчатая диаграмма: выручка по категориям за три месяца (суммы, рассчитаны по демо-файлу)."),
    ])
    charts += _chart_records(chart_service, dynamics_chart_file, [
        ("line", "Месяц", "Сумма_₽", None,
         "Линейный график: выручка по месяцам (сумма за месяц, рассчитана по демо-файлу)."),
    ])
    chart_records = [record for _chart_type, record, _description in charts]
    report = report_service.generate_report(
        stored, analysis, chart_records, file_service.build_preview_context(stored),
        generated_at=now_iso,
    )
    kpi = _kpi_prodazhi(sales_df)
    built.append(("prodazhi", stored, analysis, charts, report, _sales_conclusions(sales_df), kpi))

    # ---- Пример 2: расходы (CSV) ----
    expenses_path = examples_dir / "demo_rashody" / "rashody_2026.csv"
    expenses_path.parent.mkdir(parents=True, exist_ok=True)
    build_csv(expenses_path)
    expenses_df = pd.read_csv(expenses_path)
    stored = _stored_file(settings, expenses_path, "table")
    analysis = analysis_service.analyze(stored)
    november = expenses_df[expenses_df["Месяц"] == "2026-11"][["Статья", "Сумма_₽"]]
    month_totals = expenses_df.groupby("Месяц", as_index=False)["Сумма_₽"].sum()
    november_chart_file = _derivative_file(settings, "expenses_november.csv",
                                           [tuple(row) for row in november.values], ["Статья", "Сумма_₽"])
    dynamics_chart_file = _derivative_file(settings, "expenses_by_month.csv",
                                           [tuple(row) for row in month_totals.values], ["Месяц", "Сумма_₽"])
    charts = _chart_records(chart_service, november_chart_file, [
        ("pie", "Статья", "Сумма_₽", ", ноябрь 2026",
         "Круговая диаграмма: структура расходов за ноябрь (суммы по статьям за месяц)."),
    ])
    charts += _chart_records(chart_service, dynamics_chart_file, [
        ("line", "Месяц", "Сумма_₽", None,
         "Линейный график: общие расходы по месяцам (сумма за месяц, рассчитана по демо-файлу)."),
    ])
    chart_records = [record for _chart_type, record, _description in charts]
    report = report_service.generate_report(
        stored, analysis, chart_records, file_service.build_preview_context(stored),
        generated_at=now_iso,
    )
    kpi = _kpi_rashody(expenses_df)
    built.append(("rashody", stored, analysis, charts, report, _expenses_conclusions(expenses_df), kpi))

    # ---- Пример 3: опрос (DOCX, без графиков — документы их не поддерживают) ----
    survey_path = examples_dir / "demo_opros" / "opros_sotrudnikov.docx"
    survey_path.parent.mkdir(parents=True, exist_ok=True)
    build_docx(survey_path)
    stored = _stored_file(settings, survey_path, "document")
    analysis = analysis_service.analyze(stored)
    charts = []
    report = report_service.generate_report(
        stored, analysis, [], file_service.build_preview_context(stored), generated_at=now_iso,
    )
    stats, conclusions, assignments = _survey_conclusions()
    analysis["stats"] = [{"theme": item["theme"], "count": str(item["count"]), "answers": item["answers"]} for item in stats]
    kpi = _kpi_opros(assignments)
    built.append(("opros", stored, analysis, charts, report, conclusions, kpi))

    # ---- Кэш: PNG/DOCX/result.json ----
    built_folders: list[tuple[str, Path]] = []
    for slug, stored, analysis, charts, report, conclusions, kpi in built:
        final_folder = cache_dir / f"demo_{slug}"
        # Ревью GLM-12 + Н5: пишем во временную папку и переименовываем атомарно —
        # сбой посреди сборки не оставит наполовину переписанного примера.
        folder = cache_dir / f"_building_{slug}"
        if folder.exists():
            shutil.rmtree(folder, ignore_errors=True)
        folder.mkdir(parents=True, exist_ok=True)
        built_folders.append((slug, final_folder))
        chart_payload = []
        for index, (chart_type, record, description) in enumerate(charts, start=1):
            target = folder / f"chart_{index}.png"
            shutil.copyfile(settings.output_dir / record["file_name"], target)
            # description приходит из скрипта — честный текст о том, как считан график.
            chart_payload.append({
                "title": RU_CHART[chart_type].capitalize(),
                "description": description or record["description"],
                "png": f"/static/examples_cache/demo_{slug}/chart_{index}.png",
            })
        report_target = folder / "otchet.docx"
        shutil.copyfile(settings.output_dir / report["file_name"], report_target)
        example_answers = None
        conclusions_model = None
        if answers is not None:
            number = {"prodazhi": "1", "rashody": "2", "opros": "3"}[slug]
            parsed = answers.get(number)
            if parsed:
                titles = [chart["title"] for chart in chart_payload]
                example_answers = [
                    {"key": key, "text": _clean_answer_text(_apply_answer_corrections(number, text), titles) if text else None}
                    for key, text in sorted((parsed.get("answers") or {}).items()) if key
                ]
                example_answers = [item for item in example_answers if item.get("text")]
                if parsed.get("conclusions"):
                    conclusions_model = _clean_answer_text(
                        _apply_answer_corrections(number, parsed["conclusions"]), titles,
                    )
        result = {
            "slug": slug,
            "built_at": now_iso,
            "file_name": stored.original_name,
            "file_size_kb": round(stored.size_bytes / 1024, 1),
            "kind": stored.kind,
            "summary": analysis["summary"],
            "insights": analysis["insights"],
            "stats": analysis["stats"],
            "charts": chart_payload,
            "report_url": f"/static/examples_cache/demo_{slug}/otchet.docx",
            "report_name": "otchet.docx",
            "local_conclusions": conclusions,
            "kpi": kpi,
            "answers": example_answers or [],
            "model_conclusions": conclusions_model,
            "honesty_note": HONESTY_NOTE,
        }
        (folder / "result.json").write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"Пример «{slug}»: графиков {len(chart_payload)}, отчёт DOCX, result.json — записан")

    # Н5: атомарная замена готовых папок (после успешной сборки всех примеров).
    for slug, final_folder in built_folders:
        if final_folder.exists():
            shutil.rmtree(final_folder, ignore_errors=True)
        (cache_dir / f"_building_{slug}").rename(final_folder)
        print(f"Кэш «{slug}» заменён атомарно -> {final_folder.name}")

    print("Готово. Кэш: static/examples_cache/; исходники: examples/demo_*/")


if __name__ == "__main__":
    main()
