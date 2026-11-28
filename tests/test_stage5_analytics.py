# Тесты этапа 5: внутренняя аналитика.
# События (какие пишутся/какие нет), дедуп визита, whitelist meta, фуз на
# отсутствие личных данных, математика агрегатов воронки и периоды, /go/{target},
# ретеншн 90 дней (лимиты не восстанавливаются), дефолты модели/тарифов.
import json
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.session_service import SESSION_COOKIE_NAME, session_secret, verify_session_cookie
from app.core.store import Store
from app.main import app
from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.main import _run_cleanup_once
from app.routes.pages import chat_service
from app.services.ai_service import AIPlan
from app.services.analytics_service import aggregate_stats, record_event
from app.services.cleanup_service import run_cleanup

BASE = datetime(2026, 11, 25, 12, 0, 0, tzinfo=timezone.utc)


# --- Фикстуры (как в этапах 3–4) ---

@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage5-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage5-session-secret-0123456789abcdef")
    monkeypatch.setenv("AI_KILL_SWITCH", "0")


@pytest.fixture(autouse=True)
def fresh_store():
    """Чистая БД и чаты на каждый тест."""
    import os
    from app.core.store import get_store

    store = get_store()
    store.close()
    for suffix in ("", "-wal", "-shm"):
        path = Path(os.environ["DB_PATH"] + suffix)
        if path.exists():
            path.unlink()
    store.init()
    chat_dir = chat_service.chat_dir
    if chat_dir.exists():
        for chat_path in chat_dir.glob("*.json"):
            if len(chat_path.stem) == 32:
                chat_path.unlink(missing_ok=True)
    yield store
    store.close()


def _client(ip: str = "203.0.113.100") -> TestClient:
    client = TestClient(app, client=(ip, 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _upload(client: TestClient, name: str = "data.csv", content: bytes = b"a,b\n1,2\n3,4\n"):
    return client.post(
        "/upload",
        files={"data_file": (name, content, "text/csv")},
        headers={"HX-Request": "true"},
    )


def _upload_file_id(client: TestClient) -> str:
    resp = _upload(client)
    assert resp.status_code == 200
    return resp.headers["HX-Push-Url"].rsplit("/", 1)[-1]


def _session_id(client: TestClient) -> str:
    return verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())


def _event_rows(store: Store) -> list:
    return store.query_all("SELECT * FROM events ORDER BY id")


def _names(store: Store) -> list[tuple[str, str]]:
    return [(row["category"], row["name"]) for row in _event_rows(store)]


def _home_redirect(client) -> str:
    """GET / с ack → 303 на /chat/{id} (вход в чат, разворот владельца 27.11)."""
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    return resp.headers.get("location", "")


def _cleanup_home_chat(client, location: str) -> None:
    """Чат-файл редиректа «/» зачищается (создаётся в storage/chats)."""
    conversation_id = location.rsplit("/", 1)[-1]
    if conversation_id and location.startswith("/chat/"):
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)

def _stub_plan(monkeypatch, actions: list | None = None) -> None:
    monkeypatch.setattr(
        chat_service.ai_service, "plan_response",
        lambda **_kw: AIPlan("стаб-ответ этапа 5", actions or []),
    )


def _override_settings(monkeypatch, **changes) -> None:
    import dataclasses
    monkeypatch.setattr(chat_service, "settings", dataclasses.replace(chat_service.settings, **changes))


def fresh_store_for_test(name: str) -> Store:
    """Store-уровневый тест: отдельный Store на tmp-файле с клоком BASE."""
    store = Store(Path(tempfile.mkdtemp()) / name, now_fn=lambda: BASE)
    store.init()
    return store


def _tmp_dirs() -> Path:
    return Path(tempfile.mkdtemp())


# --- Дефолты модели и тарифов (изменение вводных этапа 5) ---

def test_default_model_is_gpt_54_mini():
    assert get_settings().openai_model == "gpt-5.4-mini"


def test_default_tariffs_gpt_54_mini():
    """Тарифы gpt-5.4-mini: 230 ₽ / 1370 ₽ за 1M токенов = 0.23 / 1.37 ₽/1K."""
    settings = get_settings()
    assert settings.proxyapi_price_input_per_1k == pytest.approx(0.23)
    assert settings.proxyapi_price_output_per_1k == pytest.approx(1.37)
    assert settings.proxyapi_price_currency == "RUB"


def test_cost_formula_with_new_tariffs():
    """Формула chat_service на дефолтных тарифах: 4000 входа + 800 выхода → 2.016 ₽."""
    settings = get_settings()
    cost = round(
        4000 / 1000 * settings.proxyapi_price_input_per_1k
        + 800 / 1000 * settings.proxyapi_price_output_per_1k,
        6,
    )
    assert cost == pytest.approx(2.016, abs=1e-6)


# --- Дедуп визита и whitelist meta (уровень сервиса) ---

