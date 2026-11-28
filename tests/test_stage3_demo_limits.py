# Тесты этапа 3: гостевые ограничения (1 документ / 5 запросов ИИ / TTL 24 ч),
# атомарный резерв запросов, fail-closed секретов, автоматическая очистка.
# Управляемое время — injectable now_fn в Store (подмена не двигает реальные файлы).
import asyncio
import json
import os
import threading
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient

from app.core.demo_gate import (
    SERVICE_CLOSED_TEXT,
    demo_quota_context,
    get_visitor,
)
from app.core.session_service import SESSION_COOKIE_NAME, session_secret, verify_session_cookie
from app.core.store import Store, get_store, load_document_ids, row_is_expired
from app.core.visitor import visitor_id_for_ip
from app.main import app
from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.routes.pages import chat_service
from app.services.ai_service import AIPlan, AIServiceConfigurationError, AIServiceRequestError
from app.services.cleanup_service import run_cleanup

BASE = datetime(2026, 11, 24, 12, 0, 0, tzinfo=timezone.utc)


# --- Фикстуры ---

@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    """Платные операции разрешены (fail-closed проверяется отдельным тестом)."""
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage3-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage3-session-secret-0123456789abcdef")


@pytest.fixture(autouse=True)
def fresh_store():
    """Чистая БД на каждый тест: синглтон переоткрывается на том же DB_PATH.

    Ревью #16: чаты и загрузочные файлы предыдущего теста тоже не переживают.
    """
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


# --- Хелперы ---

def _client(ip: str = "203.0.113.50") -> TestClient:
    # request.client задаётся явно: visitor_id = HMAC(ip) строится из него.
    client = TestClient(app, client=(ip, 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _upload(client: TestClient, name: str = "data.csv", payload: bytes = b"a,b\n1,2\n3,4\n",
            content_type: str = "text/csv", extra_headers: dict | None = None):
    headers = {"HX-Request": "true"}
    if extra_headers:
        headers.update(extra_headers)
    return client.post(
        "/upload",
        files={"data_file": (name, payload, content_type)},
        headers=headers,
    )


def _file_id(resp) -> str:
    return resp.headers["HX-Push-Url"].rsplit("/", 1)[-1]


def _settle(client: TestClient) -> str:
    client.get("/robots.txt")
    return client.cookies.get(SESSION_COOKIE_NAME)


def _stub_plan(monkeypatch, calls: list, *, raise_exc: Exception | None = None,
               message: str = "стаб-ответ этапа 3") -> None:
    def fake_plan(**_kwargs):
        calls.append(1)
        if raise_exc is not None:
            raise raise_exc
        return AIPlan(assistant_message=message, actions=[])

    monkeypatch.setattr(chat_service.ai_service, "plan_response", fake_plan)


@contextmanager
def _conversation(client: TestClient):
    """Создаёт чат для сессии клиента и удаляет файл чата после теста."""
    session_id = verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
    conversation_id = chat_service.create_conversation(session_id)["conversation_id"]
    try:
        yield conversation_id
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)


# --- Кворум документа ---

def test_first_document_reserves_slot_and_second_refused():
    client = _client()
    resp = _upload(client)
    assert resp.status_code == 200

    store = get_store()
    visitor = store.query_one("SELECT * FROM visitors")
    assert visitor["demo_used"] == 1
    session = store.query_one("SELECT * FROM demo_sessions")
    assert session["status"] == "document_loaded"

    second = _upload(client, name="second.csv", payload=b"x,y\n5,6\n")
    assert second.status_code == 400
    assert "Бесплатный доступ даёт загрузку одного документа" in second.text
    # Отказанный документ не остаётся в хранилище.
    assert len(list(Path(os.environ["UPLOAD_DIR"]).glob("*second*"))) == 0


def test_new_cookie_same_visitor_second_document_refused():
    ip = "203.0.113.54"
    first = _client(ip)
    assert _upload(first).status_code == 200
    # Cookie удалена: новая сессия, но тот же visitor → кворум уже израсходован.
    stranger_cookie = _client(ip)
    resp = _upload(stranger_cookie)
    assert resp.status_code == 400
    assert "уже использован доступ" in resp.text


# --- Кворум запросов ИИ ---

def test_owner_has_no_demo_quota_but_respects_service_budget(monkeypatch, fresh_store, tmp_path):
    owner_ip = "203.0.113.206"
    monkeypatch.setenv("DEMO_OWNER_IP", owner_ip)
    owner = _client(owner_ip)
    for i in range(2):
        assert _upload(owner, name=f"sample{i}.csv").status_code == 200
    calls: list = []
    _stub_plan(monkeypatch, calls)
    with _conversation(owner) as conversation_id:
        for _ in range(6):
            response = owner.post(f"/chat/{conversation_id}/message", data={"message_text": "привет"})
            assert response.status_code == 200
        assert len(calls) == 6
        assert "Осталось запросов:" not in response.text
        assert "Доступ до" not in response.text
    assert fresh_store.query_all("SELECT * FROM demo_sessions") == []
    isolated = Store(db_path=tmp_path / "owner-budget.db")
    try:
        assert isolated.reserve_ai_request("owner", "unused", daily_budget=1, demo_exempt=True) == "ok"
        assert isolated.reserve_ai_request("owner", "unused", daily_budget=1, demo_exempt=True) == "budget"
    finally:
        isolated.close()


def test_five_messages_pass_sixth_gets_final_text_model_not_called(monkeypatch):
    client = _client("203.0.113.51")
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls)
        for _ in range(5):
            resp = client.post(
                f"/chat/{conversation_id}/message", data={"message_text": "привет"}
            )
            assert resp.status_code == 200
        assert len(calls) == 5

        store = get_store()
        session = store.query_one("SELECT * FROM demo_sessions")
        assert session["requests_used"] == 5
        assert session["status"] == "limit_reached"

        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "ещё раз"}
        )
        assert resp.status_code == 200
        assert "Вы использовали бесплатный демонстрационный доступ" in resp.text
        assert "Telegram: @example_support" in resp.text
        assert len(calls) == 5, "модель не вызывается при исчерпанном кворуме"


