# Blackreach

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-7c3aed?style=flat-square&labelColor=07061a)](https://python.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-22d3ee?style=flat-square&labelColor=07061a)](LICENSE)
[![Version](https://img.shields.io/badge/version-v5.0.0--beta.3-9f6ff3?style=flat-square&labelColor=07061a)](https://github.com/Null-Phnix/Blackreach/releases)
[![Tests](https://github.com/Null-Phnix/Blackreach/actions/workflows/tests.yml/badge.svg)](https://github.com/Null-Phnix/Blackreach/actions/workflows/tests.yml)

**A local-first browser and research agent that preserves progress and verifies
outcomes.**

[Watch the overview](https://phnix.dev/projects/blackreach)
· [Read the engineering case study](https://phnix.dev/posts/how-blackreach-works)
· [Inspect the source](https://github.com/Null-Phnix/Blackreach)

This repository contains the Python agent, CLI and HTTP worker. The native
**Blackreach Browser** desktop application has its own repository. The agent
can use StarSearch or Playwright independently of the desktop app.
See [how the projects fit together](docs/ARCHITECTURE.md).

## Check the goal before running it

Blackreach plans a task, drives a browser and checks the requested outcome.
Preview the completion rules offline to catch a mistaken count or a missing
deliverable before spending a model call.

```sh
blackreach plan "Download two reports and compare them" --expect-type pdf --min-sources 2
```

The run needs two distinct verified PDFs and a written comparison citing
two observed pages. The rules are saved with the checkpoint. For a known
document, supply its exact SHA-256. A file type alone cannot identify the
right edition.

| What you want to do | Where to start |
| --- | --- |
| Set file, answer and citation requirements | [Preview and execute a plan](docs/COMPLETION_CHECKS.md) |
| Pause a running job and resume after restarting the worker | [Local job commands](docs/JOBS_CLI.md) and [gateway recovery](docs/GATEWAY_RECOVERY.md) |
| Research a question and save a brief whose quotes are checked | [Cited brief](docs/BRIEF.md) |
| Recheck files against the original JSON outcome | [Offline verification](docs/VERIFY_RECEIPT.md) |
| Understand filenames, size limits and rejected artifacts | [Download transport](docs/DOWNLOAD_TRANSPORT.md) and [acceptance criteria](docs/ARTIFACT_VERIFICATION.md) |
| Evaluate a local model in Chromium | [Four controlled research tasks](docs/LOCAL_RESEARCH_EVALUATION.md) |
| Understand interrupted runs and stale checkpoints | [Run outcomes](docs/RUNTIME_OUTCOMES.md) |

## Try a complete local recovery

After [setup](#browser-agent-setup), run the following Linux demo with the
server dependencies and Chromium installed.

```sh
.venv/bin/python examples/gateway_recovery_demo.py
```

It submits a local form, saves progress, stops the worker and continues in
a fresh process. The test counts the form submissions and verifies that a
second resume request points to the same continuation. The decisions are
scripted. The [proof guide](docs/GATEWAY_PROOF.md) explains what the test
covers and where crash recovery remains uncertain.

## Public proof

The public repository includes unit, integration, browser, recovery, and
contract tests. The exact public commit used for the case study,
[`8a6a8c7`](https://github.com/Null-Phnix/Blackreach/commit/8a6a8c7bdae44a8bd52f13dd3de17556ce2704bd),
completed the full 3,055-test suite. The suite has grown since: in December
2026 it held 5,031 tests, of which 5,029 passed and 2 were skipped on Python
3.11 and 3.13, with real Chromium.

The controlled demo uses Blackreach's public browser code against Wikipedia. It
searches for Browser automation, follows the observed Selenium link, and checks
the visible destination heading separately.

| Evidence | Result |
|---|---|
| Source | Exact public commit linked above |
| Suite | 3,055 tests passed |
| Browser | Real Chromium session on a public website |
| Outcome | Visible `Selenium (software)` heading verified |
| Limit | Deterministic product proof, not a model-planning benchmark |

The demo's decision path is scripted. It demonstrates the
browser control and verification surface without claiming unrestricted
autonomy or open-web reliability.

## Standalone engine recovery

A controlled recovery proof uses real Chromium, a local fixture site, and a
fresh agent reading the saved SQLite checkpoint. Its decisions are scripted:

```bash
uv sync --locked --extra dev --extra server
uv run python -m playwright install chromium
uv run python examples/engine_recovery_demo.py
```

The script checks a one-action stop, fresh-agent resume without replaying that
action, and a simulated provider rejection that stops after one request. No API
key, external site, or paid model is involved. The real navigation regression
also checks relative scripts and links. See [outcome semantics](docs/RUNTIME_OUTCOMES.md).

## Inspect it locally

### Check a research answer

Ask for sources explicitly, for example “Compare the two reports and cite
two sources.” Blackreach accepts only citation IDs tied to pages it observed.
It lists their URLs with the answer. This checks that a page was read.
You still need to check whether the page supports the claim.

```bash
uv sync --locked --extra dev --extra server
uv run python -m playwright install chromium
uv run python examples/research_evidence_demo.py
```

This controlled demo uses two local pages, real Chromium and scripted decisions.
It checks that an invented citation is rejected before a corrected answer can
finish. See [the outcome contract](docs/RUNTIME_OUTCOMES.md#research-citations).

If the terminal and worker behave differently, save the worker's health JSON
and run `blackreach doctor --offline --compare-health health.json`. The
[diagnostic guide](docs/RUNTIME_OUTCOMES.md#compare-a-terminal-with-a-worker)
explains how to compare the loaded source and browser backend.

### Download verification demo

From a source checkout, try a small, offline demonstration of the actual download action handler:

```bash
uv sync --locked --extra dev --extra server
uv run python examples/download_verification_demo.py
```

It rejects HTML, ZIPs and missing files when a PDF was requested, and records
accepted files as progress. The transport uses temporary fixtures; it does not
run a model or browser and needs no API key. Format checks do not prove that a
PDF is the correct document. See the [walkthrough and limits](docs/DOWNLOAD_VERIFICATION_WALKTHROUGH.md).

### Browser agent setup

Blackreach is currently distributed from source rather than PyPI:

```bash
git clone https://github.com/Null-Phnix/Blackreach.git
cd Blackreach
python -m venv .venv
source .venv/bin/activate
python -m pip install uv==0.10.4
uv sync --locked --extra dev --extra server
uv run playwright install chromium
```

On a bare Debian or Ubuntu host, add `--with-deps` to the last command: it
installs the system libraries Chromium needs.

Start with the public command surface:

```bash
uv run blackreach --help
uv run blackreach setup
uv run blackreach doctor --offline
BLACKREACH_BROWSER_BACKEND=playwright .venv/bin/blackreach doctor --offline --probe-browser
```

The opt-in probe reads and operates a disposable blank page. For a running
StarSearch daemon, follow the [client setup and verification steps](docs/START_HERE.md#check-an-installed-starsearch-engine).

For OpenAI, choose a model your API account can use:

```bash
uv run blackreach models --provider openai
uv run blackreach run "your goal" --provider openai --model gpt-6-luna
```

Listing an ID does not establish account access. Existing saved models are
preserved. Interactive `/model` shows the choices; `/model <id>` also accepts a
custom ID. Request budgets, timeouts, API modes, and troubleshooting are in
[the provider guide](docs/PROVIDERS.md).

`blackreach run --json` returns a machine-readable outcome. Exit codes are
0 for success, 1 for error, 2 for a stopped/paused run, and 130 for interruption.
A saved decision budget is cumulative: `blackreach run --resume 7 --steps 60`
allows up to 60 decisions in total. Resume restores task progress, not logged-in
browser cookies, and does not promise exactly-once side effects across a crash.

Run the complete suite, including Chromium on local fixtures. The
[testing guide](CONTRIBUTING.md#running-tests) also covers browser-free hosts.

```bash
.venv/bin/python -m pytest tests/ --require-chromium -q
```

## Public boundary

The public case study intentionally stops at the product surface, testing
discipline, and independently visible outcome. Current private deployment
topology, credentials, live session material, and operational runbooks are not
part of that public evidence.

## Contributing

Bug reports and focused pull requests are welcome. See
[CONTRIBUTING.md](CONTRIBUTING.md) before opening a change.

## License

MIT. See [LICENSE](LICENSE).
