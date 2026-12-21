"""Exercise the wake briefing hook through the real alarm daemon, without HA or audio."""

from __future__ import annotations

import json
import subprocess
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest
import test_alarm_daemon as alarm_fakes
import test_alarm_window as window_fixtures

from commutecompass import alarm_daemon
from commutecompass.alarm_daemon import (
    AlarmCache,
    AlarmDaemon,
    AudioPlayer,
    Inputs,
    Mode,
    PipeWirePlayer,
)

HOOK = "/fake/wake-dismissed"


@pytest.fixture
def wake_hook(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Mock:
    # Run the hook at dispatch time: moving dispatch ahead of restoration
    # cannot pass because a worker happened to be scheduled late. No real exec.
    def inline_worker(*, target: Callable[[], None], **_: object) -> Mock:
        return Mock(start=target, join=lambda: None)

    hook = Mock(return_value=subprocess.CompletedProcess([HOOK], 0))
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setattr(alarm_daemon, "Thread", inline_worker)
    monkeypatch.setattr(subprocess, "run", hook)
    return hook


def make_daemon(
    tmp_path: Path, player: AudioPlayer, feed: list[Inputs], clock: list[datetime], done: Mock,
) -> AlarmDaemon:
    return AlarmDaemon(
        reader=lambda: feed[0], player=player, cache=AlarmCache(tmp_path / "alarm.json"),
        settings=window_fixtures.W, clock=lambda: clock[0], publish_window_done=done,
        wake_dismissed_command=HOOK,
    )


def assert_mode(daemon: AlarmDaemon, expected: Mode) -> None:
    # Each poll may replace state; check the current mode without narrowing later reads.
    assert daemon.state.mode == expected


def make_player(
    tmp_path: Path, proc: alarm_fakes._Proc, sink: dict[str, str], *,
    failed_restore: str | None = None,
) -> PipeWirePlayer:
    saved_sink = sink.copy()

    def run_audio(args: list[str]) -> subprocess.CompletedProcess[str]:
        out = ""
        if args == ["pw-dump"]:
            out = json.dumps([{"id": 52, "info": {"props": {
                "media.class": "Audio/Sink", "node.name": "analog",
            }}}])
        elif args[1:3] == ["get-volume", "52"]:
            out = f"Volume: {sink['volume']}" + (" [MUTED]" if sink["mute"] == "1" else "")
        elif args[1] in ("set-volume", "set-mute"):
            setting, value = args[1].removeprefix("set-"), args[-1]
            if setting == failed_restore and value == saved_sink[setting]:
                return subprocess.CompletedProcess(args, 1, stdout="", stderr="restore failed")
            sink[setting] = value
        else:
            pytest.fail(f"unexpected audio command: {args!r}")
        return subprocess.CompletedProcess(args, 0, stdout=out, stderr="")

    return PipeWirePlayer(
        "analog", tmp_path / "alarm.wav", run=run_audio, popen=Mock(return_value=proc),
        monotonic=lambda: 0.0, wait=lambda _stop, _delay: True,
    )


def test_final_desktop_dismissal_dispatches_after_restore_once_even_on_ha_retry(
    tmp_path: Path, wake_hook: Mock,
) -> None:
    proc = alarm_fakes._Proc()
    sink = {"volume": "0.42", "mute": "1"}

    def dispatch(args: list[str], **_: Any) -> subprocess.CompletedProcess[bytes]:
        assert args == [HOOK]  # No alarm data or event title in the dispatch arguments.
        assert proc.terminated
        assert sink == {"volume": "0.42", "mute": "1"}
        return subprocess.CompletedProcess(args, 0)

    wake_hook.side_effect = dispatch
    player = make_player(tmp_path, proc, sink)
    feed, clock = [window_fixtures.win()], [window_fixtures.WAKE]
    done = Mock(side_effect=[False, True])
    daemon = make_daemon(tmp_path, player, feed, clock, done)
    daemon.run_once()
    assert_mode(daemon, "ringing")
    assert sink["mute"] == "0" and sink["volume"] != "0.42"
    wake_hook.assert_not_called()

    clock[0] = window_fixtures.DEADLINE
    daemon.run_once()
    assert daemon.state.phase == "final"
    clock[0] = window_fixtures.m(1)
    feed[0] = window_fixtures.win(stop_pressed_at=clock[0])
    daemon.run_once()
    assert_mode(daemon, "ringing")
    wake_hook.assert_not_called()

    dismissed_at = window_fixtures.m(2)
    clock[0] = dismissed_at
    daemon.activity()
    daemon.run_once()
    assert_mode(daemon, "idle")
    wake_hook.assert_called_once()
    done.assert_called_once_with(dismissed_at)

    # A daemon restart can retry an HA completion, but not the local briefing.
    restarted = make_daemon(tmp_path, alarm_fakes.FakePlayer(), feed, clock, done)
    for minute in (3, 4):
        clock[0] = window_fixtures.m(minute)
        restarted.run_once()
    assert restarted.state.mode == "idle"
    assert done.call_args_list == [call(dismissed_at), call(dismissed_at)]
    wake_hook.assert_called_once()


@pytest.mark.parametrize("fault", ["volume", "mute", "terminate"])
def test_dismissal_completes_without_briefing_when_audio_cleanup_fails(
    tmp_path: Path, wake_hook: Mock, monkeypatch: pytest.MonkeyPatch, fault: str,
) -> None:
    proc = alarm_fakes._Proc()
    terminate = Mock(side_effect=OSError("cannot terminate alarm playback"))
    if fault == "terminate":
        monkeypatch.setattr(proc, "terminate", terminate)
        monkeypatch.setattr(proc, "kill", Mock(side_effect=OSError("cannot kill alarm playback")))

    saved_sink = {"volume": "0.42", "mute": "1"}
    sink = saved_sink.copy()
    player = make_player(tmp_path, proc, sink, failed_restore=None if fault == "terminate" else fault)
    feed, clock = [window_fixtures.win()], [window_fixtures.WAKE]
    done = Mock(return_value=True)
    daemon = make_daemon(tmp_path, player, feed, clock, done)
    daemon.run_once()
    assert_mode(daemon, "ringing")
    assert sink["mute"] == "0" and sink["volume"] != saved_sink["volume"]

    clock[0] = window_fixtures.m(-36)
    daemon.activity()
    daemon.run_once()
    if fault == "terminate":
        terminate.assert_called()
        assert proc.poll() is None
    else:
        assert proc.terminated
        assert sink[fault] != saved_sink[fault]

    assert_mode(daemon, "idle")
    assert daemon.cache.load().mode == "idle"
    done.assert_called_once_with(clock[0])
    wake_hook.assert_not_called()


def test_desktop_dismissal_while_snoozed_does_not_speak_after_failed_stop(
    tmp_path: Path, wake_hook: Mock,
) -> None:
    proc = alarm_fakes._Proc()
    sink = {"volume": "0.42", "mute": "1"}
    player = make_player(tmp_path, proc, sink, failed_restore="volume")
    feed, clock = [window_fixtures.win()], [window_fixtures.WAKE]
    done = Mock(return_value=True)
    daemon = make_daemon(tmp_path, player, feed, clock, done)
    daemon.run_once()
    assert_mode(daemon, "ringing")

    clock[0] = window_fixtures.m(-36)
    feed[0] = window_fixtures.win(snooze_pressed_at=clock[0])
    daemon.run_once()
    assert_mode(daemon, "snoozed")
    assert proc.terminated and sink["volume"] != "0.42"
    wake_hook.assert_not_called()
    done.assert_not_called()

    # Dismiss before the next ring: snoozed mode alone is not proof of cleanup.
    clock[0] = window_fixtures.m(-35)
    daemon.activity()
    daemon.run_once()
    assert_mode(daemon, "idle")
    assert daemon.cache.load().mode == "idle"
    done.assert_called_once_with(clock[0])
    wake_hook.assert_not_called()


@pytest.mark.parametrize("control", ["snooze_pressed_at", "stop_pressed_at"])
def test_ha_buttons_do_not_dispatch_briefing_during_wake_window(
    tmp_path: Path, wake_hook: Mock, control: str,
) -> None:
    player = alarm_fakes.FakePlayer()
    feed, clock = [window_fixtures.win()], [window_fixtures.WAKE]
    done = Mock(return_value=True)
    daemon = make_daemon(tmp_path, player, feed, clock, done)
    daemon.run_once()
    assert_mode(daemon, "ringing")
    clock[0] = window_fixtures.m(-36)
    feed[0] = window_fixtures.win(**{control: clock[0]})
    daemon.run_once()
    assert_mode(daemon, "snoozed")
    assert player.events == ["start", "stop"]
    wake_hook.assert_not_called()
    done.assert_not_called()


def test_desktop_dismissal_of_nap_does_not_dispatch_briefing(
    tmp_path: Path, wake_hook: Mock,
) -> None:
    nap = Inputs(ha_ok=True, nap_at=window_fixtures.WAKE, nap_known=True)
    player = alarm_fakes.FakePlayer()
    clock = [window_fixtures.WAKE]
    done = Mock(return_value=True)
    daemon = make_daemon(tmp_path, player, [nap], clock, done)
    daemon.run_once()
    assert (daemon.state.mode, daemon.state.active_kind) == ("ringing", "nap")
    clock[0] = window_fixtures.m(-36)
    daemon.activity()
    daemon.run_once()
    assert_mode(daemon, "idle")
    assert player.events == ["start", "stop"]
    wake_hook.assert_not_called()
    done.assert_not_called()


def test_hook_timeout_does_not_block_wake_completion_or_retry_speech(
    tmp_path: Path, wake_hook: Mock,
) -> None:
    wake_hook.side_effect = subprocess.TimeoutExpired([HOOK], 2)
    player = alarm_fakes.FakePlayer()
    clock = [window_fixtures.WAKE]
    done = Mock(return_value=True)
    daemon = make_daemon(tmp_path, player, [window_fixtures.win()], clock, done)
    daemon.run_once()
    assert_mode(daemon, "ringing")
    clock[0] = window_fixtures.m(-36)
    daemon.activity()
    daemon.run_once()
    assert daemon.cache.load().mode == "idle"
    assert player.events == ["start", "stop"]
    done.assert_called_once_with(clock[0])
    clock[0] = window_fixtures.m(-35)
    daemon.run_once()
    wake_hook.assert_called_once()