def test_limit_text_is_configurable_via_env(monkeypatch):
    monkeypatch.setenv("DEMO_LIMIT_TEXT", "свой текст исчерпания квоты")
    client = _client("203.0.113.61")
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls)
        for _ in range(5):
            client.post(f"/chat/{conversation_id}/message", data={"message_text": "привет"})
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "ещё раз"}
        )
        assert "свой текст исчерпания квоты" in resp.text


def test_concurrent_ai_requests_exactly_limit_succeed(tmp_path):
    store = Store(tmp_path / "concurrent.db")
    store.init()
    visitor = visitor_id_for_ip("9.9.9.9")
    assert store.ensure_document_slot(visitor, "s-conc", document_id="doc1") == "created"

    barrier = threading.Barrier(8)
    results: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        verdict = store.reserve_ai_request(visitor, "s-conc", limit=5)
        with lock:
            results.append(verdict)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert results.count("ok") == 5
    assert results.count("limit") == 3
    session = store.get_demo_session("s-conc")
    assert session["requests_used"] == 5
    assert session["status"] == "limit_reached"
    store.close()


def test_ai_only_chat_reserves_session_without_document(tmp_path):
    """Запрос ИИ до первой загрузки открывает демо-сессию тем же атомарным вызовом."""
    store = Store(tmp_path / "ai_only.db")
    store.init()
    assert store.reserve_ai_request("v-ai", "s-ai", limit=5) == "ok"
    assert store.get_demo_session("s-ai")["requests_used"] == 1
    # Второй visitor не тратит чужую квоту
    assert store.reserve_ai_request("v-other", "s-ai", limit=5) == "limit"
    store.close()


# --- Валидация ≠ кворум; ошибки API ---

def test_validation_failure_consumes_no_quota():
    client = _client("203.0.113.52")
    resp = client.post(
        "/upload",
        files={"data_file": ("fake.png", b"just text with \x00 inside", "image/png")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 400
    store = get_store()
    assert store.query_one("SELECT COUNT(*) AS n FROM demo_sessions")["n"] == 0
    assert store.query_one("SELECT COUNT(*) AS n FROM visitors")["n"] == 0


def test_request_error_keeps_slot_consumed(monkeypatch):
    client = _client("203.0.113.53")
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls, raise_exc=AIServiceRequestError("api down"))
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "считай"}
        )
        assert resp.status_code == 200
        # Реальная попытка к API: слот остаётся списанным.
        assert get_store().query_one(
            "SELECT requests_used FROM demo_sessions"
        )["requests_used"] == 1


