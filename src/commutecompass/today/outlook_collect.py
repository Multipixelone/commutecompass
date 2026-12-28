"""One bounded, read-only horizon refresh, run under the companion watchdog."""

import re
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta
from pathlib import Path
from time import monotonic
from uuid import uuid4

import httpx

from commutecompass.backups import _scope
from commutecompass.config import CalendarSpec, Config
from commutecompass.http_logging import sensitive_http_logging
from commutecompass.models import Event, Origin, Plan
from commutecompass.planner import get_effective_mode
from commutecompass.timeutil import NYC_TZ
from commutecompass.venues import VenueRegistry

from . import service
from .blocks import observe_blocks
from .calendar import MAX_EVENTS, Timing, commitment_id, observe_calendar
from .evidence import TTL, as_utc
from .outlook import ZONE, Outlook, Span, horizon, merge
from .outlook_routes import departure_arrival
from .planning import PlanningRead, _classify, observe_planning, observe_timing
from .projection import Commitment, WakingDay, waking_day
from .snapshot import SnapshotContext
from .upstream import calendar_token

_MAX_SECONDS = 20.0
_MAX_PAGES = 48
_MAX_PLANS = 96
_MAX_RETURNS = 32
_DAY = timedelta(days=1)


@dataclass
class _Budget:
    deadline: float
    pages: int = 0
    returns: int = 0

    def check(self) -> None:
        if monotonic() >= self.deadline:
            raise TimeoutError("outlook refresh expired")

    def fetcher(
        self, client: httpx.Client, token: str, calendar: CalendarSpec,
    ) -> Callable[[datetime, datetime, str | None], object]:
        fetch = service._page_fetcher(client, token, calendar)

        def page(start: datetime, end: datetime, cursor: str | None) -> object:
            self.check()
            self.pages += 1
            if self.pages > _MAX_PAGES:
                raise ValueError("outlook page budget exhausted")
            return fetch(start, end, cursor)

        return page


def _events(
    client: httpx.Client, token: str, calendars: list[CalendarSpec], leads: dict[str, timedelta],
    bounds: WakingDay, budget: _Budget, clock: Callable[[], datetime], expires: datetime,
) -> tuple[list[Event], datetime]:
    events: list[Event] = []
    # Attest pagination and expanded occurrences separately from planning. This
    # zero-lead marker never becomes a forecast commitment. A failed page has
    # no narrower dependency range, whereas a failed plan has known bounds.
    marker = service._travel_timing(as_utc(clock()))

    def remember(event: Event) -> Timing:
        events.append(event)
        return marker(event)

    for calendar in calendars:
        result = observe_calendar(
            calendar, bounds, leads[calendar.id], clock=clock, plan=remember,
            fetch_page=budget.fetcher(client, token, calendar),
        )
        budget.check()
        if (result.covered_day != bounds or len(events) > MAX_EVENTS
                or result.observed_at is None or result.expires_at is None
                or not as_utc(result.observed_at) <= as_utc(clock()) < as_utc(result.expires_at)
                or set(result.cancelled_ids).intersection(c.occurrence_id for c in result.commitments)):
            raise ValueError("incomplete outlook calendar")
        expires = min(expires, as_utc(result.expires_at), as_utc(result.observed_at) + TTL)
    return sorted(events, key=lambda e: as_utc(e.start)), expires


def _home_plan(config: Config, event: Event, planning: PlanningRead) -> Plan | None:
    """Fresh planning uses config.origin. Saved timings alone do not prove it."""
    row = planning.connection.execute(
        "SELECT plan_json FROM plans WHERE event_id = ?", (event.id,),
    ).fetchone()
    if row is None:
        return None
    saved = Plan.model_validate_json(row[0])
    # A saved route may have used a tracker or an explicit origin override.
    # Only an endpoint-bound generation attests the configured home origin.
    origin = Origin.model_validate(config.origin.model_dump())
    if not saved.backup_generation or saved.backup_scope != _scope(saved, origin):
        raise ValueError("unsupported outlook origin")
    return saved


def _return_home(
    client: httpx.Client, config: Config, event: Event, planning: PlanningRead,
    venues: VenueRegistry, saved: Plan | None,
) -> datetime | None:
    # observe_timing already checked the occurrence, overrides and current policy
    # against this same scratch snapshot. Use the actual routed destination.
    if saved is not None:
        effective = saved.event
        endpoint = effective.location_resolved
    else:
        effective = _classify(event, config, venues, planning.connection)
        endpoint = venues.match(effective.location_effective or "")
    if endpoint is None or endpoint.source == "cache":
        return None
    mode = effective.mode_override or get_effective_mode(effective.location_effective or "", config)
    return departure_arrival(
        client, endpoint.value, f"{config.origin.lat},{config.origin.lon}", as_utc(event.end),
        mode or "transit", config.google_maps_api_key,
    )


