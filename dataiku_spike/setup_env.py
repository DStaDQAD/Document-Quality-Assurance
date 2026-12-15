"""Prepare the process before any app module is imported.

The app reads its configuration from environment variables at import time (llm_provider reads
LLM_PROVIDER and the keys when it is first imported), so this has to run first:

1. the repo root goes on sys.path: the app's modules import each other flat ("from copilot_chat
   import ..."), and in a Dataiku library the repo may sit one folder below the library root;
2. the Dataiku user secrets (Profile > Other credentials) become environment variables, and,
   for what they lack, the project variables (a webapp backend cannot ask for a secret the way a
   notebook can with getpass), so a key is never written into a notebook or a webapp;
3. the defaults for Dataiku: the Copilot Studio agent as the model, the app's own login box only
   when APP_USERNAME and APP_PASSWORD are set in Dataiku (otherwise Dataiku's project permissions
   alone decide who opens the app), and the check history (Riwayat and Pengaturan
   share it) in a SQLite file: in a managed folder when one is named, so it outlives a restart,
   otherwise in a temp folder. With HISTORY_DATABASE_URL set to the Neon database Render uses,
   Dataiku and Render share one Riwayat: the BI proxy blocks Postgres's port 5432, so the
   connection goes over Neon's WebSocket on port 443 (neon_bridge.py).
"""
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Dict, List, Optional

from dataiku_spike.neon_bridge import EXTRA_CA, bridged_url, is_neon

ROOT = Path(__file__).resolve().parent.parent

# Settings copied from Dataiku into the environment: every name written like an environment variable
# (upper case, digits, "_"), the same names Render uses: LLM_PROVIDER and the provider's key and
# model (COPILOT_DIRECTLINE_SECRET, OPENSCALE_API_KEY, GOOGLE_API_KEY, OPENAI_API_KEY, ...), the login
# (APP_USERNAME, APP_PASSWORD, APP_USERS), AI_REVIEW, HISTORY_DATABASE_URL. A variable the process
# already has (PATH, the proxy) is never overwritten.
SETTING_NAME = re.compile(r"^[A-Z][A-Z0-9_]*$")
HISTORY_FILE = "riwayat.db"

_done = False


def _dataiku_settings() -> Dict[str, str]:
    """The user's Dataiku secrets, then the project variables for names the secrets lack; {}
    outside Dataiku."""
    try:
        import dataiku  # only inside Dataiku
    except ImportError:
        return {}
    found: Dict[str, str] = {}
    try:
        info = dataiku.api_client().get_auth_info(with_secrets=True)
        found.update({s.get("key"): s.get("value") for s in info.get("secrets", []) if s.get("key")})
    except Exception as exc:  # an old DSS, or a user without the right: say so, carry on
        print(f"[PERINGATAN] User secrets Dataiku tidak bisa dibaca: {exc}")
    try:
        variables = dataiku.get_custom_variables()
        for name, value in variables.items():
            if SETTING_NAME.match(str(name)) and not found.get(name) and value not in (None, ""):
                found[name] = str(value)
    except Exception as exc:
        print(f"[PERINGATAN] Project variables tidak bisa dibaca: {exc}")
    return found


def _history_url(history_folder: Optional[str]) -> str:
    if history_folder:
        import dataiku
        path = Path(dataiku.Folder(history_folder).get_path()) / HISTORY_FILE
    else:
        path = Path(tempfile.gettempdir()) / "dqa_dataiku_history.db"
    return f"sqlite:///{path.as_posix()}"


CA_FOLDER = "sertifikat"
CA_SUFFIXES = (".pem", ".crt", ".cer")


def _extra_certificates() -> List[str]:
    """The certificate files in the project's managed folder `sertifikat` (Bank Indonesia's proxy
    certificate, for the Riwayat on Neon); [] outside Dataiku or without that folder."""
    try:
        import dataiku
        folder = Path(dataiku.Folder(CA_FOLDER).get_path())
    except Exception:
        return []
    return sorted(str(p) for p in folder.rglob("*") if p.suffix.lower() in CA_SUFFIXES and p.is_file())


def prepare(history_folder: Optional[str] = None) -> List[str]:
    """Set sys.path and the environment once. Returns the setting names it loaded (never values).

    `history_folder`: a managed folder on the server's filesystem to keep the history database in.
    """
    global _done
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if _done:
        return []
    loaded = []
    settings = _dataiku_settings()
    for name in sorted(settings):
        value = str(settings[name] or "").strip()
        if SETTING_NAME.match(name) and value and not os.environ.get(name):
            os.environ[name] = value
            loaded.append(name)
    os.environ.setdefault("LLM_PROVIDER", "copilot")
    # Riwayat > Impor for the main account: Render's exported history comes in here.
    os.environ.setdefault("HISTORY_IMPORT", "1")
    # No login unless Dataiku set one. Empty, not unset: load_dotenv() in the app never overrides
    # a variable that exists.
    for name in ("APP_USERNAME", "APP_PASSWORD"):
        if name not in loaded:
            os.environ[name] = ""
    url = os.environ.get("HISTORY_DATABASE_URL", "").strip()
    if not url:
        os.environ["HISTORY_DATABASE_URL"] = _history_url(history_folder)
    elif is_neon(url):
        certificates = _extra_certificates()
        if certificates:
            os.environ[EXTRA_CA] = os.pathsep.join(certificates)
            print(f"[dqa] sertifikat tambahan: {', '.join(Path(c).name for c in certificates)}")
        os.environ["HISTORY_DATABASE_URL"] = bridged_url(url)
    _done = True
    return loaded
