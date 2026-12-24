"""Private event details: collection, worker handoff and GET /v1/events/<id>.

Synthetic upstream responses only.
"""

from __future__ import annotations

import io
import json
import logging
import pickle
import re
import socket
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from importlib.resources import files
from pathlib import Path
from time import process_time
from typing import Any

import httpx
import pytest
from jsonschema import Draft202012Validator

from commutecompass.config import CalendarSpec, Config
from commutecompass.models import Event
from commutecompass.store import Store
from commutecompass.today import (
    AlarmEvidence,
    SnapshotStore,
    SourceObservation,
    TodayServer,
    WakingDay,
)
from commutecompass.today import service as today_service
from commutecompass.today.calendar import commitment_id, observe_calendar
from commutecompass.today.details import (
    CollectedDetails,
    DetailCollector,
    EventDetails,
    Guest,
)
from commutecompass.today.schema import document_validator
from commutecompass.travel import set_travel

_at = datetime.fromisoformat
_NOW = _at("2026-12-21T16:42:00Z")
_DAY = WakingDay(_at("2026-12-21T09:00:00Z"), _at("2026-12-22T09:00:00Z"))
_OWN = CalendarSpec(id="Owner@example.com", name="Own")
_TEAM = CalendarSpec(id="team@example.com", name="SENTINEL Team")
_LINK = "https://www.google.com/calendar/event?eid=U0VOVElORUw"
_PRIVATE = ("SENTINEL", "sentinel-guest", "U0VOVElORUw", "owner@example.com")
_ABSENT = "0" * 64


def _row(identity: str = "shift", **extra: object) -> dict[str, Any]:
    return {
        "id": identity, "status": "confirmed", "summary": "Shift",
        "start": {"dateTime": "2026-12-21T19:00:00Z"}, "end": {"dateTime": "2026-12-21T20:00:00Z"},
        **extra,
    }


def _event_id(calendar: CalendarSpec, identity: str = "shift") -> str:
    return commitment_id(Event(
        id=identity, calendar_id=calendar.id, calendar_name="", title="", start=_NOW, end=_NOW,
    ))


@pytest.fixture
def socket_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        pytest.skip("Today Unix listener requires Linux procfs")
    directory = tmp_path_factory.mktemp("today-details")
    directory.chmod(0o700)
    return directory / "today.sock"


def _request(path: Path, target: str, method: str = "GET") -> tuple[int, bytes]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        client.sendall(f"{method} {target} HTTP/1.1\r\nHost: localhost\r\n\r\n".encode())
        with client.makefile("rb") as wire:
            head, _, body = wire.read(70_000).partition(b"\r\n\r\n")
    status = int(head.split(b" ", 2)[1])
    if status != 200:
        assert body == b'{"version":1,"error":"unavailable"}'
    return status, body


def _validate(document: object) -> None:
    schema = json.loads(files("commutecompass.today").joinpath("event.schema.json").read_bytes())
    Draft202012Validator.check_schema(schema)
    Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER).validate(document)


@pytest.fixture
def config(tmp_path: Path) -> Config:
    (tmp_path / "venues.yaml").write_text("[]")
    (tmp_path / "oauth.json").write_text(json.dumps({
        "refresh_token": "synthetic", "client_id": "synthetic", "client_secret": "synthetic",
    }))
    Store(tmp_path / "planner.db").init_schema()
    return Config.model_validate({
        "origin": {"address": "Synthetic origin", "lat": 0, "lon": 0},
        "calendars": [_OWN, _TEAM], "prep": {}, "scheduling": {},
        "paths": {"db_path": str(tmp_path / "planner.db"),
                  "venues_file": str(tmp_path / "venues.yaml"),
                  "oauth_token_path": str(tmp_path / "oauth.json")},
        "opencode_go": {"endpoint": "http://example.invalid"},
        "mta": {"subway_alerts_url": "", "lirr_alerts_url": "", "bus_alerts_url": ""},
    })


