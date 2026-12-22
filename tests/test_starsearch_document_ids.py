"""The StarSearch hand ties every agent read to the document it checked.

A fake daemon stands in for StarSearch change 958: reads can name the
document they expect, and status lists the document_id feature.
"""

from __future__ import annotations

import base64
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from blackreach.exceptions import PageMovedDuringReadError, PrivateNetworkError
from blackreach.extras import browser_starsearch
from blackreach.extras.browser_starsearch import Hand, StarSearchError


class DocumentMismatchError(StarSearchError):
    pass


class DocumentChangedError(StarSearchError):
    pass


class DocumentUnknownError(StarSearchError):
    pass


class DocumentIdUnsupportedError(StarSearchError):
    pass


@pytest.fixture(autouse=True)
def client_with_document_ids(monkeypatch):
    """Stand in for the 958 client, so the tests do not need it installed."""
    monkeypatch.setattr(browser_starsearch, "_CLIENT_HAS_DOCUMENT_IDS", True)
    monkeypatch.setattr(
        browser_starsearch,
        "_DOCUMENT_ERRORS",
        (DocumentChangedError, DocumentIdUnsupportedError, DocumentMismatchError, DocumentUnknownError),
    )


class FakeSession:
    """A page that shows one document at a time, as the daemon names it."""

    def __init__(self, url="https://8.8.8.8/page", document="doc-1"):
        self.url, self.document = url, document
        self.reads = []  # (command, expected_document_id)
        self.move_to = None  # (url, document) the page commits during the next read

    def show(self, url, document):
        self.url, self.document = url, document

    def _read(self, command, expected):
        self.reads.append((command, expected))
        if self.move_to is not None:
            self.show(*self.move_to)
            self.move_to = None
            if expected is not None:
                raise DocumentChangedError("a main-frame commit happened during the read")
        if expected is not None and expected != self.document:
            raise DocumentMismatchError(f"expected {expected}, the page shows {self.document}")

    def evaluate(self, script):
        # Unguarded: an old daemon. The hand must not use it for an agent read.
        self.reads.append(("evaluate", None))
        return self.url

    def evaluate_in_document(self, script, expected_document_id=None):
        self._read("evaluate", expected_document_id)
        value = self.url if "location" in script else f"value of {script}"
        return SimpleNamespace(value=value, document_id=self.document, document_id_reported=True)

    def get_content(self, selector=None, expected_document_id=None):
        self._read("get_content", expected_document_id)
        return SimpleNamespace(html=f"<p>{self.url}</p>", text=self.url, document_id=self.document)

    def go_back(self):
        self.show("https://8.8.8.8/page", "doc-back")

    def navigate(self, url, timeout=30):
        self.show(url, "doc-blank")

    def close(self):
        pass


class FakeDaemon:
    def __init__(self, features=("document_id",)):
        self.features = list(features)
        self.status_calls = 0

    def status(self):
        self.status_calls += 1
        return {"daemon_version": "0.2.0", "features": self.features}

    def close(self):
        pass


def _hand(tmp_path, session=None, daemon=None):
    hand = Hand(download_dir=tmp_path)
    hand._session = session or FakeSession()
    hand._browser = daemon or FakeDaemon()
    hand._requested_url = "https://8.8.8.8/page"
    return hand


# ── rule 2: the capability comes from the daemon and the client ──


def test_a_daemon_that_lists_the_feature_proves_the_document(tmp_path):
    assert _hand(tmp_path).proves_read_document is True


@pytest.mark.parametrize("features", [[], ["other"], None, "document_id"])
def test_a_daemon_without_the_feature_does_not(tmp_path, features):
    daemon = FakeDaemon()
    daemon.features = features
    assert _hand(tmp_path, daemon=daemon).proves_read_document is False


def test_a_status_that_cannot_be_read_does_not_prove_the_document(tmp_path):
    daemon = FakeDaemon()
    daemon.status = MagicMock(side_effect=StarSearchError("socket closed"))
    assert _hand(tmp_path, daemon=daemon).proves_read_document is False


