"""The StarSearch hand ties every agent read to the document it checked.

A fake daemon stands in for StarSearch change 958: reads can name the
document they expect, and status lists the document_id feature.
"""

from __future__ import annotations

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
    assert "StarSearch 0.2.0 built with change 958" in result["error"]
    assert not any(command == "get_content" for command, _ in session.reads)
    generate.assert_not_called()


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


class LoadingSession(FakeSession):
    """A page whose address cannot be read for its first few location reads."""

    def __init__(self, unreadable_reads):
        super().__init__()
        self.unreadable_reads = unreadable_reads
        self.loading = False

    def evaluate_in_document(self, script, expected_document_id=None):
        if self.loading and "location" in script and expected_document_id is None:
            self.reads.append(("evaluate", None))
            if self.unreadable_reads is None or self.unreadable_reads > 0:
                if self.unreadable_reads is not None:
                    self.unreadable_reads -= 1
                raise DocumentUnknownError("the page has no document yet")
            self.loading = False
        return super().evaluate_in_document(script, expected_document_id)


def _moved_while_loading(tmp_path, unreadable_reads, lands_on):
    session = LoadingSession(unreadable_reads)
    hand = _hand(tmp_path, session=session)
    hand.refuse_private_landing()
    session.move_to = lands_on
    session.loading = True
    session.reads.clear()
    return hand, session


def test_a_page_that_loads_late_and_is_public_is_judged_then_read(tmp_path):
    hand, session = _moved_while_loading(tmp_path, 2, ("https://8.8.4.4/slow", "doc-slow"))
    pauses = []
    with patch.object(browser_starsearch.time, "sleep", pauses.append):
        with pytest.raises(PageMovedDuringReadError):
            hand.get_html()
    assert pauses == [0.25, 0.5]
    assert hand._checked_document == "doc-slow"
    session.reads.clear()
    assert hand.get_html() == "<p>https://8.8.4.4/slow</p>"
    assert session.reads == [("get_content", "doc-slow")]


def test_a_page_that_loads_late_and_is_private_is_refused(tmp_path):
    hand, session = _moved_while_loading(tmp_path, 2, ("http://127.0.0.1:9000/admin", "doc-private"))
    with patch.object(browser_starsearch.time, "sleep"):
        with pytest.raises(PrivateNetworkError):
            hand.get_html()
    assert hand._checked_document is None


def test_a_page_that_never_loads_is_dropped_and_not_read(tmp_path):
    hand, session = _moved_while_loading(tmp_path, None, ("https://8.8.4.4/stuck", "doc-stuck"))
    pauses = []
    with patch.object(browser_starsearch.time, "sleep", pauses.append):
        with pytest.raises(PageMovedDuringReadError) as dropped:
            hand.get_html()
    assert not isinstance(dropped.value, PrivateNetworkError)
    assert "not readable" in str(dropped.value)
    assert sum(pauses) <= browser_starsearch.MOVED_PAGE_WAIT_S
    assert len(pauses) == len(browser_starsearch.MOVED_PAGE_PAUSES)
    assert hand._checked_document is None
    # Only the guarded read that was dropped, then location reads: no content.
    assert session.reads[0] == ("get_content", "doc-1")
    assert all(read == ("evaluate", None) for read in session.reads[1:])


def test_the_wait_stops_at_its_time_limit(tmp_path):
    hand, session = _moved_while_loading(tmp_path, None, ("https://8.8.4.4/stuck", "doc-stuck"))
    clock = iter(range(0, 100, 3))  # each reading of the clock is 3 s later
    pauses = []
    with patch.object(browser_starsearch.time, "monotonic", lambda: next(clock)), patch.object(
        browser_starsearch.time, "sleep", pauses.append
    ):
        with pytest.raises(PageMovedDuringReadError):
            hand.get_html()
    assert pauses == [0.25]
    assert hand._checked_document is None
