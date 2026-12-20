"""Deterministic v1 projection of allowlisted, typed source evidence."""

import re
from collections.abc import Sequence
from dataclasses import KW_ONLY, dataclass
from datetime import UTC, date, datetime, time, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

_TTL = timedelta(seconds=180)
_DAY_START = time(4)
_ZONE_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_.+-]*(?:/[A-Za-z_][A-Za-z0-9_.+-]*)*")

Mode = Literal["in_person", "remote", "unknown"]


@dataclass(frozen=True, slots=True)
class WakingDay:
    """Half-open range of instants, returned in UTC by :func:`waking_day`."""

    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class Commitment:
    """One occurrence with an opaque, stable ID and optional display-safe label.

    Never pass raw provider IDs, event/location data or descriptions. A missing
    preparation or required departure makes timing unknown. Use the buffered
    departure deadline for ``leave_at``, not the vehicle departure instant.
    """

    occurrence_id: str
    start_at: datetime
    end_at: datetime
    _: KW_ONLY
    label: str | None = None
    mode: Mode = "unknown"
    prep_at: datetime | None = None
    leave_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SourceObservation:
    """One record per configured source; ``source_id`` is never serialized.

    ``covered_day`` attests complete event AND preparation overlap coverage for
    that specific waking day, including preparations for events beyond its end.
    None supplies no completeness attestation. Null observation and expiry,
    with no records or coverage, represent failure or missing evidence. The
    deadline must include all underlying evidence used by this source record.
    """

    source_id: str
    observed_at: datetime | None
    expires_at: datetime | None
    _: KW_ONLY
    commitments: tuple[Commitment, ...] = ()
    covered_day: WakingDay | None = None


@dataclass(frozen=True, slots=True)
class _Evidence:
    observed_at: datetime
    expires_at: datetime
    complete: bool
    commitments: tuple[Commitment, ...]


def as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected an aware datetime")
    return value.astimezone(UTC)


def _utc_boundary(day: date, zone: ZoneInfo) -> datetime:
    # Resolve each local 04:00 separately; calendar arithmetic in UTC is wrong
    # across DST. If 04:00 itself repeats, use its first occurrence consistently.
    boundary = datetime.combine(day, _DAY_START, zone)
    utc_boundary = as_utc(boundary)
    if utc_boundary.astimezone(zone).replace(tzinfo=None) != boundary.replace(tzinfo=None):
        raise ValueError("waking-day boundary does not exist in this zone")
    return utc_boundary


def waking_day(now: datetime, timezone: str) -> WakingDay:
    """Resolve the local [04:00, next 04:00) containing ``now``, in UTC."""
    if (
        not _ZONE_KEY.fullmatch(timezone) or timezone in ("localtime", "posixrules")
        or timezone.startswith(("posix/", "right/"))
    ):
        raise ValueError("invalid time zone")
    zone = ZoneInfo(timezone)
    now = as_utc(now)
    day = now.astimezone(zone).date()
    start = _utc_boundary(day, zone)
    if now < start:
        day -= timedelta(days=1)
        start = _utc_boundary(day, zone)
    end = _utc_boundary(day + timedelta(days=1), zone)
    if not start <= now < end:
        raise ValueError("instant is not in waking day")
    return WakingDay(start, end)


def _timestamp(instant: datetime | None) -> str | None:
    return instant.isoformat().replace("+00:00", "Z") if instant is not None else None


def _fresh_evidence(source: SourceObservation, now: datetime, day: WakingDay) -> _Evidence | None:
    if source.observed_at is None or source.expires_at is None:
        if (
            source.observed_at is not None or source.expires_at is not None
            or source.commitments or source.covered_day is not None
        ):
            raise ValueError("inconsistent missing source evidence")
        return None
    observed = as_utc(source.observed_at)
    expires = min(as_utc(source.expires_at), observed + _TTL)
    if observed > now or expires <= observed:
        raise ValueError("invalid source freshness")
    if now >= expires:
        return None
    complete = False
    if source.covered_day is not None:
        coverage = WakingDay(as_utc(source.covered_day.start), as_utc(source.covered_day.end))
        if coverage.end <= coverage.start:
            raise ValueError("invalid source coverage bounds")
        complete = coverage == day
    return _Evidence(observed, expires, complete, source.commitments)


