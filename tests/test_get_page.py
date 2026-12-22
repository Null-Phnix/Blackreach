"""get_page() returns what a page shows, on both browser backends."""

import json
import socket
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, patch

import pytest

from blackreach.api import ApiConfig, BlackreachAPI
from blackreach.browser_landing import LandingLog
from blackreach.browser_playwright import Hand
from blackreach.exceptions import BrowserError, BrowserNotReadyError
from blackreach.extras import browser_starsearch

SITE = "http://public.test"
LONG = "https://example.com/" + "x" * 200
CONTENT = {
    "text": "Public article",
    "links": [{"text": "Long", "href": LONG}],
    "images": [{"src": f"{SITE}/a.png", "alt": "A"}],
}
PAGES = {
    "/docs/report": f"""
        <title>Report</title><style>.off {{ display: none }}</style>
        <nav><a href="/">Home</a></nav>
        <main><h1>Monthly report</h1><p>{"Real text. " * 700}</p>
        <a href="next?page=2">Next
            page</a> <a href="{LONG}">Long</a> <a href="/cart" aria-label="Cart"></a>
        <a href="#">Top</a> <a href="javascript:void(0)">Script</a>
        <a class="off" href="/hidden">hidden-fixture</a>
        <img src="/chart.png" alt="Sales chart" width="50" height="50">
        <input value="field-fixture"><textarea>field-fixture</textarea></main>
        <footer>Last line</footer><script>"script-fixture"</script>""",
    "/blank": "<title>Blank</title><body></body>",
    "/unrendered": "<title>Off</title><body style='display:none'>Off<script>1</script></body>",
    "/challenge": "<title>Just a moment...</title><body>Checking your browser</body>",
}


@pytest.fixture
def public_site(monkeypatch):
    """Give public.test a public address, so the private-network guard allows it."""
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
    ])


@pytest.fixture
def api(tmp_path, public_site):
    config = ApiConfig(
        headless=True, download_dir=tmp_path / "files", memory_db=tmp_path / "work.db"
    )
    with patch("blackreach.agent.LLM"), BlackreachAPI(config) as client:
        yield client


@pytest.fixture
def chromium_api(api, chromium_runtime, monkeypatch):
    """A client whose own Playwright browser gets public.test from PAGES."""
    # A fulfilled route has no server address for the guard to judge.
    monkeypatch.setattr(LandingLog, "_peer", lambda *_: "93.184.216.34")
    monkeypatch.setattr("blackreach.agent.Hand", Hand)
    start = Hand.wake

    def wake(hand):
        start(hand)
        hand.page.route("**/*", lambda route: route.fulfill(
            content_type="text/html", body=PAGES.get(route.request.url.removeprefix(SITE), ""),
        ))

    monkeypatch.setattr(Hand, "wake", wake)
    return api


@pytest.mark.integration
def test_chromium_page_comes_back_whole(chromium_api):
    page = chromium_api.get_page(f"{SITE}/docs/report")

    assert page["title"] == "Report" and page["challenge"] is None
    assert page["text"].startswith("Home") and page["text"].endswith("Last line")
    assert page["text"].count("Real text.") == 700
    assert "-fixture" not in json.dumps(page)
    assert page["links"] == [
        {"text": "Home", "href": f"{SITE}/"},
        {"text": "Next page", "href": f"{SITE}/docs/next?page=2"},
        {"text": "Long", "href": LONG},
        {"text": "Cart", "href": f"{SITE}/cart"},
    ]
    assert page["images"] == [{"src": f"{SITE}/chart.png", "alt": "Sales chart"}]


@pytest.mark.integration
@pytest.mark.parametrize("path", ["/blank", "/unrendered"])
def test_chromium_page_that_shows_nothing_is_an_error(chromium_api, path):
    with pytest.raises(BrowserError, match="Nothing could be read"):
        chromium_api.get_page(SITE + path)


@pytest.mark.integration
def test_chromium_bot_check_is_marked(chromium_api, monkeypatch):
    monkeypatch.setattr(Hand, "_wait_for_challenge_resolution", lambda *args, **kwargs: False)
    assert chromium_api.get_page(f"{SITE}/challenge")["challenge"]


@pytest.fixture
def mock_api(api):
    """A client on a mocked browser that shows CONTENT."""
    hand = MagicMock()
    hand.get_url.return_value = f"{SITE}/docs/report"
    hand.get_html.return_value = "<p>Public article</p>"
    hand.get_title.return_value = "Report"
    hand.page.evaluate.return_value = CONTENT
    api._get_agent().hand = hand
    return api, hand


def test_page_fields_reach_the_caller(mock_api):
    api, _ = mock_api
    page = api.get_page(f"{SITE}/docs/report")
    assert {name: page[name] for name in CONTENT} == CONTENT


@pytest.mark.parametrize("read", [None, {"text": "", "links": [], "images": []}])
def test_empty_read_is_an_error(mock_api, read):
    api, hand = mock_api
    hand.page.evaluate.return_value = read
    with pytest.raises(BrowserError, match="Nothing could be read"):
        api.get_page(f"{SITE}/docs/report")


def test_failed_read_is_an_error(mock_api):
    api, hand = mock_api
    hand.page.evaluate.side_effect = RuntimeError("page crashed")
    with pytest.raises(RuntimeError, match="page crashed"):
        api.get_page(f"{SITE}/docs/report")


def test_page_that_turns_private_during_the_read_is_not_returned(mock_api):
    api, hand = mock_api
    hand.refuse_private_landing.side_effect = BrowserError("private")
    with pytest.raises(BrowserError, match="private"):
        api.get_page(f"{SITE}/docs/report")


def test_browser_that_cannot_start_is_an_error(mock_api):
    api, hand = mock_api
    hand.ensure_awake.return_value = False
    with pytest.raises(BrowserNotReadyError):
        api.get_page(f"{SITE}/docs/report")
    hand.goto.assert_not_called()


def test_starsearch_backend_returns_the_same_fields(api, tmp_path):
    """The daemon evaluates an expression, so the script must not be a bare function."""
    hand = browser_starsearch.Hand(download_dir=tmp_path)
    hand._browser, hand._session = Mock(), Mock()
    hand._document_ids = False

    def evaluate(script):
        if "querySelectorAll('img')" in script:
            return CONTENT if script.strip().endswith("()") else None
        if "document.readyState" in script:
            return {"ready": True}
        return "Report" if script == "document.title" else f"{SITE}/docs/report"

    hand._session.evaluate.side_effect = evaluate
    hand._session.get_content.return_value = SimpleNamespace(html="<p>Public</p>", text="Public")
    api._get_agent().hand = hand

    page = api.get_page(f"{SITE}/docs/report")
    assert {name: page[name] for name in CONTENT} == CONTENT
    assert page["title"] == "Report"
