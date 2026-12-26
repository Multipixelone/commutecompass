"""Creating flexible blocks: validation, the event sent to Google, limits and HTTP.

Google is a synthetic in-memory calendar. Only tests that use ``socket_path`` need the
real Unix listener, and so Linux; the rest of the HTTP tests use a socket pair.
"""

from __future__ import annotations

import json
import logging
import socket
import sys
from argparse import Namespace
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timedelta
from itertools import pairwise
from pathlib import Path
from threading import Event, Semaphore
from time import monotonic
from typing import Any

import httpx
import pytest

from commutecompass.config import CalendarSpec, Config
from commutecompass.today import (
    AlarmEvidence,
    BlocksObservation,
    SnapshotStore,
    SourceObservation,
    TodayServer,
    WakingDay,
    block_writer,
    waking_day,
)
from commutecompass.today import http as today_http
from commutecompass.today import service as today_service
from commutecompass.today.block_writer import BlockWriter
from commutecompass.today.blocks import observe_blocks
from commutecompass.today.schema import document_validator

_at = datetime.fromisoformat
_NOW = _at("2026-12-25T17:00:00Z")
_CALENDAR = CalendarSpec(id="blocks@example.test", name="Flexible blocks")
_EVENTS = "/calendar/v3/calendars/blocks@example.test/events"
_REQUEST_ID = "0123456789abcdef0123456789abcdef"
_BLOCK_ID = "cb160a2b4c84f8a4962d5ce3c39d477ea2806a8dab55c83db77b0b76772f744e"
_VALID: dict[str, Any] = {
    "request_id": _REQUEST_ID, "title": "SENTINEL album",
    "start_at": "2026-12-25T17:00:00Z", "end_at": "2026-12-25T17:45:00Z",
    "timezone": "America/New_York",
}
_REPLY = {
    "version": 1, "id": _BLOCK_ID, "label": "SENTINEL album",
    "start_at": "2026-12-25T17:00:00Z", "end_at": "2026-12-25T17:45:00Z",
    "timezone": "America/New_York",
}
_INVALID = (400, {"version": 1, "error": "invalid_request"})
_CONFLICT = (409, {"version": 1, "error": "conflict"})
_UNAVAILABLE = (503, {"version": 1, "error": "unavailable"})


class _Google:
    """One calendar. ``before`` and ``after`` may replace a reply around the insert."""

    def __init__(self) -> None:
        self.events: dict[str, dict[str, Any]] = {}
        self.requests: list[httpx.Request] = []
        self.token: Callable[[], httpx.Response | None] = lambda: None
        self.before: Callable[[], httpx.Response | None] = lambda: None
        self.after: Callable[[], httpx.Response | None] = lambda: None
        self.lookup: Callable[[], httpx.Response | None] = lambda: None

    @property
    def inserts(self) -> list[httpx.Request]:
        return [item for item in self.requests if item.method == "POST" and "oauth2" not in item.url.host]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        # MockTransport replaces httpcore, whose debug logs can carry all of this.
        logging.getLogger("httpcore.http11").debug("%r %r", request.headers.raw, request.content)
        if str(request.url) == "https://oauth2.googleapis.com/token":
            return self.token() or httpx.Response(200, json={"access_token": "SENTINEL-access"})
        assert request.url.host == "www.googleapis.com"
        assert request.headers["Authorization"] == "Bearer SENTINEL-access"
        if request.method == "GET":
            event = self.events[request.url.path.removeprefix(f"{_EVENTS}/")]
            return self.lookup() or httpx.Response(200, json=event)
        assert (request.method, request.url.path) == ("POST", _EVENTS)
        if (reply := self.before()) is not None:
            return reply
        event = json.loads(request.content)
        if event["id"] in self.events:
            return httpx.Response(409, text="SENTINEL duplicate")
        # Google answers in the event's own offset.
        for bound in ("start", "end"):
            local = _at(event[bound]["dateTime"]).astimezone(_at("2026-12-25T00:00:00-05:00").tzinfo)
            event[bound]["dateTime"] = local.isoformat()
        self.events[event["id"]] = {**event, "status": "confirmed"}
        return self.after() or httpx.Response(200, json=self.events[event["id"]])


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> _Google:
    fake, client = _Google(), httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
        transport=httpx.MockTransport(fake), **kwargs,
    ))
    return fake


