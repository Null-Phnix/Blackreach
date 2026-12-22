"""What Blackreach writes about jobs, pages and memory is for its own user only."""

import errno
import importlib
import os
import shlex
import sqlite3
import stat

import pytest

from blackreach import private_files
from blackreach.memory import PersistentMemory
from blackreach.private_files import (
    NotPrivateError,
    private_database,
    private_folder,
    user_data_folder,
    write_private,
)
from blackreach.screenshot import save_screenshot

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def open_umask(monkeypatch):
    monkeypatch.setattr(private_files, "_said_no_modes", False)
    old = os.umask(0o022)
    yield
    os.umask(old)


def test_memory_database_is_closed_to_other_users_also_when_it_exists(tmp_path):
    new, old = tmp_path / "new.db", tmp_path / "old.db"
    old.write_bytes(b"")
    old.chmod(0o644)
    for path in (new, old):
        memory = PersistentMemory(path)
        memory.add_visit("https://example.com/", "Example")
        assert _mode(path) == 0o600
        for beside in tmp_path.glob(f"{path.name}-*"):
            assert _mode(beside) == 0o600
        memory.close()


def test_screenshot_is_closed_to_other_users_also_when_it_exists(tmp_path):
    new, old = tmp_path / "new.png", tmp_path / "old.png"
    old.write_bytes(b"old")
    old.chmod(0o644)
    for path in (new, old):
        save_screenshot(str(path), lambda: b"image")
        assert (_mode(path), path.read_bytes()) == (0o600, b"image")


def _reload_gateway_with(monkeypatch, tmp_path, downloads, during_reload):
    """Reload the gateway for ``downloads``, call ``during_reload``, and bring the gateway of the other tests back."""
    import mcp_server.blackreach_http_server as gateway

    try:
        with monkeypatch.context() as during:
            during.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
            during.setenv("BLACKREACH_DOWNLOAD_DIR", str(downloads))
            during.delenv("BLACKREACH_API_KEY", raising=False)
            return during_reload(gateway)
    finally:
        importlib.reload(gateway)  # With the environment of the other tests again, whatever happened.


def test_gateway_closes_its_screenshots_and_leaves_the_download_folder_as_it_is(monkeypatch, tmp_path):
    downloads = tmp_path / "downloads"
    (downloads / "_shots").mkdir(parents=True)
    downloads.chmod(0o755)
    (downloads / "_shots").chmod(0o755)

    def modes(gateway):
        importlib.reload(gateway)
        return _mode(downloads), _mode(downloads / "_shots")

    assert _reload_gateway_with(monkeypatch, tmp_path, downloads, modes) == (0o755, 0o700)


def test_gateway_does_not_start_when_its_screenshot_folder_is_a_link(monkeypatch, tmp_path, capsys):
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    unrelated.chmod(0o755)
    downloads = tmp_path / "downloads"
    downloads.mkdir()
    os.symlink(unrelated, downloads / "_shots")

    def start(gateway):
        with pytest.raises(SystemExit):
            importlib.reload(gateway)

    _reload_gateway_with(monkeypatch, tmp_path, downloads, start)
    assert _mode(unrelated) == 0o755 and "is a link" in capsys.readouterr().err


@pytest.mark.parametrize("beside", ["", "-wal", "-shm", "-journal"])
def test_a_link_in_the_place_of_the_database_or_a_file_beside_it_is_not_followed(tmp_path, beside):
    other = tmp_path / "unrelated.txt"
    other.write_text("not a database")
    other.chmod(0o644)
    database = tmp_path / "memory.db"
    if beside:
        database.write_bytes(b"")
    os.symlink(other, f"{database}{beside}")
    with pytest.raises(NotPrivateError, match="is a link"):
        private_database(database)
    assert _mode(other) == 0o644


