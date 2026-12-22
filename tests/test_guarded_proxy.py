"""The browser's only way to the network refuses private addresses, whatever on a page asked for one."""

import base64
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from blackreach import ssrf
from blackreach.browser import Hand
from blackreach.exceptions import PrivateNetworkError
from blackreach.guarded_proxy import GuardedProxy
from blackreach.stealth import StealthConfig


class _Secret(BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.hits.append(self.path)
        body = b"SECRET"
        self.send_response(200)
        self.send_header("Content-Type", "text/html")
        self.send_header("Access-Control-Allow-Origin", "*")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def _serve(handler):
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.hits = []
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


@pytest.fixture
def secret():
    server = _serve(_Secret)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def guard():
    started = []

    def start(**options):
        proxy = GuardedProxy(**options)
        started.append(proxy)
        return proxy, proxy.start()

    yield start
    for proxy in started:
        proxy.close()


def _ask(setting, first_line, login=True):
    """Send one request to the proxy and return the status line of its answer."""
    port = int(setting["server"].rsplit(":", 1)[1])
    token = base64.b64encode(f"{setting['username']}:{setting['password']}".encode()).decode()
    lines = [first_line, "Host: x"] + ([f"Proxy-Authorization: Basic {token}"] if login else [])
    with socket.create_connection(("127.0.0.1", port), timeout=5) as client:
        client.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        return client.recv(4096).split(b"\r\n", 1)[0].decode()


@pytest.mark.parametrize("host", ["127.0.0.1", "localhost", "[::ffff:127.0.0.1]", "2130706433"])
def test_a_request_for_a_private_address_is_refused_and_never_sent(guard, secret, host):
    proxy, setting = guard()
    port = secret.server_address[1]
    assert _ask(setting, f"GET http://{host}:{port}/plain HTTP/1.1").split()[1] == "403"
    assert _ask(setting, f"CONNECT {host}:{port} HTTP/1.1").split()[1] == "403"
    assert secret.hits == []
    assert proxy.refused(f"http://{host}:{port}/other") is True


def test_another_program_without_the_login_gets_nothing(guard, secret):
    _proxy, setting = guard(local_start=lambda: f"127.0.0.1:{secret.server_address[1]}")
    target = f"GET http://127.0.0.1:{secret.server_address[1]}/x HTTP/1.1"
    assert _ask(setting, target, login=False).split()[1] == "407"
    assert secret.hits == []


def test_only_the_local_start_of_the_caller_passes(guard, secret):
    other = _serve(_Secret)
    try:
        _proxy, setting = guard(local_start=lambda: f"127.0.0.1:{secret.server_address[1]}")
        assert _ask(setting, f"GET http://127.0.0.1:{secret.server_address[1]}/own HTTP/1.1").split()[1] == "200"
        assert _ask(setting, f"GET http://127.0.0.1:{other.server_address[1]}/other HTTP/1.1").split()[1] == "403"
        assert (secret.hits, other.hits) == (["/own"], [])
    finally:
        other.shutdown()
        other.server_close()


def test_the_connection_goes_to_the_address_that_was_judged(guard, secret, monkeypatch):
    """A name that answers with a private address the second time is never looked up a second time."""
    lookups = []

    def judged_once(host):
        lookups.append(host)
        return ["127.0.0.1"]  # Stands for the public address of the first answer.

    monkeypatch.setattr(ssrf, "public_addresses", judged_once)
    _proxy, setting = guard()
    assert _ask(setting, f"GET http://rebind.example:{secret.server_address[1]}/page HTTP/1.1").split()[1] == "200"
    assert (lookups, secret.hits) == (["rebind.example"], ["/page"])


def test_a_name_without_an_address_ends_as_a_failed_connection_not_as_a_refusal(guard, monkeypatch):
    def no_record(_host):
        raise ssrf.UnresolvedHostError("SSRF blocked: cannot resolve nowhere.example")

    monkeypatch.setattr(ssrf, "public_addresses", no_record)
    proxy, setting = guard()
    assert _ask(setting, "GET http://nowhere.example/ HTTP/1.1") == ""
    assert proxy.refused("http://nowhere.example/") is False


# ── Real Chromium ─────────────────────────────────────────────────────────────

_WAYS = ["/iframe", "/image", "/redirected", "/fetch", "/worker", "/websocket"]


def _site(secret_url, socket_url):
    page = f"""<html><body><h1>Public page</h1>
<iframe src="{secret_url}/iframe"></iframe><img src="{secret_url}/image"><img src="/redirect"><img src="/own.png">
<script>
fetch("{secret_url}/fetch", {{mode: "no-cors"}}).catch(() => 0);
new WebSocket("{socket_url}");
new Worker("/worker.js");
</script></body></html>""".encode()

    class Site(BaseHTTPRequestHandler):
        def do_GET(self):
            self.server.hits.append(self.path)
            if self.path == "/redirect":
                self.send_response(302)
                self.send_header("Location", f"{secret_url}/redirected")
                self.end_headers()
                return
            kind, body = "text/html", page
            if self.path == "/worker.js":
                kind, body = "text/javascript", f'fetch("{secret_url}/worker", {{mode: "no-cors"}})'.encode()
            self.send_response(200)
            self.send_header("Content-Type", kind)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, fmt, *args):
            return

    return _serve(Site)


@pytest.fixture
def hand(tmp_path):
    browser = Hand(
        headless=True, download_dir=tmp_path / "downloads",
        stealth_config=StealthConfig(
            min_delay=0.0, max_delay=0.01, randomize_viewport=False, randomize_user_agent=False, human_mouse=False,
        ),
    )
    with browser:
        yield browser


def _wait_for(done, seconds=10.0):
    end = time.monotonic() + seconds
    while not done() and time.monotonic() < end:
        time.sleep(0.05)


@pytest.mark.integration
@pytest.mark.usefixtures("chromium_runtime")
def test_no_part_of_a_page_reaches_a_private_address(hand, secret):
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.2)
    site = _site(f"http://127.0.0.1:{secret.server_address[1]}", f"ws://127.0.0.1:{listener.getsockname()[1]}/ws")
    try:
        hand.goto(f"http://127.0.0.1:{site.server_address[1]}/")
        # The page's own files are its last requests, so everything before them was tried.
        _wait_for(lambda: {"/redirect", "/own.png", "/worker.js"} <= set(site.hits))
        hand.page.wait_for_timeout(1000)
        with pytest.raises(socket.timeout):
            listener.accept()
        assert {"/redirect", "/own.png", "/worker.js"} <= set(site.hits)
        assert secret.hits == [], f"of {_WAYS}"
    finally:
        listener.close()
        site.shutdown()
        site.server_close()


@pytest.mark.integration
@pytest.mark.usefixtures("chromium_runtime")
def test_a_refused_page_over_https_is_named_as_private(hand, monkeypatch):
    real_lookup = socket.getaddrinfo

    def lookup(host, *args, **kwargs):
        if host == "intranet.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 0))]
        return real_lookup(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    listener.settimeout(0.2)
    try:
        with pytest.raises(PrivateNetworkError):
            hand.goto(f"https://intranet.test:{listener.getsockname()[1]}/")
        with pytest.raises(socket.timeout):
            listener.accept()
    finally:
        listener.close()
