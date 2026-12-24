"""Today coverage and evidence handoff with synthetic upstream responses only."""

from __future__ import annotations

import io
import json
import pickle
import unicodedata
from argparse import Namespace
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from subprocess import TimeoutExpired
from threading import Event as ThreadEvent
from typing import Any, BinaryIO, Self

import httpx
import pytest

from commutecompass.config import (
    AlarmConfig,
    CalendarSpec,
    Config,
    MtaConfig,
    OpencodeGoConfig,
    Origin,
    PathsConfig,
    PrepConfig,
    SchedulingConfig,
)
from commutecompass.models import Event, PingEntry, Plan, ResolvedLocation, Route, TransitLeg
from commutecompass.store import Store
from commutecompass.today import (
    AlarmEvidence,
    Commitment,
    PlannedObservation,
    SnapshotStore,
    SourceObservation,
    WakingDay,
    waking_day,
    weather_fetch,
)
from commutecompass.today import service as today_service
from commutecompass.today.calendar import Timing, commitment_id, observe_calendar
from commutecompass.today.schema import document_validator
from commutecompass.today.weather import WeatherPolicy, parse_forecast

_at = datetime.fromisoformat
_NOW = _at("2026-12-21T16:42:00Z")
_DAY = WakingDay(_at("2026-12-21T09:00:00Z"), _at("2026-12-22T09:00:00Z"))
_CAL = CalendarSpec(id="example-calendar-source", name="Synthetic calendar title")
_LEAD = timedelta(hours=2)


def _event_row(identity: str, start: str, end: str, **extra: object) -> dict[str, Any]:
    return {
        "id": identity, "start": {"dateTime": start}, "end": {"dateTime": end},
        "summary": "Synthetic provider title", "description": "Synthetic provider description",
        **extra,
    }


@pytest.mark.parametrize("fault", [
    "no-attestation", "first-page-failure", "next-page-failure", "token-cycle", "malformed-item",
    "missing-first-page-items", "missing-next-page-items", "duplicate-occurrence",
    "stale-timing", "lead-exceeded",
])
def test_untrusted_calendar_coverage_cannot_produce_usable_windows(fault: str) -> None:
    event = _event_row("test-event", "2026-12-21T17:00:00Z", "2026-12-21T18:00:00Z")
    tokens: list[str | None] = []

    def page(start: datetime, end: datetime, token: str | None) -> object:
        tokens.append(token)
        if fault == "first-page-failure" or (fault == "next-page-failure" and token):
            raise OSError("synthetic provider outage")
        if token is None:
            if fault == "missing-first-page-items":
                return {"kind": "calendar#events"}
            return {"items": [event], "nextPageToken": "second"}
        if fault == "missing-next-page-items":
            return {"kind": "calendar#events"}
        if fault == "token-cycle":
            return {"items": [], "nextPageToken": "second"}
        if fault == "malformed-item":
            return {"items": [{**event, "start": {"dateTime": "2026-12-21T19:00:00"}}]}
        if fault == "duplicate-occurrence":
            return {"items": [event]}
        return {"items": []}

    def plan(event: Event) -> Timing:
        prep = _at("2026-12-21T14:59:00Z" if fault == "lead-exceeded" else "2026-12-21T16:50:00Z")
        observed = _at("2026-12-21T16:39:00Z") if fault == "stale-timing" else _NOW
        return Timing(observed, observed + timedelta(minutes=3), Commitment(
            commitment_id(event), event.start, event.end, mode="remote", prep_at=prep,
        ))

    source = observe_calendar(
        _CAL, _DAY, None if fault == "no-attestation" else _LEAD,
        fetch_page=page, plan=plan, clock=lambda: _NOW,
    )
    no_valid_page = fault in {"first-page-failure", "missing-first-page-items"}
    assert tokens == ([None] if no_valid_page else [None, "second"])
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    timeline = json.loads(store.publish(today_service.ZONE, (source,)).body)["timeline"]
    expected = "unavailable" if no_valid_page else "partial"
    assert timeline["availability"] == expected
    assert timeline["usable_intervals"] == []
    if no_valid_page or fault == "duplicate-occurrence":
        assert timeline["commitments"] == []
    else:
        (kept,) = timeline["commitments"]
        if fault == "stale-timing":
            assert kept["timing"] == "unknown"
            assert kept["prep_at"] is kept["leave_at"] is None
        else:
            assert kept["timing"] == "known"


