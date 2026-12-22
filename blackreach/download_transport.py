"""Shared bounded download staging and atomic publication for both browser backends."""

import hashlib
import os
import re
import secrets
import unicodedata
import urllib.error
import urllib.request
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from http.client import HTTPException
from itertools import count
from pathlib import Path
from typing import BinaryIO, Callable, Iterator
from urllib.parse import unquote, urlparse

from blackreach.artifact_files import CHUNK_SIZE, ArtifactRejectedError, DownloadRoot

DEFAULT_MAX_BYTES = 256 * 1024 * 1024
_UNSAFE_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_PATH_TRAVERSAL = re.compile(r"(?:^|[\\/])\.\.(?:[\\/]|$)")
# Never give an extensionless landing page an HTML suffix. The verifier would
# otherwise interpret a filename supplied by the server as a request for HTML.
_EXTENSIONS = {
    "application/epub+zip": ".epub",
    "application/gzip": ".gz",
    "application/x-gzip": ".gz",
    "application/pdf": ".pdf",
    "application/x-pdf": ".pdf",
    "application/zip": ".zip",
    "application/x-zip-compressed": ".zip",
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
}


def sanitize_filename(filename: str) -> str:
    """Keep a single filename, preserving ordinary Unicode and compound suffixes.

    Characters that are not drawn, such as the right-to-left override, and a
    leading ``-`` are removed.
    """
    if not isinstance(filename, str):
        raise OSError("Invalid download filename")
    name = _PATH_TRAVERSAL.sub("", os.path.basename(filename))
    # Marks that are not drawn can show "exe.pdf" for a name that ends in "fdp.exe".
    name = "".join(char for char in name if unicodedata.category(char) not in ("Cf", "Cc"))
    # A name that starts with "-" is read as an option by a command it is given to.
    return _UNSAFE_FILENAME_CHARS.sub("_", name).strip(". ").lstrip("-. ") or "downloaded_file"


def download_byte_limit() -> int:
    """Return the per-file cap in bytes, raising OSError for an invalid setting."""
    value = os.environ.get("BLACKREACH_MAX_DOWNLOAD_BYTES", str(DEFAULT_MAX_BYTES))
    if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) <= 0:
        raise OSError("BLACKREACH_MAX_DOWNLOAD_BYTES must be a positive integer")
    return int(value)


def _response_info(response, limit: int) -> tuple[int | None, str]:
    """Validate framing without taking the declared size as proof of completion."""
    if getattr(response, "status", 200) != 200:
        raise OSError("Expected a complete HTTP 200 download")
    headers = getattr(response, "headers", None)
    if not callable(getattr(headers, "items", None)):
        raise OSError("Missing HTTP response headers")
    meta = {}
    for name, value in headers.items():
        if not isinstance(name, str):
            raise OSError("Invalid HTTP header name")
        key = name.lower()
        if key not in {"content-length", "content-type", "transfer-encoding", "content-range"}:
            continue
        if key in meta or not isinstance(value, str):
            raise OSError(f"Invalid or duplicate {key} header")
        meta[key] = value.strip(" \t")
    if "content-range" in meta:
        raise OSError("A partial HTTP response cannot satisfy a full download")
    length = None
    if "content-length" in meta:
        raw = meta["content-length"]
        if "transfer-encoding" in meta or not re.fullmatch(r"[0-9]{1,19}", raw):
            raise OSError("Invalid or ambiguous Content-Length")
        length = int(raw)
        if length > limit:
            raise OSError(f"Download exceeds the {limit}-byte limit")
    mime = meta.get("content-type", "").partition(";")[0].strip().lower()
    return length, _EXTENSIONS.get(mime, "")


def _copy_response(response, stream: BinaryIO, length: int | None, limit: int) -> str:
    digest = hashlib.sha256()
    size = 0
    while True:
        requested = min(CHUNK_SIZE, limit - size + 1)
        chunk = response.read(requested)
        if not isinstance(chunk, bytes) or len(chunk) > requested:
            raise OSError("Invalid HTTP response chunk")
        if not chunk:
            break
        size += len(chunk)
        if size > limit:
            raise OSError(f"Download exceeds the {limit}-byte limit")
        if length is not None and size > length:
            raise OSError("Response exceeds its Content-Length")
        stream.write(chunk)
        digest.update(chunk)
    if length is not None and length != size:
        raise OSError("Incomplete download, Content-Length does not match")
    return digest.hexdigest()


