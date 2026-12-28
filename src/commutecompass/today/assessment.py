"""Prepare two trusted journeys separately from the pure itinerary judgment."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from .companion_evidence import (
    BINDING,
    CompanionEvidence,
    Protection,
    VerifiedLeg,
    bind,
    instant,
    reference,
    validity,
)
from .evidence import as_utc
from .projection import _normalize

_FIELDS = BINDING | {
    "mode", "origin_id", "place_id", "earliest_start", "activity_seconds",
    "transition_seconds", "prep_seconds",
}
RouteLookup = Callable[[str, str, datetime], datetime | None]


def _seconds(value: object) -> int:
    if type(value) is not int or not 0 <= value <= 86_400:
        raise ValueError("invalid seconds")
    return value


def _upper(value: object) -> int:
    if isinstance(value, dict) and set(value) == {"min", "max"}:
        low, high = _seconds(value["min"]), _seconds(value["max"])
        if low > high:
            raise ValueError("reversed range")
        return high
    return _seconds(value)


def _sum_costs(value: object, minimum: int) -> int:
    if not isinstance(value, list) or not minimum <= len(value) <= 32:
        raise ValueError("missing costs")
    return _seconds(sum(_upper(cost) for cost in value))


@dataclass(frozen=True, slots=True)
class _Itinerary:
    origin: str
    place: str
    destination: str
    start: datetime
    deadline: datetime
    activity: int
    transitions: int
    prep: int
    work: timedelta
    buffer: int
    entry: int

    def onward_at(self, arrival: datetime) -> datetime:
        return arrival + timedelta(seconds=self.activity + self.transitions + self.prep) + self.work


def _itinerary(
    request: dict[str, object], evidence: CompanionEvidence, now: datetime,
) -> _Itinerary:
    if set(request) != _FIELDS or request["mode"] not in ("direct", "round_trip"):
        raise ValueError("invalid request")
    item = bind(request, evidence, now)
    policy = evidence.policy
    origin, place = reference(request["origin_id"]), reference(request["place_id"])
    start = max(as_utc(now), instant(request["earliest_start"]))
    if (
        policy is None or origin != policy.origin_id or item.occurrence_id != policy.occurrence_id
        or len({origin, place, item.occurrence_id}) != 3
        or item.prep_at is None or item.leave_at is None or item.mode != "in_person"
        or start >= item.start_at or not evidence.covers(start, item.end_at)
    ):
        raise ValueError("unsupported itinerary")
    # Today has no verified return legs. Attendance confirmation is not
    # evidence that the traveler reached the configured origin by this start.
    if evidence.source == "today" and any(
        prior.mode == "in_person" and as_utc(prior.end_at) <= start
        for prior in evidence.commitments
    ):
        raise ValueError("unverified return to origin")
    direct = request["mode"] == "direct"
    # Neither the direct leg nor a return to origin establishes continuity
    # through another physical stop, even with Outlook's home returns.
    continuity_end = item.start_at if direct else item.end_at
    if any(
        other.occurrence_id != item.occurrence_id and other.mode == "in_person"
        and as_utc(other.prep_at or other.start_at) < continuity_end
        and as_utc(other.end_at) > start
        for other in evidence.commitments
    ):
        raise ValueError("unverified onward travel")
    return _Itinerary(
        origin, place, item.occurrence_id if direct else origin, start,
        item.start_at if direct else item.prep_at,
        _sum_costs(request["activity_seconds"], 1), _sum_costs(request["transition_seconds"], 0),
        _upper(request["prep_seconds"]), item.leave_at - item.prep_at if direct else timedelta(),
        _seconds(policy.buffer_seconds) if direct else 0,
        _seconds(policy.entry_seconds) if direct else 0,
    )


def prepare_assessment(
    request: dict[str, object], evidence: CompanionEvidence, now: datetime, route: RouteLookup,
) -> CompanionEvidence:
    """Only the worker calls the trusted departure-time lookup, at most twice."""
    try:
        trip = _itinerary(request, evidence, now)

        def leg(origin: str, destination: str, ready: datetime) -> VerifiedLeg:
            arrival = route(origin, destination, ready)
            if arrival is None or as_utc(arrival) <= ready:
                raise ValueError("unsupported route")
            return VerifiedLeg(origin, destination, ready, as_utc(arrival))

        first = leg(trip.origin, trip.place, trip.start)
        second = leg(trip.place, trip.destination, trip.onward_at(first.arrive_at))
        return replace(evidence, legs=(first, second))
    except (ValueError, OverflowError):
        return replace(evidence, legs=())


def _arrival(leg: VerifiedLeg, origin: str, destination: str, ready: datetime) -> datetime:
    arrival = as_utc(leg.arrive_at)
    if (
        leg.origin_id != origin or leg.destination_id != destination
        or as_utc(leg.ready_at) != ready or arrival <= ready
    ):
        raise ValueError("unverified leg")
    return arrival


def _protections(evidence: CompanionEvidence, target: str, start: datetime) -> Iterator[Protection]:
    for item in evidence.commitments:
        if item.occurrence_id == target or as_utc(item.end_at) <= start:
            continue
        other = _normalize(item)
        if other.prep_at is None:
            raise ValueError("unverified protection")
        yield Protection(other.prep_at, other.end_at)
    for span in evidence.protections:
        if span.occurrence_id != target:
            yield span


def assess(
    request: dict[str, object], evidence: CompanionEvidence, now: datetime,
) -> dict[str, object]:
    """Account in UTC. Only costs, not the derived cutoff or margin, leave here."""
    unknown: dict[str, object] = {
        "status": "unknown", "grade": "unknown", "reasons": ["unverified_itinerary"],
    }
    try:
        trip = _itinerary(request, evidence, now)
        first, second = evidence.legs
        arrival = _arrival(first, trip.origin, trip.place, trip.start)
        ready = trip.onward_at(arrival)
        final = _arrival(second, trip.place, trip.destination, ready)
        finish = final + timedelta(seconds=trip.entry + trip.buffer)
        deadline = trip.deadline
        target = reference(request["occurrence_id"])
        for span in _protections(evidence, target, trip.start):
            begin, end = as_utc(span.start_at), as_utc(span.end_at)
            if begin >= end:
                return unknown
            if end > trip.start:
                deadline = min(deadline, begin)
        margin = deadline - finish
        reasons: list[str] = []
        if margin < timedelta():
            grade = "does_not_fit"
            reasons.append("protected_interval" if deadline < trip.deadline else "insufficient_time")
        elif margin < timedelta(minutes=5):
            grade = "tight"
            reasons.append("tight_warning")
        elif margin < timedelta(minutes=15):
            grade = "fits"
        else:
            grade = "comfortable"
        return {
            "status": "ok", **validity(evidence), "grade": grade, "reasons": reasons,
            "components_seconds": {
                "outbound": (arrival - trip.start).total_seconds(), "activity": trip.activity,
                "transitions": trip.transitions, "prep": trip.prep,
                "work_prep": trip.work.total_seconds(), "entry": trip.entry,
                "arrival_buffer": trip.buffer,
                "onward" if request["mode"] == "direct" else "return": (final - ready).total_seconds(),
            },
        }
    except (ValueError, OverflowError):
        return unknown
