"""Synthetic producer contracts for overnight availability and wake evidence."""

from __future__ import annotations

import io
import json
import pickle
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import pytest
from test_today_alarm import _NOW as _HA_NOW
from test_today_alarm import _ha_states, _records

from commutecompass.alarm_contract import new_schedule, serialize_schedule
from commutecompass.alarm_daemon import (
    DaemonState,
    RingStatus,
    SessionStatus,
    TerminalStatus,
    status_snapshot,
)
from commutecompass.config import AlarmConfig, AlarmWindowConfig
from commutecompass.today import (
    AlarmEvidence,
    Commitment,
    PlannedObservation,
    SnapshotStore,
    SourceObservation,
    WakingDay,
    project_today,
)
from commutecompass.today import (
    service as today_service,
)
from commutecompass.today.evidence import WakeTargetObservation, alarm_document
from commutecompass.today.ha import observe_alarm
from commutecompass.today.schema import document_validator

_at = datetime.fromisoformat
_ZONE = "America/New_York"
_NOW = _at("2027-01-12T22:00:00Z")
_EXPIRES = _at("2027-01-12T22:02:00Z")
_WAKE = _at("2027-01-13T08:00:00Z")
_DAY = WakingDay(_at("2027-01-12T09:00:00Z"), _at("2027-01-13T09:00:00Z"))
_SOURCE = SourceObservation("synthetic-calendar", _NOW, _EXPIRES, covered_day=_DAY)
_PLAN = PlannedObservation(
    _NOW, _EXPIRES, "scheduled", "wake", _WAKE, final_alarm_at=_at("2027-01-13T08:32:00Z"),
)
_LATE_CALL = Commitment(
    "late-call", _at("2027-01-13T00:30:00Z"), _at("2027-01-13T01:15:00Z"),
    mode="remote", prep_at=_at("2027-01-13T00:20:00Z"),
)


def test_sleep_starts_after_overlapping_protection_and_ends_at_first_wake() -> None:
    nested = Commitment(
        "nested-call", _at("2027-01-13T00:55:00Z"), _at("2027-01-13T01:05:00Z"),
        mode="remote", prep_at=_at("2027-01-13T00:45:00Z"),
    )
    morning = Commitment(
        "morning-call", _at("2027-01-13T08:30:00Z"), _at("2027-01-13T08:50:00Z"),
        mode="remote", prep_at=_WAKE,
    )
    source = replace(_SOURCE, commitments=(morning, nested, _LATE_CALL))
    today = project_today(_NOW, _ZONE, (source,), alarm=AlarmEvidence(planned=_PLAN))
    document_validator()(today)
    assert today["sleep_opportunity"] == {
        "version": 1,
        "goal_minutes": 480,
        "ideal_at": "2027-01-13T00:00:00Z",
        "start_at": "2027-01-13T01:15:00Z",
        "end_at": "2027-01-13T08:00:00Z",
        "limited": False,
    }


def test_sleep_does_not_start_in_the_past_when_the_ideal_has_passed() -> None:
    plan = replace(_PLAN, wake_at=_at("2027-01-13T03:00:00Z"), final_alarm_at=None)
    today = project_today(
        _NOW, _ZONE, (_SOURCE,), alarm=AlarmEvidence(planned=plan), sleep_goal_minutes=360,
    )
    assert today["sleep_opportunity"] == {
        "version": 1,
        "goal_minutes": 360,
        "ideal_at": "2027-01-12T21:00:00Z",
        "start_at": "2027-01-12T22:00:00Z",
        "end_at": "2027-01-13T03:00:00Z",
        "limited": False,
    }


@pytest.mark.parametrize(("source", "expected_start"), [
    pytest.param(
        replace(_SOURCE, covered_day=None), "2027-01-13T00:00:00Z", id="partial-calendar",
    ),
    pytest.param(
        replace(_SOURCE, commitments=(replace(
            _LATE_CALL, mode="in_person", leave_at=_at("2027-01-13T00:25:00Z"),
        ),)), "2027-01-13T01:15:00Z", id="no-return-evidence",
    ),
])
def test_sleep_opportunity_marks_uncertainty_without_inventing_return_time(
    source: SourceObservation, expected_start: str,
) -> None:
    today = project_today(_NOW, _ZONE, (source,), alarm=AlarmEvidence(planned=_PLAN))
    opportunity = today["sleep_opportunity"]
    assert isinstance(opportunity, dict)
    assert opportunity["start_at"] == expected_start
    assert opportunity["limited"] is True


