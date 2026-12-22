"""Offline transport checks. Every HTTP opener and browser event is synthetic."""

import hashlib
import io
import os
import stat
import threading
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from http.client import IncompleteRead
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from blackreach import browser_playwright as pw
from blackreach import download_transport as transport
from blackreach.extras import browser_starsearch as ss

# Public literal addresses exercise the real preflight check without DNS.
BASE = "https://93.184.216.34"
URL = BASE + "/file.png"
DATA = b"downloaded bytes" * 80


class Response(io.BytesIO):
    def __init__(self, data=DATA, headers=None, *, status=200, short_read=None):
        super().__init__(data)
        self.headers = {} if headers is None else headers
        self.status = status
        self.requests = []
        self.short_read = short_read

    def read(self, size):
        assert 0 < size <= transport.CHUNK_SIZE
        self.requests.append(size)
        return super().read(min(size, self.short_read or size))


@pytest.fixture(params=[pw, ss], ids=["playwright", "starsearch"])
def backend(request, tmp_path, monkeypatch):
    module = request.param
    hand = module.Hand(download_dir=tmp_path)
    opener = Mock(return_value=Response())
    monkeypatch.setattr(module, "urlopen_guarded", opener)
    monkeypatch.delenv("BLACKREACH_MAX_DOWNLOAD_BYTES", raising=False)
    return hand, opener, module.DownloadError


def assert_receipt(result, path, data, url=URL):
    assert result == {
        "action": "download",
        "filename": path.name,
        "path": str(path),
        "size": len(data),
        "hash": hashlib.sha256(data).hexdigest(),
        "url": url,
    }
    assert path.read_bytes() == data
    assert path.stat().st_nlink == 1
    if os.name == "posix":
        assert stat.S_IMODE(path.stat().st_mode) == 0o600


@pytest.mark.parametrize("framing", ["known", "chunked", "unknown"])
def test_large_stream_and_short_reads_are_complete_before_publication(backend, tmp_path, framing):
    hand, opener, _ = backend
    payload = bytes(range(256)) * 10000
    headers = {
        "known": {"Content-Length": str(len(payload))},
        "chunked": {"Transfer-Encoding": "chunked"},
        "unknown": {},
    }[framing]

    class ObservedResponse(Response):
        def read(self, size):
            assert not (tmp_path / "file.png").exists()
            return super().read(size)

    response = ObservedResponse(payload, headers, short_read=19437)
    opener.return_value = response
    result = hand.download_link(URL)
    assert response.closed and len(response.requests) > 100
    assert_receipt(result, tmp_path / "file.png", payload)
    assert list(tmp_path.iterdir()) == [tmp_path / "file.png"]


def test_existing_files_and_broken_links_never_get_overwritten(backend, tmp_path):
    hand, _, _ = backend
    prior = tmp_path / "file.png"
    prior.write_bytes(b"old version")
    missing = tmp_path / "missing"
    link = tmp_path / "file_1.png"
    link.symlink_to(missing)
    (tmp_path / "file_2.png").mkdir()
    result = hand.download_link(URL)
    assert_receipt(result, tmp_path / "file_3.png", DATA)
    assert prior.read_bytes() == b"old version"
    assert link.is_symlink() and not missing.exists()
    assert (tmp_path / "file_2.png").is_dir()


def test_concurrent_backends_publish_whole_files_under_distinct_names(tmp_path, monkeypatch):
    workers = 8
    barrier = threading.Barrier(workers)
    (tmp_path / "file.png").write_bytes(b"prior session")

    def open_together(request, timeout):
        barrier.wait(timeout=10)
        return Response(request.full_url.encode() * 1000)

    for module in (pw, ss):
        monkeypatch.setattr(module, "urlopen_guarded", open_together)

    def download(index):
        hand = (pw if index % 2 else ss).Hand(download_dir=tmp_path)
        url = f"{URL}?id={index}"
        result = hand.download_link(url)
        assert_receipt(result, tmp_path / result["filename"], url.encode() * 1000, url)
        return result["filename"]

    with ThreadPoolExecutor(max_workers=workers) as pool:
        names = set(pool.map(download, range(workers)))
    assert names == {f"file_{number}.png" for number in range(1, workers + 1)}
    assert (tmp_path / "file.png").read_bytes() == b"prior session"
    assert len(list(tmp_path.iterdir())) == workers + 1


@pytest.mark.parametrize("limit", ["0", "-1", "250.5", "invalid", ""])
def test_invalid_configuration_fails_before_the_request(backend, tmp_path, monkeypatch, limit):
    hand, opener, error = backend
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", limit)
    with pytest.raises(error, match="BLACKREACH_MAX_DOWNLOAD_BYTES"):
        hand.download_link(URL)
    opener.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("framing", ["declared", "unknown", "chunked"])
