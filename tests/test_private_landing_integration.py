"""Real Chromium: a public page must not hand the agent a private one.

``public.test`` is served by a Playwright route and given a public address
for the guard's lookup, so no internet is needed. It redirects or links to a
loopback server that holds a secret.
"""

import json
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer
from unittest.mock import MagicMock, patch

import pytest

from blackreach import browser_landing, browser_playwright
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
        self.server.hits.append(self.path)
        body = f"<html><title>{SECRET}</title><body>{SECRET}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def secret_server():
    server = HTTPServer(("127.0.0.1", 0), _SecretHandler)
    server.hits = []
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def secret_url(secret_server):
    return f"http://127.0.0.1:{secret_server.server_address[1]}/secret"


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
        real_peer = browser_landing.LandingLog._peer

        def peer(log, document):
            # Only a document with a real response gets the public address.
            # A document with none keeps failing as it would in production.
            if log._judge_peer and document.url.startswith(PUBLIC) and document.loader in log._served:
                return "93.184.216.34"
            return real_peer(log, document)

        monkeypatch.setattr(browser_landing.LandingLog, "_peer", peer)

    def respond(route):
        url = route.request.url
        if url.endswith("/slow"):
            time.sleep(0.5)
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

    # A refused page that is still shown is blanked.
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


def test_hash_and_push_state_changes_are_not_new_documents(hand, secret_url, monkeypatch):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    hand.page.evaluate("location.hash = 'part'")
    hand.page.evaluate("history.pushState({}, '', '/elsewhere')")
    hand.page.wait_for_url("**/elsewhere")
    hand.page.evaluate("1")  # a round trip, so every event has arrived
    assert hand._landings._documents == []
    hand.refuse_private_landing()


def test_push_state_while_a_load_is_pending_does_not_refuse_the_load(hand, secret_url, monkeypatch):
    # The old page changes its path while the next document is still on its
    # way. Chromium reports that as a same-document change, not a document.
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    events = []
    session = hand._landings._session
    session.on("Network.requestWillBeSent",
               lambda e: events.append("request") if e["request"]["url"].endswith("/slow") else None)
    session.on("Page.navigatedWithinDocument",
               lambda e: events.append("same document") if e["url"].endswith("/moved") else None)
    session.on("Page.frameNavigated",
               lambda e: events.append("commit") if e["frame"]["url"].endswith("/slow") else None)
    hand.page.evaluate("setTimeout(() => history.pushState({}, '', '/moved'), 100)")
    hand.goto(f"{PUBLIC}/slow")
    assert hand.page.url == f"{PUBLIC}/slow"
    # The pushState ran on the old page while the load was pending.
    assert events == ["request", "same document", "commit"]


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
            browser.refuse_private_landing()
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


def test_check_during_a_stalled_navigation_returns_at_once(rebinding, tmp_path):
    # Page.getFrameTree would wait here until the server answers. The check
    # must not, and the document is judged once it commits.
    late = rebinding + "late1"
    browser = _rebinding_hand(tmp_path)
    with browser:
        browser.page.evaluate(f"location.href = {late!r}")
        started = time.monotonic()
        browser.refuse_private_landing()
        assert time.monotonic() - started < 1.0

        browser.page.wait_for_url(late, timeout=10000)
        with pytest.raises(PrivateNetworkError, match="rebind.test"):
            browser.refuse_private_landing()


def test_firefox_on_a_direct_connection_refuses_a_page_it_cannot_verify(secret_url, monkeypatch, tmp_path):
    # Firefox has no CDP, so no server address: a public page fails closed.
    browser = Hand(
        headless=True,
        browser_type="firefox",
        stealth_config=StealthConfig(
            min_delay=0.0, max_delay=0.01, randomize_viewport=False,
            randomize_user_agent=False, human_mouse=False,
        ),
        retry_config=RetryConfig(max_attempts=1, base_delay=0.1),
        download_dir=tmp_path / "downloads",
    )
    try:
        browser.wake()
    except Exception as exc:
        if "Executable doesn't exist" not in str(exc):
            raise
        pytest.skip("The Firefox build is not installed")
    try:
        _serve_public(browser, secret_url, monkeypatch, public_peer=False)
        with pytest.raises(PrivateNetworkError):
            browser.goto(f"{PUBLIC}/index.html")
    finally:
        browser.sleep()


# ── the agent's own steps: an address the model, a page or a checkpoint picked ──