def test_visit_dedup_service_level_per_day():
    """Не чаще 1 раза на session_id+день (день — UTC); без-cookie (NULL) визиты
    НЕ дедуплицируются — каждый считается отдельно (ревью #12)."""
    store = fresh_store_for_test("dedup.db")
    assert record_event(store, "visit", "landing", session_id="s1") is True
    assert record_event(store, "visit", "landing", session_id="s1") is False
    assert record_event(store, "visit", "landing", session_id="s2") is True
    assert record_event(store, "visit", "landing", session_id=None) is True
    assert record_event(store, "visit", "landing", session_id=None) is True, (
        "NULL-сессии не схлопываются в один визит за день")
    # Через день — снова считается.
    store.now_fn = lambda: BASE + timedelta(days=1)
    assert record_event(store, "visit", "landing", session_id="s1") is True
    store.close()


def test_meta_whitelist_cuts_extra_keys_and_long_strings():
    store = fresh_store_for_test("meta.db")
    assert record_event(
        store, "demo", "document_uploaded", visitor_id="v", session_id="s",
        meta={
            "kind": "table",                     # whitelisted
            "kind2": "table",                    # не в whitelist — отсечён
            "long": "x" * 201,                   # длинная строка — отсечён
            "nested": {"secret": 1},             # словарь — отсечён
            "list": [1, 2],                      # список — отсечён
            "none": None,                        # None — отсечён
        },
    ) is True
    meta = store.query_one("SELECT meta_json FROM events")["meta_json"]
    assert json.loads(meta) == {"kind": "table"}
    store.close()


def test_record_event_swallows_failures():
    """meta не словарь — отсечён (событие записано); сбой записи — False, не исключение."""
    store = fresh_store_for_test("fail.db")
    assert record_event(store, "demo", "document_uploaded", meta="не словарь") is True
    assert store.query_one("SELECT meta_json FROM events")["meta_json"] is None
    store.close()

    broken = Store()  # указывает на несуществующий путь — сбой записи
    broken.db_path = None
    assert record_event(broken, "demo", "x") is False
    broken.close()


# --- События пишутся / не пишутся (поток) ---

def test_landing_visit_recorded():
    """27.11: «/» = вход в чат; visit/landing пишется на реальном входе (с ack)."""
    client = _client()
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    assert _names(chat_service.store) == [("visit", "landing")]
    _cleanup_home_chat(client, resp.headers.get("location", ""))


def test_upload_flow_records_session_and_document_events():
    client = _client("203.0.113.101")
    assert _upload(client).status_code == 200
    store = chat_service.store
    rows = _event_rows(store)
    assert _names(store) == [("demo", "session_started"), ("demo", "document_uploaded")]
    uploaded = rows[-1]
    assert json.loads(uploaded["meta_json"]) == {"kind": "table"}
    assert uploaded["visitor_id"] and uploaded["session_id"] == _session_id(client)


def test_failed_upload_records_no_events():
    """Ошибка валидации файла — ни session_started, ни document_uploaded."""
    client = _client("203.0.113.102")
    assert client.post(
        "/upload",
        files={"data_file": ("bad.exe", b"MZ", "application/octet-stream")},
    ).status_code == 400
    assert _names(chat_service.store) == []


def test_local_ops_recorded_ok_and_error(monkeypatch):
    client = _client("203.0.113.103")
    file_id = _upload_file_id(client)
    assert client.post(f"/actions/analyze/{file_id}").status_code == 200
    assert client.post(
        f"/actions/chart/{file_id}", data={"chart_type": "line", "x_column": "a", "y_column": "b"}
    ).status_code == 200
    assert client.post(f"/actions/report/{file_id}").status_code == 200
    # Ошибка: несуществующий file_id — событие со status=error.
    assert client.post("/actions/analyze/" + "b" * 32).status_code == 200

    ops = [row for row in _event_rows(chat_service.store) if row["category"] == "local_op"]
    statuses = {}
    for row in ops:
        entry = statuses.setdefault(row["name"], [])
        entry.append(json.loads(row["meta_json"])["status"])
    assert statuses == {
        "analyze": ["ok", "error"],
        "chart": ["ok"],
        "report": ["ok"],
    }


def test_export_from_chat_action_recorded():
    """Экспорт (save_summary в чате) логируется как local_op export."""
    import asyncio
    file_id_holder: dict = {}

    async def _flow() -> None:
        client = _client("203.0.113.104")
        file_id_holder["id"] = _upload_file_id(client)
        file_id_holder["session"] = _session_id(client)
        file_id_holder["client"] = client

    asyncio.run(_flow())
    file_id, session_id = file_id_holder["id"], file_id_holder["session"]
    conversation_id = chat_service.create_conversation(session_id)["conversation_id"]
    conversation = chat_service.get_conversation(conversation_id)
    stored_file = chat_service.file_service.get_file_for_session(session_id, file_id)
    assistant_message = chat_service._new_message("assistant", "готово")
    chat_service._apply_actions(
        assistant_message=assistant_message,
        actions=[{"type": "save_summary"}],
        conversation=conversation,
        active_file=stored_file,
        preview_context=None,
    )
    exports = [row for row in _event_rows(chat_service.store)
               if row["category"] == "local_op" and row["name"] == "export"]
    assert len(exports) == 1
    assert json.loads(exports[0]["meta_json"]) == {"op": "export", "status": "ok"}


