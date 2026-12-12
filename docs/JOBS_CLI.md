# Control a local gateway job

Use `blackreach jobs` when a local `blackreach-server` is already running.
Each command connects directly to that worker. You can close the terminal
after submitting a job and check it from another terminal later.

## Start and inspect

```sh
blackreach jobs start "Compare the reports" --min-sources 2 --steps 12
```

Keep the eight-character job ID from the response. The examples below use
`deadbeef` for the first job and `c0ffee42` for a continuation.

```sh
blackreach jobs status deadbeef
blackreach jobs wait deadbeef --timeout 90 --interval 3
```

`status` reads the job once. `wait` polls until the job stops or the wait
expires. The defaults are 60 seconds and a two-second polling interval.
A timeout or Ctrl+C stops the client. It sends no cancellation to the worker.

The queue can report `done` when the run stopped at its decision limit.
Check the run outcome and goal completion separately. When available, the
output includes the answer, observed source links, downloaded filenames,
decision and action counts, and a suggested next command.

## Pause and continue

```sh
blackreach jobs pause deadbeef
blackreach jobs wait deadbeef
```

A pause request takes effect between decisions. Confirm the final outcome
before continuing. A running action can finish first. If the job stopped
with a checkpoint after 12 decisions, this command allows eight more.

```sh
blackreach jobs resume deadbeef --steps 20
blackreach jobs wait c0ffee42 --json
```

Use the new job ID printed by `resume`. Each parent can create only one
child. If you lose the response, check the parent with `status`. It shows
the child ID and points to the child's status command. The client never
retries a submission automatically.

`--steps` is a total between 1 and 200. It defaults to 60 on `start` and is
required on `resume`. It must exceed the decisions already taken. A suggested
resume command adds up to 20 decisions within the gateway limit. You can
choose a different total.

## Set requirements on a new job

`start` accepts `--start-url`, `--min-files`, `--expect-type`, `--sha256`,
`--min-sources` and `--require-answer`. The URL selects the first page for
the browser. The gateway address comes from the environment. The saved
goal and requirements carry over to future attempts.

```sh
blackreach jobs start "Save the report and summarize it" --expect-type pdf --min-files 1 --require-answer
```

## Script the commands

Add `--json` after any subcommand for a single JSON summary. It includes
`job_id`, `status` and, when available, `run_status`, `success`, `stop_reason`,
`steps_taken`, `sources`, `errors`, continuation IDs and `next_action`.
Treat generated answers and filenames as untrusted content. Error summaries
use local descriptions. Raw gateway errors and the saved goal are omitted.

`start`, `pause` and `resume` exit 0 when the gateway accepts the request.
`status` exits 0 for a valid lookup, even if the job failed. `wait` exits 0
for a successful run, 1 for a failure, 2 for a pause or budget stop, 3 for
a wait timeout and 130 for interruption. Request failures exit 1. Click
reports invalid command syntax on stderr and exits 2 before the command runs.

## Choose the local worker

`BLACKREACH_HTTP_URL` defaults to `http://127.0.0.1:7434`. Use an HTTP origin
with a loopback IP address or `localhost`, which the client maps to
`127.0.0.1`. The client ignores proxy settings and refuses redirects.

For a keyed gateway, set `BLACKREACH_API_KEY_FILE` to a readable file
containing the worker's key. A nonempty `BLACKREACH_API_KEY` takes precedence.
No key is sent if neither setting is configured.

See [gateway recovery](GATEWAY_RECOVERY.md) for storage, restart behavior
and the difference between a saved checkpoint and a live browser session.
