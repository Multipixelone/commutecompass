"""A later viable itinerary is neither a snooze nor a second leave instruction."""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from test_backup_routes import _at, _candidate, _live, important  # noqa: F401
from test_planner import (  # noqa: F401
    config,
    event,
    nyc_now,
    origin,
    prep_config,
    resolved_location,
)

from commutecompass.cli import cli
from commutecompass.config import Config
from commutecompass.deadlines import Reachability, assess
from commutecompass.format import (
    format_digest,
    format_leave_ping,
    format_prep_ping,
    format_service_update,
)
from commutecompass.jobs.tomorrow import _push_earliest
from commutecompass.models import Alert, Event, Plan, ResolvedLocation, Route
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ
from commutecompass.today import SourceObservation, project_today, waking_day
from commutecompass.today.planning import _timing


def _route(depart: datetime, arrive: datetime) -> Route:
    return Route(legs=[], depart_at=depart, arrive_at=arrive, total_duration_seconds=1800)


def test_due_is_independent_of_option_cutoff_and_departure(event: Event) -> None:  # noqa: F811
    plan = Plan(event=event, leave_at=_at(13), route=_route(_at(13, 5), _at(13, 35)),
                leave_buffer_minutes=5)
    option = _route(_at(13, 34), _at(14, 4))
    assert not assess(plan, _at(12, 59)).due
    due = assess(plan, _at(13), option=option, buffer_minutes=10)
    assert due.due and due.immediate and due.state is Reachability.REACHABLE
    assert assess(plan, _at(13, 5)).state is Reachability.DEPARTED
    cutoff = _at(13, 24)
    assert assess(plan, cutoff, option=option, buffer_minutes=10).state is Reachability.REACHABLE
    after = cutoff + timedelta(microseconds=1)
    assert assess(plan, after, option=option, buffer_minutes=10).state is Reachability.UNSAFE
    assert assess(plan, _at(13, 34), option=option, buffer_minutes=10).state is Reachability.DEPARTED


def test_uncertain_evidence_never_erases_due_action(event: Event) -> None:  # noqa: F811
    route = _route(_at(13, 5), _at(13, 35))
    plan = Plan(event=event, leave_at=_at(13), leave_buffer_minutes=5)
    now = _at(13)
    for candidate in (None, route.model_copy(update={"approximate": True}),
                      route.model_copy(update={"from_cache": True}),
                      route.model_copy(update={"raw_provider_payload": {
                          "routes": [{"legs": [{"duration": {"value": 1800}}]}],
                      }})):
        plan.route = candidate
        result = assess(plan, now)
        assert result.due and result.state is Reachability.UNKNOWN and not result.immediate
    plan.route = route
    assert assess(plan, now, fresh=False).state is Reachability.UNKNOWN
    assert assess(plan, now, option=route).state is Reachability.UNKNOWN  # no independent pad


@pytest.mark.parametrize(("leave", "departure", "arrival"), [
    ("2026-03-08T01:55-05:00", "2026-03-08T03:05-04:00", "2026-03-08T03:35-04:00"),
    ("2026-11-01T01:55-04:00", "2026-11-01T01:05-05:00", "2026-11-01T01:35-05:00"),
])
def test_elapsed_buffer_across_clock_change(
    event: Event, leave: str, departure: str, arrival: str,  # noqa: F811
) -> None:
    start, depart, arrive = [datetime.fromisoformat(s).astimezone(NYC_TZ)
                             for s in (leave, departure, arrival)]
    plan = Plan(event=event, leave_at=start, route=_route(depart, arrive), leave_buffer_minutes=10)
    at_boundary = assess(plan, start)
    assert at_boundary.due and at_boundary.state is Reachability.REACHABLE
    assert assess(plan, start + timedelta(seconds=1)).state is Reachability.UNSAFE
    assert assess(plan, depart).due and assess(plan, depart).state is Reachability.DEPARTED


