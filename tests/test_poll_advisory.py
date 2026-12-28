"""Replay service announcements through the real poll, SQLite outbox and retry claims."""
from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from test_backup_routes import _at, _candidate, _live, important  # noqa: F401
from test_planner import (  # noqa: F401
    _IDENTITY,
    config,
    event,
    nyc_now,
    origin,
    prep_config,
    resolved_location,
)
from test_routing import _walk_step

from commutecompass.alarm import wake_for_day
from commutecompass.backups import capture_backups
from commutecompass.config import Config
from commutecompass.gtfs_bridge import ValidationResult
from commutecompass.jobs.poll import _schedule_pings_for_plan, run
from commutecompass.models import Alert, Event, Origin, Plan, ResolvedLocation, TransitLeg
from commutecompass.mta import AlertBatch, select_actionable_alerts
from commutecompass.notify import TelegramNotifier
from commutecompass.store import Store
from commutecompass.timeutil import logical_day_window


def _closure(line: str) -> Alert:
    return Alert(id=f"closed-{line}", header=f"No service on {line}", description="",
                 severity="SEVERE", affected_routes={line}, affected_systems={"MTA Subway"},
                 active_periods=[(_at(11), None)])


def _verified(leg: TransitLeg, step: object, index: object) -> ValidationResult:
    # Stand in only for the offline bridge, not route capture or the claim-time checks.
    identity = {**_IDENTITY, "gtfs_route_id": leg.line, "gtfs_trip_id": f"trip-{leg.line}"}
    return ValidationResult(leg=leg.model_copy(update=identity))


@pytest.fixture
def trip(important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
         request: pytest.FixtureRequest) -> Plan:
    scenario = getattr(request, "param", None)
    departure = _at(13, 5) if scenario == "compatible" else _at(12, 5)
    preferred = _candidate("BD", 20, departure)
    if scenario == "uncovered-transfer":
        transfer = preferred["legs"][0]["steps"][1]
        transfer["transit_details"]["line"]["vehicle"]["type"] = "BUS"
    with (
        patch("commutecompass.backups.GtfsIndex.open"),
        patch("commutecompass.routing.validate_leg", side_effect=_verified),
        patch("commutecompass.backups.validate_leg", side_effect=_verified),
    ):
        routes: list[Any] = [_candidate("A", 10), preferred, _candidate("CE", 24, departure)]
        if scenario == "malformed":
            routes.insert(0, None)
        return _live(important, event, resolved_location, routes)


def _seed(cfg: Config, plan: Plan, *, unchanged: bool = False) -> Store:
    store = Store(cfg.paths.db_path)
    old = plan
    if not unchanged:
        destination = plan.event.location_resolved
        assert destination is not None
        old = _live(cfg, plan.event, destination, [_candidate("A", 10, _at(13, 15))])
    store.upsert_plan(old, now=_at(10))
    _schedule_pings_for_plan(old, store, _at(10))
    return store


def _poll(cfg: Config, planner: MagicMock, now: datetime, *lines: str,
          observed: datetime | None = None, delivered: bool = True) -> list[str]:
    notifier = MagicMock(spec=TelegramNotifier)
    notifier.send.return_value = delivered
    snapshot = AlertBatch([_closure(line) for line in lines],
                          coverage={"MTA Subway": observed or now})
    run(cfg, store=Store(cfg.paths.db_path), now_fn=lambda: now, notifier=notifier,
        fetch_alerts_fn=lambda **kw: snapshot, select_alerts_fn=select_actionable_alerts,
        plan_event_fn=planner)
    return [call.args[0] for call in notifier.send.call_args_list]


