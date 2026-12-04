"""The whole web app as a Dataiku Standard webapp.

A Standard webapp's Python backend is a Flask app Dataiku creates and names `app`. The checker is
a FastAPI app (main.app); rather than port its 40 endpoints to Flask, every request Flask has no
route for is handed to FastAPI through a2wsgi. The backend tab holds two lines:

    from dataiku_spike.webapp import mount
    mount(app)

and the JS tab one, which loads the app's own page from the backend:

    window.location.replace(getWebAppBackendUrl('/'));

The page calls its API with relative paths ("api/verify-paired-stream"), so they resolve under
the backend's long URL (/web-apps-backends/<project>/<id>/).
"""
import re
from typing import Callable, Optional

from dataiku_spike.setup_env import prepare

_SLASHES = re.compile(r"^/{2,}")


def dispatcher(flask_wsgi: Callable, url_map, asgi_wsgi: Callable) -> Callable:
    """A WSGI app: the paths Flask has a route for go to Flask, everything else to FastAPI.

    Flask's built-in /static route is not counted: the checker's page is FastAPI's. A doubled
    leading slash ("//api/x", from getWebAppBackendUrl('/') on a prefix that already ends in one)
    is folded to one, or FastAPI would not find the route.
    """
    from werkzeug.exceptions import HTTPException

    def app(environ, start_response):
        environ["PATH_INFO"] = _SLASHES.sub("/", environ.get("PATH_INFO") or "/")
        try:
            endpoint, _ = url_map.bind_to_environ(environ).match()
        except HTTPException:
            endpoint = None
        if endpoint and endpoint != "static":
            return flask_wsgi(environ, start_response)
        return asgi_wsgi(environ, start_response)

    return app


def mount(flask_app, riwayat_folder: Optional[str] = "riwayat"):
    """Serve the checker from `flask_app` (the webapp backend's `app`). The history and the team
    settings are kept in `riwayat_folder`, a managed folder on the server's filesystem; None keeps
    them in a temp file that a backend restart loses."""
    loaded = prepare(history_folder=riwayat_folder)
    print(f"[dqa] setting dari Dataiku: {', '.join(loaded) or '(tidak ada)'}")
    from a2wsgi import ASGIMiddleware

    import main
    flask_app.wsgi_app = dispatcher(flask_app.wsgi_app, flask_app.url_map, ASGIMiddleware(main.app))
    return flask_app
