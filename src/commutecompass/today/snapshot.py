"""Atomic publication of immutable Today v1 snapshots."""

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from threading import Lock

from .evidence import AlarmEvidence, as_utc
from .projection import SourceObservation, project_today
from .sleep import DEFAULT_SLEEP_GOAL_MINUTES
from .weather import (
    Forecast,
    WeatherPolicy,
    return_weather_document,
    weather_conditions_document,
    weather_document,
)

MAX_BODY_BYTES = 65_536
_logger = logging.getLogger(__name__)


def _body(document: dict[str, object]) -> bytes:
    return json.dumps(document, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8",
    )


@dataclass(frozen=True, slots=True)
class SnapshotContext:
    """Private travel metadata; never included in the v1 document."""

    timezone: str
    generation: str
    traveling: bool
    rearm_pending: bool


@dataclass(frozen=True, slots=True)
class PublishedSnapshot:
    body: bytes
    observed_at: datetime
    expires_at: datetime
    context: SnapshotContext | None = None


class SnapshotStore:
    """Publish validated projections and read them without upstream calls.

    The injected clock must be fast, thread-safe and return an aware UTC time.
    If configured, ``read_context`` is a bounded local read; None means the
    current mode is unknown and no snapshot is safe to serve or publish.
    The trusted ``validate_document`` callable must raise on invalid v1 wire
    data; supply the pinned Draft 2020-12 schema validator with format checking.
    The projector enforces relationships separately, using typed instants.
    """

    def __init__(
        self, clock: Callable[[], datetime], *, validate_document: Callable[[dict[str, object]], None],
        sleep_goal_minutes: int = DEFAULT_SLEEP_GOAL_MINUTES,
        weather_policy: WeatherPolicy | None = None,
        read_context: Callable[[], SnapshotContext | None] | None = None,
    ) -> None:
        self._clock = clock
        self._validate_document = validate_document
        self._sleep_goal_minutes = sleep_goal_minutes
        self._weather_policy = weather_policy
        self._read_context = read_context
        self._lock = Lock()
        self._current: PublishedSnapshot | None = None

    def _sync_context(self) -> SnapshotContext | None:
        # Called only with the store lock held.
        if self._read_context is None:
            return None
        context = self._read_context()
        if self._current is not None and self._current.context != context:
            self._current = None
        return context

    def current_context(self) -> SnapshotContext | None:
        """Read the authoritative context and discard any mismatched snapshot."""
        with self._lock:
            return self._sync_context()

    def _now(self) -> datetime:
        now = self._clock()
        if now.utcoffset() != timedelta(0):
            raise ValueError("Today clock must return UTC")
        return as_utc(now)

    def publish(
        self, timezone: str, sources: Sequence[SourceObservation], *,
        alarm: AlarmEvidence | None = None, weather_forecast: Forecast | None = None,
        advice_forecast: Forecast | None = None, context: SnapshotContext | None = None,
    ) -> PublishedSnapshot:
        """Project, validate and atomically install; weather cannot block the base."""
        if context is not None:
            if timezone != context.timezone:
                raise ValueError("Today snapshot timezone does not match its context")
            if context.traveling or context.rearm_pending:
                alarm = None
        observed_at = self._now()
        document = project_today(
            observed_at, timezone, sources, alarm=alarm, sleep_goal_minutes=self._sleep_goal_minutes,
        )
        raw_expiry = document["expires_at"]
        assert isinstance(raw_expiry, str)
        body = _body(document)
        if len(body) > MAX_BODY_BYTES:
            raise ValueError("Today snapshot exceeds the body limit")
        # Validate the actual serialization, isolated from subsequent mutations
        # even if the validator takes ownership of its input object.
        self._validate_document(json.loads(body))
        policy = self._weather_policy
        hourly = advice_forecast if advice_forecast is not None else weather_forecast
        if policy is not None and (context is None or not context.traveling):
            timeline = document["timeline"]
            # Keep the core and earlier enrichment if a later sibling cannot
            # be added within the wire budget or fails validation.
            enrichments: list[tuple[str, Callable[[], dict[str, object] | None]]] = []
            if hourly is not None:
                enrichments.extend((
                    ("weather_advice", partial(
                        weather_document, observed_at, timeline, policy, hourly,
                    )),
                    ("return_weather_advice", partial(
                        return_weather_document, observed_at, timeline, sources, policy, hourly,
                    )),
                ))
            if weather_forecast is not None:
                enrichments.append(("weather_conditions", partial(
                    weather_conditions_document, observed_at, timeline, weather_forecast,
                )))
            for name, project in enrichments:
                try:
                    value = project()
                    if value is None:
                        continue
                    enriched = _body({**document, name: value})
                    if len(enriched) <= MAX_BODY_BYTES:
                        self._validate_document(json.loads(enriched))
                        document[name] = value
                        body = enriched
                except Exception:  # noqa: BLE001 - preserve base and earlier enrichments
                    _logger.warning("Today %s omitted from snapshot", name)
        snapshot = PublishedSnapshot(body, observed_at, datetime.fromisoformat(raw_expiry), context)
        with self._lock:
            if self._read_context is not None:
                current_context = self._sync_context()
                if current_context is None or current_context != context:
                    raise ValueError("Today snapshot context is obsolete")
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
            if self._current is not None:
                # A change during collection must invalidate the cache now,
                # without waiting for the next refresh or calling upstream.
                self._sync_context()
            snapshot = self._current
        if snapshot is not None and snapshot.observed_at <= self._now() < snapshot.expires_at:
            return snapshot
        return None
