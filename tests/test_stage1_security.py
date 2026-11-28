# Тесты этапа 1: проверка содержимого файлов, cookie-сессии, владение сессией,
# жёсткое скачивание и трассировка клиентского IP.
# MAINTENANCE_GATE снимается на каждый запрос через monkeypatch.setenv
# (_gate_enabled читает переменную в рантайме).
import io
import uuid
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.core.config import get_settings
from app.core.session_service import (
    SESSION_COOKIE_NAME,
    get_client_ip,
    session_secret,
    verify_session_cookie,
)
from app.main import app
from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.routes.pages import chat_service


@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    """Турникет снят -> fail-closed требует секретов и для идентификации visitor'а (этап 3)."""
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage1-visitor-secret-0123456789abcdef")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage1-session-secret-0123456789abcdef")


_IP_COUNTER = iter(range(2, 250))


def _client() -> TestClient:
    # Фиксированный разбираемый клиентский IP: этап 3 строит visitor_id = HMAC(ip)
    # из request.client (у дефолтного TestClient хост не разбирается как IP).
    # IP уникален на вызов: каждый тест — свой visitor (кворум демо-доступа изолирован).
    client = TestClient(app, client=(f"203.0.113.{next(_IP_COUNTER)}", 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _settle_session(client: TestClient) -> str | None:
    """Один GET ставит пользователю подписанную cookie-сессию."""
    client.get("/robots.txt")
    return client.cookies.get(SESSION_COOKIE_NAME)


def _upload(client: TestClient, name: str, payload: bytes, content_type: str) -> str:
    """Загрузка с HX-флагом; file_id берём из HX-Push-Url."""
    resp = client.post(
        "/upload",
        files={"data_file": (name, payload, content_type)},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200, f"загрузка {name} должна пройти, ответ: {resp.status_code}"
    push_url = resp.headers.get("HX-Push-Url", "")
    return push_url.rsplit("/", 1)[-1]


# --- Проверка содержимого файлов ---

def test_fake_png_from_text_rejected():
    client = _client()
    resp = client.post(
        "/upload",
        files={"data_file": ("fake.png", b"just text with \x00 inside", "image/png")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 400
    assert "не соответствует" in resp.text


def test_csv_with_html_content_rejected():
    client = _client()
    resp = client.post(
        "/upload",
        files={"data_file": ("page.csv", b"<!doctype html><html><body>hi</body></html>", "text/csv")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 400
    assert "HTML" in resp.text


def test_valid_csv_accepted_and_preview_available():
    client = _client()
    file_id = _upload(client, "data.csv", b"a,b\n1,2\n3,4\n", "text/csv")
    assert client.get(f"/preview/{file_id}").status_code == 200


def test_valid_png_accepted():
    buffer = io.BytesIO()
    Image.new("RGB", (4, 4)).save(buffer, format="PNG")
    client = _client()
    file_id = _upload(client, "pic.png", buffer.getvalue(), "image/png")
    assert client.get(f"/preview/{file_id}").status_code == 200


# --- Cookie-сессия ---

def test_session_cookie_set_with_safe_flags():
    resp = _client().get("/robots.txt")
    set_cookie = resp.headers.get("set-cookie", "").lower()
    assert f"{SESSION_COOKIE_NAME}=" in set_cookie
    assert "httponly" in set_cookie
    assert "samesite=lax" in set_cookie


# --- Владение файлами ---

def test_file_ownership():
    owner, stranger = _client(), _client()
    cookie_owner, cookie_stranger = _settle_session(owner), _settle_session(stranger)
    assert cookie_owner and cookie_stranger and cookie_owner != cookie_stranger

    file_id = _upload(owner, "own.csv", b"x,y\n9,8\n", "text/csv")

    assert stranger.get(f"/preview/{file_id}").status_code == 404
    assert owner.get(f"/preview/{file_id}").status_code == 200


# --- Владение чатом ---

def test_chat_ownership():
    owner, stranger = _client(), _client()
    cookie_owner = _settle_session(owner)
    _settle_session(stranger)
    session_id = verify_session_cookie(cookie_owner, session_secret())

    conversation = chat_service.create_conversation(session_id)
    conversation_id = conversation["conversation_id"]
    try:
        assert stranger.post(
            f"/chat/{conversation_id}/message", data={"message_text": "привет"}
        ).status_code == 403
        assert owner.post(
            f"/chat/{conversation_id}/message", data={"message_text": "привет"}
        ).status_code == 200
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)


# --- Скачивание артефактов ---

def test_download_rules():
    owner, stranger = _client(), _client()
    _settle_session(owner)
    _settle_session(stranger)
    file_id = _upload(owner, "own.csv", b"x,y\n9,8\n", "text/csv")

    output_dir = get_settings().output_dir
    artifact_name = f"{file_id}__test.png"
    artifact = output_dir / artifact_name
    foreign_name = f"{uuid.uuid4().hex}__x.png"
    foreign_artifact = output_dir / foreign_name
    artifact.write_bytes(b"artifact")
    foreign_artifact.write_bytes(b"foreign")
    try:
        assert stranger.get(f"/download/{artifact_name}").status_code == 404
        assert owner.get(f"/download/{artifact_name}").status_code == 200
        preview = owner.get(f"/storage/outputs/{artifact_name}")
        assert preview.status_code == 200
        assert preview.headers["content-disposition"].startswith("inline;")
        assert stranger.get(f"/storage/outputs/{artifact_name}").status_code == 404
        # Чужой file_id в имени артефакта (его файл не в сессии) — 404.
        assert owner.get(f"/download/{foreign_name}").status_code == 404
        # Path-traversal и мусорные имена — 404.
        assert owner.get("/download/%2e%2e").status_code == 404
        assert owner.get("/download/%2e%2e%2f1.csv").status_code == 404
        assert owner.get("/download/does_not_exist__x.png").status_code == 404
    finally:
        artifact.unlink(missing_ok=True)
        foreign_artifact.unlink(missing_ok=True)


def test_owner_can_download_original_and_markdown_summary():
    owner, stranger = _client(), _client()
    cookie_owner = _settle_session(owner)
    _settle_session(stranger)
    session_id = verify_session_cookie(cookie_owner, session_secret())
    file_id = _upload(owner, "original.csv", b"x,y\n9,8\n", "text/csv")
    conversation = chat_service.create_conversation(session_id)
    conversation_id = conversation["conversation_id"]
    summary = chat_service.export_service.generate_markdown_summary(conversation_id, [])
    try:
        source_url = f"/storage/uploads/{file_id}_original.csv"
        source = owner.get(source_url)
        assert source.status_code == 200
        assert source.content == b"x,y\n9,8\n"
        assert source.headers["content-disposition"] == 'attachment; filename="original.csv"'
        assert stranger.get(source_url).status_code == 404
        assert owner.get(f"/storage/uploads/{file_id}_other.csv").status_code == 404
        assert owner.get(f"/storage/uploads/{file_id}.json").status_code == 404

        markdown = owner.get(summary["download_url"])
        assert markdown.status_code == 200
        assert markdown.text.startswith("# AI Chat Summary")
        assert markdown.headers["content-disposition"].startswith("attachment;")
        assert stranger.get(summary["download_url"]).status_code == 404
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)
        (get_settings().output_dir / summary["file_name"]).unlink(missing_ok=True)


# --- Трассировка клиентского IP ---

class FakeRequest:
    def __init__(self, host: str, headers: dict | None = None):
        self.client = SimpleNamespace(host=host)
        self.headers = headers or {}


def test_client_ip_behind_trusted_proxy_takes_rightmost_xff():
    request = FakeRequest("127.0.0.1", {"x-forwarded-for": "1.2.3.4, 77.88.55.55"})
    assert get_client_ip(request) == "77.88.55.55"


def test_client_ip_untrusted_client_ignores_xff():
    request = FakeRequest("8.8.8.8", {"x-forwarded-for": "1.2.3.4"})
    assert get_client_ip(request) == "8.8.8.8"
