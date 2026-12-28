"""Durable one-shot manual wake intent and last successful alarm publication.

Deadlines are departure/ready-by instants, not wake instants. Only a caller
selecting a real schedule should bind intent; merely computing a preview must
not bind it. All persisted identities and comparisons use UTC instants.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from commutecompass.alarm_contract import validate_manual_snoozes
from commutecompass.config import Config
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ


@dataclass(frozen=True)
class ManualWake:
    deadline_at: datetime
    force: bool = False
    manual_snoozes: int | None = None

    # A loaded intent carries its durable identity without changing value equality.
    _version: int | None = field(default=None, repr=False, compare=False, kw_only=True)

    def __post_init__(self) -> None:
        if self.manual_snoozes is not None:
            validate_manual_snoozes(self.manual_snoozes)


def _aware(value: datetime) -> datetime:
    if value.utcoffset() is None:
        raise ValueError("alarm timestamps must be timezone-aware")
    return value.astimezone(UTC)


def _store(config: Config, *, initialize: bool = True) -> Store:
    store = Store(config.paths.db_path)
    if initialize:
        store.init_schema()
    return store


def load_manual(config: Config, now: datetime, *, dry_run: bool = False) -> ManualWake | None:
    """Load live intent, expiring deadline <= now (without writes in dry-run)."""
    _aware(now)
    value = _store(config, initialize=not dry_run).load_alarm_manual(now, dry_run=dry_run)
    return ManualWake(value[0].astimezone(NYC_TZ), value[1], value[3], _version=value[2]) if value else None


def save_manual(config: Config, manual: ManualWake) -> None:
    """Replace intent, invalidating any previous wake binding even for equal values."""
    _aware(manual.deadline_at)
    _store(config).save_alarm_manual(manual.deadline_at, manual.force, manual.manual_snoozes)


def clear_manual(config: Config) -> None:
    """Forget manual intent, leaving publication history intact."""
    _store(config).clear_alarm_manual()


def load_last_publish(config: Config) -> dict[str, object] | None:
    """Load the last successful caller-serialized result without writing anything."""
    return _store(config, initialize=False).load_alarm_last_publish()


def _published_early_morning(payload: dict[str, object], now: datetime) -> date | None:
    """Identify an elapsed automatic wake before its civil morning's 04:00."""
    from commutecompass.timeutil import logical_day_window

    if (payload.get("deadline_source") or payload.get("source")) not in ("calendar", "fallback"):
        return None
    try:
        wake = _aware(datetime.fromisoformat(str(payload["wake_at"])))
        morning = date.fromisoformat(str(payload.get("morning") or payload["day"]))
        if not payload.get("morning"):
            anchor = payload.get("event_start_at") or payload.get("deadline_at") or payload["wake_at"]
            anchor_day = _aware(datetime.fromisoformat(str(anchor))).astimezone(NYC_TZ).date()
            morning = max(morning, anchor_day)
        _, boundary = logical_day_window(datetime.combine(morning, time.min, NYC_TZ))
        return morning if wake <= _aware(now) and wake < boundary.astimezone(UTC) else None
    except (KeyError, TypeError, ValueError):
        return None


def elapsed_early_morning(payload: dict[str, object], now: datetime) -> date | None:
    """Read a bounded watermark and fold in the current successful publication."""
    dates = [_published_early_morning(payload, now)]
    try:
        dates.append(date.fromisoformat(str(payload.get("elapsed_early_morning"))))
    except ValueError:
        pass
    return max((d for d in dates if d is not None), default=None)


