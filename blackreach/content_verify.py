"""
Content Verification System (v2.4.0)

Validates downloaded content to ensure it matches expectations:
- File format verification
- Content integrity checks
- Corruption detection
- Placeholder/dummy file detection
- File quality assessment
"""

import hashlib
import io
import re
import struct
import time
import unicodedata
import zipfile
from contextlib import suppress
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Dict, Optional, Tuple

from blackreach.artifact_files import ArtifactRejectedError, DownloadRoot, OpenDownload
from blackreach.download_transport import download_byte_limit

if TYPE_CHECKING:
    from blackreach.artifact_requirements import ArtifactRequirement


class VerificationStatus(Enum):
    """Status of content verification."""
    VALID = "valid"
    INVALID = "invalid"
    CORRUPTED = "corrupted"
    PLACEHOLDER = "placeholder"
    WRONG_FORMAT = "wrong_format"
    TOO_SMALL = "too_small"
    UNKNOWN = "unknown"


class FileType(Enum):
    """Known file types."""
    PDF = "pdf"
    EPUB = "epub"
    MOBI = "mobi"
    AZW3 = "azw3"
    DJVU = "djvu"
    HTML = "html"
    TEXT = "text"
    IMAGE = "image"
    ZIP = "zip"
    UNKNOWN = "unknown"


@dataclass
class VerificationResult:
    """Result of content verification."""
    status: VerificationStatus
    file_type: FileType
    detected_type: FileType  # What the file actually is
    message: str
    details: Dict = field(default_factory=dict)
    confidence: float = 1.0  # 0-1, how confident we are


# The ZIP reader and its compression codecs use different exception types.
# RuntimeError covers encrypted entries and unsupported compression methods.
_ARCHIVE_ERRORS = (
    zipfile.BadZipFile, zipfile.LargeZipFile, RuntimeError, OSError, EOFError,
    ValueError, KeyError, OverflowError, struct.error,
)
# Like zipfile itself, allow Python installations without optional codecs.
with suppress(ImportError):
    import lzma

    _ARCHIVE_ERRORS += (lzma.LZMAError,)
with suppress(ImportError):
    import zlib

    _ARCHIVE_ERRORS += (zlib.error,)


def _unreadable_archive(kind: FileType) -> VerificationResult:
    """Archive diagnostics may contain private or untrusted member names."""
    return VerificationResult(
        status=VerificationStatus.CORRUPTED,
        file_type=kind,
        detected_type=FileType.ZIP,
        message=f"{kind.value.upper()} archive is damaged, encrypted or uses unsupported compression",
    )


# What one archive may cost to check. A web page chose the file, and a small one
# can unpack to gigabytes or list hundreds of thousands of entries.
# zipfile keeps about 700 bytes for each entry it lists. No ordinary source
# archive or data set comes near this many.
_MAX_ARCHIVE_ENTRIES = 200_000
_MAX_DIRECTORY_BYTES = 64 * 1024 * 1024
# A large archive is ordinary. One that is large and unpacks to far more than
# its own size is not: text, logs and CSV files measured between 3 and 10
# times, a log of one repeated line 170 times, and zeros over 1000 times.
_BOMB_UNPACKED_BYTES = 512 * 1024 * 1024
_BOMB_RATIO = 200
_MAX_CHECK_SECONDS = 5.0
_READ_BYTES = 1024 * 1024
_SEARCHED_FOR_THE_END = 65535 + 22  # As far from the end as zipfile looks for the directory.


class _ArchiveNotCheckedError(Exception):
    """The archive is over a bound, so nothing is known about its content."""


def _unchecked_archive(kind: FileType, reason: object) -> VerificationResult:
    """Not checked is not good: every caller takes only VALID as good, and the file is refused."""
    return VerificationResult(
        status=VerificationStatus.UNKNOWN,
        file_type=kind,
        detected_type=FileType.ZIP,
        message=f"{kind.value.upper()} archive was not checked: {reason}",
    )


def _declared_directory(data: bytes) -> Optional[Tuple[int, int]]:
    """How many entries the archive says it lists, and in how many bytes. None when it does not say."""
    tail = data[-_SEARCHED_FOR_THE_END:]
    end = tail.rfind(b"PK\x05\x06")
    if end == -1 or len(tail) < end + 16:
        return None
    entries, directory_bytes = struct.unpack_from("<HL", tail, end + 10)
    if entries != 0xFFFF and directory_bytes != 0xFFFFFFFF:
        return entries, directory_bytes
    # The largest values stand for "see the ZIP64 record", whose place is named just before.
    end += len(data) - len(tail)
    if end < 20 or data[end - 20:end - 16] != b"PK\x06\x07":
        return None
    record = struct.unpack_from("<Q", data, end - 12)[0]
    if data[record:record + 4] != b"PK\x06\x06" or len(data) < record + 48:
        return None
    return struct.unpack_from("<QQ", data, record + 32)


