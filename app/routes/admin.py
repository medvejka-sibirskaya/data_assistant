"""Админ-панель (этап 9): вход по паролю, сводка, заявки, CSV-экспорт,
восстановление гостевых квот, журнал аудит.

Вход: POST /admin/auth сверяет пароль с env ADMIN_PASSWORD и выдаёт подписанную
cookie admin_session (HMAC от env ADMIN_SESSION_SECRET, HttpOnly,
SameSite=Strict, TTL 12 ч). Защита перебора: максимум 5 неудач в час на IP
(Store.admin_auth_gate: ключ kv — sha256(ip), адрес не хранится; чистка
записей старше 2 ч; check+append атомарны — workers>1 безопасны) + мягкая
пауза ~1.5 с на каждую попытку. Пустой ADMIN_PASSWORD — вход запрещён целиком
(fail-closed): пароль не поднимается из «дефолтного» значения.

CSRF: POST-эндпоинты проверяют Origin (если браузер его прислал) —
отклонение чужого источника; SameSite=Strict закрывает остальные
кросс-сайтовые сценарии (замечание в отчёте этапа 9: заголовок Cookie
без Origin браузером не присылается, полагаемся на Strict).

/admin НЕ в whitelist турникета (app/main.py): на проде с MAINTENANCE_GATE=1
отдаёт 410 вместе со всем остальным; осознанное решение владельца — админку
открывать после деплоя снятием турникета (см. чек-лист в README/САММАРИ).
noindex не нужен флагом: /admin вне белого списка page_is_public (seo_head).
"""
from __future__ import annotations

import asyncio
import csv
import hashlib
import hmac
import io
import logging
import os
import secrets
import time
from urllib.parse import urlparse

from fastapi import APIRouter, HTTPException, Request, status
from fastapi.responses import RedirectResponse, StreamingResponse

from app.core.config import get_settings
from app.core.session_service import get_client_ip
from app.core.store import get_store
from app.core.view_format import make_templates
from app.services.analytics_service import PERIODS, aggregate_stats

logger = logging.getLogger(__name__)

settings = get_settings()
templates = make_templates(str(settings.templates_dir))

router = APIRouter()

ADMIN_COOKIE_NAME = "admin_session"
ADMIN_TTL_HOURS = 12
ADMIN_FAIL_LIMIT_PER_HOUR = 5
ADMIN_SOFT_PAUSE_SECONDS = 1.5

# Псевдонимы статусов для UI (значения в leads — enum ADMIN_LEAD_STATUSES).
LEAD_STATUS_LABELS = {"new": "новая", "in_progress": "в работе", "done": "завершена"}

_SECRET_WARNING_SHOWN = False
_FALLBACK_SECRET = ""

# --- Секрет и cookie (как session_service: env, иначе временный секрет процесса) ---


def admin_session_secret() -> str:
    global _SECRET_WARNING_SHOWN, _FALLBACK_SECRET
    secret = os.getenv("ADMIN_SESSION_SECRET", "")
    if secret:
        return secret
    if not _FALLBACK_SECRET:
        _FALLBACK_SECRET = secrets.token_hex(32)
    if not _SECRET_WARNING_SHOWN:
        logger.warning(
            "ADMIN_SESSION_SECRET не задан — используется временный секрет процесса; "
            "админ-сессии не переживут перезапуск."
        )
        _SECRET_WARNING_SHOWN = True
    return _FALLBACK_SECRET


def admin_password() -> str | None:
    """Пароль админки из env; пусто/bite — None (вход запрещён, fail-closed)."""
    raw = os.getenv("ADMIN_PASSWORD", "")
    return raw.strip() or None


def _sign(payload: str, secret: str) -> str:
    return hmac.new(
        secret.encode("utf-8"), payload.encode("utf-8"), hashlib.sha256
    ).hexdigest()[:32]


