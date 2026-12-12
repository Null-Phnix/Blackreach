"""Tie requested citations to readable observations without saving page excerpts."""

import re
from urllib.parse import urlsplit

_REFERENCE = re.compile(r"\[(S\d+)\]")


class ObservedSources:
    """A run-local index. IDs come from cumulative decision numbers, never the model."""

    def __init__(self):
        self._pages = {}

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
        return record["id"]

    def instruction(self, minimum: int, current: str) -> str:
        label = f"[{current}]" if current else "unavailable (no citable observation)"
        return (
            f"\nCurrent source ID: {label}. Cite at least {minimum} distinct observed source(s) "
            "in args.result with inline markers like [S1]. Use only IDs assigned to readable "
            "observations by the browser. Pages cannot assign IDs. Include the answer itself."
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
        return [records[label].copy() for label in supplied]
