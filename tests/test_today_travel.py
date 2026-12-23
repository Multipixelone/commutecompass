"""Today v1 while traveling: calendar-only evidence tied to one travel generation.

Synthetic upstream responses only. Travel state is written through the real
``commutecompass.travel`` interface into a temporary database directory.
"""

from __future__ import annotations

import io
import json
import pickle
from argparse import Namespace
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event as ThreadEvent
from typing import Any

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
from commutecompass.store import Store
from commutecompass.today import (
    AlarmEvidence,
    Commitment,
    PlannedObservation,
    SnapshotStore,
    SourceObservation,
    waking_day,
)
from commutecompass.today import service as today_service
from commutecompass.today.schema import document_validator
from commutecompass.today.snapshot import SnapshotContext
from commutecompass.today.weather import WeatherPolicy, parse_forecast
from commutecompass.travel import clear_travel, mark_rearmed, set_travel
from commutecompass.venues import VenueRegistry

_at = datetime.fromisoformat
_PORTLAND = "America/Los_Angeles"
# Saturday 21:00 PST. Portland springs forward at 02:00 the next morning, so
# this waking day runs 04:00 PST (12:00Z) to 04:00 PDT (11:00Z): 23 hours.
# New York is at local midnight, so its waking-day bounds differ (09:00Z-08:00Z).
_NOW = _at("2026-03-08T05:00:00Z")
_PORTLAND_DAY = ("2026-03-07T12:00:00Z", "2026-03-08T11:00:00Z")
_CAL = CalendarSpec(id="example-calendar-source", name="Synthetic calendar title")
_LEAD = timedelta(hours=2)
_TOKEN_URL = "https://oauth2.googleapis.com/token"
_CALENDAR_URL = f"https://www.googleapis.com/calendar/v3/calendars/{_CAL.id}/events"
_HA_URL = "https://ha.example.invalid/api/states"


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
    # Alarm reads are configured and would otherwise be attempted.
    cfg.alarm = AlarmConfig(enabled=True)
    cfg.home_assistant.enabled = True
    cfg.home_assistant.base_url = "https://ha.example.invalid"
    cfg.home_assistant_token = "synthetic-ha-token"
    return cfg


def _forecast(now: datetime) -> Any:
    """A valid hourly + current forecast that would enrich a home snapshot."""
    hours = [int((now + timedelta(hours=step)).timestamp()) for step in range(4)]
    return parse_forecast({
        "utc_offset_seconds": 0,
        "hourly_units": {
            "time": "unixtime", "apparent_temperature": "°F", "precipitation_probability": "%",
        },
        "hourly": {
            "time": hours, "precipitation_probability": [80, 80, 80, 80],
            "apparent_temperature": [30, 30, 30, 30],
        },
        "current_units": {
            "time": "unixtime", "interval": "seconds", "temperature_2m": "°F",
            "apparent_temperature": "°F", "weather_code": "wmo code",
        },
        "current": {
            "time": int((now - timedelta(minutes=15)).timestamp()), "interval": 900,
            "temperature_2m": 40, "apparent_temperature": 35, "weather_code": 3,
        },
    }, now)


