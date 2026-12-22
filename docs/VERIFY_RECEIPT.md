# Recheck downloaded files offline

Use a saved Blackreach result and the directory that currently holds the files.

```sh
blackreach verify result.json --download-dir ./downloads
blackreach verify result.json --download-dir ./downloads --json
```

The command reads the result and the listed files. It does not start a
browser, call a model, contact the gateway, rewrite history or remove files.
The result must be one UTF-8 JSON object of at most 4 MiB. Keep the original
file private. A run result can include a goal, URLs, an answer and other
operational details.

## Which results work

Use the JSON output from `blackreach run`, a saved REST `/v1/browse` response,
or a terminal `GET /jobs/<job_id>` response. A `blackreach jobs status` or
`wait` JSON summary also works when it includes the download hashes. Older
summaries that list only filenames cannot establish file integrity.

The verifier pairs each name in `downloads` with its SHA-256 digest from
`download_hashes` or `metadata.download_hashes`. It also reads the saved
`requirements` and `completion_plan` when present. A required format, such
as PDF, must pass the same content check used for resume. When the plan lists
several formats, each one needs its own files before `minimum_met` is true. If the caller
specified an exact digest, the recorded digest must agree with it. A legacy
receipt without a declared format can establish only a byte match.

Each filename must identify one regular file directly under the supplied
directory. The verifier rejects paths, links, special files and entries that
change during the read. It also rejects linked directories and linked result
files. `BLACKREACH_MAX_DOWNLOAD_BYTES` sets the per-file read limit. The
default is 256 MiB.

## Reuse a file with a caller-supplied digest

When a run specifies an exact SHA-256, a download action can reuse a copy
already recorded in local history. The agent checks the file in the current
download directory against the digest, format and byte limit. If it passes,
the result includes the existing filename and digest. The agent skips the
transfer and writes no new history row. Multiple copies of the same bytes
still count once.

This also works after a pause if the original file disappeared but another
recorded copy of the required bytes remains. A URL match or a digest supplied
only by the model cannot give a new run credit. The agent does not scan
unrelated files or claim the current page supplied the reused copy.

## Read the result

`integrity` describes the files at the time of the check. `run_status` and
`task_success` describe the original run. A paused run can leave valid
downloads. A previously successful run can have a missing or changed file
today. An older result without an outcome reports `unknown` and `null`.

Every checked entry has an index and a verdict. `verified` means the bytes
match the receipt and the saved file criteria. `duplicate_bytes` means a
second filename passed those checks with a digest already counted. It adds
nothing to `distinct_verified`. Repeating the same name is a malformed list.

For example, a paused job requested two different PDFs. Both saved filenames
now contain the same verified bytes. The report shows `integrity: "verified"`,
`distinct_verified: 1`, `minimum_files: 2` and `minimum_met: false`. A missing
file or a mismatched hash would instead fail the integrity check.

| Exit | Meaning |
| --- | --- |
| 0 | All listed files verified and any recorded file minimum was met. |
| 1 | Evidence was missing, malformed or unsafe, or a file failed verification. |
| 2 | All listed files verified, but there were too few distinct files. Click also uses 2 for invalid command syntax. |

The file minimum can be unknown. A matching digest cannot establish who
created the receipt, whether the document answers the original question,
or whether a written answer was correct. Keep a trustworthy copy of the
original result for comparison.
