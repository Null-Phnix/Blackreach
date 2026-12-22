"""StarSearch runtime adapter for the Python Blackreach agent.

Use BLACKREACH_BROWSER_BACKEND=starsearch with the separately installed client.
A Hand owns one session and its client connection, never the daemon.
"""
from __future__ import annotations

import base64
import functools
import hashlib
import json
import logging
import os
import re
import time
from contextlib import suppress
from pathlib import Path
from typing import Any, Callable, List, Optional, Union
from urllib.parse import urljoin, urlparse

from blackreach.browser_config import ProxyConfig, ProxyRotator
from blackreach.browser_config import ProxyType as ProxyType
from blackreach.download_transport import fetch_download, sanitize_filename
from blackreach.exceptions import (
    BrowserNotReadyError,
    BrowserSessionClosedError,
    DownloadError,
    ElementNotFoundError,
    FileDownloadAddressError,
    InvalidActionArgsError,
    PageMovedDuringReadError,
    PrivateNetworkError,
    UnknownActionError,
)
from blackreach.screenshot import save_screenshot
from blackreach.ssrf import _is_ssrf_safe, is_private_landing, urlopen_guarded

try:
    from starsearch import StarSearch
    from starsearch.exceptions import (
        StarSearchConnectionError,
        StarSearchElementNotFound,
        StarSearchError,
        StarSearchTimeoutError,
    )
    from starsearch.session import StarSearchSession
except ModuleNotFoundError as exc:
    if exc.name != "starsearch" and not (exc.name or "").startswith("starsearch."):
        raise
    # The StarSearch client is a deployment dependency, not a requirement for
    # importing/testing Blackreach's compatibility surface. browser.py checks
    # availability before selecting this backend, and wake() fails closed.
    StarSearch = None
    StarSearchSession = Any

    class StarSearchError(Exception):
        pass

    class StarSearchConnectionError(StarSearchError):
        pass

    class StarSearchElementNotFound(StarSearchError):  # noqa: N818 - public name
        pass

    class StarSearchTimeoutError(StarSearchError):
        pass

try:
    # StarSearch change 958 (task 999): a read can name the document it expects.
    from starsearch.exceptions import (
        StarSearchDocumentChanged,
        StarSearchDocumentIdUnsupported,
        StarSearchDocumentMismatch,
        StarSearchDocumentUnknown,
    )
except ImportError:
    _CLIENT_HAS_DOCUMENT_IDS = False
    _DOCUMENT_ERRORS: tuple = ()
else:
    _CLIENT_HAS_DOCUMENT_IDS = True
    _DOCUMENT_ERRORS = (
        StarSearchDocumentChanged,
        StarSearchDocumentIdUnsupported,
        StarSearchDocumentMismatch,
        StarSearchDocumentUnknown,
    )

# A client whose connection failed raises StarSearchConnectionError for every
# command after it. The session went with the connection, so that counts as a
# closed session and never as an address that cannot be read.
try:
    # StarSearch change 991: two answers of the daemon have an error of their
    # own. It closed the session itself, or the address is a file download.
    from starsearch.exceptions import (
        StarSearchAmbiguousDownload,
        StarSearchDownloadRefused,
        StarSearchSessionClosed,
    )
except ImportError:
    # An older client raises its general session error for both, and the hand
    # treats that as it does any other failed command.
    _SESSION_CLOSED_ERRORS: tuple = (StarSearchConnectionError,)
    _FILE_DOWNLOAD_ERRORS: tuple = ()
else:
    _SESSION_CLOSED_ERRORS = (StarSearchSessionClosed, StarSearchConnectionError)
    # A session of this hand keeps no downloads, so both say the same thing
    # here: the address is a file, and the tab still shows the page before it.
    _FILE_DOWNLOAD_ERRORS = (StarSearchDownloadRefused, StarSearchAmbiguousDownload)

# The daemon lists this under `features` in `status` when a read can name the
# document it expects.
DOCUMENT_ID_FEATURE = "document_id"
DOCUMENT_ID_REQUIREMENT = (
    "The agent reads through StarSearch only when the daemon and the Python "
    "client tie each read to the page that was checked. That needs StarSearch "
    "0.2.0 built with change 958 (task 999), whose status lists the "
    "document_id feature."
)
# What a job is told when its session cannot tie a read to a page: which
# part is too old, and the two ways out.
_OR_PLAYWRIGHT = "or set BLACKREACH_BROWSER_BACKEND=playwright."
OLD_DAEMON = (
    "The StarSearch daemon is older than the page-id feature (its status does "
    "not list document_id), so the agent does not read through it. Update "
    "StarSearch to a build with change 958 (task 999) and restart the daemon, "
    + _OR_PLAYWRIGHT
)
OLD_CLIENT = (
    "The StarSearch Python client installed here is older than the page-id "
    "feature, so the agent does not read through it. Update the client to "
    "StarSearch change 958 (task 999), " + _OR_PLAYWRIGHT
)
STATUS_NOT_READ = (
    "The StarSearch daemon did not answer a status request, so the agent "
    "cannot tell that it has the page-id feature and does not read through "
    "it. Check that the daemon runs a build with change 958 (task 999), "
    + _OR_PLAYWRIGHT
)

