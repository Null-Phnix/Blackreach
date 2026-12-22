"""Read-only verification of saved CLI, REST and gateway file receipts."""

import hashlib
import json
import os
import socket

import pytest
from click.testing import CliRunner

from blackreach import verify_receipt as receipts
from blackreach.verify_receipt import verify_command, verify_receipt

PDF = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * 1500 + b"\n%%EOF"
DIGEST = hashlib.sha256(PDF).hexdigest()
NAME = "May report.pdf"
PLAN = {"minimum_files": 1, "expected_type": "pdf", "sha256": None}


@pytest.fixture(autouse=True)
def offline(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("BLACKREACH_JOB_STATE_FILE", str(tmp_path / "jobs.json"))
    monkeypatch.setenv("BLACKREACH_DOWNLOAD_DIR", str(tmp_path / "files"))
    monkeypatch.delenv("BLACKREACH_MAX_DOWNLOAD_BYTES", raising=False)
    monkeypatch.setattr(
        socket, "create_connection", lambda *_a, **_k: pytest.fail("network access")
    )


@pytest.fixture
def files(tmp_path):
    directory = tmp_path / "files"
    directory.mkdir()
    (directory / NAME).write_bytes(PDF)
    return directory


def receipt(**changes):
    return {
        "success": True,
        "status": "success",
        "downloads": [NAME],
        "download_hashes": {NAME: DIGEST.upper()},
        "completion_plan": PLAN.copy(),
        "goal": "fixture-private-goal",
        "result": "fixture-private-answer",
        **changes,
    }


def invoke(tmp_path, files, document, *, code=0, json_output=True):
    source = tmp_path / "result.json"
    source.write_text(json.dumps(document))
    args = [str(source), "--download-dir", str(files)]
    if json_output:
        args.append("--json")
    result = CliRunner().invoke(verify_command, args)
    assert result.exit_code == code, (result.output, result.exception)
    assert "fixture-private" not in result.output
    return json.loads(result.output) if json_output else result.output


@pytest.mark.parametrize("kind", ["run", "rest", "api", "job", "jobs_cli"])
def test_result_shapes_share_one_integrity_contract(tmp_path, files, kind):
    data = receipt()
    if kind in {"rest", "api", "job"}:
        data["metadata"] = {
            "status": "success",
            "download_hashes": data.pop("download_hashes"),
            "completion_plan": data.pop("completion_plan"),
            "requirements": {"expected_type": "pdf"},
            "sources": [{"id": "S1", "url": "https://user:fixture-private@example.test"}],
        }
    if kind == "rest":
        data = {"success": data.pop("success"), "data": data, "elapsed_ms": 7}
    if kind in {"job", "jobs_cli"}:
        data.update(job_id="deadbeef", status="done", run_status="success")
    report = invoke(tmp_path, files, data)
    assert report["run_status"] == "success" and report["task_success"] is True
    assert report["integrity"] == "verified" and report["issues"] == []
    assert report["minimum_met"] and report["distinct_verified"] == 1
    assert report["files"] == [
        {
            "index": 1,
            "filename": NAME,
            "verdict": "verified",
            "sha256": DIGEST,
            "bytes": len(PDF),
        }
    ]


def test_valid_receipt_does_not_turn_a_failed_run_into_success(tmp_path, files):
    data = receipt(success=False, status="failed", run_status="error", errors=["fixture-private"])
    report = invoke(tmp_path, files, data)
    assert report["integrity"] == "verified" and report["task_success"] is False
    assert report["run_status"] == "error" and report["job_status"] == "failed"
    text = invoke(tmp_path, files, data, json_output=False)
    assert "File integrity verified" in text and "Recorded run error (goal incomplete)" in text


def test_mixed_formats_are_each_met_by_their_own_files(tmp_path, files):
    other = PDF + b"\n%%EOF"
    (files / "june.pdf").write_bytes(other)
    items = [{"minimum": 1, "types": ["pdf"]}, {"minimum": 1, "types": ["epub"]}]
    plan = {"minimum_files": 2, "expected_type": None, "sha256": None, "items": items}
    data = receipt(
        downloads=[NAME, "june.pdf"],
        download_hashes={NAME: DIGEST, "june.pdf": hashlib.sha256(other).hexdigest()},
        completion_plan=plan,
    )
    report = invoke(tmp_path, files, data, code=2)
    assert report["integrity"] == "verified" and report["distinct_verified"] == 2
    assert report["minimum_met"] is False
    plan["items"] = [items[0], {"minimum": 1, "types": ["pdf", "epub"]}]
    data["completion_plan"] = plan
    assert invoke(tmp_path, files, data)["minimum_met"] is True


@pytest.mark.parametrize(
    "items", ["pdf", [{"minimum": 5, "types": []}], [{"minimum": 1, "types": ["exe"]}], [1]]
)
def test_damaged_list_of_requested_files_is_refused(tmp_path, files, items):
    data = receipt(completion_plan={**PLAN, "items": items})
    assert invoke(tmp_path, files, data, code=1)["issues"] == ["invalid_requirements"]


def test_same_bytes_count_once_and_partial_run_stays_partial(tmp_path, files):
    (files / "copy.pdf").write_bytes(PDF)
    data = receipt(
        status="max_steps",
        success=False,
        downloads=[NAME, "copy.pdf"],
        download_hashes={NAME: DIGEST, "copy.pdf": DIGEST.upper()},
        completion_plan={**PLAN, "minimum_files": 2},
    )
    report = invoke(tmp_path, files, data, code=2)
    assert report["integrity"] == "verified" and report["run_status"] == "max_steps"
    assert report["distinct_verified"] == 1 and not report["minimum_met"]
    assert report["files"][1]["verdict"] == "duplicate_bytes"


def test_all_entries_get_independent_verdicts_without_changing_files(tmp_path, files):
    changed = PDF.replace(b"1.7", b"1.5")
    landing_page = b"<html>Wrong format</html>"
    (files / "changed.pdf").write_bytes(changed)
    (files / "wrong.pdf").write_bytes(landing_page)
    hashes = {
        NAME: DIGEST,
        "absent.pdf": DIGEST,
        "changed.pdf": DIGEST,
        "wrong.pdf": hashlib.sha256(landing_page).hexdigest(),
    }
    data = receipt(downloads=list(hashes), download_hashes=hashes)
    report = invoke(tmp_path, files, data, code=1)
    assert report["integrity"] == "failed" and report["distinct_verified"] == 1
    assert report["task_success"] is True
    assert [item["verdict"] for item in report["files"]] == [
        "verified",
        "missing",
        "sha256_mismatch",
        "wrong_format",
    ]
    assert (files / NAME).read_bytes() == PDF
    assert (files / "changed.pdf").read_bytes() == changed
    assert (files / "wrong.pdf").read_bytes() == landing_page
    assert not (files / "absent.pdf").exists()


def test_expected_digest_is_independent_of_the_recorded_digest(files):
    data = receipt(completion_plan={**PLAN, "sha256": "0" * 64})
    report = verify_receipt(data, files)
    assert report["files"][0]["verdict"] == "sha256_mismatch"
    assert report["distinct_verified"] == 0


@pytest.mark.parametrize(
    "name",
    [
        "../parent",
        "/etc/fixture-private",
        "subdir/file",
        r"..\outside",
        "C:report.pdf",
        "https://user:fixture-private@example.test/file",
        "x?key=fixture-private",
        ".",
        "..",
        "",
        None,
        12,
        {},
        "name\x00.pdf",
        "name\x1b[31m.pdf",
    ],
)
def test_untrusted_paths_are_never_opened_or_reflected(monkeypatch, files, name):
    def unexpected(*args, **kwargs):
        pytest.fail("An unsafe name reached a filesystem lookup")

    monkeypatch.setattr(receipts.DownloadRoot, "open", unexpected)
    item = verify_receipt(receipt(downloads=[name]), files)["files"][0]
    assert item == {"index": 1, "verdict": "unsafe_path"}


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "directory", "fifo"])
def test_only_unlinked_regular_files_pass(files, tmp_path, kind):
    other = tmp_path / "outside"
    other.write_bytes(PDF)
    path = files / "linked"
    if kind == "symlink":
        path.symlink_to(other)
    elif kind == "hardlink":
        path.hardlink_to(other)
    elif kind == "directory":
        path.mkdir()
    elif hasattr(os, "mkfifo"):
        os.mkfifo(path)
    else:
        pytest.skip("FIFO fixture needs POSIX")
    report = verify_receipt(
        receipt(downloads=["linked"], download_hashes={"linked": DIGEST}), files
    )
    assert report["files"][0]["verdict"] == "unsafe_path"
    assert other.read_bytes() == PDF and path.exists()


