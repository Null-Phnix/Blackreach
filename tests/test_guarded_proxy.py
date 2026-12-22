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


def _ask(setting, first_line, login=True, host="x"):
    """Send one request to the proxy and return the status line of its answer."""
    port = int(setting["server"].rsplit(":", 1)[1])
    token = base64.b64encode(f"{setting['username']}:{setting['password']}".encode()).decode()
    lines = [first_line, f"Host: {host}"] + ([f"Proxy-Authorization: Basic {token}"] if login else [])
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

def _time_left(until) -> float:
    left = until - time.monotonic()
    if left <= 0:
        raise TimeoutError("The other side took too long")
    return left


def _headers(client) -> bytes:
    """Read from ``client`` up to the end of the headers, in 5 seconds in all. EOFError when the stream ends first."""
    until = time.monotonic() + 5
    head = b""
    while b"\r\n\r\n" not in head:
        client.settimeout(_time_left(until))
        more = client.recv(4096)
        if not more:
            raise EOFError("The stream ended before the end of the headers")
        head += more
    return head


def _exactly(client, count) -> bytes:
    """Read ``count`` bytes, in 5 seconds in all. EOFError when the stream ends first."""
    until = time.monotonic() + 5
    data = b""
    while len(data) < count:
        client.settimeout(_time_left(until))
        more = client.recv(count - len(data))
        if not more:
            raise EOFError("The stream ended in the middle")
        data += more
    return data


class _Forwarding(threading.Thread):
    """Stands for the caller's HTTP proxy, and really forwards: it opens the tunnel a CONNECT asks for.

    It can reach numbers only. A name would have to be looked up by it, and its lookup knows none.
    """

    def __init__(self, answer=200):
        super().__init__(daemon=True)
        self.asked, self.answer = [], answer
        self.listener = socket.socket()
        self.listener.bind(("127.0.0.1", 0))
        self.listener.listen(8)
        self.port = self.listener.getsockname()[1]
        self.start()

    def run(self):
        while True:
            try:
                client, _ = self.listener.accept()
            except OSError:
                return
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client):
        with client:
            lines = _headers(client).decode().split("\r\n")
            method, target, _ = lines[0].split(" ")
            login = next((line.split(": ", 1)[1] for line in lines if line.lower().startswith("proxy-authorization")), None)
            self.asked.append((method, target, login))
            host, _, port = target.rpartition(":")
            if method != "CONNECT" or self.answer != 200 or not host.replace(".", "").isdigit():
                client.sendall(b"HTTP/1.1 %d No\r\nContent-Length: 0\r\n\r\n" % (403 if self.answer == 200 else self.answer))
                return
            with socket.create_connection((host, int(port)), timeout=5) as site:
                client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
                site.sendall(_headers(client))  # The whole request of these tests: a GET has no body.
                while data := site.recv(65536):
                    client.sendall(data)


class _Origin(BaseHTTPRequestHandler):
    """The site. It notes what reached it."""

    def do_GET(self):
        self.server.hits.append((self.path, self.headers.get("Host"), self.headers.get("Proxy-Authorization")))
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, fmt, *args):
        return


@pytest.fixture
def origin(monkeypatch):
    """A site on this machine. The guard's lookup gives every .example name its address, as approved."""

    def lookup(host):
        if host.endswith(".example"):
            return ["127.0.0.1"]
        raise ValueError(f"SSRF blocked: {host}")

    server = _serve(_Origin)
    monkeypatch.setattr(ssrf, "public_addresses", lookup)
    yield server
    server.shutdown()
    server.server_close()


@pytest.fixture
def own_proxy():
    proxy = _Forwarding()
    yield proxy
    proxy.listener.close()


@pytest.mark.parametrize("scheme", ["http", "HTTP"])
def test_a_plain_request_goes_through_a_tunnel_to_the_approved_address_and_keeps_its_host(
    guard, own_proxy, origin, scheme
):
    port = origin.server_address[1]
    login = "Basic " + base64.b64encode(b"me:pass word").decode()
    _proxy, setting = guard(upstream={"server": f"{scheme}://me:pass%20word@127.0.0.1:{own_proxy.port}"})
    line = f"GET http://site.example:{port}/page?q=1 HTTP/1.1"
    assert _ask(setting, line, host="another.example").split()[1] == "200"
    # The proxy was asked for the number, with its login. The site got the name, and no login.
    assert own_proxy.asked == [("CONNECT", f"127.0.0.1:{port}", login)]
    assert origin.hits == [("/page?q=1", f"site.example:{port}", None)]


def test_a_tunnel_of_the_browser_goes_to_the_approved_address_too(guard, own_proxy, origin):
    port = origin.server_address[1]
    _proxy, setting = guard(upstream={"server": f"127.0.0.1:{own_proxy.port}"})
    assert _ask(setting, f"CONNECT site.example:{port} HTTP/1.1").split()[1] == "200"
    assert own_proxy.asked == [("CONNECT", f"127.0.0.1:{port}", None)]


def test_a_private_address_never_reaches_the_callers_proxy(guard, own_proxy, origin):
    _proxy, setting = guard(upstream={"server": f"127.0.0.1:{own_proxy.port}"})
    assert _ask(setting, "GET http://10.0.0.5/admin HTTP/1.1").split()[1] == "403"
    assert _ask(setting, "CONNECT intranet.corp:443 HTTP/1.1").split()[1] == "403"
    assert own_proxy.asked == [] and origin.hits == []


