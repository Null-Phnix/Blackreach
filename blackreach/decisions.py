"""Decode a single model action without executing it or logging the response."""

import json
import math
import re
from dataclasses import dataclass
from typing import Any, Dict, Optional


@dataclass
class LLMResponse:
    thought: str
    action: Optional[str]
    args: Dict[str, Any]
    done: bool
    reason: Optional[str] = None
    raw_response: str = ""

    @property
    def is_valid(self) -> bool:
        return self.done or self.action is not None


_FIELDS = (
    "text",
    "submit",
    "url",
    "selector",
    "result",
    "reason",
    "expected_type",
    "sha256",
    "direction",
    "amount",
    "seconds",
    "key",
)
_ACTIONS = {"navigate", "click", "type", "download", "scroll", "done", "press", "back", "wait"}
_ALIASES = {
    "search": "type",
    "go": "navigate",
    "goto": "navigate",
    "visit": "navigate",
    "enter": "type",
    "input": "type",
    "link": "click",
    "press_key": "press",
    "finish": "done",
    "complete": "done",
}
# {"navigate": "https://..."} names the action as the key. The string is the
# field that action reads. "type" is absent: there the value names the action.
_SHORTHAND_FIELDS = {
    "done": "result",
    "navigate": "url",
    "download": "url",
    "click": "text",
    "scroll": "direction",
}
# Ten screens or so. The browser scrolls in steps of about 100 pixels with a pause
# after each, so this takes some 5 seconds and an uncapped amount can take hours.
_MAX_SCROLL_PIXELS = 10_000
_THINK, _END_THINK = "<think>", "</think>"
_OPENING = re.compile(r"[{\[]|" + _THINK)
# "{x}" and "[1]" are prose. "{action: 3}" is a decision that went wrong.
_PROSE_BRACKETS = re.compile(r'\{[^{}\[\]:"]*\}|\[[^{}\[\]"]*\]')


def normalize_action(action: str) -> str:
    name = action.strip().lower()
    return _ALIASES.get(name, name)


def _without_nulls(pairs: list) -> dict:
    """Models write null for a field they do not use.

    A repeated key keeps its last value, so a later null still removes it.
    """
    return {key: value for key, value in dict(pairs).items() if value is not None}


def _object(response: str) -> dict:
    """Return the first JSON object, or an empty dict when there is none.

    Bracketed prose and closed reasoning blocks before it are skipped. Raises
    ValueError when the JSON is malformed or the reasoning never ended. It does
    not look further then, because a cut-off reply could quote an action the
    model never chose.
    """
    position = 0
    while opening := _OPENING.search(response, position):
        start = opening.start()
        if opening[0] == _THINK:
            end = response.find(_END_THINK, start)
            if end < 0:
                raise ValueError("reasoning block never closed")
            position = end + len(_END_THINK)
        elif prose := _PROSE_BRACKETS.match(response, start):
            # A reasoning tag inside the brackets still opens a block.
            position = start + 1 if _THINK in prose[0] else prose.end()
        else:
            decoder = json.JSONDecoder(object_pairs_hook=_without_nulls)
            data, _ = decoder.raw_decode(response, start)
            if isinstance(data, list):
                data = next((entry for entry in data if isinstance(entry, dict) and entry), {})
            return data
    return {}


def _is_done_flag(key: str, value: object) -> bool:
    """True for "done" used as a flag. A flag written as text is not an answer,
    so it cannot finish a run."""
    return key == "done" and str(value).strip().lower() in ("true", "false")


def _shorthand(data: dict) -> tuple[str, dict] | None:
    """Read {"done": "the answer"} and {"click": {...}}, where the key is the action.

    None when no key names an action, when two do, or when the string disagrees
    with the field it stands for.
    """
    # Count every named action before judging its value, so a malformed second
    # one still makes the reply ambiguous.
    named = {
        key: value
        for key, value in data.items()
        if key in _ACTIONS and not _is_done_flag(key, value)
    }
    if len(named) != 1:
        return None
    [(key, value)] = named.items()
    if isinstance(value, dict):
        return key, value
    field = _SHORTHAND_FIELDS.get(key)
    args = data.get("args", {})
    if field is None or not isinstance(value, str) or not value.strip() or not isinstance(args, dict):
        return None
    if any(given.get(field, value) != value for given in (args, data)):
        return None
    return key, {**args, field: value}


