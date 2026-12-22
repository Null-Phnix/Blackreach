"""Daemon discovery and connection ownership for the search-only client."""

import socket
from unittest.mock import MagicMock, patch

import pytest

from blackreach import starsearch_search as search
from blackreach.browser_config import starsearch_socket
from blackreach.exceptions import SearchUnavailableError


def test_discovery_prefers_explicit_socket_and_recovers_from_stale_pointer(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("STARSEARCH_SOCKET", raising=False)
    pointer = tmp_path / ".starsearch" / "daemon.sock_path"
    pointer.parent.mkdir()
    assert starsearch_socket() is None
    pointer.write_bytes(b"\xff")
    assert starsearch_socket() is None
    address = str(tmp_path / "test.sock")
    pointer.write_text(address + "\n")
    assert starsearch_socket() is None
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(address)
        assert starsearch_socket() == address
        monkeypatch.setenv("STARSEARCH_SOCKET", str(pointer))
        assert starsearch_socket() is None
        monkeypatch.setenv("STARSEARCH_SOCKET", address)
        pointer.unlink()
        assert starsearch_socket() == address


@pytest.mark.parametrize("stage", ["connect", "handshake", "navigation", "read", "success"])
def test_search_releases_resources_at_every_stage(stage, caplog):
    sock = MagicMock()
    stream = sock.makefile.return_value
    if stage == "connect":
        sock.connect.side_effect = ConnectionError("private detail")
    replies = [
        b'{"compatible":true}\n',
        b'{"ok":true,"sid":"temporary"}\n',
        b'{"ok":true}\n',
        b'{"ok":true,"result":{"html":"<li class=b_algo><h2><a href=https://example.org>Example</a></h2></li>"}}\n',
        b'{"ok":true}\n',
    ]
    if stage == "handshake":
        replies[0] = b'{"compatible":false,"error":"private detail"}\n'
    elif stage in ("navigation", "read"):
        replies[2 if stage == "navigation" else 3] = b'{"ok":false,"error":"private detail"}\n'
    stream.readline.side_effect = replies
    with (
        patch.object(search, "starsearch_socket", return_value="fixture"),
        patch.object(search.socket, "socket", return_value=sock),
    ):
        if stage == "success":
            assert search.search("fixture", retries=1)
        else:
            with pytest.raises(SearchUnavailableError, match="StarSearch failed") as failure:
                search.search("fixture", retries=1)
            assert "private detail" not in str(failure.value)
    sock.close.assert_called_once()
    if stage != "connect":
        stream.close.assert_called_once()
    commands = [args[0][0] for args in stream.write.call_args_list]
    assert sum(b'"close_session"' in msg for msg in commands) == int(
        stage in {"navigation", "read", "success"}
    )
    assert "private detail" not in caplog.text
