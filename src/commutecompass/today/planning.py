"""Read-only inputs to shared planner helpers; no live store or cache writes."""

import sqlite3
import unicodedata
from collections.abc import Callable, Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from commutecompass.clarification import _lookup
from commutecompass.config import Config
from commutecompass.models import Event, Origin, Plan, ResolvedLocation
from commutecompass.planner import classify_event, get_effective_mode, remote_plan, routed_plan
from commutecompass.realtime import RealtimeDelay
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


def _same_timing(saved: Plan, fresh: Plan) -> bool:
    def instant(value: datetime | None) -> datetime | None:
        return as_utc(value) if value is not None else None

    before, after = saved.event, fresh.event
    return (
        before.id == after.id and before.calendar_id == after.calendar_id
        and instant(before.start) == instant(after.start) and instant(before.end) == instant(after.end)
        and before.title == after.title and before.location_raw == after.location_raw
        and before.recurring_event_id == after.recurring_event_id
        and before.virtual == after.virtual
        and before.location_effective == after.location_effective
        and before.mode_override == after.mode_override
        and saved.error == fresh.error
        and instant(saved.leave_at) == instant(fresh.leave_at)
        and instant(saved.prep_at) == instant(fresh.prep_at)
        and (saved.route is None or not (saved.route.approximate or saved.route.from_cache))
    )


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
    # A dynamic HA location or venue might override classification (including
    # a remote label); without a verified current input we can't substitute one.
    if config.home_assistant.enabled and event.location_raw:
        return None

    def rule(candidate: Event) -> tuple[str | None] | None:
        match = _lookup(connection, candidate)
        return (match.destination,) if match is not None else None

    event = classify_event(event, config, venues, rule)
    if event.virtual:
        return remote_plan(event, config)
    # No active realtime/weather policy, live HA origin or approximate/cache
    # fallback. Match the planner's known-venue resolution; do not guess a place.
    if config.weather.enabled or config.realtime.enabled or config.home_assistant.enabled:
        return None
    resolved: ResolvedLocation | None = venues.match(event.location_effective or "")
    if resolved is None or not _physical_inputs(connection, event.location_effective or "", resolved):
        return None
    origin = Origin.model_validate(config.origin.model_dump())
    route = plan_route(
        origin, resolved, event.start,
        event.mode_override or get_effective_mode(event.location_effective or "", config) or "transit",
        config.google_maps_api_key,
    )
    if route is None or route.from_cache or route.approximate:
        return None
    return routed_plan(event, config, resolved, route, weather=WeatherBuffer(0, None),
                       realtime=RealtimeDelay(0, None), clock=clock)


def observe_timing(
    event: Event, config: Config, venues: VenueRegistry, clock: Callable[[], datetime],
) -> Timing | None:
    observed = as_utc(clock())
    db = Path(config.paths.db_path)
    with planning_snapshot(db) as connection:
        row = connection.execute("SELECT plan_json FROM plans WHERE event_id = ?", (event.id,)).fetchone()
        changed = connection.execute(
            "SELECT 1 FROM adjust_log WHERE event_id = ? AND undone = 0 LIMIT 1", (event.id,),
        ).fetchone()
        if changed is not None:
            return None
        fresh = _fresh_plan(event, config, venues, connection, clock)
        if fresh is None or fresh.prep_at is None or fresh.error is not None:
            return None
        if row is not None and not _same_timing(Plan.model_validate_json(row[0]), fresh):
            return None
        # Re-read current inputs after network planning: don't attest a newer
        # manual adjustment or clarification with an older data snapshot.
        with planning_snapshot(db) as latest:
            if row != latest.execute(
                "SELECT plan_json FROM plans WHERE event_id = ?", (event.id,),
            ).fetchone() or latest.execute(
                "SELECT 1 FROM adjust_log WHERE event_id = ? AND undone = 0 LIMIT 1", (event.id,),
            ).fetchone() is not None:
                return None
            if _lookup(connection, event) != _lookup(latest, event):
                return None
            resolved = fresh.event.location_resolved
            if resolved is not None and not _physical_inputs(
                latest, fresh.event.location_effective or "", resolved,
            ):
                return None
    prep = as_utc(fresh.prep_at)
    leave = as_utc(fresh.leave_at) if fresh.leave_at is not None else None
    start, end = as_utc(event.start), as_utc(event.end)
    if prep > start or (leave is not None and not prep <= leave <= start):
        return None
    return Timing(observed, observed + TTL, Commitment(
        commitment_id(event), start, end,
        mode="remote" if fresh.event.virtual else "in_person", prep_at=prep, leave_at=leave,
    ))
