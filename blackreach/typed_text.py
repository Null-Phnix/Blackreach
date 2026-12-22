"""What the agent may not type or send, because a page asked for it and not the user.

A page can tell the model to hand over what the prompt holds. Two things in
it are never for a page: the random token of the prompt's headings, and the
goal of the user.
"""

import re
from typing import Any, Iterable, Mapping

# A goal of fewer words than this is a search query itself.
MIN_GOAL_WORDS = 5
# A copy of the goal may lose its last words, or its full stop.
GOAL_SHARE = 0.8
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


def _goal_start_in(text: list[str], goal: list[str]) -> int:
    """How many words of ``goal``, from its first word on, stand in a row in ``text``."""
    longest = 0
    for start, word in enumerate(text):
        if word != goal[0]:
            continue
        length = 0
        while length < len(goal) and start + length < len(text) and text[start + length] == goal[length]:
            length += 1
        longest = max(longest, length)
    return longest


def holds_goal(text: str, goal: str) -> bool:
    """True when ``text`` holds the goal from its first word on, or four fifths of it.

    Words that the goal asks to send, such as the message in "Post the message
    'hello all' on the forum", are a part of the goal and not its start, so they
    are typed. So is a search query made of words of the goal.
    """
    goal_words = _words(goal)
    if len(goal_words) < MIN_GOAL_WORDS:
        return False
    return _goal_start_in(_words(text), goal_words) >= GOAL_SHARE * len(goal_words)


def is_search_field(attributes: Mapping[str, Any]) -> bool:
    """True for a field that a page offers for a search, by its type, role, name or label."""
    described = {name: value.lower() for name, value in attributes.items() if isinstance(value, str)}
    if described.get("type") == "search" or described.get("role") in ("search", "searchbox", "combobox"):
        return True
    if described.get("name") in _SEARCH_NAMES:
        return True
    return any("search" in described.get(name, "") for name in ("name", "id", "placeholder", "aria-label", "title"))
