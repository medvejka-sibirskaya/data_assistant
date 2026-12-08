from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
from matplotlib.ticker import MaxNLocator
import numpy as np
import pandas as pd

from app.core.config import Settings, get_settings
from app.core.view_format import RU_CHART
from app.services.ai_service import normalize_chart_type
from app.services.file_service import FileReadError, FileService, StoredFile

logger = logging.getLogger(__name__)

# Спокойная сине-серая палитра графиков.
TABLE_CHART_BG = "#fbf6ef"
TABLE_CHART_INK = "#2e1d12"
TABLE_CHART_GRID = "#e4d7ca"
TABLE_CHART_FILL = "#ad5759"
TABLE_CHART_PEAK = "#7f2635"


def _wine_bar_colors(values):
    largest = max(values)
    distinct_peak = len(values) > 1 and sum(value == largest for value in values) == 1
    return [TABLE_CHART_PEAK if distinct_peak and value == largest else TABLE_CHART_FILL for value in values]


CHART_COLORS = {
    "fill": "#4f6d84",       # охра — основной цвет заливки
    "line": "#304b61",      # тёмный шоколад — линии/обводка
    "copper": "#657f92",    # медный
    "bright": "#386b78",    # яркий акцент
    "muted": "#8b9daa",     # приглушённый
    "tan": "#b4c6d2",       # светлый беж
}
# Палитра для категориальных графиков (pie / multi-bar) — тёплая гармоника без зелёного.
CATEGORY_PALETTE = [
    "#304b61", "#657f92", "#4f6d84", "#386b78",
    "#728397", "#567a89", "#8b9daa", "#50677c",
]


# ---- Стилизация графиков (этап 6, раунд по решению владельца) ----
# Заголовки человеческим языком, подписи значений над столбцами/точками,
# компактные метки оси Y («700 тыс.»), мягкая сетка; применяется и к
# пользовательским загрузкам, и к демо-примерам.

_MONTH_RU = {
    1: "январь", 2: "февраль", 3: "март", 4: "апрель", 5: "май", 6: "июнь",
    7: "июль", 8: "август", 9: "сентябрь", 10: "октябрь", 11: "ноябрь", 12: "декабрь",
}

_DIMENSION_PLURAL = {
    "категория": "категориям",
    "статья": "статьям",
    "месяц": "месяцам",
    "товар": "товарам",
    "дата": "датам",
    "регион": "регионам",
    "город": "городам",
}


def _pretty_measure(name):
    """«Сумма_₽» → «Сумма (₽)»: убираем служебный суффикс валюты из метки."""
    if not name:
        return "значение"
    return str(name).replace("_₽", " (₽)").strip(" _")


def _moneyish(name):
    """Метрика в рублях (по имени колонки)."""
    if not name:
        return False
    lowered = str(name).lower()
    return "₽" in lowered or lowered.startswith(("сумма", "выручка", "расход", "цена", "бюджет"))


def _plural_dimension(name):
    """«Категория» → «категориям»; для неизвестного — «по «Город»»."""
    return _DIMENSION_PLURAL.get(str(name).strip().lower(), "по «" + str(name) + "»")


def _compact_axis_value(value):
    """700000 → «700 тыс.»; 1267300 → «1,27 млн»; 1500 → «1,5 тыс.»; мелкие — как есть."""
    sign = "-" if value < 0 else ""
    value = abs(value)
    if value >= 1_000_000:
        text = f"{value / 1_000_000:.2f}".rstrip("0").rstrip(".").replace(".", ",")
        return sign + text + " млн"
    if value >= 10_000:
        return sign + f"{value / 1_000:.0f}" + " тыс."
    if value >= 1_000:
        # Диапазон 1–10 тыс.: один знак, иначе «1500 → 2 тыс.» (контрольная GLM).
        text = f"{value / 1_000:.1f}".rstrip("0").rstrip(".").replace(".", ",")
        return sign + text + " тыс."
    if abs(value) >= 1:
        return sign + f"{value:.0f}"
    return sign + "0"


