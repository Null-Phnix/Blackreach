# Start with the Python agent

Use this checkout to work on the Blackreach agent or its HTTP worker.
[Architecture](ARCHITECTURE.md) explains where the separate Blackreach Browser
desktop project, StarSearch daemon and Huginn services fit.

## Run the standalone tests

From the repository root, install the locked environment and Chromium.
These steps use Playwright for the browser tests. No StarSearch installation
or desktop browser source tree is required.

```bash
uv sync --locked --extra dev --extra server
.venv/bin/python -m playwright install chromium
export BLACKREACH_BROWSER_BACKEND=playwright
.venv/bin/blackreach doctor --offline --probe-browser --json
.venv/bin/python -m pytest -q --require-chromium
```

The full suite exercises real browser sessions against local fixtures. Use
`--require-chromium` for release checks and workstation verification. The
GitHub workflow installs the browser and system libraries and runs this same
strict suite on each supported CI Python version.

On a host without a browser binary, `.venv/bin/python -m pytest -q -rs`
runs the portable tests and reports which cases need Chromium. A missing
Playwright driver, a broken installation, missing system libraries and
unexpected launch errors still fail. A portable run alone cannot verify the
browser. Record the strict result against the same revision separately.

## Check an installed StarSearch engine

StarSearch is not public yet. Without it, use the Playwright backend above.

Use the client from the checkout that supplies the running daemon. Set
`STARSEARCH_ROOT` to that checkout before installing the client. Install it
after `uv sync`, which may remove packages outside the lockfile.

```bash
uv pip install --python .venv/bin/python "${STARSEARCH_ROOT:?Set STARSEARCH_ROOT}/client"
export BLACKREACH_BROWSER_BACKEND=starsearch
.venv/bin/blackreach doctor --offline --json
.venv/bin/blackreach doctor --offline --probe-browser --json
```

The first check reports the loaded package, source digest, backend and client
availability. The second check opens a fresh blank page, reads a local
fixture, fills a field, clicks once and closes the session. It returns a
nonzero exit code on failure. Look for `browser_probe.success` and
`browser_probe.released`. Neither check sends a goal to a model or visits
an external website. A successful probe does not verify a provider account.

Explicit StarSearch selection keeps failures visible. Start a fresh process
after changing the backend. To compare the CLI with an existing worker,
follow the [health comparison guide](RUNTIME_OUTCOMES.md#compare-a-terminal-with-a-worker).

## Verify the installed suite

The installed agent tools use blackreach-mcp. Huginn handles deterministic
search, scraping and batch requests. Blackreach runs goals. See the
[suite guide](WEB_TOOL_SUITE.md) for service configuration and route details.

```bash
systemctl --user status starsearch-daemon blackreach-http
curl --fail http://127.0.0.1:7432/health/ready
curl --fail http://127.0.0.1:7434/health
```
