"""Optional Linux gateway-only transport, independent of the alarm loop and Today."""

from __future__ import annotations

import grp
import json
import logging
import os
import pwd
import re
import socket
import stat
import struct
import sys
import threading
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from http import HTTPStatus
from pathlib import Path
from time import monotonic
from typing import Any

_Document = dict[str, Any]
_Handler = Callable[[str, str, _Document | None], tuple[int, _Document]]
_CAPABILITIES = "/v1/wake/capabilities"
_GET = (_CAPABILITIES, "/v1/wake")
_POST = ("/v1/wake/actions", "/v1/wake/registration")
_LOG = logging.getLogger(__name__)
_PEER = struct.Struct("iII")


def _require(valid: bool) -> None:
    if not valid:
        raise ValueError("invalid wake exchange")


def _object(pairs: list[tuple[str, Any]]) -> _Document:
    result = dict(pairs)
    _require(len(result) == len(pairs))
    return result


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value):
        raise ValueError("invalid identifier")
    return value


def _instant(value: Any) -> datetime:
    _require(isinstance(value, str) and re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?Z", value
    ) is not None)
    return datetime.fromisoformat(value)


def _validate(path: str, doc: _Document) -> None:
    # The handler must still recheck freshness under its state lock.
    common = {"version", "revision", "session_id"}
    _require(isinstance(doc, dict) and common <= doc.keys())
    _require(type(doc["version"]) is int and doc["version"] == 1)
    revision = doc["revision"]
    _require(type(revision) is int and 1 <= revision <= 2**53 - 1)
    _identifier(doc["session_id"])
    now = datetime.now(UTC)
    skew, lifetime = timedelta(seconds=5), timedelta(seconds=30)
    if path == "/v1/wake/registration":
        _require(doc.keys() == common | {"verified_at", "targets"})
        verified = _instant(doc["verified_at"])
        _require(-skew <= now - verified < lifetime)
        targets = doc["targets"]
        _require(isinstance(targets, list) and len(targets) <= 2)
        rings: dict[str, datetime] = {}
        for item in targets:
            _require(isinstance(item, dict) and item.keys() == {"ring_id", "at"})
            ring, at = _identifier(item["ring_id"]), _instant(item["at"])
            _require(ring not in rings and at not in rings.values())
            _require(timedelta(0) < at - max(now, verified) <= timedelta(hours=48))
            rings[ring] = at
        return

    _require(doc.keys() == common | {
        "request_id", "ring_id", "phase", "action", "confirmed", "tapped_at", "expires_at",
    })
    _identifier(doc["request_id"])
    _identifier(doc["ring_id"])
    if doc["action"] == "snooze":
        _require(doc["phase"] in ("first", "snooze") and doc["confirmed"] is False)
    else:
        _require(doc["action"] == "dismiss_final" and doc["phase"] == "final")
        _require(doc["confirmed"] is True)
    tap, expiry = _instant(doc["tapped_at"]), _instant(doc["expires_at"])
    _require(tap - now <= skew and now < expiry and timedelta(0) < expiry - tap <= lifetime)


def _remaining(conn: socket.socket, deadline: float) -> None:
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    conn.settimeout(left)


def _receive(conn: socket.socket, deadline: float) -> tuple[str, str, _Document | None]:
    data = bytearray()
    while b"\r\n\r\n" not in data:
        _remaining(conn, deadline)
        chunk = conn.recv(4096)
        _require(bool(chunk) and len(data) <= 8192 + 3)
        data.extend(chunk)
    head, _, body = bytes(data).partition(b"\r\n\r\n")
    _require(len(head) <= 8192)
    first, *lines = head.decode("ascii").split("\r\n")
    method, path, protocol = first.split(" ")
    _require(protocol == "HTTP/1.1")
    _require((method == "GET" and path in _GET) or (method == "POST" and path in _POST))
    headers: dict[str, str] = {}
    for line in lines:
        name, colon, value = line.partition(":")
        name = name.lower()
        _require(bool(colon) and name not in headers)
        headers[name] = value.strip(" \t")
    _require(headers.pop("host", "") == "localhost" and headers.pop("connection", "") == "close")
    installation = ""
    if path != _CAPABILITIES:
        installation = headers.pop("x-commonplace-installation", "")
        _require(re.fullmatch(r"inst-[0-9a-f]{32}", installation) is not None)
    if method == "GET":
        _require(not headers and not body)
        return path, installation, None

    _require(headers.pop("content-type", "") == "application/json")
    length = headers.pop("content-length", "")
    _require(not headers and re.fullmatch(r"[1-9][0-9]{0,3}", length) is not None)
    size = int(length)
    _require(len(body) <= size <= 4096)
    while len(body) < size:
        _remaining(conn, deadline)
        chunk = conn.recv(size - len(body) + 1)
        _require(bool(chunk))
        body += chunk
    _require(len(body) == size)
    doc = json.loads(body.decode("utf-8"), object_pairs_hook=_object)
    _validate(path, doc)
    return path, installation, doc


def _reply(status: int, doc: _Document) -> bytes:
    _require(isinstance(doc, dict))
    payload = json.dumps(doc, separators=(",", ":"), allow_nan=False).encode()
    _require(len(payload) <= 65_536)
    return (
        f"HTTP/1.1 {status} {HTTPStatus(status).phrase}\r\nConnection: close\r\n"
        "Content-Type: application/json\r\nCache-Control: no-store\r\n"
        f"Content-Length: {len(payload)}\r\n\r\n"
    ).encode() + payload