def _normalize(commitment: Commitment) -> Commitment:
    start, end = as_utc(commitment.start_at), as_utc(commitment.end_at)
    prep = as_utc(commitment.prep_at) if commitment.prep_at is not None else None
    leave = as_utc(commitment.leave_at) if commitment.leave_at is not None else None
    mode = commitment.mode
    if (
        not isinstance(commitment.occurrence_id, str) or not commitment.occurrence_id
        or (commitment.label is not None and not isinstance(commitment.label, str))
        or end <= start or mode not in ("in_person", "remote", "unknown")
        or (prep is not None and prep > start) or (leave is not None and leave > start)
        or (prep is not None and leave is not None and prep > leave)
        or (mode == "remote" and leave is not None)
    ):
        raise ValueError("invalid commitment evidence")
    if mode == "unknown" or prep is None or (mode == "in_person" and leave is None):
        prep, leave = None, None
    return Commitment(
        commitment.occurrence_id, start, end,
        label=commitment.label, mode=mode, prep_at=prep, leave_at=leave,
    )


def _intervals(day: WakingDay, commitments: Sequence[Commitment]) -> list[dict[str, object]]:
    # The furthest protected end so far folds overlapping/nested protections
    # together. Anchor a gap only to the first upcoming preparation, never to
    # day end. Break simultaneous preparation ties by stable occurrence ID.
    protections = sorted(
        (item.prep_at, item.occurrence_id, item.end_at)
        for item in commitments if item.prep_at is not None
    )
    result: list[dict[str, object]] = []
    cursor = day.start
    for prep, occurrence_id, end in protections:
        if cursor < prep < day.end:
            result.append({
                "start": _timestamp(cursor), "end": _timestamp(prep), "before_id": occurrence_id,
            })
        cursor = max(cursor, end)
    return result


def _commitment_document(item: Commitment) -> dict[str, object]:
    return {
        "id": item.occurrence_id,
        "label": item.label,
        "start_at": _timestamp(item.start_at),
        "end_at": _timestamp(item.end_at),
        "mode": item.mode,
        "timing": "known" if item.prep_at is not None else "unknown",
        "prep_at": _timestamp(item.prep_at),
        "leave_at": _timestamp(item.leave_at),
    }


def _timeline(
    day: WakingDay, now: datetime, sources: Sequence[SourceObservation],
) -> dict[str, object]:
    configured: set[str] = set()
    evidence: list[_Evidence] = []
    commitments: dict[str, Commitment] = {}
    for source in sources:
        if not source.source_id or source.source_id in configured:
            raise ValueError("source keys must be unique and nonempty")
        configured.add(source.source_id)
        record = _fresh_evidence(source, now, day)
        if record is None:
            continue
        evidence.append(record)
        for item in record.commitments:
            normalized = _normalize(item)
            # Even an incomplete commute may have an observed prep or departure
            # that puts it in the day. Use it for membership but do not publish
            # any boundary unless the full timing is known.
            begins = item.prep_at or item.leave_at or item.start_at
            if not (as_utc(begins) < day.end and day.start < normalized.end_at):
                continue
            if normalized.occurrence_id in commitments:
                raise ValueError("duplicate occurrence")
            commitments[normalized.occurrence_id] = normalized

    ordered = sorted(commitments.values(), key=lambda item: (item.start_at, item.occurrence_id))
    complete = (
        bool(evidence) and len(evidence) == len(configured)
        and all(record.complete for record in evidence)
        and all(item.prep_at is not None for item in ordered)
    )
    availability = "available" if complete else "partial" if evidence else "unavailable"
    return {
        "availability": availability,
        "observed_at": _timestamp(min((item.observed_at for item in evidence), default=None)),
        "expires_at": _timestamp(min((item.expires_at for item in evidence), default=None)),
        "commitments": [_commitment_document(item) for item in ordered],
        "usable_intervals": _intervals(day, ordered) if complete else [],
    }


def project_today(
    now: datetime, timezone: str, sources: Sequence[SourceObservation],
) -> dict[str, object]:
    """Assemble a v1 document without consulting a clock or upstream source.

    ``now`` is the UTC assembly instant (other aware input instants are
    normalized to UTC). Root expiry never renews branch deadlines.
    """
    now = as_utc(now)
    day = waking_day(now, timezone)
    unknown = {"state": "unknown", "observed_at": None, "expires_at": None}
    return {
        "version": 1,
        "source": "commutecompass",
        "observed_at": _timestamp(now),
        "expires_at": _timestamp(min(now + _TTL, day.end)),
        "timezone": timezone,
        "waking_day": {"start": _timestamp(day.start), "end": _timestamp(day.end)},
        "timeline": _timeline(day, now, sources),
        "alarm": {
            "planned": {**unknown, "kind": None, "wake_at": None, "deadline_at": None},
            "phone": {**unknown, "wake_at": None},
            "playback": {
                **unknown, "session_id": None, "ring_id": None,
                "original_at": None, "checked_at": None,
            },
        },
    }
