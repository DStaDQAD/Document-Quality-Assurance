"""dataiku_spike.run without Dataiku: a fake managed folder, the pipeline stubbed."""
import io
import json

import pytest

import main as app
from dataiku_spike import run, setup_env
from schemas import FactVerificationResult, PairedVerificationResponse


class FakeFolder:
    def __init__(self, files):
        self.files = dict(files)

    def list_paths_in_partition(self):
        return list(self.files)

    def get_download_stream(self, path):
        return io.BytesIO(self.files[path])

    def upload_data(self, path, data):
        self.files["/" + path] = data


def _response():
    fact = dict(operation="value", reasoning="", context_quote="", metric_label="M2")
    return PairedVerificationResponse(
        pdf_filename="laporan.docx", excel_filenames=["t.xlsx"], excel_sheets=["I.1"],
        excel_units=[""], total_facts=2, entailed_count=1, refuted_count=1, inconclusive_count=0,
        results=[FactVerificationResult(verdict="Entailed", claimed_value=5.0, **fact),
                 FactVerificationResult(verdict="Refuted", claimed_value=5.1, computed_value=5.3, **fact)],
    )


def test_pick_files_takes_one_report_and_skips_old_results():
    paths = ["/skdu/laporan.docx", "/skdu/t.xlsx", "/skdu/hasil/x.csv", "/lain/y.pdf"]
    assert run.pick_files(paths, "skdu") == ("/skdu/laporan.docx", ["/skdu/t.xlsx"])


def test_pick_files_refuses_two_reports():
    with pytest.raises(ValueError, match="tepat satu laporan"):
        run.pick_files(["/a.docx", "/b.pdf", "/t.xlsx"])


def test_main_runs_the_app_pipeline_and_writes_results(monkeypatch, capsys):
    monkeypatch.setattr(setup_env, "_done", True)
    seen = {}

    async def fake_pipeline(report, name, excel_sources, **kwargs):
        seen.update(name=name, sheets=[(s, n) for _, s, n in excel_sources], **kwargs)
        return _response()

    monkeypatch.setattr(app, "_run_paired_pipeline", fake_pipeline)
    folder = FakeFolder({"/skdu/laporan.docx": b"doc", "/skdu/t.xlsx": b"xls"})

    response = run.main(folder, subfolder="skdu", publikasi="skdu", sheets=["I.1", "I.2"])

    assert response.refuted_count == 1
    assert seen["name"] == "laporan.docx"
    assert seen["sheets"] == [("I.1", "t.xlsx"), ("I.2", "t.xlsx")]
    assert seen["mode"] == "excel" and seen["check_charts"] is False
    written = [p for p in folder.files if p.startswith("/hasil/")]
    assert sorted(p.rsplit(".", 1)[1] for p in written) == ["csv", "json"]
    csv_text = folder.files[next(p for p in written if p.endswith(".csv"))].decode("utf-8-sig")
    assert "Tidak Sesuai" in csv_text
    assert json.loads(folder.files[next(p for p in written if p.endswith(".json"))])["total_facts"] == 2
    assert "TS M2: klaim 5.1 vs tabel 5.3" in capsys.readouterr().out


def test_main_prints_a_short_failure_and_raises(monkeypatch, capsys):
    monkeypatch.setattr(setup_env, "_done", True)
    with pytest.raises(ValueError):
        run.main(FakeFolder({"/laporan.docx": b"doc"}))
    assert "GAGAL" in capsys.readouterr().out


def test_webapp_sends_flask_routes_to_flask_and_the_rest_to_the_checker(monkeypatch):
    flask = pytest.importorskip("flask")
    pytest.importorskip("a2wsgi")
    from dataiku_spike import webapp

    monkeypatch.setattr(setup_env, "_done", True)
    backend = flask.Flask("dataiku_backend")

    @backend.route("/ping")
    def ping():
        return "flask"

    webapp.mount(backend, riwayat_folder=None)
    client = backend.test_client()

    assert client.get("/ping").get_data(as_text=True) == "flask"
    assert client.get("/api/auth-status").get_json()["auth_required"] is False
    # getWebAppBackendUrl('/') on a prefix ending in /; set as PATH_INFO, since a URL "//api/..."
    # would be read as a host name by the test client.
    doubled = client.get("/", environ_overrides={"PATH_INFO": "//api/auth-status"})
    assert doubled.get_json()["auth_required"] is False
    page = client.get("/").get_data(as_text=True)
    assert 'fetch("api/' in page or "fetch(`api/" in page
    assert '"/api/' not in page and "`/api/" not in page
