"""Ephemeral companion generations. Only the single-flight workers contact providers."""

import json
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
from threading import Event, Lock, Thread
from time import monotonic

from commutecompass.config import Config
from commutecompass.http_logging import sensitive_http_logging

from .anchors import anchor
from .assessment import _FIELDS, assess
from .companion_evidence import CompanionEvidence, Protection, bind, instant
from .evidence import as_utc
from .journey import JourneyContext
from .outlook import ZONE, Outlook, collect_outlook
from .plan import project_plan
from .projection import SourceObservation, _normalize, waking_day
from .snapshot import MAX_BODY_BYTES, PublishedSnapshot, SnapshotContext, SnapshotStore

_MAX_REQUESTS = 8
_UNKNOWN = b'{"status":"unknown"}'
_UNASSESSED = b'{"status":"unknown","grade":"unknown","reasons":["unverified_itinerary"]}'


def _body(document: dict[str, object]) -> bytes:
    result = json.dumps(document, allow_nan=False, separators=(",", ":"), sort_keys=True).encode()
    if len(result) > MAX_BODY_BYTES:
        raise ValueError("companion response too large")
    return result


def _home(context: SnapshotContext | None) -> bool:
    return (context is not None and context.timezone == ZONE
            and not context.traveling and not context.rearm_pending)


def from_today(
    today: PublishedSnapshot, plan: PublishedSnapshot, sources: tuple[SourceObservation, ...],
    evening_hour: int = 20,
) -> CompanionEvidence | None:
    """Verify the source handoff against both projections, including carried cancellations."""
    if not _home(today.context) or today.context != plan.context:
        return None
    current = json.loads(today.body)
    timeline = current["timeline"]
    schedule = json.loads(plan.body)
    revision = schedule["revision"]
    if (current["revision"] != revision or timeline["availability"] != "available"
            or schedule["coverage"] != "complete"
            or timeline["commitments"] != schedule["commitments"]):
        return None
    projected = project_plan(today.observed_at, ZONE, sources, revision=revision,
                             prior_cancelled_ids=schedule["cancelled_ids"])
    if any(projected[key] != schedule[key] for key in (
        "coverage", "waking_day", "commitments", "journeys", "cancelled_ids",
    )):
        return None
    ids = {item["id"] for item in schedule["commitments"]}
    commitments = tuple(_normalize(item) for source in sources for item in source.commitments
                        if item.occurrence_id in ids)
    day = waking_day(today.observed_at, ZONE)
    return CompanionEvidence(
        "today", str(revision), today.observed_at,
        min(today.expires_at, plan.expires_at, instant(timeline["expires_at"])), commitments,
        lambda start, end: day.start <= as_utc(start) < as_utc(end) <= day.end,
        evening_hour=evening_hour,
    )


def from_outlook(outlook: Outlook, evening_hour: int = 20) -> CompanionEvidence:
    return CompanionEvidence(
        "outlook", outlook.version, outlook.observed_at,
        min(outlook.expires_at, waking_day(outlook.observed_at, ZONE).end),
        outlook.commitments, outlook.covers,
        tuple(Protection(start, end) for start, end in outlook.protections), evening_hour,
        timing_covers=outlook.timing_covers,
    )


@dataclass(frozen=True, slots=True, eq=False)
class _Generation:
    context: SnapshotContext
    evidence: CompanionEvidence | None
    today: PublishedSnapshot | None = None
    plan: PublishedSnapshot | None = None
    forecast: Outlook | None = None

    def journey_plan(self) -> PublishedSnapshot | None:
        assert self.plan is not None and self.today is not None
        timeline = json.loads(self.today.body)["timeline"]
        if timeline["expires_at"] is None:
            return None
        expiry = min(self.plan.expires_at, self.today.expires_at, instant(timeline["expires_at"]))
        return replace(self.plan, expires_at=expiry)


