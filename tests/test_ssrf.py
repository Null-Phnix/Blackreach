"""SSRF guard regressions for direct HTTP fetches."""

import datetime
import socket
import ssl
import threading
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from blackreach.exceptions import PrivateNetworkError
from blackreach.ssrf import (
    _GuardedRedirectHandler,
    _is_ssrf_safe,
    assert_download_url_safe,
    is_private_landing,
    local_endpoint,
    refuse_private_visit,
    spells_private_host,
    urlopen_guarded,
)


class _SecretHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        body = b"SECRET-LOCAL-DATA"
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        return


def _dual_stack_loopback_available() -> bool:
    """True when this host can connect to ``::ffff:127.0.0.1`` (needs IPv6)."""
    if not socket.has_ipv6:
        return False
    listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            probe.settimeout(1)
            probe.connect(("::ffff:127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        listener.close()


needs_dual_stack = pytest.mark.skipif(
    not _dual_stack_loopback_available(),
    reason="host has no IPv6 support, so ::ffff:127.0.0.1 cannot be reached",
)


@pytest.fixture
def local_server():
    server = HTTPServer(("127.0.0.1", 0), _SecretHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()


class TestNonPublicAddresses:
    def test_decimal_zero_host_is_blocked(self):
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://0/secret")

    def test_browser_ip_spellings_are_blocked_when_dns_fails(self, monkeypatch):
        """A trailing dot makes getaddrinfo fail, but Chrome still dials the IP.

        ``http://2130706433.:port/`` and ``http://169.254.169.254./`` were
        allowed, then the browser fetched loopback or the metadata address.
        """
        def fail_dns(host, *args, **kwargs):
            raise socket.gaierror(socket.EAI_NONAME, "not found")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fail_dns)
        blocked = (
            "http://2130706433./secret",
            "http://2130706433/secret",
            "http://0177.0.0.1./secret",
            "http://0x7f.0.0.1./secret",
            "http://0x7f000001./secret",
            "http://127.1./secret",
            "http://127.0.0.1./secret",
            "http://10.0.0.1./router",
            "http://192.168.0.1./",
            "http://169.254.169.254./latest/meta-data/",
            "http://0.0.0.0./",
        )
        for url in blocked:
            with pytest.raises(ValueError, match="SSRF"):
                _is_ssrf_safe(url)

        assert _is_ssrf_safe("http://8.8.8.8./") is True
        assert _is_ssrf_safe("http://8.8.8.8/") is True
        assert _is_ssrf_safe("http://134744072/") is True  # 8.8.8.8 in decimal
        with pytest.raises(ValueError, match="SSRF blocked: cannot resolve"):
            _is_ssrf_safe("https://nonexistent-host-12345.invalid/")

    def test_localhost_suffix_is_blocked_without_dns(self, monkeypatch):
        """``*.localhost`` is loopback even when getaddrinfo has no record.

        Chromium connects to 127.0.0.1 for these names. A DNS miss must not
        count as safe, or a page fetch reads services on this machine.
        """
        def fail_dns(host, *args, **kwargs):
            raise AssertionError(f"DNS should not be consulted for {host}")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fail_dns)
        for url in (
            "http://foo.localhost/secret",
            "http://foo.localhost.:8765/json/version",
            "http://Foo.LocalHost/admin",
        ):
            with pytest.raises(ValueError, match="SSRF"):
                _is_ssrf_safe(url)

    @pytest.mark.parametrize("url", [
        "http://127。0。0。1/secret",
        "http://①②⑦.0.0.1/secret",
        "http://１２７.０.０.１/secret",
        "http://127.0.0.1。/secret",
        "http://localhost。/admin",
    ])
    def test_unicode_loopback_spellings_are_private_without_dns(self, url, monkeypatch):
        """Chrome maps these names to loopback before it connects."""
        def fail_dns(host, *args, **kwargs):
            raise AssertionError(f"DNS should not be consulted for {host}")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fail_dns)
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe(url)
        assert spells_private_host(url) is True
        expected = "localhost:80" if "localhost" in url else "127.0.0.1:80"
        assert local_endpoint(url) == expected

    def test_localhost_substring_is_not_a_loopback_name(self, monkeypatch):
        def public_dns(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", public_dns)
        assert _is_ssrf_safe("https://notlocalhost.example/") is True
        assert _is_ssrf_safe("https://foo.localhost.example.com/") is True

    def test_unspecified_addresses_are_blocked(self):
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://0.0.0.0/secret")
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://[::]/secret")

    def test_ipv4_mapped_loopback_and_metadata_are_blocked(self):
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://[::ffff:127.0.0.1]/secret")
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://[::ffff:169.254.169.254]/latest/meta-data/")

    def test_ipv4_mapped_public_address_is_allowed(self):
        assert _is_ssrf_safe("http://[::ffff:8.8.8.8]/") is True

    def test_cgnat_and_tailscale_addresses_are_blocked(self):
        """``is_private`` is False for 100.64.0.0/10, which Tailscale uses."""
        for url in (
            "http://100.64.0.1/",
            "http://100.100.100.100/",  # Tailscale MagicDNS resolver
            "http://[::ffff:100.101.102.103]/",
            "http://[fd7a:115c:a1e0::1]/",  # Tailscale IPv6 range
        ):
            with pytest.raises(ValueError, match="SSRF"):
                _is_ssrf_safe(url)

    def test_hostname_resolving_to_tailnet_is_blocked(self, monkeypatch):
        def fake_getaddrinfo(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("100.88.1.2", 0))]

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fake_getaddrinfo)
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://forge.example.ts.net/git/")

    def test_nat64_is_judged_by_embedded_ipv4(self):
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://[64:ff9b::7f00:1]/")
        with pytest.raises(ValueError, match="SSRF"):
            _is_ssrf_safe("http://[64:ff9b::a9fe:a9fe]/")  # 169.254.169.254
        assert _is_ssrf_safe("http://[64:ff9b::808:808]/") is True  # 8.8.8.8

    def test_other_special_purpose_ranges_are_blocked(self):
        for url in (
            "http://198.18.0.1/",  # benchmarking
            "http://192.0.2.1/",  # documentation
            "http://224.0.0.1/",  # multicast
            "http://[ff0e::1]/",
        ):
            with pytest.raises(ValueError, match="SSRF"):
                _is_ssrf_safe(url)

    def test_backslash_is_judged_as_the_browser_opens_it(self, monkeypatch):
        """A backslash that hides a private host from urlparse must still fail.

        Chromium rewrites ``\\`` to ``/`` before parsing the host. Python keeps
        the backslash, so the raw string can look like example.com or like a
        name that does not resolve.
        """
        real_getaddrinfo = socket.getaddrinfo

        def fake_getaddrinfo(host, *args, **kwargs):
            if host == "example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]
            if any(char.isalpha() for char in host):
                raise socket.gaierror(socket.EAI_NONAME, "not found")
            return real_getaddrinfo(host, *args, **kwargs)

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fake_getaddrinfo)
        for url in (
            r"http://127.0.0.1\@example.com/",
            r"http://169.254.169.254\.example.com/latest/meta-data/",
            r"http://2130706433\@example.com/",
            r"http://0\example.com/",
        ):
            with pytest.raises(ValueError, match="SSRF"):
                _is_ssrf_safe(url)
        assert _is_ssrf_safe(r"https://example.com/a\b") is True

    def test_public_host_allowed_and_unresolvable_host_refused(self, monkeypatch):
        def fake_getaddrinfo(host, *args, **kwargs):
            if host == "example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]
            raise socket.gaierror(socket.EAI_NONAME, "not found")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fake_getaddrinfo)
        assert _is_ssrf_safe("https://example.com/page") is True
        # The guard cannot see where this name points, so it must not allow it.
        # The connection does its own lookup, which may answer differently.
        with pytest.raises(ValueError, match="SSRF blocked: cannot resolve"):
            _is_ssrf_safe("https://nonexistent-host-12345.invalid/")

    def test_temporary_dns_failure_is_refused(self, monkeypatch):
        def failing_getaddrinfo(host, *args, **kwargs):
            raise socket.gaierror(socket.EAI_AGAIN, "temporary failure")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", failing_getaddrinfo)
        with pytest.raises(ValueError, match="SSRF blocked: cannot resolve"):
            _is_ssrf_safe("https://rebind.example/")

    def test_empty_dns_answer_is_refused(self, monkeypatch):
        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", lambda *a, **k: [])
        with pytest.raises(ValueError, match="SSRF blocked: cannot resolve"):
            _is_ssrf_safe("https://empty.example/")

    def test_unparseable_resolved_address_is_refused(self, monkeypatch):
        def odd_getaddrinfo(host, *args, **kwargs):
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("not-an-ip", 0))]

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", odd_getaddrinfo)
        with pytest.raises(ValueError, match="SSRF blocked"):
            _is_ssrf_safe("https://odd.example/")

    def test_browser_reexport_never_falls_back_to_allow_all(self, monkeypatch):
        """A failed backend import must not swap the guard for one that allows everything."""
        import importlib

        import blackreach.browser as browser_module
        import blackreach.browser_playwright as playwright_backend

        # Make `from blackreach.browser_playwright import _is_ssrf_safe` fail.
        monkeypatch.delattr(playwright_backend, "_is_ssrf_safe")
        monkeypatch.delenv("BLACKREACH_BROWSER_BACKEND", raising=False)
        try:
            reloaded = importlib.reload(browser_module)
            with pytest.raises(ValueError, match="SSRF blocked"):
                reloaded._is_ssrf_safe("http://127.0.0.1/admin")
        finally:
            monkeypatch.undo()
            importlib.reload(browser_module)

    def test_percent_encoded_private_hosts_are_blocked(self):
        """A host urllib decodes into a private address must not pass.

        ``urlparse`` leaves ``%2e`` and ``%3a`` in the hostname, so the name
        used to look unresolvable and was allowed. urllib decodes it and
        connects to loopback or the metadata service.
        """
        for url in (
            "http://127%2e0%2e0%2e1/secret",
            "http://%31%32%37%2e%30%2e%30%2e%31/secret",
            "http://127.0.0.%31/secret",
            "http://%30/secret",
            "http://0%30/secret",
            "http://0x7f00000%31/secret",
            "http://213070643%33/secret",
            "http://0177%2e0%2e0%2e1/secret",
            "http://169%2e254%2e169%2e254/latest/meta-data/",
            "http://169%2e254%2e169%2e254%3a80/latest/meta-data/",
            "http://10%2e1%2e2%2e3%3a8080/admin",
            "http://192%2e168%2e0%2e1/admin",
        ):
            with pytest.raises(ValueError, match="SSRF blocked"):
                _is_ssrf_safe(url)

    def test_percent_encoded_public_host_is_still_allowed(self, monkeypatch):
        """Encoding a letter in a public name is the same host after decoding."""
        seen = []

        def fake_getaddrinfo(host, *args, **kwargs):
            seen.append(host)
            if host == "example.com":
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]
            raise socket.gaierror(socket.EAI_NONAME, "not found")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fake_getaddrinfo)
        assert _is_ssrf_safe("https://ex%61mple.com/a%2fb") is True
        assert seen == ["example.com"]

    def test_percent_encoded_loopback_cannot_be_read(self, local_server):
        """The guarded opener must not return a body from an encoded loopback URL."""
        port = local_server
        urls = [
            f"http://127%2e0%2e0%2e1:{port}/secret",
            f"http://127%2e0%2e0%2e1%3a{port}/secret",
            f"http://%30:{port}/secret",
        ]
        for url in urls:
            with urllib.request.urlopen(url, timeout=3) as response:
                assert response.read() == b"SECRET-LOCAL-DATA"
            with pytest.raises(ValueError, match="SSRF blocked"):
                urlopen_guarded(urllib.request.Request(url), timeout=3)

    @needs_dual_stack
    def test_guarded_open_cannot_read_loopback_via_bypass(self, local_server):
        port = local_server
        bypasses = [
            f"http://0:{port}/secret",
            f"http://[::ffff:127.0.0.1]:{port}/secret",
        ]
        for url in bypasses:
            with urllib.request.urlopen(url, timeout=3) as response:
                assert response.read() == b"SECRET-LOCAL-DATA"
            request = urllib.request.Request(url)
            with pytest.raises(ValueError, match="SSRF"):
                urlopen_guarded(request, timeout=3)