@pytest.fixture
def token_path(tmp_path: Path) -> Path:
    path = tmp_path / "oauth.json"
    path.write_text(json.dumps({
        "refresh_token": "SENTINEL-refresh", "client_id": "synthetic",
        "client_secret": "SENTINEL-secret",
    }))
    return path


class _Caller:
    """A writer with a controllable hour for its limits."""

    def __init__(self, token_path: Path) -> None:
        self.created = 0
        self.hour_clock = 0.0
        self.writer = BlockWriter(
            _CALENDAR, token_path, clock=lambda: _NOW, created=self._count,
            monotonic_clock=lambda: self.hour_clock,
        )

    def _count(self) -> None:
        self.created += 1

    def send(self, raw: bytes, seconds: float = 9.0, stopping: Event | None = None) -> Any:
        status, body = self.writer(raw, monotonic() + seconds, stopping or Event())
        return status, json.loads(body)

    def __call__(self, **changes: object) -> Any:
        return self.send(json.dumps({**_VALID, **changes}).encode())


@pytest.fixture
def create(google: _Google, token_path: Path) -> _Caller:
    return _Caller(token_path)


# Catches: guests, notifications, a reminder or a public title on the event, a changed
# reply shape, or an ID that Today's feed would not match.
def test_creates_exactly_the_specified_event(create: _Caller, google: _Google) -> None:
    assert create() == (200, _REPLY)
    (insert,) = google.inserts
    assert dict(insert.url.params) == {"sendUpdates": "none"}
    assert json.loads(insert.content) == {
        "id": _REQUEST_ID, "summary": "SENTINEL album",
        "start": {"dateTime": "2026-12-25T17:00:00Z", "timeZone": "America/New_York"},
        "end": {"dateTime": "2026-12-25T17:45:00Z", "timeZone": "America/New_York"},
        "transparency": "opaque", "visibility": "private",
        "reminders": {"useDefault": False, "overrides": []},
    }
    assert b"scope" not in google.requests[0].content
    assert create.created == 1


def test_the_reply_has_the_whole_title_and_the_feed_a_short_one(
    create: _Caller, google: _Google,
) -> None:
    title = "é" * 200
    status, reply = create(title=title)
    assert (status, reply["label"]) == (200, title)
    now = _at("2026-12-25T17:00:00Z")
    feed = observe_blocks(
        _CALENDAR, waking_day(now, "America/New_York"), clock=lambda: now,
        fetch_page=lambda *_: {"items": list(google.events.values())},
    )
    assert feed is not None
    (block,) = feed.blocks
    assert (block.occurrence_id, block.label) == (reply["id"], "é" * 80)


# Catches: a second block, or a lasting error, after a reply was lost.
@pytest.mark.parametrize("lost", [
    "none", "dropped", "server-error", "not-json", "other-event", "lookup-failed",
])
def test_the_same_request_again_returns_the_same_block(
    create: _Caller, google: _Google, lost: str,
) -> None:
    def drop() -> httpx.Response:
        raise httpx.ReadError("SENTINEL")

    replies: dict[str, Callable[[], httpx.Response | None]] = {
        "none": lambda: None, "dropped": drop,
        "server-error": lambda: httpx.Response(500, text="SENTINEL"),
        "not-json": lambda: httpx.Response(200, text="SENTINEL"),
        "other-event": lambda: httpx.Response(200, json={"id": "other"}),
    }
    if lost == "lookup-failed":
        google.after = drop
        assert create() == _UNAVAILABLE
        google.lookup = replies["server-error"]
    else:
        google.after = replies[lost]
    assert create() == ((200, _REPLY) if lost == "none" else _UNAVAILABLE)
    google.after = google.lookup = lambda: None
    assert create() == (200, _REPLY)
    assert list(google.events) == [_REQUEST_ID]


