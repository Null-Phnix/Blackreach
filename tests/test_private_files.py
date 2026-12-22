"""What Blackreach writes about jobs, pages and memory is for its own user only."""

import importlib
import os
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
    monkeypatch.setattr(private_files, "_refuse_shared_folder", lambda _folder: None)  # The folder is not the point here.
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


@pytest.mark.parametrize("mode, kept", [(0o777, False), (0o1777, True), (0o775, True), (0o755, True)])
def test_a_database_is_refused_in_a_folder_where_others_can_swap_names(tmp_path, mode, kept):
    folder = tmp_path / "shared"
    folder.mkdir()
    folder.chmod(mode)
    if kept:
        private_database(folder / "memory.db")
        assert _mode(folder / "memory.db") == 0o600
    else:
        with pytest.raises(NotPrivateError, match="can replace files"):
            private_database(folder / "memory.db")
        assert list(folder.iterdir()) == []


def test_a_folder_that_a_group_of_others_may_write_to_is_refused_and_the_users_own_group_is_not(tmp_path, monkeypatch):
    folder = tmp_path / "team"
    folder.mkdir()
    folder.chmod(0o775)
    private_database(folder / "own-group.db")
    monkeypatch.setattr(os, "getegid", lambda: os.stat(folder).st_gid + 1)  # The folder's group is not the user's own.
    with pytest.raises(NotPrivateError, match="can replace files"):
        private_database(folder / "other-group.db")
    with pytest.raises(NotPrivateError, match="can replace files"):
        write_private(folder / "shot.png", b"image")
    assert not (folder / "other-group.db").exists() and not (folder / "shot.png").exists()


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
    monkeypatch.setattr(private_files, "_refuse_shared_folder", lambda _folder: None)  # The folder is not the point here.
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        write_private(place, b"image")
    assert place.read_bytes() == b"theirs" and [entry.name for entry in tmp_path.iterdir()] == ["shot.png"]


@pytest.mark.parametrize("mode, usable", [(0o1777, True), (0o755, False)])
def test_a_folder_of_another_user_is_usable_only_with_the_sticky_bit_as_on_tmp(tmp_path, monkeypatch, mode, usable):
    """A root-owned /tmp shows as another user's in a container without a mapped root."""
    if os.getuid() == 0:
        pytest.skip("As root every folder made here is root's, which counts as trusted")
    folder = tmp_path / "tmp"
    folder.mkdir()
    folder.chmod(mode)
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    if usable:
        private_files._refuse_shared_folder(folder)
    else:
        with pytest.raises(NotPrivateError, match="can replace files"):
            private_files._refuse_shared_folder(folder)
