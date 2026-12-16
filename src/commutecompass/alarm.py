"""Wake alarm computation + publish to Home Assistant.

See ``docs/alarm-design.md``.  commutecompass only *publishes* the computed
morning wake time (and the next prep time used by HA's nap cap); HA owns nap
logic and the final "next alarm" selection, and ``alarm daemon`` rings it.

Wake rule (Q2/Q8)::

    final = min(leave_at, fallback_time on that day) - window.prep_advance
    first_alarm = final - window.first_alarm_lead       (healthy wake window)
                = prep_at - wake_lead                  (window disabled / no leave_at)
    no plan-able events -> fallback window (plain fallback_time if disabled)

Target logical day: today's wake if it is still in the future, else
tomorrow's, then the following day's if both have elapsed. All arithmetic is done
in absolute (UTC) time so DST transition
days stay correct; wall-clock values are rendered in America/New_York.
"""

from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal
from uuid import uuid4

from commutecompass.alarm_contract import (
    MANUAL_SNOOZE_SECONDS,
    ScheduleError,
    ScheduleSnapshot,
    build_publish_payload,
    new_schedule,
    validate_manual_snoozes,
)
from commutecompass.timeutil import NYC_TZ, logical_day_bounds_nyc, now_nyc, to_nyc

if TYPE_CHECKING:
    from commutecompass.alarm_state import ManualWake
    from commutecompass.config import Config
    from commutecompass.models import Plan
    from commutecompass.store import Store

logger = logging.getLogger(__name__)

# Provider of plans for a logical day, keyed by that day's start datetime.
PlansProvider = Callable[[datetime], "list[Plan]"]


class AlarmError(Exception):
    """Base class for alarm failures surfaced to the CLI."""


class AlarmConfigError(AlarmError):
    """Alarm misconfigured (HA not set up, malformed script id, …)."""


def _safe_plan_error(plan_error: str | None) -> str:
    # Only fixed reasons may enter warnings; never expose raw plan errors.
    return "missing_prep_at" if plan_error is None else {
        "location_unresolved": "location_unresolved",
        "no_route": "no_route",
        "too_imminent": "too_imminent",
    }.get(plan_error, "unknown_plan_error")


class _IncompletePlanningError(AlarmError):
    """All blockers for one logical day, not just the first event in the feed."""

    def __init__(self, plans: list[Plan]) -> None:
        self.reasons = tuple(dict.fromkeys(_safe_plan_error(p.error) for p in plans))
        self.location_blockers = frozenset(
            _occurrence_key(p) for p in plans if p.error == "location_unresolved"
        )
        super().__init__(", ".join(self.reasons))


class _DegradedComputationError(AlarmError):
    def __init__(self, warning: str, location_blockers: frozenset[str]) -> None:
        super().__init__(warning)
        self.location_blockers = location_blockers


def _occurrence_key(plan: Plan) -> str:
    event = plan.event
    identity = (event.calendar_id, event.id, event.start.astimezone(UTC).isoformat())
    return sha256(json.dumps(identity).encode()).hexdigest()


@dataclass(frozen=True)
class WakeResult:
    """Outcome of :func:`compute_wake`."""

    wake_at: datetime
    day: date
    source: Literal["calendar", "fallback", "manual", "retained"] = "calendar"
    # Plan whose prep_at drove the wake (None for fallback).
    plan: Plan | None = None
    # Earliest future prep_at across today/tomorrow, minus wake lead — HA nap cap.
    # For wake-window plans this is the unadvanced first window alarm instead.
    next_prep_at: datetime | None = None
    next_event: str = ""
    # Effective final deadline anchoring a wake window, including fallback.
    # ``wake_at == deadline_at - first_alarm_lead``; None for plain prep wakes.
    deadline_at: datetime | None = None
    warning: str | None = None
    manual_deadline_at: datetime | None = None
    # Preserve provenance through retention: fallback is never a calendar conflict.
    deadline_source: Literal["calendar", "fallback", "manual"] | None = None
    manual_snoozes: int | None = None
    # Empty for all warning types other than pure unresolved-location planning.
    _location_blockers: frozenset[str] = field(default_factory=frozenset, repr=False, compare=False)

    @property
    def has_only_location_blockers(self) -> bool:
        """True when no other cause contributed to the degraded result."""
        return bool(self._location_blockers)


def manual_first_alarm(manual: ManualWake, config: Config) -> datetime:
    """Explicit bounded windows use elapsed seconds, not either global lead."""
    if manual.manual_snoozes is None:
        return _window_start(manual.deadline_at, config)
    count = validate_manual_snoozes(manual.manual_snoozes)
    return (manual.deadline_at.astimezone(UTC) - timedelta(
        seconds=count * MANUAL_SNOOZE_SECONDS,
    )).astimezone(NYC_TZ)


def _effective_deadline(
    base: datetime, config: Config, *, advance: bool = True,
) -> datetime:
    """Apply shared wake preparation advance once, in elapsed UTC time."""
    minutes = config.alarm.window.prep_advance_minutes if advance else 0
    return (base.astimezone(UTC) - timedelta(minutes=minutes)).astimezone(NYC_TZ)


def _window_start(deadline: datetime, config: Config) -> datetime:
    lead = timedelta(minutes=config.alarm.window.first_alarm_lead_minutes)
    return (deadline.astimezone(UTC) - lead).astimezone(NYC_TZ)


