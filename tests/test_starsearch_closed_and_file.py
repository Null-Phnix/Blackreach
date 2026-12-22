"""Two answers of the StarSearch daemon that end a step, not a run.

The daemon closed the session itself, or the address of a visit is a file
download. A fake session stands in for the daemon and client of StarSearch
change 991, where each answer has an error of its own.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from blackreach.error_recovery import ErrorCategory, ErrorRecovery
from blackreach.exceptions import (
    BrowserSessionClosedError,
    FileDownloadAddressError,
    NavigationError,
    PrivateNetworkError,
)
from blackreach.extras import browser_starsearch
from blackreach.extras.browser_starsearch import Hand, StarSearchError
from tests.test_starsearch_document_ids import (
    DocumentChangedError,
    DocumentIdUnsupportedError,
    DocumentMismatchError,
    DocumentUnknownError,
    FakeDaemon,
    FakeSession,
)

# What the module took from the client that is installed, before any test
# puts the fakes in their place.
INSTALLED_CLOSED = browser_starsearch._SESSION_CLOSED_ERRORS
INSTALLED_FILE = browser_starsearch._FILE_DOWNLOAD_ERRORS

PUBLIC = "https://8.8.8.8/page"
PRIVATE = "http://127.0.0.1:9000/admin"
FILE = "https://8.8.4.4/report.pdf"


class SessionClosedError(StarSearchError):
    pass


class DownloadRefusedError(StarSearchError):
    pass


class AmbiguousDownloadError(StarSearchError):
    pass


@pytest.fixture(autouse=True)
def client_from_991(monkeypatch):
    """Stand in for the client of change 991, so the tests do not need it installed."""
    monkeypatch.setattr(browser_starsearch, "_CLIENT_HAS_DOCUMENT_IDS", True)
    monkeypatch.setattr(
        browser_starsearch,
        "_DOCUMENT_ERRORS",
        (DocumentChangedError, DocumentIdUnsupportedError, DocumentMismatchError, DocumentUnknownError),
    )
    monkeypatch.setattr(browser_starsearch, "_SESSION_CLOSED_ERRORS", (SessionClosedError,))
    monkeypatch.setattr(
        browser_starsearch, "_FILE_DOWNLOAD_ERRORS", (DownloadRefusedError, AmbiguousDownloadError)
    )


class Session(FakeSession):
    """A fake session that counts its commands and can be closed by the daemon.

    `closes_after` is how many commands it still answers. From then on every
    command answers that the daemon closed the session.
    """

    def __init__(self, url=PUBLIC, document="doc-1", closes_after=None, file_error=None):
        super().__init__(url=url, document=document)
        self.commands = []
        self.closes_after = closes_after
        self.file_error = file_error  # what a visit to FILE raises
        self.close_calls = 0

    def _ask(self, command):
        if self.closes_after is not None and len(self.commands) >= self.closes_after:
            self.commands.append(f"{command}: closed")
            raise SessionClosedError("the daemon closed this session")
        self.commands.append(command)

    def evaluate(self, script):
        self._ask("evaluate")
        if "readyState" in script:
            return {"ready": True, "url": self.url}
        if "dialog" in script:
            return 0
        if "querySelector" in script:
            return "/file.pdf" if "href" in script else True
        return super().evaluate(script)

    def evaluate_in_document(self, script, expected_document_id=None):
        self._ask("evaluate_in_document")
        return super().evaluate_in_document(script, expected_document_id=expected_document_id)

    def get_content(self, selector=None, expected_document_id=None):
        self._ask("get_content")
        return super().get_content(selector=selector, expected_document_id=expected_document_id)

    def navigate(self, url, timeout=30):
        self._ask("navigate")
        if url == FILE and self.file_error is not None:
            raise self.file_error(f"{url} is a download and this session may not download")
        super().navigate(url, timeout=timeout)

    def go_back(self):
        self._ask("go_back")
        super().go_back()

    def close(self):
        self.close_calls += 1
        if self.closes_after is not None:
            raise SessionClosedError("the daemon closed this session")

    def __getattr__(self, command):
        # Every other command of the client: asked, and answered with nothing.
        if command.startswith("_"):
            raise AttributeError(command)

        def ask(*args, **kwargs):
            self._ask(command)
            return [] if command == "get_cookies" else None

        return ask


def _hand(tmp_path, session, requested=PUBLIC):
    hand = Hand(download_dir=tmp_path)
    hand._session, hand._browser = session, FakeDaemon()
    hand._requested_url = requested
    return hand


def _closed(raised, hand, session):
    """What holds after the daemon closed the session, whatever was asked."""
    assert type(raised.value) is BrowserSessionClosedError
    assert raised.value.recoverable is True
    assert "closed the session" in str(raised.value)
    assert "opens a new session" in str(raised.value)
    # Let go, and closed once at the daemon though that close fails too.
    assert hand._session is None and hand._browser is None
    assert session.close_calls == 1
    assert hand._checked_document is None


# ── a visit ──


def test_a_visit_on_a_closed_session_ends_before_the_landing_check(tmp_path):
    session = Session(closes_after=0)
    hand = _hand(tmp_path, session)

    with pytest.raises(BrowserSessionClosedError) as raised:
        hand.goto("https://8.8.4.4/next")

    _closed(raised, hand, session)
    # The page's address was never asked for: there is no page to judge.
    assert session.commands == ["navigate: closed"]


# A visit asks the session six times: the visit, the address, whether the
# page is ready, the address, the dialogs, the address.
@pytest.mark.parametrize("answered", range(6))
def test_a_session_closed_at_any_point_of_a_visit_is_never_a_private_page(tmp_path, answered):
    session = Session(closes_after=answered)
    hand = _hand(tmp_path, session)

    with pytest.raises(BrowserSessionClosedError) as raised:
        hand.goto("https://8.8.4.4/next")

    _closed(raised, hand, session)
    # Nothing was asked of the session after it said it was closed.
    assert session.commands[-1].endswith(": closed")
    assert len(session.commands) == answered + 1


def test_a_visit_that_is_answered_six_times_goes_through(tmp_path):
    session = Session(closes_after=6)
    hand = _hand(tmp_path, session)

    assert hand.goto("https://8.8.4.4/next")["url"] == "https://8.8.4.4/next"
    assert len(session.commands) == 6 and hand._session is session


# ── a read ──

READS = {
    "the page's html": lambda hand: hand.get_html(),
    "the address": lambda hand: hand.get_url(),
    "the title": lambda hand: hand.get_title(),
    "a script of the page shim": lambda hand: hand.page.evaluate("() => document.title"),
    "the landing check": lambda hand: hand.refuse_private_landing(),
}


@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
@pytest.mark.parametrize("checked", [True, False], ids=["a checked page", "no checked page"])
def test_a_read_on_a_closed_session_is_never_a_private_page(tmp_path, read, checked):
    session = Session()
    hand = _hand(tmp_path, session)
    if checked:
        hand.refuse_private_landing()
    session.closes_after = len(session.commands)

    with patch.object(browser_starsearch.time, "sleep") as slept:
        with pytest.raises(BrowserSessionClosedError) as raised:
            read(hand)

    _closed(raised, hand, session)
    assert session.commands[-1].endswith(": closed")
    assert session.commands.count(session.commands[-1]) == 1
    # The title is not asked again and again of a session that is closed.
    slept.assert_not_called()


class EmptyPageSession(Session):
    """A page with no text yet, so the hand waits for it and asks again."""

    def get_content(self, selector=None, expected_document_id=None):
        content = super().get_content(selector=selector, expected_document_id=expected_document_id)
        content.html = content.text = ""
        return content

    def evaluate(self, script):
        self._ask("evaluate")
        return {"ready": False}


def test_a_session_that_closes_while_the_hand_waits_for_the_page_is_let_go(tmp_path):
    session = EmptyPageSession()
    hand = _hand(tmp_path, session)
    hand.refuse_private_landing()
    session.closes_after = len(session.commands) + 1

    with pytest.raises(BrowserSessionClosedError) as raised:
        hand.get_html()

    _closed(raised, hand, session)
    assert session.commands[-2:] == ["get_content", "evaluate: closed"]


# ── every other command ──

ACTIONS = {
    "click": lambda hand, tmp: hand.click("#go"),
    "type": lambda hand, tmp: hand.type("#q", "words"),
    "press": lambda hand, tmp: hand.press("Enter"),
    "scroll": lambda hand, tmp: hand.scroll("down", 300),
    "hover": lambda hand, tmp: hand.hover("#go"),
    "back": lambda hand, tmp: hand.back(),
    "forward": lambda hand, tmp: hand.forward(),
    "refresh": lambda hand, tmp: hand.refresh(),
    "wait_for_navigation": lambda hand, tmp: hand.wait_for_navigation(1000),
    "screenshot": lambda hand, tmp: hand.screenshot(str(tmp / "shot.png")),
    "smart_click": lambda hand, tmp: hand.smart_click("Next"),
    "smart_type": lambda hand, tmp: hand.smart_type("words", into="q"),
    "smart_type by label": lambda hand, tmp: hand.smart_type("words", label="Search"),
    "wait_and_click": lambda hand, tmp: hand.wait_and_click("#go"),
    "dismiss_popups": lambda hand, tmp: hand.dismiss_popups(),
    "get_cookies": lambda hand, tmp: hand.get_cookies(),
    "set_cookies": lambda hand, tmp: hand.set_cookies([]),
    "download by selector": lambda hand, tmp: hand.download_file(selector="a.file"),
    "the dispatcher": lambda hand, tmp: hand.execute({"action": "click", "selector": "#go"}),
    "the shim's locator": lambda hand, tmp: hand.page.locator("#go").click(),
}


@pytest.mark.parametrize("action", ACTIONS.values(), ids=ACTIONS.keys())
def test_a_command_on_a_closed_session_lets_it_go(tmp_path, action):
    session = Session(closes_after=0)
    hand = _hand(tmp_path, session)

    with pytest.raises(BrowserSessionClosedError) as raised:
        action(hand, tmp_path)

    _closed(raised, hand, session)
    assert len(session.commands) == 1


@pytest.mark.parametrize("action", ACTIONS.values(), ids=ACTIONS.keys())
def test_the_same_command_on_an_open_session_is_asked_of_it(tmp_path, action):
    # So the test above ends at the session, and not at a check before it.
    session = Session()
    hand = _hand(tmp_path, session)
    with patch.object(hand, "_fetch_file_directly", return_value={"action": "download"}):
        action(hand, tmp_path)

    assert session.commands and hand._session is session


# ── the next action: a new session, judged before it is read ──


def _next_session(monkeypatch, session):
    """The client hands out *session* when the hand wakes again."""
    daemon = FakeDaemon()
    daemon.new_session = MagicMock(return_value=session)
    monkeypatch.setattr(browser_starsearch, "StarSearch", lambda: daemon)
    return daemon


def test_the_next_read_opens_a_new_session_and_judges_its_page_first(tmp_path, monkeypatch):
    old = Session()
    hand = _hand(tmp_path, old)
    hand.refuse_private_landing()
    old.closes_after = len(old.commands)
    with pytest.raises(BrowserSessionClosedError):
        hand.get_html()
    asked_of_old = list(old.commands)
    new = Session(document="doc-new")
    daemon = _next_session(monkeypatch, new)

    assert hand.get_html() == f"<p>{PUBLIC}</p>"

    daemon.new_session.assert_called_once()
    assert hand._session is new
    # The address first, with no document named. Then the read, naming the
    # document that address came from, and not the old session's.
    assert new.reads == [("evaluate", None), ("get_content", "doc-new")]
    assert old.commands == asked_of_old
    assert daemon.status_calls == 1


def test_a_new_session_on_a_private_page_is_refused_before_it_is_read(tmp_path, monkeypatch):
    old = Session(closes_after=0)
    hand = _hand(tmp_path, old)
    with pytest.raises(BrowserSessionClosedError):
        hand.get_url()
    new = Session(url=PRIVATE, document="doc-private")
    _next_session(monkeypatch, new)

    with pytest.raises(PrivateNetworkError):
        hand.get_html()

    assert not any(command == "get_content" for command, _ in new.reads)
    assert hand._checked_document is None


def test_a_landing_check_before_the_new_session_opens_is_not_a_private_page(tmp_path, monkeypatch):
    # The check does not wake a session. Asked of a hand whose session the
    # daemon closed, it says so again, and does not call the missing page private.
    old = Session(closes_after=0)
    hand = _hand(tmp_path, old)
    with pytest.raises(BrowserSessionClosedError):
        hand.click("#go")

    for _ in range(2):
        with pytest.raises(BrowserSessionClosedError) as raised:
            hand.refuse_private_landing()
        assert type(raised.value) is BrowserSessionClosedError
    assert len(old.commands) == 1 and hand._session is None

    # Once a new session is open, its page is judged as any other.
    new = Session(url=PRIVATE, document="doc-private")
    _next_session(monkeypatch, new)
    hand.wake()
    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()
    # And a session the caller lets go later is not one the daemon closed.
    hand.sleep()
    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()


def test_a_hand_that_was_closed_by_its_caller_still_has_no_page_to_trust(tmp_path):
    # Unchanged: a session the caller let go has no address, and that counts as private.
    hand = _hand(tmp_path, Session())
    hand.sleep()

    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()


class StuckSession(Session):
    """A private page that going back does not leave."""

    def go_back(self):
        self._ask("go_back")


# On the way out of a private page the hand asks: back, the address, a blank page.
@pytest.mark.parametrize("answered", [1, 2, 3], ids=["at back", "at the address", "at the blank page"])
def test_a_page_that_was_private_stays_so_when_the_session_closes_on_the_way_out(tmp_path, answered):
    # The address was read, and it was private. That the daemon then closes
    # the session does not make the page a safe one.
    session = StuckSession(url=PRIVATE, document="doc-private", closes_after=answered)
    hand = _hand(tmp_path, session)

    with pytest.raises(PrivateNetworkError) as raised:
        hand.refuse_private_landing()

    assert "127.0.0.1" in str(raised.value)
    assert hand._session is None and session.close_calls == 1
    # Nothing is asked of the session after it said it was closed.
    asked = ["evaluate_in_document", "go_back", "evaluate_in_document", "navigate"]
    assert session.commands == asked[:answered] + [f"{asked[answered]}: closed"]
    # From here on it is a hand whose session the daemon closed.
    with pytest.raises(BrowserSessionClosedError):
        hand.refuse_private_landing()


def test_a_private_page_that_cannot_be_left_for_another_reason_releases_the_session(tmp_path):
    # Unchanged: a failed command on the way out is not a closed session.
    session = StuckSession(url=PRIVATE, document="doc-private")
    session.navigate = MagicMock(side_effect=StarSearchError("the tab did not answer"))
    hand = _hand(tmp_path, session)

    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()

    assert hand._session is None
    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()


def test_the_agent_goes_on_after_a_closed_session(tmp_path):
    from blackreach.agent import Agent, AgentConfig

    agent = Agent(agent_config=AgentConfig(max_steps=2, memory_db=tmp_path / "agent.db"))
    agent.hand = None
    agent.persistent_memory = MagicMock()
    agent._current_goal = "test"
    calls = []

    def step(goal, step_num, quiet=False):
        calls.append(step_num)
        if step_num == 1:
            raise BrowserSessionClosedError()
        return {"done": True, "result": "ok"}

    agent._step = step
    with patch("blackreach.agent.time.sleep"):
        result = agent._run_loop("test goal", quiet=True)

    assert calls == [1, 2]
    assert result["success"] is True


def test_a_step_after_a_closed_session_restarts_and_judges_before_it_reads(tmp_path, monkeypatch):
    """The agent's own step: no session, so a new one, its page judged, then read."""
    from tests.test_starsearch_document_ids import _job

    old = Session(closes_after=0)
    hand = _hand(tmp_path, old)
    with pytest.raises(BrowserSessionClosedError):
        hand.click("#go")
    new = Session(document="doc-new")
    _next_session(monkeypatch, new)
    agent = _job(tmp_path, monkeypatch, hand)
    del agent._step
    agent._recent_urls = []
    order = []
    judge, address = agent._refuse_private_page, hand.get_url
    agent._refuse_private_page = lambda log: order.append("judged") or judge(log)
    hand.get_url = lambda: order.append("read") or address()
    agent._track_url = MagicMock(side_effect=RuntimeError("the step is far enough"))

    with pytest.raises(RuntimeError, match="far enough"):
        agent._step("read the page", 2, quiet=True)

    assert hand._session is new
    assert order == ["judged", "read"]
    assert new.reads[0] == ("evaluate", None)


