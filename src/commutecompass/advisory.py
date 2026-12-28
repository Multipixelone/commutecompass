"""Claim-time service advice. No routing, dispatch or schedule writes."""

from __future__ import annotations

from datetime import UTC, datetime

from commutecompass.backups import option_buffer, viable_backups
from commutecompass.config import Config
from commutecompass.deadlines import Reachability, assess
from commutecompass.format import format_service_update
from commutecompass.models import Alert, Origin, Plan, Route, TransitLeg
from commutecompass.mta import (
    AlertBatch,
    _heuristic_relevance_decision,
    _leg_matches_alert,
)


def _timed(leg: TransitLeg) -> bool:
    return (leg.depart_at.utcoffset() is not None and leg.arrive_at.utcoffset() is not None
            and leg.depart_at.astimezone(UTC) < leg.arrive_at.astimezone(UTC))


def _affected(alert: Alert, leg: TransitLeg) -> bool:
    if not leg.system or leg.system not in alert.affected_systems:
        return False
    # Match both the displayed service and the independently bridged route ID.
    if not (_leg_matches_alert(alert, leg) or (
        leg.gtfs_provenance and leg.gtfs_route_id in alert.affected_routes
    )):
        return False
    # Compare elapsed instants even across the repeated NYC hour.
    return any(
        start.astimezone(UTC) < leg.arrive_at.astimezone(UTC)
        and (end is None or leg.depart_at.astimezone(UTC) < end.astimezone(UTC))
        for start, end in alert.active_periods
    )


def _clear(route: Route, alerts: AlertBatch, fresh: set[str]) -> bool:
    if not route.legs:
        return False
    for leg in route.legs:
        if leg.mode == "WALKING":
            continue
        if (leg.mode != "TRANSIT" or leg.system not in fresh or not leg.line
                or not _timed(leg) or not leg.gtfs_provenance or not leg.gtfs_route_id
                or any(_affected(alert, leg) for alert in alerts)):
            return False
    return True


def service_advisory(
    plan: Plan, config: Config, origin: Origin, now: datetime, alert_id: str,
    alerts: AlertBatch, ttl_seconds: int, ordinary: str, *, leave_owned: bool = False,
) -> str:
    """Only advise if the committed primary is still verifiably disrupted."""
    route = plan.route
    if (route is None or plan.leave_at is None
            or config.calendar_priority(plan.event.calendar_id) != "important"
            or assess(plan, now).state is Reachability.UNKNOWN):
        return ordinary
    fresh = {
        system for system, observed in alerts.coverage.items()
        if observed.utcoffset() is not None
        and 0 <= (now.astimezone(UTC) - observed.astimezone(UTC)).total_seconds() < ttl_seconds
    }
    if not fresh or any(
        not alert.active_periods or any(
            start.utcoffset() is None or (end is not None and (
                end.utcoffset() is None or end.astimezone(UTC) <= start.astimezone(UTC)
            )) for start, end in alert.active_periods
        ) for alert in alerts if fresh.intersection(alert.affected_systems)
    ):
        return ordinary
    matches = [alert for alert in alerts if alert.id == alert_id]
    if len(matches) != 1:
        return ordinary
    cause = matches[0]
    affected = [leg for leg in route.legs if leg.mode == "TRANSIT"
                and leg.system in fresh and _timed(leg) and _affected(cause, leg)]
    lines = {leg.line.lower() for leg in affected if leg.line}
    if not affected or not _heuristic_relevance_decision(cause, lines, route):
        return ordinary
    for option in viable_backups(plan, config, origin, now):
        if not _clear(option, alerts, fresh):
            continue
        buffer = option_buffer(plan, config, option)
        check = assess(plan, now, option=option, buffer_minutes=buffer)
        if check.state is not Reachability.REACHABLE:
            continue
        # A nonurgent option must still work at the sole advertised leave time.
        if not check.immediate and assess(
            plan, plan.leave_at, option=option, buffer_minutes=buffer,
        ).state is not Reachability.REACHABLE:
            continue
        return format_service_update(
            plan, cause, route, backup=option, immediate=check.immediate, leave_owned=leave_owned,
        )
    return ordinary
