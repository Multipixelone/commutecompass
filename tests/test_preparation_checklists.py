"""Checklist consumers get occurrence timing, never planner-owned item state."""

from dataclasses import replace
from datetime import datetime, timedelta

import pytest

from commutecompass.today import Commitment
from commutecompass.today.anchors import anchor
from commutecompass.today.companion_evidence import CompanionEvidence

_at = datetime.fromisoformat
_NOW = _at("2026-12-21T13:00:00Z")
_CLASS = Commitment(
    "class-01", _at("2026-12-21T15:00:00Z"), _at("2026-12-21T16:00:00Z"),
    label="Private recurring class", mode="in_person", prep_at=_at("2026-12-21T14:00:00Z"),
    leave_at=_at("2026-12-21T14:30:00Z"),
)
_TODAY = CompanionEvidence(
    "today", "31", _NOW, _at("2026-12-21T13:03:00Z"), (_CLASS,), lambda start, end: True,
)
_UNKNOWN = {"status": "unknown"}


def _request(evidence: CompanionEvidence, kind: str) -> dict[str, object]:
    item, = evidence.commitments
    return {
        "source": evidence.source, "version": evidence.version, "kind": kind,
        "occurrence_id": item.occurrence_id, "start_at": item.start_at.isoformat(),
        "end_at": item.end_at.isoformat(),
    }


def test_effective_prep_and_leave_reissued_after_adjustment_and_remote_conversion() -> None:
    prep, leave = _request(_TODAY, "prep"), _request(_TODAY, "leave")
    assert anchor(prep, _TODAY, _NOW)["anchor_at"] == "2026-12-21T14:00:00Z"
    assert anchor(leave, _TODAY, _NOW)["anchor_at"] == "2026-12-21T14:30:00Z"
    adjusted = replace(_CLASS, prep_at=_at("2026-12-21T13:50:00Z"))
    revised = replace(_TODAY, version="32", commitments=(adjusted,))
    assert anchor(prep, revised, _NOW) == _UNKNOWN
    assert anchor(_request(revised, "prep"), revised, _NOW)["anchor_at"] == "2026-12-21T13:50:00Z"
    assert anchor(_request(revised, "leave"), revised, _NOW)["anchor_at"] == "2026-12-21T14:30:00Z"
    remote = replace(adjusted, mode="remote", leave_at=None, prep_at=_at("2026-12-21T14:35:00Z"))
    current = replace(revised, version="33", commitments=(remote,))
    assert anchor(_request(current, "prep"), current, _NOW)["anchor_at"] == "2026-12-21T14:35:00Z"
    assert anchor(_request(current, "leave"), current, _NOW) == _UNKNOWN


def test_stable_id_does_not_authorize_obsolete_bounds_or_cancelled_occurrence() -> None:
    moved = replace(
        _CLASS, start_at=_at("2026-12-21T15:30:00Z"), end_at=_at("2026-12-21T16:30:00Z"),
        prep_at=_at("2026-12-21T14:30:00Z"), leave_at=_at("2026-12-21T15:00:00Z"),
    )
    current = replace(_TODAY, version="32", commitments=(moved,))
    request = _request(current, "prep")
    assert anchor(request, current, _NOW)["anchor_at"] == "2026-12-21T14:30:00Z"
    for field in ("start_at", "end_at"):
        old = {**request, field: _request(_TODAY, "prep")[field]}
        assert anchor(old, current, _NOW) == _UNKNOWN
    assert anchor(request, replace(current, commitments=()), _NOW) == _UNKNOWN
    assert anchor(request, replace(current, commitments=(replace(moved, prep_at=None),)), _NOW) == _UNKNOWN


@pytest.mark.parametrize(("start", "expected", "custom"), [
    ("2026-03-08T03:00:00-04:00", "2026-03-08T01:00:00Z", "2026-03-08T02:00:00Z"),
    ("2026-11-01T03:00:00-05:00", "2026-11-01T00:00:00Z", "2026-11-01T01:00:00Z"),
    # Late local event: UTC has already rolled into the next date.
    ("2026-07-03T22:00:00-04:00", "2026-07-03T00:00:00Z", "2026-07-03T01:00:00Z"),
])
def test_previous_civil_evening_needs_forecast_coverage(start: str, expected: str, custom: str) -> None:
    now = _at(expected) - timedelta(minutes=30)
    item = Commitment(
        "class-02", _at(start), _at(start) + timedelta(hours=1), mode="remote",
        prep_at=_at(start) - timedelta(minutes=15),
    )
    forecast = CompanionEvidence(
        "outlook", "forecast-12", now, now + timedelta(minutes=3), (item,),
        lambda begin, end: now <= begin < end <= item.end_at,
    )
    request = _request(forecast, "evening_before")
    assert anchor(request, forecast, now)["anchor_at"] == expected
    assert anchor(request, replace(forecast, evening_hour=21), now)["anchor_at"] == custom
    assert anchor(request, forecast, forecast.expires_at) == _UNKNOWN
    partial = replace(forecast, covers=lambda begin, end: begin >= item.start_at)
    assert anchor(request, partial, now) == _UNKNOWN
    today = replace(forecast, source="today")
    assert anchor(_request(today, "evening_before"), today, now) == _UNKNOWN
    assert anchor(request, today, now) == _UNKNOWN


def test_recurrence_returns_only_this_occurrences_timing() -> None:
    tomorrow = replace(
        _TODAY, version="47", observed_at=_at("2026-12-22T13:00:00Z"),
        expires_at=_at("2026-12-22T13:03:00Z"), commitments=(replace(
            _CLASS, occurrence_id="class-02", start_at=_at("2026-12-22T15:00:00Z"),
            end_at=_at("2026-12-22T16:00:00Z"), prep_at=_at("2026-12-22T14:05:00Z"),
            leave_at=_at("2026-12-22T14:35:00Z"),
        ),),
    )
    for evidence, prep, expires in (
        (_TODAY, "2026-12-21T14:00:00Z", "2026-12-21T13:03:00Z"),
        (tomorrow, "2026-12-22T14:05:00Z", "2026-12-22T13:03:00Z"),
    ):
        request = _request(evidence, "prep")
        assert anchor(request, evidence, evidence.observed_at) == {
            **request, "anchor_at": prep, "expires_at": expires, "status": "ok",
        }
        assert anchor({**request, "items": []}, evidence, evidence.observed_at) == _UNKNOWN
    stale = {**_request(tomorrow, "prep"), "occurrence_id": "class-01"}
    assert anchor(stale, tomorrow, tomorrow.observed_at) == _UNKNOWN
