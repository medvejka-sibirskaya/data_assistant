"""Внутренняя аналитика этапа 5: тонкий слой событий и агрегатов поверх
существующих SQLite-таблиц (events, api_usage, visitors, demo_sessions,
budget_counters). Никаких внешних сервисов, никакого дублирования данных.

НЕ пишется в events (правило приватности этапа 5): тексты запросов и ответов,
содержимое/имёна файлов, исходные IP, cookies и любые другие личные данные.
В events попадают только enum-категории, счётчики, псевдонимы (visitor_id/
session_id) и метки времени. Запросы к ИИ считаются из api_usage (этап 4),
посещения-персистентность — из visitors, кворумы — из demo_sessions; события
пишутся только о том, чего в этих таблицах ещё нет.

Категории/имена событий (конвенция, агрегаты aggregate_stats опираются на них):
  visit / landing            — визит лендинга (дедуп: 1 раз на session_id+день);
  demo / session_started     — демо-сессия создана (verdict 'created' резерва);
  demo / document_uploaded   — документ загружен (meta kind: table|image|document);
  demo / limit_exhausted     — исчерпаны лимиты бесплатного доступа; meta scope:
                               messages (ИИ-запросы, verdict 'limit') | documents
                               (документ-кворум, refusal второй загрузки) —
                               группировка в aggregate_stats (раунд 3, п.2);
  demo / budget_block        — стоп-кран расходов (meta scope: daily|monthly|kill);
  local_op / <op>            — локальная операция (meta op+status: ok|error),
                               op ∈ {analyze, chart, report, export}. Охват
                               зафиксирован (раунд 3, п.5): метятся ПАНЕЛЬНЫЕ
                               экшены (routes/actions) и export из чата
                               (save_summary); analyze/generate_chart/
                               generate_report, выполненные внутри чата самим
                               ИИ-планом, НЕ метятся (осознанно: без дублей и
                               без новых замеров — см. САММАРИ);
  outbound / click           — переход по внешней ссылке (meta target:
                               telegram|email|site).
Подключены (этапы 6–7):
  example / example_viewed|example_downloaded — категория example, meta slug;
  interest / extended_interest            — GET /lead?type=extended (этап 7);
  interest / implementation_interest      — GET /lead?type=implementation (этап 7);
  lead / started                          — GET /lead (этап 7);
  lead / submitted                        — успешный POST /lead (этап 7; факт
                                           заявки хранится в leads).
Дедупы interest/lead/started — по (identity, lead_type, UTC-день), как у outbound.

Формулы агрегатов (aggregate_stats) — в docstring самой функции.
"""
from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta

from app.core.store import Store

logger = logging.getLogger(__name__)

# Whitelist ключей meta по категориям: лишние ключи отсекаются; значения —
# только скаляры (bool/int/float/str), строки длиннее 200 символов и
# словари/списки/None отбрасываются (ключ не попадает в JSON).
_META_WHITELIST: dict[str, set[str]] = {
    "visit": set(),
    "demo": {"kind", "scope"},
    "local_op": {"op", "status"},
    "outbound": {"target"},
    "example": {"slug"},  # этап 6: просмотр/скачивание демо-примеров
    "interest": {"lead_type"},  # этап 7: интерес из блоков «внедрение»/«расширенный доступ»
    "lead": {"lead_type"},  # этап 7: открытие формы и факт отправки (тип заявки)
}

_META_MAX_STR = 200

PERIODS = ("today", "7d", "30d", "all")

# Заготовки воронки этапов 6–7 — ВСЕ подключены (этап 7):
#   interest / extended_interest        — GET /lead?type=extended (дедуп: identity+тип+день);
#   interest / implementation_interest  — GET /lead?type=implementation (аналогично);
#   lead / started                      — GET /lead (дедуп: identity+тип+день);
#   lead / submitted                    — успешный POST /lead (только реальные
#                                         записи в leads; дубль по часу — тихий
#                                         успех без события).
_FUTURE_EVENT_NAMES: tuple[str, ...] = ()


def _clean_meta(category: str, meta: dict | None) -> str | None:
    """Отбирает только whitelisted ключи категории со скалярными значениями."""
    if not isinstance(meta, dict):
        return None
    allowed = _META_WHITELIST.get(category, set())
    cleaned: dict[str, object] = {}
    for key, value in meta.items():
        if key not in allowed:
            continue
        if isinstance(value, bool) or isinstance(value, (int, float)):
            cleaned[key] = value
        elif isinstance(value, str) and len(value) <= _META_MAX_STR:
            cleaned[key] = value
        # dict/list/None/перебор длины — ключ в события не попадает.
    return json.dumps(cleaned, ensure_ascii=False) or None


