"""Linux wake transport boundary; no gateway checkout or service accounts needed."""

from __future__ import annotations

import grp
import os
import pwd
import socket
import stat
import sys
from http.client import HTTPResponse
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from commutecompass import wake_socket

pytestmark = pytest.mark.skipif(sys.platform != "linux", reason="Linux peer credentials")
INSTALLATION = b"X-Commonplace-Installation: inst-00000000000000000000000000000001\r\n"
GET = b"GET /v1/wake HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n"


@pytest.fixture
def endpoint(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    directory = tmp_path / "gateway"
    directory.mkdir()
    directory.chmod(0o2710)
    path = directory / "wake.sock"
    monkeypatch.setenv("COMMUTECOMPASS_WAKE_SOCKET", str(path))
    monkeypatch.setenv("COMMUTECOMPASS_WAKE_PEER", "gateway")
    monkeypatch.setenv("COMMUTECOMPASS_WAKE_GROUP", "wake")
    monkeypatch.setattr(grp, "getgrnam", lambda _: SimpleNamespace(gr_gid=os.getegid()))
    monkeypatch.setattr(pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.geteuid()))
    return path


def test_wrong_peer_cannot_assert_installation(
    endpoint: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Grant filesystem access as usual, but configure a different gateway UID.
    monkeypatch.setattr(pwd, "getpwnam", lambda _: SimpleNamespace(pw_uid=os.geteuid() + 1))
    handler = Mock(return_value=(200, {}))
    close = wake_socket.start_wake_socket(handler)
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(2)
            client.connect(str(endpoint))
            try:
                client.sendall(GET + INSTALLATION + b"\r\n")
                assert client.recv(1) == b""
            except (BrokenPipeError, ConnectionResetError):
                pass  # Linux may reset when the server closes with unread bytes.
        handler.assert_not_called()
    finally:
        close()


def test_permissive_directory_does_not_get_a_listener(endpoint: Path) -> None:
    endpoint.parent.chmod(0o755)
    close = wake_socket.start_wake_socket(Mock())
    try:
        assert not endpoint.exists()
    finally:
        close()


def test_only_unambiguous_identity_is_dispatched(endpoint: Path) -> None:
    handler = Mock(return_value=(200, {}))
    close = wake_socket.start_wake_socket(handler)
    try:
        assert stat.S_IMODE(endpoint.parent.stat().st_mode) == 0o2710
        assert endpoint.stat().st_gid == endpoint.parent.stat().st_gid
        assert stat.S_IMODE(endpoint.stat().st_mode) == 0o660
        for headers, status in ((b"", 400), (INSTALLATION * 2, 400), (INSTALLATION, 200)):
            with socket.socket(socket.AF_UNIX) as client:
                client.settimeout(2)
                client.connect(str(endpoint))
                client.sendall(GET + headers + b"\r\n")
                with HTTPResponse(client) as reply:
                    reply.begin()
                    assert reply.status == status
                    reply.read()
        handler.assert_called_once_with("/v1/wake", "inst-00000000000000000000000000000001", None)
    finally:
        close()
    assert not endpoint.exists()
