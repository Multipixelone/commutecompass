"""Private assessments: elapsed itinerary costs, not free-window lengths."""

import json
import sqlite3
from contextlib import closing
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from test_backup_routes import _candidate, _live

from commutecompass.config import (
    CalendarSpec,
    Config,
    MtaConfig,
    OpencodeGoConfig,
    Origin,
    PathsConfig,
    PrepConfig,
    SchedulingConfig,
)
from commutecompass.models import Event, Plan, ResolvedLocation, Route, TransitLeg
from commutecompass.store import Store
from commutecompass.today import Commitment, activity_worker, outlook_routes
from commutecompass.today.assessment import assess, prepare_assessment
from commutecompass.today.calendar import commitment_id
from commutecompass.today.companion import from_outlook
from commutecompass.today.companion_evidence import CompanionEvidence, Protection, TravelPolicy
from commutecompass.today.outlook import Outlook
from commutecompass.today.snapshot import SnapshotContext

_at = datetime.fromisoformat
_NOW = _at("2026-12-21T16:00:00Z")
_WORK = Commitment(
    "fixture-01", _at("2026-12-21T18:00:00Z"), _at("2026-12-21T19:00:00Z"),
    label="Private label", mode="in_person", prep_at=_at("2026-12-21T17:00:00Z"),
    leave_at=_at("2026-12-21T17:25:00Z"),
)
_EVIDENCE = CompanionEvidence(
    "today", "42", _NOW, _at("2026-12-21T16:03:00Z"), (_WORK,), lambda start, end: True,
    policy=TravelPolicy("origin", "fixture-01", 300, 120),
)
_REQUEST: dict[str, object] = {
    "source": "today", "version": "42", "occurrence_id": "fixture-01",
    "start_at": _WORK.start_at.isoformat(), "end_at": _WORK.end_at.isoformat(),
    "mode": "round_trip", "origin_id": "origin", "place_id": "studio",
    "earliest_start": "2026-12-21T15:45:00Z", "activity_seconds": [1800],
    "transition_seconds": [300], "prep_seconds": 300,
}


def _ten_minutes(origin: str, destination: str, ready: datetime) -> datetime:
    return ready + timedelta(minutes=10)


# Two ten-minute legs and ten minutes of shower/preparation leave 30 minutes
# for the workout. A one-second overrun must not round down to a fit.
@pytest.mark.parametrize(("duration", "grade"), [
    (1801, "does_not_fit"), (1800, "tight"), (1799, "tight"),
    (1501, "tight"), (1500, "fits"), (1499, "fits"),
    (901, "fits"), (900, "comfortable"), (899, "comfortable"),
])
def test_round_trip_thresholds_and_private_warning(duration: int, grade: str) -> None:
    request = {**_REQUEST, "activity_seconds": [duration]}
    prepared = prepare_assessment(request, _EVIDENCE, _NOW, _ten_minutes)
    result = assess(request, prepared, _NOW)
    assert result["grade"] == grade
    assert set(result) == {
        "status", "source", "version", "expires_at", "grade", "reasons", "components_seconds",
    }
    assert result["components_seconds"] == {
        "outbound": 600, "activity": duration, "transitions": 300, "prep": 300,
        "work_prep": 0, "entry": 0, "arrival_buffer": 0, "return": 600,
    }
    assert result["reasons"] == {
        "tight": ["tight_warning"], "does_not_fit": ["insufficient_time"],
    }.get(grade, [])


def test_direct_replaces_only_original_commute_and_routes_at_upper_bounds() -> None:
    request = {
        **_REQUEST, "mode": "direct", "activity_seconds": [180, {"min": 900, "max": 2700}],
        "transition_seconds": [{"min": 60, "max": 180}, {"min": 120, "max": 120}],
    }
    evidence = replace(_EVIDENCE, protections=(Protection(
        _at("2026-12-21T17:00:00Z"), _WORK.start_at, _WORK.occurrence_id,
    ),))
    calls: list[tuple[str, str, datetime]] = []

    def route(origin: str, destination: str, ready: datetime) -> datetime:
        calls.append((origin, destination, ready))
        return _at("2026-12-21T16:10:00Z" if len(calls) == 1 else "2026-12-21T17:53:00Z")

    prepared = prepare_assessment(request, evidence, _NOW, route)
    assert calls == [
        ("origin", "studio", _NOW), ("studio", "fixture-01", _at("2026-12-21T17:33:00Z")),
    ]
    result = assess(request, prepared, _NOW)
    assert result["grade"] == "tight"
    assert result["components_seconds"] == {
        "outbound": 600, "activity": 2880, "transitions": 300, "prep": 300,
        "work_prep": 1500, "entry": 120, "arrival_buffer": 300, "onward": 1200,
    }
    # An unrelated commitment still blocks direct travel during the old commute.
    other = Commitment(
        "fixture-02", _at("2026-12-21T17:45:00Z"), _at("2026-12-21T17:55:00Z"),
        mode="remote", prep_at=_at("2026-12-21T17:40:00Z"),
    )
    blocked = replace(prepared, commitments=(_WORK, other))
    assert assess(request, blocked, _NOW)["grade"] == "does_not_fit"