def test_ai_limit_exhausted_recorded(monkeypatch):
    _override_settings(monkeypatch, demo_message_limit=1)
    client = _client("203.0.113.105")
    assert _upload(client).status_code == 200
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    _stub_plan(monkeypatch)
    assert client.post(f"/chat/{conversation_id}/message", data={"message_text": "раз"}).status_code == 200
    assert client.post(f"/chat/{conversation_id}/message", data={"message_text": "два"}).status_code == 200
    limit_events = [row for row in _event_rows(chat_service.store) if row["name"] == "limit_exhausted"]
    assert len(limit_events) == 1


def test_budget_blocks_recorded_daily_monthly_kill(monkeypatch):
    _override_settings(monkeypatch, demo_model_daily_budget=1)
    client = _client("203.0.113.106")
    assert _upload(client).status_code == 200
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    _stub_plan(monkeypatch)
    # 1-й ход: ok; 2-й: суточный стоп-кран (1 вызов уже израсходован).
    assert client.post(f"/chat/{conversation_id}/message", data={"message_text": "раз"}).status_code == 200
    assert client.post(f"/chat/{conversation_id}/message", data={"message_text": "два"}).status_code == 200
    # Месячный: суточный кран выключен (в противном случае сработал бы раньше),
    # запись api_usage от 1-го хода уже есть — monthly_budget=1 исчерпан.
    _override_settings(monkeypatch, demo_model_daily_budget=0, demo_model_monthly_budget=1)
    assert client.post(f"/chat/{conversation_id}/message", data={"message_text": "три"}).status_code == 200
    # Kill-кран: платный ход отклоняется в самом начале process_turn.
    monkeypatch.setenv("AI_KILL_SWITCH", "1")
    assert client.post(f"/chat/{conversation_id}/message", data={"message_text": "четыре"}).status_code == 200

    scopes = [
        json.loads(row["meta_json"])["scope"]
        for row in _event_rows(chat_service.store) if row["name"] == "budget_block"
    ]
    assert scopes == ["daily", "monthly", "kill"]


def test_visit_deduped_per_session_and_day(monkeypatch):
    """27.11: «/» = вход в чат; дедуп визита остался (редирект создаёт чат —
    тест зачищает чат-файлы, чтобы не мусорить в хранилище)."""
    store = chat_service.store
    monkeypatch.setattr(store, "now_fn", lambda: BASE)
    client = _client("203.0.113.107")
    _cleanup_home_chat(client, _home_redirect(client))
    _cleanup_home_chat(client, _home_redirect(client))
    _cleanup_home_chat(client, _home_redirect(client))
    assert _names(store) == [("visit", "landing")], "обновления страницы за день не накручивают визиты"
    # Другой день — визит снова считается; другая сессия в тот же день — свой визит.
    monkeypatch.setattr(store, "now_fn", lambda: BASE + timedelta(days=1))
    _cleanup_home_chat(client, _home_redirect(client))
    other = _client("203.0.113.108")
    _cleanup_home_chat(other, _home_redirect(other))
    assert len(_event_rows(store)) == 3


def test_no_personal_data_in_events_fuzz(monkeypatch):
    """Фуз: случайное имя файла и случайный текст запроса НЕ встречаются ни в
    одной строке events (включая meta_json)."""
    client = _client("203.0.113.109")
    secret_hex = uuid4().hex
    secret_name = f"смета_{secret_hex}.csv"
    secret_text = "приватный текст " + uuid4().hex
    assert _upload(client, name=secret_name).status_code == 200
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    _stub_plan(monkeypatch)
    assert client.post(
        f"/chat/{conversation_id}/message", data={"message_text": secret_text}
    ).status_code == 200

    assert len(_event_rows(chat_service.store)) >= 2, "события вообще есть"
    for row in _event_rows(chat_service.store):
        serialized = json.dumps({key: row[key] for key in row.keys()}, ensure_ascii=False)
        assert secret_hex not in serialized
        assert secret_text not in serialized


def test_document_quota_refused_event():
    """Ревью #7: отказ по документ-кворуму (POST /upload, 'refused') — событие
    demo/limit_exhausted с meta scope=documents; fail-closed/истечение — не пишутся."""
    client = _client("203.0.113.114")
    assert _upload(client).status_code == 200  # первый документ — слот занят
    assert _upload(client).status_code == 400  # второй — refused
    assert _names(chat_service.store) == [
        ("demo", "session_started"), ("demo", "document_uploaded"), ("demo", "limit_exhausted"),
    ]
    row = chat_service.store.query_one(
        "SELECT meta_json FROM events WHERE name='limit_exhausted'")["meta_json"]
    assert json.loads(row) == {"scope": "documents"}


def test_chat_upload_quota_refused_event(monkeypatch):
    """Тот же отказ через чат-композер: событие пишется ПОСЛЕ persist (ревью #8)."""
    from app.core.demo_gate import DEMO_DOCUMENT_TEXT

    client = _client("203.0.113.115")
    assert _upload(client).status_code == 200  # документ-кворум занят /upload
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    _stub_plan(monkeypatch)
    resp = client.post(
        f"/chat/{conversation_id}/message",
        data={"message_text": ""},
        files={"data_file": ("second.csv", b"c,d\n5,6", "text/csv")},
    )
    assert resp.status_code == 200
    assert DEMO_DOCUMENT_TEXT in resp.text
    rows = [r for r in _event_rows(chat_service.store) if r["name"] == "limit_exhausted"]
    assert rows and json.loads(rows[-1]["meta_json"]) == {"scope": "documents"}


