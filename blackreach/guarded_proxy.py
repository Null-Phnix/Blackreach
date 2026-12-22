"""The only way to the network for the browser Blackreach starts: a proxy that refuses private addresses.

A page can lead the browser on with a redirect, a frame, an image, a script,
a worker or a WebSocket. Playwright shows a route handler only the first step
of a redirect, only the name of a host, and no request of a service worker.
Here each connection passes, whatever asked for it. Its name is looked up
once and judged, and the connection goes to the address that was judged, so a
name that answers differently the next time changes nothing.

A plain HTTP request opens its own connection this way, which costs a few
milliseconds. An HTTPS connection is judged once and then passed through.
"""

from __future__ import annotations

import asyncio
import base64
import hmac
import ipaddress
import logging
import re
import secrets
import ssl
import threading
from typing import Callable, Optional
from urllib.parse import unquote, urlsplit

from blackreach import ssrf

logger = logging.getLogger(__name__)

_MAX_HEAD_BYTES = 256 * 1024
_CONNECT_SECONDS = 15.0
_NEXT_ADDRESS_SECONDS = 0.3
_START_SECONDS = 10.0
_MAX_REFUSED = 1024
_HEAD_END = re.compile(rb"\r?\n\r?\n")
_USER = "blackreach"
_HOP_HEADERS = (b"connection:", b"proxy-connection:", b"proxy-authorization:", b"keep-alive:")
_REFUSED = b"HTTP/1.1 403 Forbidden\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_NO_WAY = b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
_Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


def _upstream_server(upstream: dict[str, str]) -> str:
    """The address of the caller's proxy with its scheme. ValueError when it names no usable host."""
    server = upstream["server"] if "://" in upstream["server"] else f"http://{upstream['server']}"
    parts = urlsplit(server)
    if parts.scheme not in ("http", "https", "socks5") or not parts.hostname:
        raise ValueError("The proxy needs an address such as http://host:port, https://host:port or socks5://host:port")
    return server


def _with_login(upstream: dict[str, str]) -> dict[str, str]:
    """The caller's proxy with a user name and password that stand in its address taken out of it."""
    parts = urlsplit(_upstream_server(upstream))
    place = parts.netloc.rpartition("@")[2]
    login = {"username": unquote(parts.username), "password": unquote(parts.password or "")} if parts.username else {}
    return {**login, **upstream, "server": f"{parts.scheme}://{place}"}