def test_nothing_is_stored_in_a_database_of_another_user(tmp_path, monkeypatch):
    database = tmp_path / "memory.db"
    database.write_bytes(b"")
    database.chmod(0o666)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)  # The file's owner is not the user who runs this.
    monkeypatch.setattr(private_files, "_refuse_folder", lambda *_args, **_kwargs: None)  # The folder is not the point here.
    opened = []
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: opened.append(args))
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        PersistentMemory(database)
    assert opened == [] and database.read_bytes() == b"" and _mode(database) == 0o666


def test_a_folder_of_another_user_is_not_used(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        private_folder(tmp_path)


def test_a_folder_that_exists_is_closed(tmp_path):
    folder = tmp_path / "skills"
    folder.mkdir()
    folder.chmod(0o755)
    private_folder(folder)
    assert _mode(folder) == 0o700


def test_a_link_in_the_place_of_a_folder_of_blackreach_is_refused_and_its_target_stays_as_it_is(tmp_path):
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    unrelated.chmod(0o755)
    os.symlink(unrelated, tmp_path / "_shots")
    with pytest.raises(NotPrivateError, match="is a link"):
        private_folder(tmp_path / "_shots")
    assert _mode(unrelated) == 0o755


def test_the_data_folder_of_the_user_may_be_a_link_and_its_target_is_used_as_it_is(tmp_path, monkeypatch, caplog):
    monkeypatch.setattr(private_files, "_said_open_data_folder", False)
    other_disk = tmp_path / "other-disk"
    other_disk.mkdir()
    other_disk.chmod(0o755)
    os.symlink(other_disk, tmp_path / "data")
    with caplog.at_level("WARNING"):
        user_data_folder(tmp_path / "data")
        user_data_folder(tmp_path / "data")
    assert _mode(other_disk) == 0o755 and caplog.text.count("chmod 700") == 1
    plain = tmp_path / "plain"
    user_data_folder(plain)
    assert _mode(plain) == 0o700


def _fchmod_fails(monkeypatch, how):
    def fchmod(_descriptor, _mode):
        if how == "EPERM":
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", fchmod)


@pytest.mark.parametrize("how", ["nothing happens", "EPERM"])
def test_rights_that_cannot_be_changed_stop_the_write_where_the_file_system_keeps_rights(tmp_path, monkeypatch, how):
    """A refused chmod does not show a file system without rights: a trial file in the folder does."""
    _fchmod_fails(monkeypatch, how)
    old = tmp_path / "old.db"
    old.write_bytes(b"")
    old.chmod(0o644)
    opened = []
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: opened.append(args))
    with pytest.raises(NotPrivateError, match="could not be changed"):
        PersistentMemory(old)
    assert opened == [] and old.read_bytes() == b"" and list(tmp_path.iterdir()) == [old]


@pytest.mark.parametrize("how", ["nothing happens", "EPERM"])
def test_a_file_system_without_rights_does_not_stop_the_work_and_is_named_once(tmp_path, monkeypatch, caplog, how):
    """As on exFAT: every file shows rights for everybody, also one made for its owner alone."""
    _fchmod_fails(monkeypatch, how)
    real_fstat = os.fstat

    def fstat(descriptor):
        info = list(real_fstat(descriptor))
        info[0] |= 0o077
        return os.stat_result(info)

    monkeypatch.setattr(os, "fstat", fstat)
    old = tmp_path / "old.db"
    old.write_bytes(b"")
    with caplog.at_level("WARNING"):
        private_database(old)
        private_database(old)
        write_private(tmp_path / "shot.png", b"image")
    assert caplog.text.count("keeps no access rights") == 1 and (tmp_path / "shot.png").read_bytes() == b"image"


# ── Which folder is safe: one rule ────────────────────────────────────────────

ME, SOMEBODY = 4001, 4002


