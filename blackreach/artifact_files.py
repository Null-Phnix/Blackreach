"""Open and inspect a single download entry without following a browser-supplied path."""

import hashlib
import io
import os
import stat
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Iterator

CHUNK_SIZE = 64 * 1024


class ArtifactRejectedError(ValueError):
    """A recoverable rejection that must not become a successful action."""

    def __init__(self, reason: str, message: str):
        super().__init__(message)
        self.reason = reason


def _changed() -> ArtifactRejectedError:
    return ArtifactRejectedError("download changed", "Download changed before it could be recorded")


def _same_entry(initial: os.stat_result, current: os.stat_result) -> bool:
    return (
        os.path.samestat(initial, current)
        and current.st_nlink == 1
        and initial.st_size == current.st_size
        and initial.st_mtime_ns == current.st_mtime_ns
        and initial.st_ctime_ns == current.st_ctime_ns
    )


@dataclass(frozen=True)
class DownloadRoot:
    """Snapshot the configured directory before the browser runs."""

    path: Path
    identity: os.stat_result

    @classmethod
    def capture(cls, directory: Path) -> "DownloadRoot":
        path = Path(directory).absolute()
        identity = path.lstat()
        if not stat.S_ISDIR(identity.st_mode):
            raise ArtifactRejectedError(
                "unsafe_path", "Download directory must be a real directory"
            )
        return cls(path, identity)

    @contextmanager
    def open(self, filename: str) -> Iterator["OpenDownload"]:
        """On POSIX, anchor reads and cleanup to the same open directory."""
        if (
            not isinstance(filename, str)
            or filename in {"", ".", ".."}
            or any(c in filename for c in ("/", "\\", "\0"))
            or Path(filename).name != filename
        ):
            raise ArtifactRejectedError("unsafe_path", "Expected a single download filename")
        with ExitStack() as stack:
            try:
                artifact = self._open_entry(filename, stack)
            except FileNotFoundError as exc:
                raise ArtifactRejectedError("invalid", "Downloaded file does not exist") from exc
            except OSError as exc:
                raise ArtifactRejectedError(
                    "unsafe_path", "Cannot safely open the download"
                ) from exc
            yield artifact

    def _open_entry(self, filename: str, stack: ExitStack) -> "OpenDownload":
        dir_fd = None
        path = self.path / filename
        entry = path
        if not os.path.samestat(self.identity, self.path.lstat()):
            raise _changed()
        if os.open in os.supports_dir_fd:
            dir_fd = os.open(self.path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            stack.callback(os.close, dir_fd)
            if not os.path.samestat(self.identity, os.fstat(dir_fd)):
                raise _changed()
            entry = Path(filename)
        initial = os.stat(entry, dir_fd=dir_fd, follow_symlinks=False)
        if not stat.S_ISREG(initial.st_mode) or initial.st_nlink != 1:
            raise ArtifactRejectedError(
                "unsafe_path", "Expected a regular download file with no additional links"
            )
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(entry, flags | getattr(os, "O_BINARY", 0), dir_fd=dir_fd)
        stream = stack.enter_context(os.fdopen(fd, "rb"))
        artifact = OpenDownload(self, path, dir_fd, stream, initial)
        artifact.check_current()
        return artifact


@dataclass(frozen=True)
class OpenDownload:
    """One checked entry. Keep the descriptor open until the acceptance decision."""

    root: DownloadRoot
    path: Path
    dir_fd: int | None
    stream: BinaryIO
    initial: os.stat_result
    content_digest: str | None = None

    def _current_digest(self) -> str:
        """Re-read the opened inode. Timestamps can stay unchanged after a same-size write."""
        seek = getattr(self.stream, "seek", None)
        if not callable(seek):
            raise _changed()
        seek(0)
        digest = hashlib.sha256()
        remaining = self.initial.st_size
        while remaining:
            size = min(CHUNK_SIZE, remaining)
            chunk = self.stream.read(size)
            if not isinstance(chunk, bytes) or not chunk or len(chunk) > size:
                raise _changed()
            remaining -= len(chunk)
            digest.update(chunk)
        return digest.hexdigest()

    def check_current(self) -> None:
        """Reject both in-place writes and replacement of the filename or directory."""
        try:
            if (
                not os.path.samestat(self.root.identity, self.root.path.lstat())
                or not _same_entry(self.initial, os.fstat(self.stream.fileno()))
                or not _same_entry(self.initial, self.path.lstat())
            ):
                raise _changed()
            if self.content_digest is not None and self._current_digest() != self.content_digest:
                raise _changed()
        except ArtifactRejectedError:
            raise
        except OSError as exc:
            raise _changed() from exc

    def chunks(self, limit: int) -> Iterator[bytes]:
        """Read only the initial length, even if another process keeps appending."""
        if type(limit) is not int or limit <= 0:
            raise ArtifactRejectedError("invalid_limit", "Expected a positive download byte limit")
        remaining = self.initial.st_size
        if remaining > limit:
            raise ArtifactRejectedError("too_large", f"Download exceeds the {limit}-byte limit")
        digest = hashlib.sha256()
        while remaining:
            size = min(CHUNK_SIZE, remaining)
            chunk = self.stream.read(size)
            if not chunk or len(chunk) > size:
                raise _changed()
            remaining -= len(chunk)
            digest.update(chunk)
            yield chunk
        object.__setattr__(self, "content_digest", digest.hexdigest())
        self.check_current()

    def read_bytes(self, limit: int) -> bytes:
        """Materialize a bounded snapshot only for checks that need all the bytes."""
        with io.BytesIO() as data:
            for chunk in self.chunks(limit):
                data.write(chunk)
            return data.getvalue()

    def discard(self) -> None:
        """Remove only a verified rejection. Never follow a changed parent for cleanup."""
        self.check_current()
        if self.dir_fd is not None:
            os.unlink(self.path.name, dir_fd=self.dir_fd)
