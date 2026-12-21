"""Atomic publication of immutable Today v1 snapshots."""

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from threading import Lock

from .evidence import AlarmEvidence, as_utc
from .projection import SourceObservation, project_today
from .sleep import DEFAULT_SLEEP_GOAL_MINUTES

MAX_BODY_BYTES = 65_536


@dataclass(frozen=True, slots=True)
class PublishedSnapshot:
    body: bytes
    observed_at: datetime
    expires_at: datetime


class SnapshotStore:
    """Publish validated projections and read them without contacting any source.

    The injected clock must be fast, thread-safe and return an aware UTC time.
    The trusted ``validate_document`` callable must raise on invalid v1 wire
    data; supply the pinned Draft 2020-12 schema validator with format checking.
    The projector enforces relationships separately, using typed instants.
    """

    def __init__(
        self, clock: Callable[[], datetime], *, validate_document: Callable[[dict[str, object]], None],
        sleep_goal_minutes: int = DEFAULT_SLEEP_GOAL_MINUTES,
    ) -> None:
        self._clock = clock
        self._validate_document = validate_document
        self._sleep_goal_minutes = sleep_goal_minutes
        self._lock = Lock()
        self._current: PublishedSnapshot | None = None

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() != timedelta(0):
            raise ValueError("Today clock must return UTC")
        return as_utc(now)

    def publish(
        self, timezone: str, sources: Sequence[SourceObservation], *,
        alarm: AlarmEvidence | None = None,
    ) -> PublishedSnapshot:
        """Project, validate and atomically install; failure leaves previous bytes alone."""
        observed_at = self._now()
        document = project_today(
            observed_at, timezone, sources, alarm=alarm, sleep_goal_minutes=self._sleep_goal_minutes,
        )
        raw_expiry = document["expires_at"]
        assert isinstance(raw_expiry, str)
        snapshot = PublishedSnapshot(
            body=json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
            .encode("utf-8"),
            observed_at=observed_at,
            expires_at=datetime.fromisoformat(raw_expiry),
        )
        if len(snapshot.body) > MAX_BODY_BYTES:
            raise ValueError("Today snapshot exceeds the body limit")
        # Validate the actual serialization, isolated from subsequent mutations
        # even if the validator takes ownership of its input object.
        self._validate_document(json.loads(snapshot.body))
        with self._lock:
            if not snapshot.observed_at <= self._now() < snapshot.expires_at:
                raise ValueError("Today snapshot not current at publication")
            if self._current is not None and snapshot.observed_at <= self._current.observed_at:
                if snapshot == self._current:
                    return self._current
                raise ValueError("Today snapshot conflicts with current publication ordering")
            self._current = snapshot
        return snapshot

    def read(self) -> PublishedSnapshot | None:
        """Return the fresh envelope; scope-specific expiry is encoded in its bytes."""
        with self._lock:
            snapshot = self._current
        if snapshot is not None and snapshot.observed_at <= self._now() < snapshot.expires_at:
            return snapshot
        return None