def test_sleep_requires_a_future_wake_within_26_elapsed_hours() -> None:
    wake = _at("2027-01-14T00:00:00Z")  # Exactly 26 elapsed hours and beyond waking-day coverage.
    plan = replace(_PLAN, wake_at=wake, final_alarm_at=None)
    today = project_today(_NOW, _ZONE, (_SOURCE,), alarm=AlarmEvidence(planned=plan))
    opportunity = today["sleep_opportunity"]
    assert isinstance(opportunity, dict)
    assert opportunity["end_at"] == "2027-01-14T00:00:00Z"
    assert opportunity["limited"] is True

    for excluded_wake in (_NOW, _at("2027-01-14T00:00:01Z")):
        excluded = AlarmEvidence(planned=replace(plan, wake_at=excluded_wake))
        assert "sleep_opportunity" not in project_today(_NOW, _ZONE, (_SOURCE,), alarm=excluded)


@pytest.mark.parametrize(("source", "alarm"), [
    pytest.param(
        replace(_SOURCE, observed_at=_at("2027-01-12T21:59:00Z"), expires_at=_NOW),
        AlarmEvidence(planned=_PLAN), id="expired-calendar",
    ),
    pytest.param(
        _SOURCE, AlarmEvidence(planned=replace(
            _PLAN, observed_at=_at("2027-01-12T21:59:00Z"), expires_at=_NOW,
        )), id="expired-plan",
    ),
    pytest.param(
        _SOURCE, AlarmEvidence(planned=replace(_PLAN, kind="nap", final_alarm_at=None)), id="nap",
    ),
    pytest.param(
        _SOURCE, AlarmEvidence(
            planned=PlannedObservation(_NOW, _EXPIRES, "disabled"),
            wake_target=WakeTargetObservation(_NOW, _EXPIRES, _WAKE, True),
        ), id="disabled-with-planning-target",
    ),
])
def test_sleep_is_omitted_without_current_calendar_and_wake_evidence(
    source: SourceObservation, alarm: AlarmEvidence,
) -> None:
    assert "sleep_opportunity" not in project_today(_NOW, _ZONE, (source,), alarm=alarm)


@pytest.mark.parametrize(("mode", "prep", "leave"), [
    pytest.param("remote", "2027-01-13T07:55:00Z", None, id="known-remote-prep"),
    pytest.param("in_person", "2027-01-13T07:55:00Z", None, id="incomplete-trip-prep-only"),
    pytest.param("in_person", None, "2027-01-13T07:55:00Z", id="incomplete-trip-departure-only"),
])
def test_sleep_cannot_span_a_commitment_protected_across_wake(
    mode: Literal["remote", "in_person"], prep: str | None, leave: str | None,
) -> None:
    # The event starts later, but known preparation or travel already straddles wake.
    morning = Commitment(
        "next-morning", _at("2027-01-13T08:30:00Z"), _at("2027-01-13T08:50:00Z"),
        mode=mode, prep_at=_at(prep) if prep else None, leave_at=_at(leave) if leave else None,
    )
    source = replace(_SOURCE, commitments=(morning,))
    today = project_today(_NOW, _ZONE, (source,), alarm=AlarmEvidence(planned=_PLAN))
    assert "sleep_opportunity" not in today


def test_sleep_goal_is_elapsed_time_across_the_repeated_nyc_hour() -> None:
    zone = ZoneInfo(_ZONE)
    now = _at("2027-11-06T18:00:00-04:00").astimezone(zone)
    wake = _at("2027-11-07T01:35:00-05:00").astimezone(zone)  # Second 01:35 that night.
    day = WakingDay(_at("2027-11-06T08:00:00Z"), _at("2027-11-07T09:00:00Z"))
    expires = _at("2027-11-06T22:02:00Z")
    source = SourceObservation("synthetic-calendar", now, expires, covered_day=day)
    alarm = AlarmEvidence(planned=PlannedObservation(now, expires, "scheduled", "wake", wake))

    today = project_today(now, _ZONE, (source,), alarm=alarm)
    opportunity = today["sleep_opportunity"]
    assert isinstance(opportunity, dict)
    assert opportunity["ideal_at"] == opportunity["start_at"] == "2027-11-06T22:35:00Z"
    assert opportunity["end_at"] == "2027-11-07T06:35:00Z"