def test_an_old_client_does_not_prove_the_document(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_starsearch, "_CLIENT_HAS_DOCUMENT_IDS", False)
    daemon = FakeDaemon()
    assert _hand(tmp_path, daemon=daemon).proves_read_document is False
    assert daemon.status_calls == 0


def test_status_is_asked_once_for_each_session(tmp_path):
    daemon = FakeDaemon()
    hand = _hand(tmp_path, daemon=daemon)
    hand.refuse_private_landing()
    hand.get_html()
    hand.get_url()
    hand.get_title()
    assert daemon.status_calls == 1

    hand.sleep()
    assert hand.proves_read_document is False
    hand._session, hand._browser = FakeSession(), daemon
    assert hand.proves_read_document is True
    assert daemon.status_calls == 2


def test_an_old_daemon_stops_the_agent_and_names_the_version_needed(tmp_path):
    from blackreach.agent import Agent, AgentConfig

    session = FakeSession()
    hand = _hand(tmp_path, session=session, daemon=FakeDaemon(features=[]))
    agent = Agent(agent_config=AgentConfig(memory_db=tmp_path / "agent.db"))
    agent._current_goal = "test"
    agent.hand = hand

    with patch.object(agent, "check_browser_health", return_value=True):
        with patch.object(agent.llm, "generate") as generate:
            result = agent._step("test goal", 1, quiet=True)

    assert result["fatal"] is True
    assert result["error"] == browser_starsearch.OLD_DAEMON
    assert not any(command == "get_content" for command, _ in session.reads)
    generate.assert_not_called()


# ── a job on a part that is too old is told which part, before it navigates ──


class OldDaemon(FakeDaemon):
    """A daemon from before change 958: its status has no `features` at all."""

    def status(self):
        self.status_calls += 1
        return {"daemon_version": "0.2.0"}


class OldDaemonSession(FakeSession):
    """What the 958 client does with an old daemon's answers.

    The old daemon loads the page and answers without url and status, and
    the client refuses that answer. It does not know the guarded reads.
    """

    def __init__(self):
        super().__init__()
        self.navigations = []

    def navigate(self, url, timeout=30):
        self.navigations.append(url)
        self.show(url, None)
        raise StarSearchError("the daemon sent a malformed navigate result")

    def evaluate_in_document(self, script, expected_document_id=None):
        # Recorded like the plain evaluate, so "no reads" covers both.
        self.reads.append(("evaluate", expected_document_id))
        if expected_document_id is not None:
            raise DocumentIdUnsupportedError("the daemon is too old to check the document")
        return SimpleNamespace(value=self.url, document_id=None, document_id_reported=False)


class CountingSession(FakeSession):
    def __init__(self):
        super().__init__()
        self.navigations = []

    def navigate(self, url, timeout=30):
        self.navigations.append(url)
        self.show(url, "doc-2")


def _job(tmp_path, monkeypatch, hand):
    """An agent ready to run a job through *hand*, with no model and no store."""
    from blackreach.agent import Agent, AgentConfig
    from blackreach.memory import SessionMemory

    agent = Agent.__new__(Agent)
    agent.config = AgentConfig(max_steps=3, download_dir=tmp_path / "downloads")
    agent.session_memory = SessionMemory()
    agent.persistent_memory = MagicMock()
    agent.persistent_memory.get_stats.return_value = {"total_sessions": 0}
    agent.persistent_memory.start_session.return_value = 7
    agent.goal_engine = MagicMock()
    agent.goal_engine.decompose.return_value = SimpleNamespace(subtasks=[])
    agent.hand = hand
    agent._router = None
    agent.ensure_browser = MagicMock(return_value=True)
    agent._emit = MagicMock()
    agent._step = MagicMock(return_value={"done": True, "result": "read"})
    monkeypatch.setattr("blackreach.agent.SessionLogger", lambda *a, **k: MagicMock())
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    return agent


def _run(agent):
    return agent.run("read the page", quiet=True, start_url="https://8.8.8.8/page")


