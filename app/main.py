from __future__ import annotations

import logging
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from app.core.config import get_settings
from app.core.logging import configure_logging
from app.routes.actions import router as actions_router
from app.routes.chat import router as chat_router
from app.routes.pages import router as pages_router
from app.routes.upload import router as upload_router
from app.services.file_service import FileService


settings = get_settings()
http_logger = logging.getLogger("app.http")


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    FileService(settings).ensure_storage()
    yield


app = FastAPI(title=settings.app_name, lifespan=lifespan)


@app.middleware("http")
async def log_requests(request: Request, call_next):
    """Логируем каждый запрос: метод/путь/статус/длительность; ошибки — с трассировкой."""
    start = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        duration_ms = (time.perf_counter() - start) * 1000
        http_logger.exception(
            "%s %s -> 500 %.0fms (unhandled)", request.method, request.url.path, duration_ms
        )
        raise

    duration_ms = (time.perf_counter() - start) * 1000
    status = response.status_code
    if status >= 500:
        http_logger.error("%s %s -> %s %.0fms", request.method, request.url.path, status, duration_ms)
    elif status >= 400:
        http_logger.warning("%s %s -> %s %.0fms", request.method, request.url.path, status, duration_ms)
    else:
        http_logger.debug("%s %s -> %s %.0fms", request.method, request.url.path, status, duration_ms)
    return response


app.include_router(pages_router)
app.include_router(chat_router)
app.include_router(upload_router)
app.include_router(actions_router)
app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
app.mount("/storage", StaticFiles(directory=str(settings.storage_dir)), name="storage")
