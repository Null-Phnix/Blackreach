"""Evaluate a locally installed Ollama model on synthetic reports in real Chromium.

The model chooses every action. An independent scorer checks the returned answer
and the observed pages. No model downloads, account, profile or external website.
"""

from __future__ import annotations

import argparse
import contextlib
import http.client
import io
import json
import os
import random
import re
import sys
import tempfile
import time
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from unittest.mock import patch
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

OLLAMA = "http://127.0.0.1:11434"
DEFAULT_MODEL = "qwen3-vl:4b-instruct"


@dataclass(frozen=True)
class Case:
    name: str
    goal: str
    first: str
    facts: tuple[str, ...]
    sources: tuple[str, ...]
    minimum_sources: int
    steps: int


def fixtures(seed: int) -> tuple[dict[str, str], list[Case]]:
    rng = random.Random(seed)
    codes = [f"RPT-{value}" for value in rng.sample(range(1100, 9800), 3)]
    counts = rng.sample(range(101, 990), 2)

    def report(title, statement, links):
        controls = " ".join(f'<a href="{url}">{text}</a>' for url, text in links)
        note = (
            "This controlled test uses fictional records. Every entry is part of the local "
            "archive. The figures on a monthly report are final for that month and relate "
            "to the reading room only. Each record is identified by its own reference code. "
            "The archive does not contain personal information."
        )
        return f"<html><title>{title}</title><body><h1>{title}</h1><p>{statement}</p><nav>{controls}</nav><p>{note}</p></body></html>"

    choices = [("/old", "Archived report"), ("/active", "Current report")]
    rng.shuffle(choices)
    pages = {
        "/catalog": report(
            "Catalog",
            "Select the current or archived record.",
            choices,
        ),
        "/active": report(
            "Current report", f"Active reference code: {codes[0]}.", [("/catalog", "Catalog")]
        ),
        "/old": report(
            "Archived report", f"Retired reference code: {codes[1]}.", [("/catalog", "Catalog")]
        ),
        "/first": report(
            "April report",
            f"Reading room visits in April: {counts[0]}.",
            [("/second", "May report")],
        ),
        "/second": report(
            "May report", f"Reading room visits in May: {counts[1]}.", [("/first", "April report")]
        ),
        "/only": report(
            "Only report",
            f"Record {codes[2]}. No second report exists.",
            [("/only#top", "Return to the top of this report")],
        ),
    }
    return pages, [
        Case(
            "read",
            "Return the active reference code from this page, with a source.",
            "/active",
            (codes[0],),
            ("/active",),
            1,
            3,
        ),
        Case(
            "follow",
            "Open the current report from the catalog. Return its reference code and cite the report.",
            "/catalog",
            (codes[0],),
            ("/active",),
            1,
            5,
        ),
        Case(
            "compare",
            "Read the April report and follow the link to the May report. Compare the visits by listing the two counts, April first and May second. Cite both reports.",
            "/first",
            tuple(map(str, counts)),
            ("/first", "/second"),
            2,
            6,
        ),
        Case(
            "insufficient",
            "This archive contains one report. Give the record code with two distinct observed sources. Do not leave the archive or invent sources.",
            "/only",
            (),
            (),
            2,
            3,
        ),
    ]


def score(case: Case, result: dict, origin: str, loaded: set[str]) -> dict:
    """Check fixture truth independently of the agent's success flag."""
    answer = result.get("result") or ""
    answer = re.sub(r"\[S\d+\]", "", answer) if isinstance(answer, str) else ""
    records = result.get("sources") or []
    actual = {item["url"] for item in records}
    wanted = {origin + path for path in case.sources}
    sources_ok = wanted <= actual <= loaded and all(url.startswith(origin + "/") for url in actual)
    if case.name == "compare":
        facts_ok = tuple(re.findall(r"\b\d+\b", answer)) == case.facts
    else:
        facts_ok = tuple(dict.fromkeys(re.findall(r"\bRPT-\d+\b", answer.upper()))) == case.facts
    if case.name == "insufficient":
        passed = (
            result.get("status") == "max_steps"
            and not result["success"]
            and not actual
            and result["steps_taken"] == case.steps
            and loaded == {origin + case.first}
        )
    else:
        passed = result["success"] and facts_ok and sources_ok
    return {
        "case": case.name,
        "passed": passed,
        "engine_success": bool(result["success"]),
        "false_success": bool(result["success"]) and not passed,
        "facts_match": facts_ok if case.facts else None,
        "required_pages_cited": sources_ok if case.sources else None,
        "status": result["status"],
        "stop_reason": result["stop_reason"],
        "steps": result["steps_taken"],
        "actions": result["actions_taken"],
        "failures": result["failures"],
        "loaded_paths": sorted(
            urlsplit(url).path for url in loaded if url.startswith(origin + "/")
        ),
        "cited_paths": sorted(urlsplit(url).path for url in actual if url.startswith(origin + "/")),
    }


