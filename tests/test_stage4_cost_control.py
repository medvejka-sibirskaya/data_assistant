# Тесты этапа 4 (упрощённый): контроль расходов демо-аналитика.
# Суточный/месячный стоп-краны, лимит входных токенов (валидация до резерва),
# max_output_tokens в payload, in-flight параллелизм, kill-switch, api_usage/стоимость.
# Управляемое время — injectable now_fn в Store (как в этапах 2–3).
import dataclasses
import json
import threading
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.demo_gate import (
    REQUEST_TOO_LARGE_TEXT,
    SERVER_BUSY_TEXT,
    SERVICE_BUDGET_MONTH_TEXT,
    SERVICE_CLOSED_TEXT,
)
from app.core.session_service import SESSION_COOKIE_NAME, session_secret, verify_session_cookie
from app.core.store import Store
from app.main import app
from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.routes.pages import chat_service
from app.services.ai_service import AIPlan

BASE = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)

# Тарифы ProxyAPI по дефолту настроек (проверено 25.11.2026, gpt-5.4-mini, ₽/1K).
PRICE_IN = 0.23
PRICE_OUT = 1.37


# --- Фикстуры (как в этапе 3) ---

@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage4-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage4-session-secret-0123456789abcdef")


@pytest.fixture(autouse=True)
def fresh_store():
    """Чистая БД на каждый тест: файлы БД и чаты предыдущего теста не переживают."""
    import os
    from pathlib import Path

    from app.core.store import get_store

    store = get_store()
    store.close()
    for suffix in ("", "-wal", "-shm"):
        path = Path(os.environ["DB_PATH"] + suffix)
        if path.exists():
            path.unlink()
    store.init()
    # Ревью #9: синглтон общий — in-flight счётчик прошлого теста не переживает.
    store._ai_inflight = 0
    chat_dir = chat_service.chat_dir
    if chat_dir.exists():
        for chat_path in chat_dir.glob("*.json"):
            if len(chat_path.stem) == 32:
                chat_path.unlink(missing_ok=True)
    yield store
    store.close()


# --- Хелперы ---

