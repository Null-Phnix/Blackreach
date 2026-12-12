"""The caller can inspect and enforce the same rules without contacting a provider."""

import json
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from httpx import ASGITransport, AsyncClient

from blackreach import RunRequirements
from blackreach.api import BrowseResult
from blackreach.cli import cli
from blackreach.config import Config
from blackreach.server import create_app

GOAL = "Download a report and summarize the findings"
CHECKSUM = "ab" * 32
OPTIONS = [
    "--min-files",
    "1",
    "--expect-type",
    "PDF",
    "--sha256",
    CHECKSUM,
    "--min-sources",
    "2",
    "--require-answer",
]
REQUIREMENTS = RunRequirements(
    minimum_files=1, expected_type="pdf", sha256=CHECKSUM, minimum_sources=2, require_answer=True
)
URL = "https://example.org/report"


def test_offline_plan_never_creates_memory_or_loads_provider_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    with patch("blackreach.cli.config_manager") as config, patch("blackreach.agent.Agent") as agent:
        response = CliRunner().invoke(cli, ["plan", "--json", *OPTIONS, GOAL])
    assert response.exit_code == 0, response.output
    data = json.loads(response.output)
    assert data["completion_plan"] == REQUIREMENTS.resolve(GOAL).describe()
    assert data["requirements"] == REQUIREMENTS.to_dict()
    assert data["offline"] and not data["started"]
    agent.assert_not_called()
    config.load.assert_not_called()
    assert not list(tmp_path.iterdir())


def test_plan_marks_ambiguous_ranges_and_never_interprets_rich_tags():
    text = CliRunner().invoke(cli, ["plan", "Download chapters 1-10 of [red]Example[/red]"])
    assert text.exit_code == 0
    assert "[red]Example[/red]" in text.output
    assert "unclear" in text.output.lower()
    assert "automatic completion" in text.output.lower()


def test_run_passes_explicit_rules_and_start_url_to_the_agent(tmp_path):
    with (
        patch("blackreach.cli.config_manager") as manager,
        patch("blackreach.agent.Agent") as agent,
    ):
        manager.load.return_value = Config()
        agent.return_value.run.return_value = {"status": "success", "success": True}
        args = [
            "run",
            "--json",
            *OPTIONS,
            "--memory-db",
            str(tmp_path / "custom.db"),
            "--download-dir",
            str(tmp_path / "custom-files"),
            "--start-url",
            URL,
            GOAL,
        ]
        response = CliRunner().invoke(cli, args)
    assert response.exit_code == 0, response.output
    agent.return_value.run.assert_called_once_with(
        GOAL, quiet=True, requirements=REQUIREMENTS, start_url=URL
    )
    config = agent.call_args.kwargs["agent_config"]
    assert config.memory_db == tmp_path / "custom.db"
    assert config.download_dir == tmp_path / "custom-files"


@pytest.mark.parametrize(
    "options",
    [
        ["--resume", "1", "--start-url", URL],
        ["--resume", "1", "--require-answer"],
        ["--resume", "1", "--min-sources", "3"],
        ["--resume", "1", "another goal"],
        ["--checkpoint-id", "foo", "task"],
        ["--sha256", "not-a-digest", "task"],
        ["--sha256", CHECKSUM, "Download 2 PDFs"],
        ["--expect-type", "unknown", "task"],
    ],
)
def test_invalid_cli_start_or_resume_returns_safe_json_before_initializing(options):
    with patch("blackreach.cli.config_manager") as config, patch("blackreach.agent.Agent") as agent:
        response = CliRunner().invoke(cli, ["run", "--json", *options])
    assert response.exit_code == 1
    data = json.loads(response.output)
    assert data["stop_reason"] == "invalid_request" and not data["success"]
    assert "not-a-digest" not in response.output
    agent.assert_not_called()
    config.load.assert_not_called()


