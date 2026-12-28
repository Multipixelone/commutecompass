"""Calendar priority is configured by ID, never inferred from display names."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from unittest.mock import Mock

import httpx
import pytest
from pydantic import ValidationError
from test_alarm import _nyc, _plan
from test_cli import env_block, required_env, synthetic_config  # noqa: F401
from test_scheduling_coverage import (
    _CIVIL,
    _EARLY_CAL,
    _EARLY_PREP,
    _EARLY_START,
    _LATER_CAL,
    _NOW,
    _PRIMARY,
    _at,
    _GooglePages,
    _row,
    google,  # noqa: F401
    ha_push,  # noqa: F401
)
from test_scheduling_coverage import (
    config as scheduling_config,  # noqa: F401
)
from test_today_collector import _LEAD, _client_for

from commutecompass.config import CalendarSpec, Config, load_config
from commutecompass.format import format_prep_ping
from commutecompass.jobs import morning, tomorrow
from commutecompass.selector import resolve_event_selector
from commutecompass.store import Store
from commutecompass.today import project_today, service


@pytest.fixture
def calendar_file(synthetic_config: Path, env_block: None) -> Path:  # noqa: F811
    synthetic_config.write_text(synthetic_config.read_text().replace('calendars = []', '''
[[calendars]]
id = "work"
name = "Work"
priority = "important"
[[calendars]]
id = "audition"
name = "Auditions"
priority = "important"
[[calendars]]
id = "practice"
name = "Work"
priority = "flexible"
[[calendars]]
id = "other"
name = "Auditions"
'''))
    return synthetic_config


def test_calendar_tiers_and_default(calendar_file: Path) -> None:
    config = load_config(calendar_file)
    assert {c.id: c.priority for c in config.calendars} == {
        "work": "important", "audition": "important", "practice": "flexible", "other": "normal",
    }
    assert config.calendar_priority("Work") == "normal"  # Display name, not an exact ID.


def test_saved_occurrence_uses_current_priority(calendar_file: Path, tmp_db_path: Path) -> None:
    store = Store(tmp_db_path)
    store.init_schema()
    config = load_config(calendar_file)
    plan = _plan(_nyc(2026, 5, 8, 9), title="Rehearsal")
    plan.event = plan.event.model_copy(update={
        "id": "series_20260508T140000Z", "calendar_id": "practice", "calendar_name": "Work",
    })
    work = plan.model_copy(update={"event": plan.event.model_copy(update={"calendar_id": "work"})})
    assert config.calendar_priority(plan.event.calendar_id) == "flexible"
    assert config.calendar_priority(work.event.calendar_id) == "important"
    assert format_prep_ping(work) == format_prep_ping(plan)
    store.upsert_plan(plan)

    calendar_file.write_text(calendar_file.read_text().replace(
        'name = "Work"\npriority = "flexible"', 'name = "Studio"\npriority = "important"',
    ))
    reloaded = load_config(calendar_file)
    saved = store.get_plan(plan.event.id)
    assert saved is not None
    assert reloaded.calendar_priority(saved.event.calendar_id) == "important"


@pytest.mark.parametrize(("extra", "location", "kind"), [
    pytest.param('id = "extra"\npriority = "urgent"', ("calendars", 4, "priority"),
                 "literal_error", id="fourth-tier"),
    pytest.param('id = "work"\npriority = "flexible"', ("calendars",),
                 "value_error", id="conflicting-id"),
])
def test_invalid_priority_rejected_at_load(
    calendar_file: Path, extra: str, location: tuple[str | int, ...], kind: str,
) -> None:
    with calendar_file.open("a") as file:
        file.write(f'\n[[calendars]]\nname = "Extra"\n{extra}\n')
    with pytest.raises(ValidationError) as exc:
        load_config(calendar_file)
    assert [(e["loc"], e["type"]) for e in exc.value.errors()] == [(location, kind)]


@pytest.fixture
def mixed(scheduling_config: Config) -> Config:  # noqa: F811
    scheduling_config.calendars = [
        CalendarSpec(id=_LATER_CAL, name="Work", priority="important"),
        CalendarSpec(id=_EARLY_CAL, name="Practice", priority="flexible"),
    ]
    return scheduling_config


def test_flexible_prep_wins_wake_and_remains_first_selector(
    mixed: Config, google: _GooglePages, ha_push: Mock, monkeypatch: pytest.MonkeyPatch,  # noqa: F811
) -> None:
    pages, _ = google
    practice = _row("practice", _EARLY_START)
    work = _row("work", _at(5, 3, 50))
    pages[_EARLY_CAL, _CIVIL] = {"items": [practice]}
    pages[_LATER_CAL, _CIVIL] = {"items": [work]}
    tomorrow.run(mixed)
    ha_push.assert_called_once()
    assert datetime.fromisoformat(ha_push.call_args.kwargs["data"]["alarm_at"]) == _EARLY_PREP

    # Straddling midnight: the selector still owns the same 04:00 planning day.
    monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: _NOW)
    pages[_EARLY_CAL, _PRIMARY] = {"items": [_row("shared", _at(5, 1)), practice]}
    pages[_LATER_CAL, _PRIMARY] = {"items": [_row("shared", _at(5, 2)), work]}
    morning.run(mixed, silent=True)
    store = Store(mixed.paths.db_path)
    assert store.get_plan("shared") is None  # Higher priority cannot break an ID collision.
    assert resolve_event_selector("next", store, now=_NOW) == "practice"
    assert resolve_event_selector("today:2", store, now=_NOW) == "work"


def test_today_protects_both_tiers_from_prep_through_end(
    mixed: Config, monkeypatch: pytest.MonkeyPatch,
) -> None:
    Store(mixed.paths.db_path).init_schema()
    rows = {_EARLY_CAL: _row("practice", _at(4, 23, 15)), _LATER_CAL: _row("work", _at(5, 1))}

    def upstream(request: httpx.Request) -> httpx.Response:
        calendar_id = request.url.path.split("/")[-2]
        return httpx.Response(200, json={"items": [rows[calendar_id]]})

    monkeypatch.setattr(service, "_clock", lambda: _NOW)
    monkeypatch.setattr(service, "calendar_token", lambda *_: "synthetic")
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    result = service.collect(mixed, {key: _LEAD for key in rows})
    timeline = project_today(_NOW, service.ZONE, result.sources)["timeline"]
    assert isinstance(timeline, dict)
    assert timeline["availability"] == "available"
    assert [item["prep_at"] for item in timeline["commitments"]] == [
        "2026-11-05T04:00:00Z", "2026-11-05T05:45:00Z",
    ]
    first, second = timeline["usable_intervals"]
    assert first["end"] == "2026-11-05T04:00:00Z"
    assert (second["start"], second["end"]) == ("2026-11-05T04:25:00Z", "2026-11-05T05:45:00Z")
    assert timeline["trailing_interval"]["start"] == "2026-11-05T06:10:00Z"
