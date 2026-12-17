"""Per-file integrity and overall completion are independent claims."""

import hashlib
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient

from blackreach.api import ApiConfig, BlackreachAPI, BrowseResult, DownloadResult
from blackreach.server import create_app

DATA = b"%PDF-1.7\n/Catalog /Pages\n" + b" " * 1500 + b"\n%%EOF"
SHA = hashlib.sha256(DATA).hexdigest()


def prepared(tmp_path, *, success=True, count=1):
    path = tmp_path / "file.pdf"
    path.write_bytes(DATA)
    result = BrowseResult(
        goal="Collect reference",
        downloads=[path.name],
        success=success,
        status="success" if success else "max_steps",
        metadata={
            "download_hashes": {path.name: SHA},
            "completion_plan": {"minimum_files": count, "expected_type": "pdf"},
        },
    )
    api = BlackreachAPI(ApiConfig(download_dir=tmp_path))
    api.browse = MagicMock(return_value=result)
    return api, path


def test_convenience_download_rechecks_bytes_and_uses_owner_criteria(tmp_path):
    api, path = prepared(tmp_path)
    items = api.download("a report", expected_type="pdf", sha256=SHA)
    assert len(items) == 1 and items[0].success and items[0].task_success
    assert items[0].sha256 == SHA and items[0].verified
    assert api.browse.call_args.kwargs["requirements"].sha256 == SHA
    path.write_bytes(DATA.replace(b"1.7", b"1.6"))
    changed = api.download("a report", expected_type="pdf", sha256=SHA)[0]
    assert not changed.success and not changed.task_success
    assert not changed.verified and path.exists()


@pytest.mark.parametrize("engine_success", [False, True])
def test_one_valid_file_does_not_finish_a_two_file_request(tmp_path, engine_success):
    api, _ = prepared(tmp_path, success=engine_success, count=2)
    [item] = api.download("reports", count=2)
    assert item.success and item.verified
    assert item.task_success is False


def test_same_count_cannot_hide_stopped_run(tmp_path):
    api, _ = prepared(tmp_path, success=False)
    [item] = api.download("a report")
    assert item.success and item.verified and not item.task_success


def test_exact_digest_cannot_be_substituted_in_a_forged_browse_result(tmp_path):
    api, _ = prepared(tmp_path)
    [item] = api.download("a report", sha256="a" * 64)
    assert not item.success and not item.task_success


def test_unsafe_recorded_name_cannot_escape_download_directory(tmp_path):
    api, _ = prepared(tmp_path)
    api.config.download_dir = tmp_path / "different"
    api.config.download_dir.mkdir()
    api.browse.return_value.downloads = ["../file.pdf"]
    api.browse.return_value.metadata["download_hashes"] = {"../file.pdf": SHA}
    [item] = api.download("a report")
    assert not item.success and not item.task_success
    assert not item.path and not item.filename


def _under_linked_parent(tmp_path):
    """Files saved in disk/downloads, chosen by the user as home/downloads."""
    real = tmp_path / "disk" / "downloads"
    real.mkdir(parents=True)
    (tmp_path / "home").symlink_to(tmp_path / "disk", target_is_directory=True)
    api, path = prepared(real)
    api.config.download_dir = tmp_path / "home" / "downloads"
    return api, path


def test_download_folder_under_a_linked_parent_is_verified(tmp_path):
    api, _ = _under_linked_parent(tmp_path)
    [item] = api.download("a report")
    assert item.success and item.verified and item.task_success


def test_link_a_download_planted_in_the_folder_is_not_verified(tmp_path):
    api, path = _under_linked_parent(tmp_path)
    moved = tmp_path / "elsewhere.pdf"
    path.rename(moved)
    path.symlink_to(moved)
    [item] = api.download("a report")
    assert not item.success and not item.verified and not item.task_success


@pytest.mark.parametrize("count", [0, -1, True, 1.5])
def test_invalid_count_never_starts_a_run(tmp_path, count):
    api, _ = prepared(tmp_path)
    [item] = api.download("a report", count=count)
    assert not item.success and item.error
    api.browse.assert_not_called()


@pytest.mark.asyncio
async def test_rest_download_keeps_partial_file_and_reports_incomplete_goal(monkeypatch):
    monkeypatch.delenv("BLACKREACH_API_KEY", raising=False)
    monkeypatch.delenv("BLACKREACH_API_KEY_FILE", raising=False)
    with patch(
        "blackreach.server.download",
        return_value=[
            DownloadResult(
                success=True,
                url="",
                filename="file.pdf",
                size=1200,
                verified=True,
                sha256=SHA,
                task_success=False,
            )
        ],
    ) as transport:
        async with AsyncClient(
            transport=ASGITransport(app=create_app()), base_url="http://localhost"
        ) as client:
            response = await client.post(
                "/v1/download", json={"query": "reports", "count": 2, "expected_type": "pdf"}
            )
            assert response.status_code == 200
            output = response.json()
            assert not output["success"]
            assert output["data"]["downloads"][0]["verified"]
            assert output["data"]["downloads"][0]["sha256"] == SHA
            assert transport.call_args.kwargs["expected_type"] == "pdf"
            invalid = await client.post(
                "/v1/download", json={"query": "reports", "count": 2, "sha256": SHA}
            )
            assert invalid.status_code == 422 and transport.call_count == 1
