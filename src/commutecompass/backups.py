"""Important-calendar contingencies from a single live Directions response."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any
from uuid import uuid4

from commutecompass import routing
from commutecompass.config import Config
from commutecompass.deadlines import Reachability, assess
from commutecompass.gtfs_bridge import validate_leg
from commutecompass.gtfs_index import GtfsIndex
from commutecompass.models import Origin, Plan, Route

logger = logging.getLogger(__name__)

type Pattern = tuple[tuple[str, str], ...]


def _pattern(route: Route) -> Pattern:
    return tuple(
        ((leg.system or "").strip().casefold(), (leg.line or "").strip().casefold())
        for leg in route.legs if leg.mode == "TRANSIT"
    )


def option_buffer(plan: Plan, config: Config, route: Route) -> int:
    """Reserve the entire possible realtime pad without querying another feed.

    Weather is common to the same origin and target. Never attribute the
    primary's measured delay to another boarding, or pad a walk for trains.
    """
    minutes = config.prep.safety_buffer_minutes + plan.weather_buffer_minutes
    if config.realtime.enabled and _pattern(route):
        minutes += config.realtime.max_buffer_minutes
    return minutes


def _eligible(plan: Plan, config: Config) -> bool:
    from commutecompass.planner import get_effective_mode

    event, route = plan.event, plan.route
    location = event.location_effective or event.location_raw or ""
    return (
        config.calendar_priority(event.calendar_id) == "important"
        and any(c.enabled and c.id == event.calendar_id for c in config.calendars)
        and not event.virtual and event.location_resolved is not None
        and (event.mode_override or get_effective_mode(location, config) or "transit") == "transit"
        and route is not None and not route.approximate and not route.from_cache
        and bool(_pattern(route)) and plan.leave_at is not None
    )


def _scope(plan: Plan, origin: Origin) -> str:
    """Bind the generation and its options to the primary, occurrence and endpoints."""
    data = plan.model_dump(mode="json", include={
        "event": {"id", "calendar_id", "start", "location_raw", "location_effective",
                  "location_resolved", "mode_override"},
        "route": {"provider_route_index", "depart_at", "arrive_at", "requested_arrival", "legs"},
        "backup_generation": True, "backups": True, "leave_at": True,
        "leave_buffer_minutes": True, "weather_buffer_minutes": True,
    })
    data["origin"] = [origin.lat, origin.lon]
    return hashlib.sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()


def _parse(candidate: Any, index: int, target: datetime) -> Route | None:
    # Isolate malformed alternatives. No bridge work until after ranking.
    route = routing._parse_route(
        {"status": "OK", "routes": [candidate]}, request_time=target, enrich=False,
    )
    if route is None:
        return None
    steps = [step for leg in candidate["legs"] for step in leg["steps"]]
    if len(steps) != len(route.legs) or any(not leg["steps"] for leg in candidate["legs"]):
        return None
    pattern = _pattern(route)
    if any(not system or not line for system, line in pattern):
        return None
    for leg, step in zip(route.legs, steps, strict=True):
        if leg.mode not in ("WALKING", "TRANSIT") or leg.duration_seconds < 0:
            return None
        if leg.mode == "TRANSIT":
            details = step["transit_details"]
            if (not leg.scheduled_departure_valid
                    or routing._provider_time(details.get("arrival_time")) is None
                    or leg.depart_at.timestamp() < route.depart_at.timestamp()
                    or leg.arrive_at.timestamp() <= leg.depart_at.timestamp()
                    or leg.arrive_at.timestamp() > route.arrive_at.timestamp()):
                return None
    timing = routing.route_timing(route)
    if pattern and (timing.depart_at is None or timing.arrive_at is None):
        return None
    if not pattern:
        # A duration-only walking response is sufficient when anchored to the
        # requested target. Do not silently repair conflicting explicit times.
        first, last = candidate["legs"][0], candidate["legs"][-1]
        if (timing.duration_seconds is None or timing.duration_seconds <= 0
                or ("departure_time" in first and timing.depart_at is None)
                or ("arrival_time" in last and timing.arrive_at is None)):
            return None
    if route.arrive_at.astimezone(UTC) > target.astimezone(UTC):
        return None
    return route.model_copy(update={"provider_route_index": index, "raw_provider_payload": None})


def _validate(route: Route, candidate: Any, path: str) -> Route:
    if not _pattern(route):
        return route
    legs = list(route.legs)
    try:
        index = GtfsIndex.open(path)
        if index is None:
            return route
        with index:
            steps = (step for leg in candidate["legs"] for step in leg["steps"])
            for i, (leg, step) in enumerate(zip(legs, steps, strict=True)):
                if leg.mode == "TRANSIT":
                    try:
                        legs[i] = validate_leg(leg, step, index).leg or leg
                    except Exception:
                        logger.debug("Backup boarding validation failed", exc_info=True)
    except Exception:
        logger.debug("Backup GTFS index unavailable", exc_info=True)
        return route
    return route.model_copy(update={"legs": legs})


def _reachable(plan: Plan, config: Config, route: Route, now: datetime) -> bool:
    return assess(
        plan, now, option=route, buffer_minutes=option_buffer(plan, config, route),
    ).state is Reachability.REACHABLE


def capture_backups(plan: Plan, config: Config, origin: Origin, mode: str, now: datetime) -> Plan:
    """Prepare up to two options, without changing the winner or making requests."""
    from commutecompass.planner import arrival_target

    if plan.backups or plan.backup_generation or plan.backup_scope:
        plan = plan.model_copy(update={"backups": [], "backup_generation": None, "backup_scope": None})
    if mode != "transit" or not _eligible(plan, config):
        return plan
    winner = plan.route
    assert winner is not None
    payload = winner.raw_provider_payload or {}
    candidates = payload.get("routes")
    selected = winner.provider_route_index
    if (payload.get("status") != "OK" or not isinstance(candidates, list)
            or selected is None or not 0 <= selected < len(candidates)):
        return plan
    resolved = plan.event.location_resolved
    assert resolved is not None
    target = arrival_target(plan.event, resolved)
    if (winner.requested_arrival is not None
            and winner.requested_arrival.timestamp() != target.timestamp()):
        return plan
    primary = _pattern(winner)
    ranked: list[tuple[tuple[bool, int, float, int], Pattern, Route]] = []
    for i, candidate in enumerate(candidates):
        if i == selected:
            continue
        try:
            route = _parse(candidate, i, target)
            if route is None or not _reachable(plan, config, route, now):
                continue
            pattern = _pattern(route)
            rank = (pattern[:1] == primary[:1], len(set(primary).intersection(pattern)),
                    routing._route_score(route), i)
            ranked.append((rank, pattern, route))
        except (AttributeError, IndexError, KeyError, OSError, OverflowError, TypeError, ValueError):
            continue
    seen = {primary}
    options: list[Route] = []
    for rank, pattern, route in sorted(ranked, key=lambda item: item[0]):
        if pattern in seen:
            continue
        seen.add(pattern)
        options.append(_validate(route, candidates[rank[-1]], config.paths.gtfs_db_path))
        if len(options) == 2:
            break
    if options:
        plan = plan.model_copy(update={"backups": options, "backup_generation": uuid4().hex})
        plan.backup_scope = _scope(plan, origin)
    return plan


def viable_backups(plan: Plan, config: Config, origin: Origin, now: datetime) -> list[Route]:
    """Recheck a committed generation. Caller still checks disruption coverage."""
    if (not plan.backups or not plan.backup_generation or not _eligible(plan, config)
            or plan.backup_scope != _scope(plan, origin)):
        return []
    return [route for route in plan.backups if _reachable(plan, config, route, now)]
