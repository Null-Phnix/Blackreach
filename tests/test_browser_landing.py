"""The landing log and the response peer used by the private-landing check."""

from unittest.mock import Mock

import pytest
from playwright.sync_api import Error as PlaywrightError

from blackreach.browser_landing import UNVERIFIABLE_PEER, LandingLog, response_peer

PUBLIC = "https://8.8.8.8/"


def test_same_origin_changes_are_logged_once():
    log = LandingLog()
    for index in range(1000):
        log.add(f"https://8.8.8.8/page#{index}", PUBLIC)
    assert len(log._entries) == 1


def test_private_origin_that_returns_after_a_check_is_logged_again():
    log = LandingLog()
    log.add("http://127.0.0.1:8080/", PUBLIC)
    assert log.take_private() == "http://127.0.0.1:8080/"
    log.add("http://127.0.0.1:8080/again", PUBLIC)
    assert log.take_private() == "http://127.0.0.1:8080/again"
    assert log.take_private() is None


def test_each_address_is_judged_against_the_request_at_the_time():
    log = LandingLog()
    log.add("http://127.0.0.1:8080/", "http://127.0.0.1:8080/")
    log.add("https://8.8.8.8/", "http://127.0.0.1:8080/")
    assert log.take_private() is None


@pytest.mark.parametrize(("address", "peer"), [
    ({"ipAddress": "93.184.216.34", "port": 443}, "93.184.216.34"),
    (None, UNVERIFIABLE_PEER),
    ({}, UNVERIFIABLE_PEER),
    ({"ipAddress": ""}, UNVERIFIABLE_PEER),
    ({"ipAddress": None}, UNVERIFIABLE_PEER),
])
def test_response_peer(address, peer):
    response = Mock(from_service_worker=False)
    response.server_addr.return_value = address
    assert response_peer(response) == peer


def test_response_peer_that_raises_is_unverifiable():
    response = Mock(from_service_worker=False)
    response.server_addr.side_effect = PlaywrightError("target closed")
    assert response_peer(response) == UNVERIFIABLE_PEER


def test_no_response_or_a_service_worker_response_has_no_peer():
    assert response_peer(None) is None
    assert response_peer(Mock(from_service_worker=True)) is None


def _response(url, ip="93.184.216.34"):
    response = Mock(url=url, from_service_worker=False)
    response.server_addr.return_value = {"ipAddress": ip, "port": 443}
    return response


def _load(log, url, response="match"):
    """A new-document navigation: a request, maybe a response, then the commit."""
    log._request_pending = True
    if response == "match":
        response = _response(url.split("#")[0])
    log._pending_response = response
    log.committed(url)
    return response


def test_committed_document_is_judged_by_the_response_that_delivered_it():
    log = LandingLog()
    _load(log, "https://8.8.8.8/page#top", _response("https://8.8.8.8/page", ip="127.0.0.1"))
    assert log.current_peer() == "127.0.0.1"


def test_a_document_is_judged_once():
    log = LandingLog()
    _load(log, "https://8.8.8.8/page")
    assert log.current_peer() == "93.184.216.34"
    assert log.current_peer() is None


def test_document_whose_response_does_not_match_is_unverifiable():
    log = LandingLog()
    _load(log, "https://8.8.8.8/page", _response("https://8.8.8.8/other"))
    assert log.current_peer() == UNVERIFIABLE_PEER


def test_later_document_with_no_response_does_not_reuse_the_earlier_one():
    # Two commits after one check: the first matched a public response, the
    # second matched none. The second is the page now, so it is unverifiable.
    log = LandingLog()
    _load(log, "https://8.8.8.8/first")
    _load(log, "https://8.8.8.8/second", None)
    assert log.current_peer() == UNVERIFIABLE_PEER


def test_goto_response_never_stands_in_for_a_document_with_none():
    log = LandingLog()
    _load(log, "https://8.8.8.8/page", None)
    assert log.current_peer(_response("https://8.8.8.8/page")) == UNVERIFIABLE_PEER
    # With no new document since the last check, goto's own response decides.
    assert log.current_peer(_response("https://8.8.8.8/page", ip="10.0.0.1")) == "10.0.0.1"


