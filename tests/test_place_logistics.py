"""Exercise timing from Markdown through resolution and the physical planner."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import httpx
import pytest
from test_places import _note, _registry, places, store  # noqa: F401
from test_planner import config, origin, prep_config  # noqa: F401
from test_routing import _transit_step, _walk_step
from test_scheduling_coverage import (
    _CROSSING_START,
    _EARLY_CAL,
    _NEXT,
    _NOW,
    _GooglePages,
    _row,
    google,  # noqa: F401
    ha_push,  # noqa: F401
)
from test_scheduling_coverage import (
    _at as _nov,
)
from test_scheduling_coverage import (
    config as scheduling_config,  # noqa: F401
)
from test_today_collector import _client_for

from commutecompass.config import Config
from commutecompass.format import format_leave_ping, format_prep_ping
from commutecompass.jobs import morning, tomorrow
from commutecompass.jobs.poll import _retain_replan_safety
from commutecompass.models import Event, Plan, Route, TransitLeg, ZoneInfo
from commutecompass.planner import plan_event
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ
from commutecompass.today import Commitment, waking_day
from commutecompass.today.calendar import observe_calendar
from commutecompass.today.planning import observe_timing
from commutecompass.venues import VenueRegistry


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 5, 8, hour, minute, tzinfo=NYC_TZ)


@pytest.mark.parametrize(("timing", "zone", "target", "prep"), [
    pytest.param("entry_minutes: 5\narrival_buffer_minutes: 10\nprep_minutes: 30",
                 False, _at(9, 45), _at(8, 35), id="station-walk-once"),
    pytest.param("entry_minutes: 0\narrival_buffer_minutes: 10\nprep_minutes: 0",
                 False, _at(9, 50), _at(9, 5), id="already-routed-walk-zero-prep"),
    pytest.param("entry_minutes: -1\narrival_buffer_minutes: 241\nprep_minutes: 240",
                 False, _at(10), _at(5, 5), id="invalid-allowances-keep-max-prep"),
    pytest.param("entry_minutes: 5\narrival_buffer_minutes: 0\nprep_minutes: true",
                 False, _at(9, 55), _at(8, 45), id="boolean-prep-keeps-entry"),
    pytest.param("entry_minutes: 5\narrival_buffer_minutes: 10\nprep_minutes: 30",
                 True, _at(10), _at(8, 45), id="zone-beats-note"),
])
def test_only_winning_note_changes_schedule(
    places: Path, store: Store, config: Config, timing: str, zone: bool,  # noqa: F811
    target: datetime, prep: datetime,
) -> None:
    _note(places, "Annex", "station: Example Terminal\nprep_minutes: 90\nentry_minutes: 60")
    _note(places, "Studio", f"""station: Example Terminal
