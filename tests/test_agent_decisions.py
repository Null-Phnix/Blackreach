"""One interpretation of a model decision for the API and the executing agent."""

import json
from unittest.mock import MagicMock

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.decisions import parse_action
from blackreach.llm import LLM


@pytest.mark.parametrize(
    ("message", "action", "args"),
    [
        (
            {"action": "navigate", "url": "https://example.org/page"},
            "navigate",
            {"url": "https://example.org/page"},
        ),
        ({"action": {"type": "click", "element": "4"}}, "click", {"_element_id": 4}),
        (
            {
                "actions": [
                    {"action": "type", "element": "5", "text": "first", "submit": False},
                    {"action": "done"},
                ]
            },
            "type",
            {"_element_id": 5, "text": "first", "submit": False},
        ),
        (
            {"result": "outer", "actions": [{"action": "finish", "args": {"result": "inner"}}]},
            "done",
            {"result": "inner"},
        ),
        ([{"action": "complete", "result": "answer"}], "done", {"result": "answer"}),
        (
            {"action": "download", "sha256": "1" * 64, "expected_type": "pdf"},
            "download",
            {"sha256": "1" * 64, "expected_type": "pdf"},
        ),
        (
            {"type": "navigate", "url": "https://example.org"},
            "navigate",
            {"url": "https://example.org"},
        ),
        ({"action": "input", "text": "a", "submit": False}, "type", {"text": "a", "submit": False}),
        ({"click": {"selector": "#go"}}, "click", {"selector": "#go"}),
        ({"done": True, "args": {"result": "nested answer"}}, "done", {"result": "nested answer"}),
        ({"action": " CLICK ", "args": {"element": 7}}, "click", {"_element_id": 7}),
    ],
)
def test_supported_action_shapes(message, action, args):
    response = LLM.__new__(LLM).parse_action(json.dumps(message))
    assert response.action == action and response.done == (action == "done")
    assert all(response.args[k] == v for k, v in args.items())


@pytest.mark.parametrize(
    ("text", "action", "args"),
    [
        ('{"action":"click","element":3,"url":null}', "click", {"_element_id": 3}),
        ('{"action":"click","element":3,"text":null,"reason":null}', "click", {"_element_id": 3}),
        (
            '{"action":"navigate","url":"https://example.org","element":null}',
            "navigate",
            {"url": "https://example.org"},
        ),
        ('{"action":"back","args":null}', "back", {}),
        (
            '{"action":"download","args":{"url":"https://example.org/a.pdf","sha256":null}}',
            "download",
            {"url": "https://example.org/a.pdf"},
        ),
    ],
)
def test_null_field_means_the_field_was_not_given(text, action, args):
    response = parse_action(text)
    assert (response.action, response.args) == (action, args)


@pytest.mark.parametrize(
    "text",
    [
        'I will use {this}. {"action":"click","element":3}',
        '<think>maybe {x}</think>{"action":"click","element":3}',
        '<think>or {"action":"done","result":"guess"}?</think>{"action":"click","element":3}',
        'Use {x}. <think>{"done":"guess"}</think> Then {"action":"click","element":3}',
        '[<think>] Maybe {"done":"guess"}</think> {"action":"click","element":3}',
        '{<think>} Maybe {"done":"guess"}</think> {"action":"click","element":3}',
    ],
)
def test_text_before_the_decision_is_not_the_decision(text):
    response = parse_action(text)
    assert (response.action, response.args) == ("click", {"_element_id": 3})


@pytest.mark.parametrize(
    "text",
    [
        '{"thought": "page says "hi"", "actions": [{"action": "click", "element": 3}]}',
        '{actions: [{"action":"click","element":3}]}',
        '[null, {"action":"done","result":"guess"}',
        '{action: "click", element: 3} {"action":"done","result":"guess"}',
    ],
)
def test_action_inside_or_after_a_broken_object_is_not_run(text):
    assert not parse_action(text).is_valid


@pytest.mark.parametrize("opening", ["<think>", "I will use {this}. <think>", "[<think>]", "{<think>}"])
def test_action_inside_unfinished_reasoning_is_not_run(opening):
    assert not parse_action(opening + ' Maybe {"done":"guess"}').is_valid


def test_think_tag_inside_an_answer_is_kept():
    answer = "Wrap it in <think> and </think>."
    assert parse_action(json.dumps({"done": answer})).args["result"] == answer


@pytest.mark.parametrize(
    "text", ['[null, {"action":"click","element":3}]', '[{}, {"action":"click","element":3}]']
)
def test_first_real_entry_of_a_complete_list_is_the_decision(text):
    assert parse_action(text).args == {"_element_id": 3}


def test_later_null_removes_an_earlier_action():
    assert not parse_action('{"action":"done","action":null,"result":"guess"}').is_valid


@pytest.mark.parametrize(
    ("message", "action", "args"),
    [
        ({"done": "The answer is 4"}, "done", {"result": "The answer is 4"}),
        ({"navigate": "https://example.org"}, "navigate", {"url": "https://example.org"}),
        (
            {"download": "https://example.org/a.pdf"},
            "download",
            {"url": "https://example.org/a.pdf"},
        ),
        ({"click": "Next"}, "click", {"text": "Next"}),
        ({"scroll": "down"}, "scroll", {"direction": "down"}),
        (
            {"download": "https://example.org/a.pdf", "args": {"expected_type": "pdf"}},
            "download",
            {"url": "https://example.org/a.pdf", "expected_type": "pdf"},
        ),
        ({"scroll": "down", "args": {"amount": "100"}}, "scroll", {"direction": "down", "amount": 100}),
        ({"done": "false", "click": {"element": 3}}, "click", {"element": 3, "_element_id": 3}),
    ],
)
def test_action_key_with_a_string_fills_the_field_that_action_reads(message, action, args):
    response = parse_action(json.dumps(message))
    assert (response.action, response.args) == (action, args)


