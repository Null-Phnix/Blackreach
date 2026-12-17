"""Real Chromium: a public page must not hand the agent a private one.

``public.test`` is served by a Playwright route and given a public address
for the guard's lookup, so no internet is needed. It redirects or links to a
loopback server that holds a secret.
"""

import socket
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from blackreach.browser import Hand
from blackreach.exceptions import PrivateNetworkError
from blackreach.resilience import RetryConfig
from blackreach.stealth import StealthConfig

pytestmark = [pytest.mark.integration, pytest.mark.usefixtures("chromium_runtime")]

SECRET = "LOOPBACK-SECRET-7731"
PUBLIC = "http://public.test"


class _SecretHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = f"<html><title>{SECRET}</title><body>{SECRET}</body></html>".encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def secret_url():
    server = HTTPServer(("127.0.0.1", 0), _SecretHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/secret"
    finally:
        server.shutdown()
        server.server_close()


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


def _serve_public(hand, secret_url, monkeypatch):
    """Answer public.test with a redirect or a page that links to the secret.

    The guard looks up the landing host. public.test gets a public address,
    as a real site would.
    """
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host == "public.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)

    def respond(route):
        url = route.request.url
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

    assert hand.page.url == f"{PUBLIC}/index.html"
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