def test_private_24_minute_margin_across_public_surfaces(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level("DEBUG", logger="commutecompass")
    plan = _live(important, event, resolved_location, [
        _candidate("A", 20), _candidate("B", 30, _at(13, 29)),
    ])
    assert plan.route is not None
    option, = plan.backups
    assert assess(plan, _at(13, 24), option=option, buffer_minutes=5).state is Reachability.REACHABLE
    assert assess(plan, _at(13, 25), option=option, buffer_minutes=5).state is Reachability.UNSAFE
    assert (plan.prep_at, plan.leave_at) == (_at(12, 40), _at(13))

    digest = format_digest([plan], [])
    prep = format_prep_ping(plan)
    leave = format_leave_ping(plan)
    assert "1:00 PM" in digest and "Leave by 1:00 PM" in prep
    assert "Leave now" in leave and "A train, 1:05 PM → 1:25 PM" in leave
    alert = Alert(id="change", header="Disruption", description="")
    update = format_service_update(plan, alert, plan.route, backup=option)
    urgent = format_service_update(plan, alert, plan.route, backup=option, immediate=True)
    assert "Leave by 1:00 PM" in update and "Backup:" in update
    assert "Leave now" in urgent and "Leave by" not in urgent

    now = _at(10)
    Store(Path(important.paths.db_path)).upsert_plan(plan)
    with (
        patch("commutecompass.config.load_config", return_value=important),
        patch("commutecompass.timeutil.now_nyc", return_value=now),
    ):
        status = CliRunner().invoke(cli, ["status", "--json"])
        with (
            patch("commutecompass.calendar_client.CalendarClient"),
            patch("commutecompass.venues.VenueRegistry.load"),
            patch("commutecompass.planner.plan_event", return_value=plan),
        ):
            preview = CliRunner().invoke(cli, ["plan", "next", "--preview"])
    assert preview.exit_code == 0, preview.output
    assert re.search(r"Leave at:\s+13:00:00", preview.output)
    assert status.exit_code == 0, status.output
    diagnostic, = json.loads(status.output)["plans"]
    assert diagnostic["leave_at"] == _at(13).isoformat()
    assert diagnostic["depart_at"] == _at(13, 5).isoformat()  # retained diagnostic, not advice

    timing = _timing(plan.event, plan, now)
    assert timing is not None
    source = SourceObservation("calendar", now, timing.expires_at,
                               covered_day=waking_day(now, "America/New_York"),
                               commitments=(timing.commitment,))
    today = project_today(now, "America/New_York", [source])
    timeline = today["timeline"]
    assert isinstance(timeline, dict)
    commitment, = timeline["commitments"]
    assert commitment["leave_at"] == "2026-05-08T17:00:00Z"
    assert timeline["usable_intervals"][0]["end"] == "2026-05-08T16:40:00Z"

    important.home_assistant.base_url = "https://ha.example.com"
    important.home_assistant_token = "fixture"
    important.home_assistant.tomorrow.enabled = True
    important.home_assistant.tomorrow.script = "script.alarm"
    with patch("commutecompass.ha_client.call_service", return_value=True) as service:
        _push_earliest(important, [plan], now - timedelta(days=1), dry_run=False)
    service.assert_called_once()
    assert service.call_args.kwargs["data"] == {"alarm_at": _at(12, 40).isoformat()}

    for surface in (digest, prep, leave, update, urgent, status.output, preview.output,
                    json.dumps(today), *caplog.messages, plan.model_dump_json()):
        assert not re.search(r"(?:1|13|17):24|24\s*min|\b24m\b|slack|cutoff|spare time|safe to wait",
                             surface, re.IGNORECASE)
    for message in (digest, prep, leave, update, urgent):
        assert "1:29" not in message


def test_chat_skill_forbids_reinterpreting_diagnostics_as_permission_to_wait() -> None:
    skill = Path(__file__).parents[1] / "skills/commutecompass/SKILL.md"
    guidance = " ".join(skill.read_text().lower().split())
    assert "one departure instruction" in guidance and "recommended leave time" in guidance
    assert re.search(r"boarding times.*?never.*?later leave", guidance)
    assert re.search(r"(don't|do not|never) (calculate|disclose).*?(spare time|slack)", guidance)
