"""Real SQLite and files, scripted browser and model. No network or provider calls."""

import hashlib
import json
from unittest.mock import MagicMock

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.api import BlackreachAPI
from blackreach.memory import SessionMemory

PAGE = "https://example.org/index"
FILE = "https://example.org/report.pdf"
PDF = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * 1500 + b"\n%%EOF"
DIGEST = hashlib.sha256(PDF).hexdigest()
SAVE = {"action": "download", "args": {"url": FILE}}
DONE = {"action": "done", "args": {"result": "Saved"}}
WAIT = {"action": "wait", "args": {"seconds": 0}}


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    agents = []
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)

    def create(*decisions):
        agent = Agent(
            agent_config=AgentConfig(
                max_steps=len(decisions),
                use_adaptive=False,
                memory_db=tmp_path / "history.db",
                download_dir=tmp_path / "files",
            )
        )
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

        def save(url):
            path = agent.config.download_dir / "report.pdf"
            path.write_bytes(PDF)
            return dict(url=url, filename=path.name, path=str(path), hash=DIGEST, size=len(PDF))

        agent.hand.download_link.side_effect = save
        return agent

    yield create
    for agent in agents:
        agent.persistent_memory.close()


def checkpoint(make_agent):
    first = make_agent(SAVE)
    result = first.run("Download one PDF", start_url=PAGE, quiet=True)
    assert result["status"] == "max_steps" and result["downloads"] == ["report.pdf"]
    first.persistent_memory.close()
    return result["session_id"], first.config.download_dir / "report.pdf"


def test_one_verified_file_has_one_history_row_and_one_checkpoint_receipt(make_agent):
    session_id, _ = checkpoint(make_agent)
    agent = make_agent(DONE)
    rows = agent.persistent_memory.get_downloads()
    assert len(rows) == 1
    assert (rows[0]["file_hash"], rows[0]["file_size"], rows[0]["url"]) == (DIGEST, len(PDF), FILE)
    memory = agent.persistent_memory.load_session_state(session_id)["session_memory"]
    assert memory.download_hashes == {"report.pdf": DIGEST}
    result = agent.resume(session_id, max_steps=2, quiet=True)
    assert result["success"] and result["download_hashes"] == memory.download_hashes
    assert result["actions_taken"] == 1
    agent.hand.download_link.assert_not_called()
    assert agent.persistent_memory.load_session_state(session_id) is None


@pytest.mark.parametrize("change", ["remove", "replace", "link"])
@pytest.mark.parametrize("decision", [DONE, WAIT], ids=["declared", "automatic"])
def test_resume_drops_stale_credit_and_preserves_files(make_agent, change, decision):
    session_id, path = checkpoint(make_agent)
    path.unlink()
    if change == "replace":
        path.write_bytes(PDF.replace(b"1.7", b"1.6"))
    elif change == "link":
        outside = path.parent.parent / "different.pdf"
        outside.write_bytes(PDF)
        path.symlink_to(outside)
    agent = make_agent(decision)
    result = agent.resume(session_id, max_steps=2, quiet=True)
    assert not result["success"] and result["resumable"]
    assert result["downloads"] == [] and result["download_hashes"] == {}
    assert (
        agent.persistent_memory.load_session_state(session_id)["session_memory"].downloaded_files
        == []
    )
    assert "ALREADY DOWNLOADED" not in agent.llm.generate.call_args.args[1]
    if change == "replace":
        assert path.read_bytes() == PDF.replace(b"1.7", b"1.6")
    elif change == "link":
        assert path.is_symlink() and outside.read_bytes() == PDF


@pytest.mark.parametrize("decision", [DONE, WAIT], ids=["declared", "automatic"])
def test_verify_again_when_file_disappears_during_the_decision(make_agent, decision):
    agent = make_agent(SAVE, decision)
    path = agent.config.download_dir / "report.pdf"

    def decide(*args):
        if path.exists():
            path.unlink()
            return json.dumps(decision)
        return json.dumps(SAVE)

    agent.llm.generate.side_effect = decide
    result = agent.run("Download one PDF", start_url=PAGE, quiet=True)
    assert not result["success"] and result["resumable"]
    assert result["downloads"] == []