def _window_deadline(
    plan: Plan, config: Config, *, advance_calendar: bool = True,
) -> datetime | None:
    """Healthy plan's effective alarm deadline; None = plain prep wake.

    ``depart_at`` is informational only: safety, weather and realtime buffers
    are already included in ``leave_at`` and must move the entire wake window.
    Nap caps opt out of the shared advance to retain their existing timing.
    """
    if not config.alarm.window.enabled or plan.error is not None or plan.leave_at is None:
        return None
    return _effective_deadline(plan.leave_at, config, advance=advance_calendar)


def _first_alarm(
    plan: Plan, config: Config, *, advance_calendar: bool = True,
) -> datetime | None:
    """First alarm a healthy plan needs: window start, else prep minus lead."""
    deadline = _window_deadline(plan, config, advance_calendar=advance_calendar)
    if deadline is not None:
        return _window_start(deadline, config)
    if plan.prep_at is None:
        return None
    lead = timedelta(minutes=config.alarm.wake_lead_minutes)
    return (plan.prep_at.astimezone(UTC) - lead).astimezone(NYC_TZ)


def _earliest_alarm_plan(
    plans: list[Plan], config: Config, *, after: datetime | None = None,
) -> tuple[Plan, datetime] | None:
    """Earliest unadvanced nap cap, with prep strictly after ``after``."""
    best: tuple[Plan, datetime] | None = None
    for p in plans:
        if p.prep_at is None or p.error is not None:
            continue
        if after is not None and p.prep_at.astimezone(UTC) <= after.astimezone(UTC):
            continue
        # Shared advance moves waking only; preserve the existing nap cap.
        alarm = _first_alarm(p, config, advance_calendar=False)
        if alarm is None:
            continue
        if best is None or alarm.astimezone(UTC) < best[1].astimezone(UTC):
            best = (p, alarm)
    return best


def fallback_for_day(day_start: datetime, fallback: time) -> datetime:
    """``fallback`` wall-clock on the logical day starting at ``day_start``.

    A fallback earlier than the day-start hour (e.g. ``01:00``) belongs to the
    following calendar date, matching the logical-day convention.
    """
    d = to_nyc(day_start).date()
    candidate = datetime.combine(d, fallback, tzinfo=NYC_TZ)
    if candidate.astimezone(UTC) < day_start.astimezone(UTC):
        candidate = datetime.combine(d + timedelta(days=1), fallback, tzinfo=NYC_TZ)
    return candidate


def _fallback_window(day_start: datetime, config: Config) -> tuple[datetime, datetime | None]:
    """Return first wake and effective final deadline from the wall-clock anchor."""
    base = fallback_for_day(day_start, config.alarm.fallback_clock())
    if not config.alarm.window.enabled:
        return base, None
    deadline = _effective_deadline(base, config)
    return _window_start(deadline, config), deadline


def wake_for_day(
    day_start: datetime, plans: list[Plan], config: Config, *, now: datetime | None = None
) -> tuple[datetime, Plan | None]:
    """Return the day's first wake, retaining historical evidence it has elapsed.

    An unresolved event that has already started cannot require a future wake:
    its start is a conservative upper bound on prep. Keep that bound rather than
    dropping the event and inventing a second wake from a later appointment.
    Unknown future timings still fail closed, even after the day's fallback.
    """
    wake, selected_deadline = _fallback_window(day_start, config)
    first: Plan | None = None
    lead = timedelta(minutes=config.alarm.wake_lead_minutes)
    now_utc = now.astimezone(UTC) if now is not None else None
    day_end, _ = logical_day_bounds_nyc(day_start + timedelta(hours=36))
    blockers: list[Plan] = []
    for p in plans:
        if not (day_start.astimezone(UTC) <= p.event.start.astimezone(UTC)
                < day_end.astimezone(UTC)):
            continue
        prep = p.prep_at
        if p.error is not None or prep is None:
            if (
                now_utc is not None
                and p.error == "too_imminent"
                and prep is not None
                and p.leave_at is not None
                and prep.astimezone(UTC) <= p.leave_at.astimezone(UTC) <= now_utc
                and p.leave_at.astimezone(UTC) <= p.event.start.astimezone(UTC)
            ):
                pass  # Known past prep remains evidence of the first wake.
            elif now_utc is not None and p.event.start.astimezone(UTC) <= now_utc:
                prep = p.event.start  # Historical uncertainty cannot cap a future nap.
            else:
                blockers.append(p)
                continue
        assert prep is not None
        # Absolute arithmetic: same-zone datetime subtraction is wall-clock.
        candidate = _first_alarm(p, config) if p.error is None else None
        if candidate is None:
            candidate = (prep.astimezone(UTC) - lead).astimezone(NYC_TZ)
        deadline = _window_deadline(p, config)
        # Compare like-for-like final deadlines for healthy windows. Prep-only
        # and historical evidence keep their existing first-wake semantics.
        if deadline is not None and selected_deadline is not None:
            candidate_key, selected_key = deadline, selected_deadline
        else:
            candidate_key, selected_key = candidate, wake
        if candidate_key.astimezone(UTC) < selected_key.astimezone(UTC):
            wake, first, selected_deadline = candidate, p, deadline
    if blockers:
        raise _IncompletePlanningError(blockers)
    return wake, first


