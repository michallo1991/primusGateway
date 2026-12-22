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
    if not path.exists():
        # Create the file ourselves with mode 0600; relying on the process
        # umask after Path.write_text() created it as 0644 on Linux was the
        # cause of the public token-permission regression.
        try:
            descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            if not path.is_file():
                raise ValueError("private storage target must be a regular file") from None
        else:
            os.close(descriptor)
    if os.name != "nt":
        os.chmod(path, 0o600)
        if stat.S_IMODE(path.stat().st_mode) & 0o077:
            raise PermissionError("private storage file is accessible to group or other users")
    return path
