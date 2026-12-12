"""Prove a queued browser job can pause, survive a worker change and resume.

Run with Playwright Chromium installed: python examples/gateway_recovery_demo.py
The first worker exits after a saved pause. No live provider or user profile is involved.
"""

import argparse
import json
import os
import re
import secrets
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from contextlib import closing, contextmanager, suppress
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

REPO = Path(__file__).resolve().parents[1]
SCRIPT = Path(__file__).resolve()


def require(ok, message):
    if not ok:
        raise RuntimeError(message)


class ReportSite(BaseHTTPRequestHandler):
    """Count the form submission separately from read-only report navigation."""

    def log_message(self, *_):
        pass

    def do_POST(self):  # noqa: N802 - HTTP method hook
        if self.path != "/open":
            self.send_error(404)
            return
        self.server.submissions += 1
        self.send_response(303)
        self.send_header("Location", "/report")
        self.end_headers()

    def do_GET(self):  # noqa: N802 - HTTP method hook
        if self.path == "/":
            heading = "Attendance archive"
            content = """
                <p>Use the button below to open the attendance report for May.
                The report includes the reference number assigned by the records office.
                If you need to check a reference later, open the report directly.
                Each request to open a report is counted separately.</p>
                <form method="post" action="/open">
                  <button id="report" type="submit">Open May report</button>
                </form>"""
        elif self.path == "/report":
            self.server.reads += 1
            heading = f"May reference {self.server.reference}"
            content = """
                <p>The community centre recorded 24 visits in May.
                Attendance includes visitors who signed in at the front desk.
                Staff and volunteers are excluded. The records office issued the
                reference above when the centre submitted its monthly report.</p>"""
        else:
            self.send_error(404)
            return
        body = (
            f"<html><title>Reports</title><body><h1>{heading}</h1>{content}</body></html>".encode()
        )
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)


class ScriptedDecisions:
    """The worker sees the random reference only through a browser observation."""

    def __init__(self, *_args, **_kwargs):
        self.config = SimpleNamespace(context_size="large")

    def generate(self, system, observation):
        source = re.search(r"Current source ID: \[(S\d+)\]", observation)
        require(source, "The decision has no observed source.")
        reference = re.search(r"May reference (BR-[0-9A-F]{8})", observation)
        if reference:
            answer = f"The May report reference is {reference[1]} [{source[1]}]."
            return json.dumps({"action": "done", "args": {"result": answer}})
        require("Attendance archive" in observation, "Unexpected page.")
        # Hold the first decision until the authenticated pause has been committed.
        # The current click is allowed to finish. The next decision must wait.
        Path("deciding").touch()
        deadline = time.monotonic() + 20
        while not Path("continue").exists():
            require(time.monotonic() < deadline, "Timed out waiting for the pause request.")
            time.sleep(0.05)
        return json.dumps({"action": "click", "args": {"selector": "#report"}})


