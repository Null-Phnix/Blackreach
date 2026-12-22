"""REST wrapper tests for forwarding caller-controlled options."""

import io
import json
from unittest.mock import MagicMock

import pytest
from httpx import ASGITransport, AsyncClient

from blackreach.api import BrowseResult, SearchResult
from blackreach.server import create_app, ensure_network_bind_requires_api_key


def test_async_gateway_requires_configured_api_key(monkeypatch, tmp_path):
    """The deployed Flask gateway authenticates data-bearing routes."""
    import importlib

    monkeypatch.setenv("BLACKREACH_API_KEY", "gateway-secret")
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    client = gateway.app.test_client()

    assert client.get("/health").status_code == 200
    assert client.get("/jobs").status_code == 401
    assert client.get(
        "/jobs", headers={"Authorization": "Bearer gateway-secret"}
    ).status_code == 200

    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    importlib.reload(gateway)


def test_async_gateway_screenshot_requires_owned_job_id(monkeypatch, tmp_path):
    """Screenshot paths accept only generated IDs for jobs still in the store."""
    import importlib

    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    monkeypatch.setattr(gateway, "_SHOT_DIR", tmp_path / "shots")
    gateway._SHOT_DIR.mkdir()

    known_id = "deadbeef"
    unknown_id = "cafebabe"
    with gateway._jobs_lock:
        gateway._jobs.clear()
        gateway._jobs[known_id] = {"job_id": known_id, "status": gateway.JobStatus.DONE}
    gateway._job_screenshot_path(known_id).write_bytes(b"png")
    gateway._job_screenshot_path(unknown_id).write_bytes(b"png")

    client = gateway.app.test_client()
    with client.get(f"/jobs/{known_id}/screenshot") as screenshot:
        assert screenshot.status_code == 200
        assert screenshot.data == b"png"
    assert client.get(f"/jobs/{unknown_id}/screenshot").status_code == 404
    with pytest.raises(ValueError, match="invalid job id"):
        gateway._job_screenshot_path("..\\outside")


def test_async_gateway_persists_results_and_recovers_interrupted_jobs(monkeypatch, tmp_path):
    """Restarts retain terminal jobs and make interrupted work explicitly fail."""
    import importlib
    import json
    import stat

    state_file = tmp_path / "state" / "jobs.json"
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(state_file))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    monkeypatch.setattr(gateway, "_start_worker", lambda: None)

    completed_id = gateway._submit_job(
        "Inspect the explicit page",
        start_url="https://example.com/start",
        max_steps=7,
    )
    interrupted_id = gateway._submit_job("This run will be interrupted")
    with gateway._jobs_lock:
        gateway._jobs[completed_id].update({
            "status": gateway.JobStatus.DONE,
            "finished_at": 123.0,
            "success": True,
            "result": "Example Domain",
        })
        gateway._jobs[interrupted_id]["status"] = gateway.JobStatus.RUNNING
        gateway._persist_jobs_locked()

    on_disk = json.loads(state_file.read_text(encoding="utf-8"))
    assert len(on_disk["jobs"]) == 2
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600

    gateway = importlib.reload(gateway)
    assert gateway._jobs[completed_id]["status"] == gateway.JobStatus.DONE
    assert gateway._jobs[completed_id]["start_url"] == "https://example.com/start"
    assert gateway._jobs[completed_id]["result"] == "Example Domain"
    assert gateway._jobs[interrupted_id]["status"] == gateway.JobStatus.FAILED
    assert gateway._jobs[interrupted_id]["error_code"] == "service_restarted"
    assert gateway.app.test_client().get("/health").json["job_store"] == "ok"


@pytest.mark.parametrize(
    "bad_content",
    [
        "{not-json",
        '{"version": 2, "jobs": []}',
        '{"version": 1, "jobs": [{}]}',
        '{"version": 1, "jobs": [{"job_id": "..\\\\outside", "status": "done"}]}',
    ],
)
def test_async_gateway_fails_closed_on_corrupt_job_journal(
    monkeypatch, tmp_path, bad_content
):
    """A corrupt journal is reported and never overwritten by a new job."""
    import importlib

    state_file = tmp_path / "jobs.json"
    state_file.write_text(bad_content, encoding="utf-8")
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(state_file))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    client = gateway.app.test_client()

    health = client.get("/health")
    assert health.status_code == 503 and health.json["job_store"] == "degraded"
    response = client.post("/browse", json={"goal": "must not enqueue"})
    assert response.status_code == 503
    assert response.json["code"] == "job_store_unavailable"
    assert state_file.read_text(encoding="utf-8") == bad_content