@pytest.mark.parametrize("mode", ["direct", "round_trip"])
@pytest.mark.parametrize("forecast", [False, True])
def test_intervening_physical_stop_needs_more_than_an_earlier_deadline(
    mode: str, forecast: bool,
) -> None:
    # Even the direct itinerary finishes by 16:22. Finishing before the next
    # prep is not proof of travel via that appointment to the target.
    stop = Commitment(
        "stop", _at("2026-12-21T16:45:00Z"), _at("2026-12-21T16:50:00Z"),
        mode="in_person", prep_at=_at("2026-12-21T16:30:00Z"),
        leave_at=_at("2026-12-21T16:35:00Z"), journey_end_at=_at("2026-12-21T16:43:00Z"),
    )
    now = _at("2026-12-21T15:20:00Z")
    evidence = replace(_EVIDENCE, commitments=(stop, _WORK), observed_at=now,
                       expires_at=now + timedelta(minutes=3))
    if forecast:
        evidence = replace(evidence, source="outlook", version="fc-8", protections=(
            Protection(stop.end_at, _at("2026-12-21T16:59:00Z")),
        ))
    request = {
        **_REQUEST, "source": evidence.source, "version": evidence.version,
        "activity_seconds": [300], "prep_seconds": 0, "mode": mode,
        "earliest_start": now.isoformat(),
    }
    prepared = prepare_assessment(request, evidence, now, _ten_minutes)
    assert assess(request, prepared, now)["grade"] == "unknown"


def test_direct_outlook_can_start_after_verified_prior_return() -> None:
    earlier = Commitment(
        "prior", _at("2026-12-21T15:00:00Z"), _at("2026-12-21T15:40:00Z"),
        mode="in_person", prep_at=_at("2026-12-21T14:20:00Z"),
        leave_at=_at("2026-12-21T14:30:00Z"), journey_end_at=_at("2026-12-21T14:55:00Z"),
    )
    observed = _at("2026-12-20T16:00:00Z")
    outlook = Outlook(
        "fc-9", observed, observed + timedelta(minutes=3),
        SnapshotContext("America/New_York", "home", False, False), (earlier, _WORK),
        ((earlier.end_at, _at("2026-12-21T15:55:00Z")),
         (_WORK.end_at, _at("2026-12-21T19:30:00Z"))),
    )
    evidence = replace(from_outlook(outlook), policy=_EVIDENCE.policy)
    request = {
        **_REQUEST, "mode": "direct", "source": "outlook", "version": "fc-9",
        "earliest_start": _NOW.isoformat(),
    }
    prepared = prepare_assessment(request, evidence, observed, _ten_minutes)
    assert assess(request, prepared, observed)["grade"] == "comfortable"


def test_inner_protection_after_return_cannot_hide_earlier_outer_conflict() -> None:
    prepared = prepare_assessment(_REQUEST, _EVIDENCE, _NOW, _ten_minutes)
    outer = Protection(_at("2026-12-21T16:59:00Z"), _at("2026-12-21T17:15:00Z"))
    inner = Protection(_at("2026-12-21T17:02:00Z"), _at("2026-12-21T17:05:00Z"))
    for spans in ((outer, inner), (inner, outer)):
        protected = replace(prepared, protections=spans)
        assert assess(_REQUEST, protected, _NOW)["grade"] == "does_not_fit"


def test_range_cannot_be_shortened_to_fit_35_minutes() -> None:
    request = {**_REQUEST, "activity_seconds": [{"min": 900, "max": 2700}], "prep_seconds": 0}
    prepared = prepare_assessment(request, _EVIDENCE, _NOW, _ten_minutes)
    assert assess(request, prepared, _NOW)["grade"] == "does_not_fit"


@pytest.mark.parametrize("field", ["activity_seconds", "transition_seconds", "prep_seconds"])
def test_omitted_cost_is_not_free(field: str) -> None:
    request = _REQUEST.copy()
    del request[field]
    prepared = prepare_assessment(_REQUEST, _EVIDENCE, _NOW, _ten_minutes)
    assert assess(request, prepared, _NOW)["grade"] == "unknown"