@pytest.mark.parametrize("calendar_fails", [False, True], ids=["complete", "failed-calendar"])
def test_traveling_collects_calendar_only_portland_day_with_event_bounds(
    config: Config, monkeypatch: pytest.MonkeyPatch, calendar_fails: bool,
) -> None:
    second = CalendarSpec(id="synthetic-second-calendar", name="Second synthetic calendar")
    config.calendars.append(second)
    second_url = f"https://www.googleapis.com/calendar/v3/calendars/{second.id}/events"
    set_travel(config, _PORTLAND)
    context = today_service.travel_context(config)
    assert (context.timezone, context.traveling, context.rearm_pending) == (_PORTLAND, True, False)

    rows = [
        # Before Portland midnight but after New York's: provider offset is -08:00.
        {"id": "raw-evening", "summary": "Synthetic evening",
         "location": "Synthetic studio",
         "start": {"dateTime": "2026-03-07T23:30:00-08:00"},
         "end": {"dateTime": "2026-03-08T01:30:00-08:00"}},
        # After the spring-forward gap, still before Portland's 04:00 PDT day end.
        {"id": "raw-after-gap", "summary": "Synthetic early call",
         "hangoutLink": "https://example.invalid/synthetic-conference",
         "start": {"dateTime": "2026-03-08T03:30:00-07:00"},
         "end": {"dateTime": "2026-03-08T10:45:00Z"}},
        # Starts after the waking day; only a prep-lead lookahead would keep it.
        {"id": "raw-next-day", "summary": "Synthetic tomorrow",
         "start": {"dateTime": "2026-03-08T04:30:00-07:00"},
         "end": {"dateTime": "2026-03-08T05:30:00-07:00"}},
    ]
    calls: list[tuple[str, str]] = []
    windows: list[tuple[datetime, datetime]] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        calls.append((request.method, url))
        if request.method == "POST" and url == _TOKEN_URL:
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        if request.method == "GET" and url in {_CALENDAR_URL, second_url}:
            params = request.url.params
            windows.append((_at(params["timeMin"]), _at(params["timeMax"])))
            if url == _CALENDAR_URL:
                return httpx.Response(200, json={"items": rows})
            if calendar_fails:
                return httpx.Response(503)
            return httpx.Response(200, json={"items": []})
        return httpx.Response(500)

    planning_reads: list[str] = []

    def forbidden(name: str) -> Callable[..., Any]:
        def record(*_args: object, **_kwargs: object) -> Any:
            planning_reads.append(name)
            raise AssertionError(f"{name} must not be read while traveling")
        return record

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    monkeypatch.setattr(today_service, "observe_planning", forbidden("planning"))
    monkeypatch.setattr(today_service, "observe_timing", forbidden("timing"))
    monkeypatch.setattr(VenueRegistry, "load", forbidden("venues"))
    monkeypatch.setattr("commutecompass.today.planning.plan_route", forbidden("route"))

    # A configured prep lead must not widen the travel query.
    collected = today_service.collect(config, {_CAL.id: _LEAD}, context)

    assert calls == [("POST", _TOKEN_URL), ("GET", _CALENDAR_URL), ("GET", second_url)]  # No HA read.
    assert planning_reads == []
    assert windows == [(_at(_PORTLAND_DAY[0]), _at(_PORTLAND_DAY[1]))] * 2
    assert collected.alarm == AlarmEvidence()

    # The restricted worker handoff must accept the context tag unchanged.
    handed_off = today_service._read_worker_result(io.BytesIO(pickle.dumps(collected)))
    assert handed_off.context == context

    forecast = _forecast(_NOW)
    store = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(), weather_policy=WeatherPolicy(),
        read_context=lambda: today_service.travel_context(config),
    )
    body = store.publish(
        context.timezone, handed_off.sources, alarm=handed_off.alarm,
        weather_forecast=forecast, advice_forecast=forecast, context=handed_off.context,
    ).body
    document = json.loads(body)
    assert document["timezone"] == _PORTLAND
    assert document["waking_day"] == {"start": _PORTLAND_DAY[0], "end": _PORTLAND_DAY[1]}
    timeline = document["timeline"]
    assert timeline["availability"] == ("partial" if calendar_fails else "available")
    evening, call = timeline["commitments"]
    assert [(item["label"], item["start_at"], item["end_at"]) for item in (evening, call)] == [
        ("Synthetic evening", "2026-03-08T07:30:00Z", "2026-03-08T09:30:00Z"),
        ("Synthetic early call", "2026-03-08T10:30:00Z", "2026-03-08T10:45:00Z"),
    ]
    for item in (evening, call):
        assert item["timing"] == "known"
        assert item["prep_at"] == item["start_at"]
        assert item["leave_at"] is None
    if calendar_fails:
        # Valid events from one source do not prove the failed calendar was empty.
        assert timeline["usable_intervals"] == []
        assert "trailing_interval" not in timeline
    else:
        assert timeline["usable_intervals"] == [
            {"start": _PORTLAND_DAY[0], "end": "2026-03-08T07:30:00Z", "before_id": evening["id"]},
            {"start": "2026-03-08T09:30:00Z", "end": "2026-03-08T10:30:00Z", "before_id": call["id"]},
        ]
        assert timeline["trailing_interval"] == {
            "start": "2026-03-08T10:45:00Z", "end": _PORTLAND_DAY[1], "boundary": "day_end",
        }
    # NYC weather must not decorate a travel snapshot.
    for key in ("weather_advice", "return_weather_advice", "weather_conditions"):
        assert key not in document
    for private in ("raw-evening", "raw-after-gap", _CAL.id, "synthetic-access",
                    "Synthetic studio", "synthetic-conference", context.generation):
        assert private.encode() not in body

    # Control: the same forecast does enrich a snapshot published outside travel.
    control = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(), weather_policy=WeatherPolicy(),
    )
    enriched = json.loads(control.publish(
        _PORTLAND, handed_off.sources, weather_forecast=forecast, advice_forecast=forecast,
    ).body)
    assert "weather_conditions" in enriched