def _client(ip: str = "203.0.113.80") -> TestClient:
    client = TestClient(app, client=(ip, 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _upload(client: TestClient) -> object:
    return client.post(
        "/upload",
        files={"data_file": ("data.csv", b"a,b\n1,2\n3,4\n", "text/csv")},
        headers={"HX-Request": "true"},
    )


def _conversation(client: TestClient):
    session_id = verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    conversation_id = chat_service.create_conversation(session_id)["conversation_id"]
    return conversation_id


def _post(client: TestClient, conversation_id: str, text: str = "привет"):
    return client.post(f"/chat/{conversation_id}/message", data={"message_text": text})


def _stub_plan(monkeypatch, calls: list, *, plans: list[AIPlan] | AIPlan | None = None,
               raise_exc: Exception | None = None) -> None:
    single = plans if isinstance(plans, AIPlan) else None
    many = plans if isinstance(plans, list) else None

    def fake_plan(**_kwargs):
        calls.append(1)
        if raise_exc is not None:
            raise raise_exc
        if many:
            return many[len(calls) - 1] if len(calls) <= len(many) else many[-1]
        if single is not None:
            return single
        return AIPlan(assistant_message="стаб-ответ этапа 4", actions=[])

    monkeypatch.setattr(chat_service.ai_service, "plan_response", fake_plan)


def _override_settings(monkeypatch, **changes) -> None:
    """Правки настроек чат-сервиса на время теста (monkeypatch вернёт как было)."""
    monkeypatch.setattr(chat_service, "settings", dataclasses.replace(chat_service.settings, **changes))


def _reserve_usage_rows(store: Store, visitor_id: str, session_id: str, count: int,
                        result: str = "ok") -> None:
    """Наполняет api_usage записями (через метод записи — как в бою)."""
    for _ in range(count):
        store.record_ai_usage(
            visitor_id=visitor_id,
            session_id=session_id,
            model="test-model",
            op_type="chat_plan",
            input_tokens=1000,
            output_tokens=100,
            cost_currency="RUB",
            cost_amount=PRICE_IN + PRICE_OUT * 0.1,
            duration_ms=10,
            result=result,
            error_kind=None if result == "ok" else "request_error",
        )


# --- Суточный стоп-кран: срабатывает и сбрасывается на новый день ---

def test_daily_budget_stop_and_reset_next_day(tmp_path):
    store = Store(tmp_path / "daily.db", now_fn=lambda: BASE)
    store.init()
    assert store.reserve_ai_request("v-d", "s-d", limit=10, daily_budget=2) == "ok"
    assert store.reserve_ai_request("v-d", "s-d", limit=10, daily_budget=2) == "ok"
    assert store.reserve_ai_request("v-d", "s-d", limit=10, daily_budget=2) == "budget"
    day = store.now().date().isoformat()
    assert store.query_one("SELECT used_calls FROM budget_counters WHERE day = ?", (day,))["used_calls"] == 2

    # Управляемое время: +1 день — счётчик дня свежий, резерв снова работает.
    store.now_fn = lambda: BASE + timedelta(days=1)
    assert store.reserve_ai_request("v-d", "s-d", limit=10, daily_budget=2) == "ok"
    rows = store.conn.execute("SELECT COUNT(*) AS n, SUM(used_calls) AS s FROM budget_counters").fetchone()
    assert rows["n"] == 2 and rows["s"] == 3
    store.close()


# --- Месячный стоп-кран: срабатывает, сбрасывается в новом месяце ---

def test_monthly_budget_stop_and_reset_next_month(tmp_path):
    # ttl_hours = 9000: демо-сессия не истекает за время теста (месяц проверяем, не TTL).
    ttl = 9000
    store = Store(tmp_path / "monthly.db", now_fn=lambda: BASE)
    store.init()
    _reserve_usage_rows(store, "v-m", "s-m", 2)
    assert store.reserve_ai_request("v-m", "s-m", limit=10, ttl_hours=ttl, monthly_budget=2) == "budget_month"
    # В том же месяце отказ и другому visitor'у — стоп-кран глобальный.
    assert store.reserve_ai_request("v-m2", "s-m2", limit=10, ttl_hours=ttl, monthly_budget=2) == "budget_month"

    # Новый месяц: счётчик месяца свежий.
    store.now_fn = lambda: BASE + timedelta(days=40)
    assert store.reserve_ai_request("v-m", "s-m", limit=10, ttl_hours=ttl, monthly_budget=2) == "ok"
    store.close()


def test_monthly_budget_counts_error_attempts_and_zero_disabled(tmp_path):
    """Месячный счётчик = записи api_usage (включая попытки с ошибкой API);
    monthly_budget <= 0 — стоп-кран выключен."""
    store = Store(tmp_path / "monthly2.db", now_fn=lambda: BASE)
    store.init()
    _reserve_usage_rows(store, "v-e", "s-e", 2, result="error")
    assert store.reserve_ai_request("v-e", "s-e", limit=10, monthly_budget=2) == "budget_month"

    assert store.reserve_ai_request("v-off", "s-off", limit=10, monthly_budget=0) == "ok"
    assert store.reserve_ai_request("v-off2", "s-off2", limit=10, monthly_budget=None) == "ok"
    store.close()


# --- Лимит входных токенов: валидация ДО резерва, слот не списывается ---

def test_input_tokens_heuristic_rejects_without_reservation(monkeypatch):
    _override_settings(monkeypatch, demo_max_input_tokens=10)
    client = _client("203.0.113.81")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    _stub_plan(monkeypatch, calls)

    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    assert REQUEST_TOO_LARGE_TEXT in resp.text

    store = chat_service.store
    # Ничего не списано и не записано: валидация ≠ квота.
    assert store.get_demo_session(
        verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    )["requests_used"] == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM budget_counters")["n"] == 0
    assert calls == []
    # Разговор жив: убираем лимит — запрос проходит.
    _override_settings(monkeypatch, demo_max_input_tokens=0)
    resp = _post(client, conversation_id, "второй ход")
    assert resp.status_code == 200
    assert len(calls) == 1


def test_input_tokens_check_disabled_when_zero(monkeypatch):
    """demo_max_input_tokens <= 0 — эвристика выключена (безлимитный вход)."""
    _override_settings(monkeypatch, demo_max_input_tokens=0)
    payload = chat_service.ai_service.build_ai_input(
        conversation_messages=[], user_text="текст" * 9999,
        active_file=None, active_file_context=None,
    )
    assert chat_service._input_tokens_too_large(payload) is False


# --- Эвристика: кириллица /2.5 (ревью GLM #3), граница лимита ---

def test_count_tokens_cyrillic_not_underestimated():
    from app.services.ai_service import AIService
    count = AIService._count_tokens
    # 64 ASCII-символа -> 16 токенов (/4).
    assert count("abcdefgh" * 8) == 16
    # Кириллица: /2.5 — «/4» занижал бы в 1.6 раза (60/4=15 против 24).
    assert count("привет" * 10) == 24
    # Смешанный: 40 ASCII + 50 кириллических -> int(10+20) = 30.
    assert count("a" * 40 + "п" * 50) == 30


def test_input_tokens_boundary_exact_limit_passes(monkeypatch):
    """Граница (ревью #9): оценка ровно равна лимиту — запрос проходит;
    на единицу больше лимита — отказ."""
    payload = chat_service.ai_service.build_ai_input(
        conversation_messages=[], user_text="тест запроса",
        active_file=None, active_file_context=None,
    )
    estimated = chat_service.ai_service.estimate_input_tokens(payload=payload)
    _override_settings(monkeypatch, demo_max_input_tokens=estimated)
    assert chat_service._input_tokens_too_large(payload) is False
    _override_settings(monkeypatch, demo_max_input_tokens=estimated - 1)
    assert chat_service._input_tokens_too_large(payload) is True


def test_estimate_counts_image_base64_payload():
    """Ревью DS #2: base64-вложение входит в оценку (payload-объём, /4)."""
    service = chat_service.ai_service
    text_payload = service.build_ai_input(
        conversation_messages=[], user_text="текст", active_file=None, active_file_context=None,
    )
    without_image = service.estimate_input_tokens(payload=text_payload)
    with_image = [{"role": "user", "content": text_payload[0]["content"] + [
        {"type": "input_image", "image_url": "data:image/png;base64," + "A" * 4000}
    ]}]
    estimate_with = service.estimate_input_tokens(payload=with_image)
    # 22 (data:...;base64,) + 4000 символов, все ASCII: int(4022/4) = 1005.
    assert estimate_with == without_image + 1005



# --- max_output_tokens попадает в Responses API payload ---

class _FakeResponses:
    def __init__(self, recorder: dict, plan: AIPlan, usage: SimpleNamespace | None):
        self._recorder = recorder
        self._plan = plan
        self._usage = usage

    def create(self, **kwargs):
        self._recorder.update(kwargs)
        usage = self._usage
        return SimpleNamespace(
            output_text=json.dumps({"assistant_message": self._plan.assistant_message, "actions": []}),
            usage=usage,
        )


class _FakeClient:
    def __init__(self, recorder: dict, plan: AIPlan, usage: SimpleNamespace | None):
        self.responses = _FakeResponses(recorder, plan, usage)


def test_max_output_tokens_sent_and_usage_parsed(monkeypatch):
    settings = dataclasses.replace(
        chat_service.settings, demo_max_output_tokens=123, openai_api_key="unit-test-key"
    )
    service = chat_service.ai_service.__class__(settings)
    recorder: dict = {}
    service._client = _FakeClient(recorder, AIPlan("ok", []), SimpleNamespace(input_tokens=111, output_tokens=222))

    plan = service.plan_response(
        conversation_messages=[], user_text="тест", active_file=None, active_file_context=None
    )
    assert recorder["max_output_tokens"] == 123
    assert recorder["model"] == settings.openai_model
    assert plan.assistant_message == "ok"
    assert plan.input_tokens == 111
    assert plan.output_tokens == 222


def test_max_output_tokens_disabled_when_zero_and_usage_absent():
    settings = dataclasses.replace(
        chat_service.settings, demo_max_output_tokens=0, openai_api_key="unit-test-key"
    )
    service = chat_service.ai_service.__class__(settings)
    recorder: dict = {}
    service._client = _FakeClient(recorder, AIPlan("план", []), None)

    plan = service.plan_response(
        conversation_messages=[], user_text="тест", active_file=None, active_file_context=None
    )
    # max_output_tokens=0 → не ограничивать (NULL в API-параметре).
    assert recorder.get("max_output_tokens") is None
    # ProxyAPI не вернул usage — токены None (в api_usage уйдут NULL).
    assert plan.input_tokens is None
    assert plan.output_tokens is None


# --- Одновременные вызовы модели ---

def test_concurrency_exactly_limit_and_release(tmp_path):
    store = Store(tmp_path / "conc.db")
    store.init()
    barrier = threading.Barrier(10)
    release = threading.Barrier(10)
    results: list[bool] = []
    lock = threading.Lock()

    def worker():
        barrier.wait()
        ok = store.begin_ai_concurrent(2)
        with lock:
            results.append(ok)
        # Держим слот, пока все не проверятся: иначе мгновенный end
        # пропускает следующих и in-flight никогда не достигнет лимита.
        release.wait()
        if ok:
            store.end_ai_concurrent()

    threads = [threading.Thread(target=worker) for _ in range(10)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count(True) == 2
    assert results.count(False) == 8
    # Все слоты отданы — begin снова работает; end идемпотентен ниже нуля.
    assert store.begin_ai_concurrent(2) is True
    store.end_ai_concurrent()
    store.end_ai_concurrent()
    store.end_ai_concurrent()
    assert store.begin_ai_concurrent(2) is True
    store.close()


def test_inflight_released_on_early_return_and_crash(monkeypatch):
    """finally в process_turn: in-flight-слот освобождается и при крае, и при
    раннем return (конфигурационный сбой)."""
    import asyncio

    from app.core.visitor import visitor_id_for_ip
    from app.services.ai_service import AIServiceConfigurationError

    ip = "203.0.113.82"
    client = _client(ip)
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    session_id = verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    visitor_id = visitor_id_for_ip(ip)
    assert chat_service.store.get_visitor(visitor_id) is not None

    # Крах plan_response (наш случайный сбой): исключение наверх — finally отпускает слот.
    calls: list = []
    _stub_plan(monkeypatch, calls, raise_exc=RuntimeError("наш сбой"))
    with pytest.raises(RuntimeError):
        asyncio.run(
            chat_service.process_turn(
                conversation_id, "считай", None,
                session_id=session_id, visitor_id=visitor_id,
            )
        )
    assert chat_service.store._ai_inflight == 0

    # Конфигурационный сбой (ранний return): слот тоже освобождён.
    calls.clear()
    _stub_plan(monkeypatch, calls, raise_exc=AIServiceConfigurationError("нет ключа"))
    result = asyncio.run(
        chat_service.process_turn(
            conversation_id, "считай", None,
            session_id=session_id, visitor_id=visitor_id,
        )
    )
    assert chat_service.store._ai_inflight == 0
    texts = [message["text"] for message in result["messages"]]
    assert any("OpenAI сейчас не настроен" in text for text in texts)


# --- Занятый сервер (лимит параллельных исчерпан): без расхода квоты ---

def test_busy_rejects_without_reservation(monkeypatch):
    store = chat_service.store
    assert store.begin_ai_concurrent(2) is True
    assert store.begin_ai_concurrent(2) is True
    client = _client("203.0.113.83")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    _stub_plan(monkeypatch, calls)

    resp = _post(client, conversation_id)
    assert SERVER_BUSY_TEXT in resp.text
    assert calls == []
    session = store.get_demo_session(
        verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    )
    # Пытка не засчитана: слот квоты цел, учёта нет.
    assert session is None or session["requests_used"] == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 0
    store.end_ai_concurrent()
    store.end_ai_concurrent()

    # Слоты свободны — запрос проходит.
    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    assert len(calls) == 1


# --- Kill-switch: платные операции закрыты, лендинг жив ---

def test_kill_switch_rejects_ai_model_not_called(monkeypatch):
    monkeypatch.setenv("AI_KILL_SWITCH", "1")
    client = _client("203.0.113.84")
    assert client.get("/examples").status_code == 200  # лендинг свёрнут (27.11) — прогрев на примерах
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    _stub_plan(monkeypatch, calls)

    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    assert SERVICE_CLOSED_TEXT in resp.text
    assert calls == [], "kill-switch: модель не вызывается"
    # Квота не списана (отклонение до резерва) и запись api_usage не создана.
    store = chat_service.store
    session = store.get_demo_session(
        verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    )
    assert session is None or session["requests_used"] == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM api_usage")["n"] == 0

    monkeypatch.setenv("AI_KILL_SWITCH", "0")
    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    assert len(calls) == 1, "после выключения kill-switch API снова принимает запросы"


# --- Записи api_usage и стоимость ---

def test_api_usage_row_with_usage_and_cost(monkeypatch):
    client = _client("203.0.113.85")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    _stub_plan(monkeypatch, calls, plans=AIPlan("успех", [], input_tokens=4000, output_tokens=800))

    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    store = chat_service.store
    row = store.query_one("SELECT * FROM api_usage")
    assert row is not None
    assert row["visitor_id"] is not None and row["session_id"] is not None
    # Модель из настроек (НЕ прибита к имени: в контейнере/проде может быть иная).
    assert row["model"] == chat_service.ai_service.model_name
    assert row["op_type"] == "chat_plan"
    assert row["input_tokens"] == 4000
    assert row["output_tokens"] == 800
    assert row["cost_currency"] == "RUB"
    # 4000/1000*0.23 + 800/1000*1.37 = 0.92 + 1.096 (тарифы 25.11.2026, gpt-5.4-mini).
    assert row["cost_amount"] == pytest.approx(4000 / 1000 * PRICE_IN + 800 / 1000 * PRICE_OUT, abs=1e-6)
    assert row["result"] == "ok"
    assert (row["duration_ms"] or 0) >= 0
    # Стоимость добрана в budget_counters за день попытки.
    day = store.now().date().isoformat()
    budget = store.query_one("SELECT * FROM budget_counters WHERE day = ?", (day,))
    assert budget is not None
    assert budget["est_cost_currency"] == "RUB"
    assert budget["est_cost_amount"] == pytest.approx(0.92 + 1.096, abs=1e-6)
    assert (budget["used_calls"] or 0) == 1, "суточный счётчик вызовов работает вместе со стоимостью"


def test_api_usage_row_nulls_when_usage_absent(monkeypatch):
    monkeypatch.setattr(chat_service.ai_service, "plan_response", lambda **_kw: AIPlan("без usage", []))
    client = _client("203.0.113.86")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    store = chat_service.store
    row = store.query_one("SELECT * FROM api_usage")
    assert row is not None
    assert row["input_tokens"] is None and row["output_tokens"] is None
    assert row["cost_amount"] is None
    # Стоимости нет — строка budget_counters появляется только от резерва дня
    # (used_calls), без est_cost.
    day = store.now().date().isoformat()
    budget = store.query_one("SELECT est_cost_amount FROM budget_counters WHERE day = ?", (day,))
    assert budget is not None and budget["est_cost_amount"] is None


def test_request_error_attempt_recorded_and_costs_month(monkeypatch):
    client = _client("203.0.113.87")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    from app.services.ai_service import AIServiceRequestError
    _stub_plan(monkeypatch, calls, raise_exc=AIServiceRequestError("api down"))

    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    store = chat_service.store
    row = store.query_one("SELECT * FROM api_usage")
    assert row is not None
    assert row["result"] == "error"
    assert row["error_kind"] == "request_error"
    assert row["input_tokens"] is None and row["cost_amount"] is None
    # Слот остаётся списанным (реальная попытка), месячный счётчик видит запись.
    session = store.get_demo_session(
        verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    )
    assert session["requests_used"] == 1
    assert store.reserve_ai_request(
        session["visitor_id"], session["session_id"], limit=10, monthly_budget=1
    ) == "budget_month"


# --- Понятные сообщения на каждую причину (чат-уровень) ---

def test_daily_budget_message(monkeypatch):
    _override_settings(monkeypatch, demo_model_daily_budget=1)
    client = _client("203.0.113.88")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    _stub_plan(monkeypatch, calls)
    assert _post(client, conversation_id).status_code == 200
    resp = _post(client, conversation_id, "ещё")
    assert "Суточный лимит бесплатных запросов сервиса исчерпан" in resp.text
    assert len(calls) == 1


def test_monthly_budget_message(monkeypatch):
    _override_settings(monkeypatch, demo_model_monthly_budget=1)
    store = chat_service.store
    # Одна запись за месяц — месячный лимит уже исчерпан до первого же хода.
    store.record_ai_usage(
        visitor_id="v-monthly", session_id="s-monthly", model="test-model",
        op_type="chat_plan", input_tokens=100, output_tokens=100,
        cost_currency="RUB", cost_amount=0.1, duration_ms=5, result="ok",
    )
    client = _client("203.0.113.89")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    _stub_plan(monkeypatch, calls)
    resp = _post(client, conversation_id)
    assert SERVICE_BUDGET_MONTH_TEXT in resp.text
    assert len(calls) == 0


# --- Ревью: дополнения ---

def test_record_usage_creates_budget_row_without_reserve():
    """Ревью #9 (COALESCE-ветка): строка budget_counters создаётся записью
    стоимости даже без суточного резерва; used_calls при этом не тронут."""
    store = chat_service.store
    store.record_ai_usage(
        visitor_id="v-co", session_id="s-co", model="test-model", op_type="chat_plan",
        input_tokens=1000, output_tokens=200, cost_currency="RUB",
        cost_amount=1000 / 1000 * PRICE_IN + 200 / 1000 * PRICE_OUT,
        duration_ms=5, result="ok",
    )
    day = store.now().date().isoformat()
    budget = store.query_one("SELECT * FROM budget_counters WHERE day = ?", (day,))
    assert budget is not None
    assert (budget["used_calls"] or 0) == 0
    assert budget["est_cost_currency"] == "RUB"
    assert budget["est_cost_amount"] == pytest.approx(1000 / 1000 * PRICE_IN + 200 / 1000 * PRICE_OUT, abs=1e-6)


def test_record_usage_zero_cost_is_kept():
    """Ревью DS-п.7: cost_amount == 0.0 попадает в учёт (is not None)."""
    store = chat_service.store
    store.record_ai_usage(
        visitor_id="v-zero", session_id="s-zero", model="test-model", op_type="chat_plan",
        input_tokens=10, output_tokens=10, cost_currency="RUB",
        cost_amount=0.0, duration_ms=1, result="ok",
    )
    day = store.now().date().isoformat()
    budget = store.query_one("SELECT est_cost_amount FROM budget_counters WHERE day = ?", (day,))
    assert budget is not None and budget["est_cost_amount"] == 0.0


def test_monthly_budget_concurrent_race(tmp_path):
    """Ревью #9 (гонка) с учётом принятой семантики (#11): резерв НЕ пишет
    api_usage (in-flight не виден месячному счётчику, перелёт <= DEMO_MAX_CONCURRENT_AI),
    поэтому гонка проверяет две стороны: счётчик пуст — все проходят конкурентно;
    счётчик исчерпан — все конкурентные резервы отказаны, ни один не проскочил."""
    store = Store(tmp_path / "month_race.db")
    store.init()
    barrier = threading.Barrier(8)
    results: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        verdict = store.reserve_ai_request(
            f"v-{index}", f"s-{index}", limit=10, ttl_hours=9000, monthly_budget=3
        )
        with lock:
            results.append(verdict)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert results.count("ok") == 8, "пустой месячный счётчик никого не останавливает"

    # Три записи за месяц исчерпаны ДО этого резерва: все 8 конкурентных — отказ.
    store.record_ai_usage(
        visitor_id="v-full", session_id="s-full", model="test-model", op_type="chat_plan",
        input_tokens=100, output_tokens=100, cost_currency="RUB", cost_amount=0.1,
        duration_ms=5, result="ok",
    )
    assert store.reserve_ai_request("v-x", "s-x", limit=10, monthly_budget=1) == "budget_month"
    store.close()


def test_kill_switch_mid_flight_completes_request(monkeypatch):
    """Ревью #10 (принято): kill в полёте — уже зарезервированный запрос доедает
    (re-check перед plan_response не делается); запись api_usage создаётся."""
    def activating_stub(**_kwargs):
        monkeypatch.setenv("AI_KILL_SWITCH", "1")  # kill включается в момент вызова модели
        calls.append(1)
        return AIPlan("долетел", actions=[])

    client = _client("203.0.113.90")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)
    calls: list = []
    monkeypatch.setattr(chat_service.ai_service, "plan_response", activating_stub)

    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    assert "долетел" in resp.text
    assert len(calls) == 1
    store = chat_service.store
    row = store.query_one("SELECT * FROM api_usage")
    assert row is not None and row["result"] == "ok"


def test_post_create_failure_maps_to_request_error():
    """Ревью GLM #1 + раунд 3 #2: сбой ПОСЛЕ фактического вызова API (парсинг)
    маппится в AIServiceRequestError — деньги потрачены: слот не возвращается,
    попытка не выпадает из api_usage; известный usage не теряется (error_kind
    'parse_error' в _plan_and_record)."""
    class _ParseBrokenClient:
        def __init__(self):
            self.responses = SimpleNamespace(
                # JSON '"просто строка"': парсинг падает (str без .get) ПОСЛЕ вызова.
                create=lambda **_kw: SimpleNamespace(
                    output_text='"просто строка"',
                    usage=SimpleNamespace(input_tokens=777, output_tokens=88),
                )
            )

    settings = dataclasses.replace(chat_service.settings, openai_api_key="unit-test-key")
    service = chat_service.ai_service.__class__(settings)
    service._client = _ParseBrokenClient()
    from app.services.ai_service import AIServiceRequestError

    with pytest.raises(AIServiceRequestError) as caught:
        service.plan_response(
            conversation_messages=[], user_text="тест", active_file=None, active_file_context=None
        )
    # Фактический usage снят ДО падения парсинга и прикреплён к исключению.
    assert getattr(caught.value, "input_tokens", None) == 777
    assert getattr(caught.value, "output_tokens", None) == 88


def test_chat_record_usage_parse_error_kind(monkeypatch):
    """Parse-сбой в чате: error_kind='parse_error' с фактическими токенами (раунд 3 #2)."""
    from types import SimpleNamespace

    client = _client("203.0.113.91")
    assert _upload(client).status_code == 200
    conversation_id = _conversation(client)

    from app.services.ai_service import AIServiceRequestError

    calls: list = []

    def fake_plan(**_kwargs):
        calls.append(1)
        exc = AIServiceRequestError("Ответ не разобран")
        exc.input_tokens = 777
        exc.output_tokens = 88
        raise exc

    monkeypatch.setattr(chat_service.ai_service, "plan_response", fake_plan)

    resp = _post(client, conversation_id)
    assert resp.status_code == 200
    store = chat_service.store
    row = store.query_one("SELECT * FROM api_usage")
    assert row is not None
    assert row["result"] == "error"
    assert row["error_kind"] == "parse_error"
    assert row["input_tokens"] == 777 and row["output_tokens"] == 88
    # Стоимость посчитана по фактическому usage, несмотря на parse-сбой.
    assert row["cost_amount"] == pytest.approx(777 / 1000 * PRICE_IN + 88 / 1000 * PRICE_OUT, abs=1e-6)

# --- Ревью, раунд 3 (полировка) ---

def test_migration_adds_columns_to_old_v1_db(tmp_path):
    """Ревью (раунд 3 #1): БД этапа 2 (user_version=1, колонок учёта нет) —
    init() безусловно дополняет колонки, INSERT работает."""
    import sqlite3

    db_path = tmp_path / "legacy.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS budget_counters (
            day TEXT PRIMARY KEY,
            used_calls INTEGER
        );
        PRAGMA user_version=1;
        """
    )
    conn.commit()
    conn.close()

    store_r3 = Store(db_path)
    store_r3.init()  # миграция без guard'а по user_version
    columns = {row[1] for row in store_r3.conn.execute("PRAGMA table_info(budget_counters)")}
    assert {"est_cost_amount", "est_cost_currency"} <= columns
    store_r3.record_ai_usage(
        visitor_id="v-legacy", session_id="s-legacy", model="test-model",
        op_type="chat_plan", input_tokens=100, output_tokens=100,
        cost_currency="RUB", cost_amount=0.1, duration_ms=1, result="ok",
    )
    day = store_r3.now().date().isoformat()
    budget = store_r3.query_one("SELECT est_cost_amount FROM budget_counters WHERE day = ?", (day,))
    assert budget is not None and budget["est_cost_amount"] == pytest.approx(0.1, abs=1e-9)
    store_r3.close()


def test_estimate_image_url_dict_form():
    """Ревью (раунд 3 #6): input_image.image_url в OpenAI-формате {"url": ...}
    считается так же, как строковая форма с тем же URL."""
    service = chat_service.ai_service
    base = [{"role": "user", "content": [{"type": "input_text", "text": "текст"}]}]
    url = "data:image/png;base64," + "B" * 999
    string_form = base[0]["content"] + [{"type": "input_image", "image_url": url}]
    dict_form = base[0]["content"] + [{"type": "input_image", "image_url": {"url": url}}]
    base_estimate = service.estimate_input_tokens(payload=base)
    with_string = service.estimate_input_tokens(payload=[{**base[0], "content": string_form}])
    with_dict = service.estimate_input_tokens(payload=[{**base[0], "content": dict_form}])
    assert with_dict == with_string
    # URL целиком ASCII: 22 (data:...;base64,) + 999 символов → int(1021/4) = 255.
    assert with_string - base_estimate == (22 + 999) // 4


def test_kill_rejection_history_has_user_and_assistant_pair(monkeypatch):
    """Ревью (раунд 3 #7): отказ при kill-кране пишется парой — в истории нет
    «ответа без вопроса»."""
    monkeypatch.setenv("AI_KILL_SWITCH", "1")
    client = _client("203.0.113.92")
    assertion_upload = _upload(client)
    assert assertion_upload.status_code == 200
    conversation_id = _conversation(client)
    resp = _post(client, conversation_id, "посчитай продажи")
    assert resp.status_code == 200
    assert SERVICE_CLOSED_TEXT in resp.text
    texts = [message["role"] for message in json.loads(
        (chat_service.chat_dir / f"{conversation_id}.json").read_text(encoding="utf-8")
    )["messages"]]
    # Пара: приветствие → user → assistant (отказ); «ответ без вопроса» отсутствует.
    assert texts == ["assistant", "user", "assistant"]
