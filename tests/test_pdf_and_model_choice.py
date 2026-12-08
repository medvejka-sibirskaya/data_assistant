from __future__ import annotations

from dataclasses import replace
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from app.core.config import get_settings
from app.core.rules_ack import RULES_COOKIE_NAME, issue_rules_cookie
from app.main import app
from app.routes.pages import chat_service
from app.services.ai_service import AIPlan
from app.services.pdf_table_service import PDFTableError, extract_pdf_table
from app.services.yandex_service import YANDEX_AI_BASE_URL, YandexAIService


def sample_pdf(count=17):
    """Two text pages with a ruled table and a second smaller table on page 1."""
    def table(x, top, rows):
        width = 180
        bottom = top - 21 * len(rows)
        commands = [f"{xx} {bottom} m {xx} {top} l S" for xx in (x, x + 105, x + width)]
        for i in range(len(rows) + 1):
            yy = top - i * 21
            commands.append(f"{x} {yy} m {x + width} {yy} l S")
        for i, row in enumerate(rows):
            for j, value in enumerate(row):
                commands.append(f"BT /F1 10 Tf {x + 6 + j * 105} {top - i * 21 - 14} Td ({value}) Tj ET")
        return "\n".join(commands)

    first = table(35, 755, [("Name", "Amount")] + [(f"item-{i:02}", str(i * 3)) for i in range(1, count + 1)])
    first += "\n" + table(300, 650, [("Other", "Value"), ("Ignore-me", "1000")])
    second = table(35, 755, [("Product", "Revenue"), ("Second page", "37,5")])
    def stream(value):
        return f"<< /Length {len(value.encode('ascii'))} >>\nstream\n{value}\nendstream".encode("ascii")
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R 4 0 R] /Count 2 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 6 0 R >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 5 0 R >> >> /Contents 7 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        stream(first),
        stream(second),
    ]
    pdf = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for num, obj in enumerate(objects, 1):
        offsets.append(len(pdf))
        pdf.extend(f"{num} 0 obj\n".encode() + obj + b"\nendobj\n")
    xref = len(pdf)
    pdf.extend(f"xref\n0 {len(offsets)}\n0000000000 65535 f \n".encode())
    for offset in offsets[1:]:
        pdf.extend(f"{offset:010d} 00000 n \n".encode())
    pdf.extend(f"trailer\n<< /Size {len(offsets)} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return bytes(pdf)


def open_client(monkeypatch, ip="203.0.113.171"):
    monkeypatch.setenv("MAINTENANCE_GATE", "0")
    monkeypatch.setenv("DEMO_VISITOR_SECRET", "test-pdf-visitor-key-long-value-1234")
    monkeypatch.setenv("DEMO_SESSION_SECRET", "test-pdf-session-key-long-value-1234")
    client = TestClient(app, client=(ip, 443))
    client.cookies.set(RULES_COOKIE_NAME, issue_rules_cookie())
    return client


def test_extract_first_matching_table_and_explicit_page(tmp_path):
    path = tmp_path / "data.pdf"
    path.write_bytes(sample_pdf())
    first = extract_pdf_table(path)
    assert first["columns"] == ["Name", "Amount"]
    assert len(first["rows"]) == 17 and first["rows"][0] == ["item-01", 3]
    assert extract_pdf_table(path, "2")["rows"] == [["Second page", 37.5]]
    with pytest.raises(PDFTableError, match="нет страницы"):
        extract_pdf_table(path, "3")
    with pytest.raises(PDFTableError, match="номер страницы"):
        extract_pdf_table(path, "0")


def test_pdf_upload_pagination_and_report_button(monkeypatch):
    with open_client(monkeypatch) as client:
        response = client.post("/upload", files={"data_file": ("table.pdf", sample_pdf(), "application/pdf")},
                               headers={"HX-Request": "true"})
        assert response.status_code == 200, response.text[:500]
        assert "item-15" in response.text and "item-16" not in response.text
        assert "Скачать PDF" in response.text and 'data-report-chart' in response.text
        second = client.get(response.headers["HX-Push-Url"] + "?table_page=2")
        assert second.status_code == 200 and "item-17" in second.text and "страница 2 из 2" in second.text


def test_bad_pdf_does_not_consume_document_slot(monkeypatch):
    with open_client(monkeypatch, "203.0.113.172") as client:
        bad = client.post("/upload", files={"data_file": ("bad.pdf", b"not a pdf", "application/pdf")})
        assert bad.status_code == 400 and "повреждён" in bad.text
        result = client.post("/upload", data={"pdf_page": "2"},
                             files={"data_file": ("table.pdf", sample_pdf(), "application/pdf")})
        assert result.status_code == 200 and "Second page" in result.text


def test_local_pdf_chat_does_not_call_model(monkeypatch):
    def forbid(**kwargs):
        pytest.fail("Model must not be called on a plain upload")
    monkeypatch.setattr(chat_service.ai_service, "plan_response", forbid)
    with open_client(monkeypatch, "203.0.113.173") as client:
        landing = client.get("/start")
        response = client.post(landing.url.path + "/message",
                               files={"data_file": ("table.pdf", sample_pdf(), "application/pdf")})
        assert response.status_code == 200 and "метрики рассчитаны без обращения к ИИ" in response.text
        assert "item-01" in response.text and "Скачать PDF" in response.text
        assert 'value="openai"' in response.text and 'value="yandex"' in response.text
        assert "Возможность выбора нейросети" in response.text


def test_yandex_adapter_reuses_response_contract(monkeypatch):
    events = {}
    def client(**kwargs):
        events["client"] = kwargs
        def create(**kwargs):
            events["request"] = kwargs
            return SimpleNamespace(output_text='{"assistant_message":"Ответ","actions":[]}',
                                   usage=SimpleNamespace(input_tokens=13, output_tokens=7))
        return SimpleNamespace(responses=SimpleNamespace(create=create))
    monkeypatch.setattr("app.services.yandex_service.OpenAI", client)
    provider = YandexAIService(replace(get_settings(), yandex_api_key="test", yandex_folder_id="test-folder"))
    result = provider.plan_response(input_payload=[{"role": "user", "content": "test"}])
    assert events["client"]["base_url"] == YANDEX_AI_BASE_URL
    assert events["client"]["project"] == "test-folder"
    assert events["request"]["model"].startswith("gpt://test-folder/yandexgpt/")
    assert result.assistant_message == "Ответ" and result.input_tokens == 13


def test_yandex_selection_no_silent_openai_fallback(monkeypatch):
    def forbid(**kwargs):
        pytest.fail("OpenAI must not be used for Yandex selection")
    monkeypatch.setattr(chat_service.ai_service, "plan_response", forbid)
    with open_client(monkeypatch, "203.0.113.174") as client:
        landing = client.get("/start")
        response = client.post(landing.url.path + "/message",
                               data={"message_text": "Что умеешь?", "model_provider": "yandex"})
        assert response.status_code == 200 and "YandexGPT ещё не подключён" in response.text
        assert 'value="yandex" aria-label="Яндекс" checked' in response.text
        assert "data-download-pdf" not in response.text


def test_pdf_multiple_tables_have_independent_metrics_and_active_context(monkeypatch):
    import re

    def forbid(**kwargs):
        pytest.fail("Plain upload and table selection must not call the model")

    monkeypatch.setattr(chat_service.ai_service, "plan_response", forbid)
    with open_client(monkeypatch, "203.0.113.179") as client:
        landing = client.get("/start")
        response = client.post(landing.url.path + "/message",
                               files={"data_file": ("multi.pdf", sample_pdf(), "application/pdf")})
        html = response.text
        assert response.status_code == 200
        assert "Таблица 1 из PDF" in html and "Таблица 2 из PDF" in html
        match = re.search(r'/preview/([a-f0-9]{32})__pdf-2', html)
        assert match
        first_id = match.group(1)
        second_id = first_id + "__pdf-2"
        first = client.get("/preview/" + first_id)
        second = client.get("/preview/" + second_id)
        assert first.status_code == second.status_code == 200
        assert "item-01" in first.text and "Ignore-me" not in first.text
        assert "Ignore-me" in second.text and "item-01" not in second.text
        assert 'aria-current="page">Таблица 2' in second.text
        chart = re.search(r'/storage/outputs/[^" ]+__pdf-2__[^" ]+\.png', second.text)
        assert chart and client.get(chart.group(0)).status_code == 200
        switched = client.post(landing.url.path + "/activate/" + second_id)
        assert "Выбрана таблица 2 из PDF" in switched.text
        for other in ["/preview/" + second_id, chart.group(0)]:
            with open_client(monkeypatch, "203.0.113.181") as outsider:
                assert outsider.get(other).status_code == 404


def test_pdf_without_total_mix_and_exports_label(monkeypatch):
    def plan(**kwargs):
        return AIPlan(assistant_message="Проверка вывода: выручка 51.",
                      actions=[{"type":"generate_report"}, {"type":"save_summary"}],
                      input_tokens=18,output_tokens=5)

    monkeypatch.setattr(chat_service.ai_service, "plan_response", plan)
    with open_client(monkeypatch, "203.0.113.183") as client:
        from io import BytesIO
        from docx import Document
        import re

        landing = client.get("/start")
        result = client.post(landing.url.path + "/message",
            data={"message_text": "Сделай отчёт и сводку", "model_provider": "openai"},
            files={"data_file": ("data.pdf", sample_pdf(), "application/pdf")})
        assert result.status_code == 200
        assert "Комментарий ИИ: GPT" in result.text
        links = re.findall(r'href="(/download/[^"]+)"', result.text)
        word = client.get(next(url for url in links if url.endswith(".docx")))
        paragraphs = "\n".join(p.text for p in Document(BytesIO(word.content)).paragraphs)
        assert "Комментарий модели: GPT" in paragraphs and "Проверка вывода: выручка 51." in paragraphs
        md = client.get(next(url for url in links if url.endswith(".md")))
        assert "### GPT" in md.text and "Проверка вывода: выручка 51." in md.text
