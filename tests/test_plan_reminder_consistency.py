"""Operator changes must reach the reminders that poll actually dispatches."""

import sqlite3
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from test_cli import _REFRESH_NOW, _fake_config, _FrozenRefreshClock, _refresh_event

from commutecompass.calendar_client import CalendarClient
from commutecompass.cli import EXIT_NOT_FOUND, cli
from commutecompass.config import CalendarSpec, Config

# Bind both jobs' real plan_event before any CLI test patches the planner.
from commutecompass.jobs import morning  # noqa: F401
from commutecompass.jobs.tomorrow import plan_window
from commutecompass.models import Event, Plan, ResolvedLocation
from commutecompass.store import Store
from commutecompass.today.planning import observe_timing
from commutecompass.venues import VenueRegistry


def _at(hour: int, minute: int = 0) -> datetime:
    return _REFRESH_NOW.replace(hour=hour, minute=minute)


@pytest.fixture
def cfg(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    cfg = _fake_config(tmp_path)
    cfg.calendars = [CalendarSpec(id="primary", name="Primary")]
    cfg.prep.virtual_prep_minutes = 15
    Path(cfg.paths.venues_file).write_text("[]\n")
    monkeypatch.setattr("commutecompass.config.load_config", lambda path: cfg)
    monkeypatch.setattr("commutecompass.timeutil.datetime", _FrozenRefreshClock)
    return cfg


@pytest.fixture
def store(cfg: Config) -> Store:
    db = Store(cfg.paths.db_path)
    db.init_schema()
    return db


@pytest.fixture
def commute(store: Store) -> Event:
    event = Event(id="trip", calendar_id="primary", calendar_name="Primary", title="Meeting",
                  start=_at(11), end=_at(12), location_raw="Conference hall")
    plan = Plan(event=event, prep_at=_at(10), leave_at=_at(10, 20))
    assert store.reconcile_morning_plan(plan, _REFRESH_NOW, expected=None)
    return event


def _run(*args: str) -> None:
    result = CliRunner().invoke(cli, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output


def _assert_schedule(store: Store, event: Event, prep: datetime, leave: datetime | None) -> None:
    saved = store.get_plan(event.id)
    assert saved is not None
    assert (saved.event.start, saved.prep_at, saved.leave_at) == (event.start, prep, leave)
    expected = [("prep", prep)]
    if leave is not None:
        expected.append(("leave", leave))
    assert [(p.kind, p.fire_at) for p in store.pending_pings(event.end)] == expected


def test_plan_replaces_both_pending_deadlines(store: Store, commute: Event) -> None:
    updated = Plan(event=commute, prep_at=_at(9, 45), leave_at=_at(10, 5))
    with patch("commutecompass.planner.plan_event", return_value=updated):
        _run("plan", "next")
    _assert_schedule(store, commute, _at(9, 45), _at(10, 5))


@pytest.mark.parametrize("action", ["snooze", "skip"])
def test_plan_preserves_prep_choice(store: Store, commute: Event, action: str) -> None:
    options = ["--minutes", "5"] if action == "snooze" else ["--skip"]
    _run("snooze", "next", *options)
    updated = Plan(event=commute, prep_at=_at(9, 45), leave_at=_at(10, 5))
    with patch("commutecompass.planner.plan_event", return_value=updated):
        _run("plan", "next")
    saved = store.get_plan(commute.id)
    assert saved is not None and saved.prep_at == _at(9, 45)
    expected = [("leave", _at(10, 5))]
    if action == "snooze":
        expected.insert(0, ("prep", _at(9, 50)))
    assert [(p.kind, p.fire_at) for p in store.pending_pings(commute.end)] == expected


def test_plan_preview_isolates_planner_writes(cfg: Config, store: Store, commute: Event) -> None:
    token = Path(cfg.paths.oauth_token_path)
    token.write_text("original")
    before = store.get_plan(commute.id), store.pending_pings(commute.end)

    def preview(event: Event, store: Store, config: Config, **kwargs: object) -> Plan:
        # A read-only CLI still invokes planner dependencies with mutable caches.
        store.cache_geocode("hall", ResolvedLocation(kind="address", value="Hall", source="geocode"))
        Path(config.paths.oauth_token_path).write_text("refreshed")
        return Plan(event=event, prep_at=_at(9, 45), leave_at=_at(10, 5))

    with patch("commutecompass.planner.plan_event", side_effect=preview):
        result = CliRunner().invoke(cli, ["plan", "next", "--preview"], catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert "preview" in result.output.lower() and "09:45" in result.output
    assert (store.get_plan(commute.id), store.pending_pings(commute.end)) == before
    assert store.get_geocode("hall") is None
    assert token.read_text() == "original"


def test_failed_plan_keeps_last_good_schedule(store: Store, commute: Event) -> None:
    before = store.get_plan(commute.id), store.pending_pings(commute.end)
    with patch("commutecompass.planner.plan_event", return_value=Plan(event=commute, error="no_route")):
        result = CliRunner().invoke(cli, ["plan", "next"], catch_exceptions=False)
    assert result.exit_code != 0, result.output
    assert (store.get_plan(commute.id), store.pending_pings(commute.end)) == before


def test_shift_formatter_failure_rolls_back_adjustment(store: Store, commute: Event) -> None:
    saved = store.get_plan(commute.id)
    assert saved is not None
    pending = store.pending_pings(commute.end)
    with (
        patch("commutecompass.format.format_prep_ping", side_effect=RuntimeError("format failed")),
        pytest.raises(RuntimeError, match="format failed"),
    ):
        store.shift_prep(saved, _REFRESH_NOW, minutes=10, key="retry")
    assert store.get_plan(commute.id) == saved
    assert store.pending_pings(commute.end) == pending
    assert store.last_adjust(commute.id) is None
    # Rollback must release the idempotency key as well as the schedule.
    _run("adjust", "next", "--add-prep", "10", "--idempotency-key", "retry")
    _assert_schedule(store, commute, _at(9, 50), _at(10, 20))


def test_today_observes_adjusted_remote_reminder(cfg: Config, store: Store) -> None:
    event = _refresh_event("call", _at(12))
    venues = VenueRegistry.load(Path(cfg.paths.venues_file))
    with patch.object(CalendarClient, "fetch_events", side_effect=[[event], []]):
        _run("refresh")  # Save the actual calendar classification and reminder.
    original = observe_timing(event, cfg, venues, lambda: _REFRESH_NOW)
    assert original is not None and original.commitment.prep_at == _at(11, 45)

    _run("adjust", "next", "--add-prep", "10")
    _assert_schedule(store, event, _at(11, 35), None)
    timing = observe_timing(event, cfg, venues, lambda: _REFRESH_NOW)
    assert timing is not None
    assert timing.commitment.mode == "remote"
    assert timing.commitment.prep_at == _at(11, 35)
    assert timing.commitment.leave_at is None


def test_adjust_recreates_prep_after_morning_retires_overdue_deadline(
    store: Store, commute: Event,
) -> None:
    overdue = Plan(event=commute, prep_at=_at(8, 55), leave_at=_at(9, 15))
    assert store.reconcile_morning_plan(overdue, _REFRESH_NOW, expected=store.get_plan(commute.id))
    assert store.get_pending_ping(commute.id, "prep") is None
    _run("adjust", "next", "--add-prep", "-10")
    _assert_schedule(store, commute, _at(9, 5), _at(9, 15))


def test_plan_window_inherits_adjustment_only_for_same_start(cfg: Config, store: Store) -> None:
    event = _refresh_event("call", _at(12))
    moved = _refresh_event(event.id, _at(13))
    with patch.object(CalendarClient, "fetch_events", side_effect=[[event], [], [event], [moved]]):
        _run("refresh")
        _run("adjust", "next", "--add-prep", "10")
        same = plan_window(cfg, _at(4), _at(18))
        changed = plan_window(cfg, _at(4), _at(18))
    assert same is not None and [p.prep_at for p in same] == [_at(11, 35)]
    assert changed is not None and [p.prep_at for p in changed] == [_at(12, 45)]
    _assert_schedule(store, event, _at(11, 35), None)


def test_v3_adjustments_keep_keys_without_blocking_undo(
    cfg: Config, store: Store, commute: Event,
) -> None:
    # v3 recorded previous prep but had no occurrence or applied-offset evidence.
    with sqlite3.connect(cfg.paths.db_path) as conn:
        conn.executescript("""
            DROP TABLE adjust_log;
            CREATE TABLE adjust_log (
                key TEXT PRIMARY KEY, event_id TEXT NOT NULL, applied_at TEXT NOT NULL,
                add_prep_minutes INTEGER, prev_prep_at TEXT, undone INTEGER NOT NULL DEFAULT 0
            );
            PRAGMA user_version = 3;
        """)
        conn.execute("INSERT INTO adjust_log VALUES ('old', ?, ?, 5, ?, 0)",
                     (commute.id, _at(8).isoformat(), _at(10, 5).isoformat()))
    store.init_schema()
    _run("adjust", "next", "--add-prep", "5", "--idempotency-key", "old")
    _assert_schedule(store, commute, _at(10), _at(10, 20))
    _run("adjust", "next", "--add-prep", "10")
    _run("undo", "next")
    result = CliRunner().invoke(cli, ["undo"], catch_exceptions=False)
    assert result.exit_code == EXIT_NOT_FOUND, result.output
    _assert_schedule(store, commute, _at(10), _at(10, 20))


def test_adjust_clamps_pending_prep_to_now(store: Store, commute: Event) -> None:
    _run("adjust", "next", "--add-prep", "90")
    _assert_schedule(store, commute, _REFRESH_NOW, _at(10, 20))


def test_undo_clamps_pending_prep_to_now(store: Store, commute: Event) -> None:
    _run("adjust", "next", "--add-prep", "-10")
    # The original prep has passed, but the adjusted reminder is still pending.
    with patch("commutecompass.timeutil.now_nyc", return_value=_at(10, 5)):
        _run("undo", "next")
    _assert_schedule(store, commute, _at(10, 5), _at(10, 20))


@pytest.mark.parametrize("reset", ["reschedule", "undo"])
def test_refresh_preserves_one_prep_offset_until_reset(store: Store, reset: str) -> None:
    event = _refresh_event("call", _at(12))
    def fetch(calendars: object, start: datetime, end: datetime) -> list[Event]:
        return [event] if start <= event.start < end else []

    with patch.object(CalendarClient, "fetch_events", side_effect=fetch):
        _run("refresh")
        _assert_schedule(store, event, _at(11, 45), None)
        _run("adjust", "next", "--add-prep", "10")
        for _ in range(2):
            _run("refresh")
            _assert_schedule(store, event, _at(11, 35), None)

        if reset == "reschedule":
            event = _refresh_event(event.id, _at(13))
            expected = _at(12, 45)
        else:
            _run("undo", "next")
            expected = _at(11, 45)
        _run("refresh")
        _assert_schedule(store, event, expected, None)
