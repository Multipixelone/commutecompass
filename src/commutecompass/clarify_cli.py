"""Fresh calendar validation and durable reconciliation for the clarify CLI."""

from __future__ import annotations

import logging
import sqlite3
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from enum import Enum, auto
from typing import TYPE_CHECKING

from commutecompass import clarification
from commutecompass.calendar_client import CalendarClient
from commutecompass.joblock import LockHeld, clarification_lock, planning_lock
from commutecompass.models import Plan
from commutecompass.timeutil import logical_day_bounds_nyc
from commutecompass.travel import read_travel

if TYPE_CHECKING:
    from commutecompass.config import Config
    from commutecompass.models import Event
    from commutecompass.store import Store

logger = logging.getLogger(__name__)


class CalendarUnavailable(RuntimeError):
    """The current calendar could not be verified."""


class RefreshStatus(Enum):
    COMPLETE = auto()
    PENDING = auto()
    WAKE_PENDING = auto()
    SAFETY_WAKE = auto()
    TRAVEL_PAUSED = auto()


def revalidate(config: Config, event: Event, now: datetime) -> Event:
    """Fetch the occurrence again from the enabled calendars before saving an answer."""
    if event.start.astimezone(UTC) <= now.astimezone(UTC):
        raise ValueError("That location question has expired. Run clarify list for current choices.")
    day_start, _ = logical_day_bounds_nyc(event.start)
    try:
        events = CalendarClient(
            client_secret_json=config.google_oauth_client_secret_json,
            token_path=config.paths.oauth_token_path,
        ).fetch_events(
            calendars=config.calendars,
            start=day_start,
            end=day_start + timedelta(days=1),
        )
    except Exception as exc:  # noqa: BLE001 — unverified calendar data must not accept an answer
        # Calendar exceptions may contain request URLs or event text.
        logger.warning("Could not verify clarification against calendar (%s)", type(exc).__name__)
        raise CalendarUnavailable("Could not check the current calendar; no answer was saved.") from None

    matches = [item for item in events if item.id == event.id]
    if len(matches) != 1 or matches[0].calendar_id != event.calendar_id:
        raise ValueError("The event moved, was removed, or has an ambiguous calendar ID.")
    current = matches[0]
    # Share the ledger's normalized-label/UTC identity check. Planned events may
    # have an effective virtual flag, so compare only the original source data.
    if not clarification._same_question(clarification._original(event), current):
        raise ValueError("The calendar event changed. Run clarify list for current choices.")

    from commutecompass.planner import _matching_override

    if _matching_override(current, config) is not None:
        raise ValueError("A configured location override takes precedence.")
    return current


def recover(config: Config, store: Store, now: datetime) -> bool:
    """Retry a durable rule change without waiting for other planning jobs.

    A partial result intentionally leaves its generation pending. Already
    reconciled plan/ping pairs are safe to reconcile again on the next attempt.
    """
    try:
        if clarification.pending(store) is None:
            return True
        with clarification_lock(config.paths.db_path):
            return recover_locked(config, store, now, stdout_relay=True) in (
                RefreshStatus.COMPLETE, RefreshStatus.SAFETY_WAKE,
            )
    except LockHeld:
        logger.debug("Clarification recovery deferred: planning lock held")
        return False
    except (OSError, RuntimeError, sqlite3.Error, ValueError) as exc:
        # Lock and pending-state read errors must not fail an otherwise successful poll.
        logger.warning("Could not start clarification recovery (%s)", type(exc).__name__)
        return False


def recover_locked(
    config: Config, store: Store, now: datetime, *, stdout_relay: bool,
) -> RefreshStatus:
    """Reconcile while the caller holds the clarification mutex, not a planner lease."""
    try:
        # Other planners can run during calendar/routing/HA I/O. The mutex keeps
        # competing rule changes and nested recovery out; plan CAS guards writes.
        with planning_lock(config.paths.db_path, shared=True):
            pending = clarification.pending(store)
            if pending is None:
                return RefreshStatus.COMPLETE
            if read_travel(config).zone is not None:
                return RefreshStatus.TRAVEL_PAUSED
            generation, selectors = pending
            result = _reconcile(config, store, now, selectors, stdout_relay=stdout_relay)
            if result in (RefreshStatus.COMPLETE, RefreshStatus.SAFETY_WAKE):
                clarification.complete(store, generation)
            return result
    except Exception as exc:  # noqa: BLE001 — retain queued work on any post-commit failure
        logger.warning("Clarification recovery still pending (%s)", type(exc).__name__)
        return RefreshStatus.PENDING


