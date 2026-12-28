"""Plan-an-event orchestrator."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Literal

from commutecompass.config import Config
from commutecompass.geocode import GeocodeResult
from commutecompass.llm import OpencodeGoClient
from commutecompass.models import Event, Origin, Plan, ResolvedLocation, Route, ZoneInfo
from commutecompass.timeutil import now_nyc
from commutecompass.venues import VenueRegistry

if TYPE_CHECKING:
    from commutecompass.realtime import RealtimeDelay
    from commutecompass.store import Store
    from commutecompass.weather import WeatherBuffer


def _matching_override(event: Event, config: Config) -> str | None:
    """Return the first configured override location matching ``event``."""
    for ov in config.location_overrides:
        if ov.calendar_id != event.calendar_id:
            continue
        if ov.title_contains is None:
            return ov.location
        if ov.title_contains.lower() in event.title.lower():
            return ov.location
    return None


def get_effective_location(
    event: Event,
    config: Config,
) -> str:
    """Apply location overrides if event matches calendar_id and title_contains."""
    override = _matching_override(event, config)
    return override if override is not None else event.location_raw or ""


def _names_known_place(
    raw: str, venues: VenueRegistry, ha_zones: dict[str, ZoneInfo] | None,
) -> bool:
    """True if ``raw`` names a configured venue or Home Assistant zone.

    Named places are explicit user configuration, so an automatic remote label
    match (e.g. a venue aliased "Online Studio") must not turn them virtual.
    """
    stripped = raw.strip()
    if not stripped:
        return False
    if ha_zones and stripped.lower() in ha_zones:
        return True
    return venues.match(stripped) is not None


def get_effective_mode(
    effective_location: str,
    config: Config,
) -> Literal["transit", "driving", "walking", "bicycling"] | None:
    """Return the forced travel mode if the location matches a mode_override.

    ``location_contains`` is matched case-insensitively as a substring against
    the (effective) location. First matching rule wins. Returns None when no
    rule matches so callers can fall back to their default.
    """
    hay = (effective_location or "").lower()
    for ov in config.mode_overrides:
        if ov.location_contains.lower() in hay:
            return ov.mode
    return None


def effective_origin(
    config: Config,
    store: Store,
    *,
    override: Origin | None = None,
) -> Origin:
    """Pick the origin to plan from.

    Precedence:
      1. explicit override (CLI --here, etc.)
      2. configured zone_origins[*] when the tracker is in that zone
      3. config.origin when the tracker is in the home zone (preserves hints)
      4. fresh HA-tracked GPS coords (no station hints)
      5. config.origin fallback
    """
    base_origin = Origin(
        address=config.origin.address,
        lat=config.origin.lat,
        lon=config.origin.lon,
        subway_station=config.origin.subway_station,
        lirr_station=config.origin.lirr_station,
    )

    if override is not None:
        return override

    if not config.home_assistant.enabled:
        return base_origin

    cl = store.get_current_location(max_age_minutes=config.home_assistant.max_age_minutes)
    if cl is None:
        return base_origin

    threshold_m = float(config.home_assistant.min_gps_accuracy_meters)
    if cl.accuracy_m is not None and threshold_m > 0 and cl.accuracy_m > threshold_m:
        return base_origin

    zone_lower = cl.zone.lower() if isinstance(cl.zone, str) else None

    if zone_lower is not None:
        for zo in config.home_assistant.zone_origins:
            if zo.zone.lower() == zone_lower:
                return Origin(
                    address=zo.address,
                    lat=zo.lat,
                    lon=zo.lon,
                    subway_station=zo.subway_station,
                    lirr_station=zo.lirr_station,
                )

        if zone_lower == config.home_assistant.home_zone.lower():
            return base_origin

    return Origin(
        address=f"{cl.lat:.6f},{cl.lon:.6f}",
        lat=cl.lat,
        lon=cl.lon,
    )


# Validated boarding identity is only meaningful for the live Directions trip
# the bridge matched. Cached and estimated routes must never carry it.
_GTFS_IDENTITY_FIELDS = (
    "gtfs_trip_id", "gtfs_route_id", "gtfs_start_date", "gtfs_start_time",
    "gtfs_boarding_stop_id", "gtfs_boarding_stop_sequence", "gtfs_direction_id",
    "gtfs_provenance",
)


def strip_gtfs_identity(route: Route) -> Route:
    """Return a copy of ``route`` whose legs carry no GTFS identity or provenance."""
    cleared = dict.fromkeys(_GTFS_IDENTITY_FIELDS)
    return route.model_copy(update={
        "legs": [leg.model_copy(update=cleared) for leg in route.legs],
    })


def classify_event(
    event: Event,
    config: Config,
    venues: VenueRegistry,
    destination_rule: Callable[[Event], tuple[str | None] | None],
    ha_zones: dict[str, ZoneInfo] | None = None,
) -> Event:
    """Resolve classification from current, caller-supplied policy and event inputs."""
    # Step 0: recover the calendar's own classification.  Stored events carry
    # it in ``calendar_virtual`` (``virtual`` there is the previous effective
    # value), so replans after a rule edit/forget start from the source state.
    calendar_virtual = (
        event.calendar_virtual if event.calendar_virtual is not None else event.virtual
    )
    override_location = _matching_override(event, config)
    previous_effective = event.location_effective
    event = event.model_copy(update={
        "calendar_virtual": calendar_virtual,
        "virtual": calendar_virtual,
        "location_overridden": override_location is not None,
        "location_effective": None,
    })

    # Step 1: decide the destination.  Precedence: configured override, then
    # the user's clarification decision, then the calendar itself.
    remote: bool
    if override_location is not None:
        raw_location = override_location
        # Baseline semantics: a configured override is an explicit physical
        # destination and is always routed, whatever its text looks like.
        remote = False
    else:
        decision = destination_rule(event)
        if decision is not None:
            if decision[0] is None:
                raw_location = event.location_raw or ""
                remote = True
            else:
                raw_location = decision[0]
                remote = False
        else:
            raw_location = event.location_raw or ""
            # Automatic remote labels never override a named venue/zone.
            remote = calendar_virtual and not _names_known_place(
                raw_location, venues, ha_zones,
            )

    # Retain the named destination without overwriting the calendar's raw value.
    update: dict[str, object] = {"location_effective": raw_location, "virtual": remote}
    # A stored resolution belongs to the previous destination; drop it when
    # the event is now remote or its destination changed so error plans
    # never display a stale place.
    if remote or raw_location != previous_effective:
        update["location_resolved"] = None
    return event.model_copy(update=update)



def remote_plan(event: Event, config: Config) -> Plan:
    """Prepare a classified remote event without inventing a departure."""
    prep_at = datetime.fromtimestamp(
        event.start.timestamp() - config.prep.virtual_prep_minutes * 60,
        tz=event.start.tzinfo,
    )
    return Plan(event=event, prep_at=prep_at)



def arrival_target(event: Event, resolved: ResolvedLocation) -> datetime:
    """Reserve only the access beyond the routed endpoint, plus spare time."""
    return datetime.fromtimestamp(
        event.start.timestamp() - resolved.timing.arrival_lead_minutes * 60, tz=event.start.tzinfo,
    )


def routed_plan(
    event: Event, config: Config, resolved: ResolvedLocation, route: Route, *,
    weather: WeatherBuffer, realtime: RealtimeDelay, clock: Callable[[], datetime],
) -> Plan:
    """Apply the planner's existing route and buffered prepare/leave timing."""
    from commutecompass.routing import route_timing

    timing = route_timing(route)
    if timing.duration_seconds is None:
        return Plan(
            event=event.model_copy(update={"location_resolved": resolved}),
            route=route,
            error="no_route",
        )
    buffer_minutes = config.prep.safety_buffer_minutes + weather.minutes + realtime.minutes
    buffer = timedelta(minutes=buffer_minutes)
    override = resolved.timing.prep_minutes
    prep = timedelta(minutes=config.prep.prep_minutes if override is None else override)

    # Transit schedules may arrive well before event.start. Working backwards
    # from the event would then miss the selected train. Cached timestamps must
    # not anchor a new alarm; their duration still supports an approximate plan.
    departure = (
        timing.depart_at
        if timing.depart_at is not None and not route.approximate
        else datetime.fromtimestamp(
            arrival_target(event, resolved).timestamp() - timing.duration_seconds,
            tz=event.start.tzinfo,
        )
    )
    # Timestamp arithmetic preserves elapsed minutes across DST transitions.
    leave_at = datetime.fromtimestamp(
        departure.timestamp() - buffer.total_seconds(), tz=departure.tzinfo,
    )
    prep_at = datetime.fromtimestamp(
        leave_at.timestamp() - prep.total_seconds(), tz=leave_at.tzinfo,
    )

    # Too-imminent guard: if leave_at is already in the past, the event was
    # added to the calendar after the user would have needed to depart.
    # Emit a structured error so the digest / chat surface can tell the user
    # rather than silently storing a Plan with past times that will never fire.
    if leave_at.timestamp() < clock().timestamp():
        return Plan(
            event=event.model_copy(update={"location_resolved": resolved}),
            route=route,
            leave_at=leave_at,
            prep_at=prep_at,
            error="too_imminent",
            depart_at=departure,
            leave_buffer_minutes=buffer_minutes,
            weather_buffer_minutes=weather.minutes,
            weather_reason=weather.reason,
            realtime_buffer_minutes=realtime.minutes,
            realtime_reason=realtime.reason,
        )

    return Plan(
        event=event.model_copy(update={"location_resolved": resolved}),
        route=route,
        leave_at=leave_at,
        prep_at=prep_at,
        depart_at=departure,
        leave_buffer_minutes=buffer_minutes,
        weather_buffer_minutes=weather.minutes,
        weather_reason=weather.reason,
        realtime_buffer_minutes=realtime.minutes,
        realtime_reason=realtime.reason,
    )


