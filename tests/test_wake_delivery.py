"""Wake v1 at the alarm-loop boundary: synthetic HA, clock, audio and disk."""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import Mock

import pytest
from test_alarm_daemon import FakePlayer
from test_alarm_travel import _unreadable
from test_alarm_window import WAKE, D, W, m, win

from commutecompass import wake_delivery
from commutecompass.alarm_contract import format_utc
from commutecompass.alarm_daemon import AlarmCache, AlarmDaemon, Inputs, Settings, WindowSettings
from commutecompass.wake_delivery import Doc, Reply

PHONE = "inst-00000000000000000000000000000001"
OTHER = "inst-00000000000000000000000000000002"
REJECTED = (409, {"version": 1, "error": "rejected"})
UNKNOWN = (503, {"version": 1, "error": "unknown_outcome"})


class Rig:
    def __init__(self, path: Path, settings: Settings = W) -> None:
        self.path = path
        self.settings = settings
        self.now = m(-38)
        self.inputs = win()
        self.restart()

    def restart(self) -> None:
        self.player = FakePlayer()
        self.daemon = AlarmDaemon(
            reader=lambda: self.inputs, clock=lambda: self.now, player=self.player,
            cache=AlarmCache(self.path), settings=self.settings,
        )

    def pull(self) -> Doc:
        status, doc = self.daemon.handle_wake("/v1/wake", PHONE)
        assert status == 200 and doc["installation_id"] == PHONE
        return doc

    def tick(self, now: datetime, inputs: Inputs | None = None) -> Doc:
        self.now = now
        if inputs is not None:
            self.inputs = inputs
        self.daemon.run_once()
        return self.pull()

    def post(self, body: Doc, phone: str = PHONE, *, decide_at: datetime | None = None) -> Reply:
        path = "/v1/wake/registration" if "targets" in body else "/v1/wake/actions"
        with ThreadPoolExecutor(max_workers=1) as pool:
            result = pool.submit(self.daemon.handle_wake, path, phone, body)
            assert self.daemon.wake_ready.wait(timeout=2)
            if decide_at is not None:
                self.now = decide_at
            self.daemon.drain_wake_commands()
            return result.result(timeout=2)


@pytest.fixture
def rig(tmp_path: Path) -> Rig:
    return Rig(tmp_path / "alarm.json")


def session(doc: Doc, status: str = "active") -> Doc:
    sessions: list[Doc] = doc["sessions"]
    item, = [s for s in sessions if s["status"] == status]
    return item


def action(doc: Doc, tap: datetime, *, dismiss: bool = False) -> Doc:
    live = session(doc)
    return {
        "version": 1, "request_id": "stop" if dismiss else "tap", "revision": doc["revision"],
        "session_id": live["session_id"], "ring_id": live["ring_id"], "phase": live["phase"],
        "action": "dismiss_final" if dismiss else "snooze", "confirmed": dismiss,
        "tapped_at": format_utc(tap), "expires_at": format_utc(tap + timedelta(seconds=30)),
    }


def test_link_calendar_snooze_from_tap(tmp_path: Path) -> None:
    settings = Settings(window=WindowSettings(snooze=timedelta(seconds=600)))
    rig = Rig(tmp_path / "alarm.json", settings)
    pending = session(rig.tick(m(-38), win(wake_source="calendar")), "pending")
    assert pending["source"] == "calendar"
    assert pending["snooze_seconds"] == 600 and pending["remaining"] is None
    active = rig.tick(WAKE)
    status, reply = rig.post(action(active, WAKE), decide_at=WAKE + timedelta(seconds=7))
    assert status == 200
    snoozed = session(reply["state"])
    assert snoozed["ring_at"] == "2026-10-15T11:33:00Z"
    assert snoozed["ring_id"] == pending["next_ring_id"]
    assert snoozed["remaining"] is None and snoozed["snooze_seconds"] == 600
    assert rig.daemon.state.snooze_until == m(-27)


