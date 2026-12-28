"""Read-only companion HTTP surface, isolated from Today and block creation."""

import re
import socket
from pathlib import Path
from threading import BoundedSemaphore

from . import http
from .companion import Companion
from .upstream import decode_json

MAX_REQUEST_BYTES = 4096
_AVAILABILITY = re.compile(rb"/v1/availability/([1-9][0-9]{0,4})")
_LOOKUPS = (b"/v1/assessment", b"/v1/anchor")
_INVALID = b'{"version":1,"error":"invalid_request"}'


def _head(conn: socket.socket, deadline: float) -> tuple[bytes, bytes]:
    # Today's _read_head allows coalesced bodies only for block writes. Keep
    # the same bounds and field parser, without accepting that route here.
    data = bytearray()
    while len(data) < http.MAX_HEADER_BYTES:
        conn.settimeout(http._remaining(deadline))
        chunk = conn.recv(min(4096, http.MAX_HEADER_BYTES - len(data)))
        if not chunk:
            raise http._BadRequest
        previous = len(data)
        data.extend(chunk)
        end = data.find(b"\r\n\r\n", max(0, previous - 3))
        if http._BAD_LINE_ENDING.search(data, max(0, previous - 1),
                                        len(data) if end < 0 else end + 4):
            raise http._BadRequest
        if end >= 0:
            return bytes(data[:end]), bytes(data[end + 4:])
    raise http._BadRequest


def _request(conn: socket.socket, deadline: float, start: bytes,
             length: bytes | None) -> dict[str, object]:
    if length is None or not http._LENGTH.fullmatch(length) or not 0 < int(length) <= MAX_REQUEST_BYTES:
        raise http._BadRequest
    raw = http._read_body(conn, deadline, start, int(length))
    try:
        value = decode_json(raw.decode("utf-8"))
        if not isinstance(value, dict):
            raise http._BadRequest
        return value
    except (ValueError, RecursionError):
        raise http._BadRequest from None


def _serve(conn: socket.socket, deadline: float, companion: Companion) -> None:
    body: bytes | None
    try:
        head, start = _head(conn, deadline)
        method, path, length = http._parse_fields(head, has_body=head.startswith(b"POST "))
        availability = _AVAILABILITY.fullmatch(path)
        if not availability and path not in (*_LOOKUPS, b"/v1/outlook", b"/v1/journey-context"):
            http._discard_unread(conn)
            http._send(conn, deadline, 404, http._ERROR)
            return
        expected = b"POST" if path in _LOOKUPS else b"GET"
        if method != expected:
            http._discard_unread(conn)
            http._send(conn, deadline, 405, http._ERROR, allow=expected)
            return
        if method == b"POST":
            request = _request(conn, deadline, start, length)
            body = companion.lookup(request, assessment=path == b"/v1/assessment")
        elif start:
            raise http._BadRequest
        elif path == b"/v1/journey-context":
            body = companion.journey()
        else:
            body = companion.outlook(int(availability[1]) if availability else 1)
    except http._BadRequest:
        http._discard_unread(conn)
        http._send(conn, deadline, 400, _INVALID)
        return
    except Exception:  # noqa: BLE001 - never disclose request or evidence details
        body = None
    if body is None:
        http._send(conn, deadline, 503, http._ERROR)
    else:
        http._send(conn, deadline, 200, body)


class CompanionServer(http.TodayServer):
    """Reuse the pinned private listener and handler budget, not its dispatcher."""

    def __init__(self, path: Path, companion: Companion, *, reader_gid: int | None = None) -> None:
        super().__init__(path, companion.store, reader_gid=reader_gid)
        self._companion = companion

    def _handle(self, conn: socket.socket, deadline: float, slots: BoundedSemaphore) -> None:
        try:
            with conn:
                _serve(conn, deadline, self._companion)
        except OSError:
            pass
        finally:
            slots.release()