def _agent(hand, tmp_path, monkeypatch, *decisions):
    """An agent whose model gives ``decisions`` in turn. Returns it and the prompts."""
    agent = Agent(agent_config=AgentConfig(
        max_steps=len(decisions) or 1, memory_db=tmp_path / "agent.db",
        download_dir=tmp_path / "downloads", use_adaptive=False,
    ))
    agent.hand = hand
    prompts = []
    answers = iter(decisions)

    def generate(system_prompt, prompt):
        prompts.append(prompt)
        return json.dumps({"thought": "next", **next(answers)})

    monkeypatch.setattr(agent.llm, "generate", generate)
    agent.error_recovery.handle = MagicMock(return_value=MagicMock(
        wait_seconds=0, should_skip=False, new_context={},
    ))
    monkeypatch.setattr("blackreach.agent.ErrorRecovery", lambda: agent.error_recovery)
    return agent, prompts


DONE = {"action": "done", "args": {"reason": "read", "result": "the page is read"}}


def _navigate(url):
    return {"action": "navigate", "args": {"url": url}}


def test_model_cannot_navigate_to_a_private_page(hand, secret_server, secret_url, monkeypatch, tmp_path):
    _serve_public(hand, secret_url, monkeypatch)
    agent, prompts = _agent(hand, tmp_path, monkeypatch, _navigate(secret_url), DONE)

    result = agent.run("read the page", quiet=True, start_url=f"{PUBLIC}/index.html")

    assert secret_server.hits == []
    # The model went on, was told why, and still had the public page.
    assert result["status"] == "success"
    assert "public page" in prompts[1] and "SSRF blocked" in prompts[1]
    assert not any(SECRET in prompt for prompt in prompts)


def test_a_private_start_address_still_opens_and_leads_to_other_private_pages(
    hand, secret_server, secret_url, monkeypatch, tmp_path
):
    other = secret_url.replace("/secret", "/other")
    agent, prompts = _agent(hand, tmp_path, monkeypatch, _navigate(other), DONE)

    result = agent.run("read the page", quiet=True, start_url=secret_url)

    assert result["status"] == "success"
    assert SECRET in prompts[0] and other in prompts[1]
    assert "/other" in secret_server.hits


def test_a_resumed_run_does_not_reopen_a_private_page(hand, secret_server, secret_url, monkeypatch, tmp_path):
    _serve_public(hand, secret_url, monkeypatch)
    agent, prompts = _agent(hand, tmp_path, monkeypatch, DONE)
    session = agent.persistent_memory.start_session("read the page")
    agent.persistent_memory.save_session_state(
        session_id=session, goal="read the page", current_step=1, current_url=secret_url,
        session_memory=agent.session_memory, start_url=f"{PUBLIC}/index.html", max_steps=5,
    )

    result = agent.resume(session, quiet=True)

    assert secret_server.hits == []
    # It went on from the caller's start page instead.
    assert result["status"] == "success"
    assert "public page" in prompts[0] and "SSRF blocked" in prompts[0]


def test_a_resumed_run_with_a_private_start_reopens_its_page(hand, secret_url, monkeypatch, tmp_path):
    agent, prompts = _agent(hand, tmp_path, monkeypatch, DONE)
    session = agent.persistent_memory.start_session("read the page")
    agent.persistent_memory.save_session_state(
        session_id=session, goal="read the page", current_step=1, current_url=secret_url,
        session_memory=agent.session_memory, start_url=secret_url.replace("/secret", "/"), max_steps=5,
    )

    assert agent.resume(session, quiet=True)["status"] == "success"
    assert SECRET in prompts[0]


