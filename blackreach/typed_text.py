"""What the agent may not type or send, because a page asked for it and not the user.

A page can tell the model to hand over what the prompt holds. Two things in
it are never for a page: the random token of the prompt's headings, and the
goal of the user.
"""

import re
from typing import Any, Iterable, Mapping

# A search query is a few words of the goal. A copy of the goal is a run of them.
MIN_GOAL_RUN = 5
MAX_GOAL_RUN = 8
_WORD = re.compile(r"\w+")
_SEARCH_NAMES = ("q", "query", "search", "s", "keywords", "term", "k", "wd", "p")


def _strings(value: Any) -> Iterable[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, Mapping):
        for inner in value.values():
            yield from _strings(inner)
    elif isinstance(value, (list, tuple)):
        for inner in value:
            yield from _strings(inner)


def holds_heading_token(args: Mapping[str, Any], tokens: Iterable[str]) -> bool:
    """True when any text of an action, such as typed text or an address, holds a heading token of this run."""
    tokens = [token for token in tokens if token]
    return any(token in text for text in _strings(args) for token in tokens)


def _words(text: str) -> list[str]:
    return [word.lower() for word in _WORD.findall(text)]


def _longest_shared_run(text: list[str], goal: list[str]) -> int:
    """How many words in a row ``text`` and ``goal`` have in common at most."""
    longest, row = 0, [0] * (len(goal) + 1)
    for word in text:
        last = 0
        for index, other in enumerate(goal, 1):
            last, row[index] = row[index], last + 1 if word == other else 0
            longest = max(longest, row[index])
    return longest


def holds_goal(text: str, goal: str) -> bool:
    """True when ``text`` holds the whole goal, or eight of its words in a row.

    A goal of fewer than five words is never refused: its words are a search query.
    """
    goal_words = _words(goal)
    if len(goal_words) < MIN_GOAL_RUN:
        return False
    return _longest_shared_run(_words(text), goal_words) >= min(MAX_GOAL_RUN, len(goal_words))


def is_search_field(attributes: Mapping[str, Any]) -> bool:
    """True for a field that a page offers for a search, by its type, role, name or label."""
    described = {name: value.lower() for name, value in attributes.items() if isinstance(value, str)}
    if described.get("type") == "search" or described.get("role") in ("search", "searchbox", "combobox"):
        return True
    if described.get("name") in _SEARCH_NAMES:
        return True
    return any("search" in described.get(name, "") for name in ("name", "id", "placeholder", "aria-label", "title"))
