"""A report may have no controls. Reading it must not click, reload or send field contents."""

import json
from unittest.mock import MagicMock, patch

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.dom_walker import walk_dom

PAGE = "https://example.org/report"


@pytest.fixture
def agent(tmp_path, monkeypatch):
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    with patch("blackreach.agent.LLM"):
        a = Agent(agent_config=AgentConfig(memory_db=tmp_path / "db", use_adaptive=False))
    a.hand = MagicMock()
    a.hand.get_url.return_value = PAGE
    a.hand.get_html.return_value = "<html><body>Report</body></html>"
    a.hand.get_title.return_value = "Report"
    a.detector = MagicMock()
    a.detector.detect_challenge.return_value.detected = False
    a.check_browser_health = lambda: True
    a.llm.config.context_size = "small"
    a.llm.generate.return_value = json.dumps({"action": "done", "result": "Entry 19 [S1]."})
    yield a
    a.persistent_memory.close()


@pytest.mark.parametrize("text", ["Published reference 19", "Monthly report. " * 50])
def test_readable_report_needs_no_reload_or_render_events(agent, text):
    with patch(
        "blackreach.agent.walk_dom",
        return_value={"url": PAGE, "elements": [], "text_summary": text},
    ) as walk:
        result = agent._step("Summarize the report with a source", 1, quiet=True)
    assert result["done"] and result["sources"][0]["url"] == PAGE
    assert walk.call_count == 1
    agent.hand.force_render.assert_not_called()
    agent.hand.refresh.assert_not_called()


def test_late_render_is_reobserved_without_interacting(agent):
    pages = [
        {"url": PAGE, "elements": [], "text_summary": value}
        for value in ("", "Loading…", "Entry 19")
    ]
    with patch("blackreach.agent.walk_dom", side_effect=pages) as walk:
        result = agent._step("Summarize with a source", 1, quiet=True)
    assert result["done"] and walk.call_count == 3
    assert "Entry 19" in agent.llm.generate.call_args.args[1]
    agent.hand.force_render.assert_not_called()
    agent.hand.refresh.assert_not_called()


def test_loading_shell_cannot_become_a_cited_observation(agent):
    with patch(
        "blackreach.agent.walk_dom",
        return_value={"url": PAGE, "elements": [], "text_summary": "Loading..."},
    ) as walk:
        result = agent._step("Summarize with a source", 1, quiet=True)
    assert 1 < walk.call_count <= 5
    assert not result["done"] and not agent._page_evidence
    agent.hand.force_render.assert_not_called()
    agent.hand.refresh.assert_not_called()


@pytest.mark.integration
@pytest.mark.usefixtures("chromium_runtime")
def test_chromium_keeps_short_static_text_and_omits_prefilled_and_hidden_values():
    from playwright.sync_api import sync_playwright

    with sync_playwright() as driver:
        browser = driver.chromium.launch(headless=True)
        try:
            page = browser.new_page(offline=True)
            page.set_content("<main><p>Order #119 ready.</p></main>")
            observation = walk_dom(page)
            assert (
                not observation["elements"] and observation["text_summary"] == "Order #119 ready."
            )
            page.set_content("""
                <style>.concealed { display:none }</style>
                <main><p>Visible report 18.</p>
                <div hidden>hidden-fixture</div><section class="concealed">private-fixture</section>
                <details><summary>More details</summary>closed-fixture</details>
                <input type="password" value="password-fixture" placeholder="Access key">
                <input value="prefilled-fixture" placeholder="Account name">
                <label for="notes">Notes <textarea id="notes">textarea-fixture</textarea></label>
                <div contenteditable="true">editor-fixture</div>
                <button>Submit</button><input type="submit" value="Save now"></main>""")
            observation = walk_dom(page)
            rendered = json.dumps(observation)
            assert "Visible report 18" in observation["text_summary"]
            assert "Account name" in rendered and "Submit" in rendered and "Save now" in rendered
            assert "-fixture" not in rendered
            assert page.locator("#notes").input_value() == "textarea-fixture"
            assert page.locator("input[type=password]").input_value() == "password-fixture"
        finally:
            browser.close()
