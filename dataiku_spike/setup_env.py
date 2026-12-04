"""Prepare the process before any app module is imported.

The app reads its configuration from environment variables at import time (llm_provider reads
LLM_PROVIDER and the keys when it is first imported), so this has to run first:

1. the repo root goes on sys.path: the app's modules import each other flat ("from copilot_chat
   import ..."), and in a Dataiku library the repo may sit one folder below the library root;
2. the Dataiku user secrets (Profile > Other credentials) become environment variables, so a key
   is never written into a notebook or a recipe;
3. the defaults for Dataiku: the Copilot Studio agent as the model, and the check history in a
   throwaway SQLite file in a temp folder (never next to the code, never Neon).
"""
import os
import sys
import tempfile
from pathlib import Path
from typing import Dict, List

ROOT = Path(__file__).resolve().parent.parent

# Secrets copied from the Dataiku user secrets into the environment when present.
SECRET_NAMES = (
    "COPILOT_DIRECTLINE_SECRET", "COPILOT_DIRECTLINE_URL", "COPILOT_TIMEOUT_S",
    "COPILOT_MAX_ATTEMPTS", "LLM_PROVIDER", "HISTORY_DATABASE_URL",
)

_done = False


def _dataiku_secrets() -> Dict[str, str]:
    """The current user's Dataiku secrets, {} outside Dataiku or when they cannot be read."""
    try:
        import dataiku  # only inside Dataiku
    except ImportError:
        return {}
    try:
        info = dataiku.api_client().get_auth_info(with_secrets=True)
    except Exception as exc:  # an old DSS, or a user without the right: say so, carry on
        print(f"[PERINGATAN] User secrets Dataiku tidak bisa dibaca: {exc}")
        return {}
    return {s.get("key"): s.get("value") for s in info.get("secrets", []) if s.get("key")}


def prepare() -> List[str]:
    """Set sys.path and the environment once. Returns the secret names it loaded (never values)."""
    global _done
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    if _done:
        return []
    loaded = []
    secrets = _dataiku_secrets()
    for name in SECRET_NAMES:
        value = (secrets.get(name) or "").strip()
        if value and not os.environ.get(name):
            os.environ[name] = value
            loaded.append(name)
    os.environ.setdefault("LLM_PROVIDER", "copilot")
    if not os.environ.get("HISTORY_DATABASE_URL"):
        history = Path(tempfile.gettempdir()) / "dqa_dataiku_history.db"
        os.environ["HISTORY_DATABASE_URL"] = f"sqlite:///{history.as_posix()}"
    _done = True
    return loaded
