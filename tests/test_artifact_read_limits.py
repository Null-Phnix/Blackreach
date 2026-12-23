"""Bounded file verification across transport, action acceptance and checkpoint rechecks."""

from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from blackreach.agent_actions import _accept_download
from blackreach.artifact_files import CHUNK_SIZE, ArtifactRejectedError, DownloadRoot, OpenDownload
from blackreach.artifact_requirements import ArtifactRequirement
from blackreach.content_verify import (
    ContentVerifier,
    compute_hash,
    matches_download,
    verify_open_download,
)
from blackreach.download_transport import DEFAULT_MAX_BYTES, download_byte_limit

LIMIT = "BLACKREACH_MAX_DOWNLOAD_BYTES"
URL = "https://example.org/export"
PDF = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * (2 * CHUNK_SIZE) + b"\n%%EOF"
DIGEST = compute_hash(PDF)
TYPED = ArtifactRequirement("pdf", DIGEST)
UNTYPED = ArtifactRequirement()


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    monkeypatch.delenv(LIMIT, raising=False)
    path = tmp_path / "report"
    path.write_bytes(PDF)
    agent = SimpleNamespace(
        content_verifier=ContentVerifier(),
        persistent_memory=Mock(),
        _record_download=Mock(),
    )
    agent.persistent_memory.has_downloaded.return_value = False
    receipt = {"path": str(path), "filename": path.name, "size": len(PDF), "hash": DIGEST}
    return agent, path, receipt


def observe_reads(monkeypatch, after_first=None):
    """Fail if a code path ever asks for an unbounded read, even on small files."""
    original = DownloadRoot._open_entry
    requests = []

    def open_entry(root, filename, stack):
        artifact = original(root, filename, stack)

        def read(size):
            assert 0 < size <= CHUNK_SIZE
            requests.append(size)
            chunk = artifact.stream.read(size)
            if len(requests) == 1 and after_first:
                after_first()
            return chunk

        stream = SimpleNamespace(
            read=read, seek=artifact.stream.seek, fileno=artifact.stream.fileno
        )
        return replace(artifact, stream=stream)

    monkeypatch.setattr(DownloadRoot, "_open_entry", open_entry)
    return requests


@pytest.mark.parametrize("value", ["", "-1", "0", "1.5", "+8", " 8", "9" * 20, "invalid"])
def test_invalid_limit_fails_closed_without_reading_or_deleting(candidate, monkeypatch, value):
    agent, path, receipt = candidate
    monkeypatch.setenv(LIMIT, value)
    requests = observe_reads(monkeypatch)
    with pytest.raises(OSError, match=LIMIT):
        download_byte_limit()
    for policy in (TYPED, UNTYPED):
        assert not matches_download(path.parent, path.name, DIGEST, policy)
        with pytest.raises(ArtifactRejectedError) as error:
            _accept_download(agent, receipt, URL, DownloadRoot.capture(path.parent), policy)
        assert error.value.reason == "invalid_limit"
    agent._record_download.assert_not_called()
    assert not requests and path.read_bytes() == PDF


@pytest.mark.parametrize("policy", [TYPED, UNTYPED], ids=["typed", "untyped"])
def test_exact_limit_accepts_the_original_bytes_in_bounded_reads(candidate, monkeypatch, policy):
    agent, path, receipt = candidate
    assert download_byte_limit() == DEFAULT_MAX_BYTES
    monkeypatch.setenv(LIMIT, str(len(PDF)))
    requests = observe_reads(monkeypatch)
    assert matches_download(path.parent, path.name, DIGEST.upper(), policy)
    assert sum(requests) >= len(PDF) and sum(requests) % len(PDF) == 0
    requests.clear()
    _accept_download(agent, receipt, URL, DownloadRoot.capture(path.parent), policy)
    assert sum(requests) >= len(PDF) and sum(requests) % len(PDF) == 0
    assert path.read_bytes() == PDF
    agent._record_download.assert_called_once_with(
        filename=path.name, url=URL, file_hash=DIGEST, file_size=len(PDF)
    )


