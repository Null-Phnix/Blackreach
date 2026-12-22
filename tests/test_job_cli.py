"""Local CLI checks. A private gateway never starts its background agent."""

import importlib.util
import json
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from click.testing import CliRunner

from blackreach import job_cli

JOB = "deadbeef"
CHILD = "c0ffee42"
KEY = "fixture-only-key"


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(tmp_path / "files"))
    monkeypatch.setenv("BLACKREACH_API_KEY", KEY)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setenv("BLACKREACH_HTTP_URL", "http://127.0.0.1:1")


def invoke(*args, exit_code=0):
    result = CliRunner().invoke(job_cli.jobs, args)
    assert result.exit_code == exit_code, (result.output, result.exception)
    return result.output


def as_json(*args, exit_code=0):
    return json.loads(invoke(*args, "--json", exit_code=exit_code))


@pytest.fixture
def transport(monkeypatch):
    """Stub the socket boundary and record each method, path, body and timeout."""
    responses = []
    calls = []

    def connection(host, port, *, timeout):
        client = MagicMock()

        def request(method, path, body, headers):
            calls.append((host, port, timeout, method, path, body, headers))

        def getresponse():
            status, body = responses.pop(0)
            response = MagicMock(status=status)
            response.__enter__.return_value = response
            response.read.return_value = (
                body if isinstance(body, bytes) else json.dumps(body).encode()
            )
            return response

        client.request.side_effect = request
        client.getresponse.side_effect = getresponse
        return client

    monkeypatch.setattr(job_cli.http.client, "HTTPConnection", connection)
    return SimpleNamespace(calls=calls, responses=responses)


def test_authenticated_loopback_gateway_round_trip(monkeypatch, tmp_path):
    """Use the real HTTP and Flask routes with synthetic job state and no browser."""
    from werkzeug.serving import make_server

    path = Path(__file__).parents[1] / "mcp_server" / "blackreach_http_server.py"
    spec = importlib.util.spec_from_file_location("fixture_cli_gateway", path)
    gateway = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, gateway)
    spec.loader.exec_module(gateway)
    monkeypatch.setattr(gateway, "_start_worker", lambda: None)
    server = make_server("127.0.0.1", 0, gateway.app)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
    thread.start()
    try:
        monkeypatch.setenv("BLACKREACH_HTTP_URL", f"http://localhost:{server.server_port}/")
        monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
        monkeypatch.setenv("http_proxy", "http://127.0.0.1:1")
        monkeypatch.setenv("NO_PROXY", "")
        monkeypatch.delenv("BLACKREACH_API_KEY")
        assert as_json("status", JOB, exit_code=1)["code"] == "unauthorized"
        key_path = tmp_path / "synthetic-key"
        key_path.write_text(KEY + "\n")
        monkeypatch.setenv("BLACKREACH_API_KEY_FILE", str(key_path))
        first = as_json(
            "start",
            "Read the report",
            "--steps",
            "3",
            "--start-url",
            "https://example.test/",
            "--min-sources",
            "2",
            "--require-answer",
        )
        parent = first["job_id"]
        assert first["status"] == "pending" and parent in first["next_action"]
        with gateway._jobs_lock:
            job = gateway._jobs[parent]
            assert job["requirements"] == {"minimum_sources": 2, "require_answer": True}
            assert job["max_steps"] == 3 and job["start_url"] == "https://example.test/"
            job["status"] = gateway.JobStatus.RUNNING
        assert as_json("pause", parent)["pause_requested"] is True
        with gateway._jobs_lock:
            gateway._jobs[parent].update(
                status="done",
                success=False,
                run_status="paused",
                stop_reason="paused",
                paused=True,
                resumable=True,
                session_id=3,
                steps_taken=1,
                actions_taken=1,
            )
        assert as_json("wait", parent, exit_code=2)["run_status"] == "paused"
        child = as_json("resume", parent, "--steps", "4")
        assert child["parent_job_id"] == parent and child["job_id"] != parent
        assert gateway._jobs[child["job_id"]]["session_id"] == 3
        duplicate = as_json("resume", parent, "--steps", "5", exit_code=1)
        assert duplicate["code"] == "already_resumed" and duplicate["job_id"] == child["job_id"]
        assert (
            as_json("status", parent)["next_action"] == f"blackreach jobs status {child['job_id']}"
        )
        assert not (tmp_path / "memory.db").exists()
    finally:
        server.shutdown()
        thread.join(timeout=5)
        server.server_close()


