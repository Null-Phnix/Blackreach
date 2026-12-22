# Agent run outcomes

`Agent.run()` and `Agent.resume()` return the existing result dictionary with
explicit lifecycle fields. The CLI and TUI should render `status`, `stop_reason`,
and `error`, and show a resume hint only when `resumable` is true.

| Status | Meaning | Usual stop reason |
| --- | --- | --- |
| `success` | The completion checks passed without a terminal error | `goal_complete` |
| `max_steps` | The saved total decision budget was consumed | `max_steps` |
| `paused` | A requested pause saved progress successfully | `paused` |
| `interrupted` | An interruption saved progress successfully | `interrupted` |
| `error` | A terminal runtime or finalization failure | See below |

Error reasons are `permanent_error`, `initialization_failed`,
`browser_start_failed`, `navigation_failed`, `state_load_failed`,
`state_save_failed`, `cleanup_failed`, and `log_write_failed`. `error` contains a
redacted diagnostic string or `None`. A terminal error always overrides a
contradictory completion result. `success` is true only for `status=success`.

`steps_taken` counts cumulative decisions attempted, including decisions that
finish, fail, or are interrupted. Pausing before a decision does not consume it.
`actions_taken` counts cumulative action dispatch attempts, including failed or
interrupted actions. Completion, observation, and internal recovery navigation
do not count as actions. Both counters survive resume; action history remains
bounded independently. Legacy snapshots that lack the monotonic action counter
use their retained history length and set `actions_count_estimated=true`.
Legacy decision counts retain their saved `current_step`; older checkpoint
semantics cannot be reconstructed exactly from bounded history.

Resume restores saved progress and clears the previous pause request. Its saved
budget remains in effect unless the caller supplies `resume(..., max_steps=N)`.
An exhausted saved budget does not start a browser or call a provider. To make
additional progress, the new total budget must exceed `steps_taken`.

When the caller supplies a starting URL, failure to open that URL ends the run
with `navigation_failed` before the first decision. This also applies to a search
results URL. If the planner selected the initial search itself, it may still
retry with another search provider.

Successful completion removes its checkpoint. Max-step, pause, interruption,
and terminal decision-error exits save checkpoints; save failure produces an error and cannot claim that a
new checkpoint is resumable. Resume navigation failure retains the loaded
checkpoint and its previous progress. Browser login state and cookies are not
part of this checkpoint contract.

A terminal exit that cannot save newer progress invalidates its older checkpoint
so a later resume cannot replay already attempted actions. Navigation failures
before resumed decisions explicitly preserve the unchanged loaded checkpoint.

Session-end logs contain status, stop reason, redacted error, decisions, and
actions. They do not retain model reasoning, raw prompts/responses, entered text,
or credential fields. Log sink failure is reported as `log_write_failed`.


## Download progress

An accepted download creates one SQLite history row. Its filename, byte count
and SHA-256 digest describe the bytes checked by the content verifier. The
agent and CLI JSON return the filename list in `downloads` and the digest for
each name in `download_hashes`. Browse API and HTTP callers can read the same
mapping in `metadata.download_hashes`.

A fresh agent checks the saved files before giving the model its progress.
The engine checks again before accepting completion or stopping automatically
at the download count, and after browser shutdown before recording success.
If a required file disappears on shutdown, `artifact_changed` preserves the
remaining progress when the checkpoint can be saved. Each digest counts once. Missing, unreadable, changed
or linked files lose credit. Rechecking leaves the files and historical rows
alone. If the goal still needs a file, the agent can try again within its
decision budget. A stopped job can be resumed with an increased total budget.

For earlier checkpoints without hashes, the engine looks for one unambiguous
digest per filename in the saved URLs' history. It cannot give credit when
that evidence is missing or contradictory. Existing duplicate history rows
are preserved. A digest proves byte identity at check time. It cannot tell
whether the document answers the request or prevent a later edit.

## Written answers

For explicit summary, comparison and explanation requests, a completion reason
alone cannot finish the run. The model must supply nonblank text in `result`.
An empty answer consumes a decision and gives the model a correction. If the
budget runs out, the usual checkpoint and resume rules apply. A combined
request such as “Download one PDF, then summarize it” needs both the file and
the answer. A navigation-only request can still finish without an answer.

This check recognizes a limited set of English requests at clause boundaries.
It checks that an answer exists. It cannot establish factual accuracy, quality
or citation support. An explicit `done: false` by itself is never a completion.

## How many files count