@dataclass
class _StagedFile:
    root: DownloadRoot
    dir_fd: int | None
    name: str
    stream: BinaryIO

    def _entry(self, name: str) -> Path:
        return Path(name) if self.dir_fd is not None else self.root.path / name

    def remove_stage(self) -> None:
        """Never remove a different entry substituted for our private file."""
        entry = self._entry(self.name)
        try:
            current = os.stat(entry, dir_fd=self.dir_fd, follow_symlinks=False)
            if os.path.samestat(current, os.fstat(self.stream.fileno())):
                os.unlink(entry, dir_fd=self.dir_fd)
        except FileNotFoundError:
            pass

    def _publish_name(self, filename: str) -> str:
        """A hard link creates the destination atomically or leaves it untouched."""
        base = Path(filename)
        for number in count():
            name = filename if not number else f"{base.stem}_{number}{base.suffix}"
            try:
                os.link(
                    self._entry(self.name),
                    self._entry(name),
                    src_dir_fd=self.dir_fd,
                    dst_dir_fd=self.dir_fd,
                    follow_symlinks=False,
                )
                return name
            except FileExistsError:
                continue

    def publish(
        self, filename: str, url: str, limit: int, expected_hash: str | None = None
    ) -> dict:
        self.stream.flush()
        if hasattr(os, "fchmod"):
            # Browser copies can inherit source permissions. Publish private data only.
            os.fchmod(self.stream.fileno(), 0o600)
        with self.root.open(self.name) as staged:
            identity = staged.initial
            if not os.path.samestat(identity, os.fstat(self.stream.fileno())):
                raise OSError("Staging file was replaced")
            if not identity.st_size:
                raise OSError("Empty download")
            digest = hashlib.sha256()
            for chunk in staged.chunks(limit):
                digest.update(chunk)
            actual = digest.hexdigest()
            if expected_hash is not None and actual != expected_hash:
                raise OSError("Saved bytes differ from the HTTP response")
            staged.check_current()
            name = self._publish_name(filename)
            self.remove_stage()
        with self.root.open(name) as final:
            if (
                not os.path.samestat(identity, final.initial)
                or identity.st_size != final.initial.st_size
                or identity.st_mtime_ns != final.initial.st_mtime_ns
            ):
                raise OSError("Published download changed")
            return {
                "action": "download",
                "filename": name,
                "path": str(final.path),
                "size": identity.st_size,
                "hash": actual,
                "url": url,
            }


@contextmanager
def _stage(root: DownloadRoot) -> Iterator[_StagedFile]:
    """Create an exclusive temporary file on the destination filesystem."""
    with ExitStack() as stack:
        dir_fd = None
        if os.open in os.supports_dir_fd:
            dir_fd = os.open(root.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, dir_fd)
            if not os.path.samestat(root.identity, os.fstat(dir_fd)):
                raise OSError("Download directory changed")
        if not os.path.samestat(root.identity, root.path.lstat()):
            raise OSError("Download directory changed")
        name = f".blackreach-{secrets.token_hex(16)}.part"
        entry = name if dir_fd is not None else root.path / name
        fd = os.open(
            entry,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_BINARY", 0),
            0o600,
            dir_fd=dir_fd,
        )
        stream = stack.enter_context(os.fdopen(fd, "wb"))
        staged = _StagedFile(root, dir_fd, name, stream)
        stack.callback(staged.remove_stage)
        yield staged


def fetch_download(
    directory: Path,
    url: str,
    user_agent: str,
    *,
    opener: Callable,
    error_type: type[Exception],
) -> dict:
    """Use the backend's guarded opener, preserving its redirect and error contract."""
    if urlparse(url).scheme not in {"http", "https"}:
        raise ValueError("Download URL must use http or https")
    try:
        root = DownloadRoot.capture(directory)
        limit = download_byte_limit()
        filename = sanitize_filename(unquote(urlparse(url).path.split("/")[-1]))
        request = urllib.request.Request(url, headers={"User-Agent": user_agent})
        with _stage(root) as staged:
            with opener(request, timeout=30) as response:
                length, extension = _response_info(response, limit)
                if not Path(filename).suffix:
                    filename += extension
                expected_hash = _copy_response(response, staged.stream, length, limit)
            return staged.publish(filename, url, limit, expected_hash)
    except urllib.error.HTTPError as exc:
        exc.close()
        raise error_type(url, reason=exc.reason, status_code=exc.code) from exc
    except (HTTPException, OSError, ArtifactRejectedError, NotImplementedError) as exc:
        raise error_type(url, reason=str(exc)) from exc


def save_browser_download(
    root: DownloadRoot, download, url: str, error_type: type[Exception]
) -> dict:
    """Save a checked browser event into private staging before exposing its final name."""
    try:
        filename = sanitize_filename(getattr(download, "suggested_filename", None))
        limit = download_byte_limit()
        with _stage(root) as staged:
            download.save_as(str(root.path / staged.name))
            return staged.publish(filename, url, limit)
    except (OSError, ArtifactRejectedError, NotImplementedError) as exc:
        raise error_type(url, reason=str(exc)) from exc
