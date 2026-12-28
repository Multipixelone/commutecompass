# Commute Planning Specification

## Purpose

Define how one calendar event becomes a commute plan: whether it needs travel, where the journey starts, which route is used, when to prepare and leave, and how planning degrades when live data is missing. Location resolution internals, GTFS identity and delay measurement, and job scheduling, notification dispatch and persistence are outside this capability.

## Requirements

### Requirement: Destination classification
The planner SHALL decide an event's destination in this order: the first matching configured location override, the user's clarification rule, then the calendar's own location and remote classification. The raw calendar location and original calendar classification SHALL be preserved.

#### Scenario: Override text looks remote
- **WHEN** a configured location override matches an event the calendar marks as remote
- **THEN** the event is planned as a physical commute to the override location

#### Scenario: Remote label names a known place
- **WHEN** the calendar marks an event as remote, no override or rule applies, and its location names a configured venue or Home Assistant zone
- **THEN** the event is planned as a physical commute

#### Scenario: Clarification rule is forgotten
- **WHEN** a stored event was planned as remote because of a rule and that rule has since been removed
- **THEN** replanning starts from the original calendar classification

### Requirement: Remote event preparation
The planner SHALL give a remote event only a preparation time, `prep.virtual_prep_minutes` (default 15) before its start, without resolving a location or requesting a route.

#### Scenario: Video call
- **WHEN** an event is classified as remote
- **THEN** the plan has a preparation time, no route, no leave time and no error

### Requirement: Origin selection
The planner SHALL choose the origin in this order: an explicit override, a configured origin for the tracked zone, the configured home origin when the tracker is in the home zone, fresh tracked coordinates, then the configured origin. Zone names SHALL match case-insensitively.

#### Scenario: Tracker data is unusable
- **WHEN** no explicit override is given and tracking is disabled, has no location within `home_assistant.max_age_minutes`, or reports accuracy worse than a non-zero `home_assistant.min_gps_accuracy_meters`
- **THEN** the configured origin is used

#### Scenario: Tracker is away from known zones
- **WHEN** a fresh, sufficiently accurate location is in neither a configured origin zone nor the home zone
- **THEN** its coordinates are used without station hints

### Requirement: Travel mode selection
The planner SHALL choose the travel mode in this order: the caller's override, the event's override, the first configured rule whose text appears in the effective location, then transit.

#### Scenario: Several modes apply
- **WHEN** a caller override, an event override and a location rule are all present
- **THEN** the caller override is used

#### Scenario: Rule matches an overridden location
- **WHEN** a location override changes the destination and a mode rule matches the new location
- **THEN** the mode rule applies, ignoring letter case

### Requirement: Live route selection
Live routing SHALL request alternatives arriving by the event start and select the usable alternative with the lowest score of walking seconds plus 180 seconds per transfer plus 0.1 times total duration in seconds. Malformed alternatives SHALL be skipped.

#### Scenario: Equal duration alternatives
- **WHEN** one extra transfer saves 179 seconds of walking at equal total duration
- **THEN** the direct trip wins; if the saving is 181 seconds the transfer wins

#### Scenario: One alternative is malformed
- **WHEN** a nested boarding step cannot be parsed in one alternative but another is usable
- **THEN** the broken trip is rejected rather than scored as walking only, and the usable trip retains its original provider index

#### Scenario: Walk between two trains
- **WHEN** a walking step separates two transit steps
- **THEN** the change counts as one transfer

#### Scenario: Live routing yields nothing
- **WHEN** the API key is missing, the request fails, the status is not `OK`, or no alternative is usable
- **THEN** live routing returns no route and the planner uses its fallbacks

### Requirement: Trusted route timing
Route timing SHALL come only from the selected alternative. Missing, non-numeric, non-finite, non-positive or unrepresentable timestamps SHALL be treated as unknown, not as a schedule.

#### Scenario: Both endpoints are valid
- **WHEN** the selected alternative has valid departure and arrival times in order
- **THEN** duration is the elapsed time between them, including waits between legs

#### Scenario: An endpoint is invalid
- **WHEN** an overall endpoint is invalid but the declared leg durations are valid
- **THEN** the declared duration is used and the invalid endpoint stays unknown

