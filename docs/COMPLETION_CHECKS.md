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

Counts must be positive integers. An explicit `minimum_files` replaces the
number read from the request, up or down. A smaller number merges the listed
files into one item that any of their formats can meet. A larger one adds the
rest to the list. The caller's explicit file format wins over every inferred
format. One hash cannot represent two distinct files.
Blackreach rejects that combination before starting a browser. It checks
hashes in the engine and keeps the supplied digest out of its prompt hints.

## How a request is read

The goal is read once, into a list of requested files. The count, the formats
and the names all come from this list. The preview shows it under `Requested`
and in `completion_plan.items`:

| Field | Meaning |
| --- | --- |
| `minimum` | At least this many distinct files |
| `exact` | False when the text leaves the number open |
| `types` | Accepted formats. Any one of them is enough. Empty accepts any file |
| `names` | A file name or a paper, DOI or RFC number from the goal |
| `text` | The words this item came from |

| Goal | Reading |
| --- | --- |
| `Download the Windows 11 PDF` | 1 PDF |
| `Read 5 papers and download one PDF` | 1 PDF |
| `Download 2 PDFs and 3 EPUBs` | 2 PDFs and 3 EPUBs. Five PDFs do not meet it |
| `Download the PDF or the EPUB` | 1 file in either format |
| `Download the 2023 and 2024 PDFs` | 2 PDFs |
| `Download at least 6 PDFs` | 6 or more, not exact |
| `Download up to 5 PDFs` | 1 or more, not exact |
| `Download all the PDFs` | 1 or more, not exact |
| `Download a PDF about 2 datasets and 3 images` | At least 1 PDF. The second number could be a request, so the model has to report completion |
| `Save 6 JPGs of Paris and 2 of Rome` | 8 images |
| `How many PDFs are on the page?` | No file. An answer is enough |
| `Can you download 3 PDFs?` | 3 PDFs |

The run ends by itself only when every item is exact, all files are verified
and each requested name matches a saved file. If one item is not exact, the
preview says which words are unclear, the prompt tells the model the same, and
the agent must report completion after the minimum is saved. An explicit
minimum settles the count.

A name that matches no saved file stops the automatic end. It does not stop
the agent from reporting completion, because mirrors rename files. The result
lists such names in `unmatched_names` (`metadata.unmatched_names` over HTTP
and in Python).

These are rules for common English requests. Check the preview, and pass
`--min-files` when it differs from what you meant. A successful format check cannot establish the title of the paper.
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
from the saved goal. Checkpoints that stored a single count keep that count.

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
