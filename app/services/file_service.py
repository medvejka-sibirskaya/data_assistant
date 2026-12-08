from __future__ import annotations

import asyncio
import json
import logging
import mimetypes
import re
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import uuid4

import numpy as np
import pandas as pd
from fastapi import UploadFile
from PIL import Image, UnidentifiedImageError

from app.core.config import Settings, get_settings
from app.core.view_format import RU_CHART
from app.services.pdf_table_service import PDFTableError, extract_pdf_page

try:  # python-docx может быть не установлен — тогда читаем только таблицы/изображения.
    from docx import Document
except ImportError:  # pragma: no cover
    Document = None  # type: ignore[assignment]


logger = logging.getLogger(__name__)


class FileServiceError(Exception):
    """Base file service error."""


class UnsupportedFileError(FileServiceError):
    """Raised when the file extension is not supported."""


class FileTooLargeError(FileServiceError):
    """Raised when the file is larger than the configured limit."""


class EmptyFileError(FileServiceError):
    """Raised when the uploaded file is empty."""


class FileReadError(FileServiceError):
    """Raised when the file cannot be parsed."""


SUPPORTED_EXTENSIONS = {
    ".csv": "table",
    ".xlsx": "table",
    ".json": "table",
    ".docx": "document",
    ".pdf": "table",
    ".png": "image",
    ".jpg": "image",
    ".jpeg": "image",
    ".bmp": "image",
    ".gif": "image",
    ".webp": "image",
}


def _safe_name(filename: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "_", filename.strip()) or "upload"


def _utc_now() -> str:
    return datetime.now(tz=UTC).isoformat()


@dataclass
class StoredFile:
    file_id: str
    original_name: str
    saved_name: str
    extension: str
    content_type: str
    size_bytes: int
    kind: str
    created_at: str
    absolute_path: str
    relative_path: str
    session_id: str | None = None
    pdf_table: dict[str, Any] | None = None
    pdf_extra_tables: list[dict[str, Any]] | None = None
    pdf_warnings: list[str] | None = None

    @property
    def path(self) -> Path:
        return Path(self.absolute_path)