# ``timezone`` is one of the values, so changing it alone is also a conflict.
@pytest.mark.parametrize("change", [
    {"title": "Another"}, {"start_at": "2026-12-25T17:00:01Z"},
    {"end_at": "2026-12-25T17:45:01Z"}, {"timezone": "America/Chicago"},
], ids=["title", "start", "end", "timezone"])
def test_reused_id_with_different_values_is_a_conflict(
    create: _Caller, google: _Google, change: dict[str, object],
) -> None:
    assert create()[0] == 200
    stored = dict(google.events)
    assert create(**change) == _CONFLICT
    assert google.events == stored and create.created == 1


def test_a_deleted_block_is_a_conflict_not_a_success(create: _Caller, google: _Google) -> None:
    assert create()[0] == 200
    google.events[_REQUEST_ID]["status"] = "cancelled"
    assert create() == _CONFLICT


@pytest.mark.parametrize("fault", ["token-refused", "no-permission", "no-token-file"])
def test_missing_permission_only_makes_creation_unavailable(
    create: _Caller, google: _Google, token_path: Path, fault: str,
) -> None:
    if fault == "token-refused":
        google.token = lambda: httpx.Response(400, text="SENTINEL")
    elif fault == "no-permission":
        google.before = lambda: httpx.Response(403, text="SENTINEL")
    else:
        token_path.unlink()
    for _ in range(block_writer.MAX_NEW_BLOCKS + 1):  # Known failures use no allowance.
        assert create() == _UNAVAILABLE
    assert create.created == 0


_MISSING = {key: value for key, value in _VALID.items() if key != "timezone"}


@pytest.mark.parametrize("raw", [
    b"", b"[]", b"\xff", json.dumps(_VALID).encode("utf-16"),
    json.dumps(_VALID).encode()[:-1] + b',"title":"Again"}',
    json.dumps(_MISSING).encode(), json.dumps({**_VALID, "location": "Here"}).encode(),
    json.dumps(_VALID).encode() + b" " * 4096, b"[" * 4000,
    *(json.dumps({**_VALID, **change}).encode() for change in (
        {"request_id": _REQUEST_ID.upper()}, {"request_id": _REQUEST_ID[1:]},
        {"request_id": _REQUEST_ID + "\n"}, {"request_id": "g" * 32}, {"request_id": 7},
        {"title": ""}, {"title": " \u3000"}, {"title": "a" * 201}, {"title": "a\nb"},
        {"title": "a\u2028b"}, {"title": "a\x00b"}, {"title": "\ud800"}, {"title": None},
        {"start_at": "2026-12-25T16:54:59Z"}, {"start_at": "2026-12-25T17:05:01Z"},
        {"start_at": "2026-12-25T12:00:00-05:00"}, {"start_at": "2026-12-25T17:00:00"},
        {"start_at": "2026-12-25T17:00:00.5Z"}, {"start_at": "2026-02-30T17:00:00Z"},
        {"start_at": 1}, {"end_at": "2026-12-25T17:04:59Z"}, {"end_at": "2026-12-25T21:00:01Z"},
        {"end_at": "2026-12-25T16:00:00Z"}, {"timezone": "Not/AZone"}, {"timezone": ""},
        {"timezone": "../etc/passwd"}, {"timezone": "/etc/localtime"}, {"timezone": None},
    )),
])
def test_invalid_requests_never_reach_google(
    create: _Caller, google: _Google, raw: bytes,
) -> None:
    assert create.send(raw) == _INVALID
    assert google.requests == []