def test_configuration_error_returns_slot(monkeypatch):
    client = _client("203.0.113.60")
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(
            monkeypatch, calls, raise_exc=AIServiceConfigurationError("нет ключа")
        )
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "считай"}
        )
        assert resp.status_code == 200
        # Конфигурационный сбой — наш сбой ДО вызова API: слот возвращён.
        store = get_store()
        assert store.query_one("SELECT requests_used FROM demo_sessions")["requests_used"] == 0

        _stub_plan(monkeypatch, calls, message="второй заход")
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "ещё раз"}
        )
        assert resp.status_code == 200
        # Первый заход (конфиг-ошибка, слот возвращён) + успешный второй = 2 вызова стаба.
        assert len(calls) == 2
        assert store.query_one("SELECT requests_used FROM demo_sessions")["requests_used"] == 1


# --- Персистентность и restore ---

def test_limits_survive_restart(tmp_path):
    db_path = tmp_path / "restart.db"
    store = Store(db_path)
    store.init()
    visitor = visitor_id_for_ip("7.7.7.7")
    assert store.ensure_document_slot(visitor, "s1", document_id="f1") == "created"
    for _ in range(5):
        assert store.reserve_ai_request(visitor, "s1", limit=5) == "ok"
    assert store.reserve_ai_request(visitor, "s1", limit=5) == "limit"
    store.close()

    reopened = Store(db_path)
    reopened.init()
    assert reopened.get_demo_session("s1")["requests_used"] == 5
    assert reopened.ensure_document_slot(visitor, "s2", document_id="f2") == "refused"
    assert reopened.reserve_ai_request(visitor, "s2", limit=5) == "limit"
    reopened.close()


def test_restore_admin_reopens_end_to_end(monkeypatch):
    """Ревью (GLM #3): restore для ТОЙ ЖЕ cookie — и ИИ-запрос, и загрузка снова работают."""
    ip = "203.0.113.59"
    client = _client(ip)
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls)
        for _ in range(5):
            client.post(f"/chat/{conversation_id}/message", data={"message_text": "привет"})
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "ещё раз"}
        )
        assert "Вы использовали бесплатный демонстрационный доступ" in resp.text

        visitor_id = visitor_id_for_ip(ip)
        get_store().restore_admin(visitor_id)

        # Та же cookie, тот же session_id: переоткрытие restores-сессии.
        before = len(calls)
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "новый ход"}
        )
        assert resp.status_code == 200
        assert len(calls) == before + 1, "после restore reserve успешен на той же cookie"
        # Текст лимита остался в истории ровно один раз (6-й ход ДО restore),
        # новый ход отработал стабом, а не лимит-текстом.
        assert resp.text.count("Вы использовали бесплатный демонстрационный доступ") == 1

        # Загрузка тоже переоткрыта (кворум документа сброшен).
        assert _upload(client, name="second.csv", payload=b"x,y\n9,9\n").status_code == 200

    audit = get_store().query_one("SELECT COUNT(*) AS n FROM admin_audit")
    assert audit["n"] == 1


# --- Изоляция сессий при одном IP ---

def test_same_ip_other_session_cannot_access_chat_or_file():
    ip = "203.0.113.55"
    owner, stranger = _client(ip), _client(ip)
    _settle(owner)
    _settle(stranger)
    owner_resp = _upload(owner)
    assert owner_resp.status_code == 200
    file_id = _file_id(owner_resp)
    owner_session = verify_session_cookie(owner.cookies.get(SESSION_COOKIE_NAME), session_secret())
    conversation_id = chat_service.create_conversation(owner_session)["conversation_id"]
    try:
        assert stranger.get(f"/chat/{conversation_id}").status_code == 403
        assert stranger.post(
            f"/chat/{conversation_id}/message", data={"message_text": "привет"}
        ).status_code == 403
        assert stranger.get(f"/preview/{file_id}").status_code == 404
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)


# --- XFF от доверенного прокси ---

