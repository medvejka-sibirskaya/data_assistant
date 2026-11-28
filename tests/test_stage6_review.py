# Тесты ревью этапа 6 (находки GLM/DS, раунд ревью 25.11.2026):
# регресс-тесты на исправления п.1–16. Хелперы — копия из test_stage6_ui_examples.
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

_SETTINGS = get_settings()


@pytest.fixture(autouse=True)
def _no_maintenance_gate(monkeypatch):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")


@pytest.fixture(autouse=True)
def _demo_secrets(monkeypatch):
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "stage6-review-visitor-secret-012345678")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "stage6-review-session-secret-012345678")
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


def _client(ip: str = "203.0.113.220") -> TestClient:
    client = TestClient(app, client=(ip, 443))
    # 27.11 (решение владельца): серверное подтверждение правил — подписанная cookie.
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def _session_id(client: TestClient) -> str:
    return verify_session_cookie(client.cookies.get(SESSION_COOKIE_NAME), session_secret())


def _stub_plan(monkeypatch):
    from types import SimpleNamespace

    monkeypatch.setattr(
        chat_service.ai_service, "plan_response",
        lambda **_kw: SimpleNamespace(assistant_message="стаб-ответ ревью", actions=[]),
    )


def _stored_stub(path: Path, kind: str):
    from app.services.file_service import StoredFile
    return StoredFile(
        file_id="0" * 32,
        original_name=path.name,
        saved_name=f"test_{path.name}",
        extension=path.suffix.lower(),
        content_type="text/csv",
        size_bytes=path.stat().st_size,
        kind=kind,
        created_at="2026-11-25T12:00:00+00:00",
        absolute_path=str(path),
        relative_path=f"uploads/test_{path.name}",
    )


def test_docx_cache_files_are_real_binaries():
    """GLM-1: DOCX в репо/кэше — настоящее бинарное содержимое (PK...), не текст."""
    for name in (
        "examples/demo_opros/opros_sotrudnikov.docx",
        "static/examples_cache/demo_opros/otchet.docx",
        "static/examples_cache/demo_prodazhi/otchet.docx",
    ):
        path = Path(__file__).resolve().parents[1] / name
        assert path.read_bytes()[:2] == b"PK", path


def test_smart_speaker_units_corrected():
    """GLM-2: Умная колонка 292 500 ₽ = 117 шт (32+38+47)."""
    client = _client()
    text = client.get("/examples/prodazhi").text
    assert "292 500 ₽ (117 шт" in text
    assert "(32 шт)" not in text


def test_examples_hx_request_renders_same_template():
    """GLM-3: HX-запросы к /examples* рендерятся тем же шаблоном (без 500)."""
    client = _client()
    headers = {"HX-Request": "true"}
    assert client.get("/examples", headers=headers).status_code == 200
    response = client.get("/examples/prodazhi", headers=headers)
    assert response.status_code == 200
    assert "Анализ продаж" in response.text


def test_chart_service_accepts_russian_type():
    """GLM-4/13: сам ChartService строит график по русскому названию типа."""
    from app.services.chart_service import ChartService
    from app.services.file_service import FileService

    service = ChartService(FileService(_SETTINGS), _SETTINGS)
    source = _SETTINGS.examples_dir / "demo_rashody" / "rashody_2026.csv"
    stored = _stored_stub(source, "table")
    chart = service.generate_chart(stored, "круговая диаграмма", x_column="Статья", y_column="Сумма_₽")
    assert chart["title"] == "Круговая диаграмма"


def test_detect_chart_inflections():
    """GLM-4: инфлекции «линейную», «линию», «гист», «столбч» возвращают типы."""
    assert chat_service._detect_chart_type("построй линейную диаграмму") == "line"
    assert chat_service._detect_chart_type("построй линию") == "line"
    assert chat_service._detect_chart_type("линия") == "line"
    assert chat_service._detect_chart_type("гист") == "histogram"
    assert chat_service._detect_chart_type("столбч") == "bar"


def test_save_summary_russian_detected():
    """Проверка п.18 отчёта: «сохрани сводку» распознаётся как export."""
    assert chat_service._detect_action("сохрани сводку") == "save"


def test_model_conclusions_rendered_on_example_page():
    """GLM-5: выводы модели показаны в панели «Выводы» страницы примера."""
    text = _client().get("/examples/prodazhi").text
    assert "Выводы ассистента" in text
    assert "Генерация на модели" in text