@pytest.mark.parametrize("contract", ["legacy", "v1"])
@pytest.mark.parametrize(("snoozes", "wake", "deadline", "expected_final"), [
    pytest.param(None, "17:00:20", "17:37:20", "17:32:20", id="ordinary-window"),
    pytest.param(2, "17:00:20", "17:20:20", "17:20:20", id="manual-window"),
    pytest.param(0, "17:00:20", "17:00:20", "17:00:20", id="manual-zero"),
])
def test_planned_final_alarm_matches_the_selected_window(
    contract: Literal["legacy", "v1"], snoozes: int | None, wake: str, deadline: str,
    expected_final: str,
) -> None:
    cfg = AlarmConfig(
        enabled=True, schedule_contract=contract,
        window=AlarmWindowConfig(deadline_lead_minutes=5, prep_advance_minutes=9),
    )
    states = _ha_states(cfg)
    wake, deadline = f"2026-12-21T{wake}Z", f"2026-12-21T{deadline}Z"
    if contract == "legacy":
        states[cfg.window.deadline_utc_entity] = {"state": deadline}
        states[cfg.window.manual_policy_entity] = {"state": "" if snoozes is None else json.dumps({
            "wake_at": wake, "deadline_at": deadline, "snoozes": snoozes,
        })}
    else:
        states[cfg.contract_entity] = {"state": "v1"}
        states[cfg.schedule_entity] = {"state": serialize_schedule(new_schedule(
            issued_at=_at("2026-12-21T16:41:55Z"), kind="commute" if snoozes is None else "manual",
            wake_at=_at(wake), deadline_at=_at(deadline), next_prep_at=None,
            schedule_id="c" * 32, manual_snoozes=snoozes,
        ))}

    result = alarm_document(_HA_NOW, observe_alarm(_records(states), cfg, _HA_NOW))["planned"]
    assert isinstance(result, dict)
    assert (result["state"], result["wake_at"]) == ("scheduled", wake)
    assert result["final_alarm_at"] == f"2026-12-21T{expected_final}Z"
    assert result["deadline_at"] == (None if contract == "legacy" else deadline)


@pytest.mark.parametrize(("deadline", "policy"), [
    pytest.param("2026-12-21T17:37:21Z", "", id="ordinary-deadline-one-second-off"),
    pytest.param(
        "2026-12-21T17:20:21Z",
        '{"wake_at":"2026-12-21T17:00:20Z","deadline_at":"2026-12-21T17:20:20Z","snoozes":2}',
        id="manual-policy-deadline-one-second-off",
    ),
])
def test_mismatched_legacy_helpers_do_not_attest_a_final_alarm(deadline: str, policy: str) -> None:
    cfg = AlarmConfig(enabled=True)
    states = _ha_states(cfg)
    states[cfg.window.deadline_utc_entity] = {"state": deadline}
    states[cfg.window.manual_policy_entity] = {"state": policy}

    result = alarm_document(_HA_NOW, observe_alarm(_records(states), cfg, _HA_NOW))["planned"]
    assert isinstance(result, dict)
    assert (result["state"], result["wake_at"]) == ("scheduled", "2026-12-21T17:00:20Z")
    assert result["deadline_at"] is None
    assert "final_alarm_at" not in result


@pytest.mark.parametrize(("kind", "ended_reason", "anchored"), [
    pytest.param("wake", None, True, id="active-wake"),
    pytest.param("wake", "desktop_activity", True, id="completed-wake"),
    pytest.param("wake", "skip", False, id="canceled-wake"),
    pytest.param("nap", None, False, id="active-nap"),
    pytest.param("nap", "desktop_activity", False, id="ended-nap"),
])
def test_day_anchor_uses_only_the_scheduled_origin_of_a_trusted_wake(
    kind: Literal["wake", "nap"], ended_reason: str | None, anchored: bool,
) -> None:
    cfg = AlarmConfig(enabled=True, status_entity="sensor.synthetic_alarm_status")
    states = _ha_states(cfg)  # A separate future planned wake remains selected in all cases.
    scheduled = _at("2026-12-21T16:03:20Z")
    observed = _at("2026-12-21T16:41:55Z")
    deadline = _at("2026-12-21T16:40:20Z") if kind == "wake" else None
    phase = "final" if kind == "wake" else "legacy"
    if ended_reason is None:
        started = deadline or scheduled
        status = DaemonState(
            mode="ringing", active=scheduled, active_kind=kind, ring_started=started,
            session=SessionStatus("a" * 32, scheduled, kind, phase, deadline),
            ring=RingStatus("b" * 32, started, "running", _at("2026-12-21T16:41:50Z")),
        )
    else:
        ended = TerminalStatus(
            "a" * 32, scheduled, kind, phase, deadline, _at("2026-12-21T16:41:45Z"), ended_reason,
        )
        status = DaemonState(ended_wake=ended) if kind == "wake" else DaemonState(ended_nap=ended)
    states[cfg.status_entity] = status_snapshot(status, observed)

    evidence = observe_alarm(_records(states), cfg, _HA_NOW)
    alarm = alarm_document(_HA_NOW, evidence)
    if anchored:
        anchor = alarm["day_anchor"]
        assert isinstance(anchor, dict)
        assert anchor["scheduled_at"] == "2026-12-21T16:03:20Z"
        assert anchor["observed_at"] == "2026-12-21T16:41:55Z"
        assert "day_anchor" not in alarm_document(_HA_NOW + timedelta(minutes=3), evidence)
    else:
        assert "day_anchor" not in alarm