def test_two_trusted_proxies_xff_are_different_visitors():
    request_a = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "1.2.3.4"},
    )
    request_b = SimpleNamespace(
        client=SimpleNamespace(host="127.0.0.1"),
        headers={"x-forwarded-for": "1.2.3.5"},
    )
    visitor_a = get_visitor(request_a)
    visitor_b = get_visitor(request_b)
    assert visitor_a and visitor_b and visitor_a != visitor_b

    c1 = TestClient(app, client=("127.0.0.1", 443))
    c1.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    c2 = TestClient(app, client=("127.0.0.1", 443))
    c2.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    # (обе куки выше — 27.11, серверное подтверждение правил для upload)
    assert _upload(c1, extra_headers={"x-forwarded-for": "9.9.9.1"}).status_code == 200
    assert _upload(c2, extra_headers={"x-forwarded-for": "9.9.9.2"}).status_code == 200


# --- Истечение сессии ---

def test_expired_session_blocks_chat_upload_and_local_ops(monkeypatch):
    store = get_store()
    monkeypatch.setattr(store, "now_fn", lambda: BASE)
    client = _client("203.0.113.56")
    resp = _upload(client)
    assert resp.status_code == 200
    file_id = _file_id(resp)
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls)
        # Исчерпываем реальные 5 запросов (ревью #19 — не «1 из 5»).
        for _ in range(5):
            resp = client.post(
                f"/chat/{conversation_id}/message", data={"message_text": "привет"}
            )
            assert resp.status_code == 200
        assert len(calls) == 5
        session = store.query_one("SELECT * FROM demo_sessions")
        assert session["requests_used"] == 5
        assert session["status"] == "limit_reached"
        # Исчерпанный кворум не блокирует локальные операции ДО истечения
        # и показывается бейджем «0 из 5» (ревью #13).
        assert client.get(f"/preview/{file_id}").status_code == 200
        assert client.post(f"/actions/analyze/{file_id}").status_code == 200
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "ещё раз"}
        )
        assert "Осталось запросов: 0 из 5" in resp.text

        # +25 часов: сессия истекла.
        monkeypatch.setattr(store, "now_fn", lambda: BASE + timedelta(hours=25))

        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "ещё раз"}
        )
        assert resp.status_code == 200
        assert "Сессия истекла" in resp.text

        resp = _upload(client, name="new.csv", payload=b"p,q\n1,2\n")
        assert resp.status_code == 400
        assert "Сессия истекла" in resp.text

        # Локальные операции после истечения недоступны (403), лимиты не возобновляются.
        assert client.get(f"/preview/{file_id}").status_code == 403
        assert client.get(f"/results/{file_id}").status_code == 403
        assert client.post(f"/actions/analyze/{file_id}").status_code == 403
        assert client.get(f"/chat/{conversation_id}").status_code == 403
        # limit_reached не затёрт истечением: факт исчерпания сохранён.
        assert store.get_demo_session(
            verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
        )["status"] == "limit_reached"


