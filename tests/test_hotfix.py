# Тесты хотфикса безопасности 24.11.2026: публичная страница жива,
# пользовательские данные и платные операции закрыты (410).
# Env-изоляция storage задана в tests/conftest.py.
import sys
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture(scope="module")
def client():
    from app.main import app  # импорт после установки env — изоляция storage
    with TestClient(app) as c:
        yield c


def test_home_without_rules_ack_is_gate_no_chat_created(client):
    # 27.11 (финальное решение владельца): «/» всегда рендерит чат-оболочку с
    # памяткой правил и заблокированным полем ввода,
    # боты/краулеры ничего не создают — чат-файлы не пишутся.
    chats_dir = PROJECT_ROOT / "storage" / "chats"
    before = set(chats_dir.glob("*.json")) if chats_dir.exists() else set()
    resp = client.get("/")
    assert resp.status_code == 200
    assert "можно выбрать GPT (OpenAI) или Яндекс (YandexGPT)" in resp.text
    assert "таблицу, PDF, DOCX или изображение" in resp.text
    assert "Правила использования демонстрационного сервиса" in resp.text
    assert "Ознакомлен" in resp.text  # кнопка нативной формы POST /rules/ack
    assert 'action="/rules/ack"' in resp.text
    assert 'class="composer composer--locked"' in resp.text
    after = set(chats_dir.glob("*.json")) if chats_dir.exists() else set()
    assert before == after, "GET / без ack не должен создавать файлы чатов"


def test_home_contacts(client):
    # Gate-страница — точка входа; контакты идут через /go/{target}.
    html = client.get("/").text
    assert 'href="/go/telegram"' in html
    assert 'href="/go/email"' in html
    assert 'href="/go/site"' in html


@pytest.mark.parametrize(
    "method,path",
    [
        ("GET", "/chat/0b831a22119c4af38c02c35425ec5cdc"),
        ("POST", "/chat/0b831a22119c4af38c02c35425ec5cdc/message"),
        ("GET", "/preview/5900b229d99c41bab6f16723c19bbfe2"),
        ("GET", "/results/5900b229d99c41bab6f16723c19bbfe2"),
        ("GET", "/download/report.docx"),
        ("POST", "/upload"),
        ("GET", "/storage/uploads/5900b229d99c41bab6f16723c19bbfe2_1.csv"),
        ("GET", "/storage/chats/0b831a22119c4af38c02c35425ec5cdc.json"),
        ("GET", "/actions/analyze/5900b229d99c41bab6f16723c19bbfe2"),
    ],
)
def test_user_data_and_paid_routes_closed(client, method, path):
    if method == "POST":
        resp = client.post(path)
    else:
        resp = client.get(path)
    assert resp.status_code == 410, f"{method} {path} должен быть закрыт (410)"
    assert "noindex" in resp.text


def test_robots_disallow_all(client):
    resp = client.get("/robots.txt")
    assert resp.status_code == 200
    assert "Disallow: /" in resp.text


def test_static_assets_available(client):
    assert client.get("/static/css/styles.css").status_code == 200
    assert client.get("/static/js/app.js").status_code == 200