def _open_archive(data: bytes) -> zipfile.ZipFile:
    """Open an archive whose list of entries is small enough to keep in memory.

    zipfile reads the whole list when it opens the file, so what the file
    declares for it is judged first. Raises _ArchiveNotCheckedError over the bound.
    """
    declared = _declared_directory(data)
    if declared and (declared[0] > _MAX_ARCHIVE_ENTRIES or declared[1] > _MAX_DIRECTORY_BYTES):
        raise _ArchiveNotCheckedError(f"it lists more than {_MAX_ARCHIVE_ENTRIES} entries")
    return zipfile.ZipFile(io.BytesIO(data))


def _read_entries(archive: zipfile.ZipFile, packed_bytes: int) -> str:
    """Read the entries as testzip() does, for at most the time bound. Returns what to say about it.

    "" when every entry read well, else how much was read. A damaged entry
    raises one of _ARCHIVE_ERRORS. Raises _ArchiveNotCheckedError for an
    archive that is large and unpacks to far more than its own size.
    """
    entries = archive.infolist()
    # zipfile gives no more of an entry than the size it declares, so this sum holds.
    unpacked = sum(entry.file_size for entry in entries)
    if unpacked > _BOMB_UNPACKED_BYTES and unpacked > _BOMB_RATIO * packed_bytes:
        raise _ArchiveNotCheckedError(
            f"it unpacks to {unpacked // (1024 * 1024)} MB, {unpacked // max(packed_bytes, 1)} times its own size"
        )
    end = time.monotonic() + _MAX_CHECK_SECONDS
    for number, entry in enumerate(entries):
        with archive.open(entry) as member:
            while member.read(_READ_BYTES):
                if time.monotonic() > end:
                    return f"read {_MAX_CHECK_SECONDS:g} s of it, not all ({number} of {len(entries)} entries)"
    return ""


def _epub_mimetype(archive: zipfile.ZipFile) -> bool:
    with archive.open("mimetype") as marker:
        return marker.read(64).strip().lower() == b"application/epub+zip"


# Magic byte signatures for file types
MAGIC_SIGNATURES = {
    b'%PDF': FileType.PDF,
    b'PK\x03\x04': FileType.ZIP,  # EPUB is ZIP-based
    b'BOOKMOBI': FileType.MOBI,
    b'\xff\xd8\xff': FileType.IMAGE,  # JPEG
    b'\x89PNG\r\n\x1a\n': FileType.IMAGE,  # PNG
    b'GIF87a': FileType.IMAGE,
    b'GIF89a': FileType.IMAGE,
    b'RIFF': FileType.IMAGE,  # WebP
    b'<!DOCTYPE': FileType.HTML,
    b'<html': FileType.HTML,
    b'<HTML': FileType.HTML,
    b'AT&TFORM': FileType.DJVU,
}

# Minimum sizes for various file types (in bytes)
MIN_SIZES = {
    FileType.PDF: 1000,      # Real PDFs are at least 1KB
    FileType.EPUB: 5000,     # Real EPUBs are at least 5KB
    FileType.MOBI: 5000,
    FileType.AZW3: 5000,
    FileType.DJVU: 1000,
    FileType.IMAGE: 500,     # Real images are at least 500B (thumbnails excluded)
}

# AZW/AZW3 is a MOBI/Palm container, not a distinct magic-byte format.
_KINDLE_TYPES = {FileType.MOBI, FileType.AZW3}

# Substring scans of these formats false-positive on real document text.
_BINARY_TYPES = {
    FileType.PDF,
    FileType.EPUB,
    FileType.ZIP,
    FileType.IMAGE,
    FileType.MOBI,
    FileType.DJVU,
}

# Common prose. These only identify a stub error page, not an article
# that happens to mention them. "Access denied", "Error 404", "rate limit",
# "File removed", and "This file is not available" show up in real notes
# and docs; a scan of the whole file deletes those downloads.
_GENERIC_PLACEHOLDERS = {
    b"not found",
    b"please wait",
    b"try again",
    b"captcha",
    b"dmca",
    b"access denied",
    b"error 404",
    b"rate limit",
    b"file removed",
    b"this file is not available",
}
_GENERIC_PLACEHOLDER_MAX_BYTES = 1024


