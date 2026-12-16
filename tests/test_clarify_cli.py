"""Exercise location replies across Click, the SQLite ledger, and wake publication."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Literal
from unittest.mock import Mock

import pytest
from click.testing import CliRunner, Result
from test_alarm import _config

from commutecompass import clarification
from commutecompass.calendar_client import AuthError, CalendarClient
from commutecompass.cli import EXIT_NOT_FOUND, EXIT_OK, EXIT_TRANSIENT, EXIT_USAGE, cli
from commutecompass.config import CalendarSpec, Config
from commutecompass.joblock import planning_lock
from commutecompass.jobs import poll as poll_job
from commutecompass.models import Event, Plan, Route
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ

NOW = datetime(2026, 10, 15, 5, tzinfo=NYC_TZ)
START = NOW.replace(hour=9)
PREP = NOW.replace(hour=8, minute=45)
VENUE = "Sample Studio"


@pytest.fixture
def config(tmp_path: Path) -> Config:
    cfg = _config(tmp_path)
    cfg.prep.virtual_prep_minutes = 15
    Path(cfg.paths.venues_file).write_text(f"""
- aliases: ["{VENUE}"]
  resolves_to:
    kind: address
    value: "200 Example St"
""")
    return cfg


@pytest.fixture
def store(config: Config) -> Store:
    db = Store(config.paths.db_path)
    db.init_schema()
    return db


@pytest.fixture
def event() -> Event:
    return Event(
        id="occurrence", calendar_id="c", calendar_name="C", title="Rehearsal",
        start=START, end=START + timedelta(hours=1), location_raw="RSVP to see location",
        recurring_event_id="rehearsals",
    )


@pytest.fixture
def calendar_events(event: Event) -> list[Event]:
    return [event]


@pytest.fixture
def fetch_calendar(monkeypatch: pytest.MonkeyPatch, calendar_events: list[Event]) -> Mock:
    def fetch(calendars: list[CalendarSpec], start: datetime, end: datetime) -> list[Event]:
        enabled = {cal.id for cal in calendars if cal.enabled}
        return [item for item in calendar_events if item.calendar_id in enabled
                and start <= item.start < end]

    remote = Mock(side_effect=fetch)
    monkeypatch.setattr(CalendarClient, "fetch_events", remote)
    return remote


@pytest.fixture
def publish_ha(monkeypatch: pytest.MonkeyPatch) -> Mock:
    remote = Mock(return_value=True)
    monkeypatch.setattr("commutecompass.ha_client.call_service", remote)
    monkeypatch.setattr("commutecompass.ha_client.fetch_zones", lambda *_: {})
    monkeypatch.setattr("commutecompass.alarm.fetch_entity_state", lambda *_: None)
    return remote


@pytest.fixture
def invoke(
    monkeypatch: pytest.MonkeyPatch, config: Config, fetch_calendar: Mock, publish_ha: Mock,
) -> Callable[..., Result]:
    monkeypatch.setattr("commutecompass.config.load_config", lambda _: config)
    monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: NOW)
    monkeypatch.setattr("commutecompass.planner.now_nyc", lambda: NOW)
    runner = CliRunner()

    def run(*args: str) -> Result:
        return runner.invoke(cli, list(args))

    return run


def _prompt(invoke: Callable[..., Result], store: Store, event: Event) -> str:
    day = event.start.replace(hour=2)
    clarification.observe(
        store, [Plan(event=event, error="location_unresolved")], day, day + timedelta(days=1), NOW,
    )
    listed = invoke("clarify", "list")
    assert listed.exit_code == EXIT_OK, listed.output
    (line,) = [line for line in listed.output.splitlines() if event.title in line]
    return line.split()[0]


def _old_commute(store: Store, event: Event) -> Plan:
    plan = Plan(
        event=event,
        prep_at=NOW.replace(hour=7, minute=50),
        leave_at=NOW.replace(hour=8, minute=10),
    )
    assert store.reconcile_morning_plan(plan, NOW, expected=None)
    return plan


@pytest.mark.parametrize("old_leave_state", ["future", "due", "fired"])
def test_remote_answer_replaces_old_commute_with_prep_and_refreshes_wake(
    invoke: Callable[..., Result], store: Store, event: Event, publish_ha: Mock,
    monkeypatch: pytest.MonkeyPatch, old_leave_state: Literal["future", "due", "fired"],
) -> None:
    """An old departure must not suppress prep for the now-remote occurrence."""
    _old_commute(store, event)
    code = _prompt(invoke, store, event)
    old_leave = store.get_pending_ping(event.id, "leave")
    assert old_leave is not None
    if old_leave_state != "future":
        # The physical leave deadline was 08:10; remote prep is still ahead at 08:45.
        clock = NOW.replace(hour=8, minute=15)
        monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: clock)
        if old_leave_state == "fired":
            assert store.claim_ping_entry(old_leave.id, clock, due_only=True) is not None

    result = invoke("clarify", "answer", code, "--remote")

    assert result.exit_code == EXIT_OK, result.output
    (rule,) = clarification.rules(store)
    assert rule.scope == "once"
    assert rule.destination is None
    assert clarification.questions(store, NOW) == []
    assert clarification.pending(store) is None
    plan = store.get_plan(event.id)
    assert plan is not None and plan.event.virtual and plan.route is None and plan.leave_at is None
    assert plan.prep_at == PREP
    (prep,) = store.pending_pings(START)
    assert (prep.event_id, prep.kind, prep.fire_at) == (event.id, "prep", PREP)
    # A failed send from a poll that claimed the old leave cannot requeue it.
    assert not store.release_ping(old_leave.id)
    # Poll's obsolete-prep guard must ignore the retired physical departure.
    assert store.claim_ping_entry(
        prep.id, PREP, due_only=True, suppress_obsolete_prep=True,
    ) is not None
    publish_ha.assert_called_once()
    assert publish_ha.call_args.kwargs["data"]["wake_at"] == PREP.isoformat()


@pytest.mark.parametrize("case", ["expired", "changed", "collision", "auth"])
def test_answer_requires_current_unambiguous_calendar_occurrence(
    invoke: Callable[..., Result], store: Store, event: Event, config: Config,
    calendar_events: list[Event], fetch_calendar: Mock, publish_ha: Mock,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    case: Literal["expired", "changed", "collision", "auth"],
) -> None:
    """A once-valid code must not let calendar changes or verification failures write a rule."""
    code = _prompt(invoke, store, event)
    expected_exit = EXIT_NOT_FOUND
    if case == "expired":
        monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: event.start)
    elif case == "changed":
        calendar_events[:] = [event.model_copy(update={"location_raw": "A different room"})]
    elif case == "collision":
        config.calendars.append(CalendarSpec(id="other", name="Other"))
        calendar_events.append(event.model_copy(update={"calendar_id": "other"}))
    else:
        fetch_calendar.side_effect = AuthError("PRIVATE_OAUTH_ERROR")
        expected_exit = EXIT_TRANSIENT

    result = invoke("clarify", "answer", code, "--remote")

    assert result.exit_code == expected_exit, result.output
    if case == "expired":
        fetch_calendar.assert_not_called()
    else:
        fetch_calendar.assert_called()
    if case == "auth":
        assert "PRIVATE_OAUTH_ERROR" not in result.output + caplog.text
        assert [q.code for q in clarification.questions(store, NOW)] == [code]
    assert clarification.rules(store) == []
    assert clarification.pending(store) is None
    assert store.get_plan(event.id) is None
    publish_ha.assert_not_called()


@pytest.mark.parametrize("scope", ["series", "always"])
def test_broad_answer_needs_explicit_confirmation(
    invoke: Callable[..., Result], store: Store, event: Event, fetch_calendar: Mock, scope: str,
) -> None:
    """Both cross-occurrence options must fail closed until the caller confirms the scope."""
    code = _prompt(invoke, store, event)
    args = ("clarify", "answer", code, "--remote", "--scope", scope)

    rejected = invoke(*args)
    assert rejected.exit_code == EXIT_USAGE, rejected.output
    assert "--confirm" in rejected.output
    assert clarification.rules(store) == []
    fetch_calendar.assert_not_called()

    accepted = invoke(*args, "--confirm")
    assert accepted.exit_code == EXIT_OK, accepted.output
    (rule,) = clarification.rules(store)
    assert rule.scope == scope


def test_edit_and_forget_use_current_revision_and_preserve_the_explicit_scope(
    invoke: Callable[..., Result], store: Store, event: Event, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A broad edit must be confirmed; a stale rule card cannot delete the replacement."""
    monkeypatch.setattr("commutecompass.routing.plan_route", Mock(return_value=Route(
        legs=[], depart_at=NOW.replace(hour=8, minute=15), arrive_at=START,
        total_duration_seconds=45 * 60,
    )))
    code = _prompt(invoke, store, event)
    saved = invoke("clarify", "answer", code, "--remote", "--scope", "series", "--confirm")
    assert saved.exit_code == EXIT_OK, saved.output
    listed = invoke("clarify", "rules", "list")
    assert listed.exit_code == EXIT_OK, listed.output
    rule_id, revision, scope, destination, *_ = listed.output.split()
    assert (revision, scope, destination) == ("revision=1", "series", "remote")

    edit = ("clarify", "rules", "edit", rule_id, "--revision", "1", "--at", VENUE)
    unconfirmed = invoke(*edit)
    assert unconfirmed.exit_code == EXIT_USAGE, unconfirmed.output
    edited = invoke(*edit, "--confirm")
    assert edited.exit_code == EXIT_OK, edited.output
    (rule,) = clarification.rules(store)
    assert (rule.id, rule.revision, rule.scope, rule.destination) == (rule_id, 2, "series", VENUE)
    plan = store.get_plan(event.id)
    assert plan is not None and not plan.event.virtual and plan.event.location_effective == VENUE
    assert store.get_pending_ping(event.id, "leave") is not None

    stale = invoke("clarify", "rules", "forget", rule_id, "--revision", "1")
    assert stale.exit_code == EXIT_NOT_FOUND, stale.output
    assert clarification.rules(store) == [rule]

    forgotten = invoke("clarify", "rules", "forget", rule_id, "--revision", "2")
    # Forgetting succeeds, but the original unresolved calendar label cannot refresh the plan.
    assert forgotten.exit_code == EXIT_TRANSIENT, forgotten.output
    assert "pending" in forgotten.output.lower()
    assert clarification.rules(store) == []
    reopened = invoke("clarify", "list")
    assert reopened.exit_code == EXIT_OK, reopened.output
    assert event.title in reopened.output
    assert reopened.output.split()[0] != code