@pytest.mark.parametrize("source", ["calendar", "fallback", "manual"])
def test_pending_identity_survives_restart_and_ha_rollover(rig: Rig, source: str) -> None:
    doc = rig.tick(m(-38), win(wake_source=source))
    pending = session(doc, "pending")
    assert pending["source"] == source and pending["phase"] == "first"
    assert pending["remaining"] is None and pending["snooze_seconds"] == 390
    assert pending["ring_at"] == format_utc(WAKE) and pending["final_at"] == format_utc(D)
    ids = {pending[k] for k in ("ring_id", "next_ring_id", "final_ring_id")}
    assert len(ids) == 3 and None not in ids
    rig.restart()
    restored = rig.tick(m(-37.5), Inputs(ha_ok=False))
    assert restored["revision"] == doc["revision"] and session(restored, "pending") == pending
    rig.now = WAKE
    # A read at the boundary cannot promote a pending session by itself.
    assert rig.daemon.handle_wake("/v1/wake", PHONE)[0] == 503
    active = rig.tick(WAKE, win(m(1440), m(1403), wake_source="calendar"))
    assert active["revision"] > doc["revision"]
    assert session(active) == {**pending, "status": "active"}
    tomorrow = session(active, "pending")
    assert tomorrow["session_id"] != pending["session_id"]
    assert ids.isdisjoint(tomorrow[k] for k in ("ring_id", "next_ring_id", "final_ring_id"))


def test_manual_budget_and_exact_duplicate_survive_restart(rig: Rig) -> None:
    doc = rig.tick(m(-20), win(wake=m(-20), manual_snoozes=2))
    first = session(doc)
    assert first["source"] == "manual" and first["remaining"] == 2
    body = action(doc, rig.now)
    status, reply = rig.post(body, decide_at=rig.now + timedelta(seconds=4))
    assert status == 200 and reply["outcome"] == "accepted"
    for key in ("request_id", "revision", "session_id", "ring_id", "phase", "action"):
        assert reply[key] == body[key]
    assert reply["state"]["revision"] > doc["revision"]
    snooze = session(reply["state"])
    assert snooze["phase"] == "snooze" and snooze["remaining"] == 1
    assert snooze["ring_at"] == format_utc(m(-10)) and snooze["snooze_seconds"] == 600
    assert snooze["ring_id"] == first["next_ring_id"]
    assert snooze["final_ring_id"] == first["final_ring_id"]
    assert rig.player.events == ["start", "stop"]
    rig.restart()
    assert session(rig.tick(rig.now + timedelta(seconds=1))) == snooze
    assert rig.post(body) == (200, reply)
    assert rig.post(body, OTHER) == REJECTED
    assert rig.post(dict(body, tapped_at=format_utc(rig.now))) == REJECTED
    assert rig.daemon.state.snoozes == 1 and rig.player.events == []
    ringing = rig.tick(m(-10))
    assert session(ringing) == snooze
    second = action(ringing, rig.now)
    assert rig.post(second) == REJECTED  # A real new ring, but a reused request ID.
    status, reply = rig.post(dict(second, request_id="tap2"))
    assert status == 200
    final = session(reply["state"])
    assert final["phase"] == "final" and final["ring_id"] == first["final_ring_id"]
    assert final["ring_at"] == format_utc(D)
    assert final["remaining"] == 0 and final["next_ring_id"] is None
    assert session(rig.tick(D)) == final and rig.daemon.state.mode == "ringing"


def test_final_wins_even_before_next_poll(rig: Rig) -> None:
    now = D - timedelta(seconds=1)
    doc = rig.tick(now, win(wake=m(-10), manual_snoozes=1))
    assert session(doc)["phase"] == "first"
    assert rig.post(action(doc, now), decide_at=D) == REJECTED
    assert rig.player.events == ["start"]
    final = session(rig.tick(D))
    assert final["phase"] == "final" and final["ring_id"] == session(doc)["final_ring_id"]
    assert rig.daemon.state.mode == "ringing"


def test_confirmed_final_only_completes_its_own_session(rig: Rig) -> None:
    pending = session(rig.tick(m(-1), win(wake=D, manual_snoozes=0)), "pending")
    assert pending["phase"] == "final" and pending["ring_id"] == pending["final_ring_id"]
    doc = rig.tick(D, win(m(1440), m(1403)))
    assert session(doc) == {**pending, "status": "active"}
    tomorrow = session(doc, "pending")
    body = action(doc, D, dismiss=True)
    for mismatch in (
        {"confirmed": False}, {"ring_id": tomorrow["ring_id"]},
        {"session_id": tomorrow["session_id"]}, {"phase": "first"},
        {"revision": doc["revision"] - 1},
    ):
        assert rig.post({**body, **mismatch}) == REJECTED
    assert rig.post(action(doc, D)) == REJECTED
    assert rig.player.events == ["start"]
    status, reply = rig.post(body)
    assert status == 200 and reply["state"]["revision"] > doc["revision"]
    marker = {"session_id": pending["session_id"], "status": "completed"}
    assert session(reply["state"], "completed") == marker
    assert session(reply["state"], "pending") == tomorrow
    assert rig.daemon.state.enabled and rig.daemon.state.mode == "idle"
    assert rig.player.events == ["start", "stop"]
    rig.restart()
    restored = rig.tick(D + timedelta(seconds=1))
    assert session(restored, "completed") == marker
    assert session(restored, "pending") == tomorrow
    assert rig.post(body) == (200, reply) and rig.player.events == []


