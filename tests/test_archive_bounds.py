"""An archive that costs too much to check is "not checked", never good."""

import io
import os
import struct
import zipfile

import pytest

from blackreach import content_verify
from blackreach.content_verify import ContentVerifier, FileType, VerificationStatus


def _zip(members: dict, compression=zipfile.ZIP_DEFLATED) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression) as archive:
        for name, content in members.items():
            archive.writestr(name, content)
    return data.getvalue()


def _epub(extra: dict) -> bytes:
    return _zip({"mimetype": "application/epub+zip", "META-INF/container.xml": "<container/>", **extra})


def _check(data: bytes, kind: FileType = FileType.ZIP):
    return ContentVerifier().verify_data(data, expected_type=kind)


def test_an_archive_within_the_bounds_is_still_good_and_a_damaged_one_still_bad():
    good = _zip({"a.txt": "notes " * 100})
    assert _check(good).status == VerificationStatus.VALID
    start = good.index(b"a.txt") + len(b"a.txt")
    damaged = good[:start] + bytes(byte ^ 0xFF for byte in good[start:start + 8]) + good[start + 8:]
    assert _check(damaged).status == VerificationStatus.CORRUPTED


@pytest.mark.parametrize("kind, make", [
    (FileType.ZIP, lambda: _zip({"zeros.bin": b"\0" * 50_000})),
    (FileType.EPUB, lambda: _epub({"chapter.xhtml": b"\0" * 50_000, "cover.jpg": os.urandom(6000)})),
])
def test_an_archive_that_unpacks_to_too_much_is_not_checked(monkeypatch, kind, make):
    monkeypatch.setattr(content_verify, "_MAX_UNPACKED_BYTES", 20_000)
    result = _check(make(), kind)
    assert result.status == VerificationStatus.UNKNOWN and "was not checked" in result.message


def test_an_archive_with_too_many_entries_is_not_checked_and_its_list_is_never_read(monkeypatch):
    monkeypatch.setattr(content_verify, "_MAX_ARCHIVE_ENTRIES", 5)
    opened = []
    real = zipfile.ZipFile

    def open_archive(*args, **kwargs):
        opened.append(args)
        return real(*args, **kwargs)

    data = _zip({f"{number}.txt": "x" for number in range(6)})
    monkeypatch.setattr(content_verify.zipfile, "ZipFile", open_archive)
    result = _check(data)
    assert result.status == VerificationStatus.UNKNOWN and "entries" in result.message
    assert opened == []


def test_an_archive_that_points_to_a_zip64_list_is_not_checked():
    data = bytearray(_zip({"a.txt": "x"}))
    struct.pack_into("<H", data, data.rfind(b"PK\x05\x06") + 10, 0xFFFF)
    assert _check(bytes(data)).status == VerificationStatus.UNKNOWN


def test_an_archive_that_takes_too_long_is_not_checked(monkeypatch):
    ticks = iter(range(0, 10_000, 10))  # Each look at the clock is ten seconds later.
    monkeypatch.setattr(content_verify.time, "monotonic", lambda: next(ticks))
    result = _check(_zip({"a.txt": "notes " * 100}))
    assert result.status == VerificationStatus.UNKNOWN and "seconds" in result.message