def test_a_job_on_an_old_daemon_is_told_to_update_it_before_any_page_loads(tmp_path, monkeypatch):
    session, daemon = OldDaemonSession(), OldDaemon()
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=daemon))

    result = _run(agent)

    assert result["status"] == "error" and result["stop_reason"] == "permanent_error"
    assert result["error"] == browser_starsearch.OLD_DAEMON
    assert "daemon is older than the page-id feature" in result["error"]
    assert "Update StarSearch" in result["error"]
    assert "BLACKREACH_BROWSER_BACKEND=playwright" in result["error"]
    assert "malformed" not in result["error"]
    # Nothing was loaded or read, and the daemon was asked once.
    assert session.navigations == [] and session.reads == []
    assert daemon.status_calls == 1
    agent._step.assert_not_called()


def test_a_job_on_an_old_client_is_told_to_update_the_client(tmp_path, monkeypatch):
    monkeypatch.setattr(browser_starsearch, "_CLIENT_HAS_DOCUMENT_IDS", False)
    session, daemon = CountingSession(), FakeDaemon()
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=daemon))

    result = _run(agent)

    assert result["status"] == "error" and result["stop_reason"] == "permanent_error"
    assert result["error"] == browser_starsearch.OLD_CLIENT
    assert "Python client installed here is older than the page-id feature" in result["error"]
    assert "BLACKREACH_BROWSER_BACKEND=playwright" in result["error"]
    assert session.navigations == [] and session.reads == []
    assert daemon.status_calls == 0
    agent._step.assert_not_called()


def test_a_job_whose_daemon_gives_no_status_is_told_so(tmp_path, monkeypatch):
    session, daemon = CountingSession(), FakeDaemon()
    daemon.status = MagicMock(side_effect=StarSearchError("socket closed"))
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=daemon))

    result = _run(agent)

    assert result["status"] == "error"
    assert result["error"] == browser_starsearch.STATUS_NOT_READ
    assert session.navigations == [] and session.reads == []


def test_a_job_on_a_new_daemon_and_client_loads_its_page(tmp_path, monkeypatch):
    session, daemon = CountingSession(), FakeDaemon()
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=daemon))

    result = _run(agent)

    assert (result["status"], result["error"]) == ("success", None)
    assert session.navigations == ["https://8.8.8.8/page"]
    assert daemon.status_calls == 1
    agent._step.assert_called_once()


def test_a_resumed_job_on_an_old_daemon_keeps_its_progress(tmp_path, monkeypatch):
    from blackreach.memory import SessionMemory

    session = OldDaemonSession()
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=OldDaemon()))
    agent.persistent_memory.load_session_state.return_value = {
        "session_id": 7, "goal": "read the page", "current_step": 1,
        "session_memory": SessionMemory(), "start_url": "https://8.8.8.8/",
        "max_steps": 3, "current_url": "https://8.8.8.8/page",
    }

    result = agent.resume(7, quiet=True)

    assert result["status"] == "error" and result["stop_reason"] == "permanent_error"
    assert result["error"] == browser_starsearch.OLD_DAEMON
    assert result["resumable"] is True
    assert session.navigations == [] and session.reads == []
    agent.persistent_memory.end_session.assert_not_called()
    agent._step.assert_not_called()


def _restarted_step(agent):
    """One step whose health check fails and whose restart works."""
    del agent._step
    agent._recent_urls = ["https://8.8.8.8/page"]
    agent.check_browser_health = MagicMock(return_value=False)
    agent.restart_browser = MagicMock(return_value=True)
    return agent._step("read the page", 2, quiet=True)


def test_a_daemon_swapped_for_an_old_one_during_a_job_is_named_too(tmp_path, monkeypatch):
    """The browser is restarted in a step, and the new session is on an old daemon."""
    session, daemon = OldDaemonSession(), OldDaemon()
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=daemon))

    result = _restarted_step(agent)

    assert result["fatal"] is True and result["error"] == browser_starsearch.OLD_DAEMON
    # The step ends before it goes back to the last page and before the
    # landing check: nothing is loaded and nothing is asked of the page.
    assert session.navigations == [] and session.reads == []
    assert daemon.status_calls == 1


