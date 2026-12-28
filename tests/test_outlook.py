"""Synthetic horizon refreshes and private, elapsed-time availability searches."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_today_collector import (
    _CAL,
    _NOW,
    _client_for,
    _event_row,
    config,  # noqa: F401 - shared synthetic planner and OAuth fixture
)

from commutecompass.config import Config
from commutecompass.models import Event, Plan, Route
from commutecompass.store import Store
from commutecompass.today import Commitment, outlook_collect, planning
from commutecompass.today.anchors import anchor
from commutecompass.today.companion import from_outlook
from commutecompass.today.outlook import Outlook, collect_outlook
from commutecompass.today.snapshot import SnapshotContext

_at = datetime.fromisoformat
_CONTEXT = SnapshotContext("America/New_York", "private-generation", False, False)
_BLOCKS = "private-blocks"


def _window(start: str, end: str) -> dict[str, str]:
    return {"start_at": start, "end_at": end}


def _days(forecast: Outlook, now: datetime = _NOW, minutes: int = 1) -> list[dict[str, Any]]:
    days = json.loads(json.dumps(forecast.document(now, minutes)))["days"]
    assert isinstance(days, list) and all(isinstance(day, dict) for day in days)
    return days


@dataclass
class _Feed:
    cfg: Config
    events: list[dict[str, Any]] = field(default_factory=list)
    blocks: list[dict[str, Any]] = field(default_factory=list)
    fail_second: str | None = None
    pages: list[tuple[str, str | None]] = field(default_factory=list)
    directions: list[httpx.QueryParams] = field(default_factory=list)
    leg: dict[str, object] = field(default_factory=dict)

    def upstream(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        if url.host == "oauth2.googleapis.com":
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        if url.host == "maps.googleapis.com":
            self.directions.append(url.params)
            return httpx.Response(200, json={"status": "OK", "routes": [{"legs": [self.leg]}]})
        calendar = url.path.split("/")[-2]
        token = url.params.get("pageToken")
        self.pages.append((calendar, token))
        if calendar == self.fail_second:
            if token is not None:
                raise httpx.ReadTimeout("page lost")
            return httpx.Response(200, json={"items": [], "nextPageToken": "more"})
        rows = {_CAL.id: self.events, _BLOCKS: self.blocks}[calendar]
        ceiling = _at(url.params["timeMax"])
        items = [row for row in rows if _at(row["start"]["dateTime"]) < ceiling]
        return httpx.Response(200, json={"items": items})

    def collect(self, now: datetime = _NOW) -> Outlook:
        return collect_outlook(self.cfg, {_CAL.id: timedelta(hours=5)}, _BLOCKS, _CONTEXT, lambda: now)


@pytest.fixture
def feed(config: Config, monkeypatch: pytest.MonkeyPatch) -> _Feed:  # noqa: F811
    source = _Feed(config)
    monkeypatch.setattr(httpx, "Client", _client_for(source.upstream))
    return source


@pytest.mark.parametrize("calendar", [_CAL.id, _BLOCKS])
def test_lost_page_invalidates_whole_query_without_writing_schedule(feed: _Feed, calendar: str) -> None:
    feed.fail_second = calendar
    root = Path(feed.cfg.paths.db_path).parent
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    with pytest.raises(ValueError):
        feed.collect()
    assert (calendar, "more") in feed.pages
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_page_budget_shared_across_calendar_and_blocks(feed: _Feed, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(outlook_collect, "_MAX_PAGES", 1)
    with pytest.raises(ValueError):
        feed.collect()
    assert feed.pages == [(_CAL.id, None)]


def test_day_fifteen_adjusted_prep_closes_day_fourteen(feed: _Feed) -> None:
    # 04:10 local, with a saved adjustment moving prep back to 23:30 the night before.
    start, end = "2027-01-04T09:10:00Z", "2027-01-04T10:00:00Z"
    row = _event_row("private-occurrence", start, end, location="Zoom")
    feed.events.append(row)
    event = Event(
        id=row["id"], calendar_id=_CAL.id, calendar_name=_CAL.name, title=row["summary"],
        start=_at(start), end=_at(end), virtual=True, calendar_virtual=True,
        location_raw="Zoom", location_effective="Zoom",
    )
    store = Store(feed.cfg.paths.db_path)
    plan = Plan(event=event, prep_at=_at("2027-01-04T08:55:00Z"))
    assert store.reconcile_morning_plan(plan, _NOW, expected=None)
    assert store.shift_prep(plan, _NOW, minutes=265) is not None
    days = _days(feed.collect())
    assert len(days) == 14
    assert days[-1]["end_at"] == "2027-01-04T09:00:00Z"
    assert days[-1]["windows"] == [_window("2027-01-03T14:00:00Z", "2027-01-04T04:30:00Z")]


@pytest.mark.parametrize("case", ["verified", "duration-only", "return-budget", "plan-budget"])
def test_return_requires_fresh_travel_from_endpoint_at_release(
    feed: _Feed, monkeypatch: pytest.MonkeyPatch, case: str,
) -> None:
    start, end = "2026-12-21T22:00:00Z", "2026-12-21T23:00:00Z"
    feed.events.append(_event_row("private-event", start, end, location="Synthetic studio"))
    outbound = Route(legs=[], depart_at=_at("2026-12-21T21:50:00Z"), arrive_at=_at(start),
                     total_duration_seconds=600)
    calls: list[datetime] = []

    def route(_origin: object, _destination: object, arrival: datetime, *_: object) -> Route:
        calls.append(arrival)
        return outbound

    monkeypatch.setattr(planning, "plan_route", route)
    if case == "plan-budget":
        monkeypatch.setattr(outlook_collect, "_MAX_PLANS", 0)
    if case == "return-budget":
        monkeypatch.setattr(outlook_collect, "_MAX_RETURNS", 0)
    feed.leg = {"duration": {"value": 1800}, "end_address": "private-home"}
    if case != "duration-only":
        feed.leg.update({
            "departure_time": {"value": int(_at("2026-12-21T23:10:00Z").timestamp())},
            "arrival_time": {"value": int(_at("2026-12-21T23:40:00Z").timestamp())},
        })
    forecast = feed.collect()
    assert calls == ([] if case == "plan-budget" else [_at(start)])
    if case.endswith("budget"):
        assert not feed.directions
    else:
        (query,) = feed.directions
        assert query["origin"] == "Synthetic street address"
        assert query["destination"] == f"{feed.cfg.origin.lat},{feed.cfg.origin.lon}"
        assert query["departure_time"] == str(int(_at(end).timestamp()))
    first, second, *_ = _days(forecast)
    assert second["coverage"] == "complete" and second["windows"]
    if case == "verified":
        assert first["coverage"] == "complete"
        assert first["windows"][-1] == _window("2026-12-21T23:40:00Z", "2026-12-22T05:00:00Z")
    else:
        assert first["coverage"] == "partial"
        assert first["windows"] and all(_at(w["end_at"]) <= _at(start) for w in first["windows"])
    doc = forecast.document(_NOW)
    assert set(doc) == {"version", "forecast_id", "timezone", "observed_at", "expires_at", "days"}
    assert doc["timezone"] == "America/New_York" and doc["forecast_id"]
    assert set(first) == {"start_at", "end_at", "coverage", "windows"}
    for secret in ("Synthetic", "private-", _CAL.id, "synthetic-route-key"):
        assert secret not in json.dumps(doc)


def test_conflicting_home_departure_requires_onward_evidence(
    feed: _Feed, monkeypatch: pytest.MonkeyPatch,
) -> None:
    venues = Path(feed.cfg.paths.venues_file)
    entries = json.loads(venues.read_text())
    entries.append({
        "aliases": ["Synthetic theater"],
        "resolves_to": {"kind": "address", "value": "Synthetic theater address", "lat": 1, "lon": 1},
    })
    venues.write_text(json.dumps(entries))
    feed.events.extend([
        _event_row("studio", "2026-12-21T21:00Z", "2026-12-21T23:00Z", location="Synthetic studio"),
        _event_row("show", "2026-12-21T23:30Z", "2026-12-22T01:00Z", location="Synthetic theater"),
    ])

    def outbound(_origin: object, _destination: object, arrival: datetime, *_: object) -> Route:
        return Route(legs=[], depart_at=arrival - timedelta(minutes=10), arrive_at=arrival,
                     total_duration_seconds=600)

    returns: list[datetime] = []
    # Both returns are supported individually. The second home departure (18:20)
    # is impossible before the first return (18:40), and no direct leg is verified.
    def arrival(_client: object, _origin: str, destination: str, depart_at: datetime,
                *_: object) -> datetime | None:
        if destination != f"{feed.cfg.origin.lat},{feed.cfg.origin.lon}":
            return None
        returns.append(depart_at)
        return depart_at + timedelta(minutes=40)

    monkeypatch.setattr(planning, "plan_route", outbound)
    monkeypatch.setattr(outlook_collect, "departure_arrival", arrival)
    first, second, *_ = _days(feed.collect())
    assert _at("2026-12-21T23:00Z") in returns
    assert first["coverage"] == "partial"
    assert first["windows"] and all(w["end_at"] <= "2026-12-21T21:00:00Z" for w in first["windows"])
    assert second["coverage"] == "complete" and second["windows"]


def test_full_block_feed_not_display_slice(feed: _Feed) -> None:
    feed.blocks.extend(_event_row(str(i), "2026-12-21T17:00:00Z", "2026-12-21T18:00:00Z")
                       for i in range(32))
    feed.blocks.append(_event_row("last", "2026-12-21T19:00:00Z", "2026-12-21T20:00:00Z"))
    assert _days(feed.collect(), minutes=60)[0]["windows"] == [
        _window("2026-12-21T18:00:00Z", "2026-12-21T19:00:00Z"),
        _window("2026-12-21T20:00:00Z", "2026-12-22T05:00:00Z"),
    ]


@pytest.mark.parametrize(("now", "midnight", "rollover", "morning"), [
    ("2026-03-07T17:00:00Z", "2026-03-08T05:00:00Z", "2026-03-08T08:00:00Z", "2026-03-08T13:00:00Z"),
    ("2026-10-31T17:00:00Z", "2026-11-01T04:00:00Z", "2026-11-01T09:00:00Z", "2026-11-01T14:00:00Z"),
])
def test_sleep_spans_both_sides_of_local_rollover(
    feed: _Feed, now: str, midnight: str, rollover: str, morning: str,
) -> None:
    first, second, *_ = _days(feed.collect(_at(now)), _at(now))
    assert first["windows"] == [_window(now, midnight)]
    assert first["end_at"] == second["start_at"] == rollover
    assert second["windows"][0]["start_at"] == morning


@pytest.mark.parametrize("exception", ["closing", "required-wake"])
def test_unverified_exception_cannot_certify_ordinary_night(feed: _Feed, exception: str) -> None:
    # Use a later night so missing live manual-alarm evidence cannot mask the exception.
    if exception == "closing":
        feed.events.append(_event_row("late", "2026-12-24T02:00:00Z", "2026-12-24T04:00:00Z",
                                      summary="Closing shift", location="Zoom"))
    else:
        feed.cfg.alarm.enabled = True
        feed.cfg.alarm.wake_lead_minutes = 120
        feed.events.append(_event_row("early", "2026-12-24T14:15:00Z", "2026-12-24T15:00:00Z",
                                      location="Zoom"))
    evening, morning, independent = _days(feed.collect())[2:5]
    assert evening["coverage"] == "partial"
    assert evening["windows"] and evening["windows"][-1]["end_at"] < "2026-12-24T05:00:00Z"
    assert morning["coverage"] != "complete"
    assert independent["coverage"] == "complete"


def test_unknown_sleep_does_not_hide_verified_three_am_evening_anchor(feed: _Feed) -> None:
    now = _at("2026-03-07T17:00:00Z")
    start, end = "2026-03-08T03:00:00-04:00", "2026-03-08T03:45:00-04:00"
    feed.events.append(_event_row("early", start, end, location="Zoom"))
    forecast = feed.collect(now)
    evening = _days(forecast, now)[0]
    assert evening["coverage"] == "partial"
    assert not any(w["start_at"] <= "2026-03-08T01:00:00Z" < w["end_at"] for w in evening["windows"])

    evidence = from_outlook(forecast)
    (item,) = evidence.commitments
    result = anchor({
        "source": "outlook", "version": forecast.version, "kind": "evening_before",
        "occurrence_id": item.occurrence_id, "start_at": start, "end_at": end,
    }, evidence, now)
    assert result["status"] == "ok"
    assert result["anchor_at"] == "2026-03-08T01:00:00Z"  # 20:00 EST before the spring jump


def test_nested_protections_and_unknown_are_not_verified_empty() -> None:
    outer = Commitment("outer", _at("2026-12-21T18:00Z"), _at("2026-12-21T21:00Z"),
                       mode="remote", prep_at=_at("2026-12-21T17:30Z"))
    inner = Commitment("inner", _at("2026-12-21T19:00Z"), _at("2026-12-21T20:00Z"),
                       mode="remote", prep_at=_at("2026-12-21T18:50Z"))
    forecast = Outlook(
        "fixture", _NOW, _NOW + timedelta(minutes=2), _CONTEXT, (inner, outer),
        ((_at("2026-12-21T22:00Z"), _at("2026-12-23T09:00Z")),),
        ((_at("2026-12-23T09:00Z"), _at("2026-12-24T09:00Z")),),
    )
    first, empty, unknown, *_ = _days(forecast, minutes=60)
    assert first["windows"] == [_window("2026-12-21T21:00:00Z", "2026-12-21T22:00:00Z")]
    assert _days(forecast, minutes=61)[0]["windows"] == []
    assert empty["windows"] == unknown["windows"] == []
    assert empty["coverage"] == "complete" and unknown["coverage"] == "unknown"


@pytest.mark.parametrize(("start", "end"), [
    ("2026-03-08T01:30:00-05:00", "2026-03-08T03:30:00-04:00"),
    ("2026-11-01T01:30:00-04:00", "2026-11-01T01:30:00-05:00"),
])
def test_elapsed_fit_across_dst_clips_to_read_instant(start: str, end: str) -> None:
    # Isolate duration arithmetic from the collector's ordinary sleep policy.
    now = _at(start)
    forecast = Outlook("fixture", now, now + timedelta(minutes=2), _CONTEXT, (),
                       ((_at(end), _at(end) + timedelta(hours=4)),))
    assert len(_days(forecast, now, 60)[0]["windows"]) == 1
    assert _days(forecast, now + timedelta(seconds=1), 60)[0]["windows"] == []
    with pytest.raises(ValueError):
        forecast.document(now, 0)
