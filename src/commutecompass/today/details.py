"""Private event details, held in memory and served only when asked for by ID.

Kept apart from ``SourceObservation`` so that no Today or plan projection can
pick these fields up. Values have no repr, to keep them out of tracebacks.
"""

import json
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime
from hashlib import sha256
from time import monotonic

from commutecompass.models import CalendarSpec

from .invitation import clean_description, clean_location, cleaning_cost

MAX_GUESTS = 50
MAX_LOCATION_CHARS = 1_000
MAX_DESCRIPTION_CHARS = 2_000
MAX_NAME_CHARS = 100
MAX_EMAIL_CHARS = 254
MAX_LINK_CHARS = 2_048
# Cleaning is paid for out of the collector's deadline, so bound it overall:
# by decoded characters, and by time in case some text is unexpectedly slow.
MAX_CLEANED_CHARS = 2_000_000
MAX_CLEANING_SECONDS = 3.0

_RESPONSES = frozenset({"needsAction", "declined", "tentative", "accepted"})
_EMAIL = re.compile(r"[!-?A-~]+@[!-?A-~]+")
_CALENDAR_DOMAIN = ".calendar.google.com"  # rooms and secondary calendars, not people
_LINK = re.compile(
    r"https://(?:www|calendar)\.google\.com/calendar/(?:[A-Za-z0-9_-]+/)*event"
    r"\?[A-Za-z0-9._~!$&'()*+,;=:@/?%-]+"
)


@dataclass(frozen=True, slots=True, repr=False)
class Guest:
    email: str
    name: str | None = None
    response_status: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class EventDetails:
    occurrence_id: str
    observed_at: datetime
    expires_at: datetime
    location: str | None = None
    calendar_link: str | None = None
    guests: tuple[Guest, ...] = ()
    series_id: str | None = None
    calendar_name: str | None = None
    description: str | None = None


@dataclass(frozen=True, slots=True, repr=False)
class CollectedDetails:
    events: tuple[EventDetails, ...]
    complete: bool  # every calendar item was read, so an absent ID is unknown


def _encodable(text: str) -> str:
    return text.encode("utf-8", "replace").decode("utf-8")


def _location(value: str) -> str | None:
    text = clean_location(value)[:MAX_LOCATION_CHARS]
    return _encodable(text) if text.strip() else None


def _description(value: str) -> str | None:
    return clean_description(value)[:MAX_DESCRIPTION_CHARS].rstrip() or None


def _series_id(calendar_id: str, value: object) -> str | None:
    if not isinstance(value, str) or not value.strip():
        return None
    # Occurrence IDs hash a two-item list, so the two can never share an input.
    identity = json.dumps(["series", calendar_id, value], separators=(",", ":"))
    return sha256(identity.encode("utf-8")).hexdigest()


def _link(value: object) -> str | None:
    if not isinstance(value, str) or len(value) > MAX_LINK_CHARS:
        return None
    return value if _LINK.fullmatch(value) else None