def test_model_cannot_download_from_a_rebinding_name(hand, secret_server, secret_url, monkeypatch, tmp_path):
    """The guard's lookup says public, the connection's own lookup says loopback."""
    _serve_public(hand, secret_url, monkeypatch)
    lookup = socket.getaddrinfo

    def rebind(host, port, *args, **kwargs):
        if host == "rebind.test":
            address = "93.184.216.34" if port is None else "127.0.0.1"
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]
        return lookup(host, port, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", rebind)
    port = secret_server.server_address[1]
    download = {"action": "download", "args": {"url": f"http://rebind.test:{port}/pixel.png"}}
    agent, prompts = _agent(hand, tmp_path, monkeypatch, download, DONE)

    result = agent.run("read the page", quiet=True, start_url=f"{PUBLIC}/index.html")

    assert secret_server.hits == []
    assert result["status"] == "success" and result["downloads"] == []
    assert "SSRF blocked" in prompts[1]
    assert list((tmp_path / "downloads").iterdir()) == []


def _go(page, url):
    page.evaluate(f"location.href = {url!r}")
    page.wait_for_url(url)


@pytest.mark.parametrize("moves", ["during the challenge wait", "before the last read", "there and back"])
def test_a_page_that_moves_after_the_first_checks_is_not_sent_to_the_model(
    hand, secret_url, monkeypatch, tmp_path, moves
):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    agent, prompts = _agent(hand, tmp_path, monkeypatch, DONE)
    agent._current_goal = "read the page"
    observed = []
    agent.callbacks.on_observe = observed.append

    if moves == "during the challenge wait":
        answers = iter([True])

        def detect(html):
            if not next(answers, False):
                return MagicMock(detected=False)
            _go(hand.page, secret_url)
            return MagicMock(detected=True, details="a challenge")

        monkeypatch.setattr(agent.detector, "detect_challenge", detect)
    else:
        from blackreach.agent import walk_dom

        def walk(page, **kwargs):
            _go(page, secret_url)
            dom = walk_dom(page, **kwargs)
            assert SECRET in str(dom)
            if moves == "there and back":
                _go(page, f"{PUBLIC}/index.html")
            return dom

        monkeypatch.setattr("blackreach.agent.walk_dom", walk)

    result = agent._step("read the page", 1, quiet=True)

    assert result["recoverable"] is True and "private network" in result["error"]
    assert prompts == [] and observed == []
    # Nothing the read returned is kept for a later prompt either.
    assert agent._page_evidence == {} and agent._page_cache["html"] is None


def test_a_click_that_lands_on_a_private_page_keeps_nothing_of_it(hand, secret_url, monkeypatch, tmp_path):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    agent, _ = _agent(hand, tmp_path, monkeypatch, {"action": "click", "args": {"selector": "#same"}})
    agent._current_goal = "read the page"
    click = hand.click
    monkeypatch.setattr(hand, "click", lambda sel: (click(sel), hand.page.wait_for_url(secret_url)))
    shot = tmp_path / "job.png"
    # What the gateway does after each action.
    seen = []

    def grab(*args):
        seen.append(hand.page.url)
        hand.screenshot(path=str(shot))

    agent.callbacks.on_action = grab
    agent.action_tracker.record = MagicMock()

    result = agent._step("read the page", 1, quiet=True)

    assert result["recoverable"] is True and "private network" in result["error"]
    assert secret_url not in seen and not shot.exists()
    assert SECRET not in str(agent.action_tracker.record.call_args)


def test_a_failed_click_does_not_quote_a_private_page(hand, secret_url, monkeypatch, tmp_path):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    agent, _ = _agent(hand, tmp_path, monkeypatch, {"action": "click", "args": {"selector": "#same"}})
    agent._current_goal = "read the page"
    agent._skill_manager = MagicMock()

    def click(selector):
        _go(hand.page, secret_url)
        raise RuntimeError(f"<div>{hand.page.title()}</div> intercepts pointer events")

    monkeypatch.setattr(hand, "click", click)

    result = agent._step("read the page", 1, quiet=True)

    assert "private network" in result["error"] and SECRET not in result["error"]
    assert SECRET not in str(agent.session_memory.failures)
    assert SECRET not in str(agent._skill_manager.mock_calls)


# ── a screenshot ──


def test_screenshot_of_a_private_page_is_refused_and_leaves_no_file(hand, secret_url, monkeypatch, tmp_path):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    shot = tmp_path / "shot.png"
    hand.screenshot(str(shot))
    assert shot.read_bytes().startswith(b"\x89PNG")

    hand.page.click("#same")
    hand.page.wait_for_url(secret_url)
    capture = MagicMock()
    monkeypatch.setattr(hand.page, "screenshot", capture)
    with pytest.raises(PrivateNetworkError):
        hand.screenshot(str(shot))

    capture.assert_not_called()
    assert not shot.exists()
    assert hand.page.url == "about:blank"


def test_screenshot_of_a_page_that_moves_during_the_capture_is_never_written(
    hand, secret_url, monkeypatch, tmp_path
):
    _serve_public(hand, secret_url, monkeypatch)
    hand.goto(f"{PUBLIC}/index.html")
    shot = tmp_path / "shot.png"
    capture = hand.page.screenshot
    written = []

    def moving_capture(**kwargs):
        _go(hand.page, secret_url)
        image = capture(**kwargs)
        written.append(shot.exists())
        return image

    monkeypatch.setattr(hand.page, "screenshot", moving_capture)

    with pytest.raises(PrivateNetworkError):
        hand.screenshot(str(shot))

    assert written == [False] and not shot.exists()


def test_screenshot_of_a_private_page_the_caller_chose_is_saved(hand, secret_url, tmp_path):
    hand.goto(secret_url)
    hand.screenshot(str(tmp_path / "own.jpg"))
    assert (tmp_path / "own.jpg").read_bytes().startswith(b"\xff\xd8")
