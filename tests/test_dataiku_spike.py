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


def test_a_neon_history_url_goes_through_the_websocket_bridge(monkeypatch):
    from dataiku_spike import neon_bridge

    class FakeBridge:
        def __init__(self, host):
            self.host, self.port = host, 5555

    monkeypatch.setattr(neon_bridge, "Bridge", FakeBridge)
    monkeypatch.setattr(neon_bridge, "_bridges", {})
    for name in LOGIN_NAMES:
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("HISTORY_DATABASE_URL", "")
    monkeypatch.setattr(setup_env, "_done", False)
    monkeypatch.setattr(setup_env, "_dataiku_settings", lambda: {"HISTORY_DATABASE_URL": (
        "postgresql://u:p%40ss@ep-x.ap-southeast-1.aws.neon.tech/neondb"
        "?sslmode=require&channel_binding=require")})

    setup_env.prepare()

    url = setup_env.os.environ["HISTORY_DATABASE_URL"]
    assert url == "postgresql://u:p%40ss@127.0.0.1:5555/neondb?sslmode=disable"
    # Not Neon: left alone.
    assert neon_bridge.bridged_url("sqlite:///x.db") == "sqlite:///x.db"
    assert neon_bridge.bridged_url("postgresql://u:p@db.kantor/x") == "postgresql://u:p@db.kantor/x"


def _fake_proxy(answer: bytes):
    """A one-shot HTTP proxy on localhost: records the request, answers `answer`, then echoes."""
    import socket
    import threading

    server = socket.create_server(("127.0.0.1", 0))
    seen = {}

    def run():
        conn, _ = server.accept()
        data = b""
        while b"\r\n\r\n" not in data:
            data += conn.recv(4096)
        seen["request"] = data.decode()
        conn.sendall(answer)
        try:
            while chunk := conn.recv(4096):
                conn.sendall(chunk)
        finally:
            conn.close()
            server.close()

    threading.Thread(target=run, daemon=True).start()
    return server.getsockname()[1], seen


def test_open_tunnel_connects_through_the_https_proxy_and_stops_on_a_refusal(monkeypatch):
    from dataiku_spike import neon_bridge

    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)
    port, seen = _fake_proxy(b"HTTP/1.1 200 Connection established\r\n\r\n")
    monkeypatch.setenv("HTTPS_PROXY", f"http://user:rah%40sia@127.0.0.1:{port}")
    sock = neon_bridge.open_tunnel("ep-x.neon.tech", 443, timeout=5)
    sock.sendall(b"halo")
    assert sock.recv(4) == b"halo"
    sock.close()
    assert seen["request"].startswith("CONNECT ep-x.neon.tech:443 HTTP/1.1\r\n")
    assert "Proxy-Authorization: Basic dXNlcjpyYWhAc2lh" in seen["request"]  # user:rah@sia

    port, _ = _fake_proxy(b"HTTP/1.1 403 Forbidden\r\n\r\n")
    monkeypatch.setenv("HTTPS_PROXY", f"http://127.0.0.1:{port}")
    with pytest.raises(OSError, match="403"):
        neon_bridge.open_tunnel("ep-x.neon.tech", 5432, timeout=5)


def test_a_socks_proxy_or_a_no_proxy_host_is_not_used_for_the_tunnel(monkeypatch):
    from dataiku_spike import neon_bridge

    monkeypatch.setenv("HTTPS_PROXY", "socks5://127.0.0.1:1")
    assert neon_bridge._http_proxy("ep-x.neon.tech") is None
    monkeypatch.setenv("HTTPS_PROXY", "http://proxy:8080")
    monkeypatch.setenv("NO_PROXY", "localhost,.neon.tech")
    assert neon_bridge._http_proxy("ep-x.neon.tech") is None
    monkeypatch.setenv("NO_PROXY", "localhost")
    assert neon_bridge._http_proxy("ep-x.neon.tech").hostname == "proxy"


class _FakeContext:
    def __init__(self, cafile=None):
        self.cafile, self.extra = cafile, []

    def load_verify_locations(self, cadata=None):
        if isinstance(cadata, str) and "BEGIN" not in cadata:
            raise ssl_module().SSLError("bukan sertifikat")
        self.extra.append(type(cadata).__name__)


def ssl_module():
    import ssl
    return ssl