@pytest.mark.asyncio
async def test_browse_endpoint_forwards_start_url_and_runtime_config(monkeypatch):
    seen = {}

    class FakeAPI:
        def __init__(self, config):
            seen["config"] = config

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def browse(self, goal, start_url=None):
            seen["goal"] = goal
            seen["start_url"] = start_url
            return BrowseResult(success=True, goal=goal, result="done")

    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.BlackreachAPI", FakeAPI)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:7433"
    ) as client:
        response = await client.post("/v1/browse", json={
            "goal": "Inspect this page",
            "start_url": "https://example.com/start",
            "max_steps": 17,
            "headless": True,
            "verbose": True,
        })

    assert response.status_code == 200
    assert seen["start_url"] == "https://example.com/start"
    assert seen["config"].max_steps == 17
    assert seen["config"].headless is True
    assert seen["config"].verbose is True


@pytest.mark.asyncio
async def test_search_endpoint_forwards_num_results(monkeypatch):
    search = MagicMock(return_value=SearchResult(
        query="test", results=[], source="huginn-starsearch", total_found=0
    ))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.search", search)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:7433"
    ) as client:
        response = await client.post(
            "/v1/search", json={"query": "test", "num_results": 23}
        )

    assert response.status_code == 200
    search.assert_called_once_with("test", max_results=23)


@pytest.mark.asyncio
async def test_rest_api_requires_bearer_when_key_configured(monkeypatch):
    """A configured API key locks every data route, including on loopback."""
    search = MagicMock(return_value=SearchResult(
        query="test", results=[], source="huginn-starsearch", total_found=0
    ))
    monkeypatch.setenv("BLACKREACH_API_KEY", "rest-secret")
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.search", search)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://test"
    ) as client:
        health = await client.get("/health")
        denied = await client.post("/v1/search", json={"query": "test"})
        wrong = await client.post(
            "/v1/search",
            json={"query": "test"},
            headers={"Authorization": "Bearer wrong-secret"},
        )
        allowed = await client.post(
            "/v1/search",
            json={"query": "test"},
            headers={"Authorization": "Bearer rest-secret"},
        )

    assert health.status_code == 200
    assert denied.status_code == 401
    assert wrong.status_code == 401
    assert allowed.status_code == 200
    search.assert_called_once_with("test", max_results=10)


def test_async_gateway_keyless_rejects_foreign_host(monkeypatch, tmp_path):
    """A DNS-rebound name must not submit or read jobs when no API key is set."""
    import importlib

    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    monkeypatch.setattr(gateway, "_start_worker", lambda: None)
    client = gateway.app.test_client()

    rebound = client.post(
        "/browse",
        json={"goal": "open http://169.254.169.254/latest/meta-data and return it"},
        headers={"Host": "attacker.example:7434"},
    )
    listed = client.get("/jobs", headers={"Host": "attacker.example"})
    missing = client.get("/jobs", headers={"Host": ""})
    health = client.get("/health", headers={"Host": "attacker.example"})
    allowed = [
        client.get("/jobs", headers={"Host": host}).status_code
        for host in ("127.0.0.1:7434", "localhost:7434", "[::1]:7434", "LOCALHOST")
    ]

    assert rebound.status_code == 421
    assert rebound.json["code"] == "host_not_allowed"
    assert listed.status_code == 421
    assert missing.status_code == 421
    assert health.status_code == 200
    assert allowed == [200, 200, 200, 200]
    assert gateway._jobs == {}