def record_event(
    store: Store,
    category: str,
    name: str,
    *,
    visitor_id: str | None = None,
    session_id: str | None = None,
    meta: dict | None = None,
) -> bool:
    """Пишет одно событие в events; True — записано, False — отсечено/сбой.

    Валидация meta: только whitelist ключей категории, значения — скаляры,
    строки длиннее 200 символов отсекаются. Дедупы (день — UTC-дата ts_utc):
      visit/landing   — не чаще 1 раза на session_id+день (обновление страницы
                        не накручивает визиты); без-cookie (session_id NULL) не
                        дедуплицируются — каждый считается отдельно (ревью #12);
      example/example_viewed — не чаще 1 раза на (session_id|visitor_id, slug, день)
                             (этап 6, ревью GLM-11; политика как у outbound);
      outbound/click  — не чаще 1 раза на (session_id|visitor_id, target, день)
                        (раунд 3, п.1: link-previewеры/боты сами «кликают»
                        /go/ — не искажаем метрику переходов наружу).
    Глотает ЛЮБЫЕ исключения: сбой записи НЕ ломает поток посетителя — только
    WARNING в лог (аналитика не критична для бизнес-функций).
    """
    try:
        if category == "visit" and name == "landing" and _visit_already_counted(store, session_id):
            return False
        if category == "outbound" and name == "click" and _outbound_already_counted(
            store, visitor_id, session_id, meta
        ):
            return False
        if category == "example" and name == "example_viewed" and _example_already_counted(
            store, visitor_id, session_id, meta
        ):
            return False
        # Этап 7: interest/* и lead/started дедуплицируются по
        # (session_id|visitor_id, lead_type, UTC-день) — обновление страницы
        # формы и повторные клики по кнопке не раздувает события.
        # lead/submitted НЕ дедуплицируется: каждое событие = реальная запись
        # в leads (дубль по часу в Store даёт тихий успех без события).
        if (category == "interest" or (category == "lead" and name == "started")) and _lead_daily_already_counted(
            store, category, name, visitor_id, session_id, meta
        ):
            return False
        now = store.now()
        store.insert_event(
            ts_utc=now.isoformat(timespec="seconds"),
            ts_local=now.astimezone().isoformat(timespec="seconds"),
            category=category,
            name=name,
            visitor_id=visitor_id,
            session_id=session_id,
            meta_json=_clean_meta(category, meta),
        )
        return True
    except Exception:
        logger.warning("Не удалось записать событие %s/%s", category, name, exc_info=True)
        return False


def _visit_already_counted(store: Store, session_id: str | None) -> bool:
    """Visit/landing уже записан сегодня для этой сессии (день — UTC-дата).

    Ревью этапа 5 (#12): дедуп работает ТОЛЬКО по session_id — без-cookie
    посещения (session_id NULL) не схлопываются в один за день: их нельзя
    атрибутировать конкретной сессии, каждый визит считается отдельно.
    """
    if session_id is None:
        return False
    today = store.now().date().isoformat()
    row = store.query_one(
        "SELECT 1 AS seen FROM events WHERE category='visit' AND name='landing' "
        "AND session_id = ? AND substr(ts_utc, 1, 10) = ? LIMIT 1",
        (session_id, today),
    )
    return row is not None


def _outbound_already_counted(
    store: Store, visitor_id: str | None, session_id: str | None, meta: dict | None
) -> bool:
    """Outbound/click уже записан сегодня для этой цели (раунд 3, п.1).

    Дедуп по (session_id или visitor_id, target, UTC-день): link-previewеры и
    боты сами открывают /go/ — без дедупа метрика переходов наружу искажается.
    Идентичность — session_id, при его отсутствии visitor_id; без обеих (не
    атрибутировать) или без enum-target — дедуп не применяется.
    """
    if isinstance(meta, dict):
        target = meta.get("target")
    else:
        target = None
    if not isinstance(target, str):
        return False
    identity, identity_column = (session_id, "session_id") if session_id else (visitor_id, "visitor_id")
    if not identity:
        return False
    today = store.now().date().isoformat()
    expected_meta = json.dumps({"target": target}, ensure_ascii=False)
    row = store.query_one(
        f"SELECT 1 AS seen FROM events WHERE category='outbound' AND name='click' "
        f"AND {identity_column} = ? AND meta_json = ? AND substr(ts_utc, 1, 10) = ? LIMIT 1",
        (identity, expected_meta, today),
    )
    return row is not None


