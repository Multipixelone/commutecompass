"""Travel-mode wake suppression: publisher gate, daemon gate, and rearm contract.

Contract under test (synthetic data only):
* While traveling, or when travel state is unreadable, no wake is published and
  the daemon rings neither new HA wakes nor cached wakes, even with HA offline.
* Naps keep working while away, and a stale cached prep threshold must not cap
  a nap's snooze.
* Clearing travel leaves the ringer disarmed until a successful, fresh home
  publication; failed or dry-run publication, or a retained pre-travel wake,
  does not rearm.
* Cached wakes belong to the travel generation that observed them; a restart in
  a different generation must not ring them.
* Legacy rearm needs more than HTTP success: the authoritative UTC helpers
  (wake, window deadline, manual policy) must read back the fresh publication
  (docs/alarm-ha-contract.md). A stale, mismatched or unreadable helper keeps
  rearm pending (AlarmError or ``pushed=False``). Home legacy and v1 behavior
  is unchanged.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
from test_alarm import _commute_plan, _config, _FakeHA, _nyc, _plan, _provider
from test_alarm_daemon import T0, FakePlayer, S, _recorder, at

from commutecompass.alarm import AlarmError, AlarmTravelSuppressed, compute_wake, publish
from commutecompass.alarm_daemon import (
    AlarmCache,
    AlarmDaemon,
    DaemonState,
    Inputs,
    inputs_from_states,
)
from commutecompass.alarm_state import load_last_publish
from commutecompass.config import Config
from commutecompass.travel import TravelError, TravelState, clear_travel, read_travel, set_travel

GEN_A = "a" * 32
GEN_B = "b" * 32
HOME = TravelState(None, GEN_A, False)
AWAY = TravelState("Europe/London", GEN_B, False)
REARM = TravelState(None, GEN_B, True)


def _unreadable() -> TravelState:
    raise TravelError("synthetic unreadable travel state")


def _wake_inputs() -> Inputs:
    return Inputs(ha_ok=True, next_alarm=T0, kind="wake", enabled=True,
                  wake_at=T0, wake_known=True, nap_known=True)


def _daemon(tmp_path: Path, travel: Any, reader: Any, **kw: Any) -> AlarmDaemon:
    return AlarmDaemon(
        reader=reader, player=kw.pop("player", FakePlayer()),
        cache=kw.pop("cache", AlarmCache(tmp_path / "c.json")), settings=S,
        read_travel_state=travel, **kw,
    )


# ─────────── Publisher (alarm.publish) ────────────────────────────────────────


@pytest.mark.parametrize("dry_run", [False, True])
def test_publish_withheld_while_traveling(tmp_path: Path, dry_run: bool) -> None:
    # Defect: wakes keep publishing to HA (or dry-run computes) while away.
    cfg = _config(tmp_path)
    set_travel(cfg, "Europe/London")
    provider = _provider({date(2026, 10, 15): [_plan(_nyc(2026, 10, 15, 8))]})
    with patch("commutecompass.ha_client.call_service", return_value=True) as cs, \
            pytest.raises(AlarmTravelSuppressed):
        publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=provider, dry_run=dry_run)
    cs.assert_not_called()
    assert provider.calls == []  # Gate precedes wake computation.
    assert load_last_publish(cfg) is None


def test_publish_fails_closed_on_unreadable_travel_state(tmp_path: Path) -> None:
    # Defect: a corrupt travel file is treated as "home" and wakes publish.
    cfg = _config(tmp_path)
    (tmp_path / ".t.db.travel.json").write_text("{not json")
    with patch("commutecompass.ha_client.call_service", return_value=True) as cs, \
            pytest.raises(AlarmTravelSuppressed):
        publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=_provider({}))
    cs.assert_not_called()


@pytest.mark.parametrize("mode", ["ha_failure", "dry_run"])
def test_clear_stays_disarmed_until_successful_publication(tmp_path: Path, mode: str) -> None:
    # Defect: clearing travel (or an unsuccessful publish) rearms the ringer.
    cfg = _config(tmp_path)
    set_travel(cfg, "Europe/London")
    cleared = clear_travel(cfg)
    assert cleared.zone is None and cleared.rearm_pending
    provider = _provider({date(2026, 10, 15): [_plan(_nyc(2026, 10, 15, 8))]})
    with patch("commutecompass.ha_client.call_service", return_value=False):
        _, pushed = publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=provider,
                            dry_run=mode == "dry_run")
    assert not pushed
    assert read_travel(cfg) == cleared  # Still pending rearm, same generation.

    ha = _LegacyHA(cfg)  # Commits and reads back the matching UTC helpers.
    with patch("commutecompass.ha_client.call_service", side_effect=ha.call_service), \
            patch("commutecompass.alarm.fetch_entity_state", side_effect=ha.fetch):
        _, pushed = publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=provider)
    assert pushed
    after = read_travel(cfg)
    assert not after.rearm_pending and after.generation == cleared.generation
    stored = load_last_publish(cfg)
    assert stored is not None and stored["travel_generation"] == cleared.generation


def test_pretravel_wake_is_never_retained_after_return(tmp_path: Path) -> None:
    # Defect: a degraded home publication resurrects the pre-travel wake.
    cfg = _config(tmp_path)
    old_wake = _nyc(2026, 10, 15, 8)
    with patch("commutecompass.ha_client.call_service", return_value=True):
        publish(cfg, now=_nyc(2026, 10, 15, 5),
                plans_for_day=_provider({date(2026, 10, 15): [_plan(old_wake)]}))

    def broken(day: Any) -> list[Any]:
        raise AlarmError("synthetic calendar outage")

    # Control: without travel, a degraded computation retains the stored wake.
    control = compute_wake(cfg, _nyc(2026, 10, 15, 6), broken)
    assert control.source == "retained" and control.wake_at == old_wake

    set_travel(cfg, "Europe/London")
    cleared = clear_travel(cfg)
    # Neither "rearm pending" nor the new generation may adopt the old record.
    for generation in (None, cleared.generation):
        r = compute_wake(cfg, _nyc(2026, 10, 15, 6), broken, travel_generation=generation)
        assert r.source != "retained" and r.wake_at != old_wake
    ha = _LegacyHA(cfg)  # Commits and reads back the matching UTC helpers.
    with patch("commutecompass.ha_client.call_service", side_effect=ha.call_service), \
            patch("commutecompass.alarm.fetch_entity_state", side_effect=ha.fetch), \
            patch("commutecompass.notify.build_notifier"):
        result, pushed = publish(cfg, now=_nyc(2026, 10, 15, 6), plans_for_day=broken)
    assert pushed and result.source != "retained" and result.wake_at != old_wake
    assert ha.calls[-1]["wake_at"] != old_wake.isoformat()


# ─────────── Daemon ───────────────────────────────────────────────────────────


@pytest.mark.parametrize("travel", [lambda: AWAY, _unreadable, lambda: REARM],
                         ids=["away", "unreadable", "rearm-pending"])
@pytest.mark.parametrize("ha_up", [True, False], ids=["ha-up", "ha-offline"])
def test_daemon_suppresses_new_and_cached_wakes(tmp_path: Path, travel: Any, ha_up: bool) -> None:
    # Defect: the local cache (or a fresh HA wake) rings while away/unknown,
    # including when HA is down and only the cache is consulted.
    cache = AlarmCache(tmp_path / "c.json")
    cache.save(DaemonState(pending=T0, pending_kind="wake"))

    def reader() -> Inputs:
        if not ha_up:
            raise RuntimeError("HA unavailable")
        return _wake_inputs()

    player = FakePlayer()
    d = _daemon(tmp_path, travel, reader, cache=cache, player=player, clock=lambda: at(0.5))
    d.run_once()
    assert "start" not in player.events
    assert d.state.mode == "idle" and d.state.pending is None


def test_daemon_rings_only_after_rearm_completes(tmp_path: Path) -> None:
    # Defect: suppression is permanent, or lifts before the fresh publication.
    travel = [REARM]
    player = FakePlayer()
    clock = [at(-1)]
    d = _daemon(tmp_path, lambda: travel[0], _wake_inputs, player=player,
                clock=lambda: clock[0])
    clock[0] = at(0.2)
    d.run_once()
    assert "start" not in player.events
    travel[0] = replace(REARM, rearm_pending=False)  # Fresh home publication done.
    clock[0] = at(0.5)
    d.run_once()
    assert player.events == ["start"] and d.state.mode == "ringing"


def test_daemon_stops_active_wake_when_travel_starts(tmp_path: Path) -> None:
    # Defect: a wake already ringing keeps ringing after leaving home.
    travel = [HOME]
    player = FakePlayer()
    published: list[str] = []
    clock = [at(0)]
    d = _daemon(tmp_path, lambda: travel[0], _wake_inputs, player=player,
                clock=lambda: clock[0], publish_state=_recorder(published))
    d.run_once()
    first = d.state
    assert first.mode == "ringing"
    travel[0] = AWAY
    clock[0] = at(0.5)
    d.run_once()
    assert d.state.mode == "idle" and player.events[-1] == "stop"
    assert published[-1] == "idle"


@pytest.mark.parametrize("travel", [lambda: AWAY, _unreadable], ids=["away", "unreadable"])
def test_nap_rings_while_away_without_stale_prep_cap(tmp_path: Path, travel: Any) -> None:
    # Defect: travel suppression also kills naps, or a stale wake prep
    # threshold still caps the nap snooze.
    cache = AlarmCache(tmp_path / "c.json")
    cache.save(DaemonState(prep_threshold=at(4)))

    def nap(**kw: Any) -> Inputs:
        return Inputs(ha_ok=True, next_alarm=T0, kind="nap", enabled=True,
                      nap_at=T0, nap_known=True, wake_known=True,
                      prep_threshold=at(4), prep_known=True, **kw)

    feed = [nap()]
    clock = [at(0)]
    player = FakePlayer()
    d = _daemon(tmp_path, travel, lambda: feed[0], cache=cache, player=player,
                clock=lambda: clock[0])
    d.run_once()
    assert player.events == ["start"] and d.state.active_kind == "nap"
    feed[0] = nap(snooze_pressed_at=at(0.5))
    clock[0] = at(1)
    d.run_once()
    assert d.state.mode == "snoozed"
    assert d.state.snooze_until == at(1) + S.snooze  # Not capped at at(4).


@pytest.mark.parametrize("same_generation", [True, False])
def test_restart_in_new_generation_drops_cached_wake(
    tmp_path: Path, same_generation: bool,
) -> None:
    # Defect: a wake cached before travel rings after a restart back home.
    cache = AlarmCache(tmp_path / "c.json")
    cache.save(DaemonState(pending=T0, pending_kind="wake", travel_generation=GEN_A))
    home = HOME if same_generation else TravelState(None, GEN_B, False)

    def offline() -> Inputs:
        raise RuntimeError("HA unavailable")

    player = FakePlayer()
    d = _daemon(tmp_path, lambda: home, offline, cache=cache, player=player,
                clock=lambda: at(0.5))
    d.run_once()
    if same_generation:
        assert player.events == ["start"]  # Control: the cache is otherwise honored.
    else:
        assert "start" not in player.events and d.state.pending is None
        assert cache.load().travel_generation == GEN_B


# ─────────── Legacy rearm needs authoritative helper readback ──────────────────

ZERO = "1970-01-01T00:00:00+00:00"
PUBLISH_AT = _nyc(2026, 10, 15, 5)


def _utc(raw: str | datetime) -> str:
    instant = datetime.fromisoformat(raw) if isinstance(raw, str) else raw
    return instant.astimezone(UTC).isoformat()


def _policy(wake: datetime, deadline: datetime, snoozes: int) -> str:
    """Legacy manual-policy helper JSON for an exact UTC wake/deadline pair."""
    return json.dumps({
        "wake_at": _utc(wake).replace("+00:00", "Z"),
        "deadline_at": _utc(deadline).replace("+00:00", "Z"),
        "snoozes": snoozes,
    })


class _LegacyHA:
    """Legacy publish script that commits its payload into the UTC helpers.

    The helpers start with a pre-travel wake at T0. ``fault`` simulates a
    script that returns HTTP success without fully committing the publication.
    """

    def __init__(self, cfg: Config, fault: str | None = None) -> None:
        a = cfg.alarm
        self.wake, self.prep = a.wake_utc_entity, a.next_prep_utc_entity
        self.deadline, self.policy = a.window.deadline_utc_entity, a.window.manual_policy_entity
        # Pre-travel manual wake: T0 with a 3-snooze (30 min) final, all valid.
        old_deadline = T0 + timedelta(minutes=30)
        self.fault = fault
        self.helpers: dict[str, str] = {
            self.wake: _utc(T0), self.prep: _utc(T0), self.deadline: _utc(old_deadline),
            self.policy: _policy(T0, old_deadline, 3),
        }
        self.calls: list[dict[str, Any]] = []
        self.reads: list[str] = []

    def call_service(self, *args: Any, data: dict[str, Any] | None = None, **_: Any) -> bool:
        assert data is not None
        self.calls.append(data)
        if self.fault == "stale_wake":
            return True  # Success response, nothing committed.
        self.helpers[self.wake] = _utc(data["wake_at"])
        self.helpers[self.prep] = _utc(data["next_prep_at"]) if data["next_prep_at"] else ZERO
        if self.fault != "deadline_mismatch":
            dl = data.get("deadline_at", "")
            self.helpers[self.deadline] = _utc(dl) if dl else ZERO
        if self.fault != "policy_mismatch":
            count = data.get("manual_snoozes", "")
            self.helpers[self.policy] = "" if count == "" else _policy(
                datetime.fromisoformat(data["wake_at"]),
                datetime.fromisoformat(data["deadline_at"]), count)
        return True

    def fetch(self, base_url: str, token: str, entity_id: str, **_: Any) -> str | None:
        self.reads.append(entity_id)
        return None if self.fault == "unavailable" else self.helpers.get(entity_id)

    def states(self, cfg: Config) -> dict[str, dict[str, Any]]:
        """What the daemon's HAReader would observe from these helpers."""
        dump = {k: {"state": v} for k, v in self.helpers.items()}
        dump[cfg.alarm.nap_utc_entity] = {"state": ZERO}
        dump[cfg.alarm.enabled_entity] = {"state": "on"}
        return dump


