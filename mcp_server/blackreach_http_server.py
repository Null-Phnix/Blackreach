"""
Blackreach HTTP Server — Async Job Queue Architecture

Runs Blackreach as a persistent Flask server with full network access.
Start this ONCE from your terminal, then Claude Code's MCP can call it over localhost.

Usage:
  python -m mcp_server.blackreach_http_server

Runs on: http://localhost:7434  (7432 is owned by the Huginn/BlackCrawl container)

Architecture:
  - POST /browse, /search, /scrape-jobs  → returns job_id immediately (non-blocking)
  - GET  /jobs/{job_id}                  → poll for result
  - POST /jobs/{job_id}/pause            → request a stop between decisions
  - POST /jobs/{job_id}/resume           → queue one continuation of a saved run
  - GET  /jobs                           → list all jobs
  - GET  /health                         → server status

Why async jobs?
  Claude Code MCP tool calls time out after ~30 seconds.
  Blackreach can take 2-5 minutes. The MCP tool submits the job and polls for completion.
"""
import json
import logging
import os
import queue
import re
import sys
import threading
import time
import uuid
from enum import Enum
from pathlib import Path

from flask import Flask, jsonify, request, send_from_directory

from blackreach.agent_format import RE_URL
from blackreach.api import ApiConfig, BlackreachAPI, BrowseResult, safe_browse_error
from blackreach.private_files import private_folder
from blackreach.run_requirements import RunRequirements
from blackreach.runtime_info import runtime_info
from blackreach.server import (
    MAX_REQUEST_BYTES,
    _bearer_matches,
    _browser_request_is_cross_site,
    _is_loopback_host_header,
    ensure_network_bind_requires_api_key,
    text_too_long,
)
from blackreach.ssrf import local_endpoint, read_local_starts, spells_private_host

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = MAX_REQUEST_BYTES
_RUNTIME = runtime_info()
logger = logging.getLogger(__name__)


def _load_api_key() -> str:
    direct = os.environ.get("BLACKREACH_API_KEY", "").strip()
    if direct:
        return direct
    key_file = os.environ.get("BLACKREACH_API_KEY_FILE")
    if not key_file:
        return ""
    try:
        token = Path(key_file).read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise RuntimeError(f"Cannot read BLACKREACH_API_KEY_FILE {key_file}: {exc}") from exc
    if not token:
        raise RuntimeError(f"BLACKREACH_API_KEY_FILE {key_file} is empty")
    return token


_API_KEY = _load_api_key()


def _local_starts_or_exit() -> frozenset[str]:
    try:
        return read_local_starts(os.environ.get("BLACKREACH_LOCAL_STARTS", ""))
    except ValueError as exc:
        print(f"Blackreach did not start. BLACKREACH_LOCAL_STARTS: {exc}.", file=sys.stderr)
        raise SystemExit(78) from None  # EX_CONFIG: the systemd unit does not start again after it.


# The private hosts and ports a job may start on. A caller of this service
# is not the person at the machine, so none is open unless the operator names it.
_LOCAL_STARTS = _local_starts_or_exit()


@app.before_request
def authenticate_request():
    """Health stays probeable; every stateful or data-bearing route is authenticated.

    With no key, the process is only safe while it is bound to loopback. A page
    can still reach that listener by pointing its own name at 127.0.0.1, and the
    browser then sends that name in Host. Only loopback Host values are accepted.
    A page can also request 127.0.0.1 directly. Host is then loopback, and a
    text/plain or form POST needs no preflight, so a cross-site Origin is rejected.
    """
    if request.path == "/health":
        return None
    if not _API_KEY:
        if not _is_loopback_host_header(request.headers.get("Host", "")):
            return jsonify({
                "error": "Host not allowed without BLACKREACH_API_KEY",
                "code": "host_not_allowed",
            }), 421
        if _browser_request_is_cross_site(
            request.headers.get("Origin", ""),
            request.headers.get("Sec-Fetch-Site", ""),
        ):
            return jsonify({
                "error": "Cross-site request not allowed without BLACKREACH_API_KEY",
                "code": "cross_site_not_allowed",
            }), 403
        return None
    if not _bearer_matches(request.headers.get("Authorization", ""), _API_KEY):
        return jsonify({"error": "unauthorized", "code": "unauthorized"}), 401
    return None

