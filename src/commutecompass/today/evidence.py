"""Independent alarm observations, with no alarm-control capability."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Literal

from commutecompass.alarm_contract import status_freshness_budget


def as_utc(value: datetime) -> datetime:
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("expected an aware datetime")
    return value.astimezone(UTC)

TTL = timedelta(seconds=180)
AlarmKind = Literal["wake", "nap"]


@dataclass(frozen=True, slots=True)
class PlannedObservation:
    observed_at: datetime
    expires_at: datetime
    state: Literal["scheduled", "none", "disabled"]
    kind: AlarmKind | None = None
    wake_at: datetime | None = None
    deadline_at: datetime | None = None
    final_alarm_at: datetime | None = None  # scheduled final phase, not observed playback


@dataclass(frozen=True, slots=True)
class PhoneObservation:
    """An independently attributable acknowledgement of this selected schedule."""

    observed_at: datetime
    expires_at: datetime
    kind: AlarmKind
    selected_wake_at: datetime
    acknowledged_at: datetime  # acknowledged target, not when the phone observed it


@dataclass(frozen=True, slots=True)
class PlaybackObservation:
    """An atomic observation of the daemon's *current* session and ring."""

    observed_at: datetime
    expires_at: datetime
    mode: Literal["idle", "ringing", "snoozed"]
    audio_failed: bool
    poll_seconds: int
    session_id: str | None = None
    ring_id: str | None = None
    original_at: datetime | None = None
    checked_at: datetime | None = None
    player: Literal["starting", "running", "stopped", "failed"] | None = None


@dataclass(frozen=True, slots=True)
class WakeTargetObservation:
    """Informational legacy wake helper while alarm selection is disabled."""

    observed_at: datetime
    expires_at: datetime
    wake_at: datetime
    skip_verified: bool


@dataclass(frozen=True, slots=True)
class DayAnchorObservation:
    """The scheduled origin of a daemon wake session, not an actual wake."""

    observed_at: datetime
    expires_at: datetime
    scheduled_at: datetime


@dataclass(frozen=True, slots=True)
class AlarmEvidence:
    planned: PlannedObservation | None = None
    phone: PhoneObservation | None = None
    playback: PlaybackObservation | None = None
    wake_target: WakeTargetObservation | None = None
    day_anchor: DayAnchorObservation | None = None


def _iso(instant: datetime | None) -> str | None:
    return as_utc(instant).isoformat().replace("+00:00", "Z") if instant is not None else None


def _fresh(
    now: datetime, observed: datetime, expires: datetime, *, deadline: datetime | None = None,
) -> dict[str, object] | None:
    observed, expires = as_utc(observed), as_utc(expires)
    if observed > now or expires <= observed:
        raise ValueError("invalid alarm observation")
    expires = min(expires, observed + TTL)
    if deadline is not None:
        expires = min(expires, deadline)
    if now >= expires:
        return None
    return {"observed_at": _iso(observed), "expires_at": _iso(expires)}


def _planned(now: datetime, item: PlannedObservation | None) -> dict[str, object] | None:
    if item is None:
        return None
    if item.state == "scheduled":
        if item.kind not in ("wake", "nap") or item.wake_at is None:
            raise ValueError("missing selected alarm")
        if item.deadline_at is not None and as_utc(item.deadline_at) < as_utc(item.wake_at):
            raise ValueError("invalid alarm deadline")
    elif item.state not in ("none", "disabled") or any(
        value is not None for value in (item.kind, item.wake_at, item.deadline_at)
    ):
        raise ValueError("unexpected selected alarm")
    fresh = _fresh(now, item.observed_at, item.expires_at)
    if fresh is None:
        return None
    result: dict[str, object] = {
        **fresh, "state": item.state, "kind": item.kind,
        "wake_at": _iso(item.wake_at), "deadline_at": _iso(item.deadline_at),
    }
    if item.state == "scheduled" and item.kind == "wake" and item.wake_at is not None:
        final = _planned_final(now, item.wake_at, item.deadline_at, item.final_alarm_at)
        if final is not None:
            result["final_alarm_at"] = final
    return result


def _planned_final(
    now: datetime, wake_at: datetime, deadline_at: datetime | None, final_at: datetime | None,
) -> str | None:
    if final_at is None:
        return None
    try:
        final = as_utc(final_at)
        if final < now or final < as_utc(wake_at):
            return None
        if deadline_at is not None and final > as_utc(deadline_at):
            return None
        return _iso(final)
    except (ValueError, TypeError, OverflowError):
        return None  # Optional evidence cannot invalidate a valid plan.


