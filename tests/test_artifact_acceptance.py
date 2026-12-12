"""Real temporary files and SQLite receipts. The browser and model never run."""

import io
import os
import zipfile
from unittest.mock import Mock

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.artifact_requirements import ArtifactRequirement
from blackreach.content_verify import ContentVerifier, compute_hash, matches_download

URL = "https://example.org/save"
PDF = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * 1500 + b"\n%%EOF"
OTHER_PDF = PDF.replace(b"1.7", b"1.6")
HTML = b"<!DOCTYPE html><html><body>" + b"An article. " * 120 + b"</body></html>"
DIGEST = compute_hash(PDF)


def archive_bytes():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("readme.txt", "ordinary ZIP")
    return stream.getvalue()


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.agent.LLM", Mock)
    config = AgentConfig(
        use_adaptive=False, memory_db=tmp_path / "memory.db", download_dir=tmp_path / "files"
    )
    config.download_dir.mkdir()
    agent = Agent(agent_config=config)
    agent._current_goal = "Download the PDF, not HTML"
    agent._artifact_requirement = None
    agent.hand = Mock()
    agent.hand.get_url.return_value = "https://example.org/article"
    agent.content_verifier = ContentVerifier()
    agent.source_manager = Mock()
    yield agent
    agent.persistent_memory.close()


def set_receipt(agent, path, data):
    receipt = dict(
        path=str(path), filename=path.name, size=len(data), hash=compute_hash(data), url=URL
    )
    agent.hand.download_link.return_value = receipt
    agent.hand.click_and_download.return_value = receipt
    return receipt


def reject(agent, reason, **args):
    result = agent._execute_action("download", args or {"url": URL})
    assert result["skipped"] and result["reason"] == reason
    assert result["verification"]
    assert agent.session_memory.downloaded_files == []
    assert agent.persistent_memory.get_downloads() == []
    return result


@pytest.mark.parametrize("target", [{"url": URL}, {"selector": "#save"}])
@pytest.mark.parametrize(
    ("name", "data"),
    [("landing.html", HTML), ("file.zip", archive_bytes()), ("download", HTML)],
    ids=["html", "zip", "suffixless"],
)
def test_inferred_pdf_rejects_other_formats_without_an_action_hint(agent, target, name, data):
    path = agent.config.download_dir / name
    path.write_bytes(data)
    set_receipt(agent, path, data)
    reject(agent, "wrong_format", **target)
    assert not path.exists()


@pytest.mark.parametrize("target", [{"url": URL}, {"selector": "#save"}])
@pytest.mark.parametrize("hint", [{"expected_type": "html"}, {"sha256": "00" * 32}])
def test_conflicting_action_cannot_replace_a_caller_constraint(agent, target, hint):
    agent._current_goal = "Save this report"
    agent._artifact_requirement = ArtifactRequirement("pdf", DIGEST)
    reject(agent, "requirement_conflict", **target, **hint)
    agent.hand.download_link.assert_not_called()
    agent.hand.click_and_download.assert_not_called()


def test_conflicting_action_cannot_override_the_goal(agent):
    reject(agent, "requirement_conflict", selector="#save", expected_type="html")
    agent.hand.click_and_download.assert_not_called()


@pytest.mark.parametrize("target", [{"url": URL}, {"selector": "#save"}])
def test_matching_bytes_have_one_normalized_receipt(agent, target):
    path = agent.config.download_dir / "download"
    path.write_bytes(PDF)
    set_receipt(agent, path, PDF)["hash"] = DIGEST.upper()
    agent._artifact_requirement = ArtifactRequirement("PDF", DIGEST.upper())
    result = agent._execute_action("download", {**target, "expected_type": "pdf"})
    assert result["filename"] == "download" and path.read_bytes() == PDF
    assert agent.session_memory.download_hashes == {"download": DIGEST}
    rows = agent.persistent_memory.get_downloads()
    assert len(rows) == 1 and rows[0]["file_hash"] == DIGEST


