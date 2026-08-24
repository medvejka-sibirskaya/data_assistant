from __future__ import annotations

import logging
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import Any

import matplotlib

matplotlib.use("Agg")

import matplotlib.pyplot as plt
import numpy as np
import pandas as pd

from app.core.config import Settings, get_settings
from app.services.file_service import FileReadError, FileService, StoredFile


logger = logging.getLogger(__name__)

# Тёплая кремово-шоколадная палитра графиков (в тон интерфейсу, без холодных цветов).
CHART_COLORS = {
    "fill": "#b8935a",       # охра — основной цвет заливки
    "line": "#5c3a28",      # тёмный шоколад — линии/обводка
    "copper": "#a8703e",    # медный
    "bright": "#c96442",    # яркий акцент
    "muted": "#8c7361",     # приглушённый
    "tan": "#d9b48a",       # светлый беж
}
# Палитра для категориальных графиков (pie / multi-bar) — тёплая гармоника без зелёного.
CATEGORY_PALETTE = [
    "#5c3a28", "#a8703e", "#b8935a", "#c96442",
    "#8c5a3a", "#d9b48a", "#96754a", "#7a5238",
]

# Единое оформление matplotlib: тёплые цвета, чистые оси, лёгкая сетка.
plt.rcParams.update(
    {
        "font.family": "DejaVu Sans",
        "font.size": 11,
        "axes.edgecolor": "#8c7361",
        "axes.labelcolor": "#3e2a1d",
        "axes.titlecolor": "#3e2a1d",
        "axes.titleweight": "bold",
        "axes.titlesize": 13,
        "axes.spines.top": False,
        "axes.spines.right": False,
        "axes.grid": True,
        "grid.color": (62 / 255, 42 / 255, 29 / 255, 0.12),
        "grid.linestyle": "--",
        "grid.linewidth": 0.6,
        "xtick.color": "#5c3a28",
        "ytick.color": "#5c3a28",
        "figure.facecolor": "#f5ede2",
        "axes.facecolor": "#fbf6ef",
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
    ) -> dict[str, Any]:
        chart_type = chart_type.lower()
        if chart_type not in {"line", "bar", "histogram", "pie", "scatter"}:
            raise FileReadError("Поддерживаются только графики line, bar, histogram, pie и scatter.")

        if stored_file.kind == "document":
            raise FileReadError(
                "Графики строятся по табличным данным. Документ не подходит для построения графиков — "
                "доступны анализ, отчёт DOCX и markdown-сводка."
            )

        self.file_service.ensure_storage()
        if stored_file.kind == "table":
            chart = self._generate_table_chart(stored_file, chart_type, x_column, y_column)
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
    ) -> dict[str, Any]:
        dataframe = self.file_service.read_dataframe(stored_file)
        self._validate_columns(dataframe, x_column, y_column)
        columns = self.file_service.describe_columns(dataframe)
        numeric_columns = [item["name"] for item in columns if item["kind"] == "numeric"]
        dimension_columns = [item["name"] for item in columns if item["kind"] in {"categorical", "datetime"}]

        selected_x = x_column or (dimension_columns or list(dataframe.columns))[0]
        selected_y = y_column or (numeric_columns or list(dataframe.columns))[0]
        file_name = self._build_output_name(stored_file.file_id, chart_type, "png")
        output_path = self.settings.output_dir / file_name
        description = ""

        with self._figure() as (figure, axis):
            if chart_type == "histogram":
                if not numeric_columns:
                    raise FileReadError("Для гистограммы нужен хотя бы один числовой столбец.")
                selected_x = x_column or numeric_columns[0]
                series = pd.to_numeric(dataframe[selected_x], errors="coerce").dropna()
                if series.empty:
                    raise FileReadError("Недостаточно числовых значений для гистограммы.")
                bins = min(20, max(8, int(np.sqrt(len(series)))))
                axis.hist(series, bins=bins, color=CHART_COLORS["fill"], edgecolor=CHART_COLORS["line"])
                axis.set_title(f"Гистограмма: {selected_x}")
                axis.set_xlabel(selected_x)
                axis.set_ylabel("Частота")
                description = f"Распределение значений колонки «{selected_x}»."
            elif chart_type == "line":
                if not numeric_columns:
                    raise FileReadError("Для линейного графика нужен хотя бы один числовой столбец.")
                plot_frame = dataframe[[selected_x, selected_y]].copy()
                plot_frame[selected_y] = pd.to_numeric(plot_frame[selected_y], errors="coerce")
                plot_frame = plot_frame.dropna(subset=[selected_y]).head(50)
                if plot_frame.empty:
                    raise FileReadError("Недостаточно данных для линейного графика.")
                axis.plot(
                    plot_frame[selected_x].astype(str),
                    plot_frame[selected_y],
                    color=CHART_COLORS["line"],
                    linewidth=2.5,
                    marker="o",
                    markerfacecolor=CHART_COLORS["copper"],
                    markeredgecolor=CHART_COLORS["line"],
                )
                axis.set_title(f"Линейный график: {selected_y} по {selected_x}")
                axis.set_xlabel(selected_x)
                axis.set_ylabel(selected_y)
                axis.tick_params(axis="x", rotation=35)
                description = f"Линейная динамика «{selected_y}» по оси «{selected_x}»."
            elif chart_type == "pie":
                if not numeric_columns:
                    raise FileReadError("Для кругового графика нужен хотя бы один числовой столбец.")
                group_x = x_column or (dimension_columns or list(dataframe.columns))[0]
                group_y = y_column or numeric_columns[0]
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
                    wedgeprops={"edgecolor": "#fbf6ef", "linewidth": 1.2},
                )
                axis.set_title(f"Доли «{group_y}» по «{group_x}»")
                axis.axis("equal")
                description = f"Доли «{group_y}» по категориям «{group_x}» (топ-8)."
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
                axis.set_title(f"«{scatter_y}» от «{scatter_x}»")
                axis.set_xlabel(scatter_x)
                axis.set_ylabel(scatter_y)
                description = f"Связь между «{scatter_x}» и «{scatter_y}»."
            else:  # bar
                if numeric_columns:
                    group_x = x_column or (dimension_columns or list(dataframe.columns))[0]
                    group_y = y_column or numeric_columns[0]
                    grouped = (
                        dataframe[[group_x, group_y]]
                        .copy()
                        .dropna(subset=[group_x, group_y])
                        .groupby(group_x, dropna=True)[group_y]
                        .mean()
                        .sort_values(ascending=False)
                        .head(12)
                    )
                    if grouped.empty:
                        raise FileReadError("Недостаточно данных для столбчатого графика.")
                    axis.bar(
                        grouped.index.astype(str),
                        grouped.values,
                        color=CHART_COLORS["fill"],
                        edgecolor=CHART_COLORS["line"],
                    )
                    axis.set_ylabel(f"Среднее {group_y}")
                    axis.set_title(f"Столбцы: среднее «{group_y}» по «{group_x}»")
                    description = f"Средние значения «{group_y}» по категориям «{group_x}»."
                else:
                    counts = dataframe[selected_x].astype(str).value_counts().head(12)
                    axis.bar(counts.index, counts.values, color=CHART_COLORS["fill"], edgecolor=CHART_COLORS["line"])
                    axis.set_ylabel("Количество")
                    axis.set_title(f"Частоты: «{selected_x}»")
                    description = f"Частоты по колонке «{selected_x}»."
                axis.tick_params(axis="x", rotation=30)

            figure.tight_layout()
            figure.savefig(output_path, bbox_inches="tight")

        return {
            "title": f"{chart_type.title()} chart",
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

            figure.tight_layout()
            figure.savefig(output_path, bbox_inches="tight")

        return {
            "title": f"{chart_type.title()} chart",
            "description": description,
            "file_name": file_name,
            "relative_path": f"outputs/{file_name}",
            "storage_url": f"/storage/outputs/{file_name}",
            "download_url": f"/download/{file_name}",
        }

    def _build_output_name(self, file_id: str, artifact_type: str, extension: str) -> str:
        timestamp = datetime.now(tz=UTC).strftime("%Y%m%d%H%M%S")
        return f"{file_id}__{artifact_type}__{timestamp}.{extension}"