def test_upload_events_flushed_only_after_persist():
    """Ревью #8: отложенные события пишутся только при persist; в JSON чата
    служебного ключа нет."""
    session = "sess-" + uuid4().hex[:24]
    conversation_id = chat_service.create_conversation(session)["conversation_id"]
    conversation = chat_service.get_conversation(conversation_id)
    chat_service._queue_events(conversation, [{
        "category": "demo", "name": "limit_exhausted",
        "visitor_id": "v-fl", "session_id": "s-fl", "meta": {"scope": "documents"},
    }])
    assert chat_service.store.query_one(
        "SELECT COUNT(*) AS n FROM events WHERE name='limit_exhausted'")["n"] == 0
    chat_service._persist(conversation)
    row = chat_service.store.query_one(
        "SELECT meta_json FROM events WHERE name='limit_exhausted'")
    assert row is not None and json.loads(row["meta_json"]) == {"scope": "documents"}
    stored = json.loads(
        (chat_service.chat_dir / f"{conversation_id}.json").read_text(encoding="utf-8"))
    assert "_pending_events" not in stored


def test_landing_event_carries_visitor_id():
    """Ревью #2: visit-событие содержит visitor_id (HMAC-псевдоним)."""
    from app.core.visitor import visitor_id_for_ip

    client = _client("203.0.113.116")
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    _cleanup_home_chat(client, resp.headers.get("location", ""))
    row = chat_service.store.query_one("SELECT visitor_id FROM events WHERE category='visit'")
    assert row["visitor_id"] == visitor_id_for_ip("203.0.113.116")


# --- Агрегаты воронки: математика и периоды ---

def _seed_funnel(store: Store) -> None:
    """Сценарий воронки: BASE — визит s1, документ table, 2 ok + 1 error вызов ИИ,
    chart ok, стоп-кран дня, outbound; -2d — image, сессия mid; -10d — визит s2;
    -40d — визит s-old, visitor v2, сессия old; visitors v1/v2/v3 (-100d)."""
    def _record_at(moment: datetime, fn) -> None:
        old_fn = store.now_fn
        store.now_fn = lambda: moment
        try:
            fn()
        finally:
            store.now_fn = old_fn

    _record_at(BASE, lambda: record_event(store, "visit", "landing", session_id="s1"))
    _record_at(BASE, lambda: record_event(store, "demo", "document_uploaded", session_id="s1", meta={"kind": "table"}))
    _record_at(BASE, lambda: store.record_ai_usage(
        visitor_id="v1", session_id="s1", model="m", op_type="chat_plan",
        input_tokens=1000, output_tokens=500, cost_currency="RUB", cost_amount=0.5,
        duration_ms=1, result="ok"))
    _record_at(BASE, lambda: store.record_ai_usage(
        visitor_id="v1", session_id="s1", model="m", op_type="chat_plan",
        input_tokens=1000, output_tokens=500, cost_currency="RUB", cost_amount=0.5,
        duration_ms=1, result="ok"))
    _record_at(BASE, lambda: store.record_ai_usage(
        visitor_id="v2", session_id="s2", model="m", op_type="chat_plan",
        input_tokens=None, output_tokens=None, cost_currency="RUB", cost_amount=None,
        duration_ms=1, result="error", error_kind="request_error"))
    _record_at(BASE, lambda: record_event(store, "local_op", "chart", meta={"op": "chart", "status": "ok"}))
    _record_at(BASE, lambda: record_event(store, "demo", "limit_exhausted", session_id="s2", meta={"scope": "messages"}))
    _record_at(BASE, lambda: record_event(store, "demo", "budget_block", meta={"scope": "daily"}))
    _record_at(BASE, lambda: record_event(store, "outbound", "click", meta={"target": "telegram"}))

    _record_at(BASE - timedelta(days=2),
               lambda: record_event(store, "demo", "document_uploaded", session_id="s3", meta={"kind": "image"}))
    _record_at(BASE - timedelta(days=10),
               lambda: record_event(store, "visit", "landing", session_id="s2"))

    # -40 дней: визит s-old (прямая вставка), visitor v2, сессия old.
    def _seed_old() -> None:
        moment = BASE - timedelta(days=40)
        store.insert_event(
            ts_utc=moment.isoformat(timespec="seconds"), ts_local=moment.isoformat(timespec="seconds"),
            category="visit", name="landing", visitor_id="v2", session_id="s-old", meta_json=None,
        )
        store.conn.execute(
            "INSERT INTO demo_sessions(session_id, visitor_id, status, created_at, expires_at) "
            "VALUES('ds-old', 'v2', 'started', ?, ?)",
            (moment.isoformat(timespec="seconds"),
             (moment + timedelta(days=1)).isoformat(timespec="seconds")),
        )

    _record_at(BASE - timedelta(days=40), _seed_old)

    # visitors: v1 (BASE), v2 (-40d), v3 (-100d); demo_sessions new/mid (old выше).
    store.conn.execute(
        "INSERT INTO visitors(visitor_id, first_seen, last_seen) VALUES('v1', ?, ?)",
        (BASE.isoformat(timespec="seconds"),) * 2,
    )
    store.conn.execute(
        "INSERT INTO visitors(visitor_id, first_seen, last_seen) VALUES('v2', ?, ?)",
        ((BASE - timedelta(days=40)).isoformat(timespec="seconds"),) * 2,
    )
    store.conn.execute(
        "INSERT INTO visitors(visitor_id, first_seen, last_seen) VALUES('v3', ?, ?)",
        ((BASE - timedelta(days=100)).isoformat(timespec="seconds"),) * 2,
    )
    for session_key, created in (("ds-new", BASE), ("ds-mid", BASE - timedelta(days=2))):
        store.conn.execute(
            "INSERT INTO demo_sessions(session_id, visitor_id, status, created_at, expires_at) "
            "VALUES(?, 'v1', 'started', ?, ?)",
            (session_key, created.isoformat(timespec="seconds"),
             (created + timedelta(days=1)).isoformat(timespec="seconds")),
        )


