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


# ── The caller's own proxy ────────────────────────────────────────────────────

class _OwnProxy(BaseHTTPRequestHandler):
    """Stands for the caller's HTTP proxy. It notes what it was asked and answers itself."""

    def _note(self):
        self.server.hits.append((self.command, self.path, self.headers.get("Proxy-Authorization")))

    def do_GET(self):
        self._note()
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def do_CONNECT(self):
        self._note()
        self.send_response(200)
        self.end_headers()

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def own_proxy(monkeypatch):
    server = _serve(_OwnProxy)
    monkeypatch.setattr(ssrf, "public_addresses", lambda host: ssrf_public(host))
    yield server
    server.shutdown()
    server.server_close()


def ssrf_public(host):
    if host.endswith(".example"):
        return ["93.184.216.34"]
    raise ValueError(f"SSRF blocked: {host}")


def test_a_public_address_goes_on_to_the_callers_proxy_with_its_login(guard, own_proxy):
    login = "Basic " + base64.b64encode(b"me:pass word").decode()
    _proxy, setting = guard(upstream={"server": f"http://me:pass%20word@127.0.0.1:{own_proxy.server_address[1]}"})
    assert _ask(setting, "GET http://site.example/page?q=1 HTTP/1.1").split()[1] == "200"
    assert _ask(setting, "CONNECT site.example:443 HTTP/1.1").split()[1] == "200"
    assert own_proxy.hits == [
        ("GET", "http://site.example/page?q=1", login), ("CONNECT", "site.example:443", login),
    ]


def test_a_private_address_never_reaches_the_callers_proxy(guard, own_proxy):
    _proxy, setting = guard(upstream={"server": f"127.0.0.1:{own_proxy.server_address[1]}"})
    assert _ask(setting, "GET http://10.0.0.5/admin HTTP/1.1").split()[1] == "403"
    assert _ask(setting, "CONNECT intranet.corp:443 HTTP/1.1").split()[1] == "403"
    assert own_proxy.hits == []


def test_a_host_the_caller_passes_by_does_not_go_to_their_proxy(guard, own_proxy, secret, monkeypatch):
    monkeypatch.setattr(ssrf, "public_addresses", lambda host: ["127.0.0.1"])  # Stands for a public address.
    upstream = {"server": f"127.0.0.1:{own_proxy.server_address[1]}", "bypass": "*.direct.example, other.example"}
    _proxy, setting = guard(upstream=upstream)
    assert _ask(setting, f"GET http://a.direct.example:{secret.server_address[1]}/straight HTTP/1.1").split()[1] == "200"
    assert (secret.hits, own_proxy.hits) == (["/straight"], [])


@pytest.mark.integration
@pytest.mark.usefixtures("chromium_runtime")
def test_a_name_that_would_lead_the_browser_to_loopback_is_dialed_where_it_was_judged(
    secret, tmp_path, monkeypatch
):
    """DNS rebinding: the guard's lookup says public, and the browser's own would say loopback."""
    from playwright.sync_api import BrowserType

    from blackreach import guarded_proxy

    real_launch, real_lookup = BrowserType.launch, socket.getaddrinfo
    dialed = []

    def launch(self, *args, **kwargs):
        kwargs["args"] = [*(kwargs.get("args") or []), "--host-resolver-rules=MAP rebind.test 127.0.0.1"]
        return real_launch(self, *args, **kwargs)

    def lookup(host, *args, **kwargs):
        if host == "rebind.test":
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))]
        return real_lookup(host, *args, **kwargs)

    async def no_network(addresses, port):
        dialed.append((addresses, port))
        raise ConnectionRefusedError("no network in a test")

    monkeypatch.setattr(BrowserType, "launch", launch)
    monkeypatch.setattr(socket, "getaddrinfo", lookup)
    monkeypatch.setattr(guarded_proxy, "_open_first", no_network)
    port = secret.server_address[1]
    browser = Hand(headless=True, download_dir=tmp_path / "downloads")
    with browser:
        with pytest.raises(Exception) as failed:
            browser.page.goto(f"http://rebind.test:{port}/secret", timeout=5000)
    assert not isinstance(failed.value, PrivateNetworkError)
    assert secret.hits == [] and dialed and set(map(str, dialed)) == {str((["93.184.216.34"], port))}


# ── Browsers whose guard was never proven ─────────────────────────────────────

@pytest.mark.parametrize("browser_type", ["firefox", "webkit"])
def test_a_browser_whose_guard_was_never_proven_does_not_start_by_default(tmp_path, monkeypatch, browser_type):
    from blackreach.exceptions import BrowserError

    monkeypatch.delenv("BLACKREACH_UNPROVEN_BROWSERS", raising=False)
    browser = Hand(headless=True, browser_type=browser_type, download_dir=tmp_path / "downloads")
    with pytest.raises(BrowserError, match=f"BLACKREACH_UNPROVEN_BROWSERS={browser_type}"):
        browser.wake()
    assert browser.is_awake is False and browser._guard is None


@pytest.mark.parametrize("browser_type", ["firefox", "webkit"])
def test_a_browser_the_operator_allows_starts_behind_the_guard(tmp_path, monkeypatch, browser_type):
    """Neither browser is installed here, so the launch is recorded and not made."""
    from playwright.sync_api import BrowserType

    monkeypatch.setenv("BLACKREACH_UNPROVEN_BROWSERS", "firefox, webkit")
    launched = []

    class LaunchedError(Exception):
        pass

    def launch(self, **options):
        launched.append((self.name, options))
        raise LaunchedError()

    monkeypatch.setattr(BrowserType, "launch", launch)
    browser = Hand(headless=True, browser_type=browser_type, download_dir=tmp_path / "downloads")
    guards = []
    real_start = GuardedProxy.start
    monkeypatch.setattr(GuardedProxy, "start", lambda self: guards.append(self) or real_start(self))
    with pytest.raises(LaunchedError):
        browser.wake()
    assert [name for name, _ in launched] == [browser_type] and len(guards) == 1
    if browser_type == "firefox":
        assert launched[0][1]["firefox_user_prefs"]["network.proxy.allow_hijacking_localhost"] is True
