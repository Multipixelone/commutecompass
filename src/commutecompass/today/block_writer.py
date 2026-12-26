"""Creates flexible blocks: the only code in Today that writes to Google.

Callers are not authenticated, so validation, the limits below and the write slots
must hold for any request that reaches the socket. Nothing here logs.
"""

import unicodedata
from collections import deque
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from threading import BoundedSemaphore, Event, Lock, Thread
from time import monotonic
from typing import Any
from urllib.parse import quote

import httpx

from commutecompass.config import CalendarSpec
from commutecompass.http_logging import sensitive_http_logging

from .block_request import BlockRequest, block_reply, parse_block_request, wire_time
from .calendar import _occurrence_id, decode_event
from .evidence import as_utc
from .upstream import MAX_RESPONSE_BYTES, calendar_token, decode_json

MAX_CONCURRENT_WRITES = 2
WINDOW_SECONDS = 3_600.0
# Blocks start now and last at least five minutes, so ordinary use stays far below.
MAX_NEW_BLOCKS = 20
# Replays are not new blocks, but each still costs calls to Google.
MAX_ATTEMPTS = 60
_OPERATION_TIMEOUT = 5.0
_STOP_POLL = 0.1

INVALID = b'{"version":1,"error":"invalid_request"}'
CONFLICT = b'{"version":1,"error":"conflict"}'
UNAVAILABLE = b'{"version":1,"error":"unavailable"}'


class _Refused(Exception):
    """Google certainly created nothing."""


class _Conflict(Exception):
    """The request ID already belongs to a different or deleted event."""


class _Limiter:
    """Rolling hourly limits across all callers, in memory."""

    def __init__(self, clock: Callable[[], float]) -> None:
        self._clock = clock
        self._lock = Lock()
        self._attempts: deque[float] = deque()
        self._new: dict[str, float] = {}

    def reserve(self, request_id: str) -> bool | None:
        """True if this counts as a new block, False for a known one, None if refused."""
        with self._lock:
            now = self._clock()
            while self._attempts and now - self._attempts[0] >= WINDOW_SECONDS:
                self._attempts.popleft()
            self._new = {key: at for key, at in self._new.items() if now - at < WINDOW_SECONDS}
            new = request_id not in self._new
            if len(self._attempts) >= MAX_ATTEMPTS or (new and len(self._new) >= MAX_NEW_BLOCKS):
                return None
            self._attempts.append(now)
            if new:
                self._new[request_id] = now
            return new

    def release(self, request_id: str) -> None:
        with self._lock:
            self._new.pop(request_id, None)