# Use project root relative to this file
_PROJECT_ROOT = Path(__file__).resolve().parent.parent
DOWNLOAD_DIR = Path(
    os.environ.get("BLACKREACH_DOWNLOAD_DIR") or _PROJECT_ROOT / "downloads"
).expanduser().absolute()
_MEMORY_DB = Path(os.environ.get("BLACKREACH_MEMORY_DB") or "./memory.db").expanduser()
# The files a user asked for are theirs to share, so this folder keeps the mode it has.
DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)

# Per-job page screenshots, captured each step so clients (Mimir) can show a
# live view of what the agent is doing.
_SHOT_DIR = DOWNLOAD_DIR / "_shots"
try:
    private_folder(_SHOT_DIR)
except OSError as exc:
    print(f"Blackreach did not start. The folder for screenshots cannot be used: {exc}.", file=sys.stderr)
    raise SystemExit(78) from None
_JOB_ID_RE = re.compile(r"^[0-9a-f]{8}$")
_CHECKPOINT_ID_RE = re.compile(r"^[0-9a-f]{32}$")
_MAX_STEPS = 200


def _job_screenshot_path(job_id: str) -> Path:
    """Return the owned screenshot path for one generated job identifier."""
    if not _JOB_ID_RE.fullmatch(job_id):
        raise ValueError("invalid job id")
    return _SHOT_DIR / f"{job_id}.png"


# ─── Job Store ────────────────────────────────────────────────────────────────

class JobStatus(str, Enum):
    PENDING  = "pending"
    RUNNING  = "running"
    DONE     = "done"
    FAILED   = "failed"


_jobs: dict[str, dict] = {}  # job_id → job dict
_job_queue: queue.Queue[str] = queue.Queue()
_jobs_lock = threading.Lock()
_worker_thread: threading.Thread | None = None
_STATE_FILE = Path(
    os.environ.get(
        "BLACKREACH_JOB_STATE_FILE",
        "~/.local/state/blackreach/jobs.json",
    )
).expanduser()
# A journal that could not be read stays refused, so it is never overwritten.
# A failed write is tried again by the next change or health check.
_load_error: str | None = None
_write_error: str | None = None
try:
    _MAX_RETAINED_JOBS = max(
        10, int(os.environ.get("BLACKREACH_MAX_RETAINED_JOBS", "500"))
    )
except ValueError:
    _MAX_RETAINED_JOBS = 500


class JobStateError(RuntimeError):
    """The on-disk agent job journal could not be read or committed."""


@app.errorhandler(JobStateError)
def handle_job_state_error(_error):
    return jsonify({
        "error": "agent job journal is unavailable",
        "code": "job_store_unavailable",
    }), 503


@app.errorhandler(413)
def handle_request_too_large(_error):
    return jsonify({
        "error": f"the request body is over {MAX_REQUEST_BYTES} bytes",
        "code": "request_too_large",
    }), 413


def _refuse_long_text(name: str, text: str):
    """Return the 413 answer for a goal or query over the limit, or None."""
    error = text_too_long(name, text)
    return (jsonify({"error": error, "code": "goal_too_long"}), 413) if error else None


def _refuse_private_start(goal: str, start_url: str | None):
    """A 400 for a job that would start on a private address the operator has not named, else None."""
    for address in (start_url, *RE_URL.findall(goal)):
        if not spells_private_host(address):
            continue
        endpoint = local_endpoint(address)
        if endpoint and endpoint in _LOCAL_STARTS:
            continue
        named = endpoint or address
        return jsonify({
            "error": (
                f"{named} is a private address. This service opens one only when its "
                "operator has named the host and port in BLACKREACH_LOCAL_STARTS."
            ),
            "code": "private_start_refused",
        }), 400
    return None