@pytest.fixture
def folders(monkeypatch):
    """Say who owns a folder and whether its group is the user's alone.

    The user is ME here, whoever runs the tests, so that root gets the same answers.
    """
    owners, private_groups = {}, {"value": True}
    runs_this = os.getuid()

    def as_owned(info, owner):
        if owner is None and info.st_uid != runs_this:
            return info
        return os.stat_result((*info[:4], ME if owner is None else owner, *info[5:]))

    for name in ("stat", "lstat", "fstat"):
        def look(path, *args, _real=getattr(os, name), **kwargs):
            owner = None if isinstance(path, int) else owners.get(os.path.abspath(path))
            return as_owned(_real(path, *args, **kwargs), owner)

        monkeypatch.setattr(os, name, look)
    monkeypatch.setattr(os, "geteuid", lambda: ME)
    monkeypatch.setattr(private_files, "_group_is_the_users_alone", lambda _group: private_groups["value"])

    class Folders:
        def owned_by(self, path, owner):
            owners[os.path.abspath(path)] = owner

        def group_is_shared(self):
            private_groups["value"] = False

    return Folders()


def _folder(tmp_path, name, mode):
    folder = tmp_path / name
    folder.mkdir()
    folder.chmod(mode)
    return folder


def _accepted(folder) -> bool:
    """Whether a database and a file may be put in ``folder``. Both are tried, and both must get the same answer."""
    before, answers = sorted(os.listdir(folder)), []
    for name, put in (("memory.db", private_database), ("shot.png", lambda path: write_private(path, b"image"))):
        try:
            put(folder / name)
            assert _mode(folder / name) == 0o600
            answers.append(True)
        except NotPrivateError:
            assert sorted(os.listdir(folder)) == before
            answers.append(False)
    assert answers[0] is answers[1]
    return answers[0]


@pytest.mark.parametrize("mode", [0o700, 0o755, 0o775])
def test_a_folder_of_the_user_that_only_the_user_or_a_group_of_the_user_alone_may_write_to_is_used(
    tmp_path, folders, mode
):
    assert _accepted(_folder(tmp_path, "mine", mode)) is True


def test_a_folder_that_a_shared_group_may_write_to_is_refused_also_when_it_is_the_users_main_group(
    tmp_path, folders
):
    """The same GID as the process says nothing: other accounts can have that group too."""
    folders.group_is_shared()
    team = _folder(tmp_path, "team", 0o775)
    with pytest.raises(NotPrivateError, match=f"chmod g-w,o-w {team}"):
        private_database(team / "memory.db")
    assert _accepted(team) is False


@pytest.mark.parametrize("owner", ["the user", "root", "another user"])
def test_a_folder_that_everybody_may_write_to_is_refused_whatever_its_owner_and_its_sticky_bit(
    tmp_path, folders, owner
):
    """Also /tmp itself: there another user can make the name first, or the owner can take it away."""
    shared = _folder(tmp_path, "shared", 0o1777)
    if owner != "the user":
        folders.owned_by(shared, 0 if owner == "root" else SOMEBODY)
    assert _accepted(shared) is False
    plain = _folder(tmp_path, "plain", 0o777)
    assert _accepted(plain) is False


@pytest.mark.parametrize("name, mode, owner, advised", [
    ("two words", 0o777, "the user", True),
    ("sticky", 0o1777, "the user", False),
    ("of the system", 0o777, "root", False),
])
def test_only_an_ordinary_folder_of_the_user_is_to_be_closed_and_the_command_can_be_pasted(
    tmp_path, folders, name, mode, owner, advised
):
    """Closing /tmp would break other programs, so the message does not advise it."""
    folder = _folder(tmp_path, name, mode)
    if owner == "root":
        folders.owned_by(folder, 0)
    with pytest.raises(NotPrivateError) as refusal:
        private_database(folder / "memory.db")
    assert str(refusal.value).endswith(f"chmod g-w,o-w {shlex.quote(str(folder))}") is advised
    assert ("chmod" in str(refusal.value)) is advised


def test_a_folder_of_another_user_is_refused_also_when_nobody_else_may_write_to_it(tmp_path, folders):
    theirs = _folder(tmp_path, "theirs", 0o755)
    folders.owned_by(theirs, SOMEBODY)
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        private_database(theirs / "memory.db")


