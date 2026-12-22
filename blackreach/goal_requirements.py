"""Shared, deterministic interpretation of common English deliverables.

This describes the result a request calls for. It does not authorize actions.
"""

import re
from dataclasses import dataclass
from typing import Optional

from blackreach.goal_items import FileItem, RequestedFiles, read_items
from blackreach.goal_tokens import _WORDS, requested_clauses

# Match verbs at clause boundaries. "Open the summary page" and "Click
# Compare" describe browser actions rather than written deliverables.
_WRITTEN_ANSWER = re.compile(
    r"(?:^|[.!?;,]\s+|\b(?:and|then|also|but)\s+)(?:please\s+)?"
    r"(?:summari[sz]e|summize|compare|explain|"
    r"(?:provide|give me|get|return|write)\s+(?:(?:a|an|the|brief|short)\s+){0,2}"
    r"(?:summary|comparison|overview|explanation))\b"
)
_OBTAIN = re.compile(r"\b(?:download|fetch|save|grab)\b")
_OBTAIN_NOTHING = re.compile(
    r"\s*(?:nothing\b(?!\s+(?:but|except)\b)|no\s+(?:files?|downloads?)\b)"
)
_FILE_REQUEST = re.compile(r"\b(?:epubs?|pdfs?|wallpapers?|pictures?|photos?)\b")
_INFORMATION = re.compile(
    r"\b(?:list|find|search|show|read|open|view|visit|inspect|tell|count|check|verify|confirm|see)\b"
    r"|\bget the\b|\b(?:number|size|total) of\b"
)
# "How many PDFs are there?" asks about files. "How to Cook epub" is a title.
_QUESTION = re.compile(
    r"(?:[,;:]\s*|\band\s+)(?:how (?:many|much|big|large|long)|what)\b"
    r"|(?:^|\.\s+)(?:how\b(?!\s+to\b)|(?:what|which|whose|who|when|where|why)\b|(?:is|are|was|were|does|did|has)\b"
    r"|(?:do|have)\s+(?:you|we|i|they|the|these|those|any|all)\b"
    r"|(?:can|could|will|would|should)\s+(?!you\b|i\b|we\b|u\b))"
)
_ANY_LEFT = re.compile(r"\bany\b[^.?!]{0,200}\?", re.IGNORECASE)
_TITLE_AND_FORMAT = re.compile(r"\b[A-Z]\w*\s+(?i:epub|pdf|mobi)\W*$")
# Remove rankings before looking for a request. "Fetch the download count"
# asks for a metric. "Download the most downloaded PDF" still asks for a PDF.
_METRIC_REQUEST = re.compile(
    r"\b(?:download|fetch|save|get|show|list|find)\b(?:\s+\w+){0,3}\s+download counts?\b"
)
_STATISTIC = re.compile(r"\b(?:most downloaded|downloaded|download counts?)\b")
_CITATION_REQUEST = re.compile(
    r"\b(?:with|include|including|give|provide|cite|list)\s+"
    r"(?:(?:your|the|at least|a|an)\s+)?(?:(\d{1,6}|" + "|".join(_WORDS) + r")\s+)?"
    r"(?:distinct\s+)?(?:sources?|citations?|references?)\b"
)


@dataclass(frozen=True)
class GoalRequirements:
    """What a goal asks for. The file count, formats and names all come from `items`."""

    items: tuple[FileItem, ...] = ()
    written_answer: bool = False
    minimum_sources: int = 0

    @property
    def minimum_files(self) -> int:
        return sum(item.minimum for item in self.items)

    @property
    def file_count(self) -> Optional[int]:
        """Zero means no file. None means files are needed but their number is not settled."""
        return self.minimum_files if all(item.exact for item in self.items) else None

    @property
    def auto_complete_at(self) -> Optional[int]:
        """Only an understood file count with no answer due can finish on its own."""
        return None if self.written_answer else self.file_count or None

    @property
    def formats(self) -> tuple[str, ...]:
        """Every format named anywhere in the list."""
        return tuple(dict.fromkeys(kind for item in self.items for kind in item.types))

    @property
    def shared_format(self) -> Optional[str]:
        """The one format all requested files have, if there is one."""
        kinds = {item.types for item in self.items}
        only = kinds.pop() if len(kinds) == 1 else ()
        return only[0] if len(only) == 1 else None


def _is_question(goal: str, text: str) -> bool:
    if "?" not in goal and _TITLE_AND_FORMAT.search(goal):
        return False
    return bool(_QUESTION.search(text) or _ANY_LEFT.search(goal))


def _requested_files(goal: str, text: str, answer: bool, requested: RequestedFiles) -> bool:
    if _METRIC_REQUEST.search(text):
        return False
    question = _is_question(goal, text)
    remaining = _STATISTIC.sub(" ", text)
    for match in _OBTAIN.finditer(remaining):
        verb = requested.downloads or not question  # "Is there a download link?" has none.
        if verb and not _OBTAIN_NOTHING.match(remaining, match.end()):
            return True
    if requested.get_files:
        return True
    if question or answer or _OBTAIN.search(text) or _STATISTIC.search(text) or _INFORMATION.search(text):
        return False
    return bool(_FILE_REQUEST.search(text))


def requested_items(goal: str, text: str, answer: bool) -> tuple[FileItem, ...]:
    requested = read_items(goal)
    if not _requested_files(goal, text, answer, requested):
        return ()
    if requested.found:
        return requested.items
    # A download is due, but its object is not in the text: "find it and download".
    return (FileItem(1, exact=not re.search(r"\d", text), text=goal.strip()[:80]),)


def requirements_for(goal: str) -> GoalRequirements:
    text = requested_clauses(goal)
    minimum_sources = 0
    for request in _CITATION_REQUEST.finditer(text):
        token = request.group(1) or "one"
        count = int(token) if token.isdigit() else _WORDS[token]
        minimum_sources = max(minimum_sources, count)
    answer = bool(_WRITTEN_ANSWER.search(text) or minimum_sources)
    return GoalRequirements(requested_items(goal, text, answer), answer, minimum_sources)


def goal_needs_download(goal: str) -> bool:
    return requirements_for(goal).minimum_files > 0


def download_quota(goal: str) -> Optional[int]:
    return requirements_for(goal).file_count