class BlockWriter:
    """Create blocks on one calendar. Safe to call from several threads."""

    def __init__(
        self, calendar: CalendarSpec, token_path: Path, *, clock: Callable[[], datetime],
        created: Callable[[], None], monotonic_clock: Callable[[], float] = monotonic,
    ) -> None:
        self._calendar = calendar
        self._token_path = token_path
        self._clock = clock
        self._created = created
        self._limiter = _Limiter(monotonic_clock)
        self._slots = BoundedSemaphore(MAX_CONCURRENT_WRITES)
        self._url = (
            "https://www.googleapis.com/calendar/v3/calendars/"
            f"{quote(calendar.id, safe='')}/events"
        )

    def __call__(self, raw: bytes, deadline: float, stopping: Event) -> tuple[int, bytes]:
        """HTTP status and body, by ``deadline`` or soon after ``stopping`` is set.

        503 can hide a success; the same request sent again settles it.
        """
        try:
            request = parse_block_request(raw, as_utc(self._clock()))
        except ValueError:
            return 400, INVALID
        if not self._slots.acquire(blocking=False):
            return 503, UNAVAILABLE
        result: list[tuple[int, bytes]] = []
        done = Event()

        def write() -> None:
            # Owns the slot, so a write that outlives its caller still counts.
            try:
                result.append(self._write(request, deadline))
            except Exception:  # noqa: BLE001 - never expose or log request or provider content
                return
            finally:
                self._slots.release()
                done.set()

        try:
            # HTTP timeouts bound single operations, not a slow name lookup.
            Thread(target=write, name="today-block-write", daemon=True).start()
        except RuntimeError:
            self._slots.release()
            return 503, UNAVAILABLE
        while not done.is_set() and not stopping.is_set() and (left := deadline - monotonic()) > 0:
            done.wait(min(_STOP_POLL, left))
        return result[0] if result else (503, UNAVAILABLE)

    def _write(self, request: BlockRequest, deadline: float) -> tuple[int, bytes]:
        new = self._limiter.reserve(request.request_id)
        if new is None:
            return 503, UNAVAILABLE
        try:
            existed = self._insert(request, deadline)
        except (_Refused, _Conflict) as exc:
            if new:
                self._limiter.release(request.request_id)
            return (409, CONFLICT) if isinstance(exc, _Conflict) else (503, UNAVAILABLE)
        if existed and new:
            self._limiter.release(request.request_id)
        self._created()
        return 200, block_reply(request, _occurrence_id(self._calendar.id, request.request_id))

    def _insert(self, request: BlockRequest, deadline: float) -> bool:
        """Confirm the block exists; return whether it did already.

        Any other exception than the two above means it may or may not exist.
        """
        with sensitive_http_logging(), httpx.Client(
            timeout=3.0, trust_env=False, follow_redirects=False,
        ) as client:
            try:
                access = calendar_token(client, self._token_path)
            except Exception:  # noqa: BLE001 - nothing was sent to the calendar
                raise _Refused from None
            headers = {"Authorization": f"Bearer {access}"}
            if deadline <= monotonic():
                raise _Refused
            status, event = _exchange(
                client, "POST", self._url, deadline, headers=headers,
                params={"sendUpdates": "none"}, json=_event(request),
            )
            if status == 409:
                status, event = _exchange(
                    client, "GET", f"{self._url}/{request.request_id}", deadline, headers=headers,
                )
                if status != 200:
                    raise ValueError("cannot check the existing event")
                if not self._matches(event, request) or not _same_zone(event, request):
                    raise _Conflict
                return True
            if 400 <= status < 500:
                raise _Refused
            if status != 200 or not self._matches(event, request):
                raise ValueError("unconfirmed event")
            return False

    def _matches(self, item: object, request: BlockRequest) -> bool:
        event = decode_event(item, self._calendar)
        if event is None or not isinstance(item, dict):  # Cancelled or all-day.
            return False
        return (
            event.id == request.request_id
            and _title(item.get("summary")) == _title(request.title)
            and as_utc(event.start) == request.start and as_utc(event.end) == request.end
        )


def _same_zone(item: object, request: BlockRequest) -> bool:
    """Whether an existing event names the requested zone, if it names one at all."""
    start = item.get("start") if isinstance(item, dict) else None
    zone = start.get("timeZone") if isinstance(start, dict) else None
    return zone is None or zone == request.timezone


def _title(value: object) -> str | None:
    # Tolerate a store that trims or normalizes; the reply repeats the request.
    return unicodedata.normalize("NFC", value).strip() if isinstance(value, str) else None


def _event(request: BlockRequest) -> dict[str, object]:
    return {
        "id": request.request_id,
        "summary": request.title,
        "start": {"dateTime": wire_time(request.start), "timeZone": request.timezone},
        "end": {"dateTime": wire_time(request.end), "timeZone": request.timezone},
        "transparency": "opaque",
        "visibility": "private",
        "reminders": {"useDefault": False, "overrides": []},
    }


def _exchange(
    client: httpx.Client, method: str, url: str, deadline: float, **kwargs: Any,
) -> tuple[int, object]:
    """Status and, for 200, the decoded body. Never starts after ``deadline``."""
    left = deadline - monotonic()
    if left <= 0:
        raise TimeoutError
    with client.stream(method, url, timeout=min(_OPERATION_TIMEOUT, left), **kwargs) as response:
        if response.status_code != 200:
            return response.status_code, None
        payload = bytearray()
        for chunk in response.iter_bytes(chunk_size=8192):
            payload.extend(chunk)
            if len(payload) > MAX_RESPONSE_BYTES or monotonic() >= deadline:
                raise ValueError("calendar reply exceeds its limits")
    return 200, decode_json(payload)