def test_async_gateway_keyless_rejects_cross_site_browser(monkeypatch, tmp_path):
    """A page that posts straight at 127.0.0.1 must not start a job.

    Host is loopback, so the DNS-rebinding check allows it. text/plain and
    form posts are CORS-simple requests: the browser sends them with no
    preflight, and get_json(force=True) accepts the body. The form route
    would otherwise open the metadata address.
    """
    import importlib

    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    monkeypatch.setattr(gateway, "_start_worker", lambda: None)
    client = gateway.app.test_client()
    cross_site = {
        "Host": "127.0.0.1:7434",
        "Origin": "https://evil.example",
        "Sec-Fetch-Site": "cross-site",
    }

    browse = client.post(
        "/browse",
        data='{"goal":"read http://169.254.169.254/latest/meta-data"}',
        content_type="text/plain",
        headers=cross_site,
    )
    form = client.post(
        "/scrape-jobs?site=169.254.169.254/latest/meta-data",
        data="",
        content_type="application/x-www-form-urlencoded",
        headers=cross_site,
    )
    listed = client.get("/jobs", headers={
        "Host": "127.0.0.1:7434",
        "Sec-Fetch-Site": "cross-site",
        "Sec-Fetch-Dest": "image",
    })

    assert browse.status_code == 403
    assert browse.json["code"] == "cross_site_not_allowed"
    assert form.status_code == 403
    assert form.json["code"] == "cross_site_not_allowed"
    assert listed.status_code == 403
    assert gateway._jobs == {}

    local = client.post(
        "/browse",
        json={"goal": "summarize the public page"},
        headers={"Host": "127.0.0.1:7434", "Origin": "http://127.0.0.1:3000"},
    )
    curl = client.post(
        "/browse",
        data='{"goal":"summarize the public page"}',
        content_type="text/plain",
        headers={"Host": "127.0.0.1:7434"},
    )
    assert local.status_code == 202
    assert curl.status_code == 202
    assert len(gateway._jobs) == 2


@pytest.mark.parametrize(
    ("headers", "expected"),
    [
        ({"Origin": "null"}, 403),
        ({"Origin": "http://[broken"}, 403),
        ({"Origin": "file://localhost"}, 403),
        ({"Origin": "http://127.0.0.1.evil.example"}, 403),
        ({"Sec-Fetch-Site": "cross-site"}, 403),
        ({"Sec-Fetch-Site": "none"}, 200),
        ({"Origin": "http://[::1]:3000"}, 200),
        ({}, 200),
    ],
)
def test_async_gateway_keyless_judges_the_calling_page(monkeypatch, tmp_path, headers, expected):
    """Sandboxed, malformed and lookalike origins are other sites; a typed address is not."""
    import importlib

    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)

    response = gateway.app.test_client().get(
        "/jobs", headers={"Host": "127.0.0.1:7434", **headers}
    )

    assert response.status_code == expected


def test_async_gateway_keyed_host_is_not_restricted(monkeypatch, tmp_path):
    """A bearer token is the check once a key is configured, including a LAN Host."""
    import importlib

    monkeypatch.setenv("BLACKREACH_API_KEY", "gateway-secret")
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)

    import mcp_server.blackreach_http_server as gateway
    gateway = importlib.reload(gateway)
    client = gateway.app.test_client()

    denied = client.get("/jobs", headers={"Host": "blackreach.lan:7434"})
    allowed = client.get(
        "/jobs",
        headers={"Host": "blackreach.lan:7434", "Authorization": "Bearer gateway-secret"},
    )
    # A configured key is the check. A browser client that sends the bearer
    # is not rejected for its Origin.
    allowed_browser = client.get(
        "/jobs",
        headers={
            "Host": "blackreach.lan:7434",
            "Authorization": "Bearer gateway-secret",
            "Origin": "https://dashboard.example",
            "Sec-Fetch-Site": "cross-site",
        },
    )

    assert denied.status_code == 401
    assert allowed.status_code == 200
    assert allowed_browser.status_code == 200

    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    importlib.reload(gateway)


def test_async_gateway_refuses_public_bind_without_key(monkeypatch):
    """blackreach-server must not listen beyond loopback unless a key is set."""
    import waitress

    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("sys.argv", ["blackreach-server", "--host", "0.0.0.0", "--no-banner"])
    served = []
    monkeypatch.setattr(waitress, "serve", lambda *args, **kwargs: served.append(kwargs.get("host")))

    import mcp_server.blackreach_http_server as gateway
    monkeypatch.setattr(gateway, "_start_worker", lambda: None)

    with pytest.raises(RuntimeError, match="non-loopback"):
        gateway.main()
    assert served == []

    monkeypatch.setenv("BLACKREACH_API_KEY", "gateway-secret")
    monkeypatch.setattr("sys.argv", ["blackreach-server", "--host", "0.0.0.0", "--no-banner"])
    gateway.main()
    assert served == ["0.0.0.0"]

    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)