def test_free_access_counter_updates_via_htmx_post(monkeypatch):
    """DS-1: счётчик «Бесплатный доступ» в ответе POST уходит свежим (своп оболочки)."""
    client = _client("203.0.113.212")
    client.get("/examples")  # лендинг свёрнут (27.11) — прогрев на примерах
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    _stub_plan(monkeypatch)
    first = client.post(f"/chat/{conversation_id}/message", data={"message_text": "раз"},
                        headers={"HX-Request": "true"})
    assert first.status_code == 200
    assert "Осталось запросов: 4 из 5" in first.text
    assert "Документы: " in first.text
    second = client.post(f"/chat/{conversation_id}/message", data={"message_text": "два"},
                         headers={"HX-Request": "true"})
    assert "Осталось запросов: 3 из 5" in second.text


def test_examples_available_after_quota_exhausted(monkeypatch):
    """GLM-13: /examples* открываются и после израсходованного кворума."""
    client = _client("203.0.113.213")
    assert client.get("/examples").status_code == 200  # лендинг свёрнут (27.11) — прогрев на примерах
    conversation_id = chat_service.create_conversation(_session_id(client))["conversation_id"]
    _stub_plan(monkeypatch)
    for index in range(6):
        client.post(f"/chat/{conversation_id}/message", data={"message_text": f"запрос {index}"})
    assert client.get("/examples").status_code == 200
    assert client.get("/examples/opros").status_code == 200
    assert client.get("/examples/opros/download").status_code == 200


def test_free_access_visitor_demo_used_shows_zero():
    """GLM-13: ветка visitors.demo_used (кворум занят другой cookie-сессией) — 0/0."""
    from app.core.demo_gate import free_access_context
    from app.core.store import get_store

    store = get_store()
    store._conn.execute(
        "INSERT INTO visitors(visitor_id, first_seen, last_seen, demo_used) VALUES(?, ?, ?, 1)",
        ("used-visitor", "2026-11-25T10:00:00+00:00", "2026-11-25T10:00:00+00:00"),
    )
    store._conn.commit()
    used = free_access_context(store, None, "used-visitor",
                               _SETTINGS.demo_message_limit, _SETTINGS.demo_max_documents)
    assert used["documents_left"] == 0
    assert used["requests_left"] == 0
    # Свежий visitor без demo_used видит полный кворум.
    fresh = free_access_context(store, None, "other-visitor",
                                _SETTINGS.demo_message_limit, _SETTINGS.demo_max_documents)
    assert fresh["documents_left"] == _SETTINGS.demo_max_documents
    assert fresh["requests_left"] == _SETTINGS.demo_message_limit


def test_example_viewed_dedup_per_day():
    """GLM-11: повторный просмотр примера тем же identity не дублирует событие."""
    from app.core.store import get_store

    client = _client("203.0.113.215")
    client.get("/examples/prodazhi")
    client.get("/examples/prodazhi")
    client.get("/examples/prodazhi")
    rows = get_store().query_all(
        "SELECT * FROM events WHERE category='example' AND name='example_viewed'"
    )
    assert len(rows) == 1


def test_example_viewed_no_identity_not_deduped():
    """GLM-11: без session/visitor дедуп не применяется (не атрибутировать)."""
    from app.core.store import get_store
    from app.services.analytics_service import record_event

    store = get_store()
    assert record_event(store, "example", "example_viewed", meta={"slug": "prodazhi"}) is True
    assert record_event(store, "example", "example_viewed", meta={"slug": "prodazhi"}) is True
    rows = store.query_all(
        "SELECT * FROM events WHERE category='example' AND name='example_viewed' "
        "AND visitor_id IS NULL AND session_id IS NULL"
    )
    assert len(rows) == 2


def test_preview_headers_not_translated():
    """GLM-10: колонки предпросмотра пользовательской таблицы не переводятся."""
    shell = (Path(__file__).resolve().parents[1] / "templates" / "partials" / "chat_shell.html").read_text(encoding="utf-8")
    assert "message.preview.headers" in shell
    assert "message.preview.headers %}\n    <th>{{ header|ru_stat_header" not in shell


def test_cache_built_at_is_fixed():
    """GLM-12: метка сборки кэша детерминирована; застарелых chart-файлов нет."""
    cache = Path(__file__).resolve().parents[1] / "static" / "examples_cache"
    for folder in sorted(cache.iterdir()):
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        assert result["built_at"] == "2026-11-25T12:00:00+00:00", folder
        chart_files = sorted(path.name for path in folder.glob("chart_*.png"))
        assert chart_files == [f"chart_{index}.png" for index in range(1, len(result["charts"]) + 1)], folder


def test_kpi_cards_on_example_page():
    """Раунд владельца (графики/KPI): KPI-карточки, топ-5 и ключевой вывод на странице."""
    text = _client().get("/examples/prodazhi").text
    assert "Общая выручка" in text and "1 240 200 ₽" in text
    assert "Топ-5 товаров по выручке" in text
    assert "Ключевой вывод" in text
    # Честная подпись происхождения KPI.
    assert "рассчитаны локальным движком" in text