# ── an address that is a file download ──


@pytest.mark.parametrize("file_error", [DownloadRefusedError, AmbiguousDownloadError])
def test_a_visit_to_a_file_says_so_and_names_the_download_action(tmp_path, file_error):
    session = Session(file_error=file_error)
    hand = _hand(tmp_path, session)

    with pytest.raises(FileDownloadAddressError) as raised:
        hand.goto(FILE)

    error = raised.value
    assert isinstance(error, NavigationError) and not isinstance(error, PrivateNetworkError)
    assert error.recoverable is True
    assert error.details == {"url": FILE}
    assert error.message == (
        f"Failed to navigate to {FILE}: the address is a file download, not a page. "
        "Use the download action with this url to get the file"
    )
    # What the agent puts into the failed step.
    assert str(error).startswith(error.message)
    # The session is kept, and the page it still shows was judged.
    assert hand._session is session and session.close_calls == 0
    assert session.commands == ["navigate", "evaluate_in_document"]
    assert hand._checked_document == "doc-1"


def test_a_refused_file_leaves_the_page_judged_as_it_was_before_the_visit(tmp_path):
    # The caller went to a private page itself, and may stay on it. A visit
    # to a file that did not happen does not take that away.
    session = Session(url=PRIVATE, document="doc-own", file_error=DownloadRefusedError)
    hand = _hand(tmp_path, session, requested=PRIVATE)

    with pytest.raises(FileDownloadAddressError):
        hand.goto(FILE)

    assert hand._requested_url == PRIVATE
    assert hand.get_url() == PRIVATE