@pytest.mark.parametrize("change", [
    {"title": "a"}, {"start_at": "2026-12-25T16:55:00Z", "end_at": "2026-12-25T17:00:00Z"},
    {"start_at": "2026-12-25T17:05:00Z", "end_at": "2026-12-25T21:05:00Z"}, {"timezone": "UTC"},
], ids=["short-title", "earliest-shortest", "latest-longest", "utc"])
def test_limits_themselves_are_allowed(create: _Caller, change: dict[str, str]) -> None:
    status, reply = create(**change)
    assert status == 200
    expected = {**_VALID, **change}
    assert {key: reply[key] for key in ("start_at", "end_at", "timezone")} == {
        key: expected[key] for key in ("start_at", "end_at", "timezone")
    }


# Catches: retries using up the allowance for new blocks, failures that may hide a block
# not counting, or an allowance that never comes back.
def test_hourly_limit_counts_blocks_not_replays(create: _Caller, google: _Google) -> None:
    google.after = lambda: httpx.Response(500)
    assert create(request_id=f"{0:032x}") == _UNAVAILABLE  # May exist, so it counts.
    google.after = lambda: None
    create.hour_clock = 60.0
    for number in range(1, 20):
        assert create(request_id=f"{number:032x}")[0] == 200
    refused = f"{99:032x}"
    assert create(request_id=refused) == _UNAVAILABLE
    for number in range(20):
        assert create(request_id=f"{number:032x}")[0] == 200
    assert len(google.events) == 20
    create.hour_clock = 3_600.0  # Only the first block is now an hour old.
    assert create(request_id=refused)[0] == 200
    assert create(request_id=f"{100:032x}") == _UNAVAILABLE


def test_hourly_limit_also_bounds_replays(create: _Caller, google: _Google) -> None:
    for _ in range(60):
        assert create()[0] == 200
    sent = len(google.requests)
    assert create() == _UNAVAILABLE
    assert len(google.requests) == sent
    create.hour_clock = 3_600.0
    assert create()[0] == 200


# Catches: a caller queued behind slow writes, or a slot freed while its write still runs.
def test_a_third_write_is_refused_until_a_running_one_ends(
    create: _Caller, google: _Google,
) -> None:
    entered, release = Semaphore(0), Event()

    def stall() -> None:
        entered.release()
        assert release.wait(10)

    google.before = stall
    stopping = Event()
    with ThreadPoolExecutor(2) as pool:
        try:
            slow = [
                pool.submit(create.send, json.dumps({**_VALID, "request_id": f"{n:032x}"}).encode(),
                            9.0, stopping)
                for n in range(2)
            ]
            assert all(entered.acquire(timeout=5) for _ in slow)
            assert create() == _UNAVAILABLE
            stopping.set()  # Both callers leave; both writes are still running.
            assert [call.result(5) for call in slow] == [_UNAVAILABLE] * 2
            assert create() == _UNAVAILABLE
            assert len(google.inserts) == 2
        finally:
            release.set()


# Catches: a reply held until Google answers instead of until the deadline, or an event
# created after the caller was told it was too late.
@pytest.mark.parametrize("stage", ["token", "insert"])
def test_the_reply_does_not_outlast_its_deadline(
    create: _Caller, google: _Google, monkeypatch: pytest.MonkeyPatch, stage: str,
) -> None:
    now, release, left = 100.0, Event(), Event()
    monkeypatch.setattr(block_writer, "monotonic", lambda: now)

    def stall() -> None:
        nonlocal now
        now = 109.0
        assert release.wait(10)
        left.set()

    if stage == "token":
        google.token = stall
    else:
        google.before = stall
    try:
        status, body = create.writer(json.dumps(_VALID).encode(), 109.0, Event())
        assert not release.is_set()
        assert (status, json.loads(body)) == _UNAVAILABLE
    finally:
        release.set()
    assert left.wait(5)
    # The slot comes back only when the abandoned write has finished.
    slots = create.writer._slots
    assert slots.acquire(timeout=5) and slots.acquire(timeout=5)
    assert len(google.inserts) == (0 if stage == "token" else 1)