def test_calendar_summary_is_safe_bounded_and_independent_of_timing() -> None:
    start, end = "2026-12-21T17:00:00Z", "2026-12-21T18:00:00Z"
    absent = _event_row("missing-summary", start, end)
    del absent["summary"]
    rows = [
        _event_row("unsafe-summary", start, end, summary="Résumé\n\x1b[2J\u202e" + "x" * 10_000),
        absent,
        _event_row("blank-summary", start, end, summary=" \t\n "),
        _event_row("normal-summary", start, end, summary="Synthetic appointment"),
    ]
    source = observe_calendar(
        _CAL, _DAY, _LEAD, fetch_page=lambda *_: {"items": rows},
        plan=lambda _: None, clock=lambda: _NOW,
    )
    snapshots = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    body = snapshots.publish(today_service.ZONE, (source,)).body
    timeline = json.loads(body)["timeline"]
    assert timeline["availability"] == "partial"
    commitments = timeline["commitments"]
    assert len(commitments) == len(rows)
    assert all(item["timing"] == "unknown" for item in commitments)
    labels = [item["label"] for item in commitments]
    assert labels.count(None) == 2
    assert "Synthetic appointment" in labels
    (safe,) = [label for label in labels if label not in (None, "Synthetic appointment")]
    assert isinstance(safe, str) and safe.startswith("Résumé")
    # The contract calls for a short display label, not a specific truncation marker.
    assert len(safe) <= 256
    assert not any(unicodedata.category(c) in {"Cc", "Cf", "Zl", "Zp"} for c in safe)
    for row in rows:
        assert row["id"].encode() not in body
    assert b"Synthetic provider description" not in body


def _client_for(handler: Callable[[httpx.Request], httpx.Response]) -> Callable[..., httpx.Client]:
    real_client = httpx.Client

    def client(**kwargs: Any) -> httpx.Client:
        return real_client(transport=httpx.MockTransport(handler), **kwargs)

    return client


@pytest.fixture
def config(tmp_path: Path) -> Config:
    cfg = Config(
        origin=Origin(address="Synthetic origin (not a real address)", lat=0, lon=0),
        calendars=[_CAL, CalendarSpec(id="disabled", name="Disabled", enabled=False)],
        prep=PrepConfig(prep_minutes=20, safety_buffer_minutes=5, virtual_prep_minutes=15),
        scheduling=SchedulingConfig(),
        paths=PathsConfig(
            venues_file=str(tmp_path / "venues.json"), db_path=str(tmp_path / "planner.db"),
            oauth_token_path=str(tmp_path / "oauth.json"),
        ),
        opencode_go=OpencodeGoConfig(endpoint="https://example.invalid"),
        mta=MtaConfig(subway_alerts_url="", lirr_alerts_url="", bus_alerts_url=""),
        google_maps_api_key="synthetic-route-key",
    )
    Path(cfg.paths.venues_file).write_text(json.dumps([{
        "aliases": ["Synthetic studio"],
        "resolves_to": {"kind": "address", "value": "Synthetic street address", "lat": 0, "lon": 0},
    }]), encoding="utf-8")
    Path(cfg.paths.oauth_token_path).write_text(json.dumps({
        "refresh_token": "synthetic-refresh", "client_id": "synthetic-id",
        "client_secret": "synthetic-secret",
    }), encoding="utf-8")
    Store(cfg.paths.db_path).init_schema()
    return cfg