def test_a_restart_onto_a_daemon_that_gives_no_status_asks_it_nothing_more(tmp_path, monkeypatch):
    session, daemon = CountingSession(), FakeDaemon()
    daemon.status = MagicMock(side_effect=StarSearchError("socket closed"))
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session, daemon=daemon))

    result = _restarted_step(agent)

    assert result["fatal"] is True and result["error"] == browser_starsearch.STATUS_NOT_READ
    assert session.navigations == [] and session.reads == []
    daemon.status.assert_called_once()


def test_a_restart_onto_a_new_daemon_goes_back_to_the_last_page(tmp_path, monkeypatch):
    session = CountingSession()
    agent = _job(tmp_path, monkeypatch, _hand(tmp_path, session=session))
    agent._refuse_private_page = MagicMock(return_value={"done": False, "error": "stop here"})

    result = _restarted_step(agent)

    assert result == {"done": False, "error": "stop here"}
    assert session.navigations == ["https://8.8.8.8/page"]


def test_the_fake_old_daemon_session_records_both_kinds_of_evaluate():
    session = OldDaemonSession()
    session.evaluate("window.location.href")
    session.evaluate_in_document("window.location.href")
    with pytest.raises(DocumentIdUnsupportedError):
        session.evaluate_in_document("document.title", expected_document_id="doc-1")
    assert session.reads == [("evaluate", None), ("evaluate", None), ("evaluate", "doc-1")]


@pytest.mark.parametrize("text", [
    browser_starsearch.OLD_DAEMON, browser_starsearch.OLD_CLIENT, browser_starsearch.STATUS_NOT_READ,
])
def test_each_reason_is_two_sentences_with_both_ways_out(text):
    assert text.count(". ") == 1 and text.endswith("playwright.")
    assert "change 958" in text and "does not read through it" in text


def test_the_reason_is_asked_again_for_a_new_session(tmp_path):
    hand = _hand(tmp_path, daemon=OldDaemon())
    assert hand.proves_read_document is False
    assert hand.read_document_requirement == browser_starsearch.OLD_DAEMON

    hand.sleep()
    assert hand.read_document_requirement == browser_starsearch.DOCUMENT_ID_REQUIREMENT
    hand._session, hand._browser = FakeSession(), FakeDaemon()
    assert hand.proves_read_document is True
    assert hand.read_document_requirement == browser_starsearch.DOCUMENT_ID_REQUIREMENT


# ── rule 1: every agent read names the checked document ──


def test_every_read_names_the_document_that_was_checked(tmp_path):
    session = FakeSession()
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.reads.clear()

    hand.get_html()
    hand.get_url()
    hand.get_title()
    hand.page.evaluate("() => document.body.innerText")

    assert [expected for _, expected in session.reads] == ["doc-1"] * 4
    assert {command for command, _ in session.reads} == {"get_content", "evaluate"}


def test_a_read_before_any_check_judges_the_page_first(tmp_path):
    session = FakeSession()
    hand = _hand(tmp_path, session=session)

    assert hand.get_url() == "https://8.8.8.8/page"
    # One unguarded read to judge, then the guarded read.
    assert session.reads == [("evaluate", None), ("evaluate", "doc-1")]


def test_a_page_the_daemon_cannot_name_is_not_read(tmp_path):
    session = FakeSession(document=None)
    hand = _hand(tmp_path, session=session)

    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    assert not any(command == "get_content" for command, _ in session.reads)


def test_a_read_from_another_document_is_dropped_and_the_page_judged_again(tmp_path):
    session = FakeSession()
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.show("https://8.8.4.4/other", "doc-2")

    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    # Judged again: the next read names the document the page shows now.
    session.reads.clear()
    assert hand.get_html() == "<p>https://8.8.4.4/other</p>"
    assert session.reads == [("get_content", "doc-2")]


