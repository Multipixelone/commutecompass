"""Destination candidates at the daemon/paired-ledger boundary, without real HA or audio."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest
from test_alarm_daemon import FakePlayer
from test_alarm_travel import AWAY, HOME, _unreadable
from test_alarm_window import WAKE, D, m, win
from test_wake_delivery import PHONE, REJECTED, Rig, action, session

from commutecompass.alarm import WakeResult
from commutecompass.alarm_contract import format_utc
from commutecompass.alarm_daemon import Inputs
from commutecompass.travel import TravelState


class AwayRig(Rig):
    def __init__(self, path: Path) -> None:
        self.travel = AWAY
        self.plans = {AWAY.generation: WakeResult(
            WAKE, D.date(), source="fallback", deadline_at=D, deadline_source="fallback",
        )}
        self.players: list[FakePlayer] = []
        self.ack = Mock(return_value=True)
        self.status = Mock(return_value=True)
        super().__init__(path)
        # A real, distinct HA home schedule must never supply the paired wake abroad.
        self.inputs = win(m(10), m(-27), enabled=True, wake_source="calendar")

    def restart(self) -> None:
        super().restart()
        self.players.append(self.player)
        self.daemon.read_travel_state = lambda: self.travel
        self.daemon.load_destination = lambda travel: self.plans.get(travel.generation)
        self.daemon.publish_handled = self.daemon.publish_window_done = self.ack
        self.daemon.publish_status = self.status

    def assert_silent(self) -> None:
        assert all(player.events == [] for player in self.players)
        self.ack.assert_not_called()
        # These HA inputs drive lighting and home fallback, not phone registration.
        self.status.assert_called()
        for call in self.status.call_args_list:
            payload = call.args[0]
            attrs = payload["attributes"]
            assert payload["state"] == "idle" and attrs["travel_mode"] == "away"
            assert attrs["session"] is attrs["ring"] is attrs["ended"]["wake"] is None
            assert not attrs["audio_failed"]


@pytest.fixture
def away(tmp_path: Path) -> AwayRig:
    return AwayRig(tmp_path / "alarm.json")


def test_destination_window_registration_snooze_and_recovery(away: AwayRig) -> None:
    doc = away.tick(m(-38))
    pending = session(doc, "pending")
    assert pending["source"] == "fallback" and pending["phase"] == "first"
    assert pending["ring_at"] == format_utc(WAKE) and pending["final_at"] == format_utc(D)
    status, reply = away.post({
        "version": 1, "revision": doc["revision"], "session_id": pending["session_id"],
        "verified_at": format_utc(away.now), "targets": [
            {"ring_id": pending["ring_id"], "at": format_utc(WAKE)},
            {"ring_id": pending["final_ring_id"], "at": format_utc(D)},
        ],
    })
    assert status == 200 and reply["confirmed"] is True
    away.restart()
    active = away.tick(WAKE)
    assert session(active) == {**pending, "status": "active"}
    assert active["revision"] > doc["revision"]
    tap = action(active, WAKE)
    status, reply = away.post(tap)
    assert status == 200
    snoozed = session(reply["state"])
    assert snoozed["ring_id"] == pending["next_ring_id"]
    assert snoozed["phase"] == "snooze" and snoozed["ring_at"] == format_utc(m(-30.5))
    away.restart()
    assert session(away.tick(WAKE + timedelta(seconds=1))) == snoozed
    assert away.post(tap) == (200, reply)
    assert away.post(dict(tap, request_id="late")) == REJECTED
    assert session(away.tick(m(-30.5))) == snoozed
    away.daemon.activity()
    assert session(away.tick(m(-30))) == snoozed
    # Desktop max_ring has elapsed, but the silent session still owns its final.
    assert session(away.tick(m(-10))) == snoozed
    final = session(away.tick(D))
    assert final["phase"] == "final" and final["ring_id"] == pending["final_ring_id"]
    away.assert_silent()


def test_destination_manual_budget_reaches_phone_only(away: AwayRig) -> None:
    away.plans[AWAY.generation] = WakeResult(
        m(-20), D.date(), source="manual", deadline_at=D, deadline_source="manual",
        manual_deadline_at=D, manual_snoozes=2,
    )
    active = away.tick(m(-20))
    first = session(active)
    assert first["source"] == "manual" and first["remaining"] == 2
    assert first["final_at"] == format_utc(D)
    status, reply = away.post(action(active, m(-20)))
    assert status == 200
    snoozed = session(reply["state"])
    assert snoozed["remaining"] == 1 and snoozed["ring_at"] == format_utc(m(-10))
    away.assert_silent()


def test_calendar_single_final_requires_confirmation_and_stays_completed(away: AwayRig) -> None:
    away.plans[AWAY.generation] = WakeResult(D, D.date(), next_event="Private appointment")
    doc = away.tick(m(-1))
    pending = session(doc, "pending")
    assert pending["source"] == "calendar" and pending["phase"] == "final"
    assert pending["ring_at"] == pending["final_at"] == format_utc(D)
    assert pending["next_ring_id"] is None
    assert "Private appointment" not in json.dumps(doc) and "Europe/London" not in json.dumps(doc)
    active = away.tick(D)
    assert session(active) == {**pending, "status": "active"}
    stop = action(active, D, dismiss=True)
    assert away.post(action(active, D)) == REJECTED
    assert away.post(dict(stop, confirmed=False)) == REJECTED
    assert away.post(dict(stop, ring_id="other")) == REJECTED
    status, reply = away.post(stop)
    assert status == 200
    marker = {"session_id": pending["session_id"], "status": "completed"}
    assert reply["state"]["sessions"] == [marker]
    away.restart()
    assert away.tick(D + timedelta(seconds=1))["sessions"] == [marker]
    assert away.post(stop) == (200, reply)
    away.assert_silent()


@pytest.mark.parametrize("pending, skip", [(True, False), (False, False), (False, True)])
def test_destination_cancellation_survives_restart(away: AwayRig, pending: bool, skip: bool) -> None:
    doc = away.tick(m(-38) if pending else WAKE)
    live = session(doc, "pending" if pending else "active")
    cancel = win(enabled=skip, skipped_at=WAKE if skip else None)
    ended = away.tick(away.now + timedelta(seconds=1), cancel)
    marker = {"session_id": live["session_id"], "status": "withdrawn"}
    assert ended["revision"] > doc["revision"] and ended["sessions"] == [marker]
    away.restart()
    assert away.tick(WAKE + timedelta(seconds=2), Inputs(ha_ok=False))["sessions"] == [marker]
    if not pending:
        assert away.post(action(doc, WAKE)) == REJECTED
    away.assert_silent()


def test_disabled_master_blocks_new_destination_until_explicit_enable(away: AwayRig) -> None:
    assert not away.tick(m(-39), win(enabled=False))["sessions"]
    away.restart()
    assert not away.tick(m(-38), Inputs(ha_ok=False))["sessions"]
    assert not away.tick(m(-37.5), win(enabled=None))["sessions"]
    assert session(away.tick(WAKE, win(enabled=True)))["source"] == "fallback"
    away.assert_silent()


def test_phone_snooze_does_not_stop_a_concurrent_local_nap(away: AwayRig) -> None:
    nap = Inputs(ha_ok=True, enabled=True, next_alarm=WAKE, kind="nap", nap_at=WAKE, nap_known=True)
    active = away.tick(WAKE, nap)
    assert away.player.events == ["start"] and away.daemon.state.active_kind == "nap"
    assert away.post(action(active, WAKE))[0] == 200
    assert session(away.tick(WAKE + timedelta(seconds=1)))["phase"] == "snooze"
    assert away.daemon.state.mode == "ringing" and away.daemon.state.active_kind == "nap"
    assert away.player.events == ["start"]


def test_unreadable_destination_neither_arms_nor_withdraws(away: AwayRig) -> None:
    active = away.tick(WAKE)
    away.daemon.read_travel_state = _unreadable
    away.daemon.run_once()
    status, doc = away.daemon.handle_wake("/v1/wake", PHONE)
    if status == 200:
        assert doc["coverage"] == "unknown" and doc["sessions"] == []
    else:
        assert status == 503
    assert away.post(action(active, WAKE))[0] in (409, 503)
    away.restart()
    assert session(away.tick(WAKE + timedelta(seconds=2))) == session(active)
    assert all(player.events == [] for player in away.players)
    away.ack.assert_not_called()


def test_generation_change_retires_even_same_instant_and_return_requires_rearm(away: AwayRig) -> None:
    doc = away.tick(m(-39))
    old = session(doc, "pending")
    away.travel = TravelState("Europe/Paris", "c" * 32, False)
    away.restart()
    withdrawn = away.tick(m(-38))
    assert withdrawn["sessions"] == [{"session_id": old["session_id"], "status": "withdrawn"}]
    assert withdrawn["revision"] > doc["revision"]
    away.plans[away.travel.generation] = away.plans[AWAY.generation]
    current = session(away.tick(m(-37.5)), "pending")
    assert current["session_id"] != old["session_id"]
    assert current["final_ring_id"] != old["final_ring_id"]
    active = away.tick(WAKE)
    assert session(active)["session_id"] == current["session_id"]
    away.assert_silent()
    away.travel = TravelState(None, HOME.generation, True)
    # A delayed command can arrive before the next scheduling tick.
    assert away.post(action(active, WAKE))[0] in (409, 503)
    away.restart()
    returning = away.tick(WAKE + timedelta(seconds=1))
    assert away.post(action(active, WAKE))[0] in (409, 503)
    assert {"session_id": current["session_id"], "status": "withdrawn"} in returning["sessions"]
    assert all(item["status"] == "withdrawn" for item in returning["sessions"])
    # The old HA target becomes due while rearm is still pending.
    assert all(s["status"] == "withdrawn" for s in away.tick(m(-27))["sessions"])
    assert away.player.events == []
    away.travel = HOME
    home = away.tick(m(-26), win(m(11), m(-26), enabled=True))
    assert session(home)["ring_at"] == format_utc(m(-26))
    assert away.player.events == ["start"]