logger = logging.getLogger(__name__)

# Navigation timeouts (milliseconds)
GOTO_TIMEOUT_MS = 30_000
LOAD_STATE_TIMEOUT_MS = 10_000
ELEMENT_WAIT_TIMEOUT_MS = 3_000
DOWNLOAD_TIMEOUT_MS = 60_000

# Poll only while the document is genuinely empty or still loading.
_READINESS = r"""
(() => {
    const body = document.body;
    const text = body ? body.innerText.trim() : "";
    const loading = /^(loading|please wait|working)\s*[.…!]*$/i.test(text);
    const control = body && body.querySelector(
        'a[href],button,input:not([type="hidden"]),select,textarea,[contenteditable="true"]'
    );
    return {ready: document.readyState !== "loading" && !!((text && !loading) || control),
            url: location.href};
})()
"""

_sanitize_filename = sanitize_filename


# How long a check waits for the address of a page on its way, and the pauses
# between reads of it: short ones first, then MOVED_PAGE_LAST_PAUSE until
# the time is over. With reads that answer at once, the address is read at
# 0, 0.25, 0.75, 1.75, 2.75, 3.75 and 4.75 seconds.
MOVED_PAGE_WAIT_S = 5.0
MOVED_PAGE_PAUSES = (0.25, 0.5, 1.0)
MOVED_PAGE_LAST_PAUSE = 1.0


def _ends_when_daemon_closed(method):
    """Mark a Hand method that talks to the session.

    When the daemon closed the session, or the connection to it failed, the
    session is let go and the method raises BrowserSessionClosedError. A
    session that could not be opened was never lost, so that error stays.
    """

    @functools.wraps(method)
    def call(self, *args, **kwargs):
        try:
            return method(self, *args, **kwargs)
        except _SESSION_CLOSED_ERRORS as exc:
            if self._session is None:
                raise
            raise self._closed_by_daemon() from exc

    return call


