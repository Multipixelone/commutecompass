"""Tests for planner.py."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from commutecompass import clarification
from commutecompass.config import (
    CalendarSpec,
    Config,
    HomeAssistantConfig,
    LocationOverride,
    ModeOverride,
    MtaConfig,
    OpencodeGoConfig,
    Origin,
    PathsConfig,
    PrepConfig,
    SchedulingConfig,
    ZoneOrigin,
)
from commutecompass.llm import OpencodeGoClient
from commutecompass.models import (
    CurrentLocation,
    Event,
    GtfsProvenance,
    Plan,
    ResolvedLocation,
    Route,
    TransitLeg,
    ZoneInfo,
)
from commutecompass.planner import (
    effective_origin,
    get_effective_location,
    get_effective_mode,
    plan_event,
)
from commutecompass.realtime import RealtimeDelay
from commutecompass.routing import _parse_route, route_timing
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ
from commutecompass.venues import VenueEntry, VenueRegistry
from commutecompass.weather import WeatherBuffer

# ── Fixtures ────────────────────────────────────────────────────────────────────

@pytest.fixture
def nyc_now() -> datetime:
    return datetime(2026, 5, 8, 10, 0, 0, tzinfo=NYC_TZ)


@pytest.fixture
def origin() -> Origin:
    return Origin(
        address="123 Example Ave, Brooklyn NY 11201",
        lat=40.6950,
        lon=-73.9890,
        subway_station="Jay St-MetroTech",
        lirr_station="Atlantic Terminal",
    )


@pytest.fixture
def prep_config() -> PrepConfig:
    return PrepConfig(prep_minutes=20, safety_buffer_minutes=5)


@pytest.fixture
def config(origin: Origin, prep_config: PrepConfig) -> Config:
    return Config(
        origin=origin,
        calendars=[
            CalendarSpec(id="test-cal", name="Test", enabled=True),
        ],
        prep=prep_config,
        scheduling=SchedulingConfig(),
        paths=PathsConfig(
            venues_file="/tmp/venues.yaml",
            db_path="/tmp/test.db",
            oauth_token_path="/tmp/token.json",
        ),
        opencode_go=OpencodeGoConfig(
            endpoint="https://example.com/chat",
            model="test-model",
        ),
        mta=MtaConfig(
            subway_alerts_url="https://example.com/subway",
            lirr_alerts_url="https://example.com/lirr",
            bus_alerts_url="https://example.com/bus",
        ),
        google_maps_api_key="test-api-key",
    )


@pytest.fixture
def event(nyc_now: datetime) -> Event:
    return Event(
        id="evt-1",
        calendar_id="test-cal",
        calendar_name="Test",
        title="Example Class",
        start=nyc_now.replace(hour=14, minute=30),
        end=nyc_now.replace(hour=16, minute=0),
        location_raw="200 Example St, New York, NY 10001",
    )


@pytest.fixture
def resolved_location() -> ResolvedLocation:
    return ResolvedLocation(
        kind="address",
        value="200 Example St, New York, NY 10001",
        lat=40.7128,
        lon=-74.0060,
        source="known_venues",
    )


@pytest.fixture
def mock_route(nyc_now: datetime) -> Route:
    depart = nyc_now.replace(hour=13, minute=35)
    arrive = nyc_now.replace(hour=14, minute=30)
    return Route(
        legs=[
            TransitLeg(
                mode="WALKING",
                system=None,
                line=None,
                headsign=None,
                depart_at=depart,
                arrive_at=depart + timedelta(minutes=5),
                duration_seconds=300,
                summary="Walk to station",
            ),
            TransitLeg(
                mode="TRANSIT",
                system="MTA Subway",
                line="C",
                headsign="Fulton St",
                depart_at=depart + timedelta(minutes=5),
                arrive_at=arrive - timedelta(minutes=5),
                duration_seconds=2700,
                summary="C train from Jay St-MetroTech to Fulton St",
            ),
            TransitLeg(
                mode="WALKING",
                system=None,
                line=None,
                headsign=None,
                depart_at=arrive - timedelta(minutes=5),
                arrive_at=arrive,
                duration_seconds=300,
                summary="Walk to venue",
            ),
        ],
        depart_at=depart,
        arrive_at=arrive,
        total_duration_seconds=3300,  # 55 minutes
        transfers=0,
    )


@pytest.fixture
def empty_store(tmp_db_path: Path) -> Store:
    store = Store(tmp_db_path)
    store.init_schema()
    return store


@pytest.fixture(autouse=True)
def no_rules_for_mock_stores(monkeypatch: pytest.MonkeyPatch) -> None:
    """Old routing doubles have no SQLite backing; real stores still use lookup."""
    real_lookup = clarification.lookup

    def lookup(store: Store, event: Event) -> clarification.Rule | None:
        if isinstance(store, MagicMock):
            return None
        return real_lookup(store, event)

    monkeypatch.setattr(clarification, "lookup", lookup)


# ── Tests ─────────────────────────────────────────────────────────────────────

@pytest.mark.parametrize("buffers", [(0, 0), (13, 0), (5, 7)])
@pytest.mark.parametrize("realtime_minutes", [0, 6])
def test_plan_respects_selected_transit_departure(
    config: Config, event: Event, resolved_location: ResolvedLocation,
    scheduled_directions: dict[str, Any], buffers: tuple[int, int], realtime_minutes: int,
) -> None:
    from commutecompass.realtime import RealtimeDelay

    route = _parse_route(scheduled_directions)
    assert route is not None
    safety, weather = buffers
    config.prep.safety_buffer_minutes = safety
    event.start = datetime(2026, 10, 3, 15, tzinfo=NYC_TZ)
    event.end = event.start + timedelta(hours=1)
    with (
        patch("commutecompass.resolver.resolve", return_value=resolved_location),
        patch("commutecompass.routing.plan_route", return_value=route),
        patch("commutecompass.weather.weather_buffer", return_value=WeatherBuffer(weather, None)),
        patch("commutecompass.realtime.realtime_delay", return_value=RealtimeDelay(
            realtime_minutes, "measured delay" if realtime_minutes else None,
            "observed",
        )),
        patch("commutecompass.planner.now_nyc", return_value=event.start.replace(hour=9)),
    ):
        result = plan_event(event, config, MagicMock(), MagicMock(), MagicMock())
    assert result.error is None
    assert result.leave_at is not None
    total_buffer = sum(buffers) + realtime_minutes
    assert result.leave_at == route.depart_at - timedelta(minutes=total_buffer)
    assert result.prep_at == result.leave_at - timedelta(minutes=config.prep.prep_minutes)
    assert result.leave_buffer_minutes == total_buffer
    # The real departure is exposed unbuffered, whatever the buffers add up to.
    assert result.depart_at == route.depart_at
    assert result.realtime_buffer_minutes == realtime_minutes
    timing = route_timing(result.route)
    assert timing.duration_seconds == 3095
    assert timing.depart_at is not None and timing.arrive_at is not None
    assert timing.arrive_at.timestamp() - timing.depart_at.timestamp() == 3095
    assert result.leave_at is not None
    assert (timing.depart_at - result.leave_at).total_seconds() == total_buffer * 60
    if buffers == (13, 0) and realtime_minutes == 0:
        assert result.leave_at.isoformat() == "2026-10-03T13:36:08-04:00"


@pytest.mark.parametrize("cached", [False, True])
def test_duration_based_planning_without_current_schedule(
    config: Config, event: Event, resolved_location: ResolvedLocation,
    scheduled_directions: dict[str, Any], cached: bool,
) -> None:
    candidate = scheduled_directions["routes"][2]
    if not cached:
        leg = candidate["legs"][0]
        del leg["departure_time"]
        del leg["arrival_time"]
        leg["duration"]["value"] = 2620
        leg["steps"] = [{"travel_mode": "BICYCLING", "duration": {"value": 2620}}]
    route = _parse_route({"status": "OK", "routes": [candidate]})
    assert route is not None
    # Cached timestamps from October 3 must not anchor October 4's alarm.
    event.start = datetime(2026, 10, 4, 18, tzinfo=NYC_TZ)
    event.end = event.start + timedelta(hours=1)
    store = MagicMock()
    store.get_cached_route.return_value = route
    with (
        patch("commutecompass.resolver.resolve", return_value=resolved_location),
        patch("commutecompass.routing.plan_route", return_value=None if cached else route),
        patch("commutecompass.planner.now_nyc", return_value=event.start.replace(hour=9)),
    ):
        result = plan_event(event, config, MagicMock(), store, MagicMock())
    assert result.error is None
    seconds = 3095 if cached else 2620
    assert result.leave_at == event.start - timedelta(
        seconds=seconds, minutes=config.prep.safety_buffer_minutes,
    )
    assert result.leave_buffer_minutes == config.prep.safety_buffer_minutes
    assert result.depart_at == event.start - timedelta(seconds=seconds)
    timing = route_timing(result.route)
    assert timing.duration_seconds == seconds
    assert timing.depart_at is None and timing.arrive_at is None


@pytest.mark.parametrize("invalid", [0, -1])
@pytest.mark.parametrize("endpoint", ["departure_time", "arrival_time"])
def test_invalid_overall_endpoint_does_not_make_upcoming_plan_imminent(
    config: Config, event: Event, resolved_location: ResolvedLocation,
    scheduled_directions: dict[str, Any], invalid: int, endpoint: str,
) -> None:
    candidate = scheduled_directions["routes"][2]
    leg = candidate["legs"][0]
    boarding = leg["steps"][1]["transit_details"]
    boarding["departure_time"] = {"value": leg["departure_time"]["value"] + 187}
    boarding["arrival_time"] = {"value": leg["arrival_time"]["value"] - 168}
    leg[endpoint]["value"] = invalid
    leg["duration"]["value"] = 2620
    route = _parse_route({"status": "OK", "routes": [candidate]})
    assert route is not None
    assert any(step.scheduled_departure_valid for step in route.legs)
    event.start = datetime(2026, 10, 3, 15, tzinfo=NYC_TZ)
    event.end = event.start + timedelta(hours=1)
    with (
        patch("commutecompass.resolver.resolve", return_value=resolved_location),
        patch("commutecompass.routing.plan_route", return_value=route),
        patch("commutecompass.planner.now_nyc", return_value=event.start.replace(hour=9)),
    ):
        result = plan_event(event, config, MagicMock(), MagicMock(), MagicMock())
    assert result.error is None
    departure = (
        event.start - timedelta(seconds=2620)
        if endpoint == "departure_time"
        else datetime.fromtimestamp(leg["departure_time"]["value"], tz=NYC_TZ)
    )
    assert result.leave_at == departure - timedelta(minutes=config.prep.safety_buffer_minutes)
    assert result.leave_at is not None
    assert result.prep_at == result.leave_at - timedelta(minutes=config.prep.prep_minutes)
    assert route_timing(result.route).duration_seconds == 2620


def test_corrected_schedule_triggers_too_imminent(
    config: Config, event: Event, resolved_location: ResolvedLocation,
    scheduled_directions: dict[str, Any],
) -> None:
    route = _parse_route(scheduled_directions)
    assert route is not None
    config.prep.safety_buffer_minutes = 13
    event.start = datetime(2026, 10, 3, 15, tzinfo=NYC_TZ)
    event.end = event.start + timedelta(hours=1)
    # The old event-start calculation would leave at 13:55:25 and accept this.
    with (
        patch("commutecompass.resolver.resolve", return_value=resolved_location),
        patch("commutecompass.routing.plan_route", return_value=route),
        patch("commutecompass.planner.now_nyc", return_value=event.start.replace(hour=13, minute=45)),
    ):
        result = plan_event(event, config, MagicMock(), MagicMock(), MagicMock())
    assert result.error == "too_imminent"
    assert result.leave_buffer_minutes == 13
    assert result.depart_at == route.depart_at


@pytest.mark.parametrize("buffer_minutes", [0, 30])
def test_scheduled_buffers_use_elapsed_minutes_across_dst(
    config: Config, event: Event, resolved_location: ResolvedLocation,
    scheduled_directions: dict[str, Any], buffer_minutes: int,
) -> None:
    candidate = scheduled_directions["routes"][2]
    departure = datetime(2026, 11, 1, 1, 10, tzinfo=NYC_TZ, fold=1)
    arrival = datetime(2026, 11, 1, 1, 50, tzinfo=NYC_TZ, fold=1)
    leg = candidate["legs"][0]
    leg["departure_time"]["value"] = int(departure.timestamp())
    leg["arrival_time"]["value"] = int(arrival.timestamp())
    route = _parse_route({"status": "OK", "routes": [candidate]})
    assert route is not None
    config.prep.safety_buffer_minutes = buffer_minutes
    event.start = datetime(2026, 11, 1, 2, tzinfo=NYC_TZ)
    event.end = event.start + timedelta(hours=1)
    with (
        patch("commutecompass.resolver.resolve", return_value=resolved_location),
        patch("commutecompass.routing.plan_route", return_value=route),
        patch("commutecompass.planner.now_nyc",
              return_value=datetime(2026, 11, 1, 1, 30, tzinfo=NYC_TZ, fold=0)),
    ):
        result = plan_event(event, config, MagicMock(), MagicMock(), MagicMock())
    assert result.error is None
    assert result.leave_at is not None and result.prep_at is not None
    assert departure.timestamp() - result.leave_at.timestamp() == buffer_minutes * 60
    assert result.leave_at.timestamp() - result.prep_at.timestamp() == config.prep.prep_minutes * 60

def test_plan_event_resolves_location_and_computes_timings(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """plan_event wires resolver + routing, computes leave_at/prep_at correctly."""
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    assert result.error is None
    assert result.route is mock_route
    # event.start = 14:30, travel = 55min (3300s), safety = 5min, prep = 20min
    # leave_at = 14:30 - 55min - 5min = 13:30
    # prep_at  = 13:30 - 20min = 13:10
    assert result.leave_at == nyc_now.replace(hour=13, minute=30, second=0, microsecond=0)
    assert result.prep_at == nyc_now.replace(hour=13, minute=10, second=0, microsecond=0)
    assert result.event.location_resolved is resolved_location


@pytest.mark.parametrize("raw_location", ["", "Outdated workplace"])
@pytest.mark.parametrize("workplace", ["Salt & Straw", "FAO Schwarz"])
def test_override_destination_survives_planning_and_rendering(
    event: Event,
    config: Config,
    mock_route: Route,
    nyc_now: datetime,
    raw_location: str,
    workplace: str,
) -> None:
    from commutecompass.format import format_digest, format_leave_ping

    event.calendar_name = "Work"
    event.location_raw = raw_location
    effective = f"{workplace}, 200 Example St"
    config.location_overrides = [
        LocationOverride(calendar_id=event.calendar_id, location=effective),
    ]
    resolved = ResolvedLocation(
        kind="address", value="200 Example St", source="geocode",
    )
    with patch("commutecompass.resolver.resolve", return_value=resolved) as resolve, \
         patch("commutecompass.routing.plan_route", return_value=mock_route) as route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        plan = plan_event(
            event, config, MagicMock(spec=VenueRegistry), MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    assert resolve.call_args.args[0] == effective
    assert route.call_args.kwargs["destination"] is resolved
    assert plan.event.location_raw == raw_location
    assert event.location_raw == raw_location
    for message in (format_leave_ping(plan), format_digest([plan], [])):
        assert effective in message
        assert "unknown location" not in message
        assert "Outdated workplace" not in message
        if workplace == "FAO Schwarz":
            assert "Salt & Straw" not in message


def test_plan_event_location_unresolved(
    event: Event,
    config: Config,
    nyc_now: datetime,
) -> None:
    """Returns error='location_unresolved' when resolve returns None."""
    with patch("commutecompass.resolver.resolve") as mock_resolve:
        mock_resolve.return_value = None

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    assert result.error == "location_unresolved"
    assert result.route is None
    assert result.leave_at is None
    assert result.prep_at is None


@pytest.mark.parametrize("raw_location", [None, "Microsoft Teams Meeting"])
def test_virtual_event_gets_prep_without_commute(
    event: Event,
    config: Config,
    empty_store: Store,
    raw_location: str | None,
) -> None:
    """Calendar remote events skip resolution and keep the remote prep time."""
    vevent = event.model_copy(update={"location_raw": raw_location, "virtual": True})
    with patch("commutecompass.resolver.resolve") as mock_resolve:
        result = plan_event(
            vevent, config, VenueRegistry([]), empty_store, MagicMock(spec=OpencodeGoClient),
        )
    mock_resolve.assert_not_called()
    assert result.error is None
    assert result.route is None
    assert result.leave_at is None
    assert result.prep_at == vevent.start - timedelta(
        minutes=config.prep.virtual_prep_minutes
    )


def test_physical_override_routes_even_when_alias_looks_remote(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
    empty_store: Store,
) -> None:
    event.location_raw = "Phone call"
    event.virtual = True
    config.location_overrides = [LocationOverride(calendar_id=event.calendar_id, location="Zoom")]
    venues = VenueRegistry([VenueEntry(aliases=["Zoom"], resolves_to=resolved_location)])
    with (
        patch("commutecompass.routing.plan_route", return_value=mock_route) as route,
        patch("commutecompass.planner.now_nyc", return_value=nyc_now),
    ):
        plan = plan_event(event, config, venues, empty_store, MagicMock(spec=OpencodeGoClient))

    assert plan.error is None
    assert plan.leave_at is not None
    assert plan.event.virtual is False
    assert plan.event.calendar_virtual is True
    assert plan.event.location_raw == "Phone call"
    assert plan.event.location_effective == "Zoom"
    assert route.call_args.kwargs["destination"] == resolved_location


@pytest.mark.parametrize("kind", ["venue", "zone"])
def test_named_place_keeps_commute_for_calendar_remote_label(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
    empty_store: Store,
    kind: str,
) -> None:
    raw = "Online"
    event.location_raw = raw
    event.virtual = True
    venues = VenueRegistry([])
    zones = None
    if kind == "venue":
        venues = VenueRegistry([VenueEntry(aliases=[raw], resolves_to=resolved_location)])
        expected_destination = resolved_location
    else:
        zone = ZoneInfo(name=raw, lat=40.7128, lon=-74.006)
        zones = {"online": zone}
        expected_destination = ResolvedLocation(
            kind="address", value=zone.name, lat=zone.lat, lon=zone.lon, source="ha_zone",
        )
    llm = MagicMock(spec=OpencodeGoClient)
    with (
        patch("commutecompass.routing.plan_route", return_value=mock_route) as route,
        patch("commutecompass.planner.now_nyc", return_value=nyc_now),
    ):
        plan = plan_event(event, config, venues, empty_store, llm, ha_zones=zones)

    assert plan.error is None
    assert plan.event.virtual is False
    assert plan.leave_at is not None
    assert route.call_args.kwargs["destination"] == expected_destination
    llm.resolve_location.assert_not_called()


def test_forgetting_remote_rule_restores_calendar_commute_from_stored_event(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
    empty_store: Store,
) -> None:
    day_start = nyc_now.replace(hour=2)
    clarification.observe(
        empty_store, [Plan(event=event, error="location_unresolved")],
        day_start, day_start + timedelta(days=1), nyc_now,
    )
    (question,) = clarification.questions(empty_store, nyc_now)
    rule = clarification.answer(empty_store, question.code, event, "once", None, nyc_now)

    assert event.location_raw is not None
    venues = VenueRegistry([VenueEntry(aliases=[event.location_raw], resolves_to=resolved_location)])
    llm = MagicMock(spec=OpencodeGoClient)
    with (
        patch("commutecompass.routing.plan_route", return_value=mock_route) as route,
        patch("commutecompass.planner.now_nyc", return_value=nyc_now),
    ):
        remote = plan_event(event, config, venues, empty_store, llm)
        assert remote.event.virtual is True
        assert remote.prep_at is not None
        assert remote.leave_at is None
        route.assert_not_called()

        empty_store.upsert_plan(remote)
        stored = empty_store.get_plan(event.id)
        assert stored is not None
        clarification.forget_rule(empty_store, rule.id, rule.revision, nyc_now)
        restored = plan_event(stored.event, config, venues, empty_store, llm)

    assert restored.error is None
    assert restored.event.virtual is False
    assert restored.event.location_raw == event.location_raw
    assert restored.leave_at is not None
    assert route.call_args.kwargs["destination"] == resolved_location


def test_plan_event_too_imminent_when_leave_in_past(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """When ``leave_at`` falls before ``now_nyc()``, surface a too_imminent error.

    Otherwise the digest silently stores a Plan with past times that will
    never fire — the user only finds out by missing the event.
    """
    # Push "now" past the computed leave_at (event 14:30, travel 55min, buffer
    # 5min → leave_at 13:30; setting now = 14:00 puts leave_at in the past).
    later = nyc_now.replace(hour=14, minute=0)

    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=later):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    assert result.error == "too_imminent"
    # Times are still populated for diagnostic display, just flagged.
    assert result.leave_at is not None
    assert result.prep_at is not None


def test_plan_event_no_route(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    nyc_now: datetime,
) -> None:
    """Returns error='no_route' only when live routing AND every fallback fail."""
    store = MagicMock()
    store.get_cached_route.return_value = None
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.routing.estimate_route", return_value=None):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = None

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            store,
            MagicMock(spec=OpencodeGoClient),
        )

    assert result.error == "no_route"
    assert result.route is None
    assert result.leave_at is None
    assert result.prep_at is None


def test_plan_event_reuses_cached_route_when_live_routing_down(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """When the Directions call fails, the last good cached route still plans the day."""
    store = MagicMock()
    store.get_cached_route.return_value = mock_route.model_copy()
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route", return_value=None), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location

        result = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert result.error is None
    assert result.route is not None
    assert result.route.approximate is True
    assert result.route.from_cache is True
    assert route_timing(result.route).depart_at is None
    assert route_timing(result.route).arrive_at is None
    assert result.leave_at is not None
    store.get_cached_route.assert_called_once()


_IDENTITY: dict[str, Any] = {
    "gtfs_trip_id": "087600_N..S36R", "gtfs_route_id": "C", "gtfs_start_date": "20250512",
    "gtfs_start_time": "13:40:00", "gtfs_boarding_stop_id": "A41N",
    "gtfs_boarding_stop_sequence": 10, "gtfs_direction_id": 0,
    "gtfs_provenance": GtfsProvenance(
        source="gtfs_bridge", feed_kind="supplemented", feed_version="test",
        feed_sha256="0" * 64, validated_at=datetime(2025, 5, 12, 8, tzinfo=NYC_TZ),
    ),
}


def _with_identity(route: Route, **flags: bool) -> Route:
    legs = [leg.model_copy(update=_IDENTITY) if leg.mode == "TRANSIT" else leg
            for leg in route.legs]
    return route.model_copy(update={"legs": legs, **flags})


def _assert_no_identity(route: Route) -> None:
    for leg in route.legs:
        for name in _IDENTITY:
            assert getattr(leg, name) is None, name


@pytest.mark.parametrize("source", ["cache", "estimate"])
def test_plan_event_strips_gtfs_identity_from_fallback_routes(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
    source: str,
) -> None:
    """Fallback routes never carry identity into realtime matching or the store."""
    store = MagicMock()
    identity_route = _with_identity(mock_route)
    store.get_cached_route.return_value = identity_route if source == "cache" else None
    estimated = _with_identity(mock_route, approximate=True)
    seen: list[Route] = []

    def capture(route: Route, *args: Any, **kwargs: Any) -> Any:
        seen.append(route)
        return RealtimeDelay(0, None)

    with patch("commutecompass.resolver.resolve", return_value=resolved_location), \
         patch("commutecompass.routing.plan_route", return_value=None), \
         patch("commutecompass.routing.estimate_route", return_value=estimated), \
         patch("commutecompass.realtime.realtime_delay", side_effect=capture), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        result = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert result.route is not None and result.route.approximate is True
    assert result.route.from_cache is (source == "cache")
    _assert_no_identity(result.route)
    assert len(seen) == 1
    _assert_no_identity(seen[0])
    # Non-identity leg data survives the strip.
    assert [leg.line for leg in result.route.legs] == [leg.line for leg in mock_route.legs]
    # The caller's object is not mutated.
    assert identity_route.legs[1].gtfs_provenance is not None


def test_plan_event_keeps_gtfs_identity_on_live_route(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    store = MagicMock()
    live = _with_identity(mock_route)
    with patch("commutecompass.resolver.resolve", return_value=resolved_location), \
         patch("commutecompass.routing.plan_route", return_value=live), \
         patch("commutecompass.realtime.realtime_delay", return_value=RealtimeDelay(0, None)), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        result = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert result.route is not None
    assert result.route.legs[1].gtfs_trip_id == _IDENTITY["gtfs_trip_id"]
    assert result.route.legs[1].gtfs_provenance == _IDENTITY["gtfs_provenance"]


def test_plan_event_falls_back_to_distance_estimate(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    nyc_now: datetime,
) -> None:
    """No live route and no cache → a coarse distance estimate keeps alarms alive."""
    store = MagicMock()
    store.get_cached_route.return_value = None
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route", return_value=None), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location  # has lat/lon

        result = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert result.error is None
    assert result.route is not None
    assert result.route.approximate is True
    assert result.route.total_duration_seconds > 0


def test_plan_event_applies_weather_buffer(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """When weather is enabled and rain is forecast, leave_at moves earlier."""
    config.weather.enabled = True
    config.weather.rain_buffer_minutes = 15
    store = MagicMock()
    with patch("commutecompass.resolver.resolve", return_value=resolved_location), \
         patch("commutecompass.routing.plan_route", return_value=mock_route), \
         patch("commutecompass.weather._fetch_forecast") as mock_fetch, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        # Forecast hour matching event.start (14:00) shows likely rain.
        hour = int(event.start.replace(minute=0, second=0, microsecond=0).timestamp())
        mock_fetch.return_value = {
            "time": [hour],
            "precipitation": [1.0],
            "precipitation_probability": [90],
            "snowfall": [0.0],
        }
        with_weather = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    config.weather.enabled = False
    with patch("commutecompass.resolver.resolve", return_value=resolved_location), \
         patch("commutecompass.routing.plan_route", return_value=mock_route), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        without_weather = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert with_weather.weather_buffer_minutes == 15
    assert with_weather.weather_reason == "rain"
    assert without_weather.weather_buffer_minutes == 0
    # 15 extra buffer minutes ⇒ leave 15 minutes earlier.
    assert with_weather.leave_at is not None and without_weather.leave_at is not None
    delta = (without_weather.leave_at - with_weather.leave_at).total_seconds() / 60
    assert 14.5 < delta < 15.5


def test_plan_event_applies_realtime_buffer(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """A real-time delay on the boarding line moves leave_at earlier and is surfaced."""
    from commutecompass.realtime import RealtimeDelay

    store = MagicMock()
    with patch("commutecompass.resolver.resolve", return_value=resolved_location), \
         patch("commutecompass.routing.plan_route", return_value=mock_route), \
         patch(
             "commutecompass.realtime.realtime_delay",
             return_value=RealtimeDelay(8, "C running ~8 min late"),
         ), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        with_rt = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    with patch("commutecompass.resolver.resolve", return_value=resolved_location), \
         patch("commutecompass.routing.plan_route", return_value=mock_route), \
         patch("commutecompass.realtime.realtime_delay", return_value=RealtimeDelay(0, None)), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        without_rt = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert with_rt.realtime_buffer_minutes == 8
    assert with_rt.realtime_reason == "C running ~8 min late"
    assert without_rt.realtime_buffer_minutes == 0
    assert with_rt.realtime_reason is None or without_rt.realtime_reason is None
    assert with_rt.leave_at is not None and without_rt.leave_at is not None
    delta = (without_rt.leave_at - with_rt.leave_at).total_seconds() / 60
    assert 7.5 < delta < 8.5


def test_plan_event_caches_live_route(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """A successful live route is written to the cache for future fallback use."""
    store = MagicMock()
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route", return_value=mock_route), \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location

        result = plan_event(
            event, config, MagicMock(spec=VenueRegistry), store, MagicMock(spec=OpencodeGoClient)
        )

    assert result.error is None
    assert result.route is not None
    assert result.route.approximate is False
    store.cache_route.assert_called_once()


def test_plan_event_mode_override(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """mode_override parameter is passed through to plan_route."""
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
            mode_override="driving",
        )

    # Verify driving was passed to plan_route
    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "driving"
    assert result.error is None


def test_plan_event_uses_event_mode_override(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
) -> None:
    """Falls back to event.mode_override when no explicit override provided."""
    event.mode_override = "walking"

    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route:
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "walking"


def test_plan_event_updates_event_with_resolved_location(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
) -> None:
    """Returned Plan has event with location_resolved populated."""
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route:
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    assert result.event.location_resolved is resolved_location
    assert result.event.location_resolved.kind == "address"


def test_plan_event_timezone_aware_arithmetic(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    nyc_now: datetime,
) -> None:
    """Timings are timezone-aware (preserve tzinfo on subtraction)."""
    # Use a route with known duration: 1 hour = 3600s
    one_hour_route = Route(
        legs=[
            TransitLeg(
                mode="TRANSIT",
                system="MTA Subway",
                line="C",
                headsign="Fulton St",
                depart_at=nyc_now.replace(hour=13, minute=0),
                arrive_at=nyc_now.replace(hour=14, minute=0),
                duration_seconds=3600,
                summary="C train",
            ),
        ],
        depart_at=nyc_now.replace(hour=13, minute=0),
        arrive_at=nyc_now.replace(hour=14, minute=0),
        total_duration_seconds=3600,
        transfers=0,
    )

    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route:
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = one_hour_route

        result = plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    assert result.leave_at is not None
    assert result.prep_at is not None
    assert result.leave_at.tzinfo is not None
    assert result.prep_at.tzinfo is not None
    assert result.leave_at.tzinfo == NYC_TZ
    assert result.prep_at.tzinfo == NYC_TZ


def test_plan_event_default_mode_is_transit(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
) -> None:
    """When neither override nor event mode is set, defaults to transit."""
    assert event.mode_override is None

    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route:
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "transit"


# ── Location Override tests ─────────────────────────────────────────────────────

def test_get_effective_location_no_overrides(event: Event, config: Config) -> None:
    """When no overrides exist, returns event.location_raw."""
    assert config.location_overrides == []
    result = get_effective_location(event, config)
    assert result == event.location_raw


def test_get_effective_location_calendar_only_match(event: Event, config: Config) -> None:
    """Override applies when calendar_id matches and no title_contains set."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="test-cal",
            location="200 Example St, New York, NY 10001",
        ),
    ]
    result = get_effective_location(event, config)
    assert result == "200 Example St, New York, NY 10001"


