"""Requested files, checked through the agent's real step with a fake browser and model."""

import hashlib
import json
from unittest.mock import MagicMock

import pytest

from blackreach.agent import Agent, AgentConfig
from blackreach.run_requirements import RunRequirements

PAGE = "https://example.org/files"
NEXT = {"action": "navigate", "args": {"url": PAGE + "/more"}}
DONE = {"action": "done", "args": {"reason": "finished", "result": "Saved."}}


def contents(name):
    """Bytes that pass the engine's own check for the format in the name."""
    label = name.encode() * 40
    if name.endswith(".html"):
        return b"<!DOCTYPE html><html><body>" + label * 10 + b"</body></html>"
    if name.endswith(".png"):
        return _png(label)
    if name.endswith(".epub"):
        return _epub(label)
    return b"%PDF-1.7\n/Catalog /Pages\n" + label + b" " * 1500 + b"\n%%EOF"


def _png(label):
    import struct
    import zlib

    def chunk(kind, data):
        body = kind + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    rows = b"".join(b"\0" + label[:30].ljust(30, b"x") for _ in range(10))
    header = struct.pack(">IIBBBBB", 10, 10, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"tEXt", b"Comment\0" + label)
        + chunk(b"IDAT", zlib.compress(rows))
        + chunk(b"IEND", b"")
    )


def _epub(label):
    import io
    import zipfile

    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as archive:
        archive.writestr("mimetype", "application/epub+zip")
        archive.writestr(
            "META-INF/container.xml",
            '<?xml version="1.0"?><container version="1.0" '
            'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles><rootfile '
            'full-path="book.opf" media-type="application/oebps-package+xml"/></rootfiles>'
            "</container>",
        )
        archive.writestr("book.opf", "<package/>")
        archive.writestr("text.xhtml", label * 20)
    return data.getvalue()


@pytest.fixture
def step(tmp_path, monkeypatch):
    """Run one decision of a goal with some files already saved."""
    monkeypatch.setattr("blackreach.agent.time.sleep", lambda _: None)
    monkeypatch.setattr("blackreach.agent.LLM", MagicMock)
    monkeypatch.setattr(
        "blackreach.agent.walk_dom",
        lambda *a, **kw: {"url": PAGE, "elements": [{"id": 1}], "text_summary": "Files."},
    )
    monkeypatch.setattr("blackreach.agent.format_elements", lambda *a, **kw: "[1] Next")
    agents = []

    def run(goal, names, decision=NEXT, requirements=None, response=None):
        folder = tmp_path / f"files{len(agents)}"
        folder.mkdir()
        agent = Agent(
            agent_config=AgentConfig(
                memory_db=tmp_path / f"{len(agents)}.db", download_dir=folder
            )
        )
        agents.append(agent)
        agent._current_goal = goal
        if requirements:
            agent._completion_plan = requirements.resolve(goal)
            agent._artifact_requirement = agent._completion_plan.artifact
        for name in names:
            data = contents(name)
            (folder / name).write_bytes(data)
            agent.session_memory.add_download(
                name, f"{PAGE}/{name}", file_hash=hashlib.sha256(data).hexdigest()
            )
        agent.llm.config.context_size = "large"
        agent.llm.generate.side_effect = None
        agent.llm.generate.return_value = response or json.dumps(decision)
        agent.check_browser_health = lambda: True
        agent.hand = MagicMock()
        agent.hand.get_url.return_value = PAGE
        agent.hand.get_title.return_value = "Files"
        agent.hand.get_html.return_value = "<html><body>Files</body></html>"
        agent.detector = MagicMock()
        agent.detector.detect_challenge.return_value.detected = False
        agent.detector.detect_download_landing.return_value.detected = False
        agent._execute_action = MagicMock(return_value={"action": "navigate"})
        run.agent = agent
        return agent._step(goal, 1, quiet=True)

    yield run
    for agent in agents:
        agent.persistent_memory.close()


# Present behaviour that has to survive the move to a list of requested files.