class TestRedirects:
    def test_redirect_to_loopback_bypass_is_blocked(self):
        handler = _GuardedRedirectHandler()
        request = urllib.request.Request("https://example.com/pixel.png")
        with pytest.raises(ValueError, match="SSRF"):
            handler.redirect_request(
                request, None, 302, "Found", {}, "http://[::ffff:127.0.0.1]/secret"
            )
        with pytest.raises(ValueError, match="SSRF blocked"):
            handler.redirect_request(
                request,
                None,
                302,
                "Found",
                {},
                "http://169%2e254%2e169%2e254%3a80/latest/meta-data/",
            )

    @pytest.mark.parametrize(
        "secret_host",
        [
            "127.0.0.1",
            pytest.param("[::ffff:127.0.0.1]", marks=needs_dual_stack),
        ],
    )
    def test_live_redirect_cannot_reach_loopback(self, monkeypatch, local_server, secret_host):
        """A public-looking URL that 302s to loopback must not be read."""
        secret_port = local_server

        class Redirect(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", f"http://{secret_host}:{secret_port}/secret")
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        redirector = HTTPServer(("127.0.0.1", 0), Redirect)
        redirect_thread = threading.Thread(target=redirector.serve_forever, daemon=True)
        redirect_thread.start()
        redirect_port = redirector.server_address[1]
        start = f"http://127.0.0.1:{redirect_port}/pixel.png"
        try:
            with urllib.request.urlopen(start, timeout=3) as response:
                assert response.read() == b"SECRET-LOCAL-DATA"

            real_check = _is_ssrf_safe

            def allow_redirector_only(url: str) -> bool:
                if url == start:
                    return True
                return real_check(url)

            monkeypatch.setattr("blackreach.ssrf._is_ssrf_safe", allow_redirector_only)
            # The redirector stands for a public server, so its peer passes too.
            monkeypatch.setattr("blackreach.ssrf.peer_is_refused", lambda peer: False)
            with pytest.raises(ValueError, match="SSRF"):
                urlopen_guarded(urllib.request.Request(start), timeout=3)
        finally:
            redirector.shutdown()

    def test_download_url_guard_blocks_redirect_target_and_allows_page_urls(self, monkeypatch):
        """Browser downloads report a final URL. Private targets must fail closed."""
        with pytest.raises(ValueError, match="SSRF"):
            assert_download_url_safe("http://127.0.0.1/secret")
        with pytest.raises(ValueError, match="SSRF"):
            assert_download_url_safe("http://169.254.169.254/latest/meta-data/")
        with pytest.raises(ValueError, match="SSRF"):
            assert_download_url_safe("")
        with pytest.raises(ValueError, match="SSRF"):
            assert_download_url_safe("file:///etc/passwd")
        assert_download_url_safe("blob:https://example.com/2f6c1e4a-1") is None
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0))
        ])
        assert_download_url_safe("https://example.com/paper.pdf") is None

    def test_route_probe_does_not_read_loopback_redirect(self, monkeypatch, local_server, tmp_path):
        """A public-looking HEAD must not follow a redirect onto this machine."""
        from blackreach.adaptive_browser import BrowserRouter

        secret_port = local_server
        hits = {"n": 0}
        original_get = _SecretHandler.do_GET

        def counting_get(self, *args, **kwargs):
            hits["n"] += 1
            return original_get(self, *args, **kwargs)

        monkeypatch.setattr(_SecretHandler, "do_GET", counting_get)

        class Redirect(BaseHTTPRequestHandler):
            def do_HEAD(self):
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{secret_port}/secret")
                self.end_headers()

            def do_GET(self):
                self.do_HEAD()

            def log_message(self, fmt, *args):
                return

        redirector = HTTPServer(("127.0.0.1", 0), Redirect)
        thread = threading.Thread(target=redirector.serve_forever, daemon=True)
        thread.start()
        start = f"http://127.0.0.1:{redirector.server_address[1]}/paper.pdf"
        real_check = _is_ssrf_safe

        def allow_redirector_only(url: str) -> bool:
            if url == start:
                return True
            return real_check(url)

        monkeypatch.setattr("blackreach.ssrf._is_ssrf_safe", allow_redirector_only)
        monkeypatch.setattr("blackreach.ssrf.peer_is_refused", lambda peer: False)
        try:
            router = BrowserRouter(cache_path=tmp_path / "route_cache.json")
            score, reasons = router._probe_headers(start)
            assert hits["n"] == 0
            assert score == 0.0
            assert reasons == ["probe-failed"]
        finally:
            redirector.shutdown()

    def test_redirect_to_public_host_is_allowed(self, monkeypatch):
        monkeypatch.setattr(
            "blackreach.ssrf.socket.getaddrinfo",
            lambda host, *a, **k: [
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))
            ],
        )
        handler = _GuardedRedirectHandler()
        request = urllib.request.Request("https://example.com/pixel.png")
        redirected = handler.redirect_request(
            request, None, 302, "Found", {}, "https://example.com/file.png"
        )
        assert redirected.full_url == "https://example.com/file.png"


