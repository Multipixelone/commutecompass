"""Deterministic v1 waking-day plan projection, validation and revision state."""

import json
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import Literal

from .evidence import as_utc
from .projection import (
    MAX_REVISION,
    Commitment,
    SourceObservation,
    WakingDay,
    _commitment_document,
    _Evidence,
    _fresh_evidence,
    _normalize,
    _timestamp,
    waking_day,
)

__all__ = [
    "MAX_REVISION",
    "RevisionState",
    "RevisionStore",
    "journey_id",
    "project_plan",
    "validate_plan_document",
]

_UTC_TIMESTAMP = re.compile(
    r"\A[0-9]{4}-(0[1-9]|1[0-2])-(0[1-9]|[12][0-9]|3[01])"
    r"T([01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]+)?Z\Z",
)
_PLAN_KEYS = frozenset({
    "version", "source", "revision", "observed_at", "expires_at",
    "timezone", "waking_day", "coverage", "commitments", "journeys", "cancelled_ids",
})
_WAKING_DAY_KEYS = frozenset({"start", "end"})
_COMMITMENT_KEYS = frozenset({
    "id", "label", "start_at", "end_at", "mode", "timing", "prep_at", "leave_at",
})
_JOURNEY_KEYS = frozenset({"id", "commitment_id", "kind", "start_at", "end_at"})
_REVISION_STATE_KEYS = frozenset({"revision", "waking_day", "cancelled_ids"})


def _validate_revision(value: object) -> int:
    if type(value) is not int or not 1 <= value <= MAX_REVISION:
        raise ValueError("invalid revision")
    return value


def _validate_cancelled_ids(values: Sequence[str]) -> tuple[str, ...]:
    result: set[str] = set()
    for item in values:
        if not isinstance(item, str) or not item:
            raise ValueError("invalid cancelled occurrence id")
        result.add(item)
    return tuple(sorted(result))


def _parse_utc_timestamp(value: object, name: str) -> datetime:
    if not isinstance(value, str) or not _UTC_TIMESTAMP.fullmatch(value):
        raise ValueError(f"invalid UTC timestamp for {name}")
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError as exc:
        raise ValueError(f"invalid UTC timestamp for {name}") from exc
    if parsed.utcoffset() != timedelta(0):
        raise ValueError(f"non-UTC timestamp for {name}")
    return as_utc(parsed)


def journey_id(occurrence_id: str) -> str:
    """Return a deterministic opaque outbound journey ID for an occurrence."""
    if not isinstance(occurrence_id, str) or not occurrence_id:
        raise ValueError("occurrence_id must be a nonempty string")
    identity = json.dumps([occurrence_id, "outbound"], separators=(",", ":")).encode("utf-8")
    return sha256(identity).hexdigest()


