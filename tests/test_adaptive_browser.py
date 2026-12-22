"""Tests for the adaptive browser router and bulk fetcher."""

import io
import socket
import threading
import time
import urllib.request

import pytest

from blackreach.adaptive_browser import (
    BrowserMode,
    BrowserRouter,
    _require_web_url,
    get_router,
    scan_url,
)
from blackreach.exceptions import NavigationError

real_urlopen = urllib.request.urlopen


@pytest.fixture(autouse=True)
def controlled_router(tmp_path, monkeypatch):
    """Exercise routing against deterministic responses instead of today's remote sites."""
    router = BrowserRouter(cache_path=tmp_path / "test-router.json")
    monkeypatch.setattr(get_router, "_instance", router, raising=False)

    def respond(request, **_):
        response = io.BytesIO(b"")
        response.status = 403 if request.host == "www.amazon.com" else 200
        response.headers = {}
        return response

    monkeypatch.setattr("blackreach.adaptive_browser.urlopen_guarded", respond)


class TestBrowserRouterInit:
    def test_router_creates_cache_dir(self, tmp_path):
        cache = tmp_path / "route_cache.json"
        BrowserRouter(cache_path=cache)
        assert cache.parent.exists()

    def test_singleton_router(self):
        r1 = get_router()
        r2 = get_router()
        assert r1 is r2


class TestStaticReputations:
    def test_known_light_domain(self):
        plan = scan_url("https://en.wikipedia.org/wiki/Artificial_intelligence")
        assert plan.mode == BrowserMode.LIGHTWEIGHT
        assert any("light-domain" in r for r in plan.reasons)

    def test_known_hard_domain(self):
        plan = scan_url("https://www.amazon.com")
        assert plan.mode == BrowserMode.FULL_STEALTH
        assert plan.confidence >= 0.5

    def test_api_endpoint_is_light(self):
        plan = scan_url("https://api.github.com/users/octocat")
        assert plan.mode == BrowserMode.LIGHTWEIGHT

    def test_auth_path_is_suspicious(self):
        plan = scan_url("https://example.com/login")
        # Auth path adds +0.3, but example.com has no probe response
        # so it lands at edge of lightweight/headless boundary
        assert plan.mode in (BrowserMode.LIGHTWEIGHT, BrowserMode.HEADLESS)
        assert any("auth-path" in r for r in plan.reasons)


class TestCaching:
    def test_cache_hit(self, tmp_path):
        cache = tmp_path / "route_cache.json"
        router = BrowserRouter(cache_path=cache, ttl_seconds=3600)
        plan1 = router.plan_for("https://example.com/foo")
        plan2 = router.plan_for("https://example.com/foo")
        assert plan1.mode == plan2.mode
        # Should have written cache
        assert cache.exists()

    def test_force_refresh_bypasses_cache(self, tmp_path):
        cache = tmp_path / "route_cache.json"
        router = BrowserRouter(cache_path=cache, ttl_seconds=3600)
        router.plan_for("https://example.com/bar")
        # Force refresh should still work (no assert needed, just no crash)
        router.plan_for("https://example.com/bar", force_refresh=True)


class TestScoreBoundaries:
    def test_score_ranges(self):
        router = BrowserRouter()
        # Very lightweight should be near 0 confidence
        assert router._mode_from_score(-0.5) == BrowserMode.LIGHTWEIGHT
        # Medium should be headless
        assert router._mode_from_score(0.5) == BrowserMode.HEADLESS
        # High should be full stealth
        assert router._mode_from_score(0.9) == BrowserMode.FULL_STEALTH

    def test_confidence_is_between_0_and_1(self):
        plan = scan_url("https://github.com")
        assert 0.0 <= plan.confidence <= 1.0

    def test_cost_estimates(self):
        router = BrowserRouter()
        assert router._estimate_cost(BrowserMode.LIGHTWEIGHT) < router._estimate_cost(BrowserMode.HEADLESS)
        assert router._estimate_cost(BrowserMode.HEADLESS) < router._estimate_cost(BrowserMode.FULL_STEALTH)


class TestNonWebUrls:
    def test_file_and_javascript_urls_are_rejected(self):
        with pytest.raises(NavigationError, match="Only http and https"):
            _require_web_url("file:///etc/passwd")
        with pytest.raises(NavigationError, match="Only http and https"):
            _require_web_url("javascript:alert(1)")
        _require_web_url("https://example.com/paper.pdf")

    def test_header_probe_does_not_read_local_files(self, tmp_path, monkeypatch):
        """file:// used to be opened by urllib during the route probe."""
        def refuse_open(*args, **kwargs):
            raise AssertionError(f"probe opened {args!r}")

        monkeypatch.setattr(urllib.request, "urlopen", refuse_open)
        router = BrowserRouter(cache_path=tmp_path / "route_cache.json")
        score, reasons = router._probe_headers("file:///etc/passwd")
        assert score == 0.5
        assert reasons == ["unsupported-scheme"]


class TestBulkFetcherImport:
    def test_fetch_result_exists(self):
        from blackreach.bulk_fetcher import FetchResult
        r = FetchResult(url="https://example.com", status=200, html="<html></html>")
        assert r.ok

    def test_fetch_result_text_content(self):
        from blackreach.bulk_fetcher import FetchResult
        r = FetchResult(url="https://example.com", status=200, html="<html><body>Hello</body></html>")
        text = r.text_content()
        assert "Hello" in text

    def test_fetch_result_extract_title(self):
        from blackreach.bulk_fetcher import FetchResult
        r = FetchResult(url="https://example.com", status=200, html="<html><head><title>Foo</title></head></html>")
        assert r.extract_title() == "Foo"


class TestRobotsLimits:
    """A site's robots.txt cannot hold the router or fill its memory."""

    @pytest.fixture
    def slow_site(self, monkeypatch):
        """Serve ``start`` at once, then one byte every 20 ms until the client leaves."""
        listener = socket.create_server(("127.0.0.1", 0))
        address = f"http://127.0.0.1:{listener.getsockname()[1]}/robots.txt"
        monkeypatch.setattr(
            "blackreach.adaptive_browser.urlopen_guarded",
            lambda request, timeout: real_urlopen(address, timeout=timeout),
        )

        def serve(start):
            def answer():
                connection, _ = listener.accept()
                with connection:
                    try:
                        connection.sendall(start)
                        for _ in range(500):
                            connection.sendall(b"a")
                            time.sleep(0.02)
                    except OSError:
                        pass  # The client left, which is what the tests want.

            threading.Thread(target=answer, daemon=True).start()

        yield serve
        listener.close()

    @pytest.mark.parametrize("start,reasons", [
        (b"HTTP/1.0 200 OK\r\n\r\nCrawl-delay: 5\n", ["robots-crawl-delay"]),
        (b"HTTP/1.0 200 OK\r\nX-Slow-Header: ", []),
    ])
    def test_the_time_limit_covers_the_whole_read(self, slow_site, monkeypatch, start, reasons):
        monkeypatch.setattr("blackreach.adaptive_browser._ROBOTS_TIMEOUT_S", 0.3)
        slow_site(start)
        began = time.monotonic()
        assert get_router()._check_robots("example.test")[1] == reasons
        assert time.monotonic() - began < 3

    def test_no_more_than_the_size_limit_is_read(self, monkeypatch):
        endless = io.BytesIO(b"#" * 2_000_000)
        monkeypatch.setattr("blackreach.adaptive_browser.urlopen_guarded", lambda *_, **__: endless)
        endless.close = lambda: None
        get_router()._check_robots("example.test")
        assert endless.tell() == 512 * 1024
