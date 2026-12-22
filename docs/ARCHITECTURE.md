# How Blackreach runs a goal

Blackreach is a Python agent. It turns a goal into completion rules, observes
pages, selects actions and verifies the result. The CLI, Python API and HTTP
worker share the same agent. **Blackreach Browser** is a separate native Rust
application with its own repository, build and release cycle. You can develop,
test and package the agent without building the desktop application.

> **Browser limits for agent runs.**
> - The agent runs on StarSearch only when the daemon's `status` lists the
>   `document_id` feature and the installed client can send
>   `expected_document_id`. With an older daemon or client the job stops
>   before it loads a page, and its error names the part that is too old and how to fix it.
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

The agent may read a private-network page only on the host and port of the
caller's own start address, when that address is private. The start address
is the `start_url` of the run, an address in the goal, or the search page the
planner chose. The model, page text and a checkpoint cannot add to it. A start
at `http://127.0.0.1:8080/` opens `127.0.0.1:8080` and nothing else: another
port, `localhost:8080` and every other private address stay refused.

At the command line the person who types the start address chooses it. A
caller of the job gateway or the REST server is not that person, so both
refuse a private start, also one named in the goal or kept in a job that is
resumed. The gateway answers 400 with `code: "private_start_refused"`. The
operator can name hosts and ports that may be started on:
`BLACKREACH_LOCAL_STARTS=127.0.0.1:8080,localhost:3000`. An entry that is not
a private host with a port stops the start of the service.

**Before a visit.** Every visit of the agent goes through `Agent._goto`. Any
address other than the start address is looked up first, and a private one or
one that does not resolve fails the step before the browser connects. The
model is told why and the run goes on. A resumed run whose saved page is
refused goes on from its start page.

**Every connection of the browser.** A public page can ask for a private
address in a frame, an image, a script, a worker, a WebSocket or a redirect,
and none of these is a visit of the agent. The Chromium that Blackreach starts
therefore reaches the network only through a small proxy on loopback
(`blackreach/guarded_proxy.py`). It looks each name up once, refuses a private
address and one that is not http or https, and connects to the address it
judged, so a name that answers differently the second time (DNS rebinding)
changes nothing. Only the host and port of a private start address pass
unjudged. Your own proxy, when one is set, comes after it: the name is judged
on this machine, and your proxy is asked for a tunnel to the address that was
judged and not to the name: `CONNECT` to the number, also to port 80 for a
plain request, or a SOCKS5 connection to the number. The request inside is
the browser's own, with its `Host`, and TLS still names the site. A proxy
that opens no such tunnel does not work this way: the page gets a 502 and the
log says so. Its login is sent only to the proxy. WebRTC may not send UDP past the proxy. A plain HTTP request opens its
own connection through the guard. An HTTPS connection is judged once.

The guard does not stand before a Chrome that Blackreach attaches to over CDP.
Firefox and WebKit get the same guard, but it is tested with Chromium only, so
Blackreach does not start them unless `BLACKREACH_UNPROVEN_BROWSERS=firefox`
(or `webkit`, or both with a comma) is set. The StarSearch gateway refuses the address
before it connects.

**After a visit.** A redirect, a click or a script can still take a page to a
private address. The request has then been sent, and the check stops the
answer from being read. The agent reads only through an adapter that can tie
a read to the page it checked: Playwright with Chromium, or a StarSearch
daemon that lists `document_id`. It judges the page before the first read of a
step, after it, again after the last read and before the prompt is built, and
after each action. A refused page is left and its content dropped. A refused
page stays refused until another document replaces it. Playwright leaves the
page for a blank one, and the run ends at the next step because no page is
left to read. StarSearch goes back to the page before it.

**Screenshots.** Both adapters judge the page before and after the capture and
write the file only then. A refusal also removes an older image at that path.

**Downloads.** A download address may never be private, also when the start
address is. A direct fetch judges the name, and then the IP it connected to
before it sends the request, for each redirect too. Through a proxy from the
environment only the name is judged. A download the browser makes itself is
judged by the name of its final address, not by the IP that served it.

| Adapter | What is judged |
| --- | --- |
| Playwright with Chromium | Every connection, by the guard described above, before it is made. Every main-frame document since the last check, by its address. Documents are told apart by Chromium's loader id over a CDP session. |
| Playwright with Firefox or WebKit | Not started by default, because the guard is tested with Chromium only. With `BLACKREACH_UNPROVEN_BROWSERS` set they run behind the same guard, and every main-frame document is judged by its address. |
| StarSearch | The location after each navigation. One that cannot be read is asked for again for up to five seconds and then counts as private. The daemon's egress gateway refuses private addresses before it connects. Each check also records the daemon's id for the document it judged. Every agent read (HTML, address, title, script) names that id, and the daemon refuses a read from any other document. A refused read is dropped and the page is judged again. A daemon whose `status` does not list `document_id` is not read at all. |

Two answers of the StarSearch daemon end a step, and the run goes on. Both
need a StarSearch client that has an error of its own for each. With an older
client they are failed commands like any other, except a
failed connection, which every client reports.

- **The daemon closed the session, or the connection to it failed.** The hand lets the session go and the
  step fails with "The browser daemon closed the session". The address of a
  closed session is not judged: it cannot be read at all, and that says
  nothing about a private page. The next step opens a new session and judges
  its page before it reads.
- **The address of a visit is a file download.** The tab keeps the page it
  showed, that page is judged as before the visit, and the step fails with a
  text that says the address is a file and that the download action gets it.

A start page on a private address, such as a local test page, is allowed,
and so are other pages on its host and port. A redirect or a click from there
to another private address is refused, and so is one from a public page.

### What a page can ask of the model

Text of a page is data. Each heading of the prompt carries a random token, so
page text cannot pose as a heading, and code refuses any action whose text or
address holds that token. Nothing else in a typed text is refused. A page
that talks the model into it can get words of the goal typed into its form or
put into an address: whether a field is a search field, or a text is one the
user asked to send, cannot be told from what the page says of itself.

See [setup and live browser checks](START_HERE.md) to verify a particular
installation. Two launchers can point to different checkouts even when their
version strings match.