def test_nothing_private_is_logged(
    create: _Caller, google: _Google, caplog: pytest.LogCaptureFixture,
    capfd: pytest.CaptureFixture[str],
) -> None:
    caplog.set_level(logging.DEBUG)

    def drop() -> httpx.Response:
        raise httpx.ReadError("SENTINEL")

    assert create()[0] == 200
    assert create()[0] == 200
    assert create(title="SENTINEL other")[0] == 409
    assert create(title="SENTINEL\n")[0] == 400
    google.before = drop
    assert create(request_id="f" * 32)[0] == 503
    google.token = drop
    assert create()[0] == 503
    output = capfd.readouterr()
    assert caplog.records  # Control: transport logging was on.
    logged = caplog.text + output.out + output.err + repr([vars(row) for row in caplog.records])
    for private in ("SENTINEL", _REQUEST_ID, "f" * 32, _BLOCK_ID, _CALENDAR.id):
        assert private not in logged


# HTTP


def _http(raw: bytes, method: str = "POST", path: str = "/v1/blocks", **headers: str) -> bytes:
    fields = {"Host": "localhost", "Content-Length": str(len(raw)), **headers}
    lines = [f"{method} {path} HTTP/1.1", *(f"{k}: {v}" for k, v in fields.items() if v)]
    return "\r\n".join([*lines, "", ""]).encode() + raw


def _parse(response: bytes) -> tuple[int, dict[str, str], bytes]:
    head, _, body = response.partition(b"\r\n\r\n")
    status, *lines = head.decode().split("\r\n")
    headers = dict(line.lower().split(": ", 1) for line in lines)
    assert int(headers["content-length"]) == len(body)
    return int(status.split(" ")[1]), headers, body


def _store() -> SnapshotStore:
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    store.publish(today_service.ZONE, (SourceObservation("synthetic", None, None),))
    return store


def _serve(
    raw: bytes, blocks: today_http.CreateBlock | None, *, accepted: float | None = None,
) -> tuple[int, dict[str, str], bytes]:
    client, server = socket.socketpair()
    with client:
        with server:
            client.sendall(raw)
            client.shutdown(socket.SHUT_WR)  # A request cut short ends instead of waiting.
            deadline = (monotonic() if accepted is None else accepted) + 2.0
            today_http._serve(server, deadline, _store(), blocks, Event())
        with client.makefile("rb") as wire:
            return _parse(wire.read())


def test_http_creates_a_block_and_sends_no_cors_headers(create: _Caller) -> None:
    status, headers, body = _serve(_http(json.dumps(_VALID).encode()), create.writer)
    assert (status, json.loads(body)) == (200, _REPLY)
    assert headers["cache-control"] == "no-store"
    assert not any(name.startswith("access-control-") for name in headers)


def test_http_without_a_blocks_calendar_is_unavailable() -> None:
    status, _, body = _serve(_http(json.dumps(_VALID).encode()), None)
    assert (status, json.loads(body)) == _UNAVAILABLE


_BODY = json.dumps(_VALID).encode()


@pytest.mark.parametrize("raw", [
    _http(b""), _http(_BODY, **{"Content-Length": ""}),
    _http(_BODY, **{"Content-Length": str(len(_BODY) - 1)}),
    _http(_BODY, **{"Content-Length": str(len(_BODY) + 1)}),
    _http(_BODY, **{"Content-Length": f"+{len(_BODY)}"}),
    _http(_BODY + b" " * (4097 - len(_BODY))),
    _http(_BODY, **{"Transfer-Encoding": "chunked"}), _http(_BODY, Host=""),
    _http(_BODY, **{"content-length": str(len(_BODY))}), _http(_BODY, Expect="100-continue"),
], ids=["empty", "no-length", "extra-bytes", "cut-short", "signed-length", "too-large", "chunked",
        "no-host", "two-lengths", "expect"])
