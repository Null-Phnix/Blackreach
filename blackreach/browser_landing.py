"""Which documents a Playwright page showed, for the private-landing check in ssrf.py.

Chromium gives each document a loader id. Its CDP session reports the loader
id of every main-frame commit and of every document response, with the IP
that served it. A check first makes one call over the same session, so every
commit and response from before it has arrived, and the last commit is the
document the page shows. Measured in real Chromium: a load, a click, back,
forward, a cached page, a 204, a load that commits and then fails, and a
script that navigates during a read.

That call is Page.getNavigationHistory, which the browser process answers at
once. Page.getFrameTree and Runtime.evaluate wait for a pending navigation to
commit, so a stalled server would hang the check. getNavigationHistory fails
for a moment while a cross-site navigation swaps processes, so it is tried
three times before the check fails closed.

Firefox and WebKit have no CDP. Their documents come from Playwright's
main-frame navigation event, with no server address, so on a direct
connection every web page they show is refused.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlsplit

from playwright.sync_api import Error as PlaywrightError

from blackreach.ssrf import is_private_landing

# Not an IP, so is_private_landing refuses the page.
UNVERIFIABLE_PEER = "unverifiable"

# Documents and responses kept between two checks. Past this, a check fails closed.
_MAX_KEPT = 64
_ROUND_TRIP_TRIES = 3


@dataclass(frozen=True)
class _Document:
    loader: Optional[str]  # None without CDP
    url: str
    requested_url: str  # what the caller had asked for when it committed


def _origin(url: str) -> Tuple[str, Optional[str], Optional[int]]:
    try:
        parts = urlsplit(url)
        return parts.scheme.lower(), parts.hostname, parts.port
    except ValueError:
        return "", None, None


def _same_document(a: _Document, b: _Document) -> bool:
    """Whether ``b`` may be the document ``a`` was.

    With CDP the loader id says. Without it, only a change of origin proves a
    new document: a script can change the path, never the origin.
    """
    if a.loader is not None and b.loader is not None:
        return a.loader == b.loader
    return _origin(a.url) == _origin(b.url)


@dataclass(frozen=True)
class Landing:
    """A refused document. ``current`` says the page still shows it."""

    url: str
    current: bool


class LandingLog:
    """Every main-frame document a page showed since the last check.

    A page can go private and come back while it is read, so each document
    is judged by its own address and server, against the address the caller
    had asked for when it committed.
    """

    def __init__(self) -> None:
        self._session: Any = None
        self._requested_url: Callable[[], str] = lambda: ""
        self._judge_peer = False
        self._documents: List[_Document] = []
        self._shown: Optional[_Document] = None  # the last main-frame commit
        # Loader id to the IP that served it: "" when none was reported,
        # None when a service worker made the response.
        self._served: Dict[str, Optional[str]] = {}
        self._overflowed = False
        # The shown document after a refusal of it. It stays refused until
        # another document replaces it, even if a later lookup would pass.
        self._refused: Optional[_Document] = None

    def watch(self, page: Any, requested_url: Callable[[], str], judge_peer: bool) -> None:
        """Start recording ``page``. ``judge_peer`` is False behind a proxy,
        where the server address is the proxy's."""
        self._requested_url = requested_url
        self._judge_peer = judge_peer
        try:
            session = page.context.new_cdp_session(page)
            session.send("Page.enable")
            session.send("Network.enable")
            frame = session.send("Page.getFrameTree")["frameTree"]["frame"]
            main = frame["id"]
        except Exception:
            # Firefox and WebKit have no CDP. Any other failure to open a
            # session takes the same path, which fails closed.
            page.on("framenavigated", self._navigated)
            return
        self._session = session

        def committed(event: Dict[str, Any]) -> None:
            if event["frame"]["id"] == main:
                self._commit(event["frame"])

        def responded(event: Dict[str, Any]) -> None:
            if event.get("type") == "Document" and event.get("frameId") == main:
                response = event.get("response") or {}
                address = response.get("remoteIPAddress")
                if response.get("fromServiceWorker") is True:
                    served = None
                else:
                    # A missing, null or non-text address cannot be verified.
                    served = address if isinstance(address, str) else ""
                self._served[event["loaderId"]] = served
                if len(self._served) > _MAX_KEPT:
                    del self._served[next(iter(self._served))]

        session.on("Page.frameNavigated", committed)
        session.on("Network.responseReceived", responded)
        self._commit(frame)

    def _commit(self, frame: Dict[str, Any]) -> None:
        self._shown = _Document(frame["loaderId"], frame["url"], self._requested_url())
        self._keep(self._shown)

    def _navigated(self, frame: Any) -> None:
        if frame.parent_frame is None:
            self._keep(_Document(None, frame.url, self._requested_url()))

    def _keep(self, document: _Document) -> None:
        if len(self._documents) < _MAX_KEPT:
            self._documents.append(document)
        else:
            self._overflowed = True

    def check(self, page: Any, requested_url: str) -> Optional[Landing]:
        """The first refused document since the last check, or None.

        A page this log does not watch is judged by its address only.
        """
        current = self._current(page, requested_url)
        documents, self._documents = self._documents, []
        overflowed, self._overflowed = self._overflowed, False
        if current is None or overflowed:
            # The page cannot be read, or too many documents went past.
            return Landing(current.url if current else "", current=True)
        # The page shown is judged at every check, so a refused page that
        # could not be left is refused again until another document replaces it.
        if current not in documents:
            documents.append(current)
        refused = [d for d in documents if self._still_refused(d) or self._refuses(d)]
        # A refused document recorded earlier in this batch may still be the
        # one shown: without CDP a pushState records the same document twice.
        shown_refused = any(_same_document(d, current) for d in refused)
        if shown_refused:
            self._refused = self._refused if self._still_refused(current) else current
        else:
            self._refused = None
        if not refused:
            return None
        return Landing(refused[0].url, current=shown_refused)

    def _current(self, page: Any, requested_url: str) -> Optional[_Document]:
        if self._session is None:
            return _Document(None, page.url, requested_url)
        for attempt in range(_ROUND_TRIP_TRIES):
            try:
                self._session.send("Page.getNavigationHistory")
                return self._shown
            except PlaywrightError:
                if attempt + 1 < _ROUND_TRIP_TRIES:
                    time.sleep(0.05)
        return None

    def _still_refused(self, document: _Document) -> bool:
        return self._refused is not None and _same_document(self._refused, document)

    def _refuses(self, document: _Document) -> bool:
        return is_private_landing(document.url, document.requested_url, self._peer(document))

    def _peer(self, document: _Document) -> Optional[str]:
        # Pages such as about:blank and error pages pass is_private_landing
        # before it looks at the server.
        if not self._judge_peer:
            return None
        if document.loader not in self._served:
            return UNVERIFIABLE_PEER
        served = self._served[document.loader]
        if served is None:
            return None  # A service worker made it, so no network served it.
        return served or UNVERIFIABLE_PEER