def _formats_compatible(expected: FileType, detected: FileType) -> bool:
    """Return whether detected bytes can satisfy the requested format."""
    if expected == detected:
        return True
    if expected in _KINDLE_TYPES and detected in _KINDLE_TYPES:
        return True
    # EPUB is a ZIP container; the EPUB structure check still runs afterward.
    return expected == FileType.EPUB and detected == FileType.ZIP


def _decode_utf16_text(data: bytes) -> str:
    """Return leading text when the bytes are UTF-16, else an empty string.

    Windows Notepad writes .txt files as UTF-16 with a BOM. Those bytes contain
    NULs, so a UTF-8 scan classifies them as unknown and the download handler
    deletes the file. A BOM is decisive. Without one, only a sample whose high
    bytes are mostly NUL (ASCII-range UTF-16) is decoded, which random binary
    does not satisfy.
    """
    sample = data[:1024]
    if len(sample) < 4:
        return ""
    if len(sample) % 2:
        sample = sample[:-1]
    if sample.startswith((b"\xff\xfe", b"\xfe\xff")):
        encodings = ("utf-16",)
    else:
        pairs = len(sample) // 2
        if pairs < 4:
            return ""
        even_nulls = sample[0::2].count(0)
        odd_nulls = sample[1::2].count(0)
        if odd_nulls >= pairs * 0.8:
            encodings = ("utf-16-le",)
        elif even_nulls >= pairs * 0.8:
            encodings = ("utf-16-be",)
        else:
            return ""
    try:
        text = sample.decode(encodings[0])
    except UnicodeDecodeError:
        return ""
    if text.startswith("\ufeff"):
        text = text[1:]
    return text


def _printable_text(text: str) -> bool:
    """True when text has visible characters and no control bytes.

    Whitespace and Unicode format characters (soft hyphens, zero-width
    spaces, joiners, bidi marks) are removed before the printable check so
    newlines, tabs, a leading BOM, and copied-note punctuation do not make an
    ordinary note look like binary.
    """
    if not text or not text.strip():
        return False
    collapsed = "".join(
        ch for ch in text
        if not ch.isspace() and unicodedata.category(ch) != "Cf"
    )
    return bool(collapsed) and collapsed.isprintable()


def _jpeg_has_image_eoi(data: bytes) -> bool:
    """Return True when a top-level JPEG scan is closed by an EOI marker.

    Extended XMP and other metadata are stored after that marker, so a
    complete file does not have to end on it. An EOI inside an EXIF
    thumbnail lives in an APP segment and does not count.
    """
    if len(data) < 4 or not data.startswith(b"\xff\xd8"):
        return False
    index = 2
    size = len(data)
    saw_scan = False
    while index < size:
        if data[index] != 0xFF:
            return False
        index += 1
        while index < size and data[index] == 0xFF:
            index += 1
        if index >= size:
            return False
        marker = data[index]
        index += 1
        if marker == 0xD9:
            return saw_scan
        # TEM and restart markers have no length field.
        if marker == 0x01 or 0xD0 <= marker <= 0xD7:
            continue
        if marker == 0x00 or index + 1 >= size:
            return False
        segment_length = int.from_bytes(data[index:index + 2], "big")
        if segment_length < 2 or index + segment_length > size:
            return False
        index += segment_length
        if marker != 0xDA:
            continue
        saw_scan = True
        while index < size:
            if data[index] != 0xFF:
                index += 1
                continue
            marker_at = index + 1
            while marker_at < size and data[marker_at] == 0xFF:
                marker_at += 1
            if marker_at >= size:
                return False
            # FF 00 is a stuffed data byte. Restart markers stay inside the scan.
            if data[marker_at] == 0x00 or 0xD0 <= data[marker_at] <= 0xD7:
                index = marker_at + 1
                continue
            index = marker_at - 1
            break
        else:
            return False
    return False


def _looks_like_html_document(text: str) -> bool:
    """True when the sample is an HTML document, not prose that quotes a tag.

    A notes file can contain ``<html`` or ``<!doctype html`` in the first
    kilobyte. That is still text. Only a document that leads with the markup
    (after a BOM, whitespace, comments, or an XML declaration) is HTML.
    """
    index = 0
    if text.startswith("\ufeff"):
        index = 1
    size = len(text)
    while index < size:
        while index < size and text[index].isspace():
            index += 1
        if text.startswith("<!--", index):
            end = text.find("-->", index + 4)
            if end < 0:
                return False
            index = end + 3
            continue
        if text.startswith("<?", index):
            end = text.find("?>", index + 2)
            if end < 0:
                return False
            index = end + 2
            continue
        break
    head = text[index:index + 64].lower()
    if head.startswith("<!doctype"):
        return "html" in head
    for tag in ("html", "head", "body"):
        prefix = "<" + tag
        if head.startswith(prefix) and (
            len(head) == len(prefix) or not head[len(prefix)].isalnum()
        ):
            return True
    return False