def _compute_wake(
    config: Config,
    now: datetime,
    plans_for_day: PlansProvider,
    manual: ManualWake | None = None,
) -> WakeResult:
    """Compute the next morning wake.

    Both days are planned: today's wake wins while future, and the nap cap
    considers unadvanced timings across today and tomorrow, extending to
    the third logical day only when both wakes have elapsed (possible with an
    early event and a large lead). Incomplete planning in any fetched day raises
    rather than publishing a potentially unsafe later fallback.
    """
    now_utc = now.astimezone(UTC)
    today_start, _ = logical_day_bounds_nyc(now)
    warnings: list[str] = []
    other_failure = False
    location_blockers: set[str] = set()
    conflicts: dict[datetime, str] = {}

    def fetch(day: datetime) -> list[Plan]:
        nonlocal other_failure
        try:
            end, _ = logical_day_bounds_nyc(day + timedelta(hours=36))
            return [p for p in plans_for_day(day) if
                    day.astimezone(UTC) <= p.event.start.astimezone(UTC) < end.astimezone(UTC)]
        except Exception as exc:  # noqa: BLE001 — planner failure must enter safety recovery
            warnings.append(f"Alarm planning failed ({type(exc).__name__}); degraded computation")
            other_failure = True
            return []

    def select(day: datetime, plans: list[Plan]) -> tuple[datetime, Plan | None]:
        nonlocal other_failure
        try:
            wake, plan = wake_for_day(day, plans, config, now=now)
        except _IncompletePlanningError as exc:
            for reason in exc.reasons:
                warnings.append(f"Alarm planning incomplete; degraded computation (cause={reason})")
                other_failure |= reason != "location_unresolved"
            location_blockers.update(exc.location_blockers)
            wake, _ = _fallback_window(day, config)
            plan = None
        except AlarmError:
            warnings.append("Alarm planning incomplete; degraded computation")
            other_failure = True
            wake, _ = _fallback_window(day, config)
            plan = None
        if manual is not None and manual.deadline_at.astimezone(UTC) > now_utc:
            manual_day, _ = logical_day_bounds_nyc(manual.deadline_at)
            if manual_day == day:
                # Prep-only/virtual alarms must not mask another event's real
                # departure deadline when competing with manual intent.
                departures = [
                    (candidate_deadline, candidate)
                    for candidate in plans
                    if (candidate_deadline := _window_deadline(candidate, config)) is not None
                    and candidate_deadline.astimezone(UTC) > now_utc
                ]
                calendar = min(departures, key=lambda item: item[0].astimezone(UTC), default=None)
                deadline, plan = calendar if calendar is not None else (None, None)
                # Only a real calendar deadline competes, never the noon cap.
                earlier = deadline is not None and deadline.astimezone(UTC) < manual.deadline_at.astimezone(UTC)
                if earlier:
                    conflicts[day] = "Manual deadline conflicts with an earlier calendar deadline" + (
                        "; force selects manual" if manual.force else "; calendar selected"
                    )
                if not earlier or manual.force:
                    return manual_first_alarm(manual, config), None
                if plan is not None:
                    return (_first_alarm(plan, config) or wake), plan
        return wake, plan

    today_plans = fetch(today_start)
    tomorrow_start, _ = logical_day_bounds_nyc(today_start + timedelta(hours=36))
    tomorrow_plans = fetch(tomorrow_start)
    # Even after today's fallback, today's afternoon prep still caps naps.
    # Validate both snapshots so partial planning never clears that cap.
    tomorrow_wake, tomorrow_plan = select(tomorrow_start, tomorrow_plans)
    wake, plan = select(today_start, today_plans)

    def usable(wake_at: datetime, day: datetime) -> bool:
        return wake_at.astimezone(UTC) > now_utc or (
            manual is not None and manual.deadline_at.astimezone(UTC) > now_utc
            and logical_day_bounds_nyc(manual.deadline_at)[0] == day
        )
    day_start = today_start
    if not usable(wake, day_start):
        wake, plan = tomorrow_wake, tomorrow_plan
        day_start = tomorrow_start
    all_plans = [*today_plans, *tomorrow_plans]
    if not usable(wake, day_start):
        # An early tomorrow event minus a large lead can already be past tonight.
        # Search one more logical day, still validating every fetched snapshot.
        day_start, _ = logical_day_bounds_nyc(tomorrow_start + timedelta(hours=36))
        later_plans = fetch(day_start)
        wake, plan = select(day_start, later_plans)
        all_plans.extend(later_plans)
    if not usable(wake, day_start):
        raise AlarmError("no future wake in three logical days")

    # Nap cap: unadvanced window start or prep minus lead, independent of waking.
    nxt = _earliest_alarm_plan(all_plans, config, after=now)
    from commutecompass.format import _sanitize_text

    deadline: datetime | None = None
    deadline_source: Literal["calendar", "fallback", "manual"] | None = None
    if plan is not None and _same_instant(_first_alarm(plan, config), wake):
        deadline = _window_deadline(plan, config)
        if deadline is not None:
            deadline_source = "calendar"
    elif plan is None:
        _, deadline = _fallback_window(day_start, config)
        if deadline is not None:
            deadline_source = "fallback"
    bound_manual = manual if (manual is not None
        and manual.deadline_at.astimezone(UTC) > now_utc
        and logical_day_bounds_nyc(manual.deadline_at)[0] == day_start) else None
    is_manual = bound_manual is not None and plan is None
    if bound_manual is not None and day_start in conflicts:
        warnings.append(conflicts[day_start])
        other_failure = True
    warning = "; ".join(dict.fromkeys(warnings)) or None
    blockers = frozenset(location_blockers) if not other_failure else frozenset()
    if warning and bound_manual is None:
        raise _DegradedComputationError(warning, blockers)
    if is_manual and bound_manual is not None:
        deadline = bound_manual.deadline_at
        deadline_source = "manual"
    return WakeResult(
        wake_at=to_nyc(wake),
        day=to_nyc(day_start).date(),
        source="manual" if is_manual else "calendar" if plan is not None else "fallback",
        plan=plan,
        next_prep_at=nxt[1] if nxt is not None else None,
        next_event=_sanitize_text(nxt[0].event.title) if nxt is not None else "",
        deadline_at=to_nyc(deadline) if deadline is not None else None,
        warning=warning,
        manual_deadline_at=bound_manual.deadline_at if bound_manual else None,
        deadline_source=deadline_source,
        manual_snoozes=bound_manual.manual_snoozes if is_manual and bound_manual else None,
        _location_blockers=blockers,
    )