aliases: [Rehearsal Hall]
{timing}
entrance: PrivateDoor
indoor_waiting: PrivateLobby
packing_list: [PrivateBag]""")
    zones = {"rehearsal hall": ZoneInfo(name="Example Terminal", lat=1, lon=2)} if zone else None
    event = Event(id="e", calendar_id="test-cal", calendar_name="Test", title="Practice",
                  start=_at(10), end=_at(11), location_raw="Rehearsal Hall")
    legs = [
        TransitLeg(mode="TRANSIT", depart_at=_at(9, 10), arrive_at=_at(9, 35),
                   duration_seconds=1500, summary="Train"),
        TransitLeg(mode="WALKING", depart_at=_at(9, 35), arrive_at=_at(9, 40),
                   duration_seconds=300, summary="Walk to endpoint"),
    ]
    route = Route(legs=legs, depart_at=_at(9, 10), arrive_at=_at(9, 40), total_duration_seconds=1800)
    with (
        patch("commutecompass.planner.now_nyc", return_value=_at(7)),
        patch("commutecompass.geocode.geocode", side_effect=AssertionError("unexpected geocode")),
        patch("commutecompass.routing.plan_route", return_value=route) as request,
    ):
        plan = plan_event(event, config, _registry(places), store, MagicMock(), ha_zones=zones)

    assert plan.error is None
    assert request.call_args.kwargs["destination"].value == "Example Terminal"
    assert request.call_args.kwargs["arrival_time"] == target
    assert (plan.event.start, plan.event.end) == (_at(10), _at(11))
    assert (plan.leave_at, plan.prep_at) == (_at(9, 5), prep)
    store.upsert_plan(plan)
    saved = store.get_plan(event.id)
    assert saved is not None
    assert (saved.leave_at, saved.prep_at) == (_at(9, 5), prep)
    assert "Private" not in saved.model_dump_json() + format_prep_ping(saved) + format_leave_ping(saved)


def test_late_alternative_and_wrong_target_cache_are_not_reused(
    places: Path, store: Store, config: Config, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    event = Event(id="class", calendar_id="test-cal", calendar_name="Test", title="Class",
                  start=_at(10), end=_at(11), location_raw="Studio")
    _note(places, "Studio", "address: Example Hall\nentry_minutes: 15\nentrance: PrivateDoor")
    targets: list[str] = []

    def directions(request: httpx.Request) -> httpx.Response:
        targets.append(request.url.params["arrival_time"])
        assert "PrivateDoor" not in str(request.url)
        if len(targets) > 1:
            return httpx.Response(503)
        # The faster direct train wins on score alone, but misses 09:45.
        return httpx.Response(200, json={"status": "OK", "routes": [
            {"legs": [{"departure_time": {"value": int(_at(9, 30).timestamp())},
                       "arrival_time": {"value": int(_at(9, 50).timestamp())},
                       "duration": {"value": 1200}, "steps": [_transit_step("A", 1200)]}]},
            {"legs": [{"departure_time": {"value": int(_at(9, 10).timestamp())},
                       "arrival_time": {"value": int(_at(9, 40).timestamp())},
                       "duration": {"value": 1800}, "steps": [_transit_step("B"), _walk_step()]}]},
        ]})

    monkeypatch.setattr(httpx, "Client", _client_for(directions))
    monkeypatch.setattr("commutecompass.planner.now_nyc", lambda: _at(7))

    def plan() -> Plan:
        return plan_event(event, config, _registry(places), store, MagicMock())

    live = plan()
    assert live.route is not None and live.route.provider_route_index == 1
    assert live.depart_at == _at(9, 10)
    cached = plan()
    assert cached.route is not None and cached.route.from_cache
    assert cached.depart_at == _at(9, 15)  # Reuse duration, not the old train departure.
    _note(places, "Studio", "address: Example Hall\nentry_minutes: 20")
    with patch("commutecompass.routing.estimate_route", return_value=None) as estimate:
        changed = plan()
    assert changed.error == "no_route"
    assert estimate.call_args.args[2] == _at(9, 40)
    assert targets == [str(int(t.timestamp())) for t in (_at(9, 45), _at(9, 45), _at(9, 40))]


def test_default_policy_recurring_trip_reuses_cached_duration_next_week(
    places: Path, store: Store, config: Config,  # noqa: F811
) -> None:
    # No coordinates for a distance estimate and no place-specific arrival policy.
    _note(places, "Studio", "address: Example Hall")
    venues = _registry(places)
    first = Event(id="class_20260508", recurring_event_id="class", calendar_id="test-cal",
                  calendar_name="Test", title="Class", start=_at(10), end=_at(11),
                  location_raw="Studio")
    later = first.model_copy(update={
        "id": "class_20260515", "start": _at(10).replace(day=15), "end": _at(11).replace(day=15),
    })
    route = Route(legs=[], depart_at=_at(9, 10), arrive_at=_at(9, 40), total_duration_seconds=1800)
    with (
        patch("commutecompass.timeutil.now_nyc", return_value=_at(7)) as clock,
        patch("commutecompass.planner.now_nyc", clock),
        patch("commutecompass.routing.plan_route", side_effect=[route, None]),
    ):
        live = plan_event(first, config, venues, store, MagicMock())
        assert live.depart_at == _at(9, 10)
        clock.return_value = _at(7).replace(day=15)
        cached = plan_event(later, config, venues, store, MagicMock())

    assert cached.error is None
    assert cached.route is not None and cached.route.approximate and cached.route.from_cache
    assert cached.depart_at == _at(9, 30).replace(day=15)
    assert cached.leave_at == _at(9, 25).replace(day=15)
    assert cached.prep_at == _at(9, 5).replace(day=15)


def test_estimated_trip_across_fall_back_uses_elapsed_minutes(
    places: Path, store: Store, config: Config,  # noqa: F811
) -> None:
    _note(places, "Studio", "address: Example Hall\nentry_minutes: 15\nprep_minutes: 30")
    # Second 01:10 EST is 06:10 UTC. The adjusted target is the first 01:55 EDT.
    start = _nov(1, 1, 10).replace(fold=1)
    event = Event(id="night", calendar_id="test-cal", calendar_name="Test", title="Night",
                  start=start, end=_nov(1, 2), location_raw="Studio")
    estimate = Route(legs=[], depart_at=_nov(1, 1, 25), arrive_at=_nov(1, 1, 55),
                     total_duration_seconds=1800, approximate=True)
    with (
        patch("commutecompass.planner.now_nyc", return_value=_nov(1, 0)),
        patch("commutecompass.routing.plan_route", return_value=None) as request,
        patch("commutecompass.routing.estimate_route", return_value=estimate),
    ):
        plan = plan_event(event, config, _registry(places), store, MagicMock())
    target = request.call_args.kwargs["arrival_time"]
    assert target.astimezone(UTC) == datetime(2026, 11, 1, 5, 55, tzinfo=UTC)
    assert plan.depart_at and plan.leave_at and plan.prep_at
    assert plan.depart_at.astimezone(UTC) == datetime(2026, 11, 1, 5, 25, tzinfo=UTC)
    assert plan.leave_at.astimezone(UTC) == datetime(2026, 11, 1, 5, 20, tzinfo=UTC)
    assert plan.prep_at.astimezone(UTC) == datetime(2026, 11, 1, 4, 50, tzinfo=UTC)


def test_poll_does_not_restore_legacy_interval_over_new_note_policy(
    places: Path, store: Store, config: Config,  # noqa: F811
) -> None:
    event = Event(id="e", calendar_id="test-cal", calendar_name="Test", title="Practice",
                  start=_at(10), end=_at(11), location_raw="Studio")
    route = Route(legs=[], depart_at=_at(9, 10), arrive_at=_at(9, 40), total_duration_seconds=1800)
    with (
        patch("commutecompass.planner.now_nyc", return_value=_at(7)),
        patch("commutecompass.routing.plan_route", return_value=route),
    ):
        _note(places, "Studio", "address: Example Hall")
        original = plan_event(event, config, _registry(places), store, MagicMock())
        _note(places, "Studio", "address: Example Hall\nprep_minutes: 30")
        changed = plan_event(event, config, _registry(places), store, MagicMock())
    legacy = Plan.model_validate_json(original.model_dump_json(exclude={
        "manual_prep_us": True, "event": {"location_resolved": {"timing"}},
    }))
    legacy.prep_at = _at(8, 25)  # Old 40-minute interval without adjustment history.
    assert _retain_replan_safety(legacy, original).prep_at == _at(8, 25)
    assert _retain_replan_safety(legacy, changed).prep_at == _at(8, 35)


def test_note_edit_across_four_reconciles_one_adjusted_prep(
    places: Path, scheduling_config: Config, google: _GooglePages, ha_push: Mock,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = scheduling_config
    cfg.paths.places_dir = str(places)
    db = Store(cfg.paths.db_path)
    db.init_schema()
    row = {**_row("early", _CROSSING_START), "location": "Studio"}
    pages, _ = google
    pages[_EARLY_CAL, _NEXT] = {"items": [row]}
    monkeypatch.setattr("commutecompass.planner.now_nyc", lambda: _NOW)
    day = waking_day(_NOW, "America/New_York")

    def today() -> Commitment:
        venues = VenueRegistry.load(Path(cfg.paths.venues_file), str(places))
        source = observe_calendar(
            cfg.calendars[0], day, timedelta(hours=2), clock=lambda: _NOW,
            fetch_page=lambda *_: {"items": [row]},
            plan=lambda event: observe_timing(event, cfg, venues, lambda: _NOW),
        )
        (item,) = source.commitments
        return item

    def edit(entry: int, entrance: str) -> None:
        _note(places, "Studio", f"address: Example Hall\nentry_minutes: {entry}\n"
              f"prep_minutes: 30\nentrance: {entrance}")

    initial = Route(legs=[], depart_at=_nov(5, 3, 35), arrive_at=_nov(5, 4, 5),
                    total_duration_seconds=1800)
    earlier = Route(legs=[], depart_at=_nov(5, 3, 25), arrive_at=_nov(5, 3, 55),
                    total_duration_seconds=1800)
    live = Mock(return_value=initial)
    monkeypatch.setattr("commutecompass.routing.plan_route", live)
    monkeypatch.setattr("commutecompass.today.planning.plan_route", live)
    edit(5, "PrivateDoor")
    assert today().prep_at == _nov(5, 3)
    assert live.call_args.args[2] == _nov(5, 4, 5)
    morning.run(cfg, silent=True)
    saved = db.get_plan("early")
    assert saved is not None and saved.prep_at == _nov(5, 3)
    assert db.shift_prep(saved, _NOW, minutes=10) is not None
    edit(5, "PrivateLobby")
    assert today().prep_at == _nov(5, 2, 50)  # Advisory-only edits do not invalidate timing.

    edit(15, "PrivateLobby")
    live.return_value = earlier
    stale = today()
    assert stale.prep_at is stale.leave_at is None
    tomorrow.run(cfg)
    ha_push.assert_called_once()
    assert datetime.fromisoformat(ha_push.call_args.kwargs["data"]["alarm_at"]) == _nov(5, 2, 40)
    assert live.call_args.kwargs["arrival_time"] == _nov(5, 3, 55)
    assert today().prep_at is None  # Tomorrow cannot authorize stale saved reminders.

    morning.run(cfg, silent=True)
    morning.run(cfg, silent=True)  # A repeated refresh must not compound the manual shift.
    current = today()
    assert (current.prep_at, current.leave_at) == (_nov(5, 2, 40), _nov(5, 3, 20))
    active = db.pending_pings(before=_NEXT)
    assert [(ping.kind, ping.fire_at) for ping in active] == [
        ("prep", _nov(5, 2, 40)), ("leave", _nov(5, 3, 20)),
    ]
    assert all("Private" not in ping.message for ping in active)
