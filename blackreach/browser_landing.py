"""What a Playwright page reached, for the private-landing check in ssrf.py."""

from __future__ import annotations

import urllib.parse
from typing import Any, Callable, List, Optional, Tuple

from playwright.sync_api import Error as PlaywrightError

from blackreach.ssrf import is_private_landing

# Not an IP, so is_private_landing refuses the page.
UNVERIFIABLE_PEER = "unverifiable"


def response_peer(response: Any) -> Optional[str]:
    """The IP that served a main-document response, or None when no network did.

    Chromium reports the server address for network responses, for responses
    from its HTTP cache and for back and forward. Only a response that a
    service worker made has none, and Playwright marks it. Any other missing
    or empty address is unverifiable.
    """
    if response is None or response.from_service_worker is True:
        return None
    try:
        address = response.server_addr()
    except PlaywrightError:
        return UNVERIFIABLE_PEER
    ip = address.get("ipAddress") if isinstance(address, dict) else None
    return ip if isinstance(ip, str) and ip else UNVERIFIABLE_PEER


def _origin(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return url
    return f"{parts.scheme}://{parts.netloc}"


def _without_fragment(url: str) -> str:
    return url.split("#", 1)[0]


class LandingLog:
    """Main-frame addresses a page reached since the last check.

    A script or a click can move a page to a private address and back while
    its content is read, so the location before and after the read can both
    be public. Playwright reports each main-frame navigation as it happens.
    This log keeps each one with the address the caller had asked for at the
    time, and a check judges all of them.

    Only a change of origin is kept. The landing check judges the origin, and
    a hash or pushState change keeps it, so a script cannot grow the log.

    It also keeps the response that delivered the current main document, so a
    load that commits and then fails can still have its server judged.
    """

    def __init__(self) -> None:
        self._entries: List[Tuple[str, str]] = []
        self._last_origin: Optional[str] = None
        # Main-frame navigations seen, and the response for the committed one.
        self.navigations = 0
        self.document_response: Any = None
        self.document_navigation = 0
        self._pending_response: Any = None

    def watch(self, page: Any, requested_url: Callable[[], str]) -> None:
        def record(frame: Any) -> None:
            if frame.parent_frame is None:
                self.committed(frame.url)
                self.add(frame.url, requested_url())

        def respond(response: Any) -> None:
            if response.request.is_navigation_request() and response.frame.parent_frame is None:
                self._pending_response = response

        page.on("response", respond)
        page.on("framenavigated", record)

    def committed(self, url: str) -> None:
        """Note a main-frame navigation to ``url`` and match it to its response.

        A navigation with no matching response, such as a hash change or a
        page restored from history, gets none: document_since reports it as
        a navigation with an unknown response.
        """
        self.navigations += 1
        pending, self._pending_response = self._pending_response, None
        if pending is not None and _without_fragment(pending.url) == _without_fragment(url):
            self.document_response, self.document_navigation = pending, self.navigations

    def document_since(self, mark: int) -> Tuple[bool, Any]:
        """Whether a main-frame navigation happened after ``mark``, and the
        response for the document it committed, or None when none matched."""
        if self.navigations <= mark:
            return False, None
        response = self.document_response if self.document_navigation > mark else None
        return True, response

    def add(self, url: str, requested_url: str) -> None:
        origin = _origin(url)
        if origin != self._last_origin:
            self._entries.append((url, requested_url))
            self._last_origin = origin

    def take_private(self) -> Optional[str]:
        """The first private address logged since the last call, if any. Clears the log."""
        entries, self._entries, self._last_origin = self._entries, [], None
        for url, requested in entries:
            if is_private_landing(url, requested):
                return url
        return None