@pytest.mark.parametrize("timing", [
    "verified", "cached-route", "approximate-route", "conflicting-plan", "manual-change",
    "dynamic-origin",
])
def test_collector_to_snapshot_uses_fresh_planner_timing_or_downgrades(
    config: Config, monkeypatch: pytest.MonkeyPatch, timing: str,
) -> None:
    # The verified second-page appointment starts after 04:00 but its prep
    # begins inside today's bounds. Put the orphan-plan case inside the day
    # so its event is visible even when its prep and leave are unknown.
    if timing == "dynamic-origin":
        config.home_assistant.enabled = True  # No trustworthy location evidence.
    starts_at = "2026-12-22T08:40:00Z" if timing == "conflicting-plan" else "2026-12-22T09:10:00Z"
    arrive = _at(starts_at)
    end = arrive + timedelta(minutes=50)
    physical = _event_row("raw-occurrence-id", starts_at, end.isoformat(),
                          location="Synthetic studio")
    remote = _event_row("raw-remote-id", "2026-12-21T17:10:00Z", "2026-12-21T17:40:00Z",
                        hangoutLink="https://example.invalid/synthetic-conference")
    cancelled = {"id": "synthetic-cancelled", "status": "cancelled"}
    all_day = {"id": "synthetic-all-day", "start": {"date": "2026-12-21"},
               "end": {"date": "2026-12-22"}}
    depart = arrive - timedelta(minutes=10)
    route = Route(
        legs=[], depart_at=depart, arrive_at=arrive, total_duration_seconds=600,
        from_cache=timing == "cached-route", approximate=timing == "approximate-route",
    )
    route_calls: list[tuple[str, datetime]] = []

    def fresh_route(
        origin: Origin, destination: ResolvedLocation, arrival: datetime, mode: str, api_key: str,
    ) -> Route:
        route_calls.append((destination.value, arrival))
        return route

    if timing in {"conflicting-plan", "manual-change"}:
        store = Store(config.paths.db_path)
        event = Event(
            id="raw-occurrence-id", calendar_id=_CAL.id, calendar_name=_CAL.name,
            title="Synthetic provider title", location_raw="Synthetic studio",
            location_effective="Synthetic studio", start=arrive, end=end,
        )
        leave = depart - timedelta(minutes=5)
        plan = Plan(event=event, route=route, leave_at=leave,
                    prep_at=leave - timedelta(minutes=30 if timing == "conflicting-plan" else 20))
        store.upsert_plan(plan)
        if timing == "conflicting-plan":
            assert store.get_pending_ping(event.id, "prep") is None
            assert store.get_pending_ping(event.id, "leave") is None
        store.record_job_success("poll", _NOW)  # Fresh write/heartbeat is not provenance.
        if timing == "manual-change":
            assert store.record_adjust_key("synthetic-adjustment", event.id)

    tokens: list[str | None] = []
    calls: list[tuple[str, str]] = []
    calendar_url = f"https://www.googleapis.com/calendar/v3/calendars/{_CAL.id}/events"

    def upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        calls.append((request.method, url))
        if url == "https://oauth2.googleapis.com/token" and request.method == "POST":
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        if url == calendar_url and request.method == "GET":
            params = request.url.params
            token = params.get("pageToken")
            tokens.append(token)
            assert _at(params["timeMin"]) == _at("2026-12-21T09:00:00Z")
            assert _at(params["timeMax"]) == _at("2026-12-22T11:00:00Z")
            assert params["singleEvents"] == "true"
            assert request.headers["Authorization"] == "Bearer synthetic-access"
            if token is None:
                return httpx.Response(200, json={"items": [remote, all_day, cancelled],
                                                 "nextPageToken": "page-two"})
            if token == "page-two":
                return httpx.Response(200, json={"items": [physical]})
        raise AssertionError(f"unexpected synthetic upstream request: {request.method} {url}")

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    monkeypatch.setattr("commutecompass.today.planning.plan_route", fresh_route)
    root = Path(config.paths.db_path).parent
    before = {path.name: path.read_bytes() for path in root.iterdir()}
    collected = today_service.collect(config, {_CAL.id: _LEAD})
    assert {path.name: path.read_bytes() for path in root.iterdir()} == before
    assert tokens == [None, "page-two"]
    assert calls == [("POST", "https://oauth2.googleapis.com/token"),
                     ("GET", calendar_url), ("GET", calendar_url)]
    if timing in {"conflicting-plan", "manual-change", "dynamic-origin"}:
        assert route_calls == []
    else:
        assert route_calls == [("Synthetic street address", arrive)]

    # Exercise the same restricted reader as the service, then publish its
    # typed result. No subprocess or external socket is necessary at this layer.
    handed_off = today_service._read_worker_result(io.BytesIO(pickle.dumps(collected)))
    snapshots = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    body = snapshots.publish(today_service.ZONE, handed_off.sources, alarm=handed_off.alarm).body
    timeline = json.loads(body)["timeline"]
    for private in ("raw-occurrence-id", "raw-remote-id", _CAL.id, _CAL.name,
                    "Synthetic provider description",
                    "Synthetic studio", "Synthetic street address", "synthetic-conference",
                    "synthetic-secret", "synthetic-access", '"lat"', '"lon"'):
        assert private.encode() not in body
    remote_wire = timeline["commitments"][0]
    assert (remote_wire["mode"], remote_wire["prep_at"], remote_wire["leave_at"]) == (
        "remote", "2026-12-21T16:55:00Z", None,
    )
    assert remote_wire["label"] == "Synthetic provider title"
    if timing != "verified":
        assert timeline["availability"] == "partial"
        assert timeline["usable_intervals"] == []
        if timing == "conflicting-plan":
            _, commute = timeline["commitments"]
            assert _at(commute["start_at"]) == arrive
            assert commute["timing"] == "unknown"
            assert commute["prep_at"] is commute["leave_at"] is None
    else:
        assert timeline["availability"] == "available"
        _, commute = timeline["commitments"]
        assert (commute["start_at"], commute["end_at"]) == (
            "2026-12-22T09:10:00Z", "2026-12-22T10:00:00Z",
        )
        assert (commute["mode"], commute["prep_at"], commute["leave_at"]) == (
            "in_person", "2026-12-22T08:35:00Z", "2026-12-22T08:55:00Z",
        )
        assert commute["label"] == "Synthetic provider title"
        assert timeline["usable_intervals"] == [
            {"start": "2026-12-21T09:00:00Z", "end": "2026-12-21T16:55:00Z",
             "before_id": remote_wire["id"]},
            {"start": "2026-12-21T17:40:00Z", "end": "2026-12-22T08:35:00Z",
             "before_id": commute["id"]},
        ]


