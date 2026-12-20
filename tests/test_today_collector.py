"""Today coverage and evidence handoff with synthetic upstream responses only."""

from __future__ import annotations

import io
import json
import pickle
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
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
from commutecompass.models import Event, Plan, ResolvedLocation, Route
from commutecompass.store import Store
from commutecompass.today import Commitment, SnapshotStore, WakingDay
from commutecompass.today import service as today_service
from commutecompass.today.calendar import Timing, commitment_id, observe_calendar
from commutecompass.today.schema import document_validator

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
    # The second page's appointment starts after 04:00 but its buffered prep
    # begins inside today's bounds. Neither a one-page read nor start-only
    # filtering can discover it.
    if timing == "dynamic-origin":
        config.home_assistant.enabled = True  # No trustworthy location evidence.
    physical = _event_row("raw-occurrence-id", "2026-12-22T09:10:00Z", "2026-12-22T10:00:00Z",
                          location="Synthetic studio")
    remote = _event_row("raw-remote-id", "2026-12-21T17:10:00Z", "2026-12-21T17:40:00Z",
                        hangoutLink="https://example.invalid/synthetic-conference")
    cancelled = {"id": "synthetic-cancelled", "status": "cancelled"}
    all_day = {"id": "synthetic-all-day", "start": {"date": "2026-12-21"},
               "end": {"date": "2026-12-22"}}
    depart, arrive = _at("2026-12-22T09:00:00Z"), _at("2026-12-22T09:10:00Z")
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
            location_effective="Synthetic studio", start=arrive, end=_at("2026-12-22T10:00:00Z"),
        )
        plan = Plan(event=event, route=route, leave_at=_at("2026-12-22T08:55:00Z"),
                    prep_at=_at("2026-12-22T08:25:00Z" if timing == "conflicting-plan"
                                else "2026-12-22T08:35:00Z"))
        store.upsert_plan(plan)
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
    if timing in {"manual-change", "dynamic-origin"}:
        assert route_calls == []
    else:
        assert route_calls == [("Synthetic street address", arrive)]

    # Exercise the same restricted reader as the service, then publish its
    # typed result. No subprocess or external socket is necessary at this layer.
    handed_off = today_service._read_worker_result(io.BytesIO(pickle.dumps(collected)))
    snapshots = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    body = snapshots.publish(today_service.ZONE, handed_off.sources, alarm=handed_off.alarm).body
    timeline = json.loads(body)["timeline"]
    for private in ("raw-occurrence-id", "raw-remote-id", _CAL.id, _CAL.name, "Synthetic provider",
                    "Synthetic studio", "Synthetic street address", "synthetic-conference",
                    "synthetic-secret", "synthetic-access", '"lat"', '"lon"'):
        assert private.encode() not in body
    remote_wire = timeline["commitments"][0]
    assert (remote_wire["mode"], remote_wire["prep_at"], remote_wire["leave_at"]) == (
        "remote", "2026-12-21T16:55:00Z", None,
    )
    assert remote_wire["label"] is None
    if timing != "verified":
        assert timeline["availability"] == "partial"
        assert timeline["usable_intervals"] == []
    else:
        assert timeline["availability"] == "available"
        _, commute = timeline["commitments"]
        assert (commute["start_at"], commute["end_at"]) == (
            "2026-12-22T09:10:00Z", "2026-12-22T10:00:00Z",
        )
        assert (commute["mode"], commute["prep_at"], commute["leave_at"]) == (
            "in_person", "2026-12-22T08:35:00Z", "2026-12-22T08:55:00Z",
        )
        assert commute["label"] is None
        assert timeline["usable_intervals"] == [
            {"start": "2026-12-21T09:00:00Z", "end": "2026-12-21T16:55:00Z",
             "before_id": remote_wire["id"]},
            {"start": "2026-12-21T17:40:00Z", "end": "2026-12-22T08:35:00Z",
             "before_id": commute["id"]},
        ]


def test_collector_handoff_keeps_ha_observation_time_and_timeline_independent(
    config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    config.calendars = []  # no calendar fetch or token refresh in this case
    config.alarm = AlarmConfig(enabled=True)
    config.home_assistant.enabled = True
    config.home_assistant.base_url = "https://ha.example.invalid"
    config.home_assistant_token = "synthetic-ha-token"
    alarm = config.alarm

    def upstream(request: httpx.Request) -> httpx.Response:
        assert request.method == "GET"
        assert str(request.url) == "https://ha.example.invalid/api/states"
        assert request.headers["Authorization"] == "Bearer synthetic-ha-token"
        return httpx.Response(200, json=[
            {"entity_id": alarm.enabled_entity, "state": "on"},
            {"entity_id": alarm.next_alarm_entity, "state": "2026-12-22T12:00:00Z",
             "last_updated": "2026-12-21T16:41:00Z", "attributes": {"kind": "wake"}},
            {"entity_id": alarm.wake_utc_entity, "state": "2026-12-22T12:00:00Z"},
            {"entity_id": alarm.nap_utc_entity, "state": "1970-01-01T00:00:00Z"},
            {"entity_id": alarm.skipped_utc_entity, "state": "1970-01-01T00:00:00Z"},
        ])

    monkeypatch.setattr(today_service, "_clock", lambda: _NOW)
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
    assert document["alarm"]["planned"] == {
        "state": "scheduled", "kind": "wake", "wake_at": "2026-12-22T12:00:00Z",
        "deadline_at": None, "observed_at": "2026-12-21T16:41:00Z",
        "expires_at": "2026-12-21T16:44:00Z",
    }
    assert document["alarm"]["phone"]["state"] == "unknown"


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