def _persist_jobs_locked() -> None:
    """Atomically persist the current job snapshot. Caller holds _jobs_lock."""
    global _write_error
    if _load_error:
        raise JobStateError(_load_error)

    temp_path = None
    try:
        _STATE_FILE.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temp_path = _STATE_FILE.with_name(
            f".{_STATE_FILE.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        payload = {
            "version": 1,
            "jobs": list(_jobs.values()),
        }
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(temp_path, flags, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            # ASCII escapes: a lone surrogate from a page or a caller has no UTF-8 form.
            json.dump(payload, handle, indent=2, default=str)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_path, _STATE_FILE)
        _STATE_FILE.chmod(0o600)
        directory_descriptor = os.open(
            _STATE_FILE.parent,
            os.O_RDONLY | getattr(os, "O_DIRECTORY", 0),
        )
        try:
            os.fsync(directory_descriptor)
        finally:
            os.close(directory_descriptor)
    except (OSError, TypeError, ValueError) as exc:
        if _write_error is None:  # Health checks retry, so log only the first failure.
            logger.exception("Could not persist Blackreach job state to %s", _STATE_FILE)
        _write_error = "agent job journal is not writable"
        try:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise JobStateError(_write_error) from exc
    _write_error = None


def _persist_background_update_locked() -> None:
    """Keep a terminal outcome pollable in memory even on journal failure."""
    try:
        _persist_jobs_locked()
    except JobStateError:
        # Health reports the degraded store. No job starts until a write succeeds.
        pass


def _load_jobs() -> None:
    """Load retained results and mark interrupted work explicitly failed."""
    global _load_error
    if not _STATE_FILE.exists():
        return

    try:
        payload = json.loads(_STATE_FILE.read_text(encoding="utf-8"))
        if not isinstance(payload, dict) or payload.get("version") != 1:
            raise ValueError("unsupported agent job journal schema")
        records = payload.get("jobs", [])
        if not isinstance(records, list):
            raise ValueError("jobs must be an array")

        loaded = {}
        recovered = False
        now = time.time()
        for record in records:
            if not isinstance(record, dict) or not record.get("job_id"):
                raise ValueError("invalid agent job journal record")
            job = dict(record)
            if not isinstance(job["job_id"], str) or not _JOB_ID_RE.fullmatch(job["job_id"]):
                raise ValueError("invalid agent job id")
            if job["job_id"] in loaded:
                raise ValueError("duplicate agent job id")
            for field in ("parent_job_id", "resumed_by_job_id"):
                if field in job and (
                    not isinstance(job[field], str)
                    or not _JOB_ID_RE.fullmatch(job[field])
                    or job[field] == job["job_id"]
                ):
                    raise ValueError("invalid continuation link")
            if job.get("status") not in {
                JobStatus.PENDING,
                JobStatus.RUNNING,
                JobStatus.DONE,
                JobStatus.FAILED,
            }:
                raise ValueError("invalid agent job status")
            if job.get("status") in (JobStatus.PENDING, JobStatus.RUNNING):
                job.update({
                    "status": JobStatus.FAILED,
                    "finished_at": now,
                    "success": False,
                    "resumable": False,
                    "paused": False,
                    "error_code": "service_restarted",
                    "errors": ["Blackreach restarted before this job completed"],
                })
                recovered = True
            loaded[str(job["job_id"])] = job

        # Retention can remove either endpoint. If both remain they must agree,
        # or a missing parent claim could allow the same checkpoint to run twice.
        for job in loaded.values():
            parent = loaded.get(job.get("parent_job_id"))
            child = loaded.get(job.get("resumed_by_job_id"))
            if parent and parent.get("resumed_by_job_id") != job["job_id"]:
                raise ValueError("unclaimed continuation")
            if child and child.get("parent_job_id") != job["job_id"]:
                raise ValueError("inconsistent continuation link")

        retained = sorted(
            loaded.values(),
            key=lambda job: job.get("finished_at", job.get("created_at", 0)),
        )[-_MAX_RETAINED_JOBS:]
        _jobs.update({str(job["job_id"]): job for job in retained})
        if recovered or len(retained) != len(loaded):
            with _jobs_lock:
                _persist_background_update_locked()
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        _load_error = "agent job journal could not be loaded"
        logger.exception("Could not load Blackreach job state from %s", _STATE_FILE)


