"""Travel-mode wake suppression: publisher gate, daemon gate, and rearm contract.

Contract under test (synthetic data only):
* While traveling, or when travel state is unreadable, no home wake is published and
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
from test_alarm_daemon import T0, FakePlayer, S, _recorder, at, helper_inputs

from commutecompass.alarm import AlarmError, AlarmTravelSuppressed, compute_wake, publish
from commutecompass.alarm_daemon import (
    AlarmCache,
    AlarmDaemon,
    DaemonState,
    Inputs,
    Settings,
    WindowSettings,
    _retire_manual_control,
    inputs_from_states,
)
from commutecompass.alarm_state import ManualWake, load_last_publish, load_manual, save_manual
from commutecompass.calendar_client import CalendarClient, CalendarFetchError
from commutecompass.config import Config
from commutecompass.models import Event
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
def test_home_publish_withheld_while_traveling(tmp_path: Path, dry_run: bool) -> None:
    # Even an injected home provider must not supply a destination wake.
    cfg = _config(tmp_path)
    travel = set_travel(cfg, "Europe/London")
    provider = _provider({date(2026, 10, 15): [_plan(_nyc(2026, 10, 15, 8))]})
    with patch("commutecompass.ha_client.call_service", return_value=True) as cs, \
            patch.object(CalendarClient, "fetch_events", return_value=[]):
        publish(cfg, now=_nyc(2026, 10, 15, 5), plans_for_day=provider, dry_run=dry_run)
    cs.assert_not_called()
    assert provider.calls == []
    assert load_last_publish(cfg) is None

    from commutecompass.travel_wake import load_destination

    stored = load_destination(cfg, travel)
    if dry_run:
        assert stored is None
    else:
        assert stored is not None and stored.source == "fallback"
        assert stored.wake_at == datetime(2026, 10, 15, 10, 23, tzinfo=UTC)


@pytest.mark.parametrize(("hour", "minute", "owner", "ring_minute"), [
    (18, 59, 15, 39),  # 03:59 Tokyo: still owned by the preceding planning day.
    (19, 0, 16, 40),   # 04:00 Tokyo: new owner even though the ring is before 04:00.
])
def test_destination_calendar_wake_uses_event_start_and_local_owner(
    tmp_path: Path, hour: int, minute: int, owner: int, ring_minute: int,
) -> None:
    cfg = _config(tmp_path, wake_lead_minutes=20)
    cfg.alarm.window.prep_advance_minutes = 10
    travel = set_travel(cfg, "Asia/Tokyo")
    start = datetime(2026, 10, 15, hour, minute, tzinfo=UTC)
    event = Event(id="early", calendar_id="c", calendar_name="C", title="Workshop",
                  location_raw="Exhibit hall", start=start, end=start + timedelta(hours=1))

    def fetch(calendars: Any, start: datetime, end: datetime) -> list[Event]:
        return [event] if event.start < end and event.end > start else []

    with patch.object(CalendarClient, "fetch_events", side_effect=fetch), \
            patch("commutecompass.jobs.tomorrow.plan_window") as home_planner, \
            patch("commutecompass.ha_client.call_service") as service:
        result, _ = publish(cfg, now=datetime(2026, 10, 15, 13, tzinfo=UTC))  # 22:00 Tokyo
    home_planner.assert_not_called()
    service.assert_not_called()
    assert result.source == "calendar" and result.day == date(2026, 10, owner)
    assert result.wake_at == datetime(2026, 10, 15, 18, ring_minute, tzinfo=UTC)
    assert result.deadline_at is None  # No commute window or shared advance.

    from commutecompass.travel_wake import load_destination

    stored = load_destination(cfg, travel)
    assert stored is not None and stored.wake_at == result.wake_at
    assert stored.deadline_at is None
    set_travel(cfg, "Europe/London")
    returned = set_travel(cfg, "Asia/Tokyo")
    assert load_destination(cfg, returned) is None  # A zone match is not a generation match.


@pytest.mark.parametrize(("evening", "first", "final", "outage"), [
    ("2026-03-28", "2026-03-28T23:40Z", "2026-03-29T01:20Z", False),
    ("2026-10-24", "2026-10-25T00:40Z", "2026-10-25T02:20Z", True),
])
def test_destination_fallback_crosses_dst_in_elapsed_time(
    tmp_path: Path, evening: str, first: str, final: str, outage: bool,
) -> None:
    # Paris 03:30 belongs to yesterday. The 100-minute window crosses the gap/fold.
    cfg = _config(tmp_path, fallback_time="03:30")
    cfg.alarm.window.prep_advance_minutes = 10
    cfg.alarm.window.first_alarm_lead_minutes = 100
    set_travel(cfg, "Europe/Paris")
    failure = CalendarFetchError("unavailable") if outage else None
    with patch.object(CalendarClient, "fetch_events", return_value=[], side_effect=failure), \
            patch("commutecompass.ha_client.call_service") as service:
        result, _ = publish(cfg, now=datetime.fromisoformat(evening + "T20:00Z"))
    service.assert_not_called()
    assert result.source == "fallback" and result.day == date.fromisoformat(evening)
    assert result.deadline_at == datetime.fromisoformat(final)
    assert result.wake_at.astimezone(UTC) == datetime.fromisoformat(first)


def test_forced_destination_manual_preserves_earlier_civil_morning(tmp_path: Path) -> None:
    from commutecompass.travel_wake import load_destination, publish_destination

    cfg = _config(tmp_path)
    travel = set_travel(cfg, "Asia/Tokyo")
    # 09:00 today and 03:30 tomorrow share one 04:00 planning day, not a civil morning.
    now = datetime(2026, 10, 14, 21, tzinfo=UTC)
    start = datetime(2026, 10, 15, 0, tzinfo=UTC)
    event = Event(id="early", calendar_id="c", calendar_name="C", title="Workshop",
                  location_raw="Exhibit hall", start=start, end=start + timedelta(hours=1))
    final = datetime(2026, 10, 15, 18, 30, tzinfo=UTC)
    manual = ManualWake(final, force=True, manual_snoozes=2)
    with patch.object(CalendarClient, "fetch_events", return_value=[event]):
        publish_destination(cfg, travel, now, manual=manual)
        stored = load_destination(cfg, travel)
        assert stored is not None and stored.source == "calendar" and stored.wake_at == start
        assert stored.manual_snoozes is None
        # Once the earlier morning has elapsed, refresh must still know the later intent.
        later = publish_destination(cfg, travel, start + timedelta(hours=5))
    assert later.source == "manual" and later.deadline_at == final
    assert later.manual_snoozes == 2


def test_destination_change_during_calendar_fetch_withholds_result(tmp_path: Path) -> None:
    cfg = _config(tmp_path)
    set_travel(cfg, "Europe/London")

    def move(*args: Any, **kwargs: Any) -> list[Event]:
        set_travel(cfg, "Asia/Tokyo")
        return []

    with patch.object(CalendarClient, "fetch_events", side_effect=move), \
            patch("commutecompass.ha_client.call_service") as service, \
            pytest.raises(AlarmTravelSuppressed):
        publish(cfg, now=_nyc(2026, 10, 15, 5))
    service.assert_not_called()
    current = read_travel(cfg)
    assert current.zone == "Asia/Tokyo"

    from commutecompass.travel_wake import load_destination

    assert load_destination(cfg, current) is None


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

    before = load_last_publish(cfg)
    set_travel(cfg, "Europe/London")
    with patch.object(CalendarClient, "fetch_events", return_value=[]), \
            patch("commutecompass.ha_client.call_service") as service:
        publish(cfg, now=_nyc(2026, 10, 15, 6))
    service.assert_not_called()
    assert load_last_publish(cfg) == before  # Travel must neither overwrite nor erase history.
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


# ─────────── Transient travel uncertainty vs confirmed travel ─────────────────

WINDOW = Settings(window=WindowSettings())
FINAL = at(37)  # First ring at T0 = FINAL - first_lead; final alarm at FINAL.


@pytest.mark.parametrize("after_error", ["home", "home_after_restart", "away"])
def test_travel_read_error_silences_then_recovers_only_at_home(
    tmp_path: Path, after_error: str,
) -> None:
    # Defect: one unreadable travel read permanently ends a ringing home wake
    # (losing its session and final deadline), or the wake keeps sounding while
    # travel is unknown, or confirmed travel resurrects it afterwards.
    cache = AlarmCache(tmp_path / "c.json")
    travel: list[TravelState | None] = [HOME]

    def read() -> TravelState:
        state = travel[0]
        if state is None:
            raise TravelError("synthetic transient read failure")
        return state

    feed = helper_inputs(deadline_at=FINAL, deadline_known=True)
    clock = [at(-1)]
    player = FakePlayer()

    def daemon() -> AlarmDaemon:
        return AlarmDaemon(reader=lambda: feed, player=player, cache=cache, settings=WINDOW,
                           read_travel_state=read, clock=lambda: clock[0])

    d = daemon()
    d.run_once()
    clock[0] = at(0)
    d.run_once()
    ringing = d.state
    assert ringing.mode == "ringing" and ringing.session is not None
    session_id = ringing.session.id

    travel[0], clock[0] = None, at(1)  # Uncertain: silence.
    d.run_once()
    assert player.events[-1] == "stop"

    if after_error == "home_after_restart":
        d = daemon()
    travel[0] = AWAY if after_error == "away" else HOME
    # Same cadence as an uninterrupted home window (auto-snooze at 20, re-ring at 30).
    for minutes in (2, 5, 10, 20, 30, 36.5, 37, 38):
        clock[0] = at(minutes)
        d.run_once()

    if after_error == "away":
        assert player.events.count("start") == 1  # Never resurrected.
        assert d.state.mode == "idle"
        return
    recovered = d.state
    assert recovered.session is not None and recovered.session.id == session_id
    assert recovered.active == T0 and recovered.deadline == FINAL
    assert recovered.phase == "final" and recovered.mode == "ringing"
    assert player.events[-1] == "start"
    assert recovered.ended_wake is None


# ─────────── Explicit master-off while away / rearm pending ───────────────────

MANUAL_DEADLINE = _nyc(2026, 10, 15, 8, 30)
MANUAL_NOW = _nyc(2026, 10, 15, 5)


@pytest.mark.parametrize("travel", ["away", "rearm_pending"])
@pytest.mark.parametrize("enabled", [False, True], ids=["master-off", "master-on"])
def test_master_off_while_away_clears_manual_intent(
    tmp_path: Path, travel: str, enabled: bool,
) -> None:
    # Defect: travel suppression also hides an explicit HA master-off, so a
    # manual wake the user cancelled is republished after returning home.
    # Merely entering travel (master still on) must keep the intent.
    cfg = _config(tmp_path)
    save_manual(cfg, ManualWake(MANUAL_DEADLINE))
    feed = [Inputs(ha_ok=True, enabled=True)]
    d = _daemon(tmp_path, lambda: read_travel(cfg), lambda: feed[0],
                retire_manual=lambda i, b, a, n: _retire_manual_control(cfg, i, b, a, n),
                clock=lambda: MANUAL_NOW)
    d.run_once()  # Home, master on.

    set_travel(cfg, "Europe/London")
    if travel == "rearm_pending":
        assert clear_travel(cfg).rearm_pending
    d.run_once()  # Transition tick, master still on.
    assert load_manual(cfg, MANUAL_NOW) is not None

    feed[0] = Inputs(ha_ok=True, enabled=enabled)
    d.run_once()
    assert (load_manual(cfg, MANUAL_NOW) is not None) is enabled


# ─────────── Status export ────────────────────────────────────────────────────


@pytest.mark.parametrize(("travel", "expected"), [
    (lambda: HOME, "home"),
    (lambda: AWAY, "away"),
    (lambda: REARM, "rearm_pending"),
    (_unreadable, "unknown"),
], ids=["home", "away", "rearm-pending", "unreadable"])
def test_status_export_reports_travel_mode_without_details(
    tmp_path: Path, travel: Any, expected: str,
) -> None:
    # Defect: the HA status sensor omits travel mode (so HA cannot tell a
    # deliberately silent ringer from a broken one), misreports a read error as
    # home/away, or leaks the destination zone or travel generation.
    exported: list[dict[str, Any]] = []
    d = _daemon(tmp_path, travel, lambda: Inputs(ha_ok=True, enabled=True),
                publish_status=_recorder(exported), clock=lambda: at(-60))
    d.run_once()
    assert exported, "healthy HA poll must publish status"
    payload = exported[-1]
    assert payload["attributes"]["travel_mode"] == expected
    dumped = json.dumps(payload, default=str)
    for secret in ("Europe/London", "London", GEN_A, GEN_B):
        assert secret not in dumped


# ─────────── Wake/nap sharing across transient travel uncertainty ─────────────

NAP = at(120)  # 09:00, after the 07:00 wake.


@pytest.mark.parametrize("restart", [False, True], ids=["same-process", "restart"])
def test_transient_error_with_future_nap_still_rings_wake_on_time(
    tmp_path: Path, restart: bool,
) -> None:
    # Defect: an unreadable travel read at 06:59 parks the cached 07:00 wake
    # behind the single pending slot now held by a later nap, so the wake
    # never comes back even though travel is stably home before 07:00.
    cache = AlarmCache(tmp_path / "c.json")
    travel: list[TravelState | None] = [HOME]

    def read() -> TravelState:
        state = travel[0]
        if state is None:
            raise TravelError("synthetic transient read failure")
        return state

    feed = helper_inputs(nap=NAP, deadline_at=FINAL, deadline_known=True)
    clock = [at(-2)]
    player = FakePlayer()

    def daemon() -> AlarmDaemon:
        return AlarmDaemon(reader=lambda: feed, player=player, cache=cache, settings=WINDOW,
                           read_travel_state=read, clock=lambda: clock[0])

    d = daemon()
    d.run_once()
    assert d.state.pending == T0 and d.state.pending_kind == "wake"

    travel[0], clock[0] = None, at(-1)
    d.run_once()
    if restart:
        d = daemon()
    travel[0] = HOME
    for minutes in (-0.5, 0):
        clock[0] = at(minutes)
        d.run_once()
    assert player.events == ["start"]
    assert d.state.active == T0 and d.state.active_kind == "wake"
    assert d.state.mode == "ringing" and d.state.deadline == FINAL


@pytest.mark.parametrize("restart", [False, True], ids=["same-process", "restart"])
@pytest.mark.parametrize("window", [True, False], ids=["window", "legacy"])
def test_nap_stop_during_uncertainty_does_not_control_restored_wake(
    tmp_path: Path, window: bool, restart: bool,
) -> None:
    # Defect: the HA stop that ended a nap while the wake was suspended stays
    # visible in HA (persistent button timestamp, newer than the wake's
    # ring_started) and, once home is confirmed, is replayed against the
    # restored wake: a window snooze is consumed, or a legacy wake dismissed.
    cache = AlarmCache(tmp_path / "c.json")
    travel: list[TravelState | None] = [HOME]

    def read() -> TravelState:
        state = travel[0]
        if state is None:
            raise TravelError("synthetic transient read failure")
        return state

    extra: dict[str, Any] = {"deadline_at": FINAL, "deadline_known": True} if window else {}
    nap_at = at(1)
    feed = [helper_inputs(**extra)]
    clock = [at(-1)]
    player = FakePlayer()
    settings = WINDOW if window else S

    def daemon() -> AlarmDaemon:
        return AlarmDaemon(reader=lambda: feed[0], player=player, cache=cache,
                           settings=settings, read_travel_state=read, clock=lambda: clock[0])

    d = daemon()
    d.run_once()
    clock[0] = at(0)
    d.run_once()
    wake = d.state
    assert wake.mode == "ringing" and wake.active == T0 and wake.session is not None

    # Uncertain at +1: wake silenced, the nap due now rings on the shared player.
    travel[0], clock[0] = None, at(1)
    feed[0] = helper_inputs(nap=nap_at, **extra)
    d.run_once()
    assert d.state.active_kind == "nap" and d.state.mode == "ringing"

    # HA stop at +2 ends the nap; HA keeps reporting the stop timestamp.
    stop = at(1.9)
    feed[0] = helper_inputs(nap=nap_at, stop_pressed_at=stop, **extra)
    clock[0] = at(2)
    d.run_once()
    assert d.state.active_kind != "nap"

    if restart:
        d = daemon()
    travel[0], clock[0] = HOME, at(2.5)
    d.run_once()
    restored = d.state
    assert restored.active == T0 and restored.active_kind == "wake"
    assert restored.session is not None and restored.session.id == wake.session.id
    assert restored.mode == "ringing" and restored.snoozes == 0
    assert restored.ended_wake is None
    assert player.events[-1] == "start"

    # A genuinely new control after recovery still works.
    feed[0] = helper_inputs(nap=nap_at, stop_pressed_at=stop,
                            snooze_pressed_at=at(2.9), **extra)
    clock[0] = at(3)
    d.run_once()
    assert d.state.mode == "snoozed" and d.state.snoozes == 1
    assert d.state.active == T0 and player.events[-1] == "stop"


def test_home_restart_in_final_keeps_ring_identity(tmp_path: Path) -> None:
    # Defect: restarting the daemon while the final alarm rings at home (within
    # recovery expiry) re-enters the final as a new ring, minting a new ring id
    # / ring_started (a fresh notification token) instead of resuming it.
    cache = AlarmCache(tmp_path / "c.json")
    feed = helper_inputs(deadline_at=FINAL, deadline_known=True)
    clock = [at(-1)]
    player = FakePlayer()

    def daemon() -> AlarmDaemon:
        return AlarmDaemon(reader=lambda: feed, player=player, cache=cache, settings=WINDOW,
                           read_travel_state=lambda: HOME, clock=lambda: clock[0])

    d = daemon()
    for minutes in (-1, 0, 37):
        clock[0] = at(minutes)
        d.run_once()
    final = d.state
    assert final.phase == "final" and final.mode == "ringing"
    assert final.ring is not None and final.session is not None

    clock[0] = at(38)  # Within the stale limit of the final alarm.
    resumed = daemon()
    resumed.run_once()
    state = resumed.state
    assert state.phase == "final" and state.mode == "ringing"
    assert state.ring is not None and state.ring.id == final.ring.id
    assert state.session is not None and state.session.id == final.session.id
    assert state.ring_started == final.ring_started
    assert player.events[-1] == "start"  # Audio resumes under the same ring.