def test_desktop_stop_advances_phone_and_activity_completes(rig: Rig) -> None:
    first = rig.tick(WAKE)
    stopped = rig.tick(m(-36), win(stop_pressed_at=m(-36)))
    snooze = session(stopped)
    assert snooze["phase"] == "snooze" and snooze["ring_at"] == format_utc(m(-29.5))
    assert snooze["ring_id"] == session(first)["next_ring_id"]
    assert snooze["final_ring_id"] == session(first)["final_ring_id"]
    rig.daemon.activity()
    ended = rig.tick(m(-35))
    assert ended["sessions"] == [{"session_id": snooze["session_id"], "status": "completed"}]


@pytest.mark.parametrize("cancel", [win(skipped_at=WAKE), win(enabled=False), win(wake=None)])
def test_only_explicit_cancellation_withdraws(rig: Rig, cancel: Inputs) -> None:
    first = session(rig.tick(WAKE))
    assert session(rig.tick(m(-36), Inputs(ha_ok=False))) == first
    ended = rig.tick(m(-35), cancel)
    marker = {"session_id": first["session_id"], "status": "withdrawn"}
    assert ended["sessions"] == [marker]
    rig.restart()
    assert rig.tick(m(-34), Inputs(ha_ok=False))["sessions"] == [marker]


def test_registration_order_conflict_and_recovery(rig: Rig) -> None:
    doc = rig.tick(m(-38))
    pending = session(doc, "pending")
    targets = [
        {"ring_id": pending["final_ring_id"], "at": format_utc(D)},
        {"ring_id": pending["ring_id"], "at": format_utc(WAKE)},
    ]
    full = {
        "version": 1, "revision": doc["revision"], "session_id": pending["session_id"],
        "verified_at": format_utc(rig.now), "targets": targets,
    }
    status, reply = rig.post(full)
    assert status == 200 and reply["confirmed"] is True
    assert sorted(reply["required"], key=lambda t: t["at"]) == targets[::-1]
    assert rig.post(dict(full, targets=targets[::-1])) == (200, reply)
    partial = dict(full, targets=targets[:1])
    assert rig.post(partial) == REJECTED
    rig.restart()
    rig.tick(rig.now + timedelta(seconds=1))
    assert rig.post(full) == rig.post(partial) == REJECTED
    assert rig.post(full, OTHER)[1]["confirmed"] is True
    newer = dict(full, verified_at=format_utc(rig.now))
    assert rig.post(newer)[1]["confirmed"] is True
    rig.now += timedelta(seconds=1)
    assert rig.post(dict(partial, verified_at=format_utc(rig.now)))[1]["confirmed"] is False
    assert rig.post(newer) == REJECTED
    assert rig.pull()["revision"] == doc["revision"]
    rig.tick(WAKE)
    assert rig.post(dict(full, verified_at=format_utc(WAKE), targets=targets[:1])) == REJECTED


def test_expired_snapshot_and_queued_command_cannot_silence(rig: Rig) -> None:
    doc = rig.tick(WAKE)
    body = action(doc, WAKE)
    assert rig.post(body, decide_at=WAKE + timedelta(seconds=30)) == REJECTED
    rig.now = WAKE + timedelta(minutes=3)
    assert rig.daemon.handle_wake("/v1/wake", PHONE)[0] == 503
    assert rig.post(action(doc, rig.now)) == UNKNOWN
    assert rig.player.events == ["start"] and rig.daemon.state.mode == "ringing"