def test_a_private_page_the_caller_did_not_ask_for_is_still_refused(tmp_path):
    # A script moved the tab to a private page, and then a file is asked for.
    session = Session(url=PRIVATE, document="doc-private", file_error=DownloadRefusedError)
    hand = _hand(tmp_path, session, requested=PUBLIC)

    with pytest.raises(PrivateNetworkError):
        hand.goto(FILE)

    assert hand._checked_document is None


def test_a_file_asked_of_a_session_that_then_closes_is_a_closed_session(tmp_path):
    session = Session(file_error=DownloadRefusedError, closes_after=1)
    hand = _hand(tmp_path, session)

    with pytest.raises(BrowserSessionClosedError) as raised:
        hand.goto(FILE)

    _closed(raised, hand, session)


# ── what the agent makes of the two errors ──


@pytest.mark.parametrize(
    "error",
    [BrowserSessionClosedError(), FileDownloadAddressError(FILE), FileDownloadAddressError("https://example.com/401.pdf")],
    ids=["closed session", "file address", "file address that reads like a status"],
)
def test_the_agent_can_go_on_after_either_error(error):
    # The agent sorts a failed action by the words of its error and by its
    # type's name. Neither may read as a failure that ends the run.
    recovery = ErrorRecovery()
    info = recovery.categorize(error)
    handled = recovery.handle(error, context={"url": PUBLIC, "action": "navigate"})

    assert info.category is ErrorCategory.UNKNOWN
    assert info.recoverable is True and error.recoverable is True
    assert handled.should_skip is False