def _legacy_publish(cfg: Config, ha: _LegacyHA) -> bool | None:
    """``pushed``, or None when publication raised AlarmError."""
    plan = _commute_plan(_nyc(2026, 10, 15, 9, 0))  # Window deadline 08:47.
    with patch("commutecompass.ha_client.call_service", side_effect=ha.call_service), \
            patch("commutecompass.alarm.fetch_entity_state", side_effect=ha.fetch):
        try:
            _, pushed = publish(cfg, now=PUBLISH_AT,
                                plans_for_day=_provider({date(2026, 10, 15): [plan]}))
        except AlarmError:
            return None
    return pushed


def _cleared(cfg: Config) -> TravelState:
    set_travel(cfg, "Europe/London")
    cleared = clear_travel(cfg)
    assert cleared.rearm_pending
    return cleared


@pytest.mark.parametrize(
    "fault", ["stale_wake", "deadline_mismatch", "policy_mismatch", "unavailable"],
)
def test_legacy_rearm_requires_authoritative_helper_readback(tmp_path: Path, fault: str) -> None:
    # Defect: HTTP 2xx from the legacy script is taken as proof of a fresh
    # wake, so the ringer rearms while HA's UTC helpers still hold the
    # pre-travel wake, a mismatched deadline/manual policy, or are unreadable.
    cfg = _config(tmp_path)
    cleared = _cleared(cfg)
    ha = _LegacyHA(cfg, fault)

    assert _legacy_publish(cfg, ha) in (False, None)
    assert ha.calls  # The script was called and "succeeded" at HTTP level.
    assert read_travel(cfg) == cleared  # Still disarmed, same generation.

    # Restart while still pending: HA reports the helpers as left (for
    # stale_wake that is the pre-travel T0 wake, due at this clock); nothing rings.
    player = FakePlayer()
    d = _daemon(tmp_path, lambda: read_travel(cfg),
                lambda: inputs_from_states(ha.states(cfg), cfg.alarm),
                player=player, clock=lambda: at(0.5))
    d.run_once()
    assert "start" not in player.events and d.state.mode == "idle"

    # Once HA actually commits the publication, a retry rearms.
    ha.fault = None
    assert _legacy_publish(cfg, ha) is True
    assert read_travel(cfg) == replace(cleared, rearm_pending=False)


