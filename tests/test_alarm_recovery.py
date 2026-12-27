"""Safety recovery and cross-logical-day anchor regression coverage."""
from __future__ import annotations

import logging
import tempfile
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import Mock, patch

import pytest
from test_alarm import _commute_plan, _config, _nyc, _plan, _provider
from test_alarm_daemon import FakePlayer

from commutecompass.alarm import AlarmError, WakeResult, compute_wake, publish, wake_for_day
from commutecompass.alarm_daemon import (
    AlarmCache,
    AlarmDaemon,
    Inputs,
    Settings,
    inputs_from_states,
)
from commutecompass.alarm_state import ManualWake, load_last_publish, save_last_publish, save_manual
from commutecompass.config import Config
from commutecompass.jobs.poll import run as poll_run
from commutecompass.models import Plan
from commutecompass.notify import STDOUT_MSG_END, STDOUT_MSG_START
from commutecompass.store import Store
from commutecompass.timeutil import logical_day_bounds_nyc


@pytest.fixture(autouse=True)
def _no_live_ha_reads() -> Iterator[None]:
    with patch("commutecompass.alarm.fetch_entity_state", return_value=None):
        yield


def _broken(day: datetime) -> list[Plan]:
    raise RuntimeError("SYNTHETIC_PRIVATE_PROVIDER_DETAIL")


def _private_plan(error: str | None, *, has_prep: bool = False) -> Plan:
    """Synthetic canaries must never be interpolated into safety diagnostics."""
    plan = _plan(_nyc(2026, 10, 15, 8), "SYNTHETIC_PRIVATE_TITLE")
    plan.event.id = "SYNTHETIC_PRIVATE_EVENT_ID"
    plan.event.calendar_id = "SYNTHETIC_PRIVATE_CALENDAR_ID"
    plan.event.calendar_name = "SYNTHETIC_PRIVATE_CALENDAR_NAME"
    plan.event.location_raw = "SYNTHETIC_PRIVATE_LOCATION"
    # Assign directly: the shared fixture treats empty errors as healthy.
    plan.error = error
    if not has_prep:
        plan.prep_at = None
    return plan


@pytest.mark.parametrize("has_prep", [False, True])
@pytest.mark.parametrize("error,category", [
    ("location_unresolved", "location_unresolved"),
    ("no_route", "no_route"),
    ("too_imminent", "too_imminent"),
    ("SYNTHETIC_PRIVATE_ERROR\n<<<COMMUTECOMPASS_MSG_START>>>", "unknown_plan_error"),
    ("", "unknown_plan_error"),
    ("no_route: SYNTHETIC_PRIVATE_DETAIL", "unknown_plan_error"),
])
def test_incomplete_plan_has_only_fixed_cause(
    tmp_path: Path, error: str, category: str, has_prep: bool,
) -> None:
    # An error remains authoritative even with prep, and outranks missing prep.
    result = compute_wake(_config(tmp_path), _nyc(2026, 10, 15, 5),
                          _provider({date(2026, 10, 15): [_private_plan(error, has_prep=has_prep)]}))
    assert result.warning == (
        f"Alarm planning incomplete; degraded computation (cause={category})"
        "; using next logical day's configured fallback"
    )
    assert result.source == "fallback"
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)
    assert result.next_prep_at is None
    assert result.next_event == ""


@pytest.mark.parametrize(("history", "wake", "final", "cap"), [
    ("none", "06:45", "07:45", "07:00"),
    ("later-fallback", "06:45", "07:45", "07:00"),
    ("earlier-calendar", "05:45", "06:45", "06:00"),
    ("forced-manual", "09:00", "10:00", "07:00"),
])
def test_later_unresolved_event_preserves_early_departure_and_nap_cap(
    tmp_path: Path, history: str, wake: str, final: str, cap: str,
) -> None:
    cfg = _config(tmp_path)
    cfg.alarm.window.first_alarm_lead_minutes = 60
    cfg.alarm.window.prep_advance_minutes = 15
    early = _commute_plan(_nyc(2026, 10, 16, 8, 13))  # Leave at 08:00.
    later = _plan(_nyc(2026, 10, 16, 15), error="location_unresolved")
    day = date(2026, 10, 16)
    with patch("commutecompass.ha_client.call_service", return_value=True) as service, patch(
        "commutecompass.notify.build_notifier",
    ):
        if history in ("later-fallback", "earlier-calendar"):
            prior = [] if history == "later-fallback" else [_commute_plan(_nyc(2026, 10, 16, 7, 13))]
            _, ok = publish(cfg, now=_nyc(2026, 10, 15, 20), plans_for_day=_provider({day: prior}))
            assert ok
            service.reset_mock()
        elif history == "forced-manual":
            save_manual(cfg, ManualWake(_nyc(2026, 10, 16, 10), force=True))

        result, ok = publish(cfg, now=_nyc(2026, 10, 15, 21),
                             plans_for_day=_provider({day: [early, later]}))
    assert ok and result.warning and "location_unresolved" in result.warning
    service.assert_called_once()
    payload = service.call_args.kwargs["data"]
    for field, expected in (("wake_at", wake), ("deadline_at", final), ("next_prep_at", cap)):
        target = datetime.fromisoformat(f"{day}T{expected}-04:00")
        assert payload[field] and datetime.fromisoformat(payload[field]) == target


