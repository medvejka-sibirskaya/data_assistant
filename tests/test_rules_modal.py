# Тесты решения владельца 26.11/27.11 (коммерческий модуль упрощён):
# модальное окно правил (разметка на / и /chat, вербатим-текст, чекбокс
# + disabled до принятия; 27.11 — СЕРВЕРНОЕ подтверждение POST /rules/ack,
# подписанная cookie, upload/chat-message без ack → отказ) и скрытие
# панели «Заявки» в админке (эндпоинт экспорта остаётся живым).
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.main import app

ADMIN_PASSWORD_VALUE = "rules-password-0123456789"

# Вербатим утверждённого текста (проверяем осмысленные куски каждого абзаца).
_RULES_PHRASES = (
    "Правила использования демонстрационного сервиса",
    "предварительно обезличенные данные",
    "Это правило действует для обеих моделей",
    "OpenAI через ProxyAPI или YandexGPT через Yandex Cloud",
    "При анализе изображения через GPT может передаваться само изображение",
    "отдельное закрытое внедрение и условия обработки",
    "подлежат автоматической очистке из рабочего хранилища сервиса",
    "по своим условиям использования и политикам конфиденциальности",
)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "rules-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "rules-session-secret-0123456789abcdef")
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PASSWORD_VALUE)
    monkeypatch.setenv("ADMIN_SESSION_SECRET", "rules-admin-secret-0123456789abcdef")
    from app.routes import admin as admin_module

    monkeypatch.setattr(admin_module, "ADMIN_SOFT_PAUSE_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def fresh_store():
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


def _client(ip: str = "203.0.113.71") -> TestClient:
    """Клиент БЕЗ подтверждения правил (отказы, разметка до принятия)."""
    return TestClient(app, client=(ip, 443))


def _authorized_client(ip: str = "203.0.113.71") -> TestClient:
    """Клиент с подписанной rules_ack — для сценариев ПОСЛЕ принятия правил."""
    client = TestClient(app, client=(ip, 443))
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _upload_raw(client: TestClient):
    return client.post(
        "/upload",
        files={"data_file": ("data.csv", b"a,b\n1,2\n", "text/csv")},
        headers={"HX-Request": "true"},
    )


def test_home_shows_chat_with_inline_warning():
    _assert_gate_markup(_client().get("/").text)


def test_home_gate_replaces_builtin_block():
    # 27.11 (разворот владельца): лендинга больше нет — «/» = refusal с модалом;
    # встроенный длинный блок правил не вернулся, контакты — краткой строкой.
    html = _client().get("/").text
    assert "Не загружайте персональные и конфиденциальные документы" not in html
    assert 'href="/go/telegram"' in html
    assert "окно правил" not in html  # лендинг-формулировка ушла вместе с лендингом


def test_chat_page_unlocks_after_ack():
    from app.core.session_service import (
        SESSION_COOKIE_NAME,
        session_secret,
        verify_session_cookie,
    )
    from app.routes.pages import chat_service

    client = _authorized_client()
    resp = client.post(
        "/upload",
        files={"data_file": ("data.csv", b"a,b\n1,2\n", "text/csv")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    session_id = verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    conversation_id = chat_service.create_conversation(session_id)["conversation_id"]
    try:
        page = client.get(f"/chat/{conversation_id}")
        assert page.status_code == 200
        assert 'id="rules-title"' not in page.text
        assert 'id="rules-overlay"' not in page.text
        assert f'hx-post="/chat/{conversation_id}/message"' in page.text
        assert not _is_disabled(page.text, "textarea", "message-text")
        assert not _is_disabled(page.text, "input", "data-file")
        assert '>Отправить</button>' in page.text
        assert '.docx,' in page.text
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)


def test_admin_leads_panel_hidden_but_export_alive():
    from app.core.store import get_store

    client = _authorized_client()
    auth = client.post(
        "/admin/auth",
        data={"password": ADMIN_PASSWORD_VALUE},
        headers={"origin": "http://testserver"},
        follow_redirects=True,
    )
    assert auth.status_code == 200
    store = get_store()
    store.insert_lead(
        lead_type="extended", contact="@hidden", comment="виден только в экспорте",
        visitor_id="visitor-hidden-01",
    )
    dashboard = client.get("/admin")
    assert dashboard.status_code == 200
    text = dashboard.text
    assert "Скачать заявки" not in text  # панель и её ссылки не рендерятся
    assert "@hidden" not in text  # контакты заявителей в дашборде не выводятся
    assert "Сводка" in text and "Заявки" in text  # остальные панели и метрика сохранены
    # Экспорт-эндпоинт жив (код консервирован, не удалён).
    export = client.get("/admin/export/leads")
    assert export.status_code == 200
    assert "@hidden" in export.text


# --- 27.11: серверное подтверждение правил и отказы ручек работы ---

def test_rules_ack_sets_signed_cookie():
    from app.core.rules_ack import rules_ack_ok, rules_cookie_valid

    client = _client()
    resp = client.post("/rules/ack", follow_redirects=False)
    assert resp.status_code == 303
    value = client.cookies.get(RULES_COOKIE_NAME)
    assert value and rules_cookie_valid(value)  # подпись + свежесть
    assert rules_ack_ok(client)  # с ним ручки работы открыты


def test_rules_ack_cookie_attributes():
    client = _client()
    resp = client.post("/rules/ack", follow_redirects=False)
    set_cookie = resp.headers["set-cookie"]
    assert "HttpOnly" in set_cookie and "SameSite=lax" in set_cookie
    assert "rules_ack=" in set_cookie and "Max-Age=86400" in set_cookie


def test_upload_without_rules_ack_refused_and_not_processed():
    from app.core.store import get_store

    client = _client()  # без подписанной rules_ack
    resp = _upload_raw(client)
    assert resp.status_code == 403
    assert "Сначала ознакомьтесь с правилами" in resp.text
    _assert_gate_markup(resp.text)
    assert resp.text.count("Форма заявок") == 0  # не путать с отключёнными заявками
    # Обработка не выполнялась: ни файла в квоте, ни события загрузки.
    assert get_store().query_all("SELECT * FROM api_usage") == []
    uploads = get_store().query_all("SELECT * FROM demo_sessions")
    assert uploads == []


def test_upload_with_forged_rules_ack_refused():
    client = _client()
    client.cookies.set(RULES_COOKIE_NAME, "1.forged-signature")
    resp = _upload_raw(client)
    assert resp.status_code == 403
    assert "Сначала ознакомьтесь с правилами" in resp.text

    # Просроченная подпись (сдвиг > 24 ч тем же секретом) = нет ack.
    import time

    from app.core.rules_ack import issue_rules_cookie, rules_cookie_valid

    stale = issue_rules_cookie(ts=int(time.time()) - 25 * 3600)
    client.cookies.set(RULES_COOKIE_NAME, stale)
    assert not rules_cookie_valid(client.cookies.get(RULES_COOKIE_NAME))
    assert _upload_raw(client).status_code == 403


def test_chat_message_without_rules_ack_refused():
    from app.core.session_service import (
        SESSION_COOKIE_NAME,
        session_secret,
        verify_session_cookie,
    )
    from app.core.store import get_store
    from app.routes.pages import chat_service

    client = _client()
    # Загрузка без ack — тоже отказ; создаём чат и сессию напрямую, чтобы
    # проверить ИМЕННО refusal у message (в обход upload).
    resp = _upload_raw(client)
    assert resp.status_code == 403
    session_id = verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    conversation_id = chat_service.create_conversation(session_id)["conversation_id"]
    try:
        resp = client.post(f"/chat/{conversation_id}/message", data={"message_text": "привет"})
        assert resp.status_code == 403
        assert "Сначала ознакомьтесь с правилами" in resp.text
        _assert_gate_markup(resp.text)
        # В api_usage ничего не ушло, ход не посчитан.
        assert get_store().query_all("SELECT * FROM api_usage") == []
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)


def test_upload_after_rules_ack_passes():
    client = _client()
    client.post("/rules/ack", follow_redirects=False)
    resp = _upload_raw(client)
    assert resp.status_code == 200
    from app.core.store import get_store

    assert get_store().query_all("SELECT COUNT(*) AS n FROM visitors")[0]["n"] >= 1


def _is_disabled(html: str, tag: str, element_id: str) -> bool:
    import re

    markup = re.search(rf'<{tag}\b[^>]*\bid="{element_id}"[^>]*>', html)
    assert markup is not None
    return "disabled" in markup.group()


def _assert_gate_markup(html: str) -> None:
    assert "можно выбрать GPT (OpenAI) или Яндекс (YandexGPT)" in html
    for phrase in _RULES_PHRASES:
        assert phrase in html
    assert 'action="/rules/ack"' in html
    assert ">Ознакомлен</button>" in html
    assert html.index('id="chat-thread"') < html.index('</article>') < html.index('id="rules-title"')
    assert html.index('id="rules-title"') < html.index('id="message-text"')
    assert _is_disabled(html, "textarea", "message-text")
    assert _is_disabled(html, "input", "data-file")
    assert 'disabled>Отправить</button>' in html
    assert 'hx-post="/chat/' not in html
    assert 'id="rules-overlay"' not in html


def test_home_gate_page_no_chat_file():
    from app.routes.pages import chat_service

    client = _client()
    chat_dir = chat_service.chat_dir
    assert chat_dir.exists() or chat_dir.mkdir(parents=True, exist_ok=True) is None
    before = set(chat_dir.glob("*.json"))
    resp = client.get("/")
    assert resp.status_code == 200
    _assert_gate_markup(resp.text)
    # Бай-пас мусора: чат и visit-событие не создаются.
    assert set(chat_dir.glob("*.json")) == before
    from app.core.store import get_store

    assert get_store().query_all("SELECT * FROM events WHERE category='visit'") == []


def test_home_with_rules_ack_creates_chat():
    client = _authorized_client()
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers.get("location", "")
    assert location.startswith("/chat/")
    try:
        chat = client.get(location)
        assert chat.status_code == 200
        # Страница чата со счётчиком бесплатного доступа (демо-лимиты не тронуты).
        assert "Осталось запросов: 5 из 5" in chat.text
        # Visit-событие записано на реальном входе.
        from app.core.store import get_store

        assert get_store().query_all("SELECT * FROM events WHERE category='visit'") != []
    finally:
        (chat_service_chat_dir() / f"{location.rsplit('/', 1)[-1]}.json").unlink(missing_ok=True)


def test_start_without_rules_ack_is_gate_no_chat_file():
    from app.routes.pages import chat_service

    client = _client()
    chat_dir = chat_service.chat_dir
    assert chat_dir.exists() or chat_dir.mkdir(parents=True, exist_ok=True) is None
    before = set(chat_dir.glob("*.json"))
    resp = client.get("/start")
    assert resp.status_code == 200
    _assert_gate_markup(resp.text)
    # Чат НЕ создан ни при каком раскладе.
    assert set(chat_dir.glob("*.json")) == before


def test_rules_ack_redirects_home_and_sets_cookie():
    """Принятие правил: POST /rules/ack (нативная кнопка памятки) → cookie
    + 303 на «/», откуда ack-валидный клиент уже уезжает 303-м в новый чат."""
    client = _client()
    ack = client.post("/rules/ack", follow_redirects=False)
    assert ack.status_code == 303
    assert ack.headers.get("location") == "/"  # реферера нет до первого входа — дефолт «/»
    set_cookie = ack.headers.get("set-cookie", "")
    assert "rules_ack=" in set_cookie and "Max-Age=86400" in set_cookie
    chat = client.get("/", follow_redirects=True)
    assert chat.status_code == 200
    assert chat.url.path.startswith("/chat/")
    assert 'action="/rules/ack"' not in chat.text
    assert not _is_disabled(chat.text, "textarea", "message-text")
    assert 'hx-post="' + chat.url.path + '/message"' in chat.text


@pytest.mark.parametrize("target, expected", [
    ("/start", "/start"),
    ("/chat/0123456789abcdef0123456789abcdef", "/chat/0123456789abcdef0123456789abcdef"),
    ("https://example.invalid/", "/"),
    ("//example.invalid/", "/"),
])
def test_rules_ack_redirect_is_limited_to_local_chat(target, expected):
    response = _client().post(
        "/rules/ack",
        data={"return_to": target},
        headers={"referer": "https://example.invalid/"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == expected


def test_start_with_rules_ack_creates_chat():
    client = _authorized_client()
    resp = client.get("/start", follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers.get("location", "")
    assert location.startswith("/chat/")
    try:
        chat = client.get(location)
        assert chat.status_code == 200
        # Страница чата со счётчиком бесплатного доступа (демо-лимиты не тронуты).
        assert "Осталось запросов: 5 из 5" in chat.text
    finally:
        (chat_service_chat_dir() / f"{location.rsplit('/', 1)[-1]}.json").unlink(missing_ok=True)


def chat_service_chat_dir():
    from app.routes.pages import chat_service

    return chat_service.chat_dir


def test_full_path_rules_upload_start_chat():
    """Сквозной путь с живого сайта: gate-страница → принял правила (кнопка
    памятки) → загрузил файл → preview 200 → /start → чат 200 со счётчиком."""
    client = _client("203.0.113.87")
    # 0) до принятия: «/» = gate-страница, загрузка отклоняется (серверно).
    gate = client.get("/")
    assert gate.status_code == 200
    _assert_gate_markup(gate.text)
    refused = client.post(
        "/upload",
        files={"data_file": ("x.csv", b"a,b\n1,2\n", "text/csv")},
        headers={"HX-Request": "true"},
    )
    assert refused.status_code == 403
    from app.routes.pages import chat_service

    # 1) принял правила (нативная кнопка памятки, редирект по referer).
    ack = client.post("/rules/ack", headers={"referer": "http://testserver/"}, follow_redirects=False)
    assert ack.status_code == 303
    # 2) загрузил CSV примера rashody (обычный POST без htmx → 303 на /preview).
    csv_path = Path(__file__).resolve().parents[1] / "examples" / "demo_rashody" / "rashody_2026.csv"
    upload = client.post(
        "/upload",
        files={"data_file": ("rashody_2026.csv", csv_path.read_bytes(), "text/csv")},
        follow_redirects=False,
    )
    assert upload.status_code == 303
    preview_url = upload.headers.get("location", "")
    assert preview_url.startswith("/preview/")
    # 3) preview 200.
    assert client.get(preview_url).status_code == 200
    # 4) GET /start → 303 на чат.
    start = client.get("/start", follow_redirects=False)
    assert start.status_code == 303
    chat_url = start.headers.get("location", "")
    conversation_id = chat_url.rsplit("/", 1)[-1]
    chat_files = [conversation_id]
    try:
        # 5) чат 200 со счётчиком; загруженный файл доступен в этой сессии.
        chat = client.get(chat_url)
        assert chat.status_code == 200
        assert "Осталось запросов: 5 из 5" in chat.text
        # 6) FAB «+ Новый чат» (клик по ссылке) → /start → НОВЫЙ чат-файл.
        assert 'class="new-chat-fab" href="/start"' in chat.text
        assert "+ Новый чат" in chat.text
        again = client.get("/start", follow_redirects=False)
        assert again.status_code == 303
        next_chat_url = again.headers.get("location", "")
        next_id = next_chat_url.rsplit("/", 1)[-1]
        assert next_id != conversation_id
        chat_files.append(next_id)
    finally:
        for conversation in chat_files:
            (chat_service.chat_dir / f"{conversation}.json").unlink(missing_ok=True)
