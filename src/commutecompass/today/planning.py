"""Read-only inputs to shared planner helpers; no live store or cache writes."""

import sqlite3
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from commutecompass.clarification import _lookup
from commutecompass.config import Config
from commutecompass.models import Event, Origin, PlaceTiming, Plan, ResolvedLocation
from commutecompass.planner import (
    arrival_target,
    classify_event,
    get_effective_mode,
    remote_plan,
    routed_plan,
)
from commutecompass.realtime import RealtimeDelay
from commutecompass.resolver import _is_placeholder
from commutecompass.routing import plan_route
from commutecompass.venues import VenueRegistry
from commutecompass.weather import WeatherBuffer

from .calendar import Timing, commitment_id
from .evidence import TTL, as_utc
from .projection import Commitment

_DB_BYTES = 64 * 1024 * 1024  # total scratch input cap


def _stamp(path: Path) -> tuple[int, int, int, int, int] | None:
    try:
        s = path.stat()
    except FileNotFoundError:
        return None
    return s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns


@contextmanager
def planning_snapshot(path: Path) -> Iterator[sqlite3.Connection]:
    """Open only a scratch copy; SQLite must never create sidecars on the real DB.

    Copy DB and WAL, not SHM (SQLite rebuilds its private index). A changed
    identity/size/mtime/ctime across the pair invalidates the copy instead of
    using stale or torn policy. Keep credentials and scratch mode private.
    """
    wal = path.with_name(path.name + "-wal")
    inputs = (path, wal)
    stamps = [_stamp(item) for item in inputs]
    if stamps[0] is None or sum(stamp[2] for stamp in stamps if stamp) > _DB_BYTES:
        raise ValueError("planning snapshot unavailable")
    with TemporaryDirectory(prefix="commutecompass-today-") as directory:
        db = Path(directory) / "snapshot.db"
        for source, stamp, target in zip(inputs, stamps, (db, db.with_suffix(".db-wal")), strict=True):
            if stamp is None:
                continue
            remaining = stamp[2]
            with source.open("rb") as reader, target.open("xb") as writer:
                while remaining:
                    chunk = reader.read(min(remaining, 65_536))
                    if not chunk:
                        raise ValueError("truncated planning snapshot")
                    writer.write(chunk)
                    remaining -= len(chunk)
        if stamps != [_stamp(item) for item in inputs]:
            raise ValueError("planning changed during observation")
        with closing(sqlite3.connect(f"{db.as_uri()}?mode=ro", uri=True, timeout=0)) as connection:
            yield connection


@dataclass(frozen=True, slots=True)
class PlanningRead:
    connection: sqlite3.Connection
    observed_at: datetime
    still_current: Callable[[], bool]
    read_zones: Callable[[], tuple[datetime, frozenset[str]] | None] | None = None


@contextmanager
def observe_planning(path: Path, clock: Callable[[], datetime]) -> Iterator[PlanningRead | None]:
    """Share one privately copied read across calendars, failing closed on changes."""
    paths = (path, path.with_name(path.name + "-wal"))
    with ExitStack() as stack:
        try:
            observed = as_utc(clock())
            stamps = tuple(map(_stamp, paths))
            connection = stack.enter_context(planning_snapshot(path))
        except (OSError, ValueError, sqlite3.Error):
            yield None
            return

        def still_current() -> bool:
            try:
                return stamps == tuple(map(_stamp, paths))
            except OSError:
                return False

        yield PlanningRead(connection, observed, still_current)


def _classify(
    event: Event, config: Config, venues: VenueRegistry, connection: sqlite3.Connection,
) -> Event:
    def rule(candidate: Event) -> tuple[str | None] | None:
        match = _lookup(connection, candidate)
        return (match.destination,) if match is not None else None

    return classify_event(event, config, venues, rule)


def _same_occurrence(event: Event, saved: Event) -> bool:
    return (
        event.id == saved.id and event.calendar_id == saved.calendar_id
        and as_utc(event.start) == as_utc(saved.start) and as_utc(event.end) == as_utc(saved.end)
        and event.recurring_event_id == saved.recurring_event_id
        and event.location_raw == saved.location_raw
        and event.virtual == saved.calendar_virtual
        and event.mode_override == saved.mode_override
    )


