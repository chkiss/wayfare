"""Writing state files safely.

The web app's threads and the CLI share one state directory. A file is always
replaced whole, so a reader never sees half of one, and a change that reads a
file first holds a lock that works across processes.
"""

from __future__ import annotations

import fcntl
import os
import re
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .config import get_config


def write_private(path: Path, payload: str | bytes) -> None:
    """Replace a file in one step, readable by its owner only."""
    if isinstance(payload, str):
        payload = payload.encode("utf-8")
    # mkstemp creates the file with mode 0600.
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(payload)
        os.replace(temporary, path)
    except BaseException:
        Path(temporary).unlink(missing_ok=True)
        raise


def append_private(path: Path, line: str) -> None:
    """Add one line to a log, creating it readable by its owner only."""
    descriptor = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        handle.write(line + "\n")


@contextmanager
def locked(name: str):
    """Hold the named lock, against other threads and other processes alike."""
    directory = get_config().state_dir / "locks"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    path = directory / (re.sub(r"[^A-Za-z0-9_-]", "_", name)[:100] + ".lock")
    descriptor = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)
