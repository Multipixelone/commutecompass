"""Private, immutable evidence shared by occurrence-bound companion reads."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Literal

from .evidence import as_utc
from .projection import Commitment, _normalize

BINDING = {"source", "version", "occurrence_id", "start_at", "end_at"}


@dataclass(frozen=True, slots=True)
class Protection:
    start_at: datetime
    end_at: datetime
    # Only tag the original replaceable approach to this occurrence. Never
    # assign its ID to merged spans, sleep, required returns or other events.
    occurrence_id: str | None = None


@dataclass(frozen=True, slots=True)
class TravelPolicy:
    """Server-selected policy for one target and one supported starting point."""

    origin_id: str
    occurrence_id: str
    buffer_seconds: int  # required early arrival
    entry_seconds: int = 0  # additional time to enter the destination


@dataclass(frozen=True, slots=True)
class VerifiedLeg:
    """Provider-backed door-to-door interval, including initial and transfer waits."""

    origin_id: str
    destination_id: str
    ready_at: datetime
    arrive_at: datetime


@dataclass(frozen=True, slots=True)
class CompanionEvidence:
    source: Literal["today", "outlook"]
    version: str
    observed_at: datetime
    expires_at: datetime
    commitments: tuple[Commitment, ...]
    covers: Callable[[datetime, datetime], bool]
    protections: tuple[Protection, ...] = ()
    evening_hour: int = 20
    policy: TravelPolicy | None = None
    legs: tuple[VerifiedLeg, ...] = ()
    # Verified calendar timing may outlive certainty about sleep or travel availability.
    timing_covers: Callable[[datetime, datetime], bool] | None = None


def instant(value: object) -> datetime:
    # Reject truncated fractions instead of allowing two bounds to compare equal.
    if not isinstance(value, str) or not re.fullmatch(
        r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
        r"(?:\.[0-9]{1,6})?(?:Z|[+-][0-9]{2}:[0-9]{2})", value,
    ):
        raise ValueError("invalid instant")
    return as_utc(datetime.fromisoformat(value))


def reference(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9_.:-]{1,128}", value):
        raise ValueError("invalid reference")
    return value


def validity(evidence: CompanionEvidence) -> dict[str, object]:
    return {
        "source": evidence.source, "version": evidence.version,
        "expires_at": as_utc(evidence.expires_at).isoformat().replace("+00:00", "Z"),
    }


def bind(
    request: dict[str, object], evidence: CompanionEvidence, now: datetime,
) -> Commitment:
    """Require an unambiguous, timed occurrence from the named live generation."""
    if (
        evidence.source not in ("today", "outlook") or request.get("source") != evidence.source
        or not evidence.version or request.get("version") != evidence.version
        or not as_utc(evidence.observed_at) <= as_utc(now) < as_utc(evidence.expires_at)
    ):
        raise ValueError("unavailable generation")
    key = reference(request.get("occurrence_id"))
    matches = [item for item in evidence.commitments if item.occurrence_id == key]
    if len(matches) != 1:
        raise ValueError("unavailable occurrence")
    item = _normalize(matches[0])
    timing_covers = evidence.timing_covers or evidence.covers
    if (
        item.start_at != instant(request.get("start_at"))
        or item.end_at != instant(request.get("end_at")) or item.prep_at is None
        or not timing_covers(item.start_at, item.end_at)
    ):
        raise ValueError("unverified occurrence")
    return item