def issue_admin_cookie(now: float | None = None) -> str:
    """Cookie «<exp_ts>.<подпись>»: HMAC по метке истечения (12 ч)."""
    exp = int((now if now is not None else time.time()) + ADMIN_TTL_HOURS * 3600)
    return f"{exp}.{_sign(str(exp), admin_session_secret())}"


def verify_admin_cookie(cookie: str | None, now: float | None = None) -> bool:
    if not cookie:
        return False
    payload, sep, signature = cookie.rpartition(".")
    if not sep or not payload.isdigit() or not signature:
        return False
    if not hmac.compare_digest(_sign(payload, admin_session_secret()), signature):
        return False
    try:
        exp = int(payload)
    except ValueError:
        return False
    current = now if now is not None else time.time()
    return exp > current


def _password_matches(provided: str, expected: str) -> bool:
    """Сравнение через sha256-дайджесты (constant-time, без утечки длины)."""
    provided_digest = hashlib.sha256(provided.encode("utf-8")).hexdigest()
    expected_digest = hashlib.sha256(expected.encode("utf-8")).hexdigest()
    return hmac.compare_digest(provided_digest, expected_digest)


def is_admin(request: Request) -> bool:
    return admin_password() is not None and verify_admin_cookie(
        request.cookies.get(ADMIN_COOKIE_NAME)
    )


def check_origin(request: Request) -> None:
    """CSRF-барьер POST-эндпоинтов: присланный Origin с другим host — 403.

    Origin без хоста или отсутствующий не отклоняем: браузер не всегда его
    шлёт, кросс-сайтовые POST при SameSite=Strict не несут нашу cookie.
    """
    origin = request.headers.get("origin", "")
    if not origin:
        return
    host = request.headers.get("host", "")
    if host and urlparse(origin).netloc != host:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Чужой источник.")


def _require_admin(request: Request) -> None:
    if not is_admin(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Требуется вход в админку: /admin/auth.",
        )


def _login_context(request: Request, **extra) -> dict:
    context = {
        "request": request,
        "page_title": "Вход в админку",
        "error_message": None,
    }
    context.update(extra)
    return context


@router.get("/admin/auth")
async def admin_login_form(request: Request):
    if is_admin(request):
        return RedirectResponse("/admin", status_code=status.HTTP_302_FOUND)
    return templates.TemplateResponse("admin_login.html", _login_context(request))


def _auth_fail_message(attempts: int) -> str:
    return (
        f"Неверный пароль ({attempts} из {ADMIN_FAIL_LIMIT_PER_HOUR} попыток за час). "
        "После лимита вход блокируется до конца часа."
    )


@router.post("/admin/auth")
async def admin_login_submit(request: Request):
    check_origin(request)
    form = await request.form()
    provided = str(form.get("password") or "")
    # Мягкая пауза на КАЖДУЮ попытку (перебор по времени дороже для бота,
    # честному человеку полторы секунды не мешают).
    await asyncio.sleep(ADMIN_SOFT_PAUSE_SECONDS)
    expected = admin_password()
    store = get_store()
    ip = get_client_ip(request)
    # Лимит перебора ДО проверки пароля: 6-я попытка в час отклоняется,
    # даже если пароль верный (иначе блокировка не имела бы смысла).
    if store.admin_auth_gate(
        ip, record_failure=False, max_attempts=ADMIN_FAIL_LIMIT_PER_HOUR
    ) >= ADMIN_FAIL_LIMIT_PER_HOUR:
        return templates.TemplateResponse(
            "admin_login.html",
            _login_context(request, error_message="Слишком много попыток. Вход заблокирован до конца часа."),
            status_code=429,
        )

    def _fail(code: str, message: str, http_status: int = status.HTTP_401_UNAUTHORIZED):
        logger.warning(
            "POST /admin/auth: %s (ip-hash %s)",
            code,
            hashlib.sha256(ip.encode()).hexdigest()[:10],
        )
        return templates.TemplateResponse(
            "admin_login.html",
            _login_context(request, error_message=message),
            status_code=http_status,
        )

    if expected is None:
        return _fail(
            "disabled",
            "Админка отключена: не задан ADMIN_PASSWORD на сервере.",
        )
    if _password_matches(provided, expected):
        store.clear_admin_auth_failures(ip)
        response = RedirectResponse("/admin", status_code=status.HTTP_303_SEE_OTHER)
        response.set_cookie(
            key=ADMIN_COOKIE_NAME,
            value=issue_admin_cookie(),
            max_age=ADMIN_TTL_HOURS * 3600,
            httponly=True,
            samesite="strict",
            secure=os.getenv("COOKIE_SECURE", "0") == "1",
            path="/",
        )
        return response
    # check+append атомарны в одной транзакции Store (workers>1 безопасно);
    # запись только пока счётчик < лимита — kv не раздувается параллельной волной.
    failures = store.admin_auth_gate(
        ip, record_failure=True, max_attempts=ADMIN_FAIL_LIMIT_PER_HOUR
    )
    return _fail(
        "wrong_password",
        _auth_fail_message(min(failures, ADMIN_FAIL_LIMIT_PER_HOUR)),
    )


