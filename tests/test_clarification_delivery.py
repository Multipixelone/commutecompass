"""Job integration for durable location clarification prompts."""
from __future__ import annotations

from datetime import datetime, time
from pathlib import Path
from typing import Literal
from unittest.mock import Mock, patch

import pytest
from test_alarm import _config, _nyc, _plan

from commutecompass import alarm, clarification, cli
from commutecompass.alarm_state import ManualWake, save_manual
from commutecompass.config import Config
from commutecompass.jobs import poll, tomorrow
from commutecompass.models import Plan
from commutecompass.notify import STDOUT_MSG_END, STDOUT_MSG_START
from commutecompass.store import Store
from commutecompass.timeutil import logical_day_bounds_nyc


@pytest.fixture
def unresolved() -> Plan:
    plan = _plan(_nyc(2026, 10, 15, 10), "Site review (East)", error="location_unresolved")
    plan.event.calendar_name = "Work"
    plan.event.location_raw = "https://example.invalid/private-location-canary"
    return plan


@pytest.fixture
def calendar(unresolved: Plan, monkeypatch: pytest.MonkeyPatch) -> None:
    def plan_window(config: Config, start: datetime, end: datetime) -> list[Plan]:
        # Stub only the remote planning boundary; job observation uses the real DB.
        return [unresolved] if start <= unresolved.event.start < end else []

    monkeypatch.setattr(tomorrow, "plan_window", plan_window)


@pytest.mark.parametrize("mode", ["stdout", "telegram"])
def test_tomorrow_does_not_consume_warning_for_connected_publisher(
    tmp_path: Path, unresolved: Plan, calendar: None, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], mode: Literal["stdout", "telegram"],
) -> None:
    cfg = _config(tmp_path)
    cfg.notify.mode = mode
    cfg.telegram_bot_token = "SYNTHETIC_BOT_TOKEN"
    cfg.telegram_chat_id = 12345
    now = _nyc(2026, 10, 14, 20)
    monkeypatch.setattr(alarm, "now_nyc", lambda: now)
    event_day, _ = logical_day_bounds_nyc(unresolved.event.start)

    with patch("commutecompass.ha_client.call_service", return_value=True) as service, patch(
        "commutecompass.alarm.fetch_entity_state", return_value=None,
    ), patch("commutecompass.notify.TelegramNotifier.send", return_value=True) as telegram:
        # Tomorrow's stdout goes to the journal, not to the notification relay.
        tomorrow._publish_alarm_safe(cfg, {event_day.date(): [unresolved]}, now)
        service.assert_called_once()
        capsys.readouterr()
        if mode == "telegram":
            telegram.assert_called_once()
            assert r"cause\=location\_unresolved" in telegram.call_args.args[0]
        else:
            telegram.assert_not_called()

        # The alarm publisher's stdout is relayed. It must still be eligible
        # immediately, not merely once a claim made by tomorrow has timed out.
        now = now.replace(second=5)
        result, ok = alarm.publish(cfg, now=now, store=Store(cfg.paths.db_path))
        assert ok and result.source == "retained"
        connected = capsys.readouterr().out.splitlines()
        if mode == "stdout":
            assert connected.count(STDOUT_MSG_START) == connected.count(STDOUT_MSG_END) == 1
            assert any(r"cause\=location\_unresolved" in line for line in connected)
        else:
            assert STDOUT_MSG_START not in connected
            telegram.assert_called_once()

        now = now.replace(minute=5)
        assert alarm.publish(cfg, now=now, store=Store(cfg.paths.db_path))[1]
        assert STDOUT_MSG_START not in capsys.readouterr().out.splitlines()
        assert telegram.call_count == (1 if mode == "telegram" else 0)
        assert service.call_count == 3


@pytest.mark.parametrize("manual_snoozes", [None, 3], ids=["ordinary", "selected-manual"])
def test_alarm_publish_keeps_summaries_off_notification_stdout(
    tmp_path: Path, calendar: None, monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str], manual_snoozes: int | None,
) -> None:
    cfg = _config(tmp_path, window={"enabled": True})
    cfg.notify.mode = "stdout"
    monkeypatch.setattr(cli, "_load_config", lambda _path: cfg)
    monkeypatch.setattr(alarm, "now_nyc", lambda: _nyc(2026, 10, 14, 20))
    if manual_snoozes is not None:
        save_manual(cfg, ManualWake(_nyc(2026, 10, 15, 9), manual_snoozes=manual_snoozes))

    with patch("commutecompass.ha_client.call_service", return_value=True), patch(
        "commutecompass.alarm.fetch_entity_state", return_value=None,
    ):
        cli.cli.main(["alarm", "publish"], standalone_mode=False)

    captured = capsys.readouterr()
    assert any(line.startswith("Wake:") for line in captured.err.splitlines())
    assert ("Selected manual:" in captured.err) == (manual_snoozes is not None)
    # The bridge rejects any line outside a notification frame.
    lines = captured.out.splitlines()
    assert len(lines) == 3
    assert (lines[0], lines[-1]) == (STDOUT_MSG_START, STDOUT_MSG_END)
    assert lines[1].startswith("Alarm warning:")
    assert r"cause\=location\_unresolved" in lines[1]


