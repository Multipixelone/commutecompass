"""Poll loop job."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import UTC, timedelta
from pathlib import Path
from typing import TYPE_CHECKING

from commutecompass.clarification_delivery import deliver_one
from commutecompass.config import Config
from commutecompass.models import Alert, CurrentLocation, PingEntry, Plan, ZoneInfo
from commutecompass.timeutil import is_within_quiet_hours, logical_day_window, now_nyc

if TYPE_CHECKING:
    from datetime import datetime

    from commutecompass.llm import OpencodeGoClient
    from commutecompass.notify import Notifier
    from commutecompass.store import Store
    from commutecompass.venues import VenueRegistry

logger = logging.getLogger(__name__)

# Minimum time difference to trigger a service update (in seconds)
_REPLAN_THRESHOLD_SECONDS = 5 * 60

# Independent of HA: refresh only active plans departing within an hour (or
# overdue by at most the actionable send grace). No Directions replan here.
_REALTIME_REFRESH_HORIZON_MINUTES = 60

# How long to reuse a fetched MTA alert set inside the poll loop (in seconds).
# Only applied when the caller did not inject a fetch_alerts_fn (tests bypass).
_MTA_CACHE_TTL_SECONDS = 180

# Re-fire policy for actionable pings whose send failed transiently.  The claim
# already consumed the row; on failure we hand it back (release_ping) so the
# next poll re-attempts — but only for these kinds, only within the grace window
# of their scheduled time (a stale alarm is worse than none), and only up to the
# attempt cap so a persistently-broken notifier can never storm.
_RETRYABLE_PING_KINDS = frozenset({"prep", "leave"})
_MAX_SEND_ATTEMPTS = 5
_SEND_RETRY_GRACE_SECONDS = 15 * 60

# Module-level memo: (captured_at, (subway_url, lirr_url, bus_url), alerts).
_alerts_cache: tuple[datetime, tuple[str, str, str], list[Alert]] | None = None


def _present_at_destination(
    config: Config, plan: Plan | None, location: CurrentLocation | None, now: datetime,
) -> bool:
    """Conservative, ephemeral arrival evidence evaluated at the live poll instant."""
    from commutecompass.presence import near_destination

    if not config.home_assistant.enabled or plan is None or location is None:
        return False
    destination = plan.event.location_resolved
    return destination is not None and near_destination(config, location, now, destination)


def run(
    config: Config,
    *,
    store: Store | None = None,
    fetch_alerts_fn: Callable[..., list[Alert]] | None = None,
    alerts_affecting_route_fn: Callable[..., list[Alert]] | None = None,
    select_alerts_fn: Callable[..., list[Alert]] | None = None,
    notifier: Notifier | None = None,
    ha_alarm_notifier: Notifier | None = None,
    plan_event_fn: Callable[..., Plan] | None = None,
    now_fn: Callable[[], datetime] | None = None,
    ha_fetch_fn: Callable[..., CurrentLocation | None] | None = None,
    ha_zones_fn: Callable[..., dict[str, ZoneInfo]] | None = None,
) -> None:
    """Run the poll loop job.

    Sequence (§6.15):
    1. Honor quiet hours — suppress prep/service_update pings (leave always fires)
    2. Refresh near-departure realtime padding, then atomically claim due pings
    3. Fetch fresh MTA alerts
    4. For each new alert affecting a today-plan:
       a. Re-plan the event
        b. If route changed significantly: atomically reconcile the plan and
           actionable pings, then send service_update (discard stale results)
       c. Mark alert seen for that event

    All external dependencies are injectable for testability.

    Args:
        config: Application configuration.
        store: SQLite store (default: real Store from config).
        fetch_alerts_fn: Alert fetcher function (default: real fetch_alerts).
        alerts_affecting_route_fn: Alert matcher (default: real alerts_affecting_route).
        notifier: Telegram notifier (default: real TelegramNotifier).
        plan_event_fn: Event planner (default: real plan_event).
        now_fn: Time provider (default: real now_nyc).
    """
    # Resolve deps
    from commutecompass.advisory import service_advisory
    from commutecompass.llm import OpencodeGoClient
    from commutecompass.mta import AlertBatch
    from commutecompass.mta import alerts_affecting_route as _affecting
    from commutecompass.mta import fetch_alerts as _fetch
    from commutecompass.mta import select_actionable_alerts as _select_actionable
    from commutecompass.notify import build_ha_alarm_notifier, build_notifier
    from commutecompass.planner import plan_event as _plan_event
    from commutecompass.store import Store

    _store: Store = store or Store(config.paths.db_path)
    _use_alerts_cache = fetch_alerts_fn is None
    _fetch_alerts: Callable[..., list[Alert]] = fetch_alerts_fn or _fetch
    _alerts_affecting: Callable[..., list[Alert]] = alerts_affecting_route_fn or _affecting
    _select_alerts: Callable[..., list[Alert]]
    if select_alerts_fn is not None:
        _select_alerts = select_alerts_fn
    elif alerts_affecting_route_fn is not None:
        # Backward-compatible test injection path.
        _select_alerts = lambda alerts, route, at_time, llm=None: _alerts_affecting(
            alerts, route, at_time
        )
    else:
        _select_alerts = _select_actionable
    _notifier: Notifier = notifier or build_notifier(config)
    # Additive alarm channel — optional; None when not configured.  Caller may
    # also inject one (tests do).  We do not fall back to build_ha_alarm_notifier
    # when ha_alarm_notifier is explicitly None *and* the test path supplied
    # other overrides, so a None test value stays None.
    _ha_alarm: Notifier | None = (
        ha_alarm_notifier if ha_alarm_notifier is not None else build_ha_alarm_notifier(config)
    )
    _ha_alarm_kinds: set[str] = set(config.home_assistant.alarm.kinds)
    _plan_event_fn: Callable[..., Plan] = plan_event_fn or _plan_event
    _now_fn: Callable[[], datetime] = now_fn or now_nyc
    if ha_fetch_fn is None:
        from commutecompass.ha_client import fetch_location as _ha_fetch
        _ha_fetch_fn: Callable[..., CurrentLocation | None] = _ha_fetch
    else:
        _ha_fetch_fn = ha_fetch_fn
    if ha_zones_fn is None:
        from commutecompass.ha_client import fetch_zones as _ha_fetch_zones
        _ha_zones_fn: Callable[..., dict[str, ZoneInfo]] = _ha_fetch_zones
    else:
        _ha_zones_fn = ha_zones_fn
    llm_client: OpencodeGoClient | None = None
    if select_alerts_fn is None and alerts_affecting_route_fn is None:
        llm_client = OpencodeGoClient(
            endpoint=config.opencode_go.endpoint,
            token=config.opencode_go_token,
            model=config.opencode_go.model,
        )

    replan_registry: VenueRegistry | None = None

    def replan_venues() -> VenueRegistry | None:
        """Current place notes and venues, read at most once per poll.

        Without notes the resolver's cache already holds planned destinations.
        Call inside the per-event error handling: this must not stop reminders.
        """
        nonlocal replan_registry
        if replan_registry is None and config.paths.places_dir:
            from commutecompass.venues import VenueRegistry

            replan_registry = VenueRegistry.load(
                Path(config.paths.venues_file), config.paths.places_dir,
            )
        return replan_registry

    # Pin membership before I/O crosses the cutoff. Due/expiry checks still
    # use the live clock and are not confined to one planning day.
    day_start, day_end = logical_day_window(_now_fn())

    def planning_day_plans() -> list[Plan]:
        return _store.plans_in_window(day_start, day_end, include_overlaps=True)

    # ── Phase 0: refresh current location & zones from Home Assistant ─────────
    ha_zones: dict[str, ZoneInfo] = {}
    if config.home_assistant.enabled:
        try:
            loc = _ha_fetch_fn(
                config.home_assistant.base_url,
                config.home_assistant.entity_id,
                config.home_assistant_token,
                min_accuracy_m=float(config.home_assistant.min_gps_accuracy_meters),
            )
        except Exception as exc:
            logger.warning("HA fetch raised: %s", exc)
            loc = None
        if loc is not None:
            _store.upsert_current_location(loc)
            logger.debug(
                "ha_pull: ok lat=%.5f lon=%.5f zone=%s acc=%s",
                loc.lat,
                loc.lon,
                loc.zone,
                loc.accuracy_m,
            )

        try:
            ha_zones = _ha_zones_fn(
                config.home_assistant.base_url,
                config.home_assistant_token,
            )
        except Exception as exc:
            logger.warning("HA fetch_zones raised: %s", exc)
            ha_zones = {}

    # ── Phase 1: quiet-hours check ─────────────────────────────────────────────
    now = _now_fn()
    quiet_start = config.scheduling.quiet_hours_start
    quiet_end = config.scheduling.quiet_hours_end
    def quiet_at(at: datetime) -> bool:
        return (
            quiet_start is not None
            and quiet_end is not None
            and is_within_quiet_hours(at, quiet_start, quiet_end)
        )

    # Refresh persisted routes BEFORE dispatch: newly urgent alarms fire this
    # cycle. Unknown/unmatched/smaller observations retain existing padding.
    if config.realtime.enabled:
        from commutecompass.realtime import realtime_delay

        for plan in _store.realtime_refresh_plans(
            now, horizon_minutes=_REALTIME_REFRESH_HORIZON_MINUTES,
            grace_seconds=_SEND_RETRY_GRACE_SECONDS,
        ):
            if plan.route is None or plan.error is not None:
                continue
            # The selection window is a prefetch snapshot; producer freshness
            # uses a live clock, independently of scheduled route departures.
            observation = realtime_delay(
                plan.route, now, config.realtime, clock=_now_fn,
            )
            now = _now_fn()
            if observation.status != "observed" or observation.minutes <= plan.realtime_buffer_minutes:
                continue
            try:
                _store.increase_realtime_buffer(plan, observation.minutes, observation.reason, now)
            except Exception as exc:
                logger.warning("Realtime refresh persistence failed for %s: %s", plan.event.id, exc)

    # ── Phase 2: fire due pings ───────────────────────────────────────────────
    # Atomic claim-then-send: every ping we try to send is first claimed in a
    # transaction returning its current payload, so concurrent refreshes cannot
    # leave us sending a stale pending snapshot. Failures use bounded retries.
    attempted_ids: set[str] = set()

    def dispatch_due() -> None:
        now = _now_fn()
        due_pings = _store.pending_pings(before=now)
        for candidate in due_pings:
            if candidate.id in attempted_ids:
                continue
            now = _now_fn()
            claim_plan: Plan | None = None

            def defer_if_present(
                plan: Plan | None, location: CurrentLocation | None, at: datetime = now,
            ) -> bool:
                nonlocal claim_plan
                claim_plan = plan
                # Expired alarms are consumed, not indefinitely deferred at the venue.
                if plan is not None and at.astimezone(UTC) >= plan.event.start.astimezone(UTC):
                    return False
                return _present_at_destination(config, plan, location, at)

            # Read current payload, plan and fix under the claim lock, not from the
            # pending snapshot. Presence never consumes a row or counts as a retry.
            ping = _store.claim_ping_entry(
                candidate.id, now, leave_only=quiet_at(now), due_only=True,
                defer_if=defer_if_present, suppress_obsolete_prep=True,
            )
            if ping is None:
                logger.debug("Ping %s already claimed or suppressed", candidate.id)
                continue
            attempted_ids.add(ping.id)
            if (ping.kind in _RETRYABLE_PING_KINDS and claim_plan is not None
                    and now.astimezone(UTC) >= claim_plan.event.start.astimezone(UTC)):
                logger.info("Discarding expired %s ping %s", ping.kind, ping.id)
                continue

            # Honor `commutecompass mute <event>` / `mute --today`. The mute
            # ledger is forward-looking only; a row already fired stays fired.
            # We claim the ping anyway so the user's intent is recorded (it
            # doesn't re-fire on the next poll); the send is just skipped.
            if _store.is_muted(ping.event_id, at=now):
                logger.info(
                    "Muted event %s — skipping %s ping %s",
                    ping.event_id,
                    ping.kind,
                    ping.id,
                )
                continue

            try:
                sent_ok = _notifier.send(ping.message)
            except Exception as exc:
                # Do not log exception text: a notifier may embed message content.
                logger.warning("Notifier raised %s for ping %s", type(exc).__name__, ping.id)
                sent_ok = False
            now = _now_fn()
            if sent_ok:
                logger.info("Fired ping %s (%s)", ping.id, ping.kind)
            else:
                # The claim already set fired=1.  For actionable pings still within
                # their grace window and under the attempt cap, hand the row back so
                # the next poll retries; otherwise leave it fired (give up) so a
                # broken notifier can't storm or deliver a stale alarm.
                attempt = ping.send_attempts + 1
                within_grace = (
                    now.astimezone(UTC) - ping.fire_at.astimezone(UTC)
                ).total_seconds() <= _SEND_RETRY_GRACE_SECONDS
                retryable = (
                    ping.kind in _RETRYABLE_PING_KINDS
                    and attempt < _MAX_SEND_ATTEMPTS
                    and within_grace
                )
                if retryable and _store.release_ping(ping.id):
                    logger.warning(
                        "Send failed for %s ping %s (attempt %d/%d) — released for retry",
                        ping.kind,
                        ping.id,
                        attempt,
                        _MAX_SEND_ATTEMPTS,
                    )
                else:
                    logger.warning(
                        "Send failed for claimed ping %s (%s) after %d attempt(s) — giving up",
                        ping.id,
                        ping.kind,
                        attempt,
                    )

            # Additive HA alarm: fire only AFTER primary success. An HA outage cannot
            # un-fire the ping or cause repeat sends.
            if (
                sent_ok
                and _ha_alarm is not None
                and ping.kind in _ha_alarm_kinds
                and not _ha_alarm.send(ping.message)
            ):
                logger.warning(
                    "HA alarm send failed for ping %s (%s)", ping.id, ping.kind
                )

    dispatch_due()

    attempted_alerts: set[tuple[str, str, str]] = set()
    attempted_processing: set[tuple[str, str]] = set()

    def dispatch_alert_notifications(snapshot: list[Alert]) -> None:
        """Retry committed announcements without requiring a fresh route delta."""
        if quiet_at(_now_fn()):
            return
        for key in _store.pending_alert_notifications(_now_fn()):
            if key in attempted_alerts:
                continue

            def advise(
                current: Plan, ordinary: str, leave_owned: bool, alert_id: str = key[0],
            ) -> str:
                if not isinstance(snapshot, AlertBatch) or not snapshot.coverage:
                    return ordinary
                try:
                    from commutecompass.planner import effective_origin

                    origin = effective_origin(config, _store)
                    return service_advisory(
                        current, config, origin, _now_fn(), alert_id, snapshot,
                        _MTA_CACHE_TTL_SECONDS, ordinary, leave_owned=leave_owned,
                    )
                except Exception:
                    logger.warning("Skipping unavailable service advice")
                    return ordinary

            claimed = _store.claim_alert_notification(*key, _now_fn(), advisory=advise)
            if claimed is None:
                continue
            attempted_alerts.add(key)
            token, message = claimed
            delivered = False
            try:
                delivered = _notifier.send(message)
            except Exception as exc:
                logger.warning("Service update send raised for %s: %s", key[1], exc)
            finally:
                _store.finish_alert_notification(*key, token, _now_fn(), delivered=delivered)

    # ── Phase 3: fetch alerts ─────────────────────────────────────────────────
    global _alerts_cache
    url_key = (
        config.mta.subway_alerts_url,
        config.mta.lirr_alerts_url,
        config.mta.bus_alerts_url,
    )
    alerts: list[Alert] | None = None
    now = _now_fn()
    if _use_alerts_cache and _alerts_cache is not None:
        cached_at, cached_urls, cached_alerts = _alerts_cache
        cache_age = (now.astimezone(UTC) - cached_at.astimezone(UTC)).total_seconds()
        if cached_urls == url_key and 0 <= cache_age < _MTA_CACHE_TTL_SECONDS:
            alerts = cached_alerts
            logger.debug(
                "Reusing cached MTA alerts (%d, age %.0fs)",
                len(alerts),
                cache_age,
            )
    if alerts is None:
        try:
            alerts = _fetch_alerts(
                subway_url=url_key[0],
                lirr_url=url_key[1],
                bus_url=url_key[2],
            )
        except Exception:
            # Feed failure must not swallow an already committed announcement.
            dispatch_alert_notifications([])
            raise
        now = _now_fn()
        logger.debug("Fetched %d MTA alerts", len(alerts))
        if _use_alerts_cache:
            _alerts_cache = (now, url_key, alerts)

    # Retry against this poll's evidence, never a process-global failure list.
    dispatch_alert_notifications(alerts)

    # ── Phase 4: process new affecting alerts ─────────────────────────────────
    today_plans = planning_day_plans()
    earliest_prep_before = _earliest_prep_at(today_plans)

    for plan in today_plans:
        now = _now_fn()
        if plan.event.start.astimezone(UTC) <= now.astimezone(UTC):
            continue
        if plan.route is None:
            continue
        if plan.leave_at is None:
            continue

        affecting = _select_alerts(
            alerts,
            plan.route,
            at_time=plan.leave_at,
            llm=llm_client,
        )

        for alert in affecting:
            if _store.is_alert_seen(alert.id, plan.event.id):
                logger.debug("Alert %s already seen for event %s", alert.id, plan.event.id)
                continue

            # New affecting alert — replan
            now = _now_fn()
            if plan.event.start.astimezone(UTC) <= now.astimezone(UTC):
                break
            processing_key = (alert.id, plan.event.id)
            if processing_key in attempted_processing:
                continue
            attempted_processing.add(processing_key)
            processing_token = _store.claim_alert_processing(alert.id, plan.event.id, now)
            if processing_token is None:
                continue
            try:
                new_plan = _plan_event_fn(
                    plan.event,
                    config=config,
                    venues=replan_venues(),
                    store=_store,
                    llm=None,  # not needed for replan; location already resolved
                    ha_zones=ha_zones,
                )
            except Exception as exc:
                logger.error("Replan failed for event %s: %s", plan.event.id, exc)
                _store.finish_alert_processing(
                    alert.id, plan.event.id, processing_token, _now_fn(), processed=False,
                )
                continue

            if new_plan.error is not None and new_plan.error != "too_imminent":
                _store.finish_alert_processing(
                    alert.id, plan.event.id, processing_token, _now_fn(), processed=False,
                )
                continue
            new_plan = _retain_replan_safety(plan, new_plan)
            now = _now_fn()
            # Determine if the change warrants a service update
            route_changed = _route_significantly_different(plan, new_plan)

            if route_changed:
                from commutecompass.format import format_service_update

                intent = ((alert.id, format_service_update(new_plan, alert, new_plan.route))
                          if new_plan.route is not None else None)
                outcome = _store.reconcile_poll_replan(
                    plan, new_plan, now, alert_notification=intent,
                    notification_day_start=day_start,
                )
                if outcome is None:
                    _store.finish_alert_processing(
                        alert.id, plan.event.id, processing_token, now, processed=False,
                    )
                    logger.debug("Discarding stale alert replan for %s", plan.event.id)
                    break  # Rejected work is not successful processing.
                dispatch_alert_notifications(alerts)

                if outcome.actionable_due:
                    dispatch_due()
                plan = new_plan
            else:
                # No significant change but still mark seen
                logger.debug(
                    "Alert %s affects event %s but route unchanged — marking seen",
                    alert.id,
                    plan.event.id,
                )

            _store.finish_alert_processing(
                alert.id, plan.event.id, processing_token, _now_fn(), processed=True, expected=plan,
            )

    # ── Phase 5: location-driven replan close to leave time ──────────────────
    now = _now_fn()
    if config.home_assistant.enabled and not quiet_at(now):
        from commutecompass.format import format_location_update

        window_seconds = config.home_assistant.replan_window_minutes * 60
        for plan in planning_day_plans():
            now = _now_fn()
            if plan.event.start.astimezone(UTC) <= now.astimezone(UTC):
                continue
            if plan.leave_at is None or plan.leave_at.astimezone(UTC) <= now.astimezone(UTC):
                continue
            if (plan.leave_at.astimezone(UTC) - now.astimezone(UTC)).total_seconds() > window_seconds:
                continue
            if _present_at_destination(config, plan, _store.get_current_location(), now):
                continue
            try:
                new_plan = _plan_event_fn(
                    plan.event,
                    config=config,
                    venues=replan_venues(),
                    store=_store,
                    llm=None,
                    ha_zones=ha_zones,
                )
            except Exception as exc:
                logger.warning("Location replan failed for %s: %s", plan.event.id, exc)
                continue

            new_plan = _retain_replan_safety(plan, new_plan)
            now = _now_fn()
            if _present_at_destination(config, new_plan, _store.get_current_location(), now):
                continue
            if not _location_update_significant(plan, new_plan):
                continue

            outcome = _store.reconcile_poll_replan(plan, new_plan, now)
            if outcome is None:
                logger.debug("Discarding stale location replan for %s", plan.event.id)
                continue
            if outcome.actionable_due or outcome.imminent_leave_consumed:
                dispatch_due()
                continue
            msg = format_location_update(plan, new_plan)
            if _notifier.send(msg):
                logger.info("Sent location update for event %s", plan.event.id)
            else:
                logger.warning("Location update send failed for event %s", plan.event.id)

    # Refresh both days before the evening shortcut, even without a replan.
    # Only successful publishes advance the heartbeat; uncertainty leaves HA's
    # existing wake intact and the next poll retries.
    if config.alarm.enabled:
        earliest_prep_after = _earliest_prep_at(planning_day_plans())
        publish_now = _now_fn()
        last_publish = _store.get_job_heartbeat("alarm_publish")
        refresh_due = (
            last_publish is None
            or publish_now.astimezone(UTC) - last_publish.astimezone(UTC) >= timedelta(minutes=15)
        )
        if ((refresh_due or earliest_prep_after != earliest_prep_before)
                and publish_now.astimezone(UTC) < day_end.astimezone(UTC)):
            # The next poll refreshes the new day; don't publish from a trigger
            # computed against the old day's plans with the new day's clock.
            from commutecompass.alarm import publish_safe

            publish_safe(config, store=_store, now=publish_now)

    # Lower priority than due pings and alarm refresh; never claim in quiet hours.
    prompt_now = _now_fn()
    if not quiet_at(prompt_now):
        deliver_one(_store, _notifier, prompt_now, _now_fn)

    # ── Phase 6: heartbeat ────────────────────────────────────────────────────
    # Record that poll completed, and ping the external dead-man's-switch (if
    # configured) — the per-minute poll is the natural liveness signal.
    _store.record_job_success("poll", _now_fn())
    if config.monitoring.heartbeat_url:
        from commutecompass.monitoring import ping_heartbeat

        ping_heartbeat(config.monitoring.heartbeat_url)


def _earliest_prep_at(plans: list[Plan]) -> str | None:
    """Earliest non-errored prep_at as a UTC ISO string (stable comparison key)."""
    preps = [p.prep_at.astimezone(UTC) for p in plans if p.prep_at is not None and p.error is None]
    return min(preps).isoformat() if preps else None

def _same_journey(old: Plan, new: Plan) -> bool:
    """Compare structure and genuine schedules, not observation-time placeholders.

    Walking/driving/bicycling step times are not schedules. Directions payloads
    establish which transit and route-level times were explicit; the model only
    has a departure-valid flag, not an arrival/route-time validity flag. Legacy
    payload-free routes retain their stored schedule comparisons. Trust and GTFS
    identity themselves are deliberately not journey fields.
    """
    if old.route is None or new.route is None:
        return False

    def explicit_time(plan: Plan, value: datetime, field: str, *, transit: bool) -> bool:
        from commutecompass.routing import _scheduled_time

        assert plan.route is not None
        if plan.route.approximate or plan.route.from_cache:
            return False
        payload = plan.route.raw_provider_payload
        if payload is None or payload.get("status") != "OK":
            return not plan.route.approximate
        routes = payload.get("routes")
        if not isinstance(routes, list):
            return False
        index = plan.route.provider_route_index
        if index is None:
            # Legacy payloads have no winner index. Never borrow a schedule
            # from another alternative when the selection is ambiguous.
            routes = [route for route in routes if isinstance(route, dict)]
            if len(routes) != 1:
                return False
            index = 0
        if not 0 <= index < len(routes) or not isinstance(routes[index], dict):
            return False
        legs = routes[index].get("legs")
        if not isinstance(legs, list) or not legs:
            return False
        if transit:
            candidates = [
                step.get("transit_details")
                for leg in legs if isinstance(leg, dict) and isinstance(leg.get("steps"), list)
                for step in leg["steps"] if isinstance(step, dict)
                and step.get("travel_mode") == "TRANSIT"
            ]
        else:
            candidates = [legs[0] if field == "departure_time" else legs[-1]]
        return any(
            isinstance(candidate, dict)
            and _scheduled_time(candidate.get(field), UTC) == value.astimezone(UTC)
            for candidate in candidates
        )

    def journey(plan: Plan) -> object:
        assert plan.route is not None
        location = plan.event.location_resolved
        return (
            (location.kind, location.value, location.lat, location.lon) if location else None,
            plan.route.total_duration_seconds,
            [(leg.mode, leg.system, leg.line, leg.headsign,
              leg.duration_seconds, leg.departure_stop, leg.arrival_stop)
             for leg in plan.route.legs],
        )

    if journey(old) != journey(new):
        return False
    for field, attribute in (("departure_time", "depart_at"), ("arrival_time", "arrive_at")):
        old_time = getattr(old.route, attribute)
        new_time = getattr(new.route, attribute)
        if (explicit_time(old, old_time, field, transit=False)
                and explicit_time(new, new_time, field, transit=False)
                and old_time.astimezone(UTC) != new_time.astimezone(UTC)):
            return False
        for old_leg, new_leg in zip(old.route.legs, new.route.legs, strict=True):
            if old_leg.mode != "TRANSIT":
                continue
            if (not (old_leg.scheduled_departure_valid or new_leg.scheduled_departure_valid)
                    and old.route.raw_provider_payload is None
                    and new.route.raw_provider_payload is None):
                continue
            old_time = getattr(old_leg, attribute)
            new_time = getattr(new_leg, attribute)
            if (explicit_time(old, old_time, field, transit=True)
                    and explicit_time(new, new_time, field, transit=True)
                    and old_time.astimezone(UTC) != new_time.astimezone(UTC)):
                return False
    return True


def _retain_replan_safety(old: Plan, new: Plan) -> Plan:
    """Keep same-journey padding and the user's prep interval, with UTC deltas.

    New travel/weather timing remains authoritative. No GTFS identity is copied
    onto a Directions result. A genuinely different journey uses its own padding.
    """
    updated = new.model_copy(deep=True)
    if _same_journey(old, new) and old.realtime_buffer_minutes > new.realtime_buffer_minutes:
        delta = timedelta(minutes=old.realtime_buffer_minutes - new.realtime_buffer_minutes)
        for field in ("leave_at", "prep_at"):
            value = getattr(updated, field)
            if value is not None:
                setattr(updated, field, (value.astimezone(UTC) - delta).astimezone(value.tzinfo))
        updated.realtime_buffer_minutes = old.realtime_buffer_minutes
        updated.realtime_reason = old.realtime_reason
        if updated.leave_buffer_minutes is not None:
            updated.leave_buffer_minutes += old.realtime_buffer_minutes - new.realtime_buffer_minutes
    from commutecompass.models import PlaceTiming

    old_location, new_location = old.event.location_resolved, updated.event.location_resolved
    old_policy = old_location.timing if old_location else PlaceTiming()
    new_policy = new_location.timing if new_location else PlaceTiming()
    if old_policy != new_policy or old.manual_prep_us or not updated.same_occurrence(old):
        updated.inherit_manual_prep(old)
    elif old.prep_at is not None and old.leave_at is not None and updated.leave_at is not None:
        # Older plans carry only the effective interval, not a separate offset.
        interval = old.leave_at.astimezone(UTC) - old.prep_at.astimezone(UTC)
        updated.prep_at = (updated.leave_at.astimezone(UTC) - interval).astimezone(
            old.prep_at.tzinfo
        )
    return updated


def _location_update_significant(old_plan: Plan, new_plan: Plan) -> bool:
    """Stricter check used only for Phase 5 location-driven updates.

    Require leave_at to differ by at least _REPLAN_THRESHOLD_SECONDS. Leg-set
    changes alone (e.g. Mixed vs Subway-only at the same leave time) are NOT
    significant here — they're typically search noise between near-equivalent
    options and would spam the user once a minute. Alert-driven service
    updates (Phase 4) still use _route_significantly_different.
    """
    if new_plan.route is None:
        return False
    if old_plan.route is None:
        return True
    if old_plan.leave_at is None or new_plan.leave_at is None:
        return False
    diff = abs(new_plan.leave_at.timestamp() - old_plan.leave_at.timestamp())
    return diff >= _REPLAN_THRESHOLD_SECONDS


def _route_significantly_different(old_plan: Plan, new_plan: Plan) -> bool:
    """Return True if new_plan's timing or legs differ meaningfully from old_plan."""
    if old_plan.route is None or new_plan.route is None:
        # If either had no route, any replan with a route is significant
        return new_plan.route is not None

    # Check timing threshold
    if old_plan.leave_at is not None and new_plan.leave_at is not None:
        diff = abs(new_plan.leave_at.timestamp() - old_plan.leave_at.timestamp())
        if diff >= _REPLAN_THRESHOLD_SECONDS:
            return True

    # Check leg lines/systems
    old_lines = {(leg.system, leg.line) for leg in old_plan.route.legs if leg.mode == "TRANSIT"}
    new_lines = {(leg.system, leg.line) for leg in new_plan.route.legs if leg.mode == "TRANSIT"}
    return old_lines != new_lines


def _schedule_pings_for_plan(plan: Plan, store: Store, now: datetime) -> None:
    """Schedule prep and leave pings for a plan (skip if already past)."""
    from uuid import uuid4

    from commutecompass.format import format_leave_ping, format_prep_ping

    if plan.leave_at is not None and plan.leave_at > now:
        leave_msg = format_leave_ping(plan)
        store.schedule_ping(
            PingEntry(
                id=str(uuid4()),
                event_id=plan.event.id,
                kind="leave",
                fire_at=plan.leave_at,
                fired=False,
                message=leave_msg,
            )
        )

    if plan.prep_at is not None and plan.prep_at > now:
        prep_msg = format_prep_ping(plan)
        store.schedule_ping(
            PingEntry(
                id=str(uuid4()),
                event_id=plan.event.id,
                kind="prep",
                fire_at=plan.prep_at,
                fired=False,
                message=prep_msg,
            )
        )