@pytest.mark.parametrize(("scheduled_at", "anchored"), [
    pytest.param("2026-12-21T08:59:59Z", False, id="previous-waking-day"),
    pytest.param("2026-12-21T09:00:00Z", True, id="exactly-0400-local"),
])
def test_day_anchor_uses_scheduled_wake_not_completion_for_waking_day(
    scheduled_at: str, anchored: bool,
) -> None:
    now = _at("2026-12-21T09:00:20Z")
    observed = _at("2026-12-21T09:00:15Z")
    cfg = AlarmConfig(enabled=True, status_entity="sensor.synthetic_alarm_status")
    states = _ha_states(cfg)
    states[cfg.next_alarm_entity]["last_updated"] = "2026-12-21T09:00:10Z"
    terminal = TerminalStatus(
        "a" * 32, _at(scheduled_at), "wake", "legacy", None,
        _at("2026-12-21T09:00:08Z"), "desktop_activity",
    )
    states[cfg.status_entity] = status_snapshot(DaemonState(ended_wake=terminal), observed)

    evidence = observe_alarm(_records(states), cfg, now)
    today = project_today(now, _ZONE, (), alarm=evidence)
    alarm = today["alarm"]
    assert isinstance(alarm, dict)
    assert (alarm["planned"]["state"], alarm["planned"]["wake_at"]) == (
        "scheduled", "2026-12-21T17:00:20Z",
    )
    assert (alarm["playback"]["state"], alarm["playback"]["observed_at"]) == (
        "idle", "2026-12-21T09:00:15Z",
    )
    if anchored:
        assert alarm["day_anchor"]["scheduled_at"] == scheduled_at
    else:
        assert "day_anchor" not in alarm


def test_worker_handoff_keeps_day_anchor_publishable() -> None:
    cfg = AlarmConfig(enabled=True, status_entity="sensor.synthetic_alarm_status")
    scheduled = _at("2026-12-21T16:03:20Z")
    observed = _at("2026-12-21T16:41:55Z")
    status = status_snapshot(DaemonState(ended_wake=TerminalStatus(
        "a" * 32, scheduled, "wake", "final", _at("2026-12-21T16:40:20Z"),
        _at("2026-12-21T16:41:45Z"), "desktop_activity",
    )), observed)
    evidence = observe_alarm([{"entity_id": cfg.status_entity, **status}], cfg, _HA_NOW)
    collected = today_service.Collection((), evidence)
    # The worker writes ordinary pickle; the parent may only unpickle allowlisted evidence.
    result = today_service._read_worker_result(io.BytesIO(pickle.dumps(collected)))
    store = SnapshotStore(lambda: _HA_NOW, validate_document=document_validator())
    snapshot = store.publish(_ZONE, result.sources, alarm=result.alarm)
    document: dict[str, Any] = json.loads(snapshot.body)
    anchor = document["alarm"]["day_anchor"]
    assert anchor["scheduled_at"] == "2026-12-21T16:03:20Z"
    assert anchor["observed_at"] == "2026-12-21T16:41:55Z"


@pytest.mark.parametrize(("goal_setting", "expected"), [
    pytest.param("", 480, id="default"),
    pytest.param("sleep_goal_minutes = 390\n", 390, id="configured"),
])
def test_today_config_reads_sleep_goal_alongside_existing_prep_leads(
    tmp_path: Path, goal_setting: str, expected: int,
) -> None:
    config = tmp_path / "config.toml"
    config.write_text(
        f'[today]\n{goal_setting}[today.max_prep_lead_seconds]\n"synthetic-calendar" = 1800\n',
        encoding="utf-8",
    )

    leads, goal = today_service._parse_leads(config)

    assert leads == {"synthetic-calendar": timedelta(minutes=30)}
    assert goal == expected