@pytest.mark.parametrize("trip,lines", [
    ("closed-transfer", ("A", "D")), ("uncovered-transfer", ("A",)),
], indirect=["trip"])
def test_unsafe_transfer_skips_first_backup_and_coalesces_urgent_action(
    important: Config, trip: Plan, lines: tuple[str, ...],  # noqa: F811
) -> None:
    store = _seed(important, trip)
    planner = MagicMock(return_value=trip)
    assert [route.legs[0].line for route in trip.backups] == ["B", "C"]
    # Only the subway feed succeeded. The second boarding is either closed or uncovered.
    message, = _poll(important, planner, _at(12), *lines)
    assert "Service Change" in message and message.count("Leave now") == 1
    assert "MTA Subway C" in message and "MTA Subway E" in message
    assert "MTA Subway B" not in message and "Leave by" not in message
    assert "12:05" not in message and "1:00" not in message
    assert not _poll(important, planner, _at(12, 1), *lines)
    planner.assert_called_once()
    saved = store.get_plan(trip.event.id)
    assert saved is not None and saved.route == trip.route
    for kind, when in (("prep", _at(12, 40)), ("leave", _at(13))):
        pending = store.get_pending_ping(trip.event.id, kind)
        assert pending is not None and pending.fire_at == when


@pytest.mark.parametrize("trip", ["malformed"], indirect=True)
def test_poll_reconciles_winner_after_malformed_losing_candidate(
    important: Config, trip: Plan,  # noqa: F811
) -> None:
    # Same service and duration, new scheduled departure. Comparing explicit times
    # must tolerate the discarded null candidate still in the provider payload.
    store = _seed(important, trip)
    assert trip.route is not None and trip.route.provider_route_index == 1
    message, = _poll(important, MagicMock(return_value=trip), _at(12), "A")
    assert "Service Change" in message and "MTA Subway B" in message
    saved = store.get_plan(trip.event.id)
    assert saved is not None and saved.route == trip.route and saved.leave_at == _at(13)
    leave = store.get_pending_ping(trip.event.id, "leave")
    assert leave is not None and leave.fire_at == _at(13)


def test_noon_cutoff_is_incompatible_with_one_pm_instruction(
    important: Config, trip: Plan,  # noqa: F811
) -> None:
    _seed(important, trip)
    planner = MagicMock(return_value=trip)
    # Both options are still reachable now, but neither works if the rider follows
    # the sole leave instruction. A retry at noon can instead offer immediate action.
    first, = _poll(important, planner, _at(11, 56), "A", delivered=False)
    assert "Service Change" in first and "Leave by 1:00 PM" in first
    assert "Backup:" not in first and "Leave now" not in first
    assert "12:00" not in first and "12:05" not in first
    urgent, = _poll(important, planner, _at(12), "A", delivered=False)
    assert "Leave now" in urgent and "MTA Subway B" in urgent and "Leave by" not in urgent
    # Still before boarding, but the buffered deadline has now passed.
    retry, = _poll(important, planner, _at(12, 1), "A")
    assert "Service Change" in retry and "Leave by 1:00 PM" in retry
    assert "Backup:" not in retry and "Leave now" not in retry
    assert not _poll(important, planner, _at(12, 2), "A")
    planner.assert_called_once()


@pytest.mark.parametrize("trip", ["compatible"], indirect=True)
@pytest.mark.parametrize("change", ["fresh", "expired-feed", "replacement", "v4"])
def test_failed_update_rechecks_evidence_on_reopened_outbox(
    important: Config, trip: Plan, change: str,  # noqa: F811
) -> None:
    store = _seed(important, trip)
    planner = MagicMock(return_value=trip)
    failed, = _poll(important, planner, _at(11, 56), "A", delivered=False)
    assert "Backup: MTA Subway B" in failed and "MTA Subway C" not in failed
    if change == "replacement":
        # Concurrent refresh: same journey, same viable options, different generation.
        with (patch("commutecompass.backups.GtfsIndex.open"),
              patch("commutecompass.backups.validate_leg", side_effect=_verified)):
            home = Origin.model_validate(important.origin.model_dump())
            newer = capture_backups(trip, important, home, "transit", _at(11, 57))
        assert newer.backups == trip.backups and newer.backup_generation != trip.backup_generation
        store.upsert_plan(newer, now=_at(11, 57))
    elif change == "v4":
        # An undelivered pre-upgrade service message has no binding to today's options.
        with store._connect() as conn:
            conn.execute("ALTER TABLE alert_notifications DROP COLUMN advisory_plan")
            conn.execute("PRAGMA user_version = 4")
        store.init_schema()
    now = _at(11, 58)
    observed = _at(11, 54) if change == "expired-feed" else now
    retry, = _poll(important, planner, now, "A", observed=observed)
    assert "Service Change" in retry and "Leave by 1:00 PM" in retry
    if change == "fresh":
        assert "Backup: MTA Subway B" in retry
    else:
        assert "Backup:" not in retry and "Leave now" not in retry
    assert not _poll(important, planner, now, "A")
    planner.assert_called_once()