#### Scenario: Endpoints are reversed
- **WHEN** arrival precedes departure
- **THEN** both endpoints are unknown and only the declared duration is used

#### Scenario: Older saved route is ambiguous
- **WHEN** a saved route does not record its selected alternative and several alternatives match with different timing
- **THEN** no departure or arrival is reported, and duration is reported only if the matches agree on it

### Requirement: Route fallback
When live routing yields no route, the planner SHALL use a cached route no more than 30 days old, then a distance-based estimate. Both SHALL be marked approximate, and a cached route SHALL also be marked as coming from the cache.

#### Scenario: Live route succeeds
- **WHEN** live routing returns a route
- **THEN** it replaces the cached route for that destination, mode and origin, with origin coordinates rounded to four decimal places

#### Scenario: Cached route is available
- **WHEN** live routing yields nothing and a fresh cached route matches the origin, destination and mode
- **THEN** the plan uses the cached duration but not its historical departure or arrival times

#### Scenario: Estimate is needed
- **WHEN** there is no live or cached route and the destination has coordinates
- **THEN** duration is estimated from straight-line distance plus 30%, at 18 km/h for transit, 25 for driving, 14 for bicycling or 4.8 for walking, with a minimum of 60 seconds

#### Scenario: No fallback is possible
- **WHEN** there is no live or cached route and the destination has no coordinates
- **THEN** the plan has error `no_route` and no leave or preparation time

### Requirement: Fallback routes carry no GTFS identity
The planner SHALL remove all GTFS identity and provenance from cached and approximate routes before measuring real-time delay.

#### Scenario: Cached route had validated identity
- **WHEN** a cached route containing GTFS identity is reused
- **THEN** every leg in the resulting plan has no GTFS identity or provenance

### Requirement: Leave and preparation times
The planner SHALL set leave time to the route departure minus the safety, weather and real-time buffers, and preparation time to leave time minus `prep.prep_minutes`. The plan SHALL keep the unbuffered departure and the total buffer. Subtraction SHALL use elapsed time across daylight-saving changes.

#### Scenario: Scheduled train arrives early
- **WHEN** a live route has a valid departure and arrives well before the event starts
- **THEN** leave time is based on the route departure, not on event start minus duration

#### Scenario: No current departure time
- **WHEN** the route is approximate or has no valid overall departure
- **THEN** departure is event start minus route duration

#### Scenario: Buffer crosses the repeated autumn hour
- **WHEN** a 30-minute buffer spans a daylight-saving change
- **THEN** leave time is exactly 30 elapsed minutes before departure

### Requirement: Planning errors
The planner SHALL report unusable plans with `location_unresolved`, `no_route` or `too_imminent`.

#### Scenario: Location cannot be resolved
- **WHEN** a physical event's location does not resolve
- **THEN** the plan has error `location_unresolved` and no route or times

#### Scenario: Leave time has passed
- **WHEN** the computed leave time is earlier than now
- **THEN** the plan has error `too_imminent` and keeps its route, times and buffers for display

### Requirement: Weather buffer
When `weather.enabled` is true (default false), the planner SHALL add a precipitation buffer using the forecast at the origin for the hour containing the event start. Snow SHALL take precedence over rain. Weather failures SHALL add no buffer and SHALL NOT fail the plan.

#### Scenario: Snow is forecast
- **WHEN** the matching hour has snowfall above zero
- **THEN** `weather.snow_buffer_minutes` (default 20) is added with reason `snow`

#### Scenario: Rain is likely
- **WHEN** there is no snowfall, and precipitation is above zero or its probability is at least `weather.precip_probability_threshold` (default 50)
- **THEN** `weather.rain_buffer_minutes` (default 10) is added with reason `rain`

#### Scenario: Forecast is unusable
- **WHEN** the request fails, the hour is absent, or a value is not finite
- **THEN** the weather buffer is zero

#### Scenario: Repeated autumn hour
- **WHEN** two forecast hours share the same New York wall time
- **THEN** the forecast is matched by UTC hour

### Requirement: Real-time buffer
The planner SHALL add only the non-negative minutes returned by real-time delay measurement, so real-time data never moves a leave time later.

#### Scenario: Boarding train is late
- **WHEN** delay measurement returns eight minutes
- **THEN** leave and preparation times are eight minutes earlier, and the plan records the minutes and reason