def test_month_later_cleanup_and_no_return_of_access(tmp_path):
    store = Store(tmp_path / "cleanup.db", now_fn=lambda: BASE)
    store.init()
    upload_dir = tmp_path / "uploads"
    output_dir = tmp_path / "outputs"
    chat_dir = tmp_path / "chats"
    for directory in (upload_dir, output_dir, chat_dir):
        directory.mkdir()

    old_file, fresh_file = "a" * 32, "b" * 32
    old_iso = (BASE - timedelta(days=2)).isoformat()
    _write_upload(upload_dir, output_dir, old_file, old_iso, backdate_mtime=True)
    _write_upload(upload_dir, output_dir, fresh_file, BASE.isoformat())  # свежий — остаётся
    old_chat = chat_dir / f"{uuid4().hex}.json"
    old_chat.write_text(json.dumps({"updated_at": old_iso}), encoding="utf-8")
    old_mtime = datetime.fromisoformat(old_iso).timestamp()
    os.utime(old_chat, (old_mtime, old_mtime))
    fresh_chat = chat_dir / f"{uuid4().hex}.json"
    fresh_chat.write_text(
        json.dumps({"updated_at": (BASE - timedelta(minutes=5)).isoformat()}), encoding="utf-8"
    )

    # Демо-сессии: истёкшая живая и исчерпанная (limit_reached) истёкшая.
    store.ensure_document_slot("v-old", "s-old", document_id="f-old")
    store.conn.execute(
        "UPDATE demo_sessions SET expires_at = ? WHERE session_id = 's-old'",
        ((BASE - timedelta(hours=2)).isoformat(),),
    )
    store.conn.execute(
        "INSERT INTO demo_sessions(session_id, visitor_id, status, requests_used, "
        "created_at, expires_at) VALUES('s-limited', 'v-old', 'limit_reached', 5, ?, ?)",
        ((BASE - timedelta(days=3)).isoformat(), (BASE - timedelta(days=2)).isoformat()),
    )

    stats = run_cleanup(store, upload_dir, output_dir, chat_dir, ttl_hours=24)
    # Идемпотентность: второй прогон ничего не удаляет.
    stats_again = run_cleanup(store, upload_dir, output_dir, chat_dir, ttl_hours=24)
    assert (stats_again.uploads, stats_again.outputs, stats_again.chats) == (0, 0, 0)

    assert not (upload_dir / f"{old_file}.json").exists()
    assert not (upload_dir / f"{old_file}_data.csv").exists()
    assert not (output_dir / f"{old_file}__chart.png").exists()
    assert not old_chat.exists()
    assert (upload_dir / f"{fresh_file}.json").exists()
    assert fresh_chat.exists()
    assert stats.sessions_finished == 1
    assert store.get_demo_session("s-old")["status"] == "finished"
    # limit_reached не трогается — факт исчерпания сохранён.
    assert store.get_demo_session("s-limited")["status"] == "limit_reached"
    # Реестр: бесплатный доступ не восстановлен.
    assert store.get_visitor("v-old")["demo_used"] == 1

    # Через месяц: повторное посещение → отказ (кворум не возобновляется).
    # Ревью (DS #1): истёкшая последняя сессия visitor'а даёт «expired»,
    # а не «refused» понятным текстом о времени.
    monkeypatch_now = BASE + timedelta(days=30)
    store.now_fn = lambda: monkeypatch_now
    assert store.ensure_document_slot("v-old", "s-new", document_id="f2") == "expired"
    assert store.reserve_ai_request("v-old", "s-new", limit=5) == "expired"
    store.close()


def _write_upload(upload_dir: Path, output_dir: Path, file_id: str, created_at: str,
                  backdate_mtime: bool = False) -> None:
    meta = upload_dir / f"{file_id}.json"
    meta.write_text(
        json.dumps(
            {
                "file_id": file_id,
                "saved_name": f"{file_id}_data.csv",
                "created_at": created_at,
            }
        ),
        encoding="utf-8",
    )
    payload = upload_dir / f"{file_id}_data.csv"
    payload.write_bytes(b"x,y\n1,2\n")
    artifact = output_dir / f"{file_id}__chart.png"
    artifact.write_bytes(b"\x89PNG")
    if backdate_mtime:
        # Файлы реально записаны «сейчас», но изображают старые: правим mtime,
        # иначе защита «свежий mtime — skip» честно удержит их от удаления.
        stamp = datetime.fromisoformat(created_at).timestamp()
        for path in (meta, payload, artifact):
            os.utime(path, (stamp, stamp))


# --- Fail-closed секретов ---

def test_missing_secrets_reject_paid_and_upload_ops(monkeypatch):
    """Ревью DS #2: без секретов при открытом проде отказан и ИИ, и загрузка —
    кворум не резервируется на секрет, сбрасывающемся перезапуском."""
    monkeypatch.delenv("DEMO_VISITOR_SECRET", raising=False)
    monkeypatch.delenv("DEMO_SESSION_SECRET", raising=False)
    client = _client("203.0.113.57")
    assert client.get("/examples").status_code == 200  # лендинг свёрнут (27.11) — прогрев на примерах
    assert client.get("/robots.txt").status_code == 200

    # Загрузка отказана: идентификация visitor'а на fallback-секрете запрещена.
    resp = _upload(client)
    assert resp.status_code == 400
    assert "Сервис временно не принимает файлы" in resp.text

    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls)
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "считай"}
        )
        assert resp.status_code == 200
        assert SERVICE_CLOSED_TEXT in resp.text
        assert calls == [], "без секретов модель не вызывается"
        assert get_store().query_one("SELECT COUNT(*) AS n FROM demo_sessions")["n"] == 0


# --- Бейдж ---

