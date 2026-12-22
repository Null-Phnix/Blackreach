# How Blackreach runs a goal

Blackreach is a Python agent. It turns a goal into completion rules, observes
pages, selects actions and verifies the result. The CLI, Python API and HTTP
worker share the same agent. **Blackreach Browser** is a separate native Rust
application with its own repository, build and release cycle. You can develop,
test and package the agent without building the desktop application.

> **Browser limits for agent runs.**
> - The agent runs on StarSearch only when the daemon's `status` lists the
>   `document_id` feature and the installed client can send
>   `expected_document_id`. That needs StarSearch 0.2.0 built with change
>   958. With an older daemon or client the job stops before it loads a
>   page, and its error names the part that is too old and how to fix it.
>   That includes `auto` when the StarSearch client and socket are installed.
> - On a direct connection, Firefox and WebKit refuse every web page,
>   because they report no server address. Use Chromium.
>
> See [Pages on a private network](#pages-on-a-private-network).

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
| `auto` | Choose StarSearch when the client and socket are present, otherwise use Playwright. Agent runs stop on a StarSearch daemon without the `document_id` feature. |

The adapters share configuration and exception types. A StarSearch hand
owns its session and client connection. Closing the hand leaves the daemon
running. A Playwright hand owns its driver and must release it even after a
failed launch. When connected to an existing browser, it closes only
tabs or contexts it created. The direct search helper uses a short-lived socket and can run
without the Python client.

`search()` asks Huginn first and StarSearch second. An empty list means a
search ran and found nothing. When both fail it raises `SearchUnavailableError`,
and `POST /v1/search` answers 503 with the same message.

### Pages on a private network

A redirect, a click or a script can take a page to a private address the
agent did not ask for. The agent reads only through an adapter that can tie
a read to the page it checked, which today is Playwright. It checks the page
before and after each read, and a refused page is blanked and its content
dropped. A refused page stays refused until another document replaces it.

| Adapter | What is judged |
| --- | --- |
| Playwright with Chromium | Every main-frame document since the last check, by its address and, on a direct connection, by the IP Chromium reports for the server that sent it. Documents and servers are joined by Chromium's loader id over a CDP session. |
| Playwright with Firefox or WebKit | These browsers have no CDP, so no server address. On a direct connection every web page is refused. Use Chromium, or a proxy, where only the address is judged. |
| StarSearch | The location after each navigation. The daemon's egress gateway refuses private addresses before it connects (StarSearch change 946). Each check also records the daemon's id for the document it judged. Every agent read (HTML, address, title, script) names that id, and the daemon refuses a read from any other document. A refused read is dropped and the page is judged again. A daemon whose `status` does not list `document_id` is not read at all. |

Two answers of the StarSearch daemon end a step, and the run goes on. Both
need the StarSearch client from change 991, which gives each an error of its
own. With an older client they are failed commands like any other.

- **The daemon closed the session.** The hand lets the session go and the
  step fails with "The browser daemon closed the session". The address of a
  closed session is not judged: it cannot be read at all, and that says
  nothing about a private page. The next step opens a new session and judges
  its page before it reads.
- **The address of a visit is a file download.** The tab keeps the page it
  showed, that page is judged as before the visit, and the step fails with a
  text that says the address is a file and that the download action gets it.

Behind a proxy the server address is the proxy's, so only the address is
judged. A page the caller asked for on a private address, such as a local
test page, is allowed, and so are pages it leads to.

See [setup and live browser checks](START_HERE.md) to verify a particular
installation. Two launchers can point to different checkouts even when their
version strings match.