def _stored_result(result: WakeResult) -> dict[str, object]:
    return {
        "wake_at": result.wake_at.isoformat(), "day": result.day.isoformat(),
        "source": result.source, "next_event": result.next_event,
        "next_prep_at": result.next_prep_at.isoformat() if result.next_prep_at else None,
        "deadline_at": result.deadline_at.isoformat() if result.deadline_at else None,
        "deadline_source": result.deadline_source or (
            result.source if result.source in ("calendar", "fallback", "manual") else None
        ),
        "manual_snoozes": result.manual_snoozes,
        "manual_deadline_at": (result.manual_deadline_at.isoformat()
                               if result.manual_deadline_at else None),
    }


def _retained(config: Config, now: datetime, manual: ManualWake | None) -> WakeResult | None:
    from commutecompass.alarm_state import load_last_publish

    try:
        data = load_last_publish(config)
        if not data:
            return None
        def stamp(key: str) -> datetime | None:
            value = data.get(key)
            if value is None:
                return None
            if not isinstance(value, str):
                raise TypeError("invalid persisted timestamp")
            dt = datetime.fromisoformat(value)
            if dt.utcoffset() is None:
                raise ValueError("naive persisted timestamp")
            return dt
        wake = stamp("wake_at")
        bound = stamp("manual_deadline_at")
        raw_count = data.get("manual_snoozes")
        count = validate_manual_snoozes(raw_count) if raw_count is not None else None
        origin = data.get("deadline_source", data.get("source"))
        if origin == "manual" and manual is not None and manual.manual_snoozes != count:
            return None
        if count is not None and (
                manual is None or manual.manual_snoozes != count
                or data.get("deadline_source", data.get("source")) != "manual"
                or not _same_instant(bound, manual.deadline_at)):
            return None
        if wake is None or (wake.astimezone(UTC) <= now.astimezone(UTC) and not (
                count is not None and bound is not None
                and bound.astimezone(UTC) > now.astimezone(UTC))):
            return None
        if data.get("source") == "manual" and bound is None:
            return None
        if bound is not None and (manual is None
                or not _same_instant(bound, manual.deadline_at)
                or bound.astimezone(UTC) <= now.astimezone(UTC)):
            return None
        deadline = stamp("deadline_at")
        expected_lead = (timedelta(seconds=count * MANUAL_SNOOZE_SECONDS) if count is not None
                         else timedelta(minutes=config.alarm.window.first_alarm_lead_minutes))
        if (deadline is not None
                and deadline.astimezone(UTC) - wake.astimezone(UTC) != expected_lead):
            return None
        if count is not None and (deadline is None or not _same_instant(deadline, bound or wake)):
            return None
        origin = data.get("deadline_source", data.get("source"))
        if "deadline_source" not in data and origin == "retained" and deadline is not None:
            # Legacy fallback had no window. A manual binding may also accompany
            # a selected calendar conflict; only an equal deadline is manual.
            # New fallback windows always carry explicit provenance.
            origin = "manual" if _same_instant(bound, deadline) else "calendar"
        deadline_source: Literal["calendar", "fallback", "manual"] | None = None
        if origin == "calendar":
            deadline_source = "calendar"
        elif origin == "fallback":
            deadline_source = "fallback"
        elif origin == "manual":
            deadline_source = "manual"
        return WakeResult(wake, date.fromisoformat(str(data["day"])), "retained",
                          next_prep_at=stamp("next_prep_at"),
                          next_event=str(data.get("next_event", "")),
                          deadline_at=deadline, manual_deadline_at=bound,
                          deadline_source=deadline_source, manual_snoozes=count)
    except Exception:  # noqa: BLE001 — corrupt/unavailable state must not prevent fallback
        logger.warning("Could not read a valid retained alarm")
        return None