@pytest.mark.parametrize("outage", ["calendar", "ha"])
def test_saved_answer_stays_pending_until_poll_can_finish_refresh(
    invoke: Callable[..., Result], config: Config, store: Store, event: Event, fetch_calendar: Mock,
    publish_ha: Mock, monkeypatch: pytest.MonkeyPatch, outage: Literal["calendar", "ha"],
) -> None:
    """An outage after commit must not lose the decision or its recovery work."""
    old = _old_commute(store, event)
    code = _prompt(invoke, store, event)
    if outage == "calendar":
        fetch = fetch_calendar.side_effect
        fetch_calendar.side_effect = [[event], RuntimeError("calendar offline")]
    else:
        publish_ha.return_value = False

    result = invoke("clarify", "answer", code, "--remote")

    assert result.exit_code == EXIT_TRANSIENT, result.output
    assert "saved" in result.output.lower() and "pending" in result.output.lower()
    reopened = Store(config.paths.db_path)
    (rule,) = clarification.rules(reopened)
    assert clarification.pending(reopened) is not None
    if outage == "calendar":
        assert reopened.get_plan(event.id) == old
        assert reopened.get_pending_ping(event.id, "leave") is not None
        publish_ha.assert_not_called()
        fetch_calendar.side_effect = fetch
    else:
        assert reopened.get_pending_ping(event.id, "leave") is None
        publish_ha.assert_called_once()
    previous_prep = reopened.get_pending_ping(event.id, "prep")
    assert previous_prep is not None
    publish_ha.reset_mock()
    publish_ha.return_value = True

    # Isolate the CLI's recovery tail from normal poll work (MTA, presence, delivery).
    monkeypatch.setattr("commutecompass.jobs.poll.run", Mock())
    retry = invoke("poll")
    assert retry.exit_code == EXIT_OK, retry.output
    assert clarification.rules(reopened) == [rule]
    assert clarification.pending(reopened) is None
    (prep,) = reopened.pending_pings(START)
    assert (prep.kind, prep.fire_at) == ("prep", PREP)
    if outage == "ha":
        assert prep.id == previous_prep.id  # HA-only retry must not reissue local reminders.
    publish_ha.assert_called_once()
    assert publish_ha.call_args.kwargs["data"]["wake_at"] == PREP.isoformat()


