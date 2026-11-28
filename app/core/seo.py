"""SEO-настройки этапа 8: env читается на каждом вызове (кэш конфига не держит).

Пустое/некорректное значение — тихая деградация (canonical по дефолту,
Метрика и верификация отключены): сайт обязан работать без внешних сервисов.
"""
from __future__ import annotations

import os

DEFAULT_BASE_PUBLIC_URL = "https://data.example.com"

# Ревью 26.11 (п.1): canonical/OG — только для белого списка публичных путей,
# а не «для всех без noindex-флага»: 404/500-заглушки и будущие служебные
# страницы не должны получать self-canonical и индексироваться по умолчанию.
# Публичная главная открывает чат и памятку для нового посетителя.
_CANONICAL_PUBLIC_PATHS = frozenset({"/", "/examples"})


def base_public_url() -> str:
    """Публичный базовый URL (canonical, sitemap): env BASE_PUBLIC_URL, без хвостового слэша."""
    raw = (os.getenv("BASE_PUBLIC_URL", "") or "").strip().rstrip("/")
    return raw or DEFAULT_BASE_PUBLIC_URL


def page_is_public(path: str) -> bool:
    """Белый список индексируемых путей: каталог и три страницы примеров.

    Ревью 26.11 (п.1): инверсия seo_head — canonical/OG только здесь,
    всё остальное (сессии, lead, будущая админка, заглушки, «/») — noindex.
    """
    from app.services.examples_service import EXAMPLES

    if path in _CANONICAL_PUBLIC_PATHS:
        return True
    return any(path == f"/examples/{example.slug}" for example in EXAMPLES)


def yandex_metrika_id() -> str | None:
    """ID счётчика Яндекс Метрики (только ASCII-цифры); не задан или кривой — None (partial молчит).

    Ревью 26.11 (п.6): чистый isdigit() пропускает не-ASCII цифры (١٢ и т.п.) —
    в сниппет ушёл бы битый счётчик, поэтому ограничение двойное.
    """
    raw = (os.getenv("YANDEX_METRIKA_ID", "") or "").strip()
    return raw if (raw.isascii() and raw.isdigit()) else None


def yandex_verification() -> str | None:
    """Meta yandex-verification; не задан — тег не выводится (кабинет создаётся вручную)."""
    return (os.getenv("YANDEX_VERIFICATION_CODE", "") or "").strip() or None


def google_verification() -> str | None:
    """Meta google-site-verification; не задан — тег не выводится (кабинет создаётся вручную)."""
    return (os.getenv("GOOGLE_VERIFICATION_CODE", "") or "").strip() or None