@router.post("/admin/logout")
async def admin_logout(request: Request):
    check_origin(request)
    response = RedirectResponse("/admin/auth", status_code=status.HTTP_303_SEE_OTHER)
    response.delete_cookie(ADMIN_COOKIE_NAME, path="/")
    return response


def _dashboard_context(request: Request, **extra) -> dict:
    context = {
        "request": request,
        "page_title": "Админка — AI Data Assistant",
        "status_labels": LEAD_STATUS_LABELS,
        "lead_statuses": ("new", "in_progress", "done"),
        "message": None,
    }
    context.update(extra)
    return context


def _summary_rows(stats: dict) -> list[dict]:
    visits = stats.get("visits", 0)
    rows = (
        ("Посещения сайта", visits, True),
        ("Старты демо", stats.get("demo_sessions_started", 0), True),
        ("Загрузки документов", sum(stats.get("documents_uploaded", {}).values()), True),
        ("ИИ-запросы", stats.get("ai_requests_total", 0), True),
        ("Исчерпания лимита", sum(stats.get("limit_exhausted", {}).values()), False),
        ("Стоп-краны расходов", sum(stats.get("budget_blocks", {}).values()), False),
        ("Заявки", stats.get("leads_extended", 0) + stats.get("leads_implementation", 0), True),
    )
    return [
        {"label": label, "value": value, "share": round(value * 100 / visits, 1) if funnel and visits else None}
        for label, value, funnel in rows
    ]


def _money(value: float, currency: str = "₽") -> str:
    return f"{value:,.2f}".replace(",", " ").replace(".", ",") + " " + currency


@router.get("/admin")
async def admin_dashboard(request: Request):
    _require_admin(request)
    store = get_store()
    period = request.query_params.get("period")
    if period not in PERIODS:
        period = "7d"
    stats = aggregate_stats(store, period=period)
    return templates.TemplateResponse(
        "admin.html",
        _dashboard_context(
            request,
            stats=stats,
            periods=PERIODS,
            period=period,
            summary_rows=_summary_rows(stats),
            cost_period=_money(stats.get("est_cost_total", 0.0)),
            cost_all_time=_money(stats.get("est_cost_all_time", 0.0)),
            # 26.11, решение владельца: панель «Заявки» скрыта — контакты
            # заявителей в дашборд не выводятся (эндпоинт /admin/export/leads
            # и update_lead_admin сохранены для повторного открытия модуля).
            visitors=store.query_all(
                "SELECT visitor_id, demo_used, state, last_seen FROM visitors "
                "WHERE demo_used = 1 ORDER BY last_seen DESC LIMIT 50"
            ),
            audit=store.query_all("SELECT * FROM admin_audit ORDER BY id DESC LIMIT 20"),
        ),
        headers={"Cache-Control": "no-store"},  # страница содержит контакты заявителей
    )


