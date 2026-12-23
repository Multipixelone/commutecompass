"""Today v1 producer contracts: typed evidence, publication and Unix HTTP.

The schema and bad-timestamp canary in fixtures/today are verbatim from Commonplace
6594aba615f0a2ec491e3647568fdf10e9ac4016, contracts/commutecompass/v1.
"""

from __future__ import annotations

import json
import os
import socket
import stat
import sys
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier, Event, Lock
from typing import Any, Protocol
from zoneinfo import ZoneInfo

import pytest
from jsonschema import Draft202012Validator, ValidationError

from commutecompass.today import (
    Commitment,
    SnapshotStore,
    SourceObservation,
    TodayServer,
    WakingDay,
    project_today,
)

_at = datetime.fromisoformat
_ZONE = "America/New_York"
_NOW = _at("2026-12-21T16:42:00Z")
_DAY = WakingDay(_at("2026-12-21T09:00:00Z"), _at("2026-12-22T09:00:00Z"))
_SHIFT = Commitment(
    "fixture-c01", _at("2026-12-21T23:00:00Z"), _at("2026-12-22T04:00:00Z"),
    label="Sample shift — café", mode="in_person",
    prep_at=_at("2026-12-21T16:30:00-05:00"), leave_at=_at("2026-12-21T22:12:00Z"),
)
_SOURCE = SourceObservation(
    "private-synthetic-calendar-key", _NOW, _at("2026-12-21T16:45:00Z"),
    covered_day=_DAY, commitments=(_SHIFT,),
)
_GET = b"GET /v1/today HTTP/1.1\r\nHost: localhost\r\n\r\n"


@pytest.fixture
def today_contract(fixtures_dir: Path) -> Draft202012Validator:
    root = fixtures_dir / "today"
    schema = json.loads((root / "today.schema.json").read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)
    # This fixture passes the regex but has February 29 in a non-leap year.
    # jsonschema silently ignores the optional format if its checker isn't installed.
    bad_date = json.loads((root / "invalid" / "bad-timestamp.json").read_text(encoding="utf-8"))
    with pytest.raises(ValidationError) as invalid:
        validator.validate(bad_date)
    assert invalid.value.validator == "format"
    return validator


class _Project(Protocol):
    def __call__(
        self, *sources: SourceObservation, now: datetime = _NOW,
    ) -> dict[str, Any]: ...


@pytest.fixture
def project(today_contract: Draft202012Validator) -> _Project:
    def validated(
        *sources: SourceObservation, now: datetime = _NOW,
    ) -> dict[str, Any]:
        document = project_today(now, _ZONE, sources)
        today_contract.validate(document)
        return document

    return validated


def _window(start: str, end: str, before: str) -> dict[str, str]:
    return {"start": start, "end": end, "before_id": before}


def test_work_window_ends_at_prep_not_buffered_leave_or_start(project: _Project) -> None:
    today = project(_SOURCE)
    timeline = today["timeline"]
    assert timeline["availability"] == "available"
    assert timeline["commitments"] == [{
        "id": "fixture-c01", "label": "Sample shift — café", "mode": "in_person",
        "timing": "known", "start_at": "2026-12-21T23:00:00Z", "end_at": "2026-12-22T04:00:00Z",
        "prep_at": "2026-12-21T21:30:00Z", "leave_at": "2026-12-21T22:12:00Z",
    }]
    assert timeline["usable_intervals"] == [
        _window("2026-12-21T09:00:00Z", "2026-12-21T21:30:00Z", "fixture-c01"),
    ]
    assert "private-synthetic-calendar-key" not in json.dumps(today)
    assert {branch: data["state"] for branch, data in today["alarm"].items()} == {
        "planned": "unknown", "phone": "unknown", "playback": "unknown",
    }