def test_legacy_rearm_succeeds_with_matching_helper_readback(tmp_path: Path) -> None:
    # Defect: the readback check rejects a correctly committed publication
    # (e.g. compares local-offset strings instead of UTC instants).
    cfg = _config(tmp_path)
    cleared = _cleared(cfg)
    ha = _LegacyHA(cfg)

    assert _legacy_publish(cfg, ha) is True
    assert len(ha.calls) == 1 and cfg.alarm.wake_utc_entity in ha.reads
    assert read_travel(cfg) == replace(cleared, rearm_pending=False)
    stored = load_last_publish(cfg)
    assert stored is not None and stored["travel_generation"] == cleared.generation


def test_home_legacy_publish_does_not_require_readback(tmp_path: Path) -> None:
    # Defect: the rearm readback leaks into ordinary home publication, so an
    # HA without readable UTC helpers stops receiving wakes.
    cfg = _config(tmp_path)
    ha = _LegacyHA(cfg, "unavailable")
    assert _legacy_publish(cfg, ha) is True
    assert read_travel(cfg) == TravelState()


@pytest.mark.parametrize("commit", [True, False])
def test_v1_rearm_follows_exact_schedule_readback(tmp_path: Path, commit: bool) -> None:
    # Defect: v1 rearms on an unconfirmed snapshot, or stops rearming at all.
    cfg = _config(tmp_path, schedule_contract="v1")
    cleared = _cleared(cfg)
    ha = _FakeHA(commit=commit)
    plan = _commute_plan(_nyc(2026, 10, 15, 9, 0))
    with patch("commutecompass.ha_client.call_service", side_effect=ha.call_service), \
            patch("commutecompass.alarm.fetch_entity_state", side_effect=ha.fetch):
        if commit:
            _, pushed = publish(cfg, now=PUBLISH_AT,
                                plans_for_day=_provider({date(2026, 10, 15): [plan]}))
            assert pushed
        else:
            with pytest.raises(AlarmError):
                publish(cfg, now=PUBLISH_AT,
                        plans_for_day=_provider({date(2026, 10, 15): [plan]}))
    assert read_travel(cfg) == replace(cleared, rearm_pending=not commit)
