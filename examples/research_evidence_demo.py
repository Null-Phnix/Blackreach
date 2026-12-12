"""A two-page localhost research run with scripted decisions and real Chromium."""

import contextlib
import io
import json
import os
import sys
import tempfile
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Thread
from types import SimpleNamespace
from unittest.mock import patch

os.environ["BLACKREACH_BROWSER_BACKEND"] = "playwright"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from blackreach.agent import Agent, AgentConfig


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, *_):
        pass


class ResearchScript:
    """The second decision deliberately invents a citation. The third repairs it."""

    config = SimpleNamespace(context_size="large")

    def __init__(self):
        self.calls = 0

    def generate(self, system, observation):
        self.calls += 1
        if self.calls == 1:
            assert "Report A recorded 17 visits" in observation
            assert "Current source ID: [S1]" in observation
            return json.dumps({"action": "click", "args": {"selector": "#next"}})
        assert "Report B recorded 24 visits" in observation
        assert "Report A recorded 17 visits" in observation
        assert "Current source ID: [S2]" in observation
        if self.calls == 2:
            return json.dumps({"action": "done", "result": "A had 17 [S1] and B had 24 [S99]."})
        assert "Unknown source ID" in observation
        return json.dumps({"action": "done", "result": "Visits rose from 17 [S1] to 24 [S2]."})


def main():
    with tempfile.TemporaryDirectory(prefix="blackreach-evidence-") as directory:
        root = Path(directory)
        site = root / "site"
        site.mkdir()
        for letter, visits, link in (
            ("A", 17, '<a id="next" href="/B.html">Next report</a>'),
            ("B", 24, ""),
        ):
            body = "Synthetic visitor totals for the controlled monthly report. " * 9
            (site / f"{letter}.html").write_text(
                f"<html><title>Report {letter}</title><body><h1>Report {letter} recorded {visits} visits</h1>"
                f"<p>{body}</p>{link}</body></html>"
            )
        server = ThreadingHTTPServer(("127.0.0.1", 0), partial(QuietHandler, directory=str(site)))
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        base = f"http://127.0.0.1:{server.server_port}"
        brain = ResearchScript()
        try:
            with (
                patch("blackreach.agent.LLM", return_value=brain),
                patch("blackreach.logging.LOG_DIR", root / "logs"),
                patch("blackreach.agent.STEP_PAUSE_SECONDS", 0),
                contextlib.redirect_stdout(io.StringIO()),
            ):
                agent = Agent(
                    agent_config=AgentConfig(
                        max_steps=3,
                        headless=True,
                        use_adaptive=False,
                        memory_db=root / "fixture.db",
                        download_dir=root / "files",
                    )
                )
                with agent.persistent_memory:
                    result = agent.run(
                        "Compare both reports and cite two sources",
                        quiet=True,
                        start_url=f"{base}/A.html",
                    )
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        assert result["success"] and result["steps_taken"] == 3, result
        assert result["actions_taken"] == 1 and result["failures"] == 1, result
        assert [item["url"] for item in result["sources"]] == [f"{base}/A.html", f"{base}/B.html"]
        assert "S99" not in result["result"]
        print(
            json.dumps(
                {
                    "fixture": "localhost Chromium with scripted decisions",
                    "rejected_invented_id": True,
                    "answer": result["result"],
                    "sources": result["sources"],
                    "decisions": result["steps_taken"],
                    "actions": result["actions_taken"],
                },
                indent=2,
            )
        )


if __name__ == "__main__":
    main()