def test_cli_passes_checkpoint_pin_to_resume():
    checkpoint_id = "c" * 32
    with (
        patch("blackreach.cli.config_manager") as manager,
        patch("blackreach.agent.Agent") as agent,
    ):
        manager.load.return_value = Config()
        agent.return_value.resume.return_value = {"success": True, "status": "success"}
        response = CliRunner().invoke(
            cli,
            ["run", "--json", "--resume", "19", "--steps", "28", "--checkpoint-id", checkpoint_id],
        )
    assert response.exit_code == 0, response.output
    agent.return_value.resume.assert_called_once_with(
        19, quiet=True, max_steps=28, expected_checkpoint_id=checkpoint_id
    )


def test_invalid_plan_rejects_one_exact_digest_for_a_set():
    response = CliRunner().invoke(
        cli, ["plan", "--json", "--sha256", CHECKSUM, "Download three reports"]
    )
    assert response.exit_code == 1
    assert json.loads(response.output)["stop_reason"] == "invalid_request"


def test_preview_and_api_reject_unknown_requirements_instead_of_ignoring_them():
    with pytest.raises(ValueError):
        RunRequirements.from_dict({"minimum_source": 3})


@pytest.fixture
def local_app(monkeypatch):
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    return ASGITransport(app=create_app())


@pytest.mark.asyncio
async def test_rest_preview_and_execution_accept_the_same_payload(local_app):
    body = {"goal": GOAL, "requirements": REQUIREMENTS.to_dict()}
    with patch("blackreach.server.BlackreachAPI") as factory:
        api = factory.return_value.__enter__.return_value
        api.browse.return_value = BrowseResult(success=True, goal=GOAL, result="fixture")
        async with AsyncClient(transport=local_app, base_url="http://127.0.0.1") as client:
            preview = await client.post("/v1/plan", json=body)
            assert preview.status_code == 200
            factory.assert_not_called()
            observed = preview.json()["data"]
            assert observed["completion_plan"] == REQUIREMENTS.resolve(GOAL).describe()
            response = await client.post("/v1/browse", json={**body, "start_url": URL})
        assert response.status_code == 200
        api.browse.assert_called_once_with(GOAL, start_url=URL, requirements=REQUIREMENTS)


@pytest.mark.parametrize(
    "value",
    [
        {"expected_type": "unknown"},
        {"sha256": "private-marker"},
        {"minimum_files": True},
        {"minimum_source": 2},
    ],
)
@pytest.mark.parametrize("endpoint", ["/v1/browse", "/v1/plan"])
@pytest.mark.asyncio
async def test_rest_malformed_rules_do_not_reach_provider_or_echo_inputs(
    local_app, value, endpoint
):
    with patch("blackreach.server.BlackreachAPI") as factory:
        async with AsyncClient(transport=local_app, base_url="http://127.0.0.1") as client:
            response = await client.post(endpoint, json={"goal": GOAL, "requirements": value})
    assert response.status_code == 422
    assert "private-marker" not in response.text
    factory.assert_not_called()


def test_resumable_json_reads_selected_database_without_returning_actions(tmp_path):
    from blackreach.memory import PersistentMemory, SessionMemory

    path = tmp_path / "selected.db"
    with PersistentMemory(path) as memory:
        sid = memory.start_session("Read the report")
        progress = SessionMemory()
        progress.add_action({"action": "type", "args": {"text": "fixture-private"}})
        revision = memory.save_session_state(sid, "Read the report", 2, URL, progress, max_steps=12)
    result = CliRunner().invoke(cli, ["resumable", "--json", "--memory-db", str(path)])
    assert result.exit_code == 0
    session = json.loads(result.output)["sessions"][0]
    assert session["session_id"] == sid
    assert session["checkpoint_id"] == revision
    assert session["current_step"] == 2 and session["max_steps"] == 12
    assert "memory_json" not in session and "fixture-private" not in result.output


def test_resumable_does_not_create_a_missing_session_database(tmp_path):
    path = tmp_path / "not-yet-created.db"
    response = CliRunner().invoke(
        cli, ["resumable", "--json"], env={"BLACKREACH_MEMORY_DB": str(path)}
    )
    assert json.loads(response.output) == {"success": True, "sessions": []}
    assert not path.exists()


def test_plan_python_entrypoint_matches_cli():
    from blackreach import plan

    response = CliRunner().invoke(cli, ["plan", "--json", *OPTIONS, GOAL])
    assert json.loads(response.output) == plan(GOAL, requirements=REQUIREMENTS)