def test_changed_copy_does_not_block_a_real_replacement(make_agent):
    session_id, path = checkpoint(make_agent)
    path.write_bytes(b"unrelated")
    agent = make_agent(SAVE, DONE)
    replacement = path.with_name("report-2.pdf")
    replacement.write_bytes(PDF)
    agent.hand.download_link.side_effect = None
    agent.hand.download_link.return_value = dict(
        url=FILE, filename=replacement.name, path=str(replacement), hash=DIGEST, size=len(PDF)
    )
    result = agent.resume(session_id, max_steps=3, quiet=True)
    assert result["success"] and result["downloads"] == [replacement.name]
    assert result["download_hashes"] == {replacement.name: DIGEST}
    assert path.read_bytes() == b"unrelated" and replacement.read_bytes() == PDF


def test_failed_history_write_cannot_credit_a_file(make_agent, monkeypatch):
    agent = make_agent(SAVE)
    monkeypatch.setattr(
        agent.persistent_memory, "add_download", MagicMock(side_effect=OSError("full"))
    )
    result = agent.run("Download one PDF", start_url=PAGE, quiet=True)
    assert result["downloads"] == []
    assert (agent.config.download_dir / "report.pdf").read_bytes() == PDF


@pytest.mark.parametrize("history", ["unique", "unrelated", "ambiguous", "unknown"])
def test_legacy_checkpoint_needs_unambiguous_matching_history(make_agent, history):
    session_id, _ = checkpoint(make_agent)
    agent = make_agent(DONE)
    db = agent.persistent_memory
    # Recreate an old snapshot containing only filenames and source URLs.
    urls = [FILE] if history != "unrelated" else ["https://example.org/other"]
    old = {"downloaded_files": ["report.pdf"], "downloaded_urls": urls}
    db._conn.execute("UPDATE session_state SET memory_json = ?", (json.dumps(old),))
    if history == "unknown":
        db._conn.execute("UPDATE downloads SET file_hash = ''")
    if history == "ambiguous":
        db.add_download("report.pdf", url=FILE, file_hash="f" * 64)
    db._conn.commit()
    result = agent.resume(session_id, max_steps=2, quiet=True)
    assert result["success"] is (history == "unique")
    assert result["downloads"] == (["report.pdf"] if history == "unique" else [])


def test_download_receipt_is_available_in_browse_metadata(make_agent):
    agent = make_agent(SAVE, DONE)
    api = BlackreachAPI()
    api._get_agent = lambda: agent
    result = api.browse("Download one PDF", start_url=PAGE)
    assert result.success and result.downloads == ["report.pdf"]
    assert result.metadata["download_hashes"] == {"report.pdf": DIGEST}


def test_checkpoint_counts_distinct_bytes_only(make_agent):
    session_id, path = checkpoint(make_agent)
    agent = make_agent(DONE)
    (path.parent / "second.pdf").write_bytes(PDF)
    names = ["report.pdf", "report.pdf", "second.pdf", "../other.pdf"]
    (path.parent.parent / "other.pdf").write_bytes(PDF)
    memory = SessionMemory(downloaded_files=names, download_hashes=dict.fromkeys(names, DIGEST))
    agent.persistent_memory.save_session_state(
        session_id,
        "Download 2 PDFs",
        1,
        PAGE,
        memory,
        start_url=PAGE,
        max_steps=2,
    )
    result = agent.resume(session_id, quiet=True)
    assert not result["success"] and result["downloads"] == ["report.pdf"]


@pytest.mark.parametrize("key,value", [("hash", "0" * 64), ("size", 1), ("filename", "other.pdf")])
def test_inconsistent_browser_receipt_is_not_counted(make_agent, key, value):
    agent = make_agent(SAVE)
    download = agent.hand.download_link.side_effect

    def inconsistent(url):
        return {**download(url), key: value}

    agent.hand.download_link.side_effect = inconsistent
    result = agent.run("Download one PDF", start_url=PAGE, quiet=True)
    assert result["downloads"] == [] and agent.persistent_memory.get_downloads() == []
    assert (agent.config.download_dir / "report.pdf").read_bytes() == PDF


def test_bad_receipt_shape_preserves_the_checkpoint(make_agent):
    session_id, _ = checkpoint(make_agent)
    agent = make_agent(DONE)
    db = agent.persistent_memory
    db._conn.execute("UPDATE session_state SET memory_json = ?", ('{"download_hashes": []}',))
    db._conn.commit()
    result = agent.resume(session_id, max_steps=2, quiet=True)
    assert result["stop_reason"] == "state_load_failed"
    assert db._conn.execute("SELECT count(*) FROM session_state").fetchone()[0] == 1
    agent.llm.generate.assert_not_called()