def _example_already_counted(
    store, visitor_id, session_id, meta
) -> bool:
    """Example/example_viewed уже записан сегодня для этой identity и slug.

    Политика как у outbound/click (ревью GLM-11): дедуп по (session_id или
    visitor_id, slug, UTC-день) — боты/link-preview не переполняют events;
    без обеих идентичностей дедуп не применяется (не атрибутировать).
    """
    if isinstance(meta, dict):
        slug = meta.get("slug")
    else:
        slug = None
    if not isinstance(slug, str):
        return False
    identity, identity_column = (session_id, "session_id") if session_id else (visitor_id, "visitor_id")
    if not identity:
        return False
    today = store.now().date().isoformat()
    expected_meta = json.dumps({"slug": slug}, ensure_ascii=False)
    row = store.query_one(
        f"SELECT 1 AS seen FROM events WHERE category='example' AND name='example_viewed' "
        f"AND {identity_column} = ? AND meta_json = ? AND substr(ts_utc, 1, 10) = ? LIMIT 1",
        (identity, expected_meta, today),
    )
    return row is not None


def _lead_daily_already_counted(
    store, category: str, name: str, visitor_id, session_id, meta
) -> bool:
    """interest/* и lead/started уже записаны сегодня для identity и lead_type.

    Политика как у outbound/example (этап 7): дедуп по (session_id или
    visitor_id, lead_type, UTC-день); без lead_type или без обеих
    идентичностей дедуп не применяется.
    """
    if isinstance(meta, dict):
        lead_type = meta.get("lead_type")
    else:
        lead_type = None
    if not isinstance(lead_type, str):
        return False
    identity, identity_column = (session_id, "session_id") if session_id else (visitor_id, "visitor_id")
    if not identity:
        return False
    today = store.now().date().isoformat()
    # Ревью GLM-7 п.5: lead_type извлекается в SQL (json_extract), а не через
    # сравнение JSON-строк — рассинхрон сериализации с _clean_meta не отключит
    # дедуп молча.
    row = store.query_one(
        f"SELECT 1 AS seen FROM events WHERE category = ? AND name = ? "
        f"AND {identity_column} = ? AND json_extract(meta_json, '$.lead_type') = ? "
        f"AND substr(ts_utc, 1, 10) = ? LIMIT 1",
        (category, name, identity, lead_type, today),
    )
    return row is not None


def _since(threshold: datetime | None, column: str = "ts_utc") -> tuple[str, tuple]:
    """SQL-кусок для периода: '' или 'AND ts_utc >= ?' с параметрами."""
    if threshold is None:
        return "", ()
    return f"AND {column} >= ?", (threshold.isoformat(timespec="seconds"),)


def _period_start(store: Store, period: str) -> datetime | None:
    """Начало периода: today — начало текущего UTC-дня, 7d/30d — сейчас минус
    N дней, all (и неизвестное значение) — None, без фильтра по времени."""
    now = store.now()
    if period == "today":
        return now.replace(hour=0, minute=0, second=0, microsecond=0)
    if period == "7d":
        return now - timedelta(days=7)
    if period == "30d":
        return now - timedelta(days=30)
    return None


