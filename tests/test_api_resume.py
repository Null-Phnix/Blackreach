"""Continuation across separate Python callers and the durable SQLite boundary."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from blackreach.agent import AgentCallbacks
from blackreach.api import ApiConfig, BlackreachAPI
from blackreach.exceptions import SessionNotFoundError
from blackreach.llm import LLMConfig
from blackreach.memory import PersistentMemory, SessionMemory

PAGE = "https://example.org/report"
GOAL = "Summarize the report"


def setup_caller(config, *decisions):
    instance = BlackreachAPI(config)
    with patch("blackreach.agent.LLM"):
        agent = instance._get_agent()
    agent.llm.config.context_size = "large"
    agent.llm.generate.side_effect = [json.dumps(d) for d in decisions]
    agent.config.use_adaptive = False
    agent.hand = MagicMock()
    agent.hand.get_url.return_value = PAGE
    agent.hand.get_title.return_value = "Report"
    agent.hand.get_html.return_value = "<html><body>Monthly report</body></html>"
    agent.detector = MagicMock()
    agent.detector.detect_challenge.return_value.detected = False
    agent.ensure_browser = MagicMock(return_value=True)
    agent.check_browser_health = lambda: True
    return instance, agent


@pytest.fixture
def config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    return ApiConfig(
        memory_db=tmp_path / "work.db",
        max_steps=1,
        download_dir=tmp_path / "files",
        llm_config=LLMConfig(),
    )


def test_python_api_round_trip_uses_database_goal_without_replaying_action(config):
    first, _ = setup_caller(config, {"action": "scroll"})
    with first:
        stopped = first.browse(GOAL, start_url=PAGE)
    assert stopped.resumable and stopped.status == "max_steps"
    assert stopped.steps_taken == stopped.actions_taken == 1
    checkpoint_id = stopped.metadata["checkpoint_id"]
    assert len(checkpoint_id) == 32
    assert Path(config.memory_db).exists() and not Path("memory.db").exists()

    second, agent = setup_caller(config, {"action": "done", "result": "The report covers May."})
    observer = MagicMock()
    original = agent.callbacks.on_step = MagicMock()
    with second:
        completed = second.resume(
            stopped.session_id,
            max_steps=3,
            expected_checkpoint_id=checkpoint_id,
            on_progress=observer,
        )
        assert agent.callbacks.on_step is original
        assert observer.call_args_list[0].args == (2, 3, "step")
        assert agent.persistent_memory.load_session_state(stopped.session_id) is None
    assert completed.success and completed.goal == GOAL
    assert completed.session_id == stopped.session_id
    assert completed.steps_taken == 2 and completed.actions_taken == 1
    assert completed.result == "The report covers May."
    assert not completed.metadata.get("checkpoint_id")
    agent.hand.goto.assert_called_once_with(PAGE)
    agent.hand.scroll.assert_not_called()


def test_stale_caller_cannot_claim_a_newer_checkpoint(config):
    first, _ = setup_caller(config, {"action": "scroll"})
    with first:
        stopped = first.browse(GOAL, start_url=PAGE)
    first_id = stopped.metadata["checkpoint_id"]
    second, _ = setup_caller(config, {"action": "scroll"})
    with second:
        more = second.resume(stopped.session_id, max_steps=2, expected_checkpoint_id=first_id)
    assert more.resumable and more.metadata["checkpoint_id"] != first_id
    third, agent = setup_caller(config, {"action": "done", "result": "Stale"})
    with third:
        outdated = third.resume(stopped.session_id, max_steps=3, expected_checkpoint_id=first_id)
        assert not outdated.success and not outdated.resumable
        assert outdated.stop_reason == "stale_checkpoint" and outdated.status == "error"
        assert not outdated.goal and not outdated.metadata.get("checkpoint_id")
        assert outdated.actions_taken == outdated.steps_taken == 0
        agent.ensure_browser.assert_not_called()
        agent.llm.generate.assert_not_called()
        saved = agent.persistent_memory.load_session_state(stopped.session_id)
        assert saved["checkpoint_id"] == more.metadata["checkpoint_id"]
        assert saved["current_step"] == 2


def test_pause_hook_stops_before_a_decision_and_can_resume(config):
    first, agent = setup_caller(config)
    assert AgentCallbacks().should_pause is None
    agent.callbacks.should_pause = lambda: True
    with first:
        paused = first.browse(GOAL, start_url=PAGE)
    assert paused.status == "paused" and paused.steps_taken == paused.actions_taken == 0
    assert paused.resumable and paused.metadata["checkpoint_id"]
    agent.llm.generate.assert_not_called()
    second, agent = setup_caller(config, {"action": "done", "result": "Read it."})
    with second:
        completed = second.resume(
            paused.session_id, max_steps=1, expected_checkpoint_id=paused.metadata["checkpoint_id"]
        )
    assert completed.success and completed.steps_taken == 1


def test_resume_navigation_failure_keeps_the_current_id(config):
    with PersistentMemory(config.memory_db) as db:
        sid = db.start_session(GOAL)
        checkpoint_id = db.save_session_state(sid, GOAL, 2, PAGE, SessionMemory())
    api, agent = setup_caller(config)
    agent.hand.goto.side_effect = OSError("offline")
    with api:
        result = api.resume(sid, max_steps=4, expected_checkpoint_id=checkpoint_id)
        assert result.resumable and result.stop_reason == "navigation_failed"
        assert result.metadata["checkpoint_id"] == checkpoint_id
        assert agent.persistent_memory.load_session_state(sid)["checkpoint_id"] == checkpoint_id
        agent.llm.generate.assert_not_called()


def test_missing_checkpoint_never_starts_over(config):
    api, agent = setup_caller(config)
    with api:
        result = api.resume(123, max_steps=5)
    assert not result.success and result.stop_reason == "state_load_failed"
    assert not result.resumable and result.session_id == 123
    agent.ensure_browser.assert_not_called()
    agent.llm.generate.assert_not_called()


@pytest.mark.parametrize(
    ("sid", "steps"), [(True, 5), (0, 5), ("7", 5), (1, False), (2, 1.5), (3, -1)]
)
def test_invalid_resume_is_rejected_before_constructing_provider(sid, steps):
    api = BlackreachAPI()
    api._get_agent = MagicMock()
    result = api.resume(sid, max_steps=steps)
    assert not result.success and result.stop_reason == "invalid_request"
    api._get_agent.assert_not_called()


def test_resume_callback_is_scoped_even_when_session_disappears():
    api = BlackreachAPI()
    agent = MagicMock()
    original = agent.callbacks.on_step
    agent.resume.side_effect = SessionNotFoundError("5")
    api._get_agent = lambda: agent
    result = api.resume(5, max_steps=8, on_progress=MagicMock())
    assert agent.callbacks.on_step is original
    assert result.stop_reason == "state_load_failed"
    agent.run.assert_not_called()