@pytest.mark.parametrize("cost", [
    -1, True, None, {"min": 120, "max": 60}, {"min": -1, "max": 60}, {"max": 60}, {"min": 0},
])
def test_invalid_range_cannot_select_a_route(cost: object) -> None:
    request = {**_REQUEST, "transition_seconds": [cost]}
    prepared = prepare_assessment(request, _EVIDENCE, _NOW, _ten_minutes)
    assert assess(request, prepared, _NOW)["grade"] == "unknown"


def test_prepared_legs_cannot_vouch_for_missing_or_changed_evidence() -> None:
    prepared = prepare_assessment(_REQUEST, _EVIDENCE, _NOW, _ten_minutes)
    first, second = prepared.legs
    for invalid in (
        replace(prepared, policy=None), replace(prepared, legs=(first,)),
        replace(prepared, legs=(first, replace(second, destination_id="other"))),
        replace(prepared, covers=lambda start, end: start >= _WORK.start_at),
        replace(prepared, commitments=(replace(_WORK, prep_at=None),)),
        replace(prepared, commitments=(_WORK, _WORK)), replace(prepared, expires_at=_NOW),
    ):
        assert assess(_REQUEST, invalid, _NOW)["grade"] == "unknown"
    unsupported = {**_REQUEST, "origin_id": "elsewhere"}
    assert assess(unsupported, prepared, _NOW)["grade"] == "unknown"


@pytest.mark.parametrize("forecast", [False, True])
def test_fall_back_elapsed_costs_and_version_binding(forecast: bool) -> None:
    # First 01:55 to second 01:05 is ten elapsed minutes, not a negative ride.
    start = _at("2026-11-01T01:55:00-04:00")
    now = start - timedelta(days=1) if forecast else start
    work = replace(
        _WORK, start_at=_at("2026-11-01T03:30:00-05:00"), end_at=_at("2026-11-01T03:55:00-05:00"),
        prep_at=_at("2026-11-01T01:55:00-05:00"), leave_at=_at("2026-11-01T02:20:00-05:00"),
    )
    evidence = replace(
        _EVIDENCE, source="outlook" if forecast else "today", version="fc-7" if forecast else "42",
        observed_at=now, expires_at=now + timedelta(minutes=3), commitments=(work,),
    )
    request = {
        **_REQUEST, "source": evidence.source, "version": evidence.version,
        "start_at": work.start_at.isoformat(), "end_at": work.end_at.isoformat(),
        "earliest_start": start.isoformat(),
    }
    arrivals = iter([_at("2026-11-01T01:05:00-05:00"), _at("2026-11-01T01:55:00-05:00")])
    prepared = prepare_assessment(request, evidence, now, lambda *_: next(arrivals))
    result = assess(request, prepared, now)
    assert (result["grade"], result["version"], result["source"]) == (
        "tight", evidence.version, evidence.source,
    )
    assert assess(request, replace(prepared, version="replacement"), now)["grade"] == "unknown"
    assert assess(request, prepared, evidence.expires_at)["grade"] == "unknown"


@pytest.fixture
def workplace(tmp_path: Path) -> tuple[Config, Event]:
    calendar = CalendarSpec(id="synthetic-calendar", name="Fixture")
    venues = tmp_path / "venues.json"
    venues.write_text(json.dumps([
        {"aliases": [alias], "resolves_to": {
            "kind": "address", "value": address, "lat": 0, "lon": 0,
        }} for alias, address in [("Studio", "Synthetic gym"), ("Office", "Synthetic office")]
    ]), encoding="utf-8")
    config = Config(
        origin=Origin(address="Synthetic origin", lat=0, lon=0), calendars=[calendar],
        prep=PrepConfig(), scheduling=SchedulingConfig(),
        paths=PathsConfig(venues_file=str(venues), db_path=str(tmp_path / "planner.db"),
                          oauth_token_path=str(tmp_path / "unused.json")),
        opencode_go=OpencodeGoConfig(endpoint="https://example.invalid"),
        mta=MtaConfig(subway_alerts_url="", lirr_alerts_url="", bus_alerts_url=""),
        google_maps_api_key="synthetic-route-key",
    )
    event = Event(
        id="private-provider-id", calendar_id=calendar.id, calendar_name=calendar.name,
        title="Private label", start=_WORK.start_at, end=_WORK.end_at, calendar_virtual=False,
        location_raw="Office", location_effective="Office", location_resolved=ResolvedLocation(
            kind="address", value="Synthetic office", lat=0, lon=0, source="known_venues",
        ),
    )
    return config, event