def _unpack(data: dict) -> tuple[object, dict, dict]:
    action = data.get("action")
    payload = data
    if isinstance(action, dict):
        payload = action
        action = payload.get("type", payload.get("action"))
    if not action:
        if data.get("done") is True or data.get("status") == "done":
            action = "done"
        elif isinstance(data.get("type"), str):
            action = data["type"]
        elif shorthand := _shorthand(data):
            return *shorthand, data
    args = payload.get("args", {})
    return action, args, payload


def parse_action(response: str) -> LLMResponse:
    """Use one precedence rule for nested fields, flat fields and an actions wrapper.

    A refused reply has no action, and its thought says what was wrong.
    """

    def invalid(message):
        return LLMResponse(message, None, {}, False, raw_response=response)

    try:
        envelope = _object(response)
    except (ValueError, RecursionError):
        return invalid("JSON parse error")
    if not envelope:
        return invalid("Failed to parse response - no JSON found")

    data = envelope
    if "actions" in data:
        items = data["actions"]
        if not isinstance(items, list) or not items or not isinstance(items[0], dict):
            return invalid("Expected a first action object")
        data = items[0]
    action, raw_args, payload = _unpack(data)
    if not isinstance(action, str) or not action.strip() or not isinstance(raw_args, dict):
        return invalid("Expected an action name and arguments")
    action = normalize_action(action)
    if action not in _ACTIONS:
        return invalid(f"Unsupported action. Use one of {', '.join(sorted(_ACTIONS))}")
    done = action == "done"
    for obj in (data, envelope, payload):
        if isinstance(obj.get("done"), bool) and obj["done"] != done:
            return invalid("Conflicting completion flags")
    if any(key.startswith("_") for key in raw_args):
        return invalid("Internal action arguments are reserved")
    args = raw_args.copy()
    for field in _FIELDS:
        if field in payload:
            args.setdefault(field, payload[field])
        if field in data:
            args.setdefault(field, data[field])
        if field in ("result", "reason") and field in envelope:
            args.setdefault(field, envelope[field])
    for obj in (envelope, data, payload, args):
        if "element" not in obj:
            continue
        value = obj["element"]
        if isinstance(value, str) and re.fullmatch(r"[0-9]{1,9}", value.strip()):
            value = int(value.strip())
        if type(value) is not int or value < 1:
            return invalid("Expected a positive element ID")
        if args.get("_element_id", value) != value:
            return invalid("Conflicting element IDs")
        args["_element_id"] = value
    for field in ("text", "url", "selector", "key", "direction", "reason"):
        if field in args and not isinstance(args[field], str):
            return invalid(f"Expected a string for {field}")
    if "submit" in args and not isinstance(args["submit"], bool):
        return invalid("Expected a boolean submit flag")
    if action == "type":
        if "text" not in args or (not args["text"] and args.get("submit", True)):
            return invalid("Expected text before submitting a field")
        if "selector" in args and not args["selector"].strip():
            return invalid("Expected a non-empty field selector")
    if action == "scroll":
        amount = args.get("amount", 500)
        if isinstance(amount, str) and re.fullmatch(r"[0-9]{1,9}", amount.strip()):
            amount = args["amount"] = int(amount.strip())
        if type(amount) is not int:
            return invalid("Expected a whole number for scroll amount")
        if abs(amount) > _MAX_SCROLL_PIXELS:
            args["amount"] = _MAX_SCROLL_PIXELS if amount > 0 else -_MAX_SCROLL_PIXELS
    if action == "wait":
        seconds = args.get("seconds", 1)
        if (
            type(seconds) not in (int, float)
            or not 0 <= seconds <= 60
            or not math.isfinite(seconds)
        ):
            return invalid("Expected a wait between 0 and 60 seconds")
    thought = envelope.get("thought", data.get("thought", args.get("reason", "")))
    reason = args.get("reason", "Goal complete" if done else None)
    return LLMResponse(
        thought if isinstance(thought, str) else "",
        action,
        args,
        done,
        reason if isinstance(reason, str) else None,
        response,
    )
