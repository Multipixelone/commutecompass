"""Private immutable availability evidence and provider-free duration searches."""

from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta

from commutecompass.config import Config

from .evidence import as_utc
from .projection import Commitment, WakingDay, waking_day
from .snapshot import SnapshotContext

ZONE = "America/New_York"
Span = tuple[datetime, datetime]


def horizon(now: datetime) -> tuple[WakingDay, ...]:
    days = [waking_day(now, ZONE)]
    for _ in range(13):
        days.append(waking_day(days[-1].end, ZONE))
    return tuple(days)


def merge(spans: Iterable[Span]) -> tuple[Span, ...]:
    result: list[Span] = []
    for start, end in sorted((as_utc(a), as_utc(b)) for a, b in spans):
        if start >= end:
            raise ValueError("invalid outlook interval")
        if result and start <= result[-1][1]:
            result[-1] = result[-1][0], max(result[-1][1], end)
        else:
            result.append((start, end))
    return tuple(result)


def _gaps(start: datetime, end: datetime, spans: tuple[Span, ...]) -> Iterator[Span]:
    for left, right in spans:
        if left >= end:
            break
        if left > start:
            yield start, left
        start = max(start, right)
        if start >= end:
            return
    if start < end:
        yield start, end


def _iso(instant: datetime) -> str:
    return as_utc(instant).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class Outlook:
    """Activity checks add all commitments *except* their substituted target.

    Keep those spans separate from protections so substituting one commute
    never erases a nested occurrence, return home, sleep or flexible block.
    """

    version: str
    observed_at: datetime
    expires_at: datetime
    context: SnapshotContext
    commitments: tuple[Commitment, ...]
    protections: tuple[Span, ...]
    unknown: tuple[Span, ...] = ()

    def _in_horizon(self, start: datetime, end: datetime) -> bool:
        return (
            not self.context.traveling and not self.context.rearm_pending
            and self.context.timezone == ZONE
            and as_utc(self.observed_at) < as_utc(self.expires_at)
            and as_utc(self.observed_at) <= start < end <= horizon(self.observed_at)[-1].end
        )

    def timing_covers(self, start: datetime, end: datetime) -> bool:
        """Calendar coverage for an occurrence or its anchor through that occurrence's end.

        Collection requires every calendar page. Only verified timings enter
        commitments; the caller binds the exact ID, bounds and live generation.
        A sleep or travel gap is not evidence that a scheduled time changed.
        """
        start, end = as_utc(start), as_utc(end)
        return self._in_horizon(start, end) and any(
            as_utc(item.end_at) == end and item.prep_at is not None
            and max(start, as_utc(item.prep_at)) <= as_utc(item.start_at) < end
            for item in self.commitments
        )

    def covers(self, start: datetime, end: datetime) -> bool:
        """Availability evidence, not free time. The socket checks live freshness."""
        start, end = as_utc(start), as_utc(end)
        return self._in_horizon(start, end) and not any(
            a < end and b > start for a, b in merge(self.unknown)
        )

    def document(self, now: datetime, minutes: int = 1) -> dict[str, object]:
        now = as_utc(now)
        days = horizon(self.observed_at)
        if type(minutes) is not int or minutes <= 0:
            raise ValueError("expected positive elapsed minutes")
        if (not as_utc(self.observed_at) <= now < min(as_utc(self.expires_at), days[0].end)
                or self.context.traveling or self.context.rearm_pending
                or self.context.timezone != ZONE):
            raise ValueError("outlook unavailable")
        unknown = merge(self.unknown)
        busy = list(self.protections)
        for item in self.commitments:
            if item.prep_at is None:
                raise ValueError("missing verified timing")
            busy.append((item.prep_at, item.end_at))
        excluded = merge([*busy, *unknown])
        rows = []
        for day in days:
            start = max(now, day.start)
            coverage = "complete"
            if any(a < day.end and b > start for a, b in unknown):
                coverage = "partial" if any(_gaps(start, day.end, unknown)) else "unknown"
            rows.append({
                "start_at": _iso(day.start), "end_at": _iso(day.end), "coverage": coverage,
                "windows": [
                    {"start_at": _iso(a), "end_at": _iso(b)}
                    for a, b in _gaps(start, day.end, excluded)
                    if (b - a) // timedelta(minutes=1) >= minutes
                ],
            })
        return {
            "version": 1, "forecast_id": self.version, "timezone": ZONE,
            "observed_at": _iso(self.observed_at), "expires_at": _iso(self.expires_at),
            "days": rows,
        }


def collect_outlook(
    config: Config, leads: dict[str, timedelta], blocks_calendar_id: str | None,
    context: SnapshotContext, clock: Callable[[], datetime],
) -> Outlook:
    # Only the isolated refresh worker needs provider adapters.
    from .outlook_collect import collect

    return collect(config, leads, blocks_calendar_id, context, clock)
