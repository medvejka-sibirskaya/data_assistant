# Тесты этапов 9–10: админ-панель (вход/перебор/сводка/заявки/экспорт/
# восстановление квот) + фикс краша 500 на вырожденном CSV (одна числовая
# колонка: «Grouper not 1-dimensional» на дефолтных графиках bar/pie/line).
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.main import app
from app.services.analytics_service import aggregate_stats

_PROJECT_ROOT = Path(__file__).resolve().parents[1]

ADMIN_PASSWORD_VALUE = "stage9-password-0123456789"


@pytest.fixture(autouse=True)
def _admin_env(monkeypatch):
    """Каждому тесту — заданный пароль/секрет и быстрая пауза логина."""
    monkeypatch.setenv("MAINTENANCE_GATE", "0")
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage9-visitor-secret-0123456789abc")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage9-session-secret-0123456789ab")
    monkeypatch.setenv("ADMIN_PASSWORD", ADMIN_PASSWORD_VALUE)
    monkeypatch.setenv("ADMIN_SESSION_SECRET", "stage9-admin-secret-0123456789abcdef")
    from app.routes import admin as admin_module

    monkeypatch.setattr(admin_module, "ADMIN_SOFT_PAUSE_SECONDS", 0.0)


@pytest.fixture(autouse=True)
def fresh_store():
    """Чистая БД на каждый тест."""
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


