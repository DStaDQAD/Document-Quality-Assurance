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


def test_webapp_keeps_dataikus_own_paths_and_serves_the_checker_under_app(monkeypatch):
    flask = pytest.importorskip("flask")
    pytest.importorskip("a2wsgi")
    from dataiku_spike import webapp

    monkeypatch.setattr(setup_env, "_done", True)
    # DSS 14's backend serves the webapp's own page at / and Dataiku's assets under /static/.
    backend = flask.Flask("dataiku_backend", static_folder=None)

    @backend.route("/")
    def dataiku_page():
        return "dataiku page"

    @backend.route("/static/dataiku/js/dataiku.client.js")
    def dataiku_js():
        return "dataiku js"

    webapp.mount(backend, riwayat_folder=None)
    client = backend.test_client()

    assert client.get("/").get_data(as_text=True) == "dataiku page"
    assert client.get("/static/dataiku/js/dataiku.client.js").get_data(as_text=True) == "dataiku js"
    assert client.get("/app/api/auth-status").get_json()["auth_required"] is False
    # getWebAppBackendUrl('/app/') on a base ending in /; set as PATH_INFO, since a URL "//app/..."
    # would be read as a host name by the test client.
    doubled = client.get("/", environ_overrides={"PATH_INFO": "//app/api/auth-status"})
    assert doubled.get_json()["auth_required"] is False
    bare = client.get("/app")
    assert bare.status_code == 301 and bare.headers["Location"].endswith("app/")
    page = client.get("/app/").get_data(as_text=True)
    assert 'fetch("api/' in page or "fetch(`api/" in page
    assert '"/api/' not in page and "`/api/" not in page


LOGIN_NAMES = ("APP_USERNAME", "APP_PASSWORD", "APP_USERS", "SESSION_SECRET")


@pytest.mark.parametrize("settings, gate", [
    ({"APP_USERNAME": "admin", "APP_PASSWORD": "rahasia"}, ("admin", "rahasia")),
    ({}, ("", "")),
])
def test_prepare_turns_the_login_on_only_when_dataiku_sets_it(monkeypatch, settings, gate):
    for name in LOGIN_NAMES:  # registered with monkeypatch so prepare's writes are undone
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("HISTORY_DATABASE_URL", "sqlite://")
    monkeypatch.setattr(setup_env, "_done", False)
    monkeypatch.setattr(setup_env, "_dataiku_settings", lambda: dict(settings))

    loaded = setup_env.prepare()

    assert (setup_env.os.environ["APP_USERNAME"], setup_env.os.environ["APP_PASSWORD"]) == gate
    assert set(loaded) == set(settings)  # names only, and only what Dataiku gave


def test_webapp_login_box_works_under_app(monkeypatch):
    flask = pytest.importorskip("flask")
    pytest.importorskip("a2wsgi")
    from dataiku_spike import webapp

    monkeypatch.setattr(setup_env, "_done", True)
    monkeypatch.setenv("APP_USERNAME", "admin")
    monkeypatch.setenv("APP_PASSWORD", "rahasia")
    backend = flask.Flask("dataiku_backend", static_folder=None)
    webapp.mount(backend, riwayat_folder=None)
    client = backend.test_client()

    assert client.get("/app/api/auth-status").get_json()["authenticated"] is False
    assert client.get("/app/api/settings").status_code == 401
    assert client.post("/app/api/login", data={"username": "admin", "password": "salah"}).status_code == 401
    assert client.post("/app/api/login", data={"username": "admin", "password": "rahasia"}).status_code == 200
    # The session cookie rides on the next call made under the same /app/ prefix.
    status = client.get("/app/api/auth-status").get_json()
    assert status["authenticated"] is True and status["settings"] is True


def test_prepare_takes_any_provider_setting_and_never_overwrites_the_process(monkeypatch):
    for name in LOGIN_NAMES + ("LLM_PROVIDER", "OPENSCALE_API_KEY", "OPENSCALE_MODEL"):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("HISTORY_DATABASE_URL", "sqlite://")
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:8080")
    monkeypatch.setattr(setup_env, "_done", False)
    monkeypatch.setattr(setup_env, "_dataiku_settings", lambda: {
        "LLM_PROVIDER": "openscale", "OPENSCALE_API_KEY": "sk-x", "OPENSCALE_MODEL": "m",
        "HTTPS_PROXY": "http://lain:1", "nama_biasa": "x"})

    loaded = setup_env.prepare()

    assert loaded == ["LLM_PROVIDER", "OPENSCALE_API_KEY", "OPENSCALE_MODEL"]
    assert setup_env.os.environ["OPENSCALE_API_KEY"] == "sk-x"
    assert setup_env.os.environ["HTTPS_PROXY"] == "http://proxy:8080"
    assert "nama_biasa" not in setup_env.os.environ