def _name(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    text = "".join(char if char.isprintable() else " " for char in value[:4 * MAX_NAME_CHARS])
    return " ".join(text.split())[:MAX_NAME_CHARS].rstrip() or None


def _guests(value: object, limit: int) -> tuple[Guest, ...]:
    guests: dict[str, Guest] = {}
    for row in value if isinstance(value, list) else []:
        if len(guests) == limit:
            break
        if not isinstance(row, dict) or row.get("self") is True or row.get("resource") is True:
            continue
        email = row.get("email")
        if (
            not isinstance(email, str) or len(email) > MAX_EMAIL_CHARS
            or not _EMAIL.fullmatch(email) or email.casefold().endswith(_CALENDAR_DOMAIN)
        ):
            continue
        status = row.get("responseStatus")
        guests.setdefault(email.casefold(), Guest(
            email, _name(row.get("displayName")),
            status if isinstance(status, str) and status in _RESPONSES else None,
        ))
    return tuple(guests.values())


class DetailCollector:
    """Accumulates details from pages the Today collector already fetched."""

    def __init__(self) -> None:
        self._details: list[EventDetails] = []
        self._own_addresses: set[str] = set()
        self._complete = True
        self._unread = False
        self._text_budget = MAX_CLEANED_CHARS
        self._seconds_left = MAX_CLEANING_SECONDS

    def _cleaned(self, clean: Callable[[str], str | None], value: object) -> str | None:
        """Cleaned text, or None once this collection has spent enough on cleaning."""
        if not isinstance(value, str) or self._text_budget < 0 or self._seconds_left <= 0:
            return None
        started = monotonic()
        try:
            self._text_budget -= cleaning_cost(value)
            return clean(value) if self._text_budget >= 0 else None
        except Exception:  # noqa: BLE001 - optional text must not cost the schedule
            return None
        finally:
            self._seconds_left -= monotonic() - started

    def saw_page(self, calendar_id: str, page: Mapping[str, object]) -> None:
        # Google's ``self`` flag names the calendar holding the copy, so on a
        # secondary calendar the user is an ordinary guest. A calendar they own
        # whose ID is a personal address identifies them there too.
        # The ID may be the alias "primary", so also learn from marked rows.
        if page.get("accessRole") != "owner":
            return
        self._own_addresses.add(calendar_id.casefold())
        items = page.get("items")
        for item in items if isinstance(items, list) else []:
            if not isinstance(item, dict):
                continue
            attendees = item.get("attendees")
            for row in (
                item.get("creator"), item.get("organizer"),
                *(attendees if isinstance(attendees, list) else []),
            ):
                if not isinstance(row, dict) or row.get("self") is not True:
                    continue
                email = row.get("email")
                if isinstance(email, str) and not email.casefold().endswith(_CALENDAR_DOMAIN):
                    self._own_addresses.add(email.casefold())

    def saw_unread_calendar(self) -> None:
        """Record a calendar with no usable page, which may have identified the user."""
        self._unread = True

    def saw_gap(self) -> None:
        """Record that some calendar items were missed or could not be used."""
        self._complete = False

    def add(
        self, occurrence_id: str, calendar: CalendarSpec, item: Mapping[str, object],
        observed: datetime, expires: datetime,
    ) -> None:
        self._details.append(EventDetails(
            occurrence_id, observed, expires, self._cleaned(_location, item.get("location")),
            _link(item.get("htmlLink")),
            # Room to drop the user's own addresses once every calendar is read.
            _guests(item.get("attendees"), 2 * MAX_GUESTS),
            _series_id(calendar.id, item.get("recurringEventId")), _name(calendar.name),
            self._cleaned(_description, item.get("description")),
        ))

    def finish(self) -> CollectedDetails | None:
        """The details, or None if a guest list might wrongly include the user."""
        if self._unread:
            return None
        return CollectedDetails(tuple(
            replace(item, guests=tuple(
                guest for guest in item.guests if guest.email.casefold() not in self._own_addresses
            )[:MAX_GUESTS])
            for item in self._details
        ), self._complete)


def shorten_descriptions(details: CollectedDetails, limit: int) -> CollectedDetails:
    """Cut the already cleaned descriptions to ``limit`` characters; 0 drops them."""
    return replace(details, events=tuple(
        replace(item, description=(item.description or "")[:limit].rstrip() or None)
        for item in details.events
    ))


@dataclass(frozen=True, slots=True, repr=False)
class PublishedDetails:
    """Details for one publication. ``known_until`` is when an absent ID stops being
    evidence that there is no such event; None if a calendar was not fully read."""

    by_id: Mapping[str, EventDetails]
    known_until: datetime | None


def publishable(
    details: CollectedDetails, published_ids: set[str], expiries: Sequence[datetime | None],
) -> PublishedDetails:
    """Keep details of published events; ``expiries`` has one entry per source."""
    known = [expiry for expiry in expiries if expiry is not None]
    return PublishedDetails(
        {item.occurrence_id: item for item in details.events if item.occurrence_id in published_ids},
        min(known) if details.complete and len(known) == len(expiries) else None,
    )


def _timestamp(instant: datetime) -> str:
    return instant.isoformat().replace("+00:00", "Z")


def event_document(details: EventDetails, expires_at: datetime) -> dict[str, object]:
    """The wire document described by ``event.schema.json``."""
    return {
        "version": 1,
        "source": "commutecompass",
        "id": details.occurrence_id,
        "observed_at": _timestamp(details.observed_at),
        "expires_at": _timestamp(expires_at),
        "location": details.location,
        "calendar_link": details.calendar_link,
        "guests": [
            {"email": guest.email, "name": guest.name, "response_status": guest.response_status}
            for guest in details.guests
        ],
        "series_id": details.series_id,
        "calendar_name": details.calendar_name,
        "description": details.description,
    }
