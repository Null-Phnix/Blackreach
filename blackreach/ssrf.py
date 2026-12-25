"""SSRF checks for direct HTTP fetches.

The browser backends call this before urllib reads a URL. Hostnames such as
``0`` and IPv4-mapped loopback (``::ffff:127.0.0.1``) are not spelled like
localhost, but connecting to them still reaches this machine.
"""

import http.client
import ipaddress
import re
import socket
import urllib.parse
import urllib.request

from blackreach.exceptions import PrivateNetworkError

# IPv6 blocks that carry an IPv4 address in their low 32 bits. A machine or a
# gateway that knows the form sends the connection to that IPv4 address:
# NAT64, IPv4-compatible (``::127.0.0.1``) and IPv4-translated (``::ffff:0:7f00:1``).
_CARRIES_IPV4 = tuple(
    ipaddress.ip_network(block) for block in ("64:ff9b::/96", "::/96", "::ffff:0:0:0/96")
)
# Site-local addresses were withdrawn, but a network that still routes them is a private one.
_SITE_LOCAL = ipaddress.ip_network("fec0::/10")


class UnresolvedHostError(ValueError):
    """The name has no address. Refused like a private one, but it is a fault of the network."""


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True unless ``ip`` is a globally routable unicast address.

    IPv4-mapped, IPv4-compatible, IPv4-translated and NAT64 IPv6 addresses
    are classified by the embedded IPv4 address.
    Older Pythons classify the ``::ffff:0:0/96`` block as a whole, which would
    wrongly block public addresses written in mapped form.
    """
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return _ip_is_blocked(mapped)
    if ip.version == 6 and any(ip in block for block in _CARRIES_IPV4):
        # 64:ff9b::/96 counts as global, but a NAT64 gateway forwards it to
        # the IPv4 address in the low 32 bits, so judge that address instead.
        return _ip_is_blocked(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
    if ip.version == 6 and ip in _SITE_LOCAL:
        return True
    # ``is_global`` is False for every special-purpose range, including the
    # ones ``is_private`` misses: CGNAT 100.64.0.0/10 (Tailscale assigns
    # tailnet addresses from it), benchmarking, documentation and NAT64.
    # Multicast is listed separately because some global multicast passes it.
    return not ip.is_global or ip.is_multicast


def _parse_ipv4_number(part: str) -> int | None:
    """Parse one WHATWG IPv4 piece (decimal, hex ``0x``, or octal ``0``)."""
    if not part:
        return None
    base = 10
    digits = part
    if len(part) >= 2 and part[:2] == "0x":
        base = 16
        digits = part[2:]
    elif len(part) >= 2 and part[0] == "0":
        base = 8
        digits = part[1:]
    if not digits:
        return 0
    alphabet = {10: "0123456789", 8: "01234567", 16: "0123456789abcdef"}[base]
    if any(char not in alphabet for char in digits):
        return None
    return int(digits, base)


def _parse_browser_ipv4(host: str) -> ipaddress.IPv4Address | None:
    """Return the IPv4 address a browser uses for ``host``, or None.

    Chrome strips a trailing dot and accepts decimal, octal, hex, and
    shortened forms (``2130706433``, ``0177.0.0.1``, ``0x7f.0.0.1``,
    ``127.1``). ``getaddrinfo`` does not, so a trailing dot used to look
    like a DNS miss and the guard allowed it.
    """
    parts = host.split(".")
    if parts and parts[-1] == "":
        if len(parts) == 1:
            return None
        parts.pop()
    if not parts or len(parts) > 4:
        return None
    numbers: list[int] = []
    for part in parts:
        number = _parse_ipv4_number(part)
        if number is None:
            return None
        numbers.append(number)
    if any(number > 255 for number in numbers[:-1]):
        return None
    if numbers[-1] >= 256 ** (5 - len(numbers)):
        return None
    ipv4 = numbers[-1]
    for index, number in enumerate(numbers[:-1]):
        ipv4 += number * (256 ** (3 - index))
    return ipaddress.IPv4Address(ipv4)


def _canonical_host(hostname: str) -> str:
    """Host as the browser judges it: IDNA, lower case, no trailing dot.

    Chrome maps Unicode dots and fullwidth digits before it connects, so
    ``127。0。0。1`` and ``１２７.０.０.１`` open loopback. A spelling check that
    skips that mapping treats those names as public.
    """
    normalized = hostname.strip().rstrip(".").lower()
    if not normalized:
        return ""
    try:
        normalized = normalized.encode("idna").decode("ascii")
    except UnicodeError:
        pass
    return normalized.rstrip(".")


def _literal_address(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """IP a browser will dial for ``hostname``, ignoring DNS."""
    normalized = _canonical_host(hostname)
    if not normalized:
        return None
    try:
        return ipaddress.ip_address(normalized)
    except ValueError:
        return _parse_browser_ipv4(normalized)


def _decoded_connect_host(hostname: str) -> str:
    """Return the host urllib opens after percent-decoding.

    ``urlparse().hostname`` keeps ``%2e`` and ``%3a`` in the name. urllib
    decodes them and then splits a trailing ``:port``, so
    ``127%2e0%2e0%2e1`` and ``169%2e254%2e169%2e254%3a80`` connect to
    loopback and the metadata address while the raw name does not resolve.
    Names with no percent-encoding are returned unchanged.
    """
    if "%" not in hostname:
        return hostname
    decoded = urllib.parse.unquote(hostname)
    if decoded.startswith("[") and "]" in decoded:
        inner, _, rest = decoded[1:].partition("]")
        if rest not in ("",) and not (rest.startswith(":") and rest[1:].isdigit()):
            raise ValueError("SSRF blocked: encoded host is not a public name")
        decoded = inner
    elif ":" in decoded:
        head, sep, tail = decoded.rpartition(":")
        # An encoded colon hides the port from urlparse. Only a single
        # host:port pair is split; IPv6 still contains colons in the host.
        if sep and tail.isdigit() and ":" not in head:
            decoded = head
    if not decoded or "%" in decoded or any(ord(char) < 33 or char in "/\\@#?" for char in decoded):
        raise ValueError("SSRF blocked: encoded host is not a public name")
    return decoded


def _is_local_name(normalized: str) -> bool:
    """True for names that open this machine without a DNS record."""
    return normalized in ("localhost", "127.0.0.1", "::1", "0.0.0.0") or normalized.endswith(".localhost")


def _spelled_host(url: str) -> str:
    """The host a URL spells, as the browser writes it. "" when it has none."""
    try:
        hostname = _decoded_connect_host(urllib.parse.urlparse(url).hostname or "")
    except ValueError:
        return ""
    normalized = _canonical_host(hostname)
    literal = _literal_address(normalized) if normalized else None
    return str(literal) if literal is not None else normalized


def _names_private_host(url: str) -> bool:
    """True when the URL itself spells a private host. No DNS lookup is made.

    A failed or rebound lookup must not make a public name count as private,
    so only the spelling is judged.
    """
    host = _spelled_host(url)
    if not host:
        return False
    if _is_local_name(host):
        return True
    literal = _literal_address(host)
    return literal is not None and _ip_is_blocked(literal)


def _endpoint(url: str) -> str:
    """The host and port an http(s) URL leads to, as ``127.0.0.1:8080`` or ``[::1]:8080``.

    "" for any other scheme, and when it names no host or no port that exists.
    Callers compare endpoints, so "" must never count as equal to "".
    """
    try:
        parsed = urllib.parse.urlparse(url)
        default = {"http": 80, "https": 443}.get(parsed.scheme.lower())
        port = default if parsed.port is None else parsed.port
    except ValueError:
        return ""
    host = _spelled_host(url)
    if not host or default is None or not 1 <= port <= 65535:
        return ""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def spells_private_host(url: object) -> bool:
    """True when the URL itself spells a private host. No DNS lookup is made."""
    return isinstance(url, str) and _names_private_host(url)


def local_endpoint(url: object) -> str:
    """The host and port of a URL that spells a private host, else "".

    A private address is opened only as the caller's own start, and then this
    one host and port is open, not the private network.
    """
    if not spells_private_host(url):
        return ""
    return _endpoint(url)


_HOST_AND_PORT = re.compile(r"(?:\[[0-9A-Fa-f:.]+\]|[A-Za-z0-9.-]+):(?P<port>\d{1,5})")


def read_local_starts(setting: str) -> frozenset[str]:
    """The hosts and ports an operator lets a service start on, from ``host:port,host:port``.

    Raises ValueError for an entry that is not a private host with a port,
    so a mistyped setting stops the service instead of opening nothing.
    """
    starts = set()
    for entry in filter(None, (part.strip() for part in setting.split(","))):
        # A host and a port and nothing else: a path or a login before the
        # number would name another endpoint than the one that was written.
        written = _HOST_AND_PORT.fullmatch(entry)
        endpoint = local_endpoint(f"http://{entry}/") if written else ""
        if not endpoint or endpoint.rpartition(":")[2] != str(int(written["port"])):
            raise ValueError(f"{entry!r} is not a private host and port, such as 127.0.0.1:8080")
        starts.add(endpoint)
    return frozenset(starts)


# Pages that name no network host. Any other scheme is refused.
_NON_NETWORK_SCHEMES = ("about", "data", "blob", "chrome-error")


def is_private_landing(landed_url: str, requested_url: str, peer_address: str | None = None) -> bool:
    """True when the browser shows a private-network page the caller did not ask for.

    Chromium follows redirects and clicks before Python sees the address, so
    each browser path asks this before and after it reads the page. A caller
    that navigated to a private address itself, such as a loopback test page,
    may stay on that host and port. Any other private address stays refused.

    Pages with a non-network scheme, such as ``about:blank``, are allowed. A
    missing or schemeless address is refused: a failed read of the location
    is not evidence that the page is safe.

    ``peer_address`` is the IP the browser reports for the response, when it
    has one. It is judged as well as the host, because the browser's lookup
    can answer differently from the guard's lookup.
    """
    if not isinstance(landed_url, str) or not landed_url.strip():
        return True
    try:
        parsed = urllib.parse.urlparse(landed_url.strip())
        parsed.port  # Raises for a malformed authority.
    except ValueError:
        return True
    scheme = parsed.scheme.lower()
    if scheme in _NON_NETWORK_SCHEMES:
        return False
    # "localhost:8080/admin" parses with the scheme "localhost".
    if scheme not in ("http", "https"):
        return True
    # Judged before the exemption, so a private requested URL cannot pass it.
    if not parsed.hostname:
        return True
    requested = local_endpoint(requested_url)
    if requested and requested == _endpoint(landed_url):
        return False
    if peer_address and peer_is_refused(peer_address):
        return True
    try:
        _is_ssrf_safe(landed_url)
    except ValueError:
        return True
    return False


def refuse_private_visit(url: str, start_url: str, local_starts: frozenset[str] | None = None) -> None:
    """Raise PrivateNetworkError unless the agent may open ``url``.

    The model, a page or a checkpoint can have picked the address, so it is
    judged before the browser connects. A private one is allowed only on the
    host and port of ``start_url``, the caller's own start address. A service
    passes ``local_starts``, the hosts and ports its operator named, and a
    private start outside them is refused too. A host that does not resolve
    is refused, as everywhere in this module.
    """
    start = local_endpoint(start_url)
    is_named = local_starts is None or start in local_starts
    # _endpoint() is "" for any scheme but http and https, and for an address
    # it cannot read: the start relaxes which address may be opened, never which protocol.
    if start and start == _endpoint(url) and is_named:
        return
    try:
        _is_ssrf_safe(url)
    except ValueError as exc:
        if start and start == _endpoint(url):
            rule = f"This service starts on a private address only when its operator has named it, and {start} is not named"
        else:
            rule = (
                "An address that is private or cannot be checked is opened only "
                "on the host and port of a private start_url of the run"
            )
        raise PrivateNetworkError(url, reason=f"{exc}. {rule}") from exc


def peer_is_refused(peer_address: str) -> bool:
    """True when the IP a connection reports for its server is private or not an IP.

    It needs no lookup, so it gives the same answer every time it is asked.
    """
    try:
        return _ip_is_blocked(ipaddress.ip_address(peer_address.strip("[]")))
    except ValueError:
        return True


def public_addresses(hostname: str) -> list[str]:
    """The addresses ``hostname`` leads to, when every one of them is public.

    A caller that connects to one of them, and not to the name again, reaches
    what was judged even when the name answers differently the next time.

    Raises ValueError for a private address, a local name, and a name that
    does not resolve.
    """
    # Judge the host the client will connect to, not the encoded spelling.
    hostname = _decoded_connect_host(hostname)

    # Block localhost variants before DNS so the message stays stable.
    # A trailing dot is an FQDN marker the browser removes before connecting.
    # ``*.localhost`` is loopback even when the resolver has no record for
    # it (RFC 6761). Chromium still connects, and a DNS miss used to be
    # treated as safe, so ``http://foo.localhost:9222/`` read this machine.
    normalized = _canonical_host(hostname)
    if _is_local_name(normalized):
        raise ValueError("SSRF blocked: localhost access not allowed")

    literal = _literal_address(normalized)
    if literal is not None:
        if _ip_is_blocked(literal):
            raise ValueError(f"SSRF blocked: {hostname} resolves to non-public IP {literal}")
        return [str(literal)]

    try:
        # Look up the name the browser will use, not the dotted spelling.
        addr_info = socket.getaddrinfo(normalized, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
    except socket.gaierror as exc:
        # Refuse: the connection does its own lookup, which may answer
        # differently (a rebinding nameserver can fail this one on purpose).
        raise UnresolvedHostError(f"SSRF blocked: cannot resolve {hostname}: {exc}") from exc
    if not addr_info:
        raise UnresolvedHostError(f"SSRF blocked: cannot resolve {hostname}: no addresses")

    addresses = []
    for _family, _, _, _, sockaddr in addr_info:
        ip_str = sockaddr[0]
        try:
            ip = ipaddress.ip_address(ip_str)
        except ValueError as exc:
            raise ValueError(
                f"SSRF blocked: {hostname} resolved to an address the guard cannot read: {ip_str}"
            ) from exc
        if _ip_is_blocked(ip):
            raise ValueError(f"SSRF blocked: {hostname} resolves to non-public IP {ip}")
        if ip_str not in addresses:
            addresses.append(ip_str)
    return addresses


def _is_ssrf_safe(url: str) -> bool:
    """
    Validate URL is safe from SSRF attacks by checking against private IP ranges.

    This prevents the browser/fetch from being used to access internal services.

    Args:
        url: URL to validate

    Returns:
        True when every address the host resolves to is public. It never returns False.

    Raises:
        ValueError: If the URL is invalid, targets an internal network, or its host
            cannot be resolved. A guard that cannot see the target refuses it.
    """
    # Chromium treats "\" as "/" in http(s) URLs. Python does not, so
    # ``http://127.0.0.1\@example.com/`` and
    # ``http://169.254.169.254\.example.com/`` parse here as a public or
    # unresolvable name while the browser opens loopback or link-local.
    # Judge that rewritten URL too. A backslash in a public path still names
    # the same host and stays allowed.
    if "\\" in url:
        _is_ssrf_safe(url.replace("\\", "/"))

    try:
        parsed = urllib.parse.urlparse(url)
        hostname = parsed.hostname

        if not hostname:
            raise ValueError("URL has no hostname")
        # urllib follows a redirect to ftp:// by itself, past the guarded connection.
        if parsed.scheme.lower() not in ("http", "https"):
            raise ValueError(f"SSRF blocked: {parsed.scheme}: is not opened, only http: and https:")

        public_addresses(hostname)
        return True

    except ValueError:
        raise
    except Exception as exc:
        raise ValueError(f"SSRF validation failed: {exc}") from exc


class _GuardedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Re-check each redirect target. urllib follows redirects by default."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        _is_ssrf_safe(target)
        return super().redirect_request(req, fp, code, msg, headers, target)


class _GuardedHTTPConnection(http.client.HTTPConnection):
    """Judge the server that answered before a byte is sent to it.

    The connection looks the name up again, and a rebinding nameserver can
    answer that lookup differently from the one the guard judged.
    """

    def connect(self) -> None:
        super().connect()
        peer = self.sock.getpeername()[0]
        if peer_is_refused(peer):
            self.close()
            raise ValueError(f"SSRF blocked: {self.host} connected to non-public IP {peer}")


# HTTPSConnection.connect() opens the socket through super(), which is the
# guarded class here, and only then starts TLS with the usual name check.
class _GuardedHTTPSConnection(http.client.HTTPSConnection, _GuardedHTTPConnection):
    pass


# Through a proxy from the environment the peer is the proxy, which is the
# owner's choice and often local. The proxy does the lookup then, so only the
# address can be judged.
class _GuardedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return super().http_open(req) if req.has_proxy() else self.do_open(_GuardedHTTPConnection, req)


class _GuardedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        # has_proxy() is False for a proxied https request, which tunnels.
        if req.has_proxy() or req._tunnel_host:
            return super().https_open(req)
        return self.do_open(_GuardedHTTPSConnection, req, context=self._context)


def urlopen_guarded(request: urllib.request.Request, timeout: float):
    """Open ``request`` after checking the URL and the server of every hop."""
    _is_ssrf_safe(request.full_url)
    opener = urllib.request.build_opener(
        _GuardedRedirectHandler, _GuardedHTTPHandler, _GuardedHTTPSHandler
    )
    return opener.open(request, timeout=timeout)


def assert_download_url_safe(url: str) -> None:
    """Reject a browser download whose target is not a public http(s) resource.

    Direct fetches already refuse loopback and link-local addresses. A browser
    download must do the same for the URL Chromium reports, which is the
    resource address after redirects. ``blob:`` and ``data:`` URLs are produced
    by the page and do not name a network host.
    """
    if not isinstance(url, str) or not url.strip():
        raise ValueError("SSRF blocked: download URL is missing")
    scheme = (urllib.parse.urlparse(url.strip()).scheme or "").lower()
    if scheme in ("blob", "data"):
        return
    if scheme not in ("http", "https"):
        raise ValueError("SSRF blocked: download URL scheme is not http(s)")
    _is_ssrf_safe(url)
