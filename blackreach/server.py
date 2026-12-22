"""
Blackreach REST API Server

FastAPI wrapper around the Blackreach agent programmatic API.
Provides HTTP endpoints for browse, search, download, and page fetch.

Usage:
    blackreach serve                    # Loopback only, default port
    blackreach serve --port 8080        # Custom port
    # Listening beyond loopback requires BLACKREACH_API_KEY.

Or programmatically:
    from blackreach.server import create_app
    app = create_app()
"""

from __future__ import annotations

import asyncio
import hmac
import ipaddress
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from blackreach import __version__
from blackreach.api import (
    ApiConfig,
    BlackreachAPI,
    BrowseResult,
    download,
    get_page,
    safe_browse_error,
    search,
)
from blackreach.exceptions import SearchUnavailableError
from blackreach.run_requirements import RunRequirements, plan
from blackreach.runtime_info import runtime_info
from blackreach.ssrf import read_local_starts

# ─── Config ─────────────────────────────────────────────────────────────────

logger = logging.getLogger(__name__)

DEFAULT_PORT = int(os.getenv("BLACKREACH_PORT", "7433"))
DEFAULT_HOST = "127.0.0.1"
MAX_GOAL_CHARS = 20_000  # About 5,000 tokens, sent to the model again on every step.
MAX_REQUEST_BYTES = 256 * 1024  # Fits the longest goal with every character JSON-escaped.


# ─── Pydantic Models ──────────────────────────────────────────────────────────

class PlanRequest(BaseModel):
    goal: str = Field(..., min_length=1, description="The goal for the agent to accomplish")
    requirements: dict[str, Any] | None = Field(None, description="Caller-specified completion criteria")


class BrowseRequest(PlanRequest):
    start_url: str = Field("", description="Optional starting URL")
    max_steps: int = Field(50, ge=1, le=200, description="Maximum steps before giving up")
    headless: bool = Field(False, description="Run browser headless")
    verbose: bool = Field(False, description="Verbose logging")


class SearchRequest(BaseModel):
    query: str = Field(..., min_length=1, description="Search query string")
    num_results: int = Field(10, ge=1, le=50)


class DownloadRequest(BaseModel):
    query: str = Field(..., min_length=1, description="What to download")
    count: int = Field(1, ge=1, le=20, strict=True)
    expected_type: str | None = None
    sha256: str | None = None


class PageRequest(BaseModel):
    url: str = Field(..., min_length=1, description="URL to fetch")


class ApiResponse(BaseModel):
    success: bool
    data: dict[str, Any]
    elapsed_ms: int


