"""Private, phone-only wake publication for a confirmed travel generation."""

from __future__ import annotations

from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Literal
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict

from commutecompass.alarm import (
    AlarmError,
    AlarmTravelSuppressed,
    WakeResult,
    _effective_deadline,
    _window_start,
    manual_first_alarm,
)
from commutecompass.alarm_contract import MANUAL_SNOOZE_SECONDS, validate_manual_snoozes
from commutecompass.alarm_state import ManualWake
from commutecompass.calendar_client import CalendarClient, calendar_occurrences
from commutecompass.travel import (
    TravelError,
    TravelState,
    _read_private,
    _resolved_db,
    _state_lock,
    _state_path,
    _write_private,
    read_travel,
)

if TYPE_CHECKING:
    from commutecompass.config import Config


class _Intent(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    deadline: datetime
    force: bool
    snoozes: int | None


class _Destination(BaseModel):
    """Only timing and ownership survive publication, never calendar details."""

    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    generation: str
    day: date
    morning: date
    elapsed_morning: date | None
    source: Literal["calendar", "fallback", "manual"]
    intent: _Intent | None = None
    wake_at: datetime
    deadline_at: datetime | None

    def result(self, warning: str | None = None) -> WakeResult:
        return WakeResult(
            self.wake_at, self.day, self.source, deadline_at=self.deadline_at,
            deadline_source=self.source if self.deadline_at else None,
            manual_deadline_at=self.intent.deadline if self.intent else None,
            manual_snoozes=self.intent.snoozes if self.intent and self.source == "manual" else None,
            warning=warning, _morning=self.morning,
        )


def _stored(cfg: Config, travel: TravelState) -> _Destination | None:
    db = _resolved_db(cfg)
    raw = _read_private(db.with_name(f".{db.name}.destination.json"))
    if raw is None:
        return None
    try:
        plan = _Destination.model_validate_json(raw)
        if plan.wake_at.utcoffset() != timedelta(0):
            raise ValueError
        if plan.intent:
            if plan.intent.deadline.utcoffset() != timedelta(0):
                raise ValueError
            if plan.intent.snoozes is not None:
                validate_manual_snoozes(plan.intent.snoozes)
        if plan.deadline_at is not None and plan.deadline_at.utcoffset() != timedelta(0):
            raise ValueError
        if plan.source == "manual":
            if not plan.intent or plan.deadline_at != plan.intent.deadline:
                raise ValueError
            span = plan.intent.deadline - plan.wake_at
            count = plan.intent.snoozes
            if span < timedelta(0) or (count is not None and span != timedelta(
                seconds=count * MANUAL_SNOOZE_SECONDS,
            )):
                raise ValueError
        elif plan.deadline_at and (plan.source != "fallback" or plan.deadline_at <= plan.wake_at):
            raise ValueError
    except ValueError as exc:
        raise TravelError("invalid destination wake") from exc
    return plan if plan.generation == travel.generation else None


def load_destination(cfg: Config, travel: TravelState) -> WakeResult | None:
    """Missing or superseded is not a plan; unreadable is not a withdrawal."""
    if travel.zone is None:
        return None
    plan = _stored(cfg, travel)
    if plan is None or read_travel(cfg) != travel:
        return None
    return plan.result()


def _compute(
    cfg: Config, travel: TravelState, now: datetime, elapsed: date | None, intent: _Intent | None,
) -> tuple[_Destination, str | None]:
    assert travel.zone is not None
    zone = ZoneInfo(travel.zone)
    local = now.astimezone(zone)
    first = datetime.combine(local.date(), time(4), zone)
    if first.astimezone(UTC) > now:
        first -= timedelta(days=1)
    clock = cfg.alarm.fallback_clock()
    lead = timedelta(minutes=cfg.alarm.wake_lead_minutes)
    mornings: dict[date, _Destination] = {}
    warning = None
    manual = None
    if intent:
        final = intent.deadline.astimezone(zone)
        owner = final.date() - timedelta(days=int(final.hour < 4))
        request = ManualWake(final, intent.force, intent.snoozes)
        manual = _Destination(
            version=1, generation=travel.generation, day=owner, morning=final.date(),
            elapsed_morning=elapsed, source="manual", intent=intent,
            wake_at=manual_first_alarm(request, cfg).astimezone(UTC), deadline_at=intent.deadline,
        )

    def offer(anchor: datetime, source: Literal["calendar", "fallback"]) -> None:
        morning = anchor.date()
        owner = morning - timedelta(days=int(anchor.hour < 4))
        if manual and manual.morning == morning and source == "fallback":
            return  # A fallback cannot displace or hide a manual/calendar conflict.
        if elapsed is not None and morning <= elapsed:
            return
        wake = anchor.astimezone(UTC)
        deadline = None
        if source == "calendar":
            wake -= lead
            if (owner != morning or (manual and manual.morning == morning)) and wake <= now:
                return  # An unpublished, elapsed spillover cannot block the new day.
        elif cfg.alarm.window.enabled:
            deadline = _effective_deadline(wake, cfg).astimezone(UTC)
            wake = _window_start(deadline, cfg).astimezone(UTC)
        if morning not in mornings or wake < mornings[morning].wake_at:
            mornings[morning] = _Destination(
                version=1, generation=travel.generation, day=owner, morning=morning,
                elapsed_morning=elapsed, source=source, wake_at=wake, deadline_at=deadline,
                intent=intent,
            )

    client = CalendarClient(cfg.google_oauth_client_secret_json, cfg.paths.oauth_token_path,
                            require_complete=True)
    for offset in range(3):
        start = first + timedelta(days=offset)
        end = start + timedelta(days=1)
        offer(datetime.combine(end.date() if clock.hour < 4 else start.date(), clock, zone),
              "fallback")
        try:
            events = calendar_occurrences(client.fetch_events(cfg.calendars, start, end))
        except Exception:  # noqa: BLE001 — any calendar failure requires safe fallback
            warning = "Calendar unavailable; destination planning degraded."
        else:
            for event in events.values():
                instant = event.start.astimezone(UTC)
                if start.astimezone(UTC) <= instant < end.astimezone(UTC):
                    offer(instant.astimezone(zone), "calendar")
        if offset:
            automatic = next((mornings[d] for d in sorted(mornings) if mornings[d].wake_at > now), None)
            if (manual and intent and manual.day <= start.date()
                    and (automatic is None or manual.morning <= automatic.morning)):
                if (automatic and automatic.morning == manual.morning
                        and automatic.wake_at < intent.deadline):
                    conflict = "Manual deadline conflicts with an earlier calendar wake; " + (
                        "force selects manual" if intent.force else "calendar selected"
                    )
                    warning = f"{warning} {conflict}" if warning else conflict
                    if not intent.force:
                        return automatic, warning
                return manual, warning
            if automatic:
                return automatic, warning
    raise AlarmError("no future destination wake in three logical days")


def publish_destination(
    cfg: Config, travel: TravelState, now: datetime, *, dry_run: bool = False,
    manual: ManualWake | None = None, clear: bool = False,
) -> WakeResult:
    """Compute outside the travel writer lock; compare and replace under it."""
    if travel.zone is None:
        raise AlarmTravelSuppressed("destination not confirmed")
    now = now.astimezone(UTC)
    try:
        prior = _stored(cfg, travel)
        elapsed = prior.elapsed_morning if prior else None
        if prior and prior.wake_at <= now:
            elapsed = prior.morning
        intent = prior.intent if prior and not clear else None
        if manual is not None:
            intent = _Intent(deadline=manual.deadline_at.astimezone(UTC), force=manual.force,
                             snoozes=manual.manual_snoozes)
        if intent and intent.deadline <= now:
            intent = None
        plan, warning = _compute(cfg, travel, now, elapsed, intent)
        db = _resolved_db(cfg)
        with _state_lock(_state_path(db)):
            if read_travel(cfg) != travel:
                raise AlarmTravelSuppressed("travel changed; destination wake withheld")
            if not dry_run and _stored(cfg, travel) != prior:
                raise AlarmTravelSuppressed("destination wake changed during planning")
            if not dry_run and plan != prior:
                _write_private(db.with_name(f".{db.name}.destination.json"),
                               plan.model_dump(mode="json"))
        return plan.result(warning)
    except TravelError as exc:
        raise AlarmTravelSuppressed("could not verify or store destination wake") from exc
