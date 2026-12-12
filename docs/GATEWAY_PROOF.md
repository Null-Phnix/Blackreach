# Verify pause and resume in Chromium

Run the [gateway demo](../examples/gateway_recovery_demo.py) from a Linux
checkout with the server dependencies and Playwright's Chromium installed.

```sh
.venv/bin/python examples/gateway_recovery_demo.py
```

The demo starts its own report site and two successive gateway processes on
temporary loopback ports. It uses the current Python interpreter for the
worker and every `python -m blackreach jobs` command. It creates a random
bearer key, separate home directory, fresh browser profiles, a job journal
and a SQLite database. The temporary directory is removed on exit. If your
Playwright installation uses a custom browser cache, set
`PLAYWRIGHT_BROWSERS_PATH` to that location.

## What the run measures

The fixture site generates a different report reference on every run. Only
the report page contains the value. The first worker rejects an unauthenticated
status request. An authenticated `jobs start` then asks for the reference
and one observed source, with a budget of three decisions.

The decision script waits on the index page while the CLI requests a pause.
The first decision finishes by clicking a real form button. The site counts
the submission and redirects Chromium to a text-only report. The agent saves
the report URL at the next decision boundary. The script waits for the
terminal pause, stops that worker and checks the SQLite checkpoint.

A fresh worker loads the same journal. The CLI checks the saved status and
requests a continuation with a total budget of five. Repeating the request
must point to the same child job. The new browser opens the report directly.
The second decision extracts its random reference and the observed source
ID from the browser observation.

A passing run prints JSON with `checks_passed: true`. The checks include
both job records, the browser launches and the fixture site's request counts.

| Check | Expected result |
| --- | --- |
| First job | Paused with one decision, one attempted action and a saved checkpoint |
| Fresh worker | Same parent outcome and one new child for the same session |
| Duplicate resume | `already_resumed` with the accepted child ID |
| Child | Successful answer with the generated reference and `[S2]` linked to `/report` |
| Cumulative work | Two decisions and one attempted action |
| Site requests | One form POST and two report GETs, one after the redirect and one on resume |
| SQLite | No remaining checkpoint for the completed task |

The site counts form submissions independently of the agent's action counter.
An extra refresh of the readable report also fails the check, even if the
answer is correct.

This demonstrates a controlled stop after a saved pause. Worker processes
and browser tabs are replaced. The demo uses the Flask gateway, real
headless Chromium and scripted decisions. It does not measure live model
quality or establish that an arbitrary browser operation can survive a crash.
See [gateway recovery](GATEWAY_RECOVERY.md) and the [jobs CLI](JOBS_CLI.md).