@pytest.fixture
def scheduled(workplace: tuple[Config, Event]) -> tuple[Config, Event]:
    config, event = workplace
    depart, arrive = _at("2026-12-21T17:30:00Z"), _at("2026-12-21T17:55:00Z")
    saved = Plan(
        event=event, prep_at=_at("2026-12-21T17:05:00Z"), leave_at=_WORK.leave_at,
        depart_at=depart, leave_buffer_minutes=5,
        route=Route(
            legs=[TransitLeg(mode="TRANSIT", depart_at=depart, arrive_at=arrive,
                             duration_seconds=1500, summary="Original commute")],
            depart_at=depart, arrive_at=arrive, total_duration_seconds=1500,
        ),
    )
    store = Store(config.paths.db_path)
    store.init_schema()
    assert store.reconcile_morning_plan(saved, _NOW, expected=None)
    assert store.shift_prep(saved, _NOW, minutes=5) is not None
    return config, event


@pytest.mark.parametrize(("away", "grade"), [(False, "tight"), (True, "unknown")])
def test_round_trip_requires_persisted_commute_from_return_origin(
    workplace: tuple[Config, Event], monkeypatch: pytest.MonkeyPatch, away: bool, grade: str,
) -> None:
    config, event = workplace
    config.calendars[0].priority = "important"
    assert event.location_resolved is not None
    # Same schedule and reminders, but the saved departure may be from elsewhere
    # (as with --here). Both plans carry real endpoint-bound generations.
    planning = config.model_copy(deep=True)
    if away:
        planning.origin = Origin(address="Synthetic alternate", lat=1, lon=1)
    depart = _at("2026-12-21T17:30:00Z")
    saved = _live(planning, event, event.location_resolved, [
        _candidate("A", 20, depart), _candidate("B", 25, depart),
    ], now=_NOW)
    assert saved.backup_generation
    store = Store(config.paths.db_path)
    assert store.reconcile_morning_plan(saved, _NOW, expected=None)
    adjusted = store.shift_prep(saved, _NOW, minutes=5)
    assert adjusted is not None and adjusted.prep_at == _WORK.prep_at
    target = replace(_WORK, occurrence_id=commitment_id(event))
    evidence = replace(_EVIDENCE, policy=None, commitments=(target,))
    request = {
        **_REQUEST, "origin_id": activity_worker.ORIGIN_ID,
        "place_id": activity_worker.venue_id("Studio"), "occurrence_id": target.occurrence_id,
    }
    monkeypatch.setattr(activity_worker, "departure_arrival",
                        lambda client, a, b, ready, mode, key: _ten_minutes(a, b, ready))
    prepared = activity_worker.prepare(config, request, evidence, _NOW)
    assert assess(request, prepared, _NOW)["grade"] == grade


@pytest.mark.parametrize("case", ["verified", "duration_only", "replaced", "offline_only"])
def test_worker_requires_live_schedule_and_scheduled_routes(
    scheduled: tuple[Config, Event], case: str, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config, event = scheduled
    target = replace(_WORK, occurrence_id=commitment_id(event))
    evidence = replace(_EVIDENCE, policy=None, commitments=() if case == "offline_only" else (target,))
    request = {
        **_REQUEST, "origin_id": activity_worker.ORIGIN_ID, "place_id": activity_worker.venue_id("Studio"),
        "mode": "direct", "occurrence_id": target.occurrence_id,
    }
    destinations: list[str] = []

    def directions(*args: object, params: dict[str, str], **kwargs: object) -> object:
        destinations.append(params["destination"])
        if len(destinations) == 2 and case == "replaced":
            assert Store(config.paths.db_path).cancel_pings(event.id) == 2
        # The rider waits five minutes before each five-minute ride.
        ready = int(params["departure_time"])
        leg = {"duration": {"value": 300}}
        if case != "duration_only" or len(destinations) == 1:
            leg.update(departure_time={"value": ready + 300}, arrival_time={"value": ready + 600})
        return {"status": "OK", "routes": [{"legs": [leg]}]}

    monkeypatch.setattr(outlook_routes, "request_json", directions)
    with closing(sqlite3.connect(config.paths.db_path)) as db:
        before = db.execute("PRAGMA data_version").fetchone()
        prepared = activity_worker.prepare(config, request, evidence, _NOW)
        result = assess(request, prepared, _NOW)
        if case != "replaced":
            assert db.execute("PRAGMA data_version").fetchone() == before
    assert destinations == ([] if case == "offline_only" else ["Synthetic gym", "Synthetic office"])
    if case != "verified":
        assert result["grade"] == "unknown"
        return
    assert result["grade"] == "comfortable"
    components = result["components_seconds"]
    assert isinstance(components, dict)
    assert (components["outbound"], components["onward"], components["work_prep"]) == (600, 600, 1500)
    for private in (event.id, event.title, *destinations, config.google_maps_api_key):
        assert private not in json.dumps(result)