def _midnight(at: datetime) -> datetime:
    return datetime.combine(at.astimezone(NYC_TZ).date(), time.min, NYC_TZ)


def _sleep(at: datetime) -> Span:
    # Build both edges in civil time before moving to elapsed-time arithmetic.
    midnight = _midnight(at)
    return as_utc(midnight), as_utc(midnight.replace(hour=9))


def _early_wake(wake: datetime, unknown: list[Span]) -> None:
    _, morning = _sleep(wake)
    if wake < morning:
        # No verified replacement bedtime. Withhold the preceding evening too.
        unknown.append((wake - timedelta(hours=9), morning))


def _exceptions(
    event: Event, begins: datetime, released: datetime, unknown: list[Span],
) -> None:
    _early_wake(begins, unknown)
    midnight, morning = _sleep(released)
    # A late finish (including travel) may shift sleep past 09:00. Calendar
    # labels may remove confidence, never establish ordinary sleep or a wake.
    closing = re.search(r"\b(?:clos(?:e|ing)|overnight)\b", event.title, re.IGNORECASE)
    if begins < midnight <= released or released < morning:
        unknown.append((midnight, as_utc(_midnight(released) + _DAY)))
    elif closing:
        night = _midnight(released) + _DAY
        unknown.append((min(released, as_utc(night)), as_utc(night + _DAY)))


def _wake_lead(config: Config) -> timedelta:
    alarm = config.alarm
    if not alarm.enabled:
        return timedelta()
    window = alarm.window
    advance = window.first_alarm_lead_minutes + window.prep_advance_minutes if window.enabled else 0
    return timedelta(minutes=max(advance, alarm.wake_lead_minutes))


def _verified(
    event: Event, timing: Timing | None, now: datetime,
) -> Commitment | None:
    if timing is None or not as_utc(timing.observed_at) <= now < as_utc(timing.expires_at):
        return None
    item = timing.commitment
    start, end = as_utc(event.start), as_utc(event.end)
    if (item.occurrence_id != commitment_id(event) or item.prep_at is None
            or as_utc(item.start_at) != start or as_utc(item.end_at) != end):
        return None
    prep = as_utc(item.prep_at)
    leave = as_utc(item.leave_at) if item.leave_at is not None else None
    if item.mode == "in_person":
        if leave is None or not prep <= leave <= start:
            return None
    elif item.mode != "remote" or leave is not None or prep > start:
        return None
    return replace(item, label=None, start_at=start, end_at=end, prep_at=prep, leave_at=leave)


def _assess(
    config: Config, client: httpx.Client, events: list[Event], leads: dict[str, timedelta],
    planning: PlanningRead, venues: VenueRegistry, budget: _Budget, clock: Callable[[], datetime],
    end: datetime, protections: list[Span], unknown: list[Span], expires: datetime,
) -> tuple[tuple[Commitment, ...], datetime]:
    commitments: list[Commitment] = []
    # Events are ordered by start, not release. Keep the latest dependency
    # across nested trips; an intervening remote event never restores home.
    away_until: datetime | None = None
    for index, event in enumerate(events):
        budget.check()
        start, finish = as_utc(event.start), as_utc(event.end)
        earliest = start - leads[event.calendar_id]
        timing = None
        if index < _MAX_PLANS:
            try:
                timing = observe_timing(event, config, venues, clock, planning=planning)
            except Exception:  # noqa: BLE001 - isolate policy or route failure to this occurrence
                timing = None
        item = _verified(event, timing, as_utc(clock()))
        if item is None or timing is None or item.prep_at is None:
            begins = earliest - _wake_lead(config)
            uncertain_until = waking_day(finish, ZONE).end
            unknown.append((begins, uncertain_until))
            away_until = max(away_until or uncertain_until, uncertain_until)
            _exceptions(event, begins, finish, unknown)
            continue
        if item.prep_at < earliest:
            raise ValueError("outlook lead exceeded")
        expires = min(expires, as_utc(timing.expires_at), as_utc(timing.observed_at) + TTL)
        commitments.append(item)
        begins = item.prep_at
        if config.alarm.enabled:
            window = config.alarm.window
            if window.enabled and item.leave_at is not None:
                lead = window.first_alarm_lead_minutes + window.prep_advance_minutes
                begins = min(begins, item.leave_at - timedelta(minutes=lead))
            else:
                begins -= timedelta(minutes=config.alarm.wake_lead_minutes)
            if begins < item.prep_at < _sleep(item.prep_at)[1]:
                unknown.append((begins - timedelta(hours=9), item.prep_at))
        released = finish
        if item.mode == "in_person" and item.prep_at < end:
            budget.check()
            # A home-based leg cannot substitute for an unverified onward
            # journey. Even a valid return from that next stop would not prove
            # it was reachable. Carry uncertainty through the dependent day.
            conflict = away_until is not None and item.prep_at < away_until
            saved = None
            if not conflict:
                try:
                    saved = _home_plan(config, event, planning)
                except (TypeError, ValueError):
                    conflict = True
            home = None
            if not conflict and finish < end and budget.returns < _MAX_RETURNS:
                budget.returns += 1
                try:
                    home = _return_home(client, config, event, planning, venues, saved)
                except Exception:  # noqa: BLE001 - isolate unavailable return evidence
                    home = None
            if home is None or as_utc(home) <= finish:
                unavailable_until = waking_day(finish, ZONE).end
                unknown.append((item.prep_at if conflict else finish, unavailable_until))
            else:
                released = as_utc(home)
                protections.append((finish, released))
                unavailable_until = released
            away_until = max(away_until or unavailable_until, unavailable_until)
        _exceptions(event, begins, released, unknown)
    return tuple(commitments), expires


