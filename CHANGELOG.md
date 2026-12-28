# Changelog

All notable changes to Blackreach are documented here.

Format follows [Keep a Changelog](https://keepachangelog.com/en/1.0.0/).
Versioning follows [Semantic Versioning](https://semver.org/).

---

## [Unreleased]

### Added

- **`blackreach brief QUESTION`**: reads pages through Huginn, writes a short cited brief and checks every quote against the page text. A claim whose quote, number or date does not match its source is dropped and named. A table row can be the quote. A hosted model reads up to 8,000 characters of each page, Ollama 2,500. See [docs/BRIEF.md](docs/BRIEF.md).
- **xAI settings**: the configured `reasoning_effort` now reaches xAI, for the Grok models that take one. `service_tier: priority` asks for xAI's faster lane at twice the token price and is off by default. New xAI configs use `grok-4.7`.
- **`num_gpu_layers`** for Ollama. Left empty, Ollama decides how much of a model fits on the GPU.

### Changed

- `GET /health` on the job gateway answers 503 with `status: "degraded"` while new jobs are refused. It answered 200 and `ok`.
- Both servers answer 413 for a goal or query over 20,000 characters and for a request body over 256 KB.
- `POST /v1/search` answers 503 and names Huginn and StarSearch when both are down. It answered 200 with no results. In Python, `search()` and `ParallelSearcher` raise `SearchUnavailableError`.
- A provider key in the environment now wins over a saved key. Before, a key in the keyring or in `config.yaml` won. To use the saved key, unset the variable.
- With StarSearch, an agent job needs a daemon that has the `document_id` feature. An older daemon is refused before the first page opens, with a message that says what to update.
- When StarSearch closes the session, or an address turns out to be a file, the step ends with a clear error and the run goes on.

### Fixed

- Text with no UTF-8 form, such as a lone surrogate, no longer breaks the job journal, and jobs are accepted again as soon as a failed journal write succeeds.
- `POST /search` on the job gateway answers 400, not 500, when the body is no JSON object.
- A provider key that is only in the environment is no longer written into `config.yaml` when a setting is saved.
- Saving a setting no longer erases a `config.yaml` that has a YAML error. It is refused with the file and line, and each save replaces the file in one step.
- Logs and error messages also redact xAI and Google keys, `?key=` in addresses, and passwords in SOCKS proxy addresses.
- One scroll moves at most 10,000 pixels. A model that asked for 100,000,000 held the only worker for hours.
- Reading a site's `robots.txt` stops at 512 KB or 5 seconds in all, whichever comes first.
- `get_page` and `POST /v1/page` return the page's visible text, its links with whole absolute addresses, and its images with alt text. They returned empty fields before, and on Playwright the browser was never started. A page that shows nothing is now an error, and a page that looks like a bot check has `challenge` set.
- Read a download goal as one list of requested files. "The Windows 11 PDF" is one file, "both papers" is two, and "2 PDFs and 3 EPUBs" needs its own files for each format. `minimum_files` from the caller now replaces the number read from the goal, and `unmatched_names` reports requested names that no saved file carries.
- File counts written as words, ranges and numbers with separators are read correctly in download goals.
- Downloads saved under a linked parent folder can be verified, and a text file that quotes an "unavailable" error is no longer rejected.
- Model replies with null fields, leading text or a plain string action are accepted.

### Security

- Search through Huginn no longer follows a redirect. A 302 turned the POST into a GET that still carried the Huginn key, and the answer of the other address was taken as search results.
- **The job gateway and the REST server refuse a private start address**, such as `http://127.0.0.1:8080/`, in `start_url` or in the goal, also for a job that is resumed. `POST /browse` answers 400 with `code: "private_start_refused"`. A job could read a service on the machine of the gateway. To allow one, set `BLACKREACH_LOCAL_STARTS=127.0.0.1:8080` before the start.
- **A private start address opens only its own host and port.** `blackreach run` with a start on `127.0.0.1:8080` could go on to every other private address. Another port and another private host are now refused.
- With a proxy of your own, Blackreach now asks the proxy for a tunnel to the address it approved and not to the name, for plain `http://` pages too: `CONNECT 93.184.216.34:80`, or a SOCKS5 connection to the address. The request inside keeps its own `Host`. A proxy that opens no tunnel to an address, or to port 80, no longer works: the page gets a 502 and the log says why.
- Nothing private is stored where it would not be private. A database, cache or screenshot that is a link or belongs to another user, a folder of Blackreach's own that is a link, and a file whose access rights cannot be changed, end the run with an error that names the path.
- **The memory database, screenshots and caches need a folder where no other user can change a name.** The folder must be yours or root's and nobody else may write to it; the folders above it too, unless they have the sticky bit. `./memory.db` in `/tmp`, or in a folder that everybody or a shared group can write to, is refused now, and the message names the folder. For a folder of yours it also names the command that closes it (`chmod g-w,o-w ...`). A 0775 folder with your own private group still works. See [docs/GATEWAY_RECOVERY.md](docs/GATEWAY_RECOVERY.md).
- A book with two `META-INF/container.xml` entries is refused as damaged. Your data folder `~/.blackreach` may be a link to a folder of yours, whose rights Blackreach then leaves alone. On a file system that keeps no access rights, such as exFAT, the log says once that others may read the files, and the run goes on.
- On Linux an archive is read only when its reader got its memory limit. Where a sandbox refuses the limit, ZIP and EPUB files are "not checked" and refused.
- `BLACKREACH_LOCAL_STARTS` takes `host:port` and nothing else, with a port from 1 to 65535.
- **No part of a page reaches a private address.** A frame, an image, a script, a worker, a WebSocket or a redirect of a public page could ask a service on this machine or in the local network. The Chromium that Blackreach starts now connects only through a guard that refuses such an address, and a name that changes its address between the check and the connection gains nothing. Not guarded: a Chrome that Blackreach attaches to over CDP.
- **Firefox and WebKit are not started by default.** The guard is tested with Chromium only. `browser_type="firefox"` or `"webkit"` now ends with an error that says so. Set `BLACKREACH_UNPROVEN_BROWSERS=firefox` to start one behind the guard anyway. Before, both showed no web page at all without a proxy, and had no guard with one.
- A ZIP or EPUB is checked in a process of its own, with 512 MB of memory and 5 seconds. One that unpacks to more than 512 MB and to more than 200 times its own size, or needs more memory than that, is "not checked" and refused. A 3 MB file could take 12 seconds and 200 MB of memory to check. A large ordinary archive is kept: when the 5 seconds end first, the message says how much was read.
- The memory database and every screenshot can be read by their owner only (`0600`), and the gateway's `_shots` folder is closed to other users (`0700`), also when they exist. The download folder keeps its mode. The route cache and the saved site skills are closed too.
- `::127.0.0.1`, `::ffff:0:7f00:1` and the site-local addresses `fec0::/10` are refused as private. A redirect to `ftp://` is not followed, and only `http:` and `https:` addresses pass the guard.
- A downloaded file keeps no character that is not drawn, such as the right-to-left override that shows `exe.pdf` for a name ending in `fdp.exe`, and no `-` at its start.
- Page text cannot pose as a heading of the agent's prompt. Each heading carries a random token that the page cannot know.
- The agent never types or sends the token of the prompt's headings. The step fails and the model is told why. Not stopped: a page that talks the model into typing words of the goal.
- The agent opens a private-network address only when the caller's own start address is private. An address the model picks is refused before the visit, and the run goes on.
- A resumed run no longer reopens a saved private page its start address does not allow. It goes on from the start page.
- The page is judged again after the last read of a step and after each action, so a page that moved to a private address is not sent to the model or kept.
- A screenshot of a private page the caller did not ask for is refused and no file is kept, on both browser backends.
- Direct downloads check the server they connected to before they send the request, also after each redirect.
- A lost connection to the StarSearch daemon ends the step with the closed-session error and no longer reads as a private page.
- A page on a private network is now also refused when a redirect, a click or a script leads there. More checks of this kind follow in the next update.
- The servers that run without a key reject requests from other sites.
- Locked packages with known vulnerabilities are raised to fixed versions.

### 5.0.0-beta.3 local engine candidate, October 8, 2026

- Keep interactive navigation at its real origin, including lightweight routing.
- Report success, limits, pauses, interruptions, and errors with explicit reasons.
- Preserve decision/action counts and checkpoints across fresh-agent resume; avoid stale replay checkpoints.
- Route current OpenAI reasoning models through Responses, classify safe provider failures, and bound transport retries/timeouts.
- Carry provider settings through terminal entry points and expose structured JSON results with meaningful exit codes.
- Let Ctrl+C reach checkpoint handling; fix browser doctor to check the installed executable rather than an installer dry run.
- Keep run-local state separate between goals and agent instances.
- Package the advertised server entry point and its optional dependencies.
- Add a controlled localhost recovery walkthrough with real Chromium and SQLite, plus negative-path regressions.
- Existing provider settings and credentials remain unchanged. No broad web reliability or model/account access guarantee is implied.

---

## [5.0.0-beta.2] - 2026-05-08

### Added

- **MCP server package**: `mcp_server/` is now a proper Python package with `__init__.py`
- **`blackreach-server` console script**: `pip install blackreach[server]` adds a `blackreach-server` CLI entry point that starts the Flask async job server on port 7432
- **Regression test for mixin imports**: `tests/test_mixin_imports.py` verifies `SearchEngine` and `get_search_fallback_url` are importable from `agent_actions` in isolation — catches the exact bug that failed a real research session

### Changed

- **Headless default flipped**: Interactive CLI now defaults to `headless: false` — a real browser window pops up by default. Use `--headless` flag for background mode. API and server defaults also switched from `True` to `False`.
- **Search engine default switched**: Default start URL moved from Bing (`https://www.bing.com`) to DuckDuckGo (`https://duckduckgo.com`). Search engine fallback chain reordered: DuckDuckGo first, then Google. Bing removed entirely from the chain.
- **Hardcoded Bing references removed**: All redirect logic, fallback URL generation, and LLM prompt context now use `DEFAULT_SEARCH_ENGINE` constant instead of hardcoded `SearchEngine.BING`. Bare homepage redirects and ultimate fallbacks all point to DuckDuckGo.
- **Flask HTTP server is now portable**: Replaced absolute `/mnt/GameDrive/...` paths with `Path(__file__)` relative resolution. Added `main()` with `--port`, `--host`, `--no-banner` CLI args.
- **FastAPI version string synced**: `server.py` version bumped from `5.0.0-beta.1` → `5.0.0-beta.2`

### Fixed

- **Missing `SearchEngine` import in `agent_actions.py` mixin**: The `navigate` action handler referenced `SearchEngine` and `get_search_fallback_url` after the god-class refactor split them into `agent_actions.py`, but the imports stayed behind in `agent.py`. This caused `NameError` crashes whenever the LLM tried to navigate directly to a search engine URL.
- **Result text not displayed in interactive REPL**: `AgentProgress.complete()` in `ui.py` showed stats, downloads, and a ✓ banner, but silently dropped the actual `result` text from the agent's `done` action. Summarization/research tasks completed successfully but produced zero visible output. Now renders result text in a cyan "Result" panel above the success banner.
- **Bing bot detection blocking all searches**: Bing's aggressive headless detection was causing `about:blank#blocked` pages, click timeouts, and infinite loops. Removing Bing and defaulting to a real browser window resolves this.
- **MCP server port mismatch + missing entry point**: MCP docs referenced `blackreach-server` but the console script didn't exist. The Flask server also had no `main()` function. Fixed both — MCP now works out of the box after `pip install blackreach[server]`.

---

## [5.0.0-beta.1] - 2026-03-02

### Added

- **Full agent rearchitecture (v5)**: Rewrote the core ReAct loop for reliability and maintainability
- **DOM Walker**: Replaced HTML parser approach with live Playwright DOM extraction (`dom_walker.py`). Assigns numeric `[N]` IDs to interactive elements so the LLM can reference them precisely
- **Fallback search engine chain**: Agent now tries Bing → DuckDuckGo → Brave in sequence when one search engine blocks or returns poor results; replaces the previous hardcoded Google-only behavior
- **Challenge page detection**: Improved handling of DDoS-Guard, Cloudflare "checking your browser", and similar interstitial pages; agent waits for auto-resolution instead of immediately failing
- **LLM reasoning improvements**: Expanded text coverage sent to the LLM, improved prompt structure for better action extraction
- **Production hardening sprint**: Fixed 6 high-priority bugs including race conditions in parallel operations, resource leaks in browser teardown, and logic errors in stuck detection
- **Exception narrowing**: Narrowed ~50 bare `except Exception:` blocks to specific exception types (`PlaywrightError`, `BrowserError`, `OSError`, `ValueError`, etc.) across all modules
- **Named constants**: Extracted 18+ magic numbers in `browser.py` and `agent.py` into descriptive named constants
- **Import cleanup**: Removed duplicate imports and trivially-restating inline comments across the codebase

### Changed

- `AgentConfig.start_url` now defaults to Bing (more reliable in headless mode than Google)
- Challenge wait logic improved: page navigation during challenge detection is now handled gracefully
- `STEP_PAUSE_SECONDS`, `CHALLENGE_WAIT_SECONDS`, `RENDER_WAIT_SECONDS`, and other timing values are now named constants in `agent.py`

### Fixed

- Fixed race condition in `parallel_ops.py` where task cancellation could leave the thread pool in a bad state
- Fixed browser resource leak when `Hand.close()` raised an exception during teardown
- Fixed stuck detection false-positives when the agent legitimately revisited a search results page
- Fixed `download_history.import_history()` swallowing all exceptions silently (now logs the error)
- Fixed challenge page detection when a Playwright navigation exception fires mid-check

---

## [4.2.0-beta.2] - 2026-02-15

### Added

- **Site type detection** (`detection.py`): Classifies sites as STATIC / SPA / HYBRID / SEARCH_ENGINE for adaptive timeout tuning
- **Download landing page detection**: Recognizes file-hosting interstitial pages (MediaFire, Mega, Anna's Archive, LibGen) and instructs the agent to click through
- **Search block detection**: Detects when Google or DuckDuckGo is blocking automated queries and triggers fallback
- **Advanced Cloudflare bypass**: Improved stealth mode and timing to reduce Cloudflare challenge triggers

### Changed

- Parallel operations manager now handles `concurrent.futures` task boundaries with broad exception catches (intentional — documented)
- `SiteCharacteristics` dataclass added to `detection.py`; `get_site_characteristics()` function now consulted before every page load

---

## [4.0.0-beta.1] - 2026-01-30

### Added

- **Caching system** (`cache.py`): LRU cache with TTL eviction for page HTML and parsed elements; `PageCache` and `ResultCache`
- **API interface** (`api.py`): `browse()`, `download()`, `search()` convenience functions for programmatic use
- **Parallel operations** (`parallel_ops.py`): `ParallelFetcher`, `ParallelDownloader`, `ParallelSearcher` for concurrent work
- **Task scheduler** (`task_scheduler.py`): Priority queue for multi-task agent workflows
- **Download queue** (`download_queue.py`): Persistent queue with priority levels for bulk downloads
- **Progress tracking** (`progress.py`): `DownloadProgressTracker` and `TaskProgressTracker` with live callbacks

### Changed

- Config system (`config.py`) restored to stable schema; `ProviderConfig` dataclass now used for all provider settings
- AVAILABLE_MODELS dict centralizes all supported model names

---

## [3.3.0] - 2026-01-22

### Added

- **Session resume** (`session_manager.py`): Pause with Ctrl+C, resume with `blackreach run --resume <id>`; auto-saves session state to SQLite
- **Rate limiter** (`rate_limiter.py`): Per-domain token bucket; respects `Retry-After` headers
- **Timeout manager** (`timeout_manager.py`): Adaptive per-site timeouts based on observed load times
- **Retry strategy** (`retry_strategy.py`): Configurable backoff with jitter; `RetryManager` used throughout the agent loop
- **Multi-tab manager** (`multi_tab.py`): `SyncTabManager` for coordinated multi-tab browsing

---

## [3.0.0] - 2026-01-22

### Added

- **Content verification** (`content_verify.py`): MD5 + SHA256 checksums for every downloaded file; `IntegrityVerifier` for post-download validation
- **Search intelligence** (`search_intel.py`): Query rewriting, result scoring, source ranking across multiple search engines
- **Navigation context** (`nav_context.py`): `NavigationContext` tracks page value scores to guide the agent toward high-value pages
- **Site handlers** (`site_handlers.py`): Site-specific navigation hints for arXiv, GitHub, Wikipedia, LibGen, Anna's Archive
- **Download history** (`download_history.py`): SQLite-backed deduplication by URL and file hash

---

## [2.0.0] - 2026-01-22

### Added

- **Goal decomposition engine** (`goal_engine.py`): Breaks complex goals into subtasks; tracks subtask completion
- **Stuck detection** (`stuck_detector.py`): Detects page loops and repeated failures; triggers alternate strategies
- **Error recovery** (`error_recovery.py`): Categorizes errors and selects recovery strategies (retry, skip, alternate source)
- **Action tracker** (`action_tracker.py`): Records action outcomes and learns which selectors succeed on each site
- **Source manager** (`source_manager.py`): Manages multi-source failover; tracks which sources succeeded per query type
- **Exception hierarchy** (`exceptions.py`): ~25 specific exception classes (`CaptchaError`, `LoginRequiredError`, `PaywallError`, `RateLimitError`, `DownloadError`, etc.)

---

## [1.5.0] - 2026-01-22

### Added

- **Memory system** (`memory.py`): `SessionMemory` (RAM) + `PersistentMemory` (SQLite); agent learns from past sessions
- **Stealth mode** (`stealth.py`): Randomized viewport, user-agent rotation, human-like timing to reduce bot detection
- **Resilience** (`resilience.py`): Circuit breaker with configurable failure thresholds
- **Knowledge base** (`knowledge.py`): Curated list of content sources by category; `reason_about_goal()` selects the best starting point
- **Cookie manager** (`cookie_manager.py`): Profile-based cookie storage; restores session cookies across runs
- **Metadata extraction** (`metadata_extract.py`): Extracts PDF, EPUB, and image metadata post-download

### Changed

- Agent now uses full ReAct loop: Observe → Think → Act with step-by-step logging

---

## [0.5.0] - 2026-01-20

### Added

- Initial release of Blackreach
- Playwright-based browser automation via `Hand` class
- Basic DOM parsing via `Eyes` (BeautifulSoup)
- LLM integration supporting Ollama, OpenAI, Anthropic, Google, xAI (`llm.py`)
- CLI interface (`cli.py`) with `blackreach run`, `blackreach config`, `blackreach history`
- Configuration system (`config.py`) with YAML file and optional keyring for API keys
- Download detection and file saving
- Basic test suite (297 tests)

---

[Unreleased]: https://github.com/Null-Phnix/Blackreach/compare/v5.0.0-beta.2...HEAD
[5.0.0-beta.2]: https://github.com/Null-Phnix/Blackreach/compare/v5.0.0-beta.1...v5.0.0-beta.2
[5.0.0-beta.1]: https://github.com/Null-Phnix/Blackreach/compare/v4.2.0-beta.2...v5.0.0-beta.1
[4.2.0-beta.2]: https://github.com/phnix/blackreach/compare/v4.0.0-beta.1...v4.2.0-beta.2
[4.0.0-beta.1]: https://github.com/phnix/blackreach/compare/v3.3.0...v4.0.0-beta.1
[3.3.0]: https://github.com/phnix/blackreach/compare/v3.0.0...v3.3.0
[3.0.0]: https://github.com/phnix/blackreach/compare/v2.0.0...v3.0.0
[2.0.0]: https://github.com/phnix/blackreach/compare/v1.5.0...v2.0.0
[1.5.0]: https://github.com/phnix/blackreach/compare/v0.5.0...v1.5.0
[0.5.0]: https://github.com/phnix/blackreach/releases/tag/v0.5.0
