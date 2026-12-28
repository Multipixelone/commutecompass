"""Wake alarm computation + publish to Home Assistant.

See ``docs/alarm-design.md``.  commutecompass only *publishes* the computed
morning wake time (and the next prep time used by HA's nap cap); HA owns nap
logic and the final "next alarm" selection, and ``alarm daemon`` rings it.

Wake rule (Q2/Q8)::

    final = min(leave_at, fallback_time on that day) - window.prep_advance
    first_alarm = final - window.first_alarm_lead       (healthy wake window)
                = prep_at - wake_lead                  (window disabled / no leave_at)
    no plan-able events -> fallback window (plain fallback_time if disabled)

Fetch plans by 04:00 start ownership, then choose the first eligible civil
morning, including appointments on both sides of the ownership edge. Apply
leads and compare instants in UTC; render wall-clock values in America/New_York.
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
from commutecompass.timeutil import NYC_TZ, logical_day_window, now_nyc, to_nyc
from commutecompass.travel import TravelError, TravelState, mark_rearmed, read_travel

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


class AlarmTravelSuppressed(AlarmError):
    """Publication withheld: travel state changed or unreadable (fail closed)."""


def _travel_gate(config: Config) -> TravelState:
    """Read the current generation, failing closed before wake computation."""
    try:
        return read_travel(config)
    except TravelError as exc:
        raise AlarmTravelSuppressed("travel state unreadable; alarm publication withheld") from exc


def _safe_plan_error(plan_error: str | None) -> str:
    # Only fixed reasons may enter warnings; never expose raw plan errors.
    return "missing_prep_at" if plan_error is None else {
        "location_unresolved": "location_unresolved",
        "no_route": "no_route",
        "too_imminent": "too_imminent",
    }.get(plan_error, "unknown_plan_error")


class _IncompletePlanningError(AlarmError):
    """All blockers for one logical day, not just the first event in the feed."""

    def __init__(self, plans: list[Plan], candidates: list[_WakeCandidate]) -> None:
        self.candidates = candidates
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
    _event_start_at: datetime | None = field(default=None, repr=False, compare=False)
    _morning: date | None = field(default=None, repr=False, compare=False)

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


@dataclass(frozen=True)
class _WakeCandidate:
    """Alarm geometry and civil selection date, independent of start ownership."""

    owner: datetime
    morning: date
    wake: datetime
    deadline: datetime | None
    plan: Plan | None = None


def _fallback_candidate(day: datetime, config: Config) -> _WakeCandidate:
    wake, deadline = _fallback_window(day, config)
    morning = fallback_for_day(day, config.alarm.fallback_clock()).date()
    return _WakeCandidate(day, morning, wake, deadline)


def _owns_plan(day: datetime, end: datetime, plan: Plan) -> bool:
    return day.astimezone(UTC) <= plan.event.start.astimezone(UTC) < end.astimezone(UTC)


def _day_candidates(
    day: datetime, plans: list[Plan], config: Config, *, now: datetime | None,
    elapsed_morning: date | None,
) -> list[_WakeCandidate]:
    """Build candidates for one ownership window without selecting its wake."""
    candidates = [_fallback_candidate(day, config)]
    lead = timedelta(minutes=config.alarm.wake_lead_minutes)
    now_utc = now.astimezone(UTC) if now is not None else None
    blockers: list[Plan] = []
    for plan in plans:
        start = plan.event.start.astimezone(UTC)
        morning = to_nyc(start).date()
        if morning == elapsed_morning:
            continue
        prep = plan.prep_at
        if plan.error is not None or prep is None:
            if (now_utc is not None and plan.error == "too_imminent"
                    and prep is not None and plan.leave_at is not None
                    and prep.astimezone(UTC) <= plan.leave_at.astimezone(UTC) <= min(now_utc, start)):
                pass  # Known past prep remains evidence of an elapsed first wake.
            elif now_utc is not None and start <= now_utc:
                prep = start  # Historical uncertainty cannot cap a future nap.
            else:
                blockers.append(plan)
                continue
        assert prep is not None
        deadline = _window_deadline(plan, config)
        wake = (_window_start(deadline, config) if deadline is not None
                else (prep.astimezone(UTC) - lead).astimezone(NYC_TZ))
        candidates.append(_WakeCandidate(day, morning, wake, deadline, plan))
    if blockers:
        raise _IncompletePlanningError(blockers, candidates)
    return candidates


def _first_by_morning(
    candidates: list[_WakeCandidate], now: datetime | None, elapsed_morning: date | None,
) -> list[_WakeCandidate]:
    now_utc = now.astimezone(UTC) if now is not None else None
    groups: dict[date, list[_WakeCandidate]] = {}
    for candidate in candidates:
        if candidate.morning == elapsed_morning:
            continue
        # An elapsed appointment spilling from the preceding owner is not by
        # itself evidence of a published wake. Normal same-day history still
        # bounds its morning; the durable watermark covers published early wakes.
        if (now_utc is not None and candidate.plan is not None
                and candidate.morning != to_nyc(candidate.owner).date()
                and candidate.wake.astimezone(UTC) <= now_utc):
            continue
        groups.setdefault(candidate.morning, []).append(candidate)

    first: list[_WakeCandidate] = []
    for _, morning in sorted(groups.items()):
        # Compare all windows (calendar and fallback) by effective final first.
        # Prep-only and historical bounds then compete by first ring, as before.
        windows = [c for c in morning if c.deadline is not None]
        if windows:
            window = min(windows, key=lambda c: (c.deadline or c.wake).astimezone(UTC))
            morning = [c for c in morning if c.deadline is None or c is window]
        first.append(min(morning, key=lambda c: c.wake.astimezone(UTC)))
    return first


def wake_for_day(
    day_start: datetime, plans: list[Plan], config: Config, *, now: datetime | None = None,
    elapsed_morning: date | None = None,
) -> tuple[datetime, Plan | None]:
    """Compatibility view of first wake from a single ownership window."""
    _, day_end = logical_day_window(day_start)
    owned = [p for p in plans if _owns_plan(day_start, day_end, p)]
    candidates = _day_candidates(day_start, owned, config, now=now, elapsed_morning=elapsed_morning)
    first = _first_by_morning(candidates, now, elapsed_morning)
    selected = next((c for c in first if now is None or c.wake.astimezone(UTC) > now.astimezone(UTC)),
                    first[0] if first else candidates[0])
    return selected.wake, selected.plan


def _compute_wake(
    config: Config,
    now: datetime,
    plans_for_day: PlansProvider,
    manual: ManualWake | None = None,
    *, elapsed_morning: date | None = None,
) -> WakeResult:
    """Compute the next morning wake.

    Fetch by planning-day ownership but arbitrate split civil mornings together.
    The nap cap still sees all fetched unadvanced timings, even after the wake
    for that morning has elapsed. Search a third planning day if needed.
    Incomplete planning is passed to the publication safety path.
    """
    now_utc = now.astimezone(UTC)
    today_start, tomorrow_start = logical_day_window(now)
    warnings: list[str] = []
    other_failure = False
    location_blockers: set[str] = set()
    all_plans: list[Plan] = []
    candidates: list[_WakeCandidate] = []

    def collect(day: datetime) -> None:
        nonlocal other_failure
        _, end = logical_day_window(day)
        try:
            plans = [p for p in plans_for_day(day) if _owns_plan(day, end, p)]
        except Exception as exc:  # noqa: BLE001 — planner failure must enter safety recovery
            warnings.append(f"Alarm planning failed ({type(exc).__name__}); degraded computation")
            other_failure = True
            plans = []
        all_plans.extend(plans)
        try:
            candidates.extend(_day_candidates(day, plans, config, now=now,
                                              elapsed_morning=elapsed_morning))
        except _IncompletePlanningError as exc:
            for reason in exc.reasons:
                warnings.append(f"Alarm planning incomplete; degraded computation (cause={reason})")
                other_failure |= reason != "location_unresolved"
            location_blockers.update(exc.location_blockers)
            candidates.extend(exc.candidates)
        except AlarmError:
            warnings.append("Alarm planning incomplete; degraded computation")
            other_failure = True
            candidates.append(_fallback_candidate(day, config))

    def next_automatic() -> _WakeCandidate | None:
        return next((c for c in _first_by_morning(candidates, now, elapsed_morning)
                     if c.wake.astimezone(UTC) > now_utc), None)

    def eligible_manual(last_owner: datetime) -> _WakeCandidate | None:
        if manual is None or manual.deadline_at.astimezone(UTC) <= now_utc:
            return None
        owner, _ = logical_day_window(manual.deadline_at)
        if owner > last_owner:
            return None
        return _WakeCandidate(owner, to_nyc(manual.deadline_at).date(),
                              manual_first_alarm(manual, config), manual.deadline_at)

    collect(today_start)
    collect(tomorrow_start)
    automatic, intent = next_automatic(), eligible_manual(tomorrow_start)
    if automatic is None and intent is None:
        _, later = logical_day_window(tomorrow_start)
        collect(later)
        automatic, intent = next_automatic(), eligible_manual(later)

    bound_manual = None
    if intent is not None and manual is not None and (
        automatic is None or intent.morning <= automatic.morning
    ):
        # A manual final can still be active after its first ring elapsed.
        # Only a live calendar departure for the same morning can displace it.
        bound_manual = manual
        effective_manual = manual.deadline_at.astimezone(UTC)
        departures = [
            (deadline.astimezone(UTC), plan) for plan in all_plans
            if to_nyc(plan.event.start).date() == intent.morning
            and (deadline := _window_deadline(plan, config)) is not None
            and now_utc < deadline.astimezone(UTC) < effective_manual
        ]
        calendar = min(departures, key=lambda item: item[0], default=None)
        selected = intent
        if calendar is not None:
            other_failure = True
            warnings.append("Manual deadline conflicts with an earlier calendar deadline" + (
                "; force selects manual" if manual.force else "; calendar selected"
            ))
            if not manual.force:
                deadline, plan = calendar
                owner, _ = logical_day_window(plan.event.start)
                selected = _WakeCandidate(owner, intent.morning, _window_start(deadline, config),
                                          deadline, plan)
    elif automatic is not None:
        selected = automatic
    else:
        if warnings:
            raise _DegradedComputationError("; ".join(dict.fromkeys(warnings)),
                                             frozenset(location_blockers) if not other_failure
                                             else frozenset())
        raise AlarmError("no future wake in three logical days")

    # Nap cap: unadvanced window start or prep minus lead, independent of waking.
    nxt = _earliest_alarm_plan(all_plans, config, after=now)
    from commutecompass.format import _sanitize_text

    is_manual = bound_manual is not None and selected.plan is None
    source: Literal["manual", "calendar", "fallback"] = (
        "manual" if is_manual else "calendar" if selected.plan is not None else "fallback"
    )
    warning = "; ".join(dict.fromkeys(warnings)) or None
    blockers = frozenset(location_blockers) if not other_failure else frozenset()
    if warning and bound_manual is None and selected.plan is None:
        # Future prep can have an elapsed first ring. Only keep the ordinary
        # fallback and nap cap if a calendar wake is still eligible without it.
        calendar_wakes = _first_by_morning(
            [c for c in candidates if c.plan is not None], now, elapsed_morning,
        )
        if not any(c.morning >= selected.morning and c.wake.astimezone(UTC) > now_utc
                   for c in calendar_wakes):
            raise _DegradedComputationError(warning, blockers)
    deadline = selected.deadline
    return WakeResult(
        wake_at=to_nyc(selected.wake),
        day=selected.owner.date(),
        source=source,
        plan=selected.plan,
        next_prep_at=nxt[1] if nxt is not None else None,
        next_event=_sanitize_text(nxt[0].event.display_title) if nxt is not None else "",
        deadline_at=to_nyc(deadline) if deadline is not None else None,
        warning=warning,
        manual_deadline_at=bound_manual.deadline_at if bound_manual else None,
        deadline_source=source if deadline is not None else None,
        manual_snoozes=bound_manual.manual_snoozes if is_manual and bound_manual else None,
        _location_blockers=blockers,
        _morning=selected.morning,
    )


def _stored_result(result: WakeResult, manual: ManualWake | None) -> dict[str, object]:
    event_start = result.plan.event.start if result.plan is not None else result._event_start_at
    return {
        "wake_at": result.wake_at.isoformat(), "day": result.day.isoformat(),
        "morning": result._morning.isoformat() if result._morning is not None else None,
        "event_start_at": event_start.isoformat() if event_start is not None else None,
        "manual_version": (manual._version if result.manual_deadline_at is not None
                           and manual is not None else None),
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


def _retained(
    config: Config, now: datetime, manual: ManualWake | None, travel_generation: str,
) -> WakeResult | None:
    from commutecompass.alarm_state import load_last_publish

    try:
        data = load_last_publish(config)
        if not data or data.get("travel_generation", "") != travel_generation:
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
        manual_version = data.get("manual_version")
        if bound is not None and (manual is None
                or not _same_instant(bound, manual.deadline_at)
                or bound.astimezone(UTC) <= now.astimezone(UTC)
                or (manual_version is not None and manual_version != manual._version)):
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
        day = date.fromisoformat(str(data["day"]))
        event_start = stamp("event_start_at")
        morning = date.fromisoformat(str(data["morning"])) if data.get("morning") else None
        anchor = event_start
        if origin == "manual":
            anchor = bound
        elif origin == "fallback":
            anchor = deadline or wake
            if deadline is not None:
                anchor = (deadline.astimezone(UTC)
                          + timedelta(minutes=config.alarm.window.prep_advance_minutes))
        elif anchor is None:
            # Legacy calendar records have no start instant. A wake or final
            # deadline can precede the event's owner; retain that label unless
            # the best available anchor itself fell on the recorded civil date.
            candidate = to_nyc(deadline or wake)
            if candidate.date() == day:
                anchor = candidate
        if anchor is not None:
            day = logical_day_window(anchor)[0].date()
        return WakeResult(wake, day, "retained",
                          next_prep_at=stamp("next_prep_at"),
                          next_event=str(data.get("next_event", "")),
                          deadline_at=deadline, manual_deadline_at=bound,
                          deadline_source=deadline_source, manual_snoozes=count,
                          _event_start_at=event_start,
                          _morning=morning or (to_nyc(anchor).date() if anchor is not None else day))
    except Exception:  # noqa: BLE001 — corrupt/unavailable state must not prevent fallback
        logger.warning("Could not read a valid retained alarm")
        return None


def _protect_earliest(current: WakeResult, retained: WakeResult, now: datetime) -> WakeResult:
    """Protect the earlier wake and nap cap independently during partial recovery."""
    # A retained calendar conflict has already beaten the manual final by
    # deadline, not by first ring (explicit snooze counts can change the lead).
    if current.source == "manual":
        winner = retained
    elif current.wake_at.astimezone(UTC) <= retained.wake_at.astimezone(UTC):
        winner = current
    else:
        winner = retained
    cap = current
    if (retained.next_prep_at is not None
            and retained.next_prep_at.astimezone(UTC) > now.astimezone(UTC)
            and (current.next_prep_at is None
                 or retained.next_prep_at.astimezone(UTC) < current.next_prep_at.astimezone(UTC))):
        cap = retained
    return replace(winner, next_prep_at=cap.next_prep_at, next_event=cap.next_event)


def compute_wake(
    config: Config, now: datetime, plans_for_day: PlansProvider,
    manual: ManualWake | None = None,
    *, travel_generation: str | None = "",
) -> WakeResult:
    """Compute, or retain the last future publication / next-day safety fallback.

    Failure never clears a valid future alarm. This function performs reads only;
    publication owns warnings and persistence of successful HA writes.
    While rearm is pending, pass ``travel_generation=None`` to ignore prior wakes.
    """
    from commutecompass.alarm_state import elapsed_early_morning, load_last_publish

    elapsed_morning = None
    try:
        prior = load_last_publish(config)
        if (travel_generation is not None and prior is not None
                and prior.get("travel_generation", "") == travel_generation):
            elapsed_morning = elapsed_early_morning(prior, now)
    except (OSError, ValueError, TypeError, sqlite3.Error):
        logger.warning("Could not read elapsed wake history")

    def prefer_retained(warning: str, blockers: frozenset[str]) -> WakeResult | None:
        if travel_generation is None:
            return None
        retained = _retained(config, now, manual, travel_generation)
        if retained is None:
            return None
        retained_morning = retained._morning or retained.day
        if retained_morning == elapsed_morning and retained.manual_deadline_at is None:
            return None
        if manual is not None and manual.deadline_at.astimezone(UTC) > now.astimezone(UTC):
            manual_morning = to_nyc(manual.deadline_at).date()
            if retained_morning > manual_morning:
                return None
            if retained_morning == manual_morning:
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
        result = _compute_wake(config, now, plans_for_day, manual, elapsed_morning=elapsed_morning)
        if result.warning and "degraded computation" in result.warning:
            retained = prefer_retained(result.warning, result._location_blockers)
            if retained is not None:
                if result.plan is None and result.next_prep_at is None:
                    return retained
                return _protect_earliest(result, retained, now)
        return result
    except Exception as exc:  # noqa: BLE001 — safety boundary for arbitrary planning failures
        warning = (str(exc) if isinstance(exc, AlarmError) else
                   f"Alarm computation failed ({type(exc).__name__})")
        blockers = exc.location_blockers if isinstance(exc, _DegradedComputationError) else frozenset()
        retained = prefer_retained(warning, blockers)
        if retained is not None:
            return retained
        today, tomorrow = logical_day_window(now)
        if (manual is not None and manual.deadline_at.astimezone(UTC) > now.astimezone(UTC)
                and logical_day_window(manual.deadline_at)[0] <= tomorrow):
            manual_day, _ = logical_day_window(manual.deadline_at)
            return WakeResult(
                manual_first_alarm(manual, config), manual_day.date(), "manual",
                deadline_at=manual.deadline_at, manual_deadline_at=manual.deadline_at,
                deadline_source="manual", manual_snoozes=manual.manual_snoozes,
                warning=warning + "; publishing usable manual deadline",
                _location_blockers=blockers,
            )
        # An early fallback used to belong to tomorrow but is now part of
        # today's planning day. On degraded reads, keep its upcoming civil
        # occurrence rather than skipping ahead by 24 hours.
        fallback_day = tomorrow
        today_wake, today_deadline = _fallback_window(today, config)
        civil_fallback = fallback_for_day(today, config.alarm.fallback_clock())
        if (civil_fallback.date() == tomorrow.date() and civil_fallback.date() != elapsed_morning
                and today_wake.astimezone(UTC) > now.astimezone(UTC)):
            fallback_day, wake, deadline = today, today_wake, today_deadline
        else:
            if fallback_for_day(fallback_day, config.alarm.fallback_clock()).date() == elapsed_morning:
                _, fallback_day = logical_day_window(fallback_day)
            wake, deadline = _fallback_window(fallback_day, config)
        return WakeResult(
            wake, fallback_day.date(), "fallback", deadline_at=deadline,
            _morning=fallback_for_day(fallback_day, config.alarm.fallback_clock()).date(),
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

    if (not result.warning or result.source not in ("fallback", "calendar")
            or result.manual_deadline_at is not None):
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
        day, _ = logical_day_window(deadline or wake)
        live = WakeResult(
            wake, day.date(), "retained", next_prep_at=next_prep,
            deadline_at=deadline, manual_snoozes=count,
            deadline_source="manual" if count is not None else None,
            manual_deadline_at=manual.deadline_at if count is not None and manual else None,
            warning=result.warning + "; retaining future live HA wake",
            _location_blockers=result._location_blockers,
        )
        if result.plan is None and result.next_prep_at is None:
            return live
        return _protect_earliest(result, live, now)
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
        _, day_end = logical_day_window(day_start)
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


def _legacy_readback_matches(
    config: Config, base_url: str, token: str, payload: Mapping[str, object],
) -> bool:
    """Corroborate a legacy publish against HA's authoritative UTC helpers.

    HTTP success alone does not prove the script committed. Compare UTC
    instants (epoch zero = cleared) and the exact paired manual policy.
    """
    from commutecompass.alarm_daemon import _helper_time, _manual_policy

    def expected(key: str) -> datetime | None:
        raw = payload.get(key, "")
        if not isinstance(raw, str) or not raw:
            return None
        return datetime.fromisoformat(raw).astimezone(UTC)

    def observed(entity: str) -> tuple[datetime | None, bool]:
        if not entity:
            return None, False
        raw = fetch_entity_state(base_url, token, entity)
        if raw is None:
            return None, False
        return _helper_time({entity: {"state": raw}}, entity)

    alarm_cfg = config.alarm
    wake = expected("wake_at")
    checks = [(alarm_cfg.wake_utc_entity, wake),
              (alarm_cfg.next_prep_utc_entity, expected("next_prep_at"))]
    if "deadline_at" in payload:
        checks.append((alarm_cfg.window.deadline_utc_entity, expected("deadline_at")))
    for entity, want in checks:
        got, known = observed(entity)
        if not known or got != want:
            logger.warning("alarm: legacy readback of %s not confirmed", entity or "<unset>")
            return False

    policy_entity = alarm_cfg.window.manual_policy_entity
    raw_policy = fetch_entity_state(base_url, token, policy_entity) if policy_entity else None
    count = payload.get("manual_snoozes", "")
    if raw_policy is None:
        ok = False
    elif count == "":
        ok = raw_policy == ""
    else:
        ok = _manual_policy(raw_policy, wake, expected("deadline_at")) == (count, True)
    if not ok:
        logger.warning("alarm: legacy readback of %s not confirmed", policy_entity or "<unset>")
    return ok


_WARNING_RETRY_SECONDS = 60
_WARNING_MAX_ATTEMPTS = 3


def _warning_outcome(result: WakeResult) -> str:
    """Compare effective HA timing, not a change from fallback to retaining it."""
    return json.dumps([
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
        previous = json.loads(row[1]) if row is not None and row[1] is not None else None
        # The previous format prefixed the logical date; don't redeliver a
        # warning merely because the cutoff relabeled the same alarm.
        if isinstance(previous, list) and len(previous) == 6:
            previous = previous[1:]
        attempts = 1
        if row is not None and previous == json.loads(outcome) and result._location_blockers <= seen:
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
    destination_state: TravelState | None = None,
    destination_manual: ManualWake | None = None,
) -> tuple[WakeResult, bool]:
    """Compute the wake and POST it to ``[alarm].publish_script``.

    Returns ``(result, pushed)``.  ``pushed`` is False on dry-run or HA
    failure.  With ``schedule_contract = "v1"`` the wake is published only
    via :func:`publish_v1` (never the legacy script), and an unconfirmed
    commit raises :class:`AlarmError` instead of returning False. Raises
    :class:`AlarmConfigError` when HA is not configured (not on dry-run), and
    :class:`AlarmTravelSuppressed` if travel state changes or is unreadable.
    While away, publication means private destination storage, not HA or delivery.
    Supplying ``destination_state`` binds a manual edit to that travel snapshot;
    omitting ``destination_manual`` on such an edit clears the destination intent.
    A successful fresh home publication can resume local wakes after travel.

    Set ``stdout_relay=False`` when stdout is not connected to a notification
    relay. Pure location warnings then do not consume a delivery attempt;
    safety logs, other warnings, and direct Telegram delivery are unaffected.
    """
    from commutecompass.ha_client import call_service
    from commutecompass.store import Store

    # Read live travel state before any dry-run database copy or fallback.
    travel = _travel_gate(config)
    _now = now or now_nyc()
    if ((destination_state is not None or destination_manual is not None)
            and (travel.zone is None or travel != destination_state)):
        raise AlarmTravelSuppressed("travel changed; manual destination wake withheld")
    if travel.zone is not None:
        from commutecompass.travel_wake import publish_destination

        return publish_destination(
            config, travel, _now, dry_run=dry_run, manual=destination_manual,
            clear=destination_state is not None and destination_manual is None,
        ), not dry_run
    if not dry_run:
        base_url, token = require_ha(config)
        v1 = config.alarm.schedule_contract == "v1"
        domain, name = split_service(
            config.alarm.publish_v1_script if v1 else config.alarm.publish_script
        )
    from commutecompass.alarm_state import bind_manual, load_manual, save_last_publish

    scratch: TemporaryDirectory[str] | None = None
    state_config = config
    prior_generation = None if travel.rearm_pending else travel.generation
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
        result = compute_wake(state_config, _now, provider, manual,
                              travel_generation=prior_generation)
    except Exception:  # noqa: BLE001 — setup errors require the same safe publication path
        def setup_failed(day: datetime) -> list[Plan]:
            raise AlarmError("Alarm provider setup failed")
        result = compute_wake(state_config, _now, setup_failed, manual,
                              travel_generation=prior_generation)
    finally:
        if scratch is not None:
            scratch.cleanup()

    if not dry_run and not travel.generation:
        result = _retain_live_on_upgrade(config, _now, result, manual)

    def rearm() -> None:
        if not travel.rearm_pending or result.source == "retained":
            return
        try:
            mark_rearmed(config, travel.generation)
        except TravelError as exc:
            raise AlarmError("wake published but local alarm could not rearm") from exc

    def record_success() -> None:
        try:
            payload = _stored_result(result, manual)
            if travel.generation:
                payload["travel_generation"] = travel.generation
            save_last_publish(config, payload, observed_at=_now)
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
    # Catch travel transitions during computation before any HA publication.
    if _travel_gate(config) != travel:
        raise AlarmTravelSuppressed(
            "travel state changed during computation; alarm publication withheld"
        )
    if config.alarm.schedule_contract == "v1":
        try:
            schedule = build_schedule(result, config, issued_at=_now)
            publish_v1(config, schedule, result.next_event)
            record_success()
            rearm()
            if store is not None:
                store.record_job_success("alarm_publish", _now)
            return result, True
        finally:
            notify_warning()
    try:
        payload = build_payload(result, window=config.alarm.window.enabled or result.source == "manual")
        ok = call_service(base_url, token, domain, name, data=payload)
        if ok and travel.rearm_pending and result.source != "retained":
            # Rearm needs proof HA committed this fresh wake, not just HTTP 2xx.
            ok = _legacy_readback_matches(config, base_url, token, payload)
        if not ok:
            logger.warning("alarm: publish to %s failed", config.alarm.publish_script)
        else:
            record_success()
            rearm()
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
) -> bool | None:
    """Return publication success, or None for invalid HA configuration; never raise."""
    try:
        if stdout_relay:
            _, pushed = publish(config, store=store, planned=planned, now=now)
        else:
            _, pushed = publish(config, store=store, planned=planned, now=now, stdout_relay=False)
        return pushed
    except AlarmConfigError:
        logger.warning("alarm publish failed: invalid HA configuration")
        return None
    except Exception as exc:  # noqa: BLE001 — alarm must never break a job
        logger.warning("alarm publish failed (%s)", type(exc).__name__)
        return False