class FileService:
    def __init__(self, settings: Settings | None = None) -> None:
        self.settings = settings or get_settings()

    def ensure_storage(self) -> None:
        self.settings.upload_dir.mkdir(parents=True, exist_ok=True)
        self.settings.output_dir.mkdir(parents=True, exist_ok=True)

    async def save_upload(
        self, upload: UploadFile, session_id: str | None = None, *, pdf_page: str = ""
    ) -> StoredFile:
        self.ensure_storage()

        original_name = upload.filename or "upload"
        extension = Path(original_name).suffix.lower()
        kind = SUPPORTED_EXTENSIONS.get(extension)
        if not kind:
            if extension == ".doc":
                raise UnsupportedFileError(
                    "Формат .doc не поддерживается. Откройте файл в Word или LibreOffice "
                    "и сохраните как .docx (Файл → Сохранить как → .docx), затем загрузите снова."
                )
            if extension == ".xls":
                raise UnsupportedFileError(
                    "Формат .xls не поддерживается. Пересохраните файл как .xlsx "
                    "(Файл → Сохранить как → Книга Excel), затем загрузите снова."
                )
            raise UnsupportedFileError(
                "Поддерживаются CSV, Excel (.xlsx), JSON, PDF с таблицей, документы DOCX и изображения PNG/JPG/JPEG/BMP/GIF/WEBP."
            )

        file_id = uuid4().hex
        safe_name = _safe_name(Path(original_name).name)
        saved_name = f"{file_id}_{safe_name}"
        destination = self.settings.upload_dir / saved_name
        total_size = 0

        try:
            with destination.open("wb") as buffer:
                while chunk := await upload.read(1024 * 1024):
                    total_size += len(chunk)
                    if total_size > self.settings.max_file_size_bytes:
                        raise FileTooLargeError(
                            f"Размер файла превышает лимит {self.settings.max_file_size}."
                        )
                    buffer.write(chunk)
        except FileTooLargeError:
            destination.unlink(missing_ok=True)
            raise
        finally:
            await upload.close()

        if total_size == 0:
            destination.unlink(missing_ok=True)
            raise EmptyFileError("Файл пустой. Загрузите файл с данными.")

        pdf_table = None
        pdf_extra_tables = None
        pdf_warnings = None
        if extension == ".pdf":
            try:
                extracted = await asyncio.to_thread(extract_pdf_page, destination, pdf_page)
                pdf_table, *pdf_extra_tables = extracted["tables"]
                pdf_warnings = extracted["warnings"]
            except PDFTableError as exc:
                destination.unlink(missing_ok=True)
                raise FileReadError(str(exc)) from None
            except (Exception, asyncio.CancelledError):
                destination.unlink(missing_ok=True)
                raise
        else:
            self._verify_content(destination, kind)

        content_type = upload.content_type or mimetypes.guess_type(destination.name)[0] or "application/octet-stream"
        stored_file = StoredFile(
            file_id=file_id,
            original_name=original_name,
            saved_name=saved_name,
            extension=extension,
            content_type=content_type,
            size_bytes=total_size,
            kind=kind,
            created_at=_utc_now(),
            absolute_path=str(destination),
            relative_path=f"uploads/{saved_name}",
            session_id=session_id,
            pdf_table=pdf_table,
            pdf_extra_tables=pdf_extra_tables or None,
            pdf_warnings=pdf_warnings or None,
        )
        self._write_metadata(stored_file)
        logger.info("Saved upload %s (%s)", stored_file.file_id, stored_file.original_name)
        return stored_file

    def _verify_content(self, path: Path, kind: str) -> None:
        """Содержимое должно соответствовать расширению: пробуем открыть тем же
        стеком, которым файл будут читать дальше. Содержимое, объявленное
        клиентом (content_type), не является гарантией.

        Нулевой байт здесь проверяем только у текстовых табличных форматов:
        валидные PNG/JPEG и DOCX (zip) содержат \\x00 легально.
        """
        try:
            if kind == "image":
                with Image.open(path) as img:
                    img.verify()
            elif kind == "document":
                self._verify_docx(path)
            else:
                self._verify_table(path)
        except FileServiceError:
            path.unlink(missing_ok=True)
            logger.warning("Отклонён файл %s: содержимое не соответствует формату.", path.name)
            raise
        except Exception:
            path.unlink(missing_ok=True)
            logger.warning(
                "Отклонён файл %s: не удалось разобрать содержимое.", path.name, exc_info=True
            )
            raise FileReadError("Содержимое файла не соответствует выбранному формату.") from None

    @staticmethod
    def _read_head(path: Path, size: int = 4096) -> bytes:
        with path.open("rb") as handle:
            return handle.read(size)

    @staticmethod
    def _verify_docx(path: Path) -> None:
        import zipfile

        with zipfile.ZipFile(path) as bundle:
            if "word/document.xml" not in bundle.namelist():
                raise FileReadError("Это не документ Word. Сохраните файл как .docx и загрузите снова.")

    @staticmethod
    def _verify_table(path: Path) -> None:
        suffix = path.suffix.lower()
        if suffix == ".xlsx":
            pd.read_excel(path, nrows=5)
            return
        if suffix == ".json":
            with path.open("r", encoding="utf-8-sig") as handle:
                json.load(handle)
            return
        # CSV и текст: файл текстовый по определению — нулевой байт означает
        # бинарный мусор; HTML/XML-страница под видом CSV тоже отклоняется.
        head = FileService._read_head(path)
        head_text = head.decode("utf-8", errors="replace")
        if b"\x00" in head:
            raise FileReadError("Содержимое файла не похоже на табличные данные.")
        if head_text.lstrip().lower().startswith(("<!doctype html", "<html", "<?xml")):
            raise FileReadError("Файл выглядит как HTML/XML-страница, а не табличные данные.")
        # Читаем с диска, а не из обрезанной головы: pandas сам остановится
        # после nrows, а многострочные поля в кавычках не порвутся.
        pd.read_csv(path, nrows=5, encoding="utf-8-sig")

    def get_file(self, file_id: str) -> StoredFile:
        parent, sep, table_number = file_id.partition("__pdf-")
        if sep:
            if len(parent) != 32 or any(c not in "0123456789abcdef" for c in parent) or not table_number.isascii() or not table_number.isdigit() or len(table_number) > 2:
                raise FileReadError("Таблица не найдена.")
            stored_file = self.get_file(parent)
            for view in self.pdf_table_views(stored_file):
                if view.file_id == file_id:
                    return view
            raise FileReadError("Таблица не найдена.")
        metadata_path = self.settings.upload_dir / f"{file_id}.json"
        if not metadata_path.exists():
            raise FileReadError("Файл не найден или срок хранения истек.")
        return StoredFile(**json.loads(metadata_path.read_text(encoding="utf-8")))

    def pdf_table_views(self, stored_file: StoredFile) -> list[StoredFile]:
        """Separate datasets and artifacts, but only one uploaded file and quota slot."""
        parent_id = stored_file.file_id.split("__pdf-", 1)[0]
        root = self.get_file(parent_id) if parent_id != stored_file.file_id else stored_file
        return [root] + [
            replace(root, file_id=f"{root.file_id}__pdf-{table['number']}", pdf_table=table)
            for table in (root.pdf_extra_tables or [])
        ]

    def get_file_for_session(self, session_id: str | None, file_id: str) -> StoredFile:
        """Файл доступен только владеющей его сессии (UUID не считается авторизацией)."""
        stored_file = self.get_file(file_id)
        if not session_id or stored_file.session_id != session_id:
            raise FileReadError("Файл не найден или недоступен в вашей сессии.")
        return stored_file

    def read_dataframe(self, stored_file: StoredFile) -> pd.DataFrame:
        path = stored_file.path
        try:
            if stored_file.extension == ".csv":
                dataframe = pd.read_csv(path, low_memory=False)
            elif stored_file.extension in {".xlsx", ".xls"}:
                dataframe = pd.read_excel(path)
            elif stored_file.extension == ".pdf" and stored_file.pdf_table is not None:
                dataframe = pd.DataFrame(stored_file.pdf_table["rows"], columns=stored_file.pdf_table["columns"])
            elif stored_file.extension == ".json":
                dataframe = self._read_json(path)
            else:
                raise FileReadError("Этот файл не является табличным.")
        except (ValueError, TypeError, OSError, json.JSONDecodeError) as exc:
            logger.exception("Failed to read data file %s", stored_file.path)
            raise FileReadError("Не удалось прочитать файл. Проверьте формат и содержимое.") from exc

        if dataframe.empty:
            raise EmptyFileError("Таблица не содержит строк для анализа.")
        return dataframe

    def open_image(self, stored_file: StoredFile) -> Image.Image:
        try:
            image = Image.open(stored_file.path)
            image.load()
        except (FileNotFoundError, UnidentifiedImageError, OSError) as exc:
            logger.exception("Failed to open image %s", stored_file.path)
            raise FileReadError("Не удалось прочитать изображение.") from exc
        return image

    def read_document(self, stored_file: StoredFile) -> dict[str, Any]:
        """Извлечь текст и таблицы из DOCX."""
        if Document is None:
            raise FileReadError("Библиотека python-docx не установлена. Выполните `pip install python-docx`.")

        try:
            document = Document(str(stored_file.path))
        except Exception as exc:
            logger.exception("Failed to read document %s", stored_file.path)
            raise FileReadError("Не удалось прочитать документ. Проверьте, что файл не повреждён.") from exc

        paragraphs = [p.text.strip() for p in document.paragraphs if p.text.strip()]
        tables: list[list[list[str]]] = []
        for table in document.tables:
            rows = [[cell.text.strip() for cell in row.cells] for row in table.rows]
            if any(any(cell for cell in row) for row in rows):
                tables.append(rows)

        if not paragraphs and not tables:
            raise EmptyFileError("Документ не содержит текста или таблиц для анализа.")
        return {"paragraphs": paragraphs, "tables": tables}

    def build_preview_context(self, stored_file: StoredFile, rows: int = 15, *, table_page: int = 1) -> dict[str, Any]:
        base_context: dict[str, Any] = {
            "file": stored_file,
            "file_size_kb": round(stored_file.size_bytes / 1024, 2),
            "storage_url": f"/storage/{stored_file.relative_path}",
        }

        if stored_file.kind == "table":
            dataframe = self.read_dataframe(stored_file)
            columns = self.describe_columns(dataframe)
            page_count = max(1, (len(dataframe) + rows - 1) // rows)
            page = max(1, min(table_page, page_count)) if stored_file.pdf_table else 1
            preview = dataframe.iloc[(page - 1) * rows:page * rows]
            table_rows = [
                [self.format_value(value) for value in row]
                for row in preview.itertuples(index=False, name=None)
            ]
            numeric_columns = [item["name"] for item in columns if item["kind"] == "numeric"]
            dimension_columns = [item["name"] for item in columns if item["kind"] in {"categorical", "datetime"}]
            all_columns = [str(column) for column in dataframe.columns]
            return {
                **base_context,
                "kind": "table",
                "row_count": int(len(dataframe)),
                "column_count": int(len(dataframe.columns)),
                "columns": columns,
                "table_headers": all_columns,
                "table_rows": table_rows,
                **({"pdf_source_page": stored_file.pdf_table["page"], "table_page": page,
                    "table_page_count": page_count,
                    "pdf_table_number": stored_file.pdf_table.get("number", 1),
                    "pdf_warnings": stored_file.pdf_warnings,
                    "pdf_table_choices": [
                        {"id": view.file_id, "number": view.pdf_table.get("number", 1), "columns": view.pdf_table["columns"][:3]}
                        for view in self.pdf_table_views(stored_file)
                    ]} if stored_file.pdf_table else {}),
                "numeric_columns": numeric_columns,
                "dimension_columns": dimension_columns or all_columns,
                "recommended_x": (dimension_columns or all_columns or [""])[0],
                "recommended_y": (numeric_columns or all_columns or [""])[0],
            }

        if stored_file.kind == "document":
            doc = self.read_document(stored_file)
            paragraphs = doc["paragraphs"]
            tables = doc["tables"]
            full_text = "\n".join(paragraphs)
            word_count = len(re.findall(r"[A-Za-zА-Яа-яЁё0-9]+", full_text))
            return {
                **base_context,
                "kind": "document",
                "paragraphs": paragraphs[:20],
                "paragraph_count": len(paragraphs),
                "table_count": len(tables),
                "word_count": word_count,
                "char_count": len(full_text),
                "tables": tables[:3],
                "text_excerpt": full_text[:6000],
            }

        image = self.open_image(stored_file)
        array = np.array(image)
        channel_means = (
            np.round(array.reshape(-1, array.shape[-1]).mean(axis=0), 2).tolist()
            if array.ndim == 3
            else []
        )
        return {
            **base_context,
            "kind": "image",
            "image_width": image.width,
            "image_height": image.height,
            "image_mode": image.mode,
            "image_format": image.format or stored_file.extension.replace(".", "").upper(),
            "channel_means": channel_means,
        }

    def describe_columns(self, dataframe: pd.DataFrame) -> list[dict[str, Any]]:
        descriptions: list[dict[str, Any]] = []
        for column in dataframe.columns:
            series = dataframe[column]
            non_null = series.dropna()
            descriptions.append(
                {
                    "name": str(column),
                    "dtype": str(series.dtype),
                    "kind": self.detect_column_kind(series),
                    "missing": int(series.isna().sum()),
                    "sample": self.format_value(non_null.iloc[0]) if not non_null.empty else "—",
                }
            )
        return descriptions

    def detect_column_kind(self, series: pd.Series) -> str:
        if pd.api.types.is_numeric_dtype(series):
            return "numeric"
        if pd.api.types.is_datetime64_any_dtype(series):
            return "datetime"

        non_null = series.dropna()
        if non_null.empty:
            return "categorical"

        sample_values = non_null.astype(str).head(10)
        looks_date_like = (
            sample_values.str.contains(r"\d", regex=True).mean() >= 0.6
            and sample_values.str.contains(r"[-/:T]", regex=True).mean() >= 0.6
        )
        if looks_date_like:
            parsed_dates = pd.to_datetime(non_null, errors="coerce")
            if parsed_dates.notna().mean() >= 0.8:
                return "datetime"

        unique_ratio = non_null.nunique(dropna=True) / max(len(non_null), 1)
        return "categorical" if unique_ratio < 0.5 else "text"

    @staticmethod
    def source_caption(stored_file: StoredFile) -> str:
        """Human-readable source; the actual storage key and ACL stay unchanged."""
        source = Path(stored_file.original_name).stem
        source = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", source).strip(" .")[:90] or "Документ"
        if getattr(stored_file, "pdf_table", None) is not None:
            source += f" · Таблица {stored_file.pdf_table.get('number', 1)}"
        return source

    def artifact_display(self, stored_file: StoredFile, artifact_name: str) -> tuple[str, str]:
        suffix = Path(artifact_name).suffix.lower()
        chart_type = artifact_name.split("__")[-2] if "__" in artifact_name else ""
        if suffix == ".png":
            label = RU_CHART.get(chart_type, "график").capitalize()
        else:
            label = {".docx": "Отчёт", ".pdf": "Отчёт", ".md": "Выводы"}.get(suffix, "Результат")
        title = f"{self.source_caption(stored_file)} · {label}"
        return title, title + suffix

    def get_output_artifacts(self, file_id: str) -> dict[str, list[dict[str, str]]]:
        charts: list[dict[str, str]] = []
        reports: list[dict[str, str]] = []
        try:
            source_file = self.get_file(file_id)
        except FileReadError:
            source_file = None

        for artifact in sorted(self.settings.output_dir.glob(f"{file_id}__*"), reverse=True):
            if artifact.name[len(file_id) + 2:].startswith("pdf-"):
                continue
            title, download_name = self.artifact_display(source_file, artifact.name) if source_file else ("Результат", artifact.name)
            record = {
                "name": artifact.name,
                "display_name": title,
                "download_name": download_name,
                "file_name": artifact.name,
                "storage_url": f"/storage/outputs/{artifact.name}",
                "download_url": f"/download/{artifact.name}",
            }
            if artifact.suffix.lower() == ".png":
                charts.append(record)
            elif artifact.suffix.lower() in {".docx", ".pdf"}:
                reports.append(record)

        return {"charts": charts, "reports": reports}

    def format_value(self, value: Any) -> str:
        if value is None:
            return "—"
        if not isinstance(value, str) and pd.isna(value):
            return "—"
        if isinstance(value, float):
            return f"{value:,.3f}".replace(",", " ")
        if isinstance(value, (np.integer, int)):
            return f"{int(value):,}".replace(",", " ")
        if isinstance(value, pd.Timestamp):
            return value.strftime("%Y-%m-%d %H:%M:%S")
        return str(value)

    def _write_metadata(self, stored_file: StoredFile) -> None:
        metadata_path = self.settings.upload_dir / f"{stored_file.file_id}.json"
        payload = asdict(stored_file)
        for key in ("pdf_table", "pdf_extra_tables", "pdf_warnings"):
            if payload.get(key) is None:
                payload.pop(key)
        metadata_path.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def _read_json(self, path: Path) -> pd.DataFrame:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)

        if isinstance(payload, list):
            return pd.json_normalize(payload)
        if isinstance(payload, dict):
            if all(isinstance(value, list) for value in payload.values()):
                return pd.DataFrame(payload)
            return pd.json_normalize(payload)
        raise FileReadError("JSON должен содержать объект или массив объектов.")
