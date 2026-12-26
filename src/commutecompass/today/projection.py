"""Deterministic v1 projection of allowlisted, typed source evidence."""

import re
from collections.abc import Sequence
from dataclasses import KW_ONLY, dataclass
from datetime import datetime, timedelta
from typing import Literal
from zoneinfo import ZoneInfo

from commutecompass.timeutil import logical_day_window

from .evidence import AlarmEvidence, alarm_document, as_utc
from .sleep import DEFAULT_SLEEP_GOAL_MINUTES, sleep_opportunity, validate_sleep_goal_minutes

_TTL = timedelta(seconds=180)
MAX_FLEXIBLE_BLOCKS = 32
MAX_REVISION = 9_007_199_254_740_991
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
    return_confirmed: bool = False  # Private calendar evidence; never serialized directly.
    journey_end_at: datetime | None = None  # Private planned arrival; never serialized in Today.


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
    cancelled_ids: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class FlexibleBlock:
    """Time set aside for a chosen activity. Not a commitment; nothing plans around it."""

    occurrence_id: str
    start_at: datetime
    end_at: datetime
    _: KW_ONLY
    label: str | None = None


@dataclass(frozen=True, slots=True)
class BlocksObservation:
    """One complete read of the blocks calendar for ``covered_day``; empty means none."""

    observed_at: datetime
    expires_at: datetime
    covered_day: WakingDay
    blocks: tuple[FlexibleBlock, ...] = ()


@dataclass(frozen=True, slots=True)
class _Evidence:
    observed_at: datetime
    expires_at: datetime
    complete: bool
    commitments: tuple[Commitment, ...]
    cancelled_ids: tuple[str, ...] = ()


def _utc_boundary(boundary: datetime, zone: ZoneInfo) -> datetime:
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
    local_start, local_end = logical_day_window(now, zone=zone)
    start = _utc_boundary(local_start, zone)
    end = _utc_boundary(local_end, zone)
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
            or source.cancelled_ids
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
    for cancelled_id in source.cancelled_ids:
        if not isinstance(cancelled_id, str) or not cancelled_id:
            raise ValueError("invalid cancelled occurrence id")
    return _Evidence(observed, expires, complete, source.commitments, tuple(source.cancelled_ids))


def _normalize(commitment: Commitment) -> Commitment:
    start, end = as_utc(commitment.start_at), as_utc(commitment.end_at)
    prep = as_utc(commitment.prep_at) if commitment.prep_at is not None else None
    leave = as_utc(commitment.leave_at) if commitment.leave_at is not None else None
    journey_end = (
        as_utc(commitment.journey_end_at) if commitment.journey_end_at is not None else None
    )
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
    if not (
        mode == "in_person" and leave is not None and journey_end is not None
        and leave < journey_end <= start
    ):
        journey_end = None
    return Commitment(
        commitment.occurrence_id, start, end,
        label=commitment.label, mode=mode, prep_at=prep, leave_at=leave,
        journey_end_at=journey_end,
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
) -> tuple[dict[str, object], list[tuple[datetime, Commitment]], datetime | None]:
    configured: set[str] = set()
    evidence: list[_Evidence] = []
    cancelled: set[str] = set()
    commitments: dict[str, Commitment] = {}
    sleep_spans: list[tuple[datetime, Commitment]] = []
    for source in sources:
        if not source.source_id or source.source_id in configured:
            raise ValueError("source keys must be unique and nonempty")
        configured.add(source.source_id)
        record = _fresh_evidence(source, now, day)
        if record is None:
            continue
        evidence.append(record)
        cancelled.update(record.cancelled_ids)

    for record in evidence:
        for item in record.commitments:
            normalized = _normalize(item)
            if normalized.occurrence_id in cancelled:
                continue
            if normalized.end_at <= day.start:
                continue
            # Protect known boundaries even for incomplete commutes and spans
            # beyond this waking day; do not publish incomplete timing.
            begins = as_utc(item.prep_at or item.leave_at or item.start_at)
            sleep_spans.append((begins, normalized))
            if begins >= day.end:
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
    # Published commitments already exclude those ending at or before day.start.
    trailing_start = max((item.end_at for item in ordered), default=day.start) if complete else None
    return {
        "availability": availability,
        "observed_at": _timestamp(min((item.observed_at for item in evidence), default=None)),
        "expires_at": _timestamp(min((item.expires_at for item in evidence), default=None)),
        "commitments": [_commitment_document(item) for item in ordered],
        "usable_intervals": _intervals(day, ordered) if complete else [],
    }, sleep_spans, trailing_start