@pytest.mark.parametrize("value", ["false", " True ", "  "])
def test_done_flag_written_as_text_is_not_an_answer(value):
    assert not parse_action(json.dumps({"done": value})).is_valid


@pytest.mark.parametrize(
    "message",
    [
        {"done": "pending", "click": {"element": 3}},
        {"click": {"element": 3}, "done": "pending"},
        {"done": "pending", "press": "Enter"},
        {"done": "pending", "click": 3},
        {"wait": 5, "done": "pending"},
        {"done": "pending", "click": ""},
        {"click": "", "done": "pending"},
        {"done": "pending", "back": " "},
        {"back": " ", "done": "pending"},
        {"done": ""},
        {"done": 5},
        {"download": "https://example.org/a.pdf", "args": {"url": "https://example.org/b.pdf"}},
        {"download": "https://example.org/a.pdf", "url": "https://example.org/b.pdf"},
        {"download": "https://example.org/a.pdf", "args": ["sha256"]},
    ],
)
def test_unclear_action_key_is_refused(message):
    assert not parse_action(json.dumps(message)).is_valid


@pytest.mark.parametrize("digits", ["500", " 500 ", "500\x1c"])
def test_numbers_may_be_digits_in_a_string(digits):
    assert parse_action(json.dumps({"action": "scroll", "amount": digits})).args["amount"] == 500
    clicked = parse_action(json.dumps({"action": "click", "element": digits}))
    assert clicked.args["_element_id"] == 500


@pytest.mark.parametrize("asked,given", [
    (100_000_000, 10_000), ("100000000", 10_000), (-100_000_000, -10_000), (9_999, 9_999),
])
def test_a_scroll_is_capped(asked, given):
    decision = parse_action(json.dumps({"action": "scroll", "amount": asked}))
    assert decision.args["amount"] == given


def test_embedded_json_preserves_braces_and_backticks_in_an_answer():
    answer = 'Example {"nested": {"a": 3}} and a literal ``` fence.'
    text = (
        "Here is my result.\n"
        + json.dumps({"actions": [{"action": "done", "args": {"result": answer}}]})
        + "\nEnd."
    )
    assert LLM.__new__(LLM).parse_action(text).args["result"] == answer


@pytest.mark.parametrize(
    "value",
    [
        {"action": "done", "done": False},
        {"done": False},
        {"actions": ["click"]},
        {"type": 42},
        {"action": {"type": ["type"]}},
        {"action": "type", "element": True},
        {"action": "click", "element": 1.5},
        {"action": "click", "element": -1},
        {"action": "click", "args": {"_element_id": 9}},
        {"action": "wait", "seconds": -1},
        {"action": "navigate", "url": {}, "done": True},
        {"action": "download", "done": True},
        {"action": "click", "text": 12},
        {"action": "type", "text": "hi", "submit": "false"},
        {"action": "type", "text": []},
        {"action": "type", "element": 1},
        {"action": "type", "submit": True, "text": ""},
        {"action": "type", "text": "sample", "selector": "  "},
        {"action": "scroll", "amount": True},
        {"action": "wait", "seconds": float("inf")},
        {"action": "click", "element": 1, "args": {"element": 2}},
        {"action": "not-an-action"},
        None,
        4,
        ["done"],
    ],
)
def test_malformed_decisions_are_not_valid_actions(value):
    result = LLM.__new__(LLM).parse_action(json.dumps(value))
    assert result.action is None and not result.is_valid


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)
    agent = Agent(agent_config=AgentConfig(memory_db=tmp_path / "fixture.db", use_adaptive=False))
    agent.hand = MagicMock()
    agent.hand.get_url.return_value = "https://example.org/report"
    agent.hand.get_html.return_value = "<html><body>Monthly report</body></html>"
    agent.hand.get_title.return_value = "Reports"
    agent.check_browser_health = lambda: True
    agent.detector = MagicMock()
    agent.detector.detect_challenge.return_value.detected = False
    monkeypatch.setattr(
        "blackreach.agent.walk_dom", lambda *a, **k: {"elements": [], "text_summary": "Report"}
    )
    agent.llm.config.context_size = "large"
    with agent.persistent_memory:
        yield agent


def test_invalid_decision_never_leaves_the_requested_page(agent):
    agent.llm.generate.return_value = json.dumps({"done": False, "thought": "wait"})
    result = agent._step("Download a PDF", 1, quiet=True)
    assert result.get("recoverable") and not result["done"]
    agent.hand.goto.assert_not_called()
    assert agent.session_memory.action_count == 0


def test_next_prompt_names_what_was_wrong_with_the_refused_reply(agent):
    agent.llm.generate.return_value = '{"action":"click","text":12}'
    result = agent._step("Find the total", 1, quiet=True)
    agent._step("Find the total", 2, quiet=True)
    assert "Expected a string for text" in result["error"]
    assert "Expected a string for text" in agent.llm.generate.call_args.args[1]
