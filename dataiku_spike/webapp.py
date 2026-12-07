"""The whole web app as a Dataiku Standard webapp.

A Standard webapp's Python backend is a Flask app Dataiku creates and names `app`. In DSS 14 that
Flask app also serves the webapp's own page at / (the HTML and JS tabs) with Dataiku's assets
under /static/ and /html_app/. The checker is a FastAPI app (main.app); rather than port its 40
endpoints to Flask, it is mounted under its own prefix, /app/, through a2wsgi, and every other
path stays Dataiku's. The backend tab holds two lines:

    from dataiku_spike.webapp import mount
    mount(app)

and the JS tab sends the browser from Dataiku's page to the checker's:

    window.location.replace(typeof getWebAppBackendUrl === 'function'
                            ? getWebAppBackendUrl('/app/') : 'app/');

The checker's page calls its API with relative paths ("api/verify-paired-stream"), so they
resolve under /web-apps-backends/<project>/<id>/app/ and reach FastAPI as /api/...
"""
import re
from typing import Callable, Optional

from dataiku_spike.setup_env import prepare

PREFIX = "/app"
_SLASHES = re.compile(r"^/{2,}")


def dispatcher(flask_wsgi: Callable, asgi_wsgi: Callable, prefix: str = PREFIX) -> Callable:
    """A WSGI app: paths under `prefix` go to FastAPI with the prefix taken off, all others to
    Flask untouched. A doubled leading slash ("//app/", from getWebAppBackendUrl on a base that
    already ends in one) is folded to one first."""

    def app(environ, start_response):
        path = _SLASHES.sub("/", environ.get("PATH_INFO") or "/")
        if path == prefix:
            # The page's relative API paths need the trailing slash: ".../app" would send them
            # to ".../api/..." beside it, past this prefix.
            start_response("301 Moved Permanently", [("Location", prefix.lstrip("/") + "/")])
            return [b""]
        if path.startswith(prefix + "/"):
            environ["PATH_INFO"] = path[len(prefix):] or "/"
            return asgi_wsgi(environ, start_response)
        return flask_wsgi(environ, start_response)

    return app


def mount(flask_app, riwayat_folder: Optional[str] = "riwayat"):
    """Serve the checker under /app/ of `flask_app` (the webapp backend's `app`). The history and
    the team settings are kept in `riwayat_folder`, a managed folder on the server's filesystem;
    None keeps them in a temp file that a backend restart loses."""
    loaded = prepare(history_folder=riwayat_folder)
    print(f"[dqa] setting dari Dataiku: {', '.join(loaded) or '(tidak ada)'}")
    from a2wsgi import ASGIMiddleware

    import main
    flask_app.wsgi_app = dispatcher(flask_app.wsgi_app, ASGIMiddleware(main.app))
    print(f"[dqa] pemeriksa terpasang di {PREFIX}/")
    return flask_app