class TestSmallerForms:
    @pytest.mark.parametrize("url", [
        "http://[::127.0.0.1]/", "http://[::7f00:1]/", "http://[::ffff:0:7f00:1]/", "http://[::ffff:0:10.0.0.5]/",
        "http://[fec0::1]/", "http://[feff::1]/", "http://[::169.254.169.254]/",
    ])
    def test_ipv6_forms_of_a_private_address_are_refused(self, url):
        with pytest.raises(ValueError, match="SSRF blocked"):
            _is_ssrf_safe(url)

    @pytest.mark.parametrize("url", ["http://[::8.8.8.8]/", "http://[::ffff:0:8.8.8.8]/"])
    def test_ipv6_forms_of_a_public_address_are_allowed(self, url):
        assert _is_ssrf_safe(url) is True

    @pytest.mark.parametrize("url", ["ftp://8.8.8.8/file", "gopher://8.8.8.8/", "ws://8.8.8.8/"])
    def test_an_address_that_is_not_http_is_refused(self, url):
        with pytest.raises(ValueError, match="only http: and https:"):
            _is_ssrf_safe(url)

    def test_redirect_to_ftp_is_not_followed(self, monkeypatch):
        class ToFtp(BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(302)
                self.send_header("Location", "ftp://8.8.8.8/file.txt")
                self.end_headers()

            def log_message(self, fmt, *args):
                return

        server = HTTPServer(("127.0.0.1", 0), ToFtp)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        start = f"http://127.0.0.1:{server.server_address[1]}/a"
        real_check = _is_ssrf_safe
        monkeypatch.setattr("blackreach.ssrf._is_ssrf_safe", lambda url: url == start or real_check(url))
        monkeypatch.setattr("blackreach.ssrf.peer_is_refused", lambda peer: False)
        opened = []
        monkeypatch.setattr(urllib.request.FTPHandler, "ftp_open", lambda _self, request: opened.append(request))
        try:
            with pytest.raises(ValueError, match="only http: and https:"):
                urlopen_guarded(urllib.request.Request(start), timeout=3)
        finally:
            server.shutdown()
        assert opened == []


class TestPrivateLanding:
    """The browser has already loaded the page. Only its address is judged."""

    @pytest.mark.parametrize("landed", [
        "http://127.0.0.1:8080/admin",
        "http://169.254.169.254/latest/meta-data/",
        "http://localhost/",
        "http://2130706433/",
    ])
    def test_private_page_reached_from_a_public_address_is_refused(self, landed):
        assert is_private_landing(landed, "https://8.8.8.8/start") is True

    def test_public_page_is_not_refused(self):
        assert is_private_landing("https://8.8.8.8/next", "https://1.1.1.1/start") is False

    @pytest.mark.parametrize("landed", ["about:blank", "chrome-error://chromewebdata/", "data:text/html,x"])
    def test_page_without_a_network_host_is_not_refused(self, landed):
        assert is_private_landing(landed, "https://8.8.8.8/start") is False

    @pytest.mark.parametrize("requested", ["http://127.0.0.1:9000/", "http://localhost:3000/", "http://0x7f.1/"])
    def test_caller_that_chose_a_private_address_may_stay_on_private_pages(self, requested):
        assert is_private_landing(requested + "next", requested) is False
        assert is_private_landing("http://127.0.0.1:9001/next", requested) is True

    def test_unresolvable_requested_name_does_not_count_as_private(self, monkeypatch):
        def no_record(*args, **kwargs):
            raise socket.gaierror("no record")

        monkeypatch.setattr(socket, "getaddrinfo", no_record)
        assert is_private_landing("http://169.254.169.254/", "https://rebind.example/") is True

    def test_landing_name_that_resolves_private_is_refused(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 0)),
        ])
        assert is_private_landing("https://intranet.example/", "https://8.8.8.8/") is True


