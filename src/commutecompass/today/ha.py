"""Allowlisted HA observations from a single, read-only state response."""

import re
from datetime import datetime, timedelta
from typing import Any

from commutecompass.alarm_contract import parse_schedule, parse_utc
from commutecompass.alarm_daemon import _helper_time
from commutecompass.config import AlarmConfig

from .evidence import TTL, AlarmEvidence, PlannedObservation, PlaybackObservation, as_utc

_ID = re.compile(r"[0-9a-f]{32}")


def _instant(value: object) -> datetime:
    if not isinstance(value, str):
        raise TypeError("missing HA instant")
    return as_utc(datetime.fromisoformat(value))


def _state(states: dict[str, dict[str, Any]], entity: str) -> Any:
    return states.get(entity, {}).get("state")


def _planned(
    states: dict[str, dict[str, Any]], cfg: AlarmConfig, now: datetime, read_started_at: datetime,
) -> PlannedObservation | None:
    # Read the selection atomically together with the enable switch, not from
    # separate wake/nap/deadline helper GETs. Disabled is a current switch read.
    enabled = _state(states, cfg.enabled_entity)
    if enabled == "off":
        return PlannedObservation(read_started_at, read_started_at + TTL, "disabled")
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
        return PlannedObservation(observed, observed + TTL, "scheduled", "wake",
                                  schedule.wake_at, schedule.deadline_at)

    record = states.get(cfg.next_alarm_entity, {})
    attributes = record.get("attributes")
    if not isinstance(attributes, dict):
        return None
    kind = attributes.get("kind")
    if kind not in ("wake", "nap"):
        return None
    observed = _instant(record.get("last_updated"))
    target = _instant(record.get("state"))
    wake, wake_known = _helper_time(states, cfg.wake_utc_entity)
    nap, nap_known = _helper_time(states, cfg.nap_utc_entity)
    skipped, skip_known = _helper_time(states, cfg.skipped_utc_entity)
    if not (wake_known and nap_known and skip_known):
        return None
    exact, other = (wake, nap) if kind == "wake" else (nap, wake)
    if target != exact or target == skipped or target < now or not observed <= now < observed + TTL:
        return None
    if other is not None and now <= other <= target and other != skipped:
        return None  # the sensor may be racing a fresher helper selection
    # No deadline is claimed from separately written legacy helpers.
    return PlannedObservation(observed, observed + TTL, "scheduled", kind, target)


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
    deadline = observed + min(TTL, timedelta(seconds=max(90, 3 * cfg.poll_seconds)))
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
        planned = _planned(states, cfg, now, read_started_at or now)
    except (ValueError, TypeError, OverflowError):
        planned = None
    try:
        playback = _playback(states.get(cfg.status_entity, {}), cfg, now) if cfg.status_entity else None
    except (ValueError, TypeError, OverflowError):
        playback = None
    # Legacy HA helper/receipt values do not establish an attributable phone ack.
    return AlarmEvidence(planned=planned, playback=playback)
