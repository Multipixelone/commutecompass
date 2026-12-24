"""Calendar range evidence with explicit pagination and loss accounting."""

import json
import re
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from hashlib import sha256
from typing import cast

from commutecompass.calendar_client import CalendarClient, _is_virtual_only
from commutecompass.config import CalendarSpec
from commutecompass.models import Event

from .details import DetailCollector
from .evidence import TTL, as_utc
from .projection import Commitment, SourceObservation, WakingDay

MAX_PAGES = 32
MAX_EVENTS = 256
MAX_LABEL_CHARS = 80
_ANSI_CSI = re.compile(r"(?:\x1b\[|\x9b)[0-?]*[ -/]*[@-~]")


def _display_label(summary: object) -> str | None:
    if not isinstance(summary, str):
        return None
    # Preserve the supplied title; replace nonprinting whitespace with a space
    # and drop other nonprinting characters for a one-line display label.
    clean = "".join(
        char if char.isprintable() else " " if char.isspace() else ""
        for char in _ANSI_CSI.sub("", summary)
    ).strip()
    return clean[:MAX_LABEL_CHARS].rstrip() or None


@dataclass(frozen=True, slots=True)
class Timing:
    observed_at: datetime
    expires_at: datetime
    commitment: Commitment


def _occurrence_id(calendar_id: str, item_id: str) -> str:
    identity = json.dumps([calendar_id, item_id], separators=(",", ":")).encode("utf-8")
    return sha256(identity).hexdigest()


def commitment_id(event: Event) -> str:
    # Google's expanded instance ID identifies the occurrence independently
    # of its current title and times. Include the calendar namespace.
    return _occurrence_id(event.calendar_id, event.id)


def query_end(day: WakingDay, max_prep_lead: timedelta | None) -> datetime:
    return day.end + (max_prep_lead if max_prep_lead is not None else timedelta())


def decode_event(item: object, calendar: CalendarSpec) -> Event | None:
    if not isinstance(item, dict):
        raise TypeError("invalid calendar item")
    status = item.get("status", "confirmed")
    item_id, start, end = item.get("id"), item.get("start"), item.get("end")
    if status == "cancelled" and isinstance(item_id, str) and item_id.strip():
        return None
    if status not in ("confirmed", "tentative"):
        raise ValueError("invalid calendar item status or cancellation")
    if (
        not isinstance(item_id, str) or not item_id.strip()
        or not isinstance(start, dict) or not isinstance(end, dict)
    ):
        raise ValueError("missing calendar item identity or bounds")
    if "date" in start or "date" in end:
        if (
            "dateTime" not in start and "dateTime" not in end
            and _all_day_date(start.get("date")) < _all_day_date(end.get("date"))
        ):
            return None  # Existing planner excludes valid all-day events.
        raise ValueError("inconsistent all-day bounds")
    begin, finish = _event_instant(start), _event_instant(end)
    if as_utc(begin) >= as_utc(finish):
        raise ValueError("invalid event duration")
    series = item.get("recurringEventId")
    if series is not None and (not isinstance(series, str) or not series.strip()):
        raise ValueError("invalid recurring series")
    summary = item.get("summary")
    return Event(
        id=item_id, calendar_id=calendar.id, calendar_name=calendar.name,
        title="(No title)" if summary is None else summary, start=begin, end=finish,
        location_raw=item.get("location"), virtual=_is_virtual_only(item), recurring_event_id=series,
        display_title_override=calendar.display_title,
    )


def _return_confirmed(item: Mapping[str, object]) -> bool:
    """Require positive occurrence-level evidence, independent of planner policy."""
    if (
        item.get("status") != "confirmed" or item.get("attendeesOmitted", False) is not False
        or item.get("endTimeUnspecified", False) is not False
    ):
        return False
    attendees = item.get("attendees", [])
    if not isinstance(attendees, list) or not all(isinstance(row, dict) for row in attendees):
        return False
    if attendees:
        own_rows = [row for row in attendees if row.get("self") is True]
        return len(own_rows) == 1 and own_rows[0].get("responseStatus") == "accepted"
    creator, organizer = item.get("creator"), item.get("organizer")
    return all(isinstance(row, dict) and row.get("self") is True for row in (creator, organizer))


def _all_day_date(value: object) -> date:
    if not isinstance(value, str):
        raise TypeError("invalid all-day date")
    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("invalid all-day date")
    return parsed


def _event_instant(item: Mapping[str, object]) -> datetime:
    value = item.get("dateTime")
    if not isinstance(value, str) or datetime.fromisoformat(value).utcoffset() is None:
        raise ValueError("calendar needs an explicit offset to establish an instant")
    return CalendarClient._parse_event_datetime(value)


