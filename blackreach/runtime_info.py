"""Local checkout details and a path-free source identity shared by the CLI and workers."""

import hashlib
import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path
from typing import Optional

from blackreach import __version__

PACKAGE_PATH = Path(__file__).resolve().parent
_ROOT = PACKAGE_PATH.parent
_BACKENDS = ("playwright", "starsearch")


def source_digest(root: Path) -> Optional[str]:
    """Hash application modules and prompts, independent of Git history or install path."""
    try:
        paths = []
        for directory, suffix in (
            ("blackreach", ".py"),
            ("blackreach/extras", ".py"),
            ("mcp_server", ".py"),
            ("prompts", ".txt"),
        ):
            folder = root / directory
            if folder.is_symlink():
                return None
            paths.extend(p for p in folder.iterdir() if p.suffix == suffix)
        required = (
            "blackreach/agent.py",
            "prompts/react.txt",
            "mcp_server/blackreach_http_server.py",
        )
        if any(root / name not in paths for name in required):
            return None
        digest = hashlib.sha256()
        for path in sorted(paths, key=lambda p: p.relative_to(root).as_posix()):
            if path.is_symlink() or not path.is_file():
                return None
            digest.update(path.relative_to(root).as_posix().encode("utf-8") + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
        return digest.hexdigest()
    except (OSError, UnicodeError):
        # Missing sources must never make two unknown installations look identical.
        return None


def checkout_revision() -> Optional[str]:
    """Report the checkout owning this import, never the caller's working directory."""
    if not (_ROOT / ".git").exists():
        return None
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=_ROOT,
            capture_output=True,
            text=True,
            timeout=2,
            env={k: v for k, v in os.environ.items() if not k.startswith("GIT_")},
        )
    except (OSError, subprocess.SubprocessError, UnicodeError):
        return None
    head = result.stdout.strip()
    if result.returncode == 0 and re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", head):
        return head
    return None


@lru_cache(maxsize=1)
def _snapshot() -> dict:
    # Resolve the actual loader without creating a browser session or contacting a provider.
    backend, importable = None, False
    try:
        from blackreach.browser import get_backend

        backend = get_backend()
        importable = backend == "playwright"
        if backend == "starsearch":
            # The adapter can load without its optional client, but cannot run.
            from blackreach.extras.browser_starsearch import StarSearch

            importable = StarSearch is not None
    except (ImportError, RuntimeError, OSError):
        pass
    return {
        "version": __version__,
        "source_sha256": source_digest(_ROOT),
        "backend": backend,
        "client_importable": importable,
    }


def runtime_info() -> dict:
    """Return a copy. A long-lived worker must not silently adopt later edits on disk."""
    return _snapshot().copy()


def compare_health(local: dict, health: object) -> dict:
    """Accept either HTTP health or a suite doctor result. Only compare evidence present on both."""
    if isinstance(health, dict) and "services" in health:
        services = health["services"]
        health = services.get("blackreach") if isinstance(services, dict) else None
    remote = health.get("runtime") if isinstance(health, dict) else None
    if not isinstance(remote, dict):
        remote = {}
    source_match = backend_match = None
    hashes = (local.get("source_sha256"), remote.get("source_sha256"))
    if all(isinstance(v, str) and re.fullmatch("[a-f0-9]{64}", v) for v in hashes):
        source_match = hashes[0] == hashes[1]
    if local.get("backend") in _BACKENDS and remote.get("backend") in _BACKENDS:
        backend_match = local["backend"] == remote["backend"]
    status = "match"
    if False in (source_match, backend_match):
        status = "mismatch"
    elif None in (source_match, backend_match):
        status = "unknown"
    return {"status": status, "source_match": source_match, "backend_match": backend_match}