def _matches_policy(
    event: Event, saved: Plan, config: Config, venues: VenueRegistry, connection: sqlite3.Connection,
) -> bool:
    current = _classify(event, config, venues, connection)
    previous_title = _classify(event.model_copy(update={"title": saved.event.title}),
                               config, venues, connection)
    for candidate in (current, previous_title):
        if (candidate.virtual, candidate.location_effective, candidate.location_overridden) != (
            saved.event.virtual, saved.event.location_effective, saved.event.location_overridden,
        ):
            return False
    raw = current.location_effective or ""
    if current.virtual:
        return saved.event.location_resolved is None
    resolved = saved.event.location_resolved
    if resolved is None or not raw or _is_placeholder(raw):
        return False
    place = venues.match_place(raw)
    # A live HA zone precedes a note of the same name, so it is not a mismatch.
    zoned = resolved.source == "ha_zone" and place is not None
    if resolved.timing != (place.timing if place is not None and not zoned else PlaceTiming()):
        return False
    venue = venues.match(raw) if not zoned else None
    if venue is not None and (venue.kind, venue.value, venue.lat, venue.lon) != (
        resolved.kind, resolved.value, resolved.lat, resolved.lon,
    ):
        return False
    if venue is None and resolved.source == "known_venues":
        return False
    if resolved.source == "ha_zone" and not config.home_assistant.enabled:
        return False
    # The resolver never consults its cache for a noted place; an old row there
    # says nothing about this destination.
    if place is None and not _physical_inputs(connection, raw, resolved):
        return False
    forced_mode = get_effective_mode(raw, config)
    if forced_mode is not None:
        route = saved.route
        return route is not None and any(leg.mode == forced_mode.upper() for leg in route.legs)
    return True


def _reminders_match(
    connection: sqlite3.Connection, event_id: str, deadlines: dict[str, datetime], observed: datetime,
) -> bool:
    rows = connection.execute(
        "SELECT kind, fire_at, fired, fired_at FROM pings "
        "WHERE event_id = ? AND kind IN ('prep', 'leave') AND retired = 0 LIMIT 3", (event_id,),
    ).fetchall()
    if len(rows) != len(deadlines):
        return False
    for kind, scheduled, fired, fired_at in rows:
        deadline = deadlines.pop(kind, None)
        if deadline is None or as_utc(datetime.fromisoformat(scheduled)) != deadline:
            return False
        if fired == 1:
            if fired_at is None or not deadline <= as_utc(datetime.fromisoformat(fired_at)) <= observed:
                return False
        elif fired != 0 or fired_at is not None:
            return False
    return not deadlines


def _physical_inputs(
    connection: sqlite3.Connection, raw: str, resolved: ResolvedLocation,
) -> bool:
    stripped = raw.strip()
    canonical = " ".join(unicodedata.normalize("NFKC", stripped).casefold().split())
    for key in {raw, stripped, canonical}:
        row = connection.execute("SELECT resolved_json FROM geocode_cache WHERE raw = ?", (key,))
        cached = row.fetchone()
        if cached is not None:
            previous = ResolvedLocation.model_validate_json(cached[0])
            if (previous.kind, previous.value) != (resolved.kind, resolved.value):
                return False  # never use an older cache in place of a fresh destination
    return True


def _fresh_plan(
    event: Event, config: Config, venues: VenueRegistry, connection: sqlite3.Connection,
    clock: Callable[[], datetime],
) -> Plan | None:
    event = _classify(event, config, venues, connection)
    if event.virtual:
        return remote_plan(event, config)
    # No active realtime/weather policy, live HA origin or approximate/cache
    # fallback. Match the planner's known-venue resolution; do not guess a place.
    if config.weather.enabled or config.realtime.enabled or config.home_assistant.enabled:
        return None
    raw = event.location_effective or ""
    resolved: ResolvedLocation | None = venues.match(raw)
    if resolved is None or (
        venues.match_place(raw) is None and not _physical_inputs(connection, raw, resolved)
    ):
        return None
    origin = Origin.model_validate(config.origin.model_dump())
    route = plan_route(
        origin, resolved, arrival_target(event, resolved),
        event.mode_override or get_effective_mode(event.location_effective or "", config) or "transit",
        config.google_maps_api_key,
    )
    if route is None or route.from_cache or route.approximate:
        return None
    return routed_plan(event, config, resolved, route, weather=WeatherBuffer(0, None),
                       realtime=RealtimeDelay(0, None), clock=clock)


