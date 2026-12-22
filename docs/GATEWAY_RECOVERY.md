# Pause and resume an HTTP job

The Flask gateway started by `blackreach-server` can pause a running job and
continue a saved checkpoint under a new job ID. Resume opens a fresh browser.
It does not restore cookies, a logged-in tab or an in-flight operation.

These routes use the same access rules as `GET /jobs`. With a configured API
key, send `Authorization: Bearer <key>` even on loopback. Keyless operation
requires a loopback listener and a loopback Host header, and refuses requests
that a browser sends from a page on another site. Use
`Content-Type: application/json` for both control requests.

## Submit and inspect a run

`POST /browse` still returns HTTP 202 with `job_id` and `status: "pending"`.
The optional `requirements` object sets additional completion checks.

```json
{
  "goal": "Compare the reports",
  "max_steps": 12,
  "requirements": {"minimum_sources": 2, "require_answer": true}
}
```

The gateway checks the requirements against the goal before queuing work.
For example, one `sha256` cannot identify two distinct required files.
The job records the normalized caller inputs. A continuation uses the saved
requirements. The resume route accepts no goal, URL, requirements or session
override.

Poll `GET /jobs/<job_id>`. The job's `status` reports queue progress.
`done` means the agent returned a non-error outcome. Check `success` for
completion and read `run_status`, `stop_reason` and `errors` for the outcome.
An agent error produces `status: "failed"` and `run_status: "error"`. A gateway
failure can have an `error_code` without an agent outcome.

## Request a pause

Send `POST /jobs/<job_id>/pause` with `{}` while the job is running.
The gateway records the request before returning HTTP 202.

```json
{"job_id": "deadbeef", "status": "running", "pause_requested": true}
```

The agent checks the request before each decision. Navigation, a provider
call or an action already in progress can finish first. Repeating the request
while the job runs is safe. Poll until the job stops. A saved pause has
`run_status: "paused"` and `resumable: true`. Completion, a budget stop or an
error can still win the race. A request alone proves no checkpoint was saved.

## Continue a checkpoint

Use the latest stopped job with `resumable: true` and no `resumed_by_job_id`.
This includes a failed run if the agent explicitly saved or retained its
checkpoint. Send `POST /jobs/deadbeef/resume` with exactly one JSON field.

```json
{"max_steps": 20}
```

The integer is the new **total** decision budget. It must exceed
`steps_taken` and cannot exceed 200. After 12 decisions, a total of 20 permits
eight more. A pause after three decisions in a 200-step run can continue with
a total of four. A run that already used 200 decisions cannot continue
through this gateway.

The gateway commits both links before queuing the child. The HTTP 202
response gives the new polling handle.

```json
{"job_id": "c0ffee42", "parent_job_id": "deadbeef", "status": "pending"}
```

The parent keeps its original outcome and adds `resumed_by_job_id`. If a
response is lost, poll the parent or repeat the request. A repeat returns
HTTP 409 with `code: "already_resumed"` and the existing child's `job_id`.
Only the child can produce another continuation. Retention may eventually
remove either job, so follow the latest ID while it remains available.

| HTTP response | What to do |
| --- | --- |
| 400 | Correct the JSON or increase the total above the decisions already used. |
| 401 or 421 | Check the bearer key or the loopback Host header. |
| 403 | A web page on another site sent the request. Configure an API key and send it. |
| 404 | The job ID is unknown or has expired. |
| 409 | Follow the existing child, or inspect why the job cannot pause or resume. |
| 413 | The goal is over 20,000 characters, or the request body is over 256 KB. Shorten it. |
| 503 | Check the job store and `GET /health`. A degraded store refuses new jobs and controls, and health then answers 503. |

## Recovery limits

Run one gateway process per journal. Its request threads share one job lock
and one worker. Keep `BLACKREACH_JOB_STATE_FILE` (the job journal),
`BLACKREACH_MEMORY_DB` (SQLite, default `./memory.db`) and
`BLACKREACH_DOWNLOAD_DIR` (default `downloads` under the project root)
consistent across restarts. Use absolute paths when the working directory
can change. The files can contain private goals, URLs, results and screenshots.
The gateway closes the `_shots` folder to other users of the machine (`0700`),
and the memory database and each screenshot too (`0600`), also when they
exist. The download folder itself keeps the mode you gave it, so another
program can still read the files a job saved. A file of another user, a link in the place of a file or of
`_shots`, and access rights that cannot be changed stop the gateway or the
job with an error that names the path. On a file system that keeps no access
rights the log says so once and the work goes on.

**Which folder is safe.** The memory database, the screenshots and the caches
are stored only in a folder where no other user can change a name. One rule
decides it (`trusted_folder` in `blackreach/private_files.py`):

- The folder is resolved first, with every link, and that place is the one
  that is used afterwards.
- The folder itself belongs to you or to root, and nobody else may write to
  it. The sticky bit does not help here: `/tmp` is refused.
- Every folder above it belongs to you or to root, and nobody else may write
  to it, or it has the sticky bit. So a folder of your own below `/tmp` is fine.
- "Nobody else may write" means no right for everybody, and no right for a
  group unless that group is yours alone: it lists no other member, and no
  other account has it as its main group. A folder with mode 0775 and your own
  private group, as a umask of 002 makes it, is accepted.

A refusal names the folder at fault. For a folder of yours it also names the
command that closes it, such as `chmod g-w,o-w /srv/shared`, and not for a
folder that is meant to be shared, such as `/tmp`. It is the error of the job, of `blackreach run`
and of the MCP tool, not a traceback. `./memory.db` in `/tmp`, or in any other
folder that everybody can write to, is therefore refused: start the gateway
in a folder of your own, or set `BLACKREACH_MEMORY_DB`.

Limits: access lists (ACLs) are not read. On a system whose account directory
does not list its users, a group cannot be shown to be yours alone. In a
container where root's folders show as another user, every path is refused. The folder of the memory database is left as it is, because
by default it is the folder the gateway was started in.

A job may not start on a private address such as `http://127.0.0.1:8080/`,
in `start_url` or in the goal. `POST /browse` and a resume answer 400 with
`code: "private_start_refused"`. To allow one, name its host and port before
the start: `BLACKREACH_LOCAL_STARTS=127.0.0.1:8080`. Several are separated by
commas. Only that host and port is then open to the job.

The agent checks the saved checkpoint ID before navigation. A replaced
checkpoint yields `stale_checkpoint`. A missing checkpoint yields
`state_load_failed`. Older jobs lack a checkpoint ID. The gateway checks
their session, goal, decision count and requirements before resume. Keep
other clients from writing the same session concurrently. Legacy comparisons
cannot establish that two otherwise identical saves are the same revision.

On startup, retained terminal results remain available. Pending and running
jobs become failed with `error_code: "service_restarted"`. The gateway never
replays them automatically or releases a consumed parent for another attempt.
Inspect any prior effects before starting a new job. A journal entry cannot
prove whether a browser action finished just before a crash.

See [agent run outcomes](RUNTIME_OUTCOMES.md) for checkpoint and counter
semantics. The [offline tests](../tests/test_gateway_recovery.py) use Flask's
in-process client, private files and scripted browser decisions.