_load_jobs()


def _make_api(max_steps: int = 60) -> BlackreachAPI:
    return BlackreachAPI(ApiConfig(
        download_dir=DOWNLOAD_DIR,
        memory_db=_MEMORY_DB,
        local_starts=_LOCAL_STARTS,
        headless=True,
        max_steps=max_steps,
        verbose=True,
    ))


def _pause_requested(job_id: str) -> bool:
    """Read the committed request at the agent's next decision boundary."""
    with _jobs_lock:
        job = _jobs.get(job_id, {})
        return job.get("status") == JobStatus.RUNNING and job.get("pause_requested") is True


def _resume_run(api: BlackreachAPI, agent, job: dict) -> BrowseResult:
    session_id = job["session_id"]
    checkpoint_id = job.get("resume_checkpoint_id")
    if checkpoint_id is not None:
        # The agent compares this ID against the very snapshot it will execute.
        return api.resume(
            session_id, max_steps=job["max_steps"], expected_checkpoint_id=checkpoint_id
        )

    # Old journals have no checkpoint ID. Fail closed if the database changed
    # or a different client advanced this session since the original run.
    try:
        state = agent.persistent_memory.load_session_state(session_id)
    except Exception:
        state = None
    if (
        not isinstance(state, dict)
        or state.get("checkpoint_id") is not None
        or not isinstance(state.get("legacy_checkpoint_id"), str)
        or not _CHECKPOINT_ID_RE.fullmatch(state["legacy_checkpoint_id"])
        or type(state.get("session_id")) is not int
        or state["session_id"] != session_id
        or state.get("goal") != job["goal"]
        or type(state.get("current_step")) is not int
        or state["current_step"] != job["resume_steps_taken"]
        or state.get("requirements") != job.get("requirements")
    ):
        return BrowseResult(
            success=False, goal=job["goal"], session_id=session_id, status="error",
            stop_reason="state_load_failed" if not state else "stale_checkpoint",
            errors=["Saved checkpoint is unavailable or no longer matches this job."],
            failures=1,
        )
    # The guarded read must match this preflight, even for old journals.
    return api.resume(
        session_id, max_steps=job["max_steps"],
        expected_checkpoint_id=state["legacy_checkpoint_id"],
    )


