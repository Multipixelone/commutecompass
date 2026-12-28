"""Allowlisted HA observations from a single, read-only state response."""

import json
import re
from datetime import datetime, timedelta
from typing import Any

from commutecompass.alarm_contract import (
    MANUAL_SNOOZE_SECONDS,
    _reject_duplicates,
    parse_schedule,
    parse_utc,
    status_freshness_budget,
)
from commutecompass.alarm_daemon import _helper_time, _manual_policy
from commutecompass.config import AlarmConfig

from .evidence import (
    TTL,
    AlarmEvidence,
    DayAnchorObservation,
    PlannedObservation,
    PlaybackObservation,
    WakeTargetObservation,
    as_utc,
    playback_deadline,
)

_ID = re.compile(r"[0-9a-f]{32}")


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("missing HA instant")
    return as_utc(datetime.fromisoformat(value))


def _state(states: dict[str, dict[str, Any]], entity: str) -> Any:
    return states.get(entity, {}).get("state")


def _window_final(
    cfg: AlarmConfig, wake: datetime, deadline: datetime | None, manual_snoozes: int | None,
) -> datetime | None:
    if deadline is None:
        return None
    # Instants are UTC from the paired parsers. Explicit manual windows, even
    # zero-snooze ones, use their own lead and never subtract the global lead.
    if manual_snoozes is not None:
        lead = timedelta(seconds=manual_snoozes * MANUAL_SNOOZE_SECONDS)
        return deadline if deadline - wake == lead else None
    if not cfg.window.enabled:
        return None
    first_lead = timedelta(minutes=cfg.window.first_alarm_lead_minutes)
    final_lead = timedelta(minutes=cfg.window.deadline_lead_minutes)
    if deadline - wake == first_lead and timedelta(0) <= final_lead < first_lead:
        return deadline - final_lead
    return None


def _legacy_final(
    states: dict[str, dict[str, Any]], cfg: AlarmConfig, wake: datetime,
) -> datetime | None:
    if not (
        cfg.window.enabled and cfg.window.deadline_utc_entity and cfg.window.manual_policy_entity
    ):
        return None
    try:
        deadline, known = _helper_time(states, cfg.window.deadline_utc_entity)
        if not known or deadline is None:
            return None
        policy = _state(states, cfg.window.manual_policy_entity)
        if isinstance(policy, str) and policy:
            # The daemon tolerates repeated JSON keys; ambiguous policy cannot
            # corroborate an advisory final even if the last key would match.
            json.loads(policy, object_pairs_hook=_reject_duplicates)
        count, policy_known = _manual_policy(policy, wake, deadline)
        if policy_known:
            return _window_final(cfg, wake, deadline, count)
    except (ValueError, TypeError, OverflowError, RecursionError):
        pass  # Bad extensions must not erase the independently corroborated wake.
    return None