def test_an_explicitly_empty_saved_contract_is_not_reinterpreted(agent):
    agent._artifact_requirement = ArtifactRequirement()
    path = agent.config.download_dir / "article.html"
    path.write_bytes(HTML)
    set_receipt(agent, path, HTML)
    result = agent._execute_action("download", {"url": URL})
    assert result["filename"] == path.name and path.read_bytes() == HTML


def test_same_length_valid_pdf_with_wrong_digest_does_not_count(agent):
    path = agent.config.download_dir / "download"
    path.write_bytes(OTHER_PDF)
    set_receipt(agent, path, OTHER_PDF)
    agent._artifact_requirement = ArtifactRequirement(sha256=DIGEST)
    result = reject(agent, "sha256_mismatch")
    assert "SHA-256" in result["verification"]


def test_missing_and_wrong_content_produce_different_reasons(agent):
    path = agent.config.download_dir / "missing"
    set_receipt(agent, path, PDF)
    assert "does not exist" in reject(agent, "invalid")["verification"]


@pytest.mark.parametrize("prior", [HTML, OTHER_PDF])
def test_incompatible_history_for_the_same_url_cannot_block_a_matching_download(agent, prior):
    original = agent.config.download_dir / "old"
    original.write_bytes(prior)
    agent.persistent_memory.add_download(original.name, url=URL, file_hash=compute_hash(prior))
    if prior == OTHER_PDF:
        agent._artifact_requirement = ArtifactRequirement(sha256=DIGEST)
    path = agent.config.download_dir / "new"
    path.write_bytes(PDF)
    set_receipt(agent, path, PDF)
    result = agent._execute_action("download", {"url": URL})
    assert result["filename"] == "new"
    assert agent.session_memory.download_hashes == {"new": DIGEST}
    assert original.read_bytes() == prior


@pytest.mark.parametrize("data", [PDF, HTML])
@pytest.mark.parametrize("kind", ["outside", "traversal", "linked_parent", "symlink", "hardlink"])
def test_external_paths_cannot_be_credited_or_cleaned_up(agent, tmp_path, data, kind):
    root = agent.config.download_dir
    other = tmp_path / "other"
    other.mkdir()
    original = other / "file"
    original.write_bytes(data)
    path = root / "file"
    if kind == "outside":
        path = original
    elif kind == "traversal":
        path = root / ".." / "other" / "file"
    elif kind == "linked_parent":
        (root / "link").symlink_to(other, target_is_directory=True)
        path = root / "link" / "file"
    elif kind == "symlink":
        path.symlink_to(original)
    else:
        path.hardlink_to(original)
    set_receipt(agent, path, data)
    reject(agent, "unsafe_path")
    assert original.read_bytes() == data and path.exists()
    assert not matches_download(
        root, str(path.relative_to(root)) if path != original else str(path), compute_hash(data)
    )


def test_symlinked_download_root_is_rejected_before_transport(agent, tmp_path):
    root = agent.config.download_dir
    root.rmdir()
    root.symlink_to(tmp_path, target_is_directory=True)
    reject(agent, "unsafe_path")
    agent.hand.download_link.assert_not_called()
    assert root.is_symlink()


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="POSIX only")
def test_pipe_is_rejected_without_opening_or_deleting_it(agent):
    path = agent.config.download_dir / "pipe"
    os.mkfifo(path)
    set_receipt(agent, path, PDF)
    reject(agent, "unsafe_path")
    assert path.is_fifo()


def test_wrong_format_replacement_before_verification_is_preserved(agent):
    path = agent.config.download_dir / "file"
    set_receipt(agent, path, PDF)
    path.write_bytes(HTML)
    reject(agent, "download changed")
    assert path.read_bytes() == HTML