def test_badge_shows_remaining_requests(monkeypatch):
    client = _client("203.0.113.58")
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls)
        resp = client.post(
            f"/chat/{conversation_id}/message", data={"message_text": "привет"}
        )
        assert resp.status_code == 200
        assert "Осталось запросов: 4 из 5" in resp.text


def test_demo_quota_context_states(tmp_path):
    store = Store(tmp_path / "quota.db")
    store.init()
    unlimited = demo_quota_context(store, "s-x", None, demo_message_limit=0)
    assert unlimited == {"demo_requests_left": None, "demo_requests_limit": None}

    assert demo_quota_context(store, "s-none", "v-none", demo_message_limit=5) == {
        "demo_requests_left": 5,
        "demo_requests_limit": 5,
    }
    store.reserve_ai_request("v1", "s1", limit=5)
    used = demo_quota_context(store, "s1", "v1", demo_message_limit=5)
    assert used["demo_requests_left"] == 4
    # visitor занял слот другой сессией → для новой cookie-сессии мест нет.
    other = demo_quota_context(store, "s-unknown", "v1", demo_message_limit=5)
    assert other["demo_requests_left"] == 0
    store.close()


# --- Ревью этапа 3 (раунд 2): дополнительные гвардии ---

def test_document_added_to_limit_reached_session_keeps_status(tmp_path):
    """Ревью GLM #4: document_id добавляется в AI-first сессию БЕЗ перезаписи
    terminal статуса limit_reached."""
    store = Store(tmp_path / "status.db")
    store.init()
    visitor = "v-status"
    for _ in range(5):
        assert store.reserve_ai_request(visitor, "s1", limit=5) == "ok"
    assert store.get_demo_session("s1")["status"] == "limit_reached"

    assert store.ensure_document_slot(visitor, "s1", document_id="fX") == "ok"
    row = store.get_demo_session("s1")
    assert row["status"] == "limit_reached", "terminal статус не перезаписывается"
    assert "fX" in load_document_ids(row["document_id"])
    # После этого reserve на той же сессии по-прежнему limit.
    assert store.reserve_ai_request(visitor, "s1", limit=5) == "limit"
    store.close()


def test_max_documents_json_list(tmp_path):
    """max_documents > 1: document_id — JSON-список; сверх лимита — refused."""
    store = Store(tmp_path / "maxdocs.db")
    store.init()
    visitor = "v-maxdocs"
    assert store.ensure_document_slot(visitor, "s1", ttl_hours=24, max_documents=2, document_id="f1") == "created"
    assert store.ensure_document_slot(visitor, "s1", ttl_hours=24, max_documents=2, document_id="f2") == "ok"
    assert store.ensure_document_slot(visitor, "s1", ttl_hours=24, max_documents=2, document_id="f3") == "refused"
    row = store.get_demo_session("s1")
    assert load_document_ids(row["document_id"]) == ["f1", "f2"]
    store.close()


def test_daily_budget_is_global_stop_crane(tmp_path):
    """Ревью GLM #6: DEMO_MODEL_DAILY_BUDGET — глобальный стоп-кран на сутки."""
    store = Store(tmp_path / "budget.db")
    store.init()
    assert store.reserve_ai_request("v-a", "s-a", limit=10, daily_budget=2) == "ok"
    assert store.reserve_ai_request("v-b", "s-b", limit=10, daily_budget=2) == "ok"
    # Бюджет общий для всех visitor: третий вызов в этот день отклонён.
    assert store.reserve_ai_request("v-b", "s-b", limit=10, daily_budget=2) == "budget"
    day = store.now().date().isoformat()
    assert store.query_one("SELECT used_calls FROM budget_counters WHERE day = ?", (day,))["used_calls"] == 2
    # Бюджет возвращается вместе со слотом (конфиг-сбой → release).
    store.release_ai_request("v-b", "s-b")
    assert store.query_one("SELECT used_calls FROM budget_counters WHERE day = ?", (day,))["used_calls"] == 1
    store.close()