class GuardedProxy:
    """An HTTP proxy on this machine, for one browser.

    ``upstream`` is the caller's own proxy, in Playwright's form.
    ``local_start`` returns the private host and port the caller chose to
    open, as ``127.0.0.1:8080``, or "". Only that one passes unjudged.

    It has a login, so that no other program on this machine can use it.
    """

    def __init__(self, upstream: Optional[dict[str, str]] = None, local_start: Callable[[], str] = lambda: ""):
        self._upstream = _with_login(upstream) if upstream else None
        # Hosts the caller told their proxy to pass by, as "example.com" for "*.example.com" and ".example.com" too.
        self._direct_hosts = [
            host.strip().lower().lstrip("*.") for host in (upstream or {}).get("bypass", "").split(",") if host.strip()
        ]
        self._local_start = local_start
        self._password = secrets.token_urlsafe(32)
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._server: Optional[asyncio.Server] = None
        self._visits: set[asyncio.Task] = set()
        self._refused: set[str] = set()

    def refused(self, url: str) -> bool:
        """Did this proxy keep the browser from the host and port of ``url``?"""
        site = urlsplit(url)
        return f"{site.hostname}:{site.port or (443 if site.scheme == 'https' else 80)}" in self._refused

    def start(self) -> dict[str, str]:
        """Listen, and return the proxy setting to give to the browser."""
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, name="guarded-proxy", daemon=True)
        self._thread.start()
        port = asyncio.run_coroutine_threadsafe(self._listen(), self._loop).result(_START_SECONDS)
        # Chromium sends loopback addresses past a proxy unless it is told not to.
        return {
            "server": f"http://127.0.0.1:{port}", "username": _USER, "password": self._password,
            "bypass": "<-loopback>",
        }

    def close(self) -> None:
        if self._loop is None:
            return
        asyncio.run_coroutine_threadsafe(self._end(), self._loop).result(_START_SECONDS)
        self._loop.call_soon_threadsafe(self._loop.stop)
        self._thread.join(_START_SECONDS)
        self._loop.close()
        self._loop = None

    async def _listen(self) -> int:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0, limit=_MAX_HEAD_BYTES)
        return self._server.sockets[0].getsockname()[1]

    async def _end(self) -> None:
        self._server.close()
        for visit in list(self._visits):
            visit.cancel()
        await asyncio.gather(*self._visits, return_exceptions=True)

    async def _serve(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        visit = asyncio.current_task()
        self._visits.add(visit)
        try:
            await self._pass_on(reader, writer)
        except asyncio.CancelledError:
            pass  # Only close() cancels a visit.
        except (OSError, EOFError, ValueError, asyncio.TimeoutError, asyncio.LimitOverrunError) as exc:
            # The browser reports a connection that ends without an answer as a failed one.
            logger.debug("The browser's connection failed: %s", type(exc).__name__)
        finally:
            self._visits.discard(visit)
            writer.close()

    async def _pass_on(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        if not self._knows(head):
            writer.write(
                b"HTTP/1.1 407 Proxy Authentication Required\r\nProxy-Authenticate: Basic realm=\"Blackreach\"\r\n"
                b"Content-Length: 0\r\nConnection: close\r\n\r\n"
            )
            await writer.drain()
            return
        method, target, _ = head.split(b"\r\n", 1)[0].decode("latin-1").split(" ", 2)
        is_tunnel = method == "CONNECT"
        if not is_tunnel and re.search(rb"\r\ntransfer-encoding:", head, re.IGNORECASE):
            # Only a body with a stated length is passed on. A browser states it for a plain request.
            writer.write(b"HTTP/1.1 411 Length Required\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
            await writer.drain()
            return
        url = f"https://{target}" if is_tunnel else target
        try:
            remote_reader, remote_writer, forwarded_to = await asyncio.wait_for(
                self._open(url, is_tunnel), _CONNECT_SECONDS
            )
        except _UpstreamRefusedError as refused:
            logger.warning("%s", refused)
            writer.write(_NO_WAY)
            await writer.drain()
            return
        except _RefusedError as refused:
            logger.info("The browser was kept from a private address: %s", refused)
            if len(self._refused) < _MAX_REFUSED:
                self._refused.add(refused.place)
            writer.write(_REFUSED)
            await writer.drain()
            return
        try:
            if is_tunnel:
                writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            else:
                remote_writer.write(self._request_head(head, method, target, forwarded_to))
            there = _copy(reader, remote_writer) if is_tunnel else _copy_body(head, reader, remote_writer)
            back = _copy(remote_reader, writer) if is_tunnel else _copy_answer(remote_reader, writer)
            ways = [asyncio.ensure_future(there), asyncio.ensure_future(back)]
            try:
                await asyncio.wait(ways, return_when=asyncio.FIRST_COMPLETED)
            finally:
                for way in ways:
                    way.cancel()
                await asyncio.gather(*ways, return_exceptions=True)
        finally:
            remote_writer.close()

    def _knows(self, head: bytes) -> bool:
        """Does this request have the login that was given to the browser?"""
        name, _, expected = _login_line(_USER, self._password).partition(b": ")
        for line in head.split(b"\r\n"):
            given_name, _, given = line.partition(b":")
            if given_name.lower() == name.lower():
                return hmac.compare_digest(given.strip(), expected)
        return False

    def _goes_upstream(self, url: str) -> bool:
        """Does the caller's proxy carry this address? Not one the caller told it to pass by."""
        host = (urlsplit(url).hostname or "").lower()
        return bool(self._upstream) and not any(
            host == direct or host.endswith("." + direct) for direct in self._direct_hosts
        )

    def _request_head(self, head: bytes, method: str, target: str, forwarded_to: Optional[str]) -> bytes:
        """The request for the next server, for one connection that serves nothing else.

        ``forwarded_to`` is the approved address when the next server is the
        caller's HTTP proxy, which takes a plain request whole. Its login goes
        only there. Any other way leads to the site itself.
        """
        lines = [line for line in head.split(b"\r\n")[1:] if line and not line.lower().startswith(_HOP_HEADERS)]
        parts = urlsplit(target)
        path = (parts.path or "/") + (f"?{parts.query}" if parts.query else "")
        if forwarded_to:
            # The address and not the name, so the proxy cannot look the name up again. Host keeps the name.
            path = f"http://{forwarded_to}{path}"
            lines += self._login()
        return b"\r\n".join([f"{method} {path} HTTP/1.1".encode("latin-1"), *lines, b"Connection: close", b"", b""])

    def _login(self) -> list[bytes]:
        name = (self._upstream or {}).get("username")
        if not name:
            return []
        return [_login_line(name, self._upstream.get("password") or "")]

    async def _open(self, url: str, is_tunnel: bool) -> tuple[asyncio.StreamReader, asyncio.StreamWriter, Optional[str]]:
        """A connection for ``url``, and the address to name in a plain request when a proxy forwards it.

        Raises _RefusedError when it leads to an address that is not public.
        """
        site = urlsplit(url)
        host, port = site.hostname or "", site.port or (443 if site.scheme == "https" else 80)
        if site.scheme not in ("http", "https") or not host:
            raise _RefusedError(f"not a web address: {site.scheme}", "")
        local_start = self._local_start()
        if local_start and local_start == ssrf.local_endpoint(_as_http(host, port)):
            return (*await asyncio.open_connection(host, port), None)
        loop = asyncio.get_running_loop()
        try:
            addresses = await loop.run_in_executor(None, ssrf.public_addresses, host)
        except ssrf.UnresolvedHostError:
            raise  # The connection ends without an answer, as a name with no address does.
        except ValueError as exc:
            raise _RefusedError(str(exc), f"{host}:{port}") from exc
        if not self._goes_upstream(url):
            return (*await _open_first(addresses, port), None)
        # The caller's proxy gets the address that was judged, never the name:
        # it would look the name up again, and could get another answer.
        place = f"[{addresses[0]}]:{port}" if ":" in addresses[0] else f"{addresses[0]}:{port}"
        reader, writer = await self._open_upstream(addresses[0], port, place, host, is_tunnel)
        takes_plain_requests = not is_tunnel and not self._upstream["server"].startswith("socks")
        return reader, writer, place if takes_plain_requests else None

    async def _open_upstream(self, address: str, port: int, place: str, host: str, is_tunnel: bool) -> _Streams:
        proxy = urlsplit(self._upstream["server"])
        tls = ssl.create_default_context() if proxy.scheme == "https" else None
        default = 1080 if proxy.scheme.startswith("socks") else 443 if tls else 80
        reader, writer = await asyncio.open_connection(proxy.hostname, proxy.port or default, ssl=tls)
        try:
            if proxy.scheme.startswith("socks"):
                await self._enter_socks(reader, writer, address, port, host)
            elif is_tunnel:
                lines = [f"CONNECT {place} HTTP/1.1".encode(), f"Host: {place}".encode(), *self._login(), b"", b""]
                writer.write(b"\r\n".join(lines))
                answer = await reader.readuntil(b"\r\n\r\n")
                if answer.split(b" ", 2)[1:2] != [b"200"]:
                    raise _UpstreamRefusedError(place, host)
        except BaseException:
            writer.close()
            raise
        return reader, writer

    async def _enter_socks(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter, address: str, port: int, host: str
    ) -> None:
        """SOCKS5 as in RFC 1928, to an address and not a name, with the login of RFC 1929 when one is set."""
        name = (self._upstream.get("username") or "").encode()
        password = (self._upstream.get("password") or "").encode()
        method = 2 if name else 0
        writer.write(bytes([5, 1, method]))
        if await reader.readexactly(2) != bytes([5, method]):
            raise OSError("The proxy refused the way to log in")
        if name:
            writer.write(bytes([1, len(name)]) + name + bytes([len(password)]) + password)
            if (await reader.readexactly(2))[1] != 0:
                raise OSError("The proxy refused the login")
        packed = ipaddress.ip_address(address).packed
        writer.write(bytes([5, 1, 0, 1 if len(packed) == 4 else 4]) + packed + port.to_bytes(2, "big"))
        _, status, _, kind = await reader.readexactly(4)
        if status != 0:
            raise _UpstreamRefusedError(f"{address} port {port}", host)
        size = {1: 4, 4: 16}.get(kind) or (await reader.readexactly(1))[0]
        await reader.readexactly(size + 2)


class _UpstreamRefusedError(OSError):
    """The caller's proxy did not open the address that was approved."""

    def __init__(self, place: str, host: str):
        super().__init__(
            f"Your proxy did not open a connection to {place}, the address Blackreach approved for {host}. "
            "Blackreach gives a proxy the address and not the name, so that the name cannot lead somewhere "
            "else on the way. A proxy that takes only names cannot be used"
        )


class _RefusedError(Exception):
    """The address leads to a place the browser may not open. ``place`` is its host and port."""

    def __init__(self, reason: str, place: str):
        super().__init__(reason)
        self.place = place


def _as_http(host: str, port: int) -> str:
    return f"http://[{host}]:{port}/" if ":" in host else f"http://{host}:{port}/"


def _login_line(name: str, password: str) -> bytes:
    return b"Proxy-Authorization: Basic " + base64.b64encode(f"{name}:{password}".encode())


async def _open_first(addresses: list[str], port: int) -> _Streams:
    """A connection to the first address that answers. One that is slow or dead does not hold up the next."""
    waiting, tries = list(addresses), set()
    failure: BaseException = OSError("No address to connect to")
    try:
        while waiting or tries:
            if waiting:
                tries.add(asyncio.ensure_future(asyncio.open_connection(waiting.pop(0), port)))
            pause = _NEXT_ADDRESS_SECONDS if waiting else None
            done, _ = await asyncio.wait(tries, timeout=pause, return_when=asyncio.FIRST_COMPLETED)
            for one in done:
                tries.discard(one)
                if one.exception() is None:
                    return one.result()
                failure = one.exception()
        raise failure
    finally:
        for one in tries:
            one.cancel()
            one.add_done_callback(_hang_up)


def _hang_up(late: asyncio.Future) -> None:
    if not late.cancelled() and late.exception() is None:
        late.result()[1].close()


async def _copy_body(head: bytes, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass on the body of one request, and nothing after it.

    What follows on the same connection is another request with the guard's login
    in it. The visit ends then, and the browser asks again on a new connection.
    """
    length = re.search(rb"\r\ncontent-length:[ \t]*(\d+)", head, re.IGNORECASE)
    left = int(length.group(1)) if length else 0
    while left and (data := await reader.read(min(left, 64 * 1024))):
        writer.write(data)
        await writer.drain()
        left -= len(data)
    await reader.read(1)


async def _copy_answer(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    """Pass on the answer, and tell the browser that the connection ends with it, whatever the site says."""
    data, is_interim = b"", True
    while is_interim:
        while not (end := _HEAD_END.search(data)):
            more = await reader.read(64 * 1024)
            if not more or len(data) > _MAX_HEAD_BYTES:
                raise EOFError("The site gave no HTTP answer")
            data += more
        head, data = data[: end.start()], data[end.end() :]
        is_interim = re.match(rb"HTTP/\S+ 1(?!01)\d\d", head) is not None
        lines = [line for line in re.split(rb"\r?\n", head) if not line.lower().startswith(_HOP_HEADERS)]
        writer.write(b"\r\n".join([*lines, *([] if is_interim else [b"Connection: close"]), b"", b""]))
    writer.write(data)
    await writer.drain()
    await _copy(reader, writer)


async def _copy(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    while data := await source.read(64 * 1024):
        sink.write(data)
        await sink.drain()