def _flexible_blocks(
    now: datetime, day: WakingDay, timeline_expires_at: object, observation: BlocksObservation,
) -> list[dict[str, object]] | None:
    """Wire blocks, or None if the evidence cannot last as long as the timeline.

    The timeline's expiry is the only deadline readers have for blocks. Blocks may
    not shorten it, so evidence that would run out sooner is omitted instead.
    """
    if not isinstance(timeline_expires_at, str):
        return None
    try:
        observed = as_utc(observation.observed_at)
        expires = min(as_utc(observation.expires_at), observed + _TTL)
        if (
            not observed <= now < expires or observation.covered_day != day
            or expires < datetime.fromisoformat(timeline_expires_at)
        ):
            return None
        rows: dict[str, tuple[datetime, datetime, str | None]] = {}
        for block in observation.blocks:
            start, end = as_utc(block.start_at), as_utc(block.end_at)
            if (
                not isinstance(block.occurrence_id, str) or not block.occurrence_id
                or (block.label is not None and not isinstance(block.label, str))
                or end <= start or block.occurrence_id in rows
            ):
                return None
            rows[block.occurrence_id] = start, end, block.label
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None  # Optional evidence cannot invalidate the timeline.
    ordered = sorted(
        (start, key, end, label) for key, (start, end, label) in rows.items()
        if end > day.start and start < day.end
    )
    return [
        {"id": key, "label": label, "start_at": _timestamp(start), "end_at": _timestamp(end)}
        for start, key, end, label in ordered[:MAX_FLEXIBLE_BLOCKS]
    ]


def project_today(
    now: datetime, timezone: str, sources: Sequence[SourceObservation], *,
    alarm: AlarmEvidence | None = None, sleep_goal_minutes: int = DEFAULT_SLEEP_GOAL_MINUTES,
    revision: int | None = None, blocks: BlocksObservation | None = None,
) -> dict[str, object]:
    """Assemble a v1 document without consulting a clock or upstream source.

    ``now`` is the UTC assembly instant (other aware input instants are
    normalized to UTC). Root expiry never renews branch deadlines. Sleep
    opportunity inherits the root, planned alarm and timeline deadlines.
    ``blocks`` only ever adds ``timeline.flexible_blocks``; nothing else reads it.
    """
    if revision is not None and (type(revision) is not int or not 1 <= revision <= MAX_REVISION):
        raise ValueError("invalid revision")
    goal_minutes = validate_sleep_goal_minutes(sleep_goal_minutes)
    now = as_utc(now)
    day = waking_day(now, timezone)
    timeline, sleep_spans, trailing_start = _timeline(day, now, sources)
    alarm_evidence = alarm or AlarmEvidence()
    alarm_state = alarm_document(now, alarm_evidence)
    anchor = alarm_evidence.day_anchor
    if (
        "day_anchor" in alarm_state
        and anchor is not None
        and as_utc(anchor.scheduled_at) < day.start
    ):
        del alarm_state["day_anchor"]
    document: dict[str, object] = {
        "version": 1,
        "source": "commutecompass",
        **({"revision": revision} if revision is not None else {}),
        "observed_at": _timestamp(now),
        "expires_at": _timestamp(min(now + _TTL, day.end)),
        "timezone": timezone,
        "waking_day": {"start": _timestamp(day.start), "end": _timestamp(day.end)},
        "timeline": timeline,
        "alarm": alarm_state,
    }
    opportunity = None
    if timeline["availability"] in ("available", "partial"):
        opportunity = sleep_opportunity(
            now, day.end, alarm_state["planned"], sleep_spans,
            timeline_partial=timeline["availability"] == "partial", goal_minutes=goal_minutes,
        )
        if opportunity is not None:
            document["sleep_opportunity"] = opportunity
    if trailing_start is not None:
        end = day.end
        boundary: Literal["sleep", "day_end"] = "day_end"
        if opportunity is not None:
            ideal_at = opportunity["ideal_at"]
            assert isinstance(ideal_at, str)
            ideal = datetime.fromisoformat(ideal_at)
            if ideal < end:
                end, boundary = ideal, "sleep"
        if trailing_start < end:
            timeline["trailing_interval"] = {
                "start": _timestamp(trailing_start), "end": _timestamp(end), "boundary": boundary,
            }
    if blocks is not None:
        flexible = _flexible_blocks(now, day, timeline["expires_at"], blocks)
        if flexible is not None:
            timeline["flexible_blocks"] = flexible
    return document