@pytest.mark.parametrize("data", [PDF, HTML])
@pytest.mark.parametrize("replacement", ["identical", "symlink", "in_place", "directory"])
def test_in_flight_replacement_never_receives_credit_or_cleanup(
    agent, tmp_path, data, replacement, monkeypatch
):
    root = agent.config.download_dir
    path = root / "file"
    path.write_bytes(data)
    set_receipt(agent, path, data)
    other = tmp_path / "other"
    other.mkdir()
    original = other / "file"
    original.write_bytes(OTHER_PDF)
    verify = agent.content_verifier.verify_data

    def replace_during_verification(*args):
        checked = verify(*args)
        if replacement == "directory":
            root.rename(tmp_path / "moved")
            root.symlink_to(other, target_is_directory=True)
        elif replacement == "in_place":
            path.write_bytes(OTHER_PDF)
        else:
            path.rename(root / "previous")
            if replacement == "symlink":
                path.symlink_to(original)
            else:
                path.write_bytes(data)
        return checked

    monkeypatch.setattr(agent.content_verifier, "verify_data", replace_during_verification)
    reject(agent, "download changed")
    assert original.read_bytes() == OTHER_PDF
    assert path.read_bytes() == (data if replacement == "identical" else OTHER_PDF)
    if replacement == "directory":
        assert (tmp_path / "moved" / "file").read_bytes() == data
    elif replacement != "in_place":
        assert (root / "previous").read_bytes() == data


def test_duplicate_cleanup_rechecks_the_candidate_after_history_lookup(agent, monkeypatch):
    root = agent.config.download_dir
    original = root / "original"
    original.write_bytes(PDF)
    agent.persistent_memory.add_download(original.name, url=URL, file_hash=DIGEST)
    path = root / "copy"
    path.write_bytes(PDF)
    set_receipt(agent, path, PDF)
    find = agent.persistent_memory.find_downloads

    def replace_during_lookup(**kwargs):
        path.write_bytes(OTHER_PDF)
        return find(**kwargs)

    monkeypatch.setattr(agent.persistent_memory, "find_downloads", replace_during_lookup)
    result = agent._execute_action("download", {"selector": "#save"})
    assert result["skipped"] and result["reason"] == "download changed"
    assert path.read_bytes() == OTHER_PDF and original.read_bytes() == PDF
    assert agent.session_memory.downloaded_files == []
    assert len(agent.persistent_memory.get_downloads()) == 1


def test_reconciliation_checks_format_and_digest_without_deleting_old_files(tmp_path):
    path = tmp_path / "report"
    policy = ArtifactRequirement("pdf", DIGEST.upper())
    path.write_bytes(PDF)
    assert matches_download(tmp_path, path.name, DIGEST.upper(), policy)
    assert not matches_download(tmp_path, path.name, DIGEST, ArtifactRequirement("html"))
    path.write_bytes(OTHER_PDF)
    assert not matches_download(tmp_path, path.name, compute_hash(OTHER_PDF), policy)
    path.write_bytes(HTML)
    assert not matches_download(tmp_path, path.name, compute_hash(HTML), ArtifactRequirement("pdf"))
    assert path.read_bytes() == HTML


def test_action_cannot_weaken_pdf_url_when_owner_did_not_specify_type(agent):
    agent._artifact_requirement = ArtifactRequirement()
    reject(agent, "requirement_conflict", url="/report.PDF?save=1", expected_type="html")
    agent.hand.download_link.assert_not_called()


def test_explicit_owner_type_takes_priority_over_a_misleading_url(agent):
    agent._artifact_requirement = ArtifactRequirement("html")
    path = agent.config.download_dir / "landing"
    path.write_bytes(HTML)
    set_receipt(agent, path, HTML)
    result = agent._execute_action(
        "download", {"url": "/report.PDF?save=1", "expected_type": "html"}
    )
    assert result["filename"] == path.name and path.read_bytes() == HTML


def test_root_replacement_during_transport_is_rejected_before_inspection(agent, tmp_path):
    root = agent.config.download_dir
    other = tmp_path / "other"
    other.mkdir()
    original = other / "file"
    original.write_bytes(HTML)

    def replace_root(url):
        root.rename(tmp_path / "previous")
        root.symlink_to(other, target_is_directory=True)
        return set_receipt(agent, root / "file", HTML)

    agent.hand.download_link.side_effect = replace_root
    reject(agent, "download changed")
    assert original.read_bytes() == HTML and root.is_symlink()