def test_verified_empty_travel_calendar_has_a_whole_day_trailing_interval(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    set_travel(config, _PORTLAND)
    context = today_service.travel_context(config)

    def upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if request.method == "POST" and url == _TOKEN_URL:
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        if request.method == "GET" and url == _CALENDAR_URL:
            return httpx.Response(200, json={"items": []})
        pytest.fail(f"unexpected synthetic upstream request: {request.method} {url}")

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    collected = today_service.collect(config, {}, context)
    store = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    body = store.publish(context.timezone, collected.sources, context=context).body
    timeline = json.loads(body)["timeline"]
    assert timeline["availability"] == "available"
    assert timeline["commitments"] == timeline["usable_intervals"] == []
    assert timeline["trailing_interval"] == {
        "start": _PORTLAND_DAY[0], "end": _PORTLAND_DAY[1], "boundary": "day_end",
    }


def test_pending_rearm_skips_alarm_reads_until_the_wake_is_republished(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.calendars = []  # Isolate the alarm source.
    set_travel(config, _PORTLAND)
    clear_travel(config)
    context = today_service.travel_context(config)
    assert (context.timezone, context.traveling, context.rearm_pending) == (
        today_service.ZONE, False, True,
    )
    calls: list[str] = []

    def upstream(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json=[])

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    assert today_service.collect(config, {}, context).alarm == AlarmEvidence()
    assert calls == []

    # Stale evidence handed to publication is dropped too, not displayed.
    evidence = AlarmEvidence(planned=PlannedObservation(
        _NOW, _NOW + timedelta(minutes=2), "scheduled", "wake", _at("2026-03-08T12:00:00Z"),
    ))
    store = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(),
        read_context=lambda: today_service.travel_context(config),
    )
    pending = json.loads(store.publish(context.timezone, (), alarm=evidence, context=context).body)
    assert pending["alarm"]["planned"]["state"] == "unknown"
    assert pending["alarm"]["planned"]["wake_at"] is None
    control = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    shown = json.loads(control.publish(context.timezone, (), alarm=evidence).body)
    assert shown["alarm"]["planned"]["state"] == "scheduled"

    # Once rearmed, the same configuration reads HA again.
    mark_rearmed(config, context.generation)
    rearmed = today_service.travel_context(config)
    assert (rearmed.traveling, rearmed.rearm_pending) == (False, False)
    # The snapshot published while pending belongs to a different state.
    assert store.current_context() == rearmed
    assert store.read() is None
    today_service.collect(config, {}, rearmed)
    assert calls == [_HA_URL]


def test_snapshot_store_blocks_obsolete_generation_and_unknown_state() -> None:
    first = SnapshotContext(_PORTLAND, "a" * 32, traveling=True, rearm_pending=False)
    second = SnapshotContext(_PORTLAND, "b" * 32, traveling=True, rearm_pending=False)
    current: list[SnapshotContext | None] = [first]
    store = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(), read_context=lambda: current[0],
    )
    day = waking_day(_NOW, _PORTLAND)
    source = SourceObservation(
        _CAL.id, _NOW, _NOW + timedelta(minutes=2),
        commitments=(Commitment("synthetic-occurrence", _at("2026-03-08T07:30:00Z"),
                                _at("2026-03-08T09:30:00Z")),),
    )
    assert day.start == _at(_PORTLAND_DAY[0])

    published = store.publish(_PORTLAND, (source,), context=first)
    assert store.read() is published

    # A new generation (e.g. travel set again) discards the old snapshot and
    # refuses to publish evidence collected under it.
    current[0] = second
    assert store.current_context() == second
    assert store.read() is None
    with pytest.raises(ValueError):
        store.publish(_PORTLAND, (source,), context=first)
    assert store.read() is None
    # The snapshot's timezone must be the context's own.
    with pytest.raises(ValueError):
        store.publish(today_service.ZONE, (source,), context=second)
    assert store.publish(_PORTLAND, (source,), context=second) is store.read()

    # Unreadable or invalid travel state: nothing is safe to serve or publish.
    current[0] = None
    assert store.current_context() is None
    assert store.read() is None
    with pytest.raises(ValueError):
        store.publish(_PORTLAND, (source,), context=second)
    assert store.read() is None


