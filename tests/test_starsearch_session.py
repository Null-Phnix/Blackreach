"""StarSearch lifecycle and interaction outcomes without an installed daemon."""

import socket
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from blackreach.exceptions import BrowserNotReadyError, ElementNotFoundError
from blackreach.extras import browser_starsearch as backend


@pytest.fixture
def hand(tmp_path):
    instance = backend.Hand(download_dir=tmp_path)
    instance._browser = Mock()
    instance._session = Mock()
    return instance


@pytest.mark.parametrize("text", ["Ready", "Submission accepted. Reference 812."])
def test_text_only_pages_require_no_link_threshold_or_artificial_delay(hand, monkeypatch, text):
    def evaluate(script):
        return (
            {"ready": True, "text": len(text), "links": 0, "url": "https://example.test/final"}
            if "document.readyState" in script
            else "https://example.test/final"
        )

    hand._session.evaluate.side_effect = evaluate
    hand._session.get_content.return_value = SimpleNamespace(html=f"<p>{text}</p>", text=text)
    # The landing check looks up the final host. Give it a public address.
    monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
        (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
    ])
    monkeypatch.setattr(backend.time, "sleep", lambda _: pytest.fail("readable page was delayed"))
    result = hand.goto("https://example.test/start", handle_popups=False)
    assert result["requested_url"] == "https://example.test/start"
    assert result["url"] == "https://example.test/final"
    assert hand.get_html(ensure_content=True) == f"<p>{text}</p>"
    hand._session.get_content.assert_called_once()


def test_empty_shell_can_settle_without_reissuing_navigation(hand, monkeypatch):
    hand._session.get_content.side_effect = [
        SimpleNamespace(html="<body></body>", text=""),
        SimpleNamespace(html="<body>Done</body>", text="Done"),
    ]
    hand._session.evaluate.return_value = {"ready": True, "url": "https://example.test/report"}
    monkeypatch.setattr(backend.time, "sleep", lambda _: None)
    assert hand.get_html(ensure_content=True) == "<body>Done</body>"
    hand._session.navigate.assert_not_called()


@pytest.mark.parametrize("via", ["type", "fill", "text"])
def test_missing_controls_do_not_report_success(hand, via):
    hand._session.evaluate.return_value = False
    with pytest.raises(ElementNotFoundError):
        if via == "type":
            hand.type("#absent", "synthetic")
        elif via == "fill":
            hand.page.locator("#absent").first.fill("synthetic")
        else:
            hand.page.get_by_text("absent", exact=True).first.click()
    hand._session.type.assert_not_called()


def test_click_failure_is_never_replayed_by_injected_script(hand):
    hand._session.click.side_effect = OSError("reply lost after dispatch")
    with pytest.raises(OSError):
        hand.page.locator("#submit").first.click()
    hand._session.click.assert_called_once()
    hand._session.evaluate.assert_not_called()


def test_input_failure_is_never_replayed_in_javascript(hand):
    hand._session.evaluate.return_value = True
    hand._session.type.side_effect = backend.StarSearchError("operation refused")
    with pytest.raises(backend.StarSearchError):
        hand.type("#field", "synthetic-value")
    hand._session.type.assert_called_once()
    assert "synthetic-value" not in str(hand._session.evaluate.call_args_list)


def test_sleep_releases_client_even_after_session_close_error(hand):
    session, client = hand._session, hand._browser
    session.close.side_effect = OSError("session disconnected")
    with pytest.raises(OSError):
        hand.sleep()
    assert hand._session is hand._browser is None
    client.close.assert_called_once()
    hand.close()
    client.close.assert_called_once()


def test_failed_wake_does_not_hold_a_bad_connection(hand):
    hand._session = None
    old = hand._browser
    old.new_session.side_effect = backend.StarSearchError("no capacity")
    with pytest.raises(backend.StarSearchError):
        hand.wake()
    assert not hand.is_awake and hand._browser is None
    old.close.assert_called_once()


def test_closed_page_handles_never_act_on_the_next_session(hand):
    old = hand._session
    locator = hand.page.locator("#submit")
    keyboard = hand.page.keyboard
    hand.sleep()
    hand._session = Mock()
    with pytest.raises(BrowserNotReadyError):
        locator.click()
    with pytest.raises(BrowserNotReadyError):
        keyboard.press("Enter")
    old.click.assert_not_called()
    hand._session.click.assert_not_called()
    hand._session.evaluate.assert_not_called()


def test_press_enter_does_not_force_a_prevented_submit(hand, monkeypatch):
    monkeypatch.setattr(backend.time, "sleep", lambda _: None)
    hand.page.keyboard.press("Enter")
    script = hand._session.evaluate.call_args.args[0]
    assert "requestSubmit" in script
    assert "form.submit()" not in script
    assert "dispatchEvent" in script


@pytest.mark.parametrize("selection", [{"browser_type": "firefox"}, {"use_cdp": True}])
def test_unsupported_backend_options_are_explicit(tmp_path, selection):
    instance = backend.Hand(download_dir=tmp_path, **selection)
    client = instance._browser = Mock()
    with pytest.raises(BrowserNotReadyError):
        instance.wake()
    client.new_session.assert_not_called()


def test_network_failure_does_not_masquerade_as_a_healthy_session(hand):
    hand._session.evaluate.side_effect = ConnectionResetError("disconnected")
    assert hand.is_healthy() is False