def _planned(
    states: dict[str, dict[str, Any]], cfg: AlarmConfig, now: datetime,
    read_started_at: datetime | None,
) -> PlannedObservation | None:
    # Evaluate one states response, not separate wake/nap/deadline helper GETs.
    enabled = _state(states, cfg.enabled_entity)
    if enabled == "off":
        observed = now if read_started_at is None else as_utc(read_started_at)
        if not observed <= now < observed + TTL:
            return None
        return PlannedObservation(observed, observed + TTL, "disabled")
    if enabled != "on":
        return None
    if cfg.schedule_contract == "v1":
        if _state(states, cfg.contract_entity) != "v1":
            return None
        schedule = parse_schedule(_state(states, cfg.schedule_entity),
                                  first_lead_seconds=cfg.window.first_alarm_lead_minutes * 60)
        # This record selects only the wake. Without a verified absence of a
        # nap or skip we cannot claim it is the active selection.
        nap, nap_known = _helper_time(states, cfg.nap_utc_entity)
        skipped, skip_known = _helper_time(states, cfg.skipped_utc_entity)
        if not nap_known or nap is not None or not skip_known or skipped is not None:
            return None
        observed = schedule.issued_at
        if not observed <= now < observed + TTL:
            return None
        if schedule.wake_at is None:
            return PlannedObservation(observed, observed + TTL, "none")
        if schedule.wake_at < now:
            return None
        return PlannedObservation(
            observed, observed + TTL, "scheduled", "wake", schedule.wake_at,
            schedule.deadline_at, _window_final(
                cfg, schedule.wake_at, schedule.deadline_at, schedule.manual_snoozes,
            ),
        )

    record = states.get(cfg.next_alarm_entity, {})
    attributes = record.get("attributes")
    if not isinstance(attributes, dict):
        return None
    kind = attributes.get("kind")
    if kind not in ("wake", "nap"):
        return None
    changed = _instant(record.get("last_updated"))
    if changed > now:
        return None
    # last_updated says when the entity changed, not when this GET saw it.
    observed = changed if read_started_at is None else as_utc(read_started_at)
    target = _instant(record.get("state"))
    wake, wake_known = _helper_time(states, cfg.wake_utc_entity)
    nap, nap_known = _helper_time(states, cfg.nap_utc_entity)
    skipped, skip_known = _helper_time(states, cfg.skipped_utc_entity)
    if not (wake_known and nap_known and skip_known):
        return None
    exact, other = (wake, nap) if kind == "wake" else (nap, wake)
    if target != exact or target == skipped or target <= now or not observed <= now < observed + TTL:
        return None
    if other is not None and now <= other <= target and other != skipped:
        return None  # the sensor may be racing a fresher helper selection
    final = _legacy_final(states, cfg, target) if kind == "wake" else None
    # Do not expose a separately written legacy helper as the paired deadline.
    return PlannedObservation(observed, observed + TTL, "scheduled", kind, target,
                              final_alarm_at=final)


def _disabled_wake_target(
    states: dict[str, dict[str, Any]], cfg: AlarmConfig, now: datetime,
    read_started_at: datetime | None, planned: PlannedObservation | None,
) -> WakeTargetObservation | None:
    if (
        cfg.schedule_contract != "legacy" or read_started_at is None
        or planned is None or planned.state != "disabled"
    ):
        return None
    wake, wake_known = _helper_time(states, cfg.wake_utc_entity)
    if not wake_known or wake is None or wake <= now:
        return None
    skipped, skip_known = _helper_time(states, cfg.skipped_utc_entity)
    if skipped == wake:
        return None
    if not skip_known and _state(states, cfg.skipped_utc_entity) != "unknown":
        return None
    return WakeTargetObservation(planned.observed_at, planned.expires_at, wake, skip_known)


def _id(value: object) -> str:
    if not isinstance(value, str) or _ID.fullmatch(value) is None:
        raise ValueError("invalid daemon identity")
    return value


def _playback(record: dict[str, Any], cfg: AlarmConfig, now: datetime) -> PlaybackObservation | None:
    mode, attrs = record.get("state"), record.get("attributes")
    if (
        mode not in ("idle", "ringing", "snoozed") or not isinstance(attrs, dict)
        or type(attrs.get("schema")) is not int or attrs["schema"] != 1
        or type(attrs.get("revision")) is not int or attrs["revision"] < 0
        or type(attrs.get("audio_failed")) is not bool
    ):
        return None
    observed = parse_utc(attrs.get("observed_at"))
    deadline = observed + min(TTL, status_freshness_budget(cfg.poll_seconds))
    if not observed <= now < deadline:
        return None
    session, ring = attrs.get("session"), attrs.get("ring")
    failed = attrs["audio_failed"]
    if mode == "idle":
        if session is not None or ring is not None:
            return None
        return PlaybackObservation(observed, deadline, mode, failed, cfg.poll_seconds)
    if not isinstance(session, dict) or not isinstance(ring, dict):
        return None
    if session.get("kind") not in ("wake", "nap") or session.get("phase") not in (
        "legacy", "window", "final",
    ):
        return None
    original, started = parse_utc(session.get("original_at")), parse_utc(ring.get("started_at"))
    raw_check, player = ring.get("checked_at"), ring.get("playback")
    checked = parse_utc(raw_check) if raw_check is not None else None
    if not original <= started <= observed or (checked is not None and not started <= checked <= observed):
        return None
    if player not in ("starting", "running", "stopped", "failed"):
        return None
    if mode == "snoozed" and (player != "stopped" or parse_utc(attrs.get("snooze_until")) <= observed):
        return None
    if mode == "ringing" and attrs.get("snooze_until") is not None:
        return None
    return PlaybackObservation(
        observed, deadline, mode, failed, cfg.poll_seconds, _id(session.get("id")),
        _id(ring.get("id")), original, checked, player,
    )