# Catches: details lost in the worker handoff or while traveling, private fields
# reaching another endpoint, log, error or repr, the user listed as their own
# guest through a shared calendar, and details outliving a travel change.
@pytest.mark.parametrize("traveling", [False, True], ids=["home", "traveling"])
def test_details_are_served_only_by_id_and_only_for_the_current_context(
    config: Config, socket_path: Path, monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture, capfd: pytest.CaptureFixture[str], traveling: bool,
) -> None:
    caplog.set_level(logging.DEBUG)
    if traveling:
        set_travel(config, "America/Chicago")
    secret = "https://example.zoom.us/j/1?pwd=SECRET"
    row = _row(location=f"SENTINEL Room, {secret}", htmlLink=_LINK, attendees=[
        {"email": "owner@example.com", "displayName": "SENTINEL Self"},
        {"email": "sentinel-guest@example.com", "displayName": "SENTINEL Guest",
         "responseStatus": "accepted"},
    ], recurringEventId="SENTINELseries", description=f"<b>SENTINEL</b> notes<br>{secret}")

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        items = [row] if "team" in request.url.path else []
        return httpx.Response(200, json={"accessRole": "owner", "items": items})

    client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
        transport=httpx.MockTransport(upstream), **kwargs,
    ))
    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    context = today_service.travel_context(config)
    collected = today_service.collect(config, {}, context)
    result = today_service._read_worker_result(io.BytesIO(today_service._worker_payload(collected)))
    store = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(),
        read_context=lambda: today_service.travel_context(config),
    )
    target = f"/v1/events/{_event_id(_TEAM)}"
    with TodayServer(socket_path, store):
        assert _request(socket_path, target)[0] == 503
        store.publish(context.timezone, result.sources, context=context, details=result.details)
        _, today = _request(socket_path, "/v1/today")
        _, plan = _request(socket_path, "/v1/plan")
        for body in (today, plan):  # A consumer finds the ID here.
            assert [item["id"] for item in _commitments(body)] == [_event_id(_TEAM)]
        status, body = _request(socket_path, target)
        assert status == 200
        document = json.loads(body)
        _validate(document)
        assert b"SECRET" not in body and b"SENTINELseries" not in body
        series_id = document.pop("series_id")
        assert re.fullmatch("[0-9a-f]{64}", series_id) and series_id != _event_id(_TEAM)
        assert document == {
            "version": 1, "source": "commutecompass", "id": _event_id(_TEAM),
            "observed_at": "2026-12-21T16:42:00Z", "expires_at": "2026-12-21T16:45:00Z",
            "location": "SENTINEL Room", "calendar_link": _LINK,
            "guests": [{"email": "sentinel-guest@example.com", "name": "SENTINEL Guest",
                        "response_status": "accepted"}],
            "calendar_name": "SENTINEL Team", "description": "SENTINEL notes",
        }
        assert _request(socket_path, target, "POST")[0] == 405
        assert _request(socket_path, f"/v1/events/{_ABSENT}")[0] == 404
        for malformed in ("", "0" * 63, "0" * 65, "A" * 64, _ABSENT + "/"):
            assert _request(socket_path, f"/v1/events/{malformed}")[0] == 404
        # No other read or publication happens between the change and this one.
        set_travel(config, "America/Los_Angeles")
        assert _request(socket_path, target)[0] == 503
    assert result.details is not None
    output = capfd.readouterr()
    exposed = "\n".join((
        today.decode(), plan.decode(), caplog.text, output.out, output.err,
        repr(result), repr(result.details.events), repr(result.details.events[0].guests),
    ))
    for private in (*_PRIVATE, "SECRET", series_id):
        assert private not in exposed


def _commitments(body: bytes) -> list[dict[str, Any]]:
    document = json.loads(body)
    found: list[dict[str, Any]] = document.get("timeline", document)["commitments"]
    return found


def _observe(
    details: DetailCollector, fetch: Callable[[str | None], object], *,
    calendar: CalendarSpec = _OWN, at: datetime = _NOW, lead: timedelta | None = timedelta(),
) -> SourceObservation:
    return observe_calendar(
        calendar, _DAY, lead, fetch_page=lambda _start, _end, token: fetch(token),
        plan=lambda _: None, clock=lambda: at, details=details,
    )