def test_budget_applies_with_unlimited_session_quota(tmp_path):
    """Ревью (раунд 3, п. 1): при DEMO_MESSAGE_LIMIT=0 глобальный бюджет остаётся
    включён — именно в безлимитном режиме он нужнее всего."""
    store = Store(tmp_path / "budget0.db")
    store.init()
    assert store.reserve_ai_request("v-0", "s-0", limit=0, daily_budget=2) == "ok"
    assert store.reserve_ai_request("v-0", "s-0", limit=0, daily_budget=2) == "ok"
    assert store.reserve_ai_request("v-0", "s-0", limit=0, daily_budget=2) == "budget"
    day = store.now().date().isoformat()
    assert store.query_one("SELECT used_calls FROM budget_counters WHERE day = ?", (day,))["used_calls"] == 2
    store.close()


def test_slot_not_refunded_after_model_answered(monkeypatch, tmp_path):
    """Ревью (раунд 3, п. 2): сбой ПОСЛЕ plan_response не возмещает расход."""
    client = _client("203.0.113.62")
    assert _upload(client).status_code == 200
    with _conversation(client) as conversation_id:
        calls: list = []
        _stub_plan(monkeypatch, calls, message="успех")

        def boom(**kwargs):
            raise ValueError("наш сбой после ответа модели")

        monkeypatch.setattr(chat_service, "_apply_actions", boom)
        session_id = verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())
        with pytest.raises(ValueError):
            asyncio.run(
                chat_service.process_turn(
                    conversation_id,
                    "считай",
                    None,
                    session_id=session_id,
                    visitor_id=visitor_id_for_ip("203.0.113.62"),
                )
            )
        # Расход оставлен: слот НЕ возвращён после фактического вызова модели.
        assert get_store().query_one("SELECT requests_used FROM demo_sessions")["requests_used"] == 1
        assert len(calls) == 1


def test_parallel_uploads_one_created(tmp_path):
    """Кворум документа: конкурентные загрузки — ровно одна успешная."""
    store = Store(tmp_path / "parallel.db")
    store.init()
    visitor = "v-parallel"
    barrier = threading.Barrier(2)
    results = {}
    lock = threading.Lock()

    def worker(index: int) -> None:
        barrier.wait()
        verdict = store.ensure_document_slot(
            visitor, f"s-{index}", ttl_hours=1, max_documents=1, document_id=f"f-{index}"
        )
        with lock:
            results[index] = verdict

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    verdicts = sorted(results.values())
    assert verdicts.count("created") == 1
    assert verdicts.count("refused") == 1
    store.close()


def test_cleanup_removes_orphan_payload_and_artifact(tmp_path):
    """Ревью #10: осиротевшие payload/артефакты (мета удалена) убираются по mtime."""
    store = Store(tmp_path / "orphan.db", now_fn=lambda: BASE)
    store.init()
    upload_dir = tmp_path / "uploads"
    output_dir = tmp_path / "outputs"
    chat_dir = tmp_path / "chats"
    for directory in (upload_dir, output_dir, chat_dir):
        directory.mkdir()
    orphan_id, fresh_id = "c" * 32, "d" * 32
    old_iso = (BASE - timedelta(days=2)).isoformat()
    old_stamp = datetime.fromisoformat(old_iso).timestamp()
    orphan_payload = upload_dir / f"{orphan_id}_data.csv"
    orphan_payload.write_bytes(b"orphan")
    os.utime(orphan_payload, (old_stamp, old_stamp))
    # Ревью (раунд 3, п. 6): осиротевший payload пользователя "*.json".
    orphan_json = upload_dir / f"{orphan_id}_user.json"
    orphan_json.write_bytes(b'{"orphan": true}')
    os.utime(orphan_json, (old_stamp, old_stamp))
    orphan_artifact = output_dir / f"{orphan_id}__chart.png"
    orphan_artifact.write_bytes(b"\x89PNG")
    os.utime(orphan_artifact, (old_stamp, old_stamp))
    fresh_payload = upload_dir / f"{fresh_id}_data.csv"
    fresh_payload.write_bytes(b"fresh")
    # Метаданных нет ни у одного: у свежего свежий mtime — он остаётся.

    stats = run_cleanup(store, upload_dir, output_dir, chat_dir, ttl_hours=24)
    stats_again = run_cleanup(store, upload_dir, output_dir, chat_dir, ttl_hours=24)
    assert stats_again.uploads == 0 and stats_again.outputs == 0
    assert not orphan_payload.exists()
    assert not orphan_json.exists(), "осиротевший *.json payload убирается как остальное"
    assert not orphan_artifact.exists()
    assert fresh_payload.exists()
    assert stats.uploads >= 2 and stats.outputs >= 1
    store.close()


