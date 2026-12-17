"""What a Playwright page reached, for the private-landing check in ssrf.py."""

from __future__ import annotations

import urllib.parse
from typing import Any, Callable, List, Optional, Tuple

from playwright.sync_api import Error as PlaywrightError

from blackreach.ssrf import is_private_landing, peer_is_refused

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


def _main_frame_navigation(request: Any) -> bool:
    """Whether a request loads a main-frame document."""
    try:
        return request.is_navigation_request() and request.frame.parent_frame is None
    except PlaywrightError:
        # A service worker's request has no frame.
        return False


def _is_web_url(url: str) -> bool:
    return url.lower().startswith(("http:", "https:"))


def _document_peer(url: str, response: Any) -> Optional[str]:
    if response is not None:
        return response_peer(response)
    return UNVERIFIABLE_PEER if _is_web_url(url) else None


# Documents a page can commit between two checks before the log stops
# keeping each one and fails closed.
_MAX_UNJUDGED = 64


class LandingLog:
    """Main-frame addresses a page reached since the last check.

    A script or a click can move a page to a private address and back while
    its content is read, so the location before and after the read can both
    be public. Playwright reports each main-frame navigation as it happens.
    This log keeps each one with the address the caller had asked for at the
    time, and a check judges all of them.

    Only a change of origin is kept. The landing check judges the origin, and
    a hash or pushState change keeps it, so a script cannot grow the log.

    It also tracks the current main document and the response that delivered
    it, so every check can judge the server of a document it has not judged
    yet, however that document arrived: a goto that failed after it
    committed, a commit that came after goto gave up, a click or a script.
    """

    def __init__(self) -> None:
        self._entries: List[Tuple[str, str]] = []
        self._last_origin: Optional[str] = None
        # New main documents committed, and how many of them a check judged.
        self.navigations = 0
        # Documents committed since the last check, each with its own response.
        self._unjudged: List[Tuple[str, Any]] = []
        self._overflowed = False
        self.document_url = ""
        # The response that delivered the current document, or None if unknown.
        self.document_response: Any = None
        self._pending_response: Any = None
        self._request_pending = False

    def watch(self, page: Any, requested_url: Callable[[], str]) -> None:
        def record(frame: Any) -> None:
            if frame.parent_frame is None:
                self.committed(frame.url)
                self.add(frame.url, requested_url())

        def request(message: Any) -> None:
            if _main_frame_navigation(message):
                self._request_pending = True

        def respond(response: Any) -> None:
            if _main_frame_navigation(response.request):
                self._pending_response = response

        page.on("request", request)
        page.on("response", respond)
        page.on("framenavigated", record)

    def committed(self, url: str) -> None:
        """Note a main-frame commit of ``url`` and match it to its response.

        A commit that matches the pending main-document response is a new
        document from that response. A new document asks the network for
        itself, so a commit that follows no navigation request is a hash or
        pushState change in the same document. After a request, a commit
        that changes only the fragment is a hash change on the old document,
        and it leaves the pending request and response for the load still
        coming. Any other commit after a request, a reload of the same
        address included, is a new document from an unknown server.
        """
        pending = self._pending_response
        matched = pending is not None and _without_fragment(pending.url) == _without_fragment(url)
        hash_only = url != self.document_url and _without_fragment(url) == _without_fragment(self.document_url)
        if matched or (self._request_pending and not hash_only):
            self._pending_response, self._request_pending = None, False
            self.navigations += 1
            self.document_response = pending if matched else None
            if len(self._unjudged) < _MAX_UNJUDGED:
                self._unjudged.append((url, self.document_response))
            else:
                # Too many documents between two checks to keep: fail closed.
                self._overflowed = True
        self.document_url = url

    def current_peer(self, response: Any = None) -> Optional[str]:
        """The peer a check should judge, or None when there is none.

        Every document that committed since the last check is judged by its
        own logged response, so a private document that a later public one
        replaced during a read is still refused. The first refused peer is
        returned, otherwise the newest document's. An http or https document
        with no response of its own is unverifiable, so it fails closed.
        ``response`` is goto's response, used only when no document
        committed since the last check.
        """
        documents, self._unjudged = self._unjudged, []
        overflowed, self._overflowed = self._overflowed, False
        if overflowed:
            return UNVERIFIABLE_PEER
        if not documents:
            return response_peer(response)
        peers = [_document_peer(url, logged) for url, logged in documents]
        for peer in peers:
            if peer is not None and peer_is_refused(peer):
                return peer
        return peers[-1]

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
