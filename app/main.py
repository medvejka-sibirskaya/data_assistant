from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import os
import time
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

from app.core.config import get_settings
from app.core.demo_gate import warn_fail_closed_at_startup
from app.core.logging import configure_logging
from app.core.session_service import (
    SESSION_COOKIE_NAME,
    get_client_ip,
    get_session_id,
    new_session_cookie,
    session_secret,
    trusted_networks,
)
from app.core.store import get_store
from app.core.visitor import visitor_id_for_ip
from app.routes.actions import router as actions_router
from app.routes.admin import router as admin_router
from app.routes.chat import router as chat_router
from app.routes.examples import router as examples_router
from app.routes.leads import router as leads_router
from app.routes.outbound import router as outbound_router
from app.routes.pages import router as pages_router
from app.routes.upload import router as upload_router
from app.services.cleanup_service import run_cleanup
from app.services.file_service import FileService

settings = get_settings()
logger = logging.getLogger(__name__)
http_logger = logging.getLogger("app.http")

# Хотфикс безопасности 24.11.2026: все пути, кроме публичной страницы и статики,
# закрыты (410) до реализации cookie-сессий и безопасной выдачи файлов (этапы 1–3 плана).
_MAINTENANCE_PAGE = (
    "<!doctype html><html lang=\"ru\"><meta charset=\"utf-8\">"
    "<meta name=\"robots\" content=\"noindex, nofollow\">"
    "<title>АИ-аналитик данных — сервис на модернизации</title>"
    "<style>body{font-family:sans-serif;max-width:40rem;margin:4rem auto;padding:0 1rem;line-height:1.6}"
    "a{color:#8b5e3c}</style>"
    "<h1>Сервис на модернизации</h1>"
    "<p>Загрузка документов и ИИ-запросы временно отключены — идёт доработка безопасности.</p>"
    "<p>Связаться с разработчиком: "
    "<a href=\"https://example.com/contact\">Telegram @example_support</a>, "
    "<a href=\"mailto:support@example.com\">support@example.com</a>, "
    "<a href=\"https://example.com/\">example.com</a>.</p>"
    "</html>"
)


@asynccontextmanager
async def lifespan(_: FastAPI):
    configure_logging()
    FileService(settings).ensure_storage()
    store = get_store()
    store.init()  # SQLite-хранилище демо (идемпотентно, путь: DB_PATH/storage/db/app.db)
    warn_fail_closed_at_startup()  # п.7 этапа 3: секреты не заданы при снятом турникете
    if settings.cleanup_ttl_hours < settings.demo_session_ttl_hours:
        # Ревью #11: данные умирают раньше, чем истекает демо-сессия —
        # не ошибка, но осознанный режим; документируем через WARNING.
        logger.warning(
            "CLEANUP_TTL_HOURS (%d) меньше DEMO_SESSION_TTL_HOURS (%d) — "
            "данные удаляются раньше истечения демо-сессии.",
            settings.cleanup_ttl_hours,
            settings.demo_session_ttl_hours,
        )
    cleanup_task: asyncio.Task | None = None
    if settings.cleanup_enabled:
        # Одноразовый прогон на старте + фоновая задача с интервалом
        # CLEANUP_INTERVAL_MINUTES; файлы/чаты старше CLEANUP_TTL_HOURS удаляются.
        try:
            logger.info("Очистка (старт): %s", _run_cleanup_once())
        except Exception:
            # Ревью #9: сбой стартовой очистки не должен развалить запуск приложения.
            logger.exception("Стартовая очистка упала — фоновый цикл продолжит попытки")
        cleanup_task = asyncio.create_task(_cleanup_loop())
    yield
    if cleanup_task is not None:
        cleanup_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await cleanup_task
    store.close()
    logger.info("Хранилище закрыто, фоновые задачи остановлены")


def _run_cleanup_once() -> dict[str, int]:
    """Один прогон очистки по настройкам; возвращает статистику для лога."""
    stats = run_cleanup(
        store=get_store(),
        upload_dir=settings.upload_dir,
        output_dir=settings.output_dir,
        chat_dir=settings.storage_dir / "chats",
        ttl_hours=settings.cleanup_ttl_hours,
        analytics_retention_days=settings.analytics_retention_days,
    )
    return {
        "uploads": stats.uploads,
        "outputs": stats.outputs,
        "chats": stats.chats,
        "sessions_finished": stats.sessions_finished,
        "events_deleted": stats.events_deleted,
        "api_usage_deleted": stats.api_usage_deleted,
    }