@pytest.mark.parametrize("parent_mode, parent_owner, usable", [
    (0o1777, "root", True),          # As a folder of the user's own below /tmp.
    (0o777, "root", False),          # Anybody can rename the user's folder and put another there.
    (0o775, "the user", True),       # The group is the user's alone.
    (0o1777, "another user", False), # The owner of a sticky folder can still rename what is in it.
    (0o755, "another user", False),
])
def test_every_folder_above_must_keep_the_name_of_the_folder_below(
    tmp_path, folders, parent_mode, parent_owner, usable
):
    parent = _folder(tmp_path, "parent", parent_mode)
    mine = _folder(parent, "mine", 0o700)
    if parent_owner != "the user":
        folders.owned_by(parent, 0 if parent_owner == "root" else SOMEBODY)
    assert _accepted(mine) is usable


def test_a_shared_group_on_a_folder_above_is_refused_without_the_sticky_bit_and_used_with_it(tmp_path, folders):
    folders.group_is_shared()
    assert _accepted(_folder(_folder(tmp_path, "sticky", 0o1775), "mine", 0o700)) is True
    assert _accepted(_folder(_folder(tmp_path, "open", 0o775), "mine", 0o700)) is False


def test_a_link_and_two_dots_lead_to_the_folder_that_is_judged_and_used(tmp_path, folders):
    """safe/link/../memory.db is in the folder the link leads into, not in safe."""
    safe = _folder(tmp_path, "safe", 0o700)
    shared = _folder(tmp_path, "shared", 0o777)
    inside = _folder(shared, "inside", 0o700)
    os.symlink(inside, safe / "link")
    sneaky = safe / "link" / ".." / "memory.db"
    with pytest.raises(NotPrivateError, match=f"chmod g-w,o-w {shared}"):
        private_database(sneaky)
    with pytest.raises(NotPrivateError):
        write_private(safe / "link" / ".." / "shot.png", b"image")
    assert sorted(entry.name for entry in shared.iterdir()) == ["inside"] and not (safe / "memory.db").exists()


def test_the_database_is_opened_by_the_path_that_was_judged(tmp_path, folders, monkeypatch):
    real = _folder(tmp_path, "real", 0o700)
    os.symlink(real, tmp_path / "link")
    assert private_database(tmp_path / "link" / "memory.db") == str(real / "memory.db")
    opened = []
    real_connect = sqlite3.connect
    monkeypatch.setattr(sqlite3, "connect", lambda path, *args, **kwargs: opened.append(path) or real_connect(path, *args, **kwargs))
    PersistentMemory(tmp_path / "link" / "memory.db").close()
    assert opened == [str(real / "memory.db")]


class _Account:
    def __init__(self, name, uid, gid):
        self.pw_name, self.pw_uid, self.pw_gid = name, uid, gid


_MINE, _ROOT = _Account("me", ME, 1000), _Account("root", 0, 0)


def _account_directory(monkeypatch, members, accounts):
    """``members`` and ``accounts`` are read at each question, so a test can change them."""
    import grp
    import pwd
    from types import SimpleNamespace

    def group(_gid):
        if members is None:
            raise KeyError("no such group")
        return SimpleNamespace(gr_mem=list(members))

    monkeypatch.setattr(os, "geteuid", lambda: ME)
    monkeypatch.setattr(grp, "getgrgid", group)
    monkeypatch.setattr(pwd, "getpwall", lambda: list(accounts))


