"""What Blackreach writes about jobs, pages and memory, kept for the user who runs it.

Earlier versions left these files readable for every user of the machine, so
one that exists is closed too. Each path is opened first, without following a
link, and judged and changed through that open file, so nothing else can
stand in its place between the look and the change.

Nothing is written where it would not be private: in a file or folder of
another user, behind a link, in a folder where others can change names, or
where the access rights cannot be changed. NotPrivateError says which.
trusted_folder() is the one rule for "a folder where others can change names".

A file system that keeps no access rights at all, such as exFAT or some
network shares, is found out by a trial: a new file made for its owner alone
shows rights for others there. Then the log says so once and the work goes on.
"""

import logging
import os
import secrets
import shlex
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


def _is_link(path: _Path) -> bool:
    """A symbolic link, or on Windows a junction. Asked on every system."""
    return os.path.islink(path) or getattr(os.path, "isjunction", lambda _path: False)(path)


def _group_is_the_users_alone(group: int) -> bool:
    """Whether nobody but the user, and root, is in ``group``, by the account directory of the system.

    As OpenSSH judges a private group: the group lists no other member, and
    no other account has it as its main group. It counts as shared when it is
    not listed, or when the account directory does not even list the user.
    Asked again each time, because a group can get a new member while
    Blackreach runs.
    """
    import grp
    import pwd

    try:
        members = set(grp.getgrgid(group).gr_mem)
    except KeyError:
        return False
    accounts = pwd.getpwall()
    if not any(account.pw_uid == os.geteuid() for account in accounts):
        return False
    trusted = {account.pw_name for account in accounts if account.pw_uid in (0, os.geteuid())}
    has_it_as_main = {account.pw_name for account in accounts if account.pw_gid == group}
    return not (members | has_it_as_main) - trusted


def _others_may_write(info: os.stat_result) -> bool:
    """Whether somebody who is not the user or root may put, rename or remove names in this folder."""
    if info.st_mode & stat.S_IWOTH:
        return True
    return bool(info.st_mode & stat.S_IWGRP) and not _group_is_the_users_alone(info.st_gid)


def _refuse_folder(folder: str, may_be_sticky: bool) -> None:
    info = os.lstat(folder)
    if not stat.S_ISDIR(info.st_mode):
        raise NotPrivateError(f"{folder} was replaced while Blackreach looked at it, so nothing is stored below it")
    if info.st_uid not in (0, os.geteuid()):
        raise NotPrivateError(
            f"{folder} belongs to another user, who can replace what is in it, so Blackreach stores nothing "
            "private below it. Use a folder of your own"
        )
    if _others_may_write(info) and not (may_be_sticky and info.st_mode & stat.S_ISVTX):
        # Folders of the system and those with the sticky bit, such as /tmp, are open on purpose.
        is_meant_to_be_shared = info.st_uid != os.geteuid() or info.st_mode & stat.S_ISVTX
        advice = "" if is_meant_to_be_shared else f", or close this one with: chmod g-w,o-w {shlex.quote(folder)}"
        raise NotPrivateError(
            f"Other users can write to {folder} and replace what is in it, so Blackreach stores nothing "
            f"private there. Use a folder of your own{advice}"
        )


def _resolved(folder: str) -> str:
    """``folder`` with every link resolved. Raises an OSError when that does not lead where the system goes.

    A part that cannot be looked at must not be skipped, and ``file/..`` leads nowhere.
    """
    place = os.path.realpath(folder, strict=True)
    if not os.path.samestat(os.stat(folder), os.lstat(place)):
        raise NotPrivateError(f"{folder} was replaced while Blackreach looked at it, so nothing is stored there")
    return place


def trusted_folder(path: _Path) -> str:
    """The folder that the file ``path`` is in, with every link resolved, when no other user can change a name on the way.

    The folder is resolved once, and everything after uses the place returned
    here: the open, the files beside it, the temporary file, the replace, and
    the path SQLite gets. So a link, or ``..`` behind a link, cannot lead
    somewhere else than what was judged.

    The folder itself must be the user's or root's, and nobody else may write
    to it. Every folder above it must be the user's or root's, and nobody else
    may write to it unless it has the sticky bit, where nobody can rename the
    entry of another. With that no other user can change any name on the
    path, so the path keeps leading where it led and no open folder has to be held.

    "Nobody else may write" allows the right of a group that is the user's
    alone. Access lists (ACLs) are not read, and a system whose account
    directory does not list its users cannot be judged fully.

    Raises NotPrivateError, which names the folder at fault. Without owners
    and rights, as on Windows, only the links are resolved.
    """
    folder = _resolved(os.path.dirname(path) or ".")
    if not _HAS_RIGHTS:
        return folder
    # From the root down: once a folder is found safe, nobody can replace the one below it any more.
    for above in reversed(Path(folder).parents):
        _refuse_folder(str(above), may_be_sticky=True)
    _refuse_folder(folder, may_be_sticky=False)
    return folder


def _close_file(path: _Path, has_to_exist: bool) -> None:
    """Close a regular file to other users. Raises NotPrivateError for a link, another kind, or a file that is gone."""
    try:
        kind = os.lstat(path).st_mode
        if stat.S_ISLNK(kind):
            raise NotPrivateError(f"{path} is a link, so it is not used")
        if not stat.S_ISREG(kind):
            raise NotPrivateError(f"{path} is not a file, so it is not used")
        if not _HAS_RIGHTS:
            return
        descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except NotPrivateError:
        raise
    except FileNotFoundError as exc:
        if has_to_exist:
            raise NotPrivateError(f"{path} was removed while Blackreach opened it, so it is not used") from exc
        return
    except OSError as exc:
        raise NotPrivateError(f"{path} is a link or cannot be opened ({type(exc).__name__}), so it is not used") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise NotPrivateError(f"{path} is not a file, so it is not used")
        _close_open_file(descriptor, path, 0o600, os.path.dirname(path))
    finally:
        os.close(descriptor)


