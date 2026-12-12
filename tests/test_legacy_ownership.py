"""Legacy checkpoints have no stored ID. Bind reads and writes to the same raw row."""

import importlib.util
import json
import re
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.api import BlackreachAPI
from blackreach.memory import PersistentMemory, SessionMemory

GOAL = "Read this saved report"
PAGE = "https://example.org/report"
OTHER = "https://example.org/other"


@pytest.fixture
def legacy(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    config = AgentConfig(
        memory_db=tmp_path / "work.db", download_dir=tmp_path / "files", use_adaptive=False
    )
    agent = Agent(agent_config=config)
    agent.hand = MagicMock()
    agent.hand.get_url.return_value = PAGE
    agent.ensure_browser = MagicMock(return_value=True)
    agent._step = MagicMock(return_value={"done": True, "result": "Read it."})
    db = agent.persistent_memory
    sid = db.start_session(GOAL)
    db.save_session_state(sid, GOAL, 1, PAGE, SessionMemory(), start_url=PAGE, max_steps=1)
    snapshot = json.loads(db._conn.execute("SELECT memory_json FROM session_state").fetchone()[0])
    snapshot.pop("checkpoint_id")
    with db._conn:
        db._conn.execute("UPDATE session_state SET memory_json=?", (json.dumps(snapshot),))
    api = BlackreachAPI()
    api._agent = agent
    with api:
        yield api, agent, sid


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("BLACKREACH_MEMORY_DB", str(tmp_path / "work.db"))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    path = Path(__file__).resolve().parents[1] / "mcp_server" / "blackreach_http_server.py"
    spec = importlib.util.spec_from_file_location("legacy_gateway_fixture", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def legacy_job(sid):
    return {"session_id": sid, "goal": GOAL, "resume_steps_taken": 1, "max_steps": 2}


@pytest.mark.parametrize(
    ("field", "new_value"),
    [
        ("session_id", 2),
        ("goal", "Other report"),
        ("current_step", 2),
        ("current_url", OTHER),
        ("status", "interrupted"),
        ("memory_json", '{"extra": "not in the projected history"}'),
        ("start_url", OTHER),
        ("max_steps", 3),
        ("saved_at", "2000-01-01 00:00:00"),
    ],
)
def test_every_raw_field_is_part_of_the_legacy_identity(legacy, field, new_value):
    _, agent, sid = legacy
    db = agent.persistent_memory
    db.start_session("Other report")
    before = db.load_session_state(sid)
    assert before["checkpoint_id"] is None
    identity = before["legacy_checkpoint_id"]
    assert re.fullmatch("[0-9a-f]{32}", identity)
    with PersistentMemory(db.db_path) as independent:
        assert independent.load_session_state(sid)["legacy_checkpoint_id"] == identity
        with independent._conn:
            independent._conn.execute(f"UPDATE session_state SET {field} = ?", (new_value,))
    after = db.load_session_state(new_value if field == "session_id" else sid)
    assert after["checkpoint_id"] is None and after["legacy_checkpoint_id"] != identity


def change_snapshot(db, sid, kind):
    with PersistentMemory(db.db_path) as independent:
        if kind == "modern":
            independent.save_session_state(
                sid, "Other goal", 4, OTHER, SessionMemory(), max_steps=5
            )
        elif kind == "legacy":
            # Same goal and decision count as the journal, different page.
            with independent._conn:
                independent._conn.execute("UPDATE session_state SET current_url = ?", (OTHER,))
        else:
            independent.delete_session_state(sid)


@pytest.mark.parametrize("kind", ["legacy", "modern", "removed"])
@pytest.mark.parametrize("finishes", [False, True])
def test_legacy_owner_cannot_replace_or_delete_later_progress(legacy, kind, finishes):
    api, agent, sid = legacy
    db = agent.persistent_memory

    def advance(*args, **kwargs):
        change_snapshot(db, sid, kind)
        return {"done": finishes, "result": "Older answer"}

    agent._step.side_effect = advance
    result = api.resume(sid, max_steps=2)
    assert not result.success and result.stop_reason == "stale_checkpoint"
    assert not result.resumable and result.metadata["checkpoint_id"] is None
    saved = db.load_session_state(sid)
    if kind == "removed":
        assert saved is None
    else:
        assert saved["current_url"] == OTHER
        assert saved["current_step"] == (4 if kind == "modern" else 1)
    assert not db.get_session_by_id(sid)["success"]


@pytest.mark.parametrize("kind", ["legacy", "modern"])
def test_gateway_rejects_a_change_between_preflight_and_owned_read(
    legacy, gateway, monkeypatch, kind
):
    api, agent, sid = legacy
    db = agent.persistent_memory
    load = db.load_session_state
    calls = []

    def read_and_advance(session_id):
        state = load(session_id)
        calls.append(session_id)
        if len(calls) == 1:
            change_snapshot(db, sid, kind)
        return state

    monkeypatch.setattr(db, "load_session_state", read_and_advance)
    result = gateway._resume_run(api, agent, legacy_job(sid))
    assert calls == [sid, sid]
    assert not result.success and result.stop_reason == "stale_checkpoint"
    agent.ensure_browser.assert_not_called()
    agent.hand.goto.assert_not_called()
    agent._step.assert_not_called()
    assert load(sid)["current_url"] == OTHER


def test_legacy_gateway_can_retry_the_same_snapshot_after_navigation_failure(legacy, gateway):
    api, agent, sid = legacy
    db = agent.persistent_memory
    before = dict(db._conn.execute("SELECT * FROM session_state").fetchone())
    agent.hand.goto.side_effect = OSError("fixture offline")
    failure = gateway._resume_run(api, agent, legacy_job(sid))
    assert failure.stop_reason == "navigation_failed" and failure.resumable
    assert before == dict(db._conn.execute("SELECT * FROM session_state").fetchone())
    saved = db.load_session_state(sid)
    assert saved["checkpoint_id"] is None
    assert failure.metadata["checkpoint_id"] == saved["legacy_checkpoint_id"]
    agent._step.assert_not_called()

    agent.hand.goto.side_effect = None
    child = {**legacy_job(sid), "resume_checkpoint_id": failure.metadata["checkpoint_id"]}
    completed = gateway._resume_run(api, agent, child)
    assert completed.success and completed.result == "Read it."
    agent._step.assert_called_once()
    assert db.load_session_state(sid) is None
