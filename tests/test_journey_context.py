"""Passive journey evidence: synthetic HA states, real plans, no worker or socket."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
from test_alarm import _config
from test_poll_presence import NOW, plan_at, schedule
from test_today_plan import _NOW, _REMOTE, _SHIFT, _SOURCE, _ZONE, _Clock

from commutecompass.config import Config
from commutecompass.models import Plan
from commutecompass.store import Store
from commutecompass.today import Commitment, SnapshotStore, SourceObservation, waking_day
from commutecompass.today.calendar import commitment_id
from commutecompass.today.companion import Companion
from commutecompass.today.journey import JourneyContext
from commutecompass.today.plan import journey_id, project_plan
from commutecompass.today.schema import document_validator
from commutecompass.today.snapshot import PublishedSnapshot, SnapshotContext

_HOME = SnapshotContext(_ZONE, "generation-a", traveling=False, rearm_pending=False)
_MINUTE = timedelta(minutes=1)
_PREP = datetime.fromisoformat("2026-12-21T21:31:00Z")


@pytest.fixture
def config(tmp_path: Path) -> Config:
    cfg = _config(tmp_path)
    cfg.home_assistant.entity_id = "device_tracker.private_fixture"
    cfg.home_assistant.min_gps_accuracy_meters = 50
    return cfg


@pytest.fixture
def ha(monkeypatch: pytest.MonkeyPatch) -> Mock:
    response = Mock()
    monkeypatch.setattr("commutecompass.today.journey.request_json", response)
    return response


def _states(at: datetime, *, lon: float = 0, accuracy: float = 10) -> list[dict[str, Any]]:
    # Synthetic equatorial zone. Deliberately keep the textual tracker state constant.
    return [
        {"entity_id": "device_tracker.private_fixture", "state": "home",
         "last_updated": at.isoformat(),
         "attributes": {"latitude": 0, "longitude": lon, "gps_accuracy": accuracy}},
        {"entity_id": "zone.home", "state": "1",
         "attributes": {"latitude": 0, "longitude": 0, "radius": 100}},
    ]


def _plan(now: datetime, *items: Commitment, complete: bool = True,
          revision: int = 7) -> PublishedSnapshot:
    day = waking_day(now, _ZONE)
    source = SourceObservation("private", now, now + 3 * _MINUTE, commitments=items,
                               covered_day=day if complete else None)
    doc = project_plan(now, _ZONE, (source,), revision=revision)
    return PublishedSnapshot(json.dumps(doc).encode(), now, day.end, _HOME)


def test_opt_in_local_reads_clip_to_timeline_without_revising_v1(config: Config, ha: Mock) -> None:
    clock = _Clock()
    store = SnapshotStore(clock, validate_document=document_validator(), read_context=lambda: _HOME)
    sources = (replace(_SOURCE, expires_at=_NOW + _MINUTE),)
    today = store.publish(_ZONE, sources, context=_HOME)
    plan = store.read_plan()
    assert plan is not None
    before = today.body, plan.body
    ha.return_value = _states(_NOW)
    disabled = Companion(store, clock)
    disabled.publish_today(today, sources)
    disabled._refresh_journey(config)
    assert disabled.journey() is None
    ha.assert_not_called()

    enabled = Companion(store, clock, journey_context=True)
    enabled.publish_today(today, sources)
    enabled._refresh_journey(config)
    for _ in range(2):
        body = enabled.journey()
        assert body is not None
        assert json.loads(body) == {
            "version": 1, "revision": 1, "expires_at": "2026-12-21T16:43:00Z",
            "observed": {"state": "home", "observed_at": "2026-12-21T16:42:00Z"},
        }
    ha.assert_called_once()
    republished = store.publish(_ZONE, sources, context=_HOME)
    assert store.read_plan() == plan
    assert (republished.body, plan.body) == before
    enabled.publish_today(republished, sources)
    clock.set(_NOW + _MINUTE)
    assert enabled.journey() is None


def test_home_and_passive_exit_during_prep_omit_tracking_and_intent(
    config: Config, ha: Mock, caplog: pytest.LogCaptureFixture,
) -> None:
    plan = _plan(_PREP, _SHIFT)
    context = JourneyContext()
    ha.return_value = _states(_PREP)
    context.refresh(config, plan, _PREP)
    # Closed omission fixture: no label, raw fix, tracker, history, readiness or journey claim.
    expected = {
        "version": 1, "revision": 7, "expires_at": "2026-12-21T21:36:00Z",
        "scheduled": {"phase": "prep", "commitment_id": "fixture-c01",
                      "start_at": "2026-12-21T21:30:00Z", "end_at": "2026-12-21T22:12:00Z"},
        "observed": {"state": "home", "observed_at": "2026-12-21T21:31:00Z"},
    }
    assert context.document(plan, _PREP) == expected
    away = _PREP + _MINUTE
    ha.return_value = _states(away, lon=0.002345)
    context.refresh(config, plan, away)
    expected["observed"] = {"state": "departed_home", "observed_at": "2026-12-21T21:32:00Z"}
    assert context.document(plan, away) == expected
    context.refresh(config, plan, away + _MINUTE)
    assert context.document(plan, away + _MINUTE) == expected
    assert "observed" not in context.document(plan, _PREP + 5 * _MINUTE)
    # A stale home fix must not re-arm departure, even after a successful fetch.
    ha.return_value = _states(_PREP)
    context.refresh(config, plan, _PREP + 6 * _MINUTE)
    assert "observed" not in context.document(plan, _PREP + 6 * _MINUTE)
    ha.side_effect = ValueError("device_tracker.private_fixture longitude=0.002345")
    context.refresh(config, plan, _PREP + 6 * _MINUTE)
    assert "private_fixture" not in caplog.text and "0.002345" not in caplog.text


@pytest.mark.parametrize("case", ["away_only", "edge", "expired_home", "same_instant",
                                  "stale", "future", "inaccurate", "disabled", "cleared"])
def test_uncertain_or_unauthorized_transition_omits_observation(
    config: Config, ha: Mock, case: str,
) -> None:
    plan = _plan(_PREP, _SHIFT)
    context = JourneyContext()
    if case != "away_only":
        ha.return_value = _states(_PREP)
        context.refresh(config, plan, _PREP)
        assert "observed" in context.document(plan, _PREP)
    if case == "cleared":
        context.clear()
    if case == "disabled":
        config.home_assistant.enabled = False
        ha.reset_mock()
    now = _PREP + (6 if case == "expired_home" else 1) * _MINUTE
    captured = {"stale": now - 6 * _MINUTE, "future": now + _MINUTE,
                "same_instant": _PREP}.get(case, now)
    # ~105 m from center with 10 m uncertainty still overlaps the zone.
    ha.return_value = _states(captured, lon=0.00094 if case == "edge" else 0.002,
                              accuracy=51 if case == "inaccurate" else 10)
    context.refresh(config, plan, now)
    assert "observed" not in context.document(plan, now)
    if case == "disabled":
        ha.assert_not_called()


def test_gap_requires_complete_coverage_and_stops_at_prep() -> None:
    now = _PREP - 2 * _MINUTE
    context = JourneyContext()
    partial = _plan(now, _REMOTE, _SHIFT, complete=False)
    assert "scheduled" not in context.document(partial, now)
    plan = _plan(now, _REMOTE, _SHIFT)
    assert context.document(plan, now) == {
        "version": 1, "revision": 7, "expires_at": "2026-12-21T21:30:00Z",
        "scheduled": {"phase": "between", "commitment_id": "fixture-c01",
                      "start_at": "2026-12-21T20:00:00Z", "end_at": "2026-12-21T21:30:00Z"},
    }


def test_leave_boundary_rejects_replayed_fix_and_clock_never_proves_progress(
    config: Config, ha: Mock,
) -> None:
    leave = datetime.fromisoformat("2026-12-21T22:12:00Z")
    now = leave - _MINUTE
    plan = _plan(now, _SHIFT)
    context = JourneyContext()
    ha.return_value = _states(now)
    context.refresh(config, plan, now)
    assert context.document(plan, now)["expires_at"] == "2026-12-21T22:12:00Z"
    context.refresh(config, plan, leave)
    for instant in (leave, _SHIFT.start_at, _SHIFT.end_at + _MINUTE):
        assert set(context.document(plan, instant)) == {"version", "revision", "expires_at"}


@pytest.mark.parametrize("traveling", [True, False])
def test_travel_and_rearm_clear_home_without_reading_ha(
    config: Config, ha: Mock, traveling: bool,
) -> None:
    context = JourneyContext()
    plan = _plan(_PREP, _SHIFT)
    ha.return_value = _states(_PREP)
    context.refresh(config, plan, _PREP)
    assert "observed" in context.document(plan, _PREP)
    isolated = replace(plan, context=replace(_HOME, traveling=traveling, rearm_pending=not traveling))
    context.refresh(config, isolated, _PREP)
    assert context.document(isolated, _PREP) == {}
    assert "observed" not in context.document(plan, _PREP)
    ha.assert_called_once()


def _commitment(saved: Plan) -> Commitment:
    assert saved.route is not None
    event = saved.event
    return Commitment(commitment_id(event), event.start, event.end, mode="in_person",
                      prep_at=saved.prep_at, leave_at=saved.leave_at,
                      journey_end_at=saved.route.arrive_at)


def test_destination_requires_unique_current_occurrence_and_never_writes_history(
    config: Config, ha: Mock, tmp_path: Path,
) -> None:
    store = Store(config.paths.db_path)
    store.init_schema()
    first, second = plan_at("one", lon=0.01), plan_at("two", lon=0.01)
    schedule(store, first)
    schedule(store, second)
    before = {p: p.read_bytes() for p in tmp_path.iterdir()}
    now = NOW + 15 * _MINUTE
    ha.return_value = _states(now, lon=0.01)
    context = JourneyContext()
    item = _commitment(first)
    plan = _plan(now, item)
    context.refresh(config, plan, now)
    assert context.document(plan, now)["observed"] == {
        "state": "near_destination", "observed_at": "2026-11-01T17:15:00Z",
        "commitment_id": item.occurrence_id, "journey_id": journey_id(item.occurrence_id),
        "start_at": "2026-11-01T18:00:00Z", "end_at": "2026-11-01T19:00:00Z",
    }
    retimed = _plan(now, replace(item, start_at=item.start_at + _MINUTE))
    for changed in (_plan(now, item, revision=8), retimed,
                    replace(plan, context=replace(_HOME, generation="generation-b"))):
        assert "observed" not in context.document(changed, now)
    ambiguous = _plan(now, item, _commitment(second))
    for changed in (retimed, ambiguous):
        context.refresh(config, changed, now)
        assert "observed" not in context.document(changed, now)
    assert {p: p.read_bytes() for p in tmp_path.iterdir()} == before