@pytest.mark.parametrize("members, accounts, alone", [
    ([], [_MINE], True),                                          # A private group, as Debian makes it.
    (["me"], [_MINE, _ROOT], True),
    (["me", "root"], [_MINE, _ROOT], True),
    (["bob"], [_MINE, _Account("bob", SOMEBODY, 2001)], False),   # Listed as a member.
    ([], [_MINE, _Account("bob", SOMEBODY, 1000)], False),        # Has it as main group.
    (None, [_MINE], False),                                       # A group that is not listed.
    ([], [], False),                                              # An account directory that lists nobody.
    ([], [_ROOT], False),                                         # One that does not list the user.
])
def test_a_group_is_the_users_alone_only_when_the_account_directory_shows_nobody_else(
    monkeypatch, members, accounts, alone
):
    _account_directory(monkeypatch, members, accounts)
    assert private_files._group_is_the_users_alone(1000) is alone


def test_a_group_that_gets_a_member_while_blackreach_runs_is_shared_from_then_on(monkeypatch):
    members = []
    _account_directory(monkeypatch, members, [_MINE, _Account("bob", SOMEBODY, 2001)])
    assert private_files._group_is_the_users_alone(1000) is True
    members.append("bob")
    assert private_files._group_is_the_users_alone(1000) is False


@pytest.mark.parametrize("swapped", ["the folder", "a folder above"])
def test_a_folder_that_becomes_a_link_after_it_was_resolved_is_refused(tmp_path, folders, monkeypatch, swapped):
    """Another user can do that below a folder like /tmp, until the folder there is known to be the user's own."""
    shared = _folder(tmp_path, "shared", 0o1777)
    inner = _folder(_folder(shared, "mine", 0o700), "inner", 0o700)
    elsewhere = _folder(_folder(tmp_path, "elsewhere", 0o700), "inner", 0o700)
    victim = inner if swapped == "the folder" else inner.parent
    real_realpath = os.path.realpath

    def swap_after(path, **kwargs):
        resolved = real_realpath(path, **kwargs)
        if not victim.is_symlink():
            victim.rename(tmp_path / "away")
            victim.symlink_to(elsewhere if swapped == "the folder" else elsewhere.parent)
        return resolved

    monkeypatch.setattr(os.path, "realpath", swap_after)
    with pytest.raises(NotPrivateError, match="was replaced"):
        private_database(inner / "memory.db")
    assert os.listdir(elsewhere) == []


@pytest.mark.parametrize("put", [private_database, lambda path: write_private(path, b"new")])
def test_two_dots_behind_a_file_lead_nowhere(tmp_path, folders, put):
    """The system cannot open file/../memory.db, so the memory.db beside the file is not what was meant."""
    (tmp_path / "file").write_text("a file")
    (tmp_path / "memory.db").write_bytes(b"old")
    with pytest.raises(NotADirectoryError):
        put(os.path.join(tmp_path, "file", "..", "memory.db"))
    assert (tmp_path / "memory.db").read_bytes() == b"old"


_ENDS = ["/", "//", "/.", "/./", "/.//./"]


@pytest.mark.parametrize("make", [private_folder, user_data_folder])
@pytest.mark.parametrize("end", _ENDS)
def test_a_dot_or_a_separator_at_the_end_names_the_same_folder(tmp_path, folders, make, end):
    make(f"{tmp_path}/_shots{end}")
    assert os.listdir(tmp_path) == ["_shots"] and os.listdir(tmp_path / "_shots") == []
    assert _mode(tmp_path / "_shots") == 0o700


@pytest.mark.parametrize("end", _ENDS)
def test_a_dot_or_a_separator_behind_a_link_does_not_open_what_the_link_leads_to(tmp_path, folders, end):
    unrelated = _folder(tmp_path, "unrelated", 0o755)
    os.symlink(unrelated, tmp_path / "link")
    with pytest.raises(NotPrivateError, match="is a link"):
        private_folder(f"{tmp_path}/link{end}")
    user_data_folder(f"{tmp_path}/link{end}")  # This one may be a link, and its target stays as it is.
    assert _mode(unrelated) == 0o755


