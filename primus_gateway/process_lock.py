"""Local process lock; OS releases it when the process exits."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path
from .storage import ensure_private_directory
from . import paths


class LockBusy(RuntimeError):
    """Another local process owns the requested lock."""


@contextmanager
def process_lock(name, root=None):
    root = Path(root) if root is not None else paths.locks()
    ensure_private_directory(root)
    path = root / (hashlib.sha256(name.encode("utf-8")).hexdigest() + ".lock")
    with path.open("a+b") as handle:
        handle.seek(0, 2)
        if not handle.tell():
            handle.write(b"\0")
            handle.flush()
        handle.seek(0)
        try:
            if os.name == "nt":
                import msvcrt
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise LockBusy("another local instance already owns this lock") from None
        yield