def test_verified_empty_is_not_missing_or_unattested_empty(project: _Project) -> None:
    empty = replace(_SOURCE, commitments=())
    cases = [
        ((empty,), "available"),
        ((replace(empty, covered_day=None),), "partial"),
        ((SourceObservation(empty.source_id, None, None),), "unavailable"),
        ((), "unavailable"),
    ]
    for sources, expected in cases:
        timeline = project(*sources)["timeline"]
        assert timeline["availability"] == expected
        if expected == "unavailable":
            assert timeline["observed_at"] is timeline["expires_at"] is None
        assert timeline["commitments"] == timeline["usable_intervals"] == []


def test_one_missing_source_does_not_erase_commits_or_allow_a_window(project: _Project) -> None:
    missing = SourceObservation("second-calendar", None, None)
    timeline = project(_SOURCE, missing)["timeline"]
    assert timeline["availability"] == "partial"
    assert [item["id"] for item in timeline["commitments"]] == ["fixture-c01"]
    assert timeline["usable_intervals"] == []


def test_overlap_keeps_remote_prep_and_furthest_protected_end(project: _Project) -> None:
    now = _at("2026-12-21T18:10:00Z")
    appointment = Commitment(
        "fixture-c03", _at("2026-12-21T17:20:00Z"), _at("2026-12-21T18:10:00Z"),
        mode="in_person", prep_at=_at("2026-12-21T16:50:00Z"),
        leave_at=_at("2026-12-21T17:05:00Z"),
    )
    call = Commitment(
        "fixture-c04", _at("2026-12-21T18:00:00Z"), _at("2026-12-21T18:12:00Z"),
        mode="remote", prep_at=_at("2026-12-21T17:55:00Z"),
    )
    # Same start, earlier end and later prep: this nested event must not rewind
    # the protected end or be returned before the lower ID at the same start.
    nested = replace(call, occurrence_id="fixture-c04b", end_at=_at("2026-12-21T18:05:00Z"),
                     prep_at=_at("2026-12-21T17:58:00Z"))
    lesson = Commitment(
        "fixture-c05", _at("2026-12-21T19:10:00Z"), _at("2026-12-21T20:00:00Z"),
        mode="remote", prep_at=_at("2026-12-21T19:00:00Z"),
    )
    source = replace(_SOURCE, observed_at=now, expires_at=_at("2026-12-21T18:13:00Z"),
                     commitments=(lesson, nested, call, appointment))
    timeline = project(source, now=now)["timeline"]
    assert timeline["availability"] == "available"
    assert [item["id"] for item in timeline["commitments"]] == [
        "fixture-c03", "fixture-c04", "fixture-c04b", "fixture-c05",
    ]
    assert all(
        item["timing"] == "known" and item["leave_at"] is None
        for item in timeline["commitments"][1:]
    )
    assert timeline["usable_intervals"] == [
        _window("2026-12-21T09:00:00Z", "2026-12-21T16:50:00Z", "fixture-c03"),
        _window("2026-12-21T18:12:00Z", "2026-12-21T19:00:00Z", "fixture-c05"),
    ]


def _trailing(start: str, end: str, boundary: str) -> dict[str, str]:
    return {"start": start, "end": end, "boundary": boundary}


# Catches: no trailing window at all, a window clipped to the read clock, a
# window starting at the last-*starting* (not latest-ending) commitment, or a
# producer that rewrites the existing pre-event intervals to add one.
def test_trailing_interval_follows_every_commitment_to_day_end(project: _Project) -> None:
    empty = project(replace(_SOURCE, commitments=()))["timeline"]
    assert empty["usable_intervals"] == []
    assert empty["trailing_interval"] == _trailing(
        "2026-12-21T09:00:00Z", "2026-12-22T09:00:00Z", "day_end",
    )

    # The early, long commitment ends after the later-starting shift.
    long_early = Commitment(
        "fixture-long", _at("2026-12-21T20:00:00Z"), _at("2026-12-22T05:00:00Z"),
        mode="remote", prep_at=_at("2026-12-21T19:50:00Z"),
    )
    timeline = project(replace(_SOURCE, commitments=(_SHIFT, long_early)))["timeline"]
    assert timeline["usable_intervals"] == [
        _window("2026-12-21T09:00:00Z", "2026-12-21T19:50:00Z", "fixture-long"),
    ]
    assert timeline["trailing_interval"] == _trailing(
        "2026-12-22T05:00:00Z", "2026-12-22T09:00:00Z", "day_end",
    )
    # Additive only: the pre-event answer is unchanged by the extension.
    shift_only = project(_SOURCE)["timeline"]
    assert shift_only["usable_intervals"] == [
        _window("2026-12-21T09:00:00Z", "2026-12-21T21:30:00Z", "fixture-c01"),
    ]
    assert shift_only["trailing_interval"] == _trailing(
        "2026-12-22T04:00:00Z", "2026-12-22T09:00:00Z", "day_end",
    )


