# Blackreach

[![Python 3.10+](https://img.shields.io/badge/python-3.10+-7c3aed?style=flat-square&labelColor=07061a)](https://python.org)
[![License: MIT](https://img.shields.io/badge/license-MIT-22d3ee?style=flat-square&labelColor=07061a)](LICENSE)
[![Version](https://img.shields.io/badge/version-v5.0.0--beta.3-9f6ff3?style=flat-square&labelColor=07061a)](https://github.com/Null-Phnix/Blackreach/releases)
[![Tests](https://github.com/Null-Phnix/Blackreach/actions/workflows/tests.yml/badge.svg)](https://github.com/Null-Phnix/Blackreach/actions/workflows/tests.yml)

**A local-first browser and research agent that preserves progress and verifies
outcomes.**

[Watch the 27-second proof film](https://phnix.dev/projects/blackreach)
· [Read the engineering case study](https://phnix.dev/posts/how-blackreach-works)
· [Inspect the source](https://github.com/Null-Phnix/Blackreach)

## Why Blackreach exists

A browser action is not the same thing as a completed task. Real web work can
span several steps, encounter noisy pages, lose a session, or finish on the
wrong result.

Blackreach is designed around four practical requirements:

- reduce complex pages into focused observations;
- preserve enough state to resume interrupted work;
- check outcomes separately from an agent's completion report;
- keep uncertain or incomplete results visible.

## Public proof

The public repository includes unit, integration, browser, recovery, and
contract tests. The exact public commit used for the case study,
[`8a6a8c7`](https://github.com/Null-Phnix/Blackreach/commit/8a6a8c7bdae44a8bd52f13dd3de17556ce2704bd),
completed the full 3,055-test suite.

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

The film labels its scripted decision path directly. It demonstrates the
browser control and verification surface without claiming unrestricted
autonomy or open-web reliability.

## October engine candidate

This revision adds explicit run outcomes, origin-preserving navigation, bounded
provider retries, modern OpenAI Responses support, and resume accounting. It is
a local development candidate, not a claim of broad autonomous reliability.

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

Start with the public command surface:

```bash
uv run blackreach --help
uv run blackreach setup
uv run blackreach doctor --offline
```

For OpenAI, install the optional SDK and choose a model your API account can use:

```bash
uv sync --locked --extra openai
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

Run offline unit tests and the loopback navigation integration test:

```bash
uv run pytest tests/ -m "not integration and not network"
uv run pytest tests/test_runtime_navigation_integration.py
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