def test_a_change_during_the_read_is_dropped(tmp_path):
    session = FakeSession()
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.move_to = ("https://8.8.4.4/next", "doc-3")

    with pytest.raises(PageMovedDuringReadError):
        hand.get_title()
    assert hand._checked_document == "doc-3"


def test_a_read_that_finds_a_private_page_is_refused(tmp_path):
    session = FakeSession()
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.show("http://127.0.0.1:9000/admin", "doc-private")

    with pytest.raises(PrivateNetworkError):
        hand.get_html()
    assert hand._checked_document != "doc-private"


def test_the_agent_goes_on_after_a_dropped_read(tmp_path):
    from blackreach.agent import Agent, AgentConfig

    agent = Agent(agent_config=AgentConfig(max_steps=2, memory_db=tmp_path / "agent.db"))
    agent.hand = None
    agent.persistent_memory = MagicMock()
    agent._current_goal = "test"
    calls = []

    def step(goal, step_num, quiet=False):
        calls.append(step_num)
        if step_num == 1:
            raise PageMovedDuringReadError()
        return {"done": True, "result": "ok"}

    agent._step = step
    with patch("blackreach.agent.time.sleep"):
        result = agent._run_loop("test goal", quiet=True)

    assert calls == [1, 2]
    assert result["success"] is True


def test_a_refusal_forgets_the_checked_document(tmp_path):
    # A page restored from the back-forward cache keeps its old id, so a
    # refusal must not leave that id standing for the next read.
    session = FakeSession()
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.show("http://127.0.0.1:9000/admin", "doc-private")
    with pytest.raises(PrivateNetworkError):
        hand.refuse_private_landing()
    assert hand._checked_document is None

    session.show("https://8.8.8.8/page", "doc-1")
    session.reads.clear()
    hand.get_html()
    assert session.reads[0] == ("evaluate", None)


def test_a_private_page_found_during_a_read_still_ends_the_run(tmp_path):
    from blackreach.agent import Agent, AgentConfig

    agent = Agent(agent_config=AgentConfig(max_steps=2, memory_db=tmp_path / "agent.db"))
    agent.hand = None
    agent.persistent_memory = MagicMock()
    agent._current_goal = "test"

    def step(goal, step_num, quiet=False):
        raise PrivateNetworkError("http://127.0.0.1/")

    agent._step = step
    with patch("blackreach.agent.time.sleep"):
        result = agent._run_loop("test goal", quiet=True)

    assert result["success"] is False
    assert result["steps_taken"] == 1


# ── a page that takes over during a read may still be loading ──


class Clock:
    """The hand's clock in a test: it moves forward with each sleep and each read."""

    def __init__(self):
        self.now = 0.0
        self.pauses = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds


class LoadingSession(FakeSession):
    """A page whose address cannot be read until *ready_at* on the clock.

    Each location read takes *read_time(n)* seconds, n counting from 0.
    *ready_at* None means the address never becomes readable.
    """

    def __init__(self, clock, ready_at, read_time=lambda n: 0.0):
        super().__init__()
        self.clock, self.ready_at, self.read_time = clock, ready_at, read_time
        self.loading = False
        self.location_reads = []  # clock time at the start of each location read

    def evaluate_in_document(self, script, expected_document_id=None):
        if self.loading and "location" in script and expected_document_id is None:
            self.reads.append(("evaluate", None))
            self.location_reads.append(self.clock.now)
            self.clock.now += self.read_time(len(self.location_reads) - 1)
            if self.ready_at is None or self.clock.now < self.ready_at:
                raise DocumentUnknownError("the page has no document yet")
            self.loading = False
        return super().evaluate_in_document(script, expected_document_id)


@pytest.fixture
def clock():
    clock = Clock()
    with patch.object(browser_starsearch, "time", clock):
        yield clock


def _moved_while_loading(tmp_path, clock, ready_at, lands_on, read_time=lambda n: 0.0):
    session = LoadingSession(clock, ready_at, read_time)
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.move_to = lands_on
    session.loading = True
    session.reads.clear()
    return hand, session


