"""A large archive is kept, and a bomb is refused, through the agent's own save path.

The byte bound is made small here, so that a megabyte stands for 512 MB.
"""

import io
import os
import sys
import zipfile
from types import SimpleNamespace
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


def test_a_damaged_archive_is_refused(agent):
    result, path = _save(agent, _damage(_zip({"a.txt": "notes " * 2000}), b"a.txt"))
    assert _refused(agent, result, path) and result["reason"] == "corrupted"


def test_a_damaged_entry_at_the_end_of_a_large_archive_is_found_when_the_time_reaches_it(agent):
    members = {f"part{n}.bin": os.urandom(MB // 2) for n in range(3)} | {"last.txt": "the end " * 2000}
    result, path = _save(agent, _damage(_zip(members), b"last.txt"))
    assert _refused(agent, result, path) and result["reason"] == "corrupted"


def test_a_bomb_is_refused_for_its_ratio_and_none_of_it_is_unpacked(agent):
    bomb = _zip({"zeros.bin": b"\0" * (64 * MB)})
    facts = content_verify._read_archive(bomb)
    assert facts["ended"] == "bomb" and "read" not in facts and "done" not in facts
    result, path = _save(agent, bomb)
    assert _refused(agent, result, path) and result["reason"] == "unknown"
    assert "was not checked" in result["verification"] and "times its own size" in result["verification"]


SLOW_READER = """
import json, sys, time
print(json.dumps({"limit": 1, "entries": 4, "unpacked": 10, "mimetype": "missing", "container": False, "content": False}), flush=True)
%s
time.sleep(600)
"""


@pytest.fixture
def slow_reader(tmp_path, monkeypatch):
    """A reader that lists the archive and then never ends, so that it is ended from outside."""
    def install(after_the_list=""):
        script = tmp_path / "slow_reader.py"
        script.write_text(SLOW_READER % after_the_list)
        monkeypatch.setattr(content_verify, "_READER", script)
        monkeypatch.setattr(content_verify, "_MAX_CHECK_SECONDS", 2.0)

    return install


def test_an_archive_whose_reading_is_ended_at_the_time_limit_is_kept_and_says_how_much_was_read(agent, slow_reader):
    slow_reader('print(json.dumps({"ready": True}), flush=True); print(json.dumps({"read": 1}), flush=True)')
    data = _zip({f"part{n}.bin": os.urandom(1000) for n in range(4)})
    verdict = ContentVerifier().verify_data(data, expected_type=content_verify.FileType.ZIP)
    assert verdict.message == "ZIP archive appears valid, read 2 s of it, not all (1 of 4 entries)"
    result, path = _save(agent, data)
    assert _kept(agent, result, path)


def test_an_archive_whose_list_is_not_read_in_time_is_not_checked(agent, slow_reader, monkeypatch):
    slow_reader()
    monkeypatch.setattr(content_verify, "_MAX_CHECK_SECONDS", 0.0)  # Ended before it says anything.
    result, path = _save(agent, _zip({"a.txt": "notes " * 2000}))
    assert _refused(agent, result, path) and "could not be read in 0 seconds" in result["verification"]


def test_an_archive_ended_after_its_list_and_before_its_rules_were_passed_is_not_checked(agent, slow_reader):
    """The list alone says nothing yet: the bomb rule and the first part of a book come after it."""
    slow_reader()
    result, path = _save(agent, _zip({"a.txt": "notes " * 2000}))
    assert _refused(agent, result, path) and "could not be read in 2 seconds" in result["verification"]


ON_LINUX = pytest.mark.skipif(not sys.platform.startswith("linux"), reason="only Linux has a memory limit that holds")


@ON_LINUX
def test_the_reader_reads_under_the_memory_limit_it_was_given(monkeypatch):
    monkeypatch.setattr(content_verify, "_READER_MEMORY_MB", 96)
    facts = content_verify._read_archive(_zip({"a.txt": "notes " * 2000}))
    assert (facts["limit"], facts["ended"]) == (96 << 20, "done")


@ON_LINUX
def test_a_list_of_entries_that_needs_too_much_memory_is_not_checked(agent, monkeypatch):
    """Whatever the archive declares: the list is read under the limit, and empty entries count too."""
    monkeypatch.setattr(content_verify, "_READER_MEMORY_MB", 48)
    data = _zip({f"{n}": "" for n in range(70_000)}, zipfile.ZIP_STORED)
    assert content_verify._read_archive(data)["limit"] == 48 << 20
    result, path = _save(agent, data)
    assert _refused(agent, result, path) and "MB of memory" in result["verification"]


@ON_LINUX
@pytest.mark.parametrize("method", [zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA])
def test_an_entry_whose_method_unpacks_a_whole_block_at_once_is_read_under_the_limit(monkeypatch, method):
    """The limit is the kernel's, so it is enough to see that it holds in the reader: then
    the entry is read within it, or the reader runs out of memory and the file is not checked."""
    monkeypatch.setattr(content_verify, "_READER_MEMORY_MB", 64)
    data = _zip({"zeros.bin": b"\0" * (200 * MB)}, method)
    facts = content_verify._read_archive(data)
    assert facts["limit"] == 64 << 20 and facts["ended"] in ("memory", "done")
    verdict = ContentVerifier().verify_data(data, expected_type=content_verify.FileType.ZIP)
    assert (verdict.status.value, "MB of memory" in verdict.message) in {("unknown", True), ("valid", False)}


@ON_LINUX
def test_a_limit_that_the_system_refuses_means_that_nothing_is_read(agent, monkeypatch):
    monkeypatch.setattr(content_verify, "_READER_MEMORY_MB", 2**70)  # More than any system takes.
    data = _zip({"a.txt": "notes " * 2000})
    facts = content_verify._read_archive(data)
    assert facts["limit"] == "refused" and "entries" not in facts
    result, path = _save(agent, data)
    assert _refused(agent, result, path) and "no memory limit" in result["verification"]


@pytest.mark.parametrize("platform, reads", [("linux", False), ("darwin", True), ("win32", True)])
def test_without_a_limit_only_a_system_that_has_none_reads_the_archive(monkeypatch, capsys, platform, reads):
    from blackreach import archive_reader

    def denied(*_args):
        raise OSError(1, "Operation not permitted")

    # A stand-in for the module, which Windows does not have.
    monkeypatch.setitem(sys.modules, "resource", SimpleNamespace(RLIMIT_AS=9, setrlimit=denied))
    monkeypatch.setattr(archive_reader.sys, "platform", platform)
    opened = []
    monkeypatch.setattr(archive_reader, "check", lambda *args: opened.append(args))
    with open(__file__, "rb") as stream:
        archive_reader.main(["64", "1", "1"], stream)
    said = capsys.readouterr().out
    assert bool(opened) is reads and ('"refused"' in said) is not reads


def test_a_limit_that_is_accepted_and_does_not_hold_counts_as_none(monkeypatch):
    from blackreach import archive_reader

    unchanged = SimpleNamespace(RLIMIT_AS=9, setrlimit=lambda *_args: None, getrlimit=lambda _which: (-1, -1))
    monkeypatch.setitem(sys.modules, "resource", unchanged)
    assert archive_reader._limit_memory(64) == 0
    held = SimpleNamespace(RLIMIT_AS=9, setrlimit=lambda *_args: None, getrlimit=lambda _which: (64 << 20, 64 << 20))
    monkeypatch.setitem(sys.modules, "resource", held)
    assert archive_reader._limit_memory(64) == 64 << 20


@pytest.mark.parametrize("broken", ["no room for the copy", "no process"])
def test_a_reader_that_cannot_be_started_means_not_checked_and_no_error(agent, monkeypatch, broken):
    def fail(*_args, **_kwargs):
        raise OSError(28, "No space left on device")

    target = "TemporaryFile" if broken == "no room for the copy" else None
    if target:
        monkeypatch.setattr(content_verify.tempfile, "TemporaryFile", fail)
    else:
        monkeypatch.setattr(content_verify.subprocess, "Popen", fail)
    result, path = _save(agent, _zip({"a.txt": "notes " * 2000}))
    assert _refused(agent, result, path) and "the reader could not be started" in result["verification"]


def _epub(extra: dict) -> bytes:
    container = '<?xml version="1.0"?><container><rootfiles><rootfile full-path="book.opf"/></rootfiles></container>'
    return _zip({"mimetype": "application/epub+zip", "META-INF/container.xml": container, "book.opf": "<package/>", **extra})


def test_a_large_book_is_kept_and_a_book_that_is_a_bomb_is_refused(agent):
    agent._current_goal = "Download the EPUB"
    result, path = _save(agent, _epub({f"image{n}.jpg": os.urandom(MB // 2) for n in range(3)}), "epub")
    assert _kept(agent, result, path)
    result, path = _save(agent, _epub({"chapter.xhtml": b"\0" * (64 * MB), "cover.jpg": os.urandom(6000)}), "epub")
    assert result.get("skipped") is True and not path.exists() and "times its own size" in result["verification"]


def test_a_book_whose_first_part_is_damaged_is_refused(agent):
    agent._current_goal = "Download the EPUB"
    book = _damage(_epub({f"image{n}.jpg": os.urandom(MB // 2) for n in range(3)}), b"META-INF/container.xml")
    result, path = _save(agent, book, "epub")
    assert _refused(agent, result, path) and result["reason"] == "corrupted"


def test_a_book_with_nothing_but_its_marks_is_refused(agent):
    """The container says where the book is. It is not the book."""
    agent._current_goal = "Download the EPUB"
    empty = _zip({"mimetype": "application/epub+zip", "META-INF/container.xml": "<container/>", "pad.bin": os.urandom(6000)})
    result, path = _save(agent, empty, "epub")
    assert _refused(agent, result, path) and "no content files" in result["verification"]


def test_the_first_part_of_a_book_is_read_once_and_in_pieces(monkeypatch, capsys):
    from blackreach import archive_reader

    book = _epub({"chapter.xhtml": "<p>text</p>"})
    opened = []
    real_open = zipfile.ZipFile.open

    def note(archive, name, *args, **kwargs):
        opened.append(getattr(name, "filename", name))
        return real_open(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", note)
    monkeypatch.setattr(zipfile.ZipFile, "read", lambda *_args: pytest.fail("an entry was read whole"))
    archive_reader.check(io.BytesIO(book), 1000, 10**12, 10**6)
    assert opened.count("META-INF/container.xml") == 1 and '"done": true' in capsys.readouterr().out


def _two_containers() -> bytes:
    """A book with two entries named META-INF/container.xml. A lookup by name finds the last."""
    import warnings

    data = io.BytesIO()
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")  # zipfile warns of the duplicate name, which is the point.
        with zipfile.ZipFile(data, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("mimetype", "application/epub+zip")
            archive.writestr("META-INF/container.xml", "<container>first, to be damaged</container>" * 50)
            archive.writestr("book.opf", "<package/>")
            archive.writestr("chapter.xhtml", os.urandom(6000))
            archive.writestr("META-INF/container.xml", "<container>last and readable</container>" * 50)
    return data.getvalue()


@pytest.mark.parametrize("damaged", [True, False])
def test_a_book_with_two_containers_is_refused_whether_the_one_not_found_by_name_is_damaged_or_not(agent, damaged):
    agent._current_goal = "Download the EPUB"
    book = _two_containers()
    if damaged:
        book = _damage(book, b"META-INF/container.xml")  # The first one, which no lookup by name opens.
    result, path = _save(agent, book, "epub")
    assert _refused(agent, result, path) and result["reason"] == "corrupted"


def test_the_container_is_read_by_its_own_entry_and_every_other_entry_is_read_too(monkeypatch, capsys):
    from blackreach import archive_reader

    book = _epub({"chapter.xhtml": "<p>text</p>"})
    read = []
    monkeypatch.setattr(archive_reader, "_read_entry", lambda _archive, entry: read.append(entry))
    archive_reader.check(io.BytesIO(book), 1000, 10**12, 10**6)
    assert all(isinstance(entry, zipfile.ZipInfo) for entry in read)
    assert [entry.filename for entry in read] == ["META-INF/container.xml", "mimetype", "book.opf", "chapter.xhtml"]