def test_linked_download_directory_is_rejected(files, tmp_path):
    alias = tmp_path / "alias"
    alias.symlink_to(files, target_is_directory=True)
    report = verify_receipt(receipt(), alias)
    assert report["issues"] == ["invalid_directory"]
    assert (files / NAME).read_bytes() == PDF


def test_linked_ancestor_of_the_chosen_directory_is_followed(files, tmp_path):
    """A link in the path the user chose, such as /home on another disk, is theirs."""
    ancestor = tmp_path / "alternate"
    ancestor.symlink_to(tmp_path, target_is_directory=True)
    report = verify_receipt(receipt(), ancestor / "files")
    assert report["integrity"] == "verified" and report["issues"] == []


def test_link_planted_inside_a_directory_under_a_linked_ancestor_is_rejected(files, tmp_path):
    ancestor = tmp_path / "alternate"
    ancestor.symlink_to(tmp_path, target_is_directory=True)
    outside = tmp_path / "outside.pdf"
    outside.write_bytes(PDF)
    (files / "planted.pdf").symlink_to(outside)
    report = verify_receipt(
        receipt(downloads=[NAME, "planted.pdf"], download_hashes={NAME: DIGEST, "planted.pdf": DIGEST}),
        ancestor / "files",
    )
    assert [item["verdict"] for item in report["files"]] == ["verified", "unsafe_path"]
    assert report["integrity"] == "failed"


