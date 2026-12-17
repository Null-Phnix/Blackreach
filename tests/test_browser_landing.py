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
