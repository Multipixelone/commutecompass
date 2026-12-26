"""Atomic publication of immutable Today v1 snapshots."""

import json
import logging
from collections.abc import Callable, Sequence
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from threading import Lock
from typing import cast

from .details import CollectedDetails, PublishedDetails, event_document, publishable
from .evidence import AlarmEvidence, as_utc
from .plan import (
    MAX_REVISION,
    RevisionState,
    RevisionStore,
    project_plan,
    validate_plan_document,
)
from .projection import BlocksObservation, SourceObservation, project_today, waking_day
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


def _plan_fingerprint(document: dict[str, object]) -> bytes:
    facts: dict[str, object] = {
        "timezone": document["timezone"],
        "waking_day": document["waking_day"],
        "coverage": document["coverage"],
        "commitments": document["commitments"],
        "journeys": document["journeys"],
        "cancelled_ids": document["cancelled_ids"],
    }
    return json.dumps(
        facts, ensure_ascii=False, allow_nan=False, separators=(",", ":"), sort_keys=True,
    ).encode("utf-8")


class UnknownEvent(LookupError):
    """The current collection holds no event with the requested ID."""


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
        revision_state_path: Path | None = None,
    ) -> None:
        self._clock = clock
        self._validate_document = validate_document
        self._sleep_goal_minutes = sleep_goal_minutes
        self._weather_policy = weather_policy
        self._read_context = read_context
        self._lock = Lock()
        self._current: PublishedSnapshot | None = None
        self._current_plan: PublishedSnapshot | None = None
        self._current_plan_fingerprint: bytes | None = None
        self._current_details: PublishedDetails | None = None
        self._revision_store = RevisionStore(revision_state_path)

    def _sync_context(self) -> SnapshotContext | None:
        # Called only with the store lock held.
        if self._read_context is None:
            return None
        context = self._read_context()
        if self._current is not None and self._current.context != context:
            self._current = None
            self._current_plan = None
            self._current_plan_fingerprint = None
            self._current_details = None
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
        details: CollectedDetails | None = None, blocks: BlocksObservation | None = None,
    ) -> PublishedSnapshot:
        """Project, validate and atomically install; weather cannot block the base.

        ``details`` stay out of every projection; only ``read_event`` returns them.
        ``blocks`` are left out of the plan and its fingerprint: a block is not
        scheduled, so a change to one never advances the scheduling revision.
        """
        if context is not None:
            if timezone != context.timezone:
                raise ValueError("Today snapshot timezone does not match its context")
            if context.traveling or context.rearm_pending:
                alarm = None
        observed_at = self._now()
        day = waking_day(observed_at, timezone)
        with self._lock:
            rev_state = self._revision_store.current()
            current_plan = self._current_plan
            current_fingerprint = self._current_plan_fingerprint

        prior_cancelled = rev_state.cancelled_ids if rev_state.waking_day == day else ()
        provisional_revision = (
            rev_state.revision
            if current_plan is not None and rev_state.waking_day == day
            else rev_state.revision + 1
        )
        if provisional_revision > MAX_REVISION:
            raise ValueError("revision space exhausted")

        candidate_plan = project_plan(
            observed_at, timezone, sources,
            revision=provisional_revision,
            prior_cancelled_ids=prior_cancelled,
        )
        fingerprint = _plan_fingerprint(candidate_plan)
        plan_changed = (
            current_plan is None
            or current_plan.context != context
            or rev_state.waking_day != day
            or current_fingerprint != fingerprint
        )

        plan_snapshot: PublishedSnapshot | None = None
        next_rev_state: RevisionState | None = None
        if plan_changed:
            target_revision = rev_state.revision + 1
            if target_revision > MAX_REVISION:
                raise ValueError("revision space exhausted")
            candidate_plan["revision"] = target_revision
            plan_body = _body(candidate_plan)
            if len(plan_body) > MAX_BODY_BYTES:
                raise ValueError("Plan snapshot exceeds the body limit")
            validate_plan_document(json.loads(plan_body))
            raw_plan_expiry = candidate_plan["expires_at"]
            assert isinstance(raw_plan_expiry, str)
            plan_snapshot = PublishedSnapshot(
                plan_body, observed_at, datetime.fromisoformat(raw_plan_expiry), context,
            )
            next_cancelled = tuple(cast(list[str], candidate_plan["cancelled_ids"]))
            next_rev_state = RevisionState(target_revision, day, next_cancelled)
        else:
            target_revision = rev_state.revision

        if prior_cancelled:
            cancelled_set = set(prior_cancelled)
            today_sources: Sequence[SourceObservation] = tuple(
                replace(
                    source,
                    commitments=tuple(
                        item for item in source.commitments
                        if item.occurrence_id not in cancelled_set
                    ),
                )
                if source.commitments else source
                for source in sources
            )
        else:
            today_sources = sources

        document = project_today(
            observed_at, timezone, today_sources,
            alarm=alarm, sleep_goal_minutes=self._sleep_goal_minutes,
            revision=target_revision, blocks=blocks,
        )
        # Added back last, so blocks cannot cost the timeline or an enrichment.
        core_timeline = cast(dict[str, object], document["timeline"])
        flexible_blocks = core_timeline.pop("flexible_blocks", None)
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
                        return_weather_document, observed_at, timeline, today_sources, policy,
                        hourly,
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
        if flexible_blocks is not None:
            try:
                enriched = _body({
                    **document, "timeline": {**core_timeline, "flexible_blocks": flexible_blocks},
                })
                if len(enriched) <= MAX_BODY_BYTES:
                    self._validate_document(json.loads(enriched))
                    body = enriched
            except Exception:  # noqa: BLE001 - preserve the timeline and enrichments
                _logger.warning("Today flexible_blocks omitted from snapshot")
        snapshot = PublishedSnapshot(body, observed_at, datetime.fromisoformat(raw_expiry), context)
        event_details: PublishedDetails | None = None
        if details is not None:
            event_details = publishable(
                details,
                {item.occurrence_id for source in today_sources for item in source.commitments},
                (snapshot.expires_at, *(source.expires_at for source in sources)),
            )
        with self._lock:
            if self._read_context is not None:
                current_context = self._sync_context()
                if current_context is None or current_context != context:
                    raise ValueError("Today snapshot context is obsolete")
            now = self._now()
            if not snapshot.observed_at <= now < snapshot.expires_at:
                raise ValueError("Today snapshot not current at publication")
            if plan_snapshot is not None and not (
                plan_snapshot.observed_at <= now < plan_snapshot.expires_at
            ):
                raise ValueError("Plan snapshot not current at publication")
            if self._current is not None and snapshot.observed_at <= self._current.observed_at:
                if snapshot == self._current and (
                    not plan_changed or plan_snapshot == self._current_plan
                ):
                    return self._current
                raise ValueError("Today snapshot conflicts with current publication ordering")
            if (
                self._revision_store.current() != rev_state
                or self._current_plan != current_plan
                or self._current_plan_fingerprint != current_fingerprint
            ):
                raise ValueError("Concurrent publication changed schedule revision state")
            if plan_changed:
                assert next_rev_state is not None and plan_snapshot is not None
                self._revision_store.commit(next_rev_state)
                self._current_plan = plan_snapshot
                self._current_plan_fingerprint = fingerprint
            self._current = snapshot
            self._current_details = event_details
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

    def read_plan(self) -> PublishedSnapshot | None:
        """Return the fresh waking-day plan; reads never renew its expiry."""
        with self._lock:
            if self._current_plan is not None:
                self._sync_context()
            snapshot = self._current_plan
        if snapshot is not None and snapshot.observed_at <= self._now() < snapshot.expires_at:
            return snapshot
        return None

    def read_event(self, occurrence_id: str) -> bytes | None:
        """Return one event's private details, or None while they are unavailable.

        Raises ``UnknownEvent`` only if every calendar was fully read and none of the
        current events has this ID. Reads never fetch or extend an expiry.
        """
        with self._lock:
            if self._current is not None:
                self._sync_context()
            snapshot, details = self._current, self._current_details
        now = self._now()
        if snapshot is None or details is None or not snapshot.observed_at <= now < snapshot.expires_at:
            return None
        found = details.by_id.get(occurrence_id)
        if found is None:
            if details.known_until is None or now >= details.known_until:
                return None
            raise UnknownEvent
        expires_at = min(found.expires_at, snapshot.expires_at)
        if not found.observed_at <= now < expires_at:
            return None
        return _body(event_document(found, expires_at))