def save_last_publish(
    config: Config, payload: dict[str, object], *, observed_at: datetime | None = None,
) -> None:
    """Record a successful publish, preserving an elapsed early wake on replacement."""
    if observed_at is None:
        _store(config).save_alarm_last_publish(payload)
        return

    store = _store(config)
    with store._connect() as conn:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT last_publish_json FROM alarm_state WHERE id = 1").fetchone()
        if row is not None and row[0] is not None:
            try:
                old = json.loads(row[0])
                elapsed = (
                    elapsed_early_morning(old, observed_at)
                    if isinstance(old, dict)
                    and old.get("travel_generation", "") == payload.get("travel_generation", "")
                    else None
                )
            except ValueError:
                elapsed = None
            if elapsed is not None:
                payload = {**payload, "elapsed_early_morning": elapsed.isoformat()}
        conn.execute("""
            INSERT INTO alarm_state (id, last_publish_json) VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET last_publish_json = excluded.last_publish_json
        """, (json.dumps(payload, allow_nan=False),))


def bind_manual(
    config: Config,
    wake_at: datetime,
    deadline_at: datetime,
    *,
    expected_manual: ManualWake | None = None,
) -> None:
    """Bind a selected schedule only if the observed manual intent is still current.

    Pass the exact ``load_manual`` result observed before publishing as
    ``expected_manual``. Its version rejects even identical replacements during
    publication. ``deadline_at`` may be an earlier calendar deadline from the
    same civil morning, regardless of the appointment's planning-day owner.

    Legacy callers without a loaded identity can only bind an exact matching
    deadline. They cannot detect an identical replacement during publication.
    A supplied but unversioned ManualWake is not a valid identity and cannot bind.
    """
    _aware(wake_at)
    _aware(deadline_at)
    if expected_manual is not None and expected_manual._version is None:
        return
    _store(config).bind_alarm_manual(
        wake_at,
        deadline_at,
        expected_deadline_at=expected_manual.deadline_at if expected_manual else None,
        expected_version=expected_manual._version if expected_manual else None,
    )


def clear_manual_for_wake(config: Config, wake_at: datetime) -> bool:
    """Consume only intent still bound to this completed absolute wake instant."""
    _aware(wake_at)
    return _store(config).clear_alarm_manual_for_wake(wake_at)


def _wall_time(value: str) -> time:
    value = value.strip().lower()
    match = re.fullmatch(r"([0-9]{1,2})(?::([0-9]{2}))?\s*(am|pm)", value)
    if match:
        hour, minute, period = match.groups()
        if not 1 <= int(hour) <= 12:
            raise ValueError("12-hour clock hour must be between 1 and 12")
        return time(int(hour) % 12 + (12 if period == "pm" else 0), int(minute or 0))
    if re.fullmatch(r"[0-9]{2}:[0-9]{2}", value):
        return time.fromisoformat(value)
    raise ValueError("manual deadline must be HH:MM or a time such as 9am/9:30am")


def _occurrences(day: date, wall: time, zone: ZoneInfo) -> list[datetime]:
    """Validate a local wall time by UTC round-trip; preserve both fold instants."""
    naive = datetime.combine(day, wall)
    candidates: dict[datetime, datetime] = {}
    for fold in (0, 1):
        candidate = naive.replace(tzinfo=zone, fold=fold)
        instant = candidate.astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == naive:
            candidates[instant] = candidate
    if not candidates:
        raise ValueError(f"manual deadline falls in an {zone.key} DST gap")
    return [candidates[instant] for instant in sorted(candidates)]


def parse_manual_deadline(
    value: str, date_value: date | None, now: datetime, *, zone: ZoneInfo = NYC_TZ,
) -> datetime:
    """Parse a local wall time into a strictly future departure deadline.

    With no date, select today's next absolute occurrence (including the second
    fall-back occurrence), otherwise tomorrow's. Explicit dates never roll
    forward and select the earliest still-future fold occurrence. DST gaps are
    rejected rather than silently normalized. Dates here are civil dates;
    logical planning dates are derived from the resulting instant when binding.
    """
    now_utc = _aware(now)
    wall = _wall_time(value)
    day = date_value if date_value is not None else now.astimezone(zone).date()
    for candidate in _occurrences(day, wall, zone):
        if candidate.astimezone(UTC) > now_utc:
            return candidate
    if date_value is not None:
        raise ValueError("manual deadline must be in the future")
    return _occurrences(day + timedelta(days=1), wall, zone)[0]