def _client(ip: str = "203.0.113.90") -> TestClient:
    client = TestClient(app, client=(ip, 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie (upload-хелпер).
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _login(client: TestClient, password: str = ADMIN_PASSWORD_VALUE, follow: bool = False):
    return client.post(
        "/admin/auth",
        data={"password": password},
        headers={"origin": "http://testserver"},
        follow_redirects=follow,
    )


def _upload(client: TestClient, payload: bytes = b"a,b\n1,2\n3,4\n"):
    resp = client.post(
        "/upload",
        files={"data_file": ("data.csv", payload, "text/csv")},
        headers={"HX-Request": "true"},
    )
    assert resp.status_code == 200, resp.text[:400]
    return resp.headers["HX-Push-Url"].rsplit("/", 1)[-1]


# --- Этап 9: вход и защита перебора ---


def test_admin_requires_login():
    assert _client().get("/admin").status_code == 403


def test_login_form_renders_and_noindex():
    resp = _client().get("/admin/auth")
    assert resp.status_code == 200
    assert 'name="robots" content="noindex, nofollow"' in resp.text
    assert 'name="password"' in resp.text


def test_login_wrong_password_then_correct():
    client = _client()
    wrong = client.post(
        "/admin/auth", data={"password": "не-то"}, follow_redirects=False
    )
    assert wrong.status_code == 401
    ok = _login(client, follow=True)
    assert ok.status_code == 200
    assert "Сводка" in ok.text


def test_login_without_password_config_fail_closed(monkeypatch):
    monkeypatch.setenv("ADMIN_PASSWORD", "")
    client = _client()
    resp = client.post("/admin/auth", data={"password": "whatever"})
    assert resp.status_code == 401
    assert "отключена" in resp.text


def test_brute_force_block_after_5_failures():
    from app.core.store import get_store

    store = get_store()
    client = _client()
    for _ in range(5):
        bad = client.post("/admin/auth", data={"password": "неверно"})
        assert bad.status_code == 401
    blocked = _login(client)  # даже верный пароль на 6-й попытке
    assert blocked.status_code == 429
    assert client.get("/admin").status_code == 403
    # IP в kv не хранится (политика «IP не хранится»): ключ — sha256(ip).
    assert store.query_one(
        "SELECT 1 FROM kv_settings WHERE key = 'admin_auth_fail:203.0.113.90'"
    ) is None
    hashed_exists = store.query_one(
        "SELECT value FROM kv_settings WHERE key LIKE 'admin_auth_fail:%'"
    )
    assert hashed_exists is not None


def test_stale_failures_pruned_and_kv_bounded():
    """Метки старше 2 часов вычищаются — kv не растёт бесконечно от спуфинга."""
    from datetime import timedelta

    from app.core.store import get_store

    store = get_store()
    old = (store.now() - timedelta(hours=3)).isoformat(timespec="seconds")
    import hashlib
    import json as json_lib

    old_key = "admin_auth_fail:" + hashlib.sha256(b"old-ip-never-stored-raw").hexdigest()
    store.query_one("SELECT 1")  # warm init
    store.conn.execute(  # чтение-подключение допускает запись через методы ниже
        "INSERT INTO kv_settings(key, value) VALUES(?, ?)",
        (old_key, json_lib.dumps([old])),
    )
    client = _client("203.0.113.93")
    client.post("/admin/auth", data={"password": "неверно"})
    assert store.query_one("SELECT 1 FROM kv_settings WHERE key = ?", (old_key,)) is None


def test_concurrent_brute_force_bounded():
    """Потоки × попытки: записей перебора не больше лимита + волна гонки."""
    from concurrent.futures import ThreadPoolExecutor

    from app.core.store import get_store

    store = get_store()

    def _attempt(_index):
        thread_client = _client("203.0.113.94")
        return thread_client.post("/admin/auth", data={"password": "неверно"}).status_code

    with ThreadPoolExecutor(max_workers=8) as pool:
        codes = list(pool.map(_attempt, range(12)))
    assert all(code in (401, 429) for code in codes)
    row = store.query_one("SELECT value FROM kv_settings WHERE key LIKE 'admin_auth_fail:%'")
    stored = len(__import__("json").loads(row["value"]))
    assert stored <= 6, stored  # лимит 5 (+ допустимая волна гонки)


def test_brute_force_limit_only_per_ip():
    """Лимит на IP: другой адрес не заблокирован чужим перебором."""
    from app.core.store import get_store

    store = get_store()
    first = _client("203.0.113.91")
    for _ in range(5):
        first.post("/admin/auth", data={"password": "неверно"})
    other = _client("203.0.113.92")
    ok = _login(other, follow=True)
    assert ok.status_code == 200
    # попытки первого сидят в kv под своим ключом
    counted = store.query_all("SELECT key FROM kv_settings WHERE key LIKE 'admin_auth_fail%'")
    assert len(counted) == 1


def test_dashboard_render_with_period_switch():
    client = _client()
    _login(client, follow=True)
    resp = client.get("/admin?period=today")
    assert resp.status_code == 200
    assert "ИИ-запросы" in resp.text and "Заявки" in resp.text
    unknown = client.get("/admin?period=мусор")
    assert unknown.status_code == 200  # фоллбек в дефолтный период


def test_stale_admin_cookie_not_accepted(monkeypatch):
    from app.routes.admin import (
        ADMIN_COOKIE_NAME,
        issue_admin_cookie,
        verify_admin_cookie,
    )

    signed = issue_admin_cookie(now=1_000_000.0)  # давно истёкшая метка
    assert verify_admin_cookie(signed, now=2_000_000.0) is False
    client = TestClient(app, client=("203.0.113.90", 443), cookies={ADMIN_COOKIE_NAME: signed})
    assert client.get("/admin").status_code == 403


def test_forged_admin_cookie_signature_rejected():
    """Валидный формат + чужая сигнатура → 403 (подделка cookie не помогает)."""
    from app.routes.admin import ADMIN_COOKIE_NAME

    forged = "9999999999." + "a" * 32  # формат тот же, подпись чужая
    client = TestClient(app, client=("203.0.113.90", 443), cookies={ADMIN_COOKIE_NAME: forged})
    assert client.get("/admin").status_code == 403
    # смена метки не меняет подпись — тоже 403
    forged_ts = "9999999998." + "a" * 32
    client2 = TestClient(app, client=("203.0.113.90", 443), cookies={ADMIN_COOKIE_NAME: forged_ts})
    assert client2.get("/admin").status_code == 403


def test_admin_cookie_attributes():
    client = _client()
    resp = _login(client)  # follow=False — cookie уезжает с самим 303
    assert resp.status_code == 303
    set_cookie = resp.headers.get("set-cookie", "")
    assert "HttpOnly" in set_cookie
    assert "samesite=strict" in set_cookie.lower()
    assert "secure" not in set_cookie.lower()  # COOKIE_SECURE не задан


def test_admin_cookie_secure_flag_when_env(monkeypatch):
    monkeypatch.setenv("COOKIE_SECURE", "1")
    resp = _login(_client())  # env читается на вызове — рестарт не нужен
    assert resp.status_code == 303
    set_cookie = resp.headers.get("set-cookie", "")
    assert "Secure" in set_cookie
    assert "HttpOnly" in set_cookie


def test_dashboard_and_csv_no_store_headers():
    from app.core.store import get_store

    store = get_store()
    _seed_lead(store)
    client = _client()
    _login(client, follow=True)
    assert client.get("/admin").headers["cache-control"] == "no-store"
    assert client.get("/admin/export/leads").headers["cache-control"] == "no-store"


def test_logout_clears_admin_access():
    client = _client()
    _login(client, follow=True)
    assert client.get("/admin").status_code == 200
    logout = client.post(
        "/admin/logout", headers={"origin": "http://testserver"}, follow_redirects=True
    )
    assert logout.status_code == 200
    assert client.get("/admin").status_code == 403


def test_csrf_rejects_foreign_origin():
    client = _client()
    _login(client, follow=True)
    resp = client.post(
        "/admin/leads/status",
        data={"lead_id": "1", "status": "done", "admin_note": ""},
        headers={"origin": "https://evil.example"},
    )
    assert resp.status_code == 403


# --- Этап 9: заявки, экспорт, квоты, аудит ---


def _seed_lead(store):
    verdict = store.insert_lead(
        lead_type="extended",
        contact="@bear",
        comment="нужен доступ",
        visitor_id="seed-visitor",
    )
    assert verdict == "inserted"
    return store.query_one("SELECT id FROM leads ORDER BY id DESC LIMIT 1")["id"]


def test_lead_status_change_writes_audit():
    from app.core.store import get_store

    store = get_store()
    lead_id = _seed_lead(store)
    client = _client()
    _login(client, follow=True)
    resp = client.post(
        "/admin/leads/status",
        data={"lead_id": str(lead_id), "status": "in_progress", "admin_note": "созвон в 15:00"},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    row = store.query_one("SELECT status, admin_note FROM leads WHERE id = ?", (lead_id,))
    assert row["status"] == "in_progress" and "созвон" in row["admin_note"]
    audit = store.query_all("SELECT action, details FROM admin_audit ORDER BY id DESC LIMIT 1")
    assert audit[0]["action"] == "lead_status" and str(lead_id) in audit[0]["details"]


def test_lead_status_rejects_unknown_enum():
    from app.core.store import get_store

    store = get_store()
    lead_id = _seed_lead(store)
    client = _client()
    _login(client, follow=True)
    resp = client.post(
        "/admin/leads/status",
        data={"lead_id": str(lead_id), "status": "мусор", "admin_note": ""},
    )
    assert resp.status_code == 400
    assert store.query_one("SELECT status FROM leads WHERE id = ?", (lead_id,))["status"] == "new"


def test_csv_export_requires_login_and_serves_attachment():
    from app.core.store import get_store

    store = get_store()
    _seed_lead(store)
    store.insert_event(
        ts_utc="2026-11-26T10:00:00+00:00",
        ts_local="2026-11-26T13:00:00+03:00",
        category="visit",
        name="landing",
        visitor_id=None,
        session_id=None,
        meta_json=None,
    )
    client = _client()
    assert client.get("/admin/export/leads").status_code == 403
    assert client.get("/admin/export/events").status_code == 403
    _login(client, follow=True)
    leads_csv = client.get("/admin/export/leads")
    assert leads_csv.status_code == 200
    assert leads_csv.headers["content-type"].startswith("text/csv")
    assert "attachment" in leads_csv.headers["content-disposition"]
    assert "@bear" in leads_csv.text
    events_csv = client.get("/admin/export/events")
    assert events_csv.status_code == 200
    assert "visit,landing" in events_csv.text


def test_csv_export_neutralizes_formula_injection():
    """CSV-инъекция: "=HYPERLINK(...)" в контакте попадает в CSV обезвреженным
    (префикс «'» — Excel не вычисляет; раунд финальный 26.11, средняя)."""
    from app.core.store import get_store

    store = get_store()
    malicious_contact = "=HYPERLINK(\"https://evil.example\",\"win\")"
    malicious_note = "+2 9999999 звонить ночью"
    verdict = store.insert_lead(
        lead_type="extended",
        contact=malicious_contact,
        comment="-открыть на себя",
        visitor_id="visitor-injection-01",
    )
    assert verdict == "inserted"
    lead_id = store.query_one(
        "SELECT id FROM leads WHERE contact = ?", (malicious_contact,)
    )["id"]
    store.update_lead_admin(lead_id, status="new", admin_note=malicious_note)
    client = _client()
    _login(client, follow=True)
    export = client.get("/admin/export/leads")
    assert export.status_code == 200
    body = export.text
    assert "'=HYPERLINK(" in body  # обезврежено
    assert "'+2 9999999" in body  # admin_note с «+» тоже
    assert "'-открыть на себя" in body  # комментарий с «-» тоже
    assert "\n=HYPERLINK" not in body  # инъекция не прошла в «голом» виде


def test_restore_visitor_quota_end_to_end():
    """Сквозной: демо-слот потрачен → админ восстанавливает → кворум снова 0."""
    from app.core.store import get_store

    store = get_store()
    visitor_id = "visitor-hash-restore-me-01"
    assert store.reserve_demo_slot(visitor_id, "session-1") is True
    assert store.get_visitor(visitor_id)["demo_used"] == 1
    client = _client()
    _login(client, follow=True)
    resp = client.post(
        "/admin/visitors/restore",
        data={"hashed_id": visitor_id},
        follow_redirects=True,
    )
    assert resp.status_code == 200
    visitor = store.get_visitor(visitor_id)
    assert visitor["demo_used"] == 0 and visitor["state"] == "restored"
    audit = store.query_all("SELECT action FROM admin_audit")
    assert any(row["action"] == "restore_demo_slot" for row in audit)


def test_restore_unknown_visitor_404():
    client = _client()
    _login(client, follow=True)
    resp = client.post("/admin/visitors/restore", data={"hashed_id": "no-such-hash"})
    assert resp.status_code == 404


def test_restore_requires_admin():
    client = _client()
    resp = client.post("/admin/visitors/restore", data={"hashed_id": "x"})
    assert resp.status_code == 403


def test_stats_aggregate_funnel_from_real_events():
    """Сводка строится из реальных таблиц (aggregate_stats, период 7d)."""
    from app.core.store import get_store

    store = get_store()
    visitor_id = "visitor-aggregate-01"
    store.reserve_demo_slot(visitor_id, "session-aggregate-1")
    stats = aggregate_stats(store, period="7d")
    assert stats["demo_sessions_started"] == 1
    assert stats["visits"] == 0  # события visits нет — только старт демо


# --- Этап 10: фикс краша /results на вырожденном CSV ---


def test_degenerate_csv_results_200_not_500():
    """CSV с одной числовой колонкой: /results отдаёт 200 (раньше был 500)."""
    client = _client()
    file_id = _upload(client, payload=b"num\n1\n2\n3\n")
    resp = client.get(f"/results/{file_id}")
    assert resp.status_code == 200
    assert 'name="robots" content="noindex, nofollow"' in resp.text
    assert 'class="panel"' in resp.text or 'id="page-shell"' in resp.text


def test_two_numeric_columns_csv_results_200():
    """Краш-репорт этапа 8: «тривиальный 2-колоночный CSV падает на
    дефолтных графиках» — теперь bar-дефолт мягко пропускается."""
    client = _client()
    file_id = _upload(client, payload=b"a,b\n1,2\n3,4\n")
    resp = client.get(f"/results/{file_id}")
    assert resp.status_code == 200


def test_degenerate_chart_friendly_error_not_internally():
    from app.core.config import get_settings
    from app.services.chart_service import ChartService
    from app.services.file_service import FileReadError, FileService, StoredFile

    settings = get_settings()
    file_service = FileService(settings)
    file_service.ensure_storage()
    file_id = "degenerate-000000000001"
    target = settings.upload_dir / f"{file_id}_one_number.csv"
    target.write_bytes(b"num\n1\n2\n3\n")
    stored = StoredFile(
        file_id=file_id,
        original_name="one_number.csv",
        saved_name=target.name,
        extension=".csv",
        content_type="text/csv",
        size_bytes=target.stat().st_size,
        kind="table",
        created_at="2026-11-26T00:00:00",
        absolute_path=str(target),
        relative_path=f"uploads/{target.name}",
        session_id="session-degenerate-1",
    )
    service = ChartService(file_service, settings)
    for chart_type in ("bar", "line", "pie"):
        with pytest.raises(FileReadError):
            service.generate_chart(stored, chart_type)
