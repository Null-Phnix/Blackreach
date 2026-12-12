"""Tie requested citations to readable observations without saving page excerpts."""

import hashlib
import re
from urllib.parse import urlsplit

_REFERENCE = re.compile(r"\[(S\d+)\]")


_IDENTIFIER = re.compile(r"(?<![\w-])[A-Za-z0-9]+(?:[-_][A-Za-z0-9]+)+(?![\w-])")


def _identifiers(text: str) -> set[bytes]:
    """Fingerprint distinctive report IDs only, not ordinary words or computed numbers."""
    return {
        hashlib.sha256(token.lower().encode("ascii")).digest()
        for token in _IDENTIFIER.findall(text)
        if 4 <= len(token) <= 96
        and any(ch.isalpha() for ch in token)
        and any(ch.isdigit() for ch in token)
    }


class ObservedSources:
    """A run-local index. IDs come from cumulative decision numbers, never the model."""

    def __init__(self):
        self._pages = {}
        self._identifier_pages: dict[bytes, set[str]] = {}

    def observe(self, url: object, text: object, step: int) -> str:
        if not isinstance(text, str) or not text.strip():
            return ""
        if not isinstance(url, str) or len(url) > 2048 or "\\" in url:
            return ""
        if any(not ch.isprintable() or ch.isspace() for ch in url):
            return ""
        try:
            parsed = urlsplit(url)
            host, port = parsed.hostname, parsed.port
        except ValueError:
            return ""
        if parsed.scheme not in ("http", "https") or not host or parsed.username is not None:
            return ""
        # Don't publish a signed query, credentials or fragment as part of a citation.
        # Ignore default ports and distinct views of the same public path when counting.
        authority = f"[{host}]" if ":" in host else host
        if port is not None and port != (443 if parsed.scheme == "https" else 80):
            authority += f":{port}"
        public_url = f"{parsed.scheme}://{authority}{parsed.path or '/'}"
        record = self._pages.setdefault(
            public_url, {"id": f"S{step}", "url": public_url, "query_omitted": False}
        )
        if parsed.query:
            record["query_omitted"] = True
        for fingerprint in _identifiers(text):
            self._identifier_pages.setdefault(fingerprint, set()).add(record["id"])
        return record["id"]

    def instruction(self, minimum: int, current: str) -> str:
        label = f"[{current}]" if current else "unavailable (no citable observation)"
        return (
            f"\nCurrent source ID: {label}. Cite at least {minimum} distinct observed source(s) "
            "in args.result. Use each fact's own page ID in brackets next to the fact. "
            "If you followed a link to read a record, cite the record page. "
            "Use only IDs assigned by the browser. Include the answer itself."
        )

    def resolve(self, answer: str, minimum: int) -> list[dict]:
        """Require all referenced IDs to exist, even after the minimum has been met."""
        if not minimum:
            return []
        supplied = list(dict.fromkeys(_REFERENCE.findall(answer)))
        records = {item["id"]: item for item in self._pages.values()}
        if any(label not in records for label in supplied):
            raise ValueError("Unknown source ID. Cite only observed pages from this run.")
        if len(supplied) < minimum or not _REFERENCE.sub("", answer).strip():
            raise ValueError(
                f"Include the answer and cite at least {minimum} distinct observed source(s) "
                "in args.result using [S1] style references."
            )
        # If a verbatim identifier came from a different observed page, a
        # valid catalog citation alone still cannot support the copied value.
        for fingerprint in _identifiers(answer):
            observed = self._identifier_pages.get(fingerprint)
            if observed and observed.isdisjoint(supplied):
                evidence = ", ".join(f"[{label}]" for label in sorted(observed)[:6])
                raise ValueError(
                    f"A copied identifier appears only on an uncited source. "
                    f"Cite its observed page ({evidence}) or correct the answer."
                )
        return [records[label].copy() for label in supplied]