class ContentVerifier:
    """Verifies downloaded content integrity and validity."""

    def __init__(self):
        # Patterns indicating placeholder/dummy content
        self.placeholder_patterns = [
            b'This file is not available',
            b'File removed',
            b'DMCA',
            b'Access denied',
            b'Error 404',
            b'Not found',
            b'captcha',
            b'Please wait',
            b'rate limit',
            b'try again',
        ]

    def detect_type(self, data: bytes) -> FileType:
        """Detect file type from magic bytes."""
        for signature, file_type in MAGIC_SIGNATURES.items():
            if data.startswith(signature):
                return file_type

        # Check for EPUB (ZIP file with mimetype as first file)
        if data[:2] == b'PK':
            try:
                with _open_archive(data) as archive:
                    if "mimetype" in archive.namelist() and _epub_mimetype(archive):
                        return FileType.EPUB
            except (*_ARCHIVE_ERRORS, _ArchiveNotCheckedError):
                # Detection is tentative. Full verification rejects unreadable archives.
                pass
            return FileType.ZIP

        # MOBI and AZW3 are Palm databases. "BOOKMOBI" is the type/creator
        # pair at offset 60, not a header at byte 0.
        if len(data) >= 68 and data[60:68] == b"BOOKMOBI":
            return FileType.MOBI

        # Check for text/HTML in first 1KB
        try:
            utf16_text = _decode_utf16_text(data)
            if _printable_text(utf16_text):
                if _looks_like_html_document(utf16_text):
                    return FileType.HTML
                return FileType.TEXT

            text_sample = data[:1024].decode('utf-8', errors='ignore')
            # A quoted tag in notes is not a document. Sniffing anywhere in
            # the sample made those .txt files look like HTML, and the
            # download handler then deleted them as the wrong format.
            if _looks_like_html_document(text_sample):
                return FileType.HTML
            # str.isprintable() rejects newlines, tabs, a leading BOM, and
            # Unicode format characters. Soft hyphens, zero-width spaces,
            # joiners, and bidi marks are normal in copied notes; leaving
            # them in the sample makes a real .txt look unknown, and the
            # download handler deletes it.
            if text_sample.startswith('\ufeff'):
                text_sample = text_sample[1:]
            if '\x00' not in text_sample and _printable_text(text_sample):
                return FileType.TEXT
        except Exception:
            pass

        return FileType.UNKNOWN

    def verify_file(self, file_path: Path, expected_type: FileType = None) -> VerificationResult:
        """Verify a downloaded file."""
        if not file_path.exists():
            return VerificationResult(
                status=VerificationStatus.INVALID,
                file_type=FileType.UNKNOWN,
                detected_type=FileType.UNKNOWN,
                message="File does not exist"
            )

        # Read file
        try:
            with open(file_path, 'rb') as f:
                data = f.read()
        except Exception as e:
            return VerificationResult(
                status=VerificationStatus.INVALID,
                file_type=FileType.UNKNOWN,
                detected_type=FileType.UNKNOWN,
                message=f"Could not read file: {e}"
            )

        result = self.verify_data(data, expected_type, file_path.suffix.lower())
        if result.status == VerificationStatus.VALID:
            # Bind the receipt to the bytes actually checked, even if the file
            # changed between the browser finishing and format validation.
            result.details.update(sha256=compute_hash(data), size=len(data))
        return result

    def verify_data(
        self,
        data: bytes,
        expected_type: FileType = None,
        extension: str = ""
    ) -> VerificationResult:
        """Verify downloaded data."""
        # Detect actual type
        detected_type = self.detect_type(data)

        # Infer expected type from extension if not provided
        if expected_type is None:
            ext_map = {
                '.pdf': FileType.PDF,
                '.epub': FileType.EPUB,
                '.mobi': FileType.MOBI,
                '.azw': FileType.MOBI,
                '.azw3': FileType.AZW3,
                '.djvu': FileType.DJVU,
                '.jpg': FileType.IMAGE,
                '.jpeg': FileType.IMAGE,
                '.png': FileType.IMAGE,
                '.gif': FileType.IMAGE,
                '.webp': FileType.IMAGE,
                '.html': FileType.HTML,
                '.htm': FileType.HTML,
                '.txt': FileType.TEXT,
            }
            expected_type = ext_map.get(extension, FileType.UNKNOWN)

        # A page is a real download only when the caller asked for HTML/text or
        # the filename is a page. Other names (.zip, .php, no suffix) are
        # landing pages and must not count as the requested file.
        page_extensions = {'.html', '.htm', '.xhtml', '.xml', '.txt', '.text'}
        html_was_requested = expected_type in (FileType.HTML, FileType.TEXT) or (
            expected_type == FileType.UNKNOWN and extension in page_extensions
        )
        if detected_type == FileType.HTML and not html_was_requested:
            return VerificationResult(
                status=VerificationStatus.WRONG_FORMAT,
                file_type=expected_type,
                detected_type=detected_type,
                message=(
                    "Downloaded an unexpected HTML page"
                    if expected_type == FileType.UNKNOWN
                    else f"Expected {expected_type.value} but got an HTML page"
                ),
                confidence=0.95
            )

        # Check for placeholder content
        placeholder_result = self._check_placeholder(data, detected_type)
        if placeholder_result:
            return placeholder_result

        # Check the requested type BEFORE accepting a valid but different format.
        if (
            expected_type != FileType.UNKNOWN
            and not _formats_compatible(expected_type, detected_type)
        ):
            return VerificationResult(
                status=VerificationStatus.WRONG_FORMAT,
                file_type=expected_type,
                detected_type=detected_type,
                message=f"Expected {expected_type.value} but got {detected_type.value}"
            )

        # Check minimum size
        min_size = MIN_SIZES.get(expected_type, 100)
        if len(data) < min_size:
            return VerificationResult(
                status=VerificationStatus.TOO_SMALL,
                file_type=expected_type,
                detected_type=detected_type,
                message=f"File too small ({len(data)} bytes, expected at least {min_size})",
                details={"size": len(data), "min_size": min_size}
            )

        # Type-specific verification
        if detected_type == FileType.PDF:
            return self._verify_pdf(data, expected_type)
        elif detected_type == FileType.EPUB or expected_type == FileType.EPUB:
            return self._verify_epub(data, expected_type)
        elif detected_type == FileType.ZIP:
            return self._verify_zip(data, expected_type)
        elif detected_type == FileType.IMAGE:
            return self._verify_image(data, expected_type)

        # Default to valid if no issues found
        return VerificationResult(
            status=VerificationStatus.VALID,
            file_type=expected_type if expected_type != FileType.UNKNOWN else detected_type,
            detected_type=detected_type,
            message="File appears valid",
            details={"size": len(data)}
        )

    def _check_placeholder(
        self,
        data: bytes,
        detected_type: FileType = FileType.UNKNOWN,
    ) -> Optional[VerificationResult]:
        """Check if file contains placeholder/error content."""
        # Structural validators handle recognized binaries. Scanning their
        # bytes deletes valid PDFs and books that mention ordinary phrases.
        if detected_type in _BINARY_TYPES or len(data) > 50000:
            return None

        # Check beginning of file
        check_data = data[:5000].lower()

        for pattern in self.placeholder_patterns:
            lowered = pattern.lower()
            if lowered not in check_data:
                continue
            if lowered in _GENERIC_PLACEHOLDERS and len(data) > _GENERIC_PLACEHOLDER_MAX_BYTES:
                continue
            return VerificationResult(
                status=VerificationStatus.PLACEHOLDER,
                file_type=FileType.UNKNOWN,
                detected_type=FileType.HTML if b'<html' in check_data else FileType.TEXT,
                message="File appears to be a placeholder or error page",
                details={"matched_pattern": pattern.decode('utf-8', errors='ignore')}
            )

        return None

    def _verify_pdf(self, data: bytes, expected_type: FileType) -> VerificationResult:
        """Verify PDF file integrity."""
        # Check for PDF header
        if not data.startswith(b'%PDF'):
            return VerificationResult(
                status=VerificationStatus.WRONG_FORMAT,
                file_type=expected_type,
                detected_type=self.detect_type(data),
                message="File does not start with PDF header"
            )

        # Check for EOF marker (should be near end)
        if b'%%EOF' not in data[-1024:]:
            # Might be truncated
            return VerificationResult(
                status=VerificationStatus.CORRUPTED,
                file_type=FileType.PDF,
                detected_type=FileType.PDF,
                message="PDF appears truncated (missing EOF marker)",
                confidence=0.7
            )

        # Check for basic PDF structure. PDF 1.5+ object streams compress
        # the catalog and page tree, so /Catalog and /Pages are often absent
        # from the raw bytes. The trailer or xref dictionary still names /Root.
        has_root = b'/Root' in data
        has_catalog = b'/Catalog' in data or b'/catalog' in data.lower()
        has_pages = b'/Pages' in data or b'/pages' in data.lower()

        if not (has_root or (has_catalog and has_pages)):
            return VerificationResult(
                status=VerificationStatus.CORRUPTED,
                file_type=FileType.PDF,
                detected_type=FileType.PDF,
                message="PDF missing essential structure (Root, or Catalog and Pages)",
                confidence=0.6
            )

        return VerificationResult(
            status=VerificationStatus.VALID,
            file_type=FileType.PDF,
            detected_type=FileType.PDF,
            message="PDF structure appears valid",
            details={"size": len(data)}
        )

    def _verify_epub(self, data: bytes, expected_type: FileType) -> VerificationResult:
        """Verify EPUB file integrity."""
        try:
            with _open_archive(data) as archive:
                namelist = archive.namelist()
                if "mimetype" not in namelist:
                    return VerificationResult(
                        status=VerificationStatus.CORRUPTED,
                        file_type=FileType.EPUB,
                        detected_type=FileType.ZIP,
                        message="EPUB missing mimetype file",
                        confidence=0.8,
                    )
                if not _epub_mimetype(archive):
                    return VerificationResult(
                        status=VerificationStatus.WRONG_FORMAT,
                        file_type=FileType.EPUB,
                        detected_type=FileType.ZIP,
                        message="ZIP file does not have EPUB mimetype",
                    )
                # Member names alone cannot establish that a chapter is readable.
                # The part every reader opens first is read whole, whatever the time.
                if "META-INF/container.xml" in namelist:
                    if archive.getinfo("META-INF/container.xml").file_size > _READ_BYTES:
                        return _unreadable_archive(FileType.EPUB)
                    archive.read("META-INF/container.xml")
                not_all = _read_entries(archive, len(data))
        except _ArchiveNotCheckedError as not_checked:
            return _unchecked_archive(FileType.EPUB, not_checked)
        except _ARCHIVE_ERRORS:
            return _unreadable_archive(FileType.EPUB)

        # Check for META-INF/container.xml (required)
        if 'META-INF/container.xml' not in namelist:
            return VerificationResult(
                status=VerificationStatus.CORRUPTED,
                file_type=FileType.EPUB,
                detected_type=FileType.EPUB,
                message="EPUB missing container.xml",
                confidence=0.7
            )

        # Check for content files
        content_files = [n for n in namelist if n.endswith(('.xhtml', '.html', '.xml', '.opf'))]
        if not content_files:
            return VerificationResult(
                status=VerificationStatus.CORRUPTED,
                file_type=FileType.EPUB,
                detected_type=FileType.EPUB,
                message="EPUB has no content files"
            )

        return VerificationResult(
            status=VerificationStatus.VALID,
            file_type=FileType.EPUB,
            detected_type=FileType.EPUB,
            message="EPUB structure appears valid" + (f", {not_all}" if not_all else ""),
            details={"size": len(data), "files": len(namelist)}
        )

    def _verify_zip(self, data: bytes, expected_type: FileType) -> VerificationResult:
        """Verify ZIP file integrity."""
        try:
            with _open_archive(data) as archive:
                not_all = _read_entries(archive, len(data))
        except _ArchiveNotCheckedError as not_checked:
            return _unchecked_archive(FileType.ZIP, not_checked)
        except _ARCHIVE_ERRORS:
            return _unreadable_archive(FileType.ZIP)

        return VerificationResult(
            status=VerificationStatus.VALID,
            file_type=expected_type if expected_type != FileType.UNKNOWN else FileType.ZIP,
            detected_type=FileType.ZIP,
            message="ZIP archive appears valid" + (f", {not_all}" if not_all else ""),
            details={"size": len(data)}
        )

    def _verify_image(self, data: bytes, expected_type: FileType) -> VerificationResult:
        """Verify image file integrity."""
        # JPEG check
        if data.startswith(b'\xff\xd8\xff'):
            # EOI closes the scan. Metadata after it, including extended XMP,
            # is normal; only a scan that never reaches EOI is truncated.
            if not data.endswith(b'\xff\xd9') and not _jpeg_has_image_eoi(data):
                return VerificationResult(
                    status=VerificationStatus.CORRUPTED,
                    file_type=FileType.IMAGE,
                    detected_type=FileType.IMAGE,
                    message="JPEG appears truncated (missing end marker)",
                    confidence=0.7
                )

        # PNG check
        elif data.startswith(b'\x89PNG\r\n\x1a\n'):
            # IEND is 12 bytes. Allow metadata after the chunk; a file that
            # never wrote IEND is truncated.
            iend = data.rfind(b'\x00\x00\x00\x00IEND')
            if b'IEND' not in data[-20:] and (iend == -1 or iend + 12 > len(data)):
                return VerificationResult(
                    status=VerificationStatus.CORRUPTED,
                    file_type=FileType.IMAGE,
                    detected_type=FileType.IMAGE,
                    message="PNG appears truncated (missing IEND)",
                    confidence=0.7
                )

        return VerificationResult(
            status=VerificationStatus.VALID,
            file_type=FileType.IMAGE,
            detected_type=FileType.IMAGE,
            message="Image appears valid",
            details={"size": len(data)}
        )


