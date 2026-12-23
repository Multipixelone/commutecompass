"""Waking-day plan v1 producer contracts: projection, revision persistence and Unix HTTP."""

from __future__ import annotations

import copy
import json
import socket
import sys
from collections.abc import Callable
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from threading import Lock
from typing import Any

import pytest

from commutecompass.config import CalendarSpec
from commutecompass.models import Event, Plan, Route
from commutecompass.today import (
    Commitment,
    SnapshotStore,
    SourceObservation,
    TodayServer,
    WakingDay,
    project_today,
)
from commutecompass.today.calendar import Timing, commitment_id, observe_calendar
from commutecompass.today.plan import (
    MAX_REVISION,
    RevisionState,
    RevisionStore,
    journey_id,
    project_plan,
    validate_plan_document,
)
from commutecompass.today.planning import _timing
from commutecompass.today.schema import document_validator

_at = datetime.fromisoformat
_ZONE = "America/New_York"
_NOW = _at("2026-12-21T16:42:00Z")
_DAY = WakingDay(_at("2026-12-21T09:00:00Z"), _at("2026-12-22T09:00:00Z"))
_NEXT_DAY = WakingDay(_at("2026-12-22T09:00:00Z"), _at("2026-12-23T09:00:00Z"))
_CAL = CalendarSpec(id="synthetic-calendar-id", name="Synthetic calendar")
_LEAD = timedelta(hours=2)

_SHIFT = Commitment(
    "fixture-c01",
    _at("2026-12-21T23:00:00Z"),
    _at("2026-12-22T04:00:00Z"),
    label="Sample shift — café",
    mode="in_person",
    prep_at=_at("2026-12-21T16:30:00-05:00"),
    leave_at=_at("2026-12-21T22:12:00Z"),
    journey_end_at=_at("2026-12-21T22:50:00Z"),
)
_REMOTE = Commitment(
    "fixture-c02",
    _at("2026-12-21T19:00:00Z"),
    _at("2026-12-21T20:00:00Z"),
    label="Remote check-in",
    mode="remote",
    prep_at=_at("2026-12-21T18:45:00Z"),
)
_SOURCE = SourceObservation(
    "private-synthetic-calendar-key",
    _NOW,
    _at("2026-12-21T16:45:00Z"),
    covered_day=_DAY,
    commitments=(_SHIFT, _REMOTE),
)
_GET_TODAY = b"GET /v1/today HTTP/1.1\r\nHost: localhost\r\n\r\n"
_GET_PLAN = b"GET /v1/plan HTTP/1.1\r\nHost: localhost\r\n\r\n"


class _Clock:
    def __init__(self, now: datetime = _NOW) -> None:
        self._now = now
        self._lock = Lock()

    def __call__(self) -> datetime:
        with self._lock:
            return self._now

    def set(self, now: datetime) -> None:
        with self._lock:
            self._now = now


@pytest.fixture
def socket_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    if sys.platform != "linux" or not Path("/proc/self/fd").is_dir():
        pytest.skip("Today Unix listener requires Linux procfs")
    directory = tmp_path_factory.mktemp("today-plan")
    directory.chmod(0o700)
    return directory / "today.sock"


def _request(path: Path, request: bytes) -> tuple[int, dict[bytes, bytes], bytes]:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(3)
        client.connect(str(path))
        client.sendall(request)
        with client.makefile("rb") as wire:
            response = wire.read(70_000)
    head, separator, body = response.partition(b"\r\n\r\n")
    assert separator
    status, *lines = head.split(b"\r\n")
    protocol, code, _ = status.split(b" ", 2)
    assert protocol in {b"HTTP/1.0", b"HTTP/1.1"}
    headers: dict[bytes, bytes] = {}
    for line in lines:
        key, value = line.split(b":", 1)
        assert key.lower() not in headers
        headers[key.lower()] = value.strip()
    assert headers[b"content-type"].split(b";", 1)[0] == b"application/json"
    assert headers[b"cache-control"] == b"no-store"
    assert int(headers[b"content-length"]) == len(body) <= 65_536
    return int(code), headers, body