@pytest.mark.parametrize("due_kind", ["prep", "leave"], ids=["overdue-prep", "overdue-leave"])
def test_answer_makes_overdue_action_due_once_across_recovery_retries(
    invoke: Callable[..., Result], config: Config, store: Store, event: Event, publish_ha: Mock,
    monkeypatch: pytest.MonkeyPatch, due_kind: Literal["prep", "leave"],
) -> None:
    """A new destination can need action now, even though the event is still in the future."""
    code = _prompt(invoke, store, event)
    # A last-good nearby venue had later reminders before the location became unclear.
    old = Plan(
        event=event,
        prep_at=NOW.replace(hour=8, minute=35),
        leave_at=NOW.replace(hour=8, minute=55),
    )
    assert store.reconcile_morning_plan(old, NOW, expected=None)
    config.home_assistant.replan_window_minutes = 0
    config.prep.prep_minutes = 20
    config.prep.safety_buffer_minutes = 5
    monkeypatch.setattr("commutecompass.routing.plan_route", Mock(return_value=Route(
        legs=[], depart_at=NOW.replace(hour=8, minute=15), arrive_at=START,
        total_duration_seconds=45 * 60,
    )))
    # The newly selected route needs prep at 07:50 and leave at 08:10 for the 09:00 event.
    clock = NOW.replace(hour=8, minute=5 if due_kind == "prep" else 12)
    monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: clock)
    monkeypatch.setattr("commutecompass.planner.now_nyc", lambda: clock)
    monkeypatch.setattr(poll_job, "now_nyc", lambda: clock)
    monkeypatch.setattr(poll_job, "_alerts_cache", None)
    monkeypatch.setattr("commutecompass.mta.fetch_alerts", lambda **_: [])
    monkeypatch.setattr("commutecompass.ha_client.fetch_location", Mock(return_value=None))
    notifier = Mock()
    notifier.send.return_value = True
    monkeypatch.setattr("commutecompass.notify.build_notifier", lambda _: notifier)
    # Keep the periodic poll wake heartbeat fresh and fail only the queued refresh.
    store.record_job_success("alarm_publish", clock)
    publish_ha.return_value = False

    result = invoke("clarify", "answer", code, "--at", VENUE)

    assert result.exit_code == EXIT_TRANSIENT and "saved" in result.output.lower(), result.output
    assert clarification.pending(store) is not None
    plan = store.get_plan(event.id)
    assert plan is not None
    if due_kind == "leave":
        assert plan.error == "too_imminent"
        assert store.get_pending_ping(event.id, "prep") is None
    else:
        assert plan.error is None
        leave = store.get_pending_ping(event.id, "leave")
        assert leave is not None and leave.fire_at == NOW.replace(hour=8, minute=10)
    assert [(ping.event_id, ping.kind) for ping in store.pending_pings(clock)] == [
        (event.id, due_kind),
    ]

    # First poll sends the due reminder, but its HA retry still fails. A successful
    # recovery and a further poll must not recreate or redeliver the consumed action.
    dispatched = invoke("poll")
    assert dispatched.exit_code == EXIT_OK, dispatched.output
    notifier.send.assert_called_once()
    message = notifier.send.call_args.args[0]
    assert event.title in message
    assert ("Start getting ready" if due_kind == "prep" else "Leave now") in message
    assert clarification.pending(store) is not None
    publish_ha.return_value = True

    recovered = invoke("poll")
    assert recovered.exit_code == EXIT_OK, recovered.output
    assert clarification.pending(store) is None
    after = invoke("poll")
    assert after.exit_code == EXIT_OK, after.output
    notifier.send.assert_called_once()
    assert store.pending_pings(clock) == []
    if due_kind == "leave":
        assert store.pending_pings(event.start) == []


