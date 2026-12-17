"""Drop-in Hand interface contracts for the production StarSearch backend."""

import io
import socket
from unittest.mock import Mock

import pytest

from blackreach.extras import browser_starsearch
from blackreach.extras.browser_starsearch import (
    BrowserNotReadyError,
    DownloadError,
    Hand,
    ProxyConfig,
)


class FakeSession:
    def __init__(self):
        self.closed = False

    def close(self):
        self.closed = True


class FakeStarSearch:
    def __init__(self):
        self.options = None
        self.session = FakeSession()

    def new_session(self, **options):
        self.options = options
        return self.session

    def close(self):
        pass


def test_sleep_accepts_keep_alive_and_then_releases_session(tmp_path):
    browser = FakeStarSearch()
    hand = Hand(download_dir=tmp_path)
    hand._browser = browser
    hand.wake()

    hand.sleep(keep_alive=True)
    assert hand._session is browser.session
    assert browser.session.closed is False

    hand.sleep(keep_alive=False)
    assert hand._session is None
    assert browser.session.closed is True


def test_authenticated_proxy_reaches_starsearch_as_structured_options(tmp_path):
    browser = FakeStarSearch()
    hand = Hand(
        download_dir=tmp_path,
        proxy=ProxyConfig.from_url("http://agent:secret@proxy.example:8080"),
    )
    hand._browser = browser
    hand.wake()

    assert browser.options["proxy"] == {
        "server": "http://proxy.example:8080",
        "username": "agent",
        "password": "secret",
    }
    hand.close()


def test_missing_optional_client_fails_closed_when_session_is_needed(monkeypatch, tmp_path):
    monkeypatch.setattr(browser_starsearch, "StarSearch", None)
    hand = Hand(download_dir=tmp_path)

    with pytest.raises(BrowserNotReadyError, match="client is not installed"):
        hand.wake()


class _DownloadSession:
    def __init__(self, href: str, page: str = "https://library.example/books/index"):
        self.href = href
        self.page = page

    def evaluate(self, script: str):
        if "querySelector" in script:
            return self.href
        if "location.href" in script:
            return self.page
        return ""


def _public_dns(monkeypatch):
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda *args, **kwargs: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))],
    )


def test_selector_download_saves_the_link_target(monkeypatch, tmp_path):
    payload = b"%PDF-1.4\nselector-download\n%%EOF"
    response = Mock()
    response.status = 200
    response.headers = {"Content-Type": "application/pdf"}
    response.read.side_effect = io.BytesIO(payload).read
    response.__enter__ = Mock(return_value=response)
    response.__exit__ = Mock(return_value=False)
    opened = Mock(return_value=response)
    monkeypatch.setattr(browser_starsearch, "urlopen_guarded", opened)
    _public_dns(monkeypatch)

    hand = Hand(download_dir=tmp_path)
    hand._session = _DownloadSession("/files/paper.pdf")

    result = hand.click_and_download("a.download")

    opened_url = opened.call_args.args[0].full_url
    assert opened_url == "https://library.example/files/paper.pdf"
    saved = tmp_path / "paper.pdf"
    assert result["path"] == str(saved)
    assert result["filename"] == "paper.pdf"
    assert result["size"] == len(payload)
    assert result["hash"]
    assert saved.read_bytes() == payload


def test_selector_download_without_a_file_url_does_not_pretend_success(tmp_path):
    hand = Hand(download_dir=tmp_path)
    hand._session = _DownloadSession("")

    with pytest.raises(DownloadError, match="no direct file URL"):
        hand.download_file(selector="button.download")
    assert list(tmp_path.iterdir()) == []


class _RedirectSession:
    """Lands on ``landed`` whatever was asked for, like a followed redirect."""

    def __init__(self, landed):
        self.location = landed
        self.navigated = []

    def navigate(self, url, timeout=None):
        self.navigated.append(url)
        if url == "about:blank":
            self.location = url

    def go_back(self):
        pass

    def evaluate(self, script):
        assert script == "window.location.href", "the private page must not be read"
        return self.location