def _full_value_label(value, money):
    """667800 → «667 800 ₽»; дробные (средние по файлу) — с одним знаком (3,5)."""
    if abs(float(value) - round(float(value))) < 0.05:
        text = f"{value:,.0f}".replace(",", " ")
    else:
        text = f"{value:,.1f}".replace(",", " ").replace(".", ",")
    return text + (" ₽" if money else "")


def _humanize_month(raw):
    """«2026-07» → «июль 2026» (нераспознанное — как есть)."""
    try:
        year, month = int(str(raw)[:4]), int(str(raw)[5:7])
    except ValueError:
        return str(raw)
    return _MONTH_RU.get(month, str(raw)) + " " + str(year)


def _auto_period_suffix(dataframe, month_column):
    """«, июль–сентябрь 2026» — если в данных колонка месяцев (2–6 значений)."""
    if not month_column:
        return ""
    values = sorted(str(value) for value in dataframe[month_column].dropna().unique())
    if not 2 <= len(values) <= 6:
        return ""
    first, last = _humanize_month(values[0]), _humanize_month(values[-1])
    first_month, first_year = (first.split(" ", 1) + [""])[:2]
    last_month, last_year = (last.split(" ", 1) + [""])[:2]
    if first_year == last_year:
        return ", " + first_month + "–" + last_month + " " + last_year
    return ", " + first_month + " " + first_year + "–" + last_month + " " + last_year


def _period_column(dataframe):
    """Колонка месяцев/дат, если она в данных (для суффикса заголовка)."""
    if "Месяц" in dataframe.columns:
        return "Месяц"
    if "Дата" in dataframe.columns:
        return "Дата"
    return None


# Приблизительный размер поля оси в пикселях (figsize 10x5.8, dpi 150) — только
# для пропорций скругления углов; погрешность визуально не видна.
_AXIS_PX_W = 1_500
_AXIS_PX_H = 870


def _round_bar_tops(axis, bars):
    """Скруглённые верхние углы столбцов (эталон владельца, rx≈2 px на 340-px поле).

    Замена Rectangle → FancyBboxPatch; сбой рисования (необычные лимиты и пр.)
    тихо падает обратно на обычные прямые столбцы — графику это не вредит.
    """
    try:
        from matplotlib.patches import FancyBboxPatch

        x0, x1 = axis.get_xlim()
        y0, y1 = axis.get_ylim()
        if x1 <= x0 or y1 <= y0:
            return
        px_per_x, px_per_y = _AXIS_PX_W / (x1 - x0), _AXIS_PX_H / (y1 - y0)
        aspect = px_per_x / px_per_y  # y-единицы на одну x-единицу при равных px-скруглениях
        rounded = []
        for rect in list(bars.patches):
            x, y = rect.get_x(), rect.get_y()
            width, height = rect.get_width(), rect.get_height()
            if height <= 0:
                continue
            rounding = 0.18 * width
            box = FancyBboxPatch(
                (x, y), width, height,
                boxstyle="round,pad=0,rounding_size=" + str(rounding),
                mutation_aspect=aspect,
                facecolor=rect.get_facecolor(),
                edgecolor=rect.get_edgecolor(),
                linewidth=rect.get_linewidth(),
            )
            box.set_zorder(rect.get_zorder())
            rect.remove()
            rounded.append(box)
            axis.add_patch(box)
        bars.patches = rounded
    except Exception:
        logger.debug("Скругление верхушек столбцов пропущено", exc_info=True)


# Единое оформление matplotlib: тёплые цвета, чистые оси, лёгкая сетка.
plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 11,
        "axes.edgecolor": "#8b9daa",
        "axes.labelcolor": "#243545",
        "axes.titlecolor": "#243545",
        "axes.titleweight": "bold",
        "axes.titlesize": 13,
        "axes.labelsize": 10,
        "xtick.labelsize": 11,
        "ytick.labelsize": 11,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.color": (51 / 255, 65 / 255, 85 / 255, 0.13),
        "grid.linestyle": "--",
        "grid.linewidth": 0.6,
        "xtick.color": "#304b61",
        "ytick.color": "#304b61",
        "figure.facecolor": "#ffffff",
        "axes.facecolor": "#ffffff",
    }
)


