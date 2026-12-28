"""Opt-in Today service with separate calendar/alarm and public weather workers."""

import argparse
import grp
import os
import pickle
import re
import signal
import stat
import subprocess
import sys
import tomllib
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import cache
from pathlib import Path
from threading import Event, Thread
from time import monotonic
from typing import BinaryIO
from urllib.parse import quote

import httpx

from commutecompass.config import CalendarSpec, Config, load_config
from commutecompass.http_logging import sensitive_http_logging
from commutecompass.models import Event as CalendarEvent
from commutecompass.models import ZoneInfo
from commutecompass.travel import read_travel
from commutecompass.venues import VenueRegistry

from .block_writer import BlockWriter
from .blocks import observe_blocks
from .calendar import Timing, commitment_id, observe_calendar
from .details import CollectedDetails, DetailCollector, shorten_descriptions
from .evidence import TTL, AlarmEvidence, as_utc
from .ha import observe_alarm
from .http import TodayServer
from .planning import observe_planning, observe_timing
from .projection import BlocksObservation, Commitment, SourceObservation, WakingDay, waking_day
from .schema import document_validator
from .sleep import DEFAULT_SLEEP_GOAL_MINUTES, validate_sleep_goal_minutes
from .snapshot import SnapshotContext, SnapshotStore
from .upstream import calendar_token, request_json
from .weather import WeatherPolicy, parse_weather_policy
from .weather_fetch import WeatherRefresh, write_weather_response

ZONE = "America/New_York"
COLLECT_TIMEOUT = 25.0
# Blocks are read last, within what is left of the collector's time limit. The
# margin before COLLECT_TIMEOUT covers worker startup and the handoff.
BLOCKS_TIMEOUT = 4.0
BLOCKS_CUTOFF = 18.0
REFRESH_INTERVAL = 30.0
CONTEXT_POLL_INTERVAL = 2.0
# Least time between collection starts when a new block asks for an early one.
EARLY_REFRESH_SPACING = 10.0
MAX_SOURCES = 32
_MAX_RESULT = 2_000_000


@dataclass(frozen=True, slots=True)
class Collection:
    sources: tuple[SourceObservation, ...]
    alarm: AlarmEvidence
    # The travel state this evidence was collected under. None only for
    # injected/legacy results; it then matches the initial home state only.
    context: SnapshotContext | None = None
    # Private; only for GET /v1/events. None means unavailable, not "no events".
    details: CollectedDetails | None = None
    # None means not configured or not fully read; empty means there are none.
    blocks: BlocksObservation | None = None


_LEGACY_CONTEXT = SnapshotContext(ZONE, "", traveling=False, rearm_pending=False)


def _clock() -> datetime:
    return datetime.now(UTC)


def travel_context(config: Config) -> SnapshotContext:
    """Effective Today context; raises TravelError on invalid or unreadable state."""
    state = read_travel(config)
    return SnapshotContext(
        state.zone if state.zone is not None else ZONE, state.generation,
        traveling=state.zone is not None, rearm_pending=state.rearm_pending,
    )


def _context_or_none(config: Config) -> SnapshotContext | None:
    try:
        return travel_context(config)
    except Exception:  # noqa: BLE001 - unknown mode fails closed without logging paths
        return None


def _missing(config: Config) -> tuple[SourceObservation, ...]:
    return tuple(SourceObservation(cal.id, None, None) for cal in config.calendars if cal.enabled)


def _zone_names(raw: object) -> frozenset[str] | None:
    """A missing or incomplete zone inventory cannot rule out a physical match."""
    if not isinstance(raw, list):
        return None
    names: set[str] = set()
    seen: set[str] = set()
    for row in raw:
        if not isinstance(row, dict):
            return None
        entity = row.get("entity_id")
        if not isinstance(entity, str) or not re.fullmatch(r"[a-z0-9_]+\.[a-z0-9_]+", entity):
            return None
        if not entity.startswith("zone."):
            continue
        attrs = row.get("attributes")
        if entity in seen or not isinstance(attrs, dict):
            return None
        seen.add(entity)
        name = attrs.get("friendly_name")
        if not isinstance(name, str) or not name.strip():
            return None
        try:
            zone = ZoneInfo(name=name, entity_id=entity, lat=attrs["latitude"],
                            lon=attrs["longitude"], radius_m=attrs.get("radius", 0.0))
        except (KeyError, ValueError, OverflowError):
            return None
        names.add(zone.name.strip().lower())
    return frozenset(names) if names else None