class TestPrivateLandingFailsClosed:
    @pytest.mark.parametrize("landed", ["", "   ", None, 7, "127.0.0.1/admin"])
    def test_unknown_or_schemeless_location_is_refused(self, landed):
        assert is_private_landing(landed, "https://8.8.8.8/start") is True

    @pytest.mark.parametrize("requested", [None, 7, "not a url"])
    def test_unusable_requested_address_gives_no_exemption(self, requested):
        assert is_private_landing("http://127.0.0.1/", requested) is True

    def test_browser_peer_on_a_private_network_is_refused_when_dns_says_public(self, monkeypatch):
        monkeypatch.setattr(socket, "getaddrinfo", lambda *args, **kwargs: [
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 0)),
        ])
        assert is_private_landing("https://rebind.example/", "https://rebind.example/") is False
        assert is_private_landing(
            "https://rebind.example/", "https://rebind.example/", "127.0.0.1"
        ) is True
        assert is_private_landing("https://rebind.example/", "https://rebind.example/", "[::1]") is True
        assert is_private_landing("https://rebind.example/", "https://rebind.example/", "garbage") is True
        assert is_private_landing(
            "https://rebind.example/", "https://rebind.example/", "93.184.216.34"
        ) is False

    def test_message_names_only_the_host(self):
        from blackreach.exceptions import PrivateNetworkError

        message = str(PrivateNetworkError("http://user:pw@127.0.0.1:8080/a/SECRET?token=TOKEN#FRAG"))
        assert "http://127.0.0.1:8080" in message
        for part in ("user", "pw", "SECRET", "TOKEN", "FRAG"):
            assert part not in message

    @pytest.mark.parametrize("landed", [
        "localhost:8080/admin",
        "127.0.0.1:8080/admin",
        "http://[::1/admin",
        "http://8.8.8.8:notaport/",
        "javascript:alert(1)",
        "file:///etc/passwd",
    ])
    def test_ambiguous_or_malformed_location_is_refused(self, landed):
        assert is_private_landing(landed, "https://8.8.8.8/start") is True

    @pytest.mark.parametrize("landed", [
        "https:///missing-host",
        "http://",
        "http:///",
        "https://:8080/",
        "http://user@/",
    ])
    @pytest.mark.parametrize("requested", ["http://127.0.0.1/", "https://8.8.8.8/start"])
    def test_location_with_no_host_is_refused_even_for_a_private_request(self, landed, requested):
        assert is_private_landing(landed, requested) is True


