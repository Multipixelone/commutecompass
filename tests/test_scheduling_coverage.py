"""Scheduling coverage at the Google API, SQLite, and HA boundaries."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import pytest

from commutecompass import ha_client, planner, routing
from commutecompass.calendar_client import CalendarClient
from commutecompass.config import (
    CalendarSpec,
    Config,
    HomeAssistantConfig,
    HomeAssistantTomorrowConfig,
    MtaConfig,
    OpencodeGoConfig,
    Origin,
    PathsConfig,
    PrepConfig,
    SchedulingConfig,
)
from commutecompass.jobs import morning, tomorrow
from commutecompass.models import Event, PingEntry, Plan, Route
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ


def _at(day: int, hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 11, day, hour, minute, tzinfo=NYC_TZ)


_NOW = _at(4, 22, 30)
_PRIMARY = _at(4, 4)
_CIVIL = _at(5, 0)
_NEXT = _at(5, 4)
_EARLY_START = _at(5, 3, 40)
_CROSSING_START = _at(5, 4, 10)
_EARLY_PREP = _at(5, 3, 25)
_SAVED_PREP = _at(5, 3, 20)
_EARLY_CAL = "calendar-a"
_LATER_CAL = "calendar-b"
_EVENT_ID = "synthetic-occurrence"

_Query = tuple[str, datetime]
_Page = dict[str, object]
_GooglePages = tuple[dict[_Query, _Page | OSError], set[_Query]]


def _row(event_id: str, start: datetime) -> dict[str, object]:
    return {
        "id": event_id,
        "summary": "Synthetic online appointment",
        "start": {"dateTime": start.isoformat()},
        "end": {"dateTime": (start + timedelta(minutes=10)).isoformat()},
        "location": "Online",
    }


@pytest.fixture
def config(tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch) -> Config:
    venues = tmp_db_path.with_name("venues.yaml")
    venues.write_text("[]\n", encoding="utf-8")
    monkeypatch.setattr(morning, "now_nyc", lambda: _NOW)
    monkeypatch.setattr(tomorrow, "now_nyc", lambda: _NOW)
    monkeypatch.setattr(morning, "fetch_alerts", lambda **_: [])
    return Config(
        origin=Origin(address="Synthetic origin (not a real address)", lat=0, lon=0),
        calendars=[CalendarSpec(id=key, name=key) for key in (_EARLY_CAL, _LATER_CAL)],
        prep=PrepConfig(virtual_prep_minutes=15),
        scheduling=SchedulingConfig(),
        paths=PathsConfig(
            venues_file=str(venues), db_path=str(tmp_db_path),
            oauth_token_path=str(tmp_db_path.with_name("oauth.json")),
        ),
        opencode_go=OpencodeGoConfig(endpoint="https://llm.example.invalid"),
        mta=MtaConfig(subway_alerts_url="", lirr_alerts_url="", bus_alerts_url=""),
        home_assistant=HomeAssistantConfig(
            base_url="https://ha.example.invalid",
            tomorrow=HomeAssistantTomorrowConfig(enabled=True, script="script.set_test_alarm"),
        ),
        home_assistant_token="synthetic-ha-token",
    )


@pytest.fixture
def google(monkeypatch: pytest.MonkeyPatch) -> _GooglePages:
    pages: dict[_Query, _Page | OSError] = {}
    served: set[_Query] = set()
    service = Mock()

    def list_events(*, calendarId: str, timeMin: str, **_: object) -> Mock:
        query = (calendarId, datetime.fromisoformat(timeMin))

        def execute() -> _Page:
            served.add(query)
            response = pages.get(query, {"items": []})
            if isinstance(response, OSError):
                raise response
            return response

        return Mock(execute=Mock(side_effect=execute))

    service.events.return_value.list.side_effect = list_events
    monkeypatch.setattr(CalendarClient, "_build_service", lambda self: service)
    return pages, served


@pytest.fixture
def ha_push(monkeypatch: pytest.MonkeyPatch) -> Mock:
    push = Mock(return_value=True)
    monkeypatch.setattr(ha_client, "call_service", push)
    return push


def _seed_reminder(store: Store, start: datetime) -> tuple[Plan, PingEntry]:
    store.init_schema()
    plan = Plan(
        event=Event(
            id=_EVENT_ID, calendar_id=_EARLY_CAL, calendar_name=_EARLY_CAL,
            title="Synthetic online appointment", start=start, end=start + timedelta(minutes=10),
            location_raw="Online", virtual=True,
        ),
        prep_at=_SAVED_PREP,
    )
    reminder = PingEntry(
        id="existing-prep", event_id=_EVENT_ID, kind="prep", fire_at=_SAVED_PREP,
        message="Previously scheduled prep", send_attempts=1,
    )
    store.upsert_plan(plan)
    store.schedule_ping(reminder)
    return plan, reminder


@pytest.fixture(params=["early-first", "late-first", "split-at-04"])
def collision(request: pytest.FixtureRequest, config: Config, google: _GooglePages) -> bool:
    pages, _ = google
    order = request.param
    assert isinstance(order, str)
    if order == "late-first":
        config.calendars.reverse()
    split = order == "split-at-04"
    later_start = _CROSSING_START if split else _at(5, 3, 50)
    for first_window in (_PRIMARY, _CIVIL):
        pages[_EARLY_CAL, first_window] = {"items": [_row(_EVENT_ID, _EARLY_START)]}
        pages[_LATER_CAL, _NEXT if split else first_window] = {
            "items": [_row(_EVENT_ID, later_start)],
        }
    return split


def test_morning_preserves_id_only_plan_and_reminder_on_cross_calendar_collision(
    config: Config, google: _GooglePages, collision: bool,
) -> None:
    """Neither first/last-wins nor choosing a new minimum can replace the legacy row."""
    _, served = google
    store = Store(config.paths.db_path)
    plan, reminder = _seed_reminder(store, _EARLY_START)

    morning.run(config)

    assert {(_EARLY_CAL, _PRIMARY), (_LATER_CAL, _NEXT if collision else _PRIMARY)} <= served
    assert store.get_plan(_EVENT_ID) == plan
    assert store.get_pending_ping(_EVENT_ID, "prep") == reminder


def test_shortcut_collision_never_publishes_the_later_prep(
    config: Config, google: _GooglePages, collision: bool, ha_push: Mock,
) -> None:
    """The Shortcut may conservatively keep the HA target or publish the true minimum."""
    pages, served = google
    later_query = (_LATER_CAL, _NEXT if collision else _CIVIL)
    later_page = pages.pop(later_query)

    # Establish an actual earlier HA target with the same transport and configuration.
    tomorrow.run(config)
    ha_push.assert_called_once()
    assert datetime.fromisoformat(ha_push.call_args.kwargs["data"]["alarm_at"]) == _EARLY_PREP
    ha_push.reset_mock()
    served.clear()
    pages[later_query] = later_page

    tomorrow.run(config)

    assert {(_EARLY_CAL, _CIVIL), later_query} <= served
    if ha_push.called:
        ha_push.assert_called_once()
        assert datetime.fromisoformat(ha_push.call_args.kwargs["data"]["alarm_at"]) == _EARLY_PREP


@pytest.fixture(params=["missing-items", "malformed-item"])
def incomplete_page(request: pytest.FixtureRequest) -> _Page:
    if request.param == "missing-items":
        return {"kind": "calendar#events"}
    # Neither identity nor timing can be recovered from this event in the requested window.
    return {"items": [{"summary": "Synthetic unreadable appointment"}]}


@pytest.mark.parametrize("lookahead", [False, True], ids=["primary", "lookahead"])
def test_morning_incomplete_page_cannot_retire_a_reminder(
    config: Config, google: _GooglePages, incomplete_page: _Page, lookahead: bool,
) -> None:
    """An unverified absence must not cancel prep, including prep before 04:00."""
    pages, served = google
    store = Store(config.paths.db_path)
    plan, reminder = _seed_reminder(store, _CROSSING_START if lookahead else _EARLY_START)
    window = _NEXT if lookahead else _PRIMARY
    config.calendars.reverse()  # A complete calendar page does not make the next one complete.
    pages[_EARLY_CAL, window] = incomplete_page

    morning.run(config)

    assert {(_LATER_CAL, window), (_EARLY_CAL, window)} <= served
    assert store.get_plan(_EVENT_ID) == plan
    assert store.get_pending_ping(_EVENT_ID, "prep") == reminder

    # Explicit empty coverage, unlike an incomplete page, can confirm the removal.
    pages[_EARLY_CAL, window] = {"items": []}
    morning.run(config)
    assert store.get_plan(_EVENT_ID) is None
    assert store.get_pending_ping(_EVENT_ID, "prep") is None


def test_morning_schedules_new_primary_appointment_when_lookahead_fails(
    config: Config, google: _GooglePages, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Keep new verified reminders without replacing or retiring existing generations."""
    pages, served = google
    store = Store(config.paths.db_path)
    crossing, crossing_prep = _seed_reminder(store, _CROSSING_START)

    existing_id = "existing-primary"
    existing_start = _at(4, 23, 55)
    existing_leave = PingEntry(
        id="existing-primary-leave", event_id=existing_id, kind="leave",
        fire_at=_at(4, 23, 10), message="Scheduled leave reminder",
    )
    existing_prep = PingEntry(
        id="existing-primary-prep", event_id=existing_id, kind="prep", fire_at=_NOW,
        message="Claimed prep reminder", send_attempts=1,
    )
    existing = Plan(
        event=Event(
            id=existing_id, calendar_id=_EARLY_CAL, calendar_name=_EARLY_CAL,
            title="Existing appointment", start=existing_start,
            end=existing_start + timedelta(minutes=10),
        ),
        prep_at=existing_prep.fire_at, leave_at=existing_leave.fire_at,
    )
    store.upsert_plan(existing)
    store.schedule_ping(existing_leave)
    store.schedule_ping(existing_prep)
    assert store.claim_ping(existing_prep.id, _NOW)

    new_id = "new-primary"
    new_event = _row(new_id, _at(5, 1, 20))
    new_event["location"] = "Synthetic studio"
    Path(config.paths.venues_file).write_text(
        "- aliases: [Synthetic studio]\n"
        "  resolves_to: {kind: address, value: Synthetic venue address}\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(planner, "now_nyc", lambda: _NOW)
    monkeypatch.setattr(routing, "plan_route", Mock(return_value=Route(
        legs=[], depart_at=_at(5, 0, 40), arrive_at=_at(5, 1, 10), total_duration_seconds=1800,
    )))
    # The primary page also has a proposed move for the existing ID. With no
    # lookahead coverage, observing it cannot authorize destructive reconciliation.
    pages[_EARLY_CAL, _PRIMARY] = {"items": [new_event, _row(existing_id, _at(5, 2, 20))]}
    pages[_LATER_CAL, _NEXT] = OSError("synthetic lookahead outage")

    morning.run(config)

    assert {(_EARLY_CAL, _PRIMARY), (_LATER_CAL, _PRIMARY), (_LATER_CAL, _NEXT)} <= served
    new_pings = [p for p in store.pending_pings(before=_NEXT) if p.event_id == new_id]
    assert [(p.kind, p.fire_at) for p in new_pings] == [
        ("prep", _at(5, 0, 15)), ("leave", _at(5, 0, 35)),
    ]
    assert store.get_plan(crossing.event.id) == crossing
    assert store.get_pending_ping(crossing.event.id, "prep") == crossing_prep
    assert store.get_plan(existing_id) == existing
    assert store.get_pending_ping(existing_id, "leave") == existing_leave
    assert store.get_pending_ping(existing_id, "prep") is None  # Still claimed.
    assert store.release_ping(existing_prep.id)  # The original claim was not retired.
    assert store.get_pending_ping(existing_id, "prep") == existing_prep.model_copy(
        update={"send_attempts": 2},
    )


@pytest.mark.parametrize("window", [_NEXT, _CIVIL], ids=["primary", "early-window"])
def test_shortcut_incomplete_page_cannot_authorize_later_replacement(
    config: Config, google: _GooglePages, incomplete_page: _Page, window: datetime, ha_push: Mock,
) -> None:
    """A known later appointment doesn't justify replacing an unverified earlier alarm."""
    pages, served = google
    config.calendars.reverse()
    pages[_LATER_CAL, _NEXT] = {"items": [_row("later-occurrence", _at(5, 9))]}
    pages[_EARLY_CAL, window] = incomplete_page

    tomorrow.run(config)

    assert {(_LATER_CAL, _NEXT), (_EARLY_CAL, window)} <= served
    ha_push.assert_not_called()