def test_a_folder_that_is_named_by_dots_is_the_one_the_system_reaches(tmp_path, folders, monkeypatch):
    outer = _folder(tmp_path, "outer", 0o755)
    inner = _folder(outer, "inner", 0o755)
    os.symlink(inner, tmp_path / "link")
    private_folder(tmp_path / "link" / "..")
    assert (_mode(outer), _mode(inner), _mode(tmp_path)) == (0o700, 0o755, 0o700)
    monkeypatch.chdir(inner)
    private_folder(".")
    assert _mode(inner) == 0o700
    (tmp_path / "file").write_text("a file")
    with pytest.raises(NotADirectoryError):
        private_folder(f"{tmp_path}/file/..")


@pytest.mark.parametrize("make", [private_folder, user_data_folder])
@pytest.mark.parametrize("path", ["", "/", "//", "/.", "/.."])
def test_a_path_that_names_no_folder_of_its_own_changes_nothing(tmp_path, folders, monkeypatch, make, path):
    work = _folder(tmp_path, "work", 0o755)
    monkeypatch.chdir(work)
    closed = []
    monkeypatch.setattr(os, "fchmod", lambda *args: closed.append(args))
    with pytest.raises(NotPrivateError, match="names no folder"):
        make(path)
    assert closed == [] and _mode(work) == 0o755 and os.listdir(work) == []


@pytest.mark.parametrize("make", [private_folder, user_data_folder])
@pytest.mark.parametrize("fails", [True, False], ids=["the resolution fails", "it leads to another folder"])
def test_a_link_that_cannot_be_followed_does_not_lead_to_the_folder_it_is_in(tmp_path, folders, monkeypatch, make, fails):
    """link/.. is the folder above the target. A resolution that skips the link gives the folder of the link."""
    work, outer = _folder(tmp_path, "work", 0o755), _folder(tmp_path, "outer", 0o755)
    os.symlink(_folder(outer, "inner", 0o755), work / "link")
    asked, resolve = [], os.path.realpath

    def without_the_link(path, *, strict=False):
        if os.fspath(path) != f"{work}/link/..":
            return resolve(path, strict=strict)
        asked.append(path)
        if fails and strict:  # Without strict, realpath skips what it cannot look at.
            raise OSError(errno.EIO, "Input/output error")
        return str(work)

    monkeypatch.setattr(os.path, "realpath", without_the_link)
    with pytest.raises(OSError, match="Input/output error" if fails else "was replaced"):
        make(f"{work}/link/..")
    assert len(asked) == 1
    assert (_mode(work), _mode(outer)) == (0o755, 0o755)


