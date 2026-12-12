"""A terminal and an HTTP worker may have the same version and different code."""

import importlib
import json
import os
import site
import subprocess
import sys
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from httpx import ASGITransport, AsyncClient

from blackreach import __version__
from blackreach.cli import cli
from blackreach.server import create_app


def doctor(*args, stdin=None):
    with (
        patch("blackreach.cli.check_ollama_running") as provider,
        patch("blackreach.browser.Hand.ensure_awake") as launch,
        patch("blackreach.cli.check_playwright_browsers", return_value=True),
    ):
        response = CliRunner().invoke(cli, ["doctor", "--offline", "--json", *args], input=stdin)
        provider.assert_not_called()
        launch.assert_not_called()
    return response.exit_code, json.loads(response.output)


def test_doctor_uses_imported_package_even_outside_checkout(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "other.git"))
    status, data = doctor()
    assert status == 0
    assert Path(data["package_path"]).resolve() == root / "blackreach"
    if (root / ".git").exists():
        expected = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, env={"PATH": os.environ["PATH"]}, text=True
        ).strip()
        assert data["checkout_revision"] == expected
    assert data["runtime"]["backend"] == "playwright"
    assert data["runtime"]["version"] == __version__
    assert len(data["runtime"]["source_sha256"]) == 64
    assert data["runtime"]["client_importable"] is True
    assert not data["provider_access_tested"] and not data["browser_launch_tested"]


@pytest.mark.asyncio
async def test_both_health_endpoints_share_only_public_runtime_fields(tmp_path, monkeypatch):
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_API_KEY", "fixture-secret")
    import mcp_server.blackreach_http_server as server

    server = importlib.reload(server)
    app = create_app()
    assert app.version == __version__
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://localhost") as client:
        rest = (await client.get("/health")).json()
    gateway = server.app.test_client().get("/health").json
    _, local = doctor()
    for payload in (rest, gateway):
        assert payload["runtime"] == local["runtime"]
        assert set(payload["runtime"]) == {
            "version",
            "source_sha256",
            "backend",
            "client_importable",
        }
        assert "fixture-secret" not in json.dumps(payload)
        assert str(tmp_path) not in json.dumps(payload)
        assert local["package_path"] not in json.dumps(payload)
        assert "checkout_revision" not in payload
    monkeypatch.delenv("BLACKREACH_API_KEY")
    importlib.reload(server)


@pytest.mark.parametrize("kind", ["direct", "suite"])
@pytest.mark.parametrize(
    ("field", "value", "status", "expected"),
    [
        (None, None, 0, "match"),
        ("source_sha256", "0" * 64, 1, "mismatch"),
        ("backend", "starsearch", 1, "mismatch"),
        ("source_sha256", None, 2, "unknown"),
        ("backend", None, 2, "unknown"),
        ("source_sha256", "not-a-digest", 2, "unknown"),
    ],
)
def test_comparison_distinguishes_changed_and_missing_evidence(
    kind, field, value, status, expected
):
    _, current = doctor()
    runtime = current["runtime"]
    if field:
        runtime[field] = value
    health = {"status": "ok", "runtime": runtime}
    if kind == "suite":
        health = {"services": {"blackreach": health}}
    code, data = doctor("--compare-health", "-", stdin=json.dumps(health))
    assert code == status
    assert data["comparison"]["status"] == expected
    if expected == "mismatch":
        assert data["comparison"]["source_match"] == (field != "source_sha256")
        assert data["comparison"]["backend_match"] == (field != "backend")


@pytest.mark.parametrize("sample", ['{"status":"ok"}', "[]", '{"services":null}', "not json"])
def test_missing_or_invalid_health_cannot_claim_parity(sample):
    code, data = doctor("--compare-health", "-", stdin=sample)
    assert code == 2 and data["comparison"]["status"] == "unknown"


def test_source_id_changes_only_with_application_files(tmp_path):
    from blackreach.runtime_info import source_digest

    root = Path(__file__).resolve().parents[1]
    import shutil

    for name, pattern in [
        ("blackreach", "*.py"),
        ("blackreach/extras", "*.py"),
        ("mcp_server", "*.py"),
        ("prompts", "*.txt"),
    ]:
        target = tmp_path / name
        target.mkdir(parents=True)
        for src in (root / name).glob(pattern):
            shutil.copyfile(src, target / src.name)
    original = source_digest(tmp_path)
    assert original and original == source_digest(root)
    (tmp_path / "memory.db").write_bytes(b"not code")
    (tmp_path / "blackreach" / "settings.json").write_text("private")
    assert source_digest(tmp_path) == original
    (tmp_path / "prompts" / "react.txt").write_text("new prompt")
    assert source_digest(tmp_path) != original
    (tmp_path / "blackreach" / "agent.py").unlink()
    assert source_digest(tmp_path) is None


def test_runtime_snapshot_survives_later_file_changes(monkeypatch):
    import blackreach.runtime_info as info

    original = info.runtime_info()
    monkeypatch.setattr(info, "source_digest", lambda root: "f" * 64)
    changed = info.runtime_info()
    assert original == changed and original is not changed
    changed["version"] = "changed"
    assert info.runtime_info() == original


def test_missing_starsearch_client_is_never_reported_as_playwright(tmp_path):
    script = """
import json, sys
sys.modules['starsearch'] = None
from blackreach.runtime_info import runtime_info
print(json.dumps(runtime_info()))
"""
    # Isolate the profile without hiding packages installed by pip --user.
    env = {**os.environ, "BLACKREACH_BROWSER_BACKEND": "starsearch",
           "HOME": str(tmp_path), "PYTHONUSERBASE": site.getuserbase()}
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=env, check=True
    )
    identity = json.loads(result.stdout)
    assert identity["backend"] == "starsearch"
    assert identity["client_importable"] is False


def test_real_agent_result_and_api_metadata_share_the_same_identity(tmp_path):
    from blackreach.agent import Agent, AgentConfig
    from blackreach.api import BlackreachAPI
    from blackreach.runtime_info import runtime_info

    with patch("blackreach.agent.LLM"):
        agent = Agent(agent_config=AgentConfig(memory_db=tmp_path / "test.db", use_adaptive=False))
    try:
        result = agent._finish_run("fixture", "error", "browser_start_failed")
        assert result["runtime"] == runtime_info()
        with patch.object(agent, "run", return_value=result), BlackreachAPI() as api:
            api._agent = agent
            api._initialized = True
            assert api.browse("fixture").metadata["runtime"] == result["runtime"]
    finally:
        agent.persistent_memory.close()


def test_json_startup_error_stays_machine_readable_if_agent_import_fails():
    with patch.dict(sys.modules, {"blackreach.agent": None}):
        response = CliRunner().invoke(cli, ["run", "--json", "test"])
    assert response.exit_code == 1
    data = json.loads(response.output)
    assert data["stop_reason"] == "startup_error"
    assert data["runtime"]["version"] == __version__
