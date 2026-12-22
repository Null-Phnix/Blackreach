"""One set of run requirements across setup, decisions, artifacts and recovery."""

import hashlib
import json
from unittest.mock import MagicMock, patch

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.api import BlackreachAPI
from blackreach.run_requirements import CompletionPlan, RunRequirements

PAGE = "https://example.org/report"
PDF = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * 1500 + b"\n%%EOF"
HTML = b"<!DOCTYPE html><html><body>" + b"Report landing page " * 150 + b"</body></html>"
DIGEST = hashlib.sha256(PDF).hexdigest()
SAVE = {"action": "download", "args": {"url": PAGE + "/download"}}
DONE = {"action": "done", "result": "The latest report is ready."}


@pytest.mark.parametrize(
    "value",
    [
        {"minimum_files": 0},
        {"minimum_files": -2},
        {"minimum_files": True},
        {"minimum_sources": "2"},
        {"minimum_sources": 0},
        {"minimum_sources": None},
        {"expected_type": "unknown"},
        {"expected_type": False},
        {"sha256": "z" * 64},
        {"sha256": DIGEST, "minimum_files": 2},
        {"require_answer": "yes"},
        {"one_file": True},
        {"goal": "something else"},
        [],
        None,
        3,
    ],
)
def test_reject_invalid_input(value):
    with pytest.raises(ValueError):
        RunRequirements.from_dict(value)


def test_caller_file_count_replaces_the_number_read_from_the_goal():
    req = RunRequirements(minimum_files=1, minimum_sources=2, expected_type="PDF")
    actual = req.resolve("Download 3 documents and cite one source.")
    assert actual.goal.minimum_files == 1 and actual.goal.minimum_sources == 2
    assert actual.goal.written_answer and actual.goal.auto_complete_at is None
    assert actual.artifact.expected_type == "pdf"
    assert RunRequirements.from_dict(req.to_dict()) == req
    assert CompletionPlan.from_dict(actual.to_dict(), req) == actual


def test_exact_hash_cannot_satisfy_several_distinct_files():
    with pytest.raises(ValueError, match="distinct"):
        RunRequirements(sha256=DIGEST).resolve("Download two books")


@pytest.mark.parametrize("goal", ["Download several PDFs", "Download 2301.14031"])
def test_format_alone_does_not_allow_an_early_stop_for_ambiguous_amounts(goal):
    assert RunRequirements(expected_type="pdf").resolve(goal).goal.auto_complete_at is None


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    agents = []
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)
    monkeypatch.setattr(
        "blackreach.agent.walk_dom",
        lambda *a, **kw: {
            "url": PAGE,
            "title": "Report",
            "elements": [{"id": 1}],
            "text_summary": "The report covers January.",
        },
    )
    monkeypatch.setattr("blackreach.agent.format_elements", lambda *a, **kw: "[1] Download")

    def create(*decisions, contents=PDF):
        agent = Agent(
            agent_config=AgentConfig(
                max_steps=len(decisions),
                use_adaptive=False,
                memory_db=tmp_path / "state.db",
                download_dir=tmp_path / "files",
            )
        )
        agents.append(agent)
        agent.llm.config.context_size = "large"
        agent.llm.generate.side_effect = [json.dumps(d) for d in decisions]
        agent.ensure_browser = MagicMock(return_value=True)
        agent.check_browser_health = lambda: True
        agent.hand = MagicMock()
        agent.hand.get_url.return_value = PAGE
        agent.hand.get_title.return_value = "Report"
        agent.hand.get_html.return_value = "<html><body>Report</body></html>"
        agent.detector = MagicMock()
        agent.detector.detect_challenge.return_value.detected = False

        def save(url):
            path = agent.config.download_dir / (
                "landing.html" if contents == HTML else "report.bin"
            )
            path.write_bytes(contents)
            return {
                "path": str(path),
                "filename": path.name,
                "url": url,
                "size": len(contents),
                "hash": hashlib.sha256(contents).hexdigest(),
            }

        agent.hand.download_link.side_effect = save
        return agent

    yield create
    for agent in agents:
        agent.persistent_memory.close()


def test_the_goal_protects_extensionless_links_from_html_when_model_omits_format(make_agent):
    agent = make_agent(SAVE, DONE, contents=HTML)
    outcome = agent.run("Download the PDF, not the HTML", quiet=True, start_url=PAGE)
    assert not outcome["success"] and outcome["resumable"]
    assert outcome["downloads"] == []
    assert outcome["completion_plan"]["expected_type"] == "pdf"
    assert not agent.persistent_memory.get_downloads()


def test_caller_contract_drives_plan_prompt_and_file_credit(make_agent):
    agent = make_agent(SAVE, DONE)
    req = RunRequirements(minimum_files=2, expected_type="pdf")
    result = agent.run("Collect the reports", quiet=True, start_url=PAGE, requirements=req)
    assert agent._current_decomposition.target_downloads == 2
    assert "2 distinct verified file" in agent.llm.generate.call_args_list[0].args[1]
    assert result["status"] == "max_steps" and result["downloads"] == ["report.bin"]
    assert result["completion_plan"]["minimum_files"] == 2
    assert result["requirements"] == req.to_dict()