# Catches: claiming an event does not exist when some calendar data was missed,
# or never being able to say so because timing or a prep lead is unknown.
@pytest.mark.parametrize(("fault", "unknown", "known"), [
    ("none", 404, 200), ("no-prep-lead", 404, 200), ("malformed-item", 503, 200),
    ("next-page", 503, 200), ("bad-token", 503, 200), ("duplicate", 503, 503),
    ("whole-calendar", 503, 503), ("no-details", 503, 503),
])
def test_unknown_id_is_404_only_after_a_full_read(
    socket_path: Path, fault: str, unknown: int, known: int,
) -> None:
    def fetch(token: str | None) -> object:
        if fault == "whole-calendar" or token is not None:
            raise OSError("synthetic outage")
        items = [_row()] + {
            "malformed-item": [{"id": "broken"}], "duplicate": [_row()],
        }.get(fault, [])
        page: dict[str, object] = {"items": items}
        if fault in {"next-page", "bad-token"}:
            page["nextPageToken"] = "second" if fault == "next-page" else 7
        return page

    collector = DetailCollector()
    # The other calendar is complete, so it must not mask the fault.
    sources = [
        _observe(collector, fetch, lead=None if fault == "no-prep-lead" else timedelta()),
        _observe(collector, lambda _: {"items": []}, calendar=_TEAM),
    ]
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    store.publish(today_service.ZONE, sources,
                  details=None if fault == "no-details" else collector.finish())
    with TodayServer(socket_path, store):
        assert _request(socket_path, f"/v1/events/{_ABSENT}")[0] == unknown
        assert _request(socket_path, f"/v1/events/{_event_id(_OWN)}")[0] == known


# Catches: serving details to the end of a newer envelope instead of to their
# own expiry, or an expired calendar still proving that an event is unknown.
def test_details_expire_with_their_own_calendar(socket_path: Path) -> None:
    now = _NOW
    collector = DetailCollector()
    sources = [
        _observe(collector, lambda _: {"items": [_row()]}, at=_NOW - timedelta(minutes=2)),
        _observe(collector, lambda _: {"items": [_row()]}, calendar=_TEAM),
    ]
    store = SnapshotStore(lambda: now, validate_document=document_validator())
    store.publish(today_service.ZONE, sources, details=collector.finish())
    older, newer = (f"/v1/events/{_event_id(calendar)}" for calendar in (_OWN, _TEAM))
    with TodayServer(socket_path, store):
        now = _at("2026-12-21T16:42:59Z")
        status, body = _request(socket_path, older)
        assert (status, json.loads(body)["expires_at"]) == (200, "2026-12-21T16:43:00Z")
        assert _request(socket_path, f"/v1/events/{_ABSENT}")[0] == 404
        now = _at("2026-12-21T16:43:00Z")
        assert [_request(socket_path, target)[0] for target in (older, newer)] == [503, 200]
        assert _request(socket_path, f"/v1/events/{_ABSENT}")[0] == 503
        now = _at("2026-12-21T16:45:00Z")
        assert _request(socket_path, newer)[0] == 503


def _document(row: dict[str, Any]) -> dict[str, Any]:
    collector = DetailCollector()
    sources = [
        _observe(collector, lambda _: {"accessRole": "reader", "items": [row]}, calendar=_TEAM),
        # Read last: ownership must apply to events collected before it was known.
        _observe(collector, lambda _: {"accessRole": "owner", "items": []}),
    ]
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    store.publish(today_service.ZONE, sources, details=collector.finish())
    body = store.read_event(_event_id(_TEAM))
    assert body is not None
    document: dict[str, Any] = json.loads(body)
    _validate(document)
    return document


# Catches: listing the user, a room or a calendar as a person, or dropping a
# colleague because their address is a calendar the user can merely read.
def test_guests_are_other_people_only() -> None:
    document = _document(_row(attendees=[
        {"email": "alias@example.com", "self": True},
        {"email": "OWNER@example.com"},
        {"email": "room@example.com", "resource": True},
        {"email": "synthetic@resource.calendar.google.com"},
        {"email": "synthetic@group.calendar.google.com"},
        {"displayName": "No address"}, {"email": "not an address"}, "not a guest",
        {"email": "team@example.com", "displayName": " Team\n\tLead ", "responseStatus": "declined"},
        {"email": "guest@example.com", "responseStatus": "invented"},
    ]))
    assert document["guests"] == [
        {"email": "team@example.com", "name": "Team Lead", "response_status": "declined"},
        {"email": "guest@example.com", "name": None, "response_status": None},
    ]