def compute_hash(data: bytes) -> str:
    """Compute SHA-256 hash of data."""
    return hashlib.sha256(data).hexdigest()


def verification_byte_limit() -> int:
    """Present an invalid transport limit as a rejected artifact, never a fallback."""
    try:
        return download_byte_limit()
    except OSError as exc:
        raise ArtifactRejectedError("invalid_limit", str(exc)) from exc


def verify_open_download(
    artifact: OpenDownload,
    digest: str,
    requirement: "ArtifactRequirement | None" = None,
) -> None:
    """Verify one pinned file. Failure raises ArtifactRejectedError or an I/O error."""
    if not isinstance(digest, str) or not re.fullmatch(r"[a-fA-F0-9]{64}", digest):
        raise ArtifactRejectedError("invalid_receipt", "Expected a SHA-256 receipt")
    digest = digest.lower()
    if requirement and requirement.sha256 and requirement.sha256 != digest:
        raise ArtifactRejectedError("sha256_mismatch", "Receipt differs from the required SHA-256")
    limit = verification_byte_limit()
    expected = requirement.file_type if requirement else None
    if expected:
        data = artifact.read_bytes(limit)
        actual = compute_hash(data)
    else:
        hasher = hashlib.sha256()
        for chunk in artifact.chunks(limit):
            hasher.update(chunk)
        actual = hasher.hexdigest()
    if actual != digest:
        raise ArtifactRejectedError("sha256_mismatch", "File differs from its SHA-256 receipt")
    if expected:
        checked = get_verifier().verify_data(data, expected)
        if checked.status != VerificationStatus.VALID:
            raise ArtifactRejectedError(checked.status.value, checked.message)
    artifact.check_current()