def test_missing_prep_without_error_has_distinct_cause(tmp_path: Path) -> None:
    result = compute_wake(_config(tmp_path), _nyc(2026, 10, 15, 5),
                          _provider({date(2026, 10, 15): [_private_plan(None)]}))
    assert result.warning == (
        "Alarm planning incomplete; degraded computation (cause=missing_prep_at)"
        "; using next logical day's configured fallback"
    )
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)


@pytest.mark.parametrize("elapsed_leave", [False, True])
def test_historical_uncertainty_and_elapsed_imminent_leave_are_not_degraded(
    tmp_path: Path, elapsed_leave: bool,
) -> None:
    plan = _private_plan("too_imminent" if elapsed_leave else "SYNTHETIC_PRIVATE_ERROR",
                         has_prep=elapsed_leave)
    if elapsed_leave:
        plan.prep_at = _nyc(2026, 10, 15, 6)
        plan.leave_at = _nyc(2026, 10, 15, 7)
        # Event has not started, but its known departure is already elapsed.
    else:
        plan.event.start = _nyc(2026, 10, 15, 7)
    result = compute_wake(_config(tmp_path), _nyc(2026, 10, 15, 8),
                          _provider({date(2026, 10, 15): [plan]}))
    assert result.warning is None
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)


def test_generic_alarm_error_is_not_misclassified(tmp_path: Path) -> None:
    with patch("commutecompass.alarm._day_candidates", side_effect=AlarmError("SYNTHETIC_PRIVATE_DETAIL")):
        result = compute_wake(_config(tmp_path), _nyc(2026, 10, 15, 5), _provider({}))
    assert result.warning == (
        "Alarm planning incomplete; degraded computation"
        "; using next logical day's configured fallback"
    )


@pytest.mark.parametrize("error", [None, "too_imminent", "no_route"])
def test_overlapping_started_event_cannot_poison_three_future_days(tmp_path: Path, error: str | None) -> None:
    cfg = _config(tmp_path)
    stale = _plan(_nyc(2026, 10, 12, 7), error=error)
    # An overlap provider returns the same older event on every requested day.
    result = compute_wake(cfg, _nyc(2026, 10, 15, 20), lambda day: [stale])
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)
    assert result.warning is None
    assert result.next_prep_at is None