def compute_wake(
    config: Config, now: datetime, plans_for_day: PlansProvider,
    manual: ManualWake | None = None,
) -> WakeResult:
    """Compute, or retain the last future publication / next-day safety fallback.

    Failure never clears a valid future alarm. This function performs reads only;
    publication owns warnings and persistence of successful HA writes.
    """
    def prefer_retained(warning: str, blockers: frozenset[str]) -> WakeResult | None:
        retained = _retained(config, now, manual)
        if retained is None:
            return None
        if manual is not None and manual.deadline_at.astimezone(UTC) > now.astimezone(UTC):
            manual_day = logical_day_bounds_nyc(manual.deadline_at)[0].date()
            if retained.day > manual_day:
                return None
            if retained.day == manual_day:
                if (manual.force or retained.deadline_source != "calendar"
                        or retained.deadline_at is None
                        or retained.deadline_at.astimezone(UTC) >= manual.deadline_at.astimezone(UTC)):
                    return None
                retained = replace(retained, manual_deadline_at=manual.deadline_at)
                warning += "; manual conflicts with an earlier retained calendar deadline"
                blockers = frozenset()  # The manual conflict must still be reported.
        return replace(retained, warning=warning + "; retaining last future wake",
                       _location_blockers=blockers)

    try:
        result = _compute_wake(config, now, plans_for_day, manual)
        if result.warning and "degraded computation" in result.warning:
            retained = prefer_retained(result.warning, result._location_blockers)
            if retained is not None:
                return retained
        return result
    except Exception as exc:  # noqa: BLE001 — safety boundary for arbitrary planning failures
        warning = (str(exc) if isinstance(exc, AlarmError) else
                   f"Alarm computation failed ({type(exc).__name__})")
        blockers = exc.location_blockers if isinstance(exc, _DegradedComputationError) else frozenset()
        retained = prefer_retained(warning, blockers)
        if retained is not None:
            return retained
        today, _ = logical_day_bounds_nyc(now)
        tomorrow, _ = logical_day_bounds_nyc(today + timedelta(hours=36))
        if (manual is not None and manual.deadline_at.astimezone(UTC) > now.astimezone(UTC)
                and logical_day_bounds_nyc(manual.deadline_at)[0].astimezone(UTC)
                <= tomorrow.astimezone(UTC)):
            manual_day, _ = logical_day_bounds_nyc(manual.deadline_at)
            return WakeResult(
                manual_first_alarm(manual, config), manual_day.date(), "manual",
                deadline_at=manual.deadline_at, manual_deadline_at=manual.deadline_at,
                deadline_source="manual", manual_snoozes=manual.manual_snoozes,
                warning=warning + "; publishing usable manual deadline",
                _location_blockers=blockers,
            )
        wake, deadline = _fallback_window(tomorrow, config)
        return WakeResult(
            wake, tomorrow.date(), "fallback", deadline_at=deadline,
            deadline_source="fallback" if deadline is not None else None,
            warning=warning + "; using next logical day's configured fallback",
            _location_blockers=blockers,
        )


def _retain_live_on_upgrade(
    config: Config, now: datetime, result: WakeResult, manual: ManualWake | None = None,
) -> WakeResult:
    """Read HA only when no publication history exists (first upgraded run).

    Never resurrect a rejected stored manual selection after clear/expiry. A
    persisted record, even if invalid, disables this bootstrap-only recovery.
    """
    from commutecompass.alarm_contract import parse_schedule
    from commutecompass.alarm_state import load_last_publish

    if not result.warning or result.source != "fallback":
        return result
    try:
        if load_last_publish(config) is not None:
            return result
        base_url, token = require_ha(config)
        deadline: datetime | None = None
        next_prep: datetime | None = None
        count: int | None = None
        if config.alarm.schedule_contract == "v1":
            raw = fetch_entity_state(base_url, token, config.alarm.schedule_entity)
            if raw is None:
                return result
            schedule = parse_schedule(
                raw, first_lead_seconds=config.alarm.window.first_alarm_lead_minutes * 60,
            )
            count = schedule.manual_snoozes
            wake = schedule.wake_at
            deadline, next_prep = schedule.deadline_at, schedule.next_prep_at
            if count is not None and (manual is None or manual.manual_snoozes != count
                    or not _same_instant(deadline, manual.deadline_at)):
                # Bootstrap cannot invent or resurrect an explicit manual intent.
                return result
        else:
            raw = fetch_entity_state(base_url, token, config.alarm.wake_entity)
            if raw is None:
                return result
            wake = to_nyc(datetime.fromisoformat(raw))
            policy_raw = fetch_entity_state(
                base_url, token, config.alarm.window.manual_policy_entity,
            )
            if policy_raw not in (None, "", "unknown", "unavailable"):
                from commutecompass.alarm_daemon import _manual_policy

                deadline_raw = fetch_entity_state(
                    base_url, token, config.alarm.window.deadline_utc_entity,
                )
                deadline = datetime.fromisoformat(deadline_raw) if deadline_raw else None
                count, known = _manual_policy(policy_raw, wake, deadline)
                if (not known or count is None or manual is None
                        or manual.manual_snoozes != count
                        or not _same_instant(deadline, manual.deadline_at)):
                    return result
        if wake is None or wake.astimezone(UTC) <= now.astimezone(UTC):
            return result
        day, _ = logical_day_bounds_nyc(deadline or wake)
        return WakeResult(wake, day.date(), "retained", next_prep_at=next_prep,
                          deadline_at=deadline, manual_snoozes=count,
                          deadline_source="manual" if count is not None else None,
                          manual_deadline_at=(manual.deadline_at
                                              if count is not None and manual else None),
                          warning=result.warning + "; retaining future live HA wake",
                          _location_blockers=result._location_blockers)
    except Exception:  # noqa: BLE001 — optional bootstrap recovery fails open to safe fallback
        logger.warning("Could not read a valid future live HA alarm")
        return result