def _run_job(job_id: str) -> None:
    with _jobs_lock:
        job = _jobs.get(job_id)
        if not job or job.get("status", JobStatus.PENDING) != JobStatus.PENDING:
            return  # Never dispatch a stale or duplicate queue entry.
        job["status"] = JobStatus.RUNNING
        job["started_at"] = time.time()
        try:
            _persist_jobs_locked()
        except JobStateError:
            job.update({
                "status": JobStatus.FAILED, "finished_at": time.time(), "success": False,
                "resumable": False, "error_code": "job_store_unavailable",
                "errors": ["Could not record job start. No browser action was attempted."],
            })
            return

    api = None
    try:
        max_steps = job.get("max_steps", 60)
        api = _make_api(max_steps=max_steps)
        agent = api._get_agent()
        shot_path = _job_screenshot_path(job_id)

        def _grab_shot(*_args):
            try:
                if agent.hand is not None:
                    agent.hand.screenshot(path=str(shot_path))
            except Exception:
                pass  # Best-effort only. Screenshots run on the Playwright thread.

        agent.callbacks.on_step = _grab_shot
        agent.callbacks.on_action = _grab_shot
        agent.callbacks.should_pause = lambda: _pause_requested(job_id)

        if "parent_job_id" in job:
            result = _resume_run(api, agent, job)
            if result.session_id is not None and (
                type(result.session_id) is not int or result.session_id != job["session_id"]
            ):
                raise ValueError("Continuation returned a different session")
        else:
            options = {}
            if "requirements" in job:
                options["requirements"] = RunRequirements.from_dict(job["requirements"])
            result = api.browse(goal=job["goal"], start_url=job.get("start_url"), **options)

        with _jobs_lock:
            _jobs[job_id].update({
                "status": JobStatus.FAILED if result.status == "error" else JobStatus.DONE,
                "finished_at": time.time(),
                "success": result.success,
                "pages_visited": result.pages_visited,
                "steps_taken": result.steps_taken,
                "downloads": result.downloads,
                "errors": result.errors,
                "session_id": job.get("session_id", result.session_id),
                "result": result.result,
                "run_status": result.status,
                "stop_reason": result.stop_reason,
                "resumable": result.resumable,
                "paused": result.paused,
                "actions_taken": result.actions_taken,
                "actions_count_estimated": result.actions_count_estimated,
                "failures": result.failures,
                "metadata": result.metadata,
            })
            _persist_background_update_locked()

    except Exception as exc:
        with _jobs_lock:
            _jobs[job_id].update({
                "status": JobStatus.FAILED,
                "finished_at": time.time(),
                "success": False,
                "run_status": "error",
                "stop_reason": "startup_error" if api is None else "permanent_error",
                "resumable": False,
                "errors": [safe_browse_error(exc)],
            })
            _persist_background_update_locked()
    finally:
        if api is not None:
            try:
                api.close()
            except Exception:
                pass


def _worker_loop():
    """Single background thread that runs jobs one at a time."""
    while True:
        job_id = _job_queue.get()
        try:
            _run_job(job_id)
        finally:
            _job_queue.task_done()


def _start_worker():
    global _worker_thread
    with _jobs_lock:
        if _worker_thread is None or not _worker_thread.is_alive():
            _worker_thread = threading.Thread(
                target=_worker_loop, daemon=True, name="blackreach-worker"
            )
            _worker_thread.start()


def _enqueue_locked(
    goal: str, start_url: str | None, max_steps: int, requirements: dict | None,
    *, parent: dict | None = None,
) -> tuple[str, list[str]]:
    """Commit the pending job, any parent claim and retention as one snapshot."""
    previous_jobs = dict(_jobs)
    # A pruned ID can still be referenced by the other half of a retained link.
    reserved = {
        job.get(key) for job in _jobs.values()
        for key in ("job_id", "parent_job_id", "resumed_by_job_id")
    }
    job_id = uuid.uuid4().hex[:8]
    while job_id in reserved:
        job_id = uuid.uuid4().hex[:8]
    child = {
        "job_id": job_id, "status": JobStatus.PENDING, "goal": goal,
        "start_url": start_url, "max_steps": max_steps, "created_at": time.time(),
    }
    if requirements is not None:
        child["requirements"] = requirements
    if parent is not None:
        parent_id = parent["job_id"]
        child.update({
            "parent_job_id": parent_id, "session_id": parent["session_id"],
            "resume_steps_taken": parent["steps_taken"],
        })
        checkpoint_id = parent.get("metadata", {}).get("checkpoint_id")
        if checkpoint_id is not None:
            child["resume_checkpoint_id"] = checkpoint_id
        # Copy on write. A shallow snapshot cannot roll back an in-place edit.
        _jobs[parent_id] = {**parent, "resumed_by_job_id": job_id}

    removed_job_ids = []
    overflow = len(_jobs) - _MAX_RETAINED_JOBS + 1
    if overflow > 0:
        terminal = sorted(
            (
                job for job in _jobs.values()
                if job.get("status") in (JobStatus.DONE, JobStatus.FAILED)
                and job["job_id"] != child.get("parent_job_id")
            ),
            key=lambda job: job.get("finished_at", job.get("created_at", 0)),
        )
        for old_job in terminal[:overflow]:
            old_id = old_job["job_id"]
            _jobs.pop(old_id)
            removed_job_ids.append(old_id)
    _jobs[job_id] = child
    try:
        _persist_jobs_locked()
    except JobStateError:
        _jobs.clear()
        _jobs.update(previous_jobs)
        raise
    _job_queue.put(job_id)
    return job_id, removed_job_ids


