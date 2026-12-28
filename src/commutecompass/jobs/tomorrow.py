"""Tomorrow alarm push job.

Pull-model companion to the morning digest. Runs once in the evening
(typically ~21:00 NYC via a systemd timer) and pushes the next day's
first preparation to a Home Assistant script. The Shortcut also needs early
civil-morning events that precede the next planning-day boundary.

Sequence:
1. Compute the next logical day's [start, end) window.
2. Fetch tomorrow's calendar events via calendar_client.
3. Plan each event (no DB upsert — today's stored plans are kept untouched
   so the morning job remains the source of truth for the active day).
4. Pick the earliest non-None ``prep_at`` across planned events.
5. POST it to the configured HA script. No-op when [home_assistant.tomorrow]
   is disabled or there are no planned commutes.
"""

from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from datetime import UTC, date, datetime, time
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Literal

from commutecompass.calendar_client import CalendarClient, CalendarFetchError, calendar_occurrences
from commutecompass.clarification_delivery import observe_window
from commutecompass.config import Config
from commutecompass.ha_client import push_tomorrow_alarm
from commutecompass.planner import plan_event
from commutecompass.store import Store
from commutecompass.timeutil import logical_day_window, now_nyc
from commutecompass.venues import VenueRegistry

if TYPE_CHECKING:
    from commutecompass.llm import OpencodeGoClient