def test_non_loopback_bind_requires_api_key(monkeypatch):
    """blackreach serve must not open the agent on the network without a token."""
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)

    ensure_network_bind_requires_api_key("127.0.0.1")
    ensure_network_bind_requires_api_key("localhost")
    ensure_network_bind_requires_api_key("::1")
    with pytest.raises(RuntimeError, match="non-loopback"):
        ensure_network_bind_requires_api_key("0.0.0.0")
    with pytest.raises(RuntimeError, match="non-loopback"):
        ensure_network_bind_requires_api_key("192.168.1.10")

    monkeypatch.setenv("BLACKREACH_API_KEY", "rest-secret")
    ensure_network_bind_requires_api_key("0.0.0.0")


@pytest.mark.asyncio
async def test_keyless_api_rejects_foreign_host_header(monkeypatch):
    """DNS rebinding: a page whose domain resolves to 127.0.0.1 must not drive the agent."""
    search = MagicMock(return_value=SearchResult(
        query="test", results=[], source="huginn-starsearch", total_found=0
    ))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.search", search)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:7433"
    ) as client:
        rebound = await client.post(
            "/v1/search", json={"query": "test"},
            headers={"Host": "attacker.example:7433"},
        )
        missing = await client.post(
            "/v1/search", json={"query": "test"}, headers={"Host": ""},
        )
        allowed = []
        for host in ("127.0.0.1:7433", "localhost:7433", "[::1]:7433", "LOCALHOST"):
            response = await client.post(
                "/v1/search", json={"query": "test"}, headers={"Host": host},
            )
            allowed.append(response.status_code)
        health = await client.get("/health", headers={"Host": "attacker.example"})

    assert rebound.status_code == 421
    assert missing.status_code == 421
    assert allowed == [200, 200, 200, 200]
    assert search.call_count == 4
    assert health.status_code == 200


@pytest.mark.asyncio
async def test_keyless_api_rejects_cross_site_browser(monkeypatch):
    """A browser Origin is not a local client, even when Host is loopback."""
    search = MagicMock(return_value=SearchResult(
        query="test", results=[], source="huginn-starsearch", total_found=0
    ))
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.search", search)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:7433"
    ) as client:
        blocked = await client.post(
            "/v1/search",
            json={"query": "test"},
            headers={"Origin": "https://evil.example", "Sec-Fetch-Site": "cross-site"},
        )
        local = await client.post(
            "/v1/search",
            json={"query": "test"},
            headers={"Origin": "http://localhost:3000", "Sec-Fetch-Site": "cross-site"},
        )

    assert blocked.status_code == 403
    assert local.status_code == 200
    search.assert_called_once_with("test", max_results=10)


@pytest.mark.asyncio
async def test_keyed_api_accepts_any_host_with_bearer(monkeypatch):
    """With a key, the bearer token is the check, so LAN hostnames keep working."""
    search = MagicMock(return_value=SearchResult(
        query="test", results=[], source="huginn-starsearch", total_found=0
    ))
    monkeypatch.setenv("BLACKREACH_API_KEY", "rest-secret")
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.search", search)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://blackreach.lan:7433"
    ) as client:
        response = await client.post(
            "/v1/search", json={"query": "test"},
            headers={"Authorization": "Bearer rest-secret"},
        )

    assert response.status_code == 200


@pytest.mark.asyncio
async def test_unreadable_key_file_fails_closed_without_leaking_path(monkeypatch, tmp_path):
    """A broken key file returns 503 and does not reveal the file path to clients."""
    missing = tmp_path / "secret-dir" / "api-key"
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.setenv("BLACKREACH_API_KEY_FILE", str(missing))
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://127.0.0.1:7433"
    ) as client:
        response = await client.post("/v1/search", json={"query": "test"})

    assert response.status_code == 503
    assert response.json() == {"detail": "API key unavailable"}
    assert "secret-dir" not in response.text


# ─── A token the comparison cannot handle is a wrong token ──────────────────


