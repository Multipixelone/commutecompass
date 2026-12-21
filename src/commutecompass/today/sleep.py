"""Conservative sleep timing from an already projected wake and calendar evidence."""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .projection import Commitment

DEFAULT_SLEEP_GOAL_MINUTES = 480
_MAX_WAKE_LEAD = timedelta(hours=26)


def validate_sleep_goal_minutes(value: object) -> int:
    if type(value) is not int or not 1 <= value <= 1440:
        raise ValueError("Today sleep_goal_minutes must be an integer from 1 to 1440")
    return value


def sleep_opportunity(
    now: datetime, day_end: datetime, planned: object,
    spans: Sequence[tuple[datetime, Commitment]], *,
    timeline_partial: bool, goal_minutes: int,
) -> dict[str, object] | None:
    """Use the fresh scheduled wake, never a nap, disabled target or final deadline."""
    if not isinstance(planned, dict) or planned["state"] != "scheduled" or planned["kind"] != "wake":
        return None
    wake_at = planned["wake_at"]
    assert isinstance(wake_at, str)
    wake = datetime.fromisoformat(wake_at)
    if not timedelta(0) < wake - now <= _MAX_WAKE_LEAD:
        return None

    ideal = wake - timedelta(minutes=goal_minutes)
    start = max(ideal, now)
    limited = timeline_partial or wake > day_end
    for begins, item in spans:
        if begins < wake:
            start = max(start, item.end_at)
            # In-person and unknown modes lack return-travel evidence. Do not
            # infer when the user is home, or add an estimated travel buffer.
            limited = limited or item.mode != "remote"
    if start >= wake:
        return None
    return {
        "version": 1,
        "goal_minutes": goal_minutes,
        "ideal_at": ideal.isoformat().replace("+00:00", "Z"),
        "start_at": start.isoformat().replace("+00:00", "Z"),
        "end_at": wake_at,
        "limited": limited,
    }