def test_byte_limit_checks_headers_and_the_body(backend, tmp_path, monkeypatch, framing):
    hand, opener, error = backend
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", "63")
    headers = {
        "declared": {"Content-Length": "64"},
        "unknown": {},
        "chunked": {"Transfer-Encoding": "chunked"},
    }[framing]
    opener.return_value = response = Response(DATA, headers, short_read=8)
    with pytest.raises(error, match="63-byte limit"):
        hand.download_link(URL)
    assert response.closed
    assert response.requests == ([] if framing == "declared" else [64, 56, 48, 40, 32, 24, 16, 8])
    assert list(tmp_path.iterdir()) == []


def test_exact_byte_limit_is_allowed(backend, tmp_path, monkeypatch):
    hand, opener, _ = backend
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", str(len(DATA)))
    opener.return_value = Response(DATA, {"content-length": str(len(DATA))})
    assert_receipt(hand.download_link(URL), tmp_path / "file.png", DATA)


@pytest.mark.parametrize(
    ("headers", "status", "message"),
    [
        ({"Content-Length": "-1"}, 200, "Content-Length"),
        ({"Content-Length": "1.5"}, 200, "Content-Length"),
        ({"Content-Length": "1", "content-length": "1"}, 200, "duplicate"),
        ({"Content-Length": "5", "Transfer-Encoding": "chunked"}, 200, "ambiguous"),
        ({"Content-Length": "5"}, 200, "exceeds its Content-Length"),
        ({"Content-Length": "999999"}, 200, "Incomplete download"),
        ({"Content-Type": object()}, 200, "content-type"),
        ({"Content-Range": "bytes 0-2/100"}, 200, "partial"),
        ({}, 206, "complete HTTP 200"),
    ],
)
def test_invalid_response_never_publishes_a_partial_file(
    backend, tmp_path, headers, status, message
):
    hand, opener, error = backend
    opener.return_value = response = Response(DATA, headers, status=status)
    prior = tmp_path / "file.png"
    prior.write_bytes(b"existing copy")
    with pytest.raises(error, match=message):
        hand.download_link(URL)
    assert response.closed
    assert list(tmp_path.iterdir()) == [prior] and prior.read_bytes() == b"existing copy"


@pytest.mark.parametrize(
    "bad_chunk",
    [None, "text", b"x" * (transport.CHUNK_SIZE + 1)],
    ids=["missing", "not-bytes", "oversized"],
)
def test_invalid_response_chunk_is_rejected(backend, tmp_path, bad_chunk):
    hand, opener, error = backend
    response = Response()
    response.read = Mock(return_value=bad_chunk)
    opener.return_value = response
    with pytest.raises(error, match="Invalid HTTP response chunk"):
        hand.download_link(URL)
    assert response.closed and list(tmp_path.iterdir()) == []


@pytest.mark.parametrize("failure", [IncompleteRead(b"short"), OSError("connection lost")])
def test_interrupted_stream_does_not_leave_a_partial_file(backend, tmp_path, failure):
    hand, opener, error = backend
    response = Response()
    response.read = Mock(side_effect=[b"some bytes", failure])
    opener.return_value = response
    with pytest.raises(error):
        hand.download_link(URL)
    assert response.closed and list(tmp_path.iterdir()) == []


def test_http_failure_preserves_status_and_closes_response(backend, tmp_path):
    hand, opener, error = backend
    body = io.BytesIO(b"error")
    opener.side_effect = urllib.error.HTTPError(URL, 404, "Missing", {}, body)
    with pytest.raises(error) as raised:
        hand.download_link(URL)
    exc = raised.value
    assert (exc.details["status_code"] if hasattr(exc, "details") else exc.status_code) == 404
    assert body.closed and list(tmp_path.iterdir()) == []


def test_redirect_guard_failure_removes_only_the_temporary_file(backend, tmp_path):
    hand, opener, _ = backend
    original = tmp_path / "file.png"
    original.write_bytes(b"unrelated")
    opener.side_effect = ValueError("blocked redirect")
    with pytest.raises(ValueError, match="blocked redirect"):
        hand.download_link(URL)
    assert list(tmp_path.iterdir()) == [original] and original.read_bytes() == b"unrelated"


def test_publication_failure_never_overwrites_an_occupied_name(backend, tmp_path, monkeypatch):
    hand, _, error = backend
    prior = tmp_path / "file.png"
    prior.write_bytes(b"unrelated")
    monkeypatch.setattr(transport.os, "link", Mock(side_effect=OSError("unavailable")))
    with pytest.raises(error, match="unavailable"):
        hand.download_link(URL)
    assert list(tmp_path.iterdir()) == [prior] and prior.read_bytes() == b"unrelated"


