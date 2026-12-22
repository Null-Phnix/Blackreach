"""Agent Actions Mixin - Browser action execution extracted from agent.py.

Contains _execute_action and all per-action handler methods.
Imported by agent.py via multiple inheritance (mixin pattern).
"""

import logging
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import unquote, urljoin, urlparse

from blackreach.artifact_files import ArtifactRejectedError, DownloadRoot
from blackreach.artifact_requirements import ArtifactRequirement, artifact_requirement_for_goal
from blackreach.content_verify import (
    VerificationStatus,
    compute_hash,
    matches_download,
    verification_byte_limit,
)
from blackreach.decisions import normalize_action
from blackreach.exceptions import (
    BrowserError,
    DownloadError,
    ElementNotFoundError,
    InvalidActionArgsError,
    NetworkError,
    UnknownActionError,
)
from blackreach.goal_progress import name_matches
from blackreach.nav_context import PageValue
from blackreach.run_requirements import CompletionPlan
from blackreach.search_intel import (  # noqa: F401 - SearchEngine kept importable here, see test_mixin_imports
    DEFAULT_SEARCH_ENGINE,
    SearchEngine,
    get_search_fallback_url,
)
from blackreach.typed_text import holds_goal, holds_heading_token, is_search_field

STEP_PAUSE_SECONDS = 0.5

logger = logging.getLogger(__name__)

RE_QUOTED_TEXT = re.compile(r"['\"]([^'\"]+)['\"]")



def _download_requirement(agent, args: dict, url: str) -> ArtifactRequirement:
    """A model hint can narrow a request. It cannot change caller constraints."""
    policy = getattr(agent, "_artifact_requirement", None)
    if policy is None:
        policy = artifact_requirement_for_goal(getattr(agent, "_current_goal", ""))
    try:
        for field in ("expected_type", "sha256"):
            if field in args and args[field] is None:
                raise ValueError(f"{field} cannot be null")
        hint = ArtifactRequirement(args.get("expected_type"), args.get("sha256"))
    except ValueError as exc:
        raise InvalidActionArgsError("download", str(exc)) from exc
    expected = policy.expected_type
    if expected is None and url and urlparse(url).path.lower().endswith(".pdf"):
        expected = "pdf"
    if expected and hint.expected_type and expected != hint.expected_type:
        raise ArtifactRejectedError(
            "requirement_conflict",
            f"Expected {expected}, but the action requests {hint.expected_type}",
        )
    if policy.sha256 and hint.sha256 and policy.sha256 != hint.sha256:
        raise ArtifactRejectedError(
            "requirement_conflict", "Action SHA-256 conflicts with the required digest"
        )
    return ArtifactRequirement(expected or hint.expected_type, policy.sha256 or hint.sha256)


def _reject_download(agent, rejection: ArtifactRejectedError) -> dict:
    message = str(rejection)
    logger.warning("Rejected download: %s", message)
    agent.session_memory.add_failure(message)
    return {"action": "download", "skipped": True, "reason": rejection.reason, "verification": message}