def test_ancestor_retargeted_during_validation_cannot_be_credited(files, tmp_path, monkeypatch):
    ancestor = tmp_path / "alternate"
    ancestor.symlink_to(tmp_path, target_is_directory=True)
    other = tmp_path / "other" / "files"
    other.mkdir(parents=True)
    (other / NAME).write_bytes(PDF)
    original = receipts.verify_open_download

    def retarget(artifact, digest, requirement):
        original(artifact, digest, requirement)
        ancestor.unlink()
        ancestor.symlink_to(tmp_path / "other", target_is_directory=True)

    monkeypatch.setattr(receipts, "verify_open_download", retarget)
    report = verify_receipt(receipt(), ancestor / "files")
    assert report["files"][0]["verdict"] == "changed_during_check"
    assert report["distinct_verified"] == 0


def test_ancestor_link_loop_is_an_invalid_directory(tmp_path):
    loop = tmp_path / "loop"
    loop.symlink_to(loop)
    report = verify_receipt(receipt(), loop / "files")
    assert report["issues"] == ["invalid_directory"]


def test_result_file_under_a_linked_ancestor_is_read(tmp_path, files):
    saved = tmp_path / "saved"
    saved.mkdir()
    (saved / "result.json").write_text(json.dumps(receipt()))
    ancestor = tmp_path / "alternate"
    ancestor.symlink_to(tmp_path, target_is_directory=True)
    result = CliRunner().invoke(
        verify_command, [str(ancestor / "saved" / "result.json"), "--download-dir", str(files), "--json"]
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.output)["integrity"] == "verified"