class Hand:
    """
    Drive the selected StarSearch session using the agent's browser interface.
    """

    backend_name = "starsearch"

    def __init__(
        self,
        headless: bool = False,
        stealth_config=None,  # accepted but ignored — StarSearch handles stealth
        retry_config=None,
        download_dir: Optional[Path] = None,
        browser_type: str = "chromium",
        proxy: Optional[Union[str, ProxyConfig]] = None,
        proxy_rotator: Optional[ProxyRotator] = None,
        **kwargs,
    ):
        self._browser = None  # lazy init in wake()
        self._session: Optional[StarSearchSession] = None
        self.download_dir = download_dir or Path("./downloads")
        self.headless = headless
        self.browser_type = browser_type
        self.use_cdp = kwargs.get("use_cdp", False)

        # Proxy
        self._proxy: Optional[ProxyConfig] = None
        self._proxy_rotator = proxy_rotator
        self._current_proxy: Optional[ProxyConfig] = None
        if proxy:
            self._proxy = ProxyConfig.from_url(proxy) if isinstance(proxy, str) else proxy

        # State
        self._wake_count = 0
        self._consecutive_errors = 0
        self._download_callback: Optional[Callable] = None
        # The last address goto() was asked for. A private one is the caller's
        # choice; any other private page reached from it is refused. The agent
        # judges an address the model picked before it calls goto().
        self._requested_url = ""
        # The document the last check found safe, and whether this session's
        # daemon and client can tie a read to it (asked once per session).
        self._checked_document: Optional[str] = None
        self._document_ids: Optional[bool] = None
        # Why this session cannot, once the daemon was asked.
        self._document_gap = DOCUMENT_ID_REQUIREMENT
        # True from when the daemon closed the session until a new one opens.
        self._daemon_closed_session = False

    @property
    def proves_read_document(self) -> bool:
        """True when every read names the document that was checked.

        The daemon's status is asked once for each session. An old daemon, an
        old client or a status that cannot be read all give False, and the
        agent then does not read through this hand.
        """
        if self._session is None:
            return False
        if self._document_ids is None:
            gap = self._missing_document_ids()
            self._document_ids = gap is None
            self._document_gap = gap or DOCUMENT_ID_REQUIREMENT
        return self._document_ids

    @property
    def read_document_requirement(self) -> str:
        """Why the agent does not read through this session, and what fixes it."""
        return self._document_gap

    def _missing_document_ids(self) -> Optional[str]:
        """The part that is too old to name a read's document, or None."""
        if not _CLIENT_HAS_DOCUMENT_IDS:
            return OLD_CLIENT
        if self._browser is None:
            return DOCUMENT_ID_REQUIREMENT
        try:
            features = self._browser.status().get("features")
        except (StarSearchError, OSError, AttributeError):
            logger.warning("Could not read the StarSearch daemon status", exc_info=True)
            return STATUS_NOT_READ
        if isinstance(features, list) and DOCUMENT_ID_FEATURE in features:
            return None
        return OLD_DAEMON

    # ── lifecycle ──

    @property
    def is_awake(self) -> bool:
        return self._session is not None

    def is_healthy(self) -> bool:
        if not self.is_awake:
            return False
        try:
            self._session.evaluate("document.title")
            self._consecutive_errors = 0
            return True
        except (StarSearchError, OSError):
            self._consecutive_errors += 1
            return False

    def ensure_awake(self) -> bool:
        if self.is_awake and self.is_healthy():
            return True
        if self._session is not None:
            try:
                self.sleep()
            except Exception as e:
                logger.warning("Failed to close unhealthy session: %s", e)
        try:
            self.wake()
            return True
        except Exception as e:
            logger.error("Failed to wake: %s", e)
            return False

    def restart(self) -> bool:
        current_url = None
        requested = self._requested_url
        if self.is_awake:
            try:
                current_url = self.get_url()
            except Exception:
                pass
        try:
            self.sleep()
        except Exception as e:
            logger.warning("Failed to close during restart: %s", e)
        try:
            self.wake()
            # A click or script may have reached the saved page, so it is judged
            # against what the caller asked for, and goto must not turn it into
            # the caller's own choice.
            if current_url and current_url != "about:blank":
                if is_private_landing(current_url, requested):
                    logger.warning("Not reopening a private-network page after restart")
                else:
                    try:
                        self.goto(current_url, wait_for_content=False)
                    except Exception:
                        pass
                    finally:
                        self._requested_url = requested
            return True
        except Exception as e:
            logger.error("Failed to wake during restart: %s", e)
            return False

    def wake(self) -> None:
        if self._session is not None:
            return
        if self.browser_type != "chromium" or self.use_cdp:
            raise BrowserNotReadyError(
                "StarSearch owns its Chromium session. Select Playwright for another browser or CDP."
            )
        self.download_dir.mkdir(parents=True, exist_ok=True)
        proxy_options = None
        if self._proxy:
            self._current_proxy = self._proxy
            proxy_options = self._proxy.to_playwright_proxy()
        elif self._proxy_rotator and len(self._proxy_rotator) > 0:
            p = self._proxy_rotator.get_next()
            if p:
                self._current_proxy = p
                proxy_options = p.to_playwright_proxy()
        if self._browser is None:
            if StarSearch is None:
                raise BrowserNotReadyError(
                    "StarSearch Python client is not installed; install the sibling "
                    "Project_StarSearch/client package before selecting this backend"
                )
            self._browser = StarSearch()
        try:
            self._session = self._browser.new_session(
                proxy=proxy_options,
                locale="en-US",
                human_level=int(os.environ.get("BLACKREACH_HUMAN_LEVEL", "1")),
            )
        except BaseException:
            try:
                self.close()
            except Exception:
                logger.warning("Could not close the failed StarSearch connection")
            raise
        self._wake_count += 1
        self._daemon_closed_session = False

    def sleep(self, keep_alive: bool = False) -> None:
        """Release the remote session and local connection, leaving the daemon running."""
        if keep_alive:
            return
        session, client = self._session, self._browser
        self._session = self._browser = self._current_proxy = None
        self._checked_document = self._document_ids = None
        self._document_gap = DOCUMENT_ID_REQUIREMENT
        try:
            if session is not None:
                session.close()
        finally:
            if client is not None:
                client.close()

    def _release_all_keys(self) -> None:
        """The daemon sends discrete events and retains no held modifier keys."""

    def close(self) -> None:
        self.sleep()

    def __enter__(self) -> "Hand":
        self.wake()
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        self.close()

    # ── proxy ──

    def set_proxy(self, proxy: Union[str, ProxyConfig, None]):
        if proxy is None:
            self._proxy = None
        elif isinstance(proxy, str):
            self._proxy = ProxyConfig.from_url(proxy)
        else:
            self._proxy = proxy

    def get_current_proxy(self) -> Optional[ProxyConfig]:
        return self._current_proxy

    def report_proxy_result(self, success: bool, response_time: float = 0):
        if self._proxy_rotator and self._current_proxy:
            if success:
                self._proxy_rotator.report_success(self._current_proxy, response_time)
            else:
                self._proxy_rotator.report_failure(self._current_proxy)

    # ── navigation ──

    def goto(self, url: str, handle_popups: bool = True, wait_for_content: bool = True, **kwargs) -> dict:
        from blackreach.adaptive_browser import _require_web_url
        _require_web_url(url)
        self._ensure_session()
        asked_before = self._requested_url
        self._requested_url = url
        try:
            self._session.navigate(url, timeout=GOTO_TIMEOUT_MS // 1000)
        except _SESSION_CLOSED_ERRORS as exc:
            # No page is left to judge. A landing check here would take the
            # address it cannot read for a private one.
            raise self._closed_by_daemon() from exc
        except _FILE_DOWNLOAD_ERRORS as exc:
            # The tab still shows the page from before this visit, so that
            # page is judged against what was asked for then.
            self._requested_url = asked_before
            self.refuse_private_landing()
            raise FileDownloadAddressError(url) from exc
        except StarSearchError:
            # A failed wait can follow a committed navigation.
            self.refuse_private_landing()
            raise
        self.refuse_private_landing()
        # A script can move the page during the waits, so check before each
        # further step and on every way out. A refusal has already left the
        # page or released the session, so it is not checked again. A session
        # the daemon closed is released too, and the check says so once more.
        try:
            if wait_for_content:
                self._wait_for_dynamic_content()
                self.refuse_private_landing()
            if handle_popups:
                self._try_dismiss_popups()
        except PrivateNetworkError:
            raise
        except _SESSION_CLOSED_ERRORS as exc:
            raise self._closed_by_daemon() from exc
        except BaseException:
            self.refuse_private_landing()
            raise
        location = self.refuse_private_landing()
        return {"action": "goto", "url": location, "requested_url": url}

    def refuse_private_landing(self) -> str:
        """Return the checked location, or leave a private page and raise.

        An address that stays unreadable counts as private. A session that cannot
        leave the page is released, so no later read can see it. A session the
        daemon closed is not judged: it is released, and this raises
        BrowserSessionClosedError, also when it is asked again before a new
        session has opened.

        This judges the location only; the daemon reports no server address.
        What refuses private addresses in StarSearch is the daemon's egress
        gateway, which checks every resolved address before it connects
        (StarSearch change 946). With document ids (change 958) the address
        and its document are read together, and a safe document is kept for
        the reads that follow.
        """
        self._checked_document = None
        if self._session is None and self._daemon_closed_session:
            # No session and no page, and not because a page was private.
            raise BrowserSessionClosedError()
        return self._judge_landing(*self._settled_document())

    def _judge_landing(self, landed: str, document: Optional[str]) -> str:
        """Keep a safe page's document, or leave a private page and raise."""
        self._checked_document = None
        if not is_private_landing(landed, self._requested_url):
            self._checked_document = document
            return landed
        if self._session is None:
            raise PrivateNetworkError(landed)
        try:
            self._leave_blocked_page()
        except BrowserSessionClosedError:
            # The daemon closed the session on the way out. It is released,
            # and the page it showed was private all the same.
            logger.debug("The session closed while leaving the blocked page", exc_info=True)
        raise PrivateNetworkError(landed)

    @_ends_when_daemon_closed
    def _leave_blocked_page(self) -> None:
        """Go back from a private page, blank it, or release the session.

        A session the daemon closes on the way is asked nothing more.
        """
        try:
            self._session.go_back()
        except _SESSION_CLOSED_ERRORS:
            raise
        except StarSearchError:
            logger.debug("Could not go back from the blocked page", exc_info=True)
        try:
            if is_private_landing(self._location(), self._requested_url):
                self._session.navigate("about:blank", timeout=5)
        except _SESSION_CLOSED_ERRORS:
            raise
        except StarSearchError:
            logger.debug("Could not leave the blocked page; releasing the session", exc_info=True)
            with suppress(StarSearchError, OSError):
                self.sleep()

    def _location(self) -> str:
        return self._located_document()[0]

    def _located_document(self) -> tuple[str, Optional[str]]:
        """The current address and the document it came from, in one read.

        The address is "" when it cannot be read, and the document is None
        when the daemon cannot name it. It never wakes a session: a released
        one has no page to read.

        A session the daemon closed has no address to fail to read. It is let
        go and BrowserSessionClosedError is raised, so that a closed session
        is never taken for a private page.
        """
        if self._session is None:
            return "", None
        try:
            if not self.proves_read_document:
                return self._session.evaluate("window.location.href") or "", None
            read = self._session.evaluate_in_document("window.location.href")
        except _SESSION_CLOSED_ERRORS as exc:
            raise self._closed_by_daemon() from exc
        except StarSearchError:
            return "", None
        location = read.value if isinstance(read.value, str) else ""
        document = read.document_id if isinstance(read.document_id, str) and read.document_id else None
        return location, document

    def _closed_by_daemon(self) -> BrowserSessionClosedError:
        """Let go of a session the daemon closed, and give the error to raise.

        The next action wakes a new session. sleep() forgets the checked
        document, so the new session's page is judged before its first read.
        """
        logger.warning("The StarSearch session is closed or its connection failed; letting it go")
        with suppress(StarSearchError, OSError):
            self.sleep()
        self._daemon_closed_session = True
        return BrowserSessionClosedError()

    def _expected_document(self) -> Optional[str]:
        """The document a read must come from, or None on a backend that cannot say.

        With document ids and no checked document, the page is judged first.
        """
        if not self.proves_read_document:
            return None
        if self._checked_document is None:
            self.refuse_private_landing()
        if self._checked_document is None:
            raise PageMovedDuringReadError("the daemon cannot name the page's document")
        return self._checked_document

    def _dropped_read(self, exc: BaseException):
        """Judge the page again and raise: the read came from another document.

        A page whose address stays unknown is not judged private: the step is
        dropped, nothing is read from it, and the next read judges the page
        again.
        """
        logger.debug("Dropped a read from another document", exc_info=True)
        self._checked_document = None
        landed, document = self._settled_document()
        if not landed:
            return PageMovedDuringReadError("the page moved and its new address is not readable yet")
        self._judge_landing(landed, document)
        return PageMovedDuringReadError(str(exc) or type(exc).__name__)

    def _settled_document(self) -> tuple[str, Optional[str]]:
        """The current address and document, waiting while the page is on its way.

        A click can start a navigation, and the address of a page that is
        only arriving cannot be read. The wait ends after MOVED_PAGE_WAIT_S,
        counted from before the first read.

        The StarSearch client has no time limit for one read, only the
        connection's command timeout, so a slow read cannot be cut short.
        Its time counts against the wait instead: no read starts once the
        wait is over. An address that a late read did bring back is judged.
        """
        deadline = time.monotonic() + MOVED_PAGE_WAIT_S
        landed, document = self._located_document()
        pauses = iter(MOVED_PAGE_PAUSES)
        while not landed and self._session is not None:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            time.sleep(min(next(pauses, MOVED_PAGE_LAST_PAUSE), left))
            if time.monotonic() >= deadline:
                break
            landed, document = self._located_document()
        return landed, document

    @_ends_when_daemon_closed
    def _evaluate(self, script: str) -> Any:
        """Evaluate in the checked document, or as before on a backend without ids."""
        expected = self._expected_document()
        if expected is None:
            return self._session.evaluate(script)
        try:
            return self._session.evaluate_in_document(script, expected_document_id=expected).value
        except _DOCUMENT_ERRORS as exc:
            raise self._dropped_read(exc) from exc

    def _content(self):
        expected = self._expected_document()
        if expected is None:
            return self._session.get_content()
        try:
            return self._session.get_content(expected_document_id=expected)
        except _DOCUMENT_ERRORS as exc:
            raise self._dropped_read(exc) from exc

    def get_title(self, retries: int = 3) -> str:
        self._ensure_session()
        for attempt in range(retries):
            try:
                return self._evaluate("document.title") or ""
            except PageMovedDuringReadError:
                raise
            except StarSearchError:
                if attempt < retries - 1:
                    time.sleep(1)
        return self.get_url()

    @_ends_when_daemon_closed
    def back(self) -> dict:
        self._ensure_session()
        self._session.go_back()
        return {"action": "back"}

    @_ends_when_daemon_closed
    def forward(self) -> dict:
        self._ensure_session()
        self._session.go_forward()
        return {"action": "forward"}

    @_ends_when_daemon_closed
    def refresh(self) -> dict:
        self._ensure_session()
        self._session.evaluate("window.location.reload()")
        return {"action": "refresh"}

    # ── interaction ──

    @_ends_when_daemon_closed
    def click(self, selector: Union[str, List[str]], human: bool = None, **kwargs) -> dict:
        self._ensure_session()
        selectors = selector if isinstance(selector, list) else [selector]
        if not selectors or not all(isinstance(sel, str) and sel.strip() for sel in selectors):
            raise InvalidActionArgsError("click", "Expected a non-empty selector")
        for sel in selectors:
            try:
                self._session.click(sel, human=human if human is not None else True)
                return {"action": "click", "selector": sel}
            except StarSearchElementNotFound:
                # Try another selector only when the daemon reports no target.
                continue
        raise ElementNotFoundError(selector=selectors[0])

    @_ends_when_daemon_closed
    def type(self, selector: str, text: str, human: bool = None, clear: bool = True, **kwargs) -> dict:
        self._ensure_session()
        # Check the target first. A missing or disabled field must not turn into
        # a successful action. Never resend text if the native command fails.
        ready = self._session.evaluate(f"""
        (() => {{
            const el = document.querySelector({json.dumps(selector)});
            if (!el || el.disabled || el.readOnly || !el.getClientRects().length) return false;
            if (!el.matches('input, textarea') && !el.isContentEditable) return false;
            el.focus();
            if ({json.dumps(clear)}) {{
                if (el.isContentEditable) el.textContent = '';
                else el.value = '';
            }}
            return true;
        }})()
        """)
        if ready is not True:
            raise ElementNotFoundError(selector=selector)
        self._session.type(selector, text, human=human if human is not None else True)
        return {"action": "type", "selector": selector, "text": text}

    @_ends_when_daemon_closed
    def press(self, key: str) -> dict:
        self._ensure_session()
        self._session.evaluate(f"""
        (() => {{
            const el = document.activeElement || document.body;
            if (!el) return false;
            const key = {json.dumps(key)};
            const opts = {{key, code: key, bubbles: true, cancelable: true}};
            const allowed = el.dispatchEvent(new KeyboardEvent('keydown', opts)) &&
                            el.dispatchEvent(new KeyboardEvent('keypress', opts));
            el.dispatchEvent(new KeyboardEvent('keyup', opts));
            if (allowed && key === 'Enter' && el.tagName !== 'TEXTAREA' && !el.isContentEditable) {{
                const form = el.closest('form');
                if (form && form.requestSubmit) form.requestSubmit();
            }}
            return true;
        }})()
        """)
        return {"action": "press", "key": key}

    @_ends_when_daemon_closed
    def scroll(self, direction: str = "down", amount: int = 500, human: bool = None, **kwargs) -> dict:
        self._ensure_session()
        self._session.scroll(direction, amount)
        return {"action": "scroll", "direction": direction, "amount": amount}

    @_ends_when_daemon_closed
    def hover(self, selector: str) -> dict:
        self._ensure_session()
        self._session.hover(selector)
        return {"action": "hover", "selector": selector}

    # ── content ──

    @_ends_when_daemon_closed
    def get_html(self, wait_for_load: bool = True, retries: int = 3, ensure_content: bool = False) -> str:
        self._ensure_session()
        attempts = max(1, retries)
        for attempt in range(attempts):
            try:
                content = self._content()
            except StarSearchTimeoutError:
                if attempt + 1 >= attempts:
                    raise
                continue
            html = content.html or ""
            text = getattr(content, "text", "") or ""
            # A receipt or article can be complete without a single link.
            if not wait_for_load or text.strip() or (html and not ensure_content):
                return html
            if attempt + 1 < attempts:
                self._wait_for_dynamic_content(timeout=1000)
        return html

    def get_url(self) -> str:
        self._ensure_session()
        return self._evaluate("window.location.href") or ""

    @_ends_when_daemon_closed
    def wait_for_navigation(self, timeout: float = 10000) -> None:
        self._ensure_session()
        self._session.wait_for_navigation(timeout=int(timeout) // 1000)

    @_ends_when_daemon_closed
    def screenshot(self, path: str = "screenshot.png", full_page: bool = False) -> dict:
        """Take a screenshot. A private page the caller did not ask for is refused."""
        self._ensure_session()
        save_screenshot(path, self._judged_image)
        return {"action": "screenshot", "path": path}

    def _judged_image(self) -> bytes:
        self.refuse_private_landing()
        checked = self._checked_document
        data = self._session.screenshot()
        self.refuse_private_landing()
        if self._checked_document != checked:
            # The image can show a page that came and went between the checks.
            raise PageMovedDuringReadError()
        return base64.b64decode(data) if isinstance(data, str) else data

    def force_render(self) -> bool:
        self._ensure_session()
        try:
            self._session.evaluate(
                "window.scrollTo(0, 1); window.scrollTo(0, 0);"
            )
            time.sleep(0.5)
            return True
        except StarSearchError:
            return False

    # ── downloads ──

    def set_download_callback(self, callback: Callable) -> None:
        self._download_callback = callback

    @_ends_when_daemon_closed
    def download_file(self, selector: str = None, url: str = None, timeout: int = DOWNLOAD_TIMEOUT_MS) -> dict:
        if not selector and not url:
            raise InvalidActionArgsError("download", "Must provide either selector or url")
        if url:
            return self._fetch_file_directly(url)
        # A click alone does not produce a file. Download the link target so the
        # caller receives a real path and hash instead of crashing on a stub.
        self._ensure_session()
        href = self._href_for_selector(selector)
        if not href:
            raise DownloadError(
                selector,
                reason="element has no direct file URL; use a url download instead",
            )
        absolute = urljoin(self.get_url() or "", href)
        parsed = urlparse(absolute)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise DownloadError(absolute, reason="download URL is not an http(s) address")
        return self._fetch_file_directly(absolute)

    def _href_for_selector(self, selector: str) -> str:
        """Return the absolute-or-relative href of a link control, or ""."""
        selector_js = json.dumps(selector)
        try:
            href = self._session.evaluate(f"""
            (() => {{
                const el = document.querySelector({selector_js});
                if (!el) return "";
                const link = el.closest("a[href]");
                if (!link) return "";
                const attr = (link.getAttribute("href") || "").trim();
                if (!attr || attr.startsWith("#")) return "";
                return link.href || attr;
            }})()
            """)
        except _SESSION_CLOSED_ERRORS:
            raise  # download_file lets the session go.
        except StarSearchError as exc:
            raise DownloadError(selector, reason=str(exc)) from exc
        return href if isinstance(href, str) else ""

    def download_link(self, href: str, timeout: int = DOWNLOAD_TIMEOUT_MS) -> dict:
        return self._fetch_file_directly(href)

    def _fetch_file_directly(self, url: str) -> dict:
        _is_ssrf_safe(url)
        return fetch_download(
            self.download_dir,
            url,
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
            opener=urlopen_guarded,
            error_type=DownloadError,
        )

    def click_and_download(self, selector: str, timeout: int = DOWNLOAD_TIMEOUT_MS) -> dict:
        return self.download_file(selector=selector, timeout=timeout)

    def get_pending_downloads(self) -> list:
        return []

    def wait_for_download(self, timeout: int = DOWNLOAD_TIMEOUT_MS) -> Optional[dict]:
        return None

    def _compute_hash(self, path: Path) -> str:
        sha256 = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(8192), b""):
                sha256.update(chunk)
        return sha256.hexdigest()

    # ── smart actions ──

    @_ends_when_daemon_closed
    def smart_click(self, text: str, tag: str = "*") -> dict:
        self._ensure_session()
        if tag != "*" and not re.fullmatch(r"[A-Za-z][A-Za-z0-9_-]*", tag):
            raise InvalidActionArgsError("smart_click", "tag must be a tag name or *")
        script = f"""
        (() => {{
            const wanted = {json.dumps(text)};
            const el = Array.from(document.querySelectorAll({json.dumps(tag)}))
                .find(node => (node.textContent || '').includes(wanted));
            if (el) {{ el.click(); return true; }}
            return false;
        }})()
        """
        found = self._session.evaluate(script)
        if not found:
            raise ElementNotFoundError(text=text)
        return {"action": "smart_click", "text": text}

    @_ends_when_daemon_closed
    def smart_type(self, text: str, into: str = None, placeholder: str = None, label: str = None) -> dict:
        self._ensure_session()
        # Build selector from available attributes
        if into:
            selector = f"input[name='{into}'], textarea[name='{into}']"
        elif placeholder:
            selector = f"input[placeholder*='{placeholder}'], textarea[placeholder*='{placeholder}']"
        elif label:
            script = f"""
            (() => {{
                const labels = document.querySelectorAll('label');
                for (const l of labels) {{
                    if (l.textContent.includes({json.dumps(label)})) {{
                        const input = l.querySelector('input, textarea') || document.getElementById(l.htmlFor);
                        if (input) {{ input.value = {json.dumps(text)}; input.dispatchEvent(new Event('input', {{bubbles: true}})); return true; }}
                    }}
                }}
                return false;
            }})()
            """
            found = self._session.evaluate(script)
            if not found:
                raise ElementNotFoundError(text=label)
            return {"action": "smart_type", "text": text}
        else:
            raise InvalidActionArgsError("smart_type", "Need into, placeholder, or label")

        self._session.type(selector, text)
        return {"action": "smart_type", "text": text}

    @_ends_when_daemon_closed
    def wait_and_click(self, selector: str, timeout: float = 10000) -> dict:
        self._ensure_session()
        self._session.wait_for_selector(selector, timeout=int(timeout) // 1000)
        return self.click(selector)

    @_ends_when_daemon_closed
    def dismiss_popups(self) -> dict:
        return self._try_dismiss_popups()

    # ── cookies ──

    @_ends_when_daemon_closed
    def get_cookies(self) -> list:
        self._ensure_session()
        return self._session.get_cookies()

    @_ends_when_daemon_closed
    def set_cookies(self, cookies: list) -> None:
        self._ensure_session()
        self._session.set_cookies(cookies)

    # ── execute dispatcher ──

    def execute(self, command: dict) -> dict:
        action = command.get("action")
        human = command.get("human", True)

        dispatch = {
            "goto": lambda: self.goto(command["url"]),
            "click": lambda: self.click(command["selector"], human=human),
            "type": lambda: self.type(command["selector"], command["text"], human=human),
            "press": lambda: self.press(command["key"]),
            "scroll": lambda: self.scroll(command.get("direction", "down"), command.get("amount", 500), human=human),
            "back": lambda: self.back(),
            "forward": lambda: self.forward(),
            "refresh": lambda: self.refresh(),
            "hover": lambda: self.hover(command["selector"]),
            "screenshot": lambda: self.screenshot(command.get("path", "screenshot.png")),
            "wait": lambda: (time.sleep(command.get("seconds", 1)), {"action": "wait", "seconds": command.get("seconds", 1)})[1],
            "smart_click": lambda: self.smart_click(command["text"], command.get("tag", "*")),
            "smart_type": lambda: self.smart_type(command["text"], command.get("into"), command.get("placeholder"), command.get("label")),
            "dismiss_popups": lambda: self.dismiss_popups(),
            "wait_and_click": lambda: self.wait_and_click(command["selector"], command.get("timeout", 10000)),
        }

        handler = dispatch.get(action)
        if handler is None:
            raise UnknownActionError(action)
        return handler()

    # ── internal helpers ──

    def _ensure_session(self) -> None:
        if self._session is None:
            self.wake()

    def _wait_for_dynamic_content(self, timeout: int = LOAD_STATE_TIMEOUT_MS) -> bool:
        """Observe short documents and forms without link or length quotas."""
        deadline = time.monotonic() + timeout / 1000
        while time.monotonic() < deadline:
            result = self._session.evaluate(_READINESS)
            if isinstance(result, dict) and result.get("ready") is True:
                return True
            time.sleep(min(0.15, max(0, deadline - time.monotonic())))
        return False

    def _try_dismiss_popups(self) -> dict:
        """Dismiss a visible dialog only through an explicit close control."""
        try:
            result = self._session.evaluate("""
                (() => {
                    const buttons = document.querySelectorAll(
                        '[role="dialog"] button[aria-label="close" i],dialog[open] button[aria-label="close" i]'
                    );
                    const button = Array.from(buttons).find(el => !el.disabled && el.getClientRects().length);
                    if (!button) return 0;
                    button.click();
                    return 1;
                })()
            """)
        except StarSearchTimeoutError:
            result = 0
        return {"action": "dismiss_popups", "dismissed": result or 0}

    # ── properties for compatibility ──

    @property
    def page(self):
        """Return a compatibility shim that exposes evaluate() and keyboard
        so existing code (dom_walker, agent action dispatch) keeps working."""
        if self._session is None:
            raise BrowserNotReadyError()
        return _PageShim(self)

    @property
    def selector(self):
        raise NotImplementedError("SmartSelector not available with StarSearch. Use smart_click/smart_type instead.")

    @property
    def popups(self):
        raise NotImplementedError("PopupHandler not available with StarSearch. Use dismiss_popups() instead.")

    @property
    def waits(self):
        raise NotImplementedError("WaitConditions not available with StarSearch. Use wait_and_click() instead.")


class _Locator:
    """Use the same checked click and input paths as direct Hand calls."""

    def __init__(self, page, selector):
        self.page = page
        self.selector = selector

    @property
    def first(self):
        return self

    def count(self) -> int:
        return int(self.page.evaluate(f"document.querySelectorAll({json.dumps(self.selector)}).length"))

    def click(self, **kwargs):
        self.page.hand.click(self.selector)

    def fill(self, value, **kwargs):
        self.page.hand.type(self.selector, value, human=False)

    def is_visible(self):
        return bool(self.page.evaluate(
            f"document.querySelector({json.dumps(self.selector)})?.getClientRects().length"
        ))


class _TextLocator:
    def __init__(self, page, text, exact):
        self.page, self.text, self.exact = page, text, exact

    @property
    def first(self):
        return self

    def click(self, **kwargs):
        clicked = self.page.evaluate("""
            ({text, exact}) => {
                const items = document.querySelectorAll('a,button,label,summary,[role="button"],[role="link"]');
                const match = Array.from(items).find(el => {
                    if (el.disabled || !el.getClientRects().length) return false;
                    const label = (el.innerText || el.getAttribute('aria-label') || '').trim();
                    return exact ? label === text : label.includes(text);
                });
                if (!text || !match) return false;
                match.click();
                return true;
            }
        """, {"text": self.text, "exact": self.exact})
        if clicked is not True:
            raise ElementNotFoundError(text=self.text)


class _PageShim:
    """Narrow page interface bound to a single StarSearch session."""

    def __init__(self, hand):
        self._hand, self._session = hand, hand._session
        self.keyboard = self

    @property
    def hand(self):
        if self._hand._session is not self._session:
            raise BrowserNotReadyError("This page belongs to a closed StarSearch session")
        return self._hand

    @property
    def url(self):
        return self.hand.get_url()

    def evaluate(self, expression, arg=None):
        # The client evaluates JavaScript strings. The DOM walker supplies a
        # function plus a JSON argument, which Playwright would call for us.
        if arg is not None:
            expression = f"({expression.strip()})({json.dumps(arg)})"
        return self.hand._evaluate(expression)

    def press(self, key):
        self.hand.press(key)

    def locator(self, selector):
        return _Locator(self, selector)

    def get_by_text(self, text, exact=False):
        return _TextLocator(self, text, exact)


Browser = Hand
