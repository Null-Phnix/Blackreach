"""Local receipt, budget and finalization checks. No provider, browser or gateway calls."""

import json
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from blackreach import api as api_module
from blackreach import job_cli
from blackreach.agent import Agent, AgentConfig
from blackreach.api import ApiConfig, BlackreachAPI
from blackreach.memory import SessionMemory
from blackreach.run_requirements import RunRequirements

PAGE = "https://example.org/reports"
GOAL = "Summarize this report"
ANSWER = "The report covers May."
DONE = json.dumps({"action": "done", "result": ANSWER})
JOB = "aabbccdd"


@pytest.fixture
def caller(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    config = ApiConfig(max_steps=1, download_dir=tmp_path / "files", memory_db=tmp_path / "work.db")
    api = BlackreachAPI(config)
    agent = Agent(
        agent_config=AgentConfig(
            max_steps=config.max_steps,
            download_dir=config.download_dir,
            memory_db=config.memory_db,
            use_adaptive=False,
        )
    )
    api._agent = agent
    agent.llm.config.context_size = "large"
    agent.llm.generate.return_value = DONE
    agent.ensure_browser = lambda: True
    agent.check_browser_health = lambda: True
    agent.hand = MagicMock()
    agent.hand.get_url.return_value = PAGE
    agent.hand.get_title.return_value = "Report"
    agent.hand.get_html.return_value = "<html><body>Monthly report</body></html>"
    agent.detector = MagicMock()
    agent.detector.detect_challenge.return_value.detected = False
    sid = agent.persistent_memory.start_session(GOAL)
    revision = agent.persistent_memory.save_session_state(
        sid,
        GOAL,
        1,
        PAGE,
        SessionMemory(),
        start_url=PAGE,
        max_steps=5,
        completion_plan=RunRequirements().resolve(GOAL).to_dict(),
    )
    yield api, agent, sid, revision
    agent.persistent_memory.close()


@pytest.mark.parametrize("budget", [None, 3])
def test_reused_api_does_not_lend_a_resumed_budget_to_a_new_goal(caller, budget):
    api, agent, sid, revision = caller
    original = agent.config.start_url
    agent.llm.generate.side_effect = [DONE, json.dumps({"action": "scroll"}), DONE]
    with api:
        resumed = api.resume(sid, max_steps=budget, expected_checkpoint_id=revision)
        assert resumed.success and resumed.steps_taken == 2
        assert (agent.config.max_steps, agent.config.start_url) == (1, original)
        fresh = api.browse(GOAL, start_url=PAGE + "/new")
        assert (agent.config.max_steps, agent.config.start_url) == (1, original)
        saved = agent.persistent_memory.load_session_state(fresh.session_id)
        assert saved["start_url"] == PAGE + "/new" and saved["max_steps"] == 1
    assert fresh.status == "max_steps" and fresh.steps_taken == 1 and fresh.resumable
    assert not fresh.success and agent.llm.generate.call_count == 2


def test_navigation_failure_preserves_saved_budget_and_restores_api_defaults(caller):
    api, agent, sid, revision = caller
    original = agent.config.start_url
    agent.hand.goto.side_effect = OSError("offline")
    with api:
        failure = api.resume(sid, max_steps=9, expected_checkpoint_id=revision)
        assert failure.stop_reason == "navigation_failed" and failure.resumable
        assert (agent.config.max_steps, agent.config.start_url) == (1, original)
        saved = agent.persistent_memory.load_session_state(sid)
        assert saved["start_url"] == PAGE and saved["max_steps"] == 5
        assert saved["checkpoint_id"] == revision


@pytest.mark.parametrize("operation", ["browse", "resume"])
def test_convenience_call_keeps_an_answer_if_browser_cleanup_fails_twice(
    caller, monkeypatch, operation
):
    api, agent, sid, revision = caller
    monkeypatch.setattr(api_module, "BlackreachAPI", lambda: api)
    agent.hand.sleep.side_effect = OSError("token=synthetic-private")
    if operation == "browse":
        result = api_module.browse(GOAL, start_url=PAGE)
    else:
        result = api_module.resume(sid, max_steps=2, expected_checkpoint_id=revision)
    assert not result.success and result.result == ANSWER
    assert result.status == "error" and result.stop_reason == "cleanup_failed"
    assert result.failures == len(result.errors) == 1
    assert "synthetic-private" not in str(result.errors)
    assert result.metadata["stop_reason"] == result.stop_reason
    assert api._agent is None and agent.persistent_memory._conn is None


def test_new_context_cleanup_failure_keeps_the_result_and_marks_the_run_failed(caller):
    api, agent, _, _ = caller
    agent.hand.sleep.side_effect = [None, OSError("synthetic-private")]
    with api:
        result = api.browse(GOAL, start_url=PAGE)
        assert result.success
    assert not result.success and result.status == "error"
    assert result.result == ANSWER and result.stop_reason == "cleanup_failed"
    assert result.failures == len(result.errors) == 1
    assert "synthetic-private" not in str(result.errors)
    assert result.metadata["status"] == "error" and result.metadata["failures"] == 1
    assert result.metadata["completion_plan"]["require_answer"] is True
    assert agent.persistent_memory._conn is None


def test_cleanup_preserves_the_primary_failure_and_continuation(caller):
    api, agent, sid, revision = caller
    agent.hand.goto.side_effect = OSError("offline")
    agent.hand.sleep.side_effect = [None, OSError("synthetic-private")]
    with api:
        result = api.resume(sid, max_steps=2, expected_checkpoint_id=revision)
    assert result.stop_reason == "navigation_failed" and result.resumable
    assert result.metadata["checkpoint_id"] == revision
    assert result.failures == len(result.errors) == 2
    assert "synthetic-private" not in str(result.errors)


def test_context_cleanup_does_not_hide_a_caller_exception(caller, caplog):
    api, agent, _, _ = caller
    agent.hand.sleep.side_effect = OSError("synthetic-private")
    with pytest.raises(RuntimeError, match="caller failed"), api:
        raise RuntimeError("caller failed")
    assert "synthetic-private" not in caplog.text
    assert agent.persistent_memory._conn is None


def test_context_without_a_browse_result_still_raises_cleanup_errors(caller):
    api, agent, _, _ = caller
    agent.hand.sleep.side_effect = OSError("close failed")
    with pytest.raises(OSError, match="close failed"), api:
        pass
    assert agent.persistent_memory._conn is None


@pytest.mark.parametrize("reason", ["cleanup_failed", "log_write_failed"])
def test_failed_job_keeps_sanitized_answer_and_sources_without_claiming_success(
    monkeypatch, reason
):
    payload = {
        "job_id": JOB,
        "status": "failed",
        "run_status": "error",
        "stop_reason": reason,
        "success": False,
        "errors": ["unsafe diagnostic"],
        "result": "May [S1] fixture-key token=private-marker\x1b",
        "metadata": {"sources": [{"id": "S1", "url": PAGE + "?token=private-marker"}]},
    }
    safe = job_cli._summary(payload, "fixture-key")
    monkeypatch.setattr(job_cli, "_request", lambda *args, **kwargs: safe)
    runner = CliRunner()
    waited = runner.invoke(job_cli.jobs, ["wait", JOB])
    assert waited.exit_code == 1 and "Goal incomplete" in waited.output
    assert "May [S1]" in waited.output and f"[S1] {PAGE}" in waited.output
    status = runner.invoke(job_cli.jobs, ["status", JOB, "--json"])
    assert status.exit_code == 0
    data = json.loads(status.output)
    assert data["result"].startswith("May [S1]") and not data["success"]
    assert data["run_status"] == "error" and data["stop_reason"] == reason
    for text in [waited.output, status.output]:
        assert "private-marker" not in text and "fixture-key" not in text
        assert "unsafe diagnostic" not in text and "\x1b" not in text


def test_only_the_latest_result_in_a_context_reports_its_cleanup_failure(caller):
    api, agent, _, _ = caller
    agent.hand.sleep.side_effect = [None, None, OSError("close failed")]
    with api:
        first = api.browse(GOAL, start_url=PAGE)
        second = api.browse(GOAL, start_url=PAGE)
    assert first.success and not first.errors
    assert not second.success and second.stop_reason == "cleanup_failed"
    assert first.result == second.result == ANSWER


def test_explicit_close_inside_context_still_raises(caller):
    api, agent, _, _ = caller
    agent.hand.sleep.side_effect = [None, OSError("close failed")]
    with pytest.raises(OSError, match="close failed"), api:
        result = api.browse(GOAL, start_url=PAGE)
        api.close()
    assert result.success and agent.persistent_memory._conn is None


@pytest.mark.parametrize("method", ["download", "get_page"])
def test_a_non_browse_caller_does_not_lose_its_cleanup_exception(caller, method):
    api, agent, _, _ = caller
    agent.hand.sleep.side_effect = [None, OSError("close failed")]
    with pytest.raises(OSError, match="close failed"), api:
        first = api.browse(GOAL, start_url=PAGE)
        if method == "download":
            agent.run = MagicMock(return_value={"status": "success", "success": True})
            api.download("file")
        else:
            url = "https://93.184.216.34/local"
            agent.hand.get_url.return_value = url
            agent.hand.page.evaluate.return_value = {"text": "Report", "links": [], "images": []}
            api.get_page(url)
    assert first.success and not first.errors
    assert agent.persistent_memory._conn is None


def test_engine_exception_restores_settings_and_the_progress_callback(caller):
    api, agent, sid, revision = caller
    initial = agent.config.max_steps, agent.config.start_url
    original = agent.callbacks.on_step = MagicMock()

    def fail(*args, **kwargs):
        agent.config.max_steps = 25
        agent.config.start_url = PAGE
        raise RuntimeError("synthetic-private")

    agent.resume = fail
    with api:
        result = api.resume(sid, expected_checkpoint_id=revision, on_progress=MagicMock())
        assert result.stop_reason == "permanent_error"
        assert "synthetic-private" not in str(result.errors)
        assert (agent.config.max_steps, agent.config.start_url) == initial
        assert agent.callbacks.on_step is original


def test_arbitrary_worker_failure_is_not_a_source_of_answer_text():
    result = job_cli._summary(
        {
            "job_id": JOB,
            "status": "failed",
            "success": False,
            "run_status": "error",
            "stop_reason": "startup_error",
            "result": "private diagnostics",
        },
        "",
    )
    assert "result" not in result and "private diagnostics" not in str(result)