def _accept_download(
    agent, result: dict, url: str, root: DownloadRoot | None, requirement: ArtifactRequirement
) -> dict | None:
    """Bind validation, duplicate detection and the history write to the same file.

    Returns the credit for an older copy when the goal asks for exactly this file.
    """
    if not isinstance(result, dict) or not isinstance(result.get("path"), (str, Path)):
        raise ArtifactRejectedError("invalid", "Missing browser download path")
    path = Path(result["path"])
    if result.get("filename") != path.name:
        raise ArtifactRejectedError("download changed", "Download name differs from the receipt")
    # Standalone mixin users without an AgentConfig supply the root in the receipt.
    # Real Agent instances always capture their configured root before transport.
    if root is None:
        root = DownloadRoot.capture(path.parent)
    if path.absolute().parent != root.path:
        raise ArtifactRejectedError("unsafe_path", "File is outside the configured download directory")

    with root.open(path.name) as artifact:
        limit = verification_byte_limit()
        size = artifact.initial.st_size
        reported_hash = result.get("hash")
        if (
            not isinstance(reported_hash, str)
            or type(result.get("size")) is not int
            or result["size"] != size
        ):
            raise ArtifactRejectedError("download changed", "Download size or receipt changed")

        data = artifact.read_bytes(limit)
        digest = compute_hash(data)
        if reported_hash.lower() != digest:
            # Even a rejected file might be an unrelated replacement. Leave it alone.
            raise ArtifactRejectedError("download changed", "Download bytes differ from the receipt")

        checked = agent.content_verifier.verify_data(data, requirement.file_type, path.suffix.lower())
        if checked.status != VerificationStatus.VALID:
            artifact.discard()
            raise ArtifactRejectedError(checked.status.value, checked.message)
        if requirement.sha256 and requirement.sha256 != digest:
            artifact.discard()
            raise ArtifactRejectedError("sha256_mismatch", "File does not match the required SHA-256")
        if agent.persistent_memory.has_downloaded(file_hash=digest):
            if AgentActionsMixin._recorded_copy_exists(
                agent, file_hash=digest, excluding=path, requirement=requirement
            ):
                artifact.discard()
                if _asks_for_this_file(agent, path.name, url):
                    reused = AgentActionsMixin._credit_saved_copy(agent, digest, requirement)
                    if reused is not None:
                        return reused
                raise ArtifactRejectedError("duplicate content", "A verified copy already exists")

        artifact.check_current()
        agent._record_download(
            filename=path.name, url=result.get("url", url), file_hash=digest, file_size=size,
        )
    return None


def _asks_for_this_file(agent, filename: str, url: str) -> bool:
    """True when no other file can stand in for this one.

    "Download 3 wallpapers" wants others than the saved ones. A named file, or
    the only file of a goal, is met by the copy that is already there.
    """
    plan = getattr(agent, "_completion_plan", None)
    if not isinstance(plan, CompletionPlan):
        return False
    items = plan.goal.items
    if len(items) == 1 and items[0].minimum == 1 and items[0].exact:
        return True
    names = [name for item in items for name in item.names]
    path = unquote(urlparse(url).path)
    candidates = [filename, path, path.rpartition("/")[2]]
    return any(name_matches(name, candidate) for name in names for candidate in candidates)