@pytest.mark.parametrize("invalid_goal", [
    pytest.param("true", id="boolean"),
    pytest.param('"390"', id="quoted-number"),
    pytest.param("0", id="below-range"),
    pytest.param("1441", id="above-range"),
])
def test_today_config_rejects_invalid_sleep_goals(tmp_path: Path, invalid_goal: str) -> None:
    config = tmp_path / "config.toml"
    config.write_text(f"[today]\nsleep_goal_minutes = {invalid_goal}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="sleep_goal_minutes"):
        today_service._parse_leads(config)


# Catches: a trailing window that ignores the published ideal sleep time, runs
# to a wake/final alarm instead, breaks the day-end tie toward "sleep", is
# clipped to the read clock, or survives when the last commitment ends after
# the ideal sleep time.
@pytest.mark.parametrize(("wake", "goal", "commitments", "expected"), [
    pytest.param(_WAKE, 480, (), {
        "start": "2027-01-12T09:00:00Z", "end": "2027-01-13T00:00:00Z", "boundary": "sleep",
    }, id="ideal-before-day-end"),
    pytest.param(_at("2027-01-13T03:00:00Z"), 360, (), {
        "start": "2027-01-12T09:00:00Z", "end": "2027-01-12T21:00:00Z", "boundary": "sleep",
    }, id="already-elapsed-is-still-published"),
    pytest.param(_at("2027-01-13T17:00:00Z"), 480, (), {
        "start": "2027-01-12T09:00:00Z", "end": "2027-01-13T09:00:00Z", "boundary": "day_end",
    }, id="ideal-ties-day-end"),
    pytest.param(_at("2027-01-13T18:00:00Z"), 480, (), {
        "start": "2027-01-12T09:00:00Z", "end": "2027-01-13T09:00:00Z", "boundary": "day_end",
    }, id="ideal-after-day-end"),
    pytest.param(_WAKE, 480, (replace(
        _LATE_CALL, start_at=_at("2027-01-12T23:00:00Z"), end_at=_at("2027-01-12T23:30:00Z"),
        prep_at=_at("2027-01-12T22:50:00Z"),
    ),), {
        "start": "2027-01-12T23:30:00Z", "end": "2027-01-13T00:00:00Z", "boundary": "sleep",
    }, id="after-last-commitment"),
    pytest.param(_WAKE, 480, (_LATE_CALL,), None, id="commitment-ends-after-ideal"),
])
def test_trailing_interval_ends_at_ideal_sleep_or_day_end(
    wake: datetime, goal: int, commitments: tuple[Commitment, ...],
    expected: dict[str, str] | None,
) -> None:
    plan = replace(_PLAN, wake_at=wake, final_alarm_at=None)
    source = replace(_SOURCE, commitments=commitments)
    today = project_today(
        _NOW, _ZONE, (source,), alarm=AlarmEvidence(planned=plan), sleep_goal_minutes=goal,
    )
    document_validator()(today)
    opportunity = today["sleep_opportunity"]
    timeline = today["timeline"]
    assert isinstance(opportunity, dict)
    assert isinstance(timeline, dict)
    if expected is None:
        assert "trailing_interval" not in timeline
    else:
        assert timeline["trailing_interval"] == expected
        if expected["boundary"] == "sleep":
            assert opportunity["ideal_at"] == expected["end"]


def test_trailing_interval_without_sleep_opportunity_uses_day_end() -> None:
    # A nap is not a sleep opportunity, so it cannot supply a trailing boundary.
    nap = AlarmEvidence(planned=replace(_PLAN, kind="nap", final_alarm_at=None))
    today = project_today(_NOW, _ZONE, (_SOURCE,), alarm=nap)
    assert "sleep_opportunity" not in today
    timeline = today["timeline"]
    assert isinstance(timeline, dict)
    assert timeline["trailing_interval"] == {
        "start": "2027-01-12T09:00:00Z", "end": "2027-01-13T09:00:00Z", "boundary": "day_end",
    }
    partial = project_today(
        _NOW, _ZONE, (replace(_SOURCE, covered_day=None),), alarm=AlarmEvidence(planned=_PLAN),
    )
    assert "sleep_opportunity" in partial
    partial_timeline = partial["timeline"]
    assert isinstance(partial_timeline, dict)
    assert "trailing_interval" not in partial_timeline