def project_plan(
    now: datetime,
    timezone: str,
    sources: Sequence[SourceObservation],
    *,
    revision: int,
    prior_cancelled_ids: Sequence[str] = (),
    expires_at: datetime | None = None,
) -> dict[str, object]:
    """Assemble a CommuteCompass v1 waking-day plan without consulting any source."""
    _validate_revision(revision)
    now = as_utc(now)
    day = waking_day(now, timezone)
    cancelled: set[str] = set(_validate_cancelled_ids(prior_cancelled_ids))

    configured: set[str] = set()
    evidence: list[_Evidence] = []
    commitments: dict[str, Commitment] = {}
    for source in sources:
        if not source.source_id or source.source_id in configured:
            raise ValueError("source keys must be unique and nonempty")
        configured.add(source.source_id)
        record = _fresh_evidence(source, now, day)
        if record is None:
            continue
        evidence.append(record)
        cancelled.update(record.cancelled_ids)

    for record in evidence:
        for item in record.commitments:
            normalized = _normalize(item)
            if normalized.occurrence_id in cancelled:
                continue
            if normalized.end_at <= day.start:
                continue
            begins = as_utc(item.prep_at or item.leave_at or item.start_at)
            if begins >= day.end:
                continue
            if normalized.occurrence_id in commitments:
                raise ValueError("duplicate occurrence")
            commitments[normalized.occurrence_id] = normalized

    ordered = sorted(commitments.values(), key=lambda item: (item.start_at, item.occurrence_id))
    complete = (
        bool(evidence) and len(evidence) == len(configured)
        and all(record.complete for record in evidence)
        and all(item.prep_at is not None for item in ordered)
    )
    coverage: Literal["complete", "partial", "unavailable"] = (
        "complete" if complete else "partial" if evidence else "unavailable"
    )

    raw_journeys: list[tuple[datetime, str, dict[str, object]]] = []
    for item in ordered:
        if (
            item.mode == "in_person"
            and item.prep_at is not None
            and item.leave_at is not None
            and item.journey_end_at is not None
            and item.leave_at < item.journey_end_at <= item.start_at
        ):
            jid = journey_id(item.occurrence_id)
            raw_journeys.append((
                item.leave_at,
                jid,
                {
                    "id": jid,
                    "commitment_id": item.occurrence_id,
                    "kind": "outbound",
                    "start_at": _timestamp(item.leave_at),
                    "end_at": _timestamp(item.journey_end_at),
                },
            ))
    raw_journeys.sort(key=lambda entry: (entry[0], entry[1]))
    journeys = [entry[2] for entry in raw_journeys]

    resolved_expires_at = day.end if expires_at is None else min(as_utc(expires_at), day.end)
    if not now < resolved_expires_at <= day.end:
        raise ValueError("invalid plan expiry")

    return {
        "version": 1,
        "source": "commutecompass",
        "revision": revision,
        "observed_at": _timestamp(now),
        "expires_at": _timestamp(resolved_expires_at),
        "timezone": timezone,
        "waking_day": {"start": _timestamp(day.start), "end": _timestamp(day.end)},
        "coverage": coverage,
        "commitments": [_commitment_document(item) for item in ordered],
        "journeys": journeys,
        "cancelled_ids": sorted(cancelled),
    }