def test_get_effective_location_title_contains_match(event: Event, config: Config) -> None:
    """Override applies when calendar_id matches AND title contains substring."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="test-cal",
            title_contains="Example",
            location="200 Example St, New York, NY 10001",
        ),
    ]
    result = get_effective_location(event, config)
    assert result == "200 Example St, New York, NY 10001"


def test_get_effective_location_title_contains_case_insensitive(event: Event, config: Config) -> None:
    """title_contains match is case-insensitive."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="test-cal",
            title_contains="example class",
            location="200 Example St, New York, NY 10001",
        ),
    ]
    result = get_effective_location(event, config)
    assert result == "200 Example St, New York, NY 10001"


def test_get_effective_location_no_override_calendar_mismatch(event: Event, config: Config) -> None:
    """No override when calendar_id does not match."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="other-cal",
            location="200 Example St, New York, NY 10001",
        ),
    ]
    result = get_effective_location(event, config)
    assert result == event.location_raw


def test_get_effective_location_no_override_title_mismatch(event: Event, config: Config) -> None:
    """No override when title_contains is set but title does not contain it."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="test-cal",
            title_contains="Yoga",
            location="200 Example St, New York, NY 10001",
        ),
    ]
    result = get_effective_location(event, config)
    assert result == event.location_raw


