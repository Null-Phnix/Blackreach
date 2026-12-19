"""Shared, deterministic interpretation of common English deliverables.

This describes the result a request calls for. It does not authorize actions.
"""

import re
from dataclasses import dataclass
from typing import Optional

_URL = re.compile(r"https?://\S+", re.IGNORECASE)
# Match verbs at clause boundaries. "Open the summary page" and "Click
# Compare" describe browser actions rather than written deliverables.
_WRITTEN_ANSWER = re.compile(
    r"(?:^|[.!?;,]\s+|\b(?:and|then|also|but)\s+)(?:please\s+)?"
    r"(?:summari[sz]e|summize|compare|explain|"
    r"(?:provide|give me|get|return|write)\s+(?:(?:a|an|the|brief|short)\s+){0,2}"
    r"(?:summary|comparison|overview|explanation))\b"
)
_FILE_NOUN = (
    r"(?:files?|pdfs?|epubs?|mobis?|images?|photos?|pictures?|wallpapers?|papers?|"
    r"books?|ebooks?|documents?|chapters?|volumes?|copies|items?)"
)
# "Get the PDF" asks for a file. "Get the author of the PDF" asks about one.
_OBTAIN = re.compile(
    r"\b(?:download|fetch|save|grab)\b"
    r"|\bget\s+(?:me\s+)?(?:(?!of\b|about\b|for\b|from\b|in\b)(?:\d{1,3}(?:,\d{3})+|\w+)\s+){0,4}"
    + _FILE_NOUN
    + r"\b"
)
_NEGATION = re.compile(
    r"\b(?:not|dont|never|avoid|without|cannot|cant)\b"
    r"|\bno\s+(?:downloads?|saving|fetching)\b"
)
_OBTAIN_NOTHING = re.compile(r"nothing\b(?!\s+(?:but|except)\b)|no\s+(?:files?|downloads?)\b")
_FILE_REQUEST = re.compile(r"\b(?:epubs?|pdfs?|wallpapers?|pictures?|photos?)\b")
_INFORMATION = re.compile(r"\b(?:list|find|search|show|read|open|view|visit|inspect)\b|\bget the\b")
# Remove rankings before looking for a request. "Fetch the download count"
# asks for a metric. "Download the most downloaded PDF" still asks for a PDF.
_METRIC_REQUEST = re.compile(
    r"\b(?:download|fetch|save|get|show|list|find)\b(?:\s+\w+){0,3}\s+download counts?\b"
)
_STATISTIC = re.compile(r"\b(?:most downloaded|downloaded|download counts?)\b")
_CLAUSE = re.compile(r"[.!?;](?:\s+|$)|\b(?:but|instead)\b")
_WORDS = {
    word: i
    for i, word in enumerate("zero one two three four five six seven eight nine ten".split())
}
_CITATION_REQUEST = re.compile(
    r"\b(?:with|include|including|give|provide|cite|list)\s+"
    r"(?:(?:your|the|at least|a|an)\s+)?(?:(\d{1,6}|" + "|".join(_WORDS) + r")\s+)?"
    r"(?:distinct\s+)?(?:sources?|citations?|references?)\b"
)
_NUMBER = re.compile(r"\b(?:\d{1,3}(?:,\d{3})+|\d+|" + "|".join(_WORDS) + r")\b")
_AFTER_VERB = re.compile(r"\b(?:download|fetch|save|get|grab|need|want)\s+$")
_BEFORE_NOUN = re.compile(r"\s+(" + _FILE_NOUN + r")\b")
_RANGE = re.compile(r"\s*(?:[-–—]|to\b)\s*\d")
_SUPERSET = re.compile(r"\bof(?:\s+the)?\s+$")
_FLOOR = re.compile(r"\bat\s+least\s+$")
_ALTERNATIVE = re.compile(r"\bor\b")


@dataclass(frozen=True)
class GoalRequirements:
    # Zero means no file. None means a file is needed but its count is unclear.
    file_count: Optional[int]
    written_answer: bool
    minimum_sources: int = 0

    @property
    def minimum_files(self) -> int:
        return 1 if self.file_count is None else self.file_count

    @property
    def auto_complete_at(self) -> Optional[int]:
        """Only an understood file count with no answer due can finish on its own."""
        return None if self.written_answer else self.file_count or None