def _reconcile(
    config: Config, store: Store, now: datetime, selectors: list[clarification.Rule],
    *, stdout_relay: bool,
) -> RefreshStatus:
    from commutecompass.clarification_delivery import observe_window
    from commutecompass.jobs.tomorrow import plan_window

    start, _ = logical_day_bounds_nyc(now)
    end = start + timedelta(days=1)
    now_utc, end_utc = now.astimezone(UTC), end.astimezone(UTC)

    # Draw scoped CAS expectations before the external fetch. Never authorize
    # a change using a newer stored plan read after receiving the result.
    with store._connect() as conn:
        rows = conn.execute(
            "SELECT plan_json FROM plans WHERE julianday(event_start) >= julianday(?) "
            "AND julianday(event_start) < julianday(?)",
            (start.isoformat(), end.isoformat()),
        ).fetchall()
    snapshots = [Plan.model_validate_json(raw) for (raw,) in rows]
    expected = {plan.event.id: plan for plan in snapshots}
    fresh = plan_window(config, start, end)
    if fresh is None:
        logger.warning("Clarification recovery pending: current calendar unavailable")
        return RefreshStatus.PENDING
    observe_window(store, fresh, start, end, now)

    def affected(plan: Plan) -> bool:
        return (
            now_utc < plan.event.start.astimezone(UTC) < end_utc
            and any(rule.matches(plan.event) for rule in selectors)
        )

    by_id: dict[str, list[Plan]] = defaultdict(list)
    for plan in fresh:
        by_id[plan.event.id].append(plan)
    affected_ids = {plan.event.id for plan in fresh if affected(plan)}
    affected_ids.update(event_id for event_id, plan in expected.items() if affected(plan))

    ok = True
    for event_id in sorted(affected_ids):
        old = expected.get(event_id)
        matches = by_id.get(event_id, [])
        if len(matches) > 1 or (
            old is not None and matches and matches[0].event.calendar_id != old.event.calendar_id
        ):
            logger.warning("Clarification recovery skipped an ambiguous calendar ID")
            ok = False
            continue
        if not matches:
            assert old is not None
            committed = store.remove_plan_if_current(old, now)
        else:
            plan = matches[0]
            if plan.event.start.astimezone(UTC) >= end_utc:
                # An overlapping event can be returned outside the requested day.
                # Never persist it for another logical day.
                assert old is not None
                committed = store.remove_plan_if_current(old, now)
            elif plan.error not in (None, "too_imminent") or plan.prep_at is None:
                logger.warning("Clarification recovery kept existing reminders: incomplete plan")
                ok = False
                continue
            else:
                # CAS with expected=None fails closed on rows outside today's
                # pre-fetch snapshot. Per-kind retirement removes obsolete leave.
                committed = store.reconcile_morning_plan(plan, now, expected=old, clarification=True)
        if not committed:
            logger.warning("Clarification recovery skipped a concurrently replaced plan")
            ok = False

    if not ok:
        return RefreshStatus.PENDING
    if config.alarm.enabled:
        return _refresh_alarm(config, store, now, start, fresh, selectors, stdout_relay=stdout_relay)
    return RefreshStatus.COMPLETE


def _refresh_alarm(
    config: Config, store: Store, now: datetime, start: datetime, plans: list[Plan],
    selectors: list[clarification.Rule], *, stdout_relay: bool,
) -> RefreshStatus:
    from commutecompass.alarm import AlarmError, publish
    from commutecompass.clarification_delivery import observe_window
    from commutecompass.jobs.tomorrow import plan_window

    has_scoped_blocker = False

    def provider(day: datetime) -> list[Plan]:
        nonlocal has_scoped_blocker
        end = day + timedelta(days=1)
        if day == start:
            day_plans = plans
        else:
            fresh = plan_window(config, day, end)
            if fresh is None:
                raise AlarmError("Calendar unavailable during wake refresh")
            day_plans = fresh
            observe_window(store, day_plans, day, end, now)
        now_utc, day_utc, end_utc = now.astimezone(UTC), day.astimezone(UTC), end.astimezone(UTC)
        for plan in day_plans:
            event_start = plan.event.start.astimezone(UTC)
            if (
                plan.error == "location_unresolved"
                and day_utc <= event_start < end_utc
                and now_utc < event_start
                and any(rule.matches(plan.event) for rule in selectors)
            ):
                has_scoped_blocker = True
                break
        return day_plans

    try:
        result, pushed = publish(
            config, now=now, store=store, plans_for_day=provider, stdout_relay=stdout_relay,
        )
    except (AlarmError, OSError, sqlite3.Error, ValueError) as exc:
        logger.warning("Clarification wake refresh failed (%s)", type(exc).__name__)
        return RefreshStatus.WAKE_PENDING

    # HA can accept a safe fallback/retained schedule even when it could not
    # compute the updated wake. A manual conflict alone is not degraded.
    if pushed:
        manual_conflict = "Manual deadline conflicts with an earlier calendar deadline"
        if result.source != "retained" and (
            result.warning is None or result.warning.startswith(manual_conflict)
        ):
            return RefreshStatus.COMPLETE
        # Alarm sets this marker only when all blockers are unresolved locations
        # (not after a calendar/HA failure or any other incomplete plan). Match
        # affected scope against the source plans, not its private hash scheme.
        if result.has_only_location_blockers and not has_scoped_blocker:
            logger.info("Clarification refresh completed with wake safety schedule")
            return RefreshStatus.SAFETY_WAKE
    logger.warning("Clarification recovery pending: updated wake not confirmed")
    return RefreshStatus.WAKE_PENDING
