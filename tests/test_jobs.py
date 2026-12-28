"""Tests for jobs (morning + poll)."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal, Protocol, cast
from unittest.mock import ANY, MagicMock, patch

import pytest
from instants import same_plan, utc

from commutecompass import timeutil
from commutecompass.calendar_client import AuthError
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
from commutecompass.jobs.morning import run as morning_run
from commutecompass.jobs.poll import run as poll_run
from commutecompass.models import (
    Alert,
    Event,
    GtfsProvenance,
    PingEntry,
    Plan,
    Route,
    TransitLeg,
)
from commutecompass.notify import TelegramNotifier
from commutecompass.realtime import FetchResult, Prediction
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ, now_nyc

# ─────────── Fixtures ──────────────────────────────────────────────────────────

@pytest.fixture
def set_logical_day_clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], datetime]:
    """Keep store day selection on the same clock as the injected poll instant."""
    def set_clock(reference: datetime) -> datetime:
        monkeypatch.setattr(timeutil, "now_nyc", lambda: reference)
        return reference

    return set_clock


def test_poll_logical_day_clock_overrides_pre_0400_wall_clock(
    store: Store, monkeypatch: pytest.MonkeyPatch,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    """A daytime poll fixture must not query yesterday when the host is before 04:00."""
    now = datetime(2026, 5, 12, 12, tzinfo=NYC_TZ)
    plan = refresh_fixture(store, now)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now.replace(hour=3, minute=30))
    # Reproduce the mismatch: the real logical-day calculation excludes this plan.
    assert store.today_plans() == []

    assert set_logical_day_clock(now) == now
    assert [entry.event.id for entry in store.today_plans()] == [plan.event.id]


def refresh_fixture(store: Store, now: datetime, *, leave_minutes: int = 30) -> Plan:
    """Persist a morning-style plan with independently validated GTFS identity."""
    boarding = now + timedelta(minutes=leave_minutes + 5)
    leg = TransitLeg(
        mode="TRANSIT", system="MTA Subway", line="Q", depart_at=boarding,
        arrive_at=boarding + timedelta(minutes=20), duration_seconds=1200,
        summary="Q", departure_stop="14 St-Union Sq", scheduled_departure_valid=True,
        gtfs_trip_id="trip", gtfs_route_id="Q", gtfs_start_date=now.strftime("%Y%m%d"),
        gtfs_start_time="07:00:00", gtfs_direction_id=0,
        gtfs_boarding_stop_id="R20N", gtfs_boarding_stop_sequence=10,
        gtfs_provenance=GtfsProvenance(
            source="gtfs_bridge", feed_kind="supplemented", feed_version="test",
            feed_sha256="0" * 64, validated_at=now,
        ),
    )
    event = Event(id="refresh", calendar_id="cal", calendar_name="Test", title="Class",
                  start=boarding + timedelta(minutes=40), end=boarding + timedelta(hours=2))
    plan = Plan(event=event, route=Route(legs=[leg], depart_at=boarding,
                                       arrive_at=leg.arrive_at, total_duration_seconds=1200),
                leave_at=now + timedelta(minutes=leave_minutes),
                prep_at=now + timedelta(minutes=leave_minutes - 10),
                leave_buffer_minutes=12,
                weather_buffer_minutes=7, weather_reason="rain")
    store.upsert_plan(plan)
    for kind, fire_at in [("prep", plan.prep_at), ("leave", plan.leave_at)]:
        assert fire_at is not None
        store.schedule_ping(PingEntry(id=kind, event_id=event.id, kind=cast(Any, kind),
                                      fire_at=fire_at, message=kind))
    return plan


def refresh_feed(plan: Plan, now: datetime, minutes: int) -> FetchResult:
    assert plan.route is not None
    leg = plan.route.legs[0]
    pred = Prediction(
        stop_id="R20N", route_id="Q", trip_id="trip", start_date=now.strftime("%Y%m%d"),
        start_time="07:00:00", direction_id=0, stop_sequence=10,
        departure=leg.depart_at + timedelta(minutes=minutes), arrival=None,
        delay=minutes * 60, trip_relationship=0, stop_relationship=0,
        header_timestamp=int(now.timestamp()), update_timestamp=int(now.timestamp()), fresh=True,
    )
    return FetchResult({"R20N": [pred]}, usable_feeds=1)


@pytest.mark.parametrize("age,observed", [(299, False), (298, True)])
def test_poll_live_freshness_and_postfetch_urgent_clamp(
    minimal_config: Config, store: Store, age: int, observed: bool,
) -> None:
    start = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    current = start
    minimal_config.realtime.enabled = True
    plan = refresh_fixture(store, start, leave_minutes=11)
    feed = refresh_feed(plan, start - timedelta(seconds=age), 6)
    before = store.get_pending_ping(plan.event.id, "prep")
    assert before is not None
    notifier = MagicMock()
    notifier.send.return_value = True

    def fetch(*args: Any) -> FetchResult:
        nonlocal current
        current += timedelta(seconds=2)
        return feed

    with patch("commutecompass.realtime._cached_fetch", side_effect=fetch):
        poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: current,
                 fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [])
    saved = store.get_plan(plan.event.id)
    assert saved is not None
    with store._connect() as conn:
        row = conn.execute("SELECT fire_at, fired FROM pings WHERE id='prep'").fetchone()
    if observed:
        assert saved.realtime_buffer_minutes == 6
        assert utc(datetime.fromisoformat(row[0])) == utc(start + timedelta(seconds=2))
        assert row[1] == 1
        notifier.send.assert_called_once()
    else:
        assert same_plan(saved, plan)
        assert utc(datetime.fromisoformat(row[0])) == utc(before.fire_at) and row[1] == 0
        leave = store.get_pending_ping(plan.event.id, "leave")
        assert leave is not None and utc(leave.fire_at) == utc(plan.leave_at)
        notifier.send.assert_not_called()


def test_poll_ping_becoming_due_during_fetch_is_claimed_once(
    minimal_config: Config, store: Store,
) -> None:
    start = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    current = start
    minimal_config.realtime.enabled = True
    plan = refresh_fixture(store, start)
    due = start + timedelta(seconds=1)
    store.schedule_ping(PingEntry(id="newly-due-prep", event_id=plan.event.id, kind="prep",
                                  fire_at=due, message="newly due"))
    notifier = MagicMock()
    notifier.send.return_value = True

    def fetch(*args: Any) -> FetchResult:
        nonlocal current
        current += timedelta(seconds=2)
        return FetchResult(failures=1)

    with patch("commutecompass.realtime._cached_fetch", side_effect=fetch), patch.object(
        store, "claim_ping_entry", wraps=store.claim_ping_entry,
    ) as claim:
        for _ in range(2):
            poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: current,
                     fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [])
    notifier.send.assert_called_once_with("newly due")
    claim.assert_called_once_with(
        "newly-due-prep", start + timedelta(seconds=2), leave_only=False, due_only=True, defer_if=ANY, suppress_obsolete_prep=True,
    )


@pytest.mark.parametrize("blocking_stage", ["fetch", "send"])
def test_poll_retry_grace_uses_elapsed_network_time(
    minimal_config: Config, store: Store, blocking_stage: str,
) -> None:
    start = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    current = start
    minimal_config.realtime.enabled = True
    plan = refresh_fixture(store, start)
    store.schedule_ping(PingEntry(id="retry-prep", event_id=plan.event.id, kind="prep",
                                  fire_at=start - timedelta(seconds=899), message="retry"))

    def fetch(*args: Any) -> FetchResult:
        nonlocal current
        if blocking_stage == "fetch":
            current += timedelta(seconds=2)
        return FetchResult(failures=1)

    def send(message: str) -> bool:
        nonlocal current
        if blocking_stage == "send":
            current += timedelta(seconds=2)
        return False

    notifier = MagicMock()
    notifier.send.side_effect = send
    with patch("commutecompass.realtime._cached_fetch", side_effect=fetch):
        for _ in range(2):
            poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: current,
                     fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [])
    notifier.send.assert_called_once_with("retry")
    with store._connect() as conn:
        assert conn.execute("SELECT fired, send_attempts FROM pings WHERE id='retry-prep'").fetchone() == (1, 0)


@pytest.mark.parametrize("minutes,leave_minutes,fired_kind", [
    (2, 30, None), (6, 3, None), (6, 30, "prep"), (6, 30, "leave"),
])
def test_poll_refresh_advances_in_place_before_dispatch(
    minimal_config: Config, store: Store, minutes: int, leave_minutes: int,
    fired_kind: str | None,
) -> None:
    now = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    minimal_config.realtime.enabled = True
    plan = refresh_fixture(store, now, leave_minutes=leave_minutes)
    if fired_kind:
        store.claim_ping(fired_kind, now)
    # Existing delivery failures must survive refresh.
    other = "leave" if fired_kind != "leave" else "prep"
    store.claim_ping(other, now)
    store.release_ping(other)
    notifier = MagicMock()
    notifier.send.return_value = True
    with patch("commutecompass.realtime._cached_fetch", return_value=refresh_feed(plan, now, minutes)):
        for _ in range(2):
            poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: now,
                     fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [],
                     plan_event_fn=MagicMock(side_effect=AssertionError("no Google replan")))
    updated = store.get_plan(plan.event.id)
    assert updated is not None and updated.leave_at is not None and plan.leave_at is not None
    assert updated.leave_at.timestamp() == plan.leave_at.timestamp() - minutes * 60
    assert updated.weather_buffer_minutes == 7 and updated.weather_reason == "rain"
    assert updated.realtime_buffer_minutes == minutes
    assert updated.leave_buffer_minutes == 12 + minutes
    with store._connect() as conn:
        rows = conn.execute("SELECT id, kind, fire_at, fired, send_attempts FROM pings ORDER BY id").fetchall()
    assert len(rows) == 2 and {r[0] for r in rows} == {"prep", "leave"}
    for ping_id, kind, fire_at, fired, attempts in rows:
        if kind == fired_kind:
            assert fired == 1
            original = plan.prep_at if kind == "prep" else plan.leave_at
            assert original is not None and datetime.fromisoformat(fire_at) == original
        else:
            original = plan.prep_at if kind == "prep" else plan.leave_at
            assert original is not None
            target = min(original.timestamp(), max(now.timestamp(), original.timestamp() - minutes * 60))
            assert datetime.fromisoformat(fire_at).timestamp() == target
        assert attempts == (1 if ping_id == other else 0)
    assert notifier.send.call_count == (1 if leave_minutes == 3 else 0)


@pytest.mark.parametrize("case", ["disabled", "distant", "unmatched", "unavailable", "smaller", "past", "cancelled"])
def test_poll_refresh_keeps_safety_padding_on_non_actionable_observations(
    minimal_config: Config, store: Store, case: str,
) -> None:
    now = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    minimal_config.realtime.enabled = case != "disabled"
    plan = refresh_fixture(store, now, leave_minutes=90 if case == "distant" else 30)
    feed = refresh_feed(plan, now, 2 if case == "smaller" else 6)
    plan.realtime_buffer_minutes = 4
    if case == "unmatched":
        assert plan.route is not None
        plan.route.legs[0].gtfs_trip_id = None
    if case == "past":
        plan.event.start = now - timedelta(minutes=1)
    if case == "cancelled":
        plan.error = "cancelled"
    if case == "unavailable":
        feed = FetchResult(failures=1)
    store.upsert_plan(plan)
    notifier = MagicMock()
    with patch("commutecompass.realtime._cached_fetch", return_value=feed) as fetch:
        poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: now,
                 fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [])
    assert same_plan(store.get_plan(plan.event.id), plan)
    if case in {"disabled", "distant", "past", "cancelled"}:
        fetch.assert_not_called()
    notifier.send.assert_not_called()


@pytest.mark.parametrize("source", ["alert", "ha"])
@pytest.mark.parametrize("send_ok", [True, False])
def test_poll_replan_cannot_rollback_refresh_or_recreate_prep(
    minimal_config: Config, store: Store, source: str, send_ok: bool,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    now = set_logical_day_clock(datetime(2026, 5, 12, 7, 30, tzinfo=NYC_TZ))
    minimal_config.realtime.enabled = True
    minimal_config.home_assistant.enabled = source == "ha"
    plan = refresh_fixture(store, now, leave_minutes=25)
    plan.prep_at = now + timedelta(minutes=5)
    store.upsert_plan(plan)
    store.schedule_ping(PingEntry(id="updated-prep", event_id=plan.event.id, kind="prep",
                                  fire_at=plan.prep_at, message="prep"))
    store.claim_ping("leave", now)
    store.release_ping("leave")
    directions = plan.model_copy(deep=True)
    assert directions.route is not None
    leg = directions.route.legs[0]
    for field in type(leg).model_fields:
        if field.startswith("gtfs_"):
            setattr(leg, field, None)
    leg.scheduled_departure_valid = False
    notifier = MagicMock()
    notifier.send.return_value = send_ok
    alert = Alert(id="rollback", header="Delay", description="Delay")
    planner = MagicMock(return_value=directions)
    with patch("commutecompass.realtime._cached_fetch", return_value=refresh_feed(plan, now, 10)):
        poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: now,
                 fetch_alerts_fn=lambda **kw: [alert] if source == "alert" else [],
                 select_alerts_fn=lambda alerts, *args, **kw: alerts,
                 plan_event_fn=planner, ha_fetch_fn=lambda *args, **kw: None,
                 ha_zones_fn=lambda *args, **kw: {})
    planner.assert_called_once()
    saved = store.get_plan(plan.event.id)
    assert saved is not None
    assert saved.realtime_buffer_minutes == 10
    assert utc(saved.leave_at) == utc(now + timedelta(minutes=15))
    assert utc(saved.prep_at) == utc(now - timedelta(minutes=5))
    assert saved.weather_buffer_minutes == 7
    with store._connect() as conn:
        rows = conn.execute("SELECT id, fired, send_attempts FROM pings ORDER BY id").fetchall()
    assert rows == [("leave", 0, 1), ("prep", 1, 0),
                    ("updated-prep", int(send_ok), int(not send_ok))]
    assert notifier.send.call_count == 1  # No service update or recreated prep.


@pytest.mark.parametrize("source", ["alert", "ha"])
def test_poll_reparsed_walking_placeholders_retain_refresh_padding(
    minimal_config: Config, store: Store, source: str,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    import json

    from commutecompass.routing import _parse_route

    now = set_logical_day_clock(datetime(2026, 5, 12, 12, tzinfo=NYC_TZ))
    minimal_config.realtime.enabled = True
    minimal_config.home_assistant.enabled = source == "ha"
    plan = refresh_fixture(store, now, leave_minutes=25)
    sample = json.loads((Path(__file__).parent / "fixtures" / "directions_sample.json").read_text())
    provider_leg = sample["routes"][0]["legs"][0]
    for step in provider_leg["steps"]:
        if step["travel_mode"] == "WALKING":
            step.pop("departure_time", None)
            step.pop("arrival_time", None)
    details = provider_leg["steps"][1]["transit_details"]
    details["departure_time"]["value"] = int((now + timedelta(minutes=30)).timestamp())
    details["arrival_time"]["value"] = int((now + timedelta(minutes=50)).timestamp())
    details["line"]["short_name"] = "Q"
    details["departure_stop"]["name"] = "14 St-Union Sq"
    provider_leg["departure_time"]["value"] = int((now + timedelta(minutes=25)).timestamp())
    provider_leg["arrival_time"]["value"] = int((now + timedelta(minutes=53)).timestamp())

    def parse_at(observed: datetime) -> Route:
        from copy import deepcopy

        payload = deepcopy(sample)
        # Walking provider times are unscheduled placeholders. Vary that data,
        # not the wall clock: missing times are now derived deterministically.
        for step in payload["routes"][0]["legs"][0]["steps"]:
            if step["travel_mode"] == "WALKING":
                step["departure_time"] = {"value": int(observed.timestamp())}
        route = _parse_route(payload)
        assert route is not None
        return route

    identity = plan.model_copy(deep=True)
    plan.route = parse_at(now)
    directions = plan.model_copy(deep=True)
    directions.route = parse_at(now + timedelta(minutes=1))
    assert plan.route.legs[0].depart_at != directions.route.legs[0].depart_at
    assert all(leg.gtfs_trip_id is None for leg in directions.route.legs)
    # Reuse the original fixture's validated identity, without scheduling it twice.
    assert identity.route is not None
    for field in type(identity.route.legs[0]).model_fields:
        if field.startswith("gtfs_"):
            setattr(plan.route.legs[1], field, getattr(identity.route.legs[0], field))
    store.upsert_plan(plan)
    notifier = MagicMock()
    notifier.send.return_value = True
    alert = Alert(id="walking-rollback", header="Delay", description="Delay")
    planner = MagicMock(return_value=directions)
    with patch("commutecompass.realtime._cached_fetch", return_value=refresh_feed(identity, now, 10)):
        poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: now,
                 fetch_alerts_fn=lambda **kw: [alert] if source == "alert" else [],
                 select_alerts_fn=lambda alerts, *args, **kw: alerts,
                 plan_event_fn=planner, ha_fetch_fn=lambda *args, **kw: None,
                 ha_zones_fn=lambda *args, **kw: {})
    planner.assert_called_once()
    saved = store.get_plan(plan.event.id)
    assert saved is not None and saved.realtime_buffer_minutes == 10
    assert utc(saved.leave_at) == utc(now + timedelta(minutes=15))
    pending = store.get_pending_ping(plan.event.id, "leave")
    assert pending is not None and pending.id == "leave" and utc(pending.fire_at) == utc(saved.leave_at)
    notifier.send.assert_not_called()


@pytest.mark.parametrize("source", ["alert", "ha"])
def test_poll_discards_replan_when_refresh_commits_during_network(
    minimal_config: Config, store: Store, source: str,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    now = set_logical_day_clock(datetime(2026, 5, 12, 12, tzinfo=NYC_TZ))
    minimal_config.home_assistant.enabled = source == "ha"
    plan = refresh_fixture(store, now, leave_minutes=25)
    changed = plan.model_copy(deep=True)
    assert changed.route is not None and changed.leave_at is not None
    changed.route.legs[0].line = "N"
    changed.leave_at -= timedelta(minutes=10)

    def replan(*args: Any, **kwargs: Any) -> Plan:
        assert store.increase_realtime_buffer(plan, 6, "Q late", now)
        return changed

    notifier = MagicMock()
    alert = Alert(id="stale", header="Delay", description="Delay")
    poll_run(minimal_config, store=store, notifier=notifier, now_fn=lambda: now,
             fetch_alerts_fn=lambda **kw: [alert] if source == "alert" else [],
             select_alerts_fn=lambda alerts, *args, **kw: alerts,
             plan_event_fn=replan, ha_fetch_fn=lambda *args, **kw: None,
             ha_zones_fn=lambda *args, **kw: {})
    saved = store.get_plan(plan.event.id)
    assert saved is not None and saved.route is not None
    assert saved.realtime_buffer_minutes == 6 and saved.route.legs[0].line == "Q"
    pending = store.get_pending_ping(plan.event.id, "leave")
    assert pending is not None and pending.id == "leave" and utc(pending.fire_at) == utc(saved.leave_at)
    assert not store.is_alert_seen(alert.id, plan.event.id)
    notifier.send.assert_not_called()


@pytest.mark.parametrize("source", ["alert", "ha"])
@pytest.mark.parametrize("case", ["finished", "equal", "elapsed_during_fetch"])
def test_poll_replan_does_not_create_alarms_for_non_upcoming_event(
    minimal_config: Config, store: Store, source: str, case: str,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    now = set_logical_day_clock(datetime(2026, 5, 12, 12, tzinfo=NYC_TZ))
    live_now = now
    minimal_config.home_assistant.enabled = source == "ha"
    plan = refresh_fixture(store, now, leave_minutes=10)
    store.cancel_pings(plan.event.id)
    with store._connect() as conn:
        retired_before = conn.execute("SELECT * FROM pings ORDER BY id").fetchall()
    if case == "finished":
        plan.event.start = now - timedelta(hours=3)
        plan.event.end = now - timedelta(hours=2)
        if source == "alert":
            plan.leave_at = plan.event.start - timedelta(minutes=45)
            plan.prep_at = plan.leave_at - timedelta(minutes=20)
        # HA keeps a stale future leave_at to exercise its otherwise reachable window.
    elif case == "equal":
        plan.event.start = now
        plan.event.end = now + timedelta(hours=1)
    store.upsert_plan(plan)
    changed = plan.model_copy(deep=True)
    assert changed.route is not None
    changed.route.legs[0].line = "N"
    changed.leave_at = now - timedelta(minutes=1)
    changed.prep_at = now - timedelta(minutes=21)
    changed.error = "too_imminent"

    def replan(*args: Any, **kwargs: Any) -> Plan:
        nonlocal live_now
        live_now = plan.event.start  # Event starts while Google is blocking.
        return changed

    planner = MagicMock(side_effect=replan)
    notifier = MagicMock()
    ha_alarm = MagicMock()
    alert = Alert(id="expired", header="Delay", description="Delay")
    for _ in range(2):
        poll_run(minimal_config, store=store, notifier=notifier,
                 ha_alarm_notifier=ha_alarm, now_fn=lambda: live_now,
                 fetch_alerts_fn=lambda **kw: [alert] if source == "alert" else [],
                 select_alerts_fn=lambda alerts, *args, **kw: alerts,
                 plan_event_fn=planner, ha_fetch_fn=lambda *args, **kw: None,
                 ha_zones_fn=lambda *args, **kw: {})
    if case == "elapsed_during_fetch":
        planner.assert_called_once()
    else:
        planner.assert_not_called()
    assert same_plan(store.get_plan(plan.event.id), plan)
    with store._connect() as conn:
        assert conn.execute("SELECT * FROM pings ORDER BY id").fetchall() == retired_before
    assert store.pending_pings(plan.event.end + timedelta(days=1)) == []
    assert not store.is_alert_seen(alert.id, plan.event.id)
    notifier.send.assert_not_called()
    ha_alarm.send.assert_not_called()


def test_poll_reconciliation_preserves_fired_retry_offsets_and_new_due(store: Store) -> None:
    now = now_nyc()
    plan = refresh_fixture(store, now)
    assert plan.leave_at is not None
    store.claim_ping("prep", now)
    store.claim_ping("leave", now)
    store.release_ping("leave")
    store.schedule_ping(PingEntry(id="snoozed-leave", event_id=plan.event.id, kind="leave",
                                  fire_at=plan.leave_at + timedelta(minutes=4), message="snoozed"))
    store.claim_ping("snoozed-leave", now)
    store.release_ping("snoozed-leave")
    changed = plan.model_copy(update={"leave_at": now - timedelta(minutes=1),
                                      "prep_at": now - timedelta(minutes=21)})
    assert store.reconcile_poll_replan(plan, changed, now)
    with store._connect() as conn:
        rows = conn.execute("SELECT id, fired, send_attempts, fire_at FROM pings ORDER BY id").fetchall()
    assert [(r[0], r[1], r[2]) for r in rows] == [
        ("leave", 1, 1), ("prep", 1, 0), ("snoozed-leave", 0, 1),
    ]
    assert utc(datetime.fromisoformat(rows[2][3])) == utc(now + timedelta(minutes=3))
    assert not store.reconcile_poll_replan(plan, changed, now)
    # No existing kind: a past time must produce an immediately due row.
    store.cancel_pings(plan.event.id)
    assert store.reconcile_poll_replan(changed, changed, now)
    assert {p.kind for p in store.pending_pings(now)} == {"prep", "leave"}


def test_replan_safety_keeps_only_same_journey_padding_and_manual_interval(store: Store) -> None:
    from commutecompass.jobs.poll import _retain_replan_safety

    now = now_nyc()
    old = refresh_fixture(store, now)
    assert old.leave_at is not None
    old.realtime_buffer_minutes = 10
    old.realtime_reason = "Q late"
    old.leave_at -= timedelta(minutes=10)
    old.prep_at = old.leave_at - timedelta(minutes=35)  # Manual extra prep.
    new = old.model_copy(deep=True)
    new.realtime_buffer_minutes = 2
    new.leave_buffer_minutes = 19  # Safety 5 + weather 12 + realtime 2.
    new.realtime_reason = "Q less late"
    new.weather_buffer_minutes = 12  # Five additional weather minutes.
    new.leave_at = old.leave_at + timedelta(minutes=8 - 5)
    new.prep_at = new.leave_at - timedelta(minutes=20)
    assert new.route is not None
    new.route.legs[0].gtfs_trip_id = None
    new.route.legs[0].scheduled_departure_valid = False
    new.route.raw_provider_payload = {"different": True}
    retained = _retain_replan_safety(old, new)
    assert retained.leave_at is not None
    assert utc(retained.leave_at) == utc(old.leave_at - timedelta(minutes=5))
    assert utc(retained.prep_at) == utc(retained.leave_at - timedelta(minutes=35))
    assert retained.realtime_buffer_minutes == 10 and retained.realtime_reason == "Q late"
    assert retained.weather_buffer_minutes == 12
    assert retained.leave_buffer_minutes == 27
    assert retained.route is not None and retained.route.legs[0].gtfs_trip_id is None
    new.route.legs[0].line = "N"
    different = _retain_replan_safety(old, new)
    assert utc(different.leave_at) == utc(new.leave_at)
    assert different.realtime_buffer_minutes == 2 and different.realtime_reason == "Q less late"


@pytest.mark.parametrize("change", [
    "departure", "arrival", "route_departure", "route_arrival", "walk_duration", "boarding", "alighting",
])
def test_same_journey_rejects_real_parsed_changes(store: Store, change: str) -> None:
    import json

    from commutecompass.jobs.poll import _same_journey
    from commutecompass.routing import _parse_route

    sample = json.loads((Path(__file__).parent / "fixtures" / "directions_sample.json").read_text())
    old = refresh_fixture(store, now_nyc())
    old.route = _parse_route(sample)
    assert old.route is not None
    new = old.model_copy(deep=True)
    sample = json.loads(json.dumps(sample))
    steps = sample["routes"][0]["legs"][0]["steps"]
    if change in {"departure", "arrival"}:
        steps[1]["transit_details"][f"{change}_time"]["value"] += 60
    elif change.startswith("route_"):
        sample["routes"][0]["legs"][0][f"{change.removeprefix('route_')}_time"]["value"] += 60
    elif change == "walk_duration":
        steps[0]["duration"]["value"] += 60
    else:
        stop = "departure_stop" if change == "boarding" else "arrival_stop"
        steps[1]["transit_details"][stop]["name"] = "Different station"
    new.route = _parse_route(sample)
    assert not _same_journey(old, new)


@pytest.mark.parametrize("missing", ["route", "transit"])
def test_same_journey_ignores_missing_schedule_placeholders(store: Store, missing: str) -> None:
    import json

    from commutecompass.jobs.poll import _same_journey
    from commutecompass.routing import _parse_route

    sample = json.loads((Path(__file__).parent / "fixtures" / "directions_sample.json").read_text())
    provider_leg = sample["routes"][0]["legs"][0]
    target = provider_leg if missing == "route" else provider_leg["steps"][1]["transit_details"]
    target.pop("departure_time")
    target.pop("arrival_time")
    old = refresh_fixture(store, now_nyc())
    new = old.model_copy(deep=True)
    for plan, observed in [(old, now_nyc()), (new, now_nyc() + timedelta(minutes=1))]:
        with patch("commutecompass.routing.datetime", wraps=datetime) as clock:
            clock.now.return_value = observed
            plan.route = _parse_route(sample)
    assert _same_journey(old, new)


def test_same_journey_compares_schedule_instants_across_dst_fold(store: Store) -> None:
    from datetime import UTC

    from commutecompass.jobs.poll import _same_journey

    old = refresh_fixture(store, now_nyc())
    assert old.route is not None
    old.route.legs[0].depart_at = datetime(2026, 11, 1, 1, 30, tzinfo=NYC_TZ, fold=0)
    new = old.model_copy(deep=True)
    assert new.route is not None
    new.route.legs[0].depart_at = old.route.legs[0].depart_at.astimezone(UTC)
    assert _same_journey(old, new)
    new.route.legs[0].depart_at = old.route.legs[0].depart_at.replace(fold=1)
    assert not _same_journey(old, new)


def test_parsed_directions_plan_cannot_advance_due_alarm(
    minimal_config: Config, store: Store,
) -> None:
    import json
    from dataclasses import replace

    from commutecompass.routing import _parse_route

    now = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    plan = refresh_fixture(store, now, leave_minutes=3)
    sample = json.loads((Path(__file__).parent / "fixtures" / "directions_sample.json").read_text())
    details = sample["routes"][0]["legs"][0]["steps"][1]["transit_details"]
    details["departure_stop"]["name"] = "Astoria-Ditmars Blvd"
    details["line"]["short_name"] = "N"
    details["departure_time"]["value"] = int((now + timedelta(minutes=8)).timestamp())
    route = _parse_route(sample)
    assert route is not None
    transit = next(leg for leg in route.legs if leg.mode == "TRANSIT")
    assert transit.scheduled_departure_valid and transit.gtfs_trip_id is None
    # Even a fresh prediction at the same named station/line must not supply
    # identity missing from the real parser's output.
    feed = refresh_feed(plan, now, 6)
    pred = feed.predictions.pop("R20N")[0]
    assert transit.line is not None
    feed.predictions["R01N"] = [
        replace(pred, stop_id="R01N", route_id=transit.line,
                departure=transit.depart_at + timedelta(minutes=6))
    ]
    plan.route = route
    store.upsert_plan(plan)
    notifier = MagicMock()
    with patch("commutecompass.realtime._cached_fetch", return_value=feed) as fetch:
        poll_run(minimal_config.model_copy(update={
            "realtime": minimal_config.realtime.model_copy(update={"enabled": True}),
        }), store=store, notifier=notifier, now_fn=lambda: now,
                 fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [])
    fetch.assert_called_once()
    assert same_plan(store.get_plan(plan.event.id), plan)
    # Prep was already due, but the leave alarm must not falsely become due.
    assert notifier.send.call_count == 1
    pending = store.get_pending_ping(plan.event.id, "leave")
    assert pending is not None and utc(pending.fire_at) == utc(plan.leave_at)


def test_realtime_refresh_cas_rejects_stale_observation_and_preserves_manual_offset(
    store: Store,
) -> None:
    now = now_nyc()
    plan = refresh_fixture(store, now)
    manual = plan.model_copy(update={"prep_at": now + timedelta(minutes=15)})
    store.upsert_plan(manual)
    assert not store.increase_realtime_buffer(plan, 6, "late", now)
    assert same_plan(store.get_plan(plan.event.id), manual)
    assert store.increase_realtime_buffer(manual, 2, "late", now)
    assert not store.increase_realtime_buffer(manual, 2, "late", now)
    current = store.get_plan(plan.event.id)
    assert current is not None and utc(current.prep_at) == utc(now + timedelta(minutes=13))
    pending = store.get_pending_ping(plan.event.id, "prep")
    assert pending is not None and utc(pending.fire_at) == utc(now + timedelta(minutes=18))
    assert not store.increase_realtime_buffer(current, 1, "smaller", now)


def test_morning_saved_plan_then_serialized_update_refreshes_normal_poll(
    minimal_config: Config, store: Store,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    from google.transit import gtfs_realtime_pb2 as gtfs

    from commutecompass.realtime import Predictions, _accumulate

    now = set_logical_day_clock(datetime(2026, 11, 4, 12, tzinfo=NYC_TZ))
    plan = refresh_fixture(store, now)
    # Start morning without a previous generation: cancellation alone is durable
    # consumption and must not be used to request recreation of unchanged alarms.
    assert store.remove_plan_if_current(plan, now - timedelta(hours=4))
    minimal_config.realtime.enabled = True
    with patch("commutecompass.jobs.morning.CalendarClient") as calendar, patch(
        "commutecompass.jobs.morning.plan_event", return_value=plan,
    ), patch("commutecompass.jobs.morning.fetch_alerts", return_value=[]), patch(
        "commutecompass.jobs.morning.build_notifier", return_value=MagicMock(),
    ), patch("commutecompass.jobs.morning.now_nyc", return_value=now - timedelta(hours=4)):
        calendar.return_value.fetch_events.return_value = [plan.event]
        morning_run(minimal_config)
    saved = store.get_plan(plan.event.id)
    assert saved is not None and saved.route is not None
    before = {kind: store.get_pending_ping(plan.event.id, kind) for kind in ("prep", "leave")}
    feed = gtfs.FeedMessage()
    feed.header.gtfs_realtime_version = "2.0"
    feed.header.timestamp = int(now.timestamp())
    entity = feed.entity.add()
    entity.id = "trip"
    update = entity.trip_update
    update.timestamp = int(now.timestamp())
    update.trip.trip_id = "trip"
    update.trip.route_id = "Q"
    update.trip.start_date = now.strftime("%Y%m%d")
    update.trip.start_time = "07:00:00"
    update.trip.direction_id = 0
    boarding = update.stop_time_update.add()
    boarding.stop_id = "R20N"
    boarding.stop_sequence = 10
    boarding.departure.delay = 120
    boarding.departure.time = int(saved.route.legs[0].depart_at.timestamp()) + 120
    predictions: Predictions = {}
    usable = _accumulate(gtfs.FeedMessage.FromString(feed.SerializeToString()),
                         predictions, "MTA Subway", now=now)
    result = FetchResult(predictions, usable_feeds=int(usable))
    with patch("commutecompass.realtime._cached_fetch", return_value=result):
        poll_run(minimal_config, store=store, notifier=MagicMock(), now_fn=lambda: now,
                 fetch_alerts_fn=lambda **kw: [], select_alerts_fn=lambda *args, **kw: [])
    refreshed = store.get_plan(plan.event.id)
    assert refreshed is not None and refreshed.realtime_buffer_minutes == 2
    assert refreshed.weather_buffer_minutes == 7
    for kind, original in before.items():
        current = store.get_pending_ping(plan.event.id, kind)
        assert original is not None and current is not None
        assert current.id == original.id
        assert current.fire_at.timestamp() == original.fire_at.timestamp() - 120

@pytest.fixture
def minimal_config(tmp_path: Path) -> Config:
    """Minimal config for testing."""
    db_path = tmp_path / "test.db"
    venues_path = tmp_path / "venues.yaml"
    oauth_path = tmp_path / "token.json"

    venues_path.write_text(
        """