def validate_plan_document(doc: dict[str, object]) -> None:
    """Strictly validate a wire-format CommuteCompass v1 waking-day plan."""
    if not isinstance(doc, dict) or set(doc) != _PLAN_KEYS:
        raise ValueError("plan document has missing or unexpected keys")
    if type(doc["version"]) is not int or doc["version"] != 1:
        raise ValueError("invalid plan version")
    if type(doc["source"]) is not str or doc["source"] != "commutecompass":
        raise ValueError("invalid plan source")
    _validate_revision(doc["revision"])

    observed_at = _parse_utc_timestamp(doc["observed_at"], "observed_at")
    expires_at = _parse_utc_timestamp(doc["expires_at"], "expires_at")
    tz = doc["timezone"]
    if type(tz) is not str:
        raise ValueError("invalid plan timezone")
    expected_day = waking_day(observed_at, tz)

    raw_day = doc["waking_day"]
    if not isinstance(raw_day, dict) or set(raw_day) != _WAKING_DAY_KEYS:
        raise ValueError("invalid plan waking_day")
    day_start = _parse_utc_timestamp(raw_day["start"], "waking_day.start")
    day_end = _parse_utc_timestamp(raw_day["end"], "waking_day.end")
    if day_end <= day_start or WakingDay(day_start, day_end) != expected_day:
        raise ValueError("plan waking_day does not match timezone and observed_at")
    if not day_start <= observed_at < expires_at <= day_end:
        raise ValueError("invalid plan freshness bounds")

    coverage = doc["coverage"]
    if type(coverage) is not str or coverage not in ("complete", "partial", "unavailable"):
        raise ValueError("invalid plan coverage")

    raw_commitments = doc["commitments"]
    if type(raw_commitments) is not list or not isinstance(raw_commitments, list):
        raise ValueError("invalid plan commitments")
    if coverage == "unavailable" and raw_commitments:
        raise ValueError("unavailable plan must have empty commitments")

    commitments_by_id: dict[str, tuple[str, str, datetime, datetime | None]] = {}
    prev_commitment_key: tuple[datetime, str] | None = None
    for row in raw_commitments:
        if not isinstance(row, dict) or set(row) != _COMMITMENT_KEYS:
            raise ValueError("invalid plan commitment shape")
        cid = row["id"]
        if type(cid) is not str or not cid:
            raise ValueError("invalid commitment id")
        if cid in commitments_by_id:
            raise ValueError("duplicate commitment id")
        label = row["label"]
        if label is not None and type(label) is not str:
            raise ValueError("invalid commitment label")
        start_at = _parse_utc_timestamp(row["start_at"], "commitment.start_at")
        end_at = _parse_utc_timestamp(row["end_at"], "commitment.end_at")
        if end_at <= start_at:
            raise ValueError("commitment end_at must be after start_at")
        mode = row["mode"]
        if type(mode) is not str or mode not in ("in_person", "remote", "unknown"):
            raise ValueError("invalid commitment mode")
        timing = row["timing"]
        if type(timing) is not str or timing not in ("known", "unknown"):
            raise ValueError("invalid commitment timing")
        if coverage == "complete" and timing != "known":
            raise ValueError("complete plan requires known commitment timing")
        raw_prep, raw_leave = row["prep_at"], row["leave_at"]
        leave_at: datetime | None = None
        if timing == "unknown":
            if raw_prep is not None or raw_leave is not None:
                raise ValueError("unknown timing must have null prep_at and leave_at")
        else:
            if mode == "unknown":
                raise ValueError("unknown mode requires unknown timing")
            prep_at = _parse_utc_timestamp(raw_prep, "commitment.prep_at")
            if mode == "in_person":
                leave_at = _parse_utc_timestamp(raw_leave, "commitment.leave_at")
                if not prep_at <= leave_at <= start_at:
                    raise ValueError("invalid in_person milestone ordering")
            else:
                if raw_leave is not None:
                    raise ValueError("remote commitment must have null leave_at")
                if not prep_at <= start_at:
                    raise ValueError("invalid remote milestone ordering")
        key = (start_at, cid)
        if prev_commitment_key is not None and key <= prev_commitment_key:
            raise ValueError("commitments must be ordered by (start_at, id)")
        prev_commitment_key = key
        commitments_by_id[cid] = (mode, timing, start_at, leave_at)

    raw_journeys = doc["journeys"]
    if type(raw_journeys) is not list or not isinstance(raw_journeys, list):
        raise ValueError("invalid plan journeys")
    if coverage == "unavailable" and raw_journeys:
        raise ValueError("unavailable plan must have empty journeys")

    seen_journey_ids: set[str] = set()
    seen_journey_commitments: set[str] = set()
    prev_journey_key: tuple[datetime, str] | None = None
    for row in raw_journeys:
        if not isinstance(row, dict) or set(row) != _JOURNEY_KEYS:
            raise ValueError("invalid plan journey shape")
        jid = row["id"]
        if type(jid) is not str or not jid or jid in seen_journey_ids:
            raise ValueError("invalid or duplicate journey id")
        seen_journey_ids.add(jid)
        cid = row["commitment_id"]
        if type(cid) is not str or not cid or cid not in commitments_by_id:
            raise ValueError("journey commitment_id must match a commitment")
        if cid in seen_journey_commitments:
            raise ValueError("at most one journey per commitment")
        seen_journey_commitments.add(cid)
        kind = row["kind"]
        if type(kind) is not str or kind != "outbound":
            raise ValueError("invalid journey kind")
        j_start = _parse_utc_timestamp(row["start_at"], "journey.start_at")
        j_end = _parse_utc_timestamp(row["end_at"], "journey.end_at")
        c_mode, c_timing, c_start, c_leave = commitments_by_id[cid]
        if c_mode != "in_person" or c_timing != "known" or c_leave is None:
            raise ValueError("journey requires a known in_person commitment")
        if j_start != c_leave or not j_start < j_end <= c_start:
            raise ValueError("invalid journey interval bounds")
        jkey = (j_start, jid)
        if prev_journey_key is not None and jkey <= prev_journey_key:
            raise ValueError("journeys must be ordered by (start_at, id)")
        prev_journey_key = jkey

    raw_cancelled = doc["cancelled_ids"]
    if type(raw_cancelled) is not list or not isinstance(raw_cancelled, list):
        raise ValueError("invalid plan cancelled_ids")
    prev_cancelled: str | None = None
    for item in raw_cancelled:
        if type(item) is not str or not item:
            raise ValueError("invalid cancelled_id")
        if item in commitments_by_id:
            raise ValueError("cancelled_ids must be disjoint from commitments")
        if prev_cancelled is not None and item <= prev_cancelled:
            raise ValueError("cancelled_ids must be unique and in code point order")
        prev_cancelled = item


@dataclass(frozen=True, slots=True)
class RevisionState:
    """Monotonic scheduling revision and terminal same-day cancellations."""

    revision: int
    waking_day: WakingDay | None = None
    cancelled_ids: tuple[str, ...] = ()