@pytest.mark.parametrize("period,visits,unique,sessions", [
    ("today", 1, 1, 1),
    ("7d", 1, 1, 2),
    ("30d", 2, 1, 2),
    ("all", 3, 3, 3),
])
def test_funnel_periods(period, visits, unique, sessions):
    store = fresh_store_for_test(f"period_{period}.db")
    _seed_funnel(store)
    stats = aggregate_stats(store, period)
    assert stats["period"] == period
    assert stats["visits"] == visits
    assert stats["unique_visitors"] == unique
    assert stats["demo_sessions_started"] == sessions
    store.close()


def test_funnel_full_math_all_period():
    """Полная математика словаря за 'all' (сценарий _seed_funnel)."""
    store = fresh_store_for_test("funnel.db")
    _seed_funnel(store)
    stats = aggregate_stats(store, "all")
    assert stats["documents_uploaded"] == {"table": 1, "image": 1}
    assert stats["ai_requests_total"] == 3
    assert stats["ai_requests_ok"] == 2
    assert stats["ai_requests_error"] == 1
    assert stats["local_ops"] == {"chart": {"total": 1, "ok": 1, "error": 0}}
    assert stats["limit_exhausted"] == {"messages": 1}
    assert stats["budget_blocks"] == {"daily": 1, "monthly": 0, "kill": 0}
    assert stats["outbound_clicks"] == {"telegram": 1}
    assert stats["est_cost_total"] == pytest.approx(1.0, abs=1e-6)
    assert stats["est_cost_all_time"] == pytest.approx(1.0, abs=1e-6)
    assert stats["leads_extended"] == 0 and stats["leads_implementation"] == 0  # этап 7
    store.close()


def test_funnel_today_excludes_older():
    store = fresh_store_for_test("today.db")
    _seed_funnel(store)
    stats = aggregate_stats(store, "today")
    assert stats["documents_uploaded"] == {"table": 1}
    assert stats["ai_requests_total"] == 3  # все попытки ИИ — сегодня
    assert stats["local_ops"] == {"chart": {"total": 1, "ok": 1, "error": 0}}
    assert stats["est_cost_total"] == pytest.approx(1.0, abs=1e-6)
    store.close()


def test_unknown_period_falls_back_to_all():
    store = fresh_store_for_test("unknown.db")
    record_event(store, "visit", "landing", session_id="s1")
    stats = aggregate_stats(store, "bogus")
    assert stats["period"] == "all" and stats["visits"] == 1
    store.close()


# --- Маршрут /go/{target} ---

@pytest.mark.parametrize("target,location", [
    ("telegram", "https://example.com/contact"),
    ("site", "https://example.com/"),
])
def test_outbound_click_redirects_and_logs(target, location):
    client = _client("203.0.113.110")
    resp = client.get(f"/go/{target}", follow_redirects=False)
    assert resp.status_code == 302
    assert resp.headers["location"] == location
    events = [row for row in _event_rows(chat_service.store) if row["category"] == "outbound"]
    assert len(events) == 1
    from app.core.visitor import visitor_id_for_ip
    # Раунд 3 п.3: атрибуция воронки — visitor_id (HMAC-псевдоним) в событии.
    assert events[0]["visitor_id"] == visitor_id_for_ip("203.0.113.110")

    # Раунд 3 п.1: бот-клик N раз за день — 1 запись на (сессия, target, день).
    for _ in range(4):
        assert client.get(f"/go/{target}", follow_redirects=False).status_code == 302
    assert len([r for r in _event_rows(chat_service.store) if r["category"] == "outbound"]) == 1


def test_outbound_email_route_via_direct_call():
    """mailto-Location проверяется прямым вызовом роута: httpx 0.28 (TestClient)
    тракует mailto: как относительный URL и падает на парсинг заголовка — это
    клиентский квирк, в браузере 302 → mailto: работает штатно."""
    import asyncio

    from starlette.requests import Request

    from app.routes.outbound import outbound_click

    client = _client("203.0.113.113")
    assert client.get("/examples")  # cookie-сессия для атрибуции (лендинг свёрнут 27.11)
    scope = {
        "type": "http", "method": "GET", "path": "/go/email", "headers": [],
        "query_string": b"", "client": ("10.0.0.5", 5), "state": {},
    }
    response = asyncio.run(outbound_click(Request(scope), "email"))
    assert response.status_code == 302
    assert response.headers["location"] == "mailto:support@example.com"
    # Событие записано (store общий с клиентским).
    events = [row for row in _event_rows(chat_service.store) if row["category"] == "outbound"]
    assert len(events) == 1
    assert json.loads(events[0]["meta_json"]) == {"target": "email"}


