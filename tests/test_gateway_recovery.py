"""Offline continuation contracts for the single-process Flask job gateway."""

import importlib.util
import json
import sys
import threading
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from blackreach.api import BrowseResult

PARENT = "deadbeef"
OTHER = "cafebabe"
GOAL = "Read the fixture report"
URL = "https://example.test/report"
CHECKPOINT = "d4" * 16


@pytest.fixture
def load_gateway(monkeypatch, tmp_path):
    """Import a fresh worker with a private journal and no unbounded daemon."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("BLACKREACH_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("BLACKREACH_API_KEY", "fixture-key")
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    path = Path(__file__).parents[1] / "mcp_server" / "blackreach_http_server.py"

    def load():
        spec = importlib.util.spec_from_file_location("fixture_job_gateway", path)
        module = importlib.util.module_from_spec(spec)
        monkeypatch.setitem(sys.modules, spec.name, module)
        spec.loader.exec_module(module)
        monkeypatch.setattr(module, "_start_worker", lambda: None)
        return module

    return load


@pytest.fixture
def gateway(load_gateway):
    module = load_gateway()
    module._jobs[PARENT] = {
        "job_id": PARENT, "status": "done", "goal": GOAL, "start_url": URL,
        "max_steps": 3, "steps_taken": 3, "actions_taken": 2, "created_at": 1,
        "finished_at": 2, "success": False, "run_status": "max_steps",
        "stop_reason": "max_steps", "session_id": 19, "resumable": True,
        "metadata": {"checkpoint_id": CHECKPOINT},
    }
    with module._jobs_lock:
        module._persist_jobs_locked()
    return module


def client(gateway):
    session = gateway.app.test_client()
    session.environ_base["HTTP_AUTHORIZATION"] = "Bearer fixture-key"
    return session


def resume(gateway, job_id=PARENT, total=5):
    return client(gateway).post(f"/jobs/{job_id}/resume", json={"max_steps": total})


def pause(gateway, job_id=PARENT):
    return client(gateway).post(f"/jobs/{job_id}/pause", json={})


def run_next(gateway):
    job_id = gateway._job_queue.get_nowait()
    try:
        gateway._run_job(job_id)
    finally:
        gateway._job_queue.task_done()
    return client(gateway).get(f"/jobs/{job_id}").json


def test_controls_require_the_same_authority_as_polling(gateway, load_gateway, monkeypatch):
    for suffix, payload in (("resume", {"max_steps": 6}), ("pause", {})):
        url = f"/jobs/{PARENT}/{suffix}"
        assert gateway.app.test_client().post(url, json=payload).status_code == 401
        assert client(gateway).post(f"/jobs/{OTHER}/{suffix}", json=payload).status_code == 404
    monkeypatch.delenv("BLACKREACH_API_KEY")
    local = load_gateway()
    response = local.app.test_client().post(
        f"/jobs/{PARENT}/resume", headers={"Host": "elsewhere.test"}, json={"max_steps": 6},
    )
    assert response.status_code == 421
    assert local._job_queue.empty()


@pytest.mark.parametrize("body", [
    [], {}, {"max_steps": True}, {"max_steps": "5"}, {"max_steps": 5.5},
    {"max_steps": 0}, {"max_steps": 3}, {"max_steps": 201},
    {"max_steps": 5, "session_id": 999}, {"max_steps": 5, "goal": "replacement"},
    {"max_steps": 5, "requirements": {}}, {"max_steps": 5, "start_url": URL},
])
def test_resume_accepts_only_an_explicit_increased_total(gateway, body):
    response = client(gateway).post(f"/jobs/{PARENT}/resume", json=body)
    assert response.status_code == 400
    assert gateway._job_queue.empty()
    assert "resumed_by_job_id" not in gateway._jobs[PARENT]


def test_no_control_overrides_in_query_or_non_json_bodies(gateway):
    session = client(gateway)
    url = f"/jobs/{PARENT}"
    assert session.post(f"{url}/resume?session_id=123", json={"max_steps": 4}).status_code == 400
    assert session.post(f"{url}/resume", data='{"max_steps": 4}').status_code == 400
    assert session.post(f"{url}/pause", json={"job_id": OTHER}).status_code == 400
    assert session.post(f"{url}/pause", data="{}").status_code == 400
    assert gateway._job_queue.empty()


@pytest.mark.parametrize("change", [
    {"status": "pending"}, {"status": "running"}, {"run_status": "success"},
    {"success": True}, {"resumable": False}, {"session_id": None},
    {"session_id": True}, {"session_id": 0}, {"session_id": "19"},
    {"steps_taken": False}, {"steps_taken": -1}, {"metadata": {"checkpoint_id": "broken"}},
    {"status": "failed", "run_status": "error", "error_code": "service_restarted"},
])
def test_ineligible_or_corrupt_jobs_cannot_be_resumed(gateway, change):
    gateway._jobs[PARENT].update(change)
    response = resume(gateway)
    assert response.status_code == 409 and response.json["code"] == "not_resumable"
    assert gateway._job_queue.empty()


def test_only_one_simultaneous_resume_claim_survives_a_restart(gateway, load_gateway):
    barrier = threading.Barrier(8, timeout=5)

    def request_resume(_):
        barrier.wait()
        return resume(gateway)

    with ThreadPoolExecutor(max_workers=8) as pool:
        responses = list(pool.map(request_resume, range(8)))
    (accepted,) = [item for item in responses if item.status_code == 202]
    child_id = accepted.json["job_id"]
    assert child_id != PARENT
    assert accepted.json == {"job_id": child_id, "parent_job_id": PARENT, "status": "pending"}
    rejected = [item for item in responses if item.status_code == 409]
    assert len(rejected) == 7
    for item in rejected:
        assert item.json["code"] == "already_resumed" and item.json["job_id"] == child_id
    assert gateway._job_queue.qsize() == 1
    after = load_gateway()
    assert after._jobs[PARENT]["resumed_by_job_id"] == child_id
    child = after._jobs[child_id]
    assert child["parent_job_id"] == PARENT and child["session_id"] == 19
    assert child["error_code"] == "service_restarted" and child["status"] == "failed"
    assert "run_status" not in child and child["resumable"] is False
    assert resume(after).json["code"] == "already_resumed"
    assert resume(after, child_id).json["code"] == "not_resumable"
    assert after._job_queue.empty()


def test_resume_uses_snapshot_not_fresh_browse_and_allows_only_the_new_leaf(gateway, monkeypatch):
    gateway._jobs[PARENT].update(status="failed", run_status="error", stop_reason="permanent_error")
    gateway._jobs[PARENT]["requirements"] = {"require_answer": True}
    api = MagicMock()
    api.resume.return_value = BrowseResult(
        success=False, goal=GOAL, status="paused", stop_reason="paused", resumable=True,
        session_id=19, steps_taken=4, actions_taken=3, paused=True,
        metadata={"checkpoint_id": "a1" * 16},
    )
    monkeypatch.setattr(gateway, "_make_api", lambda **kwargs: api)
    child_id = resume(gateway, total=200).json["job_id"]
    child = run_next(gateway)
    gateway._run_job(child_id)  # Duplicate queue delivery cannot replay work.
    api.browse.assert_not_called()
    api.resume.assert_called_once_with(19, max_steps=200, expected_checkpoint_id=CHECKPOINT)
    api.close.assert_called_once()
    assert child["status"] == "done" and child["run_status"] == "paused" and not child["success"]
    assert child["requirements"] == {"require_answer": True}
    assert child["steps_taken"] == 4 and child["actions_taken"] == 3
    assert resume(gateway).status_code == 409
    # A paused run may use a smaller ceiling than before, above consumed decisions.
    grandchild = resume(gateway, child_id, total=5)
    assert grandchild.status_code == 202
    assert gateway._jobs[grandchild.json["job_id"]]["resume_checkpoint_id"] == "a1" * 16


@pytest.mark.parametrize("change", [
    {"goal": "other"}, {"current_step": 4}, {"session_id": 17},
    {"requirements": {"minimum_files": 2}}, {"checkpoint_id": CHECKPOINT}, None, {},
])
def test_legacy_job_compares_saved_session_before_resume(gateway, monkeypatch, change):
    gateway._jobs[PARENT].pop("metadata")
    api = MagicMock()
    state = {"goal": GOAL, "current_step": 3, "session_id": 19, "legacy_checkpoint_id": CHECKPOINT}
    agent = api._get_agent.return_value
    agent.persistent_memory.load_session_state.return_value = (
        None if change is None else {**state, **change}
    )
    api.resume.return_value = BrowseResult(
        success=True, goal=GOAL, session_id=19, steps_taken=4, result="answer",
    )
    monkeypatch.setattr(gateway, "_make_api", lambda **kwargs: api)
    assert resume(gateway).status_code == 202
    child = run_next(gateway)
    if change == {}:
        api.resume.assert_called_once_with(19, max_steps=5, expected_checkpoint_id=CHECKPOINT)
        assert child["success"] and child["result"] == "answer"
    else:
        api.resume.assert_not_called()
        assert child["status"] == "failed" and child["run_status"] == "error"
        assert child["stop_reason"] == ("state_load_failed" if change is None else "stale_checkpoint")
        assert child["resumable"] is False
    api.browse.assert_not_called()
    api.close.assert_called_once()


def test_write_failure_rolls_back_claim_and_retention(gateway, monkeypatch, load_gateway):
    monkeypatch.setattr(gateway, "_MAX_RETAINED_JOBS", 2)
    gateway._jobs[OTHER] = {"job_id": OTHER, "status": "done", "finished_at": 4}
    shot = gateway._job_screenshot_path(OTHER)
    shot.write_bytes(b"fixture")
    with gateway._jobs_lock:
        gateway._persist_jobs_locked()
    before = gateway._STATE_FILE.read_bytes()
    with monkeypatch.context() as context:
        context.setattr(gateway.os, "replace", MagicMock(side_effect=OSError("full")))
        assert resume(gateway).status_code == 503
        assert client(gateway).get("/health").json["job_store"] == "degraded"
    assert "resumed_by_job_id" not in gateway._jobs[PARENT]
    assert set(gateway._jobs) == {PARENT, OTHER} and gateway._job_queue.empty()
    assert gateway._STATE_FILE.read_bytes() == before and shot.exists()
    after = load_gateway()
    monkeypatch.setattr(after, "_MAX_RETAINED_JOBS", 2)
    child_id = resume(after).json["job_id"]
    assert set(after._jobs) == {PARENT, child_id} and not shot.exists()


def test_text_with_no_utf8_form_does_not_stop_later_jobs(gateway, monkeypatch, load_gateway):
    api = MagicMock()
    api.browse.return_value = BrowseResult(success=True, goal=GOAL, result="page text \ud800")
    monkeypatch.setattr(gateway, "_make_api", lambda **kwargs: api)
    first = client(gateway).post("/browse", json={"goal": GOAL}).json["job_id"]
    run_next(gateway)
    assert client(gateway).post("/browse", json={"goal": GOAL}).status_code == 202
    saved = client(load_gateway()).get(f"/jobs/{first}").json
    assert saved["success"] and saved["result"] == "page text \ud800"


def test_jobs_are_accepted_again_once_the_journal_can_be_written(gateway, monkeypatch):
    with monkeypatch.context() as context:
        context.setattr(gateway.os, "replace", MagicMock(side_effect=OSError("full")))
        assert client(gateway).post("/browse", json={"goal": GOAL}).status_code == 503
    assert client(gateway).post("/browse", json={"goal": GOAL}).status_code == 202


def test_health_is_degraded_only_while_the_journal_cannot_be_written(gateway, monkeypatch):
    with monkeypatch.context() as context:
        context.setattr(gateway.os, "replace", MagicMock(side_effect=OSError("full")))
        client(gateway).post("/browse", json={"goal": GOAL})
        refused = client(gateway).get("/health")
    assert refused.status_code == 503 and refused.json["status"] == "degraded"
    recovered = client(gateway).get("/health")
    assert recovered.status_code == 200 and recovered.json["status"] == "ok"


def test_a_restart_with_an_unwritable_journal_keeps_saved_results(gateway, monkeypatch, load_gateway):
    resume(gateway)
    with monkeypatch.context() as context:
        context.setattr("os.replace", MagicMock(side_effect=OSError("full")))
        after = load_gateway()
    assert client(after).get(f"/jobs/{PARENT}").status_code == 200
    assert client(after).post("/browse", json={"goal": GOAL}).status_code == 202


def test_broken_links_fail_closed_on_reload(gateway, load_gateway):
    resume(gateway)
    payload = json.loads(gateway._STATE_FILE.read_text())
    payload["jobs"][0].pop("resumed_by_job_id")
    gateway._STATE_FILE.write_text(json.dumps(payload))
    after = load_gateway()
    assert resume(after).status_code == 503
    assert after._job_queue.empty()
    assert json.loads(after._STATE_FILE.read_text()) == payload


def test_pause_is_durable_targeted_and_distinct_from_the_outcome(gateway, monkeypatch):
    seen = []
    api = MagicMock()
    monkeypatch.setattr(gateway, "_make_api", lambda **kwargs: api)
    assert pause(gateway).status_code == 409
    target = gateway._submit_job(GOAL)
    other = gateway._submit_job("Other job")
    assert pause(gateway, target).status_code == 409

    def browse(**kwargs):
        check = api._get_agent.return_value.callbacks.should_pause
        seen.append(check())
        if kwargs["goal"] == GOAL:
            seen.append(pause(gateway, other).status_code)
            seen.append(pause(gateway, target).json)
            seen.append(pause(gateway, target).status_code)
            seen.append(check())
            records = json.loads(gateway._STATE_FILE.read_text())["jobs"]
            seen.append([job["job_id"] for job in records if job.get("pause_requested")])
        # Completion can win a race with a pause request.
        return BrowseResult(success=True, goal=kwargs["goal"])

    api.browse.side_effect = browse
    first, second = run_next(gateway), run_next(gateway)
    assert seen == [
        False, 409, {"job_id": target, "pause_requested": True, "status": "running"},
        202, True, [target], False,
    ]
    assert first["pause_requested"] and first["success"] and first["paused"] is False
    assert second["success"] and "pause_requested" not in second
    assert pause(gateway, target).status_code == 409


def test_failed_pause_write_never_signals_the_agent(gateway, monkeypatch):
    gateway._jobs[PARENT]["status"] = "running"
    monkeypatch.setattr(gateway.os, "replace", MagicMock(side_effect=OSError("full")))
    assert pause(gateway).status_code == 503
    assert gateway._pause_requested(PARENT) is False


def test_cannot_start_a_browser_when_job_start_cannot_be_recorded(gateway, monkeypatch):
    assert resume(gateway).status_code == 202
    factory = MagicMock()
    monkeypatch.setattr(gateway, "_make_api", factory)
    monkeypatch.setattr(gateway.os, "replace", MagicMock(side_effect=OSError("full")))
    child = run_next(gateway)
    factory.assert_not_called()
    assert child["status"] == "failed" and child["error_code"] == "job_store_unavailable"
    assert not child["resumable"] and "run_status" not in child


@pytest.mark.parametrize("payload", [
    [], {"goal": True}, {"goal": GOAL, "max_steps": True}, {"goal": GOAL, "max_steps": 1.2},
    {"goal": GOAL, "start_url": []}, {"goal": GOAL, "requirements": None},
    {"goal": GOAL, "requirements": {"minimum_files": True}},
    {"goal": GOAL, "requirements": {"session_id": 19}},
    {"goal": "Download two PDFs", "requirements": {"sha256": "a" * 64}},
])
def test_browse_rejects_malformed_or_conflicting_inputs_before_queueing(gateway, payload):
    response = client(gateway).post("/browse", json=payload)
    assert response.status_code == 400
    assert gateway._job_queue.empty()


def test_browse_stores_canonical_requirements_and_passes_a_typed_object(gateway, monkeypatch):
    from blackreach.run_requirements import RunRequirements

    api = MagicMock()
    api.browse.return_value = BrowseResult(success=True, goal=GOAL)
    monkeypatch.setattr(gateway, "_make_api", lambda **kwargs: api)
    response = client(gateway).post("/browse", json={
        "goal": GOAL, "start_url": URL, "max_steps": 4,
        "requirements": {"minimum_files": 1, "expected_type": "PDF", "require_answer": False},
    })
    assert response.status_code == 202 and set(response.json) == {"job_id", "status"}
    job = run_next(gateway)
    assert job["requirements"] == {"minimum_files": 1, "expected_type": "pdf"}
    api.browse.assert_called_once_with(
        goal=GOAL, start_url=URL, requirements=RunRequirements(minimum_files=1, expected_type="pdf")
    )


@pytest.mark.parametrize("case", ["current", "replaced", "missing", "legacy"])
def test_pause_reload_resume_against_real_sqlite(load_gateway, monkeypatch, tmp_path, case):
    """The browser and decisions are scripted. The agent, API and both stores are real."""
    import sqlite3
    from contextlib import closing

    from blackreach.api import BlackreachAPI

    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.LLM", lambda *_args, **_kwargs: MagicMock())
    monkeypatch.setattr("blackreach.agent.get_skill_manager", MagicMock())
    monkeypatch.setattr("blackreach.agent.BrowserRouter", MagicMock)
    monkeypatch.setattr("blackreach.agent.STEP_PAUSE_SECONDS", 0)
    decisions = []
    navigations = []
    gateway = load_gateway()

    def decide(goal, step, quiet=False):
        decisions.append(step)
        if step == 1:
            pause(gateway, parent_id)
            return {"done": False}
        return {"done": True, "result": "The fixture answer"}

    original_get_agent = BlackreachAPI._get_agent

    def get_agent(api):
        if api._agent is None:
            api.config.llm_config = MagicMock()  # Never read provider settings or keys.
            agent = original_get_agent(api)
            agent.hand = MagicMock()
            agent.hand.get_url.return_value = URL
            agent.hand.goto.side_effect = navigations.append
            agent.ensure_browser = lambda: True
            agent._navigate_with_scan = lambda url, **kwargs: navigations.append(url)
            agent._step = decide
        return api._agent

    monkeypatch.setattr(BlackreachAPI, "_get_agent", get_agent)
    payload = {"goal": GOAL, "start_url": URL, "max_steps": 3}
    if case != "legacy":
        payload["requirements"] = {"require_answer": True}
    response = client(gateway).post("/browse", json=payload)
    parent_id = response.json["job_id"]
    parent = run_next(gateway)
    assert parent["status"] == "done" and parent["run_status"] == "paused"
    assert parent["pause_requested"] and parent["paused"] and parent["resumable"]
    assert decisions == [1] and parent["steps_taken"] == 1

    db = tmp_path / "memory.db"
    with closing(sqlite3.connect(db)) as connection:
        (saved,) = connection.execute("SELECT memory_json FROM session_state").fetchone()
        data = json.loads(saved)
        assert data["checkpoint_id"] == parent["metadata"]["checkpoint_id"]
        if case == "legacy":
            for key in ("checkpoint_id", "requirements", "completion_plan"):
                data.pop(key)
                gateway._jobs[parent_id]["metadata"].pop(key)
            with gateway._jobs_lock:
                gateway._persist_jobs_locked()
        else:
            assert data["requirements"] == parent["requirements"] == {"require_answer": True}
        if case == "replaced":
            data["checkpoint_id"] = CHECKPOINT
        if case in {"replaced", "legacy"}:
            connection.execute("UPDATE session_state SET memory_json = ?", (json.dumps(data),))
        if case == "missing":
            connection.execute("DELETE FROM session_state")
        connection.commit()

    after = load_gateway()
    assert resume(after, parent_id, total=2).status_code == 202
    child = run_next(after)
    assert child["session_id"] == parent["session_id"]
    assert child["parent_job_id"] == parent_id and "pause_requested" not in child
    with closing(sqlite3.connect(db)) as connection:
        remaining = connection.execute("SELECT memory_json FROM session_state").fetchall()
    if case in {"replaced", "missing"}:
        assert child["status"] == "failed" and child["run_status"] == "error"
        assert not child["resumable"] and decisions == [1] and navigations == [URL]
        if case == "replaced":
            assert child["stop_reason"] == "stale_checkpoint"
            assert json.loads(remaining[0][0]) == data
        else:
            assert child["stop_reason"] == "state_load_failed" and not remaining
    else:
        assert child["status"] == "done" and child["success"]
        assert child["result"] == "The fixture answer" and child["steps_taken"] == 2
        assert decisions == [1, 2] and navigations == [URL, URL]
        if case == "current":
            assert child["requirements"] == child["metadata"]["requirements"] == {"require_answer": True}
            assert child["metadata"]["completion_plan"] == parent["metadata"]["completion_plan"]
        assert remaining == []


def test_unexpected_session_cannot_redirect_the_next_continuation(gateway, monkeypatch):
    api = MagicMock()
    api.resume.return_value = BrowseResult(
        success=False, goal=GOAL, status="paused", resumable=True, session_id=27, steps_taken=4,
    )
    monkeypatch.setattr(gateway, "_make_api", lambda **kwargs: api)
    child_id = resume(gateway).json["job_id"]
    job = run_next(gateway)
    assert job["status"] == "failed" and job["session_id"] == 19 and not job["resumable"]
    assert resume(gateway, child_id).status_code == 409


@pytest.mark.parametrize("path,field", [("/browse", "goal"), ("/search", "query")])
def test_text_over_the_limit_is_refused_with_the_limit_named(gateway, path, field):
    response = client(gateway).post(path, json={field: "a" * 20_001})
    assert response.status_code == 413 and response.json["code"] == "goal_too_long"
    assert "20000" in response.json["error"] and gateway._job_queue.empty()


def test_scrape_jobs_applies_the_goal_limit_to_its_query_string(gateway):
    response = client(gateway).post("/scrape-jobs", query_string={"role": "a" * 20_000})
    assert response.status_code == 413 and gateway._job_queue.empty()


def test_the_longest_goal_is_accepted_when_every_character_is_escaped(gateway):
    goal = "\U0001f600" * 20_000
    assert client(gateway).post("/browse", json={"goal": goal}).status_code == 202


def test_a_request_body_over_the_limit_is_refused(gateway):
    response = client(gateway).post("/browse", json={"goal": GOAL, "start_url": "a" * 300_000})
    assert response.status_code == 413 and response.json["code"] == "request_too_large"


@pytest.mark.parametrize("body", ["[]", '"text"', "null", "not json", '{"query": 5}',
                                  '{"query": "a", "num_results": Infinity}'])
def test_search_answers_400_for_a_malformed_body(gateway, body):
    assert client(gateway).post("/search", data=body).status_code == 400


def test_the_listener_gets_the_body_limit(gateway, monkeypatch):
    """Waitress stores up to 1 GB for a request before the app can refuse it."""
    serve = MagicMock()
    monkeypatch.setattr("waitress.serve", serve)
    monkeypatch.setattr(sys, "argv", ["blackreach-server", "--no-banner"])
    gateway.main()
    assert serve.call_args.kwargs["max_request_body_size"] == 256 * 1024