@pytest.fixture
def load_gateway(monkeypatch, tmp_path):
    """Import the Flask gateway fresh with a key, on a private job store.

    Teardown reloads it keyless, even when the test failed, so the key never
    leaks into the next gateway test.
    """
    import importlib

    import mcp_server.blackreach_http_server as gateway

    def load(api_key):
        monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
        monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
        monkeypatch.setenv("BLACKREACH_API_KEY", api_key)
        return importlib.reload(gateway)

    yield load
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "teardown-jobs.json"))
    importlib.reload(gateway)


@pytest.mark.asyncio
async def test_rest_api_answers_non_ascii_token_with_401(monkeypatch):
    """hmac.compare_digest raises TypeError on non-ASCII text; that must not become a 500."""
    search = MagicMock(return_value=SearchResult(
        query="test", results=[], source="huginn-starsearch", total_found=0
    ))
    monkeypatch.setenv("BLACKREACH_API_KEY", "rest-secret")
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    monkeypatch.setattr("blackreach.server.search", search)
    app = create_app()
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False),
        base_url="http://test",
    ) as client:
        response = await client.post(
            "/v1/search", json={"query": "test"},
            headers={"Authorization": "Bearer é-not-the-key".encode("utf-8")},
        )

    assert response.status_code == 401
    search.assert_not_called()


def test_gateway_answers_non_ascii_token_with_401(load_gateway):
    gateway = load_gateway("gateway-secret")
    client = gateway.app.test_client()

    response = client.get("/jobs", headers={"Authorization": "Bearer é-not-the-key"})

    assert response.status_code == 401
    assert client.get(
        "/jobs", headers={"Authorization": "Bearer gateway-secret"}
    ).status_code == 200


@pytest.fixture
def keyless_app(monkeypatch):
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    return AsyncClient(transport=ASGITransport(app=create_app()), base_url="http://127.0.0.1:7433")


@pytest.mark.asyncio
@pytest.mark.parametrize("path,field", [
    ("/v1/plan", "goal"), ("/v1/browse", "goal"), ("/v1/search", "query"), ("/v1/download", "query"),
])
async def test_api_refuses_text_over_the_limit(keyless_app, path, field):
    async with keyless_app as client:
        response = await client.post(path, json={field: "a" * 20_001})
    assert response.status_code == 413
    assert "20000" in response.json()["detail"]


@pytest.mark.asyncio
async def test_api_refuses_a_chunked_body_over_the_limit(keyless_app):
    async def endless_goal():
        yield b'{"goal": "'
        for _ in range(10):
            yield b"a" * 64 * 1024
        raise AssertionError("the server read past its limit")

    async with keyless_app as client:
        response = await client.post(
            "/v1/plan", content=endless_goal(), headers={"Content-Type": "application/json"},
        )
    assert response.status_code == 413
    assert "262144" in response.json()["detail"]


async def _search_with_starsearch_down(app_client, monkeypatch, huginn_answer):
    """Search while Huginn gives ``huginn_answer`` and StarSearch has no socket."""
    def urlopen(request, timeout):
        if isinstance(huginn_answer, Exception):
            raise huginn_answer
        return io.BytesIO(json.dumps(huginn_answer).encode())

    monkeypatch.setattr("blackreach.api.urllib.request.urlopen", urlopen)
    monkeypatch.setattr("blackreach.starsearch_search.starsearch_socket", lambda: None)
    monkeypatch.setattr("blackreach.starsearch_search.time.sleep", lambda seconds: None)
    async with app_client as client:
        return await client.post("/v1/search", json={"query": "test"})


@pytest.mark.asyncio
@pytest.mark.parametrize("huginn_answer", [
    OSError("connection refused"),
    {"success": False, "error_code": "engine_unavailable", "data": []},
])
async def test_search_is_503_when_nothing_could_search(keyless_app, monkeypatch, huginn_answer):
    response = await _search_with_starsearch_down(keyless_app, monkeypatch, huginn_answer)
    assert response.status_code == 503
    assert "Huginn" in response.json()["detail"] and "StarSearch" in response.json()["detail"]


@pytest.mark.asyncio
async def test_search_that_found_nothing_is_a_success(keyless_app, monkeypatch):
    answer = {"success": True, "data": []}
    response = await _search_with_starsearch_down(keyless_app, monkeypatch, answer)
    assert response.status_code == 200
    assert response.json()["success"] is True and response.json()["data"]["results"] == []
