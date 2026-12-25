"""A private start address: one host and port, and only where a person or an operator chose it."""

import importlib

import pytest

from blackreach.exceptions import PrivateNetworkError
from blackreach.ssrf import is_private_landing, read_local_starts, refuse_private_visit

START = "http://127.0.0.1:8080/start.html"


@pytest.mark.parametrize("url", [
    "http://127.0.0.1:9000/admin", "http://127.0.0.1/admin", "http://localhost:8080/", "http://10.0.0.5:8080/",
    "http://169.254.169.254/latest/meta-data/", "https://127.0.0.1/",
])
def test_a_local_start_opens_no_other_private_address(url):
    with pytest.raises(PrivateNetworkError, match="only on the host and port"):
        refuse_private_visit(url, START)
    assert is_private_landing(url, START) is True


@pytest.mark.parametrize("url", ["http://127.0.0.1:8080/admin", "http://127.1:8080/", "http://127.0.0.1.:8080/x"])
def test_a_local_start_opens_its_own_host_and_port(url):
    refuse_private_visit(url, START)
    assert is_private_landing(url, START) is False


def test_a_service_refuses_a_local_start_its_operator_did_not_name():
    with pytest.raises(PrivateNetworkError, match="127.0.0.1:8080 is not named"):
        refuse_private_visit(START, START, frozenset())
    with pytest.raises(PrivateNetworkError):
        refuse_private_visit(START, START, read_local_starts("127.0.0.1:9000, [::1]:8080"))
    refuse_private_visit(START, START, read_local_starts("localhost:3000,127.0.0.1:8080"))


@pytest.mark.parametrize("setting", ["127.0.0.1", "example.com:80", "8.8.8.8:53", "127.0.0.1:http", ":80"])
def test_a_setting_that_names_no_private_host_and_port_is_refused(setting):
    with pytest.raises(ValueError, match="not a private host and port"):
        read_local_starts(setting)


def test_the_agent_refuses_an_unnamed_local_start_before_the_browser_connects(tmp_path):
    from unittest.mock import MagicMock

    from blackreach.agent import Agent, AgentConfig

    agent = Agent.__new__(Agent)
    agent.config = AgentConfig(start_url=START, local_starts=frozenset(), memory_db=tmp_path / "m.db")
    agent.hand = MagicMock()
    agent._may_open = lambda _url: True
    with pytest.raises(PrivateNetworkError):
        agent._goto(START)
    agent.hand.goto.assert_not_called()
    agent.config.start_url = "http://127。0。0。1:8080/"
    with pytest.raises(PrivateNetworkError):
        agent._goto(agent.config.start_url)
    agent.hand.goto.assert_not_called()
    agent.config.start_url = "http://127.0.0.1:8080."
    with pytest.raises(PrivateNetworkError):
        agent._goto(agent.config.start_url)
    agent.hand.goto.assert_not_called()


@pytest.fixture
def gateway(monkeypatch, tmp_path):
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(tmp_path / "downloads"))
    monkeypatch.setenv("BLACKREACH_MEMORY_DB", str(tmp_path / "memory.db"))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    import mcp_server.blackreach_http_server as module

    def load(local_starts=""):
        monkeypatch.setenv("BLACKREACH_LOCAL_STARTS", local_starts)
        loaded = importlib.reload(module)
        monkeypatch.setattr(loaded, "_start_worker", lambda: None)
        return loaded

    yield load
    monkeypatch.undo()  # The environment of the other tests comes back before the gateway reads it again.
    importlib.reload(module)


@pytest.mark.parametrize("job", [
    {"goal": "read the page", "start_url": "http://127.0.0.1:8080/admin.html"},
    {"goal": "read the page", "start_url": "http://[::1]:8080/"},
    {"goal": "read the page", "start_url": "http://192.168.1.1/"},
    {"goal": "summarize http://127.0.0.1:8080/admin.html"},
    {"goal": "read the page", "start_url": "http://127。0。0。1:8080/"},
    {"goal": "summarize http://１２７.０.０.１:8080/admin.html"},
    {"goal": "read the page", "start_url": "http://127.0.0.1:8080."},
    {"goal": "read the page", "start_url": "http://①②⑦.0.0.1/"},
])
def test_the_gateway_refuses_a_private_start(gateway, job):
    answer = gateway().app.test_client().post("/browse", json=job)
    assert answer.status_code == 400
    assert answer.get_json()["code"] == "private_start_refused"
    assert "BLACKREACH_LOCAL_STARTS" in answer.get_json()["error"]


