"""What Blackreach writes about jobs, pages and memory, kept for the user who runs it.

Earlier versions left these files readable for every user of the machine, so
one that exists is closed too. Each path is opened first, without following a
link, and judged and changed through that open file, so nothing else can
stand in its place between the look and the change.

Nothing is written where it would not be private: in a file or folder of
another user, behind a link, in a folder where others can swap names, or
where the access rights cannot be changed. NotPrivateError says which.

A file system that keeps no access rights at all, such as exFAT or some
network shares, is found out by a trial: a new file made for its owner alone
shows rights for others there. Then the log says so once and the work goes on.
"""

import logging
import os
import secrets
import stat
from pathlib import Path
from typing import Union

logger = logging.getLogger(__name__)

_Path = Union[str, Path]
# Windows has no owner and no access rights of this kind. There the files are made and written, and no more.
_HAS_RIGHTS = os.name == "posix"
_said_no_modes = False
_said_open_data_folder = False


class NotPrivateError(OSError):
    """A place for private data cannot be made private, so nothing is written there."""


def _keeps_modes(folder: _Path) -> bool:
    """Whether the file system of ``folder`` keeps access rights: a new file made for its owner alone has them."""
    trial = os.path.join(folder, f".blackreach-rights-{secrets.token_hex(6)}")
    descriptor = os.open(trial, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    try:
        return not stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077
    finally:
        os.close(descriptor)
        os.unlink(trial)


def _close_open_file(descriptor: int, path: _Path, mode: int, folder: _Path) -> None:
    """Judge the owner of an open file or folder, and take the access of other users away from it.

    ``folder`` is where a trial file may be made to find out why that did not work.
    """
    global _said_no_modes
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
    if not stat.S_IMODE(os.fstat(descriptor).st_mode) & 0o077:
        return
    try:
        keeps_modes = _keeps_modes(folder)
    except OSError:
        keeps_modes = True  # Not found out, so not assumed.
    if keeps_modes:
        raise NotPrivateError(
            f"Other users can read {path}, and its access rights could not be changed, so nothing is stored there"
        )
    if not _said_no_modes:
        _said_no_modes = True
        logger.warning(
            "The file system of %s keeps no access rights, so other users of this machine may read "
            "what Blackreach stores there", path,
        )


def _refuse_shared_folder(folder: _Path) -> None:
    """Raise NotPrivateError for a folder where another user can put a file in the place of one of ours.

    That is a folder of another user, and one that everybody, or a group
    which is not the user's own, may write to without the sticky bit. A folder
    for the user's own group, as a umask of 002 makes it, is fine.
    """
    info = os.stat(folder)
    mode = info.st_mode
    own_group = os.getegid()  # The group this process runs as, also for a user that no password file lists.
    # With the sticky bit, as on /tmp, nobody can rename or remove a file of another user.
    others_may_write = mode & stat.S_IWOTH or (mode & stat.S_IWGRP and info.st_gid != own_group)
    of_another_user = info.st_uid not in (0, os.geteuid())
    shared = (of_another_user or others_may_write) and not mode & stat.S_ISVTX
    if shared:
        raise NotPrivateError(
            f"Other users can replace files in {folder}, so Blackreach stores nothing private there. "
            "Use a folder that only you can write to"
        )


def _close_file(path: _Path, has_to_exist: bool) -> None:
    """Close a regular file to other users. Raises NotPrivateError for a link, another kind, or a file that is gone."""
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except FileNotFoundError as exc:
        if has_to_exist:
            raise NotPrivateError(f"{path} was removed while Blackreach opened it, so it is not used") from exc
        return
    except OSError as exc:
        raise NotPrivateError(f"{path} is a link or cannot be opened ({type(exc).__name__}), so it is not used") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise NotPrivateError(f"{path} is not a file, so it is not used")
        _close_open_file(descriptor, path, 0o600, os.path.dirname(os.path.abspath(path)))
    finally:
        os.close(descriptor)


def private_folder(path: _Path) -> None:
    """Make a folder of Blackreach's own that only its owner can open, also when it exists.

    Never through a link: what a link leads to is not the folder that was
    meant, and its rights are not Blackreach's to change.
    """
    os.makedirs(path, mode=0o700, exist_ok=True)
    if not _HAS_RIGHTS:
        return
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise NotPrivateError(f"{path} is a link or no folder ({type(exc).__name__}), so it is not used") from exc
    try:
        _close_open_file(descriptor, path, 0o700, path)
    finally:
        os.close(descriptor)


def user_data_folder(path: _Path) -> None:
    """Make the user's own data folder private. It alone may be a link, to keep the data on another disk.

    The folder a link leads to is used as it is: it must be the user's, its
    rights are not changed, and the log says once when others can open it.
    """
    global _said_open_data_folder
    if not os.path.islink(path):
        private_folder(path)
        return
    info = os.stat(path)
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid():
        raise NotPrivateError(f"{path} leads to no folder of your own, so it is not used")
    if stat.S_IMODE(info.st_mode) & 0o077 and not _said_open_data_folder:
        _said_open_data_folder = True
        logger.warning(
            "%s is a link to a folder that other users can open. Blackreach does not change the rights of "
            "that folder: close it yourself with chmod 700", path,
        )


def private_database(path: _Path) -> None:
    """Let only the owner read a SQLite database. Call it before the database is opened.

    SQLite opens the database and the files beside it by their names, so the
    folder has to be one where nobody else can change what a name leads to.
    SQLite gives the files it makes the permissions of the database. Raises
    NotPrivateError for such a folder, and when the database or a file beside
    it is a link, no file, another user's, or gone during the check.
    """
    if str(path) == ":memory:" or not _HAS_RIGHTS:
        return
    _refuse_shared_folder(os.path.dirname(os.path.abspath(path)))
    try:
        os.close(os.open(path, os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600))
    except FileExistsError:
        pass
    _close_file(path, has_to_exist=True)
    for name in (f"{path}-wal", f"{path}-shm", f"{path}-journal"):
        _close_file(name, has_to_exist=False)


def _refuse_foreign_destination(path: Path) -> None:
    """Raise NotPrivateError when what stands at ``path`` is not a file of the user's own. It stays as it is."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise NotPrivateError(f"{path} is a link or no file, so it is not replaced")
    if info.st_uid != os.geteuid():
        raise NotPrivateError(f"{path} belongs to another user, so it is not replaced")


def write_private(path: _Path, data: Union[bytes, str]) -> None:
    """Put ``data`` at ``path`` in a new file that only its owner can read.

    What stands there must be a file of the user's own, or nothing, in a
    folder where nobody else can change that. The file is written beside the
    place and moved there in one step. A failure leaves what was there, and a
    reader who had the old file open never sees the new content.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    path = Path(path)
    folder = path.parent
    if _HAS_RIGHTS:
        _refuse_shared_folder(folder)
        _refuse_foreign_destination(path)
    beside = path.with_name(f".{path.name}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if _HAS_RIGHTS:
                _close_open_file(descriptor, path, 0o600, folder)
            stream.write(data)
        os.replace(beside, path)
    except BaseException:
        Path(beside).unlink(missing_ok=True)
        raise