def matches_download(
    directory: Path,
    filename: str,
    digest: str,
    requirement: "ArtifactRequirement | None" = None,
) -> bool:
    """Revalidate a receipt against current bytes and any run-level criteria."""
    try:
        with DownloadRoot.capture(directory).open(filename) as artifact:
            verify_open_download(artifact, digest, requirement)
            return True
    except (OSError, ValueError):
        return False


def compute_md5(data: bytes) -> str:
    """Compute MD5 hash of data."""
    return hashlib.md5(data).hexdigest()


def compute_checksums(data: bytes) -> Dict[str, str]:
    """Compute both MD5 and SHA256 checksums.

    Returns:
        Dictionary with 'md5' and 'sha256' keys.
    """
    return {
        "md5": hashlib.md5(data).hexdigest(),
        "sha256": hashlib.sha256(data).hexdigest()
    }


def compute_file_checksums(file_path: Path) -> Dict[str, str]:
    """Compute checksums from file path efficiently.

    Uses streaming to handle large files without loading into memory.

    Returns:
        Dictionary with 'md5' and 'sha256' keys.
    """
    md5 = hashlib.md5()
    sha256 = hashlib.sha256()

    with open(file_path, 'rb') as f:
        while chunk := f.read(8192):
            md5.update(chunk)
            sha256.update(chunk)

    return {
        "md5": md5.hexdigest(),
        "sha256": sha256.hexdigest()
    }