class TestPrivateVisit:
    """What the agent asks before it opens an address that is not the caller's."""

    @pytest.mark.parametrize("start", ["https://8.8.8.8/", "", None, "about:blank"])
    @pytest.mark.parametrize("url", [
        "http://127.0.0.1:8080/admin", "http://localhost/", "http://[::1]/", "http://10.0.0.5/",
        "http://169.254.169.254/latest/meta-data/", "http://2130706433/", "http://127.0.0.1\\@8.8.8.8/",
    ])
    def test_private_address_is_refused_from_any_other_start(self, url, start):
        with pytest.raises(PrivateNetworkError, match="SSRF blocked.*only on the host and port"):
            refuse_private_visit(url, start)

    @pytest.mark.parametrize("start", ["http://localhost:3000/", "http://192.168.1.10/", "http://127.0.0.1/"])
    def test_private_start_address_allows_its_own_pages(self, start):
        refuse_private_visit(start + "admin", start)

    def test_public_address_is_allowed(self):
        refuse_private_visit("https://8.8.4.4/page", "https://8.8.8.8/")

    def test_name_that_does_not_resolve_is_refused_and_says_so(self, monkeypatch):
        def no_record(*args, **kwargs):
            raise socket.gaierror(-2, "Name or service not known")

        monkeypatch.setattr(socket, "getaddrinfo", no_record)
        with pytest.raises(PrivateNetworkError, match="cannot resolve nowhere.example") as refused:
            refuse_private_visit("https://nowhere.example/a?token=SECRET", "https://8.8.8.8/")
        assert "SECRET" not in str(refused.value) and refused.value.recoverable is True