def test_outbound_enum_only_no_passthrough():
    """Ревью #11: маршрут открыт за турникетом, поэтому target — строго enum из
    трёх значений: регистр/расширение/путь/URL — всё 404, события не пишутся."""
    client = _client("203.0.113.117")
    for bad in ("TG", "Telegram", "telegram.com", "../evil", "email%00x"):
        assert client.get(f"/go/{bad}", follow_redirects=False).status_code == 404, bad
    assert _event_rows(chat_service.store) == []


def test_outbound_dedup_per_target_and_day(monkeypatch):
    """Раунд 3 п.1: дедуп click по (сессия|visitor, target, UTC-день) — другая
    цель и следующий день записываются отдельно."""
    store = chat_service.store
    monkeypatch.setattr(store, "now_fn", lambda: BASE)
    client = _client("203.0.113.118")
    assert client.get("/go/telegram", follow_redirects=False).status_code == 302
    assert client.get("/go/telegram", follow_redirects=False).status_code == 302
    assert client.get("/go/site", follow_redirects=False).status_code == 302
    clicks = [r for r in _event_rows(store) if r["category"] == "outbound"]
    assert len(clicks) == 2, "две разные цели — два события, повтор цели сжат"
    monkeypatch.setattr(store, "now_fn", lambda: BASE + timedelta(days=1))
    assert client.get("/go/telegram", follow_redirects=False).status_code == 302
    assert len([r for r in _event_rows(store) if r["category"] == "outbound"]) == 3


def test_events_funnel_index_exists():
    """Раунд 3 п.1: индекс дедупов/agрегатов воронки создается при init
    (для свежей и для старой БД, где таблица уже была)."""
    store = fresh_store_for_test("index.db")
    indexes = {row[1] for row in store.conn.execute("PRAGMA index_list('events')")}
    assert "idx_events_funnel" in indexes
    columns = {row[2] for row in store.conn.execute("PRAGMA index_info('idx_events_funnel')")}
    assert columns == {"category", "name", "session_id", "ts_utc"}
    store.close()


def test_purge_clamped_against_recent_cutoff_direct_call():
    """Раунд 3 п.4: clamp живёт и в самом purge_analytics — прямой вызов с
    коротким cutoff (путь будущего админ-скрипта) не может снести живой месяц."""
    store = fresh_store_for_test("clamp_direct.db")
    _usage_at_for_clamp(store, 0, 0.5)   # сегодня
    _usage_at_for_clamp(store, 20, 0.4)  # 5.11 — в живом месяце
    short_cutoff = (BASE - timedelta(days=10)).isoformat(timespec="seconds")
    stats = store.purge_analytics(short_cutoff)
    assert stats == {"events": 0, "api_usage": 0}, "cutoff новее 31 дня зажат к now-31d"
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 2
    # Некорректная метка — явная ошибка метода (не тихий no-op).
    import pytest as _pytest
    with _pytest.raises(ValueError):
        store.purge_analytics("не-дата")
    store.close()


def _usage_at_for_clamp(store: Store, days_ago: int, cost: float) -> None:
    old_fn = store.now_fn
    store.now_fn = lambda: BASE - timedelta(days=days_ago)
    try:
        store.record_ai_usage(
            visitor_id="v-cl", session_id="s-cl", model="m", op_type="chat_plan",
            input_tokens=100, output_tokens=50, cost_currency="RUB", cost_amount=cost,
            duration_ms=1, result="ok")
    finally:
        store.now_fn = old_fn


def test_outbound_unknown_target_404_no_event():
    client = _client("203.0.113.111")
    assert client.get("/go/bogus", follow_redirects=False).status_code == 404
    assert _event_rows(chat_service.store) == []


def test_outbound_allowed_when_maintenance_gate_on(monkeypatch):
    """Гейт открыт для /go/ (маршрут без данных); прочие пути — 410."""
    monkeypatch.setenv("MAINTENANCE_GATE", "1")
    client = _client("203.0.113.112")
    assert client.get("/go/site", follow_redirects=False).status_code == 302
    assert client.post(
        "/upload", files={"data_file": ("a.csv", b"a\n1\n", "text/csv")}
    ).status_code == 410


# --- Ретеншн 90 дней: старое удалено, лимиты НЕ восстановлены ---

def _seed_retention(store: Store) -> None:
    def _event_at(ts: datetime) -> None:
        store.insert_event(
            ts_utc=ts.isoformat(timespec="seconds"), ts_local=ts.isoformat(timespec="seconds"),
            category="demo", name="limit_exhausted", visitor_id="v-r", session_id="s-r",
            meta_json=None,
        )

    def _usage_at(ts: datetime, cost: float) -> None:
        old_fn = store.now_fn
        store.now_fn = lambda: ts
        try:
            store.record_ai_usage(
                visitor_id="v-r", session_id="s-r", model="m", op_type="chat_plan",
                input_tokens=100, output_tokens=50, cost_currency="RUB", cost_amount=cost,
                duration_ms=1, result="ok")
        finally:
            store.now_fn = old_fn

    _event_at(BASE - timedelta(days=100))
    _event_at(BASE - timedelta(days=50))
    _event_at(BASE)
    _usage_at(BASE - timedelta(days=100), 0.3)
    _usage_at(BASE - timedelta(days=50), 0.4)
    _usage_at(BASE, 0.5)