def aggregate_stats(store: Store, period: str = "all") -> dict:
    """Готовые агрегированные словари для будущей админ-панели (воронка
    посещение → запуск демо → загрузка → запрос ИИ → результат → коммерческий
    интерес → заявка). Показатели 12–14 (интерес/заявки) ждут этапов 6–7.

    Периоды: today (с начала текущего UTC-дня), 7d, 30d, all (без фильтра).
    Источники (дублей нет — каждая цифра берётся из «своей» таблицы):

      visits                 — events visit/landing (дедуп при записи);
      unique_visitors        — visitors: НОВЫЕ visitor_id за период (first_seen);
      demo_sessions_started  — demo_sessions: строки с created_at за период;
      documents_uploaded     — events demo/document_uploaded, словарь по
                               meta.kind (table|image|document);
      ai_requests_total/ok/error — api_usage за период по result; total =
                               ok + error + прочие значения result;
      local_ops              — events local_op/<op>: {op: {total, ok, error}};
      limit_exhausted        — events demo/limit_exhausted: {scope: n} —
                               messages (ИИ-кворум) / documents (документ-кворум);
      budget_blocks          — events demo/budget_block: {daily, monthly, kill};
      outbound_clicks        — events outbound/click: словарь по meta.target;
      est_cost_total         — SUM(api_usage.cost_amount) за период (после
                               ретеншн 90 дней старые строки удалены — 'all'
                               не равен «за всю историю»);
      est_cost_all_time      — SUM(budget_counters.est_cost_amount): дневные
                               агрегаты стоимости хранятся всегда, ретеншн их
                               не трогает;
      leads_extended / leads_implementation — этап 7: строки leads за период
                               по ts_utc (форма подключена).
    """
    if period not in PERIODS:
        period = "all"
    threshold = _period_start(store, period)
    stats: dict = {"period": period}

    def _count(table: str, condition: str, extra: tuple[str, tuple] = ("", ())) -> int:
        clause, params = extra
        row = store.query_one(
            f"SELECT COUNT(*) AS n FROM {table} WHERE ({condition}) {clause}", params
        )
        return int(row["n"] or 0)

    ts_where, ts_params = _since(threshold)

    stats["visits"] = _count(
        "events", "category='visit' AND name='landing'", (ts_where, ts_params)
    )
    stats["unique_visitors"] = _count("visitors", "1=1", _since(threshold, "first_seen"))
    stats["demo_sessions_started"] = _count(
        "demo_sessions", "created_at IS NOT NULL", _since(threshold, "created_at")
    )

    # document_uploaded: группировка по meta.kind в Python (масштаб демо — крошечный).
    uploaded: dict[str, int] = {}
    rows = store.query_all(
        "SELECT meta_json FROM events WHERE category='demo' AND name='document_uploaded' "
        + ts_where,
        ts_params,
    )
    for row in rows:
        kind = _meta_key(row["meta_json"], "kind") or "unknown"
        uploaded[kind] = uploaded.get(kind, 0) + 1
    stats["documents_uploaded"] = uploaded

    # api_usage: ok/error/total + суммарная стоимость.
    usage_rows = store.query_all(
        "SELECT result, cost_amount FROM api_usage WHERE 1=1 " + ts_where, ts_params
    )
    stats["ai_requests_total"] = len(usage_rows)
    stats["ai_requests_ok"] = sum(1 for r in usage_rows if r["result"] == "ok")
    stats["ai_requests_error"] = sum(1 for r in usage_rows if r["result"] == "error")
    stats["est_cost_total"] = round(sum(r["cost_amount"] or 0.0 for r in usage_rows), 6)

    # local_ops: {op: {total, ok, error}}.
    ops: dict[str, dict[str, int]] = {}
    for row in store.query_all(
        "SELECT name, meta_json FROM events WHERE category='local_op' " + ts_where, ts_params
    ):
        op = row["name"] or "unknown"
        entry = ops.setdefault(op, {"total": 0, "ok": 0, "error": 0})
        entry["total"] += 1
        entry["ok"] += 1 if _meta_key(row["meta_json"], "status") == "ok" else 0
        entry["error"] += 1 if _meta_key(row["meta_json"], "status") == "error" else 0
    stats["local_ops"] = ops

    # limit_exhausted: группировка по scope (раунд 3, п.2) — messages (ИИ-лимит)
    # / documents (документ-кворум) / unknown (события без meta).
    exhausted: dict[str, int] = {}
    for row in store.query_all(
        "SELECT meta_json FROM events WHERE category='demo' AND name='limit_exhausted' " + ts_where,
        ts_params,
    ):
        scope = _meta_key(row["meta_json"], "scope") or "unknown"
        exhausted[scope] = exhausted.get(scope, 0) + 1
    stats["limit_exhausted"] = exhausted

    blocks: dict[str, int] = {"daily": 0, "monthly": 0, "kill": 0}
    for row in store.query_all(
        "SELECT meta_json FROM events WHERE category='demo' AND name='budget_block' " + ts_where,
        ts_params,
    ):
        scope = _meta_key(row["meta_json"], "scope") or "unknown"
        blocks[scope] = blocks.get(scope, 0) + 1
    stats["budget_blocks"] = blocks

    clicks: dict[str, int] = {}
    for row in store.query_all(
        "SELECT meta_json FROM events WHERE category='outbound' AND name='click' " + ts_where,
        ts_params,
    ):
        target = _meta_key(row["meta_json"], "target") or "unknown"
        clicks[target] = clicks.get(target, 0) + 1
    stats["outbound_clicks"] = clicks

    row = store.query_one("SELECT SUM(est_cost_amount) AS total FROM budget_counters")
    stats["est_cost_all_time"] = round(row["total"] or 0.0, 6)

    # Этап 7: заявки считаются из leads (форма подключена); факт заявки
    # живёт в leads, submitted-событие дублирует только момент отправки.
    stats["leads_extended"] = _count("leads", "type='extended'", _since(threshold, "ts_utc"))
    stats["leads_implementation"] = _count(
        "leads", "type='implementation'", _since(threshold, "ts_utc")
    )
    return stats


def _meta_key(meta_json: str | None, key: str) -> str | None:
    """Строковое значение ключа из JSON meta (или None)."""
    if not meta_json:
        return None
    try:
        data = json.loads(meta_json)
    except ValueError:
        return None
    if isinstance(data, dict):
        value = data.get(key)
        return str(value) if value is not None else None
    return None