def observe_calendar(
    calendar: CalendarSpec, day: WakingDay, max_prep_lead: timedelta | None, *,
    fetch_page: Callable[[datetime, datetime, str | None], object],
    plan: Callable[[Event], Timing | None], clock: Callable[[], datetime],
    details: DetailCollector | None = None,
) -> SourceObservation:
    """Fetch all pages within bounds or downgrade; provider records never go on wire.

    ``details`` separately receives the private fields of the returned
    commitments; they are never part of the observation itself.
    """
    observed = as_utc(clock())
    expires = observed + TTL
    horizon = query_end(day, max_prep_lead)
    # Google ignores fractional seconds in list bounds; round inward-proof upper
    # bound outwards, then compare exact instants locally.
    ceiling = horizon.replace(microsecond=0)
    if ceiling < horizon:
        ceiling += timedelta(seconds=1)
    complete = True
    events: dict[str, tuple[Event, str | None, bool]] = {}
    records: dict[str, Mapping[str, object]] = {}
    cancelled: set[str] = set()
    conflicted: set[str] = set()
    observed_ids: Counter[str] = Counter()
    next_token: str | None = None
    seen_tokens: set[str] = set()
    got_page = False
    count = 0
    for _ in range(MAX_PAGES):
        try:
            page = fetch_page(day.start, ceiling, next_token)
        except Exception:  # noqa: BLE001 - upstream failure removes the coverage attestation
            complete = False
            break
        if not isinstance(page, Mapping):
            complete = False
            break
        raw_items: object = page.get("items")
        if not isinstance(raw_items, list):
            complete = False
            break
        got_page = True
        if details is not None:
            details.saw_page(calendar.id, page)
        items = cast(list[object], raw_items)
        if count + len(items) > MAX_EVENTS:
            complete = False
            break
        count += len(items)
        for item in items:
            if isinstance(item, dict) and isinstance(raw_id := item.get("id"), str):
                observed_ids[raw_id] += 1
            try:
                event = decode_event(item, calendar)
            except (AttributeError, TypeError, ValueError, OverflowError):
                complete = False
                continue
            if event is None:
                if (
                    isinstance(item, dict)
                    and item.get("status") == "cancelled"
                    and isinstance(item_id := item.get("id"), str)
                    and item_id.strip()
                ):
                    cancelled.add(_occurrence_id(calendar.id, item_id))
                continue
            if as_utc(event.end) <= day.start or as_utc(event.start) >= horizon:
                continue
            if event.id in events or event.id in conflicted:
                complete = False
                events.pop(event.id, None)
                conflicted.add(event.id)
                continue
            assert isinstance(item, dict)
            # A missing provider summary has no label unless the calendar supplies one.
            label = None
            if event.display_title_override or item.get("summary") is not None:
                label = _display_label(event.display_title)
            events[event.id] = event, label, _return_confirmed(item)
            if details is not None:
                records[event.id] = {
                    key: item.get(key) for key in (
                        "location", "htmlLink", "attendees", "recurringEventId", "description",
                    )
                }
        token = page.get("nextPageToken")
        if token is None:
            break
        if not isinstance(token, str) or not token or token in seen_tokens or len(token) > 4096:
            complete = False
            break
        seen_tokens.add(token)
        next_token = token
    else:
        complete = False

    if details is not None and not complete:
        details.saw_gap()
    complete = complete and max_prep_lead is not None
    if not got_page:
        if details is not None:
            details.saw_unread_calendar()
        return SourceObservation(calendar.id, None, None)

    commitments: list[Commitment] = []
    ordered = sorted(events.values(), key=lambda entry: (as_utc(entry[0].start), entry[0].id))
    for event, label, confirmed in ordered:
        try:
            timing = plan(event)
        except Exception:  # noqa: BLE001 - planning failure must not conceal calendar coverage loss
            timing = None
        if timing is not None:
            item = timing.commitment
            now = as_utc(clock())
            at, until = as_utc(timing.observed_at), as_utc(timing.expires_at)
            if not at <= now < until or item.prep_at is None:
                timing = None
            else:
                prep = as_utc(item.prep_at)
                if max_prep_lead is not None and as_utc(event.start) - prep > max_prep_lead:
                    complete = False
                observed, expires = min(observed, at), min(expires, until, at + TTL)
                # Only UTC instants cross the restricted worker handoff, even
                # when an injected planner returns times in a local zone.
                commitments.append(replace(
                    item, label=label, start_at=as_utc(item.start_at), end_at=as_utc(item.end_at),
                    prep_at=prep, leave_at=as_utc(item.leave_at) if item.leave_at is not None else None,
                    journey_end_at=(
                        as_utc(item.journey_end_at) if item.journey_end_at is not None else None
                    ),
                    return_confirmed=(
                        confirmed and observed_ids[event.id] == 1
                        and item.occurrence_id == commitment_id(event)
                        and as_utc(item.start_at) == as_utc(event.start)
                        and as_utc(item.end_at) == as_utc(event.end)
                    ),
                ))
        if timing is None:
            complete = False
            commitments.append(Commitment(
                commitment_id(event), as_utc(event.start), as_utc(event.end), label=label,
            ))
    if details is not None:
        for event, _, _ in ordered:
            details.add(commitment_id(event), calendar, records[event.id], observed, expires)
    return SourceObservation(
        calendar.id, observed, expires, commitments=tuple(commitments),
        covered_day=day if complete else None,
        cancelled_ids=tuple(sorted(cancelled)),
    )
