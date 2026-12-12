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


def normalize_action(action: str) -> str:
    name = action.strip().lower()
    return _ALIASES.get(name, name)


def _object(response: str) -> dict:
    """Accept fences and prose around JSON, preserving literal braces inside strings."""
    text = response.strip()
    if text.startswith(("{", "[")):
        start = 0
    else:
        match = re.search(r"\{|\[\s*\{", text)
        if not match:
            return {}
        start = match.start()
    data, _ = json.JSONDecoder().raw_decode(text, start)
    if isinstance(data, list):
        data = next((entry for entry in data if isinstance(entry, dict) and entry), {})
    return data if isinstance(data, dict) else {}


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
        else:
            for key in data:
                if key in _ACTIONS and isinstance(data[key], dict):
                    return key, data[key], data
    args = payload.get("args", {})
    return action, args, payload


def parse_action(response: str) -> LLMResponse:
    """Use one precedence rule for nested fields, flat fields and an actions wrapper."""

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
        return invalid("Unsupported action")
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
            value = int(value)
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
    if action == "scroll" and type(args.get("amount", 500)) is not int:
        return invalid("Expected a whole number for scroll amount")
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