@pytest.fixture
def walk_plan(important: Config, event: Event, resolved_location: ResolvedLocation) -> Plan:  # noqa: F811
    walk: dict[str, Any] = {"legs": [{"duration": {"value": 3660}, "steps": [_walk_step(3660)]}]}
    return _live(important, event, resolved_location, [_candidate("A", 10), walk])


def test_newly_due_leave_ping_owns_the_only_urgent_instruction(
    important: Config, walk_plan: Plan,  # noqa: F811
) -> None:
    store = _seed(important, walk_plan)
    planner = MagicMock(return_value=walk_plan)
    # The original 1:10 leave isn't due yet. The disruption moves it to 1:00.
    prep, = _poll(important, planner, _at(12, 50))
    assert "Leave now" not in prep
    messages = _poll(important, planner, _at(13), "A")
    assert len(messages) == 2
    service, = [m for m in messages if "Service Change" in m]
    assert "Leave now" not in service and "Walk now" not in service
    assert sum(m.count("Leave now") for m in messages) == 1
    assert store.get_pending_ping(walk_plan.event.id, "leave") is None
    assert not _poll(important, planner, _at(13, 1), "A")
    planner.assert_called_once()


def test_verified_walk_with_24_minute_margin_keeps_one_leave_and_original_wake(
    important: Config, walk_plan: Plan,  # noqa: F811
) -> None:
    plan = walk_plan
    option, = plan.backups
    assert option.legs[0].gtfs_provenance is None
    store = _seed(important, plan)
    planner = MagicMock(return_value=plan)
    message, = _poll(important, planner, _at(12), "A")
    assert "Backup: Walking" in message and "Leave by 1:00 PM" in message
    assert "1:24" not in message and "1:29" not in message and "24 min" not in message
    saved = store.get_plan(plan.event.id)
    assert saved is not None and saved.route == plan.route
    assert (saved.prep_at, saved.leave_at) == (_at(12, 40), _at(13))
    important.alarm.window.enabled = False
    important.alarm.fallback_time = "14:00"
    important.alarm.wake_lead_minutes = 10
    day, _ = logical_day_window(_at(10))
    wake, owner = wake_for_day(day, [saved], important)
    assert owner is not None and wake == _at(12, 30)
    for when, kind in ((_at(12, 40), "prep"), (_at(13), "leave")):
        pending = store.get_pending_ping(plan.event.id, kind)
        assert pending is not None and pending.fire_at == when
        assert _poll(important, planner, when) == [pending.message]
    planner.assert_called_once()


def test_healthy_and_backup_only_refresh_are_silent_across_cutoff(
    important: Config, trip: Plan,  # noqa: F811
) -> None:
    store = _seed(important, trip, unchanged=True)
    def reminders() -> list[object]:
        return [store.get_pending_ping(trip.event.id, k) for k in ("prep", "leave")]

    before = reminders()
    planner = MagicMock(return_value=trip.model_copy(update={"backups": [], "backup_scope": None,
                                                          "backup_generation": None}))
    assert not _poll(important, planner, _at(11, 59))
    assert not _poll(important, planner, _at(12, 1))
    planner.assert_not_called()
    assert not _poll(important, planner, _at(12, 2), "A")
    planner.assert_called_once()
    assert reminders() == before