def test_recovery_enqueues_missing_overdue_prep_after_morning_wins(
    invoke: Callable[..., Result], store: Store, event: Event, fetch_calendar: Mock,
    publish_ha: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unchanged plan deadline is not evidence that morning scheduled its ping."""
    old = _old_commute(store, event)
    code = _prompt(invoke, store, event)
    clock = NOW.replace(hour=8, minute=50)
    monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: clock)
    fetch = fetch_calendar.side_effect
    fetch_calendar.side_effect = [[event], RuntimeError("calendar offline")]

    saved = invoke("clarify", "answer", code, "--remote")
    assert saved.exit_code == EXIT_TRANSIENT, saved.output
    assert clarification.pending(store) is not None

    # Morning sees the newly saved rule first. Ordinary reconciliation must not
    # manufacture a missed alarm, so it writes the remote plan without its overdue prep.
    remote = Plan(
        event=event.model_copy(update={
            "virtual": True, "calendar_virtual": False, "location_effective": event.location_raw,
        }),
        prep_at=PREP,
    )
    assert store.reconcile_morning_plan(remote, clock, expected=old)
    assert store.get_plan(event.id) == remote
    assert store.pending_pings(START) == []

    # Exercise the real recovery tail; use the store's atomic poll claim for delivery.
    monkeypatch.setattr(poll_job, "run", Mock())
    fetch_calendar.side_effect = fetch
    publish_ha.return_value = False
    retry = invoke("poll")
    assert retry.exit_code == EXIT_OK, retry.output
    assert clarification.pending(store) is not None  # HA failure forces another reconciliation.
    due = store.pending_pings(clock)
    assert [(ping.event_id, ping.kind) for ping in due] == [(event.id, "prep")]
    (prep,) = due
    assert store.claim_ping_entry(
        prep.id, clock, due_only=True, suppress_obsolete_prep=True,
    ) is not None

    publish_ha.return_value = True
    recovered = invoke("poll")
    assert recovered.exit_code == EXIT_OK, recovered.output
    assert clarification.pending(store) is None
    assert store.pending_pings(START) == []


@pytest.mark.parametrize("source", ["answer", "poll-retry"])
def test_recovery_calendar_fetch_allows_morning_and_poll_without_admitting_conflicting_answer(
    invoke: Callable[..., Result], config: Config, store: Store, event: Event,
    calendar_events: list[Event], fetch_calendar: Mock, monkeypatch: pytest.MonkeyPatch,
    source: Literal["answer", "poll-retry"],
) -> None:
    """A calendar stall after commit must not block shared jobs or unguard a running answer."""
    config.alarm.enabled = False
    code = _prompt(invoke, store, event)
    answer = ("clarify", "answer", code, "--remote")
    other = event.model_copy(update={
        "id": "next-occurrence", "title": "Next rehearsal",
        "start": event.start + timedelta(days=1), "end": event.end + timedelta(days=1),
    })
    calendar_events.append(other)
    other_code = _prompt(invoke, store, other)
    conflict = ("clarify", "answer", other_code, "--at", VENUE, "--scope", "series", "--confirm")
    morning_run, poll_run = Mock(), Mock()
    monkeypatch.setattr("commutecompass.jobs.morning.run", morning_run)
    monkeypatch.setattr(poll_job, "run", poll_run)
    fetch: Callable[[list[CalendarSpec], datetime, datetime], list[Event]] = (
        fetch_calendar.side_effect
    )
    if source == "poll-retry":
        fetch_calendar.side_effect = [[event], RuntimeError("calendar offline")]
        saved = invoke(*answer)
        assert saved.exit_code == EXIT_TRANSIENT, saved.output
        assert clarification.pending(store) is not None

    in_flight: dict[str, Result] = {}
    probed = False

    def during_fetch(calendars: list[CalendarSpec], start: datetime, end: datetime) -> list[Event]:
        nonlocal probed
        if not probed and clarification.pending(store) is not None:
            # Distinct CLI invocations open their own lock fds while the outer
            # fetch is still on the stack, without thread timing or sleeps.
            probed = True
            in_flight["morning"] = invoke("morning")
            in_flight["poll"] = invoke("poll")
            if source == "answer":
                in_flight["answer"] = invoke(*conflict)
        return fetch(calendars, start, end)

    fetch_calendar.side_effect = during_fetch
    recovered = invoke(*answer) if source == "answer" else invoke("poll")

    assert recovered.exit_code == EXIT_OK, recovered.output
    assert probed, "did not reach a recovery fetch after committing the answer"
    for job in ("morning", "poll"):
        assert in_flight[job].exit_code == EXIT_OK, in_flight[job].output
    morning_run.assert_called_once()
    assert poll_run.call_count == (1 if source == "answer" else 2)
    assert clarification.pending(store) is None
    if source == "answer":
        assert in_flight["answer"].exit_code == EXIT_TRANSIENT, in_flight["answer"].output
        assert clarification.lookup(store, other) is None
        accepted = invoke(*conflict)
        assert accepted.exit_code == EXIT_OK, accepted.output


def test_answer_for_tomorrow_updates_wake_without_installing_active_reminders(
    invoke: Callable[..., Result], store: Store, event: Event, calendar_events: list[Event],
    publish_ha: Mock, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Wake planning may use tomorrow's rule without creating a pollable tomorrow plan."""
    monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: NOW.replace(hour=20))
    tomorrow = event.model_copy(update={
        "start": event.start + timedelta(days=1), "end": event.end + timedelta(days=1),
    })
    calendar_events[:] = [tomorrow]
    code = _prompt(invoke, store, tomorrow)

    result = invoke("clarify", "answer", code, "--remote")

    assert result.exit_code == EXIT_OK, result.output
    assert clarification.lookup(store, tomorrow) is not None
    assert store.get_plan(tomorrow.id) is None
    assert store.pending_pings(tomorrow.start) == []
    publish_ha.assert_called_once()
    assert publish_ha.call_args.kwargs["data"]["wake_at"] == "2026-10-16T08:45:00-04:00"


def test_answer_does_not_write_while_planning_is_active(
    invoke: Callable[..., Result], config: Config, store: Store, event: Event,
    fetch_calendar: Mock, publish_ha: Mock,
) -> None:
    """A shared planner lease must exclude a concurrent rule and reminder mutation."""
    code = _prompt(invoke, store, event)
    with planning_lock(config.paths.db_path, shared=True):
        result = invoke("clarify", "answer", code, "--remote")

    assert result.exit_code == EXIT_TRANSIENT, result.output
    assert [question.code for question in clarification.questions(store, NOW)] == [code]
    assert clarification.rules(store) == []
    fetch_calendar.assert_not_called()
    publish_ha.assert_not_called()