def test_get_effective_location_first_matching_override_wins(event: Event, config: Config) -> None:
    """When multiple overrides match, the first one in the list applies."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="test-cal",
            title_contains="Example",
            location="First Match",
        ),
        LocationOverride(
            calendar_id="test-cal",
            location="Second Match",
        ),
    ]
    result = get_effective_location(event, config)
    assert result == "First Match"


def test_plan_event_uses_location_override(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
) -> None:
    """plan_event passes override location to resolver when match is found."""
    config.location_overrides = [
        LocationOverride(
            calendar_id="test-cal",
            title_contains="Example",
            location="200 Example St, New York, NY 10001",
        ),
    ]
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route:
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    mock_resolve.assert_called_once()
    call_args = mock_resolve.call_args
    assert call_args[0][0] == "200 Example St, New York, NY 10001"


def test_plan_event_no_override_uses_event_location(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
) -> None:
    """Without a matching override, plan_event uses event.location_raw."""
    assert config.location_overrides == []
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route:
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    mock_resolve.assert_called_once()
    call_args = mock_resolve.call_args
    assert call_args[0][0] == event.location_raw


# ── effective_origin tests ────────────────────────────────────────────────────


def _ha_enabled_config(base: Config) -> Config:
    return base.model_copy(
        update={
            "home_assistant": HomeAssistantConfig(
                enabled=True,
                base_url="http://ha",
                entity_id="device_tracker.iphone",
                home_zone="home",
                max_age_minutes=30,
            )
        }
    )


def test_effective_origin_returns_explicit_override(config: Config) -> None:
    from commutecompass.models import Origin as ModelOrigin

    override = ModelOrigin(address="ovr", lat=1.0, lon=2.0)
    store = MagicMock()
    result = effective_origin(config, store, override=override)
    assert result is override
    store.get_current_location.assert_not_called()


def test_effective_origin_returns_config_when_ha_disabled(config: Config) -> None:
    store = MagicMock()
    result = effective_origin(config, store)
    assert result.lat == config.origin.lat
    assert result.lon == config.origin.lon
    store.get_current_location.assert_not_called()


def test_effective_origin_returns_config_when_no_current_location(config: Config) -> None:
    cfg = _ha_enabled_config(config)
    store = MagicMock()
    store.get_current_location.return_value = None
    result = effective_origin(cfg, store)
    assert result.lat == cfg.origin.lat
    assert result.subway_station == cfg.origin.subway_station


def test_effective_origin_returns_config_when_zone_is_home(config: Config) -> None:
    from commutecompass.timeutil import now_nyc

    cfg = _ha_enabled_config(config)
    store = MagicMock()
    store.get_current_location.return_value = CurrentLocation(
        lat=1.0, lon=2.0, zone="home", captured_at=now_nyc()
    )
    result = effective_origin(cfg, store)
    assert result.lat == cfg.origin.lat
    assert result.subway_station == cfg.origin.subway_station


def test_effective_origin_uses_live_coords_when_away(config: Config) -> None:
    from commutecompass.timeutil import now_nyc

    cfg = _ha_enabled_config(config)
    store = MagicMock()
    store.get_current_location.return_value = CurrentLocation(
        lat=40.7128, lon=-74.006, zone="not_home", captured_at=now_nyc()
    )
    result = effective_origin(cfg, store)
    assert result.lat == 40.7128
    assert result.lon == -74.006
    # Built without station hints
    assert result.subway_station == ""
    assert result.lirr_station == ""


def test_effective_origin_home_match_is_case_insensitive(config: Config) -> None:
    """HA returns the zone friendly_name (e.g. "Home"); config uses slug ("home")."""
    from commutecompass.timeutil import now_nyc

    cfg = _ha_enabled_config(config)
    store = MagicMock()
    store.get_current_location.return_value = CurrentLocation(
        lat=1.0, lon=2.0, zone="Home", captured_at=now_nyc()
    )
    result = effective_origin(cfg, store)
    assert result.lat == cfg.origin.lat
    assert result.subway_station == cfg.origin.subway_station


def test_effective_origin_returns_zone_origin_when_zone_matches(config: Config) -> None:
    from commutecompass.timeutil import now_nyc

    cfg = config.model_copy(
        update={
            "home_assistant": HomeAssistantConfig(
                enabled=True,
                base_url="http://ha",
                entity_id="person.finn",
                home_zone="home",
                max_age_minutes=30,
                zone_origins=[
                    ZoneOrigin(
                        zone="Work",
                        address="200 W Street, NY",
                        lat=40.7346,
                        lon=-74.0055,
                        subway_station="34 St-Penn Station",
                    ),
                ],
            )
        }
    )
    store = MagicMock()
    store.get_current_location.return_value = CurrentLocation(
        lat=40.7346, lon=-74.0055, zone="Work", captured_at=now_nyc()
    )
    result = effective_origin(cfg, store)
    assert result.address == "200 W Street, NY"
    assert result.lat == 40.7346
    assert result.subway_station == "34 St-Penn Station"


def test_effective_origin_zone_origin_match_is_case_insensitive(config: Config) -> None:
    from commutecompass.timeutil import now_nyc

    cfg = config.model_copy(
        update={
            "home_assistant": HomeAssistantConfig(
                enabled=True,
                base_url="http://ha",
                entity_id="person.finn",
                zone_origins=[
                    ZoneOrigin(
                        zone="cap21",
                        address="18 Bridge St, NY",
                        lat=40.7062,
                        lon=-74.0124,
                    ),
                ],
            )
        }
    )
    store = MagicMock()
    store.get_current_location.return_value = CurrentLocation(
        lat=40.7062, lon=-74.0124, zone="CAP21", captured_at=now_nyc()
    )
    result = effective_origin(cfg, store)
    assert result.address == "18 Bridge St, NY"


def test_effective_origin_rejects_low_accuracy_fix(config: Config) -> None:
    from commutecompass.timeutil import now_nyc

    cfg = config.model_copy(
        update={
            "home_assistant": HomeAssistantConfig(
                enabled=True,
                base_url="http://ha",
                entity_id="person.finn",
                home_zone="home",
                max_age_minutes=30,
                min_gps_accuracy_meters=200,
            )
        }
    )
    store = MagicMock()
    store.get_current_location.return_value = CurrentLocation(
        lat=40.7128,
        lon=-74.006,
        zone="not_home",
        captured_at=now_nyc(),
        accuracy_m=1500.0,
    )
    result = effective_origin(cfg, store)
    # Bad fix → fall back to config.origin (with station hints)
    assert result.lat == cfg.origin.lat
    assert result.subway_station == cfg.origin.subway_station


# ── Mode Override tests ─────────────────────────────────────────────────────────

def test_get_effective_mode_no_overrides(config: Config) -> None:
    """With no mode_overrides configured, returns None (caller defaults)."""
    assert config.mode_overrides == []
    assert get_effective_mode("200 Example St, New York, NY 10001", config) is None


def test_get_effective_mode_substring_match_case_insensitive(config: Config) -> None:
    """A case-insensitive substring match returns the configured mode."""
    config.mode_overrides = [
        ModeOverride(location_contains="example st", mode="bicycling"),
    ]
    assert get_effective_mode("200 Example St, New York, NY 10001", config) == "bicycling"


def test_get_effective_mode_no_match(config: Config) -> None:
    """A non-matching location returns None."""
    config.mode_overrides = [
        ModeOverride(location_contains="Brooklyn Navy Yard", mode="bicycling"),
    ]
    assert get_effective_mode("200 Example St, New York, NY 10001", config) is None


def test_get_effective_mode_first_match_wins(config: Config) -> None:
    """When multiple rules match, the first one in the list applies."""
    config.mode_overrides = [
        ModeOverride(location_contains="Example", mode="bicycling"),
        ModeOverride(location_contains="Example St", mode="driving"),
    ]
    assert get_effective_mode("200 Example St, New York, NY 10001", config) == "bicycling"


def test_get_effective_mode_empty_location(config: Config) -> None:
    """An empty/None effective location never matches."""
    config.mode_overrides = [
        ModeOverride(location_contains="Example", mode="bicycling"),
    ]
    assert get_effective_mode("", config) is None


def test_plan_event_uses_mode_override_config(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """A matching mode_override forces the mode passed to plan_route."""
    # event.location_raw == "200 Example St, New York, NY 10001"
    config.mode_overrides = [
        ModeOverride(location_contains="Example St", mode="bicycling"),
    ]
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "bicycling"


def test_plan_event_cli_override_beats_mode_override_config(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """An explicit CLI mode_override takes precedence over a config rule."""
    config.mode_overrides = [
        ModeOverride(location_contains="Example St", mode="bicycling"),
    ]
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
            mode_override="driving",
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "driving"


def test_plan_event_event_mode_override_beats_config(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """event.mode_override takes precedence over a matching config rule."""
    event.mode_override = "walking"
    config.mode_overrides = [
        ModeOverride(location_contains="Example St", mode="bicycling"),
    ]
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "walking"


def test_plan_event_no_mode_match_defaults_transit(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """With no matching rule and no other override, mode defaults to transit."""
    config.mode_overrides = [
        ModeOverride(location_contains="Somewhere Else", mode="bicycling"),
    ]
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "transit"


def test_plan_event_mode_override_matches_post_location_override(
    event: Event,
    config: Config,
    resolved_location: ResolvedLocation,
    mock_route: Route,
    nyc_now: datetime,
) -> None:
    """Mode rule matches the effective location (after location_overrides)."""
    # The raw event location wouldn't match, but the location_override remaps it
    # to an address that does — proving the two features compose.
    event.location_raw = "Location available once RSVP'd"
    config.location_overrides = [
        LocationOverride(calendar_id="test-cal", location="500 Bike Lane, NY"),
    ]
    config.mode_overrides = [
        ModeOverride(location_contains="Bike Lane", mode="bicycling"),
    ]
    with patch("commutecompass.resolver.resolve") as mock_resolve, \
         patch("commutecompass.routing.plan_route") as mock_plan_route, \
         patch("commutecompass.planner.now_nyc", return_value=nyc_now):
        mock_resolve.return_value = resolved_location
        mock_plan_route.return_value = mock_route

        plan_event(
            event,
            config,
            MagicMock(spec=VenueRegistry),
            MagicMock(),
            MagicMock(spec=OpencodeGoClient),
        )

    _, kwargs = mock_plan_route.call_args
    assert kwargs["mode"] == "bicycling"
