"""Remote preparation must respect user answers and physical HA zone names."""

import json
from datetime import datetime

import httpx
import pytest
from test_today_collector import (
    _CAL,
    _DAY,
    _LEAD,
    _NOW,
    _client_for,
    _event_row,
    config,  # noqa: F401 - pytest fixture
)

from commutecompass import clarification
from commutecompass.config import Config
from commutecompass.models import Event, Plan
from commutecompass.store import Store
from commutecompass.today import SnapshotStore, service
from commutecompass.today.schema import document_validator


@pytest.mark.parametrize("scheduled", [False, True], ids=["fresh", "scheduled"])
@pytest.mark.parametrize("case", ["clear", "zone-match", "offline", "explicit-offline"])
def test_remote_timing_with_ha_zones(
    config: Config,  # noqa: F811 - injected by pytest
    monkeypatch: pytest.MonkeyPatch, scheduled: bool, case: str,
) -> None:
    config.home_assistant.enabled = True
    config.home_assistant.base_url = "https://ha.example.invalid"
    config.home_assistant_token = "synthetic-ha-token"
    explicit = case == "explicit-offline"
    location = "Project room" if explicit else "Zoom"
    start, end = "2026-12-21T18:00:00Z", "2026-12-21T19:00:00Z"
    row = _event_row("meeting", start, end, location=location)
    event = Event(
        id=row["id"], calendar_id=_CAL.id, calendar_name=_CAL.name, title=row["summary"],
        start=datetime.fromisoformat(start), end=datetime.fromisoformat(end),
        location_raw=location, virtual=not explicit,
    )
    store = Store(config.paths.db_path)
    if explicit:
        unresolved = Plan(event=event, error="location_unresolved")
        clarification.observe(store, [unresolved], _DAY.start, _DAY.end, _NOW)
        (question,) = clarification.questions(store, _NOW)
        clarification.answer(store, question.code, event, "once", None, _NOW)
    if scheduled:
        # The saved reminder, not a fresh default calculation, defines scheduled prep.
        saved = event.model_copy(update={
            "calendar_virtual": event.virtual, "virtual": True, "location_effective": location,
        })
        plan = Plan(event=saved, prep_at=datetime.fromisoformat("2026-12-21T17:40:00Z"))
        assert store.reconcile_morning_plan(plan, _NOW, expected=None)

    def upstream(request: httpx.Request) -> httpx.Response:
        url = str(request.url.copy_with(query=None))
        if url == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "synthetic-access"})
        if url == f"https://www.googleapis.com/calendar/v3/calendars/{_CAL.id}/events":
            return httpx.Response(200, json={"items": [row]})
        if url == "https://ha.example.invalid/api/states":
            if case in ("offline", "explicit-offline"):
                return httpx.Response(503)
            return httpx.Response(200, json=[{
                "entity_id": "zone.studio", "state": "0",
                "attributes": {
                    "friendly_name": "ZOOM" if case == "zone-match" else "Studio",
                    "latitude": 0, "longitude": 0, "radius": 50,
                },
            }])
        pytest.fail(f"unexpected upstream request: {request.method} {url}")

    monkeypatch.setattr(service, "_clock", lambda: _NOW)
    monkeypatch.setattr(httpx, "Client", _client_for(upstream))
    result = service.collect(config, {_CAL.id: _LEAD})
    snapshots = SnapshotStore(lambda: _NOW, validate_document=document_validator())
    body = snapshots.publish(service.ZONE, result.sources, alarm=result.alarm).body
    timeline = json.loads(body)["timeline"]
    (item,) = timeline["commitments"]
    assert item["leave_at"] is None
    if case in ("clear", "explicit-offline"):
        assert timeline["availability"] == "available"
        assert (item["mode"], item["timing"]) == ("remote", "known")
        assert item["prep_at"] == ("2026-12-21T17:40:00Z" if scheduled else "2026-12-21T17:45:00Z")
    else:
        assert timeline["availability"] == "partial" and timeline["usable_intervals"] == []
        assert item["timing"] == "unknown" and item["prep_at"] is None