def _start_and_prune(removed_job_ids: list[str]) -> None:
    _start_worker()
    for old_id in removed_job_ids:
        try:
            _job_screenshot_path(old_id).unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove screenshot for expired job %s", old_id)


def _submit_job(
    goal: str, start_url: str | None = None, max_steps: int = 60, *, requirements: dict | None = None,
) -> str:
    with _jobs_lock:
        job_id, removed = _enqueue_locked(goal, start_url, max_steps, requirements)
    _start_and_prune(removed)
    return job_id


def _can_resume(job: dict) -> bool:
    """Only a stopped engine run can vouch for a resumable checkpoint."""
    if job.get("resumable") is not True or job.get("success") is not False or job.get("error_code"):
        return False
    if job.get("status") == JobStatus.FAILED:
        if job.get("run_status") != "error":
            return False
    elif job.get("status") != JobStatus.DONE or job.get("run_status") not in (
        "max_steps", "paused", "interrupted", "stopped",
    ):
        return False

    session_id = job.get("session_id")
    steps = job.get("steps_taken")
    goal = job.get("goal")
    if type(session_id) is not int or not 0 < session_id < 2**63:
        return False
    if type(steps) is not int or steps < 0 or not isinstance(goal, str) or not goal.strip():
        return False
    metadata = job.get("metadata", {})
    if not isinstance(metadata, dict):
        return False
    checkpoint_id = metadata.get("checkpoint_id")
    return checkpoint_id is None or (
        isinstance(checkpoint_id, str) and _CHECKPOINT_ID_RE.fullmatch(checkpoint_id) is not None
    )


# ─── Routes ───────────────────────────────────────────────────────────────────

@app.route("/health", methods=["GET"])
def health():
    """Answer 503 while new jobs are refused, and 200 otherwise."""
    with _jobs_lock:
        if _write_error:
            _persist_background_update_locked()
        degraded = bool(_load_error or _write_error)
        running = sum(1 for j in _jobs.values() if j["status"] == JobStatus.RUNNING)
        pending = sum(1 for j in _jobs.values() if j["status"] == JobStatus.PENDING)
        retained = len(_jobs)
    return jsonify({
        "status": "degraded" if degraded else "ok",
        "service": "blackreach",
        "runtime": _RUNTIME,
        "running": running,
        "pending": pending,
        "retained_jobs": retained,
        "job_store": "degraded" if degraded else "ok",
        "job_store_persistent": True,
    }), 503 if degraded else 200


@app.route("/jobs", methods=["GET"])
def list_jobs():
    with _jobs_lock:
        return jsonify(list(_jobs.values()))


@app.route("/jobs/<job_id>", methods=["GET"])
def get_job(job_id: str):
    with _jobs_lock:
        stored_job = _jobs.get(job_id)
        job = dict(stored_job) if stored_job is not None else None
    if job is None:
        return jsonify({"error": "job not found"}), 404
    return jsonify(job)


@app.route("/jobs/<job_id>/screenshot", methods=["GET"])
def get_job_screenshot(job_id: str):
    """Latest page screenshot for a job (PNG), for a live view of the agent."""
    with _jobs_lock:
        stored_job = _jobs.get(job_id)
        owned_id = stored_job.get("job_id") if isinstance(stored_job, dict) else None
    if not isinstance(owned_id, str) or not _JOB_ID_RE.fullmatch(owned_id):
        return jsonify({"error": "job not found"}), 404
    response = send_from_directory(
        _SHOT_DIR,
        f"{owned_id}.png",
        mimetype="image/png",
    )
    response.headers["Cache-Control"] = "no-store"  # always fetch the newest frame
    return response