def test_cleanup_rejects_saved_name_traversal(tmp_path):
    """Ревью #8: saved_name с path traversal не используется для удаления."""
    store = Store(tmp_path / "traversal.db", now_fn=lambda: BASE)
    store.init()
    upload_dir = tmp_path / "uploads"
    upload_dir.mkdir()
    outside = tmp_path / "outside.csv"
    outside.write_bytes(b"precious")
    file_id = "e" * 32
    old_iso = (BASE - timedelta(days=2)).isoformat()
    meta = upload_dir / f"{file_id}.json"
    meta.write_text(
        json.dumps({"file_id": file_id, "saved_name": "../outside.csv", "created_at": old_iso}),
        encoding="utf-8",
    )
    stamp = datetime.fromisoformat(old_iso).timestamp()
    os.utime(meta, (stamp, stamp))
    os.utime(outside, (stamp, stamp))

    run_cleanup(store, upload_dir, upload_dir, tmp_path / "chats", ttl_hours=24)
    assert outside.exists(), "файл вне upload_dir не должен удаляться по saved_name"
    assert not meta.exists(), "мета удаляется по своим правилам"
    store.close()


def test_restore_reopens_same_cookie_store_level(tmp_path):
    """Ревью #3 (store-уровень): restored-сессия переоткрывается резервом:
    expired-проверка ПОСЛЕ reopen, requests_used=0, новый TTL."""
    store = Store(tmp_path / "restore.db", now_fn=lambda: BASE)
    store.init()
    visitor = "v-same-cookie"
    assert store.ensure_document_slot(visitor, "s1", document_id="f1") == "created"
    for _ in range(5):
        assert store.reserve_ai_request(visitor, "s1", limit=5) == "ok"
    assert store.reserve_ai_request(visitor, "s1", limit=5) == "limit"

    # restore_admin той же cookie: статус restored + demo_used=0; грант админа
    # получает свежий TTL (п. 4 раунда 3) — бессрочности восстановленного
    # доступа нет.
    store.restore_admin(visitor)
    row = store.get_demo_session("s1")
    assert row["status"] == "restored"
    assert row["requests_used"] == 0
    assert row["expires_at"] == _iso_exact(BASE + timedelta(hours=24))

    # Грант успевает истечь (двигаем время) — restored всё равно переоткрывается.
    store.now_fn = lambda: BASE + timedelta(hours=48)

    assert store.reserve_ai_request(visitor, "s1", limit=5) == "ok"
    row = store.get_demo_session("s1")
    assert row["requests_used"] == 1
    assert row["status"] == "started"
    assert row_is_expired(row, store.now()) is False, "TTL переоткрытия обновлён"
    # Документ-кворум после restore тоже сброшен: следующая загрузка разрешена.
    assert store.ensure_document_slot(visitor, "s1", document_id="f2") == "ok"
    store.close()


def _iso_exact(dt: datetime) -> str:
    return dt.replace(microsecond=0).isoformat()


def test_quota_context_restored_shows_full_quota(tmp_path):
    """Ревью (п. 7): restored-сессия до переоткрытия — полный кворум в бейдже,
    после истечения гранта — честный 0."""
    store = Store(tmp_path / "badge_restore.db", now_fn=lambda: BASE)
    store.init()
    store.restore_admin("v-badge")
    assert store.get_demo_session("badge-session") is None
    store.conn.execute(
        "INSERT INTO demo_sessions(session_id, visitor_id, status, requests_used, "
        "created_at, expires_at) VALUES('badge-session', 'v-badge', 'restored', 0, ?, ?)",
        (_iso_exact(BASE), _iso_exact(BASE + timedelta(hours=24))),
    )
    context = demo_quota_context(store, "badge-session", "v-badge", demo_message_limit=5)
    assert context["demo_requests_left"] == 5, "restored переоткроется — показываем полный кворум"

    store.now_fn = lambda: BASE + timedelta(hours=48)
    context_expired = demo_quota_context(store, "badge-session", "v-badge", demo_message_limit=5)
    assert context_expired["demo_requests_left"] == 0, "грант истёк — честный ноль"
    store.close()
