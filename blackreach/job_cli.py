"""A local HTTP client for the asynchronous Blackreach gateway."""

import http.client
import ipaddress
import json
import os
import re
import time
from functools import wraps
from pathlib import Path
from urllib.parse import urlsplit

import click

from blackreach.logging import redact_log_text
from blackreach.requirement_cli import options_to_requirements, requirement_options
from blackreach.run_status import answer_text, describe_run

_JOB_ID = re.compile(r"[0-9a-f]{8}")
_MAX_RESPONSE_BYTES = 4 * 1024 * 1024
_REQUEST_TIMEOUT = 10
_RUN_STATES = ("success", "paused", "max_steps", "interrupted", "stopped", "error")
_REASONS = (
    "goal_complete",
    "paused",
    "max_steps",
    "interrupted",
    "startup_error",
    "initialization_failed",
    "state_load_failed",
    "stale_checkpoint",
    "checkpoint_busy",
    "client_busy",
    "artifact_changed",
    "invalid_request",
    "log_write_failed",
    "permanent_error",
    "browser_start_failed",
    "navigation_failed",
    "state_save_failed",
    "cleanup_failed",
)
_MESSAGES = {
    "invalid_gateway": "Set BLACKREACH_HTTP_URL to a loopback HTTP origin, without a path.",
    "invalid_key": "Check BLACKREACH_API_KEY or its configured key file.",
    "unavailable": "Cannot reach the local gateway. Check that blackreach-server is running.",
    "request_timeout": "The gateway did not answer in time. Check job status before retrying.",
    "invalid_response": "The local gateway returned an invalid job response.",
    "redirect": "The gateway returned a redirect. Check BLACKREACH_HTTP_URL.",
    "invalid_request": "Check the job options and decision budget.",
    "invalid_requirements": "Check the requested completion requirements.",
    "invalid_max_steps": "Use a total above steps already taken, up to 200.",
    "goal_too_long": "The goal is over the gateway's length limit. Shorten it.",
    "request_too_large": "The request is over the gateway's size limit. Shorten the goal.",
    "unauthorized": "The gateway refused authentication. Check the API key.",
    "host_not_allowed": "The gateway rejected the configured host.",
    "job_not_found": "The job is unknown or no longer retained.",
    "not_running": "Only a running job can accept a pause.",
    "not_resumable": "This job has no available continuation.",
    "already_resumed": "This job already has a continuation.",
    "job_store_unavailable": "The gateway cannot commit job state. Check its journal.",
    "service_restarted": "The gateway restarted before the job finished. Inspect prior effects.",
    "gateway_error": "The gateway could not process this request.",
}


class _JobError(Exception):
    def __init__(self, code: str, message: str | None = None, child: str | None = None):
        self.data = {"code": code, "error": message or _MESSAGES[code]}
        if child:
            self.data.update(job_id=child, next_action=f"blackreach jobs status {child}")
        super().__init__(self.data["error"])


def _address() -> tuple[str, int]:
    value = os.environ.get("BLACKREACH_HTTP_URL", "http://127.0.0.1:7434")
    try:
        parsed = urlsplit(value)
        host = parsed.hostname or ""
        port = parsed.port
        authority = f"[{host}]" if ":" in host else host
        if port is not None:
            authority += f":{port}"
        if (
            parsed.scheme != "http"
            or parsed.path not in ("", "/")
            or port == 0
            or parsed.netloc.lower() != authority
            or re.search(r"[\s\\%?#\x00-\x1f]", value)
        ):
            raise ValueError
        # Never resolve a configured name or inherit a system proxy.
        address = ipaddress.ip_address("127.0.0.1" if host == "localhost" else host)
        if not address.is_loopback:
            raise ValueError
        return str(address), port or 80
    except ValueError:
        raise _JobError("invalid_gateway") from None


def _key() -> str:
    token = os.environ.get("BLACKREACH_API_KEY", "").strip()
    path = os.environ.get("BLACKREACH_API_KEY_FILE")
    if not token and path:
        try:
            token = Path(path).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise _JobError("invalid_key") from None
        if not token:
            raise _JobError("invalid_key")
    if not token.isascii() or not token.isprintable():
        raise _JobError("invalid_key")
    return token


def _checked_id(value: object) -> bool:
    return isinstance(value, str) and _JOB_ID.fullmatch(value) is not None


def _path(job_id: str) -> str:
    if not _checked_id(job_id):
        raise _JobError(
            "invalid_request", "Use the eight lowercase hexadecimal digits of a job ID."
        )
    return f"/jobs/{job_id}"


