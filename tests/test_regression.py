# Регресс этапа 1: основной поток (загрузка, preview, чат, анализ, отчёт)
# со стабом планировщика AI работает как раньше.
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


@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    """Платные операции разрешены: турникет снят, секреты заданы (этап 3)."""
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage3-regression-visitor-secret")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage3-regression-session-secret")


@pytest.fixture(autouse=True)
def _stub_ai_planner(monkeypatch):
    def fake_plan_response(**_kwargs):
        from types import SimpleNamespace

        return SimpleNamespace(assistant_message="Стаб-ответ планировщика", actions=[])

    monkeypatch.setattr(chat_service.ai_service, "plan_response", fake_plan_response)


def test_upload_preview_chat_analyze_report_flow():
    # Клиент с разбираемым IP: этап 3 выдаёт демо-кворум по visitor_id = HMAC(ip).
    client = TestClient(app, client=("203.0.113.10", 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    resp = client.post(
        "/upload",
        files={"data_file": ("data.csv", b"city,temp\nParis,4\nLondon,7\n", "text/csv")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200
    file_id = resp.headers["HX-Push-Url"].rsplit("/", 1)[-1]

    assert client.get(f"/preview/{file_id}").status_code == 200

    session_id = verify_session_cookie(
        client.cookies.get(SESSION_COOKIE_NAME), session_secret()
    )
    conversation = chat_service.create_conversation(session_id)
    conversation_id = conversation["conversation_id"]
    try:
        chat_resp = client.post(
            f"/chat/{conversation_id}/message",
            data={"message_text": "проанализируй, пожалуйста"},
        )
        assert chat_resp.status_code == 200
        assert "Стаб-ответ планировщика" in chat_resp.text

        assert client.post(f"/actions/analyze/{file_id}").status_code == 200
        assert client.post(f"/actions/report/{file_id}").status_code == 200
    finally:
        (chat_service.chat_dir / f"{conversation_id}.json").unlink(missing_ok=True)
