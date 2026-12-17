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

from blackreach import browser_landing, browser_playwright, multi_tab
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
        real_peer = browser_landing.response_peer

        def peer(response):
            if response is not None and response.url.startswith(PUBLIC):
                return "93.184.216.34"
            return real_peer(response)

        monkeypatch.setattr(browser_landing, "response_peer", peer)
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

    # The click's document is judged by its server, 127.0.0.1, so the page is
    # blanked rather than sent back.
    assert hand.page.url == "about:blank"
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


class _StallingHandler(BaseHTTPRequestHandler):
    """Sends the start of the secret page, then stalls, so the load commits
    and DOMContentLoaded never comes."""

    def do_GET(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.end_headers()
        self.wfile.write(f"<html><title>{SECRET}</title><body>{SECRET}".encode() + b" " * 4096)
        self.wfile.flush()
        threading.Event().wait(8)

    def log_message(self, fmt, *args):
        return


class _LateHandler(BaseHTTPRequestHandler):
    """Answers /late<N> only on the Nth request for it, and only after that
    load has given up, so the page commits after the last failed-load check.
    Earlier requests, from goto's retries, are never answered."""

    requests: dict = {}

    def do_GET(self):
        if self.path.startswith("/late"):
            seen = self.requests[self.path] = self.requests.get(self.path, 0) + 1
            if seen < int(self.path[len("/late"):]):
                threading.Event().wait(15)
                return
            threading.Event().wait(2.5)
            body = f"<html><title>{SECRET}</title><body>{SECRET}</body></html>".encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        _StallingHandler.do_GET(self)

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def rebinding(monkeypatch):
    """rebind.test looks public to the guard, but Chromium connects to loopback."""
    from http.server import ThreadingHTTPServer

    from playwright.sync_api import BrowserType

    _LateHandler.requests = {}
    server = ThreadingHTTPServer(("127.0.0.1", 0), _LateHandler)
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    real_launch = BrowserType.launch

    def launch(self, *args, **kwargs):
        rule = "--host-resolver-rules=MAP rebind.test 127.0.0.1"
        kwargs["args"] = [*(kwargs.get("args") or []), rule]
        return real_launch(self, *args, **kwargs)

    monkeypatch.setattr(BrowserType, "launch", launch)
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host == "rebind.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(browser_playwright, "GOTO_TIMEOUT_MS", 2000)
    try:
        yield f"http://rebind.test:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


def test_load_that_commits_then_times_out_on_a_loopback_server_is_refused(rebinding, tmp_path):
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
        with pytest.raises(PrivateNetworkError):
            browser.goto(rebinding)
        assert browser.page.url == "about:blank"
        assert SECRET not in browser.page.content()


def test_tab_load_that_commits_then_times_out_on_a_loopback_server_is_refused(rebinding, hand):
    manager = SyncTabManager(hand.page.context, direct_connection=True)
    tab = manager.create_tab()
    tab.page.set_default_navigation_timeout(2000)

    assert manager.navigate_in_tab(tab.tab_id, rebinding) is False
    assert "private network" in manager.tabs[tab.tab_id].error
    assert tab.page.url == "about:blank"


def test_committed_document_is_matched_to_the_response_that_delivered_it(hand, secret_url):
    before = hand._landings.navigations
    hand.goto(secret_url + "#part")

    log = hand._landings
    assert log.navigations == before + 1
    assert log.document_response is not None and log.document_response.url == secret_url
    assert log.document_response.server_addr()["ipAddress"] == "127.0.0.1"


def test_hash_and_push_state_changes_are_the_same_document(hand, secret_url):
    hand.goto(secret_url)
    log = hand._landings
    before, response = log.navigations, log.document_response
    hand.page.evaluate("location.hash = 'part'")
    hand.page.evaluate("history.pushState({}, '', '/elsewhere')")
    hand.page.wait_for_url("**/elsewhere")
    assert log.navigations == before and log.document_response is response
    assert log.document_url.endswith("/elsewhere")


def test_failed_load_shows_an_error_page_with_no_server_and_keeps_its_error(hand):
    # Nothing listens on this port, so Chromium commits its own error page.
    import socket as real_socket

    probe = real_socket.socket()
    probe.bind(("127.0.0.1", 0))
    port = probe.getsockname()[1]
    probe.close()
    hand._requested_url = f"http://127.0.0.1:{port}/"
    with pytest.raises(Exception) as caught:
        hand.goto(f"http://127.0.0.1:{port}/")
    assert not isinstance(caught.value, PrivateNetworkError)


def _mark_scripts(mark):
    from blackreach.extras.browser_starsearch import _READ_CHECK_SCRIPT, _READ_MARK_SCRIPT

    quoted = f'"{mark}"'
    return _READ_MARK_SCRIPT % quoted, _READ_CHECK_SCRIPT % quoted


def test_starsearch_read_mark_sees_a_round_trip_through_history(hand, secret_url, monkeypatch):
    # The StarSearch mark scripts, run in real Chromium. history.back() can
    # restore the public document from the back-forward cache, so its window
    # survives. pagehide still fired, so the mark shows the page was left.
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    begin, check = _mark_scripts("__blackreach_read_test")

    assert hand.page.evaluate(begin) == f"{PUBLIC}/index.html"
    hand.page.evaluate("location.hash = 'section'")
    assert hand.page.evaluate(check)["intact"] is True

    begin, check = _mark_scripts("__blackreach_read_test_2")
    hand.page.evaluate(begin)
    hand.page.click("#same")
    hand.page.wait_for_url(secret_url)
    hand.page.go_back()
    hand.page.wait_for_url(f"{PUBLIC}/index.html#section")
    state = hand.page.evaluate(check)
    assert state["href"] == f"{PUBLIC}/index.html#section" and state["intact"] is False


def test_starsearch_read_mark_records_pagehide_on_a_surviving_document(hand, secret_url, monkeypatch):
    # A document restored from the back-forward cache keeps its window, so
    # only pagehide shows it was left. Playwright's Chromium did not restore
    # from that cache here, so the event is dispatched as the browser would.
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    begin, check = _mark_scripts("__blackreach_read_bfcache")

    hand.page.evaluate(begin)
    hand.page.evaluate("dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
    assert hand.page.evaluate(check)["intact"] is False


def test_starsearch_read_check_retires_its_listener(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    begin, check = _mark_scripts("__blackreach_read_retire")

    hand.page.evaluate(begin)
    assert hand.page.evaluate(check)["intact"] is True
    # The listener is gone: a later pagehide no longer reaches this mark.
    hand.page.evaluate("dispatchEvent(new PageTransitionEvent('pagehide', { persisted: true }))")
    assert hand.page.evaluate(check)["intact"] is True


def _rebinding_hand(tmp_path):
    # goto's retry decorator uses its own settings, three attempts.
    return Hand(
        headless=True,
        stealth_config=StealthConfig(
            min_delay=0.0, max_delay=0.01, randomize_viewport=False,
            randomize_user_agent=False, human_mouse=False,
        ),
        retry_config=RetryConfig(max_attempts=1, base_delay=0.1),
        download_dir=tmp_path / "downloads",
    )


def test_document_that_commits_after_goto_gave_up_is_refused_at_the_next_read(rebinding, tmp_path, monkeypatch):
    monkeypatch.setattr(browser_playwright, "GOTO_TIMEOUT_MS", 1000)
    # goto makes three attempts, so the third request is the one answered.
    late = rebinding + "late3"
    browser = _rebinding_hand(tmp_path)
    with browser:
        with pytest.raises(Exception) as caught:
            browser.goto(late)
        assert not isinstance(caught.value, PrivateNetworkError)
        # Chromium keeps loading, and the document commits after goto failed.
        browser.page.wait_for_url(late, timeout=10000)

        with pytest.raises(PrivateNetworkError):
            browser.read_mark()
        assert browser.page.url == "about:blank"
        assert SECRET not in browser.page.content()


def test_tab_document_that_commits_after_the_load_gave_up_is_refused_by_read_tab(rebinding, hand):
    late = rebinding + "late1"
    manager = SyncTabManager(hand.page.context, direct_connection=True)
    tab = manager.create_tab()
    tab.page.set_default_navigation_timeout(1000)

    assert manager.navigate_in_tab(tab.tab_id, late) is False
    assert "private network" not in manager.tabs[tab.tab_id].error
    tab.page.wait_for_url(late, timeout=8000)

    with pytest.raises(PrivateNetworkError):
        manager.read_tab(tab.tab_id)
    assert tab.page.url == "about:blank"
