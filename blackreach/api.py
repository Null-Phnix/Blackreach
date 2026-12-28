"""
Blackreach API Interface (v3.4.0)

Provides a clean programmatic API for Blackreach:
- Simple high-level functions
- Async support
- Batch operations
- Progress callbacks
"""

import json
import logging
import os
import threading
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Dict, List, Optional

from blackreach.runtime_info import runtime_info

# Huginn/BlackCrawl is the shared scrape+search backend (localhost:7432).
HUGINN_URL = os.environ.get("HUGINN_URL", "http://127.0.0.1:7432")
logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from blackreach.llm import LLMConfig
    from blackreach.run_requirements import RunRequirements


def safe_browse_error(exc: Exception) -> str:
    """Expose actionable Blackreach errors without echoing arbitrary SDK payloads."""
    from blackreach.exceptions import BlackreachError
    from blackreach.logging import redact_log_text
    from blackreach.private_files import NotPrivateError
    # A place that is not private is named with the command that closes it: the text is Blackreach's own.
    if isinstance(exc, (BlackreachError, NotPrivateError)):
        return redact_log_text(str(exc))
    return f"Browse execution failed ({type(exc).__name__}); check configuration and the session log."


def _huginn_api_key() -> str:
    direct = os.environ.get("HUGINN_API_KEY", "").strip()
    if direct:
        return direct
    key_file = os.environ.get("HUGINN_API_KEY_FILE")
    if not key_file:
        return ""
    try:
        return Path(key_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Cannot read HUGINN_API_KEY_FILE {key_file}: {exc}") from exc


class _HuginnNoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Huginn key to another address."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _open_huginn(request: urllib.request.Request, timeout: float):
    """POST to Huginn without following redirects or using a system proxy.

    Huginn is local: a proxy must not see the query or the key, and a 302
    would turn the POST into a GET that still carries Authorization.
    """
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _HuginnNoRedirect)
    return opener.open(request, timeout=timeout)


def _clean_result_url(url: str) -> str:
    """Huginn's DDG-sourced results wrap the target in a redirect
    (//duckduckgo.com/l/?uddg=<encoded>). Unwrap it to the real URL."""
    if not url:
        return url
    if url.startswith("//"):
        url = "https:" + url
    if "\\" in url:
        return ""
    try:
        parsed = urllib.parse.urlparse(url)
    except ValueError:
        return ""
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
    ):
        return ""
    hostname = (parsed.hostname or "").rstrip(".").lower()
    is_duckduckgo = hostname == "duckduckgo.com" or hostname.endswith(".duckduckgo.com")
    if is_duckduckgo and parsed.path.startswith("/l/"):
        uddg = urllib.parse.parse_qs(parsed.query).get("uddg")
        if uddg:
            target = uddg[0]
            try:
                parsed_target = urllib.parse.urlparse(target)
            except ValueError:
                return ""
            if (
                "\\" not in target
                and parsed_target.scheme in {"http", "https"}
                and parsed_target.hostname
                and parsed_target.username is None
                and parsed_target.password is None
            ):
                return target
            return ""
    return url


@dataclass
class BrowseResult:
    """Result from a browse operation."""
    success: bool
    goal: str
    downloads: List[str] = field(default_factory=list)
    pages_visited: int = 0
    steps_taken: int = 0
    errors: List[str] = field(default_factory=list)
    session_id: Optional[int] = None
    metadata: Dict = field(default_factory=dict)
    result: str = ""  # The agent's final extracted text/answer
    status: str = ""
    stop_reason: str = ""
    resumable: bool = False
    paused: bool = False
    actions_taken: int = 0
    actions_count_estimated: bool = False
    failures: int = 0

    def __post_init__(self):
        if not self.status:
            self.status = "success" if self.success else "error" if self.errors else "stopped"

    def outcome(self) -> Dict[str, Any]:
        """Run outcome, separate from HTTP transport/job completion."""
        return {name: getattr(self, name) for name in (
            "status", "stop_reason", "resumable", "paused", "actions_taken",
            "actions_count_estimated", "failures",
        )}


@dataclass
class SearchResult:
    """Result from a search operation."""
    query: str
    results: List[Dict] = field(default_factory=list)
    source: str = ""
    total_found: int = 0


