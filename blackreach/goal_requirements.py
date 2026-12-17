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
_WORDS = {
    word: i
    for i, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen "
        "fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}
_WORDS.update(
    (word, 10 * i)
    for i, word in enumerate("twenty thirty forty fifty sixty seventy eighty ninety".split(), 2)
)
_SCALES = {"dozen": 12, "hundred": 100, "thousand": 1000}
_NUMBER_WORD = "|".join([*_WORDS, *_SCALES])
# "twenty-five", "a dozen", "one hundred and twenty". The run is read whole,
# so "twenty twenty-four" is one unclear number, not twenty.
_SCALE = r"(?:an?\s+(?:dozen|hundred|thousand)\b)"
_WORD_RUN = (
    r"(?:half\s+(?=" + _SCALE + r"))?(?:an?\s+(?=(?:dozen|hundred|thousand)\b))?"
    r"(?:" + _NUMBER_WORD + r")(?:(?:\s+and\s+|\s+|-)(?:" + _NUMBER_WORD + r")\b)*"
)
# "Get the PDF" asks for a file. "Get the author of the PDF" asks about one.
# Each modifier and the space after it are captured in a lookahead and then
# consumed whole, so a failed match cannot split a long number run into new
# groups of four. The space is inside the lookahead so "sixteen" is not cut
# to "six". Python 3.10 has no atomic groups, so this is the portable form.
_OBTAIN = re.compile(
    r"\b(?:download|fetch|save|grab)\b"
    r"|\bget\s+(?:me\s+)?(?:(?!of\b|about\b|for\b|from\b|in\b)"
    r"(?=(?P<modifier>(?:\d{1,3}(?:,\d{3})+|" + _WORD_RUN + r"|\w+)\s+))(?P=modifier)){0,4}"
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
_CITATION_REQUEST = re.compile(
    r"\b(?:with|include|including|give|provide|cite|list)\s+"
    r"(?:(?:your|the|at least|a|an)\s+)?(?:(\d{1,6}|" + "|".join(_WORDS) + r")\s+)?"
    r"(?:distinct\s+)?(?:sources?|citations?|references?)\b"
)
_NUMBER = re.compile(r"\b(?:\d{1,3}(?:,\d{3})+|\d+|" + _WORD_RUN + r")\b")
_AFTER_VERB = re.compile(r"\b(?:download|fetch|save|get|grab|need|want)\s+$")
_BEFORE_NOUN = re.compile(r"\s+(" + _FILE_NOUN + r")\b")
_RANGE = re.compile(r"\s*(?:[-–—]|to\b)\s*(?:\d|(?:half\s+)?" + _SCALE + r"|(?:" + _NUMBER_WORD + r")\b)")
# "a dozen and a half" is not a dozen.
_FRACTION = re.compile(r"\s+and\s+an?\s+half\b")
_RANGE_END = re.compile(r"(?:\d|\b(?:" + _NUMBER_WORD + r"))\s*(?:[-–—]|to)\s*$")
# Quantities with no exact count. None of them can stop a run on its own.
_VAGUE = re.compile(
    r"\b(?:\d|(?:few|several|multiple|many|some|couple|handful|dozens|hundreds|thousands)\b)"
)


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


def _word_number(phrase: str) -> Optional[int]:
    """Value of a run such as "twenty-five" or "a dozen", or None when it is not one number."""
    words = re.split(r"[\s-]+", phrase)
    if words[0] == "half":
        # Only "half a dozen", "half a hundred" and "half a thousand".
        return _SCALES[words[2]] // 2 if len(words) == 3 else None
    total = current = 0
    if words[0] in ("a", "an"):
        words, current = words[1:], 1
    for index, word in enumerate(words):
        if word == "and":
            if index == 0 or words[index - 1] not in ("hundred", "thousand"):
                return None
        elif word in _WORDS:
            small, value = current % 100, _WORDS[word]
            # Only "twenty" may take a unit after it: "twenty-five".
            if small and not (small % 10 == 0 and small >= 20 and 0 < value < 10):
                return None
            current += value
        elif word == "dozen":
            if not 0 < current < 100 or index != len(words) - 1:
                return None
            current *= 12
        elif word == "hundred":
            if not 0 < current < 10:
                return None
            current *= 100
        else:
            # One "thousand" per number: "one thousand-two thousand" is a range.
            if total or not 0 < current < 1000:
                return None
            total, current = current * 1000, 0
    return total + current


def _number(token: str) -> Optional[int]:
    if not token[0].isdigit():
        return _word_number(token)
    digits = token.replace(",", "")
    if len(digits) > 18:
        raise ValueError("Requested file count is too large")
    return int(digits)


def _count(text: str) -> Optional[int]:
    """Keep counts tied to an obtain verb or file noun. Skip IDs and ranges."""
    unclear = False
    for clause in _CLAUSE.split(text):
        for match in _NUMBER.finditer(clause):
            token = match.group()
            start, end = match.span()
            before, after = clause[max(0, start - 64) : start], clause[end : end + 48]
            if re.search(r"\d[.,]$", before) or re.match(r"[.,]\d", after):
                continue
            if _RANGE.match(after) or _RANGE_END.search(before) or _FRACTION.match(after):
                unclear = True
                continue
            verb = _AFTER_VERB.search(before)
            noun = _BEFORE_NOUN.match(after)
            if not (verb or noun):
                # Any loose digit makes the count unclear below. A loose
                # number word does too, except "one", which is often a pronoun.
                unclear = unclear or (token[0].isalpha() and token != "one")
                continue
            count = _number(token)
            # A year before a singular title labels the document. Preserve
            # explicit plural counts, including "the top 1,000 PDFs".
            if count is None or (
                1000 <= count <= 2099
                and "," not in token
                and (not noun or not noun.group(1).endswith("s"))
            ):
                unclear = True
                continue
            return count
    # An identifier, range or vague quantity cannot authorize an automatic stop.
    if unclear or _VAGUE.search(text):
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
