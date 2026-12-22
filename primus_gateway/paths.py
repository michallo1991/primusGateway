"""Private local storage locations for Primus Gateway.

The default directory is ``~/.primus-gateway``. Existing installations that
only have the historical ``~/.universal-gateway`` directory continue to use
it until the new directory exists. ``PRIMUS_GATEWAY_HOME`` overrides both.
"""
from __future__ import annotations

import os
from pathlib import Path

ENV_HOME = "PRIMUS_GATEWAY_HOME"
DEFAULT_DIR = ".primus-gateway"
LEGACY_DIR = ".universal-gateway"


def home() -> Path:
    """Return the active private data directory without creating it."""
    override = os.environ.get(ENV_HOME, "").strip()
    if override:
        return Path(override).expanduser()
    current = Path.home() / DEFAULT_DIR
    legacy = Path.home() / LEGACY_DIR
    if not current.exists() and legacy.exists():
        return legacy
    return current


def database() -> Path:
    return home() / "rpc.sqlite3"


def token_file(sheets: bool = False) -> Path:
    return home() / ("token-sheets.json" if sheets else "token.json")


def locks() -> Path:
    return home() / "locks"


def desktop() -> Path:
    return home() / "desktop"