def test_same_content_outside_download_dir_cannot_count(make_agent):
    session_id, path = checkpoint(make_agent)
    agent = make_agent(DONE)
    (path.parent.parent / "other.pdf").write_bytes(PDF)
    outside_name = "../other.pdf"
    memory = SessionMemory(downloaded_files=[outside_name], download_hashes={outside_name: DIGEST})
    agent.persistent_memory.save_session_state(
        session_id,
        "Download one PDF",
        1,
        PAGE,
        memory,
        start_url=PAGE,
        max_steps=2,
    )
    result = agent.resume(session_id, quiet=True)
    assert not result["success"] and result["downloads"] == []


def test_download_plus_summary_requires_both_deliverables(make_agent):
    answer = "The report covers May."
    agent = make_agent(SAVE, WAIT, {"action": "done"}, {"action": "done", "result": answer})
    result = agent.run("Download one PDF, then summarize it", start_url=PAGE, quiet=True)
    assert result["success"] and result["steps_taken"] == 4
    assert result["downloads"] == ["report.pdf"] and result["result"] == answer


def test_empty_summary_keeps_a_resumable_checkpoint(make_agent):
    agent = make_agent({"action": "done", "args": {"reason": "Finished reading"}})
    result = agent.run("Summarize this page", start_url=PAGE, quiet=True)
    assert not result["success"] and result["resumable"] and result["status"] == "max_steps"
    resumed = make_agent({"action": "done", "args": {"result": "The report covers May."}})
    end = resumed.resume(result["session_id"], max_steps=2, quiet=True)
    assert end["success"] and end["result"] == "The report covers May."


@pytest.mark.parametrize("goal", ["Get the PDF", "Download the top 1,000 PDFs"])
def test_zero_files_cannot_satisfy_a_positive_request(make_agent, goal):
    result = make_agent(DONE).run(goal, start_url=PAGE, quiet=True)
    assert not result["success"] and result["resumable"]


@pytest.mark.parametrize(
    "goal",
    ["Download three PDFs", "Download 1,000 files", "Download a dozen papers", "Download twenty files"],
)
def test_both_completion_paths_respect_the_planned_count(make_agent, goal):
    agent = make_agent(SAVE, WAIT, DONE)
    result = agent.run(goal, start_url=PAGE, quiet=True)
    assert not result["success"] and result["resumable"] and result["steps_taken"] == 3
    assert result["downloads"] == ["report.pdf"]


@pytest.mark.parametrize(
    "goal",
    ["Download the 2024 paper", "Download 2401.12345", "Download the two thousand twenty-four paper"],
)
def test_identifier_requires_a_file_and_explicit_completion(make_agent, goal):
    agent = make_agent(SAVE, WAIT, DONE)
    result = agent.run(goal, start_url=PAGE, quiet=True)
    assert result["success"] and result["steps_taken"] == 3
    assert result["downloads"] == ["report.pdf"] and result["result"] == "Saved"


def test_file_substring_cannot_end_an_unrelated_task(make_agent):
    agent = make_agent(SAVE, WAIT, DONE)
    result = agent.run(
        "Open the author's profile and list their papers", start_url=PAGE, quiet=True
    )
    assert result["steps_taken"] == 3 and result["result"] == "Saved"


@pytest.mark.parametrize("change", ["missing", "replaced"])
def test_browser_shutdown_cannot_finalize_a_disappeared_delivery(make_agent, change):
    sid, path = checkpoint(make_agent)
    resumed = make_agent(DONE)

    def change_after_decision(**_):
        if change == "missing":
            path.unlink()
        else:
            path.write_bytes(PDF.replace(b"1.7", b"1.6"))

    resumed.hand.sleep.side_effect = change_after_decision
    result = resumed.resume(sid, max_steps=2, quiet=True)
    assert not result["success"] and result["status"] == "error"
    assert result["stop_reason"] == "artifact_changed"
    assert result["resumable"] and result["checkpoint_id"]
    assert not result["downloads"] and not result["download_hashes"]
    saved = resumed.persistent_memory.load_session_state(sid)
    assert saved["current_step"] == 2 and not saved["session_memory"].downloaded_files
    assert saved["checkpoint_id"] == result["checkpoint_id"]
    assert not resumed.persistent_memory.get_session_by_id(sid)["success"]
    if change == "replaced":
        assert path.read_bytes() == PDF.replace(b"1.7", b"1.6")