def _same_instant(a: datetime | None, b: datetime) -> bool:
    return a is not None and a.astimezone(UTC) == b.astimezone(UTC)


def split_service(service: str) -> tuple[str, str]:
    """Split ``domain.service`` or raise :class:`AlarmConfigError`."""
    domain, sep, name = service.partition(".")
    if not sep or not domain or not name:
        raise AlarmConfigError(f"{service!r} is not of the form 'domain.service'")
    return domain, name


def require_ha(config: Config) -> tuple[str, str]:
    """Return (base_url, token) or raise :class:`AlarmConfigError`."""
    base_url = config.home_assistant.base_url
    token = config.home_assistant_token
    if not (config.home_assistant.enabled and base_url and token):
        raise AlarmConfigError(
            "alarm needs [home_assistant] enabled with base_url and HOME_ASSISTANT_TOKEN"
        )
    return base_url, token


def _default_provider(
    config: Config,
    planned: Mapping[date, list[Plan]],
    store: Store | None,
    *,
    discover: bool,
    clock: Callable[[], datetime],
) -> PlansProvider:
    """Use explicit snapshots or fetch missing days from the calendar."""

    from commutecompass.clarification_delivery import observe_window
    from commutecompass.jobs.tomorrow import plan_window
    from commutecompass.store import Store

    def provider(day_start: datetime) -> list[Plan]:
        key = to_nyc(day_start).date()
        if key in planned:
            return list(planned[key])
        _, day_end = logical_day_bounds_nyc(day_start)
        # Stored morning plans are not a complete calendar snapshot (new events
        # may have arrived). Fetch both days even after today's fallback so HA's
        # nap cap cannot silently lose an afternoon prep.
        fetched_at = clock()
        plans = plan_window(config, day_start, day_end)
        if plans is None:
            raise AlarmError(f"calendar fetch failed for {key}")
        if discover:
            observe_window(
                store or Store(config.paths.db_path), plans, day_start, day_end, fetched_at,
                initialize_empty=True,
            )
        return plans

    return provider


def build_payload(result: WakeResult, *, window: bool = False) -> dict[str, object]:
    """HA script fields for ``publish_script``.

    ``window`` adds ``deadline_at`` (empty = this wake opens no window), so
    HA scripts without the field keep working while the window is disabled.
    """
    payload: dict[str, object] = {
        "wake_at": result.wake_at.isoformat(),
        "next_prep_at": result.next_prep_at.isoformat() if result.next_prep_at else "",
        "next_event": result.next_event,
    }
    if window or result.manual_deadline_at is not None:
        payload["deadline_at"] = (
            result.deadline_at.isoformat() if result.deadline_at else ""
        )
    payload["manual_snoozes"] = result.manual_snoozes if result.manual_snoozes is not None else ""
    return payload


def build_schedule(
    result: WakeResult,
    config: Config,
    *,
    issued_at: datetime,
    schedule_id: str | None = None,
) -> ScheduleSnapshot:
    """v1 snapshot for ``result``: ``commute`` with a window deadline, else ``legacy``.

    The returned snapshot carries the publication identity (id + issued_at);
    retries must reuse it instead of building a new one.
    """
    lead_seconds = config.alarm.window.first_alarm_lead_minutes * 60
    try:
        return new_schedule(
            issued_at=issued_at,
            kind=("manual" if result.manual_snoozes is not None else
                  "commute" if result.deadline_at is not None else "legacy"),
            manual_snoozes=result.manual_snoozes,
            wake_at=result.wake_at,
            deadline_at=result.deadline_at,
            next_prep_at=result.next_prep_at,
            schedule_id=schedule_id,
            first_lead_seconds=lead_seconds,
        )
    except ScheduleError as exc:
        raise AlarmError(f"cannot build alarm schedule v1: {exc}") from exc


def fetch_entity_state(
    base_url: str, token: str, entity_id: str, *, timeout: float = 5.0,
) -> str | None:
    """``GET /api/states/{entity_id}`` → raw ``state`` string, None on any failure."""
    import httpx

    url = f"{base_url.rstrip('/')}/api/states/{entity_id}"
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    try:
        with httpx.Client(timeout=timeout) as client:
            response = client.get(url, headers=headers)
    except httpx.HTTPError as exc:
        logger.warning("alarm: HA read of %s failed: %s", entity_id, exc)
        return None
    if response.status_code != 200:
        logger.warning("alarm: HA read of %s returned %d", entity_id, response.status_code)
        return None
    try:
        body = response.json()
    except ValueError:
        logger.warning("alarm: HA read of %s returned bad JSON", entity_id)
        return None
    state = body.get("state") if isinstance(body, dict) else None
    return state if isinstance(state, str) else None


