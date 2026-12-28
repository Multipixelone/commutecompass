"""Travel mode: persistent CLI state, fail-closed reads, job suppression, rearm CAS.

Daemon suppression and publisher gating/retention live in test_alarm_travel.py.
Only synthetic temporary state is used: the shared alarm config fixture points
every path at ``tmp_path`` and Home Assistant / job entry points are mocked.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import Mock, patch

import pytest
from click.testing import CliRunner, Result
from test_alarm import _config, _nyc, _plan

from commutecompass import clarify_cli
from commutecompass.alarm import AlarmTravelSuppressed, publish
from commutecompass.alarm_state import load_last_publish, load_manual
from commutecompass.calendar_client import CalendarClient
from commutecompass.cli import EXIT_OK, EXIT_TRANSIENT, EXIT_USAGE, cli
from commutecompass.config import Config
from commutecompass.models import PingEntry, Plan
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ
from commutecompass.travel import (
    TravelError,
    clear_travel,
    mark_rearmed,
    read_travel,
    set_travel,
)


@pytest.fixture
def cfg(tmp_path: Path) -> Config:
    return _config(tmp_path)


@pytest.fixture
def invoke(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[..., Result]:
    # A fresh Config per invocation: state must persist on disk, not in objects.
    monkeypatch.setattr("commutecompass.config.load_config", lambda _path: _config(tmp_path))
    monkeypatch.delenv("COMMUTECOMPASS_INTERACTIVE", raising=False)
    monkeypatch.setattr(CalendarClient, "fetch_events", Mock(return_value=[]))
    runner = CliRunner()

    def run(*args: str) -> Result:
        return runner.invoke(cli, list(args))

    return run


def _status(invoke: Callable[..., Result]) -> dict[str, Any]:
    result = invoke("travel", "status", "--json")
    assert result.exit_code == EXIT_OK, result.output
    data: dict[str, Any] = json.loads(result.output)
    return data


def _state_file(tmp_path: Path) -> Path:
    (path,) = sorted(tmp_path.glob(".*travel*.json"))
    return path


# ─────────── CLI persistence and idempotence ─────────────────────────────────


def test_set_status_clear_persist_across_invocations_and_repeat_is_noop(
    invoke: Callable[..., Result], cfg: Config,
) -> None:
    """Catches in-memory state, non-idempotent repeats, and clear not requiring rearm."""
    home = _status(invoke)
    assert home == {"zone": None, "generation": "", "rearm_pending": False, "changed_at": None}
    # A read-only status must not create the commute database.
    assert not Path(cfg.paths.db_path).exists()

    assert invoke("travel", "set", "Europe/London").exit_code == EXIT_OK
    away = _status(invoke)
    assert away["zone"] == "Europe/London" and away["rearm_pending"] is False
    assert len(away["generation"]) == 32
    changed = datetime.fromisoformat(away["changed_at"])
    assert changed.utcoffset() == timedelta(0)

    # Repeating the same zone keeps generation and transition time.
    assert invoke("travel", "set", "Europe/London").exit_code == EXIT_OK
    assert _status(invoke) == away

    assert invoke("travel", "set", "America/Argentina/Buenos_Aires").exit_code == EXIT_OK
    moved = _status(invoke)
    assert moved["zone"] == "America/Argentina/Buenos_Aires"
    assert moved["generation"] != away["generation"]

    cleared = invoke("travel", "clear")
    assert cleared.exit_code == EXIT_OK, cleared.output
    back = _status(invoke)
    assert back["zone"] is None and back["rearm_pending"] is True
    assert back["generation"] not in ("", away["generation"], moved["generation"])

    # A repeated clear must not mint a new generation or drop the rearm requirement.
    assert invoke("travel", "clear").exit_code == EXIT_OK
    assert _status(invoke) == back
    text = invoke("travel", "status")
    assert text.exit_code == EXIT_OK and "home" in text.output.lower()


@pytest.mark.parametrize("zone", [
    "PST", "EST5EDT", "localtime", "posix/Europe/London", "right/UTC", "Europe/Atlantis",
    "/etc/localtime", "../../etc/passwd", "Europe/London ", "",
])
def test_invalid_zone_is_usage_error_and_keeps_current_state(
    invoke: Callable[..., Result], zone: str,
) -> None:
    """Catches abbreviations/paths being accepted or a bad zone clobbering travel state."""
    assert invoke("travel", "set", "UTC").exit_code == EXIT_OK
    before = _status(invoke)
    result = invoke("travel", "set", zone)
    assert result.exit_code == EXIT_USAGE, result.output
    assert _status(invoke) == before


# ─────────── corrupted state fails closed ────────────────────────────────────


def _corrupt(path: Path, kind: str) -> None:
    valid = json.loads(path.read_text())
    if kind == "not_json":
        path.write_text("{")
    elif kind == "symlink":
        copy = path.with_name("copy.json")
        copy.write_text(json.dumps(valid))
        path.unlink()
        path.symlink_to(copy)
    elif kind == "oversized":
        path.write_text(json.dumps(valid) + " " * 5000)
    else:
        mutate: dict[str, dict[str, Any]] = {
            "extra_key": {"extra": 1},
            "future_version": {"version": 2},
            "invalid_zone": {"zone": "PST"},
            "away_and_rearm": {"zone": "Europe/London", "rearm_pending": True},
            "bad_generation": {"generation": "x"},
            "non_utc_time": {"changed_at": "2026-10-15T05:00:00-04:00"},
        }
        path.write_text(json.dumps({**valid, **mutate[kind]}))


@pytest.mark.parametrize("kind", [
    "not_json", "symlink", "oversized", "extra_key", "future_version", "invalid_zone",
    "away_and_rearm", "bad_generation", "non_utc_time",
])
def test_corrupted_state_fails_closed_everywhere(
    invoke: Callable[..., Result], cfg: Config, tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch, kind: str,
) -> None:
    """Catches unreadable state being treated as "home" by the CLI and scheduled jobs."""
    set_travel(cfg, "Europe/London")
    path = _state_file(tmp_path)
    _corrupt(path, kind)
    raw = path.read_bytes()

    with pytest.raises(TravelError):
        read_travel(cfg)
    assert invoke("travel", "status", "--json").exit_code == EXIT_TRANSIENT
    # Clearing must not "repair" unknown state into home mode.
    assert invoke("travel", "clear").exit_code == EXIT_TRANSIENT
    assert path.read_bytes() == raw

    job = Mock()
    monkeypatch.setattr("commutecompass.jobs.poll.run", job)
    monkeypatch.setattr("commutecompass.clarify_cli.recover", Mock())
    assert invoke("poll").exit_code == EXIT_TRANSIENT
    job.assert_not_called()


# ─────────── scheduled and manual job suppression ────────────────────────────


@pytest.mark.parametrize("args,target", [
    (("morning",), "commutecompass.jobs.morning.run"),
    (("poll",), "commutecompass.jobs.poll.run"),
])
def test_scheduled_jobs_are_silently_paused_while_traveling(
    invoke: Callable[..., Result], monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...], target: str,
) -> None:
    """Catches timers running NYC jobs while away, or spamming cron/systemd output."""
    job = Mock()
    monkeypatch.setattr(target, job)
    recover = Mock()
    monkeypatch.setattr("commutecompass.clarify_cli.recover", recover)
    assert invoke("travel", "set", "Asia/Tokyo").exit_code == EXIT_OK

    result = invoke(*args)
    assert result.exit_code == EXIT_OK, result.output
    assert "travel" not in result.output.lower()
    job.assert_not_called()
    recover.assert_not_called()

    # Skill scripts opt into the explanation.
    monkeypatch.setenv("COMMUTECOMPASS_INTERACTIVE", "1")
    result = invoke(*args)
    assert result.exit_code == EXIT_OK
    assert "Paused while traveling (Asia/Tokyo)" in result.output
    job.assert_not_called()


@pytest.mark.parametrize("args", [
    ("travel", "set", "Asia/Tokyo"), ("tomorrow",), ("alarm", "publish"),
])
def test_automatic_travel_publication_refreshes_only_destination(
    invoke: Callable[..., Result], cfg: Config, ha: Mock, args: tuple[str, ...],
) -> None:
    """A silent exit 0 must not mask a skipped refresh or a call into NYC planning."""
    if args[0] != "travel":
        set_travel(cfg, "Asia/Tokyo")
    with patch.object(CalendarClient, "fetch_events", return_value=[]) as fetch, \
            patch("commutecompass.jobs.tomorrow.plan_window") as home_planner, \
            patch("commutecompass.clarify_cli.recover") as recover, \
            patch("commutecompass.notify.build_notifier") as notifier:
        result = invoke(*args)
    assert result.exit_code == EXIT_OK, result.output
    assert fetch.called
    notifier.return_value.send.assert_not_called()
    home_planner.assert_not_called()
    recover.assert_not_called()
    ha.assert_not_called()
    assert load_last_publish(cfg) is None

    from commutecompass.travel_wake import load_destination

    assert load_destination(cfg, read_travel(cfg)) is not None


@pytest.mark.parametrize("args", [
    ("tomorrow",), ("alarm", "publish"), ("alarm", "wake", "--leave", "10am"),
])
def test_interactive_travel_publication_stays_paused(
    invoke: Callable[..., Result], cfg: Config, monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...],
) -> None:
    set_travel(cfg, "Asia/Tokyo")
    monkeypatch.setenv("COMMUTECOMPASS_INTERACTIVE", "1")
    with patch.object(CalendarClient, "fetch_events", return_value=[]) as fetch:
        result = invoke(*args)
    assert result.exit_code == EXIT_OK, result.output
    assert "Paused while traveling (Asia/Tokyo)" in result.output
    fetch.assert_not_called()


@pytest.mark.parametrize("args,target", [
    (("refresh",), "commutecompass.jobs.morning.run"),
    (("tomorrow", "--dry-run"), "commutecompass.jobs.tomorrow.run_report"),
    (("alarm", "publish", "--dry-run"), "commutecompass.alarm.publish"),
])
def test_manual_commands_explain_pause_and_do_not_run(
    invoke: Callable[..., Result], cfg: Config, monkeypatch: pytest.MonkeyPatch,
    args: tuple[str, ...], target: str,
) -> None:
    """Catches refresh or dry runs bypassing travel mode or failing without explanation."""
    Store(cfg.paths.db_path).init_schema()
    assert invoke("travel", "set", "Asia/Tokyo").exit_code == EXIT_OK
    job = Mock()
    monkeypatch.setattr(target, job)

    with patch.object(CalendarClient, "fetch_events", return_value=[]) as fetch:
        result = invoke(*args)
    assert result.exit_code == EXIT_OK, result.output
    assert "Paused while traveling (Asia/Tokyo)" in result.output
    fetch.assert_not_called()
    job.assert_not_called()
    assert load_manual(cfg, datetime.now(NYC_TZ), dry_run=True) is None


@pytest.mark.parametrize("day", [(), ("--date", "2026-10-16")], ids=["implicit", "explicit"])
def test_manual_wake_replaces_destination_fallback_only(
    invoke: Callable[..., Result], cfg: Config, ha: Mock, day: tuple[str, ...],
) -> None:
    from commutecompass.travel_wake import load_destination

    # Already 05:00 on the 16th in Tokyo. A later manual wake must beat local noon.
    now = _nyc(2026, 10, 15, 16)
    travel = set_travel(cfg, "Asia/Tokyo")
    with patch("commutecompass.timeutil.now_nyc", return_value=now):
        fallback, _ = publish(cfg, now=now)
        assert fallback.source == "fallback" and fallback.day == date(2026, 10, 16)
        result = invoke("alarm", "wake", "--leave", "13:30", "--snoozes", "2", *day)
        assert result.exit_code == EXIT_OK, result.output
        stored = load_destination(cfg, travel)
        assert stored is not None and stored.source == "manual"
        assert stored.wake_at == datetime(2026, 10, 16, 4, 10, tzinfo=UTC)
        assert stored.deadline_at == datetime(2026, 10, 16, 4, 30, tzinfo=UTC)
        assert stored.manual_snoozes == 2
        # The next timer must not revert to the fallback.
        refreshed, _ = publish(cfg, now=now + timedelta(minutes=1))
        assert refreshed.source == "manual" and refreshed.manual_snoozes == 2
    ha.assert_not_called()
    assert load_last_publish(cfg) is None
    assert load_manual(cfg, now, dry_run=True) is None


def test_manual_wake_unreadable_travel_saves_no_intent(
    invoke: Callable[..., Result], cfg: Config, tmp_path: Path, ha: Mock,
) -> None:
    from commutecompass.travel_wake import load_destination

    travel = set_travel(cfg, "Asia/Tokyo")
    path = _state_file(tmp_path)
    original = path.read_bytes()
    path.write_text("{not json")
    now = _nyc(2026, 10, 15, 16)
    with patch("commutecompass.timeutil.now_nyc", return_value=now):
        result = invoke("alarm", "wake", "--leave", "10am", "--date", "2026-10-16")
    assert result.exit_code == EXIT_TRANSIENT, result.output
    ha.assert_not_called()
    assert load_manual(cfg, now, dry_run=True) is None
    path.write_bytes(original)  # Verify no hidden intent when the same generation is readable again.
    assert load_destination(cfg, travel) is None


def test_scheduled_jobs_resume_after_clear(
    invoke: Callable[..., Result], monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches a clear that leaves jobs paused (e.g. only rearm_pending checked)."""
    morning, poll = Mock(), Mock()
    monkeypatch.setattr("commutecompass.jobs.morning.run", morning)
    monkeypatch.setattr("commutecompass.jobs.poll.run", poll)
    monkeypatch.setattr("commutecompass.clarify_cli.recover", Mock())
    assert invoke("travel", "set", "Asia/Tokyo").exit_code == EXIT_OK
    assert invoke("travel", "clear").exit_code == EXIT_OK
    assert invoke("morning").exit_code == EXIT_OK
    assert invoke("poll").exit_code == EXIT_OK
    morning.assert_called_once()
    poll.assert_called_once()