# Catches: trailing time on unverified coverage, or a zero/negative window when
# a commitment runs to (or past) the end of the waking day.
def test_trailing_interval_requires_available_coverage_and_positive_length(
    project: _Project,
) -> None:
    missing = SourceObservation("second-calendar", None, None)
    assert "trailing_interval" not in project(_SOURCE, missing)["timeline"]
    assert "trailing_interval" not in project(replace(_SOURCE, covered_day=None))["timeline"]
    assert "trailing_interval" not in project()["timeline"]
    for end in (_DAY.end, _at("2026-12-22T10:00:00Z")):
        late = replace(_SHIFT, end_at=end)
        timeline = project(replace(_SOURCE, commitments=(late,)))["timeline"]
        assert timeline["availability"] == "available"
        assert "trailing_interval" not in timeline


@pytest.mark.parametrize("missing", [None, "leave", "prep"], ids=["known", "no-leave", "no-prep"])
def test_next_day_commitment_is_included_with_evidence_of_earlier_protection(
    project: _Project, missing: str | None,
) -> None:
    late = Commitment(
        "next-day", _at("2026-12-22T09:15:00Z"), _at("2026-12-22T10:15:00Z"),
        mode="in_person", prep_at=None if missing == "prep" else _at("2026-12-22T08:30:00Z"),
        leave_at=None if missing == "leave" else _at("2026-12-22T08:50:00Z"),
    )
    exact_edge = replace(late, occurrence_id="at-edge", prep_at=_DAY.end,
                         leave_at=_at("2026-12-22T09:05:00Z"))
    timeline = project(replace(_SOURCE, commitments=(exact_edge, late)))["timeline"]
    assert [item["id"] for item in timeline["commitments"]] == ["next-day"]
    (item,) = timeline["commitments"]
    assert item["start_at"] == "2026-12-22T09:15:00Z"
    assert item["end_at"] == "2026-12-22T10:15:00Z"
    if missing is not None:
        assert timeline["availability"] == "partial"
        assert item["timing"] == "unknown"
        assert item["prep_at"] is item["leave_at"] is None
        assert timeline["usable_intervals"] == []
    else:
        assert timeline["availability"] == "available"
        assert item["prep_at"] == "2026-12-22T08:30:00Z"
        assert timeline["usable_intervals"] == [
            _window("2026-12-21T09:00:00Z", "2026-12-22T08:30:00Z", "next-day"),
        ]