def plan_event(
    event: Event,
    config: Config,
    venues: VenueRegistry,
    store: Store,
    llm: OpencodeGoClient,
    *,
    mode_override: Literal["transit", "driving", "walking", "bicycling"] | None = None,
    origin_override: Origin | None = None,
    ha_zones: dict[str, ZoneInfo] | None = None,
) -> Plan:
    """Compute optimal departure time for an event.

    Algorithm (§6.11):
    1. Resolve location via resolver.resolve pipeline.
    2. Plan route via routing.plan_route.
    3. Subtract scheduling buffers from the route departure, or use
       arrival target - travel when there is no current route schedule.
    4. Compute prep_at  = leave_at - prep_minutes.

    Returns a Plan with route and timing, or an error Plan on failure.
    """
    from commutecompass import clarification
    from commutecompass.geocode import geocode
    from commutecompass.resolver import resolve
    from commutecompass.routing import estimate_route, plan_route, route_cache_key

    def destination_rule(normalized: Event) -> tuple[str | None] | None:
        rule = clarification.lookup(store, normalized)
        return (rule.destination,) if rule is not None else None

    event = classify_event(event, config, venues, destination_rule, ha_zones)
    if event.virtual:
        return remote_plan(event, config)
    raw_location = event.location_effective
    assert raw_location is not None

    # Determine travel mode (CLI > event > location-based config > default)
    mode: Literal["transit", "driving", "walking", "bicycling"] = (
        mode_override
        or event.mode_override
        or get_effective_mode(raw_location, config)
        or "transit"
    )

    def geocoder(addr: str) -> GeocodeResult | None:
        return geocode(addr, config.google_maps_api_key)

    resolved = resolve(
        raw_location,
        venues=venues,
        store=store,
        geocoder=geocoder,
        llm=llm,
        ha_zones=ha_zones,
    )
    if resolved is None:
        return Plan(event=event, error="location_unresolved")

    # Step 2: plan route.  A live route is cached for reuse; if live routing is
    # unavailable we fall back to the last good cached route, then to a coarse
    # distance estimate — so an API outage degrades to "approximate" rather than
    # silently producing no plan (and therefore no alarm) for the whole day.
    route_origin = effective_origin(config, store, override=origin_override)
    cache_key = route_cache_key(route_origin)
    target = arrival_target(event, resolved)

    route = plan_route(
        origin=route_origin,
        destination=resolved,
        arrival_time=target,
        mode=mode,
        api_key=config.google_maps_api_key,
        gtfs_db_path=config.paths.gtfs_db_path,
    )
    # Default and legacy durations are reusable across occurrences. Only a
    # place-adjusted request binds the cached route to a particular instant.
    requested_arrival = target if resolved.timing.arrival_lead_minutes else None
    if route is not None:
        store.cache_route(cache_key, resolved.value, mode,
                          route.model_copy(update={"requested_arrival": requested_arrival}))
    else:
        route = store.get_cached_route(cache_key, resolved.value, mode)
        if route is not None and (
            route.requested_arrival.timestamp() == requested_arrival.timestamp()
            if route.requested_arrival is not None and requested_arrival is not None
            else route.requested_arrival is requested_arrival
        ):
            route = route.model_copy(update={"approximate": True, "from_cache": True})
        else:
            route = estimate_route(route_origin, resolved, target, mode)
    if route is None:
        return Plan(event=event, error="no_route")
    if route.from_cache or route.approximate:
        route = strip_gtfs_identity(route)

    # Step 3: compute timings.  Add a weather buffer when precipitation is
    # expected around the event so the alarm fires earlier on a rainy/snowy day.
    from commutecompass.realtime import realtime_delay as _realtime_delay
    from commutecompass.weather import weather_buffer as _weather_buffer

    wx = _weather_buffer(route_origin.lat, route_origin.lon, event.start, config.weather)
    # Real-time delay on the boarding line — only ever adds buffer (leave earlier),
    # never moves the leave time later.  Fail-open: zero on any error.
    rt = _realtime_delay(route, event.start, config.realtime)

    from commutecompass.backups import capture_backups

    now = now_nyc()
    plan = routed_plan(event, config, resolved, route, weather=wx, realtime=rt, clock=lambda: now)
    return capture_backups(plan, config, route_origin, mode, now)