def _exchange(conn: socket.socket, handler: _Handler, stopped: threading.Event) -> None:
    deadline = monotonic() + 2.0
    try:
        path, installation, body = _receive(conn, deadline)
    except (ValueError, RecursionError):
        wire = _reply(400, {"version": 1, "error": "invalid_request"})
    else:
        remaining = deadline - monotonic()
        if stopped.is_set() or remaining <= 0:
            return
        # Reserve 1.5s for the daemon queue and 0.1s for the reply.
        if path in _POST and remaining < 1.6:
            return
        if path == _CAPABILITIES:
            wire = _reply(200, {"version": 1, "wake_v1": True})
        else:
            try:
                status, result = handler(path, installation, body)
                if status == 409 and body is not None:
                    wire = _reply(409, {"version": 1, "error": "rejected"})
                else:
                    _require(status == 200)
                    wire = _reply(200, result)
            except Exception:  # noqa: BLE001 - Never expose handler errors or assume POST failure.
                _LOG.warning("Wake handler unavailable")
                error = "unknown_outcome" if body is not None else "unavailable"
                wire = _reply(503, {"version": 1, "error": error})
    _remaining(conn, deadline)
    conn.sendall(wire)


def _serve(listener: socket.socket, uid: int, handler: _Handler, stopped: threading.Event) -> None:
    while not stopped.is_set():
        try:
            conn, _ = listener.accept()
        except TimeoutError:
            continue
        except OSError:
            stopped.wait(0.25)
            continue
        with conn:
            try:
                creds = conn.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, _PEER.size)
                if _PEER.unpack(creds)[1] == uid:
                    _exchange(conn, handler, stopped)
            except OSError:
                continue
            except Exception:  # noqa: BLE001 - Keep the worker alive after a failed exchange.
                _LOG.warning("Wake exchange failed")


def _unlink(path: Path, original: os.stat_result) -> None:
    try:
        if os.path.samestat(original, path.lstat()):
            path.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        _LOG.warning("Wake socket cleanup failed")


def _listen(stack: ExitStack, path: Path, gid: int) -> socket.socket:
    _require(path.is_absolute() and path.name not in ("", "..") and ".." not in path.parts)
    _require(len(os.fsencode(path)) < 108)
    # Pin a symlink-free, pre-provisioned directory for bind, metadata and cleanup.
    with ExitStack() as parents:
        fd = os.open("/", os.O_DIRECTORY | os.O_PATH)
        parents.callback(os.close, fd)
        for part in path.parent.parts[1:]:
            fd = os.open(part, os.O_DIRECTORY | os.O_PATH | os.O_NOFOLLOW, dir_fd=fd)
            parents.callback(os.close, fd)
        directory = os.fstat(fd)
        _require(directory.st_uid == os.geteuid() and directory.st_gid == gid)
        _require(stat.S_IMODE(directory.st_mode) in (0o710, 0o750, 0o2710))
        pinned = os.dup(fd)
        stack.callback(os.close, pinned)
    endpoint = Path(f"/proc/self/fd/{pinned}") / path.name
    listener = stack.enter_context(socket.socket(socket.AF_UNIX, socket.SOCK_STREAM))
    # Bind exclusively: even an apparently stale endpoint needs operator review.
    listener.bind(str(endpoint))
    node = os.open(endpoint, os.O_PATH | os.O_NOFOLLOW)
    try:
        original = os.fstat(node)
        _require(stat.S_ISSOCK(original.st_mode) and original.st_uid == os.geteuid())
        stack.callback(_unlink, endpoint, original)
        # The setgid directory supplies the dedicated group without requiring chown.
        _require(original.st_gid == gid)
        os.chmod(f"/proc/self/fd/{node}", 0o660)
        _require(os.path.samestat(original, path.lstat()))
    finally:
        os.close(node)
    listener.settimeout(0.25)
    listener.listen(2)
    return listener


def start_wake_socket(handler: _Handler) -> Callable[[], None]:
    """Start up to two concurrent gateway exchanges; cleanup never waits on a handler."""
    configured = os.environ.get("COMMUTECOMPASS_WAKE_SOCKET")
    if not configured:
        return lambda: None
    resources = ExitStack()
    stopped = threading.Event()
    lock = threading.Lock()

    def cleanup() -> None:
        with lock:
            stopped.set()
            try:
                resources.close()
            except OSError:
                _LOG.warning("Wake transport cleanup failed")

    try:
        _require(sys.platform == "linux" and hasattr(socket, "SO_PEERCRED"))
        peer = pwd.getpwnam(os.environ["COMMUTECOMPASS_WAKE_PEER"])
        group = grp.getgrnam(os.environ["COMMUTECOMPASS_WAKE_GROUP"])
        listener = _listen(resources, Path(configured), group.gr_gid)
        for _ in range(2):
            threading.Thread(
                target=_serve, args=(listener, peer.pw_uid, handler, stopped), daemon=True,
                name="wake-socket",
            ).start()
    except Exception:  # noqa: BLE001 - Optional socket setup must never block the alarm loop.
        cleanup()
        _LOG.warning("Wake socket unavailable; continuing without gateway access")
    return cleanup