#### Scenario: Delay is unknown
- **WHEN** delay measurement cannot confirm a delay
- **THEN** the real-time buffer is zero and planning continues

### Requirement: New York planning day
Time helpers SHALL use `America/New_York`, treating naive input as New York local time. By default a planning day SHALL run from 04:00 inclusive to the next local 04:00 exclusive.

#### Scenario: Event before 04:00
- **WHEN** a time falls at 03:59 local
- **THEN** it belongs to the previous planning day

#### Scenario: Daylight-saving day
- **WHEN** a planning day contains a clock change
- **THEN** both edges remain at 04:00 local, even though the day is not 24 hours long

#### Scenario: Overnight quiet hours
- **WHEN** a quiet-hours window starts later in the day than it ends
- **THEN** it is treated as spanning midnight, with both endpoints included

## Evidence

This baseline comes from static inspection. No tests were run for it.

**Implementation**

- `src/commutecompass/planner.py`: `classify_event`, `remote_plan`, `effective_origin`, `get_effective_mode`, `strip_gtfs_identity`, `routed_plan`, `plan_event`
- `src/commutecompass/routing.py`: `plan_route`, `_parse_route`, `route_timing`, `estimate_route`, `route_cache_key`
- `src/commutecompass/weather.py`, `src/commutecompass/timeutil.py`, `src/commutecompass/models.py`
- `src/commutecompass/config.py`: `PrepConfig`, `WeatherConfig`, `HomeAssistantConfig`
- `src/commutecompass/store.py`: `cache_route`, `get_cached_route`

**Tests**

- Classification and remote events, `tests/test_planner.py`: `test_physical_override_routes_even_when_alias_looks_remote`, `test_named_place_keeps_commute_for_calendar_remote_label`, `test_forgetting_remote_rule_restores_calendar_commute_from_stored_event`, `test_virtual_event_gets_prep_without_commute`
- Origin and mode, `tests/test_planner.py`: `test_effective_origin_returns_explicit_override`, `test_effective_origin_rejects_low_accuracy_fix`, `test_effective_origin_uses_live_coords_when_away`, `test_plan_event_cli_override_beats_mode_override_config`, `test_plan_event_mode_override_matches_post_location_override`
- Timing and errors, `tests/test_planner.py`: `test_plan_respects_selected_transit_departure`, `test_duration_based_planning_without_current_schedule`, `test_scheduled_buffers_use_elapsed_minutes_across_dst`, `test_plan_event_too_imminent_when_leave_in_past`, `test_plan_event_location_unresolved`, `test_plan_event_no_route`
- Fallback and buffers, `tests/test_planner.py`: `test_plan_event_caches_live_route`, `test_plan_event_reuses_cached_route_when_live_routing_down`, `test_plan_event_falls_back_to_distance_estimate`, `test_plan_event_strips_gtfs_identity_from_fallback_routes`, `test_plan_event_applies_weather_buffer`, `test_plan_event_applies_realtime_buffer`
- Routing, `tests/test_routing.py`: `test_transfer_worth_three_minutes_walking`, `test_malformed_nested_step_preserves_alternative`, `test_transfer_count_includes_walking_transfer`, `test_selected_route_timing`, `test_invalid_overall_endpoint_retains_declared_duration`, `test_reversed_provider_endpoints_are_duration_only`, `test_ambiguous_legacy_route_has_no_schedule`, `test_parse_route_skips_malformed_shapes`, `test_estimate_route_none_without_destination_coords`
- Route cache, `tests/test_store.py`: `test_cache_route_round_trip`, `test_cache_route_keeps_latest`, `test_get_cached_route_respects_max_age`
- Weather, `tests/test_weather.py`: `test_snow_takes_priority_and_uses_snow_buffer`, `test_rain_by_probability`, `test_fetch_error_swallowed`, `test_malformed_forecast_numeric_values_fail_clear`, `test_fall_back_forecast_distinguishes_repeated_hour`
- Time, `tests/test_timeutil.py`: `TestLogicalDayBoundsNyc`, `TestIsWithinQuietHours`

**Known mismatch**

- The `weather.py` module description refers to weather around the time the user leaves. The planner uses the hour of the event start, as specified here.
