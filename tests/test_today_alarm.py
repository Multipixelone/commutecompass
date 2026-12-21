"""Only current, coherent HA selection and successful playback become evidence."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any, Literal

import pytest

from commutecompass.alarm_contract import new_schedule, serialize_schedule
from commutecompass.alarm_daemon import DaemonState, RingStatus, SessionStatus, status_snapshot
from commutecompass.config import AlarmConfig
from commutecompass.today import (
    AlarmEvidence,
    PhoneObservation,
    PlannedObservation,
    SnapshotStore,
)
from commutecompass.today.ha import observe_alarm
from commutecompass.today.schema import document_validator

_at = datetime.fromisoformat
_NOW = _at("2026-12-21T16:42:00Z")
_ZONE = "America/New_York"
_TARGET = _at("2026-12-21T17:00:20Z")
_EPOCH_ZERO = "1970-01-01T00:00:00+00:00"
_SESSION = "a" * 32
_RING = "b" * 32


def _publish(evidence: AlarmEvidence, now: datetime = _NOW) -> dict[str, Any]:
    store = SnapshotStore(lambda: now, validate_document=document_validator())
    alarm: dict[str, Any] = json.loads(store.publish(_ZONE, (), alarm=evidence).body)["alarm"]
    return alarm


def _ha_states(cfg: AlarmConfig) -> dict[str, dict[str, Any]]:
    original = _at("2026-12-21T16:41:30Z")
    checked = _at("2026-12-21T16:41:50Z")
    status = status_snapshot(DaemonState(
        mode="ringing", active=original, active_kind="nap", ring_started=original,
        session=SessionStatus(_SESSION, original, "nap", "legacy"),
        ring=RingStatus(_RING, original, "running", checked),
    ), _at("2026-12-21T16:41:55Z"))
    return {
        cfg.enabled_entity: {"state": "on"},
        cfg.next_alarm_entity: {
            "state": _TARGET.isoformat(), "attributes": {"kind": "wake"},
            "last_updated": "2026-12-21T16:41:45Z",
        },
        cfg.wake_utc_entity: {"state": _TARGET.isoformat()},
        cfg.nap_utc_entity: {"state": _EPOCH_ZERO},
        cfg.skipped_utc_entity: {"state": _EPOCH_ZERO},
        cfg.window.deadline_utc_entity: {"state": "2026-12-21T17:37:20Z"},
        cfg.heartbeat_utc_entity: {"state": _NOW.isoformat()},
        cfg.handled_entity: {"state": _TARGET.isoformat()},
        cfg.status_entity: status,
    }


def _records(states: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"entity_id": name, **value} for name, value in states.items()]


@pytest.mark.parametrize("fault,expected", [
    ("fresh", "scheduled"), ("stale", "unknown"), ("ambiguous", "unknown"),
    ("same-minute-mismatch", "unknown"), ("duplicate", "unknown"),
    ("selected-wake-skipped", "unknown"), ("disabled", "disabled"),
])
def test_legacy_selection_ignores_stale_or_ambiguous_ha_without_erasing_playback(
    fault: str, expected: str,
) -> None:
    cfg = AlarmConfig(enabled=True, status_entity="sensor.synthetic_alarm_status")
    states = _ha_states(cfg)
    if fault == "stale":
        states[cfg.next_alarm_entity]["last_updated"] = "2026-12-21T16:39:00Z"
    elif fault == "same-minute-mismatch":
        states[cfg.wake_utc_entity]["state"] = "2026-12-21T17:00:10Z"
    elif fault == "ambiguous":
        states[cfg.nap_utc_entity]["state"] = "2026-12-21T16:55:00Z"
    elif fault == "selected-wake-skipped":
        states[cfg.skipped_utc_entity]["state"] = _TARGET.isoformat()
    elif fault == "disabled":
        states[cfg.enabled_entity]["state"] = "off"
    records = _records(states)
    if fault == "duplicate":
        records.append({"entity_id": cfg.next_alarm_entity, **states[cfg.next_alarm_entity]})
    document = _publish(observe_alarm(records, cfg, _NOW))
    assert document["planned"]["state"] == expected
    assert document["planned"]["deadline_at"] is None  # legacy helpers are not atomic
    assert document["phone"]["state"] == "unknown"  # handled receipt isn't a phone ack
    assert document["playback"]["state"] == "running"
    playback = document["playback"]
    assert (playback["session_id"], playback["ring_id"]) == (_SESSION, _RING)
    assert document["playback"]["expires_at"] == "2026-12-21T16:43:20Z"
    if fault == "fresh":
        assert document["planned"]["wake_at"] == "2026-12-21T17:00:20Z"
        assert document["planned"]["observed_at"] == "2026-12-21T16:41:45Z"


@pytest.mark.parametrize("kind", ["wake", "nap"])
def test_live_legacy_read_attests_unchanged_selection_without_renewing_playback_or_phone(
    kind: str,
) -> None:
    cfg = AlarmConfig(enabled=True, status_entity="sensor.synthetic_alarm_status")
    states = _ha_states(cfg)
    states[cfg.next_alarm_entity]["last_updated"] = "2026-12-21T09:00:00Z"
    if kind == "nap":
        states[cfg.next_alarm_entity]["attributes"]["kind"] = "nap"
        states[cfg.wake_utc_entity]["state"] = _EPOCH_ZERO
        states[cfg.nap_utc_entity]["state"] = _TARGET.isoformat()
    rows = _records(states)
    read_started_at = _at("2026-12-21T16:41:58Z")

    assert _publish(observe_alarm(rows, cfg, _NOW))["planned"]["state"] == "unknown"
    evidence = observe_alarm(rows, cfg, _NOW, read_started_at=read_started_at)
    alarm = _publish(evidence)
    planned = alarm["planned"]
    assert (planned["state"], planned["kind"], planned["wake_at"]) == (
        "scheduled", kind, "2026-12-21T17:00:20Z",
    )
    assert planned["observed_at"] == "2026-12-21T16:41:58Z"
    assert _NOW < _at(planned["expires_at"]) <= _at("2026-12-21T16:44:58Z")
    assert planned["deadline_at"] is None
    assert "wake_target" not in alarm  # only when the master switch is off
    assert alarm["phone"]["state"] == "unknown"  # matching handled receipt isn't a phone ack
    assert alarm["playback"]["state"] == "running"
    assert alarm["playback"]["observed_at"] == "2026-12-21T16:41:55Z"
    assert alarm["playback"]["checked_at"] == "2026-12-21T16:41:50Z"
    assert _publish(evidence, _at("2026-12-21T16:43:20Z"))["playback"]["state"] == "unknown"


@pytest.mark.parametrize("fault", [
    "expired-read", "future-read", "future-change", "wake-mismatch", "duplicate-wake",
    "malformed-skip", "unverified-skip", "selected-wake-skipped", "competing-nap",
])
def test_live_legacy_read_does_not_attest_inconsistent_or_unverifiable_selection(fault: str) -> None:
    cfg = AlarmConfig(enabled=True)
    states = _ha_states(cfg)
    read_started_at = _at("2026-12-21T16:41:58Z")
    # Recent change metadata cannot rescue an explicitly invalid read clock.
    if fault == "expired-read":
        read_started_at = _at("2026-12-21T16:39:00Z")
    elif fault == "future-read":
        read_started_at = _at("2026-12-21T16:42:01Z")
    else:
        states[cfg.next_alarm_entity]["last_updated"] = "2026-12-21T09:00:00Z"
    if fault == "future-change":
        states[cfg.next_alarm_entity]["last_updated"] = "2026-12-21T16:42:01Z"
    elif fault == "wake-mismatch":
        states[cfg.wake_utc_entity]["state"] = "2026-12-21T17:00:10Z"
    elif fault == "malformed-skip":
        states[cfg.skipped_utc_entity]["state"] = "not-a-timestamp"
    elif fault == "unverified-skip":
        states[cfg.skipped_utc_entity]["state"] = "unknown"
    elif fault == "selected-wake-skipped":
        states[cfg.skipped_utc_entity]["state"] = _TARGET.isoformat()
    elif fault == "competing-nap":
        states[cfg.nap_utc_entity]["state"] = "2026-12-21T16:55:00Z"
    rows = _records(states)
    if fault == "duplicate-wake":
        rows.append({"entity_id": cfg.wake_utc_entity, **states[cfg.wake_utc_entity]})

    evidence = observe_alarm(rows, cfg, _NOW, read_started_at=read_started_at)
    assert evidence.planned is None


def _add_v1_schedule(
    states: dict[str, dict[str, Any]], cfg: AlarmConfig, *, issued_at: datetime,
) -> None:
    raw = serialize_schedule(new_schedule(
        issued_at=issued_at, kind="commute", wake_at=_TARGET,
        deadline_at=_at("2026-12-21T17:37:20Z"), next_prep_at=None, schedule_id="c" * 32,
    ))
    states[cfg.schedule_entity] = {"state": raw, "last_updated": _NOW.isoformat()}
    states[cfg.contract_entity] = {"state": "v1"}


@pytest.mark.parametrize("fault", [
    "epoch-zero", "offset-equivalent-clear", "stale-issue", "selector-not-v1",
    "both-empty", "competing-nap", "selected-wake-skipped",
])
def test_v1_requires_fresh_selected_snapshot_with_no_ambiguous_nap_or_skip(fault: str) -> None:
    cfg = AlarmConfig(
        enabled=True, schedule_contract="v1", status_entity="sensor.synthetic_alarm_status",
    )
    states = _ha_states(cfg)
    issued = _NOW - timedelta(seconds=180 if fault == "stale-issue" else 5)
    _add_v1_schedule(states, cfg, issued_at=issued)
    if fault == "offset-equivalent-clear":
        states[cfg.nap_utc_entity]["state"] = "1969-12-31T19:00:00-05:00"
    elif fault == "selector-not-v1":
        states[cfg.contract_entity]["state"] = "legacy"
    elif fault == "both-empty":
        states[cfg.nap_utc_entity]["state"] = states[cfg.skipped_utc_entity]["state"] = ""
    elif fault == "competing-nap":
        states[cfg.nap_utc_entity]["state"] = "2026-12-21T16:55:00Z"
    elif fault == "selected-wake-skipped":
        states[cfg.skipped_utc_entity]["state"] = _TARGET.isoformat()

    alarm = _publish(observe_alarm(
        _records(states), cfg, _NOW, read_started_at=_at("2026-12-21T16:41:58Z"),
    ))
    planned = alarm["planned"]
    assert "wake_target" not in alarm
    if fault in ("epoch-zero", "offset-equivalent-clear"):
        assert planned["state"] == "scheduled"
        assert planned["wake_at"] == "2026-12-21T17:00:20Z"
        assert planned["observed_at"] == "2026-12-21T16:41:55Z"
        assert planned["expires_at"] == "2026-12-21T16:44:55Z"
        assert planned["deadline_at"] == "2026-12-21T17:37:20Z"
    else:
        assert planned["state"] == "unknown"
        assert planned["wake_at"] is planned["observed_at"] is None


@pytest.mark.parametrize("skip,verified", [
    pytest.param(_EPOCH_ZERO, True, id="explicit-clear"),
    pytest.param("2026-12-21T17:00:10Z", True, id="different-skip-same-minute"),
    pytest.param("unknown", False, id="unknown-skip"),
])
def test_live_legacy_off_exposes_planning_only_wake_target(skip: str, verified: bool) -> None:
    cfg = AlarmConfig(enabled=True)
    states = _ha_states(cfg)
    states[cfg.enabled_entity]["state"] = "off"
    states[cfg.skipped_utc_entity]["state"] = skip
    del states[cfg.next_alarm_entity]  # HA has no active selection when disabled.
    if skip == _EPOCH_ZERO:
        del states[cfg.nap_utc_entity]
    else:
        states[cfg.nap_utc_entity]["state"] = "2026-12-21T16:55:00Z"
    read_started_at = _at("2026-12-21T16:41:58Z")

    evidence = observe_alarm(_records(states), cfg, _NOW, read_started_at=read_started_at)
    alarm = _publish(evidence)
    planned = alarm["planned"]
    assert planned["state"] == "disabled"
    assert planned["kind"] is planned["wake_at"] is planned["deadline_at"] is None
    assert alarm["phone"]["state"] == "unknown"
    target = alarm["wake_target"]
    assert (target["wake_at"], target["deadline_at"], target["skip_verified"]) == (
        "2026-12-21T17:00:20Z", None, verified,
    )
    assert target["observed_at"] == "2026-12-21T16:41:58Z"
    assert _NOW < _at(target["expires_at"]) <= _at("2026-12-21T16:44:58Z")
    assert "wake_target" not in _publish(evidence, _at(target["expires_at"]))


@pytest.mark.parametrize("fault", [
    "offline", "v1", "expired-read", "future-read", "wake-cleared", "past-wake", "duplicate-wake",
    "matching-skip", "duplicate-skip", "missing-skip", "malformed-skip", "unavailable-skip",
])
def test_disabled_alarm_omits_ineligible_wake_target(fault: str) -> None:
    cfg = AlarmConfig(enabled=True, schedule_contract="v1" if fault == "v1" else "legacy")
    states = _ha_states(cfg)
    states[cfg.enabled_entity]["state"] = "off"
    states[cfg.nap_utc_entity]["state"] = "2026-12-21T16:55:00Z"
    del states[cfg.next_alarm_entity]
    read_started_at: datetime | None = _at("2026-12-21T16:41:58Z")
    publication = _NOW
    if fault == "offline":
        read_started_at = None
    elif fault == "v1":
        _add_v1_schedule(states, cfg, issued_at=_NOW - timedelta(seconds=5))
        states[cfg.nap_utc_entity]["state"] = _EPOCH_ZERO
    elif fault == "expired-read":
        read_started_at = _at("2026-12-21T16:39:00Z")
    elif fault == "future-read":
        read_started_at = publication = _at("2026-12-21T16:42:01Z")
    elif fault == "wake-cleared":
        states[cfg.wake_utc_entity]["state"] = _EPOCH_ZERO
    elif fault == "past-wake":
        states[cfg.wake_utc_entity]["state"] = "2026-12-21T16:41:59Z"
    elif fault == "matching-skip":
        states[cfg.skipped_utc_entity]["state"] = "2026-12-21T12:00:20-05:00"
    elif fault == "missing-skip":
        del states[cfg.skipped_utc_entity]
    elif fault == "malformed-skip":
        states[cfg.skipped_utc_entity]["state"] = "not-a-timestamp"
    elif fault == "unavailable-skip":
        states[cfg.skipped_utc_entity]["state"] = "unavailable"
    rows = _records(states)
    if fault in ("duplicate-wake", "duplicate-skip"):
        entity = cfg.wake_utc_entity if fault == "duplicate-wake" else cfg.skipped_utc_entity
        rows.append({"entity_id": entity, **states[entity]})

    evidence = observe_alarm(rows, cfg, _NOW, read_started_at=read_started_at)
    alarm = _publish(evidence, publication)
    assert "wake_target" not in alarm
    if fault not in ("expired-read", "future-read"):
        planned = alarm["planned"]
        assert planned["state"] == "disabled"
        assert planned["kind"] is planned["wake_at"] is planned["deadline_at"] is None


@pytest.mark.parametrize("contract", ["legacy", "v1"])
@pytest.mark.parametrize("helper", ["nap", "skip"])
@pytest.mark.parametrize("raw", [
    pytest.param(None, id="missing"),
    pytest.param("", id="empty"),
    pytest.param("not-a-timestamp", id="malformed"),
    pytest.param("1970-01-01T00:00:00", id="offset-free"),
])
def test_unknown_utc_helper_cannot_verify_planned_selection(
    contract: Literal["legacy", "v1"], helper: str, raw: str | None,
) -> None:
    cfg = AlarmConfig(enabled=True, schedule_contract=contract)
    states = _ha_states(cfg)
    if contract == "v1":
        _add_v1_schedule(states, cfg, issued_at=_NOW - timedelta(seconds=5))
    entity = cfg.nap_utc_entity if helper == "nap" else cfg.skipped_utc_entity
    if raw is None:
        del states[entity]
    else:
        states[entity]["state"] = raw

    planned = _publish(observe_alarm(_records(states), cfg, _NOW))["planned"]
    assert planned["state"] == "unknown"
    assert planned["wake_at"] is planned["deadline_at"] is planned["observed_at"] is None


@pytest.mark.parametrize("fault", [
    "heartbeat-only", "starting", "stale-check", "no-check", "missing-ring-id",
    "check-before-ring", "audio-failed",
])
def test_advisory_daemon_state_is_not_enough_to_claim_running_playback(fault: str) -> None:
    cfg = AlarmConfig(enabled=True, status_entity="sensor.synthetic_alarm_status")
    states = _ha_states(cfg)
    attrs = states[cfg.status_entity]["attributes"]
    ring = attrs["ring"]
    if fault == "heartbeat-only":
        del states[cfg.status_entity]
    elif fault == "starting":
        ring["playback"] = "starting"
    elif fault == "stale-check":
        # Status was republished recently; the successful audio check was not.
        attrs["observed_at"] = "2026-12-21T16:41:59Z"
        attrs["session"]["original_at"] = ring["started_at"] = "2026-12-21T16:40:00Z"
        ring["checked_at"] = "2026-12-21T16:40:30Z"
    elif fault == "no-check":
        ring["checked_at"] = None
    elif fault == "missing-ring-id":
        del ring["id"]
    elif fault == "check-before-ring":
        ring["checked_at"] = "2026-12-21T16:41:29Z"
    elif fault == "audio-failed":
        attrs["audio_failed"] = True
    alarm = _publish(observe_alarm(_records(states), cfg, _NOW))
    assert alarm["planned"]["state"] == "scheduled"
    assert alarm["playback"]["state"] == "unknown"
    assert alarm["playback"]["checked_at"] is alarm["playback"]["observed_at"] is None


def test_phone_ack_for_superseded_selection_is_not_attributable() -> None:
    expires = _NOW + timedelta(minutes=2)
    previous = _TARGET - timedelta(seconds=10)
    plan = PlannedObservation(_NOW, expires, "scheduled", "wake", _TARGET)
    receipt = PhoneObservation(_NOW, expires, "wake", previous, previous)
    assert _publish(AlarmEvidence(planned=plan, phone=receipt))["phone"]["state"] == "unknown"
    # An independently attributable receipt for this selection can report a
    # mismatch within the same minute. Match instants, not display labels.
    current = replace(receipt, selected_wake_at=_TARGET)
    phone = _publish(AlarmEvidence(planned=plan, phone=current))["phone"]
    assert (phone["state"], phone["wake_at"]) == ("mismatch", "2026-12-21T17:00:10Z")
