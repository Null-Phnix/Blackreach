# Checking a download

A format check establishes that the bytes pass Blackreach's structural checks for that format. Two different reports can both pass the PDF check. If you know the exact edition you need, supply its SHA-256 from a trusted source.

```python
from blackreach.run_requirements import RunRequirements

# agent is an existing Agent. publisher_digest is a trusted 64-digit hex string.
criteria = RunRequirements(expected_type="pdf", sha256=publisher_digest)
result = agent.run("Download the annual report", requirements=criteria)
```

Both fields are optional. Blackreach normalizes letter case. One digest can identify only one distinct file. A single format applies to every credited file in the run. The accepted names are `pdf`, `epub`, `mobi`, `azw3`, `djvu`, `html`, `text`, `image` and `zip`. MOBI and AZW3 share a container check. EPUB requires EPUB structure in the ZIP container. These are screening checks, and files can still fail in a reader.

## Which type applies

The caller's explicit type takes precedence. Without it, Blackreach looks for an affirmative download request with one clear format. “Download the PDF, not HTML” requires a PDF. “Download a paper about PDF compression” and “Download a PDF or an EPUB” leave the run-wide format open. The English parser can miss unusual wording. Use explicit criteria when the distinction matters.

The saved plan preserves the resolved type and digest across resume. If that plan has no type, a direct URL ending in `.pdf` supplies a PDF expectation for that action. A model hint can fill in an omitted criterion. A conflicting hint stops the action before transfer. Both direct links and clicked downloads go through the same byte checks.

## Reading a rejected action

A rejected action returns `skipped: true`, a `reason` and a short `verification` message for the checks below. It earns no download credit.

| Reason | What happened |
| --- | --- |
| `requirement_conflict` | The model requested a different type or digest. |
| `invalid` | The browser supplied no path or the file was missing. |
| `unsafe_path` | The receipt pointed outside the configured directory, to a link or to another unsuitable entry. |
| `download changed` | The receipt disagreed with the file or the file or directory changed during inspection. |
| `wrong_format` | The bytes were a different format, such as an HTML page returned for a PDF. |
| `sha256_mismatch` | The file passed the format check but differed from the requested bytes. |
| `duplicate content` | Another verified copy already existed. |

The verifier also reports `corrupted`, `placeholder` and `too_small`. A history row only blocks a fresh transfer when its file still matches the required bytes and format. The agent rechecks recorded files before crediting them on resume. That recheck never removes a file.

## File handling limits

The agent snapshots the configured directory before transfer. It accepts only a regular file directly inside it, with one link and a matching browser receipt. On Linux it opens the directory and file without following final symlinks. It rechecks the directory identity and the file's identity, size, timestamps and link count before recording or removing the entry. Cleanup of rejected or duplicate files uses the open directory descriptor. On platforms without descriptor-relative cleanup, the file stays on disk.

These checks cover the action handler after the browser reports a transfer. The browser's earlier write is a separate operation. Use a private download directory. Filesystem checks and the subsequent history write or unlink are separate system calls, so another writer can still race the final check.

Run the offline regression tests with `python -m pytest tests/test_artifact_acceptance.py tests/test_artifact_requirements.py tests/test_download_action_contract.py tests/test_download_progress.py`.
