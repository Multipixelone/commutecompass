"""Producer replay of the frozen Commonplace Today v1 fixture manifest.

Vectors are vendored verbatim from 6594aba615f0a2ec491e3647568fdf10e9ac4016.
Wire-only data (including interval endpoints and observation outcomes) is never
passed into the producer as evidence. Consumer compact rendering is out of scope.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from jsonschema import ValidationError

from commutecompass.today import (
    AlarmEvidence,
    Commitment,
    PhoneObservation,
    PlannedObservation,
    PlaybackObservation,
    SnapshotStore,
    SourceObservation,
    WakingDay,
)
from commutecompass.today.schema import document_validator

_ROOT = Path(__file__).parent / "fixtures" / "today"
_at = datetime.fromisoformat


def _load(file: str) -> Any:
    return json.loads((_ROOT / file).read_text(encoding="utf-8"))


def _instant(raw: str | None) -> datetime | None:
    return _at(raw) if raw is not None else None


def _sources(vector: dict[str, Any]) -> tuple[SourceObservation, ...]:
    timeline, day = vector["timeline"], vector["waking_day"]
    if timeline["availability"] == "unavailable":
        return (SourceObservation("synthetic-missing", None, None),)
    commitments = tuple(
        Commitment(
            e["id"], _at(e["start_at"]), _at(e["end_at"]), label=e["label"], mode=e["mode"],
            prep_at=_instant(e["prep_at"]), leave_at=_instant(e["leave_at"]),
        ) for e in timeline["commitments"]
    )
    return (SourceObservation(
        "synthetic-calendar", _at(timeline["observed_at"]), _at(timeline["expires_at"]),
        commitments=commitments,
        covered_day=(WakingDay(_at(day["start"]), _at(day["end"]))
                     if timeline["availability"] == "available" else None),
    ),)


def _alarm(vector: dict[str, Any]) -> AlarmEvidence:
    plan, phone, play = (vector["alarm"][scope] for scope in ("planned", "phone", "playback"))
    return AlarmEvidence(
        planned=None if plan["state"] == "unknown" else PlannedObservation(
            _at(plan["observed_at"]), _at(plan["expires_at"]), plan["state"],
            plan["kind"], _instant(plan["wake_at"]), _instant(plan["deadline_at"]),
        ),
        phone=None if phone["state"] == "unknown" else PhoneObservation(
            _at(phone["observed_at"]), _at(phone["expires_at"]), plan["kind"],
            _at(plan["wake_at"]), _at(phone["wake_at"]),
        ),
        playback=None if play["state"] == "unknown" else PlaybackObservation(
            _at(play["observed_at"]), _at(play["expires_at"]), "ringing", False, 30,
            play["session_id"], play["ring_id"], _instant(play["original_at"]),
            _instant(play["checked_at"]), "running",
        ),
    )


def _assert_generated_fields(generated: dict[str, Any], vector: dict[str, Any]) -> None:
    # The remote example has additive fields. They are valid on the wire but
    # aren't input evidence, and the producer need not emit them back.
    for name in (
        "version", "source", "observed_at", "expires_at", "timezone", "waking_day", "alarm",
    ):
        assert generated[name] == vector[name], name
    timeline, expected = generated["timeline"], vector["timeline"]
    for name in ("availability", "observed_at", "expires_at", "usable_intervals"):
        assert timeline[name] == expected[name], name
    for actual, row in zip(timeline["commitments"], expected["commitments"], strict=True):
        assert actual == {k: v for k, v in row.items() if k != "example_extension"}


_CASES = _load("cases.json")


@pytest.mark.parametrize("case", _CASES, ids=[case["id"] for case in _CASES])
def test_pinned_producer_cases(case: dict[str, Any]) -> None:
    vector = _load(case["file"])
    validate = document_validator()
    expect = case["expect"]
    if not expect["schema_valid"]:
        with pytest.raises(ValidationError):
            validate(vector)
        return
    validate(vector)
    now = _at(case["now"])
    if not expect["semantic_valid"]:
        _assert_semantic_negative(case["id"], vector, now)
        return

    clock = _at(vector["observed_at"])
    store = SnapshotStore(lambda: clock, validate_document=validate)
    record = store.publish(vector["timezone"], _sources(vector), alarm=_alarm(vector))
    _assert_generated_fields(json.loads(record.body), vector)

    clock = now
    read = store.read()
    if expect["freshness"] == "expired":
        assert read is None
        return
    assert read == record  # Reading must neither refresh nor rewrite any branch.

    # A fresh publication at the read clock uses the same independent source
    # evidence, which may now be expired. Assert the requested branch states
    # on that new projection, not a test-only imitation of the consumer.
    fresh = store.publish(vector["timezone"], _sources(vector), alarm=_alarm(vector))
    document = json.loads(fresh.body)
    for branch in ("phone", "playback"):
        if branch in expect:
            assert document["alarm"][branch]["state"] == expect[branch]
    if case["id"] == "timeline-expired-with-playback":
        assert document["timeline"]["availability"] == "unavailable"
    intervals = document["timeline"]["usable_intervals"]
    match case["id"]:
        case "last-second-before-prep":
            assert _at(intervals[0]["end"]) - now == timedelta(seconds=1)
        case "exact-prep-boundary":
            assert _at(intervals[0]["end"]) == now
        case "overlapping-commitments-still-protected":
            assert _at(intervals[0]["end"]) < now < _at(intervals[1]["start"])
        case "usable-start-after-overlap":
            assert _at(intervals[1]["start"]) == now


def _assert_semantic_negative(case: str, vector: dict[str, Any], now: datetime) -> None:
    # There is no producer entry point for an arbitrary wire object. Build
    # only typed source records; check that assembly cannot emit the defect.
    clock = now
    store = SnapshotStore(lambda: clock, validate_document=document_validator())
    if case == "future-observation":
        clock = _at(vector["observed_at"])
        store.publish(vector["timezone"], _sources(vector))
        clock = now
        assert store.read() is None
        future = replace(_sources(vector)[0], observed_at=_at(vector["observed_at"]))
        with pytest.raises(ValueError):
            store.publish(vector["timezone"], (future,))
    else:
        record = store.publish(vector["timezone"], _sources(vector))
        document = json.loads(record.body)
        if case == "expiry-after-waking-day":
            assert document["expires_at"] == vector["waking_day"]["end"]
        elif case in {"dangling-before-id", "reversed-boundaries", "interval-overlaps-protection"}:
            valid = "overlapping-commitments"
            if case != "interval-overlaps-protection":
                valid = "before-work"
            assert document["timeline"]["usable_intervals"] == _load(
                f"valid/{valid}.json",
            )["timeline"]["usable_intervals"]
        else:
            pytest.fail(f"Unmapped producer semantic negative: {case}")