def _json_object(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    document = dict(pairs)
    assert len(document) == len(pairs), "duplicate JSON members on the wire"
    return document


def _assert_error(result: tuple[int, dict[bytes, bytes], bytes], code: int) -> None:
    status, headers, body = result
    assert status == code
    assert json.loads(body.decode("utf-8"), object_pairs_hook=_json_object) == {
        "version": 1,
        "error": "unavailable",
    }
    if code == 405:
        assert headers[b"allow"] == b"GET"


def _valid_plan_doc() -> dict[str, Any]:
    second_shift = Commitment(
        "fixture-c03",
        _at("2026-12-22T01:00:00Z"),
        _at("2026-12-22T02:00:00Z"),
        label="Late appointment",
        mode="in_person",
        prep_at=_at("2026-12-21T23:45:00Z"),
        leave_at=_at("2026-12-22T00:15:00Z"),
        journey_end_at=_at("2026-12-22T01:00:00Z"),
    )
    source = replace(_SOURCE, commitments=(_SHIFT, _REMOTE, second_shift))
    return project_plan(
        _NOW,
        _ZONE,
        (source,),
        revision=1,
        prior_cancelled_ids=("fixture-B", "fixture-a"),
    )


# Catches: missing outbound journeys, journeys emitted for remote commitments or
# invalid arrival bounds, journey_id changing on retiming, or leaking private
# source/journey fields onto commitment rows.
def test_project_plan_complete_coverage_journeys_and_stable_journey_id() -> None:
    exact_arrival = Commitment(
        "fixture-c03",
        _at("2026-12-22T01:00:00Z"),
        _at("2026-12-22T02:00:00Z"),
        label="Exact arrival",
        mode="in_person",
        prep_at=_at("2026-12-21T23:45:00Z"),
        leave_at=_at("2026-12-22T00:15:00Z"),
        journey_end_at=_at("2026-12-22T01:00:00Z"),
    )
    no_journey = Commitment(
        "fixture-c04",
        _at("2026-12-22T03:00:00Z"),
        _at("2026-12-22T04:00:00Z"),
        label="In-person without route interval",
        mode="in_person",
        prep_at=_at("2026-12-22T02:00:00Z"),
        leave_at=_at("2026-12-22T02:30:00Z"),
        journey_end_at=None,
    )
    source = replace(_SOURCE, commitments=(no_journey, exact_arrival, _SHIFT, _REMOTE))

    plan: dict[str, Any] = project_plan(_NOW, _ZONE, (source,), revision=1)
    validate_plan_document(plan)

    assert plan["version"] == 1
    assert plan["source"] == "commutecompass"
    assert plan["revision"] == 1
    assert plan["timezone"] == _ZONE
    assert plan["observed_at"] == "2026-12-21T16:42:00Z"
    assert plan["expires_at"] == "2026-12-22T09:00:00Z"
    assert plan["waking_day"] == {
        "start": "2026-12-21T09:00:00Z",
        "end": "2026-12-22T09:00:00Z",
    }
    assert plan["coverage"] == "complete"
    assert plan["cancelled_ids"] == []
    assert [row["id"] for row in plan["commitments"]] == [
        "fixture-c02",
        "fixture-c01",
        "fixture-c03",
        "fixture-c04",
    ]
    assert plan["commitments"][0]["mode"] == "remote"
    assert plan["commitments"][0]["leave_at"] is None
    assert all("journey_end_at" not in row for row in plan["commitments"])

    expected_j1 = journey_id("fixture-c01")
    expected_j3 = journey_id("fixture-c03")
    assert expected_j1 != expected_j3
    assert plan["journeys"] == [
        {
            "id": expected_j1,
            "commitment_id": "fixture-c01",
            "kind": "outbound",
            "start_at": "2026-12-21T22:12:00Z",
            "end_at": "2026-12-21T22:50:00Z",
        },
        {
            "id": expected_j3,
            "commitment_id": "fixture-c03",
            "kind": "outbound",
            "start_at": "2026-12-22T00:15:00Z",
            "end_at": "2026-12-22T01:00:00Z",
        },
    ]
    wire = json.dumps(plan)
    assert "private-synthetic-calendar-key" not in wire
    assert "journey_end_at" not in wire

    # Retiming the same occurrence preserves its deterministic journey_id.
    retimed_shift = replace(
        _SHIFT,
        start_at=_at("2026-12-21T23:30:00Z"),
        end_at=_at("2026-12-22T04:30:00Z"),
        prep_at=_at("2026-12-21T22:00:00Z"),
        leave_at=_at("2026-12-21T22:40:00Z"),
        journey_end_at=_at("2026-12-21T23:20:00Z"),
    )
    retimed: dict[str, Any] = project_plan(
        _NOW + timedelta(minutes=5),
        _ZONE,
        (replace(_SOURCE, observed_at=_NOW + timedelta(minutes=5),
                 expires_at=_NOW + timedelta(minutes=8), commitments=(retimed_shift,)),),
        revision=2,
    )
    validate_plan_document(retimed)
    (retimed_journey,) = retimed["journeys"]
    assert retimed_journey["id"] == expected_j1
    assert retimed_journey["start_at"] == "2026-12-21T22:40:00Z"
    assert retimed_journey["end_at"] == "2026-12-21T23:20:00Z"


# Catches: claiming complete coverage when a source is missing, unattested, or a
# commitment has unknown timing; or emitting rows under unavailable coverage.
def test_project_plan_partial_and_unavailable_coverage() -> None:
    missing = SourceObservation("second-calendar", None, None)
    partial_missing: dict[str, Any] = project_plan(_NOW, _ZONE, (_SOURCE, missing), revision=1)
    validate_plan_document(partial_missing)
    assert partial_missing["coverage"] == "partial"
    assert [row["id"] for row in partial_missing["commitments"]] == ["fixture-c02", "fixture-c01"]
    assert len(partial_missing["journeys"]) == 1

    unattested = project_plan(_NOW, _ZONE, (replace(_SOURCE, covered_day=None),), revision=1)
    validate_plan_document(unattested)
    assert unattested["coverage"] == "partial"

    unknown_timing = Commitment(
        "fixture-unknown",
        _at("2026-12-21T21:00:00Z"),
        _at("2026-12-21T22:00:00Z"),
        mode="in_person",
        prep_at=None,
        leave_at=_at("2026-12-21T20:20:00Z"),
        journey_end_at=_at("2026-12-21T20:55:00Z"),
    )
    partial_unknown: dict[str, Any] = project_plan(
        _NOW, _ZONE, (replace(_SOURCE, commitments=(_SHIFT, unknown_timing)),), revision=1,
    )
    validate_plan_document(partial_unknown)
    assert partial_unknown["coverage"] == "partial"
    unknown_row = next(
        row for row in partial_unknown["commitments"] if row["id"] == "fixture-unknown"
    )
    assert unknown_row["timing"] == "unknown"
    assert unknown_row["prep_at"] is None
    assert unknown_row["leave_at"] is None
    assert [j["commitment_id"] for j in partial_unknown["journeys"]] == ["fixture-c01"]

    expired = replace(
        _SOURCE,
        observed_at=_NOW - timedelta(minutes=5),
        expires_at=_NOW - timedelta(minutes=2),
    )
    for sources in ((), (missing,), (expired,)):
        unavailable = project_plan(_NOW, _ZONE, sources, revision=1)
        validate_plan_document(unavailable)
        assert unavailable["coverage"] == "unavailable"
        assert unavailable["commitments"] == []
        assert unavailable["journeys"] == []


# Catches: dropping same-day cancellations, re-introducing a cancelled commitment
# on replay, locale/case-insensitive sorting instead of Unicode code point order,
# or wiping cancelled_ids during coverage loss.
def test_project_plan_cancelled_ids_terminal_sorted_disjoint_and_retained_on_loss() -> None:
    # Unicode code points: 'B' (U+0042) < 'Z' (U+005A) < 'a' (U+0061) < 'é' (U+00E9).
    replayed_cancelled = replace(_SHIFT, occurrence_id="fixture-a")
    source = replace(
        _SOURCE,
        commitments=(replayed_cancelled, _REMOTE),
        cancelled_ids=("fixture-é", "fixture-B", "fixture-a"),
    )
    plan: dict[str, Any] = project_plan(
        _NOW,
        _ZONE,
        (source,),
        revision=2,
        prior_cancelled_ids=("fixture-Z", "fixture-a"),
    )
    validate_plan_document(plan)
    assert plan["cancelled_ids"] == ["fixture-B", "fixture-Z", "fixture-a", "fixture-é"]
    assert [row["id"] for row in plan["commitments"]] == ["fixture-c02"]
    assert plan["journeys"] == []
    assert set(plan["cancelled_ids"]).isdisjoint(row["id"] for row in plan["commitments"])

    # Coverage loss still preserves all prior same-day cancellations.
    lost: dict[str, Any] = project_plan(
        _NOW,
        _ZONE,
        (SourceObservation("missing-calendar", None, None),),
        revision=3,
        prior_cancelled_ids=plan["cancelled_ids"],
    )
    validate_plan_document(lost)
    assert lost["coverage"] == "unavailable"
    assert lost["commitments"] == []
    assert lost["journeys"] == []
    assert lost["cancelled_ids"] == ["fixture-B", "fixture-Z", "fixture-a", "fixture-é"]


# Catches: wire validator accepting invalid revisions (including bool), invalid or
# out-of-window timestamps, violated journey bounds, unsorted IDs, or overlapping
# active/cancelled IDs.
def test_validate_plan_document_accepts_revision_boundaries() -> None:
    for rev in (1, MAX_REVISION):
        doc = _valid_plan_doc()
        doc["revision"] = rev
        validate_plan_document(doc)


@pytest.mark.parametrize("case", [
    "bool-true-revision",
    "bool-false-revision",
    "zero-revision",
    "negative-revision",
    "overflow-revision",
    "non-utc-offset",
    "feb-29-non-leap",
    "observed-before-day-start",
    "expires-equal-observed",
    "expires-after-day-end",
    "journey-start-mismatch-leave",
    "journey-end-after-commitment-start",
    "journey-zero-length",
    "journey-for-remote",
    "journey-dangling-commitment",
    "duplicate-journey-for-commitment",
    "unsorted-commitments-by-start",
    "unsorted-commitments-by-codepoint",
    "unsorted-journeys-by-start",
    "unsorted-journeys-by-codepoint",
    "unsorted-cancelled-ids",
    "duplicate-cancelled-ids",
    "overlapping-cancelled-and-active",
    "unavailable-with-commitments",
    "unavailable-with-journeys",
    "complete-with-unknown-timing",
])
def test_validate_plan_document_rejects_invalid_documents(case: str) -> None:
    doc = copy.deepcopy(_valid_plan_doc())
    match case:
        case "bool-true-revision":
            doc["revision"] = True
        case "bool-false-revision":
            doc["revision"] = False
        case "zero-revision":
            doc["revision"] = 0
        case "negative-revision":
            doc["revision"] = -5
        case "overflow-revision":
            doc["revision"] = MAX_REVISION + 1
        case "non-utc-offset":
            doc["observed_at"] = "2026-12-21T16:42:00+00:00"
        case "feb-29-non-leap":
            doc["observed_at"] = "2026-02-29T12:00:00Z"
        case "observed-before-day-start":
            doc["waking_day"]["start"] = "2026-12-21T17:00:00Z"
        case "expires-equal-observed":
            doc["expires_at"] = doc["observed_at"]
        case "expires-after-day-end":
            doc["expires_at"] = "2026-12-22T09:00:01Z"
        case "journey-start-mismatch-leave":
            doc["journeys"][0]["start_at"] = "2026-12-21T22:11:00Z"
        case "journey-end-after-commitment-start":
            doc["journeys"][0]["end_at"] = "2026-12-21T23:01:00Z"
        case "journey-zero-length":
            doc["journeys"][0]["end_at"] = doc["journeys"][0]["start_at"]
        case "journey-for-remote":
            doc["journeys"][0]["commitment_id"] = "fixture-c02"
        case "journey-dangling-commitment":
            doc["journeys"][0]["commitment_id"] = "nonexistent-commitment"
        case "duplicate-journey-for-commitment":
            dup = copy.deepcopy(doc["journeys"][0])
            dup["id"] = "z-duplicate-journey"
            doc["journeys"].insert(1, dup)
        case "unsorted-commitments-by-start":
            doc["commitments"][0], doc["commitments"][1] = (
                doc["commitments"][1],
                doc["commitments"][0],
            )
        case "unsorted-commitments-by-codepoint":
            row_a = copy.deepcopy(doc["commitments"][0])
            row_z = copy.deepcopy(doc["commitments"][0])
            row_a["id"], row_z["id"] = "id-a", "id-Z"
            doc["commitments"] = [row_a, row_z]
            doc["journeys"] = []
        case "unsorted-journeys-by-start":
            doc["journeys"].reverse()
        case "unsorted-journeys-by-codepoint":
            c_a = copy.deepcopy(doc["commitments"][1])
            c_z = copy.deepcopy(doc["commitments"][1])
            c_a["id"], c_z["id"] = "c-a", "c-Z"
            doc["commitments"] = [c_z, c_a]
            j_a = copy.deepcopy(doc["journeys"][0])
            j_z = copy.deepcopy(doc["journeys"][0])
            j_a["id"], j_a["commitment_id"] = "j-a", "c-a"
            j_z["id"], j_z["commitment_id"] = "j-Z", "c-Z"
            doc["journeys"] = [j_a, j_z]
        case "unsorted-cancelled-ids":
            doc["cancelled_ids"] = ["fixture-a", "fixture-B"]
        case "duplicate-cancelled-ids":
            doc["cancelled_ids"] = ["fixture-B", "fixture-B"]
        case "overlapping-cancelled-and-active":
            doc["cancelled_ids"] = ["fixture-B", "fixture-a", "fixture-c01"]
        case "unavailable-with-commitments":
            doc["coverage"] = "unavailable"
            doc["journeys"] = []
        case "unavailable-with-journeys":
            doc["coverage"] = "unavailable"
            doc["commitments"] = []
        case "complete-with-unknown-timing":
            doc["commitments"][0]["timing"] = "unknown"
            doc["commitments"][0]["prep_at"] = None
            doc["commitments"][0]["leave_at"] = None
        case _:
            pytest.fail(f"unhandled case: {case}")

    with pytest.raises(ValueError):
        validate_plan_document(doc)


# Catches: project_plan / project_today accepting bad revisions, future source
# observations, or non-positive plan lifetimes; or leaking journey_end_at on Today.
def test_project_plan_and_today_reject_invalid_revision_and_freshness() -> None:
    for bad_rev in (True, False, 0, -1, MAX_REVISION + 1):
        with pytest.raises(ValueError):
            project_plan(_NOW, _ZONE, (_SOURCE,), revision=bad_rev)
        with pytest.raises(ValueError):
            project_today(_NOW, _ZONE, (_SOURCE,), revision=bad_rev)

    future_source = replace(_SOURCE, observed_at=_NOW + timedelta(seconds=1))
    with pytest.raises(ValueError):
        project_plan(_NOW, _ZONE, (future_source,), revision=1)

    for bad_expiry in (_NOW, _NOW - timedelta(seconds=1)):
        with pytest.raises(ValueError):
            project_plan(_NOW, _ZONE, (_SOURCE,), revision=1, expires_at=bad_expiry)

    today_doc = project_today(_NOW, _ZONE, (_SOURCE,), revision=7)
    assert today_doc["revision"] == 7
    assert "journey_end_at" not in json.dumps(today_doc)


# Catches: Today/Plan revision drift, renewing Plan timestamps on unchanged live
# refreshes, failing to advance revision on retiming/coverage/cancellation/rollover,
# replaying a cancelled commitment into Today, or burning a revision when Today fails.
def test_snapshot_store_shared_revision_live_refresh_and_schedule_changes(
    tmp_path: Path,
) -> None:
    clock = _Clock(_NOW)
    state_path = tmp_path / "revision.json"
    validate_today = document_validator()
    reject_today = False

    def checked_today(document: dict[str, object]) -> None:
        if reject_today:
            raise ValueError("injected Today validation failure")
        validate_today(document)

    store = SnapshotStore(
        clock, validate_document=checked_today, revision_state_path=state_path,
    )

    # 1. Initial publish stamps revision 1 on both Today and Plan.
    today_1 = store.publish(_ZONE, (_SOURCE,))
    plan_1 = store.read_plan()
    assert plan_1 is not None
    today_doc_1 = json.loads(today_1.body)
    plan_doc_1 = json.loads(plan_1.body)
    validate_plan_document(plan_doc_1)
    assert today_doc_1["revision"] == plan_doc_1["revision"] == 1
    initial_journey_id = plan_doc_1["journeys"][0]["id"]

    # 2. Live refresh with identical schedule keeps revision 1 and does NOT renew Plan.
    t2 = _NOW + timedelta(seconds=60)
    clock.set(t2)
    refreshed_source = replace(_SOURCE, observed_at=t2, expires_at=t2 + timedelta(minutes=3))
    today_2 = store.publish(_ZONE, (refreshed_source,))
    plan_2 = store.read_plan()
    assert plan_2 == plan_1
    assert json.loads(today_2.body)["revision"] == 1
    assert json.loads(today_2.body)["observed_at"] == "2026-12-21T16:43:00Z"
    assert json.loads(plan_2.body)["observed_at"] == "2026-12-21T16:42:00Z"
    assert json.loads(plan_2.body)["expires_at"] == "2026-12-22T09:00:00Z"

    # 3. Retiming advances revision to 2 atomically on both endpoints.
    t3 = _NOW + timedelta(seconds=120)
    clock.set(t3)
    retimed_shift = replace(
        _SHIFT,
        leave_at=_at("2026-12-21T22:17:00Z"),
        journey_end_at=_at("2026-12-21T22:55:00Z"),
    )
    retimed_source = replace(
        refreshed_source,
        observed_at=t3,
        expires_at=t3 + timedelta(minutes=3),
        commitments=(retimed_shift, _REMOTE),
    )
    today_3 = store.publish(_ZONE, (retimed_source,))
    plan_3 = store.read_plan()
    assert plan_3 is not None
    plan_doc_3 = json.loads(plan_3.body)
    validate_plan_document(plan_doc_3)
    assert json.loads(today_3.body)["revision"] == plan_doc_3["revision"] == 2
    assert plan_doc_3["observed_at"] == "2026-12-21T16:44:00Z"
    assert plan_doc_3["journeys"][0]["id"] == initial_journey_id
    assert plan_doc_3["journeys"][0]["start_at"] == "2026-12-21T22:17:00Z"

    # 4. Failed Today validation must not mutate Plan or advance persisted revision.
    t_fail = _NOW + timedelta(seconds=150)
    clock.set(t_fail)
    reject_today = True
    with pytest.raises(ValueError, match="injected Today validation failure"):
        store.publish(
            _ZONE,
            (replace(retimed_source, observed_at=t_fail, expires_at=t_fail + timedelta(minutes=3),
                     covered_day=None),),
        )
    reject_today = False
    assert store.read_plan() == plan_3
    assert RevisionStore(state_path).current().revision == 2

    # 5. Coverage change advances revision to 3.
    t4 = _NOW + timedelta(seconds=180)
    clock.set(t4)
    partial_source = replace(
        retimed_source,
        observed_at=t4,
        expires_at=t4 + timedelta(minutes=3),
        covered_day=None,
    )
    today_4 = store.publish(_ZONE, (partial_source,))
    plan_4 = store.read_plan()
    assert plan_4 is not None
    plan_doc_4 = json.loads(plan_4.body)
    assert json.loads(today_4.body)["revision"] == plan_doc_4["revision"] == 3
    assert plan_doc_4["coverage"] == "partial"

    # 6. New cancellation advances revision to 4; replay cannot re-introduce it on Today or Plan.
    t5 = _NOW + timedelta(seconds=240)
    clock.set(t5)
    cancelled_source = SourceObservation(
        _SOURCE.source_id,
        t5,
        t5 + timedelta(minutes=3),
        covered_day=_DAY,
        commitments=(_REMOTE,),
        cancelled_ids=("fixture-c01",),
    )
    today_5 = store.publish(_ZONE, (cancelled_source,))
    plan_5 = store.read_plan()
    assert plan_5 is not None
    plan_doc_5 = json.loads(plan_5.body)
    assert json.loads(today_5.body)["revision"] == plan_doc_5["revision"] == 4
    assert plan_doc_5["cancelled_ids"] == ["fixture-c01"]
    assert [row["id"] for row in plan_doc_5["commitments"]] == ["fixture-c02"]
    assert plan_doc_5["journeys"] == []

    t6 = _NOW + timedelta(seconds=300)
    clock.set(t6)
    replayed_source = SourceObservation(
        _SOURCE.source_id,
        t6,
        t6 + timedelta(minutes=3),
        covered_day=_DAY,
        commitments=(_SHIFT, _REMOTE),
    )
    today_6 = store.publish(_ZONE, (replayed_source,))
    plan_6 = store.read_plan()
    assert plan_6 == plan_5
    today_doc_6 = json.loads(today_6.body)
    assert today_doc_6["revision"] == 4
    assert [row["id"] for row in today_doc_6["timeline"]["commitments"]] == ["fixture-c02"]

    # 7. Waking-day rollover advances revision to 5 and clears prior day's cancelled_ids.
    rollover = _NEXT_DAY.start
    clock.set(rollover)
    next_day_source = SourceObservation(
        _SOURCE.source_id,
        rollover,
        rollover + timedelta(minutes=3),
        covered_day=_NEXT_DAY,
        commitments=(),
    )
    today_7 = store.publish(_ZONE, (next_day_source,))
    plan_7 = store.read_plan()
    assert plan_7 is not None
    plan_doc_7 = json.loads(plan_7.body)
    validate_plan_document(plan_doc_7)
    assert json.loads(today_7.body)["revision"] == plan_doc_7["revision"] == 5
    assert plan_doc_7["waking_day"] == {
        "start": "2026-12-22T09:00:00Z",
        "end": "2026-12-23T09:00:00Z",
    }
    assert plan_doc_7["cancelled_ids"] == []


# Catches: revision reset or cancellation loss across restart, silent recovery from
# corrupt revision state, revision regression in RevisionStore.commit, or serving a
# future/expired plan from read_plan().
def test_revision_store_and_snapshot_store_restart_persistence_and_expiry(
    tmp_path: Path,
) -> None:
    state_path = tmp_path / "state" / "revision.json"
    clock = _Clock(_NOW)
    validate_today = document_validator()

    first_store = SnapshotStore(
        clock, validate_document=validate_today, revision_state_path=state_path,
    )
    first_store.publish(_ZONE, (_SOURCE,))
    t2 = _NOW + timedelta(seconds=60)
    clock.set(t2)
    first_store.publish(
        _ZONE,
        (SourceObservation(
            _SOURCE.source_id,
            t2,
            t2 + timedelta(minutes=3),
            covered_day=_DAY,
            commitments=(_REMOTE,),
            cancelled_ids=("fixture-c01",),
        ),),
    )
    assert RevisionStore(state_path).current() == RevisionState(2, _DAY, ("fixture-c01",))

    # Restarted SnapshotStore starts unreadable until publish, then continues strictly
    # above revision 2 and preserves same-day cancelled_ids even if source replays it.
    t3 = _NOW + timedelta(seconds=120)
    clock.set(t3)
    restarted = SnapshotStore(
        clock, validate_document=validate_today, revision_state_path=state_path,
    )
    assert restarted.read() is None
    assert restarted.read_plan() is None

    replayed = SourceObservation(
        _SOURCE.source_id,
        t3,
        t3 + timedelta(minutes=3),
        covered_day=_DAY,
        commitments=(_SHIFT, _REMOTE),
    )
    today_after = restarted.publish(_ZONE, (replayed,))
    plan_after = restarted.read_plan()
    assert plan_after is not None
    today_doc = json.loads(today_after.body)
    plan_doc = json.loads(plan_after.body)
    validate_plan_document(plan_doc)
    assert today_doc["revision"] == plan_doc["revision"] == 3
    assert plan_doc["cancelled_ids"] == ["fixture-c01"]
    assert [row["id"] for row in plan_doc["commitments"]] == ["fixture-c02"]
    assert [row["id"] for row in today_doc["timeline"]["commitments"]] == ["fixture-c02"]

    # read_plan() enforces [observed_at, expires_at) strictly without renewal.
    clock.set(plan_after.expires_at - timedelta(microseconds=1))
    assert restarted.read_plan() == plan_after
    clock.set(plan_after.expires_at)
    assert restarted.read_plan() is None
    clock.set(plan_after.observed_at - timedelta(microseconds=1))
    assert restarted.read_plan() is None

    # RevisionStore rejects non-increasing revisions, shrinking same-day cancellations,
    # and corrupt state files (fail closed, never reset to 0).
    rev_store = RevisionStore(state_path)
    with pytest.raises(ValueError):
        rev_store.commit(RevisionState(3, _DAY, ("fixture-c01",)))
    with pytest.raises(ValueError):
        rev_store.commit(RevisionState(4, _DAY, ()))

    corrupt_path = tmp_path / "corrupt-revision.json"
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(ValueError):
        RevisionStore(corrupt_path)


# Catches: missing/broken /v1/plan HTTP routing, wrong status/headers, revision
# mismatch across /v1/today and /v1/plan, expiring /v1/plan with Today's 180s TTL,
# renewing expiry on read, or performing upstream side effects during HTTP GET.
def test_unix_http_plan_endpoint_lifecycle_errors_expiry_and_no_side_effects(
    socket_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    clock = _Clock(_NOW)
    validate_today = document_validator()
    store = SnapshotStore(clock, validate_document=validate_today)
    attempts: list[str] = []

    def forbidden(name: str) -> Callable[..., None]:
        def fail(*args: object, **kwargs: object) -> None:
            attempts.append(name)
            raise AssertionError(f"Today HTTP attempted {name}")

        return fail

    for name in (
        "calendar_client.CalendarClient.fetch_events",
        "planner.plan_event",
        "routing.plan_route",
        "alarm_daemon.fetch_states",
        "ha_client.call_service",
        "ha_client.push_tomorrow_alarm",
        "notify.HomeAssistantAlarmNotifier.send",
        "notify.TelegramNotifier.send",
        "notify.StdoutNotifier.send",
    ):
        monkeypatch.setattr(f"commutecompass.{name}", forbidden(name))
    monkeypatch.setattr(socket, "getaddrinfo", forbidden("DNS resolution"))
    monkeypatch.setattr(socket, "create_connection", forbidden("IP connection"))

    with TodayServer(socket_path, store):
        _assert_error(_request(socket_path, _GET_PLAN), 503)
        _assert_error(_request(socket_path, _GET_TODAY), 503)

        published_today = store.publish(_ZONE, (_SOURCE,))
        published_plan = store.read_plan()
        assert published_plan is not None
        monkeypatch.setattr(store, "publish", forbidden("publish-on-read"))

        status_plan, headers_plan, body_plan = _request(socket_path, _GET_PLAN)
        assert (status_plan, body_plan) == (200, published_plan.body)
        assert headers_plan[b"content-type"] == b"application/json"
        assert headers_plan[b"cache-control"] == b"no-store"
        plan_doc = json.loads(body_plan.decode("utf-8"), object_pairs_hook=_json_object)
        validate_plan_document(plan_doc)

        status_today, _, body_today = _request(socket_path, _GET_TODAY)
        assert (status_today, body_today) == (200, published_today.body)
        today_doc = json.loads(body_today.decode("utf-8"), object_pairs_hook=_json_object)
        validate_today(today_doc)
        assert today_doc["revision"] == plan_doc["revision"] == 1

        _assert_error(_request(socket_path, _GET_PLAN.replace(b"GET", b"POST")), 405)
        _assert_error(_request(socket_path, _GET_PLAN.replace(b"/v1/plan", b"/v1/plan?x=1")), 400)

        # After Today's 180s expiry, /v1/today is 503 while /v1/plan still serves
        # the exact original bytes without renewing observed_at or expires_at.
        clock.set(published_today.expires_at)
        _assert_error(_request(socket_path, _GET_TODAY), 503)
        status_still, _, body_still = _request(socket_path, _GET_PLAN)
        assert (status_still, body_still) == (200, published_plan.body)

        # At plan expiry, /v1/plan returns 503 and never renews.
        clock.set(published_plan.expires_at)
        _assert_error(_request(socket_path, _GET_PLAN), 503)
        _assert_error(_request(socket_path, _GET_PLAN), 503)

    assert attempts == []


# Catches: dropping cancelled items in observe_calendar, mismatching cancelled ID
# hashes vs commitment_id, misclassifying all-day events as cancellations, leaking
# raw provider IDs, or losing journey_end_at across calendar observation.
def test_observe_calendar_propagates_cancelled_ids_and_journey_end_at() -> None:
    active_start = _at("2026-12-21T23:00:00Z")
    active_end = _at("2026-12-22T01:00:00Z")
    active_event = Event(
        id="raw-active-1",
        calendar_id=_CAL.id,
        calendar_name=_CAL.name,
        title="Studio session",
        start=active_start,
        end=active_end,
    )
    cancelled_event_a = active_event.model_copy(update={"id": "raw-cancelled-a"})
    cancelled_event_b = active_event.model_copy(update={"id": "raw-cancelled-b"})

    page_1 = {
        "items": [
            {
                "id": "raw-active-1",
                "summary": "Studio session",
                "start": {"dateTime": "2026-12-21T18:00:00-05:00"},
                "end": {"dateTime": "2026-12-21T20:00:00-05:00"},
            },
            {"id": "raw-cancelled-b", "status": "cancelled"},
            {"id": "raw-cancelled-a", "status": "cancelled"},
            {"id": "raw-cancelled-b", "status": "cancelled"},
            {
                "id": "raw-all-day",
                "start": {"date": "2026-12-21"},
                "end": {"date": "2026-12-22"},
            },
        ],
        "nextPageToken": "page-2",
    }
    page_2: dict[str, object] = {"items": []}

    def plan_event(event: Event) -> Timing:
        return Timing(
            _NOW,
            _NOW + timedelta(minutes=3),
            Commitment(
                commitment_id(event),
                event.start,
                event.end,
                mode="in_person",
                prep_at=_at("2026-12-21T16:30:00-05:00"),
                leave_at=_at("2026-12-21T17:10:00-05:00"),
                journey_end_at=_at("2026-12-21T17:50:00-05:00"),
            ),
        )

    source = observe_calendar(
        _CAL,
        _DAY,
        _LEAD,
        fetch_page=lambda _s, _e, token: page_1 if token is None else page_2,
        plan=plan_event,
        clock=lambda: _NOW,
    )
    expected_cancelled = tuple(sorted((
        commitment_id(cancelled_event_a),
        commitment_id(cancelled_event_b),
    )))
    assert source.covered_day == _DAY
    assert source.cancelled_ids == expected_cancelled
    assert all(
        raw not in " ".join(source.cancelled_ids)
        for raw in ("raw-cancelled-a", "raw-cancelled-b", "raw-all-day", _CAL.id)
    )
    (commitment,) = source.commitments
    assert commitment.occurrence_id == commitment_id(active_event)
    assert commitment.journey_end_at == _at("2026-12-21T22:50:00Z")

    plan: dict[str, Any] = project_plan(_NOW, _ZONE, (source,), revision=1)
    validate_plan_document(plan)
    assert plan["cancelled_ids"] == list(expected_cancelled)
    assert plan["journeys"] == [{
        "id": journey_id(commitment.occurrence_id),
        "commitment_id": commitment.occurrence_id,
        "kind": "outbound",
        "start_at": "2026-12-21T22:10:00Z",
        "end_at": "2026-12-21T22:50:00Z",
    }]

    # A second-page outage downgrades coverage to partial but preserves page 1 cancellations.
    def flaky_fetch(_s: datetime, _e: datetime, token: str | None) -> object:
        if token is None:
            return page_1
        raise OSError("synthetic page-2 outage")

    partial_source = observe_calendar(
        _CAL, _DAY, _LEAD, fetch_page=flaky_fetch, plan=plan_event, clock=lambda: _NOW,
    )
    assert partial_source.covered_day is None
    assert partial_source.cancelled_ids == expected_cancelled


# Catches: planning._timing dropping route.arrive_at on valid in-person plans,
# emitting journey_end_at for remote or out-of-bounds arrivals, or accepting
# approximate/cached routes.
def test_planning_timing_extracts_journey_end_at_for_in_person_and_remote_plans() -> None:
    start = _at("2026-12-21T18:00:00-05:00")  # 23:00Z
    end = _at("2026-12-21T19:00:00-05:00")  # 00:00Z
    prep = _at("2026-12-21T16:30:00-05:00")  # 21:30Z
    leave = _at("2026-12-21T17:12:00-05:00")  # 22:12Z
    arrive_early = _at("2026-12-21T17:50:00-05:00")  # 22:50Z

    in_person_event = Event(
        id="raw-in-person",
        calendar_id=_CAL.id,
        calendar_name=_CAL.name,
        title="In-person appointment",
        start=start,
        end=end,
    )

    for arrive, expected_end in (
        (arrive_early, _at("2026-12-21T22:50:00Z")),
        (start, _at("2026-12-21T23:00:00Z")),
        (leave, None),
        (start + timedelta(minutes=5), None),
    ):
        route = Route(
            legs=[],
            depart_at=leave,
            arrive_at=arrive,
            total_duration_seconds=2280,
        )
        plan = Plan(event=in_person_event, route=route, prep_at=prep, leave_at=leave)
        timing = _timing(in_person_event, plan, _NOW)
        assert timing is not None
        assert timing.commitment.mode == "in_person"
        assert timing.commitment.prep_at == _at("2026-12-21T21:30:00Z")
        assert timing.commitment.leave_at == _at("2026-12-21T22:12:00Z")
        assert timing.commitment.journey_end_at == expected_end

    # Cached or approximate routes remain untrusted and yield no timing.
    for untrusted_route in (
        Route(
            legs=[],
            depart_at=leave,
            arrive_at=arrive_early,
            total_duration_seconds=2280,
            approximate=True,
        ),
        Route(
            legs=[],
            depart_at=leave,
            arrive_at=arrive_early,
            total_duration_seconds=2280,
            from_cache=True,
        ),
    ):
        untrusted_plan = Plan(
            event=in_person_event, route=untrusted_route, prep_at=prep, leave_at=leave,
        )
        assert _timing(in_person_event, untrusted_plan, _NOW) is None

    # Remote plans produce known remote timing with null leave_at and null journey_end_at.
    remote_event = in_person_event.model_copy(update={"id": "raw-remote", "virtual": True})
    remote_plan_obj = Plan(event=remote_event, route=None, prep_at=prep, leave_at=None)
    remote_timing = _timing(remote_event, remote_plan_obj, _NOW)
    assert remote_timing is not None
    assert remote_timing.commitment.mode == "remote"
    assert remote_timing.commitment.prep_at == _at("2026-12-21T21:30:00Z")
    assert remote_timing.commitment.leave_at is None
    assert remote_timing.commitment.journey_end_at is None

    # Remote plan carrying a route or leave_at is inconsistent and rejected.
    bad_remote_route = Route(
        legs=[], depart_at=leave, arrive_at=arrive_early, total_duration_seconds=2280,
    )
    assert _timing(
        remote_event,
        Plan(event=remote_event, route=bad_remote_route, prep_at=prep, leave_at=None),
        _NOW,
    ) is None
    assert _timing(
        remote_event,
        Plan(event=remote_event, route=None, prep_at=prep, leave_at=leave),
        _NOW,
    ) is None