def _requested_files(text: str, answer: bool) -> bool:
    if _METRIC_REQUEST.search(text):
        return False
    remaining = _STATISTIC.sub(" ", text)
    for match in _OBTAIN.finditer(remaining):
        if _OBTAIN_NOTHING.match(remaining[match.end() :].lstrip()):
            continue
        return True
    if answer or _STATISTIC.search(text) or _INFORMATION.search(text):
        return False
    if _OBTAIN.search(text):
        return False
    return bool(_FILE_REQUEST.search(text))


def _token_count(token: str) -> int:
    if token in _WORDS:
        return _WORDS[token]
    digits = token.replace(",", "")
    if len(digits) > 18:
        raise ValueError("Requested file count is too large")
    return int(digits)


def _count(text: str) -> Optional[int]:
    """Keep counts tied to an obtain verb or file noun. Skip IDs and ranges."""
    found: list[tuple[int, bool]] = []
    for clause in _CLAUSE.split(text):
        for match in _NUMBER.finditer(clause):
            token = match.group()
            start, end = match.span()
            before, after = clause[max(0, start - 64) : start], clause[end : end + 48]
            if re.search(r"\d[.,]$", before) or re.match(r"[.,]\d", after):
                continue
            if _RANGE.match(after) or re.search(r"\d\s*(?:[-–—]|to)\s*$", before):
                continue
            # "2 of the 10 papers" asks for 2, not 12.
            if found and _SUPERSET.search(before):
                continue
            verb = _AFTER_VERB.search(before)
            noun = _BEFORE_NOUN.match(after)
            if not (verb or noun):
                continue
            count = _token_count(token)
            # A year before a singular title labels the document. Preserve
            # explicit plural counts, including "the top 1,000 PDFs".
            if token not in _WORDS and 1000 <= count <= 2099 and "," not in token:
                if not noun or not noun.group(1).endswith("s"):
                    continue
            found.append((count, bool(_FLOOR.search(before))))
    if found:
        counts = [count for count, _floor in found]
        # "5 PDFs or 5 EPUBs" is a choice. Keep the first understood count.
        if len(counts) > 1 and _ALTERNATIVE.search(text):
            return counts[0]
        # "3 files, at least 2 PDFs" still asks for 3 files.
        required = [count for count, floor in found if not floor] or counts
        total = sum(required)
        if total > 10**18:
            raise ValueError("Requested file count is too large")
        return total
    # An identifier, range or vague quantity cannot authorize an automatic stop.
    if re.search(r"\b(?:\d|few\b|several\b|multiple\b|many\b|some\b)", text):
        return None
    return 1


def requested_clauses(goal: str) -> str:
    """A prohibition covers its list, but not a later affirmative clause."""
    text = _URL.sub(" ", goal).strip().lower().replace("'", "").replace("’", "")
    text = re.sub(r"\bnothing\s+(?:but|except)\b", "only", text)
    clauses = []
    for clause in _CLAUSE.split(text):
        negation = _NEGATION.search(clause)
        positive = (clause[: negation.start()] if negation else clause).strip()
        if positive:
            clauses.append(positive)
    return ". ".join(clauses)


def requirements_for(goal: str) -> GoalRequirements:
    text = requested_clauses(goal)
    minimum_sources = 0
    for request in _CITATION_REQUEST.finditer(text):
        token = request.group(1) or "one"
        count = int(token) if token.isdigit() else _WORDS[token]
        minimum_sources = max(minimum_sources, count)
    answer = bool(_WRITTEN_ANSWER.search(text) or minimum_sources)
    return GoalRequirements(
        _count(text) if _requested_files(text, answer) else 0, answer, minimum_sources
    )


def goal_needs_download(goal: str) -> bool:
    return requirements_for(goal).minimum_files > 0


def download_quota(goal: str) -> Optional[int]:
    return requirements_for(goal).file_count
