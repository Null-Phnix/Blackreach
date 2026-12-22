"""What Blackreach writes about jobs, pages and memory, kept for the user who runs it.

Earlier versions left these files readable for every user of the machine, so
one that exists is closed too. A file or folder of another user is used as it
is, and the log says so.
"""

import logging
import os
import stat
from pathlib import Path
from typing import Union

logger = logging.getLogger(__name__)

_Path = Union[str, Path]


def _close_to_others(path: _Path, mode: int) -> None:
    """Take the access of other users away from a path that exists."""
    try:
        if stat.S_IMODE(os.stat(path).st_mode) & 0o077:
            os.chmod(path, mode)
    except FileNotFoundError:
        return
    except OSError as exc:
        logger.warning(
            "Other users of this machine may read %s, and its permissions could not be changed (%s)",
            path, type(exc).__name__,
        )


def private_folder(path: _Path) -> None:
    """Make a folder of Blackreach's own that only its owner can open, also when it exists."""
    os.makedirs(path, mode=0o700, exist_ok=True)
    _close_to_others(path, 0o700)


def private_database(path: _Path) -> None:
    """Let only the owner read a SQLite database. Call it before the database is opened.

    SQLite gives the files it makes beside a database the permissions of the database.
    """
    if str(path) == ":memory:":
        return
    if not os.path.exists(path):
        os.close(os.open(path, os.O_RDWR | os.O_CREAT, 0o600))
    for name in (path, f"{path}-wal", f"{path}-shm", f"{path}-journal"):
        _close_to_others(name, 0o600)


def write_private(path: _Path, data: Union[bytes, str]) -> None:
    """Write a file that only its owner can read, also when it exists."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(descriptor, "wb") as stream:
        if stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077:
            os.fchmod(descriptor, 0o600)
        stream.write(data)