def _day_anchor(
    record: dict[str, Any], status: PlaybackObservation | None, now: datetime,
) -> DayAnchorObservation | None:
    if status is None:
        return None
    expires = playback_deadline(status)
    if now >= expires:
        return None
    attrs = record["attributes"]  # Validated by _playback.
    session = attrs.get("session")
    if isinstance(session, dict) and session.get("kind") == "wake":
        if status.original_at is not None:
            return DayAnchorObservation(status.observed_at, expires, status.original_at)
        return None
    ended = attrs.get("ended")
    wake = ended.get("wake") if isinstance(ended, dict) else None
    if not isinstance(wake, dict) or wake.get("kind") != "wake":
        return None
    # These reasons require an active wake session; a cancellation or missed
    # candidate can carry a terminal identity without ever starting a session.
    reason, phase = wake.get("reason"), wake.get("phase")
    if reason == "remote_confirmed":
        if phase != "final":
            return None
    elif reason == "desktop_activity":
        if phase not in ("legacy", "window", "final"):
            return None
    elif reason not in ("legacy_stop", "legacy_timeout") or phase != "legacy":
        return None
    if _id(wake.get("session_id")) == status.session_id:
        return None
    original, ended_at = parse_utc(wake.get("original_at")), parse_utc(wake.get("ended_at"))
    if not original <= ended_at <= status.observed_at:
        return None
    return DayAnchorObservation(status.observed_at, expires, original)


def observe_alarm(
    raw: object, cfg: AlarmConfig, now: datetime, *, read_started_at: datetime | None = None,
) -> AlarmEvidence:
    """Adapt HA's atomic selection and separately exported daemon check."""
    if not cfg.enabled or not isinstance(raw, list):
        return AlarmEvidence()
    allowed = {
        cfg.enabled_entity, cfg.next_alarm_entity, cfg.status_entity, cfg.wake_utc_entity,
        cfg.nap_utc_entity, cfg.skipped_utc_entity, cfg.contract_entity, cfg.schedule_entity,
    }
    if cfg.schedule_contract == "legacy" and cfg.window.enabled:
        allowed.update(
            entity for entity in (cfg.window.deadline_utc_entity, cfg.window.manual_policy_entity)
            if entity
        )
    states: dict[str, dict[str, Any]] = {}
    duplicates: set[str] = set()
    for item in raw:
        entity = item.get("entity_id") if isinstance(item, dict) else None
        if isinstance(entity, str) and entity in allowed:
            if entity in states:
                duplicates.add(entity)
            else:
                states[entity] = item
    for entity in duplicates:
        states.pop(entity)
    try:
        planned = _planned(states, cfg, now, read_started_at)
    except (ValueError, TypeError, OverflowError):
        planned = None
    try:
        target = _disabled_wake_target(states, cfg, now, read_started_at, planned)
    except (ValueError, TypeError, OverflowError):
        target = None
    status = states.get(cfg.status_entity, {}) if cfg.status_entity else {}
    try:
        playback = _playback(status, cfg, now)
    except (ValueError, TypeError, OverflowError):
        playback = None
    try:
        anchor = _day_anchor(status, playback, now)
    except (ValueError, TypeError, OverflowError):
        anchor = None
    # Legacy HA helper/receipt values do not establish an attributable phone ack.
    return AlarmEvidence(planned=planned, playback=playback, wake_target=target, day_anchor=anchor)