@app.route("/jobs/<job_id>/pause", methods=["POST"])
def pause_job(job_id: str):
    """Acknowledge the durable request. Only a later outcome establishes a pause."""
    if request.get_json(silent=True) != {} or request.args:
        return jsonify({"error": "send an empty JSON object", "code": "invalid_request"}), 400
    with _jobs_lock:
        if _load_error:
            raise JobStateError(_load_error)
        job = _jobs.get(job_id)
        if job is None:
            return jsonify({"error": "job not found", "code": "job_not_found"}), 404
        if job["status"] != JobStatus.RUNNING:
            return jsonify({"error": "job is not running", "code": "not_running"}), 409
        if job.get("pause_requested") is not True:
            _jobs[job_id] = {**job, "pause_requested": True}
            try:
                _persist_jobs_locked()
            except JobStateError:
                _jobs[job_id] = job
                raise
    return jsonify({"job_id": job_id, "status": "running", "pause_requested": True}), 202


@app.route("/jobs/<job_id>/resume", methods=["POST"])
def resume_job(job_id: str):
    """Consume a terminal job's resume handle once. No caller-selected session."""
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or set(data) != {"max_steps"} or request.args:
        return jsonify({
            "error": "send only the new total max_steps", "code": "invalid_request",
        }), 400
    max_steps = data["max_steps"]
    if type(max_steps) is not int or not 1 <= max_steps <= _MAX_STEPS:
        return jsonify({
            "error": f"max_steps must be an integer between 1 and {_MAX_STEPS}",
            "code": "invalid_max_steps",
        }), 400
    with _jobs_lock:
        if _load_error:
            raise JobStateError(_load_error)
        parent = _jobs.get(job_id)
        if parent is None:
            return jsonify({"error": "job not found", "code": "job_not_found"}), 404
        if "resumed_by_job_id" in parent:
            return jsonify({
                "error": "job already has a continuation", "code": "already_resumed",
                "job_id": parent["resumed_by_job_id"],
            }), 409
        if not _can_resume(parent):
            return jsonify({"error": "job is not resumable", "code": "not_resumable"}), 409
        if max_steps <= parent["steps_taken"]:
            return jsonify({
                "error": "max_steps must exceed steps_taken", "code": "invalid_max_steps",
            }), 400
        if refusal := _refuse_private_start(parent["goal"], parent.get("start_url")):
            return refusal
        child_id, removed = _enqueue_locked(
            parent["goal"], parent.get("start_url"), max_steps, parent.get("requirements"),
            parent=parent,
        )
    _start_and_prune(removed)
    return jsonify({"job_id": child_id, "status": "pending", "parent_job_id": job_id}), 202


@app.route("/browse", methods=["POST"])
def browse():
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    goal = data.get("goal")
    start_url = data.get("start_url")
    max_steps = data.get("max_steps", 60)
    if not isinstance(goal, str) or not goal.strip():
        return jsonify({"error": "goal is required"}), 400
    if refusal := _refuse_long_text("goal", goal):
        return refusal
    if start_url is not None and not isinstance(start_url, str):
        return jsonify({"error": "start_url must be a string"}), 400
    if refusal := _refuse_private_start(goal, start_url):
        return refusal
    if type(max_steps) is not int or not 1 <= max_steps <= _MAX_STEPS:
        return jsonify({"error": f"max_steps must be an integer between 1 and {_MAX_STEPS}"}), 400

    requirements = None
    if "requirements" in data:
        try:
            requested = RunRequirements.from_dict(data["requirements"])
            requested.resolve(goal)
            requirements = requested.to_dict()
        except ValueError as exc:
            return jsonify({"error": str(exc), "code": "invalid_requirements"}), 400
    job_id = _submit_job(
        goal=goal, start_url=start_url or None, max_steps=max_steps, requirements=requirements,
    )
    return jsonify({"job_id": job_id, "status": "pending"}), 202