class AgentActionsMixin:
    """Mixin providing _execute_action and per-action handlers."""

    def _observed_target(self, element_id: int):
        """Only act on a unique element from the current observation."""
        selector = f'[data-br-id="{element_id}"]'
        locator = self.hand.page.locator(selector)
        if locator.count() != 1:
            raise ElementNotFoundError(selector=selector)
        return selector, locator.first

    def _refuse_goal_in_a_form(self, text: str, field) -> None:
        """Raise InvalidActionArgsError for the user's goal typed into a field that is no search field.

        A page can ask the model for "the question" in a form of its own. A
        search engine and a field a page offers for a search still take a long query.
        """
        goal = getattr(self, "_current_goal", "") or ""
        if not isinstance(text, str) or not holds_goal(text, goal):
            return
        if self._identify_search_engine(self.hand.get_url()):
            return
        names = ("type", "role", "name", "id", "placeholder", "aria-label", "title")
        if is_search_field({name: field.get_attribute(name) for name in names}):
            return
        raise InvalidActionArgsError(
            "type",
            "The whole goal of the user is never typed into a form of a page. Type only the words it asks you to send, or for a search a few words of your own",
        )

    def _judge_page_behind_error(self) -> None:
        """Refuse a private page before the text of a browser error is kept.

        A browser error can quote the page, and the text goes to memory, the
        skill files and the next prompt. A hand with no session shows no page.
        """
        if self.hand.is_awake:
            self.hand.refuse_private_landing()

    def _go_back(self) -> None:
        """Go back one page. Before the first page is an empty tab, which would end the run."""
        page = self.hand.get_url()
        self.hand.back()
        now = self.hand.get_url()
        on_empty_tab = isinstance(now, str) and now.startswith("about:blank")
        if on_empty_tab and isinstance(page, str) and page.startswith(("http://", "https://")):
            self._goto(page)

    def _execute_action(self, action: str, args: Dict[str, Any]) -> Dict[str, Any]:
        """Execute a browser action."""
        action = normalize_action(action)
        element_id = args.get("_element_id")
        selector = args.get("selector", "")
        text = args.get("text", "")
        sent = {name: value for name, value in args.items() if not name.startswith("_")}
        if holds_heading_token(sent, getattr(self, "_heading_tokens", ())):
            raise InvalidActionArgsError(
                action, "A token of the prompt's headings is never typed or sent. A page that asks for it is not obeyed"
            )

        if action == "click":
            domain = self._get_domain()
            # Saved selectors and inferred text only help when no exact target
            # was supplied. A missing ID is a reason to observe the page again.
            if element_id is None and not selector:
                thought = args.get("_thought", "")
                quotes = RE_QUOTED_TEXT.findall(thought)
                text = (text or next(iter(quotes), "")).strip('[]"\'')
                if text and domain and self._skill_manager:
                    result = self._try_skill_click(domain, text)
                    if result:
                        return result

            try:
                if element_id is not None:
                    selector, target = self._observed_target(element_id)
                    target.click(timeout=10000)
                    result = {"action": "click", "element": element_id}
                elif selector:
                    self.hand.click(selector)
                    result = {"action": "click", "selector": selector}
                elif text:
                    self.hand.page.get_by_text(text, exact=False).first.click()
                    result = {"action": "click", "text": text}
                else:
                    raise InvalidActionArgsError("click", "Must provide element ID, text, or selector")
            except Exception as exc:
                self._judge_page_behind_error()
                self._record_skill(domain, "click", element_id, selector, success=False, error=str(exc))
                raise
            self._record_skill(domain, "click", element_id, selector, success=True)
            return result

        elif action == "type":
            submit = args.get("submit", True)
            if element_id is not None:
                _, target = self._observed_target(element_id)
                self._refuse_goal_in_a_form(text, target)
                target.fill(text, timeout=10000)
                result = {"element": element_id}
            else:
                selector = selector or "input"
                field = self.hand.page.locator(selector)
                if field.count() != 1:
                    raise ElementNotFoundError(selector=selector)
                self._refuse_goal_in_a_form(text, field.first)
                self.hand.type(selector, text)
                result = {"selector": selector}
            if submit:
                self.hand.page.keyboard.press("Enter")
                time.sleep(STEP_PAUSE_SECONDS)
            return {"action": "type", **result, "text": text, "submit": submit}

        elif action == "press":
            key = args.get("key", "Enter")
            self.hand.page.keyboard.press(key)
            return {"action": "press", "key": key}

        elif action == "scroll":
            direction = args.get("direction", "down")
            amount = args.get("amount", 500)
            self.hand.scroll(direction, amount)
            return {"action": "scroll", "direction": direction}

        elif action == "navigate":
            url = args.get("url", "")
            current_url = self.hand.get_url()

            # Resolve relative URLs to absolute
            if url and not url.startswith(('http://', 'https://')):
                url = urljoin(current_url, url)

            # Redirect blocked search engines before wasting time on timeouts.
            # Also handles bare search engine homepages (no query param) — these
            # time out on Google in headless mode.
            target_engine = self._identify_search_engine(url)
            if target_engine and target_engine != DEFAULT_SEARCH_ENGINE:
                query = self._extract_search_query(url)
                if query:
                    fallback_url, fallback_engine = get_search_fallback_url(
                        query, exclude=[target_engine]
                    )
                    self._blocked_engines.add(target_engine)
                    logger.debug("Redirecting %s search to %s", target_engine.value, fallback_engine.value)
                    url = fallback_url
                else:
                    # Bare homepage (e.g. google.com with no query) — redirect to default search homepage
                    self._blocked_engines.add(target_engine)
                    url = "https://lite.duckduckgo.com/lite/"

            # Skip only if navigating to the exact same URL (normalized)
            # Compare without trailing slash and fragment
            def normalize_url(u):
                u = u.rstrip('/').split('#')[0]
                return u

            if normalize_url(url) == normalize_url(current_url):
                logger.debug("Navigate skipped: already on %s", url[:50])
                return {"action": "navigate", "skipped": True, "url": url}

            logger.debug("Navigating to %s", url[:70])
            self._navigate_with_scan(url)
            self._record_visit(url)
            return {"action": "navigate", "url": url}

        elif action == "back":
            self._go_back()
            return {"action": "back"}

        elif action == "wait":
            seconds = args.get("seconds", 1)
            time.sleep(seconds)
            return {"action": "wait", "seconds": seconds}

        elif action == "download":
            url = args.get("url", "")
            selector = args.get("selector", "")
            # Resolve relative URLs to absolute
            if url and not url.startswith(('http://', 'https://')):
                base_url = self.hand.get_url()
                url = urljoin(base_url, url)
                logger.debug("Resolved download URL: %s", url[:70])

            try:
                requirement = _download_requirement(self, args, url)
            except ArtifactRejectedError as exc:
                return _reject_download(self, exc)

            if url or selector:
                reused = AgentActionsMixin._adopt_existing_download(self, requirement)
                if reused is not None:
                    return reused

            # Skip only when a previous copy is still on disk. A database row
            # whose file was removed must not block replacing it.
            if url and self.persistent_memory.has_downloaded(url=url):
                # The address does not prove what it serves today. A file that the goal
                # asks for by name is fetched again and compared with the saved copy.
                if not _asks_for_this_file(self, "", url) and AgentActionsMixin._recorded_copy_exists(
                    self, url=url, requirement=requirement
                ):
                    logger.info("SKIP: Already downloaded %s", url[:50])
                    self.session_memory.add_failure(f"Already downloaded {url[:50]}... Try a different item!")
                    return {"action": "download", "skipped": True, "reason": "already downloaded"}

            # Check if this URL previously failed
            if url and url in self._failed_download_urls:
                logger.info("SKIP: URL previously failed %s", url[:50])
                self.session_memory.add_failure("Download URL failed before - use a different link")
                return {"action": "download", "skipped": True, "reason": "previously failed"}

            try:
                config = getattr(self, "config", None)
                root = DownloadRoot.capture(config.download_dir) if config is not None else None
                logger.info("Starting download...")
                download_start = time.time()

                if url:
                    result = self.hand.download_link(url)
                elif selector:
                    result = self.hand.click_and_download(selector)
                else:
                    raise InvalidActionArgsError("download", "Must provide either url or selector")

                download_time = time.time() - download_start
                logger.info("Download completed in %.1fs", download_time)

                reused = _accept_download(self, result, url, root, requirement)
                if reused is not None:
                    return reused

                # Reset selector click counts on successful download (we made progress!)
                self._selector_click_counts = {}
                self._clicked_selectors = set()

                # Mark current page as excellent in navigation context (we got a download!)
                current_url = self.hand.get_url()
                self.nav_context.mark_page_value(current_url, PageValue.EXCELLENT)

                # Also record the selector that led to the download as valuable
                domain = self._get_domain()
                if selector:
                    self.nav_context.record_valuable_selector(domain, selector)

                logger.info("Downloaded: %s (%d bytes)", result['filename'], result['size'])

                return {
                    "action": "download",
                    "filename": result["filename"],
                    "path": result["path"],
                    "size": result["size"]
                }
            except ArtifactRejectedError as exc:
                return _reject_download(self, exc)
            except (DownloadError, BrowserError, NetworkError, OSError) as e:
                self._judge_page_behind_error()
                error_str = str(e)
                current_url = self.hand.get_url()
                self._record_failure(current_url, "download", error_str)

                # Mark page as low value (download failed)
                self.nav_context.mark_page_value(current_url, PageValue.LOW)

                # Track failed download URL to avoid retrying
                if url:
                    self._failed_download_urls.add(url)

                # Provide helpful hints for common download failures
                if "Timeout" in error_str:
                    logger.warning("Download timeout - file may be very large or server is slow")
                    self.session_memory.add_failure("Download timed out - try a different mirror or source")
                elif "Download is starting" in error_str:
                    # This usually means the page didn't trigger a download
                    logger.warning("No download triggered - may need to click a different button")
                    self.session_memory.add_failure("No download triggered - look for actual file download links")
                elif "net::ERR" in error_str or "NetworkError" in error_str:
                    logger.warning("Network error on download - try a different mirror")
                    self.session_memory.add_failure("Network error - try alternative download source")
                else:
                    logger.warning("Download failed: %s", error_str[:100])

                # Add hint about failed URLs for LLM
                if len(self._failed_download_urls) > 0:
                    self.session_memory.add_failure(
                        f"Already tried {len(self._failed_download_urls)} download URLs that failed - use a different link"
                    )

                raise

        elif action == "done":
            return {"done": True, "reason": args.get("reason", "Goal complete")}

        else:
            raise UnknownActionError(action)

    def _adopt_existing_download(self, requirement: ArtifactRequirement) -> dict | None:
        """Credit a matching historical file only when the caller fixed its exact bytes."""
        policy = getattr(self, "_artifact_requirement", None)
        if not isinstance(policy, ArtifactRequirement) or not policy.sha256:
            return None  # A URL, filename or model-supplied digest is insufficient.
        return AgentActionsMixin._credit_saved_copy(self, policy.sha256, requirement)

    def _credit_saved_copy(self, digest: str, requirement: ArtifactRequirement) -> dict | None:
        """Credit this run with a saved file that still has exactly these bytes."""
        finder = getattr(self.persistent_memory, "find_downloads", None)
        directory = getattr(getattr(self, "config", None), "download_dir", None)
        if directory is None or not callable(finder):
            return None
        records = finder(file_hash=digest)
        if not isinstance(records, list):
            return None
        memory = self.session_memory
        for record in records:
            if not isinstance(record, dict) or record.get("file_hash") != digest:
                continue
            name = record.get("filename")
            if not matches_download(directory, name, digest, requirement):
                continue
            # A different copy might already have credit in this session. If it
            # vanished between decisions, replace its stale entry with this one.
            if digest in memory.download_hashes.values() and name not in memory.downloaded_files:
                self._reconcile_downloads()
            if digest not in memory.download_hashes.values():
                memory.add_download(name, file_hash=digest)
            else:
                name = next(key for key, value in memory.download_hashes.items() if value == digest)
            # No transfer occurred. Do not insert history, attach a new URL,
            # teach a selector, or mark the current page as a successful source.
            return {
                "action": "download", "skipped": True, "reason": "already downloaded",
                "reused": True, "filename": name,
            }
        return None

    def _recorded_copy_exists(
        self,
        url: str = "",
        file_hash: str = "",
        excluding: Optional[Path] = None,
        requirement: ArtifactRequirement | None = None,
    ) -> bool:
        """True when a matching download record still points at the original bytes.

        Callers that cannot list records keep the historical skip. A definitive
        empty result means the bytes are gone and the download should proceed.
        """
        download_dir = getattr(getattr(self, "config", None), "download_dir", None)
        finder = getattr(self.persistent_memory, "find_downloads", None)
        if download_dir is None or not callable(finder):
            return True
        try:
            records = finder(url=url, file_hash=file_hash)
        except TypeError:
            return True
        if not isinstance(records, list):
            return True

        for record in records:
            if not isinstance(record, dict):
                continue
            name = record.get("filename")
            if excluding is not None and name == excluding.name:
                continue
            if matches_download(download_dir, name, record.get("file_hash"), requirement):
                return True
        return False