# Catches: listing the user when their calendar is configured by the alias
# "primary", or taking a colleague's shared calendar to be the user's own.
@pytest.mark.parametrize("own_row", [
    {"attendees": [{"email": "Owner@example.com", "self": True}]},
    {"creator": {"email": "owner@example.com", "self": True}},
    {"organizer": {"email": "owner@example.com", "self": True}},
], ids=["attendee", "creator", "organizer"])
def test_own_address_is_learned_only_from_owned_calendars(own_row: dict[str, Any]) -> None:
    collector = DetailCollector()
    shared = _row(attendees=[{"email": "owner@example.com"}, {"email": "colleague@example.com"}])
    theirs = _row("theirs", creator={"email": "colleague@example.com", "self": True})
    _observe(collector, lambda _: {"accessRole": "reader", "items": [shared, theirs]}, calendar=_TEAM)
    _observe(collector, lambda _: {"accessRole": "owner", "items": [_row("own", **own_row)]},
             calendar=CalendarSpec(id="primary", name="Primary"))
    details = collector.finish()
    assert details is not None
    guests = {item.occurrence_id: [guest.email for guest in item.guests] for item in details.events}
    assert guests[_event_id(_TEAM)] == ["colleague@example.com"]


# Catches: serving a guest list that may name the user because the calendar that
# identifies them was not read, or that failure costing the healthy calendar.
def test_unread_calendar_withholds_all_details_but_not_the_schedule(socket_path: Path) -> None:
    def outage(_token: str | None) -> object:
        raise OSError("synthetic outage")

    collector = DetailCollector()
    sources = [
        _observe(collector, lambda _: {"items": [_row()]}, calendar=_TEAM),
        _observe(collector, outage),
    ]
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    store.publish(today_service.ZONE, sources, details=collector.finish())
    with TodayServer(socket_path, store):
        for identity in (_event_id(_TEAM), _ABSENT):
            assert _request(socket_path, f"/v1/events/{identity}")[0] == 503
        for target in ("/v1/today", "/v1/plan"):
            status, body = _request(socket_path, target)
            assert status == 200
            assert [item["id"] for item in _commitments(body)] == [_event_id(_TEAM)]


# Catches: unbounded output, or the user's own row using up one of the 50 places.
def test_guests_and_text_are_bounded() -> None:
    people = [f"guest{number}@example.com" for number in range(60)]
    document = _document(_row(location="é" * 5_000, attendees=[
        {"email": email, "displayName": "n" * 500} for email in ("owner@example.com", *people)
    ]))
    assert [guest["email"] for guest in document["guests"]] == people[:50]
    assert document["location"] == "é" * 1_000


@pytest.mark.parametrize(("link", "kept"), [
    (_LINK, True),
    ("https://calendar.google.com/calendar/u/0/event?eid=abc&ctz=America/New_York", True),
    ("http://www.google.com/calendar/event?eid=abc", False),
    ("https://www.google.com.example.com/calendar/event?eid=abc", False),
    ("https://www.google.com@example.com/calendar/event?eid=abc", False),
    ("https://www.google.com/url?q=https://example.com/calendar/event?eid=abc", False),
    ("https://www.google.com/calendar/../event?eid=abc", False),
    ("https://www.google.com/calendar/event?eid=abc\n", False),
    ("https://www.google.com/calendar/event?eid=" + "a" * 3_000, False),
    ("javascript:alert(1)", False), (7, False), (None, False),
])
def test_only_google_calendar_event_links_survive(link: object, kept: bool) -> None:
    assert _document(_row(htmlLink=link))["calendar_link"] == (link if kept else None)


def _collected(collector: DetailCollector) -> dict[str, EventDetails]:
    details = collector.finish()
    assert details is not None
    return {item.occurrence_id: item for item in details.events}


