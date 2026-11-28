# Тесты этапа 7 (переработаны 27.11 под решение владельца «заливай»-раунда:
# форма /lead ОТКЛЮЧЕНА при любом состоянии турникета — GET/POST → 410
# «Форма заявок отключена»; модуль консервирован, не удалён).
# Покрывается: заглушка 410, события interest/started/submitted на уровне
# record_event (дедупы — код консервирован и заработает при открытии),
# Store.insert_lead (окна дубля/лимита, обязательный visitor, enum-тип),
# Telegram-уведомление без ПД, агрегаты leads.
import logging
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.services import notify_service
from app.services.analytics_service import aggregate_stats, record_event

# --- Фикстуры (как в этапах 3–6) ---

@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage7-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage7-session-secret-0123456789abcdef")


@pytest.fixture(autouse=True)
def _no_telegram_env(monkeypatch):
    """По умолчанию Telegram-ключи не заданы — уведомления тихо отключены."""
    monkeypatch.delenv("TELEGRAM_BOT_TOKEN", raising=False)
    monkeypatch.delenv("TELEGRAM_LEAD_CHAT_ID", raising=False)


@pytest.fixture(autouse=True)
def fresh_store():
    """Чистая БД на каждый тест."""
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
    yield store
    store.close()


def _client(ip: str = "203.0.113.77") -> TestClient:
    return TestClient(app, client=(ip, 443))


def _lead_rows(store) -> list:
    return store.query_all("SELECT * FROM leads ORDER BY id")


def _events(store, category: str | None = None) -> list:
    where = f"WHERE category = '{category}'" if category else ""
    return store.query_all(f"SELECT * FROM events {where} ORDER BY id")


# --- /lead отключён при любом турникете (решение владельца 27.11) ---

def test_get_lead_disabled_gate_off():
    from app.core.store import get_store

    resp = _client().get("/lead")
    assert resp.status_code == 410
    assert "Форма заявок отключена" in resp.text
    assert 'name="robots" content="noindex, nofollow"' in resp.text  # как хотфикс-заглушка
    assert _lead_rows(get_store()) == []


def test_get_lead_disabled_gate_on(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "1")
    resp = _client().get("/lead")
    # gate=1: перехватит middleware турникета (страница «Сервис на модернизации»);
    # при gate=0 отвечает собственная заглушка роута — в обоих случаях 410.
    assert resp.status_code == 410
    assert "noindex" in resp.text


def test_post_lead_disabled_410_without_writing():
    from app.core.store import get_store

    resp = _client().post("/lead", data={"lead_type": "extended", "contact": "@bear", "consent": "1"})
    assert resp.status_code == 410
    assert "Форма заявок отключена" in resp.text
    assert _lead_rows(get_store()) == []  # ничего не записалось
    assert _events(get_store(), "lead") == []  # submitted/started нет
    assert _events(get_store(), "interest") == []


# --- События (уровень record_event; модуль консервирован, дедупы живые) ---

def test_record_event_interest_and_dedup():
    from app.core.store import get_store

    store = get_store()
    meta = {"lead_type": "implementation"}
    assert record_event(store, "interest", "implementation_interest", visitor_id="v1", meta=meta)
    assert not record_event(store, "interest", "implementation_interest", visitor_id="v1", meta=meta)
    assert record_event(store, "interest", "extended_interest", visitor_id="v1", meta={"lead_type": "extended"})
    names = [(row["category"], row["name"]) for row in _events(store)]
    assert names == [("interest", "implementation_interest"), ("interest", "extended_interest")]


def test_record_event_started_deduped_submitted_not():
    from app.core.store import get_store

    store = get_store()
    assert record_event(store, "lead", "started", visitor_id="v1", meta={"lead_type": "extended"})
    assert not record_event(store, "lead", "started", visitor_id="v1", meta={"lead_type": "extended"})
    # Два разных identity — дедуп не схлопывает.
    assert record_event(store, "lead", "started", visitor_id="v2", meta={"lead_type": "extended"})
    # submitted НЕ дедуплицируется: каждое событие = реальная запись в leads.
    assert record_event(store, "lead", "submitted", visitor_id="v1", meta={"lead_type": "extended"})
    assert record_event(store, "lead", "submitted", visitor_id="v1", meta={"lead_type": "extended"})
    rows = _events(store, "lead")
    assert [row["name"] for row in rows].count("started") == 2
    assert [row["name"] for row in rows].count("submitted") == 2


# --- Store.insert_lead (консервированный модуль — логика записи живая) ---

def test_store_insert_lead_duplicate_window_bounded():
    """Дубль — только в пределах окна 1 час; позже — новая строка (Store-уровень)."""
    import tempfile
    from pathlib import Path

    from app.core.store import LEAD_DUPLICATE_WINDOW_HOURS, Store

    base = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
    store = Store(Path(tempfile.mkdtemp()) / "lead_window.db", now_fn=lambda: base)
    store.init()
    try:
        assert store.insert_lead(lead_type="extended", contact="@d", visitor_id="v") == "inserted"
        assert store.insert_lead(lead_type="extended", contact="@d", visitor_id="v") == "duplicate"
        # Перемотка часов: окно прошло — дубль снова стал заявкой.
        store.now_fn = lambda: base + timedelta(hours=LEAD_DUPLICATE_WINDOW_HOURS + 0.1)
        assert store.insert_lead(lead_type="extended", contact="@d", visitor_id="v") == "inserted"
    finally:
        store.close()