@pytest.mark.parametrize("case", [
    "verified", "no-prep-attestation", "old-occurrence", "moved", "destination-changed",
    "calendar-changed", "retired-reminders", "conflicting-active-reminder",
])
def test_collector_uses_only_verified_scheduled_commute_timing(
    config: Config, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    config.home_assistant.enabled = True
    config.realtime.enabled = True
    config.weather.enabled = True
    # The current appointment is backed by a real planner store write hours
    # earlier. It proves the scheduled reminders, not current route health.
    start, end = _at("2026-12-21T22:00:00Z"), _at("2026-12-21T23:00:00Z")
    write_time = _at("2026-12-21T12:00:00Z")
    prep, leave = _at("2026-12-21T20:35:00Z"), _at("2026-12-21T21:00:00Z")
    depart, arrive = _at("2026-12-21T21:21:00Z"), _at("2026-12-21T21:55:00Z")
    saved_event = Event(
        id="raw-scheduled-event", calendar_id=_CAL.id, calendar_name=_CAL.name,
        title="Old synthetic title", start=start, end=end, location_raw="Synthetic studio",
        location_effective="Synthetic studio", calendar_virtual=False,
        location_resolved=ResolvedLocation(
            kind="address", value="Synthetic street address", lat=0, lon=0, source="known_venues",
        ),
    )
    route = Route(
        legs=[TransitLeg(mode="TRANSIT", depart_at=depart, arrive_at=arrive,
                         duration_seconds=2040, summary="Synthetic private route detail")],
        depart_at=depart, arrive_at=arrive, total_duration_seconds=2040,
    )
    if case == "old-occurrence":
        # Same provider ID with evidence belonging to an earlier occurrence.
        offset = timedelta(days=7)
        saved_event.start, saved_event.end = start - offset, end - offset
        prep, leave, depart = prep - offset, leave - offset, depart - offset
        route.depart_at, route.arrive_at = depart, arrive - offset
        route.legs[0].depart_at, route.legs[0].arrive_at = depart, arrive - offset
        write_time -= offset
    if case == "calendar-changed":
        saved_event.calendar_id = "different-calendar-with-same-event-id"
    saved = Plan(
        event=saved_event, route=route, prep_at=prep, leave_at=leave, depart_at=depart,
        leave_buffer_minutes=21, weather_buffer_minutes=10, realtime_buffer_minutes=6,
    )
    planner_store = Store(config.paths.db_path)
    assert planner_store.reconcile_morning_plan(saved, write_time, expected=None)
    prep_ping = planner_store.get_pending_ping(saved_event.id, "prep")
    leave_ping = planner_store.get_pending_ping(saved_event.id, "leave")
    assert prep_ping is not None and prep_ping.fire_at == prep
    assert leave_ping is not None and leave_ping.fire_at == leave
    if case == "retired-reminders":
        assert planner_store.cancel_pings(saved_event.id) == 2
    if case == "conflicting-active-reminder":
        # The matching prep survives only as history; the active generation differs.
        planner_store.schedule_ping(PingEntry(
            id="replaced-prep", event_id=saved_event.id, kind="prep",
            fire_at=prep + timedelta(minutes=3), message="Synthetic changed reminder",
        ))
    if case == "moved":
        start += timedelta(minutes=15)
        end += timedelta(minutes=15)
    location = "Different synthetic studio" if case == "destination-changed" else "Synthetic studio"
    row = _event_row(
        saved_event.id, start.isoformat(), end.isoformat(), summary="Current synthetic title",
        location=location,
    )
    calendar_url = f"https://www.googleapis.com/calendar/v3/calendars/{_CAL.id}/events"

    def upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if request.method == "POST" and url == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "synthetic-stored-plan-access"})
        if request.method == "GET" and url == calendar_url:
            return httpx.Response(200, json={"items": [row]})
        pytest.fail(f"unexpected upstream request: {request.method} {url}")

    def no_replanning(*_args: object, **_kwargs: object) -> None:
        pytest.fail("publishing scheduled timing must not route or recalculate it")

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    monkeypatch.setattr("commutecompass.today.planning.plan_route", no_replanning)
    monkeypatch.setattr("commutecompass.today.planning.routed_plan", no_replanning)
    leads = {} if case == "no-prep-attestation" else {_CAL.id: _LEAD}
    collected = today_service.collect(config, leads)
    snapshots = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    body = snapshots.publish(today_service.ZONE, collected.sources, alarm=collected.alarm).body
    timeline = json.loads(body)["timeline"]
    (item,) = timeline["commitments"]
    assert item["label"] == "Current synthetic title"
    for private in (
        saved_event.id, "Old synthetic title", "Synthetic provider description", location,
        "Synthetic street address", "Synthetic private route detail",
        "synthetic-stored-plan-access",
    ):
        assert private.encode() not in body
    if case in {"verified", "no-prep-attestation"}:
        assert (item["mode"], item["timing"]) == ("in_person", "known")
        assert (item["prep_at"], item["leave_at"]) == (
            "2026-12-21T20:35:00Z", "2026-12-21T21:00:00Z",
        )
    else:
        assert item["timing"] == "unknown"
        assert item["prep_at"] is item["leave_at"] is None
    if case == "verified":
        assert timeline["availability"] == "available"
        assert timeline["usable_intervals"] == [{
            "start": "2026-12-21T09:00:00Z", "end": "2026-12-21T20:35:00Z",
            "before_id": item["id"],
        }]
    else:
        assert timeline["availability"] == "partial"
        assert timeline["usable_intervals"] == []


