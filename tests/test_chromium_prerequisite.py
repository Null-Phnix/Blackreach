"""The browser requirement must be explicit and strict CI must enforce it."""

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("required", [False, True])
def test_empty_browser_cache_only_defers_real_launches(tmp_path, required):
    tests = [
        "tests/test_integration.py::TestBrowserInitialization::test_browser_starts_in_not_ready_state",
        "tests/test_integration.py::TestBrowserInitialization::test_browser_is_healthy_after_wake",
        "tests/test_browser_probe.py::test_installed_chromium_can_complete_the_probe",
    ]
    command = [sys.executable, "-m", "pytest", "-q", "-rs", *tests]
    if required:
        command.append("--require-chromium")
    result = subprocess.run(
        command,
        cwd=Path(__file__).resolve().parents[1],
        env={
            **os.environ,
            "PLAYWRIGHT_BROWSERS_PATH": str(tmp_path / "empty"),
            "BLACKREACH_BROWSER_BACKEND": "playwright",
            "PYTEST_ADDOPTS": "",
        },
        capture_output=True,
        text=True,
        timeout=25,
    )
    output = result.stdout + result.stderr
    assert "1 passed" in output, output
    if required:
        assert result.returncode == 1, output
        assert "Executable doesn't exist" in output and "skipped" not in output, output
    else:
        assert result.returncode == 0, output
        assert "2 skipped" in output and "playwright install chromium" in output, output