# ── a connection that failed ──


@pytest.fixture
def lost_connection(monkeypatch):
    """Every command of a client whose connection failed raises the client's own error."""
    error = browser_starsearch.StarSearchConnectionError
    assert error in INSTALLED_CLOSED
    monkeypatch.setattr(browser_starsearch, "_SESSION_CLOSED_ERRORS", INSTALLED_CLOSED)

    def ask(self, command):
        if self.closes_after is not None and len(self.commands) >= self.closes_after:
            self.commands.append(f"{command}: lost")
            raise error("Daemon closed connection unexpectedly.")
        self.commands.append(command)

    monkeypatch.setattr(Session, "_ask", ask)
    return error


@pytest.mark.parametrize("answered", range(6))
def test_a_connection_lost_at_any_point_of_a_visit_is_never_a_private_page(tmp_path, lost_connection, answered):
    session = Session(closes_after=answered)
    hand = _hand(tmp_path, session)

    with pytest.raises(BrowserSessionClosedError) as raised:
        hand.goto("https://8.8.4.4/next")

    _closed(raised, hand, session)
    assert len(session.commands) == answered + 1


@pytest.mark.parametrize("read", READS.values(), ids=READS.keys())
def test_a_read_on_a_lost_connection_is_never_a_private_page(tmp_path, lost_connection, read):
    session = Session(closes_after=0)
    hand = _hand(tmp_path, session)

    with pytest.raises(BrowserSessionClosedError) as raised:
        read(hand)

    _closed(raised, hand, session)