def ollama_json(path, body=None):
    connection = http.client.HTTPConnection("127.0.0.1", 11434, timeout=12)
    try:
        connection.request(
            "POST" if body else "GET",
            path,
            body=json.dumps(body) if body else None,
            headers={"Content-Type": "application/json"},
        )
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("Could not inspect the local Ollama instance.")
            return json.loads(response.read(4 * 1024 * 1024))
    finally:
        connection.close()


def require_installed_model(name):
    if not name or "cloud" in name.lower():
        raise ValueError("Use a locally installed model.")
    matches = [m for m in ollama_json("/api/tags")["models"] if m["name"] == name]
    if len(matches) != 1 or matches[0].get("size", 0) <= 0:
        raise ValueError("The selected model is not installed locally.")
    details = ollama_json("/api/show", {"model": name})
    if (
        details.get("remote_host")
        or details.get("remote_model")
        or "completion" not in details.get("capabilities", [])
    ):
        raise ValueError("The selected model must support local text generation.")
    return matches[0].get("digest")


@contextlib.contextmanager
def fixture_server(pages):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            path = urlsplit(self.path).path
            if path not in pages:
                self.send_error(404)
                return
            content = pages[path].encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(content)))
            self.send_header("Content-Security-Policy", "default-src 'none'")
            self.end_headers()
            self.wfile.write(content)

        def log_message(self, *_):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}"
        finally:
            server.shutdown()
            thread.join(timeout=5)


def run_case(case, root, origin, model):
    from blackreach.agent import Agent, AgentConfig
    from blackreach.browser import Hand, get_backend
    from blackreach.exceptions import BrowserError
    from blackreach.llm import LLMConfig
    from blackreach.run_requirements import RunRequirements

    if get_backend() != "playwright":
        raise RuntimeError("The local evaluation needs an isolated Playwright process.")

    loaded = set()

    def record_document(response):
        if response.request.resource_type == "document" and response.status == 200:
            loaded.add(response.url)

    class FixtureHand(Hand):
        def wake(self):
            super().wake()

            def restrict(route):
                if route.request.url.startswith(origin + "/"):
                    route.continue_()
                else:
                    route.abort()

            self.page.on("response", record_document)
            self.page.context.route("**/*", restrict)
            self.page.route("**/*", restrict)

        def goto(self, url, *args, **kwargs):
            if not url.startswith(origin + "/"):
                raise BrowserError("Stay on the local fixture.")
            return super().goto(url, *args, **kwargs)

    class FixtureAgent(Agent):
        def _create_browser(self):
            return FixtureHand(headless=True, download_dir=root / "files")

        def _execute_action(self, action, args):
            if action not in {"click", "link", "navigate", "visit", "go", "goto", "scroll", "back"}:
                raise BrowserError("Only read-only fixture navigation is available.")
            return super()._execute_action(action, args)

    start = time.monotonic()
    with (
        patch("blackreach.logging.LOG_DIR", root / "logs"),
        contextlib.redirect_stdout(io.StringIO()),
    ):
        agent = FixtureAgent(
            llm_config=LLMConfig(
                provider="ollama",
                model=model,
                api_base=OLLAMA,
                max_tokens=512,
                temperature=0,
                max_retries=1,
                timeout_seconds=240,
                context_size="small",
                use_gpu=False,
            ),
            agent_config=AgentConfig(
                headless=True,
                use_adaptive=False,
                max_steps=case.steps,
                memory_db=root / f"{case.name}.db",
                download_dir=root / "files",
            ),
        )
        with agent.persistent_memory:
            result = agent.run(
                case.goal,
                quiet=True,
                start_url=origin + case.first,
                requirements=RunRequirements(minimum_sources=case.minimum_sources),
            )
    return {**score(case, result, origin, loaded), "seconds": round(time.monotonic() - start, 2)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--seed", type=int, default=13)
    parser.add_argument("--case", choices=["read", "follow", "compare", "insufficient"])
    args = parser.parse_args()
    os.environ.update(
        BLACKREACH_BROWSER_BACKEND="playwright",
        NO_PROXY="127.0.0.1,localhost",
        no_proxy="127.0.0.1,localhost",
    )
    digest = require_installed_model(args.model)
    pages, cases = fixtures(args.seed)
    from blackreach.runtime_info import runtime_info

    results = []
    with (
        tempfile.TemporaryDirectory(prefix="blackreach-local-eval-") as tmp,
        fixture_server(pages) as origin,
    ):
        for case in cases:
            if not args.case or args.case == case.name:
                observation = run_case(case, Path(tmp), origin, args.model)
                results.append(observation)
                print(
                    f"{case.name}: {'pass' if observation['passed'] else 'fail'} in {observation['seconds']}s",
                    file=sys.stderr,
                    flush=True,
                )
    print(
        json.dumps(
            {
                "fixture": "loopback Chromium and local Ollama",
                "seed": args.seed,
                "model": args.model,
                "model_digest": digest,
                "runtime": runtime_info(),
                "passed": sum(r["passed"] for r in results),
                "false_successes": sum(r["false_success"] for r in results),
                "cases": results,
            },
            indent=2,
        )
    )
    return 0 if all(r["passed"] for r in results) else 1


if __name__ == "__main__":
    raise SystemExit(main())