def publish_v1(
    config: Config,
    schedule: ScheduleSnapshot,
    next_event: str,
    *,
    attempts: int = 2,
) -> str:
    """Publish ``schedule`` via ``publish_v1_script`` and confirm exact readback.

    Sends ``{"snapshot": <canonical string>, "next_event": ...}``; the HA
    script owns ordering (stale/conflicting publications are refused there).
    Acceptance is only ``schedule_entity`` holding the exact canonical string
    afterwards — HTTP success alone is not enough, and a lost response whose
    commit is visible counts as success.  Each of ``attempts`` (no sleep)
    resends the *same* snapshot.  Never falls back to, or writes, the legacy
    script.  Returns the snapshot string; raises :class:`AlarmError`.
    """
    from commutecompass.ha_client import call_service

    base_url, token = require_ha(config)
    domain, name = split_service(config.alarm.publish_v1_script)
    if not config.alarm.schedule_entity:
        raise AlarmConfigError("alarm.schedule_entity must be set for schedule_contract v1")
    try:
        payload = build_publish_payload(
            schedule, next_event,
            first_lead_seconds=config.alarm.window.first_alarm_lead_minutes * 60,
        )
    except ScheduleError as exc:
        raise AlarmError(f"invalid alarm schedule v1: {exc}") from exc
    snapshot = payload["snapshot"]
    data: dict[str, object] = dict(payload)
    observed: str | None = None
    for _ in range(max(1, attempts)):
        called = call_service(base_url, token, domain, name, data=data)
        observed = fetch_entity_state(base_url, token, config.alarm.schedule_entity)
        if observed == snapshot:
            logger.info("alarm: v1 schedule %s committed", schedule.id)
            return snapshot
        # Never log the raw helper value: it is arbitrary HA state.
        logger.warning(
            "alarm: v1 publish of %s not confirmed (call_ok=%s, readback=%s)",
            schedule.id, called,
            "missing" if observed is None else f"mismatch(len={len(observed)})",
        )
    raise AlarmError(
        f"alarm schedule v1 {schedule.id} not confirmed in {config.alarm.schedule_entity}"
    )


_WARNING_RETRY_SECONDS = 60
_WARNING_MAX_ATTEMPTS = 3


def _warning_outcome(result: WakeResult) -> str:
    """Compare effective HA timing, not a change from fallback to retaining it."""
    return json.dumps([
        result.day.isoformat(),
        *[at.astimezone(UTC).isoformat() if at is not None else None for at in (
            result.wake_at, result.deadline_at, result.next_prep_at, result.manual_deadline_at,
        )],
        result.manual_snoozes,
    ])


