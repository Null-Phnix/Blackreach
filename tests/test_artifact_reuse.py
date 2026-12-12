"""Reusing exact caller-pinned bytes must never create a second transfer or receipt."""

import hashlib
import json
from unittest.mock import MagicMock

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.artifact_requirements import ArtifactRequirement
from blackreach.run_requirements import RunRequirements
from blackreach.verify_receipt import verify_receipt

PAGE = "https://example.test/index"
URL = "https://example.test/report.pdf"
PDF = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * 1500 + b"\n%%EOF"
DIGEST = hashlib.sha256(PDF).hexdigest()
PIN = RunRequirements(expected_type="pdf", sha256=DIGEST)
SAVE = {"action": "download", "args": {"url": URL}}
DONE = {"action": "done", "args": {"result": "Saved"}}


@pytest.fixture
def make_agent(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(tmp_path / "files"))
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    agents = []
    files = tmp_path / "files"
    files.mkdir()

    def create(*decisions):
        config = AgentConfig(
            download_dir=files,
            memory_db=tmp_path / "memory.db",
            use_adaptive=False,
            max_steps=len(decisions) or 1,
        )
        agent = Agent(agent_config=config)
        agents.append(agent)
        agent.llm.config.context_size = "large"
        agent.llm.generate.side_effect = [json.dumps(item) for item in decisions]
        agent.ensure_browser = lambda: True
        agent.check_browser_health = lambda: True
        agent.hand = MagicMock()
        agent.hand.get_url.return_value = PAGE
        agent.hand.get_title.return_value = "Report"
        agent.hand.get_html.return_value = "<html><body>Report</body></html>"
        agent.detector = MagicMock()
        agent.detector.detect_challenge.return_value.detected = False

        def transfer(url):
            path = files / "new.pdf"
            assert not path.exists()
            path.write_bytes(PDF)
            return dict(url=url, path=str(path), filename=path.name, hash=DIGEST, size=len(PDF))

        agent.hand.download_link.side_effect = transfer
        return agent

    yield create
    for agent in agents:
        agent.persistent_memory.close()


def prior_copy(agent, name="saved.pdf", url=URL):
    path = agent.config.download_dir / name
    path.write_bytes(PDF)
    agent.persistent_memory.add_download(name, url=url, file_hash=DIGEST, file_size=len(PDF))
    return path


def test_identical_fresh_run_reuses_the_exact_file_without_another_history_row(make_agent):
    first = make_agent(SAVE, DONE)
    original = first.run("Download one PDF", quiet=True, start_url=PAGE, requirements=PIN)
    assert original["success"]
    first.persistent_memory.close()
    second = make_agent(SAVE, DONE)
    second.action_tracker.record = MagicMock()
    outcome = second.run("Download one PDF", quiet=True, start_url=PAGE, requirements=PIN)
    assert outcome["success"] and outcome["actions_taken"] == 1
    assert outcome["download_hashes"] == {"new.pdf": DIGEST}
    assert outcome["failures"] == 0 and len(second.persistent_memory.get_downloads()) == 1
    assert verify_receipt(outcome, second.config.download_dir)["integrity"] == "verified"
    second.hand.download_link.assert_not_called()
    second.action_tracker.record.assert_not_called()
    assert second.session_memory.downloaded_urls == []


def test_resume_can_recover_a_different_recorded_copy_of_the_same_bytes(make_agent):
    first = make_agent(SAVE)
    stopped = first.run("Download one PDF", quiet=True, start_url=PAGE, requirements=PIN)
    assert stopped["resumable"] and stopped["downloads"] == ["new.pdf"]
    (first.config.download_dir / "new.pdf").unlink()
    prior_copy(first, "archive.pdf", url="https://example.test/mirror")
    first.persistent_memory.close()

    second = make_agent(SAVE, DONE)
    resumed = second.resume(
        stopped["session_id"],
        max_steps=3,
        quiet=True,
        expected_checkpoint_id=stopped["checkpoint_id"],
    )
    assert resumed["success"] and resumed["downloads"] == ["archive.pdf"]
    assert resumed["download_hashes"] == {"archive.pdf": DIGEST}
    assert len(second.persistent_memory.get_downloads()) == 2
    second.hand.download_link.assert_not_called()


