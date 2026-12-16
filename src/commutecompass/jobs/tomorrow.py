"""Tomorrow alarm push job.

Pull-model companion to the morning digest. Runs once in the evening
(typically ~21:00 NYC via a systemd timer) and pushes the next logical
day's earliest ``prep_at`` to a Home Assistant script. An iOS Shortcuts
automation polls HA later and sets a wake-up alarm against that value.

Sequence:
1. Compute the next logical day's [start, end] window.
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
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from commutecompass.calendar_client import CalendarClient
from commutecompass.clarification_delivery import observe_window
from commutecompass.config import Config
from commutecompass.ha_client import push_tomorrow_alarm
from commutecompass.planner import plan_event
from commutecompass.store import Store
from commutecompass.timeutil import logical_day_bounds_nyc, now_nyc
from commutecompass.venues import VenueRegistry

if TYPE_CHECKING:
    from commutecompass.llm import OpencodeGoClient

from commutecompass.models import (
    CalendarSpec,
    Event,
    Plan,
    ZoneInfo,
)

logger = logging.getLogger(__name__)


def run(config: Config, *, dry_run: bool = False) -> Plan | None:
    """Compute tomorrow's earliest prep_at and push it to HA.

    Returns the chosen Plan (so the CLI can echo it) or None when nothing
    was sent: no plan-able events tomorrow, or all plans errored.

    ``dry_run`` skips the HA POST but still computes and logs the choice.

    When ``[alarm].enabled`` the wake alarm is re-published as well, reusing
    the plans computed here (never fatal; failures are logged).
    """
    if (config.home_assistant.tomorrow.enabled and config.alarm.enabled
            and config.alarm.schedule_contract == "v1"):
        logger.warning(
            "tomorrow: home_assistant.tomorrow sends a legacy alarm_at payload, "
            "separate from the v1 snapshot publisher; use distinct compatible HA "
            "scripts or disable the legacy tomorrow push"
        )
    today_start, _ = logical_day_bounds_nyc(now_nyc())
    # Advance the NYC logical calendar date, not an elapsed 24-hour interval.
    tomorrow_ref = datetime.combine(
        today_start.date() + timedelta(days=1), today_start.timetz(),
    )
    day_start, day_end = logical_day_bounds_nyc(tomorrow_ref)

    if dry_run:
        with TemporaryDirectory(prefix="tomorrow-dry-run-") as root:
            plans = plan_window(preview_config(config, Path(root)), day_start, day_end)
    else:
        fetched_at = now_nyc()
        plans = plan_window(config, day_start, day_end)
        if plans is not None:
            observe_window(
                Store(config.paths.db_path), plans, day_start, day_end, fetched_at,
                initialize_empty=True,
            )
    if plans is None:
        return None
    chosen = _push_earliest(config, plans, dry_run=dry_run)
    if config.alarm.enabled and not dry_run:
        _publish_alarm_safe(config, day_start, plans)
    return chosen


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


def _publish_alarm_safe(config: Config, day_start: datetime, plans: list[Plan]) -> None:
    """Re-publish the wake alarm with already-planned tomorrow plans; never raises."""
    from commutecompass.alarm import publish_safe

    # Do not force a day: an early invocation must preserve today's active wake,
    # while late-night calls must never replace tomorrow's wake with past today.
    # Tomorrow's stdout goes to the journal, not the notification relay.
    publish_safe(config, planned={day_start.date(): plans}, stdout_relay=False)


def plan_window(
    config: Config, day_start: datetime, day_end: datetime
) -> list[Plan] | None:
    """Fetch and plan every event in [day_start, day_end] without a DB upsert.

    Returns ``None`` when the calendar fetch fails (caller must not treat that
    as "no events"), else the (possibly empty) list of plans, including
    errored ones.
    """
    calendar_client = CalendarClient(
        client_secret_json=config.google_oauth_client_secret_json,
        token_path=Path(config.paths.oauth_token_path),
    )
    events: list[Event] = []
    try:
        events = calendar_client.fetch_events(
            calendars=[
                CalendarSpec(id=cal.id, name=cal.name, enabled=cal.enabled)
                for cal in config.calendars
            ],
            start=day_start,
            end=day_end,
        )
    except Exception as exc:
        logger.error("tomorrow job: failed to fetch calendar events: %s", exc)
        return None

    logger.info("tomorrow job: fetched %d events for %s", len(events), day_start.date())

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
            logger.warning("HA fetch_zones raised in tomorrow: %s", exc)
            ha_zones = {}

    venue_registry = VenueRegistry.load(Path(config.paths.venues_file))

    from commutecompass.llm import OpencodeGoClient
    llm_client = OpencodeGoClient(
        endpoint=config.opencode_go.endpoint,
        token=config.opencode_go_token,
        model=config.opencode_go.model,
    )

    return [
        _plan_event_safe(event, config, venue_registry, store, llm_client, ha_zones)
        for event in events
    ]


def _push_earliest(config: Config, plans: list[Plan], *, dry_run: bool) -> Plan | None:
    """Pick the earliest prep_at across ``plans`` and push it to HA."""
    if not plans:
        logger.info("tomorrow job: no events tomorrow — nothing to push")
        return None

    if any(p.error is not None or p.prep_at is None for p in plans):
        logger.warning("tomorrow job: incomplete planning — preserving the existing HA alarm")
        return None

    earliest = _earliest_prep(plans)
    if earliest is None:
        logger.info(
            "tomorrow job: no plan-able commutes tomorrow (events=%d) — nothing to push",
            len(plans),
        )
        return None

    assert earliest.prep_at is not None
    logger.info(
        "tomorrow job: earliest prep_at=%s event=%s (%s)",
        earliest.prep_at.isoformat(),
        earliest.event.id,
        earliest.event.title,
    )

    if dry_run:
        logger.info("tomorrow job: dry_run — skipping HA push")
        return earliest

    if not config.home_assistant.tomorrow.enabled:
        logger.info("tomorrow job: [home_assistant.tomorrow] disabled — skipping HA push")
        return earliest

    if not (config.home_assistant.base_url and config.home_assistant_token):
        logger.warning(
            "tomorrow job: HA base_url or HOME_ASSISTANT_TOKEN missing — skipping HA push"
        )
        return earliest

    ok = push_tomorrow_alarm(
        config.home_assistant.base_url,
        config.home_assistant_token,
        config.home_assistant.tomorrow.script,
        earliest.prep_at,
        extra_data=config.home_assistant.tomorrow.extra_data,
    )
    if ok:
        logger.info(
            "tomorrow job: pushed alarm %s to HA via %s",
            earliest.prep_at.isoformat(),
            config.home_assistant.tomorrow.script,
        )
    else:
        logger.warning(
            "tomorrow job: HA push failed for %s",
            config.home_assistant.tomorrow.script,
        )
    return earliest


def _earliest_prep(plans: list[Plan]) -> Plan | None:
    """Return the plan with the smallest prep_at, ignoring errored/empty plans."""
    from datetime import datetime as _dt

    plannable = [p for p in plans if p.prep_at is not None and p.error is None]
    if not plannable:
        return None

    def _key(p: Plan) -> _dt:
        assert p.prep_at is not None  # narrowed above
        return p.prep_at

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
            exc,
        )
        return Plan(event=event, error=f"internal_error: {exc}")