def test_http_rejects_bad_framing_with_the_routes_own_error(raw: bytes) -> None:
    calls: list[bytes] = []

    def record(body: bytes, *_: object) -> tuple[int, bytes]:
        calls.append(body)
        return 200, b"{}"

    status, _, body = _serve(raw, record)
    assert (status, json.loads(body)) == _INVALID
    assert calls == []


# Catches: the first route with a body loosening the read-only ones.
@pytest.mark.parametrize(("raw", "expected", "allow"), [
    (_http(b"", "GET", "/v1/today"), 200, None), (_http(b"", "GET", "/v1/plan"), 200, None),
    (_http(b"x", "GET", "/v1/today"), 400, None), (_http(b"x", "GET", "/v1/plan"), 400, None),
    (_http(b"x", "GET", "/v1/events/" + "0" * 64), 400, None),
    (_http(b"x", "GET", "/v1/today", **{"Content-Length": "0"}), 400, None),
    (_http(b"{}", "POST", "/v1/today"), 400, None), (_http(b"", "POST", "/v1/plan"), 405, "get"),
    (_http(b"{}", "POST", "/v1/blocks/"), 400, None), (_http(b"", "POST", "/v1/blocks/"), 404, None),
    (_http(b"", "GET", "/v1/blocks"), 405, "post"), (_http(b"", "DELETE", "/v1/blocks"), 405, "post"),
    (_http(b"", "OPTIONS", "/v1/blocks"), 405, "post"), (_http(b"x", "PUT", "/v1/blocks"), 400, None),
])
def test_http_other_routes_keep_their_rules(raw: bytes, expected: int, allow: str | None) -> None:
    def forbidden(*_: object) -> tuple[int, bytes]:
        raise AssertionError("created a block")

    status, headers, body = _serve(raw, forbidden)
    assert (status, headers.get("allow")) == (expected, allow)
    if status != 200:
        assert json.loads(body) == {"version": 1, "error": "unavailable"}


# Catches: the two-second read limit cutting off a write that used its time, or a reply
# later than the ten seconds the contract allows.
def test_http_reply_is_sent_after_a_write_uses_all_its_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = 100.0
    monkeypatch.setattr(today_http, "monotonic", lambda: now)

    def slow(_raw: bytes, deadline: float, _stopping: Event) -> tuple[int, bytes]:
        nonlocal now
        assert 102.0 < deadline < 110.0
        now = deadline
        return 503, b'{"version":1,"error":"unavailable"}'

    status, _, body = _serve(_http(_BODY), slow, accepted=100.0)
    assert (status, json.loads(body)) == _UNAVAILABLE
    assert today_http.BLOCK_REPLY_SECONDS < 10


@pytest.fixture
def socket_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        pytest.skip("Today Unix listener requires Linux procfs")
    directory = tmp_path_factory.mktemp("today-blocks")
    directory.chmod(0o700)
    return directory / "today.sock"


def _request(path: Path, raw: bytes) -> tuple[int, dict[str, str], bytes]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(10)
        client.connect(str(path))
        client.sendall(raw)
        with client.makefile("rb") as wire:
            return _parse(wire.read(70_000))


# Catches: stalled writes taking the handlers that reads need.
def test_reads_and_refusals_are_served_while_writes_are_at_capacity(
    create: _Caller, google: _Google, socket_path: Path,
) -> None:
    entered, release = Semaphore(0), Event()

    def stall() -> None:
        entered.release()
        assert release.wait(10)

    google.before = stall
    posts = [_http(json.dumps({**_VALID, "request_id": f"{n:032x}"}).encode()) for n in range(12)]
    with TodayServer(socket_path, _store(), blocks=create.writer), ThreadPoolExecutor(2) as pool:
        try:
            slow = [pool.submit(_request, socket_path, raw) for raw in posts[:2]]
            assert all(entered.acquire(timeout=5) for _ in slow)
            for raw in posts[2:]:
                assert _request(socket_path, raw)[0] == 503
                assert _request(socket_path, _http(b"", "GET", "/v1/today"))[0] == 200
            assert not any(call.done() for call in slow)
        finally:
            release.set()
        assert [call.result(5)[0] for call in slow] == [200, 200]