def test_store_insert_lead_requires_visitor_id():
    """Без identity заявка отклоняется (ревью GLM-7 п.2): лимит иначе фиктивен."""
    import tempfile
    from pathlib import Path

    from app.core.store import Store

    store = Store(Path(tempfile.mkdtemp()) / "lead_novisitor.db")
    store.init()
    try:
        with pytest.raises(ValueError):
            store.insert_lead(lead_type="extended", contact="@d", visitor_id="")
        assert store.query_all("SELECT * FROM leads") == []
    finally:
        store.close()


def test_store_insert_lead_rejects_unknown_type():
    """lead_type до enum (ревью GLM-7 п.6): ValueError вместо CHECK-падения INSERT."""
    import tempfile
    from pathlib import Path

    from app.core.store import Store

    store = Store(Path(tempfile.mkdtemp()) / "lead_badtype.db")
    store.init()
    try:
        with pytest.raises(ValueError):
            store.insert_lead(lead_type="vip", contact="@d", visitor_id="v")
        assert store.query_all("SELECT * FROM leads") == []
    finally:
        store.close()


def test_store_rate_limit_independent_of_duplicate_window():
    """Лимит попыток живёт в СВОЁМ окне (ревью GLM-7 п.1): попытки
    снова принимаются через час, независимо от дубль-окна."""
    import tempfile
    from pathlib import Path

    from app.core.store import Store

    base = datetime(2026, 11, 27, 12, 0, 0, tzinfo=UTC)
    store = Store(Path(tempfile.mkdtemp()) / "lead_rate_window.db", now_fn=lambda: base)
    store.init()
    try:
        for i in range(3):
            assert store.insert_lead(lead_type="extended", contact=f"@u{i}", visitor_id="v") == "inserted"
        assert store.insert_lead(lead_type="extended", contact="@u4", visitor_id="v") == "rate_limited"
        # Через 1 час — окно лимита прошло, попытка снова принимается.
        store.now_fn = lambda: base + timedelta(hours=1, minutes=1)
        assert store.insert_lead(lead_type="extended", contact="@u5", visitor_id="v") == "inserted"
    finally:
        store.close()


# --- Агрегаты: заявки считаются из leads ---

def test_aggregate_stats_counts_leads_from_leads_table():
    from app.core.store import get_store

    store = get_store()
    store.insert_lead(lead_type="extended", contact="@ext", visitor_id="v1")
    store.insert_lead(lead_type="implementation", contact="@impl", visitor_id="v1")
    stats = aggregate_stats(store, "all")
    assert stats["leads_extended"] == 1
    assert stats["leads_implementation"] == 1


# --- Telegram-уведомление (без ПД) ---

def test_notify_without_env_silent(caplog, monkeypatch):
    monkeypatch.setattr(notify_service, "_ENV_INFO_SHOWN", False)  # INFO «раз на процесс»
    with caplog.at_level(logging.INFO, logger="app.services.notify_service"):
        assert notify_service.send_lead_notification("extended") is None
        assert notify_service.send_lead_notification("implementation") is None
    assert caplog.text.count("отключены") == 1


def test_notify_with_env_calls_send_message_without_pd(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN123")
    monkeypatch.setenv("TELEGRAM_LEAD_CHAT_ID", "chat42")
    calls: list[tuple[str, dict]] = []

    def stub(url: str, data: dict):
        calls.append((url, dict(data)))
        return SimpleNamespace(status_code=200)

    monkeypatch.setattr(notify_service, "_http_post", stub)
    notify_service.send_lead_notification("implementation")
    assert len(calls) == 1
    url, data = calls[0]
    assert url.startswith("https://api.telegram.org/botTOKEN123/sendMessage")
    assert data["chat_id"] == "chat42"
    text = data["text"]
    assert "Новая заявка" in text and "implementation" in text
    assert "базе заявок" in text
    # БЕЗ ПД: ни контакта, ни комментария, ни ключей env в тексте.
    assert "TOKEN123" not in text and "chat42" not in text


def test_notify_http_error_and_exception_are_swallowed(monkeypatch):
    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "TOKEN123")
    monkeypatch.setenv("TELEGRAM_LEAD_CHAT_ID", "chat42")

    monkeypatch.setattr(notify_service, "_http_post", lambda *a, **kw: SimpleNamespace(status_code=500))
    assert notify_service.send_lead_notification("extended") is None

    def broken(*a, **kw):
        raise RuntimeError("network down")

    monkeypatch.setattr(notify_service, "_http_post", broken)
    assert notify_service.send_lead_notification("extended") is None
