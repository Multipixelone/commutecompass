"""Flexible blocks: a separate calendar shown in Today but never planned around."""

from collections.abc import Callable, Mapping
from datetime import datetime

from commutecompass.config import CalendarSpec

from .calendar import MAX_EVENTS, MAX_PAGES, _display_label, _occurrence_id, decode_event
from .evidence import TTL, as_utc
from .projection import BlocksObservation, FlexibleBlock, WakingDay

_MAX_TOKEN_CHARS = 4096


def observe_blocks(
    calendar: CalendarSpec, day: WakingDay, *,
    fetch_page: Callable[[datetime, datetime, str | None], object], clock: Callable[[], datetime],
) -> BlocksObservation | None:
    """Every timed block overlapping ``day``, or None if any part could not be read."""
    observed = as_utc(clock())
    try:
        blocks = _read(calendar, day, fetch_page)
    except Exception:  # noqa: BLE001 - optional evidence; never log provider payloads
        return None
    return BlocksObservation(observed, observed + TTL, day, blocks)


def _read(
    calendar: CalendarSpec, day: WakingDay,
    fetch_page: Callable[[datetime, datetime, str | None], object],
) -> tuple[FlexibleBlock, ...]:
    blocks: dict[str, FlexibleBlock] = {}
    cancelled: set[str] = set()
    seen_tokens: set[str] = set()
    token: str | None = None
    count = 0
    for _ in range(MAX_PAGES):
        page = fetch_page(day.start, day.end, token)
        items = page.get("items") if isinstance(page, Mapping) else None
        if not isinstance(page, Mapping) or not isinstance(items, list):
            raise TypeError("invalid blocks page")
        count += len(items)
        if count > MAX_EVENTS:
            raise ValueError("too many blocks")
        for item in items:
            event = decode_event(item, calendar)  # Raises on an unusable item.
            if event is None:  # Cancelled or all-day.
                if item.get("status") == "cancelled":
                    cancelled.add(_occurrence_id(calendar.id, item["id"]))
                continue
            block = FlexibleBlock(
                _occurrence_id(calendar.id, event.id), as_utc(event.start), as_utc(event.end),
                label=_display_label(item.get("summary")),
            )
            if block.occurrence_id in blocks:
                # The list changed while paging, so something may also be missing.
                raise ValueError("duplicate block")
            blocks[block.occurrence_id] = block
        next_token = page.get("nextPageToken")
        if next_token is None:
            return tuple(
                block for key, block in blocks.items()
                if key not in cancelled and block.end_at > day.start and block.start_at < day.end
            )
        if (
            not isinstance(next_token, str) or not next_token or next_token in seen_tokens
            or len(next_token) > _MAX_TOKEN_CHARS
        ):
            raise ValueError("invalid blocks page token")
        seen_tokens.add(next_token)
        token = next_token
    raise ValueError("too many blocks pages")