Planning and both completion paths use the same interpretation in
`blackreach/goal_requirements.py`. “Get the PDF” requires one verified file.
“Download three PDFs” requires three. “Download the PDF and the EPUB” requires
one of each. See [how a request is read](COMPLETION_CHECKS.md#how-a-request-is-read). A grouped number such as 1,000 is a
single count. A large request produces one download subtask carrying that
count, so the planner can start without allocating one object per file.

For a year naming one document, a bare paper ID, a range or a vague quantity,
the engine requires the lowest reasonable number of files and waits for an
explicit completion decision. It cannot prove all parts of a range were covered.
Counts apply to distinct file contents. A requested file name or ID is compared
with the saved names only. It does not establish what a file contains. These English rules describe progress and grant no permissions.

## Compare a terminal with a worker

Run `blackreach doctor --offline --json` from the directory where you normally
start Blackreach. It reports the imported package path and, for a Git checkout,
its current revision. These local details stay out of public health responses.

The CLI, both HTTP health endpoints and agent outcomes share a `runtime` object.
The browse API and job results carry this object in `metadata.runtime`. It records
the package version, a SHA-256 digest of application source files and prompts,
the selected browser backend, and whether the required client can be imported.
The process snapshots these values on first use. This lets a running worker
keep reporting its startup identity after the checkout changes. Restarting a
worker is a separate operational action.

To compare against a saved HTTP health response or suite doctor JSON, run

```sh
blackreach doctor --offline --compare-health health.json
blackreach doctor --offline --json --compare-health - < health.json
```

With the comparison option, exit 0 means matching source and backend, 1 means
a known difference, and 2 means there is insufficient evidence. An older
worker lacking a digest cannot prove a match. Without that option the command
keeps its usual behavior. The comparison never contacts the service itself.

The digest covers Python modules in `blackreach`, `blackreach/extras` and
`mcp_server`, plus text files in `prompts`. It excludes Git metadata, user
configuration, dependencies, saved sessions and downloads. Builds can share the
same files despite different Git ancestry. A match does not check that a browser
can launch, a model is reachable or a job ran successfully.

## What a checkpoint remembers

Saved action history contains the action name and whether it succeeded or was
skipped. It excludes arguments, typed values, model notes and raw exception
details. Failure history keeps the count with generic messages. Resuming an old
snapshot filters its history before the next model decision. Reading a snapshot
does not modify the row. A later save writes the reduced format.

A skipped download still counts as an attempted action. It earns no file
credit and does not teach the agent that its selector succeeded.

This is data minimization for action history. The local database still stores
the goal, page and download URLs, filenames, digests and separate operational
records. A website can copy form values into a URL. Treat the database as
private. This change does not purge earlier data, screenshots or backups.

## Research citations

For an explicit request such as “Compare the reports and cite two sources,”
the browser assigns an ID to each page with readable text. The model uses
inline references such as `[S1]` and `[S2]` in the answer. Both terminals
show the observed URLs beside the answer. CLI JSON returns `sources`, and
browse API calls and gateway jobs return `metadata.sources`.

A completion with an unknown ID, too few distinct sources or citations alone
consumes a decision and asks for a correction. Only cited pages are returned.
A page reached after a redirect uses the address in the DOM observation.
The source list omits credentials, query strings and fragments. Different
queries on the same path count once. When `query_omitted` is true, the public
link may lead to a different view. This filtering applies to the source list.
The answer itself is still model-generated text.

Source IDs and excerpts are transient. A fresh agent must observe the pages
again after resuming. The citation check proves that the reference names a
page Blackreach observed. It cannot establish that the page supports a claim
or validate arbitrary links the model writes in its answer.

Run `python examples/research_evidence_demo.py` from a checkout with Chromium
installed. The script serves two local reports, deliberately submits an
invented source ID, and checks the correction. It uses no live model.

If the answer copies a distinctive code like `AB-1234` or `REF_3199` seen on
an uncited page, the engine asks for that page or a correction. This catches
an index page cited in place of the document containing the code. It compares
hyphenated and underscored alphanumeric identifiers during this run. It cannot
prove the meaning of a sentence, validate every number or detect an identifier
that no observed page contained. The check stores no extra excerpts on disk.

## Concurrent resume

A resume takes an exclusive, nonblocking operating-system lock before it
loads the checkpoint. A second local caller gets `checkpoint_busy` without
opening a browser or dispatching a decision. Other session IDs can continue
independently. The empty local marker in `.<database>.resume-locks` can
remain after exit. Its existence says nothing about whether a run is active.
The operating system releases the lock when the descriptor closes or the
process exits. Do not remove markers while clients are running.

Before saving or retiring a versioned checkpoint the engine rechecks its
revision in a short SQLite write transaction. An unexpected change produces
`stale_checkpoint` and preserves the newer row. No database write lock is
held while a model thinks or a browser is open.

A shared Python client rejects concurrent operations with `client_busy`.
Use a separate client for each concurrently active run. Legacy checkpoints
without a revision use a fingerprint of the exact saved row on first resume.
The next successful save assigns a new revision.

These are local coordination mechanisms. Use a private writable directory,
one gateway process per journal and the same database path across callers.
They cannot coordinate unrelated database copies or guarantee that an external
site received a form exactly once after a process dies mid-action.
