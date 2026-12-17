"""The landing log: every document a page showed, joined to its server by loader id."""

import socket
from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PlaywrightError

from blackreach.browser_landing import LandingLog
from tests.fake_cdp import PUBLIC_IP, attach

PUBLIC = "https://8.8.8.8/"


@pytest.fixture(autouse=True)
def public_dns(monkeypatch):
    # Every name resolves publicly, so only the server tells documents apart.
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", (PUBLIC_IP, 0)),
    ])


def _watched(requested="https://one.example/", judge_peer=True):
    page = Mock()
    page.url = "about:blank"
    cdp = attach(page)
    state = {"requested": requested}
    log = LandingLog()
    log.watch(page, lambda: state["requested"], judge_peer=judge_peer)
    return log, page, cdp, state


def _check(log, page, state):
    return log.check(page, state["requested"])


def test_document_from_a_public_server_passes():
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    assert _check(log, page, state) is None


@pytest.mark.parametrize("ip", ["127.0.0.1", "10.0.0.5", "169.254.169.254", "", None])
def test_document_from_a_private_or_unknown_server_is_refused(ip):
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/", ip=ip)
    landing = _check(log, page, state)
    assert landing.url == "https://one.example/" and landing.current


def test_service_worker_document_is_judged_by_its_address_only():
    log, page, cdp, state = _watched()
    loader = cdp.respond("https://one.example/", ip=None, service_worker=True)
    cdp.commit("https://one.example/", loader)
    assert _check(log, page, state) is None


def test_behind_a_proxy_the_server_is_not_judged():
    log, page, cdp, state = _watched(judge_peer=False)
    cdp.load("https://one.example/", ip="127.0.0.1")
    assert _check(log, page, state) is None


def test_private_document_replaced_by_a_public_one_is_refused_and_named():
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    assert _check(log, page, state) is None
    cdp.load("https://two.example/secret", ip="127.0.0.1")
    cdp.load("https://one.example/")
    landing = _check(log, page, state)
    assert landing.url == "https://two.example/secret" and not landing.current


@pytest.mark.parametrize("ip", ["127.0.0.1", None])
def test_a_refused_document_still_shown_is_refused_at_every_check(ip):
    # Blanking and closing the page can both fail. The page must stay
    # refused until another document replaces it.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/", ip=ip)
    for _ in range(3):
        landing = _check(log, page, state)
        assert landing.url == "https://one.example/" and landing.current
    cdp.load("https://two.example/")
    assert _check(log, page, state) is None


