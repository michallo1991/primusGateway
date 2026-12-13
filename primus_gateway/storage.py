"""Private local storage helpers for journals and OAuth tokens."""
import os
from pathlib import Path
import stat


def ensure_private_directory(directory):
    directory = Path(directory).resolve()
    missing = []
    current = directory
    while not current.exists():
        missing.append(current)
        parent = current.parent
        if parent == current:
            break
        current = parent
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    if os.name != "nt":
        # Restrict only directories created by this call. Never chmod a shared
        # existing parent such as /tmp or a user-selected common data folder.
        for created in missing:
            os.chmod(created, 0o700)
        if stat.S_IMODE(directory.stat().st_mode) & 0o077:
            raise PermissionError("storage directory is accessible to group or other users")


def ensure_private_file(path):
    path = Path(path).resolve()
    ensure_private_directory(path.parent)
    if path.exists() and not path.is_file():
        raise ValueError("private storage target must be a regular file")
    if os.name != "nt" and path.exists():
        os.chmod(path, 0o600)
    return path