def _request(path: str, payload: dict | None = None, *, timeout: float = _REQUEST_TIMEOUT) -> dict:
    """One direct request. No redirect handling and no retries of state changes."""
    host, port = _address()
    token = _key()
    headers = {"Accept": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    connection = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        connection.request("GET" if body is None else "POST", path, body=body, headers=headers)
        with connection.getresponse() as response:
            status = response.status
            if 300 <= status < 400:
                raise _JobError("redirect")
            raw = response.read(_MAX_RESPONSE_BYTES + 1)
    except TimeoutError:
        raise _JobError("request_timeout") from None
    except (http.client.HTTPException, OSError):
        raise _JobError("unavailable") from None
    finally:
        connection.close()

    try:
        data = json.loads(raw) if len(raw) <= _MAX_RESPONSE_BYTES else None
    except (ValueError, UnicodeError, RecursionError):
        data = None
    if status != (200 if body is None else 202):
        code = data.get("code") if isinstance(data, dict) else None
        if not isinstance(code, str) or code not in _MESSAGES:
            code = {
                400: "invalid_request",
                401: "unauthorized",
                404: "job_not_found",
                413: "request_too_large",
                421: "host_not_allowed",
                503: "job_store_unavailable",
            }.get(status, "gateway_error")
        child = data.get("job_id") if code == "already_resumed" else None
        raise _JobError(code, child=child if _checked_id(child) else None)
    if not isinstance(data, dict) or not _checked_id(data.get("job_id")):
        raise _JobError("invalid_response")
    job_id = data["job_id"]
    if body is None:
        valid = path == _path(job_id) and data.get("status") in (
            "pending",
            "running",
            "done",
            "failed",
        )
    elif path.endswith("/pause"):
        valid = (
            path == f"{_path(job_id)}/pause"
            and data.get("status") == "running"
            and data.get("pause_requested") is True
        )
    else:
        valid = data.get("status") == "pending"
        if path.endswith("/resume"):
            parent = data.get("parent_job_id")
            valid = (
                valid
                and _checked_id(parent)
                and parent != job_id
                and path == f"/jobs/{parent}/resume"
            )
    if not valid:
        raise _JobError("invalid_response")
    return _summary(data, token)


def _safe_text(value: str, token: str) -> str:
    if token:
        value = value.replace(token, "[REDACTED]")
    return "".join(c for c in redact_log_text(value) if c.isprintable() or c == "\n")


def _sources(metadata: object, token: str) -> list[dict]:
    sources = metadata.get("sources") if isinstance(metadata, dict) else None
    result = []
    for item in sources if isinstance(sources, list) else []:
        if not isinstance(item, dict):
            continue
        label, url = item.get("id"), item.get("url")
        if not isinstance(label, str) or not re.fullmatch(r"S[0-9]+", label):
            continue
        if not isinstance(url, str) or not url.isprintable() or "\\" in url:
            continue
        try:
            parsed = urlsplit(url)
            if (
                parsed.scheme not in ("http", "https")
                or not parsed.hostname
                or parsed.username is not None
            ):
                continue
        except ValueError:
            continue
        result.append(
            {
                "id": label,
                "url": _safe_text(parsed._replace(query="", fragment="").geturl(), token),
                "query_omitted": bool(parsed.query) or item.get("query_omitted") is True,
            }
        )
    return result


def _include_file_proof(data: dict, result: dict, token: str) -> None:
    """Export receipts only for exact, safe names. Never bind hashes to a shortened path."""
    from blackreach.verify_receipt import is_receipt_filename, receipt_criteria

    metadata = data.get("metadata", {})
    if not isinstance(metadata, dict):
        raise _JobError("invalid_response")
    hashes = metadata.get("download_hashes")
    if hashes is None:
        return  # Older workers supplied a display list only.
    if not isinstance(hashes, dict):
        raise _JobError("invalid_response")
    names = data.get("downloads", [])
    if not names and not hashes:
        return
    if (
        not isinstance(names, list)
        or names != result.get("downloads")
        or not all(is_receipt_filename(name) for name in names)
        or len(set(names)) != len(names)
        or set(names) != set(hashes)
    ):
        raise _JobError("invalid_response")
    if any(
        not isinstance(value, str)
        or not re.fullmatch(r"[0-9a-fA-F]{64}", value)
        or (token and token in value)
        for value in hashes.values()
    ):
        raise _JobError("invalid_response")
    try:
        policy, minimum, items = receipt_criteria(data, metadata)
    except (TypeError, ValueError):
        raise _JobError("invalid_response") from None
    if token and policy.sha256 and token in policy.sha256:
        raise _JobError("invalid_response")
    result["download_hashes"] = {name: digest.lower() for name, digest in hashes.items()}
    if minimum is not None:
        result["completion_plan"] = {**policy.to_dict(), "minimum_files": minimum}
        if any(item.types for item in items) and not policy.expected_type:
            # `blackreach verify` needs the formats. Names and goal text stay private.
            result["completion_plan"]["items"] = [
                {"minimum": item.minimum, "types": list(item.types)} for item in items
            ]


def _summary(data: dict, token: str) -> dict:
    """Select public result fields. Never copy raw diagnostics, request data or secrets."""
    job_id, status = data["job_id"], data["status"]
    result = {"job_id": job_id, "status": status}
    run_status = data.get("run_status")
    success = data.get("success")
    if status in ("done", "failed"):
        if (
            type(success) is not bool
            or (status == "failed" and success)
            or (
                run_status is not None
                and (
                    run_status not in _RUN_STATES
                    or (run_status == "error") != (status == "failed")
                    or (run_status == "success") != success
                )
            )
        ):
            raise _JobError("invalid_response")
    elif run_status is not None or success is not None:
        raise _JobError("invalid_response")
    for field in ("parent_job_id", "resumed_by_job_id"):
        if field in data:
            if not _checked_id(data[field]) or data[field] == job_id:
                raise _JobError("invalid_response")
            result[field] = data[field]
    for field in ("success", "paused", "pause_requested", "resumable"):
        if type(data.get(field)) is bool:
            result[field] = data[field]
    for field in ("steps_taken", "max_steps", "actions_taken", "pages_visited"):
        if type(data.get(field)) is int and data[field] >= 0:
            result[field] = data[field]
    if data.get("run_status") in _RUN_STATES:
        result["run_status"] = data["run_status"]
    if data.get("stop_reason") in _REASONS:
        result["stop_reason"] = data["stop_reason"]
    if data.get("error_code") in ("service_restarted", "job_store_unavailable"):
        result["error_code"] = data["error_code"]
        result["errors"] = [_MESSAGES[result["error_code"]]]
    elif status == "failed" or data.get("errors"):
        reason = describe_run({"stop_reason": result.get("stop_reason")})["reason"]
        result["errors"] = [reason or "The worker reported an error. Check the local session log."]
    # Finalization can fail after the model supplied an answer. Keep that
    # evidence alongside the failure without reflecting raw worker diagnostics.
    has_answer = status == "done" or (
        status == "failed"
        and run_status == "error"
        and result.get("stop_reason") in ("cleanup_failed", "log_write_failed", "artifact_changed")
    )
    if has_answer and isinstance(data.get("result"), str) and data["result"]:
        result["result"] = _safe_text(data["result"], token)
    if isinstance(data.get("downloads"), list):
        result["downloads"] = [
            _safe_text(Path(item).name, token).replace("\n", " ")
            for item in data["downloads"]
            if isinstance(item, str)
        ]
    _include_file_proof(data, result, token)
    sources = _sources(data.get("metadata"), token)
    if sources:
        result["sources"] = sources

    child = result.get("resumed_by_job_id")
    used = result.get("steps_taken")
    if child:
        result["next_action"] = f"blackreach jobs status {child}"
    elif status in ("pending", "running"):
        result["next_action"] = f"blackreach jobs wait {job_id}"
    elif (
        result.get("resumable")
        and used is not None
        and used < 200
        and not success
        and run_status in _RUN_STATES
        and not data.get("error_code")
        and type(data.get("session_id")) is int
        and 0 < data["session_id"] < 2**63
    ):
        result["next_action"] = f"blackreach jobs resume {job_id} --steps {min(used + 20, 200)}"
    return result


def _print_result(result: dict) -> None:
    if "error" in result:
        click.echo(result["error"], err=True)
    else:
        click.echo(f"Job {result['job_id']}  {result['status']}")
    if result.get("parent_job_id"):
        click.echo(f"Continues {result['parent_job_id']}")
    if result.get("resumed_by_job_id"):
        click.echo(f"Continued by {result['resumed_by_job_id']}")
    if result.get("timed_out"):
        click.echo("Wait timed out. No cancellation was sent.")
    if result.get("pause_requested") and result.get("status") == "running":
        click.echo("Pause requested. Check the final outcome for a saved checkpoint.")
    if result.get("run_status"):
        reason = result.get("stop_reason")
        detail = f" ({reason})" if reason and reason != result["run_status"] else ""
        click.echo(f"Run {result['run_status']}{detail}")
    if "success" in result:
        click.echo("Goal complete" if result["success"] else "Goal incomplete")
    if "steps_taken" in result:
        steps = str(result["steps_taken"])
        if "max_steps" in result:
            steps += f" of {result['max_steps']}"
        if "actions_taken" in result:
            steps += f"    Actions {result['actions_taken']}"
        click.echo(f"Decisions {steps}")
    if result.get("result"):
        click.echo("\n" + answer_text(result))
    for name in result.get("downloads", []):
        click.echo(f"Downloaded {name}")
    for error in result.get("errors", []):
        click.echo(error)
    if (
        result.get("resumable")
        and result.get("steps_taken", 0) >= 200
        and not result.get("next_action")
    ):
        click.echo("The gateway's 200-decision limit has been reached.")
    if result.get("next_action"):
        click.echo(result["next_action"])


@click.group()
def jobs():
    """Start and control jobs on the local blackreach-server gateway."""


def _command(function):
    """Give all job commands the same safe error and JSON output contract."""

    @jobs.command()
    @click.option("--json", "json_output", is_flag=True, help="Print one JSON result.")
    @wraps(function)
    def invoke(json_output, **kwargs):
        try:
            result = function(**kwargs)
        except _JobError as exc:
            result = exc.data
        except KeyboardInterrupt:
            result = {
                "code": "interrupted",
                "error": "Client interrupted. Check the job before retrying.",
            }
        if json_output:
            click.echo(json.dumps(result, ensure_ascii=False))
        else:
            _print_result(result)
        if "error" in result:
            raise click.exceptions.Exit(130 if result.get("code") == "interrupted" else 1)
        if function.__name__ == "wait":
            if result.get("timed_out"):
                raise click.exceptions.Exit(3)
            if result["status"] == "failed" or result.get("run_status") == "error":
                raise click.exceptions.Exit(1)
            if result.get("run_status") == "interrupted":
                raise click.exceptions.Exit(130)
            if not result.get("success"):
                raise click.exceptions.Exit(2)

    return invoke


@_command
@click.argument("goal")
@click.option("--start-url", help="Open this starting page for the new job.")
@click.option("--steps", "-s", type=click.IntRange(1, 200), default=60, show_default=True)
@requirement_options
def start(goal, start_url, steps, **options):
    """Queue GOAL and return immediately with a job ID."""
    if not goal.strip():
        raise _JobError("invalid_request", "Supply a non-empty goal.")
    payload = {"goal": goal, "max_steps": steps}
    if start_url:
        payload["start_url"] = start_url
    try:
        requirements = options_to_requirements(**options)
        if requirements is not None:
            requirements.resolve(goal)
            payload["requirements"] = requirements.to_dict()
    except ValueError as exc:
        raise _JobError("invalid_requirements", str(exc)) from None
    return _request("/browse", payload)


@_command
@click.argument("job_id")
def status(job_id):
    """Show the latest recorded outcome without waiting."""
    return _request(_path(job_id))


@_command
@click.argument("job_id")
@click.option(
    "--timeout",
    type=click.IntRange(1, 3600),
    default=60,
    show_default=True,
    help="Maximum wait in seconds.",
)
@click.option(
    "--interval",
    type=click.IntRange(1, 30),
    default=2,
    show_default=True,
    help="Seconds between polls.",
)
def wait(job_id, timeout, interval):
    """Poll until the job stops or the wait expires. Never cancel the job."""
    path = _path(job_id)
    deadline = time.monotonic() + timeout
    result = {
        "job_id": job_id,
        "status": "unknown",
        "next_action": f"blackreach jobs status {job_id}",
    }
    while (remaining := deadline - time.monotonic()) > 0:
        try:
            result = _request(path, timeout=min(_REQUEST_TIMEOUT, remaining))
        except _JobError as exc:
            if exc.data["code"] == "request_timeout" and remaining <= _REQUEST_TIMEOUT:
                break
            raise
        if result["status"] in ("done", "failed"):
            return result
        time.sleep(max(0, min(interval, deadline - time.monotonic())))
    return {**result, "timed_out": True}


@_command
@click.argument("job_id")
def pause(job_id):
    """Request a pause at the next decision boundary."""
    return _request(f"{_path(job_id)}/pause", {})


@_command
@click.argument("job_id")
@click.option(
    "--steps", "-s", type=click.IntRange(1, 200), required=True, help="New total decision budget."
)
def resume(job_id, steps):
    """Continue a stopped job. Use a total above the steps already taken."""
    return _request(f"{_path(job_id)}/resume", {"max_steps": steps})
