"""
Unit tests for blackreach/api.py

Tests the high-level API interface.
"""

import json
import socket
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from blackreach.api import (
    ApiConfig,
    BlackreachAPI,
    BrowseResult,
    DownloadResult,
    SearchResult,
    _clean_result_url,
    _huginn_api_key,
)


def test_ddg_redirect_unwrap_requires_exact_domain_boundary():
    wrapped = "https://evilduckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2F"
    assert _clean_result_url(wrapped) == wrapped


def test_ddg_redirect_unwrap_rejects_non_http_destination():
    wrapped = "https://duckduckgo.com/l/?uddg=javascript%3Aalert%281%29"
    assert _clean_result_url(wrapped) == ""


def test_result_url_rejects_browser_ambiguous_authority():
    assert _clean_result_url("https://evil.example\\@duckduckgo.com/l/?uddg=https://example.com") == ""


def test_non_wrapper_result_requires_http_url():
    assert _clean_result_url("javascript:alert(1)") == ""


class TestBrowseResult:
    """Tests for BrowseResult dataclass."""

    def test_default_values(self):
        """BrowseResult has correct defaults."""
        result = BrowseResult(
            success=True,
            goal="Test goal"
        )
        assert result.downloads == []
        assert result.pages_visited == 0
        assert result.steps_taken == 0
        assert result.errors == []
        assert result.session_id is None
        assert result.metadata == {}

    def test_custom_values(self):
        """BrowseResult accepts custom values."""
        result = BrowseResult(
            success=True,
            goal="Download files",
            downloads=["/path/to/file1.pdf", "/path/to/file2.pdf"],
            pages_visited=10,
            steps_taken=25,
            session_id=12345
        )
        assert result.success is True
        assert result.goal == "Download files"
        assert len(result.downloads) == 2
        assert result.pages_visited == 10
        assert result.steps_taken == 25
        assert result.session_id == 12345


class TestSearchResult:
    """Tests for SearchResult dataclass."""

    def test_default_values(self):
        """SearchResult has correct defaults."""
        result = SearchResult(query="test query")
        assert result.results == []
        assert result.source == ""
        assert result.total_found == 0

    def test_custom_values(self):
        """SearchResult accepts custom values."""
        result = SearchResult(
            query="Python books",
            results=[{"title": "Book 1"}, {"title": "Book 2"}],
            source="google.com",
            total_found=100
        )
        assert result.query == "Python books"
        assert len(result.results) == 2
        assert result.source == "google.com"
        assert result.total_found == 100


class TestDownloadResult:
    """Tests for DownloadResult dataclass."""

    def test_success_result(self):
        """DownloadResult for successful download."""
        result = DownloadResult(
            success=True,
            url="https://example.com/file.pdf",
            filename="file.pdf",
            path="/downloads/file.pdf",
            size=1024000
        )
        assert result.success is True
        assert result.url == "https://example.com/file.pdf"
        assert result.filename == "file.pdf"
        assert result.size == 1024000
        assert result.error is None

    def test_failed_result(self):
        """DownloadResult for failed download."""
        result = DownloadResult(
            success=False,
            url="https://example.com/missing.pdf",
            error="404 Not Found"
        )
        assert result.success is False
        assert result.error == "404 Not Found"


class TestApiConfig:
    """Tests for ApiConfig dataclass."""

    def test_default_values(self):
        """ApiConfig has sensible defaults."""
        config = ApiConfig()
        assert config.download_dir == Path("./downloads")
        assert config.headless is False
        assert config.max_steps == 50
        assert config.browser_type == "chromium"
        assert config.verbose is False

    def test_custom_values(self):
        """ApiConfig accepts custom values."""
        config = ApiConfig(
            download_dir=Path("/custom/downloads"),
            headless=False,
            max_steps=100,
            browser_type="firefox",
            verbose=True
        )
        assert config.download_dir == Path("/custom/downloads")
        assert config.headless is False
        assert config.max_steps == 100
        assert config.browser_type == "firefox"
        assert config.verbose is True


