"""Публичные страницы демо-примеров (этап 6): /examples, /examples/{slug},
/examples/{slug}/download.

Страницы рендерятся из закэшированных артефактов (scripts/build_examples.py):
никаких обращений к модели, без создания демо-сессии и списания квоты —
работают и при исчерпанном лимите, и под MAINTENANCE_GATE=1 (whitelist в
app/main.py). Исходный файл отдаётся FileResponse из examples/.

События аналитики: example/example_viewed (с дедупом как у outbound —
не чаще 1 раза на identity+slug+UTC-день, ревью GLM-11) и
example/example_downloaded; meta slug, enum из каталога.
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import FileResponse

from app.core.config import get_settings
from app.core.demo_gate import get_visitor
from app.core.session_service import get_session_id
from app.core.store import get_store
from app.routes.pages import ai_service, render_page
from app.services.analytics_service import record_event

logger = logging.getLogger(__name__)
from app.services.examples_service import (
    EXAMPLES,
    example_catalog_view,
    get_example,
    result_for_slug,
    source_file_path,
)

settings = get_settings()

router = APIRouter()


def _event(request: Request, name: str, slug: str) -> None:
    """Событие интереса: enum name + slug.

    record_event сам глотает свои сбои (аналитика не критична), но
    подстраховка явным try/except — по ревью GLM-9: сбой записи события
    не должен ломать страницу примера ни при каком раскладе.
    """
    try:
        visitor_id = get_visitor(request)
        session_id = get_session_id(request) or getattr(request.state, "session_id", None)
        record_event(get_store(), "example", name, visitor_id=visitor_id,
                     session_id=session_id, meta={"slug": slug})
    except Exception:  # аналитика никогда не роняет страницу (BLE001 отглушён logger)
        # Ревью 26.11 (S110): сбой глотается осознанно, но остаётся в логах для диагностики.
        logger.debug("Событие примера не записано: name=%s", name, exc_info=True)


@router.get("/examples")
async def examples_index(request: Request):
    return render_page(
        request,
        "examples.html",
        "examples.html",  # HX-запрос рендерит тот же шаблон (ревью GLM-3): отдельный партиал не нужен
        {
            "request": request,
            "page_title": "Демонстрационные примеры — AI Data Assistant",
            "page_description": (
                "Готовые демо-примеры работы ИИ-ассистента с данными на русском: "
                "анализ продаж, расходов и опроса сотрудников — статистика, графики "
                "и DOCX-отчёт по каждому файлу."
            ),
            "ai_model": ai_service.model_name,
            "examples": [example_catalog_view(example) for example in EXAMPLES],
        },
    )


@router.get("/examples/{slug}")
async def example_detail(request: Request, slug: str):
    example = get_example(slug)
    if example is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пример не найден.")
    result = result_for_slug(slug, settings.static_dir / "examples_cache")
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пример ещё не собран.")
    _event(request, "example_viewed", slug)
    return render_page(
        request,
        "examples_detail.html",
        "examples_detail.html",  # HX-запрос рендерит тот же шаблон (ревью GLM-3)
        {
            "request": request,
            "page_title": f"{example.title} — пример AI Data Assistant",
            "page_description": example.blurb,
            "ai_model": ai_service.model_name,
            "example": example_catalog_view(example),
            "result": result,
        },
    )


@router.get("/examples/{slug}/download")
async def example_download(request: Request, slug: str):
    example = get_example(slug)
    if example is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Пример не найден.")
    path = source_file_path(example, settings.examples_dir)
    if not path.is_file():
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Файл примера не найден.")
    _event(request, "example_downloaded", slug)
    return FileResponse(path=path, filename=example.file_name)
