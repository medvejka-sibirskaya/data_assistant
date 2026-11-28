# Тесты этапа 6: интерфейс, русификация, демонстрационные примеры.
# Страницы примеров (/examples) работают без API и квоты; события
# example/example_viewed|downloaded пишутся; счётчик бесплатного доступа —
# из серверных данных; русификация надписей; локальное время сообщений.
import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.session_service import (
    SESSION_COOKIE_NAME,
    session_secret,
    verify_session_cookie,
)
from app.main import app
from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.routes.pages import chat_service
from app.services.ai_service import normalize_chart_type

TEMPLATES_DIR = Path(__file__).resolve().parents[1] / "templates"


@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage6-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage6-session-secret-0123456789abcdef")
    monkeypatch.setenv("AI_KILL_SWITCH", "0")


@pytest.fixture(autouse=True)
def fresh_store():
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


def _client(ip: str = "203.0.113.200") -> TestClient:
    client = TestClient(app, client=(ip, 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _session_id(client: TestClient) -> str:
    return verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())


def _upload(client: TestClient, name: str = "table.csv", content: bytes = b"a,b\n1,2\n3,4\n"):
    return client.post(
        "/upload",
        files={"data_file": (name, content, "text/csv")},
        headers={"HX-Request": "true"},
    )


def _stub_plan(monkeypatch):
    calls: list = []

    def _fake(**kwargs):
        calls.append(kwargs)
        from types import SimpleNamespace
        return SimpleNamespace(assistant_message="стаб-ответ этапа 6", actions=[])

    monkeypatch.setattr(chat_service.ai_service, "plan_response", _fake)
    return calls


# --- Список примеров и страницы (без API) ---

def test_examples_index_available_and_lists_three():
    client = _client()
    resp = client.get("/examples")
    assert resp.status_code == 200
    text = resp.text
    assert "Анализ продаж" in text and "Анализ расходов" in text and "Опрос сотрудников" in text
    assert text.count("/examples/prodazhi") + text.count("/examples/rashody") + text.count("/examples/opros") >= 6


def test_example_detail_pages_render_cached_results():
    client = _client()
    for slug, marker in (
        ("prodazhi", "prodazhi_2026.xlsx"),
        ("rashody", "rashody_2026.csv"),
        ("opros", "opros_sotrudnikov.docx"),
    ):
        resp = client.get(f"/examples/{slug}")
        assert resp.status_code == 200, slug
        assert marker in resp.text, slug
        # Честная подпись обязательна на каждой странице примера.
        assert "рассчитаны локальным движком" in resp.text


def test_example_pages_never_call_model():
    client = _client()
    calls = []
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(
        chat_service.ai_service, "plan_response",
        lambda **kw: calls.append(1) or kw,
    )
    try:
        assert client.get("/examples").status_code == 200
        assert client.get("/examples/prodazhi").status_code == 200
        assert client.get("/examples/rashody").status_code == 200
        assert client.get("/examples/opros").status_code == 200
    finally:
        monkeypatch.undo()
    assert calls == []


def test_example_unknown_slug_404():
    client = _client()
    assert client.get("/examples/nope").status_code == 404
    assert client.get("/examples/nope/download").status_code == 404


def test_example_download_serves_source_file():
    client = _client()
    settings = get_settings()
    resp = client.get("/examples/rashody/download")
    assert resp.status_code == 200
    assert resp.headers["content-disposition"].startswith('attachment; filename="rashody_2026.csv"')
    body = resp.content.decode("utf-8")
    assert body.splitlines()[0] == "Месяц,Статья,Сумма_₽"
    assert settings.examples_dir.exists()


def test_examples_available_under_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "1")
    client = _client()
    assert client.get("/examples").status_code == 200
    assert client.get("/examples/opros").status_code == 200
    assert client.get("/examples/opros/download").status_code == 200
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


# --- События example_viewed / example_downloaded ---

def test_events_viewed_and_downloaded_written():
    from app.core.store import get_store

    client = _client("203.0.113.201")
    client.get("/examples/prodazhi")
    client.get("/examples/prodazhi/download")
    rows = get_store().query_all("SELECT * FROM events WHERE category='example' ORDER BY id")
    assert [(row["name"], json.loads(row["meta_json"])["slug"]) for row in rows] == [
        ("example_viewed", "prodazhi"),
        ("example_downloaded", "prodazhi"),
    ]


# --- Просмотр примеров не касается квоты ---

def test_example_view_creates_no_quota_state():
    from app.core.store import get_store

    client = _client("203.0.113.202")
    before = client.get("/examples")
    assert before.status_code == 200
    store = get_store()
    assert list(store.query_all("SELECT * FROM demo_sessions")) == []  # без списаний
    # reserve_ai_request не вызван: квотных demo_sessions/visitors нет вовсе.
    assert list(store.query_all("SELECT * FROM visitors WHERE demo_used = 1")) == []


def test_example_page_updates_free_access_counter_in_chat():
    client = _client("203.0.113.203")
    assert _upload(client).status_code == 200
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    resp = client.get(f"/chat/{conversation_id}")
    assert resp.status_code == 200
    assert "Документы: 0 из 1 доступно" in resp.text
    assert "Осталось запросов: 5 из 5" in resp.text
    assert "Без регистрации" in resp.text


