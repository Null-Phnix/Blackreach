"""Read one ZIP archive from standard input and say, line by line, what is known about it.

content_verify.py runs this file as a process of its own, because a web page
chose the archive. A small one can list hundreds of thousands of entries or
unpack to gigabytes, in ways no rule about its numbers foresees. So the
process gets a memory limit, `archive_reader.py <MB> <bomb bytes> <bomb ratio>`,
and whoever started it ends it when it takes too long. On Linux it reads
nothing when the limit does not hold. Each line is JSON and
stands for itself, so what was written before the end still counts.
"""

import json
import os
import sys
import time
import zipfile

_READ_BYTES = 1024 * 1024
_SAY_EVERY_SECONDS = 0.2
_CONTENT_ENDINGS = (".xhtml", ".html", ".xml", ".opf")
_CONTAINER = "META-INF/container.xml"


def _limit_memory(megabytes: int) -> int:
    """Give this process ``megabytes`` of memory at most. The limit that holds afterwards, or 0 for none.

    It is read back, because a sandbox can accept the call and change nothing.
    Raises OSError or ValueError when the system refuses the limit.
    """
    import resource

    wanted = megabytes << 20
    resource.setrlimit(resource.RLIMIT_AS, (wanted, wanted))
    held = resource.getrlimit(resource.RLIMIT_AS)[0]
    return held if held == wanted else 0


def _memory_is_limited(megabytes: int) -> bool:
    """Set the limit and say which one holds. False when this archive may not be read.

    Linux has the limit, so there no limit means no reading. Windows and
    macOS have none that works, and there the time limit alone ends the process.
    """
    try:
        held = _limit_memory(megabytes)
    except (ImportError, ValueError, OSError, OverflowError):
        held = 0
    if not held and sys.platform.startswith("linux"):
        _say(limit="refused")
        return False
    _say(limit=held)
    return True


def _say(**facts) -> None:
    sys.stdout.write(json.dumps(facts) + "\n")
    sys.stdout.flush()


def _mimetype(archive: zipfile.ZipFile, names: set) -> str:
    if "mimetype" not in names:
        return "missing"
    with archive.open("mimetype") as marker:
        return "epub" if marker.read(64).strip().lower() == b"application/epub+zip" else "other"


def read(archive: zipfile.ZipFile, packed_bytes: int, bomb_bytes: int, bomb_ratio: int) -> None:
    """Say what the archive lists, then read every entry as testzip() does. A damaged one raises."""
    entries = archive.infolist()
    names = {entry.filename for entry in entries}
    unpacked = sum(entry.file_size for entry in entries)
    _say(
        entries=len(entries), unpacked=unpacked, mimetype=_mimetype(archive, names), container=_CONTAINER in names,
        content=any(name.endswith(_CONTENT_ENDINGS) for name in names - {_CONTAINER}),
    )
    # A large archive is ordinary. One that is large and unpacks to far more than its own size is not.
    if unpacked > bomb_bytes and unpacked > bomb_ratio * packed_bytes:
        megabytes, times = unpacked // (1024 * 1024), unpacked // max(packed_bytes, 1)
        _say(bomb=f"it unpacks to {megabytes} MB, {times} times its own size")
        return
    containers = [entry for entry in entries if entry.filename == _CONTAINER]
    if len(containers) > 1:
        # A name finds only one of them, so a reader of the book and this check could each see another.
        _say(damaged="TwoContainers")
        return
    for container in containers:  # The part every reader of a book opens first comes first here too.
        _read_entry(archive, container)
    # From here on an archive that is ended for its time is one whose rules were all kept.
    _say(ready=True)
    said, number = time.monotonic(), 0
    for entry in entries:
        if entry not in containers:
            _read_entry(archive, entry)
        number += 1
        if time.monotonic() - said > _SAY_EVERY_SECONDS:
            said = time.monotonic()
            _say(read=number)
    _say(done=True)


def _read_entry(archive: zipfile.ZipFile, entry) -> None:
    """Read one entry to its end, a piece at a time. A damaged one raises."""
    with archive.open(entry) as member:
        while member.read(_READ_BYTES):
            pass


def check(stream, packed_bytes: int, bomb_bytes: int, bomb_ratio: int) -> None:
    """Say all that is found out about the archive in ``stream``. Never raises for what the archive holds.

    Only the kind of a failure is said: its text can quote names of entries.
    """
    try:
        with zipfile.ZipFile(stream) as archive:
            read(archive, packed_bytes, bomb_bytes, bomb_ratio)
    except MemoryError:
        _say(memory=True)
    except Exception as exc:  # Every way a broken archive fails: zipfile, zlib, bz2, lzma, struct.
        _say(damaged=type(exc).__name__)


def main(arguments: list, stream) -> None:
    megabytes, bomb_bytes, bomb_ratio = (int(number) for number in arguments)
    if _memory_is_limited(megabytes):
        check(stream, os.fstat(stream.fileno()).st_size, bomb_bytes, bomb_ratio)


if __name__ == "__main__":
    main(sys.argv[1:4], sys.stdin.buffer)