def _names_on_loopback(monkeypatch):
    """The guard's lookup, which names no port, says public. The connection's says loopback."""
    def lookup(host, port, *args, **kwargs):
        address = "93.184.216.34" if port is None else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port or 0))]

    monkeypatch.setattr(socket, "getaddrinfo", lookup)


@pytest.fixture
def recording_server():
    """Notes the first bytes of each connection, and answers with a redirect or a body."""
    seen, sockets = [], []
    listener = socket.create_server(("127.0.0.1", 0))

    def serve():
        while True:
            try:
                connection, _ = listener.accept()
            except OSError:
                return
            sockets.append(connection)
            connection.settimeout(5)
            data = connection.recv(65536)
            seen.append(data)
            if data.startswith(b"GET /redirect"):
                connection.sendall(
                    b"HTTP/1.1 302 Found\r\nLocation: /secret\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
                )
            elif data:
                connection.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\nConnection: close\r\n\r\nSECRET")
            connection.close()

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    yield listener.getsockname()[1], seen
    listener.close()


class TestConnectedPeer:
    """The server a direct fetch connected to is judged, not only the name."""

    @pytest.fixture(autouse=True)
    def no_proxy(self, monkeypatch):
        for name in ("http_proxy", "https_proxy", "all_proxy", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY"):
            monkeypatch.delenv(name, raising=False)

    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_rebinding_name_gets_no_byte(self, monkeypatch, recording_server, scheme):
        port, seen = recording_server
        _names_on_loopback(monkeypatch)

        with pytest.raises(ValueError, match="SSRF blocked: rebind.example connected to non-public IP 127.0.0.1"):
            urlopen_guarded(urllib.request.Request(f"{scheme}://rebind.example:{port}/x"), timeout=3)

        # The connection opened and closed. Not even a TLS hello was sent.
        assert not any(seen)

    def test_server_is_judged_again_after_a_redirect(self, monkeypatch, recording_server):
        port, seen = recording_server
        _names_on_loopback(monkeypatch)
        verdicts = iter([False])  # The first server passes for a public one.
        monkeypatch.setattr("blackreach.ssrf.peer_is_refused", lambda peer: next(verdicts, True))

        with pytest.raises(ValueError, match="SSRF blocked"):
            urlopen_guarded(urllib.request.Request(f"http://rebind.example:{port}/redirect"), timeout=3)

        assert [data.split(b" ")[1] for data in seen if data] == [b"/redirect"]

    def test_public_server_is_read(self, monkeypatch, recording_server):
        port, _ = recording_server
        _names_on_loopback(monkeypatch)
        monkeypatch.setattr("blackreach.ssrf.peer_is_refused", lambda peer: False)
        with urlopen_guarded(urllib.request.Request(f"http://site.example:{port}/x"), timeout=3) as response:
            assert response.read() == b"SECRET"

    @pytest.mark.parametrize("scheme", ["http", "https"])
    def test_proxy_from_the_environment_is_not_judged_as_the_site(self, monkeypatch, recording_server, scheme):
        port, seen = recording_server
        _names_on_loopback(monkeypatch)
        monkeypatch.setenv(f"{scheme}_proxy", f"http://127.0.0.1:{port}")
        monkeypatch.setenv("no_proxy", "")
        request = urllib.request.Request(f"{scheme}://site.example/x")
        if scheme == "http":
            with urlopen_guarded(request, timeout=3) as response:
                assert response.read() == b"SECRET"
            assert seen[0].startswith(b"GET http://site.example/x")
        else:
            # The fake proxy opens no tunnel, so TLS cannot start. It was asked.
            with pytest.raises(OSError):
                urlopen_guarded(request, timeout=3)
            assert seen[0].startswith(b"CONNECT site.example:443")

    def test_tls_still_checks_the_name(self, monkeypatch, tmp_path):
        port, certificate = _tls_server(tmp_path, "right.example")
        monkeypatch.setenv("SSL_CERT_FILE", str(certificate))
        _names_on_loopback(monkeypatch)
        monkeypatch.setattr("blackreach.ssrf.peer_is_refused", lambda peer: False)

        with urlopen_guarded(urllib.request.Request(f"https://right.example:{port}/"), timeout=5) as response:
            assert response.read() == b"TLS"
        with pytest.raises(urllib.error.URLError, match="wrong.example"):
            urlopen_guarded(urllib.request.Request(f"https://wrong.example:{port}/"), timeout=5)


def _tls_server(tmp_path, name):
    """A local HTTPS server with its own certificate for ``name``."""
    x509 = pytest.importorskip("cryptography.x509")
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    certificate = (
        x509.CertificateBuilder().subject_name(subject).issuer_name(subject)
        .public_key(key.public_key()).serial_number(1)
        .not_valid_before(now - datetime.timedelta(days=1)).not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), critical=False)
        .sign(key, hashes.SHA256())
    )
    path = tmp_path / "server.pem"
    path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        + certificate.public_bytes(serialization.Encoding.PEM)
    )

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Length", "3")
            self.end_headers()
            self.wfile.write(b"TLS")

        def log_message(self, fmt, *args):
            return

    server = HTTPServer(("127.0.0.1", 0), Handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(path)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    server.handle_error = lambda *args: None  # The refused handshake is expected.
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server.server_address[1], path