def test_goto_refuses_a_redirect_onto_a_private_network(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._session = _RedirectSession("http://169.254.169.254/latest/meta-data/")

    with pytest.raises(PrivateNetworkError):
        hand.goto("https://8.8.8.8/start")

    assert hand._session.navigated == ["https://8.8.8.8/start", "about:blank"]


def test_goto_keeps_a_private_address_the_caller_chose(tmp_path):
    hand = Hand(download_dir=tmp_path)
    hand._session = _RedirectSession("http://127.0.0.1:9000/")

    result = hand.goto("http://127.0.0.1:9000/", wait_for_content=False, handle_popups=False)

    assert result["url"] == "http://127.0.0.1:9000/"



class _MovingSession(_RedirectSession):
    """Lands publicly, then a script moves it while the backend waits."""

    def __init__(self, later, fail_navigate=False, stuck=False):
        super().__init__("https://8.8.8.8/start")
        self.later, self.fail_navigate, self.stuck = later, fail_navigate, stuck
        self.closed = False

    def navigate(self, url, timeout=None):
        if url == "about:blank" and self.stuck:
            raise browser_starsearch.StarSearchError("session lost")
        super().navigate(url, timeout)
        if url != "about:blank" and self.fail_navigate:
            self.location = self.later
            raise browser_starsearch.StarSearchError("timed out waiting for load")

    def evaluate(self, script):
        if script != "window.location.href":
            self.location = self.later
            return {"ready": True}
        return self.location

    def close(self):
        self.closed = True


def test_goto_refuses_a_page_that_moves_during_the_wait(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._session = _MovingSession("http://127.0.0.1:9000/")

    with pytest.raises(PrivateNetworkError):
        hand.goto("https://8.8.8.8/start")
    assert hand._session.navigated[-1] == "about:blank"


def test_goto_refuses_a_private_landing_when_navigate_fails(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._session = _MovingSession("http://169.254.169.254/", fail_navigate=True)

    with pytest.raises(PrivateNetworkError):
        hand.goto("https://8.8.8.8/start")
    assert hand._session.navigated[-1] == "about:blank"


def test_session_that_cannot_leave_a_private_page_is_released(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    session = _MovingSession("http://169.254.169.254/", fail_navigate=True, stuck=True)
    hand._session = session

    with pytest.raises(PrivateNetworkError):
        hand.goto("https://8.8.8.8/start")
    assert hand._session is None and session.closed


def test_goto_checks_before_popups_and_when_the_wait_fails(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    class FailingWait(_MovingSession):
        def evaluate(self, script):
            if script != "window.location.href":
                self.location = self.later
                raise browser_starsearch.StarSearchError("page went away")
            return self.location

    hand = Hand(download_dir=tmp_path)
    hand._session = FailingWait("http://127.0.0.1:9000/")
    hand._try_dismiss_popups = Mock(side_effect=AssertionError("popups ran on a private page"))
    hand._wait_for_dynamic_content = lambda: hand._session.evaluate("ready")

    with pytest.raises(PrivateNetworkError):
        hand.goto("https://8.8.8.8/start")
    assert hand._session.navigated[-1] == "about:blank"


def test_goto_reports_the_location_it_checked(tmp_path):
    hand = Hand(download_dir=tmp_path)
    session = _RedirectSession("http://8.8.8.8/final")
    hand._session = session
    checked = []
    original = hand.refuse_private_landing

    def record():
        checked.append(original())
        return checked[-1]

    hand.refuse_private_landing = record
    result = hand.goto("https://8.8.8.8/start", wait_for_content=False, handle_popups=False)
    assert result["url"] == checked[-1] == "http://8.8.8.8/final"


def test_popups_are_not_touched_on_a_page_that_moved_during_the_wait(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._session = _MovingSession("http://127.0.0.1:9000/")
    hand._try_dismiss_popups = Mock()

    with pytest.raises(PrivateNetworkError):
        hand.goto("https://8.8.8.8/start")
    hand._try_dismiss_popups.assert_not_called()


def test_refusal_during_the_wait_does_not_wake_a_released_session(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    session = _MovingSession("http://127.0.0.1:9000/", stuck=True)
    hand._session = session
    hand.wake = Mock(side_effect=AssertionError("a released session was woken"))

    # The original refusal survives, naming the page that was refused.
    with pytest.raises(PrivateNetworkError, match="127.0.0.1"):
        hand.goto("https://8.8.8.8/start", handle_popups=False)
    assert hand._session is None and session.closed
    hand.wake.assert_not_called()


def test_check_on_a_released_session_refuses_without_waking_it(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._requested_url = "https://8.8.8.8/start"
    hand.wake = Mock(side_effect=AssertionError("a released session was woken"))

    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()
    hand.wake.assert_not_called()


def test_private_page_reached_from_a_public_request_is_not_reopened_on_restart(tmp_path, monkeypatch):
    hand = Hand(download_dir=tmp_path)
    hand._session = _RedirectSession("http://127.0.0.1:9000/admin")
    hand._requested_url = "https://8.8.8.8/start"
    monkeypatch.setattr(hand, "sleep", Mock())
    monkeypatch.setattr(hand, "wake", Mock())
    monkeypatch.setattr(hand, "goto", Mock())

    assert hand.restart() is True
    hand.goto.assert_not_called()
    assert hand._requested_url == "https://8.8.8.8/start"


def test_restart_keeps_the_callers_request_after_reopening_a_page(tmp_path, monkeypatch):
    hand = Hand(download_dir=tmp_path)
    hand._session = _RedirectSession("https://8.8.8.8/next")
    hand._requested_url = "https://8.8.8.8/start"
    monkeypatch.setattr(hand, "sleep", Mock())
    monkeypatch.setattr(hand, "wake", Mock())

    def reopen(url, **kwargs):
        hand._requested_url = url

    monkeypatch.setattr(hand, "goto", Mock(side_effect=reopen))
    assert hand.restart() is True
    hand.goto.assert_called_once_with("https://8.8.8.8/next", wait_for_content=False)
    assert hand._requested_url == "https://8.8.8.8/start"


class _MarkingSession:
    """Runs the read mark and check scripts the way a page would.

    ``left`` is what the page's pagehide listener would have seen.
    """

    def __init__(self, location):
        self.location = location
        self.left = False
        self.marks = set()
        self.navigated = []
        self.on_read = None

    def evaluate(self, script):
        if "pagehide" in script:
            self.marks.add(script.split('"')[1])
            self.left = False
            return self.location
        if "intact" in script:
            mark = script.split('"')[1]
            return {"href": self.location, "intact": mark in self.marks and not self.left}
        if script == "window.location.href":
            return self.location
        if script == "document.title":
            return "Public"
        return {"ready": True}

    def get_content(self):
        if self.on_read:
            self.on_read(self)
        return Mock(html="<p>page</p>", text="page")

    def navigate(self, url, timeout=None):
        self.navigated.append(url)
        self.location = url
        self.left = True

    def go_back(self):
        pass

    def close(self):
        pass


def _round_trip(session):
    # A script takes the tab to a private page and back during the read.
    session.left = True
    session.location = "https://8.8.8.8/start"


def test_read_that_left_its_document_is_dropped(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._requested_url = "https://8.8.8.8/start"
    hand._session = session = _MarkingSession("https://8.8.8.8/start")
    session.on_read = _round_trip

    mark = hand.read_mark()
    assert hand.get_html() == "<p>page</p>"
    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing(read_mark=mark)


def test_read_that_stayed_on_its_document_is_kept(tmp_path):
    hand = Hand(download_dir=tmp_path)
    hand._requested_url = "https://8.8.8.8/start"
    hand._session = _MarkingSession("https://8.8.8.8/start")

    mark = hand.read_mark()
    hand.get_html()
    assert hand.refuse_private_landing(read_mark=mark) == "https://8.8.8.8/start"


@pytest.mark.parametrize("state", [
    None,
    "garbage",
    {"href": "https://8.8.8.8/start"},
    {"href": "https://8.8.8.8/start", "intact": "false"},
    {"href": "https://8.8.8.8/start", "intact": "true"},
    {"href": "https://8.8.8.8/start", "intact": 1},
])
def test_read_check_that_cannot_be_read_fails_closed(tmp_path, state):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._requested_url = "https://8.8.8.8/start"
    hand._session = session = _MarkingSession("https://8.8.8.8/start")
    mark = hand.read_mark()
    session.evaluate = lambda script: state

    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing(read_mark=mark)


def test_read_mark_on_a_private_page_leaves_it(tmp_path):
    from blackreach.exceptions import PrivateNetworkError

    hand = Hand(download_dir=tmp_path)
    hand._requested_url = "https://8.8.8.8/start"
    hand._session = session = _MarkingSession("http://127.0.0.1:8080/")

    with pytest.raises(PrivateNetworkError, match="127.0.0.1"):
        hand.read_mark()
    assert session.navigated[-1] == "about:blank"


def test_agent_drops_a_starsearch_step_whose_read_left_the_page(tmp_path):
    from unittest.mock import patch

    from blackreach.agent import Agent, AgentConfig

    hand = Hand(download_dir=tmp_path)
    hand._requested_url = "https://8.8.8.8/start"
    hand._session = session = _MarkingSession("https://8.8.8.8/start")
    session.on_read = _round_trip
    agent = Agent(agent_config=AgentConfig(memory_db=tmp_path / "agent.db"))
    agent._current_goal = "test"
    agent.hand = hand

    with patch.object(agent, "check_browser_health", return_value=True):
        with patch.object(agent.llm, "generate") as generate:
            result = agent._step("test goal", 1, quiet=True)

    assert result["recoverable"] is True and "private network" in result["error"]
    generate.assert_not_called()