@pytest.mark.parametrize("policy", [None, UNTYPED, ArtifactRequirement(sha256=DIGEST)])
def test_digest_only_reconciliation_never_materializes_the_file(candidate, monkeypatch, policy):
    _, path, _ = candidate
    monkeypatch.setattr(OpenDownload, "read_bytes", Mock(side_effect=AssertionError("full read")))
    assert matches_download(path.parent, path.name, DIGEST, policy)


@pytest.mark.parametrize("policy", [TYPED, UNTYPED], ids=["typed", "untyped"])
def test_oversized_entry_is_never_read_or_cleaned_up(candidate, monkeypatch, policy):
    agent, path, receipt = candidate
    monkeypatch.setenv(LIMIT, str(len(PDF) - 1))
    requests = observe_reads(monkeypatch)
    assert not matches_download(path.parent, path.name, DIGEST, policy)
    root = DownloadRoot.capture(path.parent)
    with root.open(path.name) as artifact, pytest.raises(ArtifactRejectedError) as error:
        verify_open_download(artifact, DIGEST, policy)
    assert error.value.reason == "too_large"
    with pytest.raises(ArtifactRejectedError) as error:
        _accept_download(agent, receipt, URL, root, policy)
    assert error.value.reason == "too_large"
    agent._record_download.assert_not_called()
    assert not requests and path.read_bytes() == PDF


def test_larger_replacement_does_not_trigger_any_read_or_cleanup(candidate, monkeypatch):
    agent, path, receipt = candidate
    monkeypatch.setenv(LIMIT, str(len(PDF)))
    original = path.rename(path.with_name("original"))
    path.write_bytes(b"unrelated" * len(PDF))
    requests = observe_reads(monkeypatch)
    with pytest.raises(ArtifactRejectedError) as error:
        _accept_download(agent, receipt, URL, DownloadRoot.capture(path.parent), TYPED)
    assert error.value.reason == "download changed"
    assert not matches_download(path.parent, path.name, DIGEST, TYPED)
    assert not requests
    assert original.read_bytes() == PDF and path.read_bytes() == b"unrelated" * len(PDF)
    agent._record_download.assert_not_called()


@pytest.mark.parametrize("policy", [TYPED, UNTYPED], ids=["typed", "untyped"])
@pytest.mark.parametrize("operation", ["accept", "reconcile"])
@pytest.mark.parametrize("mutation", ["grow", "shrink", "replace"])
def test_modification_during_a_read_cannot_expand_the_snapshot_or_earn_credit(
    candidate, monkeypatch, policy, operation, mutation
):
    agent, path, receipt = candidate
    monkeypatch.setenv(LIMIT, str(len(PDF)))
    other = b"unrelated bytes"

    def mutate():
        if mutation == "grow":
            with path.open("ab") as handle:
                handle.write(other)
        else:
            if mutation == "replace":
                path.rename(path.with_name("original"))
            path.write_bytes(other)

    requests = observe_reads(monkeypatch, mutate)
    if operation == "accept":
        with pytest.raises(ArtifactRejectedError) as error:
            _accept_download(agent, receipt, URL, DownloadRoot.capture(path.parent), policy)
        assert error.value.reason == "download changed"
    else:
        assert not matches_download(path.parent, path.name, DIGEST, policy)
    assert 0 < sum(requests) <= 2 * len(PDF)
    agent._record_download.assert_not_called()
    assert path.read_bytes() == (PDF + other if mutation == "grow" else other)
    if mutation == "replace":
        assert path.with_name("original").read_bytes() == PDF


@pytest.mark.parametrize(
    ("digest", "policy", "reason"),
    [
        ("bad", UNTYPED, "invalid_receipt"),
        ("f" * 64, UNTYPED, "sha256_mismatch"),
        (DIGEST, ArtifactRequirement(sha256="f" * 64), "sha256_mismatch"),
        (DIGEST, ArtifactRequirement("html"), "wrong_format"),
    ],
)
def test_open_file_verification_explains_the_rejection_without_deleting(
    candidate, digest, policy, reason
):
    _, path, _ = candidate
    with DownloadRoot.capture(path.parent).open(path.name) as artifact:
        with pytest.raises(ArtifactRejectedError) as error:
            verify_open_download(artifact, digest, policy)
        assert error.value.reason == reason
    assert path.read_bytes() == PDF
