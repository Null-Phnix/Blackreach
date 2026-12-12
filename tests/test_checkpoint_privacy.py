"""SQLite resume needs action outcomes, never input fields or model notes."""

import json
from unittest.mock import MagicMock, patch

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.memory import PersistentMemory, SessionMemory

PAGE = "https://example.org/fixture"
TYPED = "synthetic-input-9825"
NOTE = "synthetic-model-note-8381"
DETAIL = "synthetic-failure-6804"


def test_checkpoint_minimizes_action_payload_without_changing_live_state(tmp_path):
    original = SessionMemory()
    original.add_action(
        {"action": "type", "args": {"text": TYPED}, "thought": NOTE, "success": True}
    )
    original.add_action({"action": "click", "selector": TYPED, "error": DETAIL, "success": False})
    original.add_action({"action": NOTE, "args": {"unexpected": [TYPED]}})
    original.add_failure(DETAIL)
    with PersistentMemory(tmp_path / "session.db") as db:
        session_id = db.start_session("Fixture")
        db.save_session_state(session_id, "Fixture", 3, PAGE, original)
        saved = db._conn.execute("SELECT memory_json FROM session_state").fetchone()[0]
        assert all(value not in saved for value in (TYPED, NOTE, DETAIL))
        assert original.actions_taken[0]["args"]["text"] == TYPED
        assert original.last_failure == DETAIL
        memory = db.load_session_state(session_id)["session_memory"]
        assert [entry["action"] for entry in memory.actions_taken] == ["type", "click", "unknown"]
        assert [entry["success"] for entry in memory.actions_taken] == [True, False, False]
        assert memory.action_count == 3 and len(memory.failures) == 1


def test_old_checkpoint_is_filtered_on_read_and_rewritten_on_next_save(tmp_path):
    with PersistentMemory(tmp_path / "session.db") as db:
        sid = db.start_session("Fixture")
        db.save_session_state(sid, "Fixture", 1, PAGE, SessionMemory())
        old = json.dumps(
            {
                "actions_taken": [
                    {
                        "action": "type",
                        "args": {"text": TYPED},
                        "thought": NOTE,
                        "success": False,
                        "error": DETAIL,
                    }
                ],
                "failures": [DETAIL],
            }
        )
        db._conn.execute("UPDATE session_state SET memory_json = ?", (old,))
        db._conn.commit()
        mem = db.load_session_state(sid)["session_memory"]
        assert mem.action_count_estimated and mem.action_count == 1
        assert all(v not in str(mem.to_dict()) for v in (TYPED, NOTE, DETAIL))
        assert db._conn.execute("SELECT memory_json FROM session_state").fetchone()[0] == old
        db.save_session_state(sid, "Fixture", 1, PAGE, mem)
        clean = db._conn.execute("SELECT memory_json FROM session_state").fetchone()[0]
        assert all(v not in clean for v in (TYPED, NOTE, DETAIL))


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    with patch("blackreach.agent.LLM"):
        agent = Agent(
            agent_config=AgentConfig(
                max_steps=1,
                use_adaptive=False,
                memory_db=tmp_path / "engine.db",
                download_dir=tmp_path / "files",
            )
        )
    agent.llm.config.context_size = "large"
    agent.hand = MagicMock()
    agent.hand.get_url.return_value = PAGE
    agent.hand.get_title.return_value = "Report"
    agent.hand.get_html.return_value = "<html><body>Report</body></html>"
    agent.ensure_browser = lambda: True
    agent.check_browser_health = lambda: True
    agent.detector = MagicMock()
    agent.detector.detect_challenge.return_value.detected = False
    yield agent
    agent.persistent_memory.close()


@pytest.mark.parametrize("action", ["type", "input", "enter", "search"])
@pytest.mark.parametrize("fails", [True, False])
def test_input_does_not_become_a_learned_target_or_checkpoint(agent, tmp_path, action, fails):
    agent.llm.generate.return_value = json.dumps(
        {"action": action, "args": {"text": TYPED, "submit": False}, "thought": NOTE}
    )
    agent.hand.page.locator.return_value.count.return_value = 1
    if fails:
        agent.hand.type.side_effect = OSError(f"fixture rejected {TYPED}")
    result = agent.run("Enter the test value", quiet=True, start_url=PAGE)
    assert result["resumable"] and result["actions_taken"] == 1
    agent.hand.page.locator.assert_called_once_with("input")
    agent.hand.type.assert_called_once_with("input", TYPED)
    persisted = "\n".join(agent.persistent_memory._conn.iterdump())
    logs = "\n".join(path.read_text() for path in (tmp_path / "logs").glob("*.jsonl"))
    for marker in (NOTE, TYPED):
        assert marker not in persisted
        assert marker not in logs
        assert marker not in str(agent._action_history)
    saved = agent.persistent_memory.load_session_state(result["session_id"])["session_memory"]
    assert saved.actions_taken[0]["success"] is (not fails)


def test_skipped_download_is_an_attempt_without_a_successful_selector(agent, tmp_path):
    agent.llm.generate.return_value = json.dumps(
        {"action": "download", "args": {"selector": "#pdf"}}
    )
    agent._execute_action = MagicMock(
        return_value={"action": "download", "skipped": True, "reason": "wrong_format"}
    )
    result = agent.run("Download the report", quiet=True, start_url=PAGE)
    assert result["actions_taken"] == 1 and not result["success"]
    mem = agent.persistent_memory.load_session_state(result["session_id"])["session_memory"]
    assert mem.actions_taken[0]["skipped"] and not mem.actions_taken[0]["success"]
    assert not agent.persistent_memory.get_best_patterns("example.org", "selector")
    assert agent.action_tracker.get_stats_summary()["total_successes"] == 0
    events = [
        json.loads(line)
        for path in (tmp_path / "logs").glob("*.jsonl")
        for line in path.read_text().splitlines()
    ]
    action = next(entry["data"] for entry in events if entry["event"] == "act")
    assert action["success"] is False and action["args"]["skipped"] is True


@pytest.mark.parametrize("browser_error", [True, False])
def test_api_close_releases_persistent_memory_even_on_browser_error(agent, browser_error):
    from blackreach.api import BlackreachAPI

    api = BlackreachAPI()
    api._agent = agent
    api._initialized = True
    if browser_error:
        agent.hand.sleep.side_effect = OSError("fixture cleanup failed")
        with pytest.raises(OSError):
            api.close()
    else:
        api.close()
    assert agent.persistent_memory._conn is None
    assert api._agent is None and not api._initialized
    api.close()
    agent.hand.sleep.assert_called_once()