@pytest.mark.parametrize("target", [{"url": URL}, {"selector": "#button"}])
def test_reuse_is_skipped_and_only_credits_one_distinct_copy(make_agent, target):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("pdf", DIGEST)
    original = prior_copy(agent)
    other = prior_copy(agent, "another.pdf")
    for _ in range(2):
        result = agent._execute_action("download", dict(target))
        assert result["skipped"] and result["reused"]
    assert len(agent.session_memory.downloaded_files) == 1
    assert list(agent.session_memory.download_hashes.values()) == [DIGEST]
    assert original.read_bytes() == other.read_bytes() == PDF
    assert len(agent.persistent_memory.get_downloads()) == 2
    agent.hand.download_link.assert_not_called()
    agent.hand.click_and_download.assert_not_called()


def test_updated_copy_can_replace_stale_session_credit_without_double_counting(make_agent):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("pdf", DIGEST)
    original = prior_copy(agent)
    agent._execute_action("download", {"url": URL})
    original.write_bytes(b"unrelated")
    prior_copy(agent, "another.pdf")
    reused = agent._execute_action("download", {"url": URL})
    assert reused["reused"] and reused["filename"] == "another.pdf"
    assert agent.session_memory.downloaded_files == ["another.pdf"]
    assert agent.session_memory.download_hashes == {"another.pdf": DIGEST}
    assert original.read_bytes() == b"unrelated"


@pytest.mark.parametrize("hint", [{}, {"sha256": DIGEST}])
def test_neither_a_matching_url_nor_a_model_hash_can_grant_reuse(make_agent, hint):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("pdf")
    prior_copy(agent)
    result = agent._execute_action("download", {"url": URL, **hint})
    assert result["skipped"] and not result.get("reused")
    assert agent.session_memory.downloaded_files == []
    agent.hand.download_link.assert_not_called()


@pytest.mark.parametrize("case", ["missing", "changed", "linked"])
def test_missing_or_untrusted_history_never_blocks_a_fresh_transfer(make_agent, case):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("pdf", DIGEST)
    path = prior_copy(agent)
    path.unlink()
    if case == "changed":
        path.write_bytes(PDF.replace(b"1.7", b"1.6"))
    if case == "linked":
        outside = path.parent.parent / "outside.pdf"
        outside.write_bytes(PDF)
        path.symlink_to(outside)
    result = agent._execute_action("download", {"url": URL})
    assert result["filename"] == "new.pdf" and not result.get("skipped")
    assert agent.session_memory.download_hashes == {"new.pdf": DIGEST}
    agent.hand.download_link.assert_called_once_with(URL)
    if case == "changed":
        assert path.read_bytes() == PDF.replace(b"1.7", b"1.6")
    if case == "linked":
        assert path.is_symlink() and path.read_bytes() == PDF


def test_matching_hash_still_requires_the_declared_type(make_agent):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("zip", DIGEST)
    original = prior_copy(agent)
    result = agent._execute_action("download", {"url": URL})
    assert result["skipped"] and result["reason"] == "wrong_format"
    assert not agent.session_memory.downloaded_files and original.read_bytes() == PDF
    agent.hand.download_link.assert_called_once_with(URL)


def test_no_directory_scan_for_matching_but_unrecorded_bytes(make_agent):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("pdf", DIGEST)
    untracked = agent.config.download_dir / "untracked.pdf"
    untracked.write_bytes(PDF)
    result = agent._execute_action("download", {"url": URL})
    assert result["filename"] == "new.pdf" and not result.get("reused")
    assert agent.session_memory.downloaded_files == ["new.pdf"]
    assert untracked.read_bytes() == PDF
    agent.hand.download_link.assert_called_once_with(URL)


def test_reuse_cannot_bypass_current_byte_limit(make_agent, monkeypatch):
    agent = make_agent()
    agent._artifact_requirement = ArtifactRequirement("pdf", DIGEST)
    path = prior_copy(agent)
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", str(len(PDF) - 1))
    result = agent._execute_action("download", {"url": URL})
    assert result["reason"] == "too_large" and not result.get("reused")
    assert agent.session_memory.downloaded_files == [] and path.read_bytes() == PDF
    assert len(agent.persistent_memory.get_downloads()) == 1