# Catches: applying the resolver's cache rules to a noted place, vouching for a
# plan made before its note was edited, or rejecting a zone the resolver prefers.
@pytest.mark.parametrize(("case", "timing"), [
    ("stale-cache-without-note", "unknown"), ("stale-cache", "known"),
    ("fresh-plan-stale-cache", "known"), ("note-edited", "unknown"), ("ha-zone", "known"),
])
def test_place_notes_decide_whether_saved_timing_is_current(
    config: Config, monkeypatch: pytest.MonkeyPatch, case: str, timing: str,
) -> None:
    raw = "Synthetic studio"  # Also a YAML venue, at "Synthetic street address".
    places = Path(config.paths.db_path).parent / "Places"
    places.mkdir()
    config.paths.places_dir = str(places)
    destination = ResolvedLocation(
        kind="station", value="Synthetic terminal", lat=1, lon=2, source="known_venues",
    )
    if case == "stale-cache-without-note":
        destination = ResolvedLocation(
            kind="address", value="Synthetic street address", lat=0, lon=0, source="known_venues",
        )
    else:
        station = "Edited terminal" if case == "note-edited" else "Synthetic terminal"
        (places / f"{raw}.md").write_text(f"---\nstation: {station}\ncoordinates: [1, 2]\n---\n")
    if case == "ha-zone":
        config.home_assistant.enabled = True
        destination = ResolvedLocation(kind="address", value=raw, lat=3, lon=4, source="ha_zone")
    start, end = _at("2026-12-21T22:00:00Z"), _at("2026-12-21T23:00:00Z")
    depart, arrive = _at("2026-12-21T21:21:00Z"), _at("2026-12-21T21:55:00Z")
    route = Route(legs=[], depart_at=depart, arrive_at=arrive, total_duration_seconds=2040)
    store = Store(config.paths.db_path)
    if "stale-cache" in case:
        store.cache_geocode(raw.casefold(), ResolvedLocation(
            kind="address", value="Older address", source="geocode",
        ))
    if case != "fresh-plan-stale-cache":
        assert store.reconcile_morning_plan(Plan(
            event=Event(
                id="noted", calendar_id=_CAL.id, calendar_name=_CAL.name, title="Synthetic",
                start=start, end=end, location_raw=raw, location_effective=raw,
                calendar_virtual=False, location_resolved=destination,
            ),
            route=route, prep_at=_at("2026-12-21T20:35:00Z"), leave_at=_at("2026-12-21T21:00:00Z"),
        ), _at("2026-12-21T12:00:00Z"), expected=None)

    def upstream(request: httpx.Request) -> httpx.Response:
        if request.method == "POST":
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        return httpx.Response(200, json={"items": [
            _event_row("noted", start.isoformat(), end.isoformat(), location=raw),
        ]})

    routed: list[str] = []

    def fresh_route(_origin: Origin, to: ResolvedLocation, *_args: object) -> Route:
        routed.append(to.value)
        return route

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    monkeypatch.setattr("commutecompass.today.planning.plan_route", fresh_route)
    collected = today_service.collect(config, {_CAL.id: _LEAD})
    (item,) = collected.sources[0].commitments
    assert ("known" if item.prep_at is not None else "unknown") == timing
    assert routed == (["Synthetic terminal"] if case == "fresh-plan-stale-cache" else [])