def test_poll_defers_in_quiet_hours_and_delivers_observed_question_once(
    tmp_path: Path, calendar: None,
) -> None:
    cfg = _config(tmp_path)
    cfg.scheduling.quiet_hours_start = time(22)
    cfg.scheduling.quiet_hours_end = time(7)
    store = Store(cfg.paths.db_path)
    notifier = Mock()
    notifier.send.return_value = True

    def publish_at(now: datetime) -> None:
        with patch("commutecompass.alarm.now_nyc", return_value=now):
            _, ok = alarm.publish(cfg, now=now, store=Store(store.db_path))
        assert ok

    def poll_at(now: datetime) -> None:
        poll.run(
            cfg, store=Store(store.db_path), notifier=notifier, now_fn=lambda: now,
            fetch_alerts_fn=lambda **kwargs: [], select_alerts_fn=lambda *args: [],
            ha_fetch_fn=lambda *args, **kwargs: None, ha_zones_fn=lambda *args, **kwargs: {},
        )

    with patch("commutecompass.ha_client.call_service", return_value=True), patch(
        "commutecompass.alarm.fetch_entity_state", return_value=None,
    ), patch("commutecompass.notify.build_notifier") as warning_notifier:
        warning_notifier.return_value.send.return_value = True
        discovered_at = _nyc(2026, 10, 15, 6, 59)
        publish_at(discovered_at)
        (question,) = clarification.questions(store, discovered_at)

        poll_at(discovered_at.replace(second=59))
        notifier.send.assert_not_called()
        # Just past quiet hours, too soon for a hidden claim to have expired.
        poll_at(_nyc(2026, 10, 15, 7).replace(second=1))
        notifier.send.assert_called_once()
        body = notifier.send.call_args.args[0]
        assert r"Where is Site review \(East\)?" in body
        assert "11:00 AM EDT · Work" in body
        assert f"Reply {question.code} remote or {question.code} at" in body
        assert "private-location-canary" not in body

        # A fresh real observation and a new poll well after the lease must not resend.
        refreshed_at = _nyc(2026, 10, 15, 7, 5)
        publish_at(refreshed_at)
        poll_at(_nyc(2026, 10, 15, 7, 6))
        notifier.send.assert_called_once()
        (still_answerable,) = clarification.questions(store, refreshed_at)
        assert still_answerable.code == question.code


@pytest.mark.parametrize("job", ["alarm", "tomorrow"])
def test_dry_run_does_not_register_a_location_question_in_live_state(
    tmp_path: Path, unresolved: Plan, calendar: None, monkeypatch: pytest.MonkeyPatch,
    job: Literal["alarm", "tomorrow"],
) -> None:
    cfg = _config(tmp_path)
    store = Store(cfg.paths.db_path)
    store.init_schema()
    now = _nyc(2026, 10, 14, 20)
    monkeypatch.setattr(alarm, "now_nyc", lambda: now)
    monkeypatch.setattr(tomorrow, "now_nyc", lambda: now)

    # Unlike an empty or healthy preview snapshot, this calendar result could
    # produce a live question if dry-run accidentally enables discovery.
    with patch("commutecompass.ha_client.call_service", return_value=True) as publish_service, patch(
        "commutecompass.alarm.fetch_entity_state", return_value=None,
    ), patch("commutecompass.jobs.tomorrow.push_tomorrow_alarm") as tomorrow_service, patch(
        "commutecompass.notify.build_notifier",
    ) as notifier:
        notifier.return_value.send.return_value = True
        if job == "alarm":
            result, ok = alarm.publish(cfg, now=now, dry_run=True)
            assert not ok and result.warning and "location_unresolved" in result.warning
        else:
            assert tomorrow.run(cfg, dry_run=True) is None

        assert clarification.questions(store, now) == []
        publish_service.assert_not_called()
        tomorrow_service.assert_not_called()
        notifier.assert_not_called()

        # The same snapshot on a real run is eligible for discovery.
        if job == "alarm":
            assert alarm.publish(cfg, now=now)[1]
        else:
            tomorrow.run(cfg)

    (question,) = clarification.questions(store, now)
    assert question.event.id == unresolved.event.id