def _timing(event: Event, plan: Plan, observed: datetime) -> Timing | None:
    if plan.error is not None or plan.prep_at is None:
        return None
    prep = as_utc(plan.prep_at)
    leave = as_utc(plan.leave_at) if plan.leave_at is not None else None
    start, end = as_utc(event.start), as_utc(event.end)
    if not prep <= start < end:
        return None
    journey_end: datetime | None = None
    if plan.event.virtual:
        if leave is not None or plan.route is not None:
            return None
    else:
        route = plan.route
        if route is None or route.approximate or route.from_cache or leave is None:
            return None
        if not prep <= leave <= start:
            return None
        arrive = as_utc(route.arrive_at)
        if leave < arrive <= start:
            journey_end = arrive
    return Timing(observed, observed + TTL, Commitment(
        commitment_id(event), start, end,
        mode="remote" if plan.event.virtual else "in_person",
        prep_at=prep, leave_at=leave, journey_end_at=journey_end,
    ))


def _observe_timing(
    event: Event, config: Config, venues: VenueRegistry, clock: Callable[[], datetime],
    planning: PlanningRead,
) -> Timing | None:
    connection = planning.connection
    # Only trust adjustments bound to this occurrence and corroborated by
    # both the saved plan and its reminder generation. Legacy rows lack proof.
    offset = 0
    adjusted = False
    for calendar, start, applied in connection.execute(
        "SELECT calendar_id, event_start, applied_us FROM adjust_log "
        "WHERE event_id = ? AND undone = 0", (event.id,),
    ):
        if (calendar != event.calendar_id or not isinstance(start, str)
                or as_utc(datetime.fromisoformat(start)) != as_utc(event.start)
                or not isinstance(applied, int)):
            return None
        adjusted = True
        offset += applied
    row = connection.execute(
        "SELECT plan_json, event_start FROM plans WHERE event_id = ?", (event.id,),
    ).fetchone()
    if row is not None:
        saved = Plan.model_validate_json(row[0])
        if (
            saved.manual_prep_us != offset
            or not _same_occurrence(event, saved.event)
            or as_utc(datetime.fromisoformat(row[1])) != as_utc(event.start)
        ):
            return None
        timing = _timing(event, saved, planning.observed_at)
        if timing is None or not _matches_policy(event, saved, config, venues, connection):
            return None
        prep, leave = timing.commitment.prep_at, timing.commitment.leave_at
        assert prep is not None
        deadlines = {"prep": prep}
        if leave is not None:
            deadlines["leave"] = leave
        if not _reminders_match(connection, event.id, deadlines, planning.observed_at):
            return None
        # This is a read of the current schedule, not a claim about the age or
        # live health of the underlying route. Never use plans.planned_at.
        return timing

    # Do not recompute around orphaned adjustments or reminders.
    if adjusted or connection.execute(
        "SELECT 1 FROM pings WHERE event_id = ? AND kind IN ('prep', 'leave') LIMIT 1",
        (event.id,),
    ).fetchone() is not None:
        return None
    fresh = _fresh_plan(event, config, venues, connection, clock)
    return _timing(event, fresh, planning.observed_at) if fresh is not None else None


def observe_timing(
    event: Event, config: Config, venues: VenueRegistry, clock: Callable[[], datetime], *,
    planning: PlanningRead | None = None,
) -> Timing | None:
    if planning is None:
        with observe_planning(Path(config.paths.db_path), clock) as observed:
            if observed is None:
                return None
            return observe_timing(event, config, venues, clock, planning=observed)
    if not planning.still_current():
        return None
    timing = _observe_timing(event, config, venues, clock, planning)
    # Both fresh and scheduled timings have passed classify_event's venue and
    # override checks. Only automatic remote labels still need live zone policy.
    raw = (event.location_raw or "").strip()
    if (
        timing is not None and timing.commitment.mode == "remote" and raw
        and config.home_assistant.enabled and _lookup(planning.connection, event) is None
    ):
        zones = planning.read_zones() if planning.read_zones is not None else None
        if zones is None or raw.lower() in zones[1]:
            return None
        observed_at = min(timing.observed_at, zones[0])
        timing = Timing(observed_at, min(timing.expires_at, observed_at + TTL), timing.commitment)
    return timing if planning.still_current() else None