def test_staging_name_replacement_is_not_deleted_or_published(backend, tmp_path):
    hand, opener, error = backend

    def replace_stage(*args, **kwargs):
        (stage,) = tmp_path.iterdir()
        stage.unlink()
        stage.write_bytes(b"unrelated file")
        return Response()

    opener.side_effect = replace_stage
    with pytest.raises(error, match="replaced"):
        hand.download_link(URL)
    (remaining,) = tmp_path.iterdir()
    assert remaining.name != "file.png" and remaining.read_bytes() == b"unrelated file"


def test_root_replacement_cannot_redirect_staging_cleanup(backend, tmp_path):
    hand, opener, error = backend
    root = tmp_path / "downloads"
    root.mkdir()
    hand.download_dir = root
    other = tmp_path / "other"
    other.mkdir()
    original = tmp_path / "original"

    def replace_root(*args, **kwargs):
        (stage,) = root.iterdir()
        root.rename(original)
        root.symlink_to(other, target_is_directory=True)
        (other / stage.name).write_bytes(b"unrelated")
        return Response()

    opener.side_effect = replace_root
    with pytest.raises(error, match="changed"):
        hand.download_link(URL)
    assert list(original.iterdir()) == []
    (unrelated,) = other.iterdir()
    assert unrelated.read_bytes() == b"unrelated" and root.is_symlink()


def browser_event(tmp_path, *, name="file.png", url=URL, save=None):
    hand = pw.Hand(download_dir=tmp_path)
    hand._page = MagicMock()
    download = Mock(url=url, suggested_filename=name)
    download.save_as.side_effect = save or (lambda path: Path(path).write_bytes(DATA))
    hand._page.expect_download.return_value.__enter__.return_value = SimpleNamespace(value=download)
    return hand, download


@pytest.mark.parametrize("method", ["direct", "selector", "wait"])
def test_browser_paths_share_no_clobber_publication(tmp_path, method):
    original = tmp_path / "file.png"
    original.write_bytes(b"previous")
    hand, download = browser_event(tmp_path, name="../file.png")
    if method == "direct":
        result = hand.download_file(url=URL)
    elif method == "selector":
        result = hand.click_and_download("#save")
    else:
        result = hand.wait_for_download()
    assert_receipt(result, tmp_path / "file_1.png", DATA)
    staged = Path(download.save_as.call_args.args[0])
    assert staged.parent == tmp_path and staged.suffix == ".part" and not staged.exists()
    assert original.read_bytes() == b"previous"


@pytest.mark.parametrize("url", ["file:///example", "http://127.0.0.1/secret", None])
def test_blocked_browser_event_does_not_touch_a_prior_file(tmp_path, url):
    prior = tmp_path / "file.png"
    prior.write_bytes(b"unrelated")
    hand, download = browser_event(tmp_path, url=url)
    with pytest.raises(ValueError):
        hand.click_and_download("#save")
    download.delete.assert_called_once()
    download.save_as.assert_not_called()
    assert list(tmp_path.iterdir()) == [prior] and prior.read_bytes() == b"unrelated"


def test_browser_save_failure_does_not_publish_partial_bytes(tmp_path):
    def fail(path):
        Path(path).write_bytes(b"partial")
        raise OSError("disk full")

    hand, _ = browser_event(tmp_path, save=fail)
    with pytest.raises(pw.DownloadError, match="disk full"):
        hand.click_and_download("#save")
    assert list(tmp_path.iterdir()) == []


def test_browser_save_replacement_is_preserved_on_error(tmp_path):
    def replace(path):
        path = Path(path)
        path.unlink()
        path.write_bytes(b"other file")
        raise OSError("transfer interrupted")

    hand, _ = browser_event(tmp_path, save=replace)
    with pytest.raises(pw.DownloadError, match="transfer interrupted"):
        hand.click_and_download("#save")
    (unrelated,) = tmp_path.iterdir()
    assert unrelated.read_bytes() == b"other file"


def test_browser_rejects_oversize_before_publication(tmp_path, monkeypatch):
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", "32")
    hand, _ = browser_event(tmp_path)
    with pytest.raises(pw.DownloadError, match="32-byte limit"):
        hand.download_file(url=URL)
    assert list(tmp_path.iterdir()) == []


def test_browser_rejects_non_string_metadata_before_staging(tmp_path):
    hand, download = browser_event(tmp_path, name=[])
    with pytest.raises(pw.DownloadError, match="filename"):
        hand.click_and_download("#save")
    download.save_as.assert_not_called()
    assert list(tmp_path.iterdir()) == []


