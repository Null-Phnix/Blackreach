# How Blackreach saves downloads

Playwright and StarSearch share a save routine. A completed transfer returns the saved filename, path, byte count, SHA-256, source URL and action name. The URL is the request URL for direct HTTP transfers and the browser event URL for Playwright downloads. The agent then applies the [requested format and digest checks](ARTIFACT_VERIFICATION.md) before awarding credit.

## Limits

The default per-file limit is **256 MiB** (268,435,456 bytes). To raise it to 512 MiB for a shell session, run the following before starting Blackreach.

```sh
export BLACKREACH_MAX_DOWNLOAD_BYTES=536870912
```

The setting takes a positive decimal integer in bytes. An invalid setting fails the transfer and prevents verification. Python callers can inspect the current cap with `blackreach.download_transport.download_byte_limit()`. It raises `OSError` for an invalid setting.

The agent applies the current cap again when checking a new file or a saved receipt. An oversized entry gets no credit and stays on disk. Lowering the limit can therefore exclude a previously accepted download on resume. Each check reads at most the file size observed when it opened the file, in chunks of up to 64 KiB. Growth, truncation or replacement during the check invalidates the result.

Digest-only rechecks stream the bytes. Format checks can still hold a whole file in memory. The cap applies to the saved bytes, so it does not bound the expanded contents of a compressed archive.

Direct HTTP transfers read up to 64 KiB at a time. An oversized declared length fails before the first body read. The same cap applies when the size is unknown or the response uses chunked transfer. Blackreach checks the actual length, rejects conflicting length headers and partial responses, and compares the stream digest with the bytes read back from disk. It keeps the existing guarded HTTP opener for redirects.

Playwright handles network transfers inside the browser. Blackreach checks the browser's final URL before calling `save_as`. It checks the saved size before publishing the filename. The cap cannot prevent the browser from transferring more bytes or temporarily using more disk space. Newly launched browsers keep their own temporary transfers in Playwright's default storage. An existing browser connected over CDP retains its own settings.

## Names, failures and retries

Each transfer starts with an exclusively created, random `.blackreach-*.part` file in the configured directory. On Linux the published file has mode `0600`. Blackreach publishes the complete file by creating a hard link and removing its staging name. If `report.pdf` is occupied, it tries `report_1.pdf`, then `report_2.pdf`, and so on. Existing files, directories and dangling symlinks stay intact. The filesystem must support hard links. If it cannot publish safely, the operation fails.

The transport checks the temporary file's identity before cleanup. It leaves an unexpected replacement alone. A crash can leave a staging file behind. An error after publication can leave a complete file without a receipt. A retry selects a free name and transfers the whole body again. Agent checkpoints track verified files separately.

Use a private download directory. The Linux implementation anchors file operations to a directory descriptor where possible. Playwright still receives a pathname for `save_as`. Other writers with access to the same directory can interfere between filesystem operations. Atomic publication protects against competing filename claims and does not guarantee durability after power loss.

## Offline tests

Run `python -m pytest tests/test_download_transport.py tests/test_artifact_read_limits.py -m "not integration"` for synthetic transfers with both backends. With Playwright Chromium installed, `python -m pytest tests/test_download_transport.py -m integration` creates a Blob in an offline browser page and checks a real download against an existing file. This test uses a disposable browser context. No web server or login is needed.

## Archives

ZIP and EPUB checks read members to catch corruption, encryption and unsupported
compression. The checks do not extract files to disk. The transport limit applies
to the downloaded bytes. Expanded archive data can exceed that size and incur
additional processing time. Use a trusted checksum when available.
