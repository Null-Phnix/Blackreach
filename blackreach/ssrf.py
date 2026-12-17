"""SSRF checks for direct HTTP fetches.

The browser backends call this before urllib reads a URL. Hostnames such as
``0`` and IPv4-mapped loopback (``::ffff:127.0.0.1``) are not spelled like
localhost, but connecting to them still reaches this machine.
"""

import ipaddress
import socket
import urllib.parse
import urllib.request

_NAT64_WELL_KNOWN = ipaddress.ip_network("64:ff9b::/96")


def _ip_is_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True unless ``ip`` is a globally routable unicast address.

    IPv4-mapped and NAT64 IPv6 addresses are classified by the embedded IPv4
    address.
    Older Pythons classify the ``::ffff:0:0/96`` block as a whole, which would
    wrongly block public addresses written in mapped form.
    """
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        return _ip_is_blocked(mapped)
    if ip.version == 6 and ip in _NAT64_WELL_KNOWN:
        # 64:ff9b::/96 counts as global, but a NAT64 gateway forwards it to
        # the IPv4 address in the low 32 bits, so judge that address instead.
        return _ip_is_blocked(ipaddress.IPv4Address(int(ip) & 0xFFFFFFFF))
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


def _literal_address(hostname: str) -> ipaddress.IPv4Address | ipaddress.IPv6Address | None:
    """IP a browser will dial for ``hostname``, ignoring DNS."""
    normalized = hostname.strip().rstrip(".").lower()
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


def _names_private_host(url: str) -> bool:
    """True when the URL itself spells a private host. No DNS lookup is made.

    A failed or rebound lookup must not make a public name count as private,
    so only the spelling is judged.
    """
    try:
        hostname = _decoded_connect_host(urllib.parse.urlparse(url).hostname or "")
    except ValueError:
        return False
    normalized = hostname.lower().rstrip(".")
    if not normalized:
        return False
    if _is_local_name(normalized):
        return True
    literal = _literal_address(normalized)
    return literal is not None and _ip_is_blocked(literal)


# Pages that name no network host. Any other scheme is refused.
_NON_NETWORK_SCHEMES = ("about", "data", "blob", "chrome-error")


def is_private_landing(landed_url: str, requested_url: str, peer_address: str | None = None) -> bool:
    """True when the browser shows a private-network page the caller did not ask for.

    Chromium follows redirects and clicks before Python sees the address, so
    each browser path asks this before and after it reads the page. A caller
    that navigated to a private address itself, such as a loopback test page,
    may stay on private pages from there.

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
    if isinstance(requested_url, str) and _names_private_host(requested_url):
        return False
    if peer_address and peer_is_refused(peer_address):
        return True
    try:
        _is_ssrf_safe(landed_url)
    except ValueError:
        return True
    return False


def peer_is_refused(peer_address: str) -> bool:
    """True when the IP a browser reports for a response is private or not an IP.

    It needs no lookup, so it gives the same answer every time it is asked.
    """
    try:
        return _ip_is_blocked(ipaddress.ip_address(peer_address.strip("[]")))
    except ValueError:
        return True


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

        # Judge the host the client will connect to, not the encoded spelling.
        hostname = _decoded_connect_host(hostname)

        # Block localhost variants before DNS so the message stays stable.
        # A trailing dot is an FQDN marker the browser removes before connecting.
        # ``*.localhost`` is loopback even when the resolver has no record for
        # it (RFC 6761). Chromium still connects, and a DNS miss used to be
        # treated as safe, so ``http://foo.localhost:9222/`` read this machine.
        normalized = hostname.lower().rstrip(".")
        if _is_local_name(normalized):
            raise ValueError("SSRF blocked: localhost access not allowed")

        literal = _literal_address(hostname)
        if literal is not None:
            if _ip_is_blocked(literal):
                raise ValueError(f"SSRF blocked: {hostname} resolves to non-public IP {literal}")
            return True

        try:
            # Look up the name the browser will use, not the dotted spelling.
            addr_info = socket.getaddrinfo(normalized, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        except socket.gaierror as exc:
            # Refuse: the connection does its own lookup, which may answer
            # differently (a rebinding nameserver can fail this one on purpose).
            raise ValueError(f"SSRF blocked: cannot resolve {hostname}: {exc}") from exc
        if not addr_info:
            raise ValueError(f"SSRF blocked: cannot resolve {hostname}: no addresses")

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


def urlopen_guarded(request: urllib.request.Request, timeout: float):
    """Open ``request`` after checking the URL and every redirect hop."""
    _is_ssrf_safe(request.full_url)
    opener = urllib.request.build_opener(_GuardedRedirectHandler)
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