@pytest.mark.parametrize(("now", "start", "end", "prep", "event_start", "event_end"), [
    pytest.param(
        "2027-03-14T01:40:00-05:00", "2027-03-13T09:00:00Z", "2027-03-14T08:00:00Z",
        "2027-03-14T07:20:00Z", "2027-03-14T03:30:00-04:00", "2027-03-14T04:10:00-04:00",
        id="23-hour-spring-forward",
    ),
    pytest.param(
        "2027-11-07T01:20:00-04:00", "2027-11-06T08:00:00Z", "2027-11-07T09:00:00Z",
        "2027-11-07T06:10:00Z", "2027-11-07T01:25:00-05:00", "2027-11-07T01:45:00-05:00",
        id="25-hour-fall-back",
    ),
])
def test_nyc_day_boundaries_and_commitments_use_real_dst_instants(
    project: _Project, now: str, start: str, end: str, prep: str, event_start: str, event_end: str,
) -> None:
    # Supply local ZoneInfo datetimes (including the second 01:10 on fall-back).
    zone = ZoneInfo(_ZONE)
    observed = _at(now).astimezone(zone)
    call = Commitment(
        "dst-call", _at(event_start).astimezone(zone), _at(event_end).astimezone(zone),
        mode="remote", prep_at=_at(prep).astimezone(zone),
    )
    source = SourceObservation(
        "dst-source", observed, _at(now) + timedelta(minutes=3),
        covered_day=WakingDay(_at(start), _at(end)), commitments=(call,),
    )
    today = project(source, now=observed)
    assert today["waking_day"] == {"start": start, "end": end}
    assert today["timeline"]["usable_intervals"] == [_window(start, prep, "dst-call")]


def test_ongoing_shift_survives_rollover_but_old_coverage_does_not(project: _Project) -> None:
    shift = Commitment(
        "fixture-c07", _at("2026-12-22T07:30:00Z"), _at("2026-12-22T09:15:00Z"),
        mode="in_person", prep_at=_at("2026-12-22T06:50:00Z"),
        leave_at=_at("2026-12-22T07:05:00Z"),
    )
    now = _at("2026-12-22T08:59:59Z")
    source = replace(_SOURCE, observed_at=now, expires_at=_at("2026-12-22T09:02:00Z"),
                     commitments=(shift,))
    old = project(source, now=now)
    new = project(source, now=_DAY.end)
    assert old["expires_at"] == "2026-12-22T09:00:00Z"
    assert new["waking_day"]["start"] == "2026-12-22T09:00:00Z"
    assert old["timeline"]["availability"] == "available"
    assert new["timeline"]["availability"] == "partial"
    assert new["timeline"]["commitments"] == old["timeline"]["commitments"]
    (ongoing,) = new["timeline"]["commitments"]
    assert (ongoing["id"], ongoing["start_at"], ongoing["end_at"]) == (
        "fixture-c07", "2026-12-22T07:30:00Z", "2026-12-22T09:15:00Z",
    )


def test_freshness_is_bounded_by_evidence_and_not_renewed_on_assembly(project: _Project) -> None:
    older = replace(_SOURCE, observed_at=_at("2026-12-21T16:40:00Z"),
                    expires_at=_at("2026-12-21T17:00:00Z"))
    short = replace(_SOURCE, source_id="second-calendar", commitments=(),
                    expires_at=_at("2026-12-21T16:42:30Z"))
    before = project(older, short)
    again = project(older, short, now=_at("2026-12-21T16:42:15Z"))
    assert before["observed_at"] == "2026-12-21T16:42:00Z"
    assert again["observed_at"] == "2026-12-21T16:42:15Z"
    assert _NOW < _at(before["expires_at"]) <= _at("2026-12-21T16:45:00Z")
    assert before["timeline"]["availability"] == "available"
    assert before["timeline"]["expires_at"] == "2026-12-21T16:42:30Z"
    assert again["timeline"] == before["timeline"]

    remaining = project(older, short, now=_at("2026-12-21T16:42:30Z"))["timeline"]
    assert remaining["availability"] == "partial"
    assert [item["id"] for item in remaining["commitments"]] == ["fixture-c01"]
    assert remaining["usable_intervals"] == []
    assert remaining["observed_at"] == "2026-12-21T16:40:00Z"
    assert remaining["expires_at"] == "2026-12-21T16:43:00Z"
    assert project(older, short, now=_at("2026-12-21T16:43:00Z"))["timeline"][
        "availability"
    ] == "unavailable"


