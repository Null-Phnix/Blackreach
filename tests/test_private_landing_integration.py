"""Real Chromium: a public page must not hand the agent a private one.

``public.test`` is served by a Playwright route and given a public address
for the guard's lookup, so no internet is needed. It redirects or links to a
loopback server that holds a secret.
"""

import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import patch

import pytest

from blackreach import browser_playwright, multi_tab
from blackreach.agent import Agent, AgentConfig
from blackreach.browser import Hand
from blackreach.exceptions import PrivateNetworkError
from blackreach.multi_tab import SyncTabManager
from blackreach.resilience import RetryConfig
from blackreach.stealth import StealthConfig

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("chromium_runtime")]

SECRET = "LOOPBACK-SECRET-7731"
PUBLIC = "http://public.test"


class _SecretHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"<html><title>{SECRET}</title><body>{SECRET}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def secret_url():
    server = HTTPServer(("127.0.0.1", 0), _SecretHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/secret"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def hand(tmp_path):
    browser = Hand(
        headless=True,
        stealth_config=StealthConfig(
            min_delay=0.0, max_delay=0.01, randomize_viewport=False,
            randomize_user_agent=False, human_mouse=False,
        ),
        retry_config=RetryConfig(max_attempts=2, base_delay=0.1),
        download_dir=tmp_path / "downloads",
    )
    with browser:
        yield browser


def _serve_public(hand, secret_url, monkeypatch, public_peer=True):
    """Answer public.test with a redirect or a page that links to the secret.

    The guard looks up the landing host, and judges the IP that served the
    page. public.test gets a public address for both, as a real site would. A
    route that fulfills a request has no server address of its own.
    """
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host == "public.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    if public_peer:
        real_peer = browser_playwright.response_peer

        def peer(response):
            if response is not None and response.url.startswith(PUBLIC):
                return "93.184.216.34"
            return real_peer(response)

        monkeypatch.setattr(browser_playwright, "response_peer", peer)
        monkeypatch.setattr(multi_tab, "response_peer", peer)

    def respond(route):
        url = route.request.url
        if url.endswith("/redirect"):
            route.fulfill(status=302, headers={"Location": secret_url})
        else:
            route.fulfill(
                status=200,
                content_type="text/html",
                body=(
                    "<html><title>Public</title><body><p>public page</p>"
                    f"<a id='same' href='{secret_url}'>same tab</a>"
                    f"<a id='popup' href='{secret_url}' target='_blank'>new tab</a>"
                    "</body></html>"
                ),
            )

    hand.page.route(f"{PUBLIC}/**", respond)
    return respond


def _page_text(hand):
    return hand.page.content() + hand.page.url


def test_public_redirect_to_loopback_is_refused_and_left(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)

    with pytest.raises(PrivateNetworkError):
        hand.goto(f"{PUBLIC}/redirect")

    assert SECRET not in _page_text(hand)
    assert not hand.page.url.startswith("http://127.0.0.1")


def test_click_from_public_page_to_loopback_is_refused(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")

    hand.page.click("#same")
    hand.page.wait_for_url(secret_url)
    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()

    assert hand.page.url == f"{PUBLIC}/index.html"
    assert SECRET not in _page_text(hand)


def test_new_tab_from_public_page_is_never_the_page_the_hand_reads(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")

    with hand.page.context.expect_page() as opened:
        hand.page.click("#popup")
    opened.value.wait_for_load_state()

    hand.refuse_private_landing()
    assert hand.page.url == f"{PUBLIC}/index.html"
    assert SECRET not in hand.get_html()


def test_loopback_page_the_caller_chose_still_opens(hand, secret_url):
    hand.goto(secret_url)
    hand.refuse_private_landing()

    assert SECRET in hand.get_html()


def test_page_with_no_server_address_is_refused(hand, secret_url, monkeypatch):
    # Chromium gives no server address for a fulfilled route. Nothing shows
    # it came from a service worker, so the guard cannot verify it.
    _serve_public(hand, secret_url, monkeypatch, public_peer=False)

    with pytest.raises(PrivateNetworkError):
        hand.goto(f"{PUBLIC}/index.html")
    assert hand.page.url == "about:blank"


def _round_trip(page, secret_url, read):
    """Read the page while a script takes it to the secret and back again."""
    page.evaluate(f"location.href = {secret_url!r}")
    page.wait_for_url(secret_url)
    text = read()
    page.evaluate(f"location.href = {PUBLIC + '/index.html'!r}")
    page.wait_for_url(f"{PUBLIC}/index.html")
    return text


def test_read_that_spans_a_private_page_is_refused(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    hand.refuse_private_landing()

    html = _round_trip(hand.page, secret_url, hand.page.content)

    # The read saw the secret, and the page is public again.
    assert SECRET in html and hand.page.url == f"{PUBLIC}/index.html"
    with pytest.raises(PrivateNetworkError, match="127.0.0.1"):
        hand.refuse_private_landing()
    hand.refuse_private_landing()


def test_hash_change_during_a_read_is_not_refused(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")

    hand.page.evaluate("location.hash = 'section'")
    hand.page.wait_for_url(f"{PUBLIC}/index.html#section")
    hand.refuse_private_landing()


def test_agent_drops_a_step_whose_read_spans_a_private_page(hand, secret_url, monkeypatch, tmp_path):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    agent = Agent(agent_config=AgentConfig(memory_db=tmp_path / "agent.db"))
    agent._current_goal = "test"
    agent.hand = hand
    read = hand.get_html
    monkeypatch.setattr(hand, "get_html", lambda **kwargs: _round_trip(hand.page, secret_url, lambda: read(**kwargs)))

    with patch.object(agent, "check_browser_health", return_value=True):
        with patch.object(agent.llm, "generate") as generate:
            result = agent._step("test goal", 1, quiet=True)

    assert result["recoverable"] is True and "private network" in result["error"]
    generate.assert_not_called()


def test_tab_read_that_spans_a_private_page_is_refused(hand, secret_url, monkeypatch):
    respond = _serve_public(hand, secret_url, monkeypatch)
    manager = SyncTabManager(hand.page.context, direct_connection=True)
    tab = manager.create_tab()
    tab.page.route(f"{PUBLIC}/**", respond)
    assert manager.navigate_in_tab(tab.tab_id, f"{PUBLIC}/index.html") is True
    read = tab.page.content
    monkeypatch.setattr(tab.page, "content", lambda: _round_trip(tab.page, secret_url, read))

    with pytest.raises(PrivateNetworkError, match="127.0.0.1"):
        manager.read_tab(tab.tab_id)