class RevisionStore:
    """Thread-safe monotonic revision tracker with optional atomic JSON persistence."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._lock = Lock()
        self._state = self._load(path) if path is not None else RevisionState(0)

    def current(self) -> RevisionState:
        with self._lock:
            return self._state

    def cancelled_for(self, day: WakingDay) -> tuple[str, ...]:
        normalized = WakingDay(as_utc(day.start), as_utc(day.end))
        with self._lock:
            if self._state.waking_day == normalized:
                return self._state.cancelled_ids
            return ()

    def advance(self, day: WakingDay, cancelled_ids: Sequence[str] = ()) -> RevisionState:
        """Advance revision by 1, merge same-day cancellations, and persist atomically."""
        normalized = WakingDay(as_utc(day.start), as_utc(day.end))
        if normalized.end <= normalized.start:
            raise ValueError("invalid waking day")
        incoming = _validate_cancelled_ids(cancelled_ids)
        with self._lock:
            next_rev = self._state.revision + 1
            if next_rev > MAX_REVISION:
                raise ValueError("revision space exhausted")
            merged = (
                tuple(sorted(set(self._state.cancelled_ids) | set(incoming)))
                if self._state.waking_day == normalized
                else incoming
            )
            new_state = RevisionState(next_rev, normalized, merged)
            if self._path is not None:
                self._persist(self._path, new_state)
            self._state = new_state
            return new_state

    def commit(self, state: RevisionState) -> RevisionState:
        """Persist and install a validated strictly higher revision state."""
        _validate_revision(state.revision)
        if state.waking_day is None:
            raise ValueError("waking_day is required")
        normalized = WakingDay(as_utc(state.waking_day.start), as_utc(state.waking_day.end))
        if normalized.end <= normalized.start:
            raise ValueError("invalid waking day")
        validated_cancelled = _validate_cancelled_ids(state.cancelled_ids)
        with self._lock:
            if state.revision <= self._state.revision:
                raise ValueError("revision must strictly increase")
            if self._state.waking_day == normalized and not (
                set(self._state.cancelled_ids) <= set(validated_cancelled)
            ):
                raise ValueError("same-day cancelled_ids cannot shrink")
            new_state = RevisionState(state.revision, normalized, validated_cancelled)
            if self._path is not None:
                self._persist(self._path, new_state)
            self._state = new_state
            return new_state

    @staticmethod
    def _load(path: Path) -> RevisionState:
        try:
            raw = path.read_bytes()
        except FileNotFoundError:
            return RevisionState(0)
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError("corrupt revision state file") from exc
        if not isinstance(data, dict) or set(data) != _REVISION_STATE_KEYS:
            raise ValueError("invalid revision state payload")
        revision = _validate_revision(data["revision"])
        raw_day = data["waking_day"]
        if not isinstance(raw_day, dict) or set(raw_day) != _WAKING_DAY_KEYS:
            raise ValueError("invalid revision state waking_day")
        day_start = _parse_utc_timestamp(raw_day["start"], "waking_day.start")
        day_end = _parse_utc_timestamp(raw_day["end"], "waking_day.end")
        if day_end <= day_start:
            raise ValueError("invalid revision state waking_day bounds")
        raw_cancelled = data["cancelled_ids"]
        if type(raw_cancelled) is not list or not isinstance(raw_cancelled, list):
            raise ValueError("invalid revision state cancelled_ids")
        seen: set[str] = set()
        for item in raw_cancelled:
            if type(item) is not str or not item or item in seen:
                raise ValueError("invalid revision state cancelled_ids entry")
            seen.add(item)
        return RevisionState(revision, WakingDay(day_start, day_end), tuple(sorted(seen)))

    @staticmethod
    def _persist(path: Path, state: RevisionState) -> None:
        assert state.waking_day is not None
        payload = json.dumps(
            {
                "revision": state.revision,
                "waking_day": {
                    "start": _timestamp(state.waking_day.start),
                    "end": _timestamp(state.waking_day.end),
                },
                "cancelled_ids": list(state.cancelled_ids),
            },
            ensure_ascii=False,
            allow_nan=False,
            separators=(",", ":"),
        ).encode("utf-8")
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        tmp_path: Path | None = None
        try:
            with NamedTemporaryFile(
                dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                tmp.write(payload)
                tmp.flush()
                os.fsync(tmp.fileno())
            os.replace(tmp_path, path)
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink()
                except OSError:
                    pass