def test_clarification_recovery_waits_while_traveling(
    cfg: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches queued location answers replanning NYC commutes while away (or being lost)."""
    store = Store(cfg.paths.db_path)
    store.init_schema()
    monkeypatch.setattr("commutecompass.clarification.pending", lambda _store: (7, []))
    complete = Mock()
    monkeypatch.setattr("commutecompass.clarification.complete", complete)
    reconcile = Mock(return_value=clarify_cli.RefreshStatus.COMPLETE)
    monkeypatch.setattr(clarify_cli, "_reconcile", reconcile)
    now = datetime.now(NYC_TZ)

    set_travel(cfg, "Europe/Paris")
    status = clarify_cli.recover_locked(cfg, store, now, stdout_relay=False)
    assert status is clarify_cli.RefreshStatus.TRAVEL_PAUSED
    reconcile.assert_not_called()
    complete.assert_not_called()

    clear_travel(cfg)
    status = clarify_cli.recover_locked(cfg, store, now, stdout_relay=False)
    assert status is clarify_cli.RefreshStatus.COMPLETE
    complete.assert_called_once_with(store, 7)


# ─────────── overdue pings on return ─────────────────────────────────────────


def _ping(id: str, fire_at: datetime) -> PingEntry:
    return PingEntry(id=id, event_id=f"event-{id}", kind="leave", fire_at=fire_at,
                     message="synthetic")


def test_clear_consumes_due_pings_but_keeps_future_ones(cfg: Config) -> None:
    """Catches replaying stale leave alarms on return, or eating still-useful future ones."""
    store = Store(cfg.paths.db_path)
    store.init_schema()
    now = datetime.now(UTC)
    store.schedule_ping(_ping("due", now - timedelta(minutes=10)))
    store.schedule_ping(_ping("future", now + timedelta(hours=2)))
    horizon = now + timedelta(days=1)

    set_travel(cfg, "Europe/London")
    # Setting travel only pauses; it does not consume anything.
    assert {p.id for p in store.pending_pings(before=horizon)} == {"due", "future"}

    clear_travel(cfg)
    assert [p.id for p in store.pending_pings(before=horizon)] == ["future"]


def test_failed_overdue_sweep_leaves_travel_on(
    invoke: Callable[..., Result], cfg: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Catches clear committing "home" when overdue pings could not be retired."""
    store = Store(cfg.paths.db_path)
    store.init_schema()
    now = datetime.now(UTC)
    store.schedule_ping(_ping("due", now - timedelta(minutes=10)))
    assert invoke("travel", "set", "Europe/London").exit_code == EXIT_OK

    def fail(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError("synthetic database failure")

    monkeypatch.setattr(Store, "claim_ping_entry", fail)
    assert invoke("travel", "clear").exit_code == EXIT_TRANSIENT
    assert _status(invoke)["zone"] == "Europe/London"
    assert [p.id for p in store.pending_pings(before=now)] == ["due"]


def test_clear_without_database_does_not_create_it(cfg: Config) -> None:
    """Catches travel commands initialising an unrelated/empty commute database."""
    set_travel(cfg, "UTC")
    clear_travel(cfg)
    assert not Path(cfg.paths.db_path).exists()


# ─────────── mid-computation transition and stale-generation rearm ───────────


@pytest.fixture
def ha() -> Any:
    with patch("commutecompass.ha_client.call_service", return_value=True) as service, patch(
        "commutecompass.alarm.fetch_entity_state", return_value=None,
    ), patch("commutecompass.notify.build_notifier"):
        yield service


def test_travel_set_during_computation_withholds_publication(cfg: Config, ha: Mock) -> None:
    """Catches publishing a wake computed before travel began mid-run."""
    def provider(day: datetime) -> list[Plan]:
        set_travel(cfg, "Europe/London")
        return [_plan(_nyc(2026, 10, 15, 8))] if day.date() == date(2026, 10, 15) else []

    with pytest.raises(AlarmTravelSuppressed):
        publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=provider)
    ha.assert_not_called()


def test_stale_generation_cannot_clear_pending_rearm(cfg: Config) -> None:
    """Catches a slow publish from an older home generation re-enabling wakes."""
    set_travel(cfg, "Europe/London")
    stale = clear_travel(cfg).generation
    set_travel(cfg, "Europe/Paris")
    current = clear_travel(cfg)
    mark_rearmed(cfg, stale)
    assert read_travel(cfg) == current and current.rearm_pending
    mark_rearmed(cfg, current.generation)
    assert read_travel(cfg).rearm_pending is False