def test_retention_90_days_deletes_old_keeps_fresh():
    store = fresh_store_for_test("retention.db")
    _seed_retention(store)
    # Демо-лимит: слот занят, ИИ-квота списана до limit_reached.
    assert store.reserve_demo_slot("v-r", "s-r", ttl_hours=9000) is True
    assert store.reserve_ai_request("v-r", "s-r", limit=1) == "ok"
    assert store.reserve_ai_request("v-r", "s-r", limit=1) == "limit"

    dirs = _tmp_dirs()
    stats = run_cleanup(store, dirs / "uploads", dirs / "outputs", dirs / "chats",
                        ttl_hours=1, analytics_retention_days=90)
    # Порог — BASE-90d: строки 100-дневной давности удалены, 50-дневные и свежие живы.
    assert stats.events_deleted == 1
    assert store.query_one("SELECT COUNT(*) AS n FROM events")["n"] == 2
    assert stats.api_usage_deleted == 1
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 2
    # budget_counters (история стоимостей) не тронут: 3 дневные строки, 1.2 ₽.
    counters = store.query_all("SELECT est_cost_amount FROM budget_counters")
    assert len(counters) == 3
    assert sum(row["est_cost_amount"] or 0 for row in counters) == pytest.approx(1.2, abs=1e-6)
    # Демо-лимиты НЕ восстановлены.
    assert store.get_visitor("v-r")["demo_used"] == 1
    assert store.get_demo_session("s-r")["status"] == "limit_reached"
    assert store.reserve_ai_request("v-r", "s-r", limit=1) == "limit"
    store.close()


def test_retention_clamped_to_31_days_minimum():
    """Критично (ревью #1): ANALYTICS_RETENTION_DAYS 1–30 ведёт себя как 31 —
    строки живого месяца НЕ удаляются, месячный стоп-кран не «восстанавливается»
    очисткой. Демонстрация: ноябрьская запись 24-дневной давности при retention=10
    без clamp ушла бы (порог 15.11) — с clamp (порог 25.10) живёт; счётчик месяца
    остаётся наполненным (лимит не «восстановлен»)."""
    store = fresh_store_for_test("clamp.db")
    # События/usage: 24d назад (1.11 — живой месяц), 50d (6.10), 100d (17.08).
    for offset, cost in ((24, 0.3), (50, 0.4), (100, 0.3)):
        moment = BASE - timedelta(days=offset)
        store.insert_event(
            ts_utc=moment.isoformat(timespec="seconds"),
            ts_local=moment.isoformat(timespec="seconds"),
            category="demo", name="limit_exhausted", visitor_id="v-c",
            session_id="s-c", meta_json=None,
        )
        old_fn = store.now_fn
        store.now_fn = lambda m=moment: m
        try:
            store.record_ai_usage(
                visitor_id="v-c", session_id="s-c", model="m", op_type="chat_plan",
                input_tokens=100, output_tokens=50, cost_currency="RUB", cost_amount=cost,
                duration_ms=1, result="ok")
        finally:
            store.now_fn = old_fn

    dirs = _tmp_dirs()
    stats = run_cleanup(store, dirs / "up", dirs / "out", dirs / "chats",
                        ttl_hours=1, analytics_retention_days=10)
    # Эффективный порог — 31 день (25.10): август и октябрь удалены, ноябрь жив.
    assert stats.events_deleted == 2
    assert stats.api_usage_deleted == 2
    assert store.query_one("SELECT COUNT(*) AS n FROM events")["n"] == 1
    # Строка живого месяца на месте: счётчик месяца наполнен — очистка НЕ
    # «восстановила» месячный лимит (при retention=10 без clamp строка бы ушла
    # порогом 15.11 и счётчик месяца опустел).
    month_rows = store.query_one(
        "SELECT COUNT(*) AS n FROM api_usage WHERE ts_utc LIKE '2026-11%'")["n"]
    assert month_rows == 1
    assert store.reserve_ai_request("v-x2", "s-x2", limit=5, monthly_budget=1) == "budget_month"
    store.close()