@pytest.mark.integration
@pytest.mark.usefixtures("chromium_runtime")
def test_offline_chromium_blob_download_preserves_an_existing_file(tmp_path):
    """Exercise Playwright's real save_as with no web server, live site or persistent profile."""
    from playwright.sync_api import sync_playwright

    original = tmp_path / "report.txt"
    original.write_bytes(b"prior session")
    payload = b"Trusted local content\n" * 100
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(
            headless=True,
            args=[
                "--disable-background-networking",
                "--disable-component-update",
                "--disable-sync",
                "--host-resolver-rules=MAP * ~NOTFOUND",
            ],
        )
        try:
            context = browser.new_context(accept_downloads=True, offline=True)
            page = context.new_page()
            page.set_content('<a download="report.txt" id="save">Save file</a>')
            page.evaluate(
                """text => {
                    const content = new Blob([text], {type: "text/plain"});
                    document.querySelector('#save').href = URL.createObjectURL(content);
                }""",
                payload.decode(),
            )
            hand = pw.Hand(download_dir=tmp_path)
            hand._page = page
            result = hand.click_and_download("#save", timeout=10000)
            assert result["url"].startswith("blob:")
            assert_receipt(result, tmp_path / "report_1.txt", payload, result["url"])
            context.close()
        finally:
            browser.close()
    assert original.read_bytes() == b"prior session"
    assert sorted(path.name for path in tmp_path.iterdir()) == ["report.txt", "report_1.txt"]


def test_empty_response_does_not_get_a_receipt(backend, tmp_path):
    hand, opener, error = backend
    opener.return_value = Response(b"")
    with pytest.raises(error, match="Empty download"):
        hand.download_link(URL)
    assert list(tmp_path.iterdir()) == []


def test_direct_transfer_rechecks_saved_bytes_against_the_stream(backend, tmp_path):
    hand, opener, error = backend

    class ChangedAfterRead(Response):
        def __exit__(self, *args):
            (stage,) = tmp_path.iterdir()
            with stage.open("r+b") as handle:
                handle.write(b"B")
            return super().__exit__(*args)

    opener.return_value = ChangedAfterRead(b"A" * (2 * transport.CHUNK_SIZE))
    with pytest.raises(error, match="differ from the HTTP response"):
        hand.download_link(URL)
    assert list(tmp_path.iterdir()) == []


def test_replacement_after_publication_does_not_get_a_receipt_or_cleanup(
    backend, tmp_path, monkeypatch
):
    hand, _, error = backend
    link = os.link
    final = tmp_path / "file.png"

    def replace_after_link(*args, **kwargs):
        link(*args, **kwargs)
        final.unlink()
        final.write_bytes(b"new owner")

    monkeypatch.setattr(transport.os, "link", replace_after_link)
    with pytest.raises(error, match="Published download changed"):
        hand.download_link(URL)
    assert list(tmp_path.iterdir()) == [final]
    assert final.read_bytes() == b"new owner"


def test_symlinked_download_directory_is_rejected_before_opening_a_request(backend, tmp_path):
    hand, opener, error = backend
    root = tmp_path / "link"
    root.symlink_to(tmp_path, target_is_directory=True)
    hand.download_dir = root
    with pytest.raises(error, match="real directory"):
        hand.download_link(URL)
    opener.assert_not_called()
    assert root.is_symlink() and list(tmp_path.iterdir()) == [root]


def test_starsearch_selector_and_direct_download_share_the_same_limit(tmp_path, monkeypatch):
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", "3")
    monkeypatch.setattr(ss, "urlopen_guarded", Mock(return_value=Response(DATA)))
    hand = ss.Hand(download_dir=tmp_path)
    hand._session = Mock()
    hand._session.evaluate.side_effect = lambda script: (
        "/file.png" if "querySelector" in script else BASE + "/article"
    )
    with pytest.raises(ss.DownloadError, match="3-byte limit"):
        hand.click_and_download("#save")
    assert list(tmp_path.iterdir()) == []


def test_collision_on_the_private_name_never_removes_a_stranger(backend, tmp_path, monkeypatch):
    hand, opener, error = backend
    monkeypatch.setattr(transport.secrets, "token_hex", lambda _: "collision")
    prior = tmp_path / ".blackreach-collision.part"
    prior.write_bytes(b"belongs to another writer")
    with pytest.raises(error):
        hand.download_link(URL)
    opener.assert_not_called()
    assert (
        list(tmp_path.iterdir()) == [prior] and prior.read_bytes() == b"belongs to another writer"
    )


@pytest.mark.parametrize("given, kept", [
    ("invoice\u202efdp.exe", "invoicefdp.exe"),
    ("a\u200b\u2066b\u2069.pdf", "ab.pdf"),
    ("-rf", "rf"),
    ("--output=x.sh", "output=x.sh"),
    (". -o.txt", "o.txt"),
    ("\u202e", "downloaded_file"),
    ("r\u00e9sum\u00e9-2024.tar.gz", "r\u00e9sum\u00e9-2024.tar.gz"),
])
def test_a_filename_keeps_no_hidden_mark_and_no_leading_dash(given, kept):
    from blackreach.download_transport import sanitize_filename

    assert sanitize_filename(given) == kept
