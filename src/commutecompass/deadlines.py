"""Private decision states only. Never publish an option's cutoff or margin."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from enum import Enum, auto

from commutecompass.models import Plan, Route
from commutecompass.routing import route_timing


class Reachability(Enum):
    UNKNOWN = auto()
    REACHABLE = auto()
    UNSAFE = auto()
    DEPARTED = auto()


@dataclass(frozen=True, slots=True)
class Assessment:
    due: bool
    state: Reachability
    immediate: bool = False


def assess(
    plan: Plan, now: datetime, *, option: Route | None = None,
    buffer_minutes: int | None = None, fresh: bool = True,
) -> Assessment:
    """Assess one unstarted itinerary, independently of reminder eligibility.

    With no option, check the recommended route. An alternative requires its
    own buffer; neither missing evidence nor an alternative can defer leave.
    """
    if now.utcoffset() is None or plan.leave_at is None or plan.leave_at.utcoffset() is None:
        return Assessment(False, Reachability.UNKNOWN)
    instant = now.astimezone(UTC)
    due = instant >= plan.leave_at.astimezone(UTC)
    unknown = Assessment(due, Reachability.UNKNOWN)
    route = option if option is not None else plan.route
    if not fresh or route is None or route.approximate or route.from_cache:
        return unknown
    if option is None and buffer_minutes is None:
        buffer_minutes = plan.leave_buffer_minutes
    if buffer_minutes is None or buffer_minutes < 0:
        return unknown
    timing = route_timing(route)
    if timing.depart_at is None or timing.arrive_at is None:
        return unknown
    departure = timing.depart_at.astimezone(UTC)
    if departure >= timing.arrive_at.astimezone(UTC):
        return unknown
    if instant >= departure:
        return Assessment(due, Reachability.DEPARTED)
    try:
        cutoff = departure - timedelta(minutes=buffer_minutes)
    except OverflowError:
        return unknown
    if instant > cutoff:
        return Assessment(due, Reachability.UNSAFE)
    return Assessment(due, Reachability.REACHABLE, immediate=due or instant == cutoff)
