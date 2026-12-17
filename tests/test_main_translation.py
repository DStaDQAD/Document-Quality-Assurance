"""Cek Terjemahan endpoints: one ID/EN document pair per check, stored in its own Riwayat table."""
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

import check_history
import main
from schemas import TranslationCheckResponse
from word_fixtures import docx_bytes, para

client = TestClient(main.app)

DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ID_DOCX = docx_bytes(para("Posisi M2 tercatat sebesar Rp10.448,1 triliun atau tumbuh 8,2% (yoy)."))
EN_DOCX = docx_bytes(para("The M2 position reached Rp10,448.1 trillion, a growth of 8.2% (yoy)."))


def _files(id_name="UB_ID.docx", en_name="UB_EN.docx", id_bytes=ID_DOCX, en_bytes=EN_DOCX):
    return [("id_file", (id_name, id_bytes, DOCX)), ("en_file", (en_name, en_bytes, DOCX))]


def _report(**overrides):
    base = dict(document="laporan", id_filename="UB_ID.docx", en_filename="UB_EN.docx", n_number=1, n_meaning=2)
    base.update(overrides)
    return TranslationCheckResponse(**base)


@patch("main.get_review_llm")
@patch("main.check_translation_llm", new_callable=AsyncMock)
def test_check_translation_returns_the_report_and_saves_it(mock_check, mock_llm):
    mock_check.return_value = _report()

    response = client.post("/api/check-translation", params={"document": "laporan", "checker_name": " Ivan ",
                                                              "publication": "uang-beredar"}, files=_files())

    assert response.status_code == 200
    body = response.json()
    assert body["history_id"] and body["n_meaning"] == 2
    id_text, en_text = mock_check.call_args.args[:2]
    assert "Rp10.448,1" in id_text and "Rp10,448.1" in en_text
    assert mock_check.call_args.kwargs["document"] == "laporan"
    # Word documents are located by section, not page.
    assert mock_check.call_args.kwargs["id_is_word"] is True and mock_check.call_args.kwargs["en_is_word"] is True
    # The publication picks its terms; the review model pairs, compares and reads the titles.
    assert mock_check.call_args.kwargs["publication"] == "uang-beredar"
    review = mock_llm.return_value
    assert mock_check.call_args.args[2] is review
    assert mock_check.call_args.kwargs["pair_llm"] is review and mock_check.call_args.kwargs["heading_llm"] is review
    items, _, _ = check_history.list_translation_checks()
    assert [(i.id, i.checker_name, i.publication, i.n_number) for i in items] == [
        (body["history_id"], "Ivan", "uang-beredar", 1)]


@patch("main.get_review_llm")
@patch("main.check_translation_llm", new_callable=AsyncMock)
def test_a_history_failure_still_returns_the_report(mock_check, mock_llm):
    mock_check.return_value = _report()
    with patch("main.check_history.save_translation_check", side_effect=RuntimeError("db down")):
        response = client.post("/api/check-translation", files=_files())

    assert response.status_code == 200 and response.json()["history_id"] is None


def test_unknown_document_kind_is_422():
    assert client.post("/api/check-translation", params={"document": "tabel"}, files=_files()).status_code == 422


def test_a_legacy_doc_is_refused_with_the_word_message():
    response = client.post("/api/check-translation", files=_files(en_name="UB_EN.doc", en_bytes=b"\xd0\xcf\x11\xe0"))
    assert response.status_code == 400 and ".docx" in response.json()["detail"]


@patch("main.get_review_llm")
@patch("main.check_translation_llm", new_callable=AsyncMock)
def test_translation_history_list_and_open(mock_check, mock_llm):
    mock_check.return_value = _report()
    history_id = client.post("/api/check-translation", files=_files()).json()["history_id"]

    listed = client.get("/api/translation-history").json()
    assert [i["id"] for i in listed["items"]] == [history_id] and listed["has_more"] is False
    entry = client.get(f"/api/translation-history/{history_id}").json()
    assert entry["summary"]["en_filename"] == "UB_EN.docx" and entry["result"]["history_id"] == history_id
    assert client.get("/api/translation-history/nope").status_code == 404