def _collect_ha(
    client: httpx.Client, config: Config,
) -> tuple[AlarmEvidence, tuple[datetime, frozenset[str]] | None]:
    observed = _clock()
    try:
        raw = request_json(client, "GET", config.home_assistant.base_url.rstrip("/") + "/api/states",
                           headers={"Authorization": f"Bearer {config.home_assistant_token}"})
    except Exception:  # noqa: BLE001 - unavailable HA does not invalidate calendar evidence
        return AlarmEvidence(), None
    try:
        alarm = observe_alarm(raw, config.alarm, _clock(), read_started_at=observed)
    except Exception:  # noqa: BLE001 - keep zone evidence independent
        alarm = AlarmEvidence()
    names = _zone_names(raw)
    return alarm, (observed, names) if names is not None else None


def collect(
    config: Config, leads: dict[str, timedelta], context: SnapshotContext | None = None,
    *, blocks_calendar_id: str | None = None,
) -> Collection:
    """Read current sources once, without initializing or mutating them.

    With a travel ``context``, only calendars are read: no HA, venues,
    planning snapshot or prep lookahead; each calendar attests a zero prep
    lead and uses event bounds as timing. A pending home rearm also skips HA
    alarm evidence.

    The blocks calendar is read last and separately in either mode. It never
    joins ``calendars``, and losing it only leaves ``blocks`` as None.
    """
    started = monotonic()
    blocks_calendar = _blocks_calendar(blocks_calendar_id, config)
    calendars = [cal for cal in config.calendars if cal.enabled]
    ids = [cal.id for cal in calendars]
    if len(ids) > MAX_SOURCES or len(ids) != len(set(ids)) or not set(leads) <= set(ids):
        raise ValueError("invalid Today source configuration")
    zone = context.timezone if context is not None else ZONE
    traveling = context is not None and context.traveling
    skip_ha = context is not None and (context.traveling or context.rearm_pending)
    day = waking_day(_clock(), zone)
    records: list[SourceObservation] = []
    details = DetailCollector()
    with httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
        # Cache failures too. Without alarms, only a remote label needing
        # disambiguation can initiate this collection's single states read.
        @cache
        def ha() -> tuple[AlarmEvidence, tuple[datetime, frozenset[str]] | None]:
            if skip_ha or not config.home_assistant.enabled or not config.home_assistant_token:
                return AlarmEvidence(), None
            return _collect_ha(client, config)

        alarm = ha()[0] if config.alarm.enabled else AlarmEvidence()
        try:
            access = calendar_token(client, Path(config.paths.oauth_token_path)) if calendars else ""
        except Exception:  # noqa: BLE001 - failed authorization cannot attest an empty calendar
            access = ""
        try:
            venues = (
                VenueRegistry.load(Path(config.paths.venues_file), config.paths.places_dir)
                if access and not traveling else None
            )
        except Exception:  # noqa: BLE001 - calendar evidence can survive missing planning configuration
            venues = None
        if not access:
            records.extend(SourceObservation(cal.id, None, None) for cal in calendars)
        elif traveling:
            records.extend(_observe_calendars(client, access, calendars, day, details))
        else:
            with observe_planning(Path(config.paths.db_path), _clock) as planning:
                if planning is not None:
                    planning = replace(planning, read_zones=lambda: ha()[1])
                for calendar in calendars:
                    records.append(observe_calendar(
                        calendar, day, leads.get(calendar.id),
                        fetch_page=_page_fetcher(client, access, calendar), clock=_clock,
                        details=details,
                        plan=lambda event: observe_timing(event, config, venues, _clock,
                                                          planning=planning)
                        if venues is not None and planning is not None else None,
                    ))
                if planning is not None and not planning.still_current():
                    # A later calendar fetch may have raced an update to an
                    # earlier occurrence. Keep calendar facts, not old timings.
                    records = [replace(
                        source, covered_day=None, commitments=tuple(
                            replace(
                                item, mode="unknown", prep_at=None, leave_at=None,
                                journey_end_at=None, return_confirmed=False,
                            )
                            for item in source.commitments
                        ),
                    ) for source in records]
    if waking_day(_clock(), zone) != day:
        # A new day needs a different query window; don't relabel previous reads.
        return Collection(
            tuple(SourceObservation(cal.id, None, None) for cal in calendars), alarm, context,
        )
    blocks = None
    # Without any calendar evidence there is no timeline to show blocks in.
    if blocks_calendar is not None and any(item.observed_at is not None for item in records):
        budget = min(BLOCKS_TIMEOUT, BLOCKS_CUTOFF - (monotonic() - started))
        blocks = _collect_blocks(access, blocks_calendar, day, budget)
    return Collection(tuple(records), alarm, context, details.finish(), blocks)