def _no_read_after_the_limit(session, clock):
    limit = browser_starsearch.MOVED_PAGE_WAIT_S
    assert all(start < limit for start in session.location_reads), session.location_reads
    assert all(pause > 0 for pause in clock.pauses), clock.pauses


def test_a_page_that_loads_late_and_is_public_is_judged_then_read(tmp_path, clock):
    hand, session = _moved_while_loading(tmp_path, clock, 0.5, ("https://8.8.4.4/slow", "doc-slow"))
    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    assert clock.pauses == [0.25, 0.5]
    assert hand._checked_document == "doc-slow"
    session.reads.clear()
    assert hand.get_html() == "<p>https://8.8.4.4/slow</p>"
    assert session.reads == [("get_content", "doc-slow")]


def test_a_page_readable_at_four_seconds_is_judged_and_kept(tmp_path, clock):
    hand, session = _moved_while_loading(tmp_path, clock, 4.0, ("https://8.8.4.4/slow", "doc-slow"))
    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    assert session.location_reads == [0.0, 0.25, 0.75, 1.75, 2.75, 3.75, 4.75]
    assert hand._checked_document == "doc-slow"
    _no_read_after_the_limit(session, clock)


def test_a_page_that_loads_late_and_is_private_is_refused(tmp_path, clock):
    hand, session = _moved_while_loading(tmp_path, clock, 0.5, ("http://127.0.0.1:9000/admin", "doc-private"))
    with pytest.raises(PrivateNetworkError):
        hand.get_html()
    assert hand._checked_document is None


def test_a_page_that_never_loads_is_dropped_and_not_read(tmp_path, clock):
    hand, session = _moved_while_loading(tmp_path, clock, None, ("https://8.8.4.4/stuck", "doc-stuck"))
    with pytest.raises(PageMovedDuringReadError) as dropped:
        hand.get_html()
    assert not isinstance(dropped.value, PrivateNetworkError)
    assert "not readable" in str(dropped.value)
    assert clock.now == browser_starsearch.MOVED_PAGE_WAIT_S
    _no_read_after_the_limit(session, clock)
    assert hand._checked_document is None
    # Only the guarded read that was dropped, then location reads: no content.
    assert session.reads[0] == ("get_content", "doc-1")
    assert all(read == ("evaluate", None) for read in session.reads[1:])


def test_a_slow_first_read_counts_against_the_wait(tmp_path, clock):
    # The first read takes 4.9 s: only 0.1 s is left, so the hand sleeps
    # that and reads nothing more.
    def slow_first(n):
        return 4.9 if n == 0 else 0.0

    hand, session = _moved_while_loading(tmp_path, clock, None, ("https://8.8.4.4/stuck", "doc-stuck"), slow_first)
    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    assert session.location_reads == [0.0]
    assert clock.pauses == [pytest.approx(0.1)]
    assert hand._checked_document is None


def test_a_read_longer_than_the_time_left_ends_the_wait(tmp_path, clock):
    # The read that starts at 4.75 s takes 2 s: no read starts after it.
    def slow_last(n):
        return 2.0 if n == 6 else 0.0

    hand, session = _moved_while_loading(tmp_path, clock, None, ("https://8.8.4.4/stuck", "doc-stuck"), slow_last)
    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    assert session.location_reads == [0.0, 0.25, 0.75, 1.75, 2.75, 3.75, 4.75]
    assert clock.pauses == [0.25, 0.5, 1.0, 1.0, 1.0, 1.0]
    assert clock.now == 6.75
    assert hand._checked_document is None


def test_a_late_read_that_brings_an_address_is_judged(tmp_path, clock):
    # A read that ends after the limit with a known address: the address is
    # judged, and no further read starts.
    def slow_first(n):
        return 6.0 if n == 0 else 0.0

    hand, session = _moved_while_loading(tmp_path, clock, 1.0, ("https://8.8.4.4/slow", "doc-slow"), slow_first)
    with pytest.raises(PageMovedDuringReadError):
        hand.get_html()
    assert session.location_reads == [0.0]
    assert clock.pauses == []
    assert hand._checked_document == "doc-slow"