def test_counter_shows_zero_after_messages_exhausted(monkeypatch):
    _stub_plan(monkeypatch)
    client = _client("203.0.113.204")
    assert _upload(client).status_code == 200
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    for turn in ("раз", "два", "три", "четыре", "пять"):
        resp = client.post(
            f"/chat/{conversation_id}/message",
            data={"message_text": turn},
        )
        assert resp.status_code == 200, turn
    page = client.get(f"/chat/{conversation_id}")
    assert "Осталось запросов: 0 из 5" in page.text
    assert "Примеры доступны без лимита" in page.text


# --- Скачанный пример загружается в чат на обычных лимитах ---

def test_example_file_uploaded_to_chat_uses_document_quota():
    client = _client("203.0.113.205")
    # 1) скачиваем исходник примера (доступно без квоты);
    source = client.get("/examples/prodazhi/download")
    assert source.status_code == 200
    # 2) загружаем его в чат как обычную загрузку;
    resp = client.post(
        "/upload",
        files={"data_file": ("prodazhi_2026.xlsx", source.content,
                             "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    # 3) кворум документа израсходован: вторая загрузка отклонена.
    rejected = client.post(
        "/upload",
        files={"data_file": ("other.csv", b"x,y\n1,2\n", "text/csv")},
        headers={"HX-Request": "true"},
    )
    assert rejected.status_code == 400
    from app.core.store import get_store
    rows = get_store().query_all("SELECT * FROM demo_sessions")
    assert len(rows) == 1


# --- Русификация надписей ---

def _template_text() -> str:
    return "\n".join(
        path.read_text(encoding="utf-8")
        for path in sorted(TEMPLATES_DIR.rglob("*.html"))
    )


def test_templates_have_no_english_labels():
    page_text = _template_text()
    forbidden_literals = [
        ">Preview</button>", ">Summary</button>", ">histogram</option>",
        ">line</option>", ">bar</option>", ">Summary</li>", "NaN profile",
        "DOCX report", "rows/px", "alt=\"Preview\"",
        "построй pie по колонке", "сохрани summary",
    ]
    found = [literal for literal in forbidden_literals if literal in page_text]
    assert found == []


def test_template_help_says_assistant_not_bot():
    page_text = _template_text()
    assert "Ассистент работает с файлами" in page_text
    assert "круговую диаграмму" in page_text


def test_chart_recognizes_russian_names():
    assert normalize_chart_type("круговая диаграмма") == "pie"
    assert normalize_chart_type("Круговая") == "pie"
    assert normalize_chart_type("точечная") == "scatter"
    assert normalize_chart_type("столбчатая диаграмма") == "bar"
    assert normalize_chart_type("гистограмма") == "histogram"
    assert normalize_chart_type("линейный график") == "line"
    assert normalize_chart_type("pie") == "pie"
    assert normalize_chart_type("что-то неизвестное") is None


def test_chat_fallback_detects_russian_chart():
    assert chat_service._detect_chart_type("построй круговую диаграмму") == "pie"
    assert chat_service._detect_chart_type("построй гистограмму") == "histogram"
    assert chat_service._detect_chart_type("точечная диаграмма") == "scatter"
    assert chat_service._detect_chart_type("проанализируй") == "bar"


def test_chart_service_accepts_russian_chart_type():

    aliases = {
        "круговая диаграмма": "pie",
        "столбчатая диаграмма": "bar",
        "гистограмма": "histogram",
    }
    for name, expected in aliases.items():
        normalized = normalize_chart_type(name)
        assert normalized == expected, (name, normalized)


def test_upload_via_chat_returns_russian_attachment_label():
    client = _client("203.0.113.206")
    # Сначала любой запрос: middleware выдаёт cookie-сессию.
    warming = client.get("/examples")  # лендинг свёрнут (27.11) — прогрев на примерах
    assert warming.status_code == 200
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    resp = client.post(
        f"/chat/{conversation_id}/message",
        data={"message_text": ""},
        files={"data_file": ("данные.csv", b"a,b\n1,2\n", "text/csv")},
    )
    assert resp.status_code == 200
    assert "таблица ·" in resp.text  # kind вместо вида "table"


# --- Время сообщений (JS) и UTC-хранение ---

def test_message_time_localizes_in_browser_only():
    js = (Path(__file__).resolve().parents[1] / "static" / "js" / "app.js").read_text(encoding="utf-8")
    assert "localizeMessageTimes" in js
    assert "toLocaleTimeString" in js
    shell = (Path(__file__).resolve().parents[1] / "templates" / "partials" / "chat_shell.html").read_text(encoding="utf-8")
    assert 'data-utc="{{ message.created_at }}"' in shell
    # Сервер отдаёт UTC-метку как fallback до JS:
    assert "{{ message.time_label }}" in shell


def test_stored_message_keeps_utc_created_at():
    conversation = chat_service.create_conversation(None)
    message = conversation["messages"][0]
    assert message["created_at"].endswith("+00:00")  # хранение UTC не тронуто
