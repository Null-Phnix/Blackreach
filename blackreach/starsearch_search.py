"""Read search results from StarSearch without requiring the optional Python client."""

from __future__ import annotations

import base64
import json
import logging
import socket
import time
import urllib.parse
from contextlib import ExitStack
from typing import Dict, List

from bs4 import BeautifulSoup

from blackreach.browser_config import starsearch_socket
from blackreach.exceptions import SearchUnavailableError

logger = logging.getLogger(__name__)

_PROTOCOL = "1.0"


class _Daemon:
    """Small synchronous client used only for one search per connection."""

    def __init__(self, stream):
        self.f = stream
        reply = self._send({"starsearch": _PROTOCOL, "client_version": "blackreach"})
        if not reply.get("compatible", False):
            raise ConnectionError("StarSearch handshake incompatible")

    def _send(self, obj: dict) -> dict:
        self.f.write((json.dumps(obj) + "\n").encode())
        self.f.flush()
        line = self.f.readline()
        if not line:
            raise ConnectionError("StarSearch daemon closed the connection")
        return json.loads(line.decode())

    def _command(self, command: dict) -> dict:
        response = self._send(command)
        if not response.get("ok"):
            raise RuntimeError(
                f"StarSearch {command.get('cmd')} failed: {response.get('error', 'unknown error')}"
            )
        return response

    def get_html(self, url: str, human_level: int = 1, timeout_s: int = 45) -> str:
        r = self._send(
            {"v": 1, "cmd": "new_session", "sid": None, "opts": {"human_level": human_level}}
        )
        sid = r.get("sid")
        if not r.get("ok") or not sid:
            raise RuntimeError(f"new_session failed: {r.get('error')}")
        try:
            self._command(
                {"v": 1, "cmd": "navigate", "sid": sid, "url": url, "timeout_s": timeout_s}
            )
            gc = self._command({"v": 1, "cmd": "get_content", "sid": sid})
            c = gc.get("result") or gc.get("content") or ""
            return c if isinstance(c, str) else (c.get("html") or c.get("text") or "")
        finally:
            try:
                self._command({"v": 1, "cmd": "close_session", "sid": sid})
            except Exception:
                pass


def _fetch_html(url: str) -> str:
    path = starsearch_socket()
    if not path:
        raise ConnectionError("StarSearch daemon socket unavailable")
    with ExitStack() as resources:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        resources.callback(sock.close)
        sock.settimeout(90.0)
        sock.connect(path)
        stream = sock.makefile("rwb")
        resources.callback(stream.close)
        return _Daemon(stream).get_html(url)


def _decode_bing_url(href: str) -> str:
    """Bing wraps results in /ck/a redirects with the target base64 in u=a1<b64>."""
    if not href or "\\" in href:
        return ""
    try:
        parsed = urllib.parse.urlparse(href)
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
    is_bing = hostname == "bing.com" or hostname.endswith(".bing.com")
    if not is_bing or parsed.path != "/ck/a":
        return href
    u = urllib.parse.parse_qs(parsed.query).get("u", [""])[0]
    if u.startswith("a1"):
        b = u[2:] + "=" * (-len(u[2:]) % 4)
        try:
            target = base64.urlsafe_b64decode(b).decode("utf-8", "ignore")
            parsed_target = urllib.parse.urlparse(target)
            if (
                "\\" not in target
                and parsed_target.scheme in {"http", "https"}
                and parsed_target.hostname
                and parsed_target.username is None
                and parsed_target.password is None
            ):
                return target
            return ""
        except Exception:
            return href
    return href


def _parse_bing(html: str, limit: int) -> List[Dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    out: List[Dict[str, str]] = []
    for li in soup.select("li.b_algo"):
        a = li.select_one("h2 a")
        if not a or not a.get("href"):
            continue
        url = _decode_bing_url(a["href"])
        if not url:
            continue
        cap = li.select_one(".b_caption p") or li.select_one("p")
        out.append(
            {
                "title": a.get_text(" ", strip=True),
                "url": url,
                "description": cap.get_text(" ", strip=True) if cap else "",
            }
        )
        if len(out) >= limit:
            break
    return out


def search(query: str, limit: int = 10, retries: int = 3) -> List[Dict[str, str]]:
    """Search Bing via StarSearch. Returns [{title,url,description}], or [] for no results.

    Retries transient failures (CapacityExceeded under load, a crashed session,
    a dropped connection) with backoff, then raises SearchUnavailableError.
    """
    url = "https://www.bing.com/search?q=" + urllib.parse.quote_plus(query)
    attempt = 1
    while True:
        try:
            return _parse_bing(_fetch_html(url), limit)
        except Exception as exc:
            if attempt >= retries:
                logger.warning("StarSearch search failed (%s)", type(exc).__name__)
                raise SearchUnavailableError(f"StarSearch failed ({type(exc).__name__}).") from exc
            time.sleep(0.4 * attempt)
            attempt += 1


def demo() -> None:
    """Self-check: requires the StarSearch daemon running. Proves a keyless search."""
    res = search("python programming language", limit=5)
    for i, r in enumerate(res, 1):
        print(f"{i}. {r['title'][:70]}\n   {r['url'][:90]}")
    assert len(res) >= 3, "expected >=3 results from StarSearch->Bing"
    assert all(r["url"].startswith("http") and "bing.com/ck" not in r["url"] for r in res), (
        "URLs should be decoded (not Bing redirects)"
    )
    print(f"\nPASS: {len(res)} keyless results via StarSearch->Bing")


if __name__ == "__main__":
    demo()
