"""A large archive is kept, and a bomb is refused, through the agent's own save path.

The byte bound is made small here, so that a megabyte stands for 512 MB.
"""

import io
import os
import zipfile
from unittest.mock import Mock

import pytest

from blackreach import content_verify
from blackreach.agent import Agent, AgentConfig
from blackreach.content_verify import ContentVerifier, compute_hash

URL = "https://example.org/save"
MB = 1024 * 1024


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.agent.LLM", Mock)
    monkeypatch.setattr(content_verify, "_BOMB_UNPACKED_BYTES", MB)
    config = AgentConfig(use_adaptive=False, memory_db=tmp_path / "memory.db", download_dir=tmp_path / "files")
    config.download_dir.mkdir()
    agent = Agent(agent_config=config)
    agent._current_goal = "Download the archive"
    agent._artifact_requirement = None
    agent.hand = Mock()
    agent.hand.get_url.return_value = "https://example.org/files"
    agent.content_verifier = ContentVerifier()
    agent.source_manager = Mock()
    yield agent
    agent.persistent_memory.close()


def _zip(members: dict, compression=zipfile.ZIP_DEFLATED) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return data.getvalue()


def _damage(data: bytes, name: bytes) -> bytes:
    """Change eight bytes of the entry ``name``, after its local header."""
    start = data.index(name) + len(name) + 4
    return data[:start] + bytes(byte ^ 0xFF for byte in data[start:start + 8]) + data[start + 8:]


def _save(agent, data: bytes, kind: str = "zip"):
    """Let the agent take ``data`` as a finished download. Returns its answer and the path."""
    path = agent.config.download_dir / f"file.{kind}"
    path.write_bytes(data)
    receipt = dict(path=str(path), filename=path.name, size=len(data), hash=compute_hash(data), url=URL)
    agent.hand.download_link.return_value = receipt
    return agent._execute_action("download", {"url": URL, "expected_type": kind}), path


def _kept(agent, result, path) -> bool:
    return not result.get("skipped") and path.exists() and agent.session_memory.downloaded_files != []


def _refused(agent, result, path) -> bool:
    return result.get("skipped") is True and not path.exists() and agent.session_memory.downloaded_files == []


def test_a_large_archive_of_data_that_does_not_shrink_is_kept(agent):
    result, path = _save(agent, _zip({f"part{n}.bin": os.urandom(MB // 2) for n in range(3)}, zipfile.ZIP_STORED))
    assert _kept(agent, result, path)


def test_a_large_archive_of_ordinary_text_is_kept(agent):
    log = "".join(f"2026-12-22 13:00:{n % 60:02d} GET /page/{n * 7919 % 1000} 200 {n * 31 % 9000}\n" for n in range(60_000))
    assert len(log) > 2 * MB
    result, path = _save(agent, _zip({"access.log": log}))
    assert _kept(agent, result, path)


def test_an_archive_of_seventy_thousand_small_files_is_kept(agent):
    result, path = _save(agent, _zip({f"src/{n}.txt": "x" for n in range(70_000)}, zipfile.ZIP_STORED))
    assert _kept(agent, result, path)


def test_a_bomb_is_refused_for_its_ratio_before_any_of_it_is_unpacked(agent, monkeypatch):
    bomb = _zip({"zeros.bin": b"\0" * (64 * MB)})
    monkeypatch.setattr(zipfile.ZipFile, "open", Mock(side_effect=AssertionError("an entry was unpacked")))
    result, path = _save(agent, bomb)
    assert _refused(agent, result, path) and result["reason"] == "unknown"
    assert "was not checked" in result["verification"] and "times its own size" in result["verification"]


def test_a_damaged_archive_is_refused(agent):
    result, path = _save(agent, _damage(_zip({"a.txt": "notes " * 2000}), b"a.txt"))
    assert _refused(agent, result, path) and result["reason"] == "corrupted"


def test_a_damaged_entry_at_the_end_of_a_large_archive_is_found_when_the_time_reaches_it(agent):
    members = {f"part{n}.bin": os.urandom(MB // 2) for n in range(3)} | {"last.txt": "the end " * 2000}
    result, path = _save(agent, _damage(_zip(members), b"last.txt"))
    assert _refused(agent, result, path) and result["reason"] == "corrupted"


def test_an_archive_that_takes_longer_than_the_time_bound_is_kept_and_says_how_much_was_read(agent, monkeypatch):
    """Also when the entry that was not reached is damaged: only what was read is known."""
    members = {f"part{n}.bin": os.urandom(MB // 2) for n in range(3)} | {"last.txt": "the end " * 2000}
    ticks = iter(range(0, 100_000, 3))  # Each look at the clock is three seconds later.
    monkeypatch.setattr(content_verify.time, "monotonic", lambda: next(ticks))
    data = _damage(_zip(members), b"last.txt")
    verdict = ContentVerifier().verify_data(data, expected_type=content_verify.FileType.ZIP)
    assert "read 5 s of it, not all (1 of 4 entries)" in verdict.message
    result, path = _save(agent, data)
    assert _kept(agent, result, path)


def test_an_archive_that_lists_more_entries_than_the_bound_is_refused_and_its_list_is_never_read(agent, monkeypatch):
    monkeypatch.setattr(content_verify, "_MAX_ARCHIVE_ENTRIES", 60_000)
    data = _zip({f"src/{n}.txt": "x" for n in range(70_000)}, zipfile.ZIP_STORED)  # Its count is in a ZIP64 record.
    monkeypatch.setattr(content_verify.zipfile, "ZipFile", Mock(side_effect=AssertionError("the list was read")))
    result, path = _save(agent, data)
    assert _refused(agent, result, path) and "lists more than 60000 entries" in result["verification"]


def _epub(extra: dict) -> bytes:
    container = '<?xml version="1.0"?><container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>'
    return _zip({"mimetype": "application/epub+zip", "META-INF/container.xml": container, "book.opf": "<package/>", **extra})


def test_a_large_book_is_kept_and_a_book_that_is_a_bomb_is_refused(agent):
    agent._current_goal = "Download the EPUB"
    result, path = _save(agent, _epub({f"image{n}.jpg": os.urandom(MB // 2) for n in range(3)}), "epub")
    assert _kept(agent, result, path)
    result, path = _save(agent, _epub({"chapter.xhtml": b"\0" * (64 * MB), "cover.jpg": os.urandom(6000)}), "epub")
    assert result.get("skipped") is True and not path.exists() and "times its own size" in result["verification"]


def test_a_book_whose_first_part_is_damaged_is_refused_whatever_the_time(agent, monkeypatch):
    agent._current_goal = "Download the EPUB"
    ticks = iter(range(0, 100_000, 3))
    monkeypatch.setattr(content_verify.time, "monotonic", lambda: next(ticks))
    book = _damage(_epub({f"image{n}.jpg": os.urandom(MB // 2) for n in range(3)}), b"META-INF/container.xml")
    result, path = _save(agent, book, "epub")
    assert _refused(agent, result, path) and result["reason"] == "corrupted"