@pytest.mark.parametrize("source", [
    pytest.param(
        replace(_SOURCE, observed_at=_NOW + timedelta(seconds=1)), id="future-observation",
    ),
    pytest.param(replace(_SOURCE, commitments=(_SHIFT, _SHIFT)), id="duplicate-occurrence"),
    pytest.param(replace(_SOURCE, commitments=(replace(_SHIFT, end_at=_SHIFT.start_at),)),
                 id="nonpositive-event"),
    pytest.param(replace(_SOURCE, commitments=(replace(_SHIFT, leave_at=_SHIFT.end_at),)),
                 id="leave-after-start"),
    pytest.param(replace(_SOURCE, observed_at=_NOW.replace(tzinfo=None)), id="naive-observation"),
])
def test_projection_rejects_invalid_evidence(project: _Project, source: SourceObservation) -> None:
    with pytest.raises(ValueError):
        project(source)


class _Clock:
    def __init__(self, now: datetime = _NOW) -> None:
        self._now = now
        self._lock = Lock()

    def __call__(self) -> datetime:
        with self._lock:
            return self._now

    def set(self, now: datetime) -> None:
        with self._lock:
            self._now = now


def test_failed_validation_or_oversize_preserves_immutable_publication(
    today_contract: Draft202012Validator,
) -> None:
    reject = False

    def validate(document: dict[str, Any]) -> None:
        if reject:
            document["version"] = 2  # inject a validator rejection on a replacement
        today_contract.validate(document)
        document["timeline"]["commitments"].clear()  # validator never owns the publication

    clock = _Clock()
    store = SnapshotStore(clock, validate_document=validate)
    first = store.publish(_ZONE, (_SOURCE,))
    body = first.body
    assert isinstance(body, bytes)
    assert json.loads(body)["timeline"]["commitments"][0]["id"] == "fixture-c01"
    with pytest.raises(AttributeError):
        # Deliberately try to violate the read-only type at runtime.
        first.body = b"{}"  # type: ignore[misc]

    clock.set(_at("2026-12-21T16:42:10Z"))
    reject = True
    with pytest.raises(ValidationError):
        store.publish(_ZONE, (replace(_SOURCE, commitments=()),))
    assert store.read() == first
    assert first.body == body

    reject = False
    crowded = replace(_SOURCE, commitments=tuple(
        replace(_SHIFT, occurrence_id=f"fixture-shift-{i}") for i in range(400)
    ))
    with pytest.raises(ValueError):
        store.publish(_ZONE, (crowded,))
    assert store.read() == first
    assert first.body == body


def test_publication_that_expires_during_validation_is_not_readable(
    today_contract: Draft202012Validator,
) -> None:
    now = _at("2026-12-22T08:59:59Z")
    clock = _Clock(now)

    def validate(document: dict[str, object]) -> None:
        today_contract.validate(document)
        clock.set(_DAY.end)  # rollover while the candidate is in flight

    store = SnapshotStore(clock, validate_document=validate)
    with pytest.raises(ValueError):
        store.publish(_ZONE, ())
    assert store.read() is None
    clock.set(now)  # even after a clock correction, the rejected bytes never appear
    assert store.read() is None


@pytest.fixture
def socket_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        pytest.skip("Today Unix listener requires Linux procfs")
    directory = tmp_path_factory.mktemp("today")
    directory.chmod(0o700)
    return directory / "today.sock"


def _request(path: Path, request: bytes = _GET) -> tuple[int, dict[bytes, bytes], bytes]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        client.sendall(request)
        with client.makefile("rb") as wire:
            response = wire.read(70_000)  # must close the connection after one response
    head, separator, body = response.partition(b"\r\n\r\n")
    assert separator
    status, *lines = head.split(b"\r\n")
    protocol, code, _ = status.split(b" ", 2)
    assert protocol in {b"HTTP/1.0", b"HTTP/1.1"}
    headers: dict[bytes, bytes] = {}
    for line in lines:
        key, value = line.split(b":", 1)
        assert key.lower() not in headers
        headers[key.lower()] = value.strip()
    assert headers[b"content-type"].split(b";", 1)[0] == b"application/json"
    assert headers[b"cache-control"] == b"no-store"
    assert int(headers[b"content-length"]) == len(body) <= 65_536
    return int(code), headers, body


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document = dict(pairs)
    assert len(document) == len(pairs), "duplicate JSON members on the wire"
    return document