@pytest.mark.parametrize(
    "value",
    [
        "https://127.0.0.1:7434",
        "http://example.test:7434",
        "http://127.0.0.1:0",
        "http://127.0.0.1:65536",
        "http://user:fixture-private@localhost",
        "http://localhost/path",
        "http://localhost?key=fixture-private",
        "http://localhost#fragment",
        "http://[::1",
        "http://localhost\\@example.test/",
        "http://localhost\n",
        "http://[::1%zone]/",
    ],
)
def test_only_a_loopback_http_origin_is_allowed(monkeypatch, transport, value):
    monkeypatch.setenv("BLACKREACH_HTTP_URL", value)
    data = as_json("status", JOB, exit_code=1)
    assert data["code"] == "invalid_gateway"
    assert "fixture-private" not in str(data) and not transport.calls


def test_no_redirect_or_retry_and_no_server_text(transport):
    transport.responses.append(
        (307, {"error": "fixture-private", "location": "http://elsewhere.test"})
    )
    data = as_json("start", "Read this page", exit_code=1)
    assert data["code"] == "redirect" and "fixture-private" not in str(data)
    assert len(transport.calls) == 1


@pytest.mark.parametrize("contents", [None, b"", b"\xff", b"one\r\nInjected: two"])
def test_invalid_configured_key_fails_before_network(monkeypatch, tmp_path, transport, contents):
    monkeypatch.delenv("BLACKREACH_API_KEY")
    path = tmp_path / "fixture-private-path"
    if contents is not None:
        path.write_bytes(contents)
    monkeypatch.setenv("BLACKREACH_API_KEY_FILE", str(path))
    data = as_json("status", JOB, exit_code=1)
    assert data["code"] == "invalid_key" and "fixture-private" not in str(data)
    assert "Injected" not in str(data) and not transport.calls


def test_start_uses_direct_key_and_canonical_shared_requirements(monkeypatch, transport):
    monkeypatch.delenv("BLACKREACH_HTTP_URL")
    monkeypatch.setenv("BLACKREACH_API_KEY_FILE", "/does/not/exist")
    transport.responses.append((202, {"job_id": JOB, "status": "pending"}))
    output = invoke(
        "start",
        "Read it",
        "--min-files",
        "1",
        "--expect-type",
        "PDF",
        "--sha256",
        "F" * 64,
    )
    assert JOB in output and "pending" in output and KEY not in output
    host, port, timeout, method, path, body, headers = transport.calls[0]
    assert (host, port, timeout, method, path) == ("127.0.0.1", 7434, 10, "POST", "/browse")
    assert headers["Authorization"] == f"Bearer {KEY}"
    assert json.loads(body) == {
        "goal": "Read it",
        "max_steps": 60,
        "requirements": {"minimum_files": 1, "expected_type": "pdf", "sha256": "f" * 64},
    }


def test_keyless_ipv6_loopback_and_no_creation_overrides(monkeypatch, transport):
    monkeypatch.setenv("BLACKREACH_HTTP_URL", "http://[::1]:7434/")
    monkeypatch.delenv("BLACKREACH_API_KEY")
    transport.responses.append((202, {"job_id": JOB, "status": "pending"}))
    as_json("start", "Read it")
    host, port, _, _, _, body, headers = transport.calls[0]
    assert host == "::1" and port == 7434 and "Authorization" not in headers
    assert json.loads(body) == {"goal": "Read it", "max_steps": 60}


