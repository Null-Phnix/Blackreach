"""What Blackreach writes about jobs, pages and memory, kept for the user who runs it.

Earlier versions left these files readable for every user of the machine, so
one that exists is closed too. Each path is opened first, without following a
link, and judged and changed through that open file, so nothing else can
stand in its place between the look and the change.

A file or folder of another user stops the work: what would be written there
is not private. A file system that keeps no modes, such as exFAT or some
network shares, does not: the log says so once and the work goes on.
"""

import logging
import os
import secrets
import stat
from pathlib import Path
from typing import Union

logger = logging.getLogger(__name__)

_Path = Union[str, Path]
_said_no_modes = False


class NotPrivateError(OSError):
    """A place for private data cannot be made private, so nothing is written there."""


def _say_once_that_modes_are_not_kept(path: _Path) -> None:
    global _said_no_modes
    if not _said_no_modes:
        _said_no_modes = True
        logger.warning(
            "The file system of %s keeps no access rights, so other users of this machine may read "
            "what Blackreach stores there", path,
        )


def _close_open_file(descriptor: int, path: _Path, mode: int) -> None:
    """Judge the owner of an open file or folder, and take the access of other users away from it."""
    info = os.fstat(descriptor)
    if info.st_uid != os.geteuid():
        raise NotPrivateError(
            f"{path} belongs to another user, so what Blackreach stores there would not be private. "
            "Give Blackreach a path of your own"
        )
    if not stat.S_IMODE(info.st_mode) & 0o077:
        return
    try:
        os.fchmod(descriptor, mode)
    except OSError:
        pass  # Judged by the mode that is there afterwards.
    if stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077:
        _say_once_that_modes_are_not_kept(path)


def _close_file(path: _Path) -> None:
    """Close a regular file that exists to other users. Raises NotPrivateError for a link or another kind."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise NotPrivateError(f"{path} is a link or cannot be opened ({type(exc).__name__}), so it is not used") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise NotPrivateError(f"{path} is not a file, so it is not used")
        _close_open_file(descriptor, path, 0o600)
    finally:
        os.close(descriptor)


def private_folder(path: _Path) -> None:
    """Make a folder of Blackreach's own that only its owner can open, also when it exists.

    A link to a folder is followed: a user may keep the data on another disk.
    The folder it leads to is judged like any other.
    """
    os.makedirs(path, mode=0o700, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        _close_open_file(descriptor, path, 0o700)
    finally:
        os.close(descriptor)


def private_database(path: _Path) -> None:
    """Let only the owner read a SQLite database. Call it before the database is opened.

    SQLite gives the files it makes beside a database the permissions of the
    database. Raises NotPrivateError when the database or a file beside it is
    a link, no file, or another user's.
    """
    if str(path) == ":memory:":
        return
    try:
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    except FileExistsError:
        pass
    for name in (path, f"{path}-wal", f"{path}-shm", f"{path}-journal"):
        _close_file(name)


def write_private(path: _Path, data: Union[bytes, str]) -> None:
    """Put ``data`` at ``path`` in a new file that only its owner can read.

    The file is written beside the place and moved there in one step. A
    failure leaves what was there, and a reader who had the old file open
    never sees the new content. A link at the place is replaced, not followed.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    path = Path(path)
    beside = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            _close_open_file(descriptor, path, 0o600)
            stream.write(data)
        os.replace(beside, path)
    except BaseException:
        Path(beside).unlink(missing_ok=True)
        raise