@pytest.mark.parametrize("kind", ["linked directory", "link loop", "ancestor loop"])
def test_result_file_in_a_linked_or_looping_directory_is_unreadable(tmp_path, files, kind):
    saved = tmp_path / "saved"
    saved.mkdir()
    (saved / "result.json").write_text(json.dumps(receipt()))
    alias = tmp_path / "alias"
    alias.symlink_to(saved if kind == "linked directory" else alias, target_is_directory=True)
    # The ancestor loop sits above the receipt's folder, so it is resolved.
    path = alias / "saved" / "result.json" if kind == "ancestor loop" else alias / "result.json"
    result = CliRunner().invoke(verify_command, [str(path), "--download-dir", str(files), "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["issues"] == ["unreadable_result"]


def test_replacement_during_validation_cannot_be_credited(files, monkeypatch):
    original = receipts.verify_open_download

    def swap(artifact, digest, requirement):
        original(artifact, digest, requirement)
        (files / "replacement").write_bytes(PDF)
        (files / "replacement").replace(files / NAME)

    monkeypatch.setattr(receipts, "verify_open_download", swap)
    report = verify_receipt(receipt(), files)
    assert report["files"][0]["verdict"] == "changed_during_check"
    assert report["distinct_verified"] == 0 and (files / NAME).read_bytes() == PDF


@pytest.mark.parametrize("digest", [None, 4, [], "f" * 63, "x" * 64, "a" * 64 + "\n"])
def test_malformed_receipts_never_pass(files, digest):
    report = verify_receipt(receipt(download_hashes={NAME: digest}), files)
    assert report["integrity"] == "failed" and report["files"][0]["verdict"] == "invalid_sha256"


@pytest.mark.parametrize(
    ("changes", "issue"),
    [
        ({"downloads": []}, "no_downloads"),
        ({"downloads": NAME}, "invalid_downloads"),
        ({"downloads": [NAME, NAME]}, "invalid_files"),
        ({"download_hashes": {}}, "missing_hashes"),
        ({"download_hashes": None}, "missing_hashes"),
        ({"download_hashes": {NAME: DIGEST, "extra": DIGEST}}, "unlisted_hash"),
        ({"metadata": {"download_hashes": {NAME: "f" * 64}}}, "invalid_result"),
        ({"metadata": []}, "invalid_result"),
        ({"status": "running"}, "invalid_result"),
        ({"status": "failed"}, "invalid_result"),
        ({"status": "success", "success": False}, "invalid_result"),
        ({"success": 1}, "invalid_result"),
        ({"metadata": {"status": "paused"}}, "invalid_result"),
        ({"completion_plan": {"minimum_files": True}}, "invalid_requirements"),
        ({"completion_plan": {"expected_type": "unknown"}}, "invalid_requirements"),
        ({"completion_plan": {"sha256": "not-a-hash"}}, "invalid_requirements"),
        ({"completion_plan": {"minimum_files": 2, "sha256": DIGEST}}, "invalid_requirements"),
        ({"requirements": {"minimum_files": 2}}, "invalid_requirements"),
        ({"requirements": {"expected_type": "html"}}, "invalid_requirements"),
        ({"requirements": {"sha256": DIGEST}}, "invalid_requirements"),
    ],
)
def test_receipt_problems_cannot_be_silently_ignored(files, changes, issue):
    report = verify_receipt(receipt(**changes), files)
    assert issue in report["issues"] and report["integrity"] != "verified"


def test_unavailable_hashes_and_legacy_unknown_outcome(files):
    report = verify_receipt({"downloads": [NAME]}, files)
    assert report["files"][0]["verdict"] == "missing_sha256"
    assert report["integrity"] == "failed"
    legacy = verify_receipt({"downloads": [NAME], "download_hashes": {NAME: DIGEST}}, files)
    assert legacy["integrity"] == "verified"
    assert legacy["run_status"] == "unknown" and legacy["task_success"] is None
    assert legacy["minimum_met"] is None


def test_limit_checked_before_read_even_with_a_matching_digest(monkeypatch, tmp_path, files):
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", str(len(PDF) - 1))
    monkeypatch.setattr(
        receipts, "verify_open_download", lambda *_args: pytest.fail("read oversized file")
    )
    report = invoke(tmp_path, files, receipt(), code=1)
    assert report["files"][0]["verdict"] == "too_large"


def test_file_that_grows_past_the_limit_after_its_check_is_not_read_again(monkeypatch, files):
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", str(len(PDF)))
    items = [{"minimum": 1, "types": ["pdf"]}, {"minimum": 1, "types": ["epub"]}]
    plan = {"minimum_files": 2, "expected_type": None, "sha256": None, "items": items}
    check_file = receipts._check_file

    def grow_after_check(*args):
        verdict = check_file(*args)
        with (files / NAME).open("ab") as grown:
            grown.write(b" ")
        monkeypatch.setattr(
            receipts, "verify_open_download", lambda *_args: pytest.fail("read oversized file")
        )
        return verdict

    monkeypatch.setattr(receipts, "_check_file", grow_after_check)
    report = verify_receipt(receipt(completion_plan=plan), files)
    assert report["files"][0]["verdict"] == "verified"
    assert report["minimum_met"] is False


def test_limit_accepts_exact_size_and_rejects_bad_settings(monkeypatch, files):
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", str(len(PDF)))
    assert verify_receipt(receipt(), files)["integrity"] == "verified"
    monkeypatch.setenv("BLACKREACH_MAX_DOWNLOAD_BYTES", "unlimited")
    assert verify_receipt(receipt(), files)["issues"] == ["invalid_limit"]


@pytest.mark.parametrize(
    "content",
    [
        b'{"downloads": ["fixture-private"]',
        b'{"downloads": [], "downloads": []}',
        b'{"size": NaN}',
        b"\xff",
        b" " * (4 * 1024 * 1024 + 1),
    ],
    ids=["broken", "duplicate-key", "non-finite", "invalid-utf8", "oversized"],
)
def test_result_is_bounded_and_strict_json(tmp_path, files, content):
    path = tmp_path / "fixture-private"
    path.write_bytes(content)
    result = CliRunner().invoke(verify_command, [str(path), "--download-dir", str(files), "--json"])
    assert result.exit_code == 1
    assert json.loads(result.output)["issues"] == ["unreadable_result"]
    assert "fixture-private" not in result.output


def test_result_file_itself_must_be_an_unlinked_regular_file(tmp_path, files):
    path = tmp_path / "fixture-private"
    path.write_text(json.dumps(receipt()))
    alias = tmp_path / "alias"
    alias.symlink_to(path)
    result = CliRunner().invoke(
        verify_command, [str(alias), "--download-dir", str(files), "--json"]
    )
    assert result.exit_code == 1
    assert json.loads(result.output)["issues"] == ["unreadable_result"]
    assert path.read_text() == json.dumps(receipt())


@pytest.mark.parametrize(
    ("command", "status", "expected_wait", "expected_verify", "minimum"),
    [("status", "success", 0, 0, 1), ("wait", "paused", 2, 2, 2), ("wait", "error", 1, 0, 1)],
)
def test_jobs_json_round_trip_to_registered_verifier(
    tmp_path, files, monkeypatch, command, status, expected_wait, expected_verify, minimum
):
    """Exercise the actual API metadata, HTTP client decoder and both registered commands."""
    from unittest.mock import MagicMock

    from blackreach import job_cli
    from blackreach.api import BlackreachAPI
    from blackreach.cli import cli
    from blackreach.run_requirements import RunRequirements

    criteria = RunRequirements(minimum_files=minimum, expected_type="pdf")
    goal = "Save the report"
    details = receipt(
        status=status,
        success=status == "success",
        session_id=71,
        requirements=criteria.to_dict(),
        completion_plan=criteria.resolve(goal).describe(),
    )
    api = BlackreachAPI._browse_result(details, goal, None)
    job = {
        "job_id": "deadbeef",
        "status": "failed" if status == "error" else "done",
        "success": api.success,
        "run_status": api.status,
        "metadata": api.metadata,
        "requirements": criteria.to_dict(),
        "downloads": api.downloads,
    }
    response = MagicMock(status=200)
    response.__enter__.return_value = response
    response.read.return_value = json.dumps(job).encode()
    connection = MagicMock()
    connection.getresponse.return_value = response
    monkeypatch.setattr(job_cli.http.client, "HTTPConnection", lambda *a, **k: connection)
    monkeypatch.setenv("BLACKREACH_API_KEY", "fixture-only-key")
    monkeypatch.setenv("BLACKREACH_HTTP_URL", "http://127.0.0.1:1")
    runner = CliRunner()
    summary = runner.invoke(cli, ["jobs", command, "deadbeef", "--json"])
    assert summary.exit_code == expected_wait, summary.output
    source = tmp_path / "saved-job.json"
    source.write_text(summary.output)
    assert json.loads(summary.output)["download_hashes"] == {NAME: DIGEST}
    verified = runner.invoke(cli, ["verify", str(source), "--download-dir", str(files), "--json"])
    assert verified.exit_code == expected_verify, verified.output
    report = json.loads(verified.output)
    assert report["run_status"] == status and report["task_success"] == api.success
    assert report["integrity"] == "verified" and report["minimum_files"] == minimum
    assert report["minimum_met"] == (minimum == 1)


@pytest.mark.asyncio
async def test_rest_browse_response_round_trip_without_browser(monkeypatch, files):
    from unittest.mock import MagicMock

    from httpx import ASGITransport, AsyncClient

    from blackreach import server
    from blackreach.api import BlackreachAPI

    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    factory = MagicMock()
    factory.return_value.__enter__.return_value.browse.return_value = BlackreachAPI._browse_result(
        receipt(), "Read the report", None
    )
    monkeypatch.setattr(server, "BlackreachAPI", factory)
    async with AsyncClient(
        transport=ASGITransport(app=server.create_app()), base_url="http://127.0.0.1"
    ) as client:
        response = await client.post("/v1/browse", json={"goal": "Read the report"})
    assert response.status_code == 200
    report = verify_receipt(response.json(), files)
    assert report["integrity"] == "verified" and report["run_status"] == "success"


def test_receipt_diagnostics_do_not_echo_secrets_or_untrusted_fields(tmp_path, files):
    name = "api_key=fixture-private.pdf"
    (files / name).write_bytes(PDF)
    data = receipt(
        downloads=[name],
        download_hashes={name: DIGEST},
        errors=["fixture-private"],
        start_url="https://example.test/?token=fixture-private",
    )
    report = invoke(tmp_path, files, data)
    assert report["integrity"] == "verified" and "[REDACTED]" in report["files"][0]["filename"]


def test_unreadable_format_diagnostics_stay_local_and_next_receipt_is_checked(
    tmp_path, files, monkeypatch
):
    original = receipts.verify_open_download

    def parser(artifact, digest, policy):
        if artifact.path.name == "unreadable.pdf":
            raise RuntimeError("fixture-private archive details")
        return original(artifact, digest, policy)

    (files / "unreadable.pdf").write_bytes(PDF)
    monkeypatch.setattr(receipts, "verify_open_download", parser)
    data = receipt(
        downloads=["unreadable.pdf", NAME], download_hashes={"unreadable.pdf": DIGEST, NAME: DIGEST}
    )
    report = invoke(tmp_path, files, data, code=1)
    assert [item["verdict"] for item in report["files"]] == ["unreadable", "verified"]
    assert report["distinct_verified"] == 1