@app.route("/search", methods=["POST"])
def search():
    data = request.get_json(force=True, silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "expected a JSON object"}), 400
    query = data.get("query")
    try:
        num_results = int(data.get("num_results", 10))
    except (TypeError, ValueError, OverflowError):
        return jsonify({"error": "num_results must be an integer"}), 400

    if not isinstance(query, str) or not query.strip():
        return jsonify({"error": "query is required"}), 400
    if refusal := _refuse_long_text("query", query):
        return refusal
    if not 1 <= num_results <= 50:
        return jsonify({"error": "num_results must be between 1 and 50"}), 400

    # Primary path: Huginn /v1/seek (fast, no browser). BlackreachAPI.search()
    # is a thin Huginn client — it starts no agent unless we fall back below.
    try:
        sr = _make_api().search(query, max_results=num_results)
    except Exception:
        sr = None
    if sr and sr.results:
        return jsonify({
            "source":      sr.source,
            "query":       query,
            "results":     sr.results,
            "total_found": sr.total_found,
        }), 200

    # Fallback: agent-driven browse search when both Huginn and its direct
    # StarSearch fallback are unavailable.
    goal = (
        f"Search the web for: {query}\n"
        f"Extract the top {num_results} results.\n"
        f"For each result return: title, URL, and a brief description.\n"
        f"Format as a numbered list."
    )
    job_id = _submit_job(goal=goal)
    return jsonify({"job_id": job_id, "status": "pending", "query": query, "source": "agent-fallback"}), 202


@app.route("/scrape-jobs", methods=["POST"])
def scrape_jobs():
    role    = request.args.get("role", "AI engineer")
    site    = request.args.get("site", "wellfound.com")
    filters = request.args.get("filters", "remote")

    goal = (
        f"Go to {site} and search for '{role}' jobs.\n"
        f"Filter by: {filters}.\n"
        f"For each job listing extract: job title, company name, salary range if shown, "
        f"location/remote status, and the direct URL to the job posting.\n"
        f"Return at least 15 results formatted as a numbered list.\n"
        f"If one page doesn't work, try another URL or search approach on the same site."
    )

    if refusal := _refuse_long_text("goal", goal):
        return refusal
    job_id = _submit_job(goal=goal, start_url=f"https://{site}", max_steps=80)
    return jsonify({"job_id": job_id, "status": "pending", "role": role, "site": site}), 202


# ─── Main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    """Entry point for `blackreach-server` console script."""
    import argparse

    from waitress import serve

    parser = argparse.ArgumentParser(description="Blackreach HTTP Server (Async Job Queue)")
    parser.add_argument("--port", type=int, default=7434, help="Port to listen on (default: 7434; 7432 is Huginn/BlackCrawl)")
    parser.add_argument("--host", type=str, default="127.0.0.1", help="Host to bind to (default: 127.0.0.1)")
    parser.add_argument("--threads", type=int, default=4, choices=range(2, 33), metavar="2-32", help="HTTP worker threads (default: 4)")
    parser.add_argument("--no-banner", action="store_true", help="Suppress startup banner")
    args = parser.parse_args()
    ensure_network_bind_requires_api_key(args.host)

    if not args.no_banner:
        print("=" * 60)
        print("Blackreach HTTP Server (Async Job Queue)")
        print(f"Listening on http://{args.host}:{args.port}")
        print("Keep this running while using Claude Code.")
        print("Stop with Ctrl+C")
        print("=" * 60)
    _start_worker()
    # Waitress stores a body before Flask sees it, so it needs the limit as well.
    serve(
        app, host=args.host, port=args.port, threads=args.threads,
        max_request_body_size=MAX_REQUEST_BYTES,
    )


if __name__ == "__main__":
    main()
