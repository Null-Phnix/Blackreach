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


def _response(url):
    return Mock(url=url)


def test_committed_navigation_keeps_the_response_that_delivered_it():
    log = LandingLog()
    mark = log.navigations
    response = _response("https://8.8.8.8/page")
    log._pending_response = response
    log.committed("https://8.8.8.8/page#top")
    assert log.document_since(mark) == (True, response)


def test_navigation_with_a_different_response_has_no_document_response():
    log = LandingLog()
    log._pending_response = _response("https://8.8.8.8/other")
    mark = log.navigations
    log.committed("https://8.8.8.8/page")
    assert log.document_since(mark) == (True, None)


def test_same_document_change_keeps_the_earlier_response_but_not_as_new():
    log = LandingLog()
    response = _response("https://8.8.8.8/page")
    log._pending_response = response
    log.committed("https://8.8.8.8/page")
    mark = log.navigations
    log.committed("https://8.8.8.8/page#later")
    assert log.document_response is response
    # A failed load after the mark committed nothing new with a response.
    assert log.document_since(mark) == (True, None)


def test_no_navigation_since_the_mark():
    log = LandingLog()
    assert log.document_since(log.navigations) == (False, None)


def test_watch_keeps_only_main_frame_navigation_responses():
    page = Mock()
    log = LandingLog()
    log.watch(page, lambda: PUBLIC)
    handlers = {call.args[0]: call.args[1] for call in page.on.call_args_list}
    main = Mock(parent_frame=None)
    sub = Mock(url="https://8.8.8.8/frame")
    sub.request.is_navigation_request.return_value = True
    sub.frame.parent_frame = Mock()
    handlers["response"](sub)
    asset = Mock(url="https://8.8.8.8/app.js")
    asset.request.is_navigation_request.return_value = False
    asset.frame.parent_frame = None
    handlers["response"](asset)
    assert log._pending_response is None
    document = Mock(url="https://8.8.8.8/page")
    document.request.is_navigation_request.return_value = True
    document.frame.parent_frame = None
    handlers["response"](document)
    main.url = "https://8.8.8.8/page"
    handlers["framenavigated"](main)
    assert log.document_response is document