def test_the_gateway_takes_a_private_start_its_operator_named(gateway):
    client = gateway("127.0.0.1:8080").app.test_client()
    named = client.post("/browse", json={"goal": "read", "start_url": "http://127.0.0.1:8080/x"})
    other = client.post("/browse", json={"goal": "read", "start_url": "http://127.0.0.1:8081/x"})
    assert (named.status_code, other.status_code) == (202, 400)


def test_the_gateway_does_not_resume_a_job_with_a_private_start(gateway):
    loaded = gateway("127.0.0.1:8080")
    job_id = loaded._submit_job("read", start_url="http://127.0.0.1:8080/x", max_steps=5)
    with loaded._jobs_lock:
        saved = dict(loaded._jobs[job_id])
    loaded = gateway("")
    with loaded._jobs_lock:
        loaded._jobs[job_id] = saved
    monkeypatch_resumable = pytest.MonkeyPatch()
    monkeypatch_resumable.setattr(loaded, "_can_resume", lambda _job: True)
    try:
        saved["steps_taken"] = 1
        answer = loaded.app.test_client().post(f"/jobs/{job_id}/resume", json={"max_steps": 9})
    finally:
        monkeypatch_resumable.undo()
    assert answer.status_code == 400 and answer.get_json()["code"] == "private_start_refused"


def test_the_gateway_does_not_start_with_a_setting_it_cannot_read(gateway, capsys):
    with pytest.raises(SystemExit):
        gateway("127.0.0.1")
    assert "BLACKREACH_LOCAL_STARTS" in capsys.readouterr().err


@pytest.mark.parametrize("setting", [
    "127.0.0.1/admin:9000", "user@127.0.0.1:8080", "127.0.0.1:8080/x", "127.0.0.1:8080?a=1", "127.0.0.1:8080#f",
    "127.0.0.1:0", "127.0.0.1:65536", "127.0.0.1:99999", "http://127.0.0.1:8080", "127.0.0.1:80:90", "[::1]", "::1:8080",
])
def test_a_setting_is_a_host_and_a_port_and_nothing_else(setting):
    with pytest.raises(ValueError, match="not a private host and port"):
        read_local_starts(setting)


def test_a_setting_names_exactly_the_port_that_was_written():
    assert read_local_starts("127.0.0.1:8080, [::1]:3000 ,localhost:65535") == {
        "127.0.0.1:8080", "[::1]:3000", "localhost:65535",
    }


@pytest.mark.parametrize("url", ["ftp://127.0.0.1:8080/x", "gopher://127.0.0.1:8080/", "ws://127.0.0.1:8080/"])
def test_a_local_start_opens_its_host_and_port_for_http_only(url):
    with pytest.raises(PrivateNetworkError, match="only http: and https:"):
        refuse_private_visit(url, START)
    with pytest.raises(PrivateNetworkError):
        refuse_private_visit(url, url)


@pytest.mark.parametrize("landed", ["http://127.0.0.1:99999/", "http://[::1/", "http://127.0.0.1:0/", "http://%zz:80/"])
def test_a_landing_whose_address_cannot_be_read_is_refused_from_a_public_start(landed):
    assert is_private_landing(landed, "https://8.8.8.8/start") is True
    assert is_private_landing(landed, "") is True


@pytest.mark.parametrize("start", [START, "https://8.8.8.8/", ""])
@pytest.mark.parametrize("url", ["http://[::1/", "http://127.0.0.1:99999/x", "http://[fe80::1%25/"])
def test_an_address_that_cannot_be_read_is_refused_as_a_visit_and_not_an_error_of_its_own(url, start):
    with pytest.raises(PrivateNetworkError):
        refuse_private_visit(url, start)
