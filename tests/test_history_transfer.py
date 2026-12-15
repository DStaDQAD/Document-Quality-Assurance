"""Riwayat > Ekspor / Impor: the main account takes the whole history out as a SQLite file (Render)
and adds such a file to another installation's history (Dataiku, HISTORY_IMPORT on). Import only
adds the checks it lacks; guests can do neither."""
from fastapi.testclient import TestClient

import check_history
import main
from schemas import CheckSummary, TranslationCheckSummary
from test_app_users import ADMIN, ADMIN_PASS, GUEST, GUEST_PASS, _enable, _login


def _save_some():
    first = check_history.save_check(
        CheckSummary(filename="ULN Des26.docx", file_kind="docx", mode="excel", publication="sulni",
                     account="DSta_DSSR", n_facts=3, n_mismatch=1),
        {"pdf_filename": "ULN Des26.docx", "facts": [1, 2, 3]})
    second = check_history.save_check(
        CheckSummary(filename="SKDU Tw III.pdf", file_kind="pdf", mode="excel"), {"pdf_filename": "SKDU"})
    check_history.save_translation_check(
        TranslationCheckSummary(document="laporan", id_filename="id.docx", en_filename="en.docx"),
        {"pairs": []})
    return first, second


def _switch_history(monkeypatch, tmp_path, name):
    monkeypatch.setenv("HISTORY_DATABASE_URL", f"sqlite:///{(tmp_path / name).as_posix()}")
    check_history.reset_engine()


def test_export_then_import_adds_only_what_is_missing(monkeypatch, tmp_path):
    _enable(monkeypatch)
    admin = TestClient(main.app)
    _login(admin, ADMIN, ADMIN_PASS)
    first, second = _save_some()

    exported = admin.get("/api/history-export")
    assert exported.status_code == 200
    assert exported.content.startswith(check_history.SQLITE_HEADER)
    assert 'filename="riwayat_' in exported.headers["content-disposition"]

    # The Dataiku side: its own history already holds one of the checks.
    _switch_history(monkeypatch, tmp_path, "dataiku.db")
    monkeypatch.setenv("HISTORY_IMPORT", "1")
    with check_history._get_engine().begin() as conn:
        conn.execute(check_history.checks.insert(), [{
            "id": second, "created_at": check_history._now(), "filename": "SKDU Tw III.pdf",
            "file_kind": "pdf", "mode": "excel", "excel_files": "[]", "reference_files": "[]",
            "n_facts": 0, "n_match": 0, "n_mismatch": 0, "n_unverified": 0, "n_typos": 0,
            "n_charts": 0, "duration_s": 0.0, "tokens_in": 0, "tokens_out": 0,
            "result_gz": check_history._gz({"pdf_filename": "punya Dataiku"})}])
    assert admin.get("/api/auth-status").json()["history_import"] is True

    files = {"file": ("riwayat_render.db", exported.content, "application/octet-stream")}
    once = admin.post("/api/history-import", files=files)
    twice = admin.post("/api/history-import", files=files)

    assert once.json() == {"checks": {"added": 1, "existing": 1},
                           "translation_checks": {"added": 1, "existing": 0}}
    assert twice.json() == {"checks": {"added": 0, "existing": 2},
                            "translation_checks": {"added": 0, "existing": 1}}
    summary, result = check_history.get_check(first)
    assert (summary.account, summary.n_mismatch, result["facts"]) == ("DSta_DSSR", 1, [1, 2, 3])
    # A check Dataiku already had is left as it was.
    assert check_history.get_check(second)[1]["pdf_filename"] == "punya Dataiku"


def test_guests_can_neither_export_nor_import(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setenv("HISTORY_IMPORT", "1")
    guest = TestClient(main.app)
    _login(guest, GUEST, GUEST_PASS)

    status = guest.get("/api/auth-status").json()
    assert (status["history_export"], status["history_import"]) == (False, False)
    assert guest.get("/api/history-export").status_code == 403
    files = {"file": ("x.db", check_history.SQLITE_HEADER, "application/octet-stream")}
    assert guest.post("/api/history-import", files=files).status_code == 403


def test_import_is_off_unless_the_installation_turns_it_on(monkeypatch):
    _enable(monkeypatch)
    monkeypatch.delenv("HISTORY_IMPORT", raising=False)
    admin = TestClient(main.app)
    _login(admin, ADMIN, ADMIN_PASS)

    status = admin.get("/api/auth-status").json()
    assert (status["history_export"], status["history_import"]) == (True, False)
    files = {"file": ("x.db", check_history.SQLITE_HEADER, "application/octet-stream")}
    assert admin.post("/api/history-import", files=files).status_code == 403


def test_a_file_that_is_not_a_riwayat_export_is_refused_and_changes_nothing(monkeypatch, tmp_path):
    _enable(monkeypatch)
    monkeypatch.setenv("HISTORY_IMPORT", "1")
    admin = TestClient(main.app)
    _login(admin, ADMIN, ADMIN_PASS)
    _save_some()
    before = check_history.list_checks(limit=10)

    not_sqlite = admin.post("/api/history-import", files={"file": ("lap.docx", b"PK\x03\x04", "application/octet-stream")})
    other = tmp_path / "lain.db"
    from sqlalchemy import create_engine, text
    engine = create_engine(f"sqlite:///{other.as_posix()}")
    with engine.begin() as conn:
        conn.execute(text("create table orang (nama text)"))
    engine.dispose()
    foreign = admin.post("/api/history-import", files={"file": ("lain.db", other.read_bytes(), "application/octet-stream")})

    assert not_sqlite.status_code == 400 and "bukan ekspor Riwayat" in not_sqlite.json()["detail"]
    assert foreign.status_code == 400 and "bukan ekspor Riwayat" in foreign.json()["detail"]
    assert check_history.list_checks(limit=10) == before