@pytest.mark.parametrize("case", [
    "self-created", "accepted-invite", "declined-invite", "tentative-rsvp", "tentative-event",
    "rescheduled-start", "rescheduled-end", "prep-conflict", "prep-touches", "unplanned",
    "duplicate-plan",
])
def test_return_weather_requires_a_confirmed_occurrence_and_its_exact_explicit_plan(
    case: str, tmp_path: Path,
) -> None:
    now = _at("2026-10-31T16:42:00Z")
    starts, ends = "2026-10-31T19:00:00-04:00", "2026-11-01T01:10:00-04:00"
    raw_id = "synthetic-overnight-event"
    event = _event_row(
        raw_id,
        "2026-10-31T19:05:00-04:00" if case == "rescheduled-start" else starts,
        "2026-11-01T01:15:00-04:00" if case == "rescheduled-end" else ends,
        status="tentative" if case == "tentative-event" else "confirmed",
    )
    if case in {"accepted-invite", "declined-invite", "tentative-rsvp"}:
        response = {
            "accepted-invite": "accepted", "declined-invite": "declined", "tentative-rsvp": "tentative",
        }[case]
        event["attendees"] = [
            {"email": "other@example.invalid", "responseStatus": "accepted"},
            {"email": "self@example.invalid", "self": True, "responseStatus": response},
        ]
    else:
        event.update(creator={"self": True}, organizer={"self": True})
    rows = [event]
    if case in {"prep-conflict", "prep-touches"}:
        # The next event itself starts after the planned return; only prep can collide.
        rows.append(_event_row("remote", "2026-11-01T06:30:00Z", "2026-11-01T07:00:00Z"))

    def scheduled(occurrence: Event) -> Timing:
        identity = commitment_id(occurrence)
        if occurrence.id == raw_id:
            commitment = Commitment(
                identity, occurrence.start, occurrence.end, mode="in_person",
                prep_at=_at("2026-10-31T22:00:00Z"), leave_at=_at("2026-10-31T22:20:00Z"),
            )
        else:
            commitment = Commitment(
                identity, occurrence.start, occurrence.end, mode="remote",
                prep_at=_at("2026-11-01T06:10:00Z" if case == "prep-conflict"
                            else "2026-11-01T06:20:00Z"),
            )
        return Timing(now, now + timedelta(minutes=2), commitment)

    source = observe_calendar(
        _CAL, waking_day(now, today_service.ZONE), _LEAD,
        fetch_page=lambda *_: {"items": rows}, plan=scheduled, clock=lambda: now,
    )
    (trip,) = (item for item in source.commitments if item.mode == "in_person")
    # New York repeats 01:00. This plan is 45 minutes long even though the
    # arrival's wall clock reads earlier than departure's, on the next date.
    plan = f"""[[today.weather_advice.returns]]
commitment_id = "{trip.occurrence_id}"
commitment_start_at = "{starts}"
commitment_end_at = "{ends}"
start_at = "2026-11-01T01:35:00-04:00"
end_at = "2026-11-01T01:20:00-05:00"
"""
    settings = tmp_path / "config.toml"
    settings.write_text(
        "[today.weather_advice]\nenabled = true\n"
        + plan * (0 if case == "unplanned" else 2 if case == "duplicate-plan" else 1),
        encoding="utf-8",
    )
    _, _, policy = today_service._read_today_settings(settings)
    forecast_rows = [
        ("2026-10-31T22:00:00Z", 91, 66), ("2026-10-31T23:00:00Z", 10, 63),
        ("2026-11-01T00:00:00Z", 12, 64),
        ("2026-11-01T05:00:00Z", 5, 50), ("2026-11-01T06:00:00Z", 70, 34),
        ("2026-11-01T07:00:00Z", 85, 12),
    ]
    forecast = parse_forecast({
        "utc_offset_seconds": 0,
        "hourly_units": {
            "time": "unixtime", "apparent_temperature": "°F", "precipitation_probability": "%",
        },
        "hourly": {
            "time": [int(_at(at).timestamp()) for at, _, _ in forecast_rows],
            "precipitation_probability": [probability for _, probability, _ in forecast_rows],
            "apparent_temperature": [temperature for _, _, temperature in forecast_rows],
        },
    }, now)
    result = today_service._read_worker_result(io.BytesIO(pickle.dumps(
        today_service.Collection((source,), AlarmEvidence()),
    )))
    store = SnapshotStore(
        lambda: now, validate_document=document_validator(), weather_policy=policy,
    )
    body = store.publish(today_service.ZONE, result.sources, weather_forecast=forecast).body
    document = json.loads(body)
    assert document["timeline"]["availability"] == "available"
    (outbound,) = document["weather_advice"]["windows"]
    assert (outbound["commitment_id"], outbound["kind"], outbound["advice"]) == (
        trip.occurrence_id, "outbound", [],
    )
    for private in (raw_id, "other@example.invalid", "self@example.invalid", "return_confirmed"):
        assert private.encode() not in body
    if case in {"self-created", "accepted-invite", "prep-touches"}:
        (window,) = document["return_weather_advice"]["windows"]
        assert window == {
            "commitment_id": trip.occurrence_id, "kind": "return", "evidence": "explicit_plan",
            "commitment_start_at": "2026-10-31T23:00:00Z",
            "commitment_end_at": "2026-11-01T05:10:00Z",
            "start_at": "2026-11-01T05:35:00Z", "end_at": "2026-11-01T06:20:00Z",
            "max_precipitation_probability_pct": 85, "min_apparent_temperature_f": 34,
            "advice": ["raincoat", "layers"],
        }
    else:
        assert "return_weather_advice" not in document


@pytest.mark.parametrize("enabled", ["on", "off"])
def test_collector_handoff_keeps_ha_observation_time_and_timeline_independent(
    config: Config, monkeypatch: pytest.MonkeyPatch, enabled: str,
) -> None:
    config.calendars = []  # no calendar fetch or token refresh in this case
    config.alarm = AlarmConfig(enabled=True)
    config.home_assistant.enabled = True
    config.home_assistant.base_url = "https://ha.example.invalid"
    config.home_assistant_token = "synthetic-ha-token"
    alarm = config.alarm
    clock = _NOW

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal clock
        assert request.method == "GET"
        assert str(request.url) == "https://ha.example.invalid/api/states"
        assert request.headers["Authorization"] == "Bearer synthetic-ha-token"
        clock = _at("2026-12-21T16:42:02Z")
        rows: list[dict[str, object]] = [
            {"entity_id": alarm.enabled_entity, "state": enabled},
            {"entity_id": alarm.wake_utc_entity, "state": "2026-12-22T12:00:00Z"},
            {"entity_id": alarm.skipped_utc_entity, "state": "1970-01-01T00:00:00Z"
             if enabled == "on" else "unknown"},
        ]
        if enabled == "on":
            rows.extend([
                {"entity_id": alarm.next_alarm_entity, "state": "2026-12-22T12:00:00Z",
                 "last_updated": "2026-12-21T09:00:00Z", "attributes": {"kind": "wake"}},
                {"entity_id": alarm.nap_utc_entity, "state": "1970-01-01T00:00:00Z"},
            ])
        return httpx.Response(200, json=rows)

    monkeypatch.setattr(today_service, "_clock", lambda: clock)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    result = today_service.collect(config, {})
    handed_off = today_service._read_worker_result(io.BytesIO(pickle.dumps(result)))
    now = _at("2026-12-21T16:42:30Z")
    store = SnapshotStore(lambda: now, validate_document=document_validator())
    document = json.loads(store.publish(
        today_service.ZONE, handed_off.sources, alarm=handed_off.alarm,
    ).body)
    assert document["timeline"]["availability"] == "unavailable"
    assert document["observed_at"] == "2026-12-21T16:42:30Z"
    alarm_wire = document["alarm"]
    planned = alarm_wire["planned"]
    if enabled == "on":
        assert (planned["state"], planned["kind"], planned["wake_at"], planned["deadline_at"]) == (
            "scheduled", "wake", "2026-12-22T12:00:00Z", None,
        )
        assert planned["observed_at"] == "2026-12-21T16:42:00Z"
        assert now < _at(planned["expires_at"]) <= _at("2026-12-21T16:45:00Z")
        assert "wake_target" not in alarm_wire
    else:
        assert planned["state"] == "disabled"
        assert planned["kind"] is planned["wake_at"] is planned["deadline_at"] is None
        target = alarm_wire["wake_target"]
        assert (target["wake_at"], target["deadline_at"], target["skip_verified"]) == (
            "2026-12-22T12:00:00Z", None, False,
        )
        assert target["observed_at"] == "2026-12-21T16:42:00Z"
        assert now < _at(target["expires_at"]) <= _at("2026-12-21T16:45:00Z")
    assert alarm_wire["phone"]["state"] == "unknown"