@pytest.mark.parametrize(
    "args",
    [
        ("status", "../jobs"),
        ("wait", "not-an-id"),
        ("pause", "00000000?token=bad"),
        ("resume", "17", "--steps", "5"),
        ("start", " "),
        ("start", "Download two PDFs", "--sha256", "a" * 64),
        ("start", "Read it", "--expect-type", "malformed"),
    ],
)
def test_bad_requests_never_reach_transport(transport, args):
    data = as_json(*args, exit_code=1)
    assert data["code"] in {"invalid_request", "invalid_requirements"}
    assert not transport.calls


def test_resume_budget_and_session_override_are_checked_locally(transport):
    for options in ([], ["--steps", "201"], ["--steps", "3", "--session-id", "5"]):
        invoke("resume", JOB, *options, exit_code=2)
    assert not transport.calls


def test_status_preserves_evidence_and_suppresses_unsafe_text(transport):
    job = {
        "job_id": JOB,
        "status": "done",
        "run_status": "success",
        "success": True,
        "steps_taken": 3,
        "actions_taken": 1,
        "max_steps": 10,
        "stop_reason": "goal_complete",
        "result": f"Answer [S3] {KEY} \x1b[31m api_key=fixture-private",
        "goal": "fixture-private",
        "downloads": ["/private/path/report.pdf"],
        "metadata": {
            "sources": [
                {"id": "S3", "url": "https://example.test/page?key=fixture-private#secret"},
                {"id": "S4", "url": "https://user:fixture-private@example.test/"},
                {"id": "S5", "url": "javascript:fixture-private"},
            ]
        },
    }
    transport.responses.extend([(200, job), (200, job)])
    data = as_json("status", JOB)
    output = invoke("status", JOB)
    assert data["sources"] == [
        {"id": "S3", "url": "https://example.test/page", "query_omitted": True}
    ]
    assert data["downloads"] == ["report.pdf"] and "Goal complete" in output
    assert (
        "Decisions 3 of 10" in output and "[S3] https://example.test/page (query omitted)" in output
    )
    for text in (str(data), output):
        assert KEY not in text and "fixture-private" not in text and "\x1b" not in text


@pytest.mark.parametrize(
    ("status", "body", "code"),
    [
        (401, b"fixture-private", "unauthorized"),
        (409, {"code": "not_resumable", "error": "fixture-private"}, "not_resumable"),
        (413, b"Request Entity Too Large, fixture-private", "request_too_large"),
        (500, {"code": "fixture-private", "error": "fixture-private"}, "gateway_error"),
        (200, b"not JSON: fixture-private", "invalid_response"),
        (200, {"job_id": CHILD, "status": "pending"}, "invalid_response"),
        (200, {"job_id": JOB, "status": "fixture-private"}, "invalid_response"),
        (200, {"job_id": JOB, "status": "done", "resumed_by_job_id": "../bad"}, "invalid_response"),
    ],
)
def test_unknown_or_malformed_responses_are_not_reflected(transport, status, body, code):
    transport.responses.append((status, body))
    data = as_json("status", JOB, exit_code=1)
    assert data["code"] == code
    assert "fixture-private" not in str(data) and KEY not in str(data)


def test_terminal_errors_are_local_descriptions_and_service_restarts_stay_separate(transport):
    failed = {
        "job_id": JOB,
        "status": "failed",
        "success": False,
        "errors": ["fixture-private"],
        "stop_reason": "state_load_failed",
        "run_status": "error",
    }
    restarted = {
        "job_id": JOB,
        "status": "failed",
        "success": False,
        "error_code": "service_restarted",
    }
    transport.responses.extend([(200, failed), (200, restarted)])
    output = invoke("status", JOB)
    assert "Saved progress could not be read" in output and "fixture-private" not in output
    data = as_json("wait", JOB, exit_code=1)
    assert "run_status" not in data and data["error_code"] == "service_restarted"


