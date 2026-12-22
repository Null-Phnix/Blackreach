"""Read-only, offline verification of saved Blackreach download receipts."""

import json
import re
from pathlib import Path

import click

from blackreach.artifact_files import ArtifactRejectedError, DownloadRoot
from blackreach.artifact_requirements import ArtifactRequirement
from blackreach.content_verify import verify_open_download
from blackreach.download_transport import download_byte_limit
from blackreach.goal_items import FileItem
from blackreach.goal_progress import SavedFile, still_missing
from blackreach.logging import redact_log_text
from blackreach.run_requirements import RunRequirements, read_item

_MAX_RESULT_BYTES = 4 * 1024 * 1024
_DIGEST = re.compile(r"[0-9a-fA-F]{64}")
_RUN_STATES = ("success", "max_steps", "paused", "interrupted", "error", "stopped")
_PLAN_FIELDS = {
    "minimum_files",
    "minimum_sources",
    "require_answer",
    "auto_complete_at",
    "file_count_uncertain",
    "items",
    "expected_type",
    "sha256",
}
_ISSUES = {
    "invalid_result": "Expected one unambiguous Blackreach result with valid outcome fields.",
    "unreadable_result": "Use a regular JSON file up to 4 MiB, without links or duplicate keys.",
    "invalid_directory": "Choose an existing download directory that is not itself a link.",
    "invalid_limit": "BLACKREACH_MAX_DOWNLOAD_BYTES must be a positive integer.",
    "invalid_requirements": "The saved file requirements are invalid or contradictory.",
    "no_downloads": "The result lists no downloaded files.",
    "invalid_downloads": "The result must contain a downloads array.",
    "missing_hashes": "The result has no usable download_hashes mapping.",
    "unlisted_hash": "A recorded digest has no matching download entry.",
    "invalid_files": "At least one file receipt failed verification.",
}
_FILE_REASONS = {
    "invalid_receipt",
    "sha256_mismatch",
    "wrong_format",
    "too_large",
    "invalid_limit",
    "unsafe_path",
    "corrupted",
    "too_small",
    "placeholder",
    "invalid",
    "unknown",
}


def _report() -> dict:
    return {
        "integrity": "unavailable",
        "run_status": "unknown",
        "task_success": None,
        "files": [],
        "distinct_verified": 0,
        "minimum_files": None,
        "minimum_met": None,
        "issues": [],
    }


def _directory(path: Path) -> DownloadRoot:
    """Open the chosen directory itself without following a link.

    Links above it are part of the path the user chose, such as a home folder
    on another disk, and are followed. The path is kept as chosen, so a link
    retargeted during the check changes the directory identity and fails it.
    The directory and each file in it are opened without following links, so
    a download cannot plant one. A link loop raises OSError.
    """
    return DownloadRoot.capture(Path(path))


