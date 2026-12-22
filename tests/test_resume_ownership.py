"""Local resume ownership across independent clients, processes and delayed saves."""

import os
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.memory import PersistentMemory, SessionMemory

GOAL = "Read the saved page"
PAGE = "https://example.org/work"


@pytest.fixture
def checkpoint(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    config = AgentConfig(
        max_steps=1,
        use_adaptive=False,
        memory_db=tmp_path / "work.db",
        download_dir=tmp_path / "files",
    )
    with PersistentMemory(config.memory_db) as db:
        sid = db.start_session(GOAL)
        revision = db.save_session_state(
            sid, GOAL, 1, PAGE, SessionMemory(), start_url=PAGE, max_steps=1
        )
    return config, sid, revision


def agent_for(config):
    with patch("blackreach.agent.LLM"):
        agent = Agent(agent_config=AgentConfig(**vars(config)))
    agent.hand = MagicMock()
    agent.hand.get_url.return_value = PAGE
    agent.ensure_browser = MagicMock(return_value=True)
    return agent


def test_competing_agents_cannot_dispatch_the_same_decision(checkpoint):
    cfg, sid, revision = checkpoint
    first, second = agent_for(cfg), agent_for(cfg)
    dispatched = []
    running, release = threading.Event(), threading.Event()

    def decide(*args, **kwargs):
        dispatched.append("action")
        running.set()
        assert release.wait(5)
        return {"done": False}

    first._step = decide
    second._step = lambda *a, **k: dispatched.append("duplicate") or {"done": False}
    with (
        first.persistent_memory,
        second.persistent_memory,
        ThreadPoolExecutor(max_workers=2) as pool,
    ):
        task = pool.submit(
            first.resume, sid, quiet=True, max_steps=2, expected_checkpoint_id=revision
        )
        try:
            assert running.wait(5)
            duplicate = second.resume(sid, quiet=True, max_steps=2, expected_checkpoint_id=revision)
            assert duplicate["status"] == "error" and duplicate["stop_reason"] == "checkpoint_busy"
            assert not duplicate["resumable"] and not duplicate["goal"]
            second.ensure_browser.assert_not_called()
            assert dispatched == ["action"]
        finally:
            release.set()
        result = task.result(timeout=5)
        saved = second.persistent_memory.load_session_state(sid)
        assert result["checkpoint_id"] == saved["checkpoint_id"] != revision
        assert saved["current_step"] == 2


@pytest.mark.parametrize("finishes", [True, False])
def test_a_late_writer_cannot_delete_or_overwrite_newer_progress(checkpoint, finishes):
    cfg, sid, revision = checkpoint
    agent = agent_for(cfg)
    updated = []

    def step(*args, **kwargs):
        with PersistentMemory(cfg.memory_db) as independent:
            updated.append(
                independent.save_session_state(sid, GOAL, 4, PAGE, SessionMemory(), max_steps=5)
            )
        return {"done": finishes, "result": "old answer"}

    agent._step = step
    with agent.persistent_memory as db:
        result = agent.resume(sid, quiet=True, max_steps=2, expected_checkpoint_id=revision)
        assert result["status"] == "error" and result["stop_reason"] == "stale_checkpoint"
        assert not result["resumable"] and not result.get("checkpoint_id")
        saved = db.load_session_state(sid)
        assert saved["current_step"] == 4 and saved["checkpoint_id"] == updated[0]
        assert not db.get_session_by_id(sid)["success"]


@pytest.mark.usefixtures("public_dns")
def test_busy_session_does_not_block_an_unrelated_session(checkpoint):
    cfg, sid, revision = checkpoint
    agent = agent_for(cfg)
    agent._step = MagicMock(return_value={"done": True, "result": "ok"})
    with PersistentMemory(cfg.memory_db) as db, agent.persistent_memory:
        other = db.start_session(GOAL)
        db.save_session_state(other, GOAL, 1, PAGE, SessionMemory(), max_steps=1)
        with db.resume_guard(sid):
            result = agent.resume(other, max_steps=2, quiet=True)
            assert result["success"]
            assert db.load_session_state(sid)["checkpoint_id"] == revision


@pytest.mark.skipif(os.name != "posix", reason="Process-death release exercised on Linux")
def test_claim_is_process_wide_and_released_after_abrupt_exit(checkpoint):
    cfg, sid, revision = checkpoint
    script = """
from pathlib import Path
import sys
from blackreach.memory import PersistentMemory
db = PersistentMemory(Path(sys.argv[1]))
with db.resume_guard(int(sys.argv[2])):
    print("held", flush=True)
    sys.stdin.read(1)
"""
    proc = subprocess.Popen(
        [sys.executable, "-c", script, str(cfg.memory_db), str(sid)],
        cwd=Path(__file__).resolve().parents[1],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    with proc:
        try:
            assert proc.stdout.readline().strip() == "held"
            agent = agent_for(cfg)
            agent._step = MagicMock(return_value={"done": True, "result": "ok"})
            with agent.persistent_memory:
                blocked = agent.resume(
                    sid, quiet=True, max_steps=2, expected_checkpoint_id=revision
                )
                assert blocked["stop_reason"] == "checkpoint_busy"
                agent._step.assert_not_called()
        finally:
            proc.kill()
            proc.wait(timeout=5)
    next_agent = agent_for(cfg)
    next_agent._step = MagicMock(return_value={"done": True, "result": "ok"})
    with next_agent.persistent_memory:
        result = next_agent.resume(sid, quiet=True, max_steps=2, expected_checkpoint_id=revision)
        assert result["success"]


def test_failed_checkpoint_save_does_not_leave_old_actions_resumable(checkpoint, monkeypatch):
    cfg, sid, revision = checkpoint
    agent = agent_for(cfg)
    agent._step = MagicMock(return_value={"done": False})
    with agent.persistent_memory as db:
        monkeypatch.setattr(
            db, "save_session_state", MagicMock(side_effect=OSError("fixture full"))
        )
        result = agent.resume(sid, quiet=True, max_steps=2, expected_checkpoint_id=revision)
        assert result["stop_reason"] == "state_save_failed" and not result["resumable"]
        assert db.load_session_state(sid) is None


@pytest.mark.usefixtures("public_dns")
def test_concurrent_calls_on_one_api_cannot_interleave_agent_state(checkpoint):
    from blackreach.api import BlackreachAPI

    cfg, sid, revision = checkpoint
    agent = agent_for(cfg)
    db = agent.persistent_memory
    other = db.start_session("Other report")
    other_rev = db.save_session_state(other, "Other report", 1, PAGE, SessionMemory())
    started, release = threading.Event(), threading.Event()
    api = BlackreachAPI()
    api._agent = agent

    def decide(goal, *args, **kwargs):
        if goal == GOAL:
            started.set()
            assert release.wait(5)
        return {"done": True, "result": "Read the page."}

    agent._step = decide
    with api, ThreadPoolExecutor(max_workers=1) as pool:
        task = pool.submit(api.resume, sid, max_steps=2, expected_checkpoint_id=revision)
        try:
            assert started.wait(5)
            blocked = api.resume(other, max_steps=2, expected_checkpoint_id=other_rev)
            assert blocked.stop_reason == "client_busy" and not blocked.success
            assert db.load_session_state(other)["checkpoint_id"] == other_rev
        finally:
            release.set()
        result = task.result(timeout=5)
        assert result.success and result.session_id == sid and result.goal == GOAL
        assert db.load_session_state(sid) is None
        assert api.resume(other, max_steps=2, expected_checkpoint_id=other_rev).success