def serve_worker():
    """Run the actual Flask application and queue inside a disposable interpreter."""
    root = Path.cwd()
    origin = os.environ.get("FIXTURE_ORIGIN", "")
    require(
        re.fullmatch(r"http://127[.]0[.]0[.]1:[0-9]{1,5}", origin)
        and os.environ.get("HOME") == str(root)
        and os.environ.get("BLACKREACH_JOB_STATE_FILE") == str(root / "jobs.json")
        and os.environ.get("BLACKREACH_API_KEY_FILE") == str(root / "fixture-key"),
        "Worker mode requires the demo's temporary environment.",
    )
    site = ("127.0.0.1", int(origin.rsplit(":", 1)[1]))

    def local_connections(event, args):
        if event == "socket.connect" and isinstance(args[1], tuple) and args[1][:2] != site:
            raise PermissionError("The fixture worker can only contact its own report server.")

    sys.addaudithook(local_connections)

    from playwright.sync_api import BrowserType
    from werkzeug.serving import make_server

    from blackreach.browser_playwright import Hand
    from mcp_server import blackreach_http_server as gateway

    launch = BrowserType.launch
    wake = Hand.wake

    def local_launch(browser_type, **options):
        require(
            browser_type.name == "chromium" and options.get("headless"),
            "Expected headless Chromium.",
        )
        options["args"] = [
            *options.get("args", []),
            "--disable-background-networking",
            "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ]
        browser = launch(browser_type, **options)
        with Path("launches").open("a", encoding="utf-8") as log:
            log.write(f"{os.getpid()} {browser.version}\n")
        return browser

    def local_wake(hand):
        require(not hand.use_cdp, "A persistent browser is outside the fixture.")
        wake(hand)
        hand.page.route(
            "**/*",
            lambda route: (
                route.fallback() if route.request.url.startswith(origin + "/") else route.abort()
            ),
        )

    with (
        patch("blackreach.agent.LLM", ScriptedDecisions),
        patch.object(BrowserType, "launch", local_launch),
        patch.object(Hand, "wake", local_wake),
        make_server("127.0.0.1", 0, gateway.app) as server,
    ):
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            Path("port.tmp").write_text(str(server.server_port))
            Path("port.tmp").replace("port")
            sys.stdin.buffer.read(1)  # Parent closes the pipe after the terminal result.
        finally:
            server.shutdown()
            thread.join(timeout=3)
            # A terminal result can be visible just before the API finishes closing.
            drain = Thread(target=gateway._job_queue.join, daemon=True)
            drain.start()
            drain.join(timeout=6)
            require(not drain.is_alive(), "The gateway queue did not drain.")


def wait_for(path, process, *, job_id=None):
    deadline = time.monotonic() + 35
    while not path.exists():
        require(process.poll() is None, "The fixture worker exited unexpectedly.")
        require(time.monotonic() < deadline, f"Timed out waiting for {path.name}.")
        if job_id:
            jobs = json.loads((path.parent / "jobs.json").read_text())["jobs"]
            for job in jobs:
                if job["job_id"] == job_id and job["status"] in ("failed", "done"):
                    raise RuntimeError(
                        f"Job stopped before the first decision ({job.get('stop_reason')}). "
                        "Check that this environment has Playwright Chromium installed."
                    )
        time.sleep(0.05)


@contextmanager
def worker(root, env):
    """Stop each process completely before a new worker reads the private journal."""
    port_file = root / "port"
    port_file.unlink(missing_ok=True)
    with (root / "worker.log").open("ab") as log:
        process = subprocess.Popen(
            [sys.executable, str(SCRIPT), "--worker"],
            cwd=root,
            env=env,
            stdin=subprocess.PIPE,
            stdout=log,
            stderr=log,
            start_new_session=True,
        )
        try:
            wait_for(port_file, process)
            url = f"http://127.0.0.1:{int(port_file.read_text())}"
            yield process, {**env, "BLACKREACH_HTTP_URL": url}
        finally:
            (root / "continue").touch()
            process.stdin.close()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                with suppress(ProcessLookupError):
                    os.killpg(process.pid, signal.SIGTERM)
                try:
                    process.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                    process.wait(timeout=3)
                raise RuntimeError("Fixture worker did not stop cleanly.") from None
    require(process.returncode == 0, "Fixture worker exited with an error.")


def jobs(root, env, *args, expected=0):
    response = subprocess.run(
        [sys.executable, "-m", "blackreach", "jobs", *args, "--json"],
        cwd=root,
        env=env,
        capture_output=True,
        text=True,
        timeout=50,
    )
    try:
        data = json.loads(response.stdout)
    except ValueError:
        raise RuntimeError(f"jobs {args[0]} did not return JSON.") from None
    require(
        response.returncode == expected,
        f"jobs {args[0]} exited {response.returncode} ({data.get('code') or data.get('stop_reason')}).",
    )
    return data


def run(root, site):
    origin = f"http://127.0.0.1:{site.server_port}"
    key = root / "fixture-key"
    key.write_text(secrets.token_urlsafe(32))
    key.chmod(0o600)
    # Only the installed Chromium binaries are shared. Configuration, caches,
    # logs, browser profile, job journal and session database are disposable.
    env = {
        "PATH": os.defpath,
        "LANG": "C.UTF-8",
        "HOME": str(root),
        "TMPDIR": str(root),
        "PYTHONPATH": str(REPO),
        "PYTHONDONTWRITEBYTECODE": "1",
        "BLACKREACH_BROWSER_BACKEND": "playwright",
        "BLACKREACH_JOB_STATE_FILE": str(root / "jobs.json"),
        "BLACKREACH_MEMORY_DB": str(root / "memory.db"),
        "BLACKREACH_DOWNLOAD_DIR": str(root / "downloads"),
        "BLACKREACH_API_KEY_FILE": str(key),
        "PLAYWRIGHT_BROWSERS_PATH": os.environ.get(
            "PLAYWRIGHT_BROWSERS_PATH", str(Path.home() / ".cache" / "ms-playwright")
        ),
        "FIXTURE_ORIGIN": origin,
    }
    with worker(root, env) as (first, client):
        denied = jobs(
            root, {**client, "BLACKREACH_API_KEY_FILE": ""}, "status", "00000000", expected=1
        )
        require(denied.get("code") == "unauthorized", "The gateway did not enforce authentication.")
        parent = jobs(
            root,
            client,
            "start",
            "Open the May report and return its reference.",
            "--start-url",
            origin + "/",
            "--min-sources",
            "1",
            "--steps",
            "3",
        )["job_id"]
        wait_for(root / "deciding", first, job_id=parent)
        requested = jobs(root, client, "pause", parent)
        require(requested["pause_requested"], "The pause request was not accepted.")
        (root / "continue").touch()
        stopped = jobs(
            root, client, "wait", parent, "--timeout", "35", "--interval", "1", expected=2
        )
        require(stopped["run_status"] == "paused" and stopped["resumable"], "No saved pause.")
        require(
            stopped["steps_taken"] == stopped["actions_taken"] == 1, "Expected one attempted click."
        )
    with closing(sqlite3.connect(root / "memory.db")) as db:
        rows = db.execute("SELECT current_step, current_url FROM session_state").fetchall()
        require(
            rows == [(1, origin + "/report")], "The checkpoint did not preserve the report URL."
        )
    require(site.submissions == 1 and site.reads == 1, "Unexpected requests before restart.")

    with worker(root, env) as (second, client):
        require(
            first.pid != second.pid and first.returncode == 0, "The first worker is still active."
        )
        require(
            jobs(root, client, "status", parent) == stopped, "Reload changed the parent outcome."
        )
        child = jobs(root, client, "resume", parent, "--steps", "5")["job_id"]
        repeated = jobs(root, client, "resume", parent, "--steps", "5", expected=1)
        require(
            repeated.get("code") == "already_resumed" and repeated.get("job_id") == child,
            "Duplicate resume did not point to the accepted continuation.",
        )
        parent_status = jobs(root, client, "status", parent)
        require(
            parent_status.get("resumed_by_job_id") == child
            and parent_status.get("next_action") == f"blackreach jobs status {child}",
            "The original job does not direct callers to the accepted child.",
        )
        result = jobs(root, client, "wait", child, "--timeout", "35", "--interval", "1")
        require(
            result["parent_job_id"] == parent and result["success"], "Unexpected child outcome."
        )
        require(
            result["steps_taken"] == 2 and result["actions_taken"] == 1, "A decision was replayed."
        )
        require(
            result["result"] == f"The May report reference is {site.reference} [S2].",
            "Wrong answer.",
        )
        require(
            result["sources"] == [{"id": "S2", "url": origin + "/report", "query_omitted": False}],
            "The resumed answer does not cite the observed report.",
        )
    with closing(sqlite3.connect(root / "memory.db")) as db:
        require(
            db.execute("SELECT count(*) FROM session_state").fetchone() == (0,),
            "Checkpoint remained.",
        )
    records = json.loads((root / "jobs.json").read_text())["jobs"]
    journal = {job["job_id"]: job for job in records}
    require(
        len(records) == 2
        and set(journal) == {parent, child}
        and journal[parent]["resumed_by_job_id"] == child
        and journal[child]["parent_job_id"] == parent
        and journal[child]["session_id"] == journal[parent]["session_id"],
        "The journal did not retain exactly one continuation of the same session.",
    )
    require(stopped["max_steps"] == 3 and result["max_steps"] == 5, "Unexpected decision budgets.")
    require(site.submissions == 1, f"Expected one form submission, saw {site.submissions}.")
    require(site.reads == 2, f"Expected two report reads, saw {site.reads}.")
    launches = [line.split() for line in (root / "launches").read_text().splitlines()]
    require(
        [int(pid) for pid, _ in launches] == [first.pid, second.pid], "Expected two fresh browsers."
    )
    return {
        "checks_passed": True,
        "mode": "localhost Chromium with scripted decisions",
        "chromium": launches[0][1],
        "fresh_worker_processes": len(launches),
        "unauthenticated_request": denied["code"],
        "pause": {name: value for name, value in stopped.items() if name != "next_action"},
        "duplicate_resume": repeated["code"],
        "continuation": result,
        "form_submissions": site.submissions,
        "report_reads": site.reads,
        "checkpoint_removed": True,
    }


def main():
    with (
        tempfile.TemporaryDirectory(prefix="blackreach-gateway-") as directory,
        ThreadingHTTPServer(("127.0.0.1", 0), ReportSite) as site,
    ):
        site.reference = "BR-" + secrets.token_hex(4).upper()
        site.submissions = site.reads = 0
        thread = Thread(target=site.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        thread.start()
        try:
            result = run(Path(directory), site)
        finally:
            site.shutdown()
            thread.join(timeout=3)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    if parser.parse_args().worker:
        serve_worker()
    else:
        main()