@pytest.mark.parametrize(
    ("run_status", "status", "success", "exit_code"),
    [
        ("success", "done", True, 0),
        ("max_steps", "done", False, 2),
        ("paused", "done", False, 2),
        ("interrupted", "done", False, 130),
        ("error", "failed", False, 1),
    ],
)
def test_wait_polls_to_a_terminal_outcome(
    monkeypatch, transport, run_status, status, success, exit_code
):
    transport.responses.extend(
        [
            (200, {"job_id": JOB, "status": "running"}),
            (
                200,
                {
                    "job_id": JOB,
                    "status": status,
                    "run_status": run_status,
                    "success": success,
                    "steps_taken": 192,
                    "resumable": not success,
                    "session_id": 3,
                },
            ),
        ]
    )
    monkeypatch.setattr(job_cli, "time", SimpleNamespace(monotonic=lambda: 1, sleep=lambda _: None))
    data = as_json("wait", JOB, "--interval", "1", exit_code=exit_code)
    assert data["run_status"] == run_status
    assert [call[3] for call in transport.calls] == ["GET", "GET"]
    if not success:
        assert data["next_action"] == f"blackreach jobs resume {JOB} --steps 200"


def test_wait_times_out_without_cancelling_or_overrunning_budget(monkeypatch, transport):
    clock = [20]

    def sleep(seconds):
        clock[0] += seconds

    monkeypatch.setattr(job_cli, "time", SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    transport.responses.extend([(200, {"job_id": JOB, "status": "running"})] * 2)
    data = as_json("wait", JOB, "--timeout", "3", "--interval", "2", exit_code=3)
    assert data["timed_out"] and data["status"] == "running" and clock == [23]
    assert [(call[2], call[3]) for call in transport.calls] == [(3, "GET"), (1, "GET")]


def test_no_impossible_resume_suggestion_at_the_limit(transport):
    transport.responses.append(
        (
            200,
            {
                "job_id": JOB,
                "status": "done",
                "run_status": "max_steps",
                "success": False,
                "steps_taken": 200,
                "resumable": True,
                "session_id": 3,
            },
        )
    )
    text = invoke("status", JOB)
    assert "200-decision limit" in text and "jobs resume" not in text


@pytest.mark.parametrize(
    "response",
    [
        {"status": "failed", "success": True},
        {"status": "done", "success": True, "run_status": "error"},
        {"status": "running", "success": True},
        {"status": "done", "success": False, "run_status": "success"},
    ],
)
def test_contradictory_outcome_can_never_report_completion(transport, response):
    transport.responses.append((200, {"job_id": JOB, **response}))
    assert as_json("wait", JOB, exit_code=1)["code"] == "invalid_response"


def test_wait_interruption_and_network_timeout_do_not_claim_an_outcome(monkeypatch):
    connection = MagicMock()
    monkeypatch.setattr(job_cli.http.client, "HTTPConnection", lambda *args, **kwargs: connection)
    connection.getresponse.side_effect = [
        TimeoutError("fixture-private"),
        KeyboardInterrupt(),
        OSError("fixture-private"),
    ]
    timed_out = as_json("wait", JOB, "--timeout", "1", exit_code=3)
    assert timed_out["status"] == "unknown" and timed_out["timed_out"]
    assert timed_out["next_action"] == f"blackreach jobs status {JOB}"
    assert as_json("wait", JOB, exit_code=130)["code"] == "interrupted"
    error = as_json("start", "Read it", exit_code=1)
    assert error["code"] == "unavailable" and "fixture-private" not in str(error)
    assert connection.request.call_count == 3 and connection.close.call_count == 3


@pytest.mark.parametrize(
    ("args", "response"),
    [
        (["pause", JOB], {"job_id": JOB, "status": "running"}),
        (
            ["resume", JOB, "--steps", "2"],
            {"job_id": JOB, "parent_job_id": JOB, "status": "pending"},
        ),
        (
            ["resume", JOB, "--steps", "3"],
            {"job_id": CHILD, "parent_job_id": "feed0000", "status": "pending"},
        ),
    ],
)
def test_controls_validate_the_acknowledged_link_and_action(transport, args, response):
    transport.responses.append((202, response))
    assert as_json(*args, exit_code=1)["code"] == "invalid_response"


def test_registered_command_does_not_start_interactive_setup(transport, monkeypatch):
    from blackreach.cli import cli

    setup = MagicMock()
    monkeypatch.setattr("blackreach.cli.run_first_time_setup", setup)
    monkeypatch.setattr("blackreach.cli.is_first_run", lambda: True)
    transport.responses.append((200, {"job_id": JOB, "status": "running"}))
    result = CliRunner().invoke(cli, ["jobs", "status", JOB, "--json"])
    assert result.exit_code == 0 and json.loads(result.output)["job_id"] == JOB
    setup.assert_not_called()


@pytest.mark.parametrize(
    "name, hashes",
    [
        ("../paper.pdf", {"paper.pdf": "a" * 64}),
        ("/private/report.pdf", {"/private/report.pdf": "a" * 64}),
        ("file.txt", {"file.txt": "not-a-hash"}),
        ("report.pdf", {"another.pdf": "a" * 64}),
        ("data.pdf", {"data.pdf": "a" * 64, "extra.pdf": "a" * 64}),
        ("control\nname", {"control\nname": "a" * 64}),
    ],
)
def test_receipt_is_not_rebound_to_a_sanitized_or_different_name(transport, name, hashes):
    transport.responses.append(
        (
            200,
            {
                "job_id": JOB,
                "status": "done",
                "run_status": "success",
                "success": True,
                "downloads": [name],
                "metadata": {"download_hashes": hashes},
            },
        )
    )
    response = as_json("status", JOB, exit_code=1)
    assert response["code"] == "invalid_response"
    assert "download_hashes" not in response and "private" not in response["error"]


def test_mixed_formats_are_exported_without_names_or_goal_text(transport):
    item = {"exact": True, "names": ["hidden-annotation"], "text": "hidden-annotation"}
    items = [
        {"minimum": 1, "types": ["pdf"], **item},
        {"minimum": 2, "types": ["epub"], **item},
    ]
    plan = {"minimum_files": 3, "expected_type": None, "items": items}
    metadata = {"download_hashes": {"paper.pdf": "a" * 64}, "completion_plan": plan}
    job = {"job_id": JOB, "status": "done", "run_status": "success", "success": True}
    transport.responses.append((200, {**job, "downloads": ["paper.pdf"], "metadata": metadata}))
    response = as_json("status", JOB)
    assert response["completion_plan"]["items"] == [
        {"minimum": 1, "types": ["pdf"]},
        {"minimum": 2, "types": ["epub"]},
    ]
    assert "hidden-annotation" not in str(response)


def test_receipt_exports_no_extra_worker_fields(transport):
    name = "paper.pdf"
    transport.responses.append(
        (
            200,
            {
                "job_id": JOB,
                "status": "done",
                "run_status": "success",
                "success": True,
                "downloads": [name],
                "metadata": {
                    "download_hashes": {name: "A" * 64},
                    "completion_plan": {
                        "minimum_files": 1,
                        "expected_type": "pdf",
                        "minimum_sources": 0,
                        "require_answer": False,
                    },
                    "private_note": "hidden-annotation",
                    "checkpoint_id": "hidden-annotation",
                },
            },
        )
    )
    response = as_json("status", JOB)
    assert response["download_hashes"] == {name: "a" * 64}
    assert response["completion_plan"] == {
        "minimum_files": 1,
        "expected_type": "pdf",
        "sha256": None,
    }
    assert "hidden-annotation" not in str(response)