def test_successful_result_retains_format_digest_and_user_requested_answer(make_agent):
    agent = make_agent(SAVE, {"action": "done"}, DONE)
    request = RunRequirements(sha256=DIGEST.upper(), expected_type="pdf", require_answer=True)
    with BlackreachAPI() as api:
        api._agent = agent
        result = api.browse("Collect the report", start_url=PAGE, requirements=request)
    assert result.success and result.steps_taken == 3 and result.result == DONE["result"]
    assert result.metadata["requirements"] == request.to_dict()
    assert result.metadata["completion_plan"]["sha256"] == DIGEST
    assert result.metadata["download_hashes"] == {"report.bin": DIGEST}
    assert DIGEST not in agent.llm.generate.call_args_list[0].args[1]


def test_result_reports_a_requested_name_that_no_saved_file_carries(make_agent):
    agent = make_agent(SAVE, {**SAVE, "args": {"url": PAGE + "/again"}}, DONE)
    with BlackreachAPI() as api:
        api._agent = agent
        result = api.browse("Download annual.pdf", start_url=PAGE)
    # The saved file is "report.bin", so only the model may end this run.
    assert result.success and result.steps_taken == 3
    assert result.metadata["unmatched_names"] == ["annual.pdf"]
    assert result.metadata["completion_plan"]["items"][0]["names"] == ["annual.pdf"]


def test_valid_file_with_wrong_identity_is_not_progress(make_agent):
    agent = make_agent(SAVE, DONE)
    result = agent.run(
        "Collect this report",
        quiet=True,
        start_url=PAGE,
        requirements=RunRequirements(sha256="0" * 64),
    )
    assert result["status"] == "max_steps" and not result["success"]
    assert result["downloads"] == [] and not agent.persistent_memory.get_downloads()


def test_resume_restores_plan_without_reinterpreting_the_text(make_agent):
    req = RunRequirements(expected_type="pdf", sha256=DIGEST, minimum_sources=1)
    first = make_agent(SAVE)
    stopped = first.run("Collect this report", quiet=True, start_url=PAGE, requirements=req)
    sid = stopped["session_id"]
    saved = first.persistent_memory.load_session_state(sid)
    assert saved["requirements"] == req.to_dict()
    assert saved["completion_plan"]["version"] == 2
    first.persistent_memory.close()
    second = make_agent(DONE, {"action": "done", "result": "January [S2]."})
    with patch(
        "blackreach.run_requirements.requirements_for", side_effect=AssertionError("reparsed goal")
    ):
        completed = second.resume(
            sid, quiet=True, max_steps=3, expected_checkpoint_id=stopped["checkpoint_id"]
        )
    assert completed["success"] and completed["result"] == "January [S2]."
    assert completed["steps_taken"] == 3 and completed["actions_taken"] == 1
    assert completed["completion_plan"] == stopped["completion_plan"]
    second.hand.download_link.assert_not_called()


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("sha256", None),
        ("minimum_sources", 0),
        ("version", 3),
        ("version", 1),
        ("items", []),
        ("items", [{"minimum": 0, "types": []}]),
        ("file_count", 0),
        ("require_answer", "no"),
    ],
)
def test_damaged_plan_cannot_silently_weaken_a_resume(make_agent, key, value):
    first = make_agent(SAVE)
    result = first.run(
        "Collect the report",
        quiet=True,
        start_url=PAGE,
        requirements=RunRequirements(sha256=DIGEST, minimum_sources=1),
    )
    db = first.persistent_memory._conn
    saved = json.loads(db.execute("SELECT memory_json FROM session_state").fetchone()[0])
    saved["completion_plan"][key] = value
    db.execute("UPDATE session_state SET memory_json=?", (json.dumps(saved),))
    db.commit()
    first.persistent_memory.close()
    second = make_agent(DONE)
    state = second.resume(result["session_id"], quiet=True, max_steps=2)
    assert state["stop_reason"] == "state_load_failed" and not state["success"]
    second.ensure_browser.assert_not_called()
    assert (
        second.persistent_memory._conn.execute("SELECT count(*) FROM session_state").fetchone()[0]
        == 1
    )


def test_new_goal_does_not_inherit_previous_requirements(make_agent):
    agent = make_agent(DONE)
    first = agent.run(
        "Collect the report",
        quiet=True,
        start_url=PAGE,
        requirements=RunRequirements(expected_type="pdf"),
    )
    assert not first["success"]
    agent.llm.generate.side_effect = [json.dumps(DONE)]
    second = agent.run("Read the report", quiet=True, start_url=PAGE)
    assert second["success"] and not second["requirements"]
    assert second["completion_plan"]["expected_type"] is None


def test_malformed_api_input_fails_before_provider_initialization():
    api = BlackreachAPI()
    api._get_agent = MagicMock()
    outcome = api.browse("Download two PDFs", requirements={"sha256": DIGEST})
    assert not outcome.success and outcome.stop_reason == "invalid_request"
    api._get_agent.assert_not_called()