def test_a_session_that_cannot_open_keeps_its_own_error(tmp_path, monkeypatch, lost_connection):
    # No session was lost, and the text says what is wrong with the daemon.
    daemon = _next_session(monkeypatch, None)
    daemon.new_session.side_effect = lost_connection("Cannot connect to daemon")
    hand = Hand(download_dir=tmp_path)

    with pytest.raises(lost_connection, match="Cannot connect"):
        hand.click("#go")


# ── an older client ──


def test_with_an_older_client_both_answers_are_passed_on_as_they_came(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_starsearch, "_SESSION_CLOSED_ERRORS", ())
    monkeypatch.setattr(browser_starsearch, "_FILE_DOWNLOAD_ERRORS", ())
    session = Session(file_error=DownloadRefusedError)
    hand = _hand(tmp_path, session)

    with pytest.raises(DownloadRefusedError):
        hand.goto(FILE)
    session.closes_after = len(session.commands)
    with pytest.raises(SessionClosedError):
        hand.click("#go")

    assert hand._session is session


def test_the_installed_client_gives_its_own_errors_when_it_has_them():
    exceptions = pytest.importorskip("starsearch.exceptions")
    closed = getattr(exceptions, "StarSearchSessionClosed", None)
    lost = exceptions.StarSearchConnectionError
    if closed is None:
        assert INSTALLED_CLOSED == (lost,) and INSTALLED_FILE == ()
        return
    assert INSTALLED_CLOSED == (closed, lost)
    assert INSTALLED_FILE == (exceptions.StarSearchDownloadRefused, exceptions.StarSearchAmbiguousDownload)


