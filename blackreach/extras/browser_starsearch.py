"""StarSearch runtime adapter for the Python Blackreach agent.

Use BLACKREACH_BROWSER_BACKEND=starsearch with the separately installed client.
A Hand owns one session and its client connection, never the daemon.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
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
    DownloadError,
    ElementNotFoundError,
    InvalidActionArgsError,
    PrivateNetworkError,
    UnknownActionError,
)
from blackreach.ssrf import _is_ssrf_safe, is_private_landing, urlopen_guarded

try:
    from starsearch import StarSearch
    from starsearch.exceptions import (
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

    class StarSearchElementNotFound(StarSearchError):  # noqa: N818 - public name
        pass

    class StarSearchTimeoutError(StarSearchError):
        pass

logger = logging.getLogger(__name__)

# Navigation timeouts (milliseconds)
GOTO_TIMEOUT_MS = 30_000

# A read mark lives on the document's window under a random name. pagehide
# fires whenever the tab leaves the document, including into the back-forward
# cache, so a document that came back still shows it was left. The check
# removes the mark's listener, so a long session on one page keeps none.
_READ_MARK_SCRIPT = """(() => {
  const mark = %s;
  let left = false;
  const hide = () => { left = true; };
  addEventListener('pagehide', hide, true);
  Object.defineProperty(window, mark, {
    value: () => { removeEventListener('pagehide', hide, true); return !left; },
  });
  return location.href;
})()"""
_READ_CHECK_SCRIPT = """(() => {
  const check = window[%s];
  return { href: location.href, intact: typeof check === 'function' && check() === true };
})()"""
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
        # choice; any other private page reached from it is refused.
        self._requested_url = ""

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

    def sleep(self, keep_alive: bool = False) -> None:
        """Release the remote session and local connection, leaving the daemon running."""
        if keep_alive:
            return
        session, client = self._session, self._browser
        self._session = self._browser = self._current_proxy = None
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
        self._requested_url = url
        try:
            self._session.navigate(url, timeout=GOTO_TIMEOUT_MS // 1000)
        except StarSearchError:
            # A failed wait can follow a committed navigation.
            self.refuse_private_landing()
            raise
        self.refuse_private_landing()
        # A script can move the page during the waits, so check before each
        # further step and on every way out. A refusal has already left the
        # page or released the session, so it is not checked again.
        try:
            if wait_for_content:
                self._wait_for_dynamic_content()
                self.refuse_private_landing()
            if handle_popups:
                self._try_dismiss_popups()
        except PrivateNetworkError:
            raise
        except BaseException:
            self.refuse_private_landing()
            raise
        location = self.refuse_private_landing()
        return {"action": "goto", "url": location, "requested_url": url}

    def read_mark(self) -> str:
        """Check the page before a read and mark its document. Returns the mark.

        One script reads the location and starts watching the document for
        pagehide, which fires whenever the tab leaves it, even for a moment.
        Pass the mark to refuse_private_landing after the read. If the
        document was left or replaced in between, the read is dropped. The
        location alone cannot show this: a page that went private and came
        back has the same address at both ends.
        """
        mark = "__blackreach_read_" + secrets.token_hex(16)
        landed = self._evaluated_location(_READ_MARK_SCRIPT % json.dumps(mark))
        self._judge_location(landed if isinstance(landed, str) else "")
        return mark

    def refuse_private_landing(self, read_mark: Optional[str] = None) -> str:
        """Return the checked location, or leave a private page and raise.

        An address that cannot be read counts as private. A session that cannot
        leave the page is released, so no later read can see it. With a
        ``read_mark`` from read_mark, the location and the mark are read in
        one script, so both come from the same document.
        """
        if read_mark is None:
            return self._judge_location(self._location())
        state = self._evaluated_location(_READ_CHECK_SCRIPT % json.dumps(read_mark))
        landed = state.get("href") if isinstance(state, dict) else None
        landed = landed if isinstance(landed, str) else ""
        if state is None or not isinstance(state, dict) or state.get("intact") is not True:
            self._judge_location(landed)
            # The document was left or replaced during the read. Where it went
            # is unknown, so what was read is dropped.
            raise PrivateNetworkError("")
        return self._judge_location(landed)

    def _evaluated_location(self, script: str) -> Any:
        """The value of ``script``, or None when it cannot be read. Never wakes a session."""
        if self._session is None:
            return None
        try:
            return self._session.evaluate(script)
        except StarSearchError:
            return None

    def _judge_location(self, landed: str) -> str:
        if not is_private_landing(landed, self._requested_url):
            return landed
        if self._session is None:
            raise PrivateNetworkError(landed)
        try:
            self._session.go_back()
        except StarSearchError:
            logger.debug("Could not go back from the blocked page", exc_info=True)
        try:
            if is_private_landing(self._location(), self._requested_url):
                self._session.navigate("about:blank", timeout=5)
        except StarSearchError:
            logger.debug("Could not leave the blocked page; releasing the session", exc_info=True)
            with suppress(StarSearchError, OSError):
                self.sleep()
        raise PrivateNetworkError(landed)

    def _location(self) -> str:
        """The current address, or "" when it cannot be read.

        It never wakes a session: a released one has no page to read.
        """
        if self._session is None:
            return ""
        try:
            return self.get_url()
        except StarSearchError:
            return ""

    def get_title(self, retries: int = 3) -> str:
        self._ensure_session()
        for attempt in range(retries):
            try:
                return self._session.evaluate("document.title") or ""
            except StarSearchError:
                if attempt < retries - 1:
                    time.sleep(1)
        return self.get_url()

    def back(self) -> dict:
        self._ensure_session()
        self._session.go_back()
        return {"action": "back"}

    def forward(self) -> dict:
        self._ensure_session()
        self._session.go_forward()
        return {"action": "forward"}

    def refresh(self) -> dict:
        self._ensure_session()
        self._session.evaluate("window.location.reload()")
        return {"action": "refresh"}

    # ── interaction ──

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

    def scroll(self, direction: str = "down", amount: int = 500, human: bool = None, **kwargs) -> dict:
        self._ensure_session()
        self._session.scroll(direction, amount)
        return {"action": "scroll", "direction": direction, "amount": amount}

    def hover(self, selector: str) -> dict:
        self._ensure_session()
        self._session.hover(selector)
        return {"action": "hover", "selector": selector}

    # ── content ──

    def get_html(self, wait_for_load: bool = True, retries: int = 3, ensure_content: bool = False) -> str:
        self._ensure_session()
        attempts = max(1, retries)
        for attempt in range(attempts):
            try:
                content = self._session.get_content()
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
        return self._session.evaluate("window.location.href") or ""

    def wait_for_navigation(self, timeout: float = 10000) -> None:
        self._ensure_session()
        self._session.wait_for_navigation(timeout=int(timeout) // 1000)

    def screenshot(self, path: str = "screenshot.png", full_page: bool = False) -> dict:
        self._ensure_session()
        import base64
        data = self._session.screenshot()
        if path and data:
            img_bytes = base64.b64decode(data) if isinstance(data, str) else data
            with open(path, "wb") as f:
                f.write(img_bytes)
        return {"action": "screenshot", "path": path}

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

    def wait_and_click(self, selector: str, timeout: float = 10000) -> dict:
        self._ensure_session()
        self._session.wait_for_selector(selector, timeout=int(timeout) // 1000)
        return self.click(selector)

    def dismiss_popups(self) -> dict:
        return self._try_dismiss_popups()

    # ── cookies ──

    def get_cookies(self) -> list:
        self._ensure_session()
        return self._session.get_cookies()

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
        return self.hand._session.evaluate(expression)

    def press(self, key):
        self.hand.press(key)

    def locator(self, selector):
        return _Locator(self, selector)

    def get_by_text(self, text, exact=False):
        return _TextLocator(self, text, exact)


Browser = Hand
