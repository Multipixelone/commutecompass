"""Bounded, one-request HTTP/1.x server on a private Linux Unix socket."""

import ipaddress
import os
import re
import socket
import stat
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from pathlib import Path
from threading import BoundedSemaphore, Event, Thread
from time import monotonic
from types import TracebackType
from typing import Self

from .block_request import MAX_BLOCK_BYTES
from .snapshot import SnapshotStore, UnknownEvent

MAX_HEADER_BYTES = 8_192  # includes request line and final CRLF CRLF
MAX_HANDLERS = 8
REQUEST_TIMEOUT_SECONDS = 2.0
# Creating a block waits for Google. Both run from accept; the reply always goes out
# within BLOCK_REPLY_SECONDS, so clients should wait longer than that.
BLOCK_WRITE_SECONDS = 9.0
BLOCK_REPLY_SECONDS = 9.5
_ACCEPT_TIMEOUT = 0.1
_ERROR = b'{"version":1,"error":"unavailable"}'
_INVALID_BLOCK = b'{"version":1,"error":"invalid_request"}'
_STATUS = {
    200: b"OK",
    400: b"Bad Request",
    404: b"Not Found",
    405: b"Method Not Allowed",
    409: b"Conflict",
    503: b"Service Unavailable",
}
_TOKEN = re.compile(rb"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
_PATH = re.compile(rb"/(?:[a-zA-Z0-9._~!$&'()*+,;=:@/-]|%[a-fA-F0-9]{2})*")
_VALUE = re.compile(rb"[\t\x20-\x7e\x80-\xff]*")
_BAD_LINE_ENDING = re.compile(rb"(?<!\r)\n|\r[^\n]")
_EVENT_PATH = re.compile(rb"/v1/events/([0-9a-f]{64})")
_BLOCKS_PATH = b"/v1/blocks"
_BLOCK_REQUEST = re.compile(rb"POST /v1/blocks HTTP/1\.[01]\r\n")
_LENGTH = re.compile(rb"[0-9]{1,4}")
_HOST = re.compile(rb"(?:[a-zA-Z0-9._-]+|\[([a-fA-F0-9:.]+)\])(?::[0-9]{1,5})?")


# Takes a raw body, a monotonic deadline and the server's stop event. Must bound its
# own concurrency below MAX_HANDLERS and return by the deadline or soon after a stop.
CreateBlock = Callable[[bytes, float, Event], tuple[int, bytes]]


class _BadRequest(ValueError):
    pass


class _BadBlockRequest(_BadRequest):
    """Bad framing on the one route whose 400 has its own error code."""


def _remaining(deadline: float) -> float:
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise TimeoutError
    return remaining


def _read_head(conn: socket.socket, deadline: float) -> tuple[bytes, bytes]:
    """The head, and any part of a block request's body that came with it."""
    data = bytearray()
    try:
        return _read_until_body(conn, deadline, data)
    except _BadRequest:
        if _BLOCK_REQUEST.match(data):
            raise _BadBlockRequest from None
        raise


def _read_until_body(
    conn: socket.socket, deadline: float, data: bytearray,
) -> tuple[bytes, bytes]:
    while len(data) < MAX_HEADER_BYTES:
        conn.settimeout(_remaining(deadline))
        chunk = conn.recv(min(4096, MAX_HEADER_BYTES - len(data)))
        if not chunk:
            raise _BadRequest
        last = len(data)
        data.extend(chunk)
        end = data.find(b"\r\n\r\n", max(0, last - 3))
        head_end = len(data) if end == -1 else end + 4
        if _BAD_LINE_ENDING.search(data, max(0, last - 1), head_end):
            raise _BadRequest
        if end != -1:
            # Only a block request has a body, and nothing is pipelined. Reject
            # other trailing bytes delivered with the head rather than
            # interpreting them as an independent request.
            if head_end != len(data) and not _BLOCK_REQUEST.match(data):
                raise _BadRequest
            return bytes(data[:end]), bytes(data[head_end:])
    raise _BadRequest


def _read_body(conn: socket.socket, deadline: float, start: bytes, length: int) -> bytes:
    data = bytearray(start)
    while len(data) < length:
        conn.settimeout(_remaining(deadline))
        chunk = conn.recv(length - len(data))
        if not chunk:
            raise _BadBlockRequest
        data.extend(chunk)
    if len(data) != length:
        raise _BadBlockRequest
    return bytes(data)


def _discard_unread(conn: socket.socket) -> None:
    """Drop what has already arrived of a refused body, without waiting for more.

    Linux resets a Unix socket closed with unread data, which can hide the reply.
    """
    conn.setblocking(False)
    try:
        for _ in range(16):
            if not conn.recv(4096):
                return
    except OSError:
        return  # Nothing more has arrived, or the caller has gone.


def _valid_host(value: bytes) -> bool:
    match = _HOST.fullmatch(value)
    if match is None:
        return False
    ip_literal = match[1]
    if ip_literal is None:
        return True
    try:
        ipaddress.IPv6Address(ip_literal.decode("ascii"))
    except ValueError:
        return False
    return True


def _parse_head(head: bytes) -> tuple[bytes, bytes, int]:
    """Method, path and body length, which is 0 except for a block request."""
    if not _BLOCK_REQUEST.match(head + b"\r\n"):
        method, path, _ = _parse_fields(head, has_body=False)
        return method, path, 0
    try:
        method, path, value = _parse_fields(head, has_body=True)
    except _BadRequest:
        raise _BadBlockRequest from None
    if value is None or not _LENGTH.fullmatch(value) or not 0 < int(value) <= MAX_BLOCK_BYTES:
        raise _BadBlockRequest
    return method, path, int(value)


def _parse_fields(head: bytes, *, has_body: bool) -> tuple[bytes, bytes, bytes | None]:
    request, *headers = head.split(b"\r\n")
    fields = request.split(b" ")
    if len(fields) != 3:
        raise _BadRequest
    method, path, version = fields
    if (
        not _TOKEN.fullmatch(method) or not _PATH.fullmatch(path)
        or version not in (b"HTTP/1.0", b"HTTP/1.1")
    ):
        raise _BadRequest
    seen: set[bytes] = set()
    length: bytes | None = None
    for line in headers:
        name, colon, value = line.partition(b":")
        if not colon or not _TOKEN.fullmatch(name) or not _VALUE.fullmatch(value):
            raise _BadRequest
        name, value = name.lower(), value.strip(b" \t")
        if name in (b"transfer-encoding", b"expect", b"trailer", b"upgrade"):
            raise _BadRequest
        if name == b"content-length":
            if name in seen or (value != b"0" and not has_body):
                raise _BadRequest
            length = value
        if name == b"host" and (name in seen or not _valid_host(value)):
            raise _BadRequest
        seen.add(name)
    if version == b"HTTP/1.1" and b"host" not in seen:
        raise _BadRequest
    return method, path, length


def _create_block(
    raw: bytes, deadline: float, create: CreateBlock | None, stopping: Event,
) -> tuple[int, bytes]:
    if create is None:
        return 503, _ERROR
    try:
        return create(raw, deadline, stopping)
    except Exception:  # noqa: BLE001 - no request or provider details on the wire
        return 503, _ERROR


def _serve(
    conn: socket.socket, deadline: float, store: SnapshotStore, create: CreateBlock | None,
    stopping: Event,
) -> None:
    try:
        head, start = _read_head(conn, deadline)
        method, path, length = _parse_head(head)
        block = _read_body(conn, deadline, start, length)
    except _BadBlockRequest:
        _discard_unread(conn)
        status, body = 400, _INVALID_BLOCK
    except _BadRequest:
        status, body = 400, _ERROR
    else:
        if path == _BLOCKS_PATH:
            if method != b"POST":
                _send(conn, deadline, 405, _ERROR, allow=b"POST")
                return
            accepted = deadline - REQUEST_TIMEOUT_SECONDS
            status, body = _create_block(block, accepted + BLOCK_WRITE_SECONDS, create, stopping)
            _send(conn, accepted + BLOCK_REPLY_SECONDS, status, body)
            return
        status, body = 404, _ERROR
        event = _EVENT_PATH.fullmatch(path)
        if event is not None or path in (b"/v1/today", b"/v1/plan"):
            if method != b"GET":
                status = 405
            else:
                try:
                    if event is not None:
                        content = store.read_event(event[1].decode("ascii"))
                    else:
                        snapshot = store.read() if path == b"/v1/today" else store.read_plan()
                        content = snapshot.body if snapshot is not None else None
                    status, body = (503, _ERROR) if content is None else (200, content)
                except UnknownEvent:
                    pass  # Remains 404.
                except Exception:  # noqa: BLE001 - the injected clock may raise any exception
                    # No source, clock or internal exception details on the wire.
                    status = 503
    _send(conn, deadline, status, body)


def _send(
    conn: socket.socket, deadline: float, status: int, body: bytes, *,
    allow: bytes = b"GET",
) -> None:
    head = b"\r\n".join([
        b"HTTP/1.1 %d %s" % (status, _STATUS[status]),
        b"Content-Type: application/json",
        b"Cache-Control: no-store",
        b"Connection: close",
        b"Content-Length: %d" % len(body),
        *([b"Allow: " + allow] if status == 405 else []),
        b"", b"",
    ])
    conn.settimeout(_remaining(deadline))
    conn.sendall(head + body)


def _identity(info: os.stat_result) -> tuple[int, int]:
    return info.st_dev, info.st_ino


@contextmanager
def _private_listener(path: Path, reader_gid: int | None) -> Iterator[socket.socket]:
    if not hasattr(os, "O_PATH"):
        raise OSError("Today requires Linux O_PATH support for secure socket setup")
    # Anchor all operations to the checked directory, even if it is renamed.
    # The owner is trusted; neither bind nor cleanup follows the socket entry.
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    name = path.name
    try:
        info = os.fstat(directory)
        mode = 0o700 if reader_gid is None else 0o710
        if (
            info.st_uid != os.geteuid() or stat.S_IMODE(info.st_mode) != mode
            or (reader_gid is not None and info.st_gid != reader_gid)
        ):
            raise PermissionError("Today socket directory has unexpected ownership or permissions")
        try:
            os.stat(name, dir_fd=directory, follow_symlinks=False)
        except FileNotFoundError:
            pass
        else:
            raise FileExistsError("Today socket path already exists")

        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            # bind itself refuses an existing entry if a peer wins the race.
            listener.bind(f"/proc/self/fd/{directory}/{name}")
            created = os.stat(name, dir_fd=directory, follow_symlinks=False)
            # Hold the actual inode, so chmod cannot follow a symlink or
            # affect a replacement and cleanup cannot confuse inode reuse.
            with ExitStack() as stack:
                try:
                    entry = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=directory)
                    stack.callback(os.close, entry)
                    pinned = os.fstat(entry)
                    if not stat.S_ISSOCK(pinned.st_mode) or _identity(pinned) != _identity(created):
                        raise OSError("Today socket entry changed during startup")
                    inode_path = f"/proc/self/fd/{entry}"
                    if reader_gid is not None and pinned.st_gid != reader_gid:
                        os.chown(inode_path, -1, reader_gid)
                    os.chmod(inode_path, 0o600 if reader_gid is None else 0o660)
                    listener.settimeout(_ACCEPT_TIMEOUT)
                    listener.listen(MAX_HANDLERS)
                    yield listener
                finally:
                    if stat.S_ISSOCK(created.st_mode):
                        _remove_own_entry(directory, name, created)
    finally:
        os.close(directory)