# Early refresh


# Catches: a new block waiting for the ordinary refresh, one read per block, a tight loop,
# or losing a block created while a read was already under way.
def test_new_blocks_bring_one_spaced_refresh(
    monkeypatch: pytest.MonkeyPatch, token_path: Path,
) -> None:
    tick = 0.0
    starts: list[float] = []
    notify: list[Callable[[], None]] = []
    bodies: list[bytes] = []
    burst = [3.0, 3.5, 4.0]

    class Waiting(Event):
        def wait(self, timeout: float | None = None) -> bool:
            nonlocal tick
            assert timeout is not None and timeout > 0
            tick += timeout
            while burst and tick >= burst[0]:
                burst.pop(0)
                notify[0]()  # Returns at once: only a flag is set.
            return self.is_set()

    def writer(calendar: CalendarSpec, _token: Path, **options: Any) -> object:
        assert calendar.id == _CALENDAR.id
        notify.append(options["created"])
        return object()

    @contextmanager
    def serve(_path: Path, store: SnapshotStore, **options: Any) -> Iterator[None]:
        assert options["blocks"] is not None
        stores.append(store)
        yield

    stores: list[SnapshotStore] = []

    def clock() -> datetime:
        return _NOW + timedelta(seconds=tick)

    def refresh(_args: Namespace, stopping: Event) -> today_service.Collection:
        nonlocal tick
        starts.append(tick)
        if (current := stores[0].read()) is not None:
            bodies.append(current.body)
        if len(starts) == 2:
            notify[0]()  # Created during this read, which may have missed it.
        if len(starts) == 4:
            stopping.set()
        now, day = clock(), waking_day(clock(), today_service.ZONE)
        tick += 1.0
        return today_service.Collection(
            (SourceObservation("work", now, now + timedelta(minutes=3), covered_day=day),),
            AlarmEvidence(), blocks=_empty(now, day),
        )

    monkeypatch.setattr(today_service, "Event", Waiting)
    monkeypatch.setattr(today_service, "monotonic", lambda: tick)
    monkeypatch.setattr(today_service, "_clock", clock)
    monkeypatch.setattr(today_service, "_refresh", refresh)
    monkeypatch.setattr(today_service, "BlockWriter", writer)
    monkeypatch.setattr(today_service, "TodayServer", serve)
    monkeypatch.setattr("commutecompass.today.service.signal.signal", lambda *_: None)
    monkeypatch.setattr(today_service, "_context_or_none", lambda _: today_service._LEGACY_CONTEXT)
    config = Config.model_validate({
        "origin": {"address": "Synthetic", "lat": 0, "lon": 0}, "calendars": [], "prep": {},
        "scheduling": {}, "opencode_go": {"endpoint": "http://example.invalid"},
        "paths": {"db_path": "unused", "venues_file": "unused", "oauth_token_path": str(token_path)},
        "mta": {"subway_alerts_url": "", "lirr_alerts_url": "", "bus_alerts_url": ""},
    })
    today_service._run(
        Namespace(socket_path="unused", reader_group=None), config, sleep_goal_minutes=480,
        blocks_calendar_id=_CALENDAR.id,
    )
    after_burst, during_read, ordinary = (
        later - earlier for earlier, later in pairwise(starts)
    )
    assert 10 <= after_burst <= 13
    assert 10 <= during_read <= 13
    assert ordinary >= today_service.REFRESH_INTERVAL
    # The blocks that were read reach the published document.
    assert json.loads(bodies[-1])["timeline"]["flexible_blocks"] == []


def _empty(now: datetime, day: WakingDay) -> BlocksObservation:
    return BlocksObservation(now, now + timedelta(minutes=3), day)
