"""Read-only local installation diagnostics for ``--diagnose``."""
from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import sys
from pathlib import Path

from . import VERSION_LABEL, __version__, paths


def _available(module: str) -> bool:
    try:
        return importlib.util.find_spec(module) is not None
    except (ImportError, ValueError):
        return False


def diagnose() -> dict:
    """Return a JSON-serializable snapshot of the local installation.

    The check is read-only: it never opens the journal, contacts Google or
    creates private storage directories.
    """
    data_home = paths.home()
    git = shutil.which("git")
    optional = {
        "google_docs": all(_available(name) for name in (
            "google.auth", "google_auth_oauthlib", "requests")),
        "google_sheets": _available("google.auth") and _available("requests"),
        "keyring": _available("keyring"),
        "tkinter": _available("tkinter"),
    }
    return {
        "version": __version__,
        "version_label": VERSION_LABEL,
        "python": {
            "version": platform.python_version(),
            "supported": sys.version_info >= (3, 10),
            "executable": sys.executable,
        },
        "platform": platform.platform(),
        "package_path": str(Path(__file__).resolve().parent),
        "optional": optional,
        "git": {
            "available": bool(git),
            "path": git,
        },
        "storage": {
            "home": str(data_home),
            "exists": data_home.exists(),
            "env_override": bool(os.environ.get(paths.ENV_HOME, "").strip()),
            "legacy_default": data_home.name == paths.LEGACY_DIR,
        },
    }


def ready(report: dict) -> bool:
    return bool(report["python"]["supported"])