def _blocks_calendar(calendar_id: str | None, config: Config) -> CalendarSpec | None:
    """The blocks calendar, kept out of ``config.calendars`` so nothing plans it."""
    if calendar_id is None:
        return None
    key = calendar_id.casefold()
    if not key or key != key.strip() or any(cal.id.strip().casefold() == key for cal in config.calendars):
        raise ValueError("invalid Today blocks calendar")
    return CalendarSpec(id=calendar_id, name="Flexible blocks")


def _collect_blocks(
    access: str, calendar: CalendarSpec, day: WakingDay, budget: float,
) -> BlocksObservation | None:
    """Read blocks within ``budget`` seconds or give up on them alone.

    HTTP timeouts bound single operations, not a slow name lookup or a trickled
    body, so wait on a daemon thread that cannot hold up the worker's exit.
    """
    if budget <= 0:
        return None
    result: list[BlocksObservation | None] = []

    def read() -> None:
        try:
            with sensitive_http_logging(), httpx.Client(
                timeout=3.0, trust_env=False, follow_redirects=False,
            ) as client:
                result.append(observe_blocks(
                    calendar, day, fetch_page=_page_fetcher(client, access, calendar), clock=_clock,
                ))
        except Exception:  # noqa: BLE001 - optional evidence; the timeline stands without it
            return

    try:
        reader = Thread(target=read, name="today-blocks", daemon=True)
        reader.start()
        reader.join(budget)
    except RuntimeError:  # No thread available.
        return None
    return result[0] if result else None


def _page_fetcher(
    client: httpx.Client, access: str, calendar: CalendarSpec,
) -> Callable[[datetime, datetime, str | None], object]:
    calendar_id = quote(calendar.id, safe="")
    url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"

    def page(start: datetime, end: datetime, token: str | None) -> object:
        params: dict[str, str] = {
            "timeMin": start.isoformat(), "timeMax": end.isoformat(),
            "singleEvents": "true", "orderBy": "startTime", "showDeleted": "false",
            "maxResults": "100",
        }
        if token is not None:
            params["pageToken"] = token
        return request_json(client, "GET", url, params=params,
                            headers={"Authorization": f"Bearer {access}"})

    return page


def _travel_timing(observed: datetime) -> Callable[[CalendarEvent], Timing]:
    """Event-bound timing while traveling: no departure/prep lead, not attendance."""
    expires = observed + TTL

    def timing(event: CalendarEvent) -> Timing:
        start = as_utc(event.start)
        return Timing(observed, expires, Commitment(
            commitment_id(event), start, as_utc(event.end),
            # Today v1 uses mode="remote" for known timing with leave_at=None;
            # here it encodes the no-departure shape, not actual attendance.
            mode="remote", prep_at=start, leave_at=None,
        ))

    return timing


def _observe_calendars(
    client: httpx.Client, access: str, calendars: list[CalendarSpec], day: WakingDay,
    details: DetailCollector,
) -> list[SourceObservation]:
    """Calendar-only evidence while traveling: no planning, venues or prep lookahead.

    Attesting a zero prep lead keeps the query bounded to ``day`` while
    allowing complete calendars to project gaps and trailing intervals from
    event bounds (``prep_at == start_at``, ``leave_at is None``).
    """
    return [
        observe_calendar(
            calendar, day, timedelta(), fetch_page=_page_fetcher(client, access, calendar),
            plan=_travel_timing(as_utc(_clock())), clock=_clock, details=details,
        )
        for calendar in calendars
    ]


