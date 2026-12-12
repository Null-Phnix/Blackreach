"""Nonblocking local ownership of one saved browser session."""

import errno
import os
import stat
from contextlib import contextmanager
from pathlib import Path


class CheckpointBusyError(RuntimeError):
    """Another caller is already acting on this session."""


class CheckpointChangedError(RuntimeError):
    """The saved revision moved during execution, so finalization must not replace it."""


class CheckpointLockError(RuntimeError):
    """The process could not establish exclusive ownership."""


def _acquire(descriptor: int) -> None:
    if os.name == "posix":
        import fcntl

        fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
    elif os.name == "nt":
        import msvcrt

        msvcrt.locking(descriptor, msvcrt.LK_NBLCK, 1)
    else:
        raise CheckpointLockError("This platform has no supported resume lock.")


@contextmanager
def file_claim(database: Path, session_id: int):
    """Hold an OS lock across the browser work without holding a SQLite write lock.

    Keep the empty marker in place. Removing a locked file would allow a second
    caller to create another inode and acquire a different lock for the same job.
    Process exit releases the actual lock, including after abrupt termination.
    """
    if type(session_id) is not int or not 0 < session_id < 2**63:
        raise CheckpointLockError("The session ID must be a positive SQLite integer.")
    directory = database.parent / f".{database.name}.resume-locks"
    fd = None
    try:
        try:
            directory.mkdir(mode=0o700, exist_ok=True)
            if not stat.S_ISDIR(directory.lstat().st_mode):
                raise CheckpointLockError("The session lock directory is unavailable.")
            flags = (
                os.O_RDWR | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
            )
            fd = os.open(directory / f"{session_id}.lock", flags, 0o600)
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
                raise CheckpointLockError("The session lock file is unavailable.")
            try:
                _acquire(fd)
            except OSError as exc:
                if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                    raise CheckpointBusyError("Another caller is resuming this session.") from None
                raise
        except OSError as exc:
            raise CheckpointLockError("Cannot acquire the session lock.") from exc
        yield
    finally:
        if fd is not None:
            os.close(fd)