def verify_checksum(
    file_path: Path = None,
    data: bytes = None,
    expected_md5: str = None,
    expected_sha256: str = None
) -> Tuple[bool, str]:
    """Verify file or data against expected checksum(s).

    Args:
        file_path: Path to file to verify
        data: Raw bytes to verify (alternative to file_path)
        expected_md5: Expected MD5 hash (optional)
        expected_sha256: Expected SHA256 hash (optional)

    Returns:
        Tuple of (is_valid, message)
    """
    if file_path is not None:
        checksums = compute_file_checksums(file_path)
    elif data is not None:
        checksums = compute_checksums(data)
    else:
        return False, "No file or data provided"

    # Check SHA256 first (more secure)
    if expected_sha256:
        if checksums["sha256"].lower() != expected_sha256.lower():
            return False, f"SHA256 mismatch: expected {expected_sha256[:16]}..., got {checksums['sha256'][:16]}..."
        return True, "SHA256 checksum verified"

    # Check MD5 if no SHA256 provided
    if expected_md5:
        if checksums["md5"].lower() != expected_md5.lower():
            return False, f"MD5 mismatch: expected {expected_md5}, got {checksums['md5']}"
        return True, "MD5 checksum verified"

    return False, "No expected checksum provided"


@dataclass
class IntegrityResult:
    """Result of integrity verification."""
    is_valid: bool
    md5_hash: str
    sha256_hash: str
    verification_status: VerificationStatus
    message: str
    file_size: int = 0