def _remove_own_entry(directory: int, name: str, original: os.stat_result) -> None:
    try:
        current = os.stat(name, dir_fd=directory, follow_symlinks=False)
        if stat.S_ISSOCK(current.st_mode) and _identity(current) == _identity(original):
            os.unlink(name, dir_fd=directory)
    except FileNotFoundError:
        pass


class TodayServer:
    """Single-use lifecycle: ``with TodayServer(path, store): ...``.

    The parent directory must already exist and be owned by this user with
    permissions 0700 (0710 and matching group with an explicit reader_gid).
    No existing socket or other entry is removed at startup.
    ``close()`` stops accepting, lets bounded requests finish, then removes our
    socket entry if it is still in place. Linux procfs is required to pin it.
    ``blocks`` creates flexible blocks; without it that route answers 503.
    """

    def __init__(
        self, path: Path, store: SnapshotStore, *, reader_gid: int | None = None,
        blocks: CreateBlock | None = None,
    ) -> None:
        self._path = path
        self._store = store
        self._reader_gid = reader_gid
        self._blocks = blocks
        self._stopping = Event()
        self._resources = ExitStack()
        self._thread: Thread | None = None

    def start(self) -> Self:
        if self._thread is not None or self._stopping.is_set():
            raise RuntimeError("Today server is single-use")
        with ExitStack() as stack:
            listener = stack.enter_context(_private_listener(self._path, self._reader_gid))
            thread = Thread(target=self._run, args=(listener,), name="today-listener", daemon=True)
            thread.start()
            self._thread = thread
            self._resources = stack.pop_all()
        return self

    def close(self) -> None:
        self._stopping.set()
        if self._thread is not None:
            self._thread.join()
        self._resources.close()

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self.close()

    def _run(self, listener: socket.socket) -> None:
        slots = BoundedSemaphore(MAX_HANDLERS)
        with ThreadPoolExecutor(max_workers=MAX_HANDLERS, thread_name_prefix="today-http") as pool:
            while not self._stopping.is_set():
                try:
                    conn, _ = listener.accept()
                except TimeoutError:
                    continue
                except OSError:
                    self._stopping.wait(_ACCEPT_TIMEOUT)
                    continue
                deadline = monotonic() + REQUEST_TIMEOUT_SECONDS
                if self._stopping.is_set() or not slots.acquire(blocking=False):
                    conn.close()
                    continue
                pool.submit(self._handle, conn, deadline, slots)

    def _handle(self, conn: socket.socket, deadline: float, slots: BoundedSemaphore) -> None:
        try:
            with conn:
                _serve(conn, deadline, self._store, self._blocks, self._stopping)
        except OSError:
            # An expired deadline, disconnect or blocked writer needs no log.
            pass
        finally:
            slots.release()