def test_ts_format_same_as_api_usage_and_cutoff_boundary():
    """ts_utc событий в том же ISO-формате, что api_usage (иначе лексикографический
    cutoff purge снёс бы всё/ничего); граница — строго '<': строка ровно на cutoff
    живёт, на секунду старше — удалена. Строки сидят старше 31 дня (clamp живого
    месяца в purge_analytics не должен мешать проверке формата)."""
    store = fresh_store_for_test("boundary.db")

    def _moment(at: datetime) -> tuple[str, str]:
        iso = at.isoformat(timespec="seconds")
        return iso, iso

    for at in (BASE - timedelta(days=100), BASE - timedelta(days=50),
               BASE - timedelta(days=50) + timedelta(seconds=1)):
        ts_utc, ts_local = _moment(at)
        store.insert_event(ts_utc=ts_utc, ts_local=ts_local, category="demo",
                           name="limit_exhausted", visitor_id="v-b", session_id="s-b",
                           meta_json=None)
        old_fn = store.now_fn
        store.now_fn = lambda a=at: a
        try:
            store.record_ai_usage(
                visitor_id="v-b", session_id="s-b", model="m", op_type="chat_plan",
                input_tokens=100, output_tokens=50, cost_currency="RUB", cost_amount=0.3,
                duration_ms=1, result="ok")
        finally:
            store.now_fn = old_fn

    exact = (BASE - timedelta(days=50)).isoformat(timespec="seconds")
    stats = store.purge_analytics(exact)
    # Строка РОВНО на cutoff жива; на секунду старше — удалена (обе таблицы).
    assert stats == {"events": 1, "api_usage": 1}
    stats = store.purge_analytics((BASE - timedelta(days=50) + timedelta(seconds=1))
                                  .isoformat(timespec="seconds"))
    assert stats == {"events": 1, "api_usage": 1}, "оставшиеся строки — тем же форматом"
    assert store.query_one("SELECT COUNT(*) AS n FROM events")["n"] == 1
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 1
    store.close()


def test_purge_analytics_inside_foreign_transaction():
    """Ревью #9: purge/insert внутри чужой транзакции коннекта не падает —
    savepoint-гвардия; изменения фиксируются COMMIT'ом внешней транзакции."""
    store = fresh_store_for_test("savepoint.db")
    _seed_retention(store)
    cutoff = (BASE - timedelta(days=31)).isoformat(timespec="seconds")
    conn = store.conn
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("INSERT INTO kv_settings(key, value) VALUES('probe', '1')")
    stats = store.purge_analytics(cutoff)
    # 100d и 50d старее порога — удалены (2), сид BASE жив.
    assert stats == {"events": 2, "api_usage": 2}
    assert record_event(store, "demo", "document_uploaded", visitor_id="v-n",
                        session_id="s-n", meta={"kind": "document"}) is True
    conn.execute("COMMIT")
    assert store.query_one("SELECT value FROM kv_settings WHERE key='probe'")["value"] == "1"
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 1
    assert store.query_one(
        "SELECT COUNT(*) AS n FROM events WHERE name='document_uploaded'")["n"] == 1
    store.close()


def test_retention_disabled_keeps_everything():
    store = fresh_store_for_test("retention_off.db")
    _seed_retention(store)
    dirs = _tmp_dirs()
    stats = run_cleanup(store, dirs / "up", dirs / "out", dirs / "chats",
                        ttl_hours=1, analytics_retention_days=0)
    assert stats.events_deleted == 0 and stats.api_usage_deleted == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM events")["n"] == 3
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 3
    store.close()


def test_retention_month_counter_semantics():
    """Примечание владельца:monthly-счётчик = COUNT(api_usage) за месяц. Строки
    текущего месяца не старше 31 дня — ретеншн их не берёт («пока месяц жив —
    счётчик жив»); затирание возможно только ПОСЛЕ завершения месяца — это
    история, не восстановление лимита: счётчик нового месяца считается по своим
    строкам независимо от удалённых."""
    store = fresh_store_for_test("month.db")
    dirs = _tmp_dirs()
    for offset, cost in ((24, 0.3), (14, 0.4), (0, 0.5)):  # 01.11, 11.11, 25.11
        old_fn = store.now_fn
        store.now_fn = lambda o=offset: BASE - timedelta(days=o)
        try:
            store.record_ai_usage(
                visitor_id="v-m", session_id="s-m", model="m", op_type="chat_plan",
                input_tokens=100, output_tokens=50, cost_currency="RUB", cost_amount=cost,
                duration_ms=1, result="ok")
        finally:
            store.now_fn = old_fn

    # 25.11: месяц идёт, все строки ему 24 дня и меньше — ничего не удалено.
    stats = run_cleanup(store, dirs / "up", dirs / "out", dirs / "chats",
                        ttl_hours=1, analytics_retention_days=90)
    assert stats.api_usage_deleted == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage WHERE ts_utc LIKE '2026-11%'")["n"] == 3

    # 05.02.2027: ноябрь закрыт давно — часть November-истории уходит
    # (порог 05.02-90д = 07.11: строка 01.11 удалена, 11.11/25.11 живы).
    store.now_fn = lambda: datetime(2027, 2, 5, 12, 0, 0, tzinfo=timezone.utc)
    stats = run_cleanup(store, dirs / "up", dirs / "out", dirs / "chats",
                        ttl_hours=1, analytics_retention_days=90)
    assert stats.api_usage_deleted == 1
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage WHERE ts_utc LIKE '2026-11%'")["n"] == 2
    # Новый месяц (2027-02) пуст — счётчик календарный, удаление истории его
    # не «восстанавливает»: резерв работает, потому что записи месяца свои.
    assert store.reserve_ai_request("v-new", "s-new", limit=5, monthly_budget=1) == "ok"
    store.close()


def test_cleanup_once_wires_retention_from_settings():
    """main._run_cleanup_once передаёт settings.analytics_retention_days (90)."""
    store = chat_service.store
    record_event(store, "demo", "limit_exhausted", session_id="s-w")
    stats = _run_cleanup_once()
    assert stats["events_deleted"] == 0, "свежее событие живо при retention 90"
    assert "api_usage_deleted" in stats
    assert get_settings().analytics_retention_days == 90