def _phone(
    now: datetime, item: PhoneObservation | None, plan: dict[str, object] | None,
) -> dict[str, object] | None:
    if item is None:
        return None
    fresh = _fresh(now, item.observed_at, item.expires_at)
    target = _iso(item.selected_wake_at)
    if fresh is None or plan is None or plan["kind"] != item.kind or plan["wake_at"] != target:
        return None
    acknowledged = _iso(item.acknowledged_at)
    return {**fresh, "state": "confirmed" if acknowledged == target else "mismatch",
            "wake_at": acknowledged}


def playback_deadline(item: PlaybackObservation) -> datetime:
    """Limit the status by the checked-at budget too when it claims running audio."""
    budget = status_freshness_budget(item.poll_seconds)
    deadline = as_utc(item.observed_at) + budget
    if item.mode == "ringing" and item.player == "running" and not item.audio_failed:
        if item.checked_at is None:
            raise ValueError("missing playback check")
        deadline = min(deadline, as_utc(item.checked_at) + budget)
    return min(deadline, as_utc(item.expires_at))


def _playback(now: datetime, item: PlaybackObservation | None) -> dict[str, object] | None:
    if item is None:
        return None
    if type(item.audio_failed) is not bool or type(item.poll_seconds) is not int:
        raise ValueError("invalid daemon observation")
    if item.poll_seconds <= 0:
        raise ValueError("invalid daemon poll period")
    observed = as_utc(item.observed_at)
    if item.mode == "idle" and not item.audio_failed:
        state = "idle"
    elif item.mode == "snoozed" and item.session_id and item.original_at and not item.audio_failed:
        state = "snoozed"
    elif item.audio_failed and item.player != "running":
        state = "failed"
    elif item.mode == "ringing" and item.player == "running" and not item.audio_failed:
        if not item.session_id or not item.ring_id or item.original_at is None or item.checked_at is None:
            return None
        checked = as_utc(item.checked_at)
        if not as_utc(item.original_at) <= checked <= observed:
            raise ValueError("invalid playback check time")
        state = "running"
    else:
        return None
    if item.original_at is not None and as_utc(item.original_at) > observed:
        raise ValueError("future playback origin")
    if item.checked_at is not None and as_utc(item.checked_at) > observed:
        raise ValueError("future playback check")
    fresh = _fresh(now, observed, item.expires_at, deadline=playback_deadline(item))
    if fresh is None:
        return None
    return {**fresh, "state": state, "session_id": item.session_id, "ring_id": item.ring_id,
            "original_at": _iso(item.original_at), "checked_at": _iso(item.checked_at)}


def _wake_target(
    now: datetime, item: WakeTargetObservation | None, plan: dict[str, object] | None,
) -> dict[str, object] | None:
    if item is None or plan is None or plan["state"] != "disabled":
        return None
    if type(item.skip_verified) is not bool:
        return None
    try:
        wake = as_utc(item.wake_at)
        if wake <= now:
            return None
        fresh = _fresh(now, item.observed_at, item.expires_at, deadline=wake)
    except (ValueError, TypeError, OverflowError):
        return None  # Optional evidence cannot invalidate the other branches.
    if fresh is None or fresh["observed_at"] != plan["observed_at"]:
        return None
    return {**fresh, "wake_at": _iso(wake), "deadline_at": None, "skip_verified": item.skip_verified}


def _day_anchor(now: datetime, item: DayAnchorObservation | None) -> dict[str, object] | None:
    if not isinstance(item, DayAnchorObservation):
        return None
    try:
        scheduled = as_utc(item.scheduled_at)
        if scheduled > as_utc(item.observed_at):
            return None
        fresh = _fresh(now, item.observed_at, item.expires_at)
    except (ValueError, TypeError, OverflowError):
        return None
    return {**fresh, "scheduled_at": _iso(scheduled)} if fresh is not None else None


def alarm_document(now: datetime, evidence: AlarmEvidence) -> dict[str, object]:
    unknown = {"state": "unknown", "observed_at": None, "expires_at": None}
    plan = _planned(now, evidence.planned)
    document: dict[str, object] = {
        "planned": plan or {**unknown, "kind": None, "wake_at": None, "deadline_at": None},
        "phone": _phone(now, evidence.phone, plan) or {**unknown, "wake_at": None},
        "playback": _playback(now, evidence.playback) or {
            **unknown, "session_id": None, "ring_id": None,
            "original_at": None, "checked_at": None,
        },
    }
    target = _wake_target(now, evidence.wake_target, plan)
    if target is not None:
        document["wake_target"] = target
    anchor = _day_anchor(now, evidence.day_anchor)
    if anchor is not None:
        document["day_anchor"] = anchor
    return document
