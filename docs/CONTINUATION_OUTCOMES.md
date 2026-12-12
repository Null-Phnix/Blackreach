# Reading an outcome after resume

`BlackreachAPI.resume()` uses the saved decision budget unless you pass a new cumulative `max_steps`. The override lasts for that attempt and any checkpoint it creates. A later `browse()` call on the same API starts with the original budget and selects its own starting page.

Inspect the latest result after leaving the context so that resource cleanup has finished.

```python
with BlackreachAPI(config) as api:
    outcome = api.resume(session_id, max_steps=40, expected_checkpoint_id=checkpoint_id)

if outcome.result:
    print(outcome.result)
if not outcome.success:
    print(outcome.stop_reason, outcome.errors)
```

An answer can survive a browser shutdown or logging failure. The result keeps its text, sources and file receipts. A new context cleanup failure sets `success=False` and `stop_reason="cleanup_failed"` on the latest browse or resume result. An earlier failure keeps its original reason. The context preserves exceptions raised by the calling code, and calling `api.close()` explicitly still raises on cleanup failure.

The [jobs CLI](JOBS_CLI.md) also displays a sanitized answer and sources for `cleanup_failed` and `log_write_failed`. A failed job still makes `jobs wait` exit 1. A successful lookup with `jobs status` exits 0 even when the job itself failed.