# Catches: an ID that changes with a session's time or text, that links two
# calendars, or that a consumer could mistake for an occurrence.
def test_series_id_identifies_one_series_on_one_calendar() -> None:
    rows = [
        _row("series_1", recurringEventId="series"),
        _row("series_2", recurringEventId="series", summary="Edited", location="Elsewhere",
             start={"dateTime": "2026-12-21T21:15:00Z"}, end={"dateTime": "2026-12-21T23:00:00Z"}),
        _row("other_1", recurringEventId="other"), _row("series"),
    ]
    collector = DetailCollector()
    for calendar in (_OWN, _TEAM):
        _observe(collector, lambda _: {"items": rows}, calendar=calendar)
    found = _collected(collector)
    own, moved, other, one_off = (found[_event_id(_OWN, row["id"])].series_id for row in rows)
    team = found[_event_id(_TEAM, "series_1")].series_id
    assert own == moved is not None
    assert one_off is None  # Even though its own ID equals the series' ID.
    assert len({own, other, team}) == 3
    assert not {own, other, team} & set(found)


@pytest.mark.parametrize(("name", "expected"), [
    (" \n ", None), ("Sample\r\n\tCalendar ", "Sample Calendar"), ("n" * 150, "n" * 100),
])
def test_calendar_name_is_one_bounded_line(name: str, expected: str | None) -> None:
    collector = DetailCollector()
    calendar = CalendarSpec(id="team@example.com", name=name)
    _observe(collector, lambda _: {"items": [_row()]}, calendar=calendar)
    assert _collected(collector)[_event_id(calendar)].calendar_name == expected


# Catches: cutting before cleaning, which can separate a secret from the label
# or link that marks it, or leave the first half of one.
@pytest.mark.parametrize("limit", [1_000, 2_000], ids=["location", "description"])
@pytest.mark.parametrize("secret", [
    "Passcode: SENTINEL", "Passcode:\nSENTINEL", "https://example.zoom.us/j/SENTINEL",
    '<a href="https://example.zoom.us/j/SENTINEL">SENTINEL</a>',
])
def test_a_secret_across_a_length_limit_leaves_nothing_behind(limit: int, secret: str) -> None:
    filler = "sample words\n" * 2_000
    for start in range(limit - len(secret) - 2, limit + 2):
        lead = filler[:start - 1] + "\n"
        value = f"{lead}{secret}\n{filler[:2_600]}"  # Fills the space the secret leaves.
        document = _document(_row(description=value, location=value))
        for field, maximum in (("description", 2_000), ("location", 1_000)):
            text = document[field]
            assert maximum - 20 < len(text) <= maximum
            assert set(text.split()) <= {"sample", "words", *_prefixes("sample"), *_prefixes("words")}


# The same at the input limit. Everything before it is itself removed, so that
# whatever the cut leaves would be inside the shorter output.
@pytest.mark.parametrize("secret", ["Passcode: SENTINEL", "https://example.zoom.us/j/SENTINEL"])
def test_a_secret_across_the_input_limit_leaves_nothing_behind(secret: str) -> None:
    link = "https://example.zoom.us/j/1\n"
    for start in range(20_000 - len(secret) - 1, 20_001):
        lead = (link * 1_000)[:start - 1 - start % len(link)]
        lead = lead[:lead.rindex("\n") + 1]
        lead += "https://example.zoom.us/j/" + "1" * (start - len(lead) - 27) + "\n"
        assert len(lead) == start
        document = _document(_row(description=f"{lead}{secret}\nEnd", location=f"{lead}{secret}\nEnd"))
        assert document["description"] is document["location"] is None


def _prefixes(word: str) -> list[str]:
    return [word[:end] for end in range(1, len(word))]


# Catches: the served, cleaned location replacing the one planning resolves.
def test_planning_receives_the_original_location() -> None:
    raw = "https://example.zoom.us/j/1, 200 Example St"
    planned: list[str | None] = []
    collector = DetailCollector()
    observe_calendar(
        _OWN, _DAY, timedelta(), fetch_page=lambda *_: {"items": [_row(location=raw)]},
        plan=lambda event: planned.append(event.location_raw), clock=lambda: _NOW, details=collector,
    )
    assert planned == [raw]
    assert _collected(collector)[_event_id(_OWN)].location == "200 Example St"