def test_occurrence_id_survives_title_and_time_changes_but_is_namespaced() -> None:
    begin = _at("2026-12-21T17:00:00Z")
    original = Event(id="provider-instance", calendar_id=_CAL.id, calendar_name=_CAL.name,
                     title="Synthetic event", start=begin, end=begin + timedelta(hours=1))
    changed = original.model_copy(update={
        "title": "Another synthetic title", "start": begin + timedelta(days=1),
        "end": begin + timedelta(days=1, hours=1),
    })
    assert commitment_id(changed) == commitment_id(original)
    assert commitment_id(original.model_copy(update={"calendar_id": "second"})) != commitment_id(
        original,
    )


def test_worker_result_rejects_non_evidence_objects() -> None:
    # A harmless class reference checks the handoff allowlist without running
    # an untrusted reducer or substituting a second deserializer.
    with pytest.raises(ValueError):
        today_service._read_worker_result(io.BytesIO(pickle.dumps(Plan)))
    with pytest.raises(TypeError):
        today_service._read_worker_result(io.BytesIO(pickle.dumps({"sources": []})))


@pytest.mark.parametrize(("table", "expected", "invalid"), [
    pytest.param("", None, False, id="absent"),
    pytest.param("layers_below_f = 42\n", None, False, id="thresholds-do-not-enable"),
    pytest.param("enabled = true\n", (50, 55), False, id="opt-in-with-defaults"),
    pytest.param(
        "enabled = true\nraincoat_probability_pct = 70\nlayers_below_f = 42\n",
        (70, 42), False, id="opt-in-with-overrides",
    ),
    pytest.param('enabled = "true"\n', None, True, id="string-is-not-opt-in"),
    pytest.param("enabled = true\nlayers_below_f = true\n", None, True, id="boolean-degrees"),
    pytest.param("enabled = true\nraincoat_probability_pct = 101\n", None, True, id="bad-range"),
])
def test_today_weather_is_explicit_opt_in_and_bad_settings_do_not_block_collection(
    table: str, expected: tuple[int, int] | None, invalid: bool,
    tmp_path: Path, capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "config.toml"
    path.write_text(
        '[today]\nsleep_goal_minutes = 390\n[today.max_prep_lead_seconds]\n'
        '"example-calendar-source" = 7200\n'
        + (f"[today.weather_advice]\n{table}" if table else ""),
        encoding="utf-8",
    )

    leads, goal, policy = today_service._read_today_settings(path)
    assert (leads, goal) == ({_CAL.id: _LEAD}, 390)
    assert today_service._parse_leads(path) == (leads, goal)
    if expected is None:
        assert policy is None
    else:
        assert policy is not None
        assert (policy.raincoat_probability_pct, policy.layers_below_f) == expected
    assert bool(capsys.readouterr().err) == invalid


@pytest.mark.parametrize("outcome", ["opt-out", "success", "nonzero-exit", "timeout", "oversize"])
def test_weather_worker_is_opt_in_and_does_not_block_timeline_or_alarm_publication(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, outcome: str,
) -> None:
    entered, release, settled = ThreadEvent(), ThreadEvent(), ThreadEvent()
    worker_commands: list[tuple[str, ...]] = []
    now = _NOW
    tick = 0.0
    exit_code: int | None = None
    killed = False
    published_store: SnapshotStore | None = None
    snapshots: list[dict[str, Any]] = []
    collections = 0
    expiry = _at("2026-12-21T16:44:00Z")
    commitment = Commitment(
        "synthetic-shift", _at("2026-12-21T23:00:00Z"), _at("2026-12-22T00:00:00Z"),
        mode="in_person", prep_at=_at("2026-12-21T22:00:00Z"),
        leave_at=_at("2026-12-21T22:20:00Z"),
    )
    evidence = today_service.Collection(
        (SourceObservation(_CAL.id, _NOW, expiry, covered_day=_DAY, commitments=(commitment,)),),
        AlarmEvidence(planned=PlannedObservation(
            _NOW, expiry, "scheduled", "wake", _at("2026-12-22T12:00:00Z"),
        )),
    )

    class WeatherChild:
        """Only the process boundary is fake; service and weather refresh loops are real."""

        def __init__(self, command: list[str], *, stdout: BinaryIO, **_kwargs: object) -> None:
            worker_commands.append(tuple(command))
            assert command[-1] == "--weather-worker"
            self.output = stdout

        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def wait(self, *, timeout: float) -> int:
            nonlocal tick, exit_code
            entered.set()
            assert release.wait(2), "calendar publication waited for the weather child"
            if outcome == "timeout":
                tick = 60.0  # Elapse the deadline without sleeping or advancing the Today clock.
                raise TimeoutExpired("synthetic weather worker", timeout)
            if outcome in {"success", "oversize"}:
                payload = json.dumps({
                    "utc_offset_seconds": 0,
                    "hourly_units": {
                        "time": "unixtime", "apparent_temperature": "°F",
                        "precipitation_probability": "%",
                    },
                    "hourly": {
                        "time": [int(_at(f"2026-12-21T{hour}:00:00Z").timestamp())
                                 for hour in (22, 23)],
                        "precipitation_probability": [5, 70], "apparent_temperature": [58, 60],
                    },
                    "current_units": {
                        "time": "unixtime", "interval": "seconds", "temperature_2m": "°F",
                        "apparent_temperature": "°F", "weather_code": "wmo code",
                    },
                    "current": {
                        "time": int(_at("2026-12-21T16:30:00Z").timestamp()), "interval": 900,
                        "temperature_2m": 46, "apparent_temperature": 42, "weather_code": 3,
                    },
                }).encode("utf-8")
                if outcome == "oversize":
                    # Valid JSON must still fail the size check, not just JSON parsing.
                    payload += b" " * 32_768
                self.output.write(b"2026-12-21T16:41:30Z\n" + payload)
            exit_code = 0 if outcome in {"success", "oversize"} else 1
            return exit_code

        def poll(self) -> int | None:
            return exit_code

        def kill(self) -> None:
            nonlocal killed
            killed = True

    class RefreshStop(ThreadEvent):
        def wait(self, timeout: float | None = None) -> bool:
            # The worker has handled the child result and made it available, if valid.
            settled.set()
            return super().wait(timeout)

    @contextmanager
    def serve(_path: Path, store: SnapshotStore, *, reader_gid: int | None) -> Iterator[None]:
        nonlocal published_store
        published_store = store
        try:
            yield
        finally:
            # Keep cleanup bounded even if the service didn't finish its first publication.
            release.set()

    def refresh(_args: Namespace, stopping: ThreadEvent) -> today_service.Collection:
        nonlocal now, collections
        collections += 1
        if collections == 1:
            if outcome != "opt-out":
                assert entered.wait(2), "weather child did not start"
            return evidence
        # Stop before making assertions on the last iteration. The service
        # catches refresh errors and would otherwise loop if the test fails.
        if collections >= 3:
            stopping.set()
        assert published_store is not None
        current = published_store.read()
        if current is not None:
            snapshots.append(json.loads(current.body))
        if collections == 2:
            # First snapshot must be readable while the weather child is pending.
            release.set()
            if outcome != "opt-out":
                assert settled.wait(2), "weather worker did not settle within the simulated deadline"
            now = _at("2026-12-21T16:43:00Z")
        return evidence

    monkeypatch.setattr(today_service, "_clock", lambda: now)
    monkeypatch.setattr(today_service, "_refresh", refresh)
    monkeypatch.setattr(today_service, "REFRESH_INTERVAL", 0)
    monkeypatch.setattr(today_service, "TodayServer", serve)
    monkeypatch.setattr("commutecompass.today.service.signal.signal", lambda *_: None)
    monkeypatch.delenv("COMMUTECOMPASS_TODAY_EXECUTABLE", raising=False)
    monkeypatch.setattr(weather_fetch, "monotonic", lambda: tick)
    monkeypatch.setattr(weather_fetch, "Event", RefreshStop)
    monkeypatch.setattr("commutecompass.today.weather_fetch.subprocess.Popen", WeatherChild)

    today_service._run(
        Namespace(socket_path=tmp_path / "today.sock", reader_group=None), config,
        sleep_goal_minutes=480, weather_policy=None if outcome == "opt-out" else WeatherPolicy(),
    )

    assert len(worker_commands) == (0 if outcome == "opt-out" else 1)
    assert killed == (outcome == "timeout")
    assert [doc["observed_at"] for doc in snapshots] == [
        "2026-12-21T16:42:00Z", "2026-12-21T16:43:00Z",
    ]
    first, second = snapshots
    assert "weather_advice" not in first
    assert "weather_conditions" not in first
    if outcome == "success":
        weather = second["weather_advice"]
        assert weather["observed_at"] == "2026-12-21T16:41:30Z"
        (trip,) = weather["windows"]
        assert trip["commitment_id"] == "synthetic-shift"
        assert trip["advice"] == ["raincoat"]
        assert second["weather_conditions"]["current"]["time"] == "2026-12-21T16:30:00Z"
    else:
        assert "weather_advice" not in second
        assert "weather_conditions" not in second
    for document in snapshots:
        assert document["timeline"]["availability"] == "available"
        assert document["timeline"]["commitments"][0]["leave_at"] == "2026-12-21T22:20:00Z"
        assert document["alarm"]["planned"]["wake_at"] == "2026-12-22T12:00:00Z"
