"""Source references must come from readable DOM observations in this run."""

import json
from unittest.mock import MagicMock, patch

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.api import BlackreachAPI
from blackreach.goal_requirements import requirements_for

START = "https://example.org/start"
FIRST = "https://example.org/first"
SECOND = "https://example.org/second"
GOAL = "Compare the two reports and cite two sources"
NEXT = {"action": "navigate", "args": {"url": SECOND}}


def done(answer):
    return {"action": "done", "args": {"result": answer}}


def page(url, text="A readable report with a test finding."):
    return {"url": url, "title": "Report", "text_summary": text, "elements": [{"id": 1}]}


@pytest.fixture
def make_agent(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.logging.LOG_DIR", tmp_path / "logs")
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    monkeypatch.setattr("blackreach.agent.format_elements", lambda *a, **k: "[1] next")
    agents = []

    def create(*steps):
        monkeypatch.setattr(
            "blackreach.agent.walk_dom", MagicMock(side_effect=[p for p, _ in steps])
        )
        with patch("blackreach.agent.LLM"):
            agent = Agent(
                agent_config=AgentConfig(
                    max_steps=len(steps),
                    memory_db=tmp_path / "test.db",
                    download_dir=tmp_path,
                    use_adaptive=False,
                )
            )
        agents.append(agent)
        agent.llm.config.context_size = "large"
        agent.llm.generate.side_effect = [json.dumps(answer) for _, answer in steps]
        agent.hand = MagicMock()
        agent.hand.get_url.return_value = START
        agent.hand.get_title.return_value = "Report"
        agent.hand.get_html.return_value = "<html><body>Report</body></html>"
        agent.ensure_browser = lambda: True
        agent.check_browser_health = lambda: True
        agent.detector = MagicMock()
        agent.detector.detect_challenge.return_value.detected = False
        return agent

    yield create
    for agent in agents:
        agent.persistent_memory.close()


@pytest.mark.parametrize(
    ("goal", "count"),
    [
        ("Summarize the page with a source", 1),
        ("Cite your sources", 1),
        ("Give me a summary with 3 citations", 3),
        (GOAL, 2),
        ("Visit the source page", 0),
        ("Explain without citations", 0),
        ("Compare the two reports", 0),
        ("Do not cite any sources", 0),
    ],
)
def test_only_explicit_citation_requests_add_a_source_requirement(goal, count):
    assert requirements_for(goal).minimum_sources == count


def test_api_returns_only_cited_observations_in_order_of_first_use(make_agent):
    answer = "The second report [S2] supports the first [S1]. See [S2]."
    agent = make_agent(
        (page(FIRST + "?token=private-fixture#section"), NEXT), (page(SECOND), done(answer))
    )
    with BlackreachAPI() as api:
        api._agent = agent
        result = api.browse(GOAL, start_url=START)
    assert result.success and result.result == answer
    sources = result.metadata["sources"]
    assert [(entry["id"], entry["url"]) for entry in sources] == [("S2", SECOND), ("S1", FIRST)]
    assert sources[1]["query_omitted"] is True
    assert "private-fixture" not in json.dumps(sources)
    assert "readable report" not in json.dumps(sources)
    assert "[S1]" in agent.llm.generate.call_args_list[0].args[1]
    assert "[S2]" in agent.llm.generate.call_args_list[1].args[1]


@pytest.mark.parametrize(
    "answer",
    [
        "Uncited answer",
        "Only one [S1].",
        "Repeated [S1] [S1]",
        "Invented [S1] [S9]",
        "Some real [S1] [S2] and an invention [S99]",
        "[S1] [S2]",
    ],
)
def test_unobserved_or_insufficient_references_cannot_finish(make_agent, answer):
    agent = make_agent((page(FIRST), NEXT), (page(SECOND), done(answer)))
    result = agent.run(GOAL, start_url=START, quiet=True)
    assert not result["success"] and result["resumable"]
    assert result["sources"] == [] and "source" in result["error"].lower()


@pytest.mark.parametrize("url", [FIRST, FIRST + "#part2", FIRST + "?view=2"])
def test_revisiting_the_same_public_location_does_not_multiply_sources(make_agent, url):
    agent = make_agent((page(FIRST), NEXT), (page(url), done("Same report [S1] [S2].")))
    assert not agent.run(GOAL, start_url=START, quiet=True)["success"]


@pytest.mark.parametrize(
    "observation",
    [
        page(FIRST, ""),
        page(FIRST, "   "),
        page("about:blank"),
        page("https://name:pass@example.org/report"),
        page("https://bad host/report"),
    ],
)
def test_empty_or_unusable_observation_cannot_support_a_source(make_agent, observation):
    agent = make_agent((observation, done("Claim [S1].")))
    assert not agent.run("Summarize with a source", start_url=START, quiet=True)["success"]


def test_resume_requires_new_observations_and_can_recover(make_agent):
    first = make_agent((page(FIRST, "private excerpt from the first page"), NEXT))
    stopped = first.run("Summarize with sources", start_url=START, quiet=True)
    assert stopped["resumable"]
    second = make_agent(
        (page(SECOND), done("Claim [S1].")), (page(SECOND), done("Corrected [S2]."))
    )
    result = second.resume(stopped["session_id"], quiet=True, max_steps=3)
    assert result["success"] and result["result"] == "Corrected [S2]."
    assert [s["url"] for s in result["sources"]] == [SECOND]
    assert "private excerpt from the first page" not in str(second.llm.generate.call_args_list)


def test_plain_answers_are_unchanged_and_do_not_publish_browsing_history(make_agent):
    agent = make_agent((page(FIRST), done("The report covers May.")))
    result = agent.run("Summarize this page", start_url=START, quiet=True)
    assert result["success"] and result["sources"] == []


def test_answer_cannot_attribute_a_record_code_to_its_catalog(make_agent):
    # A local model reached the right article but cited the previous index page.
    agent = make_agent(
        (page(FIRST, "Catalog. Open the monthly report."), NEXT),
        (page(SECOND, "Current record number: ACME-4721."), done("ACME-4721 [S1]")),
    )
    result = agent.run("Get the record number with a source", start_url=START, quiet=True)
    assert not result["success"] and result["resumable"]
    assert "identifier" in result["error"].lower() and "[S2]" in result["error"]
    assert "ACME-4721" not in result["error"]


def test_wrong_source_can_be_corrected_without_renumbering_the_page(make_agent):
    agent = make_agent(
        (page(FIRST, "Catalog. Open the April report."), NEXT),
        (page(SECOND, "The April report is REF_3199."), done("REF_3199 [S1]")),
        (page(SECOND, "The April report is REF_3199."), done("ref_3199 [S2]")),
    )
    result = agent.run("Return the report ID and cite a source", start_url=START, quiet=True)
    assert result["success"] and result["steps_taken"] == 3
    assert result["sources"] == [{"id": "S2", "url": SECOND, "query_omitted": False}]
    assert "identifier" in agent.llm.generate.call_args.args[1].lower()


def test_shared_identifier_and_computed_values_remain_valid(make_agent):
    agent = make_agent(
        (page(FIRST, "Series VOL-44 begins at 21."), NEXT),
        (page(SECOND, "VOL-44 ended at 29."), done("VOL-44 [S1] rose by eight.")),
    )
    result = agent.run("Explain the series with one source", start_url=START, quiet=True)
    assert result["success"] and result["sources"][0]["id"] == "S1"