from commutecompass.models import (
    Event,
    Plan,
    ZoneInfo,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TomorrowReport:
    chosen: Plan | None = None
    failure: Literal["calendar", "incomplete", "config", "push", "publish"] | None = None


def run(config: Config, *, dry_run: bool = False) -> Plan | None:
    """Return the chosen plan, independently of HA delivery success."""
    return run_report(config, dry_run=dry_run).chosen


def run_report(config: Config, *, dry_run: bool = False) -> TomorrowReport:
    """Plan tomorrow and report delivery failures; previews skip both HA writers."""
    if (config.home_assistant.tomorrow.enabled and config.alarm.enabled
            and config.alarm.schedule_contract == "v1"):
        logger.warning(
            "tomorrow: home_assistant.tomorrow sends a legacy alarm_at payload, "
            "separate from the v1 snapshot publisher; use distinct compatible HA "
            "scripts or disable the legacy tomorrow push"
        )
    now = now_nyc()
    today_start, day_start = logical_day_window(now)
    _, day_end = logical_day_window(day_start)

    if dry_run:
        with TemporaryDirectory(prefix="tomorrow-dry-run-") as root:
            return _run(preview_config(config, Path(root)), now, today_start, day_start, day_end,
                        dry_run=True)
    return _run(config, now, today_start, day_start, day_end, dry_run=False)


def _run(
    config: Config, now: datetime, today_start: datetime, day_start: datetime, day_end: datetime,
    *, dry_run: bool,
) -> TomorrowReport:
    planned: dict[date, list[Plan]] = {}
    observations: list[tuple[list[Plan], datetime, datetime, datetime]] = []

    def fetch(start: datetime, end: datetime) -> list[Plan] | None:
        fetched_at = now_nyc()
        plans = plan_window(config, start, end)
        if plans is not None and not dry_run:
            observations.append((plans, start, end, fetched_at))
        return plans

    plans = fetch(day_start, day_end)
    if plans is None:
        return TomorrowReport(failure="calendar")
    first, last = day_start.astimezone(UTC), day_end.astimezone(UTC)
    owned_plans = [p for p in plans if first <= p.event.start.astimezone(UTC) < last]
    planned[day_start.date()] = owned_plans

    # Midnight identifies the civil date requested by the Shortcut, not an
    # ownership boundary. At 22:30 the upcoming morning straddles 04:00;
    # after midnight any remaining early starts are still on that civil date.
    morning = datetime.combine(day_start.date(), time.min, day_start.tzinfo)
    early_start = max(now.astimezone(UTC), morning.astimezone(UTC))
    early: list[Plan] = []
    share = config.alarm.enabled and not dry_run
    shortcut_needs_early = (config.home_assistant.tomorrow.enabled or dry_run) and early_start < first
    if share or shortcut_needs_early:
        # The main publisher needs a complete current day. When it is disabled,
        # read only the Shortcut's outstanding early range.
        start = today_start if share else early_start.astimezone(day_start.tzinfo)
        current = fetch(start.replace(microsecond=0), day_start)
        if current is None:
            return TomorrowReport(failure="calendar")
        if share:
            planned[today_start.date()] = current
        if shortcut_needs_early:
            early = [p for p in current if early_start <= p.event.start.astimezone(UTC) < first]

    candidates = [*early, *owned_plans]
    try:
        coverage = planned.get(today_start.date(), early)
        calendar_occurrences([p.event for p in (*coverage, *owned_plans)])
    except CalendarFetchError:
        logger.warning("tomorrow job: conflicting calendar observations — retaining the alarm")
        return TomorrowReport(failure="calendar")
    if observations:
        store = Store(config.paths.db_path)
        for observation in observations:
            observe_window(store, *observation, initialize_empty=True)
    report = _push_earliest(config, candidates, now_nyc(), dry_run=dry_run)
    if config.alarm.enabled and not dry_run:
        # Safety publication is independent of legacy delivery and planning gaps.
        published = _publish_alarm_safe(config, planned, now)
        if published is None:
            return TomorrowReport(report.chosen, "config")
        if not published and report.failure != "config":
            return TomorrowReport(report.chosen, "publish")
    return report


def preview_config(config: Config, root: Path) -> Config:
    """Copy mutable planning inputs so a preview cannot write live state or tokens."""
    db = Path(config.paths.db_path)
    for suffix in ("", "-wal", "-shm"):
        source = Path(str(db) + suffix)
        if source.exists():
            shutil.copyfile(source, root / ("state.db" + suffix))
    token = Path(config.paths.oauth_token_path)
    if token.exists():
        shutil.copyfile(token, root / "oauth.json")
    paths = config.paths.model_copy(update={
        "db_path": str(root / "state.db"), "oauth_token_path": str(root / "oauth.json"),
    })
    return config.model_copy(update={"paths": paths})


def _publish_alarm_safe(config: Config, planned: dict[date, list[Plan]], now: datetime) -> bool | None:
    """Re-publish using the job's already-planned days; never raises."""
    from commutecompass.alarm import publish_safe

    # Do not force a day: an early invocation must preserve today's active wake,
    # while late-night calls must never replace tomorrow's wake with past today.
    # Tomorrow's stdout goes to the journal, not the notification relay.
    return publish_safe(config, planned=planned, now=now, stdout_relay=False)


def plan_window(
    config: Config, day_start: datetime, day_end: datetime
) -> list[Plan] | None:
    """Plan events starting in [day_start, day_end), without upserting plans.

    Returns ``None`` when the calendar fetch fails (caller must not treat that
    as "no events"), else the (possibly empty) list of plans, including
    errored ones.
    """
    events: list[Event] = []
    try:
        calendar_client = CalendarClient(
            client_secret_json=config.google_oauth_client_secret_json,
            token_path=Path(config.paths.oauth_token_path),
            require_complete=True,
        )
        events = calendar_client.fetch_events(
            calendars=config.calendars,
            start=day_start,
            end=day_end,
        )
        first, last = day_start.astimezone(UTC), day_end.astimezone(UTC)
        events = [event for event in calendar_occurrences(events).values()
                  if first <= event.start.astimezone(UTC) < last]
    except Exception as exc:
        logger.error("tomorrow job: failed to fetch calendar events (%s)", type(exc).__name__)
        return None
    logger.info("tomorrow job: fetched %d start-owned events for %s", len(events), day_start.date())

    if not events:
        return []

    store = Store(config.paths.db_path)
    store.init_schema()

    ha_zones: dict[str, ZoneInfo] = {}
    if config.home_assistant.enabled:
        from commutecompass.ha_client import fetch_zones as _ha_fetch_zones

        try:
            ha_zones = _ha_fetch_zones(
                config.home_assistant.base_url,
                config.home_assistant_token,
            )
        except Exception as exc:
            logger.warning("HA fetch_zones raised in tomorrow (%s)", type(exc).__name__)
            ha_zones = {}

    venue_registry = VenueRegistry.load(Path(config.paths.venues_file), config.paths.places_dir)

    from commutecompass.llm import OpencodeGoClient
    llm_client = OpencodeGoClient(
        endpoint=config.opencode_go.endpoint,
        token=config.opencode_go_token,
        model=config.opencode_go.model,
    )

    plans: list[Plan] = []
    for event in events:
        plan = _plan_event_safe(event, config, venue_registry, store, llm_client, ha_zones)
        plan.inherit_manual_prep(store.get_plan(event.id))
        plans.append(plan)
    return plans


def _push_earliest(
    config: Config, plans: list[Plan], now: datetime, *, dry_run: bool,
) -> TomorrowReport:
    """Pick the earliest prep_at across ``plans`` and push it to HA."""
    if not plans:
        logger.info("tomorrow job: no events tomorrow — nothing to push")
        return TomorrowReport()

    if any(p.error is not None or p.prep_at is None for p in plans):
        logger.warning("tomorrow job: incomplete planning — preserving the existing HA alarm")
        return TomorrowReport(failure="incomplete")

    earliest = _earliest_prep(plans)
    if earliest is None:
        logger.info(
            "tomorrow job: no plan-able commutes tomorrow (events=%d) — nothing to push",
            len(plans),
        )
        return TomorrowReport()

    assert earliest.prep_at is not None
    if earliest.prep_at.astimezone(UTC) <= now.astimezone(UTC):
        logger.warning("tomorrow job: earliest prep has elapsed — preserving the existing HA alarm")
        return TomorrowReport()
    logger.info(
        "tomorrow job: earliest prep_at=%s event=%s (%s)",
        earliest.prep_at.isoformat(),
        earliest.event.id,
        earliest.event.title,
    )

    if dry_run:
        logger.info("tomorrow job: dry_run — skipping HA push")
        return TomorrowReport(earliest)

    if not config.home_assistant.tomorrow.enabled:
        logger.info("tomorrow job: [home_assistant.tomorrow] disabled — skipping HA push")
        return TomorrowReport(earliest)

    script = config.home_assistant.tomorrow.script
    if not (config.home_assistant.base_url and config.home_assistant_token
            and script.count(".") == 1 and all(script.split("."))):
        logger.warning("tomorrow job: missing HA base URL, token or valid tomorrow script")
        return TomorrowReport(earliest, "config")

    try:
        ok = push_tomorrow_alarm(
            config.home_assistant.base_url,
            config.home_assistant_token,
            script,
            earliest.prep_at,
            extra_data=config.home_assistant.tomorrow.extra_data,
        )
    except Exception:
        ok = False
    if ok:
        logger.info(
            "tomorrow job: pushed alarm %s to HA via %s",
            earliest.prep_at.isoformat(),
            config.home_assistant.tomorrow.script,
        )
        return TomorrowReport(earliest)
    logger.warning("tomorrow job: HA push failed")
    return TomorrowReport(earliest, "push")


def _earliest_prep(plans: list[Plan]) -> Plan | None:
    """Return the plan with the smallest prep_at, ignoring errored/empty plans."""
    plannable = [p for p in plans if p.prep_at is not None and p.error is None]
    if not plannable:
        return None

    def _key(p: Plan) -> datetime:
        assert p.prep_at is not None  # narrowed above
        return p.prep_at.astimezone(UTC)

    return min(plannable, key=_key)


def _plan_event_safe(
    event: Event,
    config: Config,
    venue_registry: VenueRegistry,
    store: Store,
    llm_client: OpencodeGoClient,
    ha_zones: dict[str, ZoneInfo] | None = None,
) -> Plan:
    """Call plan_event with error handling, returning an error Plan on failure."""
    try:
        return plan_event(
            event,
            config=config,
            venues=venue_registry,
            store=store,
            llm=llm_client,
            ha_zones=ha_zones,
        )
    except Exception as exc:
        logger.warning(
            "tomorrow: plan_event failed for event %s (%s): %s",
            event.id,
            event.title,
            type(exc).__name__,
        )
        return Plan(event=event, error="internal_error")