def test_failed_commit_never_acknowledges_or_stops_audio(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = rig.tick(WAKE)
    monkeypatch.setattr(rig.daemon.cache, "save_strict", Mock(side_effect=OSError("disk full")))
    assert rig.post(action(doc, WAKE)) == UNKNOWN
    assert rig.player.events == ["start"] and rig.daemon.state.mode == "ringing"
    assert rig.pull() == doc
    rig.restart()
    assert session(rig.tick(WAKE + timedelta(seconds=1))) == session(doc)
    assert rig.player.events == ["start"]


def test_directory_fsync_failure_after_replace_keeps_ringing(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = rig.tick(WAKE)
    original = rig.path.stat()
    directory = rig.path.parent.stat()
    fsync = os.fsync
    failed = False

    def fail_after_replace(fd: int) -> None:
        nonlocal failed
        if os.path.samestat(os.fstat(fd), directory) and not os.path.samestat(rig.path.stat(), original):
            failed = True
            raise OSError("directory sync failed")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_after_replace)
    assert rig.post(action(doc, WAKE)) == UNKNOWN
    assert failed
    assert rig.player.events == ["start"] and rig.daemon.state.mode == "ringing"


def test_unreadable_travel_is_not_a_withdrawal(rig: Rig) -> None:
    pending = session(rig.tick(m(-39)), "pending")
    home = rig.daemon.read_travel_state
    rig.daemon.read_travel_state = _unreadable
    uncertain = rig.tick(m(-38))
    assert uncertain["coverage"] == "unknown" and uncertain["sessions"] == []
    rig.daemon.read_travel_state = home
    assert session(rig.tick(m(-37.5)), "pending") == pending


def test_abandoned_socket_command_never_runs_later(
    rig: Rig, monkeypatch: pytest.MonkeyPatch,
) -> None:
    body = action(rig.tick(WAKE), WAKE)
    # Advance only transport time: the tap itself would still be valid.
    with ThreadPoolExecutor(max_workers=1) as pool:
        reply = pool.submit(rig.daemon.handle_wake, "/v1/wake/actions", PHONE, body)
        assert rig.daemon.wake_ready.wait(timeout=2)
        late = monotonic() + 10
        monkeypatch.setattr(wake_delivery, "monotonic", lambda: late)
        rig.daemon.drain_wake_commands()
        assert reply.result(timeout=2) == UNKNOWN
    assert rig.daemon.state.mode == "ringing" and rig.player.events == ["start"]


@pytest.mark.parametrize("damage", ["deleted", "truncated", "missing-ledger"])
def test_established_cache_loss_blocks_delivery_not_desktop(rig: Rig, damage: str) -> None:
    body = action(rig.tick(WAKE), WAKE)
    if damage == "deleted":
        rig.path.unlink()
    elif damage == "truncated":
        rig.path.write_text('{"mode":')
    else:
        saved = json.loads(rig.path.read_text())
        del saved["wake_delivery"]
        rig.path.write_text(json.dumps(saved))

    # Even a successful desktop cache rewrite must not silently reset phone history.
    for _ in range(2):
        rig.restart()
        rig.now += timedelta(seconds=1)
        rig.daemon.run_once()
        assert rig.player.events == ["start"] and rig.daemon.state.mode == "ringing"
        assert rig.daemon.handle_wake("/v1/wake", PHONE)[0] == 503
        assert rig.post(body) == UNKNOWN
        assert rig.player.events == ["start"] and rig.daemon.state.mode == "ringing"


@pytest.mark.parametrize("final", [False, True], ids=["first", "final"])
def test_slow_ha_does_not_starve_current_ring_action(
    rig: Rig, monkeypatch: pytest.MonkeyPatch, final: bool,
) -> None:
    doc = rig.tick(D if final else WAKE)
    body = action(doc, rig.now, dismiss=final)
    entered, release = Event(), Event()

    def slow_read() -> Inputs:
        entered.set()
        release.wait(timeout=5)
        return rig.inputs

    monkeypatch.setattr("commutecompass.alarm_daemon.start_wake_socket", Mock())
    rig.daemon.reader = slow_read
    with ThreadPoolExecutor(max_workers=1) as pool:
        loop = pool.submit(rig.daemon.run_forever)
        try:
            assert entered.wait(timeout=2)
            # The real loop must serve the command within the socket waiter's
            # budget; manually draining here would hide head-of-line blocking.
            status, reply = rig.daemon.handle_wake("/v1/wake/actions", PHONE, body)
            assert status == 200 and reply["outcome"] == "accepted"
            assert rig.player.events == ["start", "stop"]
        finally:
            rig.daemon.request_stop()
            release.set()
            loop.result(timeout=3)
