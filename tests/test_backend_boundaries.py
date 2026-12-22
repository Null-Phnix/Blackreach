"""The Python planner selects one execution backend. The Rust browser is independent."""

import json
import os
import site
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from blackreach import browser_playwright, exceptions
from blackreach.agent import Agent
from blackreach.extras import browser_starsearch as star


def test_starsearch_agent_import_does_not_load_a_second_browser(tmp_path):
    script = """
import json, sys
from blackreach.agent import Agent
from blackreach.browser import Hand, get_backend
print(json.dumps({"backend": get_backend(), "module": Hand.__module__,
                  "playwright": any(name == 'playwright' or name.startswith('playwright.')
                                    or name == 'blackreach.browser_playwright' for name in sys.modules)}))
"""
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "PYTHONUSERBASE": site.getuserbase(),
        "BLACKREACH_BROWSER_BACKEND": "starsearch",
    }
    result = subprocess.run(
        [sys.executable, "-c", script],
        check=True,
        env=env,
        capture_output=True,
        text=True,
        timeout=25,
    )
    observed = json.loads(result.stdout)
    assert observed == {"backend": "starsearch", "module": star.__name__, "playwright": False}


@pytest.mark.parametrize("name", ["ProxyConfig", "ProxyType", "ProxyRotator"])
def test_adapters_share_configuration_types(name):
    assert getattr(star, name) is getattr(browser_playwright, name)


@pytest.mark.parametrize(
    "name",
    [
        "BrowserNotReadyError",
        "ElementNotFoundError",
        "DownloadError",
        "InvalidActionArgsError",
        "UnknownActionError",
    ],
)
def test_adapters_raise_the_same_agent_errors(name):
    assert getattr(star, name) is getattr(exceptions, name) is getattr(browser_playwright, name)


def test_starsearch_navigation_does_not_probe_the_url_outside_the_session(tmp_path):
    agent = Agent.__new__(Agent)
    agent.hand = star.Hand(download_dir=tmp_path)
    agent.hand.goto = MagicMock()
    agent.config = SimpleNamespace(use_adaptive=True, start_url="https://example.org/document")
    agent._router = MagicMock()
    assert agent._navigate_with_scan("https://example.org/document")
    agent.hand.goto.assert_called_once_with("https://example.org/document")
    agent._router.plan_for.assert_not_called()
    with pytest.raises(exceptions.NavigationError):
        agent._navigate_with_scan("file:///invalid")
    agent.hand.goto.assert_called_once()


def test_playwright_failed_launch_releases_the_driver_and_can_retry(tmp_path):
    hand = browser_playwright.Hand(headless=True, download_dir=tmp_path)
    started = MagicMock()
    started.chromium.launch.side_effect = RuntimeError("fixture missing browser")
    with patch.object(browser_playwright, "sync_playwright") as factory:
        factory.return_value.start.return_value = started
        with pytest.raises(RuntimeError, match="missing browser"):
            hand.wake()
        started.stop.assert_called_once()
        assert hand._playwright is None and not hand.is_awake
        hand.sleep()
        started.stop.assert_called_once()


def test_playwright_cleanup_attempts_every_resource_when_context_close_fails(tmp_path):
    hand = browser_playwright.Hand(headless=True, download_dir=tmp_path)
    browser = hand._browser = MagicMock()
    driver = hand._playwright = MagicMock()
    context = hand._context = MagicMock()
    context.close.side_effect = RuntimeError("fixture context failed")
    with pytest.raises(RuntimeError, match="context failed"):
        hand.sleep()
    browser.close.assert_called_once()
    driver.stop.assert_called_once()
    assert hand._browser is hand._playwright is hand._context is hand._page is None
    hand.sleep()
    context.close.assert_called_once()


def test_python_distribution_has_no_native_browser_build_input():
    root = Path(__file__).resolve().parents[1]
    assert not (root / "browser" / "Cargo.toml").exists()
    project = (root / "pyproject.toml").read_text()
    assert "blackreach-browser-rs" not in project and "blackreach-browser/" not in project


@pytest.mark.parametrize("created", ["nothing", "tab", "context"])
@pytest.mark.parametrize("failed_start", [False, True])
def test_attached_browser_releases_only_its_own_resources(tmp_path, created, failed_start):
    hand = browser_playwright.Hand(
        use_cdp=True, cdp_endpoint="http://127.0.0.1:9222", download_dir=tmp_path
    )
    browser, context, page, driver = MagicMock(), MagicMock(), MagicMock(), MagicMock()
    browser.contexts = [] if created == "context" else [context]
    context.pages = [page] if created == "nothing" else []
    browser.new_context.return_value = context
    context.new_page.return_value = page
    driver.chromium.connect_over_cdp.return_value = browser
    if failed_start:
        page.on.side_effect = RuntimeError("fixture setup failed")
    with (
        patch.object(browser_playwright, "sync_playwright") as factory,
        patch.object(browser_playwright, "CDP_AVAILABLE", True),
    ):
        factory.return_value.start.return_value = driver
        if failed_start:
            with pytest.raises(RuntimeError, match="fixture setup failed"):
                hand.wake()
        else:
            with hand:
                assert hand.page is page
        hand.sleep()
    # An owned context closes its own tab. A borrowed one stays untouched.
    assert page.close.call_count == int(created == "tab")
    assert context.close.call_count == int(created == "context")
    browser.close.assert_not_called()
    driver.stop.assert_called_once()