def test_a_host_the_caller_passes_by_does_not_go_to_their_proxy(guard, own_proxy, origin):
    upstream = {"server": f"127.0.0.1:{own_proxy.port}", "bypass": "*.direct.example, other.example"}
    _proxy, setting = guard(upstream=upstream)
    line = f"GET http://a.direct.example:{origin.server_address[1]}/straight HTTP/1.1"
    assert _ask(setting, line).split()[1] == "200"
    assert [hit[0] for hit in origin.hits] == ["/straight"] and own_proxy.asked == []


def test_the_local_start_never_gets_the_login_of_the_callers_proxy(guard, own_proxy, origin):
    port = origin.server_address[1]
    _proxy, setting = guard(
        upstream={"server": f"http://me:secret@127.0.0.1:{own_proxy.port}"}, local_start=lambda: f"127.0.0.1:{port}",
    )
    assert _ask(setting, f"GET http://127.0.0.1:{port}/own HTTP/1.1", host="x").split()[1] == "200"
    # The site is told the address that was asked for, not the Host that came with the request.
    assert origin.hits == [("/own", f"127.0.0.1:{port}", None)] and own_proxy.asked == []


def test_a_proxy_that_opens_no_tunnel_to_the_approved_address_is_an_error_that_says_so(guard, origin, caplog):
    refusing = _Forwarding(answer=403)
    try:
        port = origin.server_address[1]
        _proxy, setting = guard(upstream={"server": f"127.0.0.1:{refusing.port}"})
        with caplog.at_level("WARNING"):
            assert _ask(setting, f"GET http://site.example:{port}/ HTTP/1.1").split()[1] == "502"
            assert _ask(setting, f"CONNECT site.example:{port} HTTP/1.1").split()[1] == "502"
    finally:
        refusing.listener.close()
    assert f"did not open a connection to 127.0.0.1:{port}, the address Blackreach approved for site.example" in caplog.text
    assert "asks a proxy for a tunnel" in caplog.text and origin.hits == []


@pytest.mark.parametrize("scheme", ["socks5", "SOCKS5"])
@pytest.mark.parametrize("approved, kind", [("93.184.216.34", 1), ("2606:2800:220:1:248:1893:25c8:1946", 4)])
def test_a_socks_proxy_gets_the_approved_address_as_a_number_and_the_site_gets_no_login(
    guard, monkeypatch, approved, kind, scheme
):
    import ipaddress

    asked, sent_on = [], []
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(1)

    def socks_server():
        client, _ = listener.accept()
        with client:
            _exactly(client, 3)  # The greeting: version, one method, user name and password.
            client.sendall(b"\x05\x02")
            version, name_length = _exactly(client, 2)
            name = _exactly(client, name_length)
            password = _exactly(client, _exactly(client, 1)[0])
            client.sendall(b"\x01\x00")
            start = _exactly(client, 4)
            asked.append((name, password, start + _exactly(client, (4 if start[3] == 1 else 16) + 2)))
            client.sendall(b"\x05\x00\x00\x01" + bytes(6))
            sent_on.append(_headers(client))
            client.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")

    threading.Thread(target=socks_server, daemon=True).start()
    monkeypatch.setattr(ssrf, "public_addresses", lambda host: [approved])
    _proxy, setting = guard(upstream={"server": f"{scheme}://me:secret@127.0.0.1:{listener.getsockname()[1]}"})
    try:
        assert _ask(setting, "GET http://site.example:8080/x HTTP/1.1").split()[1] == "200"
    finally:
        listener.close()
    packed = ipaddress.ip_address(approved).packed
    assert asked == [(b"me", b"secret", b"\x05\x01\x00" + bytes([kind]) + packed + (8080).to_bytes(2, "big"))]
    assert sent_on[0].startswith(b"GET /x HTTP/1.1") and b"authorization" not in sent_on[0].lower()


def test_a_request_whose_body_has_no_stated_length_is_refused_before_it_is_passed_on(guard, secret):
    _proxy, setting = guard(local_start=lambda: f"127.0.0.1:{secret.server_address[1]}")
    line = f"POST http://127.0.0.1:{secret.server_address[1]}/upload HTTP/1.1\r\nTransfer-Encoding: chunked"
    assert _ask(setting, line).split()[1] == "411"
    assert secret.hits == []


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
    launched, contexts, settings = [], [], []

    class LaunchedError(Exception):
        pass

    class Browser:
        def new_context(self, **options):
            contexts.append(options["proxy"])
            raise LaunchedError()

        def close(self):
            pass

    def launch(self, **options):
        launched.append((self.name, options))
        return Browser()

    real_start = GuardedProxy.start

    def start(guard):
        settings.append(real_start(guard))
        return settings[-1]

    monkeypatch.setattr(BrowserType, "launch", launch)
    monkeypatch.setattr(GuardedProxy, "start", start)
    browser = Hand(headless=True, browser_type=browser_type, download_dir=tmp_path / "downloads")
    with pytest.raises(LaunchedError):
        browser.wake()
    assert [name for name, _ in launched] == [browser_type]
    # Not only started: the browser is given exactly this guard, with its login, for loopback too.
    assert len(settings) == 1 and contexts == settings
    assert settings[0]["server"].startswith("http://127.0.0.1:") and settings[0]["bypass"] == "<-loopback>"
    assert settings[0]["username"] and settings[0]["password"]
    if browser_type == "firefox":
        assert launched[0][1]["firefox_user_prefs"]["network.proxy.allow_hijacking_localhost"] is True