class Companion:
    def __init__(self, store: SnapshotStore, clock: Callable[[], datetime], *,
                 evening_hour: int = 20, journey_context: bool = False,
                 policy_current: Callable[[], bool] | None = None) -> None:
        if type(evening_hour) is not int or not 17 <= evening_hour <= 23:
            raise ValueError("invalid evening hour")
        self.store = store
        self._clock = clock
        self._policy_current = policy_current
        self._hour = evening_hour
        self._journey = JourneyContext() if journey_context else None
        self._lock = Lock()
        self._today: _Generation | None = None
        self._outlook: _Generation | None = None
        self._pending: dict[tuple[_Generation, bytes], dict[str, object]] = {}
        self._prepared: dict[tuple[_Generation, bytes], tuple[datetime, CompanionEvidence]] = {}
        self._stop = Event()
        self._threads: list[Thread] = []

    def _authorized(self) -> bool:
        if self._stop.is_set():
            return False
        try:
            current = self._policy_current is None or self._policy_current()
        except Exception:  # noqa: BLE001 - unknown policy revokes this capability only
            current = False
        if not current:
            self._disable()
        return not self._stop.is_set()

    def _context(self) -> SnapshotContext | None:
        if not self._authorized():
            return None
        context = self.store.current_context()
        if not _home(context):
            context = None
        with self._lock:
            if self._today and self._today.context != context:
                self._today = None
                if self._journey:
                    self._journey.clear()
            if self._outlook and self._outlook.context != context:
                self._outlook = None
            self._prune()
        return context

    def _prune(self) -> None:
        # Keys bind to a publication object, not merely a reusable revision number.
        for key in self._pending.keys() | self._prepared.keys():
            if key[0] not in (self._today, self._outlook):
                self._pending.pop(key, None)
                self._prepared.pop(key, None)

    def publish_today(self, snapshot: PublishedSnapshot, sources: tuple[SourceObservation, ...]) -> None:
        context = self._context()
        plan = self.store.read_plan()
        if (context is None or snapshot.context != context or plan is None
                or plan.context != context or self.store.read() is not snapshot):
            return
        evidence = from_today(snapshot, plan, sources, self._hour)
        with self._lock:
            if self._stop.is_set():
                return
            if self._journey and self._today and self._today.plan is not plan:
                self._journey.clear()
            self._today = _Generation(context, evidence, today=snapshot, plan=plan)
            self._prune()

    def publish_outlook(self, forecast: Outlook) -> None:
        evidence = from_outlook(forecast, self._hour)
        if (self._context() != forecast.context
                or not evidence.observed_at <= self._clock() < evidence.expires_at):
            return
        with self._lock:
            previous = self._outlook
            if self._stop.is_set() or (previous and previous.forecast
                                       and previous.forecast.observed_at >= forecast.observed_at):
                return
            self._outlook = _Generation(forecast.context, evidence, forecast=forecast)
            self._prune()

    def _live(self, generation: _Generation) -> bool:
        if self._context() != generation.context or self._stop.is_set():
            return False
        if generation.today is not None and (
            self.store.read() is not generation.today or self.store.read_plan() is not generation.plan
        ):
            return False
        with self._lock:
            if generation not in (self._today, self._outlook):
                return False
        evidence = generation.evidence
        fresh = evidence is None or evidence.observed_at <= self._clock() < evidence.expires_at
        return fresh and self._authorized()

    def outlook(self, minutes: int = 1) -> bytes | None:
        generation = self._outlook
        if generation is None or generation.forecast is None or not self._live(generation):
            return None
        body = _body(generation.forecast.document(self._clock(), minutes))
        return body if self._live(generation) else None

    def journey(self) -> bytes | None:
        generation = self._today
        if not self._journey or not generation or not self._live(generation):
            return None
        plan = generation.journey_plan()
        if plan is None:
            return None
        document = self._journey.document(plan, self._clock())
        body = _body(document)
        if not document or not self._live(generation) or self._clock() >= instant(document["expires_at"]):
            return None
        return body

    def lookup(self, request: dict[str, object], *, assessment: bool) -> bytes:
        unavailable = _UNASSESSED if assessment else _UNKNOWN
        generation = self._today if request.get("source") == "today" else self._outlook
        if not generation or not generation.evidence or not self._live(generation):
            return unavailable
        evidence = generation.evidence
        now = self._clock()
        try:
            if assessment:
                if set(request) != _FIELDS:
                    return unavailable
                bind(request, evidence, now)
                key = generation, _body(request)
                with self._lock:
                    prepared = self._prepared.get(key)
                    if prepared is None or prepared[0] < now or prepared[1].expires_at <= now:
                        self._prepared.pop(key, None)
                        if not self._stop.is_set() and len(self._pending) < _MAX_REQUESTS:
                            self._pending.setdefault(key, request)
                        return unavailable
                departure, evidence = prepared
                effective = {**request, "earliest_start": departure.isoformat()}
                body = _body(assess(effective, evidence, now))
            else:
                body = _body(anchor(request, evidence, now))
        except (ValueError, OverflowError, RecursionError):
            return unavailable
        if not self._live(generation) or self._clock() >= evidence.expires_at:
            return unavailable
        return body

    def _prepare(self, config: Config) -> None:
        from .activity_worker import prepare

        with self._lock:
            if not self._pending:
                return
            key = next(iter(self._pending))
            request = self._pending[key]
        generation, _ = key
        evidence = generation.evidence
        try:
            if not evidence or not self._live(generation):
                return
            started = monotonic()
            now = self._clock()
            # Leave a bounded retry window even for a request to depart immediately.
            start = max(instant(request.get("earliest_start")), now + timedelta(seconds=30))
            effective = {**request, "earliest_start": start.isoformat()}
            if not self._authorized():
                return
            result = prepare(config, effective, evidence, now)
            if monotonic() - started > 15 or not self._live(generation):
                return
            # Only trusted provider legs and policy may augment the bound generation.
            prepared = replace(evidence, policy=result.policy, legs=result.legs,
                               expires_at=min(evidence.expires_at, result.expires_at, start))
            with self._lock:
                if key in self._pending:
                    if len(self._prepared) >= _MAX_REQUESTS:
                        del self._prepared[next(iter(self._prepared))]
                    self._prepared[key] = start, prepared
        finally:
            with self._lock:
                self._pending.pop(key, None)

    def _refresh_journey(self, config: Config) -> None:
        generation = self._today
        if self._journey and generation and self._live(generation):
            plan = generation.journey_plan()
            if plan is None:
                self._journey.clear()
                return
            started = monotonic()
            now = self._clock()
            if not self._authorized():
                return
            self._journey.refresh(config, plan, now)
            if monotonic() - started > 10 or not self._live(generation):
                self._journey.clear()

    def start(self, config: Config, leads: dict[str, timedelta], blocks_calendar_id: str | None) -> None:
        if self._threads or self._stop.is_set():
            raise RuntimeError("single-use companion")

        def refresh() -> None:
            context = self._context()
            if context is not None and self._authorized():
                started = monotonic()
                forecast = collect_outlook(config, leads, blocks_calendar_id, context, self._clock)
                if monotonic() - started <= 25 and forecast.context == context:
                    self.publish_outlook(forecast)

        def worker(name: str, interval: float, action: Callable[[], None]) -> None:
            # Never fork replacement threads on timeout. A hung provider costs
            # only this capability; its old evidence still expires on schedule.
            def run() -> None:
                while self._authorized():
                    # Failed refreshes neither disclose provider details nor renew evidence.
                    with suppress(Exception), sensitive_http_logging():
                        action()
                    self._stop.wait(interval)

            thread = Thread(name="companion-" + name, target=run, daemon=True)
            thread.start()
            self._threads.append(thread)

        worker("outlook", 60, refresh)
        worker("assessment", 1, lambda: self._prepare(config))
        if self._journey:
            worker("journey", 15, lambda: self._refresh_journey(config))

    def _disable(self) -> None:
        self._stop.set()
        with self._lock:
            self._today = self._outlook = None
            self._prune()
            if self._journey:
                self._journey.clear()

    def close(self) -> None:
        self._disable()
        for thread in self._threads:
            thread.join(timeout=0.2)