def _unique_keys(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("Duplicate key")
        result[key] = value
    return result


def _reject_constant(_value):
    raise ValueError("Non-finite number")


def _read_result(path: Path) -> dict:
    with _directory(path.parent).open(path.name) as entry:
        data = entry.read_bytes(_MAX_RESULT_BYTES)
    return json.loads(
        data.decode("utf-8"), object_pairs_hook=_unique_keys, parse_constant=_reject_constant
    )


def _field(result: dict, metadata: dict, field: str):
    if field in result and field in metadata:
        # Reject ambiguous declarations, including JSON true versus the number 1.
        if json.dumps(result[field], sort_keys=True) != json.dumps(metadata[field], sort_keys=True):
            raise ValueError("Conflicting receipt fields")
    return result.get(field, metadata.get(field))


def _unpack(document: dict, report: dict) -> tuple[dict, dict]:
    if not isinstance(document, dict):
        raise ValueError("Expected object")
    result = document.get("data", document)
    if not isinstance(result, dict) or (
        "data" in document
        and document.keys()
        & {"downloads", "download_hashes", "metadata", "requirements", "completion_plan"}
    ):
        raise ValueError("Ambiguous result envelope")
    metadata = result.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError("Expected metadata object")

    status = result.get("status")
    if status in ("pending", "running"):
        raise ValueError("No terminal outcome")
    if status in ("done", "failed"):
        report["job_status"] = status
        status = result.get("run_status")
    elif "run_status" in result and result["run_status"] != status:
        raise ValueError("Conflicting run outcomes")
    status = status if status is not None else metadata.get("status")
    if status is not None and status not in _RUN_STATES:
        raise ValueError("Invalid run outcome")
    if "status" in metadata and metadata["status"] != status:
        raise ValueError("Conflicting run outcomes")
    success = document.get("success", result.get("success"))
    if "success" in document or "success" in result:
        if type(success) is not bool or result.get("success", success) is not success:
            raise ValueError("Invalid success flag")
        if status is not None and (status == "success") != success:
            raise ValueError("Inconsistent run outcome")
    if report.get("job_status") == "failed" and (success or status not in (None, "error")):
        raise ValueError("Inconsistent failure")
    if report.get("job_status") == "done" and status == "error":
        raise ValueError("Inconsistent job outcome")
    report.update(run_status=status or "unknown", task_success=success)
    return result, metadata


def _receipt_items(plan: dict) -> tuple[FileItem, ...]:
    """The saved list of requested files. Older receipts have only a total."""
    raw = plan.get("items", [])
    if not isinstance(raw, list):
        raise ValueError("Invalid requested files")
    items = tuple(read_item(item) for item in raw)
    if "items" in plan and sum(item.minimum for item in items) != plan.get("minimum_files"):
        raise ValueError("Requested files conflict with their total")
    return items


def receipt_criteria(
    result: dict, metadata: dict
) -> tuple[ArtifactRequirement, int | None, tuple[FileItem, ...]]:
    """Validate the saved plan. Return its file policy, optional minimum and requested files."""
    if not isinstance(result, dict) or not isinstance(metadata, dict):
        raise ValueError("Expected a result and metadata object")
    raw = _field(result, metadata, "requirements")
    requested = RunRequirements.from_dict(raw) if raw is not None else RunRequirements()
    plan = _field(result, metadata, "completion_plan")
    if plan is None:
        plan = {}
    elif not isinstance(plan, dict) or not plan or plan.keys() - _PLAN_FIELDS:
        raise ValueError("Invalid completion plan")
    for field in ("minimum_files", "minimum_sources"):
        if field in plan and (type(plan[field]) is not int or plan[field] < 0):
            raise ValueError("Invalid count")
    for field in ("require_answer", "file_count_uncertain"):
        if field in plan and type(plan[field]) is not bool:
            raise ValueError("Invalid flag")
    auto = plan.get("auto_complete_at")
    if auto is not None and (
        type(auto) is not int or auto < 1 or auto != plan.get("minimum_files")
    ):
        raise ValueError("Invalid automatic completion count")

    policy = ArtifactRequirement(
        plan.get("expected_type", requested.expected_type), plan.get("sha256", requested.sha256)
    )
    minimum = plan.get("minimum_files", requested.minimum_files)
    if (policy.expected_type or policy.sha256) and minimum is None:
        minimum = 1
    if (
        (requested.expected_type and requested.expected_type != policy.expected_type)
        or (requested.sha256 and requested.sha256 != policy.sha256)
        or (requested.minimum_files and minimum < requested.minimum_files)
        or (policy.sha256 and minimum != 1)
        or (policy.expected_type and minimum == 0)
    ):
        raise ValueError("Inconsistent requirements")
    return policy, minimum, _receipt_items(plan)


def is_receipt_filename(name: object) -> bool:
    """Accept only an exact printable basename, without stripping a supplied path."""
    return (
        isinstance(name, str)
        and bool(name.strip())
        and name not in (".", "..")
        and name.isprintable()
        and not any(char in name for char in "/\\:?")
        and Path(name).name == name
    )


def _check_file(root, name, digest, policy, limit, item):
    try:
        with root.open(name) as artifact:
            if artifact.initial.st_size > limit:
                return "too_large"
            verify_open_download(artifact, digest, policy)
            artifact.check_current()
            item.update(bytes=artifact.initial.st_size, sha256=digest)
            return "verified"
    except ArtifactRejectedError as exc:
        if exc.reason == "invalid" and isinstance(exc.__cause__, FileNotFoundError):
            return "missing"
        if exc.reason == "download changed":
            return "changed_during_check"
        return exc.reason if exc.reason in _FILE_REASONS else "rejected"
    except Exception:
        # Content parsers can raise format-specific exceptions with untrusted
        # names in the message. Keep this one entry failed and check the rest.
        return "unreadable"


def _formats_of(root, name, digest, items, policy, limit) -> frozenset[str]:
    """The requested formats these bytes pass, for a request that mixes formats."""
    if policy.expected_type:
        return frozenset({policy.expected_type})
    passed = set()
    for kind in {kind for item in items for kind in item.types}:
        try:
            with root.open(name) as artifact:
                if artifact.initial.st_size > limit:
                    continue
                verify_open_download(artifact, digest, ArtifactRequirement(kind))
        except Exception:
            # A failed check here means another format. Integrity has its own verdict.
            continue
        passed.add(kind)
    return frozenset(passed)


def verify_receipt(result: dict, download_dir: Path) -> dict:
    """Verify each declared download, independently of the original goal outcome."""
    report = _report()
    issues = report["issues"]
    try:
        result, metadata = _unpack(result, report)
        hashes = _field(result, metadata, "download_hashes")
    except (TypeError, ValueError, RecursionError):
        issues.append("invalid_result")
        return report
    try:
        policy, minimum, items = receipt_criteria(result, metadata)
        report["minimum_files"] = minimum
    except (TypeError, ValueError, RecursionError):
        issues.append("invalid_requirements")
        return report
    names = result.get("downloads")
    if not isinstance(names, list) or not names:
        issues.append("invalid_downloads" if not isinstance(names, list) else "no_downloads")
        return report
    try:
        limit = download_byte_limit()
    except OSError:
        issues.append("invalid_limit")
        return report
    try:
        root = _directory(download_dir)
    except (OSError, ValueError, TypeError):
        issues.append("invalid_directory")
        return report
    if not isinstance(hashes, dict) or not hashes:
        issues.append("missing_hashes")
        hashes = {}
    listed = {name for name in names if isinstance(name, str)}
    if hashes.keys() - listed:
        issues.append("unlisted_hash")

    checked_names, verified = set(), set()
    saved: list[SavedFile] = []
    for index, name in enumerate(names, 1):
        item = {"index": index}
        if not is_receipt_filename(name):
            verdict = "unsafe_path"
        else:
            item["filename"] = redact_log_text(name)
            digest = hashes.get(name)
            if name in checked_names:
                verdict = "duplicate_name"
            elif name not in hashes:
                verdict = "missing_sha256"
            elif not isinstance(digest, str) or not _DIGEST.fullmatch(digest):
                verdict = "invalid_sha256"
            else:
                digest = digest.lower()
                verdict = _check_file(root, name, digest, policy, limit, item)
                if verdict == "verified":
                    if digest in verified:
                        verdict = "duplicate_bytes"
                    else:
                        formats = _formats_of(root, name, digest, items, policy, limit)
                        saved.append(SavedFile(name, formats))
                    verified.add(digest)
            checked_names.add(name)
        item["verdict"] = verdict
        report["files"].append(item)
    if any(item["verdict"] not in ("verified", "duplicate_bytes") for item in report["files"]):
        issues.append("invalid_files")
    report.update(
        integrity="failed" if issues else "verified",
        distinct_verified=len(verified),
        minimum_met=None if minimum is None else (
            len(verified) >= minimum and not still_missing(items, saved).files
        ),
    )
    return report


def _print_report(report):
    click.echo(f"File integrity {report['integrity']}")
    outcome = {True: "goal complete", False: "goal incomplete", None: "goal outcome unknown"}
    click.echo(f"Recorded run {report['run_status']} ({outcome[report['task_success']]})")
    for item in report["files"]:
        filename = item.get("filename", "[unsafe filename omitted]")
        click.echo(f"  {item['index']}. {filename}  {item['verdict'].replace('_', ' ')}")
    minimum = report["minimum_files"]
    suffix = f" (minimum {minimum})" if minimum is not None else ""
    click.echo(f"Distinct verified files {report['distinct_verified']}{suffix}")
    for code in report["issues"]:
        click.echo(_ISSUES[code])


@click.command(name="verify")
@click.argument("result")
@click.option(
    "--download-dir", required=True, metavar="DIR", help="Directory containing the saved files."
)
@click.option("--json", "json_output", is_flag=True, help="Print one JSON verification report.")
def verify_command(result: str, download_dir: str, json_output: bool):
    """Check downloaded files against RESULT, a saved JSON run or job outcome."""
    try:
        data = _read_result(Path(result))
    except (OSError, ValueError, RecursionError):
        report = _report()
        report["issues"].append("unreadable_result")
    else:
        if not download_dir.strip():
            report = _report()
            report["issues"].append("invalid_directory")
        else:
            report = verify_receipt(data, Path(download_dir))
    if json_output:
        click.echo(json.dumps(report, ensure_ascii=False))
    else:
        _print_report(report)
    if report["integrity"] != "verified":
        raise click.exceptions.Exit(1)
    if report["minimum_met"] is False:
        raise click.exceptions.Exit(2)