def collect(
    config: Config, leads: dict[str, timedelta], blocks_calendar_id: str | None,
    context: SnapshotContext, clock: Callable[[], datetime],
) -> Outlook:
    budget = _Budget(monotonic() + _MAX_SECONDS)
    observed = as_utc(clock())
    days = horizon(observed)
    expires = min(observed + TTL, days[0].end)
    if context.timezone != ZONE or context.traveling or context.rearm_pending:
        raise ValueError("unsupported outlook context")
    calendars = [c for c in config.calendars if c.enabled]
    ids = {c.id for c in calendars}
    if (not ids or len(ids) != len(calendars) or len(ids) > service.MAX_SOURCES
            or ids != set(leads) or any(lead < timedelta() for lead in leads.values())):
        raise ValueError("missing outlook calendar lead")
    blocks = service._blocks_calendar(blocks_calendar_id, config)
    protections = [_sleep(day.start) for day in days] + [_sleep(days[-1].end)]
    unknown: list[Span] = []
    # Include the preceding night and enough of the following morning to
    # detect early wake requirements whose bedtime affects day fourteen.
    bounds = WakingDay(days[0].start - _DAY, days[-1].end + timedelta(hours=9) + _wake_lead(config))
    with sensitive_http_logging(), httpx.Client(
        timeout=3.0, trust_env=False, follow_redirects=False,
    ) as client:
        token = calendar_token(client, Path(config.paths.oauth_token_path))
        events, expires = _events(client, token, calendars, leads, bounds, budget, clock, expires)
        if blocks is not None:
            block_day = WakingDay(days[0].start, days[-1].end)
            feed = observe_blocks(blocks, block_day, fetch_page=budget.fetcher(client, token, blocks),
                                  clock=clock)
            if feed is None or feed.covered_day != block_day:
                raise ValueError("incomplete outlook blocks")
            expires = min(expires, as_utc(feed.expires_at))
            protections.extend((block.start_at, block.end_at) for block in feed.blocks)
        budget.check()
        zones = None
        planned = None
        if config.home_assistant.enabled and config.home_assistant_token:
            evidence, zones = service._collect_ha(client, config)
            planned = evidence.planned
        if config.alarm.enabled:
            # Only the current selection can be affected by the live manual
            # wake policy. Never repeat that observation on subsequent nights.
            if planned is None or not (
                as_utc(planned.observed_at) <= as_utc(clock()) < as_utc(planned.expires_at)
            ):
                unknown.append((observed, _sleep(days[0].end)[1]))
            else:
                expires = min(expires, as_utc(planned.expires_at), as_utc(planned.observed_at) + TTL)
                if planned.kind == "wake" and planned.wake_at is not None:
                    _early_wake(as_utc(planned.wake_at), unknown)
        venues = VenueRegistry.load(Path(config.paths.venues_file), config.paths.places_dir)
        with observe_planning(Path(config.paths.db_path), clock) as planning:
            if planning is None:
                raise ValueError("outlook planning unavailable")
            commitments, expires = _assess(
                config, client, events, leads, replace(planning, read_zones=lambda: zones), venues,
                budget, clock, days[-1].end, protections, unknown, expires,
            )
            if not planning.still_current():
                raise ValueError("outlook planning changed")
    budget.check()
    if not observed <= as_utc(clock()) < expires:
        raise ValueError("outlook expired during collection")
    return Outlook(uuid4().hex, observed, expires, context, commitments,
                   merge(protections), merge(unknown))
