"""Archive reader failures are ordinary verification failures, without member details."""

import contextlib
import io
import lzma
import zipfile
import zlib
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from blackreach import archive_reader, content_verify
from blackreach.agent_actions import _accept_download
from blackreach.artifact_files import ArtifactRejectedError, DownloadRoot
from blackreach.artifact_requirements import ArtifactRequirement
from blackreach.content_verify import (
    ContentVerifier,
    FileType,
    VerificationStatus,
    compute_hash,
    matches_download,
    verify_open_download,
)

PRIVATE = "private-fixture-chapter.xhtml"


def document():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr("META-INF/container.xml", "<container/>")
        archive.writestr(PRIVATE, "<p>Local chapter</p>", compress_type=zipfile.ZIP_DEFLATED)
        archive.writestr("attachment.txt", b"fixture bytes" * 500)
    return stream.getvalue()


def read_in_this_process(data):
    """What the archive reader says, without its own process, so that a test can make zipfile fail."""
    said = io.StringIO()
    with contextlib.redirect_stdout(said):
        archive_reader.check(
            io.BytesIO(data), len(data), content_verify._BOMB_UNPACKED_BYTES, content_verify._BOMB_RATIO
        )
    return content_verify._facts_said(said.getvalue().encode(), True)


def fail_member(monkeypatch, member, error):
    original = zipfile.ZipFile.open
    monkeypatch.setattr(content_verify, "_read_archive", read_in_this_process)

    def read(archive, name, *args, **kwargs):
        if getattr(name, "filename", name) == member:
            raise error(f"Private parser diagnostics for {PRIVATE}")
        return original(archive, name, *args, **kwargs)

    monkeypatch.setattr(zipfile.ZipFile, "open", read)


@pytest.mark.parametrize("kind", [FileType.ZIP, FileType.EPUB])
def test_readable_archive_stays_valid(kind):
    result = ContentVerifier().verify_data(document(), kind)
    assert result.status == VerificationStatus.VALID
    assert result.file_type == kind


@pytest.mark.parametrize("kind", [FileType.ZIP, FileType.EPUB])
@pytest.mark.parametrize("member", ["mimetype", PRIVATE])
@pytest.mark.parametrize(
    "error", [RuntimeError, NotImplementedError, EOFError, OSError, zlib.error, lzma.LZMAError]
)
def test_archive_and_codec_failures_do_not_escape_or_leak_details(monkeypatch, kind, member, error):
    data = document()
    fail_member(monkeypatch, member, error)
    result = ContentVerifier().verify_data(data, kind)
    assert result.status == VerificationStatus.CORRUPTED
    assert PRIVATE not in result.message and len(result.message) < 100
    assert result.details == {}


@pytest.mark.parametrize("kind", [FileType.ZIP, FileType.EPUB])
def test_real_crc_failure_does_not_echo_the_member_name(kind):
    data = document().replace(b"fixture bytes", b"damaged bytes", 1)
    result = ContentVerifier().verify_data(data, kind)
    assert result.status == VerificationStatus.CORRUPTED
    assert "attachment.txt" not in result.message


@pytest.mark.parametrize("kind", ["zip", "epub"])
@pytest.mark.parametrize("error", [RuntimeError, NotImplementedError])
def test_actions_receipts_and_resume_reject_the_same_unreadable_archive(
    tmp_path, monkeypatch, kind, error
):
    data = document()
    fail_member(monkeypatch, PRIVATE, error)
    path = tmp_path / f"example.{kind}"
    path.write_bytes(data)
    root = DownloadRoot.capture(tmp_path)
    policy = ArtifactRequirement(kind)
    digest = compute_hash(data)
    assert not matches_download(tmp_path, path.name, digest, policy)
    with root.open(path.name) as artifact, pytest.raises(ArtifactRejectedError) as rejected:
        verify_open_download(artifact, digest, policy)
    assert rejected.value.reason == "corrupted" and PRIVATE not in str(rejected.value)
    assert path.read_bytes() == data

    agent = SimpleNamespace(content_verifier=ContentVerifier(), _record_download=Mock())
    receipt = {"filename": path.name, "path": str(path), "hash": digest, "size": len(data)}
    with pytest.raises(ArtifactRejectedError) as rejected:
        _accept_download(agent, receipt, "https://example.org/file", root, policy)
    assert rejected.value.reason == "corrupted" and PRIVATE not in str(rejected.value)
    agent._record_download.assert_not_called()


@pytest.mark.parametrize("kind", [FileType.ZIP, FileType.EPUB])
def test_interrupt_during_verification_still_propagates(monkeypatch, kind):
    data = document()
    fail_member(monkeypatch, "mimetype", KeyboardInterrupt)
    with pytest.raises(KeyboardInterrupt):
        ContentVerifier().verify_data(data, kind)