- aliases: ["200 Example St", "Example School"]
  resolves_to:
    kind: address
    value: "200 Example St, New York, NY 10001"
    source: known_venues
"""
    )
    oauth_path.write_text("{}")

    return Config(
        origin=Origin(
            address="123 Example Ave, Brooklyn, NY 11201",
            lat=40.6950,
            lon=-73.9890,
            subway_station="Jay St-MetroTech",
            lirr_station="Atlantic Terminal",
        ),
        calendars=[
            CalendarSpec(id="test-cal", name="Test", enabled=True),
        ],
        prep=PrepConfig(prep_minutes=20, safety_buffer_minutes=5),
        scheduling=SchedulingConfig(
            morning_run_time=datetime.strptime("06:00", "%H:%M").time(),
            poll_interval_seconds=60,
        ),
        paths=PathsConfig(
            venues_file=str(venues_path),
            db_path=str(db_path),
            oauth_token_path=str(oauth_path),
        ),
        opencode_go=OpencodeGoConfig(
            endpoint="https://example/v1/chat/completions",
            model="deepseek-v4-flash",
        ),
        mta=MtaConfig(
            subway_alerts_url="https://subway-alerts.example",
            lirr_alerts_url="https://lirr-alerts.example",
            bus_alerts_url="https://bus-alerts.example",
        ),
        google_maps_api_key="test-key",
        google_oauth_client_secret_json="{}",
        telegram_bot_token="test-token",
        telegram_chat_id=12345,
        opencode_go_token="test-token",
    )


@pytest.fixture
def store(tmp_path: Path) -> Store:
    db_path = tmp_path / "test.db"
    s = Store(db_path)
    s.init_schema()
    return s


@pytest.fixture
def wide_today_window(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep legacy callers on a fixed daytime clock, with real NYC day bounds."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    monkeypatch.setitem(globals(), "now_nyc", lambda: now)
    monkeypatch.setattr("commutecompass.jobs.morning.now_nyc", lambda: now)


@pytest.fixture
def today_events(request: pytest.FixtureRequest) -> list[Event]:
    """Two events today: one with location, one without."""
    if "wide_today_window" in request.fixturenames:
        request.getfixturevalue("wide_today_window")
    now = now_nyc()
    return [
        Event(
            id="evt-1",
            calendar_id="test-cal",
            calendar_name="Test",
            title="Example Class",
            start=(now + timedelta(hours=3)).astimezone(NYC_TZ),
            end=(now + timedelta(hours=5)).astimezone(NYC_TZ),
            location_raw="200 Example St",
            location_resolved=None,
            mode_override=None,
        ),
        Event(
            id="evt-2",
            calendar_id="test-cal",
            calendar_name="Test",
            title="Team Meeting",
            start=(now + timedelta(hours=6)).astimezone(NYC_TZ),
            end=(now + timedelta(hours=7)).astimezone(NYC_TZ),
            location_raw=None,
            location_resolved=None,
            mode_override=None,
        ),
    ]


@pytest.fixture
def sample_route(request: pytest.FixtureRequest) -> Route:
    """A sample transit route."""
    if "wide_today_window" in request.fixturenames:
        request.getfixturevalue("wide_today_window")
    now = now_nyc()
    return Route(
        legs=[
            TransitLeg(
                mode="WALKING",
                system=None,
                line=None,
                headsign=None,
                depart_at=now,
                arrive_at=now + timedelta(minutes=5),
                duration_seconds=300,
                summary="Walk to Jay St-MetroTech",
            ),
            TransitLeg(
                mode="TRANSIT",
                system="MTA Subway",
                line="C",
                headsign="Fulton St",
                depart_at=now + timedelta(minutes=5),
                arrive_at=now + timedelta(minutes=35),
                duration_seconds=1800,
                summary="C train to Fulton St",
            ),
            TransitLeg(
                mode="WALKING",
                system=None,
                line=None,
                headsign=None,
                depart_at=now + timedelta(minutes=35),
                arrive_at=now + timedelta(minutes=40),
                duration_seconds=300,
                summary="Walk to destination",
            ),
        ],
        depart_at=now,
        arrive_at=now + timedelta(minutes=40),
        total_duration_seconds=2400,
        transfers=0,
        raw_provider_payload=None,
    )


# ─────────── Morning job tests ────────────────────────────────────────────────

def _seed_morning_reminders(store: Store, now: datetime) -> None:
    """Synthetic current/other-day plans with pending retries and fired history."""
    for day, offset in (("today", 0), ("other-day", 1)):
        start = now + timedelta(days=offset, hours=4)
        event = Event(
            id=day, calendar_id="test-cal", calendar_name="Test",
            title=f"Synthetic {day}", start=start, end=start + timedelta(hours=1),
            location_raw="Example venue",
        )
        store.upsert_plan(Plan(
            event=event, route=None,
            prep_at=start - timedelta(minutes=50),
            leave_at=start - timedelta(minutes=30),
        ))
        reminders: tuple[tuple[str, Literal["prep", "leave"], bool, int], ...] = (
            ("history", "prep", True, 3),
            ("prep", "prep", False, 2),
            ("leave", "leave", False, 1),
        )
        for suffix, kind, fired, attempts in reminders:
            store.schedule_ping(PingEntry(
                id=f"{day}-{suffix}", event_id=day, kind=kind,
                fire_at=start - timedelta(minutes=50), fired=fired,
                fired_at=now - timedelta(minutes=5) if fired else None,
                message=f"Synthetic {suffix}", send_attempts=attempts,
            ))


def _morning_state_snapshot(config: Config) -> dict[str, list[tuple[Any, ...]]]:
    """Compare every persisted plan/ping column, not just unfired reminders."""
    with sqlite3.connect(config.paths.db_path) as conn:
        return {
            "plans": conn.execute("SELECT * FROM plans ORDER BY event_id").fetchall(),
            "pings": conn.execute("SELECT * FROM pings ORDER BY id").fetchall(),
        }


@pytest.mark.parametrize("failure", [AuthError("synthetic auth failure"), RuntimeError("offline")])
@pytest.mark.parametrize("with_stored_plans", [False, True])
def test_morning_calendar_failure_preserves_all_reminder_state(
    minimal_config: Config,
    monkeypatch: pytest.MonkeyPatch,
    failure: Exception,
    with_stored_plans: bool,
) -> None:
    """Neither outage type may reconcile absence, replan, or reschedule cached rows."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    if with_stored_plans:
        _seed_morning_reminders(store, now)
    before = _morning_state_snapshot(minimal_config)
    notifier = MagicMock()

    with (
        patch("commutecompass.jobs.morning.now_nyc", return_value=now),
        patch("commutecompass.jobs.morning.CalendarClient") as calendar,
        patch("commutecompass.jobs.morning.fetch_alerts", return_value=[]),
        patch("commutecompass.jobs.morning.build_notifier", return_value=notifier),
        patch("commutecompass.jobs.morning.plan_event") as plan_event,
        patch.object(Store, "upsert_plan") as upsert_plan,
        patch.object(Store, "cancel_pings") as cancel_pings,
        patch.object(Store, "schedule_ping") as schedule_ping,
    ):
        calendar.return_value.fetch_events.side_effect = failure
        morning_run(minimal_config)

    for operation in (plan_event, upsert_plan, cancel_pings, schedule_ping):
        operation.assert_not_called()
    assert _morning_state_snapshot(minimal_config) == before
    notifier.send.assert_called_once()
    sent_text = notifier.send.call_args.args[0]
    assert "Calendar unavailable" in sent_text
    assert "could not be verified" in sent_text
    assert "No events scheduled" not in sent_text
    assert "Synthetic today" not in sent_text  # Cached plans are not presented as current.
    if isinstance(failure, AuthError):
        assert "oauth" in sent_text.lower()
        assert r"re\-run" in sent_text.lower()
        assert "commutecompass oauth" in sent_text


