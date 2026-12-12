"""Doctor must exercise only a fresh, local blank page and release its own session."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner

from blackreach.cli import cli


def invoke(*args):
    with patch("blackreach.cli.check_ollama_running") as service:
        result = CliRunner().invoke(cli, ["doctor", "--offline", "--json", *args])
        service.assert_not_called()
    return result


def test_offline_doctor_does_not_start_a_browser_without_opt_in():
    with patch("blackreach.browser.Hand") as hand:
        result = invoke()
    assert result.exit_code == 0
    hand.assert_not_called()
    assert not json.loads(result.output)["browser_launch_tested"]


@pytest.mark.parametrize("failure", ["launch", "existing", "content", "cleanup"])
def test_probe_never_mutates_an_existing_tab_or_echoes_raw_errors(failure):
    with patch("blackreach.browser.Hand") as factory:
        hand = factory.return_value
        hand.get_url.return_value = (
            "https://example.org/private" if failure == "existing" else "about:blank"
        )
        if failure == "launch":
            hand.wake.side_effect = OSError("secret-fixture-value")
        if failure == "cleanup":
            hand.sleep.side_effect = OSError("secret-fixture-value")
        hand.page.evaluate.return_value = False
        response = invoke("--probe-browser")
    assert response.exit_code == 1
    assert "secret-fixture-value" not in response.output
    assert "example.org/private" not in response.output
    body = json.loads(response.output)
    assert not body["browser_probe"]["success"]
    assert body["browser_probe"]["released"] is (failure != "cleanup")
    hand.sleep.assert_called_once_with()
    hand.goto.assert_not_called()
    if failure in {"existing", "launch"}:
        hand.page.evaluate.assert_not_called()


def test_probe_rejects_incompatible_starsearch_browser_without_session():
    from blackreach.browser_probe import probe_browser

    with patch("blackreach.browser.Hand") as hand:
        status = probe_browser("firefox", {"backend": "starsearch", "client_importable": True})
    assert not status["success"] and status["code"] == "unsupported_browser"
    hand.assert_not_called()


def test_inactive_starsearch_never_auto_starts_on_doctor():
    from blackreach.browser_probe import probe_browser

    with (
        patch("blackreach.browser.Hand") as hand,
        patch("blackreach.browser._starsearch_available", return_value=False),
    ):
        status = probe_browser("chromium", {"backend": "starsearch", "client_importable": True})
    assert not status["success"] and status["code"] == "daemon_unavailable"
    hand.assert_not_called()


def test_starsearch_doctor_does_not_require_a_playwright_install(monkeypatch):
    from blackreach import runtime_info

    monkeypatch.setattr(
        runtime_info,
        "runtime_info",
        lambda: {"backend": "starsearch", "client_importable": True, "source_sha256": None},
    )
    with patch("blackreach.cli.check_playwright_browsers") as check:
        result = invoke()
    assert result.exit_code == 0
    check.assert_not_called()
    assert not any(
        "playwright" in item["name"].lower() for item in json.loads(result.output)["checks"]
    )


@pytest.mark.integration
@pytest.mark.usefixtures("chromium_runtime")
def test_installed_chromium_can_complete_the_probe():
    response = invoke("--probe-browser")
    body = json.loads(response.output)
    assert response.exit_code == 0, body
    assert body["browser_launch_tested"]
    assert not body["provider_access_tested"]
    assert body["browser_probe"]["success"] and body["browser_probe"]["released"]
