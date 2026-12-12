"""Deterministic browser-backend loader.

``BLACKREACH_BROWSER_BACKEND`` accepts ``auto`` (default), ``starsearch``, or
``playwright``. Auto selection checks installation and daemon socket presence;
it never creates a browser session at import time.
"""

import importlib.util
import logging
import os
from pathlib import Path

# Both backends use this one guard. Import it from its home so a backend that
# fails to load can never leave the guard missing or replaced.
from blackreach.browser_config import ProxyConfig, ProxyRotator, ProxyType
from blackreach.download_transport import sanitize_filename as _sanitize_filename
from blackreach.exceptions import (
    BrowserNotReadyError,
    DownloadError,
    ElementNotFoundError,
    InvalidActionArgsError,
    UnknownActionError,
)
from blackreach.ssrf import _is_ssrf_safe

logger = logging.getLogger(__name__)


def _choose_backend(requested: str, starsearch_available: bool) -> str:
    """Return the requested backend without silently weakening explicit policy."""
    if requested == "starsearch":
        return "starsearch"
    if requested == "auto" and starsearch_available:
        return "starsearch"
    return "playwright"


def _starsearch_available() -> bool:
    if importlib.util.find_spec("starsearch") is None:
        return False
    socket_path = os.environ.get("STARSEARCH_SOCKET")
    if not socket_path:
        pointer = Path.home() / ".starsearch" / "daemon.sock_path"
        try:
            socket_path = pointer.read_text().strip()
        except OSError:
            return False
    return bool(socket_path and Path(socket_path).is_socket())


_requested_backend = os.environ.get("BLACKREACH_BROWSER_BACKEND", "auto").strip().lower()
if _requested_backend not in {"auto", "starsearch", "playwright"}:
    logger.warning("Unknown BLACKREACH_BROWSER_BACKEND=%r; using auto", _requested_backend)
    _requested_backend = "auto"

_backend = _choose_backend(
    _requested_backend, _requested_backend == "auto" and _starsearch_available()
)
if _backend == "starsearch":
    try:
        from blackreach.extras.browser_starsearch import Hand
    except ImportError as exc:
        if _requested_backend == "starsearch":
            raise RuntimeError("The requested StarSearch adapter could not be loaded") from exc
        _backend = "playwright"

if _backend == "playwright":
    from blackreach.browser_playwright import Hand

logger.info("Using %s browser backend", _backend)


def get_backend() -> str:
    """Return the active browser adapter."""
    return _backend


# Backwards compatibility
Browser = Hand

__all__ = [
    "Hand",
    "Browser",
    "ProxyConfig",
    "ProxyType",
    "ProxyRotator",
    "get_backend",
    "_is_ssrf_safe",
    "_sanitize_filename",
    "BrowserNotReadyError",
    "DownloadError",
    "ElementNotFoundError",
    "InvalidActionArgsError",
    "UnknownActionError",
]