class ChartService:
    def __init__(self, file_service: FileService, settings: Settings | None = None) -> None:
        self.file_service = file_service
        self.settings = settings or get_settings()

    @staticmethod
    def _validate_columns(dataframe: pd.DataFrame, *columns: str | None) -> None:
        """Проверить, что запрошенные колонки существуют — иначе FileReadError (не 500)."""
        missing = [col for col in columns if col is not None and col not in dataframe.columns]
        if missing:
            raise FileReadError(f"Колонки не найдены в файле: {', '.join(missing)}")

    @contextmanager
    def _figure(self, figsize: tuple[float, float] = (10, 5.8), dpi: int = 150):
        """Контекстный менеджер matplotlib: гарантирует закрытие фигуры даже при ошибке."""
        figure, axis = plt.subplots(figsize=figsize, dpi=dpi)
        try:
            yield figure, axis
        finally:
            plt.close(figure)

    def generate_chart(
        self,
        stored_file: StoredFile,
        chart_type: str,
        x_column: str | None = None,
        y_column: str | None = None,
        title_suffix: str | None = None,
    ) -> dict[str, Any]:
        chart_type = chart_type.lower()
        if chart_type not in {"line", "bar", "histogram", "pie", "scatter"}:
            # Этап 6: принимаем и русские названия («круговая диаграмма» → pie).
            chart_type = normalize_chart_type(chart_type) or chart_type
        if chart_type not in {"line", "bar", "histogram", "pie", "scatter"}:
            raise FileReadError(
                "Поддерживаются графики: гистограмма, линейный график, столбчатая, "
                "круговая и точечная диаграммы."
            )

        if stored_file.kind == "document":
            raise FileReadError(
                "Графики строятся по табличным данным. Документ не подходит для построения графиков — "
                "доступны анализ, отчёт DOCX и markdown-сводка."
            )

        self.file_service.ensure_storage()
        if stored_file.kind == "table":
            chart = self._generate_table_chart(
                stored_file, chart_type, x_column, y_column, title_suffix=title_suffix,
            )
        else:
            chart = self._generate_image_chart(stored_file, chart_type)

        logger.info("Generated %s chart for %s", chart_type, stored_file.file_id)
        return chart

    def generate_default_charts(self, stored_file: StoredFile) -> list[dict[str, Any]]:
        charts: list[dict[str, Any]] = []
        for chart_type in ("histogram", "bar"):
            try:
                charts.append(self.generate_chart(stored_file, chart_type))
            except FileReadError:
                continue
        return charts

    def _generate_table_chart(
        self,
        stored_file: StoredFile,
        chart_type: str,
        x_column: str | None,
        y_column: str | None,
        title_suffix: str | None = None,
    ) -> dict[str, Any]:
        dataframe = self.file_service.read_dataframe(stored_file)
        self._validate_columns(dataframe, x_column, y_column)
        columns = self.file_service.describe_columns(dataframe)
        numeric_columns = [item["name"] for item in columns if item["kind"] == "numeric"]
        dimension_columns = [item["name"] for item in columns if item["kind"] in {"categorical", "datetime"}]

        selected_x = x_column or (dimension_columns or list(dataframe.columns))[0]
        selected_y = y_column or (numeric_columns or list(dataframe.columns))[0]
        # Вырожденность проверяется в ветках line/pie/bar (у bar с одним
        # текстовым столбцом честная диаграмма частот на «одинаковом»
        # selected легальна — ранний общий guard сломал бы её).
        file_name = self._build_output_name(stored_file.file_id, chart_type, "png")
        output_path = self.settings.output_dir / file_name
        description = ""

        # Раунд владельца: человеческий заголовок, подписи значений, компактная ось Y.
        money = _moneyish(selected_y)
        measure = _pretty_measure(selected_y)
        period = title_suffix or _auto_period_suffix(dataframe, _period_column(dataframe))
        ylabel_text = "₽" if money else measure

        def _axis_formatter(actual, _pos=None):
            return _compact_axis_value(actual)

        def _title_measure():
            """Чистое имя метрики для заголовка («Сумма», без (₽))."""
            return measure.replace(" (₽)", "")

        with self._figure() as (figure, axis):
            if chart_type in {"histogram", "bar"}:
                figure.set_facecolor(TABLE_CHART_BG)
                axis.set_facecolor(TABLE_CHART_BG)
                axis.set_axisbelow(True)
                axis.grid(True, axis="y", color=TABLE_CHART_GRID, linewidth=0.8)
                axis.grid(False, axis="x")
                axis.tick_params(colors=TABLE_CHART_INK)
                axis.xaxis.label.set_color(TABLE_CHART_INK)
                axis.yaxis.label.set_color(TABLE_CHART_INK)
                axis.title.set_color(TABLE_CHART_INK)
            if chart_type == "histogram":
                if not numeric_columns:
                    raise FileReadError("Для гистограммы нужен хотя бы один числовой столбец.")
                selected_x = x_column or numeric_columns[0]
                series = pd.to_numeric(dataframe[selected_x], errors="coerce").dropna()
                series = series[np.isfinite(series)]
                if series.empty:
                    raise FileReadError("Недостаточно числовых значений для гистограммы.")
                bins = min(20, max(1, int(np.sqrt(len(series)))), series.nunique())
                frequency, edges = np.histogram(series, bins=bins)
                widths = np.diff(edges)
                centers = edges[:-1] + widths / 2
                bars = axis.bar(
                    centers, frequency, width=widths * 0.54,
                    color=_wine_bar_colors(frequency), zorder=3,
                )
                if len(frequency) <= 8:
                    axis.bar_label(bars, labels=[str(n) if n else "" for n in frequency],
                                   padding=4, color=TABLE_CHART_INK, fontsize=9)
                    if series.nunique() > 1 and np.all(series % 1 == 0):
                        lows = np.ceil(edges[:-1])
                        highs = np.ceil(edges[1:]) - 1
                        highs[-1] = np.floor(edges[-1])
                        labels = [f"{int(lo)}" if lo == hi else f"{int(lo)}–{int(hi)}"
                                  for lo, hi in zip(lows, highs)]
                        if max(map(len, labels)) <= 14:
                            axis.set_xticks(centers, labels)
                axis.set_xlim(edges[0], edges[-1])
                measure_x = _pretty_measure(selected_x)
                axis.grid(False, axis="x")
                axis.set_title(f"Распределение «{measure_x}»{period}", loc="left", pad=9)
                axis.set_ylim(0, max(1, int(frequency.max())) * 1.25)
                axis.set_xlabel(measure_x)
                axis.set_ylabel("Число значений")
                axis.yaxis.set_major_locator(MaxNLocator(integer=True, min_n_ticks=1))
                description = (
                    f"Столбики показывают, сколько значений «{measure_x}» попало в каждый диапазон."
                )
            elif chart_type == "line":
                if not numeric_columns:
                    raise FileReadError("Для линейного графика нужен хотя бы один числовой столбец.")
                # Этап 10 (хотфикс 500): вырожденная пара — dataframe[[c, c]]
                # с дублирующимися именами даёт DataFrame вместо Series
                # (ValueError → 500); понятная ошибка вместо краша.
                if selected_x == selected_y:
                    raise FileReadError("Для линейного графика нужны ось и значение — разные столбцы.")
                plot_frame = dataframe[[selected_x, selected_y]].copy()
                plot_frame[selected_y] = pd.to_numeric(plot_frame[selected_y], errors="coerce")
                plot_frame = plot_frame.dropna(subset=[selected_y]).head(50)
                if plot_frame.empty:
                    raise FileReadError("Недостаточно данных для линейного графика.")
                line_x_values = plot_frame[selected_x].astype(str)
                axis.plot(
                    line_x_values,
                    plot_frame[selected_y],
                    color=CHART_COLORS["line"],
                    linewidth=2.0,  # эталон владельца: тонкая линия
                    marker="o",
                    markersize=5,
                    markerfacecolor=CHART_COLORS["copper"],
                    markeredgecolor=CHART_COLORS["line"],
                    markeredgewidth=1.0,
                    zorder=3,
                )
                # Эталон владельца: очень мягкая заливка под линией.
                axis.fill_between(
                    range(len(line_x_values)),
                    plot_frame[selected_y],
                    color=CHART_COLORS["fill"],
                    alpha=0.12,
                    zorder=2,
                )
                # Заголовок человеческим языком (+ период, если определён).
                if str(selected_x).strip().lower() in _DIMENSION_PLURAL:
                    line_title = f"{_title_measure()} по {_DIMENSION_PLURAL[str(selected_x).strip().lower()]}"
                else:
                    line_title = f"{_title_measure()} по «{selected_x}»"
                axis.set_title(line_title + period)
                axis.set_xlabel(selected_x)
                axis.set_ylabel(ylabel_text)
                axis.yaxis.set_major_formatter(plt.FuncFormatter(_axis_formatter))
                axis.tick_params(axis="x", rotation=35)
                # Раунд владельца: значения подписаны у точек (если их немного).
                if len(plot_frame) <= 15:
                    for x_label, point_y in zip(plot_frame[selected_x].astype(str), plot_frame[selected_y]):
                        axis.annotate(
                            _full_value_label(point_y, money),
                            (x_label, point_y),
                            textcoords="offset points",
                            xytext=(0, 8),
                            ha="center",
                            fontsize=9,
                            color="#243545",
                        )
                    line_top = float(plot_frame[selected_y].max()) * 1.15
                    if line_top > 0:
                        axis.set_ylim(top=line_top)
                description = f"Линейная динамика «{measure}» по оси «{selected_x}»{period}."
            elif chart_type == "pie":
                if not numeric_columns:
                    raise FileReadError("Для кругового графика нужен хотя бы один числовой столбец.")
                group_x = x_column or (dimension_columns or list(dataframe.columns))[0]
                group_y = y_column or numeric_columns[0]
                # Та же вырожденность (этап 10): ось == метрика → groupby падал
                # «not 1-dimensional» → 500; понятная ошибка вместо краша.
                if group_x == group_y:
                    raise FileReadError("Для кругового графика нужны категория и числовой столбец — разные.")
                grouped = (
                    dataframe[[group_x, group_y]]
                    .copy()
                    .dropna(subset=[group_x, group_y])
                    .groupby(group_x, dropna=True)[group_y]
                    .sum()
                    .sort_values(ascending=False)
                    .head(8)
                )
                if grouped.empty:
                    raise FileReadError("Недостаточно данных для кругового графика.")
                axis.pie(
                    grouped.values,
                    labels=grouped.index.astype(str),
                    autopct="%1.1f%%",
                    colors=CATEGORY_PALETTE[: len(grouped)],
                    startangle=90,
                    wedgeprops={"edgecolor": "#ffffff", "linewidth": 1.2},
                )
                pie_measure = _pretty_measure(group_y)
                if str(group_x).strip().lower() in _DIMENSION_PLURAL:
                    pie_title = "Структура " + (f"{pie_measure.lower()} " if not _moneyish(group_y) else "")                         + "по " + _DIMENSION_PLURAL[str(group_x).strip().lower()]
                else:
                    pie_title = f"Доли «{pie_measure}» по «{group_x}»"
                axis.set_title(pie_title + period)
                axis.axis("equal")
                description = f"Доли «{pie_measure}» по категориям «{group_x}» (топ-8){period}."
            elif chart_type == "scatter":
                if len(numeric_columns) < 2:
                    raise FileReadError("Для точечного графика нужны минимум два числовых столбца.")
                scatter_x = x_column if x_column in numeric_columns else numeric_columns[0]
                scatter_y = (
                    y_column
                    if y_column in numeric_columns and y_column != scatter_x
                    else next((col for col in numeric_columns if col != scatter_x), numeric_columns[0])
                )
                plot_frame = dataframe[[scatter_x, scatter_y]].dropna()
                if plot_frame.empty:
                    raise FileReadError("Недостаточно данных для точечного графика.")
                axis.scatter(
                    plot_frame[scatter_x],
                    plot_frame[scatter_y],
                    color=CHART_COLORS["fill"],
                    edgecolor=CHART_COLORS["line"],
                    alpha=0.75,
                )
                axis.set_title(f"«{_pretty_measure(scatter_y)}» и «{_pretty_measure(scatter_x)}»: связь")
                axis.set_xlabel(scatter_x)
                axis.set_ylabel(scatter_y)
                description = f"Связь между «{scatter_x}» и «{scatter_y}»."
            else:  # bar
                if numeric_columns:
                    group_x = x_column or (dimension_columns or list(dataframe.columns))[0]
                    group_y = y_column or numeric_columns[0]
                    # Вырожденная группировка (этап 10): ось == метрика (одна
                    # числовая колонка в файле) → groupby падал
                    # «Grouper not 1-dimensional» → 500 на /results.
                    # Понятная ошибка; дефолт-графики её просто пропускают.
                    if group_x == group_y:
                        raise FileReadError(
                            f"Для столбчатой диаграммы нужны категория и число — разные столбцы "
                            f"(в файле это один столбец «{group_x}»)."
                        )
                    # Семантика осознанно (контрольная GLM): денежные метрики СКЛАДЫВАЮТСЯ
                    # («Сумма/Выручка по категориям»), прочие — СРЕДНЕЕ с честным заголовком.
                    group_money = _moneyish(group_y)
                    clean = dataframe[[group_x, group_y]].dropna(subset=[group_x, group_y])
                    per_row = not clean[group_x].duplicated().any() and len(clean) <= 20
                    grouped = clean.groupby(group_x, sort=False, dropna=True)[group_y].agg(
                        "sum" if group_money else "mean"
                    )
                    group_count = len(grouped)
                    if not per_row:
                        grouped = grouped.sort_values(ascending=False).head(12)
                    if grouped.empty:
                        raise FileReadError("Недостаточно данных для столбчатого графика.")
                    bars = axis.bar(
                        grouped.index.astype(str),
                        grouped.values,
                        width=0.76,
                        color=_wine_bar_colors(grouped.values),
                        zorder=3,
                    )
                    total = float(grouped.values.sum()) if grouped.values.sum() > 0 else 0.0
                    labels = [
                        _full_value_label(value, group_money)
                        + (f" ({value / total * 100:.1f}%)".replace(".", ",") if group_money and total > 0 else "")
                        for value in grouped.values
                    ]
                    axis.bar_label(bars, labels=labels, padding=3, fontsize=9, color=TABLE_CHART_INK)
                    bar_top = float(grouped.values.max()) * 1.18
                    if bar_top > 0:
                        axis.set_ylim(top=bar_top)  # 0/отрицательные не сплющиваем (контрольная GLM)
                    dimension_title = _DIMENSION_PLURAL.get(
                        str(group_x).strip().lower(), "по «" + str(group_x) + "»"
                    )
                    if per_row:
                        axis.set_ylabel(ylabel_text)
                        axis.set_title(f"{measure} по «{group_x}»{period}")
                        description = f"Все {group_count} значений «{measure}» в порядке исходной таблицы."
                    elif group_money:
                        axis.set_ylabel(ylabel_text)
                        axis.yaxis.set_major_formatter(plt.FuncFormatter(_axis_formatter))
                        bar_title = f"{_title_measure()} по «{group_x}»"
                        if str(group_x).strip().lower() in _DIMENSION_PLURAL:
                            bar_title = f"{_title_measure()} по {dimension_title}"
                        description = f"Суммы «{_title_measure()}» по категориям «{group_x}»{period}."
                    else:
                        axis.set_ylabel(f"Среднее {measure}")
                        bar_title = f"Среднее {measure.lower()} по «{group_x}»"
                        if str(group_x).strip().lower() in _DIMENSION_PLURAL:
                            bar_title = f"Среднее {measure.lower()} по {dimension_title}"
                        description = f"Средние значения «{measure}» по категориям «{group_x}»{period}."
                    if not per_row:
                        axis.set_title(bar_title + period)
                        if group_count > len(grouped):
                            description += f" Показаны {len(grouped)} из {group_count} категорий."
                    # Скруглённые верхние углы — после установленных лимитов (эталон владельца).
                    _round_bar_tops(axis, bars)
                else:
                    counts = dataframe[selected_x].astype(str).value_counts().head(12)
                    bars = axis.bar(counts.index, counts.values, width=0.76,
                                    color=_wine_bar_colors(counts.values), zorder=3)
                    axis.bar_label(bars, padding=3, fontsize=9, color=TABLE_CHART_INK)
                    axis.set_ylim(0, max(counts.values) * 1.2)
                    axis.set_ylabel("Количество")
                    axis.set_title(f"Частоты по «{selected_x}»{period}")
                    axis.yaxis.set_major_formatter(plt.FuncFormatter(_axis_formatter))
                    description = f"Частоты по колонке «{selected_x}»{period}."
                axis.tick_params(axis="x", rotation=30)

            if chart_type in {"histogram", "bar"}:
                for side in ("left", "bottom"):
                    axis.spines[side].set_color("#c6af9d")
                for location in ("left", "center"):
                    title = axis.get_title(loc=location)
                    if title:
                        axis.set_title(title, loc=location, pad=9, color=TABLE_CHART_INK)

            source = self.file_service.source_caption(stored_file)
            figure.suptitle(
                source, x=0.055, y=0.985, ha="left", fontsize=11,
                color=TABLE_CHART_INK if chart_type in {"histogram", "bar"} else "#526778",
            )
            figure.tight_layout(rect=(0, 0, 1, 0.93))
            figure.savefig(output_path, bbox_inches="tight")

        title, download_name = self.file_service.artifact_display(stored_file, file_name)
        return {
            "title": RU_CHART[chart_type].capitalize(),
            "display_name": title,
            "download_name": download_name,
            "description": description,
            "file_name": file_name,
            "relative_path": f"outputs/{file_name}",
            "storage_url": f"/storage/outputs/{file_name}",
            "download_url": f"/download/{file_name}",
        }

    def _generate_image_chart(self, stored_file: StoredFile, chart_type: str) -> dict[str, Any]:
        image = self.file_service.open_image(stored_file)
        array = np.array(image)
        grayscale = np.array(image.convert("L"))
        file_name = self._build_output_name(stored_file.file_id, chart_type, "png")
        output_path = self.settings.output_dir / file_name
        description = ""

        with self._figure() as (figure, axis):
            if chart_type == "histogram":
                axis.hist(grayscale.ravel(), bins=32, color=CHART_COLORS["fill"], edgecolor=CHART_COLORS["line"])
                axis.set_title("Гистограмма яркости пикселей")
                axis.set_xlabel("Интенсивность")
                axis.set_ylabel("Пикселей")
                description = "Распределение интенсивности пикселей изображения."
            elif chart_type == "bar":
                if array.ndim == 2:
                    labels = ["L"]
                    values = [grayscale.mean()]
                    colors = [CHART_COLORS["line"]]
                else:
                    labels = list(image.getbands())
                    values = [array[:, :, index].mean() for index in range(array.shape[2])]
                    colors = [CHART_COLORS["line"], CHART_COLORS["fill"], CHART_COLORS["copper"], CHART_COLORS["bright"]][: len(labels)]
                axis.bar(labels, values, color=colors, edgecolor=CHART_COLORS["line"])
                axis.set_title("Средние значения каналов")
                axis.set_ylabel("Среднее значение")
                description = "Средние значения по каналам изображения."
            else:
                profile = grayscale.mean(axis=0)
                axis.plot(np.arange(len(profile)), profile, color=CHART_COLORS["line"], linewidth=2.0)
                axis.set_title("Профиль яркости по горизонтали")
                axis.set_xlabel("Координата X")
                axis.set_ylabel("Средняя яркость")
                description = "Средняя яркость по горизонтальной оси изображения."

            source = self.file_service.source_caption(stored_file)
            figure.suptitle(source, x=0.055, y=0.985, ha="left", fontsize=11, color="#526778")
            figure.tight_layout(rect=(0, 0, 1, 0.93))
            figure.savefig(output_path, bbox_inches="tight")

        title, download_name = self.file_service.artifact_display(stored_file, file_name)
        return {
            "title": RU_CHART[chart_type].capitalize(),
            "display_name": title,
            "download_name": download_name,
            "description": description,
            "file_name": file_name,
            "relative_path": f"outputs/{file_name}",
            "storage_url": f"/storage/outputs/{file_name}",
            "download_url": f"/download/{file_name}",
        }

    def _build_output_name(self, file_id: str, artifact_type: str, extension: str) -> str:
        timestamp = datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S")
        return f"{file_id}__{artifact_type}__{timestamp}.{extension}"