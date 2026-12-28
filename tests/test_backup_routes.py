"""Contingency capture must be advisory, generation-bound and request-free."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from unittest.mock import MagicMock, patch

import pytest
from bridge_helpers import BOARDING, NOW, build_index, directions, transit_step
from test_planner import (  # noqa: F401
    config,
    event,
    nyc_now,
    origin,
    prep_config,
    resolved_location,
)
from test_routing import _transit_step, _walk_step

from commutecompass.backups import capture_backups, viable_backups
from commutecompass.config import Config
from commutecompass.gtfs_index import GtfsIndex
from commutecompass.models import Event, Origin, PlaceTiming, Plan, ResolvedLocation
from commutecompass.planner import plan_event
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ
from commutecompass.venues import VenueRegistry


def _at(hour: int, minute: int = 0) -> datetime:
    return datetime(2026, 5, 8, hour, minute, tzinfo=NYC_TZ)


_PLANNING_TIME = _at(10)
_DEPARTURE = _at(13, 5)


def _candidate(lines: str, minutes: int, start: datetime = _DEPARTURE) -> dict[str, Any]:
    steps = []
    cursor = int(start.timestamp())
    seconds = minutes * 60
    for line in lines:
        duration = seconds // len(lines)
        step = _transit_step(line, duration)
        step["transit_details"].update(departure_time={"value": cursor},
                                       arrival_time={"value": cursor + duration})
        steps.append(step)
        cursor += duration
    return {"legs": [{"departure_time": {"value": int(start.timestamp())},
                      "arrival_time": {"value": cursor}, "duration": {"value": seconds},
                      "steps": steps}]}


@pytest.fixture
def important(config: Config, tmp_path: Path) -> Config:  # noqa: F811
    config.calendars[0].priority = "important"
    config.paths.db_path = str(tmp_path / "plans.db")
    config.paths.oauth_token_path = str(tmp_path / "unused.json")
    config.paths.gtfs_db_path = str(tmp_path / "gtfs.db")
    return config


def _live(cfg: Config, trip: Event, destination: ResolvedLocation, routes: list[Any],
          now: datetime = _PLANNING_TIME) -> Plan:
    store = Store(Path(cfg.paths.db_path))
    store.init_schema()
    with (
        patch("commutecompass.resolver.resolve", return_value=destination),
        patch("commutecompass.planner.now_nyc", return_value=now),
        patch("commutecompass.routing.httpx.Client") as client,
    ):
        get = client.return_value.__enter__.return_value.get
        get.return_value.json.return_value = {"status": "OK", "routes": routes}
        plan = plan_event(trip, cfg, VenueRegistry([]), store, MagicMock())
    get.assert_called_once()
    assert get.call_args.kwargs["params"]["alternatives"] == "true"
    assert plan.error is None and plan.route is not None
    return plan


@pytest.mark.parametrize("priority", ["important", "normal", "flexible"])
def test_one_request_keeps_winner_and_ranks_distinct_patterns(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
    priority: Literal["important", "normal", "flexible"],
) -> None:
    important.calendars[0].priority = priority
    routes = [None, _candidate("AC", 22), _candidate("AC", 20), _candidate("AD", 24),
              _candidate("BC", 26), _candidate("DE", 40), _candidate("DE", 32)]
    plan = _live(important, event, resolved_location, routes)
    assert plan.route is not None and plan.route.provider_route_index == 2
    assert (plan.leave_at, plan.prep_at) == (_at(13), _at(12, 40))
    # DE avoids both lines. BC changes first boarding even though AD is faster.
    assert [r.provider_route_index for r in plan.backups] == ([6, 4] if priority == "important" else [])
    assert all(r.raw_provider_payload is None for r in plan.backups)


def test_score_then_provider_order_break_diversity_ties(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
) -> None:
    malformed = _candidate("E", 40)
    malformed["fare"] = {"value": "unknown"}
    plan = _live(important, event, resolved_location, [
        _candidate("A", 10), _candidate("B", 30), _candidate("C", 20), _candidate("D", 20),
        malformed,
    ])
    assert plan.route is not None and plan.route.provider_route_index == 0
    assert plan.route.legs[0].line == "A"
    assert [r.provider_route_index for r in plan.backups] == [2, 3]


def test_no_extra_mode_request_when_response_has_no_safe_option(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
) -> None:
    resolved_location.timing = PlaceTiming(entry_minutes=10)
    ambiguous = _candidate("D", 30)
    del ambiguous["legs"][0]["steps"][0]["transit_details"]["departure_time"]
    plan = _live(important, event, resolved_location, [
        _candidate("A", 10), ambiguous, _candidate("C", 20, _at(10, 4)),
        _candidate("B", 20, _at(14, 1)), {"legs": [{"steps": []}]},
    ])
    assert plan.leave_at == _at(13) and not plan.backups


def test_walk_needs_no_identity_and_expires_on_its_own_buffer(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
) -> None:
    walk = {"legs": [{"duration": {"value": 1800}, "steps": [_walk_step(1800)]}]}
    drive = {"legs": [{"duration": {"value": 1200}, "steps": [{
        "duration": {"value": 1200}, "travel_mode": "DRIVING",
    }]}]}
    plan = _live(important, event, resolved_location, [_candidate("A", 10), drive, walk])
    option, = plan.backups
    assert option.legs[0].mode == "WALKING" and option.legs[0].gtfs_provenance is None
    important.realtime.enabled = True  # Train delays cannot move the walk's cutoff.
    home = Origin.model_validate(important.origin.model_dump())
    assert viable_backups(plan, important, home, _at(13, 55)) == [option]
    assert not viable_backups(plan, important, home, _at(13, 56))
    assert plan.leave_at == _at(13) and plan.route is not None and plan.route.legs[0].line == "A"


def test_saved_options_require_matching_generation_endpoints_and_policy(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
) -> None:
    plan = _live(important, event, resolved_location, [_candidate("A", 10), _candidate("B", 20)])
    store = Store(Path(important.paths.db_path))
    store.upsert_plan(plan)
    saved = store.get_plan(event.id)
    assert saved is not None and saved.backup_generation and saved.backups
    home = Origin.model_validate(important.origin.model_dump())
    assert viable_backups(saved, important, home, _at(12)) == saved.backups
    replacement = capture_backups(saved, important, home, "transit", _at(12))
    assert replacement.backups and replacement.backup_generation != saved.backup_generation
    legacy = Plan.model_validate_json(plan.model_dump_json(exclude={
        "backups", "backup_generation", "backup_scope",
    }))
    assert legacy.route == plan.route and not viable_backups(legacy, important, home, _at(12))
    assert not viable_backups(saved, important, home.model_copy(update={"lat": 1.0}), _at(12))
    for change in ({"location_resolved": resolved_location.model_copy(update={"value": "Annex"})},
                   {"start": _at(15)}, {"mode_override": "walking"}):
        changed = saved.model_copy(update={"event": saved.event.model_copy(update=change)})
        assert not viable_backups(changed, important, home, _at(12))
    assert saved.route is not None
    cached = saved.model_copy(update={"route": saved.route.model_copy(update={"from_cache": True})})
    assert not capture_backups(cached, important, home, "transit", _at(12)).backups
    replacement.backup_generation = saved.backup_generation
    assert not viable_backups(replacement, important, home, _at(12))
    important.calendars[0].priority = "normal"
    assert not viable_backups(saved, important, home, _at(12))


def test_unmatched_first_boarding_does_not_block_independent_second_match(
    important: Config, event: Event, resolved_location: ResolvedLocation,  # noqa: F811
) -> None:
    build_index(Path(important.paths.gtfs_db_path))
    event.start, event.end = BOARDING + timedelta(hours=1), BOARDING + timedelta(hours=2)
    primary = directions()["routes"][0]
    alternative = directions()["routes"][0]
    leg = alternative["legs"][0]
    first = transit_step(BOARDING - timedelta(minutes=3))
    first["transit_details"]["line"]["short_name"] = "C"
    leg["steps"].insert(1, first)
    leg["departure_time"]["value"] -= 180
    leg["duration"]["value"] += 180
    opened = GtfsIndex.open
    with patch.object(GtfsIndex, "open", side_effect=lambda path: opened(path, now=NOW)):
        plan = _live(important, event, resolved_location, [primary, alternative], NOW)
    assert plan.route is not None and plan.route.legs[1].gtfs_provenance is not None
    backup, = plan.backups
    assert backup.legs[1].gtfs_provenance is None
    assert backup.legs[2].gtfs_provenance is not None