def _ending_in_its_name(path: _Path) -> str:
    """``path`` with the name of the folder itself at the end, so that a link there is seen as a link.

    With a separator or ``/.`` at the end, the system follows the link before
    it. ``..`` names no folder that could be a link, so that one is resolved.
    Raises NotPrivateError for an empty path and for the root of a drive:
    neither names a folder of Blackreach's own.
    """
    text = os.fspath(path)
    above, name = os.path.split(text)
    while name in ("", ".") and above and above != text:
        text = above
        above, name = os.path.split(text)
    if name in (".", ".."):
        text = _resolved(text)
    if not os.path.basename(text):
        raise NotPrivateError(f"{str(path)!r} names no folder that Blackreach could keep private data in")
    return text


def private_folder(path: _Path) -> None:
    """Make a folder of Blackreach's own that only its owner can open, also when it exists.

    Never through a link: what a link leads to is not the folder that was
    meant, and its rights are not Blackreach's to change. The folder it is in
    must be a trusted one.
    """
    path = _ending_in_its_name(path)
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    place = os.path.join(trusted_folder(path), os.path.basename(path))
    if _is_link(place):
        raise NotPrivateError(f"{place} is a link, so it is not used")
    os.makedirs(place, mode=0o700, exist_ok=True)
    if not _HAS_RIGHTS:
        return
    try:
        descriptor = os.open(place, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except OSError as exc:
        raise NotPrivateError(f"{place} is a link or no folder ({type(exc).__name__}), so it is not used") from exc
    try:
        _close_open_file(descriptor, place, 0o700, place)
    finally:
        os.close(descriptor)


def user_data_folder(path: _Path) -> None:
    """Make the user's own data folder private. It alone may be a link, to keep the data on another disk.

    The folder a link leads to is used as it is: it must be the user's, its
    rights are not changed, and the log says once when others can open it.
    """
    global _said_open_data_folder
    path = _ending_in_its_name(path)
    if not _is_link(path):
        private_folder(path)
        return
    if not os.path.isdir(path):
        raise NotPrivateError(f"{path} leads to no folder, so it is not used")
    if not _HAS_RIGHTS:
        return
    info = os.stat(path)
    if info.st_uid != os.geteuid():
        raise NotPrivateError(f"{path} leads to no folder of your own, so it is not used")
    if stat.S_IMODE(info.st_mode) & 0o077 and not _said_open_data_folder:
        _said_open_data_folder = True
        logger.warning(
            "%s is a link to a folder that other users can open. Blackreach does not change the rights of "
            "that folder: close it yourself with chmod 700", path,
        )


def private_database(path: _Path) -> str:
    """Let only the owner read a SQLite database, and return the path to open it by.

    Call it before the database is opened, and open what it returns: the
    database in its trusted folder, with every link resolved. SQLite opens the
    database and the files beside it by their names, so the folder has to be
    one where nobody else can change what a name leads to. SQLite gives the
    files it makes the permissions of the database. Raises NotPrivateError for
    another folder, and when the database or a file beside it is a link, no
    file, another user's, or gone during the check.
    """
    if str(path) == ":memory:":
        return ":memory:"
    place = os.path.join(trusted_folder(path), os.path.basename(path))
    try:
        os.close(os.open(place, os.O_RDWR | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600))
    except FileExistsError:
        pass  # Also for a link, which is judged below.
    _close_file(place, has_to_exist=True)
    for name in (f"{place}-wal", f"{place}-shm", f"{place}-journal"):
        _close_file(name, has_to_exist=False)
    return place


def _refuse_foreign_destination(place: str) -> None:
    """Raise NotPrivateError when what stands at ``place`` is not a file of the user's own. It stays as it is."""
    try:
        info = os.lstat(place)
    except FileNotFoundError:
        return
    if not stat.S_ISREG(info.st_mode):
        raise NotPrivateError(f"{place} is a link or no file, so it is not replaced")
    if _HAS_RIGHTS and info.st_uid != os.geteuid():
        raise NotPrivateError(f"{place} belongs to another user, so it is not replaced")


def write_private(path: _Path, data: Union[bytes, str]) -> None:
    """Put ``data`` at ``path`` in a new file that only its owner can read.

    What stands there must be a file of the user's own, or nothing, in a
    trusted folder. The file is written beside the place and moved there in
    one step. A failure leaves what was there, and a reader who had the old
    file open never sees the new content.
    """
    if isinstance(data, str):
        data = data.encode("utf-8")
    folder = trusted_folder(path)
    place = os.path.join(folder, os.path.basename(path))
    _refuse_foreign_destination(place)
    beside = os.path.join(folder, f".{os.path.basename(path)}.{secrets.token_hex(6)}.tmp")
    descriptor = os.open(beside, os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0), 0o600)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            if _HAS_RIGHTS:
                _close_open_file(descriptor, place, 0o600, folder)
            stream.write(data)
        os.replace(beside, place)
    except BaseException:
        if os.path.lexists(beside):
            os.unlink(beside)
        raise
