from __future__ import annotations

import os
import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BASE_DIR / ".env")

SIZE_PATTERN = re.compile(r"^\s*(\d+)\s*(B|KB|MB|GB)?\s*$", re.IGNORECASE)
SIZE_UNITS = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}

# Финальный текст при исчерпании бесплатного демо-доступа (этап 3).
# Читается из env при вызове (конфиг-кэш не держит): DEMO_LIMIT_TEXT.
_DEMO_LIMIT_TEXT_DEFAULT = (
    "Вы использовали бесплатный демонстрационный доступ к AI Data Assistant.\n\n"
    "Если вам необходим регулярный анализ документов, расширенный доступ или "
    "индивидуальное решение для вашего бизнеса, свяжитесь с разработчиком.\n\n"
    "Telegram: @example_support | Email: support@example.com | example.com"
)


def demo_limit_text() -> str:
    """Текст исчерпания демо-доступа: env DEMO_LIMIT_TEXT, иначе финальный текст ТЗ."""
    return os.getenv("DEMO_LIMIT_TEXT", "") or _DEMO_LIMIT_TEXT_DEFAULT


def parse_size_to_bytes(raw_value: str) -> int:
    match = SIZE_PATTERN.match(raw_value or "")
    if not match:
        raise ValueError(f"Invalid size format: {raw_value!r}")
    amount = int(match.group(1))
    unit = (match.group(2) or "B").upper()
    return amount * SIZE_UNITS[unit]


@dataclass(frozen=True)
class Settings:
    app_name: str
    app_host: str
    app_port: int
    max_file_size: str
    max_file_size_bytes: int
    upload_dir: Path
    output_dir: Path
    storage_dir: Path
    templates_dir: Path
    static_dir: Path
    examples_dir: Path
    log_level: str
    openai_api_key: str | None
    openai_model: str
    openai_max_history_messages: int
    openai_base_url: str | None
    demo_message_limit: int
    demo_max_documents: int
    demo_session_ttl_hours: int
    cleanup_ttl_hours: int
    cleanup_interval_minutes: int
    cleanup_enabled: bool
    demo_model_daily_budget: int
    demo_model_monthly_budget: int
    demo_max_output_tokens: int
    demo_max_input_tokens: int
    demo_max_concurrent_ai: int
    proxyapi_price_input_per_1k: float
    proxyapi_price_output_per_1k: float
    proxyapi_price_currency: str
    analytics_retention_days: int
    yandex_api_key: str | None = None
    yandex_folder_id: str | None = None
    yandex_model: str = "yandexgpt/latest"
    yandex_price_input_per_1k: float | None = None
    yandex_price_output_per_1k: float | None = None

@lru_cache
def get_settings() -> Settings:
    upload_dir = BASE_DIR / os.getenv("UPLOAD_DIR", "storage/uploads")
    output_dir = BASE_DIR / os.getenv("OUTPUT_DIR", "storage/outputs")
    return Settings(
        app_name=os.getenv("APP_NAME", "Data Assistant"),
        app_host=os.getenv("APP_HOST", "0.0.0.0"),
        app_port=int(os.getenv("APP_PORT", "8000")),
        max_file_size=os.getenv("MAX_FILE_SIZE", "10MB"),
        max_file_size_bytes=parse_size_to_bytes(os.getenv("MAX_FILE_SIZE", "10MB")),
        upload_dir=upload_dir,
        output_dir=output_dir,
        storage_dir=BASE_DIR / "storage",
        templates_dir=BASE_DIR / "templates",
        static_dir=BASE_DIR / "static",
        examples_dir=BASE_DIR / os.getenv("EXAMPLES_DIR", "examples"),
        log_level=os.getenv("LOG_LEVEL", "INFO"),
        openai_api_key=os.getenv("OPENAI_API_KEY"),
        openai_base_url=os.getenv("OPENAI_BASE_URL"),
        # Основная модель — gpt-5.4-mini (решение владельца, 25.11.2026, практическое
        # тестирование качества; демо подорожало по сравнению с прежней моделью — осознанно).
        openai_model=os.getenv("OPENAI_MODEL", "gpt-5.4-mini"),
        openai_max_history_messages=int(os.getenv("OPENAI_MAX_HISTORY_MESSAGES", "8")),
        demo_message_limit=int(os.getenv("DEMO_MESSAGE_LIMIT", "5")),
        demo_max_documents=int(os.getenv("DEMO_MAX_DOCUMENTS", "1")),
        demo_session_ttl_hours=int(os.getenv("DEMO_SESSION_TTL_HOURS", "24")),
        cleanup_ttl_hours=int(os.getenv("CLEANUP_TTL_HOURS", "24")),
        cleanup_interval_minutes=int(os.getenv("CLEANUP_INTERVAL_MINUTES", "60")),
        cleanup_enabled=os.getenv("CLEANUP_ENABLED", "1") != "0",
        # Ревью (GLM #6): глобальный суточный стоп-кран расходов (вызовы/день).
        demo_model_daily_budget=int(os.getenv("DEMO_MODEL_DAILY_BUDGET", "200")),
        # Этап 4: месячный стоп-кран (вызовы/месяц), ограничение токенов запроса,
        # параллельные вызовы модели, тарифы ProxyAPI (₽/1K; проверено 25.11.2026,
        # proxyapi.ru/models/openai: gpt-5.4-mini — 230 ₽ вход / 1370 ₽ выход за 1M,
        # с НДС = 0.23 ₽/1K входа, 1.37 ₽/1K выхода).
        demo_model_monthly_budget=int(os.getenv("DEMO_MODEL_MONTHLY_BUDGET", "1200")),
        demo_max_output_tokens=int(os.getenv("DEMO_MAX_OUTPUT_TOKENS", "800")),
        demo_max_input_tokens=int(os.getenv("DEMO_MAX_INPUT_TOKENS", "20000")),
        demo_max_concurrent_ai=int(os.getenv("DEMO_MAX_CONCURRENT_AI", "2")),
        proxyapi_price_input_per_1k=float(os.getenv("PROXYAPI_PRICE_INPUT_PER_1K", "0.23")),
        proxyapi_price_output_per_1k=float(os.getenv("PROXYAPI_PRICE_OUTPUT_PER_1K", "1.37")),
        proxyapi_price_currency=os.getenv("PROXYAPI_PRICE_CURRENCY", "RUB"),
        # Этап 5: срок хранения внутренней аналитики (events + api_usage), дней.
        # Ретеншн меньше 31 невозможен (clamp в cleanup_service до 31): месяц длится
        # до 31 дня — иначе удаление api_usage восстановило бы месячный стоп-кран
        # посреди живого месяца (нарушение «очистка не восстанавливает лимиты»).
        # 0 = ретеншн выключен; budget_counters не трогаются при любом значении.
        analytics_retention_days=int(os.getenv("ANALYTICS_RETENTION_DAYS", "90")),
        yandex_api_key=(os.getenv("YANDEX_API_KEY") or "").strip() or None,
        yandex_folder_id=(os.getenv("YANDEX_FOLDER_ID") or "").strip() or None,
        yandex_model=(os.getenv("YANDEX_MODEL") or "").strip() or "yandexgpt/latest",
        yandex_price_input_per_1k=(float(os.environ["YANDEX_PRICE_INPUT_PER_1K"]) if os.getenv("YANDEX_PRICE_INPUT_PER_1K") else None),
        yandex_price_output_per_1k=(float(os.environ["YANDEX_PRICE_OUTPUT_PER_1K"]) if os.getenv("YANDEX_PRICE_OUTPUT_PER_1K") else None),
    )