@dataclass
class DownloadResult:
    """Result from a download operation."""
    success: bool
    url: str
    filename: str = ""
    path: str = ""
    size: int = 0
    error: Optional[str] = None
    verified: bool = False
    sha256: Optional[str] = None
    task_success: bool = False


@dataclass
class ApiConfig:
    """Configuration for the API."""
    download_dir: Path = field(default_factory=lambda: Path("./downloads"))
    headless: bool = False
    max_steps: int = 50
    browser_type: str = "chromium"
    verbose: bool = False
    llm_config: Optional["LLMConfig"] = None
    memory_db: Path = field(default_factory=lambda: Path("./memory.db"))
    # See AgentConfig.local_starts.
    local_starts: Optional[frozenset] = None


class BlackreachAPI:
    """High-level API for Blackreach."""

    def __init__(self, config: Optional[ApiConfig] = None):
        self.config = config or ApiConfig()
        self._agent = None
        self._initialized = False
        self._in_context = False
        self._context_result: Optional[BrowseResult] = None
        self._operation_lock = threading.Lock()

    def _get_agent(self):
        """Get or create the agent instance."""
        if self._agent is None:
            from blackreach.agent import Agent, AgentConfig
            from blackreach.config import config_manager
            from blackreach.llm import LLMConfig

            agent_config = AgentConfig(
                download_dir=self.config.download_dir,
                headless=self.config.headless,
                max_steps=self.config.max_steps,
                browser_type=self.config.browser_type,
                memory_db=self.config.memory_db,
                local_starts=self.config.local_starts,
            )

            # Explicit API settings win, then the saved CLI provider settings.
            # Preserve the historical DeepSeek environment shortcut only while
            # the saved default is Ollama; never replace a selected cloud provider.
            llm_config = self.config.llm_config
            if llm_config is None:
                cfg = config_manager.load()
                provider = cfg.default_provider
                provider_cfg = getattr(cfg, provider)
                deepseek_key = os.environ.get("DEEPSEEK_API_KEY") if provider == "ollama" else None
                if deepseek_key:
                    llm_config = LLMConfig(
                        provider="openai", model=os.environ.get("DEEPSEEK_MODEL", "deepseek-chat"),
                        api_key=deepseek_key, api_base="https://api.deepseek.com", api_mode="chat",
                        **{name: value for name, value in provider_cfg.llm_settings().items() if name != "api_mode"},
                    )
                else:
                    llm_config = LLMConfig(
                        provider=provider, model=provider_cfg.default_model,
                        api_key=config_manager.get_api_key(provider) if provider != "ollama" else None,
                        api_base=provider_cfg.base_url or None, **provider_cfg.llm_settings(),
                    )

            self._agent = Agent(
                agent_config=agent_config,
                llm_config=llm_config,
            )
            self._initialized = True

        return self._agent

    def browse(
        self,
        goal: str,
        start_url: Optional[str] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
        *,
        requirements: Optional["RunRequirements | dict"] = None,
    ) -> BrowseResult:
        """
        Browse the web to accomplish a goal.

        Args:
            goal: Natural language description of what to do
            start_url: Optional starting URL
            on_progress: Optional callback (step, max_steps, status)
            requirements: Immutable completion criteria or their JSON representation

        Returns:
            BrowseResult with outcome
        """
        from blackreach.run_requirements import RunRequirements

        options = {}
        if requirements is not None:
            try:
                if not isinstance(requirements, RunRequirements):
                    requirements = RunRequirements.from_dict(requirements)
                requirements.resolve(goal)
            except ValueError as exc:
                return self._failure("invalid_request", str(exc), goal)
            options["requirements"] = requirements
        return self._execute(
            lambda agent: agent.run(goal, quiet=not self.config.verbose, start_url=start_url, **options),
            goal=goal, on_progress=on_progress,
        )

    def resume(
        self,
        session_id: int,
        *,
        max_steps: Optional[int] = None,
        expected_checkpoint_id: Optional[str] = None,
        on_progress: Optional[Callable[[int, int, str], None]] = None,
    ) -> BrowseResult:
        """Continue a saved task using its original goal and a cumulative decision budget."""
        if type(session_id) is not int or session_id <= 0 or (
            max_steps is not None and (type(max_steps) is not int or max_steps <= 0)
        ) or (expected_checkpoint_id is not None and (
            not isinstance(expected_checkpoint_id, str) or not expected_checkpoint_id
        )):
            return self._failure("invalid_request", "Provide a positive session ID and total budget, and a valid checkpoint ID.")
        return self._execute(
            lambda agent: agent.resume(
                session_id, quiet=not self.config.verbose, max_steps=max_steps,
                expected_checkpoint_id=expected_checkpoint_id,
            ),
            session_id=session_id, on_progress=on_progress,
        )

    def _remember_result(self, result: BrowseResult) -> BrowseResult:
        """Keep only the current context's last outcome until resources have closed."""
        if self._in_context:
            self._context_result = result
        return result

    def _failure(self, reason: str, error: str, goal: str = "", session_id: Optional[int] = None) -> BrowseResult:
        failure = BrowseResult(
            success=False, goal=goal, errors=[error], status="error",
            stop_reason=reason, session_id=session_id, failures=1,
        )
        failure.metadata = {**failure.outcome(), "runtime": runtime_info()}
        return self._remember_result(failure)

    def _execute(self, operation, *, goal="", session_id=None, on_progress=None) -> BrowseResult:
        """One client owns one mutable agent, even when two sessions are unrelated."""
        if not self._operation_lock.acquire(blocking=False):
            blocked = BrowseResult(
                success=False, goal=goal, session_id=session_id, status="error",
                stop_reason="client_busy", failures=1,
                errors=["This API client is busy. Use a separate client for parallel runs."],
            )
            blocked.metadata = {**blocked.outcome(), "runtime": runtime_info()}
            return blocked
        try:
            return self._execute_owned(operation, goal=goal, session_id=session_id, on_progress=on_progress)
        finally:
            self._operation_lock.release()

    def _execute_owned(self, operation, *, goal, session_id, on_progress) -> BrowseResult:
        """Use the same outcome and callback boundary for fresh and continued runs."""
        from blackreach.exceptions import SessionNotFoundError

        agent, previous_callback, previous_settings = None, None, None
        try:
            agent = self._get_agent()
            previous_callback = agent.callbacks.on_step
            # The engine mutates both fields while running and checkpointing.
            # A reused API must start the next operation with its own defaults.
            config = getattr(agent, "config", None)
            if config is not None:
                previous_settings = config.max_steps, config.start_url
            if on_progress:
                agent.callbacks.on_step = lambda step, max_s, phase, detail: on_progress(step, max_s, phase)
            result = self._browse_result(operation(agent), goal, session_id)
            return self._remember_result(result)
        except SessionNotFoundError as exc:
            return self._failure("state_load_failed", safe_browse_error(exc), goal, session_id)
        except Exception as exc:
            reason = "startup_error" if agent is None else "permanent_error"
            return self._failure(reason, safe_browse_error(exc), goal, session_id)
        finally:
            if previous_settings is not None:
                config.max_steps, config.start_url = previous_settings
            if agent is not None and on_progress:
                agent.callbacks.on_step = previous_callback

    @staticmethod
    def _browse_result(result: Dict[str, Any], goal: str, session_id: Optional[int]) -> BrowseResult:
        from blackreach.logging import redact_log_text

        errors = [redact_log_text(str(error)) for error in result.get("errors", [])]
        if result.get("error"):
            error = redact_log_text(str(result["error"]))
            if error not in errors:
                errors.append(error)
        status = result.get("status") or (
            "success" if result.get("success") else "paused" if result.get("paused") else "error" if errors else "stopped"
        )
        outcome = {
            "status": status, "stop_reason": result.get("stop_reason") or "unspecified",
            "resumable": bool(result.get("resumable", result.get("paused", False))),
            "paused": bool(result.get("paused", False)),
            "actions_taken": result.get("actions_taken", 0),
            "actions_count_estimated": bool(result.get("actions_count_estimated", False)),
            "failures": result.get("failures", len(errors)),
        }
        return BrowseResult(
            success=bool(result.get("success", False)) and status == "success",
            goal=goal if session_id is None else result.get("goal", ""),
            downloads=result.get("downloads", []),
            pages_visited=result.get("pages_visited", 0),
            steps_taken=result.get("steps_taken", 0),
            session_id=result.get("session_id", session_id),
            result=result.get("result") or "",
            errors=errors,
            metadata={
                **outcome, "download_hashes": result.get("download_hashes", {}),
                "runtime": result.get("runtime") or runtime_info(),
                "checkpoint_id": result.get("checkpoint_id") if outcome["resumable"] else None,
                "sources": result.get("sources", []),
                "requirements": result.get("requirements"),
                "completion_plan": result.get("completion_plan"),
                "unmatched_names": result.get("unmatched_names", []),
            },
            **outcome,
        )

    def download(
        self,
        what: str,
        count: int = 1,
        quality: str = "best",
        *,
        expected_type: Optional[str] = None,
        sha256: Optional[str] = None,
    ) -> List[DownloadResult]:
        """
        Download files matching a description.

        Args:
            what: Description of what to download (e.g., "Python ebooks")
            count: Number of items to download
            quality: Quality preference ("best", "any")
            expected_type: Optional required file format
            sha256: Optional trusted digest for a one-file request

        Returns:
            List of DownloadResult
        """
        from blackreach.run_requirements import RunRequirements
        from blackreach.verify_receipt import verify_receipt

        try:
            criteria = RunRequirements(minimum_files=count, expected_type=expected_type, sha256=sha256)
            if criteria.minimum_files is None:
                raise ValueError("count must be a positive integer")
        except ValueError as exc:
            return [DownloadResult(success=False, url="", error=str(exc))]

        goal = f"Download {count} {what}"
        if quality == "best":
            goal += " (prefer high quality)"

        options = {}
        if count > 1 or expected_type is not None or sha256 is not None:
            options["requirements"] = criteria
        result = self.browse(goal, **options)
        # The caller gets a list, so a close error cannot be reported through
        # this internal BrowseResult.
        self._context_result = None

        if not result.downloads:
            error = "; ".join(result.errors) if result.errors else "No files were downloaded"
            return [DownloadResult(success=False, url="", error=error)]

        if "download_hashes" in result.metadata or options:
            # Pin the caller's contract even when an older engine returned a
            # weaker receipt. A valid individual file can belong to a partial run.
            metadata = dict(result.metadata)
            if options:
                metadata["requirements"] = criteria.to_dict()
            evidence = verify_receipt({
                "success": result.success, "status": result.status,
                "downloads": result.downloads, "metadata": metadata,
            }, self.config.download_dir)
            if not evidence["files"] or set(evidence["issues"]) - {"invalid_files"}:
                return [DownloadResult(success=False, url="", error="Download receipt could not be verified")]
            complete = (
                result.success and result.status == "success"
                and evidence["integrity"] == "verified"
                and evidence["distinct_verified"] >= count
                and evidence["minimum_met"] is not False
            )
            items = []
            for item in evidence["files"]:
                valid = item["verdict"] in ("verified", "duplicate_bytes")
                name = result.downloads[item["index"] - 1] if "filename" in item else ""
                items.append(DownloadResult(
                    success=valid, url="", filename=name,
                    path=str(self.config.download_dir / name) if name else "",
                    size=item.get("bytes", 0), sha256=item.get("sha256"),
                    verified=valid, task_success=complete,
                    error=None if valid else f"File verification failed ({item['verdict']})",
                ))
            return items

        # Legacy adapters may only provide a path. Preserve the historical
        # per-file availability check without claiming verified task success.
        downloads = []
        for recorded in result.downloads:
            path = Path(recorded)
            # The agent records basenames. The file lives in the download
            # directory, not the process working directory.
            if not path.is_absolute():
                path = self.config.download_dir / path
            try:
                size = path.stat().st_size if path.is_file() else None
            except OSError:
                size = None
            if size is None:
                downloads.append(DownloadResult(
                    success=False,
                    url="",
                    filename=path.name,
                    path=str(path),
                    error="Downloaded file is not on disk",
                ))
                continue
            downloads.append(DownloadResult(
                success=True,
                url="",  # URL not tracked in current implementation
                filename=path.name,
                path=str(path),
                size=size,
            ))

        return downloads

    def search(
        self,
        query: str,
        source: str = "starsearch",
        max_results: int = 10
    ) -> SearchResult:
        """
        Keyless web search through Huginn, the suite's shared web-data plane.
        Huginn routes the request through StarSearch; Blackreach talks directly
        to StarSearch only as a local availability fallback.

        Args:
            query: Search query
            source: label kept for API compatibility (unused)
            max_results: Maximum results to return

        Raises:
            SearchUnavailableError: If neither Huginn nor StarSearch could search.
                An empty result list means a search ran and found nothing.
        """
        from blackreach.exceptions import SearchUnavailableError

        huginn_failure = None
        # Primary: centralize search policy, result normalization, and future
        # engine fallback in Huginn instead of maintaining two competing paths.
        try:
            headers = {"Content-Type": "application/json"}
            api_key = _huginn_api_key()
            if api_key:
                headers["Authorization"] = f"Bearer {api_key}"
            req = urllib.request.Request(
                f"{HUGINN_URL}/v1/seek",
                data=json.dumps({
                    "query": query,
                    "search_options": {"limit": max_results},
                    "scrape_results": False,
                }).encode(),
                headers=headers,
                method="POST",
            )
            with _open_huginn(req, timeout=45) as resp:
                payload = json.loads(resp.read().decode())
            if payload.get("success") is False:
                raise RuntimeError(f"Huginn reported {payload.get('error_code') or 'a failed search'}")
            results = []
            for item in (payload.get("data") or []):
                meta = item.get("metadata") or {}
                results.append({
                    "title": meta.get("title") or item.get("title") or "",
                    "url": _clean_result_url(meta.get("url") or item.get("url") or ""),
                    "description": (
                        meta.get("description")
                        or meta.get("snippet")
                        or item.get("summary")
                        or ""
                    ),
                })
            if results:
                return SearchResult(
                    query=query,
                    results=results[:max_results],
                    source="huginn-starsearch",
                    total_found=len(results[:max_results]),
                )
        except Exception as exc:
            huginn_failure = type(exc).__name__
            logger.warning("Huginn search unavailable; using direct StarSearch: %s", exc)

        try:
            from blackreach.starsearch_search import search as _starsearch_bing
            rows = _starsearch_bing(query, limit=max_results)
            return SearchResult(
                query=query,
                results=rows,
                source="starsearch-bing",
                total_found=len(rows),
            )
        except SearchUnavailableError as exc:
            if huginn_failure:
                raise SearchUnavailableError(
                    f"Web search is unavailable. Huginn failed ({huginn_failure}). {exc}"
                ) from exc
            # Huginn did search, and found nothing.
            return SearchResult(
                query=query, results=[], source="huginn-starsearch", total_found=0
            )

    def get_page(self, url: str) -> Dict:
        """
        Get page content at a URL.

        Args:
            url: URL to fetch

        Returns:
            Dict with the requested url, the page title, its visible text, its
            links as {text, href} and its images as {src, alt}. Addresses are
            whole and absolute. challenge names the bot check when the page
            looks like one instead of the page asked for, else it is None.

        Raises:
            ValueError: If URL targets internal/private networks (SSRF protection)
            BrowserError: If the browser cannot start, or the page shows no
                text, links or images. A failed load or read raises the
                browser's own error.
        """
        # P0-SEC: SSRF protection - validate URL before fetching.
        # The browser follows redirects, so the document it lands on is checked
        # again before any of that document is read or returned.
        from blackreach.browser import _is_ssrf_safe
        from blackreach.exceptions import BrowserNotReadyError
        _is_ssrf_safe(url)  # Raises ValueError if unsafe

        # Page access takes over the browser from any earlier browse operation.
        self._context_result = None
        agent = self._get_agent()

        # Playwright's goto does not start the browser itself.
        if not agent.ensure_browser():
            raise BrowserNotReadyError("The browser could not start.")

        agent.hand.goto(url)
        final_url = agent.hand.get_url()
        try:
            if not isinstance(final_url, str) or not final_url.strip():
                raise ValueError("SSRF blocked: navigation produced no URL")
            _is_ssrf_safe(final_url)
        except ValueError:
            _abandon_loaded_document(agent.hand)
            raise

        from blackreach.dom_walker import read_page_content
        challenge = agent.detector.detect_challenge(agent.hand.get_html())
        content = read_page_content(agent.hand.page)
        title = agent.hand.get_title()
        # A script can move the page after the check above, so judge it again
        # before the caller gets what was read.
        agent.hand.refuse_private_landing()

        return {
            "url": url,
            "title": title,
            "text": content["text"],
            "links": content["links"],
            "images": content["images"],
            "challenge": challenge.details if challenge.detected else None,
        }

    def close(self):
        """Close the API and release resources."""
        agent, self._agent = self._agent, None
        self._initialized = False
        if agent is not None:
            try:
                if agent.hand:
                    agent.hand.sleep()
            finally:
                agent.persistent_memory.close()

    def __enter__(self):
        """Retain the latest typed outcome only while the context is active."""
        self._in_context = True
        self._context_result = None
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Preserve a caller exception or a completed answer if final cleanup fails."""
        result = self._context_result
        self._context_result = None
        self._in_context = False
        try:
            self.close()
        except Exception as exc:
            if exc_type is not None:
                logger.warning("API cleanup also failed (%s)", type(exc).__name__)
                return
            if result is None:
                raise
            # Agent._finish_run may have already reported this browser failure.
            if result.status == "error" and result.stop_reason == "cleanup_failed":
                return
            result.success = False
            if result.status != "error":
                result.stop_reason = "cleanup_failed"
            result.status = "error"
            result.errors.append("Failed to close Blackreach API resources.")
            result.failures += 1
            result.metadata.update(result.outcome())


# Convenience functions

def browse(goal: str, **kwargs) -> BrowseResult:
    """Quick browse function."""
    with BlackreachAPI() as api:
        return api.browse(goal, **kwargs)


def resume(session_id: int, **kwargs) -> BrowseResult:
    """Continue a saved run in the default local database."""
    with BlackreachAPI() as api:
        return api.resume(session_id, **kwargs)


def download(what: str, count: int = 1, **kwargs) -> List[DownloadResult]:
    """Quick download function."""
    with BlackreachAPI() as api:
        return api.download(what, count, **kwargs)


def search(query: str, **kwargs) -> SearchResult:
    """Quick search function."""
    with BlackreachAPI() as api:
        return api.search(query, **kwargs)


def _abandon_loaded_document(hand: Any) -> None:
    """Drop a document that failed the post-navigation SSRF check.

    ``goto`` has already followed the redirect, so the private response is the
    current page. Leaving it there would let a later read of this browser
    return the body ``get_page`` just refused to.
    """
    page = getattr(hand, "page", None)
    goto = getattr(page, "goto", None)
    if not callable(goto):
        return
    try:
        goto("about:blank", wait_until="commit")
    except Exception:
        logger.debug("Could not leave the blocked document", exc_info=True)


def get_page(url: str) -> Dict:
    """Quick page fetch function."""
    with BlackreachAPI() as api:
        return api.get_page(url)


# Batch operations

class BatchProcessor:
    """Process multiple goals in batch."""

    def __init__(self, config: Optional[ApiConfig] = None):
        self.config = config or ApiConfig()
        self.results: List[BrowseResult] = []

    def add(self, goal: str) -> int:
        """Add a goal to the batch. Returns index."""
        # Goals are processed immediately in current implementation
        # Future: queue for parallel processing
        return len(self.results)

    def run_all(
        self,
        goals: List[str],
        on_complete: Optional[Callable[[int, BrowseResult], None]] = None
    ) -> List[BrowseResult]:
        """
        Run all goals sequentially.

        Args:
            goals: List of goals to accomplish
            on_complete: Callback when each goal completes

        Returns:
            List of results
        """
        results = []

        with BlackreachAPI(self.config) as api:
            for i, goal in enumerate(goals):
                result = api.browse(goal)
                results.append(result)

                if on_complete:
                    on_complete(i, result)

        self.results = results
        return results

    def get_summary(self) -> Dict:
        """Get summary of batch results."""
        total = len(self.results)
        successful = sum(1 for r in self.results if r.success)
        total_downloads = sum(len(r.downloads) for r in self.results)

        return {
            "total_goals": total,
            "successful": successful,
            "failed": total - successful,
            "total_downloads": total_downloads,
            "success_rate": successful / total if total > 0 else 0
        }
