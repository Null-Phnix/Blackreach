# Set the completion checks before a run

Start with an offline preview. It reads the request without contacting a
provider, starting a browser or creating a session database.

```sh
blackreach plan "Download three PDFs and summarize them" --min-sources 2
blackreach plan "Collect the report" --expect-type pdf --require-answer --json
```

Run the same goal with the same flags using `blackreach run`. The stored
plan is the one the engine uses for the whole run, including after a restart.

| Option | Python and HTTP field | Requirement |
| --- | --- | --- |
| `--min-files N` | `minimum_files` | At least N distinct verified files |
| `--expect-type TYPE` | `expected_type` | Every credited file passes this format's checks |
| `--sha256 HEX` | `sha256` | A single file matches the supplied 64-digit digest |
| `--require-answer` | `require_answer` | Nonblank written output, even after all files arrive |
| `--min-sources N` | `minimum_sources` | A written answer cites at least N distinct observed pages |

Counts must be positive integers. A minimum cannot reduce a larger count
already identified in the request. The caller's explicit file format wins
over the inferred format. One hash cannot represent two distinct files.
Blackreach rejects that combination before starting a browser. It checks
hashes in the engine and keeps the supplied digest out of its prompt hints.

If the preview says the count is unclear, the agent must explicitly finish
after saving at least one file. An explicit minimum can disambiguate that
request. A successful format check cannot establish the title of the paper.
Use a publisher's checksum when the exact edition matters.

## Use the same criteria in Python

```python
from pathlib import Path
from blackreach import BlackreachAPI, RunRequirements, plan
from blackreach.api import ApiConfig

goal = "Collect and compare the monthly reports"
criteria = RunRequirements(minimum_files=2, expected_type="pdf", minimum_sources=2)
print(plan(goal, requirements=criteria))

config = ApiConfig(memory_db=Path("research.db"), max_steps=25)
with BlackreachAPI(config) as api:
    outcome = api.browse(goal, requirements=criteria)
    if outcome.resumable:
        outcome = api.resume(
            outcome.session_id,
            max_steps=outcome.steps_taken + 20,
            expected_checkpoint_id=outcome.metadata["checkpoint_id"],
        )
```

`max_steps` is the total budget across attempts. A checkpoint ID changes on
every save. If the ID no longer matches, Blackreach reports `stale_checkpoint`
without attempting a browser action. The ID is a version check, not a
credential. On older checkpoints with no stored plan, the engine derives one
from the saved goal.

For a direct terminal run, use `--start-url` to select a first page. Select
the same SQLite file and download directory across attempts, especially
when working from another directory.

```sh
blackreach resumable --memory-db research.db --json
blackreach run --resume 7 --steps 45 --memory-db research.db --download-dir ./reports
```

The session ID and budget above are examples. To resume only one saved
revision, add `--checkpoint-id` with the ID from `resumable`. Continue a
gateway job through its [job handle](GATEWAY_RECOVERY.md) to preserve its
history and avoid a second dispatch.

## HTTP callers

The synchronous REST service accepts this object on `POST /v1/plan` for
preview or `POST /v1/browse` for execution. The asynchronous gateway accepts
it on `POST /browse`. Use the service's existing authentication.

```json
{
  "goal": "Collect and compare the monthly reports",
  "requirements": {
    "minimum_files": 2,
    "expected_type": "pdf",
    "minimum_sources": 2
  }
}
```

Use [run outcomes](RUNTIME_OUTCOMES.md) to distinguish job completion from
goal completion. The result identifies the submitted requirements, effective
completion plan, observed sources and file digests. Keep exported results
private, since goals, filenames and answers can contain sensitive data.

## File availability and task completion

`BlackreachAPI.download()` accepts `expected_type` and `sha256` as optional
keyword arguments. The REST download endpoint accepts the same fields.
Each returned file has its own `success`, `verified` and `sha256` values.
The Python result also exposes `task_success`. For example, one valid PDF
can be available after a two-file run stops. The REST response keeps the
file entry and reports false for the overall request. A legacy path-only
entry can report a file on disk, but carries no verified task success.

For a complete result that can be checked later, use `browse` with
requirements and keep its JSON outcome. See [offline verification](VERIFY_RECEIPT.md).
