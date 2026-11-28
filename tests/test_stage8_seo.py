# Тесты этапа 8: техническое SEO + подготовка Яндекс Метрики.
# robots.txt (публичный sitemap + Disallow служебных), sitemap.xml (5 URL),
# canonical/OG на публичных страницах, noindex на сессионных/служебных,
# JSON-LD лендинга, Метрика/верификация только по env.
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.core.session_service import (
    SESSION_COOKIE_NAME,
    session_secret,
    verify_session_cookie,
)
from app.main import app
from app.routes.pages import chat_service

PROJECT_ROOT = Path(__file__).resolve().parents[1]

_DEFAULT_BASE = "https://data.example.com"

# Служебные пути robots.txt (дублируют порядок роута — проверяем и его).
_ROBOTS_DISALLOW = (
    "/chat/",
    "/preview/",
    "/results/",
    "/lead",
    "/download/",
    "/actions/",
    "/upload",
    "/go/",
    "/admin/",
    "/static/vendor/",
    "/start",
)


@pytest.fixture()
def client(monkeypatch):
    """Клиент с гейтом без турникета и выключенными SEO-env (каждый тест задаёт своё)."""
    monkeypatch.setenv("MAINTENANCE_GATE", "0")
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage8-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage8-secret-0123456789abcdef")
    monkeypatch.setenv("AI_KILL_SWITCH", "0")
    for var in (
        "BASE_PUBLIC_URL",
        "YANDEX_METRIKA_ID",
        "YANDEX_VERIFICATION_CODE",
        "GOOGLE_VERIFICATION_CODE",
    ):
        monkeypatch.delenv(var, raising=False)
    client = TestClient(app, client=("203.0.113.180", 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


@pytest.fixture()
def fresh_store():
    from app.core.store import get_store

    store = get_store()
    store.close()
    for suffix in ("", "-wal", "-shm"):
        db_path = Path(os.environ["DB_PATH"] + suffix)
        if db_path.exists():
            db_path.unlink()
    store.init()
    yield


# --- robots.txt ---


def test_robots_disallows_and_sitemap(client):
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert f"Sitemap: {_DEFAULT_BASE}/sitemap.xml" in resp.text
    lines = resp.text.splitlines()
    assert lines[0] == "User-agent: *"
    for path in _ROBOTS_DISALLOW:
        assert any(line.startswith(f"Disallow: {path}") for line in lines), path
    assert "User-agent: *" in resp.text


def test_robots_static_routes_available_under_gate(monkeypatch):
    """Гейт хотфикса (владелец 26.11: MAINTENANCE_GATE=1 явно) не закрывает SEO-файлы."""
    monkeypatch.setenv("MAINTENANCE_GATE", "1")
    with TestClient(app) as gate_client:
        assert gate_client.get("/robots.txt").status_code == 200
        assert gate_client.get("/sitemap.xml").status_code == 200


def test_robots_disallow_all_while_gate_on(monkeypatch):
    """Условие владельца 26.11: турникет и индексация связаны — пока прод
    за турникетом (MAINTENANCE_GATE=1), robots отдаёт хотфикс-вариант."""
    monkeypatch.setenv("MAINTENANCE_GATE", "1")
    resp = TestClient(app).get("/robots.txt")
    assert resp.status_code == 200
    assert "Sitemap" not in resp.text
    lines = resp.text.splitlines()
    assert lines[0] == "User-agent: *"
    assert "Disallow: /" in lines
    # SEO-вариант не отдан: служебных отдельных строк нет.
    assert "Disallow: /chat/" not in lines


# --- sitemap.xml ---


def test_sitemap_contains_all_public_urls(client):
    """Главная, каталог и три демонстрационных примера."""
    resp = client.get("/sitemap.xml")
    assert resp.status_code == 200
    assert "xml" in resp.headers.get("content-type", "")
    body = resp.text
    assert body.count("<url>") == 5, body
    assert f"<loc>{_DEFAULT_BASE}/examples</loc>" in body
    assert f"<loc>{_DEFAULT_BASE}/</loc>" in body
    assert f"<loc>{_DEFAULT_BASE}/examples</loc>" in body
    for slug in ("prodazhi", "rashody", "opros"):
        assert f"<loc>{_DEFAULT_BASE}/examples/{slug}</loc>" in body
    # lastmod = built_at кэша примеров (константа сборки).
    assert "<lastmod>2026-11-25T12:00:00+00:00</lastmod>" in body
    assert "changefreq" not in body
    assert "priority" not in body


# --- canonical / OG / noindex ---


def test_examples_canonical_og_description_noindex_absent(client):
    """Разворот владельца 27.11: лендинга больше нет — canonical/OG/описание
    проверяются на публичных примерах; JSON-LD (SoftwareApplication) законсервирован
    вместе с index.html — в рендере нигде не остаётся."""
    html = client.get("/examples").text
    assert f'<link rel="canonical" href="{_DEFAULT_BASE}/examples">' in html
    assert '<meta property="og:title"' in html
    assert '<meta property="og:type" content="website">' in html
    assert "og:description" in html
    assert f'og:url" content="{_DEFAULT_BASE}/examples">' in html
    # Ревью 26.11 (п.2): description в сниппет, не только в OG.
    assert '<meta name="description" content="' in html
    assert 'name="robots" content="noindex, nofollow"' not in html
    # Без env — нет ни Метрики, ни верификации.
    assert "mc.yandex.ru" not in html
    assert "yandex-verification" not in html
    assert "google-site-verification" not in html
    detail = client.get("/examples/prodazhi").text
    assert f'<link rel="canonical" href="{_DEFAULT_BASE}/examples/prodazhi">' in detail
    assert 'name="robots" content="noindex, nofollow"' not in detail


def test_public_home_has_seo_metadata_and_accessible_assets(client):
    fresh = TestClient(app, client=("203.0.113.181", 443))
    resp = fresh.get("/")
    assert resp.status_code == 200
    assert '<meta name="robots" content="noindex, nofollow">' not in resp.text
    assert '<title>AI Data Assistant</title>' in resp.text
    assert f'<link rel="canonical" href="{_DEFAULT_BASE}/">' in resp.text
    assert "og:description" in resp.text
    assert f'property="og:image" content="{_DEFAULT_BASE}/static/ai-data-assistant-og.png"' in resp.text
    assert fresh.get("/static/ai-data-assistant-og.png").headers["content-type"] == "image/png"
    assert fresh.get("/favicon.ico").status_code == 200
    assert 'href="#chat-help"' in resp.text and 'id="chat-help"' in resp.text
    assert "Ознакомлен" in resp.text  # памятка + кнопка принятия
    assert 'id="rules-overlay"' not in resp.text  # refusal-модалов для визитора нет


def test_home_with_rules_ack_redirects_to_chat(client, fresh_store):
    resp = client.get("/", follow_redirects=False)
    assert resp.status_code == 303
    location = resp.headers.get("location", "")
    assert location.startswith("/chat/")
    try:
        assert client.get(location).status_code == 200
    finally:
        chat_dir = chat_service.chat_dir
        (chat_dir / f"{location.rsplit('/', 1)[-1]}.json").unlink(missing_ok=True)


def test_noindex_stays_on_session_and_lead_pages(client, fresh_store):
    """Ревью 26.11 (п.4): noindex покрыт всеми сессионными роутами + lead."""
    lead_file_id = _upload_and_get_file_id(client)

    # lead: служебная форма — noindex, без canonical.
    lead = client.get("/lead").text
    assert 'name="robots" content="noindex, nofollow"' in lead
    assert 'rel="canonical"' not in lead

    # preview/results: сессионные страницы — noindex, без canonical.
    for page in ("preview", "results"):
        resp = client.get(f"/{page}/{lead_file_id}")
        assert resp.status_code == 200, page
        assert 'name="robots" content="noindex, nofollow"' in resp.text, page
        assert 'rel="canonical"' not in resp.text, page

    # chat: сессионная страница — noindex, без canonical (полный флоу этапа 6).
    session_id = verify_session_cookie(
        client.cookies.get(SESSION_COOKIE_NAME), session_secret()
    )
    conversation_id = chat_service.create_conversation(session_id)["conversation_id"]
    chat = client.get(f"/chat/{conversation_id}")
    assert chat.status_code == 200
    assert 'name="robots" content="noindex, nofollow"' in chat.text
    assert 'rel="canonical"' not in chat.text


def _upload_and_get_file_id(client: TestClient) -> str:
    """Загрузка (демо-файл продаж: /results с тривиальным 2-колоночным CSV
    пред-существенно падает на дефолтных графиках — вне рамок этапа 8);
    file_id из HX-Push-Url (как в test_stage1_security)."""
    demo_path = PROJECT_ROOT / "examples" / "demo_prodazhi" / "prodazhi_2026.xlsx"
    upload = client.post(
        "/upload",
        files={
            "data_file": (
                "prodazhi_2026.xlsx",
                demo_path.read_bytes(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
        headers={"HX-Request": "true"},
    )
    assert upload.status_code == 200
    file_id = upload.headers.get("HX-Push-Url", "").rstrip("/").split("/")[-1]
    assert file_id, upload.headers
    return file_id


def test_base_public_url_env_override(client, monkeypatch):
    monkeypatch.setenv("BASE_PUBLIC_URL", "https://demo.example")
    html = client.get("/examples").text
    assert '<link rel="canonical" href="https://demo.example/examples">' in html
    robots = client.get("/robots.txt").text
    assert "Sitemap: https://demo.example/sitemap.xml" in robots


# --- Метрика ---


def test_metrika_absent_without_env(client):
    assert "mc.yandex.ru" not in client.get("/examples").text


def test_metrika_script_with_goals(client, monkeypatch):
    monkeypatch.setenv("YANDEX_METRIKA_ID", "12345678")
    html = client.get("/examples").text
    assert 'ym(12345678, "init"' in html
    assert "mc.yandex.ru/watch/12345678" in html
    # Цели: reachGoal по существующим событиям этапов 5–7.
    for goal in ("lead_submit", "lead_view", "example_view", "outbound_click"):
        assert f'"reachGoal", "{goal}"' in html
    # Содержимое не передаётся: вебвизор выключен (pageview без данных пользователя).
    assert "webvisor: false" in html
    assert "webvisor: true" not in html


def test_metrika_ignores_non_numeric_id(client, monkeypatch):
    monkeypatch.setenv("YANDEX_METRIKA_ID", "not-a-number")
    assert "mc.yandex.ru" not in client.get("/examples").text
    # Ревью 26.11 (п.6): не-ASCII цифры (арабские и т.п.) тоже отклоняются.
    monkeypatch.setenv("YANDEX_METRIKA_ID", "١٢٣")
    assert "mc.yandex.ru" not in client.get("/examples").text


def test_metrika_works_in_chat_and_is_absent_on_disabled_lead(client, fresh_store, monkeypatch):
    monkeypatch.setenv("YANDEX_METRIKA_ID", "87654321")
    assert _upload_and_get_file_id(client)
    lead = client.get("/lead")
    assert lead.status_code == 410  # отключённая форма — заглушка без Метрики
    assert "mc.yandex.ru" not in lead.text
    chat = client.get(
        f"/chat/{chat_service.create_conversation(verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret()))['conversation_id']}"
    )
    assert chat.status_code == 200
    assert "mc.yandex.ru" in chat.text
    assert 'data-metrika-goals=' not in chat.text


def test_goals_mark_successful_chat_actions_only(client, fresh_store, monkeypatch):
    from app.services.ai_service import AIPlan

    monkeypatch.setenv("YANDEX_METRIKA_ID", "87654321")
    monkeypatch.setattr(chat_service.ai_service, "plan_response", lambda **_: AIPlan("Ответ", []))
    chat = client.get("/", follow_redirects=False).headers["location"]
    headers = {"HX-Request": "true"}
    message = client.post(
        chat + "/message", data={"message_text": "Проверь файл"},
        files={"data_file": ("demo.csv", b"month,sales\nJan,10\n", "text/csv")}, headers=headers,
    )
    assert message.status_code == 200
    assert 'data-metrika-goals="file_uploaded,answer_received"' in message.text
    assert 'data-metrika-goals=' not in client.get(chat).text
    empty = client.post(chat + "/message", headers=headers)
    assert 'data-metrika-goals=' not in empty.text


def test_lead_submit_goal_marker_disabled_with_lead(client):
    """27.11 (решение владельца): /lead отключён — цели lead_submit/lead_view
    в partial Метрики остаются (консервировано), но стрелять неоткуда: POST
    /lead отвечает 410-заглушкой «Форма заявок отключена» без маркера/формы."""
    resp = client.post(
        "/lead",
        data={"lead_type": "extended", "contact": "@stage8tester", "comment": "",
              "consent": "1", "company_website": ""},
    )
    assert resp.status_code == 410
    assert "Форма заявок отключена" in resp.text
    assert 'data-lead-success=' not in resp.text  # маркера успех-заявки нет — цель не сработает


# --- Верификация вебмастеров ---


def test_verification_metas_from_env(client, monkeypatch):
    monkeypatch.setenv("YANDEX_VERIFICATION_CODE", "test-yandex-code")
    monkeypatch.setenv("GOOGLE_VERIFICATION_CODE", "test-google-code")
    html = client.get("/examples").text
    assert 'name="yandex-verification" content="test-yandex-code"' in html
    assert 'name="google-site-verification" content="test-google-code"' in html


def test_verification_metas_absent_by_default(client):
    examples = client.get("/examples").text
    assert "yandex-verification" not in examples
    assert "google-site-verification" not in examples
    # Страница примера тоже без verification-тегов, если env не задан.
    assert "yandex-verification" not in client.get("/examples/prodazhi").text
