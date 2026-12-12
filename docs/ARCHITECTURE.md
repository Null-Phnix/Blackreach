# How Blackreach runs a goal

Blackreach is a Python agent. It turns a goal into completion rules, observes
pages, selects actions and verifies the result. The CLI, Python API and HTTP
worker share the same agent. **Blackreach Browser** is a separate native Rust
application with its own repository, build and release cycle. You can develop,
test and package the agent without building the desktop application.

## Which project owns a change?

| Change | Owner |
| --- | --- |
| Planning, model decisions, citations, downloads and resuming work | This repository |
| How the agent uses a browser session | This repository, through `blackreach.browser.Hand` |
| Browser process, page implementation, session capacity and client protocol | StarSearch |
| Native browser window, tabs and desktop releases | Blackreach Browser |
| Search, scraping and batch routes in the installed suite | Huginn |
| Tools exposed to an MCP caller | The separate blackreach-mcp adapter |

Keep each project's dependencies and release files in its own repository.
For the installed services and request routing, see the [suite guide](WEB_TOOL_SUITE.md).

## One decision at a time

1. The [plan](COMPLETION_CHECKS.md) binds file, answer and citation requirements
   before the first model call. These rules travel with the checkpoint.
2. `agent.py` opens the requested page. StarSearch owns its navigation. The
   agent avoids a second HTTP request outside that session.
3. `dom_walker.py` reads the visible document and numbers interactive elements.
   `decisions.py` decodes one model action. A malformed reply leaves the page
   in place. A model-requested wait must be between zero and 60 seconds.
4. `agent_actions.py` resolves the current target. If a numbered target has
   disappeared or matches more than one control, the agent must observe again.
   An unnumbered input also needs exactly one match. A learned selector
   cannot override an explicit element ID or selector.
5. A completion request triggers [artifact checks](ARTIFACT_VERIFICATION.md)
   and [citation checks](RUNTIME_OUTCOMES.md#research-citations).
   An interrupted run can retain [progress](CONTINUATION_OUTCOMES.md).
   A checkpoint does not restore an authenticated browser session.

## One browser per agent

`blackreach.browser` selects an adapter when the process imports it.
Set `BLACKREACH_BROWSER_BACKEND` before starting the process.

| Setting | Behavior |
| --- | --- |
| `starsearch` | Use the separately installed Python client and daemon. A missing client or failed session is an error. |
| `playwright` | Use the standalone Python driver and a locally installed browser. |
| `auto` | Choose StarSearch when the client and socket are present, otherwise use Playwright. |

The adapters share configuration and exception types. A StarSearch hand
owns its session and client connection. Closing the hand leaves the daemon
running. A Playwright hand owns its driver and must release it even after a
failed launch. When connected to an existing browser, it closes only
tabs or contexts it created. The direct search helper uses a short-lived socket and can run
without the Python client.

See [setup and live browser checks](START_HERE.md) to verify a particular
installation. Two launchers can point to different checkouts even when their
version strings match.