def test_morning_successful_empty_calendar_cancels_only_today_pings(
    minimal_config: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirmed removal invalidates plans without deleting send history/other days."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    _seed_morning_reminders(store, now)
    before = _morning_state_snapshot(minimal_config)
    assert len(before["pings"]) == 6

    with patch("commutecompass.jobs.morning.now_nyc", return_value=now):
        digest = _run_morning_capture_digest(minimal_config)

    after = _morning_state_snapshot(minimal_config)
    assert store.get_plan("today") is None
    assert store.get_pending_ping("today", "prep") is None
    assert store.get_pending_ping("today", "leave") is None
    assert after["plans"] == [row for row in before["plans"] if row[0] == "other-day"]
    # SELECT * starts with (id, event_id); other-day rows must be byte-for-byte stable.
    assert [row for row in after["pings"] if row[1] == "other-day"] == [
        row for row in before["pings"] if row[1] == "other-day"
    ]
    with sqlite3.connect(minimal_config.paths.db_path) as conn:
        assert conn.execute(
            "SELECT fired, send_attempts FROM pings WHERE id = 'today-history'",
        ).fetchone() == (1, 3)
    assert "No events scheduled for today" in digest
    assert "Calendar unavailable" not in digest

    alert = Alert(id="removed-event-alert", header="Service changed", description="Test",
                  affected_routes={"C"}, severity="WARNING")
    planner = MagicMock(side_effect=AssertionError("removed events must not be replanned"))
    poll_run(
        minimal_config, store=store, notifier=cast(TelegramNotifier, SpyNotifier()),
        fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda *args, **kw: [alert],
        plan_event_fn=planner, now_fn=lambda: now, ha_fetch_fn=lambda *args, **kw: None,
    )
    planner.assert_not_called()
    assert store.get_pending_ping("today", "prep") is None
    assert store.get_pending_ping("today", "leave") is None


@pytest.mark.parametrize("initially_stored", [False, True])
@pytest.mark.parametrize("fetch_result", ["empty", "stale-plan"])
def test_morning_stale_fetch_cannot_remove_or_replace_concurrently_committed_plan(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
    initially_stored: bool, fetch_result: str,
) -> None:
    """A slow Calendar response cannot remove or overwrite a newer generation."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    event = Event(id="concurrent-calendar", calendar_id="test-cal", calendar_name="Test",
                  title="Synthetic concurrent event", start=now + timedelta(hours=4),
                  end=now + timedelta(hours=5))
    original = Plan(event=event, route=sample_route,
                    prep_at=now + timedelta(hours=2), leave_at=now + timedelta(hours=3))
    expected = original if initially_stored else None
    if initially_stored:
        assert store.reconcile_morning_plan(original, now, expected=None)
    newer = original.model_copy(update={
        "prep_at": now + timedelta(hours=2, minutes=10),
        "leave_at": now + timedelta(hours=3, minutes=10),
    })
    committed: list[dict[str, list[tuple[Any, ...]]]] = []

    def fetch_stale(**kwargs: object) -> list[Event]:
        other = Store(minimal_config.paths.db_path)
        assert other.reconcile_morning_plan(newer, now, expected=expected)
        committed.append(_morning_state_snapshot(minimal_config))
        return [] if fetch_result == "empty" else [event]

    with patch("commutecompass.jobs.morning.CalendarClient") as calendar, patch(
        "commutecompass.jobs.morning.fetch_alerts", return_value=[],
    ), patch("commutecompass.jobs.morning.plan_event", return_value=original), patch(
        "commutecompass.jobs.morning.build_notifier", return_value=MagicMock(),
    ), patch("commutecompass.jobs.morning.now_nyc", return_value=now):
        calendar.return_value.fetch_events.side_effect = fetch_stale
        morning_run(minimal_config)
    assert len(committed) == 1
    assert _morning_state_snapshot(minimal_config) == committed[0]
    assert same_plan(store.get_plan(event.id), newer)
    leave = store.get_pending_ping(event.id, "leave")
    assert leave is not None and utc(leave.fire_at) == utc(newer.leave_at)


def test_morning_fetch_window_preserves_second_fall_hour_event(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A truncated Calendar timeMax must not turn a fold-1 event into a removal."""
    now = datetime(2026, 10, 31, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    start = datetime(2026, 11, 1, 1, 30, tzinfo=NYC_TZ, fold=1)
    event = Event(id="second-hour", calendar_id="test-cal", calendar_name="Test",
                  title="Synthetic late event", start=start,
                  end=datetime(2026, 11, 1, 2, 30, tzinfo=NYC_TZ))
    plan = Plan(event=event, route=sample_route,
                prep_at=datetime(2026, 11, 1, 1, 0, tzinfo=NYC_TZ, fold=1),
                leave_at=datetime(2026, 11, 1, 1, 15, tzinfo=NYC_TZ, fold=1))
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    assert plan.leave_at is not None
    store.schedule_ping(PingEntry(id="fold-leave", event_id=event.id, kind="leave",
                                  fire_at=plan.leave_at, message="late journey"))
    windows: list[tuple[datetime, datetime]] = []

    def fetch_events(*, calendars: object, start: datetime, end: datetime) -> list[Event]:
        windows.append((start, end))
        start_instant, event_instant, end_instant = utc(start), utc(event.start), utc(end)
        assert start_instant is not None and event_instant is not None and end_instant is not None
        return [event] if start_instant <= event_instant < end_instant else []

    with patch("commutecompass.jobs.morning.CalendarClient") as calendar, patch(
        "commutecompass.jobs.morning.plan_event", return_value=plan,
    ), patch("commutecompass.jobs.morning.fetch_alerts", return_value=[]), patch(
        "commutecompass.jobs.morning.build_notifier", return_value=MagicMock(),
    ), patch("commutecompass.jobs.morning.now_nyc", return_value=now):
        calendar.return_value.fetch_events.side_effect = fetch_events
        morning_run(minimal_config)
    assert [(utc(start), utc(end)) for start, end in windows] == [
        (datetime.fromisoformat("2026-10-31T08:00:00Z"),
         datetime.fromisoformat("2026-11-01T09:00:00Z")),
        (datetime.fromisoformat("2026-11-01T09:00:00Z"),
         datetime.fromisoformat("2026-11-02T09:00:00Z")),
    ]
    assert same_plan(store.get_plan(event.id), plan)
    leave = store.get_pending_ping(event.id, "leave")
    assert leave is not None and leave.id == "fold-leave"
    assert utc(leave.fire_at) == utc(plan.leave_at)


@pytest.mark.parametrize("starts_before_edge", [True, False], ids=["ongoing", "prep-overlap"])
def test_morning_and_poll_reconcile_shift_across_0400(
    minimal_config: Config, monkeypatch: pytest.MonkeyPatch, starts_before_edge: bool,
) -> None:
    """A shift or its preparation can overlap 04:00 without duplicating reminders."""
    now = datetime(2026, 11, 4, 3, 40, tzinfo=NYC_TZ)
    edge = now.replace(hour=4, minute=0)
    if starts_before_edge:
        prep, leave, start = (now.replace(minute=m) for m in (45, 50, 55))
    else:
        prep, leave, start = now.replace(minute=55), edge.replace(minute=5), edge.replace(minute=20)
    event = Event(
        id="early-shift", calendar_id="test-cal", calendar_name="Test", title="Synthetic shift",
        start=start, end=now.replace(hour=6, minute=0),
    )
    plan = Plan(event=event, prep_at=prep, leave_at=leave)
    store = Store(minimal_config.paths.db_path)
    notifier = SpyNotifier()
    digest_notifier = SpyNotifier()
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    monkeypatch.setattr("commutecompass.jobs.morning.now_nyc", lambda: now)

    def fetch_events(*, calendars: object, start: datetime, end: datetime) -> list[Event]:
        # The calendar returns only appointment overlaps. Its records do not
        # contain prep times; an old-day-only query misses this next-day start.
        return [event] if event.start < end and start < event.end else []

    def poll() -> None:
        poll_run(minimal_config, store=store, fetch_alerts_fn=lambda **_: [],
                 notifier=cast(TelegramNotifier, notifier), now_fn=lambda: now)

    with (
        patch("commutecompass.jobs.morning.CalendarClient") as calendar,
        patch("commutecompass.jobs.morning.plan_event", return_value=plan) as planner,
        patch("commutecompass.jobs.morning.fetch_alerts", return_value=[]),
        patch("commutecompass.jobs.morning.build_notifier", return_value=digest_notifier),
    ):
        calendar.return_value.fetch_events.side_effect = fetch_events
        morning_run(minimal_config)
        prep_ping = store.get_pending_ping(event.id, "prep")
        leave_ping = store.get_pending_ping(event.id, "leave")
        assert prep_ping is not None and utc(prep_ping.fire_at) == utc(prep)
        assert leave_ping is not None and utc(leave_ping.fire_at) == utc(leave)
        now = prep
        poll()
        assert notifier.sent == [prep_ping.message]
        expected = [prep_ping.message]
        if starts_before_edge:
            now = leave
            poll()
            expected.append(leave_ping.message)
            assert notifier.sent == expected

        now = edge
        if starts_before_edge:
            # A provider can now return the ongoing shift but no fresh trip.
            planner.return_value = Plan(event=event, error="too_imminent")
        morning_run(minimal_config)
        morning_run(minimal_config)
        digest = digest_notifier.sent[-1]
        assert digest.count(event.title) == 1  # Neither discard nor duplicate the overlap.
        if not starts_before_edge:
            assert same_plan(store.get_plan(event.id), plan)
            kept = store.get_pending_ping(event.id, "leave")
            assert kept is not None and (kept.id, utc(kept.fire_at)) == (leave_ping.id, utc(leave))
        assert store.get_pending_ping(event.id, "prep") is None
        poll()
        assert notifier.sent == expected

        if not starts_before_edge:
            now = leave
            poll()
            expected.append(leave_ping.message)
        poll()
        assert notifier.sent == expected
        assert store.get_pending_ping(event.id, "leave") is None
        with sqlite3.connect(minimal_config.paths.db_path) as conn:
            rows = conn.execute(
                "SELECT id, fired_at FROM pings WHERE event_id = ?", (event.id,),
            ).fetchall()
        assert len(rows) == 2
        assert {key: utc(datetime.fromisoformat(fired_at)) for key, fired_at in rows} == {
            prep_ping.id: utc(prep), leave_ping.id: utc(leave),
        }


@pytest.mark.parametrize("outcome", ["virtual", "past", "prep-past", "no-route"])
def test_morning_reconciles_confirmed_changes_but_retains_transient_failure(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
    outcome: str,
) -> None:
    """Old physical reminders survive outages, not confirmed obsolete deadlines."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    _seed_morning_reminders(store, now)
    original = store.get_plan("today")
    assert original is not None
    physical = original.model_copy(update={"route": sample_route})
    store.upsert_plan(physical)
    if outcome == "virtual":
        updated = Plan(event=physical.event.model_copy(update={"virtual": True}))
    elif outcome == "no-route":
        updated = Plan(event=physical.event, error="no_route")
    else:
        updated = physical.model_copy(update={
            "prep_at": now - timedelta(minutes=5),
            "leave_at": now - timedelta(minutes=1) if outcome == "past" else now + timedelta(minutes=10),
        })
    with patch("commutecompass.jobs.morning.CalendarClient") as calendar, patch(
        "commutecompass.jobs.morning.plan_event", return_value=updated,
    ), patch("commutecompass.jobs.morning.fetch_alerts", return_value=[]), patch(
        "commutecompass.jobs.morning.build_notifier", return_value=MagicMock(),
    ), patch("commutecompass.jobs.morning.now_nyc", return_value=now):
        calendar.return_value.fetch_events.return_value = [updated.event]
        morning_run(minimal_config)
        morning_run(minimal_config)  # Reconciliation must remain idempotent.

    saved = store.get_plan("today")
    assert saved is not None
    assert same_plan(saved, physical if outcome == "no-route" else updated)
    prep = store.get_pending_ping("today", "prep")
    leave = store.get_pending_ping("today", "leave")
    if outcome == "no-route":
        assert prep is not None and (prep.id, prep.send_attempts) == ("today-prep", 2)
        assert leave is not None and (leave.id, leave.send_attempts) == ("today-leave", 1)
    else:
        assert prep is None
        if outcome == "prep-past":
            assert leave is not None
            assert updated.leave_at is not None and utc(leave.fire_at) == utc(updated.leave_at)
            assert leave.send_attempts == 0  # A genuinely changed schedule is a new generation.
            assert leave.id != "today-leave"
            assert not store.release_ping("today-leave")
            with sqlite3.connect(minimal_config.paths.db_path) as conn:
                assert conn.execute(
                    "SELECT send_attempts, fired_at FROM pings WHERE id = 'today-leave'",
                ).fetchone() == (1, None)
        else:
            assert leave is None
    with sqlite3.connect(minimal_config.paths.db_path) as conn:
        assert conn.execute(
            "SELECT fired, send_attempts FROM pings WHERE id = 'today-history'",
        ).fetchone() == (1, 3)


def _run_morning_capture_digest(config: Config) -> str:
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        mock_cal = MagicMock()
        mock_cal.fetch_events.return_value = []
        mock_cal_class.return_value = mock_cal
        mock_fetch_alerts.return_value = []
        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier
        morning_run(config)
        return str(mock_notifier.send.call_args.args[0])


def test_morning_flags_dead_poll_timer(minimal_config: Config) -> None:
    """A missing/stale poll heartbeat is surfaced in the digest."""
    # No poll heartbeat recorded → stale.
    text = _run_morning_capture_digest(minimal_config)
    assert "poll loop has not run" in text.lower()


def test_morning_silent_when_poll_heartbeat_fresh(minimal_config: Config) -> None:
    """A fresh poll heartbeat means no dead-timer warning."""
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.record_job_success("poll", now_nyc())
    text = _run_morning_capture_digest(minimal_config)
    assert "poll loop has not run" not in text.lower()


@pytest.mark.usefixtures("wide_today_window")
def test_morning_run_fetches_and_plans(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Look ahead for prep overlaps without scheduling unrelated next-day plans."""
    primary_start = datetime(2026, 11, 4, 4, tzinfo=NYC_TZ)
    next_start = datetime(2026, 11, 5, 4, tzinfo=NYC_TZ)
    lookahead_end = datetime(2026, 11, 6, 4, tzinfo=NYC_TZ)
    next_event = Event(
        id="next-day", calendar_id="test-cal", calendar_name="Test",
        title="Synthetic next day appointment",
        start=datetime(2026, 11, 5, 12, tzinfo=NYC_TZ),
        end=datetime(2026, 11, 5, 13, tzinfo=NYC_TZ),
    )

    def fetch_events(*, calendars: object, start: datetime, end: datetime) -> list[Event]:
        return [
            event for event in (*today_events, next_event) if start < event.end and event.start < end
        ]

    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        # ── CalendarClient mock ─────────────────────────────────────────
        mock_cal = mock_cal_class.return_value
        mock_cal.fetch_events.side_effect = fetch_events

        # ── fetch_alerts mock ───────────────────────────────────────────
        mock_fetch_alerts.return_value = []

        # ── TelegramNotifier mock ───────────────────────────────────────
        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier

        # ── plan_event: return a successful plan for evt-1, error plan for evt-2 ─
        now = now_nyc()
        evt1_plan = Plan(
            event=today_events[0],
            route=sample_route,
            leave_at=(now + timedelta(hours=3)) - timedelta(minutes=45),
            prep_at=(now + timedelta(hours=3)) - timedelta(minutes=65),
        )
        evt2_plan = Plan(event=today_events[1], error="location_unresolved")
        next_plan = Plan(
            event=next_event,
            route=sample_route,
            prep_at=datetime(2026, 11, 5, 10, 55, tzinfo=NYC_TZ),
            leave_at=datetime(2026, 11, 5, 11, 15, tzinfo=NYC_TZ),
        )
        plans = {plan.event.id: plan for plan in (evt1_plan, evt2_plan, next_plan)}

        def mock_plan_event(event: Event, **_extra: Any) -> Plan:
            return plans[event.id]

        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            morning_run(minimal_config)

        # Calendar timeMax is exclusive for both the primary and lookahead requests.
        calls = mock_cal.fetch_events.call_args_list
        assert [(utc(call.kwargs["start"]), utc(call.kwargs["end"])) for call in calls] == [
            (utc(primary_start), utc(next_start)),
            (utc(next_start), utc(lookahead_end)),
        ]
        for call in calls:
            assert [cal.model_dump() for cal in call.kwargs["calendars"]] == [
                cal.model_dump() for cal in minimal_config.calendars
            ]

        # ── Verify store: both plans upserted ───────────────────────────
        store = Store(minimal_config.paths.db_path)
        saved_plan1 = store.get_plan("evt-1")
        saved_plan2 = store.get_plan("evt-2")
        assert saved_plan1 is not None
        assert saved_plan2 is not None

        # ── Verify pings scheduled for evt-1 (evt-2 has no route/leave_at) ─
        pending = store.pending_pings(before=lookahead_end)
        ping_map = {p.event_id: p for p in pending}

        assert "evt-1" in ping_map
        prep_ping = next(p for p in pending if p.kind == "prep" and p.event_id == "evt-1")
        leave_ping = next(p for p in pending if p.kind == "leave" and p.event_id == "evt-1")
        assert utc(prep_ping.fire_at) == utc(evt1_plan.prep_at)
        assert utc(leave_ping.fire_at) == utc(evt1_plan.leave_at)

        # Neither the unresolved event nor the non-overlapping lookahead
        # appointment should get any reminder, including after today's cutoff.
        assert "evt-2" not in ping_map
        assert next_event.id not in ping_map

        # ── Verify digest was built and sent ─────────────────────────────
        mock_notifier.send.assert_called_once()
        digest_text = mock_notifier.send.call_args[0][0]
        assert "Example Class" in digest_text
        assert "Team Meeting" in digest_text
        assert next_event.title not in digest_text


def test_morning_run_skips_past_pings(
    minimal_config: Config,
    tmp_path: Path,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Pings with fire_at in the past are not scheduled."""
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        mock_cal = MagicMock()
        mock_cal.fetch_events.return_value = today_events
        mock_cal_class.return_value = mock_cal

        mock_fetch_alerts.return_value = []
        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier

        now = now_nyc()
        # Plan where leave_at is already in the past
        past_leave = now - timedelta(minutes=10)
        past_plan = Plan(
            event=today_events[0],
            route=sample_route,
            leave_at=past_leave,
            prep_at=past_leave - timedelta(minutes=20),
        )

        def mock_plan_event(event: Event, config: Config, venues: Any, store: Any, llm: Any, *, mode_override: str | None = None, **_extra: Any) -> Plan:
            return past_plan

        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            morning_run(minimal_config)

        store = Store(minimal_config.paths.db_path)
        pending = store.pending_pings(before=now + timedelta(days=1))
        # No pings should be scheduled because both prep_at and leave_at are in the past
        assert pending == []


@pytest.mark.usefixtures("wide_today_window")
def test_morning_run_idempotent(
    minimal_config: Config,
    tmp_path: Path,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Re-running morning replaces, not stacks, pending pings for each (event_id, kind).

    The dedup invariant: scheduling the same (event_id, kind) twice results in
    a single effective pending ping — the second run's values (fire_at/message)
    replace the first, without multiplying the ping row count.
    """
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        mock_cal = MagicMock()
        mock_cal_class.return_value = mock_cal
        mock_fetch_alerts.return_value = []
        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier

        now = now_nyc()
        plan1 = Plan(
            event=today_events[0],
            route=sample_route,
            leave_at=now + timedelta(hours=3) - timedelta(minutes=45),
            prep_at=now + timedelta(hours=3) - timedelta(minutes=65),
        )
        plan2 = Plan(event=today_events[1], error="location_unresolved")

        call_count = 0

        def mock_plan_event(event: Event, config: Config, venues: Any, store: Any, llm: Any, *, mode_override: str | None = None, **_extra: Any) -> Plan:
            nonlocal call_count
            call_count += 1
            if event.id == "evt-1":
                return plan1
            return plan2

        # First run: fetch_events returns 2 events
        mock_cal.fetch_events.return_value = today_events

        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            morning_run(minimal_config)

        # Second run: same events — should overwrite cleanly
        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            morning_run(minimal_config)

        # plan_event should have been called 4 times total (2 events × 2 runs)
        assert call_count == 4

        import sqlite3
        from contextlib import closing
        with closing(sqlite3.connect(minimal_config.paths.db_path)) as conn, conn:
            rows = conn.execute("SELECT COUNT(*) FROM pings").fetchone()
            # Dedup invariant: one prep + one leave ping for evt-1 (evt-2 has no route → 0 pings).
            # Second run replaces the first run's pings, it does not stack — total = 2, not 4.
            assert rows[0] == 2


def test_morning_run_cancel_stale_pings(
    minimal_config: Config,
    tmp_path: Path,
    today_events: list[Event],
    sample_route: Route,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    """Events removed from the calendar have their pings cancelled."""
    now = set_logical_day_clock(datetime(2026, 11, 4, 9, tzinfo=NYC_TZ))
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class, patch("commutecompass.jobs.morning.now_nyc", return_value=now):
        mock_cal = MagicMock()
        mock_fetch_alerts.return_value = []
        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier
        mock_cal_class.return_value = mock_cal

        store = Store(minimal_config.paths.db_path)
        store.init_schema()

        # Pre-existing plan + pings for an event that will NOT appear today
        stale_event = Event(
            id="stale-evt",
            calendar_id="test-cal",
            calendar_name="Test",
            title="Old Rehearsal",
            start=now + timedelta(hours=2),
            end=now + timedelta(hours=4),
            location_raw="200 Example St",
        )
        stale_route = sample_route
        stale_plan = Plan(
            event=stale_event,
            route=stale_route,
            leave_at=now + timedelta(hours=2) - timedelta(minutes=45),
            prep_at=now + timedelta(hours=2) - timedelta(minutes=65),
        )
        store.upsert_plan(stale_plan)
        assert stale_plan.prep_at is not None
        assert stale_plan.leave_at is not None
        store.schedule_ping(
            PingEntry(
                id="stale-ping-1",
                event_id="stale-evt",
                kind="prep",
                fire_at=stale_plan.prep_at,
                message="old prep",
            )
        )
        store.schedule_ping(
            PingEntry(
                id="stale-ping-2",
                event_id="stale-evt",
                kind="leave",
                fire_at=stale_plan.leave_at,
                message="old leave",
            )
        )

        # First run's events — evt-1 but NOT the stale event
        mock_cal.fetch_events.return_value = [today_events[0]]

        plan1 = Plan(
            event=today_events[0],
            route=sample_route,
            leave_at=now + timedelta(hours=3) - timedelta(minutes=45),
            prep_at=now + timedelta(hours=3) - timedelta(minutes=65),
        )

        def mock_plan_event(event: Event, config: Config, venues: Any, store: Any, llm: Any, *, mode_override: str | None = None, **_extra: Any) -> Plan:
            return plan1

        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            morning_run(minimal_config)

        # Stale pings should be gone
        remaining = store.pending_pings(before=now + timedelta(days=1))
        stale_remaining = [p for p in remaining if p.event_id == "stale-evt"]
        assert stale_remaining == []


@pytest.mark.usefixtures("wide_today_window")
def test_morning_run_with_affecting_alerts(
    minimal_config: Config,
    tmp_path: Path,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Digest includes affecting MTA alerts."""
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        mock_cal = MagicMock()
        mock_cal.fetch_events.return_value = today_events
        mock_cal_class.return_value = mock_cal

        # Return an alert affecting the C line
        alert = Alert(
            id="alert-c-1",
            header="C train delays",
            description="Expect delays on the C line",
            affected_routes={"C"},
            affected_systems={"MTA Subway"},
            active_periods=[
                (now_nyc() - timedelta(hours=1), now_nyc() + timedelta(hours=4))
            ],
            severity="WARNING",
        )
        mock_fetch_alerts.return_value = [alert]

        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier

        now = now_nyc()
        plan1 = Plan(
            event=today_events[0],
            route=sample_route,
            leave_at=now + timedelta(hours=3) - timedelta(minutes=45),
            prep_at=now + timedelta(hours=3) - timedelta(minutes=65),
        )
        plan2 = Plan(event=today_events[1], error="location_unresolved")

        def mock_plan_event(event: Event, config: Config, venues: Any, store: Any, llm: Any, *, mode_override: str | None = None, **_extra: Any) -> Plan:
            if event.id == "evt-1":
                return plan1
            return plan2

        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            morning_run(minimal_config)

        mock_notifier.send.assert_called_once()
        digest_text = mock_notifier.send.call_args[0][0]
        assert "C train delays" in digest_text


@pytest.mark.usefixtures("wide_today_window")
def test_morning_run_telegram_failure_is_not_fatal(
    minimal_config: Config,
    tmp_path: Path,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Telegram send failure doesn't raise; it logs and continues."""
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        mock_cal = MagicMock()
        mock_cal.fetch_events.return_value = today_events
        mock_cal_class.return_value = mock_cal

        mock_fetch_alerts.return_value = []

        mock_notifier = MagicMock()
        mock_notifier.send.return_value = False  # Telegram failure
        mock_notifier_class.return_value = mock_notifier

        now = now_nyc()
        plan1 = Plan(
            event=today_events[0],
            route=sample_route,
            leave_at=now + timedelta(hours=3) - timedelta(minutes=45),
            prep_at=now + timedelta(hours=3) - timedelta(minutes=65),
        )

        def mock_plan_event(event: Event, config: Config, venues: Any, store: Any, llm: Any, *, mode_override: str | None = None, **_extra: Any) -> Plan:
            return plan1

        with patch("commutecompass.jobs.morning.plan_event", side_effect=mock_plan_event):
            # Should NOT raise
            morning_run(minimal_config)

        # Plans still persisted
        store = Store(minimal_config.paths.db_path)
        assert store.get_plan("evt-1") is not None


def test_morning_run_empty_calendar(
    minimal_config: Config,
    tmp_path: Path,
) -> None:
    """Empty calendar: digest sent with 'no events' message."""
    with patch("commutecompass.jobs.morning.CalendarClient") as mock_cal_class, patch(
        "commutecompass.jobs.morning.fetch_alerts"
    ) as mock_fetch_alerts, patch(
        "commutecompass.jobs.morning.build_notifier"
    ) as mock_notifier_class:
        mock_cal = MagicMock()
        mock_cal.fetch_events.return_value = []
        mock_cal_class.return_value = mock_cal

        mock_fetch_alerts.return_value = []

        mock_notifier = MagicMock()
        mock_notifier.send.return_value = True
        mock_notifier_class.return_value = mock_notifier

        morning_run(minimal_config)

        mock_notifier.send.assert_called_once()
        digest_text = mock_notifier.send.call_args[0][0]
        assert "No events" in digest_text or "today" in digest_text.lower()


# ─────────── Poll job tests ────────────────────────────────────────────────────

class SpyNotifier:
    """Notifier that records sends and is configurable per-call."""

    def __init__(self, return_value: bool = True) -> None:
        self.sent: list[str] = []
        self._return_value = return_value

    def send(self, text: str) -> bool:
        self.sent.append(text)
        return self._return_value


class TelegramNotifierProto(Protocol):
    """Duck-typed notifier protocol matching TelegramNotifier.send signature."""

    def send(self, text: str, parse_mode: str = "MarkdownV2") -> bool: ...


class MockPlanner:
    """Plan-event stand-in that returns a pre-configured plan or records the call."""

    def __init__(
        self,
        plan: Plan | None = None,
        raise_on: Exception | None = None,
    ) -> None:
        self.plan = plan
        self.raise_on = raise_on
        self.calls: list[Event] = []

    def __call__(self, event: Event, **kwargs: object) -> Plan:
        self.calls.append(event)
        if self.raise_on:
            raise self.raise_on
        assert self.plan is not None
        return self.plan


# ── Due ping fires once ────────────────────────────────────────────────────────

def test_poll_fires_due_ping_once(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """A due ping is sent exactly once; a second poll run does not refire."""
    now = now_nyc()

    # Build the plan and its leave_at
    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    prep_at = leave_at - timedelta(minutes=20)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    # A leave ping that is already due
    due_ping = PingEntry(
        id="ping-due-1",
        event_id=today_events[0].id,
        kind="leave",
        fire_at=now - timedelta(minutes=5),
        fired=False,
        message="🚶 *Leave now* — Test Event",
    )

    # Persist the plan and ping
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(due_ping)

    notifier = SpyNotifier()

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now,
    )

    # Ping should have been fired exactly once
    assert len(notifier.sent) == 1
    assert notifier.sent[0] == "🚶 *Leave now* — Test Event"

    # Running poll again should NOT fire the same ping (marked fired)
    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now + timedelta(minutes=1),
    )
    assert len(notifier.sent) == 1  # still exactly 1


# ── New alert triggers replan + service_update + alert seen ────────────────────

def test_poll_new_alert_triggers_replan_and_service_update(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
    wide_today_window: None,
) -> None:
    """A newly-affecting alert causes replan, service_update send, upsert, and mark-seen."""
    now = now_nyc()

    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    prep_at = leave_at - timedelta(minutes=20)
    original_plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    # New route with a later leave_at (15 min later)
    new_leave_at = leave_at + timedelta(minutes=15)
    new_prep_at = new_leave_at - timedelta(minutes=20)
    new_route = Route(
        legs=[
            TransitLeg(
                mode="TRANSIT",
                system="MTA Subway",
                line="C",
                headsign="Fulton St (delayed)",
                depart_at=new_leave_at - timedelta(minutes=45),
                arrive_at=new_leave_at,
                duration_seconds=2700,
                summary="C train to Fulton St (delayed)",
            ),
        ],
        depart_at=new_leave_at - timedelta(minutes=45),
        arrive_at=new_leave_at,
        total_duration_seconds=2700,
        transfers=0,
    )
    replanned_plan = Plan(
        event=today_events[0],
        route=new_route,
        leave_at=new_leave_at,
        prep_at=new_prep_at,
    )

    alert = Alert(
        id="alert-c-new",
        header="C train delays",
        description="Expect delays on the C line due to signal problems.",
        affected_routes={"C"},
        affected_systems={"MTA Subway"},
        active_periods=[(now - timedelta(hours=1), now + timedelta(hours=2))],
        severity="WARNING",
        url=None,
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(original_plan)

    notifier = SpyNotifier()
    planner = MockPlanner(replanned_plan)

    # Alert is not yet marked seen
    assert not store.is_alert_seen(alert.id, today_events[0].id)

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda alerts, route, at_time: [alert]
        if alert in alerts
        else [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
    )

    # Replan should have been called with the event
    assert len(planner.calls) == 1
    assert planner.calls[0].id == today_events[0].id

    # Service update should have been sent (some message about C line)
    assert any("C train" in s or "delays" in s for s in notifier.sent)

    # Alert should now be marked seen
    assert store.is_alert_seen(alert.id, today_events[0].id)


# ── Re-running poll does not refire ─────────────────────────────────────────

def test_poll_rerun_does_not_replan_or_resend(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Re-running poll on the same already-seen alert skips replan and resend."""
    now = now_nyc()

    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    prep_at = leave_at - timedelta(minutes=20)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    alert = Alert(
        id="alert-c-seen",
        header="C train delays",
        description="Expect delays on the C line.",
        affected_routes={"C"},
        affected_systems={"MTA Subway"},
        active_periods=[(now - timedelta(hours=1), now + timedelta(hours=2))],
        severity="WARNING",
        url=None,
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    # Pre-mark alert as seen
    store.mark_alert_seen(alert.id, today_events[0].id)

    notifier = SpyNotifier()
    planner = MockPlanner(plan)

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda alerts, route, at_time: [alert]
        if alert in alerts
        else [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
    )

    # No replan (alert already seen)
    assert len(planner.calls) == 0
    # No messages sent
    assert len(notifier.sent) == 0


# ── Quiet hours suppresses prep but not leave ──────────────────────────────────

def test_poll_quiet_hours_suppresses_prep_not_leave(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
    set_logical_day_clock: Callable[[datetime], datetime],
) -> None:
    """During quiet hours, prep pings are suppressed but leave pings fire."""
    # Use the same fixed quiet-hours clock for poll and store day selection.
    now = set_logical_day_clock(datetime(2026, 5, 12, 23, 30, tzinfo=NYC_TZ))
    quiet_start = now.replace(hour=22, minute=0, second=0, microsecond=0).timetz()
    quiet_end = now.replace(hour=7, minute=0, second=0, microsecond=0).timetz()
    minimal_config.scheduling.quiet_hours_start = quiet_start
    minimal_config.scheduling.quiet_hours_end = quiet_end

    leave_at = now - timedelta(minutes=5)
    prep_at = leave_at - timedelta(minutes=20)
    # An upcoming event must not be expired before quiet-hours filtering runs.
    event = today_events[0].model_copy(update={
        "start": now + timedelta(hours=1), "end": now + timedelta(hours=2),
    })
    route_shift = leave_at - sample_route.depart_at
    route = sample_route.model_copy(update={
        "depart_at": leave_at,
        "arrive_at": sample_route.arrive_at + route_shift,
        "legs": [leg.model_copy(update={
            "depart_at": leg.depart_at + route_shift,
            "arrive_at": leg.arrive_at + route_shift,
        }) for leg in sample_route.legs],
    })
    plan = Plan(
        event=event,
        route=route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    # Both pings are already due
    leave_ping = PingEntry(
        id="ping-leave-qh",
        event_id=event.id,
        kind="leave",
        fire_at=leave_at,
        fired=False,
        message="🚶 *Leave now*",
    )
    prep_ping = PingEntry(
        id="ping-prep-qh",
        event_id=event.id,
        kind="prep",
        fire_at=prep_at,
        fired=False,
        message="⏰ *Start prep*",
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(leave_ping)
    store.schedule_ping(prep_ping)

    notifier = SpyNotifier()

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now,
    )

    # Leave ping fires
    assert "🚶 *Leave now*" in notifier.sent
    # Prep ping is suppressed during quiet hours
    assert "⏰ *Start prep*" not in notifier.sent


# ── No duplicate sends for seen alerts ───────────────────────────────────────

def test_poll_no_duplicate_service_updates_for_seen_alert(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
    wide_today_window: None,
) -> None:
    """A seen alert does not cause a second service update when re-encountered."""
    now = now_nyc()

    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    prep_at = leave_at - timedelta(minutes=20)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    alert = Alert(
        id="alert-c-dup",
        header="C train delays",
        description="Expect delays on the C line.",
        affected_routes={"C"},
        affected_systems={"MTA Subway"},
        active_periods=[(now - timedelta(hours=1), now + timedelta(hours=2))],
        severity="WARNING",
        url=None,
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)

    notifier = SpyNotifier()

    # ── First poll: alert is new → replan (with a different route) → service update
    # Build a meaningfully different new plan (later leave_at triggers threshold)
    new_leave_at = leave_at + timedelta(minutes=15)
    new_prep_at = new_leave_at - timedelta(minutes=20)
    new_route = Route(
        legs=[
            TransitLeg(
                mode="TRANSIT",
                system="MTA Subway",
                line="C",
                headsign="Fulton St (delayed)",
                depart_at=new_leave_at - timedelta(minutes=45),
                arrive_at=new_leave_at,
                duration_seconds=2700,
                summary="C train to Fulton St (delayed)",
            ),
        ],
        depart_at=new_leave_at - timedelta(minutes=45),
        arrive_at=new_leave_at,
        total_duration_seconds=2700,
        transfers=0,
    )
    replanned_plan = Plan(
        event=today_events[0],
        route=new_route,
        leave_at=new_leave_at,
        prep_at=new_prep_at,
    )
    planner = MockPlanner(replanned_plan)

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda alerts, route, at_time: [alert]
        if alert in alerts
        else [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
    )

    first_send_count = len(notifier.sent)
    assert first_send_count >= 1, f"Expected at least 1 send, got {first_send_count}: {notifier.sent}"

    # ── Second poll: same alert now seen → no replan → no new send
    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda alerts, route, at_time: [alert]
        if alert in alerts
        else [],
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(replanned_plan),
        now_fn=lambda: now + timedelta(minutes=1),
    )

    # No additional messages
    assert len(notifier.sent) == first_send_count


def test_poll_uses_select_alerts_fn_for_smarter_filtering(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
    wide_today_window: None,
) -> None:
    now = now_nyc()

    leave_at = (now + timedelta(hours=2)) - timedelta(minutes=45)
    prep_at = leave_at - timedelta(minutes=20)
    original_plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    # Build changed plan so a selected alert causes a service update.
    new_leave_at = leave_at + timedelta(minutes=20)
    new_route = Route(
        legs=[
            TransitLeg(
                mode="TRANSIT",
                system="MTA Subway",
                line="C",
                headsign="Delayed",
                depart_at=new_leave_at - timedelta(minutes=45),
                arrive_at=new_leave_at,
                duration_seconds=2700,
                summary="C delayed",
            ),
        ],
        depart_at=new_leave_at - timedelta(minutes=45),
        arrive_at=new_leave_at,
        total_duration_seconds=2700,
        transfers=0,
    )
    replanned = Plan(
        event=today_events[0],
        route=new_route,
        leave_at=new_leave_at,
        prep_at=new_leave_at - timedelta(minutes=20),
    )

    actionable = Alert(
        id="a-action",
        header="C train delays",
        description="Serious delays",
        affected_routes={"C"},
        affected_systems={"MTA Subway"},
        active_periods=[(now - timedelta(hours=1), now + timedelta(hours=1))],
        severity="WARNING",
        url=None,
    )
    noise = Alert(
        id="a-noise",
        header="Elevator unavailable",
        description="Use stairs",
        affected_routes={"C"},
        affected_systems={"MTA Subway"},
        active_periods=[(now - timedelta(hours=1), now + timedelta(hours=1))],
        severity="INFO",
        url=None,
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(original_plan)

    planner = MockPlanner(replanned)
    notifier = SpyNotifier()

    def select_only_actionable(alerts: list[Alert], route: Route, at_time: datetime, llm: Any = None) -> list[Alert]:
        return [a for a in alerts if a.id == "a-action"]

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [actionable, noise],
        select_alerts_fn=select_only_actionable,
        # The notifier param is Optional[TelegramNotifier]. SpyNotifier is duck-type
        # compatible (same send signature) but not a subclass, so we cast it
        # to TelegramNotifier to satisfy mypy while preserving runtime behavior.
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
    )

    assert len(planner.calls) == 1
    assert store.is_alert_seen("a-action", today_events[0].id)
    assert not store.is_alert_seen("a-noise", today_events[0].id)


# ── Home Assistant pull + location-driven replan ───────────────────────────────


def _ha_enabled(cfg: Config) -> Config:
    from commutecompass.config import HomeAssistantConfig

    return cfg.model_copy(
        update={
            "home_assistant": HomeAssistantConfig(
                enabled=True,
                base_url="http://ha",
                entity_id="device_tracker.iphone",
                home_zone="home",
                max_age_minutes=30,
                replan_window_minutes=30,
            ),
            "home_assistant_token": "tok",
        }
    )


def test_poll_calls_ha_fetch_when_enabled_and_skips_when_disabled(
    minimal_config: Config,
) -> None:
    """ha_fetch_fn is invoked once when enabled; not called when disabled."""
    from commutecompass.models import CurrentLocation

    now = now_nyc()
    cfg_on = _ha_enabled(minimal_config)
    store = Store(cfg_on.paths.db_path)
    store.init_schema()

    fetch_calls: list[tuple[str, str, str]] = []

    def _fetch(base_url: str, entity_id: str, token: str, **_kw: Any) -> CurrentLocation:
        fetch_calls.append((base_url, entity_id, token))
        return CurrentLocation(
            lat=40.7128, lon=-74.006, zone="not_home", captured_at=now
        )

    poll_run(
        cfg_on,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, SpyNotifier()),
        plan_event_fn=MockPlanner(plan=Plan(event=Event(
            id="evt-x", calendar_id="c", calendar_name="C",
            title="t", start=now, end=now,
        ))),
        now_fn=lambda: now,
        ha_fetch_fn=_fetch,
    )

    assert len(fetch_calls) == 1
    assert fetch_calls[0] == ("http://ha", "device_tracker.iphone", "tok")
    # Latest location persisted
    cl = store.get_current_location()
    assert cl is not None and cl.lat == 40.7128

    # When disabled, no fetch should happen
    fetch_calls.clear()
    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, SpyNotifier()),
        plan_event_fn=MockPlanner(plan=Plan(event=Event(
            id="evt-x", calendar_id="c", calendar_name="C",
            title="t", start=now, end=now,
        ))),
        now_fn=lambda: now,
        ha_fetch_fn=_fetch,
    )
    assert fetch_calls == []


def test_poll_location_replan_sends_update_when_route_shifts(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
    wide_today_window: None,
) -> None:
    """Within replan window, a shifted leave_at triggers a location update."""
    cfg = _ha_enabled(minimal_config)
    now = now_nyc()

    # leave_at is 10 min from now → inside the 30-min replan window
    old_leave = now + timedelta(minutes=10)
    old_prep = old_leave - timedelta(minutes=20)
    old_plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=old_leave,
        prep_at=old_prep,
    )

    store = Store(cfg.paths.db_path)
    store.init_schema()
    store.upsert_plan(old_plan)

    # New plan has leave_at 15 min later → significant shift
    new_leave = old_leave + timedelta(minutes=15)
    new_prep = new_leave - timedelta(minutes=20)
    new_route = Route(
        legs=[
            TransitLeg(
                mode="WALKING", system=None, line=None, headsign=None,
                depart_at=new_leave, arrive_at=new_leave + timedelta(minutes=10),
                duration_seconds=600, summary="Walk",
            ),
        ],
        depart_at=new_leave,
        arrive_at=new_leave + timedelta(minutes=10),
        total_duration_seconds=600,
        transfers=0,
    )
    new_plan = Plan(event=today_events[0], route=new_route, leave_at=new_leave, prep_at=new_prep)

    notifier = SpyNotifier()
    planner = MockPlanner(plan=new_plan)

    poll_run(
        cfg,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
        ha_fetch_fn=lambda *a, **kw: None,
    )

    # Update was sent
    assert any("Location update" in m for m in notifier.sent)
    # Plan was upserted (new leave_at persisted)
    saved = store.get_plan(today_events[0].id)
    assert saved is not None and utc(saved.leave_at) == utc(new_leave)


def test_poll_ha_alarm_fires_for_prep_and_leave_only(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """When ha_alarm_notifier is supplied, it fires alongside the primary notifier
    for prep/leave pings only — not for digest or service_update."""
    now = now_nyc()

    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    prep_at = leave_at - timedelta(minutes=20)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=prep_at,
    )

    leave_ping = PingEntry(
        id="ping-leave",
        event_id=today_events[0].id,
        kind="leave",
        fire_at=now + timedelta(minutes=1),
        fired=False,
        message="leave now",
    )
    prep_ping = PingEntry(
        id="ping-prep",
        event_id=today_events[0].id,
        kind="prep",
        fire_at=now - timedelta(minutes=21),
        fired=False,
        message="get ready",
    )
    digest_ping = PingEntry(
        id="ping-digest",
        event_id=today_events[0].id,
        kind="digest",
        fire_at=now - timedelta(minutes=120),
        fired=False,
        message="digest body",
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(leave_ping)
    store.schedule_ping(prep_ping)
    store.schedule_ping(digest_ping)

    notifier = SpyNotifier()
    alarm = SpyNotifier()

    # Configure alarm kinds via config — default is ["prep", "leave"]
    minimal_config.home_assistant.alarm.enabled = True
    minimal_config.home_assistant.alarm.service = "script.commute_alarm"

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        ha_alarm_notifier=cast(TelegramNotifier, alarm),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now,
    )

    assert set(notifier.sent) == {"get ready", "digest body"}
    assert alarm.sent == ["get ready"]
    poll_run(
        minimal_config, store=store, notifier=cast(TelegramNotifier, notifier),
        ha_alarm_notifier=cast(TelegramNotifier, alarm),
        fetch_alerts_fn=lambda **kw: [], alerts_affecting_route_fn=lambda *a, **kw: [],
        plan_event_fn=MockPlanner(plan), now_fn=lambda: now + timedelta(minutes=1),
    )
    # Primary notifier saw all three pings at their proper times.
    assert set(notifier.sent) == {"leave now", "get ready", "digest body"}
    # Alarm notifier saw only prep + leave — digest is NOT alarm-worthy
    assert set(alarm.sent) == {"leave now", "get ready"}


def test_poll_ha_alarm_failure_does_not_unfire_primary(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """If the HA alarm POST fails, the primary ping stays marked-fired and is not
    re-attempted on the next poll."""
    now = now_nyc()

    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=leave_at - timedelta(minutes=20),
    )
    leave_ping = PingEntry(
        id="ping-leave",
        event_id=today_events[0].id,
        kind="leave",
        fire_at=now - timedelta(minutes=1),
        fired=False,
        message="leave now",
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(leave_ping)

    notifier = SpyNotifier()
    failing_alarm = SpyNotifier(return_value=False)

    minimal_config.home_assistant.alarm.enabled = True
    minimal_config.home_assistant.alarm.service = "script.commute_alarm"

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        ha_alarm_notifier=cast(TelegramNotifier, failing_alarm),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now,
    )

    # Primary fired once, alarm attempted once
    assert notifier.sent == ["leave now"]
    assert failing_alarm.sent == ["leave now"]

    # Second poll: ping was marked fired despite alarm failure → no resend
    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        ha_alarm_notifier=cast(TelegramNotifier, failing_alarm),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now + timedelta(minutes=1),
    )
    assert notifier.sent == ["leave now"]
    assert failing_alarm.sent == ["leave now"]


def test_poll_ha_alarm_not_fired_when_disabled(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """When alarm.enabled = False (the default), no HA alarm fires even if a
    notifier instance is somehow available."""
    now = now_nyc()

    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=leave_at - timedelta(minutes=20),
    )
    leave_ping = PingEntry(
        id="ping-leave",
        event_id=today_events[0].id,
        kind="leave",
        fire_at=now - timedelta(minutes=1),
        fired=False,
        message="leave now",
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(leave_ping)

    notifier = SpyNotifier()

    # Don't enable alarm; ha_alarm_notifier defaults to None and build_ha_alarm_notifier
    # returns None because alarm.enabled is False.
    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now,
    )

    assert notifier.sent == ["leave now"]


def test_poll_location_replan_outside_window_is_noop(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Plans whose leave_at is far in the future are not replanned by phase 5."""
    cfg = _ha_enabled(minimal_config)
    now = now_nyc()

    # leave_at 2 hours from now → outside default 30 min window
    far_leave = now + timedelta(hours=2)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=far_leave,
        prep_at=far_leave - timedelta(minutes=20),
    )
    store = Store(cfg.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)

    notifier = SpyNotifier()
    planner = MockPlanner(plan=plan)

    poll_run(
        cfg,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
        ha_fetch_fn=lambda *a, **kw: None,
    )

    assert planner.calls == []  # no replan attempted
    assert notifier.sent == []


def test_poll_location_replan_skips_leg_only_change(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """A sub-threshold leave_at shift with only leg-set differences must not notify.

    Reproduces the spam pattern where the planner flaps between two
    near-equivalent options (Mixed transit vs Subway-C-only) at the same
    leave time. Phase 5 should ignore these.
    """
    cfg = _ha_enabled(minimal_config)
    now = now_nyc()

    old_leave = now + timedelta(minutes=10)
    old_prep = old_leave - timedelta(minutes=20)
    old_plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=old_leave,
        prep_at=old_prep,
    )

    store = Store(cfg.paths.db_path)
    store.init_schema()
    store.upsert_plan(old_plan)

    # New plan: leave_at drifts by 1 minute, legs flip to a different system/line.
    new_leave = old_leave + timedelta(minutes=1)
    new_prep = new_leave - timedelta(minutes=20)
    new_route = Route(
        legs=[
            TransitLeg(
                mode="TRANSIT", system="MTA Subway", line="A", headsign="Far Rockaway",
                depart_at=new_leave, arrive_at=new_leave + timedelta(minutes=30),
                duration_seconds=1800, summary="A train",
            ),
        ],
        depart_at=new_leave,
        arrive_at=new_leave + timedelta(minutes=30),
        total_duration_seconds=1800,
        transfers=0,
    )
    new_plan = Plan(event=today_events[0], route=new_route, leave_at=new_leave, prep_at=new_prep)

    notifier = SpyNotifier()
    planner = MockPlanner(plan=new_plan)

    poll_run(
        cfg,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
        ha_fetch_fn=lambda *a, **kw: None,
    )

    # No location update sent, and the stored plan is unchanged.
    assert not any("Location update" in m for m in notifier.sent)
    saved = store.get_plan(today_events[0].id)
    assert saved is not None and utc(saved.leave_at) == utc(old_leave)


def test_poll_mta_fetch_cached_within_ttl(
    minimal_config: Config,
) -> None:
    """Two poll runs within the cache TTL must hit the MTA feed only once.

    Exercises the production fetch path (no fetch_alerts_fn injection) by
    patching commutecompass.mta.fetch_alerts. The module-level cache is reset
    before and after so other tests are unaffected.
    """
    from commutecompass.jobs import poll as poll_mod

    cfg = _ha_enabled(minimal_config)
    store = Store(cfg.paths.db_path)
    store.init_schema()

    now = now_nyc()
    later = now + timedelta(seconds=60)  # well under the 180s TTL

    fetch_calls: list[dict[str, Any]] = []

    def _counting_fetch(**kw: Any) -> list[Any]:
        fetch_calls.append(kw)
        return []

    poll_mod._alerts_cache = None
    try:
        with patch("commutecompass.mta.fetch_alerts", _counting_fetch):
            poll_run(
                cfg,
                store=store,
                notifier=cast(TelegramNotifier, SpyNotifier()),
                plan_event_fn=MockPlanner(plan=Plan(event=Event(
                    id="evt-x", calendar_id="c", calendar_name="C",
                    title="t", start=now, end=now,
                ))),
                now_fn=lambda: now,
                ha_fetch_fn=lambda *a, **kw: None,
            )
            poll_run(
                cfg,
                store=store,
                notifier=cast(TelegramNotifier, SpyNotifier()),
                plan_event_fn=MockPlanner(plan=Plan(event=Event(
                    id="evt-x", calendar_id="c", calendar_name="C",
                    title="t", start=later, end=later,
                ))),
                now_fn=lambda: later,
                ha_fetch_fn=lambda *a, **kw: None,
            )

        assert len(fetch_calls) == 1, (
            f"expected 1 MTA fetch within TTL, got {len(fetch_calls)}"
        )
    finally:
        poll_mod._alerts_cache = None


def _seed_alert_plans(config: Config, route: Route, now: datetime, count: int = 1) -> tuple[Store, list[Plan], Alert]:
    store = Store(config.paths.db_path)
    store.init_schema()
    plans = []
    for index in range(count):
        start = now + timedelta(hours=3 + index)
        event = Event(id=f"alert-event-{index}", calendar_id="test-cal", calendar_name="Test",
                      title=f"Synthetic event {index}", start=start, end=start + timedelta(hours=1))
        plan = Plan(event=event, route=route, leave_at=start - timedelta(minutes=45),
                    prep_at=start - timedelta(minutes=65))
        store.upsert_plan(plan)
        plans.append(plan)
    alert = Alert(id="shared-alert", header="Transit service changed", description="Test delay",
                  affected_routes={"C"}, severity="WARNING")
    return store, plans, alert


def _changed_alert_plan(plan: Plan) -> Plan:
    assert plan.leave_at is not None and plan.prep_at is not None
    return plan.model_copy(update={"leave_at": plan.leave_at - timedelta(minutes=10),
                                   "prep_at": plan.prep_at - timedelta(minutes=10)})


@pytest.mark.parametrize("first_outcome", ["exception", "unchanged", "send-failure"])
def test_poll_first_affected_event_without_delivery_cannot_hide_second_change(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
    first_outcome: str,
) -> None:
    """Processing A is not an announcement of B's changed commute."""
    from commutecompass.format import format_service_update

    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store, plans, alert = _seed_alert_plans(minimal_config, sample_route, now, count=2)
    changed = {plan.event.id: _changed_alert_plan(plan) for plan in plans}
    calls: list[str] = []

    def planner(event: Event, **kwargs: object) -> Plan:
        calls.append(event.id)
        if event.id == plans[0].event.id:
            if first_outcome == "exception":
                raise RuntimeError("temporary planning failure")
            if first_outcome == "unchanged":
                return plans[0]
        return changed[event.id]

    notifier = FlakyNotifier(fail_times=1 if first_outcome == "send-failure" else 0)
    poll_run(
        minimal_config, store=store, fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda *args, **kw: [alert],
        notifier=cast(TelegramNotifier, notifier), plan_event_fn=planner,
        now_fn=lambda: now, ha_fetch_fn=lambda *args, **kw: None,
    )
    assert calls == [plan.event.id for plan in plans]
    second = changed[plans[1].event.id]
    assert second.route is not None
    expected = format_service_update(second, alert, second.route)
    assert notifier.sent[-1] == expected
    assert len(notifier.sent) == (2 if first_outcome == "send-failure" else 1)
    assert same_plan(store.get_plan(second.event.id), second)
    assert store.is_alert_seen_today(alert.id)
    sent = list(notifier.sent)
    poll_run(
        minimal_config, store=Store(minimal_config.paths.db_path),
        fetch_alerts_fn=lambda **kw: [], alerts_affecting_route_fn=lambda *args, **kw: [],
        notifier=cast(TelegramNotifier, notifier), plan_event_fn=planner,
        now_fn=lambda: now + timedelta(minutes=1), ha_fetch_fn=lambda *args, **kw: None,
    )
    assert notifier.sent == sent  # B's success suppresses A's failed sibling intent too.


def test_poll_failed_service_update_retries_durably_without_new_route_delta(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Committed route changes must not erase the failed notification intent."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store, plans, alert = _seed_alert_plans(minimal_config, sample_route, now)
    changed = _changed_alert_plan(plans[0])
    planner = MagicMock(return_value=changed)
    failed = SpyNotifier(return_value=False)
    poll_run(
        minimal_config, store=store, notifier=cast(TelegramNotifier, failed),
        fetch_alerts_fn=lambda **kw: [alert], alerts_affecting_route_fn=lambda *args, **kw: [alert],
        plan_event_fn=planner, now_fn=lambda: now, ha_fetch_fn=lambda *args, **kw: None,
    )
    assert len(failed.sent) == 1  # No second dispatch pass retry in this invocation.
    assert same_plan(store.get_plan(changed.event.id), changed)
    assert not store.is_alert_seen_today(alert.id)
    delivered = SpyNotifier()
    # Fresh Store simulates a later process; no feed delta/planner is available.
    reopened = Store(minimal_config.paths.db_path)
    later = now + timedelta(minutes=1)
    for _ in range(2):
        poll_run(
            minimal_config, store=reopened, notifier=cast(TelegramNotifier, delivered),
            fetch_alerts_fn=lambda **kw: [], alerts_affecting_route_fn=lambda *args, **kw: [],
            plan_event_fn=planner, now_fn=lambda: later, ha_fetch_fn=lambda *args, **kw: None,
        )
    assert delivered.sent == failed.sent
    assert reopened.is_alert_seen_today(alert.id)
    planner.assert_called_once()


def test_overlapping_poll_cannot_duplicate_inflight_service_update(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A second process entering while send is in flight cannot claim the intent."""
    now = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store, plans, alert = _seed_alert_plans(minimal_config, sample_route, now)
    changed = _changed_alert_plan(plans[0])
    second_notifier = SpyNotifier()
    outer = MagicMock()

    def send_while_another_poll_runs(text: str) -> bool:
        poll_run(
            minimal_config, store=Store(minimal_config.paths.db_path),
            notifier=cast(TelegramNotifier, second_notifier), fetch_alerts_fn=lambda **kw: [alert],
            alerts_affecting_route_fn=lambda *args, **kw: [alert],
            plan_event_fn=MockPlanner(changed), now_fn=lambda: now,
            ha_fetch_fn=lambda *args, **kw: None,
        )
        return True

    outer.send.side_effect = send_while_another_poll_runs
    poll_run(
        minimal_config, store=store, notifier=outer, fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda *args, **kw: [alert], plan_event_fn=MockPlanner(changed),
        now_fn=lambda: now, ha_fetch_fn=lambda *args, **kw: None,
    )
    outer.send.assert_called_once()
    assert second_notifier.sent == []
    assert store.is_alert_seen_today(alert.id)


# ── Daily alert dedup across events ───────────────────────────────────────────


def test_poll_dedups_same_alert_across_multiple_events(
    minimal_config: Config,
    sample_route: Route,
    wide_today_window: None,
) -> None:
    """One alert affecting two events on the same day yields exactly one send.

    Daily dedup spares the user from getting "C train delayed" three times
    just because three of today's events use the C line.  The poll still
    silently re-plans each affected event; only the *notification* is
    suppressed for the second one onward.
    """
    now = now_nyc()
    base_start = now + timedelta(hours=3)

    event_a = Event(
        id="evt-a",
        calendar_id="cal-001",
        calendar_name="Test",
        title="Event A",
        start=base_start,
        end=base_start + timedelta(hours=1),
        location_raw="200 Example St, New York, NY",
    )
    event_b = Event(
        id="evt-b",
        calendar_id="cal-001",
        calendar_name="Test",
        title="Event B",
        start=base_start + timedelta(hours=2),
        end=base_start + timedelta(hours=3),
        location_raw="200 Example St, New York, NY",
    )

    plan_a = Plan(
        event=event_a,
        route=sample_route,
        leave_at=event_a.start - timedelta(minutes=45),
        prep_at=event_a.start - timedelta(minutes=65),
    )
    plan_b = Plan(
        event=event_b,
        route=sample_route,
        leave_at=event_b.start - timedelta(minutes=45),
        prep_at=event_b.start - timedelta(minutes=65),
    )

    alert = Alert(
        id="alert-shared",
        header="C train delays",
        description="Big delays on the C.",
        affected_routes={"C"},
        affected_systems={"MTA Subway"},
        active_periods=[(now - timedelta(hours=1), now + timedelta(hours=5))],
        severity="WARNING",
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan_a)
    store.upsert_plan(plan_b)

    # New plan that triggers a "route change" so service_update fires for the
    # first event, then would fire for the second if dedup weren't in place.
    def _replanned(event: Event) -> Plan:
        new_leave = event.start - timedelta(minutes=20)
        new_route = Route(
            legs=[
                TransitLeg(
                    mode="TRANSIT",
                    system="MTA Subway",
                    line="C",
                    headsign="Fulton St (delayed)",
                    depart_at=new_leave - timedelta(minutes=20),
                    arrive_at=new_leave,
                    duration_seconds=1200,
                    summary="Delayed C",
                ),
            ],
            depart_at=new_leave - timedelta(minutes=20),
            arrive_at=new_leave,
            total_duration_seconds=1200,
            transfers=0,
        )
        return Plan(
            event=event,
            route=new_route,
            leave_at=new_leave,
            prep_at=new_leave - timedelta(minutes=20),
        )

    def planner(event: Event, **_kw: object) -> Plan:
        return _replanned(event)

    notifier = SpyNotifier()

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [alert],
        alerts_affecting_route_fn=lambda alerts, route, at_time: [alert]
        if alert in alerts
        else [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=planner,
        now_fn=lambda: now,
        ha_fetch_fn=lambda *a, **kw: None,
    )

    # Exactly one service_update message reaches the user, even though the
    # alert affected both today's events.  Both events are still replanned;
    # we just don't spam the second notification.
    service_msgs = [m for m in notifier.sent if "Service Change" in m or "service" in m.lower()]
    assert len(service_msgs) == 1, f"Expected 1 service_update, got {len(service_msgs)}: {notifier.sent}"


# ── Atomic claim semantics ────────────────────────────────────────────────────


@pytest.mark.parametrize("mutation", ["refresh", "replan"])
@pytest.mark.parametrize("send_ok", [True, False])
def test_poll_dispatch_claims_current_payload_after_concurrent_update(
    minimal_config: Config, store: Store, mutation: str, send_ok: bool,
) -> None:
    from commutecompass.format import format_leave_ping

    now = now_nyc().replace(hour=8, minute=0, second=0, microsecond=0)
    plan = refresh_fixture(store, now, leave_minutes=0)
    store.claim_ping("prep", now)  # Only the leave alarm is pending.
    store.claim_ping("leave", now)
    store.release_ping("leave")  # Preserve an existing failed-send attempt.
    other = Store(minimal_config.paths.db_path)
    pending_pings = store.pending_pings

    def read_then_update(before: datetime) -> list[PingEntry]:
        snapshot = pending_pings(before)
        assert len(snapshot) == 1 and snapshot[0].id == "leave"
        if mutation == "refresh":
            assert other.increase_realtime_buffer(plan, 10, "Q late", now)
        else:
            assert plan.leave_at is not None and plan.prep_at is not None
            changed = plan.model_copy(update={
                "leave_at": plan.leave_at - timedelta(minutes=10),
                "prep_at": plan.prep_at - timedelta(minutes=10),
            })
            assert other.reconcile_poll_replan(plan, changed, now)
        current = other.get_pending_ping(plan.event.id, "leave")
        assert current is not None and current.id == snapshot[0].id
        if mutation == "refresh":
            assert utc(current.fire_at) == utc(snapshot[0].fire_at)  # No timestamp CAS can detect this.
        else:
            assert current.fire_at <= snapshot[0].fire_at
        assert current.message != snapshot[0].message
        return snapshot

    notifier = SpyNotifier(return_value=send_ok)
    with patch.object(store, "pending_pings", side_effect=read_then_update):
        _poll_at(minimal_config, store, plan, notifier, now)
    saved = other.get_plan(plan.event.id)
    assert saved is not None and utc(saved.leave_at) == utc(now - timedelta(minutes=10))
    message = format_leave_ping(saved)
    assert notifier.sent == [message]
    with other._connect() as conn:
        row = conn.execute(
            "SELECT id, fired, send_attempts, fired_at FROM pings WHERE id = 'leave'",
        ).fetchone()
    assert row == ("leave", int(send_ok), 1 if send_ok else 2,
                   now.isoformat() if send_ok else None)
    notifier._return_value = True
    _poll_at(minimal_config, store, saved, notifier, now)
    assert notifier.sent == [message] * (1 if send_ok else 2)
    assert other.claim_ping_entry("leave", now) is None
    _poll_at(minimal_config, store, saved, notifier, now)
    assert notifier.sent == [message] * (1 if send_ok else 2)


def test_poll_does_not_claim_same_id_postponed_after_due_snapshot(
    minimal_config: Config, store: Store,
) -> None:
    from commutecompass.format import format_leave_ping

    now = now_nyc().replace(hour=8, minute=0, second=0, microsecond=0)
    plan = refresh_fixture(store, now, leave_minutes=0)
    store.claim_ping("prep", now)
    store.claim_ping("leave", now)
    store.release_ping("leave")
    other = Store(minimal_config.paths.db_path)
    pending_pings = store.pending_pings
    assert plan.leave_at is not None and plan.prep_at is not None
    changed = plan.model_copy(update={
        "leave_at": plan.leave_at + timedelta(minutes=10),
        "prep_at": plan.prep_at + timedelta(minutes=10),
    })

    def read_then_postpone(before: datetime) -> list[PingEntry]:
        snapshot = pending_pings(before)
        assert len(snapshot) == 1 and snapshot[0].id == "leave"
        # Captured before the old deadline, but committed after the candidate read.
        assert other.reconcile_poll_replan(plan, changed, now - timedelta(seconds=1))
        return snapshot

    notifier = SpyNotifier()
    with patch.object(store, "pending_pings", side_effect=read_then_postpone):
        _poll_at(minimal_config, store, plan, notifier, now)
    assert notifier.sent == []
    pending = other.pending_pings(now + timedelta(minutes=10))[0]
    assert pending is not None and pending.id == "leave"
    assert utc(pending.fire_at) == utc(now + timedelta(minutes=10))
    assert not pending.fired and pending.fired_at is None and pending.send_attempts == 1
    _poll_at(minimal_config, store, changed, notifier, now + timedelta(minutes=9))
    assert notifier.sent == []
    _poll_at(minimal_config, store, changed, notifier, pending.fire_at)
    assert notifier.sent == [format_leave_ping(changed)]
    _poll_at(minimal_config, store, changed, notifier, pending.fire_at)
    assert notifier.sent == [format_leave_ping(changed)]
    with other._connect() as conn:
        row = conn.execute(
            "SELECT fired, fired_at, send_attempts FROM pings WHERE id = 'leave'",
        ).fetchone()
    assert row == (1, pending.fire_at.isoformat(), 1)


@pytest.mark.parametrize("field", ["kind", "event_id", "send_attempts", "fire_at"])
def test_poll_dispatch_uses_current_claim_metadata(
    minimal_config: Config, store: Store, field: str,
) -> None:
    from commutecompass.jobs.poll import _MAX_SEND_ATTEMPTS

    now = now_nyc().replace(hour=12, minute=0, second=0, microsecond=0)
    plan = refresh_fixture(store, now, leave_minutes=0)
    store.claim_ping("prep", now)
    other = Store(minimal_config.paths.db_path)
    pending_pings = store.pending_pings
    values: dict[str, object] = {
        "kind": "service_update", "event_id": "muted-current",
        "send_attempts": _MAX_SEND_ATTEMPTS - 1,
        "fire_at": (now - timedelta(hours=1)).isoformat(),
    }
    if field == "event_id":
        other.mute_event("muted-current")

    def read_then_update(before: datetime) -> list[PingEntry]:
        snapshot = pending_pings(before)
        with other._connect() as conn:
            conn.execute(f"UPDATE pings SET {field} = ? WHERE id = 'leave'", (values[field],))
        return snapshot

    notifier = SpyNotifier(return_value=False)
    with patch.object(store, "pending_pings", side_effect=read_then_update):
        _poll_at(minimal_config, store, plan, notifier, now)
    assert notifier.sent == ([] if field == "event_id" else ["leave"])
    assert other.pending_pings(now) == []  # Current mute/kind/cap/grace forbids retry.
    with other._connect() as conn:
        row = conn.execute("SELECT fired, send_attempts FROM pings WHERE id = 'leave'").fetchone()
    assert row == (1, _MAX_SEND_ATTEMPTS - 1 if field == "send_attempts" else 0)


class FlakyNotifier:
    """Notifier that fails its first ``fail_times`` sends, then succeeds."""

    def __init__(self, fail_times: int) -> None:
        self.sent: list[str] = []
        self._fail_times = fail_times

    def send(self, text: str) -> bool:
        self.sent.append(text)
        ok = len(self.sent) > self._fail_times
        return ok


def _seed_due_leave_plan(
    config: Config,
    event: Event,
    route: Route,
    now: datetime,
    *,
    fire_offset_minutes: int = 5,
    kind: str = "leave",
) -> Store:
    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    plan = Plan(
        event=event,
        route=route,
        leave_at=leave_at,
        prep_at=leave_at - timedelta(minutes=20),
    )
    store = Store(config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(
        PingEntry(
            id="ping-flaky",
            event_id=event.id,
            kind=cast("Any", kind),
            fire_at=now - timedelta(minutes=fire_offset_minutes),
            fired=False,
            message="leave now",
        )
    )
    return store


def test_poll_send_failure_after_concurrent_replacement_does_not_abort_or_revive(
    minimal_config: Config, sample_route: Route, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A replacement installed during send survives A's failed-release cleanup."""
    now = datetime(2026, 11, 4, 12, tzinfo=NYC_TZ)
    monkeypatch.setattr(timeutil, "now_nyc", lambda: now)
    store, plans, _ = _seed_alert_plans(minimal_config, sample_route, now)
    plan = plans[0]
    store.schedule_ping(PingEntry(id="old", event_id=plan.event.id, kind="leave",
                                  fire_at=now, message="old payload", send_attempts=1))
    other = Store(minimal_config.paths.db_path)
    notifier = MagicMock()

    def fail_after_replacement(text: str) -> bool:
        assert text == "old payload"
        other.schedule_ping(PingEntry(id="new", event_id=plan.event.id, kind="leave",
                                      fire_at=now + timedelta(minutes=5), message="new payload"))
        return False

    notifier.send.side_effect = fail_after_replacement
    _poll_at(minimal_config, store, plan, notifier, now)
    notifier.send.assert_called_once_with("old payload")
    pending = other.pending_pings(now + timedelta(minutes=5))
    assert [(ping.id, ping.message, ping.send_attempts) for ping in pending] == [
        ("new", "new payload", 0),
    ]
    assert not store.release_ping("old")
    assert store.get_job_heartbeat("poll") is not None


def _poll_at(config: Config, store: Store, plan: Plan, notifier: object, at: datetime) -> None:
    poll_run(
        config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: at,
        ha_fetch_fn=lambda *a, **kw: None,
    )


def test_poll_releases_leave_ping_for_retry_when_send_fails(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """A leave ping whose send fails is handed back so the next poll retries.

    Losing the one notification that matters is worse than a second attempt: an
    actionable ping within its grace window is re-fired on the following poll.
    """
    now = now_nyc()
    store = _seed_due_leave_plan(minimal_config, today_events[0], sample_route, now)
    plan = store.get_plan(today_events[0].id)
    assert plan is not None

    failing = SpyNotifier(return_value=False)
    _poll_at(minimal_config, store, plan, failing, now)
    assert failing.sent == ["leave now"]
    # Released back to the pending pool with the attempt recorded.
    pending = store.pending_pings(before=now + timedelta(minutes=1))
    assert [p.id for p in pending] == ["ping-flaky"]
    assert pending[0].send_attempts == 1

    # A minute later (still inside the grace window) it retries.
    _poll_at(minimal_config, store, plan, failing, now + timedelta(minutes=1))
    assert failing.sent == ["leave now", "leave now"]


def test_poll_notifier_exception_releases_and_continues(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    now = now_nyc()
    store = _seed_due_leave_plan(minimal_config, today_events[0], sample_route, now)
    plan = store.get_plan(today_events[0].id)
    assert plan is not None
    store.schedule_ping(PingEntry(
        id="second", event_id="second-event", kind="leave",
        fire_at=now - timedelta(minutes=1), message="second message",
    ))
    notifier = MagicMock()
    notifier.send.side_effect = [RuntimeError("private message"), True]

    _poll_at(minimal_config, store, plan, notifier, now)

    assert [call.args[0] for call in notifier.send.call_args_list] == [
        "leave now", "second message",
    ]
    pending = store.pending_pings(before=now)
    assert [(ping.id, ping.send_attempts) for ping in pending] == [("ping-flaky", 1)]
    assert utc(store.get_job_heartbeat("poll")) == utc(now)


def test_poll_stops_retrying_once_send_succeeds(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    now = now_nyc()
    store = _seed_due_leave_plan(minimal_config, today_events[0], sample_route, now)
    plan = store.get_plan(today_events[0].id)
    assert plan is not None

    flaky = FlakyNotifier(fail_times=1)  # first send fails, second succeeds
    _poll_at(minimal_config, store, plan, flaky, now)
    _poll_at(minimal_config, store, plan, flaky, now + timedelta(minutes=1))
    assert flaky.sent == ["leave now", "leave now"]

    # Now fired for good — a third poll does not send again.
    _poll_at(minimal_config, store, plan, flaky, now + timedelta(minutes=2))
    assert flaky.sent == ["leave now", "leave now"]
    assert store.pending_pings(before=now + timedelta(minutes=5)) == []


def test_poll_gives_up_after_attempt_cap(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """A persistently-broken notifier must not retry forever (no storm)."""
    now = now_nyc()
    store = _seed_due_leave_plan(minimal_config, today_events[0], sample_route, now)
    plan = store.get_plan(today_events[0].id)
    assert plan is not None

    failing = SpyNotifier(return_value=False)
    # Poll once per minute; after _MAX_SEND_ATTEMPTS the row is abandoned.
    for i in range(8):
        _poll_at(minimal_config, store, plan, failing, now + timedelta(minutes=i))

    from commutecompass.jobs.poll import _MAX_SEND_ATTEMPTS

    assert len(failing.sent) == _MAX_SEND_ATTEMPTS
    assert store.pending_pings(before=now + timedelta(minutes=10)) == []
    with store._connect() as conn:
        assert conn.execute(
            "SELECT fired, send_attempts FROM pings WHERE id = 'ping-flaky'",
        ).fetchone() == (1, _MAX_SEND_ATTEMPTS - 1)


def test_poll_records_heartbeat(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Every poll run records a 'poll' heartbeat for the dead-man's-switch."""
    now = now_nyc()
    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    assert store.get_job_heartbeat("poll") is None

    _poll_at(minimal_config, store, Plan(event=today_events[0]), SpyNotifier(), now)
    assert utc(store.get_job_heartbeat("poll")) == utc(now)


def test_poll_does_not_retry_stale_leave_ping(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """Outside the grace window a failed leave send is abandoned, not re-fired."""
    now = now_nyc()
    # fire_at is well past the grace window already.
    store = _seed_due_leave_plan(
        minimal_config, today_events[0], sample_route, now, fire_offset_minutes=30
    )
    plan = store.get_plan(today_events[0].id)
    assert plan is not None

    failing = SpyNotifier(return_value=False)
    _poll_at(minimal_config, store, plan, failing, now)
    assert failing.sent == ["leave now"]
    # Stale: consumed, not released.
    assert store.pending_pings(before=now + timedelta(minutes=1)) == []


def test_poll_quiet_hours_leaves_unclaimed_for_later(
    minimal_config: Config,
    today_events: list[Event],
    sample_route: Route,
) -> None:
    """A prep ping suppressed by quiet hours must remain claimable later.

    Quiet hours suppression filters BEFORE the atomic claim — otherwise a
    suppressed ping would be silently consumed and never delivered.
    """
    from datetime import time as _time

    now = now_nyc()
    leave_at = (now + timedelta(hours=3)) - timedelta(minutes=45)
    plan = Plan(
        event=today_events[0],
        route=sample_route,
        leave_at=leave_at,
        prep_at=leave_at - timedelta(minutes=20),
    )
    prep_ping = PingEntry(
        id="ping-prep-quiet",
        event_id=today_events[0].id,
        kind="prep",
        fire_at=now - timedelta(minutes=5),
        fired=False,
        message="start prep",
    )

    store = Store(minimal_config.paths.db_path)
    store.init_schema()
    store.upsert_plan(plan)
    store.schedule_ping(prep_ping)

    # Quiet-hours window covering 'now' in NYC local.
    nyc_now = now.astimezone(NYC_TZ)
    minimal_config.scheduling.quiet_hours_start = _time(
        (nyc_now.hour - 1) % 24, 0
    )
    minimal_config.scheduling.quiet_hours_end = _time(
        (nyc_now.hour + 1) % 24, 59
    )

    notifier = SpyNotifier()

    poll_run(
        minimal_config,
        store=store,
        fetch_alerts_fn=lambda **kw: [],
        alerts_affecting_route_fn=lambda *a, **kw: [],
        notifier=cast(TelegramNotifier, notifier),
        plan_event_fn=MockPlanner(plan),
        now_fn=lambda: now,
        ha_fetch_fn=lambda *a, **kw: None,
    )

    # Suppressed: not sent and not claimed
    assert notifier.sent == []
    pending = store.pending_pings(before=now + timedelta(hours=1))
    assert any(p.id == "ping-prep-quiet" for p in pending), (
        "Quiet-hours suppression must NOT consume the ping; it should remain "
        "pending so a later poll outside the quiet window can claim it."
    )


# ── DST fall-back (PEP 495) regressions ───────────────────────────────────────

@pytest.mark.parametrize("fold", [0, 1])
def test_morning_schedules_pings_in_fall_back_hour(minimal_config: Config, fold: int) -> None:
    """Pings later in elapsed time must be scheduled even when their wall time is earlier.

    At 01:45 EDT (fold=0), a prep at 01:30 EST is 45 minutes in the future,
    yet same-zone ``>`` compares wall clocks and calls it past.
    """
    from datetime import UTC

    now = datetime(2026, 11, 1, 1, 45, tzinfo=NYC_TZ, fold=fold)

    def after(minutes: int) -> datetime:
        return (now.astimezone(UTC) + timedelta(minutes=minutes)).astimezone(NYC_TZ)

    event = Event(id="dst", calendar_id="test-cal", calendar_name="Test", title="Late show",
                  start=after(120), end=after(180))
    plan = Plan(event=event, leave_at=after(60), prep_at=after(45),
                route=Route(legs=[], depart_at=after(60), arrive_at=after(110),
                            total_duration_seconds=3000))
    with patch("commutecompass.jobs.morning.CalendarClient") as calendar, patch(
        "commutecompass.jobs.morning.plan_event", return_value=plan,
    ), patch("commutecompass.jobs.morning.fetch_alerts", return_value=[]), patch(
        "commutecompass.jobs.morning.build_notifier", return_value=MagicMock(),
    ), patch("commutecompass.jobs.morning.now_nyc", return_value=now):
        calendar.return_value.fetch_events.return_value = [event]
        morning_run(minimal_config)
    store = Store(minimal_config.paths.db_path)
    for kind, expected in (("prep", plan.prep_at), ("leave", plan.leave_at)):
        pending = store.get_pending_ping(event.id, kind)
        assert pending is not None, f"{kind} ping dropped in fall-back hour"
        assert utc(pending.fire_at) == utc(expected)


# Catches: the morning digest planning against the YAML venues only.
@pytest.mark.usefixtures("wide_today_window")
def test_morning_plans_with_place_notes(
    minimal_config: Config, today_events: list[Event], tmp_path: Path,
) -> None:
    (tmp_path / "200 Example St.md").write_text("---\nstation: Noted terminal\n---\n")
    minimal_config.paths.places_dir = str(tmp_path)
    event = today_events[0]
    with patch("commutecompass.jobs.morning.CalendarClient") as calendar, patch(
        "commutecompass.jobs.morning.fetch_alerts", return_value=[],
    ), patch("commutecompass.jobs.morning.build_notifier"), patch(
        "commutecompass.jobs.morning.plan_event", return_value=Plan(event=event, error="unused"),
    ) as plan:
        calendar.return_value.fetch_events.return_value = [event]
        morning_run(minimal_config)
    assert plan.call_args.kwargs["venues"].match("200 Example St").value == "Noted terminal"