# ─── App Factory ─────────────────────────────────────────────────────────────


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Lifespan: log startup/shutdown."""
    yield
    # Cleanup handled by agent internals


def _load_api_key() -> str:
    """Return the configured bearer token, or empty when auth is not configured.

    A configured key file that cannot be read fails closed. An unset key leaves
    loopback use open, matching the local agent gateway.
    """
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


def _is_loopback_host(host: str) -> bool:
    """True only for hosts that cannot accept off-machine connections."""
    normalized = host.strip().lower()
    if normalized == "localhost":
        return True
    try:
        return ipaddress.ip_address(normalized).is_loopback
    except ValueError:
        return False


def _is_loopback_host_header(host_header: str) -> bool:
    """True when an HTTP Host header names this machine (``host[:port]``)."""
    if not host_header:
        return False
    try:
        hostname = urlsplit(f"//{host_header}").hostname
    except ValueError:
        return False
    return bool(hostname) and _is_loopback_host(hostname)


def _browser_request_is_cross_site(origin: str, sec_fetch_site: str) -> bool:
    """True when this request comes from a page on another site.

    Keyless loopback auth checks Host. A browser can request
    ``http://127.0.0.1`` directly, so that header is loopback, and a
    ``text/plain`` or form POST is sent with no CORS preflight. Those
    requests still carry Origin and Sec-Fetch-Site. curl and the MCP client
    send neither. A loopback Origin is a page already served by this machine.
    """
    value = (origin or "").strip()
    if value:
        if value.lower() == "null":
            return True
        try:
            parts = urlsplit(value)
        except ValueError:
            return True
        if parts.scheme not in ("http", "https") or not _is_loopback_host(parts.hostname or ""):
            return True
        return False
    return (sec_fetch_site or "").strip().lower() == "cross-site"


def _bearer_matches(authorization: str, api_key: str) -> bool:
    """True only for ``Bearer <api_key>``, compared in constant time.

    The values are compared as UTF-8 bytes: ``hmac.compare_digest`` raises
    TypeError on non-ASCII text, which would turn a wrong token into a 500.
    """
    scheme, _, candidate = authorization.partition(" ")
    if scheme.lower() != "bearer" or not candidate or not api_key:
        return False
    return hmac.compare_digest(candidate.encode("utf-8"), api_key.encode("utf-8"))


def ensure_network_bind_requires_api_key(host: str) -> None:
    """Refuse to expose the agent API on a routable address without a token."""
    if _is_loopback_host(host):
        return
    if not _load_api_key():
        raise RuntimeError(
            "Refusing to listen on a non-loopback address without BLACKREACH_API_KEY"
        )


def text_too_long(name: str, text: str) -> str | None:
    """Say why ``text`` is refused as a goal or query, or return None."""
    if len(text) <= MAX_GOAL_CHARS:
        return None
    return f"{name} has {len(text)} characters. The limit is {MAX_GOAL_CHARS}."


def _refuse_long_text(name: str, text: str) -> None:
    if error := text_too_long(name, text):
        raise HTTPException(status_code=413, detail=error)


class _LimitRequestBody:
    """Answer 413 once a body passes the limit. Counting also covers a body
    sent in chunks, which has no Content-Length."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        received = 0

        async def receive_within_limit():
            nonlocal received
            message = await receive()
            received += len(message.get("body", b""))
            if received > MAX_REQUEST_BYTES:
                raise HTTPException(
                    status_code=413, detail=f"The request body is over {MAX_REQUEST_BYTES} bytes."
                )
            return message

        await self.app(scope, receive_within_limit, send)