def test_a_destination_that_cannot_be_looked_at_is_not_replaced(tmp_path, folders, monkeypatch):
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"old")
    look = os.lstat

    def broken(path, *args, **kwargs):
        if os.fspath(path) == str(shot):
            raise OSError(5, "Input/output error")
        return look(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", broken)
    with pytest.raises(OSError, match="Input/output error"):
        write_private(shot, b"new")
    monkeypatch.undo()
    assert shot.read_bytes() == b"old" and os.listdir(tmp_path) == ["shot.png"]


def _without_posix(monkeypatch):
    monkeypatch.setattr(private_files, "_HAS_RIGHTS", False)
    for name in ("geteuid", "getegid", "fchmod"):
        monkeypatch.delattr(os, name, raising=False)


def test_links_are_refused_where_there_are_no_owners_and_rights(tmp_path, monkeypatch):
    """As on Windows: no owner is asked, and a link is still not followed."""
    _without_posix(monkeypatch)
    unrelated = tmp_path / "unrelated"
    unrelated.mkdir()
    (unrelated / "file.txt").write_text("keep me")
    os.symlink(unrelated, tmp_path / "_shots")
    os.symlink(unrelated / "file.txt", tmp_path / "memory.db")
    os.symlink(unrelated / "file.txt", tmp_path / "shot.png")
    with pytest.raises(NotPrivateError, match="is a link"):
        private_folder(tmp_path / "_shots")
    with pytest.raises(NotPrivateError, match="is a link"):
        private_database(tmp_path / "memory.db")
    with pytest.raises(NotPrivateError, match="is a link"):
        write_private(tmp_path / "shot.png", b"image")
    assert (unrelated / "file.txt").read_text() == "keep me"


def test_files_are_made_and_the_data_folder_may_be_a_link_where_there_are_no_owners_and_rights(tmp_path, monkeypatch):
    _without_posix(monkeypatch)
    other_disk = tmp_path / "other-disk"
    other_disk.mkdir()
    os.symlink(other_disk, tmp_path / "data")
    user_data_folder(tmp_path / "data")
    private_folder(tmp_path / "skills")
    assert private_database(tmp_path / "memory.db") == str(tmp_path / "memory.db")
    write_private(tmp_path / "shot.png", b"image")
    assert (tmp_path / "shot.png").read_bytes() == b"image" and (tmp_path / "skills").is_dir()


def test_the_refusal_reaches_the_user_as_its_own_words(tmp_path, folders):
    from click.testing import CliRunner

    from blackreach.api import safe_browse_error
    from blackreach.cli import cli

    shared = _folder(tmp_path, "shared", 0o777)
    with pytest.raises(NotPrivateError) as refusal:
        PersistentMemory(shared / "memory.db")
    assert f"chmod g-w,o-w {shared}" in safe_browse_error(refusal.value)
    answer = CliRunner().invoke(cli, ["run", "read the page", "--memory-db", str(shared / "memory.db"), "--json"])
    assert f"chmod g-w,o-w {shared}" in answer.output and "Traceback" not in answer.output


def test_a_database_that_is_gone_during_the_check_is_an_error(tmp_path, monkeypatch):
    database = tmp_path / "memory.db"
    real_open = os.open

    def open_and_lose(path, flags, *args, **kwargs):
        if str(path) == str(database) and not flags & os.O_CREAT:
            database.unlink()
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", open_and_lose)
    with pytest.raises(NotPrivateError, match="was removed"):
        private_database(database)


def test_a_new_file_takes_the_place_at_once_and_the_old_one_is_never_written(tmp_path):
    place = tmp_path / "shot.png"
    place.write_bytes(b"old")
    place.chmod(0o644)
    with open(place, "rb") as reader_of_the_old_file:
        write_private(place, b"new")
        assert reader_of_the_old_file.read() == b"old"
    assert (place.read_bytes(), _mode(place)) == (b"new", 0o600)
    assert [entry.name for entry in tmp_path.iterdir()] == ["shot.png"]


def test_a_write_that_fails_leaves_what_was_there(tmp_path, monkeypatch):
    place = tmp_path / "cache.json"
    place.write_text("old")

    def fail(_source, _target):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", fail)
    with pytest.raises(OSError, match="No space"):
        write_private(place, "new")
    assert place.read_text() == "old" and [entry.name for entry in tmp_path.iterdir()] == ["cache.json"]


def test_a_link_at_the_place_is_refused_and_stays_as_it_is(tmp_path):
    other = tmp_path / "unrelated.txt"
    other.write_text("keep me")
    os.symlink(other, tmp_path / "shot.png")
    with pytest.raises(NotPrivateError, match="is a link"):
        write_private(tmp_path / "shot.png", b"image")
    assert other.read_text() == "keep me" and (tmp_path / "shot.png").is_symlink()
    assert sorted(entry.name for entry in tmp_path.iterdir()) == ["shot.png", "unrelated.txt"]


def test_a_file_of_another_user_at_the_place_is_refused_and_stays_as_it_is(tmp_path, monkeypatch):
    place = tmp_path / "shot.png"
    place.write_bytes(b"theirs")
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    monkeypatch.setattr(private_files, "_refuse_folder", lambda *_args, **_kwargs: None)  # The folder is not the point here.
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        write_private(place, b"image")
    assert place.read_bytes() == b"theirs" and [entry.name for entry in tmp_path.iterdir()] == ["shot.png"]