async def _cleanup_loop() -> None:
    """Фоновая очистка пользовательских данных (этап 3): интервал минуты, сбой — лог."""
    interval_minutes = max(1, settings.cleanup_interval_minutes)
    while True:
        await asyncio.sleep(interval_minutes * 60)
        try:
            logger.info("Очистка (интервал %d мин): %s", interval_minutes, await asyncio.to_thread(_run_cleanup_once))
        except Exception:
            logger.exception("Фоновая очистка упала; повтор на следующем интервале")


app = FastAPI(title=settings.app_name, lifespan=lifespan)


def _gate_enabled() -> bool:
    """Турникет хотфикса: по умолчанию включён, снимается на проде осознанно (этап 3)."""
    return os.getenv("MAINTENANCE_GATE", "1") != "0"


@app.middleware("http")
async def maintenance_gate(request: Request, call_next):
    if not _gate_enabled():
        return await call_next(request)
    path = request.url.path
    # /go/<target> (этап 5) открыт при закрытом турникете: маршрут не имеет
    # данных — только лог enum-цели и редирект на публичные контакты.
    # Решение владельца 26.11: /lead ЗА ТУРНИКЕТОМ до юрсогласования (этап 9/10) —
    # кнопки коммерческих блоков ведут на неё, публично она отдаёт 410;
    # события interest/lead.started в этот период не пишутся (ожидаемо).
    # /sitemap.xml (этап 8) — как /robots.txt: публичный SEO-файл без данных.
    if path == "/" or path.startswith(("/static/", "/go/")) or path in ("/robots.txt", "/sitemap.xml"):
        return await call_next(request)
    # Этап 6: страницы демо-примеров открыты при закрытом турникете — это
    # кэшированные артефакты без API, квот и персональных данных.
    if path == "/examples" or path.startswith("/examples/"):
        return await call_next(request)
    # Этап 9 (осознанно, решение владельца): /admin НЕ в whitelist — на проде
    # с турникетом он закрыт 410 со всем остальным; админка открывается
    # сниманием турникета (MAINTENANCE_GATE=0) после деплоя, см. чек-лист README.
    return HTMLResponse(_MAINTENANCE_PAGE, status_code=410)


def _header_debug_log(request: Request) -> None:
    """Диагностика цепочки Traefik -> Uvicorn (этап 2): включается env HEADER_DEBUG=1.

    Печатает: прямого клиента, X-Forwarded-For, входит ли прямой клиент
    в доверенные сети, выбранный IP и visitor_id — достаточно, чтобы по логам
    проверить, что подмена XFF не повышает доверие (правый край XFF — Traefik).
    """
    try:
        direct = request.client.host if request.client else ""
        try:
            in_trusted = bool(direct) and any(
                ipaddress.ip_address(direct) in network for network in trusted_networks()
            )
        except ValueError:
            in_trusted = False
        chosen_ip = get_client_ip(request)
        http_logger.info(
            "HEADER_DEBUG: direct=%s trusted=%s xff=%r chosen_ip=%s visitor_id=%s",
            direct,
            in_trusted,
            request.headers.get("x-forwarded-for", ""),
            chosen_ip,
            visitor_id_for_ip(chosen_ip),
        )
    except Exception:
        http_logger.exception("HEADER_DEBUG: не удалось разобрать заголовки запроса")


def _session_ttl_seconds() -> int:
    """TTL cookie в секундах; битое значение SESSION_TTL_HOURS не роняет запрос."""
    try:
        return int(os.getenv("SESSION_TTL_HOURS", "24")) * 3600
    except ValueError:
        return 24 * 3600


@app.middleware("http")
async def session_cookie(request: Request, call_next):
    """Защищённая cookie-сессия без регистрации: подпись HMAC, HttpOnly, SameSite.

    Для нового клиента идентификатор генерируется до обработки запроса и
    кладётся в request.state (его видит require_session), а сама cookie
    уезжает в ответе — первый запрос уже работает со своей сессией.
    """
    created_cookie: str | None = None
    if os.getenv("HEADER_DEBUG") == "1":
        _header_debug_log(request)
    if get_session_id(request) is None:
        created_cookie = new_session_cookie(session_secret())
        request.state.session_id = created_cookie.split(".", 1)[0]
    response = await call_next(request)
    if created_cookie is not None and not response.headers.get("cache-control"):
        response.set_cookie(
            key=SESSION_COOKIE_NAME,
            value=created_cookie,
            max_age=_session_ttl_seconds(),
            httponly=True,
            samesite="lax",
            secure=os.getenv("COOKIE_SECURE", "0") == "1",
            path="/",
        )
    return response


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
app.include_router(examples_router)
app.include_router(leads_router)
app.include_router(admin_router)
app.include_router(chat_router)
app.include_router(upload_router)
app.include_router(actions_router)
app.include_router(outbound_router)
app.mount("/static", StaticFiles(directory=str(settings.static_dir)), name="static")