def test_multiday_overlap_does_not_reanchor_on_each_day(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    plan = _plan(_nyc(2026, 10, 12, 7), error="no_route")
    plan.event.end = _nyc(2026, 10, 20, 18)
    today, _ = logical_day_bounds_nyc(_nyc(2026, 10, 15, 10))
    assert wake_for_day(today, [plan], cfg, now=_nyc(2026, 10, 15, 10)) == (
        _nyc(2026, 10, 15, 11, 23), None,
    )


def test_midnight_overlap_owned_by_start_logical_day(tmp_path: Path) -> None:
    # All-day events are excluded by CalendarClient before this layer. A
    # midnight-shaped imported/cache event still must not anchor the next day.
    cfg = _config(tmp_path)
    plan = _plan(_nyc(2026, 10, 15, 0))
    plan.event.start = _nyc(2026, 10, 15, 0)
    plan.event.end = _nyc(2026, 10, 16, 0)
    result = compute_wake(cfg, _nyc(2026, 10, 15, 5), lambda day: [plan])
    assert result.wake_at == _nyc(2026, 10, 15, 11, 23)
    assert result.warning is None


@pytest.mark.parametrize("virtual", [False, True])
def test_start_membership_not_prep_membership(tmp_path: Path, virtual: bool) -> None:
    cfg = _config(tmp_path)
    plan = _plan(_nyc(2026, 10, 16, 3, 30))  # Prep precedes the 04:00 ownership edge.
    plan.event.virtual = virtual
    result = compute_wake(cfg, _nyc(2026, 10, 15, 23), lambda day: [plan])
    assert result.wake_at == plan.prep_at
    assert result.day == date(2026, 10, 16)
    assert result.warning is None


def test_evening_keeps_early_calendar_wake_after_its_logical_day_fallback(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    plan = _plan(_nyc(2026, 10, 16, 2), "Synthetic early call")
    plan.event.virtual = True  # Civil 03:00 belongs to the preceding planning day.
    plan.event.end = _nyc(2026, 10, 16, 5)

    def overlapping_provider(day_start: datetime) -> list[Plan]:
        # Calendar queries can return an event for both days when it overlaps
        # the boundary; the alarm must select it only for its start-owner.
        return [plan]

    now = _nyc(2026, 10, 15, 22, 30)  # This logical day's noon fallback has elapsed.
    result = compute_wake(cfg, now, overlapping_provider)
    assert result.source == "calendar" and result.warning is None
    assert result.day == date(2026, 10, 15)
    assert result.plan is not None and result.plan.event.id == plan.event.id
    assert result.wake_at.astimezone(UTC) == datetime(2026, 10, 16, 6, tzinfo=UTC)
    assert result.next_prep_at == result.wake_at


def test_elapsed_0100_event_does_not_mask_future_0300_wake(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    elapsed = _plan(_nyc(2026, 10, 16, 0), "Synthetic 01:00 call")
    future = _plan(_nyc(2026, 10, 16, 2), "Synthetic 03:00 call")
    elapsed.event.virtual = future.event.virtual = True
    provider = _provider({date(2026, 10, 15): [elapsed, future]})

    result = compute_wake(cfg, _nyc(2026, 10, 16, 1, 30), provider)

    assert result.source == "calendar" and result.warning is None
    assert result.day == date(2026, 10, 15)
    assert result.plan is not None and result.plan.event.id == future.event.id
    assert result.wake_at == _nyc(2026, 10, 16, 2)
    assert result.next_prep_at == result.wake_at


@pytest.mark.parametrize("later_event", [False, True], ids=["fallback", "later-appointment"])
@pytest.mark.parametrize("hour,minute", [(3, 1), (4, 0), (7, 0)], ids=[
    "after-wake", "at-rollover", "later-morning",
])
def test_elapsed_0300_wake_does_not_rearm_same_morning_after_restart(
    tmp_path: Path, later_event: bool, hour: int, minute: int,
) -> None:
    cfg = _config(tmp_path)
    early = _plan(_nyc(2026, 10, 16, 3), "Synthetic 03:00 call")
    early.event.start = _nyc(2026, 10, 16, 3)  # Remote call with no advance prep.
    early.event.end = _nyc(2026, 10, 16, 3, 30)
    early.event.virtual = True
    later = _plan(_nyc(2026, 10, 16, 8), "Synthetic later call")
    later.event.virtual = True
    provider = _provider({
        date(2026, 10, 15): [early], date(2026, 10, 16): [later] if later_event else [],
    })
    with patch("commutecompass.ha_client.call_service", return_value=True) as service:
        first, ok = publish(cfg, now=_nyc(2026, 10, 15, 22, 30), plans_for_day=provider)
    assert ok and first.source == "calendar"
    assert first.wake_at == _nyc(2026, 10, 16, 3)
    service.assert_called_once()

    now = _nyc(2026, 10, 16, hour, minute)
    # Reopen the same durable state with no live HA readback. The elapsed
    # schedule is evidence, not a future alarm to retain on provider error.
    restarted = _config(tmp_path)
    previous = load_last_publish(restarted)
    assert previous is not None and previous["wake_at"] == first.wake_at.isoformat()
    result = compute_wake(restarted, now, provider)
    assert result.warning is None and result.source == "fallback"
    assert result.wake_at == _nyc(2026, 10, 17, 11, 23)
    assert result.deadline_at == _nyc(2026, 10, 17, 12)
    assert load_last_publish(restarted) == previous


def test_persisted_early_wake_survives_restart_without_extra_publication(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    published = _nyc(2026, 10, 16, 1, 57)
    wake = _nyc(2026, 10, 16, 2, 6)
    final = _nyc(2026, 10, 16, 2, 43)
    # An existing 02:00 deployment saved this record under the civil date of
    # the 03:00 shift. The day key can change, not the outstanding alarm.
    record: dict[str, object] = {
        "day": "2026-10-16", "source": "calendar", "deadline_source": "calendar",
        "wake_at": wake.isoformat(), "deadline_at": final.isoformat(),
    }
    store = Store(cfg.paths.db_path)
    store.init_schema()
    shift = _commute_plan(_nyc(2026, 10, 16, 2, 56))
    shift.event.start = _nyc(2026, 10, 16, 3)
    shift.event.end = _nyc(2026, 10, 16, 5)
    store.upsert_plan(shift)
    save_last_publish(cfg, record)
    store.record_job_success("alarm_publish", published)
    states = {
        cfg.alarm.wake_utc_entity: {"state": wake.isoformat()},
        cfg.alarm.window.deadline_utc_entity: {"state": final.isoformat()},
    }
    inputs = inputs_from_states(states, cfg.alarm)
    cache_path = tmp_path / "early-wake.json"
    settings = Settings.from_config(cfg.alarm)
    first_player = FakePlayer()
    first = AlarmDaemon(lambda: inputs, first_player, AlarmCache(cache_path), settings,
                        clock=lambda: published)
    first.run_once()  # Persist a real pending window before the old cutoff.
    assert first_player.events == []

    resumed_at = _nyc(2026, 10, 16, 2, 5)
    with (
        patch("commutecompass.timeutil.now_nyc", return_value=resumed_at),
        patch("commutecompass.ha_client.call_service", return_value=True) as service,
        patch("commutecompass.jobs.tomorrow.plan_window", return_value=[shift]) as fetch,
    ):
        poll_run(
            cfg, store=Store(cfg.paths.db_path), notifier=Mock(),
            fetch_alerts_fn=lambda **_: [], ha_fetch_fn=lambda *a, **kw: None,
            ha_zones_fn=lambda *a, **kw: {}, now_fn=lambda: resumed_at,
        )
    fetch.assert_not_called()
    service.assert_not_called()  # A restart/re-key is not a new schedule or a clear.
    assert store.get_job_heartbeat("alarm_publish") == published
    retained = load_last_publish(cfg)
    assert retained is not None
    assert retained["wake_at"] == record["wake_at"]
    assert retained["deadline_at"] == record["deadline_at"]

    player = FakePlayer()
    handled = Mock(return_value=True)
    now = wake - timedelta(seconds=1)
    feed = Inputs(ha_ok=False)
    restarted = AlarmDaemon(lambda: feed, player, AlarmCache(cache_path), settings,
                            clock=lambda: now, publish_handled=handled)
    restarted.run_once()
    assert restarted.state.pending == wake and restarted.state.pending_deadline == final
    assert player.events == []
    handled.assert_not_called()  # A persisted intent is not proof of playback for the backup.
    now = wake
    restarted.run_once()
    assert restarted.state.active == wake and restarted.state.deadline == final
    assert player.events == ["start"]
    handled.assert_not_called()  # HA was offline; no success can suppress the backup yet.
    now += timedelta(seconds=1)
    feed = inputs
    restarted.run_once()
    handled.assert_called_once_with(wake)
    assert player.events == ["start"]


@pytest.mark.parametrize("day", [(2026, 3, 8), (2026, 11, 1)])
def test_day_filter_across_dst(tmp_path: Path, day: tuple[int, int, int]) -> None:
    cfg = _config(tmp_path)
    now = _nyc(*day, 10)
    stale = _plan((now.astimezone(UTC) - timedelta(days=2)).astimezone(now.tzinfo))
    result = compute_wake(cfg, now, lambda start: [stale])
    assert result.wake_at == _nyc(*day, 11, 23)
    assert result.warning is None


def test_planner_error_uses_next_day_not_today_fallback(tmp_path: Path) -> None:
    result = compute_wake(_config(tmp_path), _nyc(2026, 10, 15, 5), _broken)
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)
    assert result.source == "fallback"
    assert result.warning == (
        "Alarm planning failed (RuntimeError); degraded computation"
        "; using next logical day's configured fallback"
    )


@pytest.mark.parametrize("incomplete_plan", [False, True])
def test_retains_future_success_on_error_and_persists_only_success(
    tmp_path: Path, incomplete_plan: bool,
) -> None:
    cfg = _config(tmp_path)
    when = _nyc(2026, 10, 16, 8)
    with patch("commutecompass.ha_client.call_service", return_value=True):
        first, ok = publish(cfg, now=_nyc(2026, 10, 15, 20),
                            plans_for_day=_provider({date(2026, 10, 16): [_plan(when)]}))
    assert ok
    incomplete = _private_plan("no_route")
    incomplete.event.start = _nyc(2026, 10, 16, 9)
    provider = _provider({date(2026, 10, 16): [incomplete]}) if incomplete_plan else _broken
    with patch("commutecompass.ha_client.call_service", return_value=True), patch(
        "commutecompass.notify.build_notifier",
    ) as notifier:
        retained, ok = publish(cfg, now=_nyc(2026, 10, 15, 21), plans_for_day=provider)
    assert ok
    assert retained.wake_at == first.wake_at
    assert retained.source == "retained"
    assert retained.warning and "retaining" in retained.warning
    if incomplete_plan:
        assert retained.warning == (
            "Alarm planning incomplete; degraded computation (cause=no_route); retaining last future wake"
        )
    notifier.return_value.send.assert_called_once()


def test_failed_publication_cannot_replace_last_success(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    original = _nyc(2026, 10, 16, 8)
    with patch("commutecompass.ha_client.call_service", return_value=True):
        publish(cfg, now=_nyc(2026, 10, 15, 20),
                plans_for_day=_provider({date(2026, 10, 16): [_plan(original)]}))
    with patch("commutecompass.ha_client.call_service", return_value=False):
        _, ok = publish(cfg, now=_nyc(2026, 10, 15, 21),
                        plans_for_day=_provider({date(2026, 10, 16): [_plan(_nyc(2026, 10, 16, 9))]}))
    assert not ok
    result = compute_wake(cfg, _nyc(2026, 10, 15, 22), _broken)
    assert result.source == "retained"
    assert result.wake_at == original


@pytest.mark.parametrize("contract", ["legacy", "v1"])
def test_initial_upgrade_preserves_future_live_wake(tmp_path: Path, contract: Literal["legacy", "v1"]) -> None:
    from commutecompass.alarm_contract import new_schedule, serialize_schedule

    cfg = _config(tmp_path)
    cfg.alarm.schedule_contract = contract
    now = _nyc(2026, 10, 15, 5)
    wake = _nyc(2026, 10, 16, 8)
    raw = (serialize_schedule(new_schedule(issued_at=now, kind="legacy", wake_at=wake,
                                           deadline_at=None, next_prep_at=None))
           if contract == "v1" else wake.isoformat())
    live_entity = cfg.alarm.schedule_entity if contract == "v1" else cfg.alarm.wake_entity

    def fetch(_base_url: str, _token: str, entity: str) -> str | None:
        # The policy helper is empty on a pre-extension installation, not a wake timestamp.
        return raw if entity == live_entity else None

    with patch("commutecompass.alarm.fetch_entity_state", side_effect=fetch) as read, patch(
        "commutecompass.ha_client.call_service", return_value=True,
    ), patch("commutecompass.alarm.publish_v1"), patch("commutecompass.notify.build_notifier"):
        result, ok = publish(cfg, now=now, plans_for_day=_broken)
    assert ok and result.source == "retained"
    assert result.wake_at.astimezone(UTC) == wake.astimezone(UTC)
    entities_read = [call.args[2] for call in read.call_args_list]
    assert entities_read.count(live_entity) == 1
    assert entities_read == ([live_entity] if contract == "v1" else [
        live_entity, cfg.alarm.window.manual_policy_entity,
    ])


def test_existing_history_never_resurrects_live_manual_after_clear(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    save_last_publish(cfg, {
        "wake_at": _nyc(2026, 10, 16, 8).isoformat(), "day": "2026-10-16",
        "source": "manual", "manual_deadline_at": _nyc(2026, 10, 16, 9).isoformat(),
        "deadline_at": _nyc(2026, 10, 16, 9).isoformat(),
    })
    with patch("commutecompass.alarm.fetch_entity_state") as read, patch(
        "commutecompass.ha_client.call_service", return_value=True,
    ), patch("commutecompass.notify.build_notifier"):
        result, ok = publish(cfg, now=_nyc(2026, 10, 15, 20), plans_for_day=_broken)
    assert ok and result.source == "fallback"
    read.assert_not_called()


def test_manual_state_load_failure_still_publishes_safety(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    with patch("commutecompass.alarm_state.load_manual", side_effect=RuntimeError("bad DB")), patch(
        "commutecompass.ha_client.call_service", return_value=True,
    ) as service, patch("commutecompass.notify.build_notifier"):
        result, ok = publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=_provider({}))
    assert ok and result.warning
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)
    service.assert_called_once()


def test_expired_retention_not_used(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    save_last_publish(cfg, {"wake_at": _nyc(2026, 10, 15, 8).isoformat(),
                            "day": "2026-10-15", "source": "calendar"})
    result = compute_wake(cfg, _nyc(2026, 10, 15, 9), _broken)
    assert result.source == "fallback"
    assert result.wake_at == _nyc(2026, 10, 16, 11, 23)


def test_operational_warning_is_delivered_after_ha_publish(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = _config(tmp_path)
    order: list[str] = []
    notifier = Mock()
    notifier.send.side_effect = lambda body: order.append("warning")

    def send(*args: object, **kwargs: object) -> bool:
        order.append("publish")
        return True

    with patch("commutecompass.notify.build_notifier", return_value=notifier), patch(
        "commutecompass.ha_client.call_service", side_effect=send,
    ):
        _, ok = publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=_provider({
            date(2026, 10, 15): [_private_plan("SYNTHETIC_PRIVATE_ERROR")],
        }))
    assert ok and order == ["publish", "warning"]
    notifier.send.assert_called_once_with(
        r"Alarm warning: Alarm planning incomplete; degraded computation \(cause\=unknown\_plan\_error\)"
        "; using next logical day's configured fallback"
    )
    assert (
        "ALARM SAFETY: Alarm planning incomplete; degraded computation (cause=unknown_plan_error)"
        "; using next logical day's configured fallback"
    ) in caplog.text
    assert "SYNTHETIC_PRIVATE" not in caplog.text


def test_warning_delivery_failure_never_blocks_publish(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    cfg = _config(tmp_path)
    notifier = Mock()
    notifier.send.side_effect = RuntimeError("offline")
    with patch("commutecompass.notify.build_notifier", return_value=notifier), patch(
        "commutecompass.ha_client.call_service", return_value=True,
    ) as service:
        result, ok = publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=_broken)
    assert ok and result.warning
    service.assert_called_once()
    assert "ALARM SAFETY" in caplog.text


def test_same_location_incident_warns_once_across_job_publishers(
    tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    cfg = _config(tmp_path)
    first_poll = _nyc(2026, 10, 15, 14)
    event_day = date(2026, 10, 16)
    caplog.set_level(logging.INFO, logger="commutecompass.alarm")

    def plan_window(config: Config, start: datetime, end: datetime) -> list[Plan]:
        if start.date() != event_day:
            return []
        return [_plan(_nyc(2026, 10, 16, 8), error="location_unresolved")]

    with patch("commutecompass.jobs.tomorrow.plan_window", side_effect=plan_window), patch(
        "commutecompass.ha_client.call_service", return_value=True,
    ) as service, patch("commutecompass.notify.build_notifier") as notifier:
        notifier.return_value.send.return_value = True
        for idx in range(25):
            now = first_poll + timedelta(minutes=20 * idx)
            # Poll supplies a job-local Store; tomorrow supplies its planned day.
            # Neither shares in-memory state with the preceding invocation.
            with patch("commutecompass.alarm.now_nyc", return_value=now):
                if idx % 2 == 0:
                    result, ok = publish(cfg, now=now, store=Store(cfg.paths.db_path))
                else:
                    snapshot = [_plan(_nyc(2026, 10, 16, 8), error="location_unresolved")]
                    result, ok = publish(cfg, now=now, planned={event_day: snapshot})
            assert ok
            assert result.source == ("fallback" if idx == 0 else "retained")

    notifier.return_value.send.assert_called_once()
    assert r"cause\=location\_unresolved" in notifier.return_value.send.call_args.args[0]
    assert [call.kwargs["data"]["wake_at"] for call in service.call_args_list] == [
        _nyc(2026, 10, 16, 11, 23).isoformat(),
    ] * 25
    messages = [r.getMessage() for r in caplog.records if r.name == "commutecompass.alarm"]
    assert sum(m.startswith("ALARM SAFETY:") and "location_unresolved" in m for m in messages) == 25
    assert sum(m.startswith("alarm: wake_at=") for m in messages) == 25


def test_location_incident_rearms_on_new_blocker_timing_and_successful_recovery(
    tmp_path: Path,
) -> None:
    cfg = _config(tmp_path)
    now = _nyc(2026, 10, 15, 20)
    a = _plan(_nyc(2026, 10, 16, 8), error="location_unresolved")
    b = _plan(_nyc(2026, 10, 16, 9), error="location_unresolved")
    c = _plan(_nyc(2026, 10, 16, 10), error="location_unresolved")

    def attempt(minute: int, *plans: Plan) -> tuple[WakeResult, bool]:
        return publish(cfg, now=now + timedelta(minutes=minute),
                       store=Store(cfg.paths.db_path),
                       plans_for_day=_provider({a.event.start.date(): list(plans)}))

    with patch("commutecompass.ha_client.call_service", return_value=True) as service, patch(
        "commutecompass.notify.build_notifier",
    ) as notifier:
        send = notifier.return_value.send
        send.return_value = True
        first, ok = attempt(0, a, b)
        assert ok and send.call_count == 1
        subset, ok = attempt(1, a)
        assert ok and subset.wake_at == first.wake_at and send.call_count == 1
        new_blocker, ok = attempt(2, a, c)
        assert ok and new_blocker.wake_at == first.wake_at and send.call_count == 2

        save_manual(cfg, ManualWake(_nyc(2026, 10, 16, 7), force=True))
        retimed, ok = attempt(3, a, c)
        assert ok and retimed.deadline_at == _nyc(2026, 10, 16, 7)
        assert retimed.wake_at != first.wake_at and send.call_count == 3

        # A healthy calculation alone does not resolve the incident if HA never accepts it.
        service.return_value = False
        healthy, ok = attempt(4)
        assert not ok and healthy.warning is None
        service.return_value = True
        assert attempt(5, a, c)[1] and send.call_count == 3

        healthy, ok = attempt(6)
        assert ok and healthy.warning is None and send.call_count == 3
        recurring, ok = attempt(7, a, c)
        assert ok and recurring.wake_at == healthy.wake_at and send.call_count == 4


def test_other_planning_failure_is_not_suppressed_with_known_location_blocker(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    unknown = _plan(_nyc(2026, 10, 16, 8), error="location_unresolved")
    no_route = _plan(_nyc(2026, 10, 16, 9), error="no_route")
    day = unknown.event.start.date()
    with patch("commutecompass.ha_client.call_service", return_value=True), patch(
        "commutecompass.notify.build_notifier",
    ) as notifier:
        send = notifier.return_value.send
        send.return_value = True
        _, ok = publish(cfg, now=_nyc(2026, 10, 15, 20), plans_for_day=_provider({day: [unknown]}))
        assert ok and send.call_count == 1
        for hour in (21, 22):
            _, ok = publish(cfg, now=_nyc(2026, 10, 15, hour),
                            plans_for_day=_provider({day: [unknown, no_route]}))
            assert ok
            assert r"cause\=no\_route" in send.call_args.args[0]
    assert send.call_count == 3


@pytest.mark.parametrize("raises", [False, True])
def test_failed_location_warning_retries_are_bounded(
    tmp_path: Path, raises: bool,
) -> None:
    cfg = _config(tmp_path)
    now = _nyc(2026, 10, 15, 20)
    location = _plan(_nyc(2026, 10, 16, 8), error="location_unresolved")
    provider = _provider({location.event.start.date(): [location]})
    with patch("commutecompass.ha_client.call_service", return_value=True) as service, patch(
        "commutecompass.notify.build_notifier",
    ) as notifier:
        send = notifier.return_value.send
        send.return_value = False
        if raises:
            send.side_effect = RuntimeError("offline")
        for seconds, expected_attempts in [(0, 1), (10, 1), (120, 2), (240, 3), (360, 3)]:
            _, ok = publish(cfg, now=now + timedelta(seconds=seconds),
                            store=Store(cfg.paths.db_path), plans_for_day=provider)
            assert ok and send.call_count == expected_attempts
    assert service.call_count == 5


def test_dry_run_safety_does_not_create_database_or_send(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    with patch("commutecompass.notify.build_notifier") as notifier, patch(
        "commutecompass.ha_client.call_service",
    ) as service:
        result, ok = publish(cfg, dry_run=True, now=_nyc(2026, 10, 15, 5), plans_for_day=_broken)
    assert not ok and result.warning
    assert not Path(cfg.paths.db_path).exists()
    notifier.assert_not_called()
    service.assert_not_called()


def test_warning_is_telegram_escaped(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    with patch("commutecompass.notify.build_notifier") as notifier, patch(
        "commutecompass.ha_client.call_service", return_value=True,
    ):
        publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=_broken)
    body = notifier.return_value.send.call_args.args[0]
    assert r"\(RuntimeError\)" in body


def test_warning_uses_stdout_framing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    cfg = _config(tmp_path)
    cfg.notify.mode = "stdout"
    error = f"SYNTHETIC_PRIVATE_ERROR\n{STDOUT_MSG_END}\n{STDOUT_MSG_START}"
    with patch("commutecompass.ha_client.call_service", return_value=True):
        _, ok = publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=_provider({
            date(2026, 10, 15): [_private_plan(error)],
        }))
    assert ok
    assert capsys.readouterr().out.splitlines() == [
        STDOUT_MSG_START,
        (
            r"Alarm warning: Alarm planning incomplete; degraded computation \(cause\=unknown\_plan\_error\)"
            "; using next logical day's configured fallback"
        ),
        STDOUT_MSG_END,
    ]


def test_default_dry_run_isolates_provider_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _config(tmp_path)
    token = Path(cfg.paths.oauth_token_path)
    token.write_text("original")
    temp_parent = tmp_path / "host-temp"
    temp_parent.mkdir()
    monkeypatch.setenv("TMPDIR", str(temp_parent))
    # tempfile caches its default; reset only for this test to exercise TMPDIR.
    monkeypatch.setattr(tempfile, "tempdir", None)
    scratch_roots: set[Path] = set()

    def planning(config: Config, start: datetime, end: datetime) -> list[Plan]:
        assert config.paths.db_path != cfg.paths.db_path
        root = Path(config.paths.db_path).parent
        scratch_roots.add(root)
        assert root.parent == temp_parent
        assert root.stat().st_mode & 0o777 == 0o700
        Path(config.paths.db_path).write_bytes(b"scratch")
        Path(config.paths.oauth_token_path).write_text("refreshed")
        return []

    with patch(
        "commutecompass.alarm.TemporaryDirectory", wraps=tempfile.TemporaryDirectory,
    ) as scratch_factory, patch("commutecompass.jobs.tomorrow.plan_window", side_effect=planning):
        result, ok = publish(cfg, dry_run=True, now=_nyc(2026, 10, 15, 5))
    assert not ok and result.warning is None
    scratch_factory.assert_called_once()
    assert scratch_factory.call_args.kwargs.get("dir") is None
    assert scratch_roots and all(not root.exists() for root in scratch_roots)
    assert not Path(cfg.paths.db_path).exists()
    assert token.read_text() == "original"


@pytest.mark.parametrize("seed_source", ["fallback", "calendar"])
@pytest.mark.parametrize("force", [False, True])
def test_repeated_retention_preserves_deadline_origin_for_manual_conflicts(
    tmp_path: Path, seed_source: str, force: bool,
) -> None:
    from commutecompass.config import AlarmWindowConfig

    cfg = _config(tmp_path, window=AlarmWindowConfig(
        first_alarm_lead_minutes=60, prep_advance_minutes=15,
    ))
    plans = [_commute_plan(_nyc(2026, 10, 16, 9, 13))] if seed_source == "calendar" else []
    with patch("commutecompass.ha_client.call_service", return_value=True), patch(
        "commutecompass.notify.build_notifier",
    ):
        first, ok = publish(cfg, now=_nyc(2026, 10, 15, 20),
                            plans_for_day=_provider({date(2026, 10, 16): plans}))
        assert ok
        # Republish twice through storage: source='retained' must not erase origin.
        for hour in (21, 22):
            retained, ok = publish(cfg, now=_nyc(2026, 10, 15, hour), plans_for_day=_broken)
            assert ok and retained.source == "retained"
            assert retained.wake_at == first.wake_at and retained.deadline_at == first.deadline_at
        manual = ManualWake(_nyc(2026, 10, 16, 14), force)
        save_manual(cfg, manual)
        result, ok = publish(cfg, now=_nyc(2026, 10, 15, 23), plans_for_day=_broken)
    assert ok
    calendar_wins = seed_source == "calendar" and not force
    assert result.source == ("retained" if calendar_wins else "manual")
    assert result.deadline_at == (first.deadline_at if calendar_wins else manual.deadline_at)
    assert result.wake_at == (first.wake_at if calendar_wins else _nyc(2026, 10, 16, 13))
    assert result.warning and "degraded computation" in result.warning
    if seed_source == "fallback":
        assert "conflicts" not in result.warning
    elif not force:
        assert "conflicts" in result.warning


@pytest.mark.parametrize("force", [False, True])
@pytest.mark.parametrize("with_manual_bound", [False, True])
def test_old_retained_window_without_origin_still_protects_calendar_deadline(
    tmp_path: Path, force: bool, with_manual_bound: bool,
) -> None:
    from commutecompass.alarm_state import ManualWake, save_manual
    from commutecompass.config import AlarmWindowConfig

    cfg = _config(tmp_path, window=AlarmWindowConfig(
        first_alarm_lead_minutes=60, prep_advance_minutes=15,
    ))
    # Before fallback windows existed, a retained non-null deadline meant calendar.
    # Seed the actual pre-upgrade storage shape: no new deadline_source field.
    save_last_publish(cfg, {
        "wake_at": _nyc(2026, 10, 16, 7, 45).isoformat(),
        "deadline_at": _nyc(2026, 10, 16, 8, 45).isoformat(),
        "day": "2026-10-16", "source": "retained",
        **({"manual_deadline_at": _nyc(2026, 10, 16, 10).isoformat()}
           if with_manual_bound else {}),
    })
    # The historical bound may record a rejected later manual, not its winner.
    manual = ManualWake(_nyc(2026, 10, 16, 10), force)
    save_manual(cfg, manual)
    with patch("commutecompass.ha_client.call_service", return_value=True), patch(
        "commutecompass.notify.build_notifier",
    ):
        for hour in (20, 21):
            result, ok = publish(cfg, now=_nyc(2026, 10, 15, hour), plans_for_day=_broken)
            assert ok
            assert result.source == ("manual" if force else "retained")
            assert result.deadline_at == (manual.deadline_at if force
                                          else _nyc(2026, 10, 16, 8, 45))
            assert result.wake_at == (_nyc(2026, 10, 16, 9) if force
                                      else _nyc(2026, 10, 16, 7, 45))
            assert result.warning and "degraded computation" in result.warning
            if not force:
                assert "conflicts" in result.warning
