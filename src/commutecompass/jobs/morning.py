"""Morning digest job.

Sequence (§6.14):
1. Compute [start, end) window: logical day 04:00 to next-day 04:00 NYC
2. Fetch appointments and look ahead for preparation that crosses the next edge
3. For each event: plan = plan_event(...); store.upsert_plan(plan)
4. Cancel stale pings for events that no longer exist
5. For each plan with non-None leave_at: schedule prep + leave pings
   (skip fire_at < now — already past for late-morning runs)
6. Pull MTA alerts affecting today's planned routes
7. Build digest with format_digest; send via Telegram
8. Log structured summary to journal
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from commutecompass.calendar_client import AuthError, CalendarClient, calendar_occurrences
from commutecompass.clarification_delivery import observe_window
from commutecompass.config import Config
from commutecompass.format import format_digest
from commutecompass.mta import fetch_alerts
from commutecompass.notify import build_notifier
from commutecompass.planner import plan_event
from commutecompass.store import Store
from commutecompass.timeutil import logical_day_window, now_nyc
from commutecompass.venues import VenueRegistry

if TYPE_CHECKING:
    from commutecompass.llm import OpencodeGoClient

from commutecompass.models import (
    Alert,
    Event,
    Plan,
    ZoneInfo,
)

logger = logging.getLogger(__name__)


class RefreshCalendarError(RuntimeError):
    """A silent plan refresh could not obtain a complete calendar snapshot."""


def run(config: Config, *, silent: bool = False) -> None:
    """Run morning planning; in silent mode, require both queries and skip delivery."""
    _now = now_nyc()
    today_start, today_end = logical_day_window(_now)
    _, lookahead_end = logical_day_window(today_end)
    start_utc, end_utc, lookahead_utc = (at.astimezone(UTC) for at in (
        today_start, today_end, lookahead_end,
    ))

    # Snapshot both start-owner days before I/O. Later reads could mistake a
    # concurrently inserted/replaced plan for the expected generation.
    store = Store(config.paths.db_path)
    store.init_schema()
    expected_plans = {plan.event.id: plan for plan in store.plans_in_window(
        today_start, lookahead_end, include_overlaps=True,
    )}
    # Even an orphaned reminder is an existing generation, not authority to
    # replace it when the secondary range is unavailable.
    with store._connect() as conn:
        existing_reminder_ids = {row[0] for row in conn.execute(
            "SELECT DISTINCT event_id FROM pings WHERE retired = 0",
        )}

    # ── 1. Fetch today's calendar events ─────────────────────────────────────
    calendar_client = CalendarClient(
        client_secret_json=config.google_oauth_client_secret_json,
        token_path=config.paths.oauth_token_path,
        require_complete=True,
    )
    events: dict[tuple[str, str], Event] = {}
    lookahead: dict[tuple[str, str], Event] = {}
    auth_failed = False
    calendar_available = False
    lookahead_available = False
    fetched_at = now_nyc()
    try:
        batch = calendar_client.fetch_events(
            calendars=config.calendars, start=today_start, end=today_end,
        )
        events = calendar_occurrences([
            event for event in batch if event.start.astimezone(UTC) < end_utc
            and start_utc < event.end.astimezone(UTC)
        ])
        calendar_available = True
    except AuthError as exc:
        # Preserve reminders on failure and surface the required re-auth action.
        logger.error("Calendar auth failed — re-auth needed: %s", exc)
        auth_failed = True
    except Exception as exc:
        logger.error("Failed to fetch calendar events: %s", exc)
    if calendar_available:
        try:
            batch = calendar_client.fetch_events(
                calendars=config.calendars, start=today_end, end=lookahead_end,
            )
            # Compare duplicate observations before dropping ongoing appointments.
            merged = calendar_occurrences([*events.values(), *batch])
            lookahead = {key: event for key, event in merged.items() if key not in events
                         and end_utc <= event.start.astimezone(UTC) < lookahead_utc}
            lookahead_available = True
        except AuthError as exc:
            logger.error("Calendar auth failed during preparation lookahead: %s", exc)
            auth_failed = True
        except Exception as exc:
            # The two ranges jointly determine which IDs are safe to reconcile.
            logger.warning("Failed to fetch preparation lookahead: %s", exc)

    complete = calendar_available and lookahead_available
    if silent and not complete:
        failed_query = "Preparation lookahead" if calendar_available else "Current-day calendar"
        hint = " Run `commutecompass oauth` to re-authorize." if auth_failed else ""
        raise RefreshCalendarError(
            f"{failed_query} query failed; plans and reminders unchanged.{hint}"
        )

    # Storage is keyed by bare ID. A cross-calendar collision (including a
    # stored row from yet another calendar) cannot safely reconcile that ID.
    calendars_by_id: dict[str, set[str]] = {}
    for calendar_id, event_id in (*events, *lookahead):
        calendars_by_id.setdefault(event_id, set()).add(calendar_id)
        if (stored := expected_plans.get(event_id)) is not None:
            calendars_by_id[event_id].add(stored.event.calendar_id)
    ambiguous = {event_id for event_id, ids in calendars_by_id.items() if len(ids) > 1}
    if ambiguous:
        logger.warning("morning job: preserving %d ambiguous event IDs", len(ambiguous))

    logger.info("morning job: fetched %d events and %d lookahead candidates",
                len(events), len(lookahead))

    # ── 2. Plan each event ────────────────────────────────────────────────────

    # Refresh current location once so plan_event can pick it up via effective_origin.
    ha_zones: dict[str, ZoneInfo] = {}
    if config.home_assistant.enabled:
        from commutecompass.ha_client import fetch_location as _ha_fetch
        from commutecompass.ha_client import fetch_zones as _ha_fetch_zones

        try:
            loc = _ha_fetch(
                config.home_assistant.base_url,
                config.home_assistant.entity_id,
                config.home_assistant_token,
                min_accuracy_m=float(config.home_assistant.min_gps_accuracy_meters),
            )
        except Exception as exc:
            logger.warning("HA fetch raised in morning: %s", exc)
            loc = None
        if loc is not None:
            store.upsert_current_location(loc)
            logger.debug(
                "morning ha_pull: ok lat=%.5f lon=%.5f zone=%s", loc.lat, loc.lon, loc.zone
            )

        try:
            ha_zones = _ha_fetch_zones(
                config.home_assistant.base_url,
                config.home_assistant_token,
            )
            logger.debug("morning ha_zones: %d zones loaded", len(ha_zones))
        except Exception as exc:
            logger.warning("HA fetch_zones raised in morning: %s", exc)
            ha_zones = {}

    venue_registry = VenueRegistry.load(Path(config.paths.venues_file), config.paths.places_dir)

    # Lazily create LLM client only if we have events with locations
    from commutecompass.llm import OpencodeGoClient
    llm_client = OpencodeGoClient(
        endpoint=config.opencode_go.endpoint,
        token=config.opencode_go_token,
        model=config.opencode_go.model,
    )

    # Use only pre-fetch expectations, never a later observation that could
    # authorize stale calendar data to overwrite a concurrent replacement.
    plans: list[Plan] = []
    candidates = (*events.values(), *lookahead.values())
    for event in candidates:
        expected = expected_plans.get(event.id)
        if event.id in ambiguous:
            if expected is not None and expected.event.calendar_id == event.calendar_id:
                plans.append(expected)
            continue
        event_start = event.start.astimezone(UTC)
        if not complete and (
            expected is not None or event.id in existing_reminder_ids
            or not start_utc <= event_start < end_utc or event_start <= _now.astimezone(UTC)
        ):
            # A verified new primary start can add reminders. Without the full
            # lookahead we cannot replace a generation or reconcile an overlap.
            continue
        if event_start < start_utc and (
            expected is None or expected.event.start.astimezone(UTC) == event_start
        ):
            # Already under way: display it, but don't plan a new trip from
            # another day or touch an existing claim just to show the overlap.
            plans.append(expected or Plan(event=event))
            continue
        plan = _plan_event_safe(event, config, venue_registry, store, llm_client, ha_zones)
        plan.inherit_manual_prep(expected)
        if event_start >= end_utc and not _prepares_before(plan, end_utc):
            if expected is not None and _prepares_before(expected, end_utc):
                if plan.error is not None:
                    plans.append(expected)
                elif not store.reconcile_morning_plan(plan, _now, expected=expected):
                    logger.debug("Discarding stale lookahead change for %s", event.id)
            continue  # Ordinary next-day events are owned by the next run.
        inherited_prep = (expected is not None and expected.event.start.astimezone(UTC) == event_start
                          and _prepares_before(expected, start_utc))
        if not store.reconcile_morning_plan(plan, _now, expected=expected,
                                            preserve_fired=inherited_prep):
            logger.debug("Discarding stale morning plan for %s", event.id)
        plans.append(plan)
    plans.sort(key=lambda plan: (plan.event.start.astimezone(UTC), plan.event.id))

    logger.info("morning job: planned %d events", len(plans))

    # ── 3. Cancel stale pings for events that no longer exist ─────────────────
    # Only a successful appointment query can establish absence. The next day's
    # ordinary plans are not owned by this job and are left alone.
    if complete:
        if not ambiguous:
            observe_window(store, plans, today_start, today_end, fetched_at)
        for existing_plan in expected_plans.values():
            old_event = existing_plan.event
            key = (old_event.calendar_id, old_event.id)
            if old_event.id in ambiguous or key in events or key in lookahead:
                continue
            old_start = old_event.start.astimezone(UTC)
            if (old_start < end_utc and start_utc < old_event.end.astimezone(UTC)) or (
                lookahead_available and end_utc <= old_start < lookahead_utc
                and _prepares_before(existing_plan, end_utc)
            ):
                store.remove_plan_if_current(existing_plan, _now)

    # Per-kind scheduling was committed atomically with each accepted plan above.
    if silent:
        return

    # ── 5. Pull MTA alerts affecting today's routes ──────────────────────────
    all_alerts: list[Alert] = []
    try:
        all_alerts = fetch_alerts(
            subway_url=config.mta.subway_alerts_url,
            lirr_url=config.mta.lirr_alerts_url,
            bus_url=config.mta.bus_alerts_url,
        )
    except Exception as exc:
        logger.warning("Failed to fetch MTA alerts: %s", exc)

    # Filter to those affecting today's planned routes.  Reuse the llm_client
    # built above for planning rather than constructing a second identical one.
    from commutecompass.mta import select_actionable_alerts

    affecting_alerts: list[Alert] = []
    for plan in plans:
        if plan.route and plan.leave_at:
            affected = select_actionable_alerts(
                all_alerts,
                plan.route,
                at_time=plan.leave_at,
                llm=llm_client,
            )
            for alert in affected:
                if alert not in affecting_alerts:
                    affecting_alerts.append(alert)

    logger.info(
        "morning job: %d affecting alerts out of %d total",
        len(affecting_alerts),
        len(all_alerts),
    )

    # ── 6. Build and send digest ──────────────────────────────────────────────
    poll_stale = _poll_heartbeat_stale(store, config, _now)
    ops_notes = _operations_notes(
        plans, all_alerts, auth_failed=auth_failed, poll_stale=poll_stale
    )
    if ambiguous:
        ops_notes.append("Some calendar events share an ID; existing reminders were preserved")
    digest = format_digest(
        plans, affecting_alerts,
        operations_notes=ops_notes,
        calendar_available=complete,
    )
    notifier = build_notifier(config)
    sent = notifier.send(digest)
    if sent:
        logger.info("morning job: digest sent successfully")
    else:
        logger.warning("morning job: digest send failed")

    # Record morning's own heartbeat and ping the external dead-man's-switch.
    store.record_job_success("morning", _now)
    if config.monitoring.heartbeat_url:
        from commutecompass.monitoring import ping_heartbeat

        ping_heartbeat(config.monitoring.heartbeat_url)

    # ── 7. Log structured summary ────────────────────────────────────────────
    unresolved = sum(1 for p in plans if p.error == "location_unresolved")
    no_route = sum(1 for p in plans if p.error == "no_route")
    too_imminent = sum(1 for p in plans if p.error == "too_imminent")
    logger.info(
        "morning_run_summary: events=%d plans=%d unresolved=%d no_route=%d "
        "too_imminent=%d alerts=%d digest_sent=%s auth_failed=%s",
        len(events),
        len(plans),
        unresolved,
        no_route,
        too_imminent,
        len(affecting_alerts),
        sent,
        auth_failed,
    )


def _prepares_before(plan: Plan, edge: datetime) -> bool:
    return any(at is not None and at.astimezone(UTC) < edge
               for at in (plan.prep_at, plan.leave_at))


def _poll_heartbeat_stale(store: Store, config: Config, now: datetime) -> bool:
    """True if the poll loop has not completed within the staleness threshold.

    Poll runs every minute, so by morning a healthy poll heartbeat is seconds
    old.  A stale (or missing) heartbeat means the per-minute timer is dead and
    no leave/prep alarms will fire today — worth shouting about in the digest.
    """
    last = store.get_job_heartbeat("poll")
    if last is None:
        return True
    threshold = timedelta(minutes=config.monitoring.poll_staleness_minutes)
    return (now - last) > threshold


def _operations_notes(
    plans: list[Plan],
    all_alerts: list[Alert],
    *,
    auth_failed: bool = False,
    poll_stale: bool = False,
) -> list[str]:
    """Build the "Operations:" footer items for the morning digest.

    Surfaces degraded-service signals that today would only land in stderr:
    calendar auth that needs re-running, a dead poll timer, MTA feeds that went
    silent after retries, plans whose location couldn't be resolved, and plans
    that were stored with "too_imminent" / "no_route".
    """
    notes: list[str] = []

    # Calendar auth failure first — without it the whole digest is empty and the
    # user would otherwise have no idea their token lapsed.
    if auth_failed:
        notes.append("Calendar auth expired — re-run `commutecompass oauth`")

    # A dead poll timer means no alarms will fire today.
    if poll_stale:
        notes.append("Poll loop has not run recently — alarms may not fire (check the timer)")

    # Per-feed MTA failures reported by fetch_alerts (set as an attribute).
    failed_feeds: list[str] = getattr(fetch_alerts, "last_failed_systems", [])
    for system in failed_feeds:
        notes.append(f"{system} alerts unavailable — retried and gave up")

    unresolved_titles = [
        p.event.display_title for p in plans if p.error == "location_unresolved"
    ]
    if unresolved_titles:
        names = ", ".join(unresolved_titles[:3])
        more = "" if len(unresolved_titles) <= 3 else f" (+{len(unresolved_titles) - 3} more)"
        notes.append(f"Unresolved location: {names}{more}")

    too_imminent = sum(1 for p in plans if p.error == "too_imminent")
    if too_imminent:
        notes.append(
            f"{too_imminent} event(s) too imminent for a prep window"
        )

    return notes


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
            "plan_event failed for event %s (%s): %s",
            event.id,
            event.title,
            exc,
        )
        return Plan(event=event, error=f"internal_error: {exc}")