class IntegrityVerifier:
    """Comprehensive file integrity verification."""

    def __init__(self):
        self.content_verifier = ContentVerifier()

    def verify_with_checksum(
        self,
        file_path: Path,
        expected_md5: str = None,
        expected_sha256: str = None,
        expected_type: FileType = None
    ) -> IntegrityResult:
        """Verify file integrity with optional checksum validation.

        Args:
            file_path: Path to file
            expected_md5: Expected MD5 hash (optional)
            expected_sha256: Expected SHA256 hash (optional)
            expected_type: Expected file type (optional)

        Returns:
            IntegrityResult with verification details.
        """
        if not file_path.exists():
            return IntegrityResult(
                is_valid=False,
                md5_hash="",
                sha256_hash="",
                verification_status=VerificationStatus.INVALID,
                message="File does not exist"
            )

        # Compute checksums
        checksums = compute_file_checksums(file_path)
        file_size = file_path.stat().st_size

        # Verify checksum if provided
        if expected_sha256:
            if checksums["sha256"].lower() != expected_sha256.lower():
                return IntegrityResult(
                    is_valid=False,
                    md5_hash=checksums["md5"],
                    sha256_hash=checksums["sha256"],
                    verification_status=VerificationStatus.CORRUPTED,
                    message="SHA256 checksum mismatch - file may be corrupted or incomplete",
                    file_size=file_size
                )

        if expected_md5:
            if checksums["md5"].lower() != expected_md5.lower():
                return IntegrityResult(
                    is_valid=False,
                    md5_hash=checksums["md5"],
                    sha256_hash=checksums["sha256"],
                    verification_status=VerificationStatus.CORRUPTED,
                    message="MD5 checksum mismatch - file may be corrupted or incomplete",
                    file_size=file_size
                )

        # Perform content verification
        content_result = self.content_verifier.verify_file(file_path, expected_type)

        return IntegrityResult(
            is_valid=content_result.status == VerificationStatus.VALID,
            md5_hash=checksums["md5"],
            sha256_hash=checksums["sha256"],
            verification_status=content_result.status,
            message=content_result.message,
            file_size=file_size
        )

    def verify_data_with_checksum(
        self,
        data: bytes,
        expected_md5: str = None,
        expected_sha256: str = None,
        expected_type: FileType = None,
        extension: str = ""
    ) -> IntegrityResult:
        """Verify data integrity with optional checksum validation."""
        checksums = compute_checksums(data)

        # Verify checksum if provided
        if expected_sha256:
            if checksums["sha256"].lower() != expected_sha256.lower():
                return IntegrityResult(
                    is_valid=False,
                    md5_hash=checksums["md5"],
                    sha256_hash=checksums["sha256"],
                    verification_status=VerificationStatus.CORRUPTED,
                    message="SHA256 checksum mismatch",
                    file_size=len(data)
                )

        if expected_md5:
            if checksums["md5"].lower() != expected_md5.lower():
                return IntegrityResult(
                    is_valid=False,
                    md5_hash=checksums["md5"],
                    sha256_hash=checksums["sha256"],
                    verification_status=VerificationStatus.CORRUPTED,
                    message="MD5 checksum mismatch",
                    file_size=len(data)
                )

        # Perform content verification
        content_result = self.content_verifier.verify_data(data, expected_type, extension)

        return IntegrityResult(
            is_valid=content_result.status == VerificationStatus.VALID,
            md5_hash=checksums["md5"],
            sha256_hash=checksums["sha256"],
            verification_status=content_result.status,
            message=content_result.message,
            file_size=len(data)
        )


def get_integrity_verifier() -> IntegrityVerifier:
    """Get an integrity verifier instance."""
    return IntegrityVerifier()


def quick_verify(file_path: Path) -> Tuple[bool, str]:
    """Quick verification - returns (is_valid, message)."""
    verifier = ContentVerifier()
    result = verifier.verify_file(file_path)
    return (result.status == VerificationStatus.VALID, result.message)


# Global verifier instance
_verifier: Optional[ContentVerifier] = None


def get_verifier() -> ContentVerifier:
    """Get the global content verifier instance."""
    global _verifier
    if _verifier is None:
        _verifier = ContentVerifier()
    return _verifier