def test_a_check_right_after_a_click_waits_for_the_page_on_its_way(tmp_path, clock):
    # The click began a visit to a public page. Its address cannot be read
    # yet, which is no reason to call it private and go back.
    session = LoadingSession(clock, 0.5, lambda n: 0.0)
    hand = _hand(tmp_path, session=session)
    session.show("https://8.8.4.4/slow", "doc-slow")
    session.loading = True
    session.go_back = MagicMock()

    assert hand.refuse_private_landing() == "https://8.8.4.4/slow"
    session.go_back.assert_not_called()


# ── a screenshot is judged like a read ──


class CameraSession(FakeSession):
    def __init__(self, during=None, **kwargs):
        super().__init__(**kwargs)
        self.during = during  # (url, document) the page shows once the image is taken

    def screenshot(self):
        self.reads.append(("screenshot", None))
        if self.during is not None:
            self.show(*self.during)
        return base64.b64encode(b"image").decode()


def test_a_screenshot_of_a_public_page_is_saved(tmp_path):
    hand = _hand(tmp_path, session=CameraSession())
    shot = tmp_path / "shot.png"
    assert hand.screenshot(str(shot)) == {"action": "screenshot", "path": str(shot)}
    assert shot.read_bytes() == b"image"


def test_a_screenshot_of_a_private_page_is_not_taken(tmp_path):
    session = CameraSession(url="http://127.0.0.1:9000/admin", document="doc-private")
    hand = _hand(tmp_path, session=session)
    hand._requested_url = "https://8.8.8.8/page"
    shot = tmp_path / "shot.png"
    shot.write_bytes(b"older image")
    with pytest.raises(PrivateNetworkError):
        hand.screenshot(str(shot))
    assert ("screenshot", None) not in session.reads
    assert not shot.exists()


def test_a_page_that_goes_private_during_the_capture_is_not_saved(tmp_path):
    session = CameraSession(during=("http://127.0.0.1:9000/admin", "doc-private"))
    hand = _hand(tmp_path, session=session)
    hand._requested_url = "https://8.8.8.8/page"
    shot = tmp_path / "shot.png"
    with pytest.raises(PrivateNetworkError):
        hand.screenshot(str(shot))
    assert ("screenshot", None) in session.reads and not shot.exists()


def test_a_page_that_changes_during_the_capture_is_not_saved(tmp_path):
    # The page after the capture is public. The one in the image is not known.
    session = CameraSession(during=("https://8.8.4.4/next", "doc-2"))
    shot = tmp_path / "shot.png"
    with pytest.raises(PageMovedDuringReadError):
        _hand(tmp_path, session=session).screenshot(str(shot))
    assert not shot.exists()


# ── the agent's step: judged again after its last read ──


def test_a_step_whose_page_goes_private_after_the_last_read_sends_nothing(tmp_path, monkeypatch):
    session = FakeSession()
    hand = _hand(tmp_path, session=session)
    hand._requested_url = "https://8.8.8.8/page"
    from blackreach.agent import Agent, AgentConfig

    agent = Agent(agent_config=AgentConfig(memory_db=tmp_path / "agent.db"))
    agent._current_goal, agent.hand = "read the page", hand

    def walk(page, **kwargs):
        session.show("http://127.0.0.1:9000/admin", "doc-private")
        return {"elements": [{"id": 1}], "text_preview": "text", "url": "https://8.8.8.8/page"}

    monkeypatch.setattr("blackreach.agent.walk_dom", walk)
    with patch.object(agent, "check_browser_health", return_value=True):
        with patch.object(agent.llm, "generate") as generate:
            result = agent._step("read the page", 1, quiet=True)

    assert result["recoverable"] is True and "private network" in result["error"]
    generate.assert_not_called()
