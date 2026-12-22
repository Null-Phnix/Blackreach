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


def test_gateway_closes_its_screenshots_and_leaves_the_download_folder_as_it_is(monkeypatch, tmp_path):
    downloads = tmp_path / "downloads"
    (downloads / "_shots").mkdir(parents=True)
    downloads.chmod(0o755)
    (downloads / "_shots").chmod(0o755)
    import mcp_server.blackreach_http_server as gateway

    with monkeypatch.context() as during:
        during.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
        during.setenv("BLACKREACH_DOWNLOAD_DIR", str(downloads))
        during.delenv("BLACKREACH_API_KEY", raising=False)
        importlib.reload(gateway)
        modes = (_mode(downloads), _mode(downloads / "_shots"))
    importlib.reload(gateway)  # With the environment of the other tests again.
    assert modes == (0o755, 0o700)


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
    opened = []
    monkeypatch.setattr(sqlite3, "connect", lambda *args, **kwargs: opened.append(args))
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        PersistentMemory(database)
    assert opened == [] and database.read_bytes() == b"" and _mode(database) == 0o666


def test_a_folder_of_another_user_is_not_used(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "geteuid", lambda: os.getuid() + 1)
    with pytest.raises(NotPrivateError, match="belongs to another user"):
        private_folder(tmp_path)


def test_a_folder_that_exists_is_closed_and_a_link_to_a_folder_of_the_user_is_followed(tmp_path):
    real = tmp_path / "other-disk"
    real.mkdir(mode=0o755)
    real.chmod(0o755)
    os.symlink(real, tmp_path / "data")
    private_folder(tmp_path / "data")
    assert _mode(real) == 0o700


@pytest.mark.parametrize("answer", ["nothing happens", "EPERM"])
def test_a_file_system_without_modes_does_not_stop_the_work_and_is_named_once(tmp_path, monkeypatch, caplog, answer):
    def fchmod(_descriptor, _mode):
        if answer == "EPERM":
            raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr(os, "fchmod", fchmod)
    old = tmp_path / "old.db"
    old.write_bytes(b"")
    old.chmod(0o644)
    with caplog.at_level("WARNING"):
        memory = PersistentMemory(old)
        memory.add_visit("https://example.com/", "Example")
        memory.close()
        old.chmod(0o644)
        private_database(old)
    assert caplog.text.count("keeps no access rights") == 1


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


def test_a_link_at_the_place_is_replaced_and_not_followed(tmp_path):
    other = tmp_path / "unrelated.txt"
    other.write_text("keep me")
    os.symlink(other, tmp_path / "shot.png")
    write_private(tmp_path / "shot.png", b"image")
    assert other.read_text() == "keep me" and not (tmp_path / "shot.png").is_symlink()
    assert (tmp_path / "shot.png").read_bytes() == b"image"