def test_endpoints_sit_behind_the_login_gate(monkeypatch):
    monkeypatch.setenv("APP_USERNAME", "user@example.com")
    monkeypatch.setenv("APP_PASSWORD", "s3cret*#")
    gated = TestClient(main.app)

    assert gated.post("/api/check-translation", files=_files()).status_code == 401
    assert gated.get("/api/translation-history").status_code == 401


def test_the_app_shell_has_the_tab_and_the_riwayat_switch():
    html = client.get("/").text
    for piece in ('data-tab="translation"', 'id="panel-translation"', "Cek Terjemahan", 'id="history-kind"'):
        assert piece in html, piece


def test_a_pdf_is_read_with_the_tidy_model_and_a_word_file_is_not(monkeypatch):
    """A PDF's text layer is tidied as in the paired check (pdf_tidy), so a number the layer split
    is not read as missing on one side; a Word file has no layer to tidy."""
    import asyncio

    seen = {}

    async def fake_extract(data, vision_llm, text_llm=None, **kwargs):
        seen["text_llm"] = text_llm
        return "teks"

    monkeypatch.setattr(main, "extract_narrative_text", fake_extract)
    monkeypatch.setattr(main, "get_llm", lambda temperature=0.0, **kw: "model-teks")

    assert asyncio.run(main._document_text(b"%PDF-1.7 ...", "laporan.pdf")) == "teks"
    assert seen["text_llm"] == "model-teks"

    seen.clear()
    asyncio.run(main._document_text(ID_DOCX, "laporan.docx"))
    assert seen == {}


def _ndjson(response):
    import json
    return [json.loads(line) for line in response.text.splitlines() if line.strip()]


@patch("main.get_review_llm")
@patch("main.check_translation_llm", new_callable=AsyncMock)
def test_the_stream_sends_each_stage_then_the_saved_report(mock_check, mock_llm):
    mock_check.return_value = _report()

    response = client.post("/api/check-translation-stream", params={"checker_name": "Ivan", "publication": "npi"},
                           files=_files())

    assert response.status_code == 200 and response.headers["content-type"].startswith("application/x-ndjson")
    events = _ndjson(response)
    assert [(e["stage"], e["status"]) for e in events if e["type"] == "stage"] == [
        ("id", "running"), ("id", "done"), ("en", "running"), ("en", "done"), ("compare", "running"), ("compare", "done")]
    assert events[-1]["type"] == "result" and events[-1]["data"]["history_id"]
    items, _, _ = check_history.list_translation_checks()
    assert [(i.checker_name, i.publication) for i in items] == [("Ivan", "npi")]


@patch("main.get_review_llm")
@patch("main.check_translation_llm", new_callable=AsyncMock)
def test_the_stream_pings_while_a_long_check_runs_and_reports_a_failure(mock_check, mock_llm, monkeypatch):
    import asyncio

    async def slow_then_fail(*args, **kwargs):
        await asyncio.sleep(0.25)
        raise ValueError("model gagal")

    mock_check.side_effect = slow_then_fail
    monkeypatch.setattr(main, "TRANSLATION_HEARTBEAT_S", 0.05)

    events = _ndjson(client.post("/api/check-translation-stream", files=_files()))

    assert any(e["type"] == "ping" for e in events)
    assert events[-1] == {"type": "error", "detail": "model gagal"}


def test_the_stream_sits_behind_the_login_gate_and_checks_the_document_kind(monkeypatch):
    assert client.post("/api/check-translation-stream", params={"document": "tabel"}, files=_files()).status_code == 422
    monkeypatch.setenv("APP_USERNAME", "user@example.com")
    monkeypatch.setenv("APP_PASSWORD", "s3cret*#")
    assert TestClient(main.app).post("/api/check-translation-stream", files=_files()).status_code == 401