def test_reload_of_the_same_address_with_no_response_does_not_inherit_one():
    log = LandingLog()
    _load(log, "https://8.8.8.8/page")
    _load(log, "https://8.8.8.8/page", None)
    assert log.current_peer() == UNVERIFIABLE_PEER


def test_private_document_replaced_by_a_public_one_before_the_check_is_refused():
    log = LandingLog()
    _load(log, "https://8.8.8.8/first", _response("https://8.8.8.8/first", ip="127.0.0.1"))
    _load(log, "https://8.8.8.8/second")
    assert log.current_peer() == "127.0.0.1"
    assert log.current_peer() is None


def test_hash_change_keeps_the_evidence_of_a_load_still_coming():
    log = LandingLog()
    _load(log, "https://8.8.8.8/old")
    log.current_peer()
    log._request_pending = True
    log._pending_response = _response("https://8.8.8.8/new", ip="127.0.0.1")
    log.committed("https://8.8.8.8/old#section")
    assert log.current_peer() is None
    log.committed("https://8.8.8.8/new")
    assert log.current_peer() == "127.0.0.1"


def test_too_many_documents_between_checks_fail_closed():
    log = LandingLog()
    for number in range(70):
        _load(log, f"https://8.8.8.8/page{number}")
    assert log.current_peer() == UNVERIFIABLE_PEER
    assert log.current_peer() is None


@pytest.mark.parametrize("change", ["https://8.8.8.8/page#later", "https://8.8.8.8/other-path"])
def test_same_document_change_with_no_request_is_not_a_new_document(change):
    log = LandingLog()
    _load(log, "https://8.8.8.8/page")
    log.current_peer()
    log.committed(change)
    assert log.navigations == 1 and log.document_url == change
    assert log.current_peer() is None


def test_hash_change_while_a_load_is_pending_is_not_a_new_document():
    log = LandingLog()
    _load(log, "https://8.8.8.8/page")
    log.current_peer()
    log._request_pending = True
    log.committed("https://8.8.8.8/page#later")
    assert log.current_peer() is None


def test_commit_that_comes_after_a_check_is_judged_by_the_next_check():
    log = LandingLog()
    assert log.current_peer() is None
    _load(log, "https://8.8.8.8/late", _response("https://8.8.8.8/late", ip="127.0.0.1"))
    assert log.current_peer() == "127.0.0.1"


@pytest.mark.parametrize("url", ["about:blank", "chrome-error://chromewebdata/", "data:text/html,x"])
def test_document_that_is_not_a_web_page_needs_no_server(url):
    log = LandingLog()
    _load(log, url, None)
    assert log.current_peer() is None


def test_watch_keeps_only_main_frame_navigation_responses():
    page = Mock()
    log = LandingLog()
    log.watch(page, lambda: PUBLIC)
    handlers = {call.args[0]: call.args[1] for call in page.on.call_args_list}
    assert set(handlers) == {"request", "response", "framenavigated"}
    main = Mock(parent_frame=None)
    sub = Mock(url="https://8.8.8.8/frame")
    sub.request.is_navigation_request.return_value = True
    sub.request.frame.parent_frame = Mock()
    handlers["request"](sub.request)
    handlers["response"](sub)
    asset = Mock(url="https://8.8.8.8/app.js")
    asset.request.is_navigation_request.return_value = False
    asset.request.frame.parent_frame = None
    handlers["request"](asset.request)
    handlers["response"](asset)
    assert log._pending_response is None and log._request_pending is False
    worker = Mock()
    worker.is_navigation_request.return_value = True
    type(worker).frame = property(lambda self: (_ for _ in ()).throw(PlaywrightError("no frame")))
    handlers["request"](worker)
    assert log._request_pending is False
    document = Mock(url="https://8.8.8.8/page")
    document.request.is_navigation_request.return_value = True
    document.request.frame.parent_frame = None
    handlers["request"](document.request)
    handlers["response"](document)
    main.url = "https://8.8.8.8/page"
    handlers["framenavigated"](main)
    assert log.document_response is document and log.navigations == 1