def test_the_bridge_trusts_a_company_bundle_or_certifis_plus_the_extra_certificates(monkeypatch, tmp_path):
    import certifi
    from dataiku_spike import neon_bridge

    monkeypatch.setattr(neon_bridge.ssl, "create_default_context", _FakeContext)
    for name in ("SSL_CERT_FILE", "REQUESTS_CA_BUNDLE", "CURL_CA_BUNDLE", neon_bridge.EXTRA_CA):
        monkeypatch.delenv(name, raising=False)
    assert neon_bridge.ssl_context().cafile == certifi.where()
    bundle = tmp_path / "bundle.pem"
    bundle.write_text("x")
    monkeypatch.setenv("REQUESTS_CA_BUNDLE", str(bundle))
    assert neon_bridge.ssl_context().cafile == str(bundle)

    # Bank Indonesia's certificate as a browser exports it: Base-64 (PEM) or binary (DER).
    (tmp_path / "bi.pem").write_text("-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----\n")
    (tmp_path / "bi.cer").write_bytes(b"\x30\x82\x01\x00")
    monkeypatch.setenv(neon_bridge.EXTRA_CA, neon_bridge.os.pathsep.join(
        [str(tmp_path / "bi.pem"), str(tmp_path / "bi.cer"), str(tmp_path / "hilang.crt")]))
    ctx = neon_bridge.ssl_context()  # a missing or broken file is reported, never fatal
    assert ctx.extra == ["str", "bytes"]


def test_prepare_hands_the_sertifikat_folder_to_the_bridge(monkeypatch, tmp_path):
    from dataiku_spike import neon_bridge

    monkeypatch.setattr(neon_bridge, "Bridge", lambda host: type("B", (), {"port": 5555})())
    monkeypatch.setattr(neon_bridge, "_bridges", {})
    monkeypatch.setattr(setup_env, "_extra_certificates", lambda: [str(tmp_path / "bi.cer")])
    for name in LOGIN_NAMES + (neon_bridge.EXTRA_CA,):
        monkeypatch.setenv(name, "")
    monkeypatch.setenv("HISTORY_DATABASE_URL", "postgresql://u:p@ep-x.neon.tech/db")
    monkeypatch.setattr(setup_env, "_done", False)
    monkeypatch.setattr(setup_env, "_dataiku_settings", lambda: {})

    setup_env.prepare()

    assert setup_env.os.environ[neon_bridge.EXTRA_CA] == str(tmp_path / "bi.cer")


def test_import_riwayat_adds_only_the_checks_dataiku_lacks(monkeypatch, tmp_path):
    import datetime

    from sqlalchemy import create_engine

    import check_history
    from dataiku_spike import import_riwayat

    def row(i, account):
        return {"id": f"id-{i}", "created_at": datetime.datetime(2026, 12, i, tzinfo=datetime.timezone.utc),
                "filename": f"lap{i}.docx", "file_kind": "docx", "checker_name": "Ivan", "publication": "sulni",
                "mode": "excel", "excel_files": "[]", "reference_files": "[]", "n_facts": i, "n_match": i,
                "n_mismatch": 0, "n_unverified": 0, "n_typos": 0, "n_charts": 0, "duration_s": 1.0,
                "tokens_in": 0, "tokens_out": 0, "result_gz": b"x", "account": account}

    render = create_engine(f"sqlite:///{(tmp_path / 'render.db').as_posix()}")
    check_history._metadata.create_all(render, tables=[check_history.checks, check_history.translation_checks])
    with render.begin() as conn:
        conn.execute(check_history.checks.insert(), [row(1, "DSta_DSSR"), row(2, None), row(3, "admin")])
    render.dispose()

    monkeypatch.setenv("HISTORY_DATABASE_URL", f"sqlite:///{(tmp_path / 'riwayat.db').as_posix()}")
    check_history.reset_engine()
    try:
        with check_history._get_engine().begin() as conn:
            conn.execute(check_history.checks.insert(), [row(2, None)])  # already on Dataiku

        first = import_riwayat.merge(tmp_path / "render.db")
        again = import_riwayat.merge(tmp_path / "render.db")

        with check_history._get_engine().connect() as conn:
            saved = {r.id: r.account for r in conn.execute(check_history.checks.select())}
    finally:
        check_history.reset_engine()
    assert first == {"checks": (2, 1), "translation_checks": (0, 0)}
    assert again == {"checks": (0, 3), "translation_checks": (0, 0)}
    assert saved == {"id-1": "DSta_DSSR", "id-2": None, "id-3": "admin"}