def _claim_location_warning(store: Store, result: WakeResult, now: datetime) -> str | None:
    """Lease one attempt, atomically superseding an incident on material change."""
    observed_at = now.timestamp()
    outcome = _warning_outcome(result)
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS alarm_location_warning (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                observed_at REAL NOT NULL,
                outcome TEXT,
                blockers TEXT NOT NULL,
                attempts INTEGER NOT NULL,
                retry_at REAL NOT NULL,
                token TEXT,
                delivered INTEGER NOT NULL
            )
        """)
        row = conn.execute("""
            SELECT observed_at, outcome, blockers, attempts, retry_at, delivered
            FROM alarm_location_warning WHERE id = 1
        """).fetchone()
        if row is not None and row[0] > observed_at:
            return None  # A more recent calculation already moved the incident forward.
        if not result._location_blockers:
            # A successful healthy publish resets silently. Keep its watermark so a
            # slow calculation from before recovery cannot recreate the old incident.
            conn.execute("""
                INSERT OR REPLACE INTO alarm_location_warning
                VALUES (1, ?, NULL, '[]', 0, 0, NULL, 0)
            """, (observed_at,))
            return None

        seen: set[str] = set(json.loads(row[2])) if row is not None else set()
        attempts = 1
        if row is not None and row[1] == outcome and result._location_blockers <= seen:
            if row[5] or row[3] >= _WARNING_MAX_ATTEMPTS or row[4] > observed_at:
                conn.execute("UPDATE alarm_location_warning SET observed_at = ? WHERE id = 1",
                             (observed_at,))
                return None
            attempts = int(row[3]) + 1

        token = uuid4().hex
        conn.execute("""
            INSERT OR REPLACE INTO alarm_location_warning
            VALUES (1, ?, ?, ?, ?, ?, ?, 0)
        """, (observed_at, outcome, json.dumps(sorted(seen | result._location_blockers)),
              attempts, observed_at + _WARNING_RETRY_SECONDS, token))
        return token


def _finish_location_warning(store: Store, token: str, delivered: bool) -> None:
    with store._connect() as conn:
        conn.execute("""
            UPDATE alarm_location_warning SET token = NULL, delivered = ? WHERE token = ?
        """, (int(delivered), token))


def publish(
    config: Config,
    *,
    now: datetime | None = None,
    planned: Mapping[date, list[Plan]] | None = None,
    store: Store | None = None,
    dry_run: bool = False,
    plans_for_day: PlansProvider | None = None,
    stdout_relay: bool = True,
) -> tuple[WakeResult, bool]:
    """Compute the wake and POST it to ``[alarm].publish_script``.

    Returns ``(result, pushed)``.  ``pushed`` is False on dry-run or HA
    failure.  With ``schedule_contract = "v1"`` the wake is published only
    via :func:`publish_v1` (never the legacy script), and an unconfirmed
    commit raises :class:`AlarmError` instead of returning False.  Raises :class:`AlarmConfigError` when HA is not configured (not
    on dry-run) and :class:`AlarmError` when planning fails.

    Set ``stdout_relay=False`` when stdout is not connected to a notification
    relay. Pure location warnings then do not consume a delivery attempt;
    safety logs, other warnings, and direct Telegram delivery are unaffected.
    """
    from commutecompass.ha_client import call_service
    from commutecompass.store import Store

    _now = now or now_nyc()
    if not dry_run:
        base_url, token = require_ha(config)
        v1 = config.alarm.schedule_contract == "v1"
        domain, name = split_service(
            config.alarm.publish_v1_script if v1 else config.alarm.publish_script
        )
    from commutecompass.alarm_state import bind_manual, load_manual, save_last_publish

    scratch: TemporaryDirectory[str] | None = None
    state_config = config
    manual = None
    try:
        if dry_run:
            from commutecompass.jobs.tomorrow import preview_config

            # Even SQLite read-only opens can create a live WAL sidecar.
            scratch = TemporaryDirectory(prefix="alarm-dry-run-")
            state_config = preview_config(config, Path(scratch.name))
        try:
            manual = load_manual(state_config, _now, dry_run=dry_run)
        except Exception:
            logger.exception("Could not load manual alarm state; using computation safety")
            def state_failed(day: datetime) -> list[Plan]:
                raise AlarmError("Alarm state unavailable")
            plans_for_day = state_failed
        provider = plans_for_day or _default_provider(
            state_config, planned or {}, store, discover=not dry_run, clock=now_nyc,
        )
        result = compute_wake(state_config, _now, provider, manual)
    except Exception:  # noqa: BLE001 — setup errors require the same safe publication path
        def setup_failed(day: datetime) -> list[Plan]:
            raise AlarmError("Alarm provider setup failed")
        result = compute_wake(state_config, _now, setup_failed, manual)
    finally:
        if scratch is not None:
            scratch.cleanup()

    if not dry_run:
        result = _retain_live_on_upgrade(config, _now, result, manual)

    def record_success() -> None:
        try:
            save_last_publish(config, _stored_result(result))
            if result.manual_deadline_at is not None:
                bind_manual(config, result.wake_at,
                            result.deadline_at or result.manual_deadline_at,
                            expected_manual=manual)
        except Exception:
            logger.exception("Could not persist successful alarm publication")
        if result.warning is None:
            try:
                _claim_location_warning(store or Store(config.paths.db_path), result, _now)
            except (sqlite3.Error, OSError, ValueError) as exc:
                logger.warning("Could not reset location alarm warning (%s)", type(exc).__name__)

    if result.warning:
        logger.warning("ALARM SAFETY: %s", result.warning)

    def notify_warning() -> None:
        if result.warning is None:
            return
        if result.has_only_location_blockers and config.notify.mode == "stdout" and not stdout_relay:
            # Journal-only stdout must not consume a location warning delivery attempt.
            return
        from commutecompass.format import _sanitize_text, escape_md
        from commutecompass.notify import build_notifier

        warning_store = store or Store(config.paths.db_path)
        warning_token = None
        if result.has_only_location_blockers:
            try:
                warning_token = _claim_location_warning(warning_store, result, _now)
                if warning_token is None:
                    return
            except (sqlite3.Error, OSError, ValueError, TypeError) as exc:
                # A broken ledger must not prevent an important safety warning.
                logger.warning("Could not claim location alarm warning (%s)", type(exc).__name__)

        delivered = False
        try:
            message = escape_md(_sanitize_text("Alarm warning: " + result.warning, max_len=800))
            delivered = build_notifier(config).send(message)
            if not delivered:
                logger.warning("Alarm warning delivery failed")
        except Exception as exc:  # noqa: BLE001 — notifier failures must not override the HA result
            logger.warning("Alarm warning delivery failed (%s)", type(exc).__name__)
        finally:
            if warning_token is not None:
                try:
                    _finish_location_warning(warning_store, warning_token, delivered)
                except sqlite3.Error as exc:
                    logger.warning("Could not finish location alarm warning (%s)", type(exc).__name__)
    logger.info(
        "alarm: wake_at=%s (%s) next_prep_at=%s deadline_at=%s computed_at=%s day=%s",
        result.wake_at.isoformat(),
        result.source,
        result.next_prep_at.isoformat() if result.next_prep_at else "-",
        result.deadline_at.isoformat() if result.deadline_at else "-",
        _now.isoformat(),
        result.day.isoformat(),
    )
    if dry_run:
        return result, False
    if config.alarm.schedule_contract == "v1":
        try:
            schedule = build_schedule(result, config, issued_at=_now)
            publish_v1(config, schedule, result.next_event)
            record_success()
            if store is not None:
                store.record_job_success("alarm_publish", _now)
            return result, True
        finally:
            notify_warning()
    try:
        payload = build_payload(result, window=config.alarm.window.enabled or result.source == "manual")
        ok = call_service(base_url, token, domain, name, data=payload)
        if not ok:
            logger.warning("alarm: publish to %s failed", config.alarm.publish_script)
        else:
            record_success()
            if store is not None:
                store.record_job_success("alarm_publish", _now)
        return result, ok
    finally:
        notify_warning()


def publish_safe(
    config: Config,
    *,
    store: Store | None = None,
    planned: Mapping[date, list[Plan]] | None = None,
    now: datetime | None = None,
    stdout_relay: bool = True,
) -> None:
    """:func:`publish` for background callers (poll/tomorrow): never raises."""
    try:
        if stdout_relay:
            publish(config, store=store, planned=planned, now=now)
        else:
            publish(config, store=store, planned=planned, now=now, stdout_relay=False)
    except Exception as exc:  # noqa: BLE001 — alarm must never break a job
        logger.warning("alarm publish failed: %s", exc)
