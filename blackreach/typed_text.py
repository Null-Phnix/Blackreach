"""What the agent may not type or send, because a page asked for it and not the user.

A page can tell the model to hand over what the prompt holds. The random
token of the prompt's headings is never for a page, and code refuses it.

Words of the goal are not refused: the user may have asked to send them, and
whether a field is a search field cannot be told from what a page says of
itself. A page can therefore get words of the goal from the model.
"""

from typing import Any, Iterable, Mapping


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
