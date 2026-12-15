"""Can this Dataiku server run the checker? Short checks, each printed as one line.

    from dataiku_spike.connection_test import main
    main()                    # packages, Direct Line reachable, the app imports, the Riwayat opens
    main(kirim_pesan=True)    # also one tiny message to the model of LLM_PROVIDER (costs a little)

Nothing from any document is sent: the Direct Line check only opens an empty conversation, and the
Riwayat check only counts its rows.
"""
import importlib
import os
import platform
import re
import time
import traceback

from dataiku_spike.setup_env import prepare

# Import name -> pip name, for the message when one is missing.
PACKAGES = {
    "fastapi": "fastapi", "langchain_core": "langchain-core", "langchain": "langchain",
    "langchain_openai": "langchain-openai", "langchain_google_genai": "langchain-google-genai",
    "langchain_groq": "langchain-groq",
    "pydantic": "pydantic", "httpx": "httpx", "openpyxl": "openpyxl", "xlrd": "xlrd",
    "pypdf": "pypdf", "pypdfium2": "pypdfium2", "PIL": "Pillow", "phunspell": "phunspell",
    "yaml": "PyYAML", "sqlalchemy": "SQLAlchemy", "multipart": "python-multipart",
    "a2wsgi": "a2wsgi",  # the webapp only
    "flask": "flask",  # the webapp backend (Dataiku runs it with the code env's Flask)
    "websockets": "websockets",  # Riwayat on Neon over port 443 (comes with uvicorn[standard])
}
PROXY_VARS = ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy",
              "NO_PROXY", "no_proxy")


def _masked(url: str) -> str:
    """A proxy URL without any user:password in it."""
    return re.sub(r"//[^/@]*@", "//***@", url)


def proxy_line() -> None:
    found = [f"{n}={_masked(os.environ[n])}" for n in PROXY_VARS if os.environ.get(n)]
    print("Proxy: " + ("; ".join(found) if found else "(tidak ada)"))
    if any(os.environ.get(n, "").lower().startswith("socks") for n in PROXY_VARS):
        try:
            importlib.import_module("socksio")
        except ImportError:
            print("  Ada proxy SOCKS: tambahkan package socksio ke code env")


def _line(ok: bool, label: str, detail: str = "") -> bool:
    print(f"[{'OK' if ok else 'GAGAL'}] {label}" + (f": {detail}" if detail else ""))
    return ok


def check_packages() -> bool:
    missing = []
    for module, pip_name in PACKAGES.items():
        try:
            importlib.import_module(module)
        except Exception:
            missing.append(pip_name)
    if missing:
        return _line(False, "Package", "belum ada di code env: " + ", ".join(missing))
    return _line(True, "Package", f"semua {len(PACKAGES)} ada (Python {platform.python_version()})")


def check_directline() -> bool:
    import httpx
    if os.environ.get("LLM_PROVIDER", "copilot").lower() != "copilot":
        return _line(True, "Direct Line", "dilewati, provider bukan copilot (cek dengan kirim_pesan=True)")
    secret = os.environ.get("COPILOT_DIRECTLINE_SECRET", "")
    if not secret:
        return _line(False, "Direct Line", "COPILOT_DIRECTLINE_SECRET belum ada di user secrets "
                                           "(Profile > Other credentials)")
    base = os.environ.get("COPILOT_DIRECTLINE_URL", "https://directline.botframework.com")
    proxy = os.environ.get("HTTPS_PROXY") or os.environ.get("https_proxy")
    via = f" lewat proxy {proxy}" if proxy else " tanpa proxy"
    started = time.monotonic()
    try:
        r = httpx.post(f"{base}/v3/directline/conversations",
                       headers={"Authorization": f"Bearer {secret}"}, timeout=30)
    except Exception as exc:
        return _line(False, "Direct Line", f"tidak terjangkau{via} ({type(exc).__name__}: {exc}). "
                                           "Tanyakan ke admin: proxy, atau whitelist "
                                           "directline.botframework.com:443")
    ms = int((time.monotonic() - started) * 1000)
    if r.status_code in (200, 201) and "conversationId" in r.text:
        return _line(True, "Direct Line", f"terjangkau{via}, {ms} ms")
    if r.status_code in (401, 403):
        return _line(False, "Direct Line", f"terjangkau, tetapi secret ditolak ({r.status_code})")
    return _line(False, "Direct Line", f"status {r.status_code}: {r.text[:150]}")


def check_app_import() -> bool:
    try:
        importlib.import_module("main")
    except Exception as exc:
        tail = traceback.format_exc().strip().splitlines()[-4:]
        return _line(False, "Import aplikasi", f"{type(exc).__name__}: {exc}\n    " + "\n    ".join(tail))
    return _line(True, "Import aplikasi", "main.py dan semua modulnya ter-import")


def check_agent_reply() -> bool:
    try:
        from llm_provider import get_llm
        started = time.monotonic()
        reply = get_llm(temperature=0.0).invoke("Balas hanya dengan satu kata: OK")
        text = str(getattr(reply, "content", reply)).strip()
    except Exception as exc:
        return _line(False, "Balasan model", f"{type(exc).__name__}: {exc}")
    return _line(True, "Balasan model", f"{text[:60]!r} dalam {time.monotonic() - started:.0f} s")


def check_riwayat() -> bool:
    """Where the Riwayat is kept, and that it opens: a read only (a row count), nothing is written."""
    try:
        from sqlalchemy import func, select

        import check_history
        url = check_history.database_url()
        where = ("Neon lewat WebSocket port 443, bersama Render" if "@127.0.0.1:" in url
                 else "SQLite di server Dataiku, terpisah dari Render" if url.startswith("sqlite")
                 else "Postgres")
        with check_history._get_engine().connect() as conn:
            rows = conn.execute(select(func.count()).select_from(check_history.checks)).scalar()
    except Exception as exc:
        return _line(False, "Riwayat", f"{type(exc).__name__}: {str(exc)[:200]}")
    return _line(True, "Riwayat", f"{where}, {rows} pemeriksaan tersimpan")


def main(kirim_pesan: bool = False) -> bool:
    loaded = prepare()
    print(f"Setting dari Dataiku: {', '.join(loaded) or '(tidak ada)'}; "
          f"LLM_PROVIDER={os.environ.get('LLM_PROVIDER')}")
    proxy_line()
    results = [check_packages(), check_directline(), check_app_import()]
    if results[-1]:
        results.append(check_riwayat())
    if kirim_pesan and all(results):
        results.append(check_agent_reply())
    ok = all(results)
    print("SIAP: lanjut ke run.main()" if ok else "BELUM SIAP: kirim baris [GAGAL] di atas")
    return ok


if __name__ == "__main__":
    main()
