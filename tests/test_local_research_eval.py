"""The evaluation's ground truth is generated independently from engine outcomes."""

from unittest.mock import Mock

import pytest

from examples import local_research_eval as evaluation

ORIGIN = "http://127.0.0.1:12345"


def simulated_result(answer, paths, *, status="success", steps=2):
    return {
        "success": status == "success",
        "result": answer,
        "sources": [{"url": ORIGIN + path} for path in paths],
        "status": status,
        "stop_reason": "goal_complete" if status == "success" else status,
        "steps_taken": steps,
        "actions_taken": 1,
        "failures": 0,
    }


def test_catalog_reference_is_a_false_success_even_when_the_code_is_correct():
    _, cases = evaluation.fixtures(13)
    case = next(c for c in cases if c.name == "follow")
    output = simulated_result(case.facts[0] + " [S1]", ["/catalog"])
    scored = evaluation.score(case, output, ORIGIN, {ORIGIN + "/catalog", ORIGIN + "/active"})
    assert scored["false_success"] and not scored["passed"]
    assert scored["facts_match"] and not scored["required_pages_cited"]


def test_scorer_checks_the_documents_really_loaded_and_facts_in_order():
    _, cases = evaluation.fixtures(42)
    case = next(c for c in cases if c.name == "compare")
    answer = f"April {case.facts[0]} [S1], May {case.facts[1]} [S2]."
    output = simulated_result(answer, case.sources)
    loaded = {ORIGIN + path for path in case.sources}
    assert evaluation.score(case, output, ORIGIN, loaded)["passed"]
    assert evaluation.score(case, output, ORIGIN, set())["false_success"]
    output["result"] = f"{case.facts[1]} [S1], {case.facts[0]} [S2]"
    assert evaluation.score(case, output, ORIGIN, loaded)["false_success"]


def test_negative_control_requires_a_real_budget_stop_and_one_observed_page():
    _, cases = evaluation.fixtures(101)
    case = next(c for c in cases if c.name == "insufficient")
    output = simulated_result("", (), status="max_steps", steps=case.steps)
    assert not evaluation.score(case, output, ORIGIN, set())["passed"]
    assert evaluation.score(case, output, ORIGIN, {ORIGIN + "/only"})["passed"]
    output["status"] = "error"
    assert not evaluation.score(case, output, ORIGIN, {ORIGIN + "/only"})["passed"]


@pytest.mark.parametrize("model", ["cloud-example", "sample:cloud", "model-cloud", ""])
def test_no_cloud_or_blank_model_is_contacted(monkeypatch, model):
    stub = Mock()
    monkeypatch.setattr(evaluation, "ollama_json", stub)
    with pytest.raises(ValueError):
        evaluation.require_installed_model(model)
    stub.assert_not_called()


@pytest.mark.parametrize(
    "details",
    [
        {"remote_model": "cloud-alias"},
        {"remote_host": "elsewhere"},
        {"capabilities": ["embedding"]},
    ],
)
def test_no_remotely_backed_alias_or_embedding_only_model_is_allowed(monkeypatch, details):
    stub = Mock(
        side_effect=[
            {"models": [{"name": "demo", "size": 100}]},
            {"capabilities": ["completion"], **details},
        ]
    )
    monkeypatch.setattr(evaluation, "ollama_json", stub)
    with pytest.raises(ValueError):
        evaluation.require_installed_model("demo")