@pytest.mark.parametrize("judge_peer", [True, False])
def test_a_refused_document_stays_refused_when_its_lookup_changes(monkeypatch, judge_peer):
    # Behind a proxy only the lookup is judged. A name that resolved
    # privately and then publicly is still the same refused document.
    answers = {"one.example": "10.0.0.5"}

    def lookup(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers.get(host, PUBLIC_IP), 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    log, page, cdp, state = _watched(judge_peer=judge_peer)
    cdp.load("https://one.example/")
    assert _check(log, page, state).current
    answers["one.example"] = PUBLIC_IP
    for _ in range(2):
        landing = _check(log, page, state)
        assert landing.url == "https://one.example/" and landing.current
    cdp.load("https://two.example/")
    assert _check(log, page, state) is None
    cdp.load("https://one.example/")
    assert _check(log, page, state) is None


def test_with_cdp_a_new_document_on_the_same_origin_clears_a_refusal():
    # The loader id proves a new document, even where the origin is the same.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/a", ip="127.0.0.1")
    assert _check(log, page, state).current
    cdp.load("https://one.example/b")
    assert _check(log, page, state) is None


@pytest.mark.parametrize("fields", [
    {"remoteIPAddress": None},
    {"remoteIPAddress": 2130706433},
    {"remoteIPAddress": ["93.184.216.34"]},
    {"remoteIPAddress": None, "fromServiceWorker": "false"},
    {"remoteIPAddress": None, "fromServiceWorker": "true"},
    {"remoteIPAddress": None, "fromServiceWorker": 1},
    {"remoteIPAddress": "127.0.0.1", "fromServiceWorker": "false"},
])
def test_malformed_server_evidence_is_refused(fields):
    # Only a boolean true marks a service worker, and only a text address
    # can be judged. Anything else is unverifiable.
    log, page, cdp, state = _watched()
    loader = cdp.respond("https://one.example/", ip=None, **fields)
    cdp.commit("https://one.example/", loader)
    landing = _check(log, page, state)
    assert landing.url == "https://one.example/" and landing.current


def test_response_with_no_response_body_is_refused():
    log, page, cdp, state = _watched()
    cdp.handlers["Network.responseReceived"]({"type": "Document", "frameId": "main", "loaderId": "bare"})
    cdp.commit("https://one.example/", "bare")
    assert _check(log, page, state).current


@pytest.mark.parametrize("change", ["https://one.example/#part", "https://one.example/moved"])
def test_same_document_change_while_a_private_load_is_pending(change):
    # A hash or pushState on the old page while a loopback document is on
    # its way. The change is not a document; the pending load is judged
    # by its own server once it commits.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    assert _check(log, page, state) is None
    pending = cdp.respond("https://one.example/next", ip="127.0.0.1")
    cdp.same_document(change)
    assert _check(log, page, state) is None
    cdp.commit("https://one.example/next", pending)
    landing = _check(log, page, state)
    assert landing.url == "https://one.example/next" and landing.current


def test_a_refused_document_the_page_left_is_not_refused_again():
    log, page, cdp, state = _watched()
    cdp.load("https://two.example/", ip="127.0.0.1")
    cdp.load("https://one.example/")
    assert _check(log, page, state).url == "https://two.example/"
    assert _check(log, page, state) is None


def test_commit_after_a_check_is_judged_by_the_next_check():
    log, page, cdp, state = _watched()
    assert _check(log, page, state) is None
    cdp.load("https://one.example/late", ip="127.0.0.1")
    assert _check(log, page, state).url == "https://one.example/late"


@pytest.mark.parametrize("change", ["https://one.example/#part", "https://one.example/other"])
def test_hash_and_push_state_while_a_load_is_pending_are_not_documents(change):
    # The pending load sends its response first, then the old page moves,
    # then the load commits. Only the commit is a new document.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    assert _check(log, page, state) is None
    loader = cdp.respond("https://one.example/next")
    cdp.same_document(change)
    assert _check(log, page, state) is None
    cdp.commit("https://one.example/next", loader)
    assert _check(log, page, state) is None


def test_response_for_a_request_that_never_committed_is_not_reused():
    # A 204 reports a response and leaves the old page. The next request for
    # the same address commits with no response of its own.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    cdp.respond("https://one.example/next")
    cdp.commit("https://one.example/next")
    assert _check(log, page, state).url == "https://one.example/next"


def test_reload_with_no_response_does_not_inherit_the_earlier_one():
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    cdp.load("https://one.example/", ip=None)
    assert _check(log, page, state) is not None


def test_each_document_keeps_the_request_it_committed_under():
    # A private server under a public request stays refused after the
    # caller asks for a private address.
    log, page, cdp, state = _watched("https://one.example/")
    cdp.load("https://one.example/", ip="127.0.0.1")
    state["requested"] = "http://127.0.0.1:8080/"
    assert _check(log, page, state) is not None

    # A private document the caller chose stays allowed after it asks for a
    # public address that has not committed yet.
    log, page, cdp, state = _watched("http://127.0.0.1:8080/")
    cdp.load("http://127.0.0.1:8080/", ip="127.0.0.1")
    state["requested"] = "https://one.example/"
    assert _check(log, page, state) is None


@pytest.mark.parametrize("url", ["about:blank", "chrome-error://chromewebdata/", "data:text/html,x"])
def test_document_that_is_not_a_web_page_needs_no_server(url):
    log, page, cdp, state = _watched()
    cdp.load(url, ip=None)
    assert _check(log, page, state) is None


def test_subframe_documents_are_not_the_page():
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    loader = cdp.respond("https://frame.example/", ip="127.0.0.1", frame="child")
    cdp.commit("https://frame.example/", loader, frame="child")
    assert _check(log, page, state) is None


def test_round_trip_that_keeps_failing_is_refused():
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    cdp.history_failures = 3
    assert _check(log, page, state).current


def test_round_trip_that_fails_for_a_moment_is_tried_again():
    # Chromium answers "Not attached to an active page" while a cross-site
    # navigation swaps processes.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/")
    cdp.history_failures = 2
    assert _check(log, page, state) is None


def test_the_page_shown_is_the_last_commit_not_its_address():
    # A pushState moves the address and keeps the document. The check judges
    # the document by the address it committed at.
    log, page, cdp, state = _watched()
    cdp.load("https://one.example/", ip="127.0.0.1")
    cdp.same_document("https://one.example/other")
    landing = _check(log, page, state)
    assert landing.url == "https://one.example/" and landing.current


def test_too_many_documents_between_checks_fail_closed():
    log, page, cdp, state = _watched()
    for number in range(70):
        cdp.load(f"https://one.example/{number}")
    assert _check(log, page, state).current
    assert _check(log, page, state) is None


def test_without_cdp_a_direct_web_page_is_refused():
    page = Mock()
    page.url = "https://one.example/"
    page.context.new_cdp_session.side_effect = PlaywrightError("CDP session is only available in Chromium")
    log = LandingLog()
    log.watch(page, lambda: "https://one.example/", judge_peer=True)
    handler = page.on.call_args.args[1]
    assert page.on.call_args.args[0] == "framenavigated"
    handler(Mock(parent_frame=None, url="https://one.example/"))
    assert log.check(page, "https://one.example/").current


def test_without_cdp_behind_a_proxy_each_address_is_judged():
    page = Mock()
    page.url = "https://one.example/"
    page.context.new_cdp_session.side_effect = PlaywrightError("CDP session is only available in Chromium")
    log = LandingLog()
    log.watch(page, lambda: "https://one.example/", judge_peer=False)
    handler = page.on.call_args.args[1]
    handler(Mock(parent_frame=None, url="http://127.0.0.1:8080/"))
    handler(Mock(parent_frame=None, url="https://one.example/"))
    landing = log.check(page, "https://one.example/")
    assert landing.url == "http://127.0.0.1:8080/" and not landing.current


def test_without_cdp_a_refused_page_stays_refused_until_its_origin_changes(monkeypatch):
    # Behind a proxy, a name resolves privately and the page cannot be left.
    # A later request that never commits, a lookup that turns public, and a
    # pushState on the refused page do not make it readable.
    answers = {"one.example": "10.0.0.5"}

    def lookup(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (answers.get(host, PUBLIC_IP), 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    page = Mock()
    page.url = "https://one.example/"
    page.context.new_cdp_session.side_effect = PlaywrightError("CDP session is only available in Chromium")
    state = {"requested": "https://one.example/"}
    log = LandingLog()
    log.watch(page, lambda: state["requested"], judge_peer=False)
    navigated = page.on.call_args.args[1]
    navigated(Mock(parent_frame=None, url="https://one.example/"))
    assert log.check(page, state["requested"]).current

    state["requested"] = "https://two.example/"  # a load that never commits
    answers["one.example"] = PUBLIC_IP
    assert log.check(page, state["requested"]).current

    page.url = "https://one.example/elsewhere"  # pushState, reported as a navigation
    navigated(Mock(parent_frame=None, url=page.url))
    landing = log.check(page, state["requested"])
    assert landing.url == "https://one.example/elsewhere" and landing.current

    page.url = "https://two.example/"
    navigated(Mock(parent_frame=None, url=page.url))
    assert log.check(page, state["requested"]) is None


def test_without_cdp_a_refusal_in_the_same_batch_as_a_push_state_is_kept(monkeypatch):
    # Behind a proxy, /a resolves privately and a pushState to /b on the same
    # origin then resolves publicly, both before one check. That can be the
    # same document, so it stays refused at the next check.
    answers = iter(["10.0.0.5"])

    def lookup(host, *args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (next(answers, PUBLIC_IP), 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    page = Mock()
    page.url = "https://one.example/b"
    page.context.new_cdp_session.side_effect = PlaywrightError("CDP session is only available in Chromium")
    log = LandingLog()
    log.watch(page, lambda: "https://two.example/", judge_peer=False)
    navigated = page.on.call_args.args[1]
    navigated(Mock(parent_frame=None, url="https://one.example/a"))
    navigated(Mock(parent_frame=None, url="https://one.example/b"))

    landing = log.check(page, "https://two.example/")
    assert landing.url == "https://one.example/a" and landing.current
    landing = log.check(page, "https://two.example/")
    assert landing is not None and landing.current


def test_unwatched_page_is_judged_by_its_address():
    page = Mock(url="http://127.0.0.1:8080/")
    assert LandingLog().check(page, "https://one.example/").current
    page.url = "https://one.example/"
    assert LandingLog().check(page, "https://one.example/") is None