CLIENT_BEFORE_991 = {
    "starsearch/__init__.py": "class StarSearch:\n    pass\n",
    "starsearch/session.py": "class StarSearchSession:\n    pass\n",
    "starsearch/exceptions.py": """
        class StarSearchError(Exception):
            pass
        class StarSearchConnectionError(StarSearchError):
            pass
        class StarSearchElementNotFound(StarSearchError):
            pass
        class StarSearchTimeoutError(StarSearchError):
            pass
        class StarSearchDocumentChanged(StarSearchError):
            pass
        class StarSearchDocumentIdUnsupported(StarSearchError):
            pass
        class StarSearchDocumentMismatch(StarSearchError):
            pass
        class StarSearchDocumentUnknown(StarSearchError):
            pass
    """,
}
CLIENT_FROM_991 = {
    **CLIENT_BEFORE_991,
    "starsearch/exceptions.py": CLIENT_BEFORE_991["starsearch/exceptions.py"]
    + """
        class StarSearchSessionClosed(StarSearchError):
            pass
        class StarSearchDownloadRefused(StarSearchError):
            pass
        class StarSearchAmbiguousDownload(StarSearchError):
            pass
    """,
}


def _imported_with(tmp_path, client):
    """What the hand's module holds when it is imported beside this client."""
    for name, source in client.items():
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(textwrap.dedent(source))
    show = (
        "from blackreach.extras import browser_starsearch as b;"
        "print([e.__name__ for e in b._SESSION_CLOSED_ERRORS],"
        " [e.__name__ for e in b._FILE_DOWNLOAD_ERRORS], b._CLIENT_HAS_DOCUMENT_IDS)"
    )
    root = Path(browser_starsearch.__file__).resolve().parents[2]
    run = subprocess.run(
        [sys.executable, "-c", show],
        env={"PYTHONPATH": f"{tmp_path}:{root}", "PATH": ""},
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert run.returncode == 0, run.stderr
    return run.stdout.strip()


def test_a_client_from_before_991_knows_only_the_lost_connection(tmp_path):
    assert _imported_with(tmp_path, CLIENT_BEFORE_991) == "['StarSearchConnectionError'] [] True"


def test_a_client_from_991_gives_all_its_errors(tmp_path):
    assert _imported_with(tmp_path, CLIENT_FROM_991) == (
        "['StarSearchSessionClosed', 'StarSearchConnectionError'] "
        "['StarSearchDownloadRefused', 'StarSearchAmbiguousDownload'] True"
    )
