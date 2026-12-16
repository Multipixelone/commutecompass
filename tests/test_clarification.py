"""SQLite contract tests for calendar location clarification."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from threading import Barrier

import pytest

from commutecompass import clarification
from commutecompass.models import Event, Plan
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ

NOW = datetime(2026, 12, 16, 9, tzinfo=NYC_TZ)
WINDOW_START = NOW.replace(hour=2)
WINDOW_END = WINDOW_START + timedelta(days=1)


@pytest.fixture
def store(tmp_db_path: Path) -> Store:
    store = Store(tmp_db_path)
    store.init_schema()
    return store


def _event(event_id: str = "occurrence-a", *, hour: int = 14) -> Event:
    start = NOW.replace(hour=hour)
    return Event(
        id=event_id, calendar_id="work", calendar_name="Work", title="Planning session",
        start=start, end=start + timedelta(hours=1), recurring_event_id="planning-series",
        location_raw="Studio Café",
    )


def _unresolved(event: Event) -> Plan:
    return Plan(event=event, error="location_unresolved")


def _observe(store: Store, *events: Event, now: datetime = NOW) -> None:
    clarification.observe(
        store, [_unresolved(event) for event in events], WINDOW_START, WINDOW_END, now,
    )


def test_rule_scopes_use_calendar_identity_and_original_location_fingerprint(store: Store) -> None:
    once_event = _event()
    series_event = _event("occurrence-b", hour=15)
    elsewhere = _event("another-occurrence", hour=16).model_copy(update={"calendar_id": "school"})
    _observe(store, once_event, series_event, elsewhere)
    codes = {q.event.id: q.code for q in clarification.questions(store, NOW)}

    once = clarification.answer(store, codes[once_event.id], once_event, "once", None, NOW)
    series = clarification.answer(
        store, codes[series_event.id], series_event, "series", "Studio A", NOW,
    )
    always = clarification.answer(
        store, codes[elsewhere.id], elsewhere, "always", "Studio B", NOW,
    )

    reused_id = once_event.model_copy(update={
        "start": once_event.start + timedelta(days=7), "end": once_event.end + timedelta(days=7),
    })
    normalized = series_event.model_copy(update={
        "location_raw": "  STUDIO  CAFE\u0301  ", "location_effective": "Irrelevant planned location",
    })
    unrelated_series = series_event.model_copy(update={"recurring_event_id": "filming-series"})
    different_calendar = once_event.model_copy(update={"calendar_id": elsewhere.calendar_id})
    changed_label = once_event.model_copy(update={"location_raw": "Studio Cafeteria"})

    same_instant = once_event.model_copy(update={
        "start": once_event.start.astimezone(UTC), "end": once_event.end.astimezone(UTC),
    })
    assert clarification.lookup(store, same_instant) == once
    assert clarification.lookup(store, reused_id) == series
    assert clarification.lookup(store, normalized) == series
    assert clarification.lookup(store, unrelated_series) == always
    assert clarification.lookup(store, different_calendar) == always
    assert clarification.lookup(store, changed_label) is None


@pytest.mark.parametrize(
    ("scope", "event_fields"),
    [
        pytest.param("series", {"recurring_event_id": None}, id="no-series-id"),
        pytest.param("series", {"location_raw": " "}, id="series-without-label"),
        pytest.param("always", {"location_raw": None}, id="global-without-label"),
    ],
)
def test_broad_rule_requires_a_nonempty_label_and_series_identity_where_applicable(
    store: Store, scope: str, event_fields: dict[str, str | None],
) -> None:
    event = _event().model_copy(update=event_fields)
    _observe(store, event)
    (question,) = clarification.questions(store, NOW)

    with pytest.raises(ValueError):
        clarification.answer(store, question.code, event, scope, None, NOW)
    assert clarification.rules(store) == []
    assert clarification.question(store, question.code, NOW).event == event


def test_answer_rejects_changed_or_expired_occurrence(store: Store) -> None:
    event = _event()
    _observe(store, event)
    (question,) = clarification.questions(store, NOW)

    changed = event.model_copy(update={"location_raw": "Studio Annex"})
    with pytest.raises(ValueError):
        clarification.answer(store, question.code, changed, "once", None, NOW)
    with pytest.raises(ValueError):
        clarification.question(store, question.code, event.start)
    with pytest.raises(ValueError):
        clarification.answer(store, question.code, event, "once", None, event.start)

    assert clarification.questions(store, event.start) == []
    assert clarification.claim(store, event.start) is None
    assert clarification.rules(store) == []


def test_newer_empty_window_cancels_prompt_without_resurrecting_it_on_late_fetch(
    store: Store,
) -> None:
    cancelled = _event(hour=14)
    outside = _event("late-occurrence", hour=18)
    _observe(store, cancelled, outside)
    cancelled_prompt, outside_prompt = clarification.questions(store, NOW)
    newer = NOW + timedelta(minutes=2)
    clarification.observe(store, [], NOW.replace(hour=13), NOW.replace(hour=16), newer)

    with pytest.raises(ValueError):
        clarification.answer(store, cancelled_prompt.code, cancelled, "once", None, newer)

    # A wider fetch began first but completed after the cancellation was observed.
    _observe(store, cancelled, outside, now=NOW + timedelta(minutes=1))
    assert [q.code for q in clarification.questions(store, newer)] == [outside_prompt.code]


def test_answer_retry_keeps_rule_and_pending_generation_unchanged(store: Store) -> None:
    event = _event()
    _observe(store, event)
    (question,) = clarification.questions(store, NOW)
    saved = clarification.answer(store, question.code, event, "once", "Studio A", NOW)
    snapshot = clarification.pending(store)
    assert snapshot is not None
    assert snapshot[1] == [saved]

    retry_time = NOW + timedelta(minutes=1)
    assert clarification.question(store, question.code, retry_time).event == event
    assert clarification.answer(store, question.code, event, "once", "Studio A", retry_time) == saved
    with pytest.raises(ValueError):
        clarification.answer(store, question.code, event, "once", None, retry_time)
    assert clarification.pending(store) == snapshot
    assert clarification.rules(store) == [saved]
    assert clarification.questions(store, retry_time) == []


def test_revision_cas_and_pending_generation_survive_edit_and_forget(store: Store) -> None:
    first = _event()
    second = _event("occurrence-b", hour=16)
    _observe(store, first, second)
    first_prompt, second_prompt = clarification.questions(store, NOW)
    saved = clarification.answer(store, first_prompt.code, first, "once", None, NOW)
    original_pending = clarification.pending(store)
    assert original_pending is not None
    old_generation, _ = original_pending

    other = clarification.answer(store, second_prompt.code, second, "once", None, NOW)
    edited = clarification.edit_rule(store, saved.id, saved.revision, "Studio A", NOW)
    assert edited.id == saved.id
    assert edited.revision > saved.revision
    assert clarification.lookup(store, first) == edited
    with pytest.raises(ValueError):
        clarification.edit_rule(store, saved.id, saved.revision, "Wrong studio", NOW)
    with pytest.raises(ValueError):
        clarification.forget_rule(store, saved.id, saved.revision, NOW)
    assert clarification.lookup(store, first) == edited

    clarification.forget_rule(store, edited.id, edited.revision, NOW)
    assert clarification.lookup(store, first) is None
    assert clarification.lookup(store, second) == other
    clarification.complete(store, old_generation)
    pending = clarification.pending(store)
    assert pending is not None
    new_generation, affected = pending
    assert new_generation != old_generation
    assert {rule.id for rule in affected} == {edited.id, other.id}
    assert any(rule.id == edited.id and rule.matches(first) for rule in affected)

    clarification.complete(store, new_generation)
    assert clarification.pending(store) is None
    _observe(store, first, second, now=NOW + timedelta(minutes=1))
    (reopened,) = clarification.questions(store, NOW + timedelta(minutes=1))
    assert reopened.event.id == first.id
    assert reopened.code != first_prompt.code


def test_overlapping_claims_have_one_winner_and_success_survives_restart(store: Store) -> None:
    event = _event()
    _observe(store, event)
    barrier = Barrier(2)

    def attempt(connection: Store) -> clarification.Question | None:
        barrier.wait(timeout=5)
        return clarification.claim(connection, NOW)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(attempt, [store, Store(store.db_path)]))
    (winner,) = [claim for claim in claims if claim is not None]
    assert winner.event.id == event.id
    clarification.finish(store, winner.token, True, NOW + timedelta(seconds=1))

    restarted = Store(store.db_path)
    after_lease = NOW + timedelta(minutes=5)
    _observe(restarted, event, now=after_lease)
    assert clarification.claim(restarted, after_lease) is None
    (still_answerable,) = clarification.questions(restarted, after_lease)
    assert still_answerable.code == winner.code


def test_claim_skips_mutes_and_exhausts_failed_and_abandoned_delivery_retries(store: Store) -> None:
    event = _event()
    _observe(store, event)
    mute_end = NOW + timedelta(minutes=1)
    store.mute_event(event.id, expires_at=mute_end.astimezone(UTC))
    assert clarification.claim(store, NOW) is None

    first = clarification.claim(store, mute_end)
    assert first is not None
    clarification.finish(store, first.token, False, mute_end + timedelta(seconds=1))
    assert clarification.claim(store, mute_end + timedelta(seconds=2)) is None

    # Later processes can retry, even if a claimant exits without acknowledging.
    # A late acknowledgement from the first claimant must not consume a later lease.
    second = clarification.claim(store, NOW + timedelta(minutes=5))
    assert second is not None and second.code == first.code and second.token != first.token
    clarification.finish(store, first.token, True, NOW + timedelta(minutes=5, seconds=1))
    third = clarification.claim(store, NOW + timedelta(minutes=10))
    assert third is not None and third.code == first.code
    clarification.finish(store, third.token, False, NOW + timedelta(minutes=10, seconds=1))

    assert clarification.claim(store, NOW + timedelta(minutes=30)) is None
    assert [q.code for q in clarification.questions(store, NOW + timedelta(minutes=30))] == [first.code]