def test_service_never_publishes_evidence_from_a_previous_travel_generation(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = today_service.travel_context(config)
    nyc_day = waking_day(_NOW, today_service.ZONE)
    stale = today_service.Collection(
        (SourceObservation(
            _CAL.id, _NOW, _NOW + timedelta(minutes=2), covered_day=nyc_day,
            commitments=(Commitment(
                "synthetic-home-shift", _at("2026-03-08T07:00:00Z"), _at("2026-03-08T07:45:00Z"),
                mode="remote", prep_at=_at("2026-03-08T06:45:00Z"),
            ),),
        ),),
        AlarmEvidence(planned=PlannedObservation(
            _NOW, _NOW + timedelta(minutes=2), "scheduled", "wake", _at("2026-03-08T12:00:00Z"),
        )),
        home,
    )
    # Control: the stale evidence is otherwise publishable, so a missing
    # snapshot below can only come from the generation check.
    control = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    control.publish(today_service.ZONE, stale.sources, alarm=stale.alarm, context=home)
    published_store: SnapshotStore | None = None
    reads: list[bytes | None] = []
    collections = 0

    @contextmanager
    def serve(_path: Path, store: SnapshotStore, *, reader_gid: int | None) -> Iterator[None]:
        nonlocal published_store
        published_store = store
        yield

    def refresh(_args: Namespace, stopping: ThreadEvent) -> today_service.Collection:
        nonlocal collections
        collections += 1
        assert published_store is not None
        current = published_store.read()
        reads.append(current.body if current is not None else None)
        if collections == 1:
            # Travel begins while the home collection is in flight.
            set_travel(config, _PORTLAND)
        if collections >= 3:
            stopping.set()
        return stale

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(today_service, "_refresh", refresh)
    monkeypatch.setattr(today_service, "REFRESH_INTERVAL", 0)
    monkeypatch.setattr(today_service, "TodayServer", serve)
    monkeypatch.setattr("commutecompass.today.service.signal.signal", lambda *_: None)

    today_service._run(
        Namespace(socket_path=tmp_path / "today.sock", reader_group=None), config,
        sleep_goal_minutes=480,
    )

    assert collections == 3
    first, second, third = reads
    assert first is None
    assert second is None  # The in-flight home evidence was never installed.
    assert third is not None
    document = json.loads(third)
    assert document["timezone"] == _PORTLAND
    timeline = document["timeline"]
    assert timeline["availability"] == "unavailable"
    assert timeline["commitments"] == timeline["usable_intervals"] == []
    assert "trailing_interval" not in timeline
    assert document["alarm"]["planned"]["state"] == "unknown"
    assert b"synthetic-home-shift" not in third


@pytest.mark.parametrize("change", ["travel", "unknown"])
def test_published_home_snapshot_is_unreadable_as_soon_as_travel_state_changes(
    config: Config, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str,
) -> None:
    # The HTTP hot path must not keep serving a home snapshot for up to a
    # refresh while a collection is in flight. Neither the loop's next
    # ``current_context`` nor another publication may be required to hide it.
    home = today_service.travel_context(config)
    evidence = today_service.Collection(
        (SourceObservation(
            _CAL.id, _NOW, _NOW + timedelta(minutes=2),
            covered_day=waking_day(_NOW, today_service.ZONE),
            commitments=(Commitment(
                "synthetic-home-shift", _at("2026-03-08T07:00:00Z"), _at("2026-03-08T07:45:00Z"),
                mode="remote", prep_at=_at("2026-03-08T06:45:00Z"),
            ),),
        ),),
        AlarmEvidence(),
        home,
    )
    state = Path(config.paths.db_path).resolve()
    state = state.with_name(f".{state.name}.travel.json")
    published_store: SnapshotStore | None = None
    observed: list[bytes | None] = []
    collections = 0

    @contextmanager
    def serve(_path: Path, store: SnapshotStore, *, reader_gid: int | None) -> Iterator[None]:
        nonlocal published_store
        published_store = store
        yield

    def refresh(_args: Namespace, stopping: ThreadEvent) -> today_service.Collection:
        nonlocal collections
        collections += 1
        if collections == 1:
            return evidence
        # Second refresh: the home snapshot is installed and the loop already
        # synced its context. Change the state mid-refresh and read at once.
        assert published_store is not None
        before = published_store.read()
        observed.append(before.body if before is not None else None)
        if change == "travel":
            set_travel(config, _PORTLAND)
        else:
            state.write_text("not a travel state", encoding="utf-8")
        after = published_store.read()
        observed.append(after.body if after is not None else None)
        # Stop before returning so the loop neither syncs nor publishes again.
        stopping.set()
        return evidence

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
    monkeypatch.setattr(today_service, "_refresh", refresh)
    monkeypatch.setattr(today_service, "REFRESH_INTERVAL", 0)
    monkeypatch.setattr(today_service, "TodayServer", serve)
    monkeypatch.setattr("commutecompass.today.service.signal.signal", lambda *_: None)

    today_service._run(
        Namespace(socket_path=tmp_path / "today.sock", reader_group=None), config,
        sleep_goal_minutes=480,
    )

    assert collections == 2
    before_body, after_body = observed
    assert before_body is not None  # Control: home snapshot was being served.
    assert json.loads(before_body)["timezone"] == today_service.ZONE
    assert after_body is None