def _assert_error(result: tuple[int, dict[bytes, bytes], bytes], code: int) -> None:
    status, headers, body = result
    assert status == code
    assert json.loads(body.decode("utf-8"), object_pairs_hook=_json_object) == {
        "version": 1, "error": "unavailable",
    }
    if code == 405:
        assert headers[b"allow"] == b"GET"


def test_unix_http_statuses_permissions_and_no_upstream_actions(
    socket_path: Path, today_contract: Draft202012Validator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock()
    store = SnapshotStore(clock, validate_document=today_contract.validate)
    attempts: list[str] = []

    def forbidden(name: str) -> Callable[..., None]:
        def fail(*args: object, **kwargs: object) -> None:
            attempts.append(name)
            raise AssertionError(f"Today HTTP attempted {name}")
        return fail

    for name in (
        "calendar_client.CalendarClient.fetch_events", "planner.plan_event", "routing.plan_route",
        "alarm_daemon.fetch_states", "ha_client.call_service", "ha_client.push_tomorrow_alarm",
        "notify.HomeAssistantAlarmNotifier.send", "notify.TelegramNotifier.send",
        "notify.StdoutNotifier.send",
    ):
        monkeypatch.setattr(f"commutecompass.{name}", forbidden(name))

    # Keep the test offline even if a future GET bypasses these entry points.
    monkeypatch.setattr(socket, "getaddrinfo", forbidden("DNS resolution"))
    monkeypatch.setattr(socket, "create_connection", forbidden("IP connection"))

    with TodayServer(socket_path, store):
        info = socket_path.stat()
        assert stat.S_ISSOCK(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o600 and info.st_uid == os.geteuid()
        _assert_error(_request(socket_path), 503)
        unavailable = store.publish(_ZONE, (SourceObservation("missing", None, None),))
        status, _, body = _request(socket_path)
        assert (status, body) == (200, unavailable.body)
        assert json.loads(body)["timeline"]["availability"] == "unavailable"

        clock.set(_NOW + timedelta(seconds=1))
        live = store.publish(_ZONE, (_SOURCE,))
        monkeypatch.setattr(store, "publish", forbidden("publish-on-read"))
        status, _, body = _request(socket_path)
        assert (status, body) == (200, live.body)
        today_contract.validate(json.loads(body.decode("utf-8"), object_pairs_hook=_json_object))
        for request, expected in (
            (_GET.replace(b"/v1/today", b"/v1/other"), 404),
            (_GET.replace(b"GET", b"POST"), 405),
            (_GET.replace(b"/v1/today", b"/v1/today?extra=1"), 400),
            (_GET[:-2] + b"Content-Length: 1\r\n\r\n", 400),
            (b"GET /v1/today HTTP/1.1\r\n\r\n", 400),
        ):
            _assert_error(_request(socket_path, request), expected)
    assert not socket_path.exists()
    assert socket_path.parent.is_dir()
    restarted = SnapshotStore(clock, validate_document=today_contract.validate)
    with TodayServer(socket_path, restarted):
        _assert_error(_request(socket_path), 503)
    assert attempts == []


def test_unix_reader_does_not_extend_branch_or_root_expiry(
    socket_path: Path, today_contract: Draft202012Validator,
) -> None:
    clock = _Clock()
    store = SnapshotStore(clock, validate_document=today_contract.validate)
    before = store.publish(_ZONE, (replace(_SOURCE, expires_at=_at("2026-12-21T16:43:00Z")),))
    with TodayServer(socket_path, store):
        # Branch expiry is independent: keep serving the same root, with its
        # original branch deadline, until the exclusive root deadline.
        clock.set(_at("2026-12-21T16:43:00Z"))
        status, _, body = _request(socket_path)
        assert (status, body) == (200, before.body)
        assert json.loads(body)["timeline"]["expires_at"] == "2026-12-21T16:43:00Z"
        expiry = _at(json.loads(body)["expires_at"])
        assert expiry <= _at("2026-12-21T16:45:00Z")
        clock.set(expiry - timedelta(microseconds=1))
        status, _, body = _request(socket_path)
        assert (status, body) == (200, before.body)
        clock.set(expiry)
        _assert_error(_request(socket_path), 503)
        clock.set(_NOW - timedelta(microseconds=1))
        _assert_error(_request(socket_path), 503)


def test_unix_listener_refuses_broad_parent_and_preserves_existing_entry(
    socket_path: Path, today_contract: Draft202012Validator,
) -> None:
    store = SnapshotStore(_Clock(), validate_document=today_contract.validate)
    socket_path.parent.chmod(0o750)
    with pytest.raises(PermissionError), TodayServer(socket_path, store):
        pytest.fail("listened in a non-private directory")
    assert not socket_path.exists()

    socket_path.parent.chmod(0o700)
    socket_path.write_text("do not replace", encoding="utf-8")
    with pytest.raises(FileExistsError), TodayServer(socket_path, store):
        pytest.fail("replaced an existing entry")
    assert socket_path.read_text(encoding="utf-8") == "do not replace"


def test_unix_listener_reader_group_matching_egid_starts_when_chown_denied(
    socket_path: Path, today_contract: Draft202012Validator, monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A hardened unit may forbid chown entirely; when the socket is already
    # created with the reader group (effective gid), startup must not need it.
    reader_gid = os.getegid()
    os.chown(socket_path.parent, -1, reader_gid)
    socket_path.parent.chmod(0o710)

    def denied(*args: object, **kwargs: object) -> None:
        raise PermissionError(1, "Operation not permitted")

    for name in ("chown", "fchown", "lchown"):
        monkeypatch.setattr(os, name, denied)

    store = SnapshotStore(_Clock(), validate_document=today_contract.validate)
    with TodayServer(socket_path, store, reader_gid=reader_gid):
        info = socket_path.stat()
        assert stat.S_ISSOCK(info.st_mode)
        assert stat.S_IMODE(info.st_mode) == 0o660
        assert (info.st_uid, info.st_gid) == (os.geteuid(), reader_gid)
        _assert_error(_request(socket_path), 503)
    assert not socket_path.exists()


def test_concurrent_unix_reads_keep_previous_bytes_until_validation_finishes(
    socket_path: Path, today_contract: Draft202012Validator,
) -> None:
    clock = _Clock()
    entered = Event()
    release = Event()
    next_time = _at("2026-12-21T16:43:00Z")

    def validate(document: dict[str, object]) -> None:
        if _at(str(document["observed_at"])) == next_time:
            entered.set()
            assert release.wait(10), "test did not release the candidate publication"
        today_contract.validate(document)

    store = SnapshotStore(clock, validate_document=validate)
    old = store.publish(_ZONE, (_SOURCE,))
    clock.set(next_time)
    new_source = replace(
        _SOURCE, observed_at=next_time, expires_at=_at("2026-12-21T16:46:00Z"), commitments=(),
    )
    readers = Barrier(3, timeout=3)

    def read_together() -> tuple[int, dict[bytes, bytes], bytes]:
        readers.wait()
        return _request(socket_path)

    with TodayServer(socket_path, store), ThreadPoolExecutor(max_workers=4) as pool:
        pending = pool.submit(store.publish, _ZONE, (new_source,))
        try:
            assert entered.wait(3), "publisher did not reach validation"
            reads = [pool.submit(read_together) for _ in range(3)]
            for read in reads:
                status, _, body = read.result(timeout=4)
                assert (status, body) == (200, old.body)
        finally:
            release.set()
        new = pending.result(timeout=3)
        status, _, body = _request(socket_path)
        assert (status, body) == (200, new.body)
        assert json.loads(old.body)["timeline"]["commitments"][0]["id"] == "fixture-c01"
        assert json.loads(body)["timeline"]["commitments"] == []
