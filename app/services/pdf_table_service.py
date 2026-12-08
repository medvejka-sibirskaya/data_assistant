from __future__ import annotations

import math
import re
from pathlib import Path
from typing import Any

import pdfplumber
from pdfminer.pdfdocument import PDFPasswordIncorrect

MAX_PAGE_NUMBER = 1000
MAX_ROWS = 5000
MAX_COLUMNS = 80
MAX_TABLES = 12
MAX_CELLS = 40000
MAX_CHARS = 400000
_NUM = re.compile(r"[+-]?(?:0|[1-9][0-9]*|[1-9][0-9]{0,2}(?: [0-9]{3})+)(?:[,.][0-9]+)?\Z")


class PDFTableError(Exception):
    """A safe message for the upload UI."""


def _number(value: str) -> int | float:
    value = value.replace(" ", "").replace(",", ".")
    if "." not in value:
        return int(value)
    number = float(value)
    if not math.isfinite(number):
        raise ValueError
    return number


def _cell(value: str | None) -> str:
    return " ".join((value or "").split())


def _tabularize(raw: list[list[str | None]], page: int) -> dict[str, Any]:
    if not raw or not raw[0]:
        raise PDFTableError(f"На странице {page} не найдена таблица.")
    width = len(raw[0])
    if width > MAX_COLUMNS or len(raw) > MAX_ROWS + 1 or width * len(raw) > MAX_CELLS:
        raise PDFTableError("Таблица в PDF слишком большая. Разделите её или загрузите Excel.")
    if any(len(row) != width for row in raw):
        raise PDFTableError("Строки таблицы в PDF имеют разное число столбцов. Загрузите Excel или другой PDF.")
    if sum(len(value or "") for row in raw for value in row) > MAX_CHARS:
        raise PDFTableError("Таблица в PDF содержит слишком много текста.")
    clean = [[_cell(value) for value in row] for row in raw]
    clean = [row for row in clean if any(row)]
    if len(clean) < 2:
        raise PDFTableError("В таблице PDF нет заголовка и хотя бы одной строки данных.")
    columns: list[str] = []
    used: set[str] = set()
    for index, value in enumerate(clean[0], 1):
        base = value or f"Столбец {index}"
        label = base
        suffix = 2
        while label in used:
            label = f"{base} ({suffix})"
            suffix += 1
        used.add(label)
        columns.append(label)
    body: list[list[str | int | float | None]] = [[value or None for value in row] for row in clean[1:]]
    for index in range(width):
        present = [row[index] for row in clean[1:] if row[index]]
        # Нули в начале идентификатора, валюты, проценты и смешанные столбцы сохраняем как текст.
        if not present or not all(len(s) <= 20 and _NUM.fullmatch(s) for s in present):
            continue
        try:
            converted = [_number(row[index]) if row[index] else None for row in clean[1:]]
        except (ValueError, OverflowError):
            continue
        for row, value in zip(body, converted):
            row[index] = value
    return {"page": page, "columns": columns, "rows": body}


def extract_pdf_page(path: Path, requested_page: str = "") -> dict[str, Any]:
    label = (requested_page or "1").strip()
    if not re.fullmatch(r"[0-9]{1,4}", label) or not 1 <= int(label) <= MAX_PAGE_NUMBER:
        raise PDFTableError(f"Укажите номер страницы PDF от 1 до {MAX_PAGE_NUMBER}.")
    page_number = int(label)
    try:
        with path.open("rb") as handle:
            if not handle.read(8).startswith(b"%PDF-"):
                raise PDFTableError("Это не PDF-файл или он повреждён.")
        with pdfplumber.open(path, pages=[page_number]) as pdf:
            if not pdf.pages:
                raise PDFTableError(f"В PDF нет страницы {page_number}.")
            page = pdf.pages[0]
            if len(page.chars) > 50000 or sum(len(page.objects.get(key, [])) for key in ("line", "rect", "curve")) > 3000:
                raise PDFTableError("Страница PDF слишком сложная. Упростите её или загрузите Excel.")
            tables = page.find_tables()
            if not tables:
                if not page.chars and page.images:
                    raise PDFTableError(f"Страница {page_number} похожа на скан. Нужен PDF с текстовым слоем или Excel.")
                raise PDFTableError(f"На странице {page_number} не найдена таблица. Укажите другую страницу или загрузите Excel.")
            if len(tables) > MAX_TABLES:
                raise PDFTableError(f"На странице больше {MAX_TABLES} таблиц. Разделите страницу или загрузите Excel.")
            found = []
            warnings = []
            cells = chars = 0
            ordered = sorted(tables, key=lambda table: (table.bbox[1], table.bbox[0]))
            for number, table in enumerate(ordered, 1):
                raw = table.extract()
                try:
                    item = _tabularize(raw, page_number)
                except PDFTableError as exc:
                    warnings.append(f"Таблица {number}: {exc}")
                    continue
                cells += len(raw) * len(item["columns"])
                chars += sum(len(value or "") for row in raw for value in row)
                if cells > MAX_CELLS or chars > MAX_CHARS:
                    raise PDFTableError("Суммарный объём таблиц слишком велик. Разделите PDF или загрузите Excel.")
                found.append({**item, "number": number})
            if not found:
                raise PDFTableError(warnings[0])
            return {"tables": found, "warnings": warnings}
    except PDFTableError:
        raise
    except PDFPasswordIncorrect as exc:
        raise PDFTableError("PDF защищён паролем. Загрузите незашифрованную копию.") from exc
    except Exception as exc:
        raise PDFTableError("Не удалось прочитать PDF. Проверьте, что файл открывается, или загрузите Excel.") from exc


def extract_pdf_table(path: Path, requested_page: str = "") -> dict[str, Any]:
    """Compatibility helper for callers needing a single table."""
    return extract_pdf_page(path, requested_page)["tables"][0]