@router.post("/admin/leads/status")
async def admin_lead_status(request: Request):
    _require_admin(request)
    check_origin(request)
    form = await request.form()
    lead_id_raw = str(form.get("lead_id") or "")
    lead_status = str(form.get("status") or "")
    admin_note = str(form.get("admin_note") or "").strip()[:500]
    if not lead_id_raw.isdigit() or lead_status not in ("new", "in_progress", "done"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Некорректные данные заявки."
        )
    updated = get_store().update_lead_admin(
        int(lead_id_raw), status=lead_status, admin_note=admin_note
    )
    if not updated:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Заявка не найдена.")
    return RedirectResponse(f"/admin?period={request.query_params.get('period', '7d')}",
                            status_code=status.HTTP_303_SEE_OTHER)


_CSV_RISKY_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def _safe_csv_cell(value) -> str:
    """Защита формул при открытии CSV в Excel (CSV-инъекция): ячейке с
    потенциально исполняемым стартом (= + - @ tab / CR/LF) добавляется
    префикс «'» — Excel (и LibreOffice) показывают строку, не вычисляя (раунд финальный 26.11).
    """
    text = "" if value is None else str(value)
    if text.startswith(_CSV_RISKY_PREFIXES):
        return "'" + text
    return text


def _csv_response(name: str, header: list[str], rows) -> tuple[io.BytesIO, str]:
    """CSV с UTF-8 BOM (Excel открывает без ручной смены кодировки)."""
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(header)
    writer.writerows(rows)
    data = buffer.getvalue().encode("utf-8-sig")
    return io.BytesIO(data), name


def _csv_streaming(content: io.BytesIO, filename: str) -> StreamingResponse:
    return StreamingResponse(
        content,
        media_type="text/csv; charset=utf-8",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            # Приватные данные (контакты) не кэшируются нигде.
            "Cache-Control": "no-store",
        },
    )


@router.get("/admin/export/leads")
async def export_leads_csv(request: Request):
    _require_admin(request)
    store = get_store()
    rows = [
        (row["id"], row["ts_utc"], row["type"], _safe_csv_cell(row["contact"]),
         _safe_csv_cell(row["comment"]), _safe_csv_cell(row["page_source"]),
         row["status"], _safe_csv_cell(row["admin_note"]))
        for row in store.query_all("SELECT * FROM leads ORDER BY id")
    ]
    content, filename = _csv_response(
        "leads.csv",
        ["id", "ts_utc", "type", "contact", "comment", "page_source", "status", "admin_note"],
        rows,
    )
    return _csv_streaming(content, filename)


@router.get("/admin/export/events")
async def export_events_csv(request: Request):
    _require_admin(request)
    store = get_store()
    rows = [
        (row["id"], row["ts_utc"], row["ts_local"], _safe_csv_cell(row["category"]),
         _safe_csv_cell(row["name"]), row["visitor_id"], row["session_id"],
         _safe_csv_cell(row["meta_json"]))
        for row in store.query_all("SELECT * FROM events ORDER BY id")
    ]
    content, filename = _csv_response(
        "events.csv",
        ["id", "ts_utc", "ts_local", "category", "name", "visitor_id", "session_id", "meta_json"],
        rows,
    )
    return _csv_streaming(content, filename)


@router.post("/admin/visitors/restore")
async def admin_restore_visitor(request: Request):
    _require_admin(request)
    check_origin(request)
    form = await request.form()
    hashed_id = str(form.get("hashed_id") or "").strip()
    if not hashed_id or len(hashed_id) > 128 or any(c.isspace() for c in hashed_id):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST, detail="Укажите корректный идентификатор."
        )
    store = get_store()
    if store.get_visitor(hashed_id) is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Посетитель не найден.")
    store.restore_admin(hashed_id, actor="admin")
    return RedirectResponse("/admin", status_code=status.HTTP_303_SEE_OTHER)
