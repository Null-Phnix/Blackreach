"""What Blackreach writes about jobs, pages and memory is for its own user only."""

import importlib
import os
import stat

import pytest

from blackreach.memory import PersistentMemory
from blackreach.screenshot import save_screenshot

pytestmark = pytest.mark.skipif(os.name != "posix", reason="POSIX permissions")


def _mode(path) -> int:
    return stat.S_IMODE(os.stat(path).st_mode)


@pytest.fixture(autouse=True)
def open_umask():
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
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(downloads))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    import mcp_server.blackreach_http_server as gateway

    importlib.reload(gateway)
    try:
        assert (_mode(downloads), _mode(downloads / "_shots")) == (0o755, 0o700)
    finally:
        monkeypatch.delenv("BLACKREACH_DOWNLOAD_DIR")
        importlib.reload(gateway)


def test_a_file_of_another_user_is_used_as_it_is_and_the_log_says_so(tmp_path, monkeypatch, caplog):
    from blackreach import private_files

    path = tmp_path / "memory.db"
    path.write_bytes(b"")
    path.chmod(0o644)

    def refuse(*_args):
        raise PermissionError("not the owner")

    monkeypatch.setattr(private_files.os, "chmod", refuse)
    with caplog.at_level("WARNING"):
        private_files.private_database(path)
    assert "could not be changed" in caplog.text and str(path) in caplog.text