def test_result_json_has_kpi():
    cache = Path(__file__).resolve().parents[1] / "static" / "examples_cache"
    for folder in sorted(cache.iterdir()):
        result = json.loads((folder / "result.json").read_text(encoding="utf-8"))
        assert {"cards", "top5", "key_insight"} <= set(result.get("kpi", {}).keys()), folder
        assert len(result["kpi"]["cards"]) == 4, folder


def test_chart_helpers_compact_axis_and_period():
    """Раунд владельца: компактные метки оси Y и человеческие периоды."""
    import pandas as pd

    from app.services.chart_service import (
        _auto_period_suffix,
        _compact_axis_value,
        _humanize_month,
        _moneyish,
        _plural_dimension,
        _pretty_measure,
    )

    assert _compact_axis_value(700000) == "700 тыс."
    assert _compact_axis_value(1267300) == "1,27 млн"
    assert _compact_axis_value(500) == "500"
    assert _humanize_month("2026-07") == "июль 2026"
    frame = pd.DataFrame({"Месяц": ["2026-07", "2026-08", "2026-09"]})
    assert "июль" in _auto_period_suffix(frame, "Месяц") and "сентябрь" in _auto_period_suffix(frame, "Месяц")
    assert _moneyish("Сумма_₽") is True and _moneyish("Категория") is False
    assert _plural_dimension("Категория") == "категориям"
    assert _pretty_measure("Сумма_₽") == "Сумма (₽)"


def test_image_histogram_real_chart_service():
    """Контрольная P0-регресс: image-гистограмма реальным ChartService без NameError."""
    from PIL import Image

    from app.services.chart_service import ChartService
    from app.services.file_service import FileService, StoredFile

    image_path = _SETTINGS.examples_dir.parent / "storage" / "build_tmp" / "imagetest_reg.png"
    image_path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (64, 48), (120, 90, 60)).save(image_path)
    service = ChartService(FileService(_SETTINGS), _SETTINGS)
    stored = StoredFile(
        file_id="a" * 32, original_name=image_path.name, saved_name="test.png", extension=".png",
        content_type="image/png", size_bytes=image_path.stat().st_size, kind="image",
        created_at="2026-11-25T12:00:00+00:00", absolute_path=str(image_path),
        relative_path="uploads/test.png",
    )
    chart = service.generate_chart(stored, "histogram")
    assert chart["title"] == "Гистограмма"


def test_compact_axis_value_cases():
    """Контрольная: засечки оси — 1500/2500/дробные/отрицательные/нули."""
    from app.services.chart_service import _compact_axis_value

    assert _compact_axis_value(700000) == "700 тыс."
    assert _compact_axis_value(1500) == "1,5 тыс."
    assert _compact_axis_value(2500) == "2,5 тыс."
    assert _compact_axis_value(2000) == "2 тыс."
    assert _compact_axis_value(1267300) == "1,27 млн"
    assert _compact_axis_value(500) == "500"
    assert _compact_axis_value(0.4) == "0"
    assert _compact_axis_value(-1500) == "-1,5 тыс."


def test_bar_semantics_money_sums_other_means():
    """Контрольная: столбцы — сумма для денег (доля в подписи), среднее для прочих."""
    from app.services.chart_service import ChartService
    from app.services.file_service import FileService, StoredFile

    service = ChartService(FileService(_SETTINGS), _SETTINGS)
    csv = _SETTINGS.examples_dir.parent / "storage" / "build_tmp" / "barmean.csv"
    csv.parent.mkdir(parents=True, exist_ok=True)
    # «Возраст» по «Город»: среднее A=30, среднее B=27.5 — подпись дробная с одним знаком.
    csv.write_text("Город,Возраст" + chr(10) + "A,30" + chr(10) + "A,30" + chr(10) + "B,25" + chr(10) + "B,30" + chr(10), encoding="utf-8")
    stored = StoredFile(
        file_id="b" * 32, original_name="barmean.csv", saved_name="barmean.csv", extension=".csv",
        content_type="text/csv", size_bytes=csv.stat().st_size, kind="table",
        created_at="2026-11-25T12:00:00+00:00", absolute_path=str(csv), relative_path="uploads/barmean.csv",
    )
    chart = service.generate_chart(stored, "bar", x_column="Город", y_column="Возраст")
    assert "Средние" in chart["description"]


def test_title_suffix_supported_in_engine():
    """Контрольная: title_suffix — параметр генерации (период в заголовке)."""
    import inspect

    from app.services.chart_service import ChartService

    signature = inspect.signature(ChartService.generate_chart)
    assert "title_suffix" in signature.parameters
    assert signature.parameters["title_suffix"].default is None