@pytest.mark.parametrize(
    ("goal", "names"),
    [
        ("Download the PDF", ["a.pdf"]),
        ("Download two PDFs about bees", ["a.pdf", "b.pdf"]),
        ("download the paper", ["a.pdf"]),
        ("Download 3 files", ["a.pdf", "b.epub", "c.html"]),
        ("Download PDF or EPUB", ["a.epub"]),
    ],
)
def test_run_ends_by_itself_once_an_exact_request_is_met(step, goal, names):
    assert step(goal, names)["done"] is True


@pytest.mark.parametrize(
    ("goal", "names"),
    [
        ("Download 3 files", ["a.pdf", "b.pdf"]),
        ("Download several documents", ["a.pdf", "b.pdf"]),
        ("Download chapters 1-10 of the manual", ["a.pdf"]),
        ("Download the 2024 paper", ["a.pdf"]),
        ("Download 2401.12345", ["a.pdf"]),
        ("Download the PDF and summarize it", ["a.pdf"]),
    ],
)
def test_run_goes_on_while_files_are_missing_or_the_amount_is_open(step, goal, names):
    assert step(goal, names).get("done") is not True


def test_model_may_finish_an_open_amount_after_one_file(step):
    assert step("Download several documents", ["a.pdf"], DONE)["done"] is True
    assert step("Download several documents", [], DONE)["blocked"] is True


def test_refusal_on_a_download_goal_is_overridden(step):
    refusal = json.dumps({"thought": "I cannot assist", **DONE})
    outcome = step("Download the PDF about bees", [], response=refusal)
    assert outcome["override"] is True
    outcome = step("Summarize the page about bees", [], response=refusal)
    assert outcome.get("override") is None


def test_caller_count_ends_an_open_request(step):
    criteria = RunRequirements(minimum_files=2)
    assert step("Download several PDFs", ["a.pdf"], requirements=criteria).get("done") is not True
    assert step("Download several PDFs", ["a.pdf", "b.pdf"], requirements=criteria)["done"] is True


# One list of requested files decides when a run ends.


@pytest.mark.parametrize(
    ("goal", "names"),
    [
        ("Download both papers", ["a.pdf"]),
        ("Download the PDF and the EPUB", ["a.pdf"]),
        ("Download the PDF and the EPUB", ["a.pdf", "b.pdf"]),
        ("Download paper.pdf and slides.pdf", ["paper.pdf"]),
        ("Get Dune as PDF and Emma as PDF", ["dune.epub"]),
        ("Get Dune as PDF and Emma as PDF", ["dune.pdf"]),
        ("Download 2 PDFs and 3 EPUBs", ["a.pdf", "b.pdf", "c.pdf", "d.pdf", "e.pdf"]),
        ("Download PDF or EPUB", ["a.png"]),
    ],
)
def test_neither_the_run_nor_the_model_can_finish_early(step, goal, names):
    assert step(goal, names).get("done") is not True
    assert step(goal, names, DONE)["blocked"] is True


@pytest.mark.parametrize(
    ("goal", "names"),
    [
        ("Download the Windows 11 PDF", ["windows.pdf"]),
        ("Read 5 papers and download one PDF", ["a.pdf"]),
        ("Download both papers", ["a.pdf", "b.pdf"]),
        ("Download the PDF and the EPUB", ["a.epub", "b.pdf"]),
        ("Download paper.pdf and slides.pdf", ["slides.pdf", "paper.pdf"]),
        ("Download the RFC 9110 document", ["rfc9110.pdf"]),
        ("Get Dune as PDF and Emma as PDF", ["dune.pdf", "emma.pdf"]),
    ],
)
def test_the_requested_files_end_the_run(step, goal, names):
    assert step(goal, names)["done"] is True


def test_an_answer_alone_finishes_a_question_about_files(step):
    answer = {"action": "done", "args": {"reason": "counted", "result": "There are 7."}}
    assert step("How many EPUBs are on this page?", [], answer)["done"] is True


def test_another_name_stops_the_automatic_end_but_not_the_model(step):
    goal = "Download paper.pdf"
    assert step(goal, ["mirror-copy.pdf"]).get("done") is not True
    assert step(goal, ["mirror-copy.pdf"], DONE)["done"] is True
    # A run stores its plan. The report of a finished run reads it.
    step(goal, ["mirror-copy.pdf"], DONE, requirements=RunRequirements())
    assert step.agent._unmatched_names() == ["paper.pdf"]