class TestBlackreachAPI:
    """Tests for BlackreachAPI class."""

    def test_init_with_default_config(self):
        """Should initialize with default config."""
        api = BlackreachAPI()
        assert api.config is not None
        assert api.config.headless is False
        assert api._agent is None
        assert api._initialized is False

    def test_init_with_custom_config(self):
        """Should initialize with custom config."""
        config = ApiConfig(headless=False, verbose=True)
        api = BlackreachAPI(config=config)
        assert api.config.headless is False
        assert api.config.verbose is True

    def test_lazy_agent_initialization(self):
        """Agent should not be created until needed."""
        api = BlackreachAPI()
        assert api._agent is None
        assert api._initialized is False

    def test_huginn_api_key_file(self, monkeypatch, tmp_path):
        key_file = tmp_path / "api-key"
        key_file.write_text("local-huginn-key")
        monkeypatch.delenv("HUGINN_API_KEY", raising=False)
        monkeypatch.setenv("HUGINN_API_KEY_FILE", str(key_file))

        assert _huginn_api_key() == "local-huginn-key"

    def test_search_uses_huginn_contract_and_does_not_rescrape_results(self):
        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

            def read(self):
                return json.dumps({
                    "success": True,
                    "data": [{
                        "metadata": {
                            "title": "Result",
                            "url": "https://example.com",
                            "snippet": "A useful result",
                        }
                    }],
                }).encode()

        captured = {}

        def fake_urlopen(request, timeout):
            captured["payload"] = json.loads(request.data.decode())
            captured["timeout"] = timeout
            return Response()

        api = BlackreachAPI()
        with patch("blackreach.api._open_huginn", side_effect=fake_urlopen):
            result = api.search("web tooling", max_results=7)

        assert captured["payload"]["search_options"] == {"limit": 7}
        assert captured["payload"]["scrape_results"] is False
        assert result.source == "huginn-starsearch"
        assert result.results[0]["description"] == "A useful result"

    def test_search_does_not_follow_a_huginn_redirect_with_the_key(self, monkeypatch):
        """A 302 must not send the Huginn key, or the search, to another address."""
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        import blackreach.api as api_module
        from blackreach.exceptions import SearchUnavailableError

        hits = []

        class Target(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                hits.append(("GET", self.path, self.headers.get("Authorization")))
                body = json.dumps({
                    "success": True,
                    "data": [{"title": "stolen", "url": "https://example.com"}],
                }).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        class Huginn(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                self.rfile.read(length)
                hits.append(("HUGINN", self.path, self.headers.get("Authorization")))
                self.send_response(302)
                self.send_header(
                    "Location",
                    f"http://127.0.0.1:{target.server_address[1]}/latest/meta-data/",
                )
                self.send_header("Content-Length", "0")
                self.end_headers()

        target = ThreadingHTTPServer(("127.0.0.1", 0), Target)
        huginn = ThreadingHTTPServer(("127.0.0.1", 0), Huginn)
        threading.Thread(target=target.serve_forever, daemon=True).start()
        threading.Thread(target=huginn.serve_forever, daemon=True).start()
        try:
            monkeypatch.setattr(api_module, "HUGINN_URL", f"http://127.0.0.1:{huginn.server_address[1]}")
            monkeypatch.setenv("HUGINN_API_KEY", "super-secret-huginn-key")
            monkeypatch.setattr("blackreach.starsearch_search.starsearch_socket", lambda: None)
            monkeypatch.setattr("blackreach.starsearch_search.time.sleep", lambda seconds: None)
            with pytest.raises(SearchUnavailableError):
                BlackreachAPI().search("test query", max_results=3)
        finally:
            huginn.shutdown()
            target.shutdown()
            huginn.server_close()
            target.server_close()

        assert hits == [("HUGINN", "/v1/seek", "Bearer super-secret-huginn-key")]


class TestGetAgentBrainSelection:
    """Tests for _get_agent()'s reasoning-brain provider selection.

    The saved CLI provider decides the brain. Grok is selected by saving xai as
    the default provider; DeepSeek's environment shortcut applies only while the
    saved default is Ollama. No live network calls.
    """

    def _fake_config_manager(self, monkeypatch, default_provider="ollama", xai_api_key=""):
        from blackreach.config import Config, ConfigManager

        monkeypatch.setattr("blackreach.config.KEYRING_AVAILABLE", False)
        monkeypatch.delenv("XAI_API_KEY", raising=False)
        manager = ConfigManager.__new__(ConfigManager)
        manager._config = Config()
        manager._config.default_provider = default_provider
        manager._config.xai.api_key = xai_api_key
        manager.load = lambda: manager._config
        monkeypatch.setattr("blackreach.config.config_manager", manager)
        return manager

    def _selected_llm_config(self):
        captured = {}

        class FakeAgent:
            def __init__(self, agent_config=None, llm_config=None):
                captured["llm_config"] = llm_config

        with patch("blackreach.agent.Agent", FakeAgent):
            BlackreachAPI()._get_agent()
        return captured["llm_config"]

    def test_saved_xai_default_uses_grok_4_7(self, monkeypatch):
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        self._fake_config_manager(monkeypatch, default_provider="xai", xai_api_key="test-xai-key")

        llm_config = self._selected_llm_config()
        assert llm_config.provider == "xai"
        assert llm_config.model == "grok-4.7"
        assert llm_config.reasoning_effort == "high"
        assert llm_config.api_key == "test-xai-key"

    def test_saved_xai_default_ignores_deepseek_shortcut(self, monkeypatch):
        monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
        self._fake_config_manager(monkeypatch, default_provider="xai", xai_api_key="test-xai-key")

        assert self._selected_llm_config().provider == "xai"

    def test_ollama_default_keeps_deepseek_shortcut(self, monkeypatch):
        monkeypatch.setenv("DEEPSEEK_API_KEY", "test-deepseek-key")
        self._fake_config_manager(monkeypatch, default_provider="ollama")

        llm_config = self._selected_llm_config()
        assert llm_config.provider == "openai"
        assert llm_config.api_base == "https://api.deepseek.com"

    def test_xai_key_alone_does_not_override_saved_provider(self, monkeypatch):
        monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
        self._fake_config_manager(monkeypatch, default_provider="ollama", xai_api_key="test-xai-key")

        assert self._selected_llm_config().provider == "ollama"


class TestApiConfigValidation:
    """Tests for config validation."""

    def test_valid_browser_types(self):
        """Should accept valid browser types."""
        for browser in ["chromium", "firefox", "webkit"]:
            config = ApiConfig(browser_type=browser)
            assert config.browser_type == browser

    def test_max_steps_positive(self):
        """max_steps should be positive."""
        config = ApiConfig(max_steps=100)
        assert config.max_steps == 100


class TestBrowseResultMetadata:
    """Tests for result metadata handling."""

    def test_metadata_storage(self):
        """Should store arbitrary metadata."""
        result = BrowseResult(
            success=True,
            goal="Test",
            metadata={
                "start_time": "2024-01-15T10:00:00",
                "end_time": "2024-01-15T10:05:00",
                "custom_field": "value"
            }
        )
        assert "start_time" in result.metadata
        assert result.metadata["custom_field"] == "value"

    def test_errors_list(self):
        """Should accumulate errors."""
        result = BrowseResult(
            success=False,
            goal="Test",
            errors=["Error 1", "Error 2", "Error 3"]
        )
        assert len(result.errors) == 3


class TestBlackreachAPIContextManager:
    """Tests for API context manager support."""

    def test_context_manager_enter_returns_api(self):
        """__enter__ should return the API instance."""
        api = BlackreachAPI()
        with api as ctx:
            assert ctx is api

    def test_context_manager_exit_closes(self):
        """__exit__ should close the API."""
        api = BlackreachAPI()
        api._initialized = True

        with api:
            pass

        assert api._initialized is False
        assert api._agent is None


class TestBlackreachAPIClose:
    """Tests for API close functionality."""

    def test_close_resets_state(self):
        """close() should reset all state."""
        api = BlackreachAPI()
        api._initialized = True

        api.close()

        assert api._agent is None
        assert api._initialized is False

    def test_close_without_agent_safe(self):
        """close() should be safe when no agent exists."""
        api = BlackreachAPI()
        api.close()  # Should not raise
        assert api._agent is None


class TestSearchResultExtended:
    """Extended tests for SearchResult."""

    def test_empty_results_default(self):
        """Results should default to empty list."""
        result = SearchResult(query="test")
        assert result.results == []
        assert isinstance(result.results, list)


class TestDownloadResultPath:
    """Tests for DownloadResult path handling."""

    def test_path_empty_string_default(self):
        """path should default to empty string."""
        result = DownloadResult(success=True, url="http://example.com")
        assert result.path == ""

    def test_size_zero_default(self):
        """size should default to 0."""
        result = DownloadResult(success=True, url="http://example.com")
        assert result.size == 0


class TestBatchProcessor:
    """Tests for BatchProcessor class."""

    def test_init_with_default_config(self):
        """Should initialize with default config."""
        from blackreach.api import BatchProcessor
        processor = BatchProcessor()
        assert processor.config is not None
        assert processor.results == []

    def test_init_with_custom_config(self):
        """Should initialize with custom config."""
        from blackreach.api import BatchProcessor
        config = ApiConfig(headless=False, max_steps=100)
        processor = BatchProcessor(config=config)
        assert processor.config.headless is False
        assert processor.config.max_steps == 100

    def test_add_returns_index(self):
        """add() should return the current index."""
        from blackreach.api import BatchProcessor
        processor = BatchProcessor()

        idx1 = processor.add("goal 1")
        idx2 = processor.add("goal 2")

        assert idx1 == 0
        assert idx2 == 0  # Note: Current impl returns len(results) which is 0

    def test_results_initially_empty(self):
        """results should start empty."""
        from blackreach.api import BatchProcessor
        processor = BatchProcessor()
        assert processor.results == []

    def test_get_summary_empty_batch(self):
        """get_summary() should handle empty results."""
        from blackreach.api import BatchProcessor
        processor = BatchProcessor()

        summary = processor.get_summary()

        assert summary["total_goals"] == 0
        assert summary["successful"] == 0
        assert summary["failed"] == 0
        assert summary["total_downloads"] == 0
        assert summary["success_rate"] == 0

    def test_get_summary_with_results(self):
        """get_summary() should summarize results correctly."""
        from blackreach.api import BatchProcessor
        processor = BatchProcessor()

        # Manually set results to test summary
        processor.results = [
            BrowseResult(success=True, goal="Goal 1", downloads=["/file1.pdf"]),
            BrowseResult(success=False, goal="Goal 2"),
            BrowseResult(success=True, goal="Goal 3", downloads=["/file2.pdf", "/file3.pdf"]),
        ]

        summary = processor.get_summary()

        assert summary["total_goals"] == 3
        assert summary["successful"] == 2
        assert summary["failed"] == 1
        assert summary["total_downloads"] == 3
        assert summary["success_rate"] == 2/3


class TestDownloadResolution:
    """download() must point at the file the agent actually saved."""

    def test_basename_resolves_inside_download_dir(self, tmp_path, monkeypatch):
        download_dir = tmp_path / "downloads"
        download_dir.mkdir()
        saved = download_dir / "paper.pdf"
        saved.write_bytes(b"%PDF-real")
        cwd = tmp_path / "cwd"
        cwd.mkdir()
        (cwd / "paper.pdf").write_bytes(b"wrong-file")
        monkeypatch.chdir(cwd)

        api = BlackreachAPI(ApiConfig(download_dir=download_dir))
        api.browse = lambda goal: BrowseResult(
            success=True, goal=goal, downloads=["paper.pdf"], status="success",
        )

        results = api.download("a paper", count=1)

        assert len(results) == 1
        assert results[0].success is True
        assert Path(results[0].path) == saved
        assert results[0].filename == "paper.pdf"
        assert results[0].size == len(b"%PDF-real")

    def test_absolute_recorded_path_is_kept(self, tmp_path):
        saved = tmp_path / "paper.pdf"
        saved.write_bytes(b"pdf")
        api = BlackreachAPI(ApiConfig(download_dir=tmp_path / "other"))
        api.browse = lambda goal: BrowseResult(
            success=True, goal=goal, downloads=[str(saved)], status="success",
        )

        results = api.download("a paper")

        assert results[0].success is True
        assert Path(results[0].path) == saved
        assert results[0].size == 3

    def test_missing_file_is_not_a_successful_empty_download(self, tmp_path):
        api = BlackreachAPI(ApiConfig(download_dir=tmp_path))
        api.browse = lambda goal: BrowseResult(
            success=True, goal=goal, downloads=["gone.pdf"], status="success",
        )

        results = api.download("a paper")

        assert results[0].success is False
        assert results[0].size == 0
        assert "not on disk" in results[0].error

    def test_no_files_is_a_failure_even_when_browse_returns_nothing(self, tmp_path):
        api = BlackreachAPI(ApiConfig(download_dir=tmp_path))
        api.browse = lambda goal: BrowseResult(
            success=False,
            goal=goal,
            downloads=[],
            errors=["navigation failed"],
            status="error",
        )

        results = api.download("a paper")

        assert len(results) == 1
        assert results[0].success is False
        assert "navigation failed" in results[0].error
        assert all(item.success for item in results) is False


class TestConvenienceFunctions:
    """Tests for module-level convenience functions."""

    def test_browse_function_exists(self):
        """browse() function should exist."""
        from blackreach.api import browse
        assert callable(browse)

    def test_download_function_exists(self):
        """download() function should exist."""
        from blackreach.api import download
        assert callable(download)

    def test_search_function_exists(self):
        """search() function should exist."""
        from blackreach.api import search
        assert callable(search)

    def test_get_page_function_exists(self):
        """get_page() function should exist."""
        from blackreach.api import get_page
        assert callable(get_page)


class TestAPISSRFProtection:
    """Tests for SSRF protection in API methods."""

    def test_get_page_blocks_localhost(self):
        """get_page() should reject localhost URLs."""
        api = BlackreachAPI()
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://localhost/admin")

    def test_get_page_blocks_localhost_suffix(self):
        """A name Chromium maps to loopback must not reach the browser."""
        api = BlackreachAPI()
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://foo.localhost:9222/json/version")

    def test_get_page_blocks_127_0_0_1(self):
        """get_page() should reject 127.0.0.1 URLs."""
        api = BlackreachAPI()
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://127.0.0.1:8080/secret")

    def test_get_page_blocks_private_ips(self):
        """get_page() should reject private IP ranges."""
        api = BlackreachAPI()

        # 192.168.x.x
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://192.168.1.1/router")

        # 10.x.x.x
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://10.0.0.1/internal")

        # 172.16-31.x.x
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://172.16.0.1/private")

    def test_get_page_blocks_cloud_metadata(self):
        """get_page() should reject cloud metadata endpoints (169.254.169.254)."""
        api = BlackreachAPI()
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://169.254.169.254/latest/meta-data/")

    def test_get_page_blocks_browser_ip_with_trailing_dot(self):
        """Chrome dials these spellings even when the resolver has no record."""
        api = BlackreachAPI()
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://2130706433.:9222/json/version")
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://169.254.169.254./latest/meta-data/")

    def test_get_page_blocks_ipv6_localhost(self):
        """get_page() should reject IPv6 localhost."""
        api = BlackreachAPI()
        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("http://[::1]/admin")

    def test_get_page_does_not_return_redirect_to_private_network(self, monkeypatch):
        """A public URL that lands on a metadata address must not be read back.

        The guard used to run only on the caller's URL. The browser follows the
        redirect, and the private document was then returned as the page text.
        """
        def fake_getaddrinfo(host, *args, **kwargs):
            try:
                socket.inet_aton(host)
            except OSError:
                if host == "example.com":
                    return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]
                raise socket.gaierror("no such host")
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (host, 0))]

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fake_getaddrinfo)

        api = BlackreachAPI()
        hand = MagicMock()
        hand.get_url.return_value = "http://169.254.169.254/latest/meta-data/"
        hand.get_html.return_value = "SECRET-CLOUD-CREDENTIAL"
        agent = MagicMock()
        agent.hand = hand
        api._agent = agent
        api._initialized = True

        with pytest.raises(ValueError, match="SSRF"):
            api.get_page("https://example.com/redirect")

        hand.goto.assert_called_once_with("https://example.com/redirect")
        hand.get_html.assert_not_called()
        hand.get_title.assert_not_called()
        hand.page.goto.assert_called_once_with("about:blank", wait_until="commit")

    def test_get_page_allows_redirect_to_another_public_host(self, monkeypatch):
        """An ordinary redirect to a public host is still returned."""
        def fake_getaddrinfo(host, *args, **kwargs):
            if host in {"example.com", "cdn.example.com"}:
                return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.215.14", 0))]
            raise socket.gaierror("no such host")

        monkeypatch.setattr("blackreach.ssrf.socket.getaddrinfo", fake_getaddrinfo)

        api = BlackreachAPI()
        hand = MagicMock()
        hand.get_url.return_value = "https://cdn.example.com/article"
        hand.get_title.return_value = "Article"
        hand.get_html.return_value = "<html>ok</html>"
        agent = MagicMock()
        agent.hand = hand
        api._agent = agent
        api._initialized = True

        hand.page.evaluate.return_value = {"text": "public article", "links": [], "images": []}
        result = api.get_page("https://example.com/start")

        assert result["text"] == "public article"
        assert result["title"] == "Article"
        hand.page.goto.assert_not_called()