# Catches: unbounded cleaning work, or running out costing more than the text.
def test_text_beyond_the_cleaning_budget_is_null_but_the_event_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("commutecompass.today.details.MAX_CLEANED_CHARS", 100)
    rows = [_row(str(number), location="l" * 20, description="d" * 40, htmlLink=_LINK)
            for number in range(3)]
    collector = DetailCollector()
    source = _observe(collector, lambda _: {"items": rows})
    found = _collected(collector)
    events = [found[_event_id(_OWN, str(number))] for number in range(3)]
    assert [(item.location, item.description) for item in events] == [
        ("l" * 20, "d" * 40), ("l" * 20, None), (None, None),
    ]
    assert all(item.calendar_link == _LINK for item in events)
    assert len(source.commitments) == 3


# Catches: a budget counted in characters that grow when normalized (U+FDFA
# becomes 18). The worker is killed after 25 s, which loses the whole schedule.
def test_a_full_budget_of_expanding_text_leaves_time_for_the_schedule() -> None:
    collector = DetailCollector()
    rows = [_row(str(number), description="\ufdfa" * 8_192) for number in range(25)]
    started = process_time()
    for number in range(10):  # 2,048,000 characters, checked in steps to fail early.
        calendar = CalendarSpec(id=f"calendar{number}@example.com", name="Sample")
        assert len(_observe(collector, lambda _: {"items": rows}, calendar=calendar).commitments) == 25
        assert process_time() - started < today_service.COLLECT_TIMEOUT / 2


# Catches: a cleaner bug failing the whole collection, or quoting private text.
def test_a_cleaning_failure_only_loses_that_text(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
) -> None:
    def fail(value: str) -> str:
        raise RuntimeError(value)

    monkeypatch.setattr("commutecompass.today.details.clean_description", fail)
    monkeypatch.setattr("commutecompass.today.details.clean_location", fail)
    document = _document(_row(description="SENTINEL", location="SENTINEL", htmlLink=_LINK))
    assert document["description"] is document["location"] is None
    assert document["calendar_link"] == _LINK
    assert "SENTINEL" not in caplog.text


# Catches: descriptions costing guests and locations, or being dropped entirely
# when shortening them is enough.
@pytest.mark.parametrize(("location_chars", "kept"), [(1_000, 500), (4_800, 0)],
                         ids=["shortened", "dropped"])
def test_oversized_worker_result_gives_up_descriptions_first(location_chars: int, kept: int) -> None:
    events = tuple(EventDetails(
        f"{number:064x}", _NOW, _NOW, f"{number:04}" + "l" * (location_chars - 4), None,
        (Guest(f"guest{number}@example.com"),), description=f"{number:04}" + "é" * 1_996,
    ) for number in range(400))
    result = today_service.Collection((), AlarmEvidence(), details=CollectedDetails(events, True))
    assert len(pickle.dumps(result)) > today_service._MAX_RESULT  # The case is real.
    handed_off = today_service._read_worker_result(io.BytesIO(today_service._worker_payload(result)))
    assert handed_off.details is not None and handed_off.details.complete
    assert handed_off.details.events == tuple(
        replace(item, description=(item.description or "")[:kept] or None) for item in events
    )


# Catches: large optional details costing Today its whole timeline.
def test_oversized_details_are_dropped_before_the_timeline() -> None:
    sources = (_observe(DetailCollector(), lambda _: {"items": [_row()]}),)
    guests = tuple(Guest(f"guest{number}@example.com", "n" * 100) for number in range(50))
    details = CollectedDetails(tuple(
        EventDetails(f"{number:064x}", _NOW, _NOW, f"{number}" + "x" * 1_000, None, tuple(
            Guest(f"{number}-{guest.email}", f"{number}-{guest.name}") for guest in guests
        )) for number in range(400)
    ), True)
    result = today_service.Collection(sources, AlarmEvidence(), details=details)
    assert len(pickle.dumps(result)) > today_service._MAX_RESULT  # The case is real.
    handed_off = today_service._read_worker_result(io.BytesIO(today_service._worker_payload(result)))
    assert handed_off.details is None
    assert handed_off.sources == sources


# Catches: allowing the whole details module when its three records were added.
def test_worker_result_still_rejects_other_detail_types() -> None:
    for value in (DetailCollector, SnapshotStore):
        with pytest.raises(ValueError):
            today_service._read_worker_result(io.BytesIO(pickle.dumps(value)))