def create_app() -> FastAPI:
    runtime = runtime_info()
    # A caller of this service is not the person at the machine, so a job
    # starts on a private address only when the operator has named it.
    local_starts = read_local_starts(os.environ.get("BLACKREACH_LOCAL_STARTS", ""))
    app = FastAPI(
        title="Blackreach API",
        description="Autonomous browser agent via HTTP",
        version=__version__,
        lifespan=lifespan,
    )
    # Added before authentication, so it runs after it: a refused caller's body is never read.
    app.add_middleware(_LimitRequestBody)

    @app.middleware("http")
    async def authenticate_request(request: Request, call_next):
        """Health stays probeable. With a key, data routes need the bearer token;
        without one, they only answer requests addressed to a loopback Host that
        no page on another site sent."""
        if request.url.path == "/health":
            return await call_next(request)
        try:
            api_key = _load_api_key()
        except RuntimeError as exc:
            # The reason names a server-side path; keep it in the log only.
            logger.error("API key unavailable: %s", exc)
            return JSONResponse({"detail": "API key unavailable"}, status_code=503)
        if not api_key:
            # Without a key the only protection is that the server is bound to
            # loopback. A web page can still reach 127.0.0.1 by pointing its
            # own domain there (DNS rebinding); its requests then carry that
            # domain in Host, so only loopback Host names are accepted.
            # A page can also request 127.0.0.1 directly. Host is then
            # loopback, and a text/plain or form POST needs no preflight, so
            # a cross-site Origin is rejected as well.
            if not _is_loopback_host_header(request.headers.get("host", "")):
                return JSONResponse(
                    {"detail": "Host not allowed without BLACKREACH_API_KEY"},
                    status_code=421,
                )
            if _browser_request_is_cross_site(
                request.headers.get("origin", ""),
                request.headers.get("sec-fetch-site", ""),
            ):
                return JSONResponse(
                    {"detail": "Cross-site request not allowed without BLACKREACH_API_KEY"},
                    status_code=403,
                )
            return await call_next(request)
        if not _bearer_matches(request.headers.get("authorization", ""), api_key):
            return JSONResponse({"detail": "unauthorized"}, status_code=401)
        return await call_next(request)

    @app.get("/health")
    async def health() -> dict:
        return {"status": "ok", "version": __version__, "runtime": runtime}

    @app.post("/v1/plan", response_model=ApiResponse)
    async def preview_endpoint(req: PlanRequest) -> ApiResponse:
        """Preview completion checks without starting an agent."""
        import time
        start = time.monotonic()
        _refuse_long_text("goal", req.goal)
        try:
            data = plan(req.goal, requirements=req.requirements)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        return ApiResponse(success=True, data=data, elapsed_ms=int((time.monotonic() - start) * 1000))

    @app.post("/v1/browse", response_model=ApiResponse)
    async def browse_endpoint(req: BrowseRequest) -> ApiResponse:
        """Run the Blackreach agent with a goal."""
        import time
        start = time.time()
        _refuse_long_text("goal", req.goal)
        options = {}
        try:
            if req.requirements is not None:
                requirements = RunRequirements.from_dict(req.requirements)
                requirements.resolve(req.goal)
                options["requirements"] = requirements
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        try:
            def run_browse() -> BrowseResult:
                with BlackreachAPI(ApiConfig(
                    headless=req.headless,
                    max_steps=req.max_steps,
                    verbose=req.verbose,
                    local_starts=local_starts,
                )) as api:
                    return api.browse(req.goal, start_url=req.start_url or None, **options)

            result = await asyncio.to_thread(run_browse)
            elapsed = int((time.time() - start) * 1000)
            return ApiResponse(
                success=result.success,
                data={
                    "goal": result.goal,
                    "result": result.result,
                    "downloads": result.downloads,
                    "pages_visited": result.pages_visited,
                    "steps_taken": result.steps_taken,
                    "errors": result.errors,
                    "session_id": result.session_id,
                    "metadata": result.metadata,
                    **result.outcome(),
                },
                elapsed_ms=elapsed,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=safe_browse_error(e)) from None

    @app.post("/v1/search", response_model=ApiResponse)
    async def search_endpoint(req: SearchRequest) -> ApiResponse:
        """Search the web."""
        import time
        start = time.time()
        _refuse_long_text("query", req.query)
        try:
            result = await asyncio.to_thread(
                search, req.query, max_results=req.num_results
            )
            elapsed = int((time.time() - start) * 1000)
            return ApiResponse(
                success=True,
                data={
                    "query": result.query,
                    "results": result.results,
                    "source": result.source,
                    "total_found": result.total_found,
                },
                elapsed_ms=elapsed,
            )
        except SearchUnavailableError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from None
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    @app.post("/v1/download", response_model=ApiResponse)
    async def download_endpoint(req: DownloadRequest) -> ApiResponse:
        """Download files matching a query."""
        import time
        start = time.time()
        _refuse_long_text("query", req.query)
        try:
            criteria = RunRequirements(minimum_files=req.count, expected_type=req.expected_type, sha256=req.sha256)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from None
        try:
            results = await asyncio.to_thread(
                download, req.query, req.count, expected_type=criteria.expected_type, sha256=criteria.sha256
            )
            elapsed = int((time.time() - start) * 1000)
            return ApiResponse(
                success=len(results) >= req.count and all(r.success and r.task_success for r in results),
                data={
                    "query": req.query,
                    "downloads": [
                        {
                            "success": r.success,
                            "url": r.url,
                            "filename": r.filename,
                            "path": r.path,
                            "size": r.size,
                            "verified": r.verified,
                            "sha256": r.sha256,
                            "error": r.error,
                        }
                        for r in results
                    ],
                },
                elapsed_ms=elapsed,
            )
        except Exception as e:
            raise HTTPException(status_code=500, detail=safe_browse_error(e)) from None

    @app.post("/v1/page", response_model=ApiResponse)
    async def page_endpoint(req: PageRequest) -> ApiResponse:
        """Fetch raw page data."""
        import time
        start = time.time()
        try:
            result = await asyncio.to_thread(get_page, req.url)
            elapsed = int((time.time() - start) * 1000)
            return ApiResponse(success=True, data=result, elapsed_ms=elapsed)
        except Exception as e:
            raise HTTPException(status_code=500, detail=str(e))

    return app


# ─── CLI Entry ───────────────────────────────────────────────────────────────

def main(host: str = DEFAULT_HOST, port: int = DEFAULT_PORT) -> None:
    import uvicorn
    ensure_network_bind_requires_api_key(host)
    app = create_app()
    uvicorn.run(app, host=host, port=port)


if __name__ == "__main__":
    main()