class _EvidenceReader(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> object:
        # The anonymous file is child-only; also refuse arbitrary references.
        if module in {"__main__", "commutecompass.today.service"} and name == "Collection":
            return Collection
        if (
            module == "datetime" and name in {"datetime", "timedelta", "timezone"}
            or module == "commutecompass.today.evidence" and name in {
                "AlarmEvidence", "DayAnchorObservation", "PlannedObservation", "PlaybackObservation",
                "WakeTargetObservation",
            }
            or module == "commutecompass.today.projection" and name in {
                "BlocksObservation", "Commitment", "FlexibleBlock", "SourceObservation",
                "WakingDay",
            }
            or module == "commutecompass.today.details" and name in {
                "CollectedDetails", "EventDetails", "Guest",
            }
            or module == "commutecompass.today.snapshot" and name == "SnapshotContext"
        ):
            return super().find_class(module, name)
        raise ValueError("invalid Today collector type")


def _read_worker_result(output: BinaryIO) -> Collection:
    if output.seek(0, 2) > _MAX_RESULT:
        raise ValueError("Today collector result exceeds limit")
    output.seek(0)
    result = _EvidenceReader(output).load()
    if not isinstance(result, Collection):
        raise TypeError("invalid Today collector result")
    return result


def _worker_payload(result: Collection) -> bytes:
    """Serialize for the parent; optional details may not cost the whole result."""
    payload = pickle.dumps(result)
    for limit in (500, 0):  # Descriptions are the largest and least essential part.
        if len(payload) <= _MAX_RESULT or result.details is None:
            break
        result = replace(result, details=shorten_descriptions(result.details, limit))
        payload = pickle.dumps(result)
    if len(payload) > _MAX_RESULT and result.details is not None:
        result = replace(result, details=None)
        payload = pickle.dumps(result)
    if len(payload) > _MAX_RESULT and result.blocks is not None:
        payload = pickle.dumps(replace(result, blocks=None))
    if len(payload) > _MAX_RESULT:
        raise ValueError("Today collector result exceeds limit")
    return payload


def _worker_command(*arguments: str) -> list[str]:
    launcher = os.environ.get("COMMUTECOMPASS_TODAY_EXECUTABLE")
    if launcher is not None:
        if not Path(launcher).is_absolute():
            raise ValueError("Today worker launcher must be absolute")
        return [launcher, *arguments]
    return [sys.executable, "-m", "commutecompass.today.service", *arguments]


def _refresh(args: argparse.Namespace, stopping: Event) -> Collection | None:
    deadline = monotonic() + COLLECT_TIMEOUT
    command = _worker_command("--worker", "--config", args.config)
    # Anonymous memory, not a temporary file: event details must not reach disk.
    if not hasattr(os, "memfd_create"):
        return None
    memory = os.memfd_create("commutecompass-today")
    with os.fdopen(memory, "w+b") as output, subprocess.Popen(
        command, stdout=output, stderr=subprocess.DEVNULL, start_new_session=True,
    ) as worker:
        try:
            while not stopping.is_set():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    print("Today collector timed out", file=sys.stderr)
                    break
                try:
                    code = worker.wait(timeout=min(0.2, remaining))
                except subprocess.TimeoutExpired:
                    continue
                if code != 0:
                    if not stopping.is_set():
                        print("Today collector exited unsuccessfully", file=sys.stderr)
                    return None
                return _read_worker_result(output)
        finally:
            if worker.poll() is None:
                worker.kill()
    return None


def _parse_leads(path: Path) -> tuple[dict[str, timedelta], int]:
    leads, goal, _ = _read_today_settings(path, include_weather=False)
    return leads, goal


def _today_table(path: Path) -> dict[str, object]:
    with path.open("rb") as stream:
        raw = tomllib.load(stream).get("today", {})
    if not isinstance(raw, dict) or set(raw) - {
        "blocks_calendar_id", "max_prep_lead_seconds", "sleep_goal_minutes", "weather_advice",
    }:
        raise ValueError("invalid Today configuration")
    return raw


def _read_blocks_calendar_id(path: Path) -> str | None:
    value = _today_table(path).get("blocks_calendar_id")
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ValueError("invalid Today blocks calendar")
    return value


def _read_today_settings(
    path: Path, *, include_weather: bool = True,
) -> tuple[dict[str, timedelta], int, WeatherPolicy | None]:
    raw = _today_table(path)
    goal = validate_sleep_goal_minutes(raw.get("sleep_goal_minutes", DEFAULT_SLEEP_GOAL_MINUTES))
    settings = raw.get("max_prep_lead_seconds", {})
    if not isinstance(settings, dict):
        raise TypeError("invalid Today prep-lead table")
    result: dict[str, timedelta] = {}
    for calendar, seconds in settings.items():
        if not calendar or type(seconds) is not int or seconds < 0:
            raise ValueError("invalid Today prep-lead attestation")
        result[calendar] = timedelta(seconds=seconds)
    policy = None
    if include_weather:
        try:
            policy = parse_weather_policy(raw.get("weather_advice"))
        except ValueError:
            print("Today weather advice disabled: invalid settings", file=sys.stderr)
    return result, goal, policy


class CompanionPolicy:
    """Pin the startup file; a changed or inaccessible policy requires restart."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._revoked = Event()
        self._startup = self._identity()
        if self._startup is None:
            self._revoked.set()

    def _identity(self) -> tuple[int, ...] | None:
        try:
            # Opening checks read permission; nonblocking avoids waiting on a
            # replacement FIFO. Never read or retain config contents on GET.
            fd = os.open(self._path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOCTTY)
            try:
                info = os.fstat(fd)
            finally:
                os.close(fd)
            if stat.S_ISREG(info.st_mode) and info.st_mode & 0o444:
                return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
        except OSError:
            return None
        return None

    def __call__(self) -> bool:
        if not self._revoked.is_set() and self._identity() != self._startup:
            self._revoked.set()
        return not self._revoked.is_set()


def _run(
    args: argparse.Namespace, config: Config, *, sleep_goal_minutes: int,
    weather_policy: WeatherPolicy | None = None, blocks_calendar_id: str | None = None,
) -> None:
    revision_state = getattr(args, "revision_state", None)
    store = SnapshotStore(
        _clock, validate_document=document_validator(), sleep_goal_minutes=sleep_goal_minutes,
        weather_policy=weather_policy, read_context=lambda: _context_or_none(config),
        revision_state_path=Path(revision_state) if revision_state is not None else None,
    )
    stopping = Event()

    def stop(signum: int, _frame: object) -> None:
        stopping.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    reader_gid = grp.getgrnam(args.reader_group).gr_gid if args.reader_group else None
    missing = _missing(config)
    weather: WeatherRefresh | None = None

    def start_weather() -> None:
        nonlocal weather
        if weather_policy is None or weather is not None or stopping.is_set():
            return
        try:
            candidate = WeatherRefresh(_worker_command("--weather-worker"))
            candidate.start()
        except Exception:  # noqa: BLE001 - independent optional worker startup
            print("Today weather refresh unavailable", file=sys.stderr)
        else:
            weather = candidate

    def stop_weather() -> None:
        nonlocal weather
        current, weather = weather, None
        if current is not None:
            current.close()

    block_created = Event()
    socket_path = Path(args.socket_path)
    blocks_calendar = _blocks_calendar(blocks_calendar_id, config)
    if blocks_calendar is None:
        server = TodayServer(socket_path, store, reader_gid=reader_gid)
    else:
        server = TodayServer(socket_path, store, reader_gid=reader_gid, blocks=BlockWriter(
            blocks_calendar, Path(config.paths.oauth_token_path), clock=_clock,
            created=block_created.set,
        ))

    with ExitStack() as resources:
        resources.enter_context(server)
        resources.callback(stop_weather)
        companion = None
        if getattr(args, "companion_socket", None):
            from .companion import Companion
            from .companion_server import CompanionServer

            companion = Companion(
                store, _clock, journey_context=args.journey_context, evening_hour=args.evening_hour,
                policy_current=args.companion_policy,
            )
            resources.callback(companion.close)
            resources.enter_context(CompanionServer(
                Path(args.companion_socket), companion, reader_gid=reader_gid,
            ))
            companion.start(config, args.companion_leads, blocks_calendar_id)
        while not stopping.is_set():
            started = monotonic()
            # Cleared before reading, so a block created during the read asks again.
            block_created.clear()
            # Also discards a cached snapshot from another mode or generation.
            context = store.current_context()
            try:
                if context is None:
                    raise ValueError("Today travel state unavailable")
                # The fixed NYC forecast is meaningless while traveling.
                if context.traveling:
                    stop_weather()
                else:
                    start_weather()
                result = _refresh(args, stopping)
                if stopping.is_set():
                    break
                if result is None:
                    # A failed worker says nothing about cancellations. Let both
                    # documents expire independently without issuing a revision.
                    raise ValueError("Today worker returned no observations")
                collected = result.context if result.context is not None else _LEGACY_CONTEXT
                if collected != context:
                    # Collected under another travel generation; publish only
                    # the honest loss of coverage for the current one.
                    result = Collection(missing, AlarmEvidence(), context)
                    collected = context
                forecast, hourly = (
                    weather.forecasts() if weather is not None and not context.traveling
                    else (None, None)
                )
                snapshot = store.publish(
                    context.timezone, result.sources, alarm=result.alarm,
                    weather_forecast=forecast, advice_forecast=hourly, context=collected,
                    details=result.details, blocks=result.blocks,
                )
                if companion is not None:
                    try:
                        companion.publish_today(snapshot, result.sources)
                    except Exception:  # noqa: BLE001 - independent optional evidence
                        print("Companion refresh unavailable", file=sys.stderr)
            except Exception:  # noqa: BLE001 - preserve old expiry if a publication fails
                print("Today refresh unavailable", file=sys.stderr)
            _wait_for_refresh(store, context, stopping, block_created, started)


def _wait_for_refresh(
    store: SnapshotStore, context: SnapshotContext | None, stopping: Event,
    block_created: Event, started: float,
) -> None:
    """Wait the refresh interval, or less after a travel change or a new block.

    Any number of new blocks bring one early refresh, at least
    EARLY_REFRESH_SPACING after the last collection ``started``.
    """
    deadline = monotonic() + REFRESH_INTERVAL
    while not stopping.is_set():
        if store.current_context() != context:
            return
        now = monotonic()
        if block_created.is_set() and now - started >= EARLY_REFRESH_SPACING:
            return
        remaining = deadline - now
        if remaining <= 0:
            return
        stopping.wait(min(CONTEXT_POLL_INTERVAL, remaining))


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve CommuteCompass Today v1")
    parser.add_argument("--config", default="/etc/commutecompass/config.toml")
    parser.add_argument("--socket-path", default="/run/commutecompass/today.sock")
    parser.add_argument("--reader-group")
    parser.add_argument("--companion-socket", help="separate private read-only socket path")
    parser.add_argument("--journey-context", action="store_true", help="enable passive HA evidence")
    parser.add_argument("--evening-hour", type=int, choices=range(17, 24), default=20,
                        help="preceding evening hour in New York (default: 20)")
    parser.add_argument("--revision-state", default=None)
    workers = parser.add_mutually_exclusive_group()
    workers.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    workers.add_argument("--weather-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.journey_context and not args.companion_socket:
        parser.error("--journey-context requires --companion-socket")
    if args.companion_socket and Path(args.companion_socket) == Path(args.socket_path):
        parser.error("--companion-socket must differ from --socket-path")
    try:
        if args.weather_worker:
            write_weather_response(sys.stdout.buffer)
            return 0
        path = Path(args.config)
        if args.companion_socket and not args.worker:
            args.companion_policy = CompanionPolicy(path)
        if args.worker:
            leads, sleep_goal_minutes = _parse_leads(path)
            weather_policy = None
        else:
            leads, sleep_goal_minutes, weather_policy = _read_today_settings(path)
        config = load_config(path)
        ids = [cal.id for cal in config.calendars if cal.enabled]
        if len(ids) > MAX_SOURCES or len(ids) != len(set(ids)) or not set(leads) <= set(ids):
            raise ValueError("invalid Today source configuration")
        blocks_calendar_id = _read_blocks_calendar_id(path)
        _blocks_calendar(blocks_calendar_id, config)  # Refuse a bad setting at startup too.
        if args.worker:
            # Tag evidence with the state it was collected under; the parent
            # rejects it if the travel generation changed meanwhile.
            payload = _worker_payload(collect(
                config, leads, travel_context(config), blocks_calendar_id=blocks_calendar_id,
            ))
            sys.stdout.buffer.write(payload)
        else:
            if args.companion_socket:
                args.companion_leads = leads
                if not args.companion_policy():
                    print("Companion policy unavailable until restart", file=sys.stderr)
            _run(
                args, config, sleep_goal_minutes=sleep_goal_minutes, weather_policy=weather_policy,
                blocks_calendar_id=blocks_calendar_id,
            )
    except Exception:  # noqa: BLE001 - never log provider payloads, config values or secret paths
        print("Today service unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
