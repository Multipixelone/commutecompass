# Realtime Transit Specification

## Purpose

Define how CommuteCompass proves which scheduled trip a rider will board, measures that trip's delay, refreshes the static schedule behind that proof, and finds service alerts for a route. Delay matching needs exact trip identity; alert matching uses system, line and time. Job scheduling, replanning, alarm updates and notification dispatch are outside this capability.

## Requirements

### Requirement: GTFS identity provenance
Only the static GTFS bridge SHALL create GTFS boarding identity, and it SHALL set the identity and its provenance together or not at all. Provenance SHALL record the source, feed kind, feed version, feed SHA-256 and a timezone-aware validation time.

#### Scenario: Boarding is validated
- **WHEN** a boarding passes every bridge check
- **THEN** a copied leg receives the trip, route, service date, platform, stop sequence, direction and provenance, and its departure becomes the static scheduled time

#### Scenario: Identity has no provenance
- **WHEN** a saved leg has GTFS identity fields but no provenance
- **THEN** it loads successfully but cannot match a real-time trip

### Requirement: Bridge support set
The bridge SHALL consider only the first transit leg of a live route. That leg SHALL be a New York City Transit subway boarding on a line and station listed in the vendored allowlist, with an exact normalized name and coordinates within the entry's limit.

#### Scenario: Later transit leg
- **WHEN** a route has two transit legs
- **THEN** only the first can receive identity

#### Scenario: Boarding is outside the support set
- **WHEN** the vehicle, agency, line, station name or coordinates do not qualify
- **THEN** the leg receives no identity

#### Scenario: Express variant is not listed
- **WHEN** the line is an express variant without its own allowlist entry
- **THEN** it is not treated as the listed local line

### Requirement: Unique static boarding
The bridge SHALL accept a boarding only when exactly one active static departure on the allowlisted platforms and line is within 30 seconds of the provider's departure time. It SHALL compare absolute instants and use GTFS service days, including times past 24:00 and daylight-saving changes.

#### Scenario: Two departures match
- **WHEN** two active departures fall within the window
- **THEN** the boarding is rejected as ambiguous, without using the headsign or arrival to choose

#### Scenario: Trip runs after midnight
- **WHEN** a 00:30 departure belongs to the previous service day's 24:30 trip
- **THEN** the identity uses the previous service date

#### Scenario: Trip evidence conflicts
- **WHEN** the platform, static direction, trip ID and shape disagree on direction, the real-time trip ID is not unique that day, or the trip repeats a stop
- **THEN** the boarding is rejected

#### Scenario: Stop count is supplied
- **WHEN** the provider supplies a stop count
- **THEN** the matching trip must reach the named arrival station, within the coordinate limit, after that many stops and at exactly the provider's arrival time

### Requirement: Bridge failures do not break routing
A bridge rejection or error SHALL leave the live route unchanged and SHALL be logged.

#### Scenario: Index is unusable
- **WHEN** the index is missing, stale, corrupt or outside its coverage
- **THEN** the route is returned without GTFS identity

#### Scenario: Bridge raises an error
- **WHEN** validation fails unexpectedly
- **THEN** the original route is returned and a warning is logged

### Requirement: Static index validity
A static index SHALL be used only when it has the current schema, was imported no more than 8 days ago and no more than 5 minutes in the future, and covers the current New York date.

#### Scenario: Index passes the age limit
- **WHEN** an index is one second older than 8 days
- **THEN** it is not used

#### Scenario: Index has an older schema
- **WHEN** an index was built with an earlier schema version
- **THEN** it is not used

### Requirement: Static index refresh
`gtfs-refresh` SHALL try the supplemented subway feed first and the regular subway feed if that attempt fails. It SHALL replace the index atomically only after a complete import, so a failed refresh keeps the previous index.

#### Scenario: Supplemented feed fails
- **WHEN** the supplemented feed cannot be downloaded or imported and the regular feed can
- **THEN** the index is built from the regular feed and records that feed kind

#### Scenario: Feed could hide a competing trip
- **WHEN** a required row is truncated, or a relevant trip repeats a stop or sequence or has an invalid time
- **THEN** the whole import fails instead of dropping the trip

#### Scenario: Both feeds fail
- **WHEN** neither feed can be imported and neither failed the allowlist check
- **THEN** the previous index is kept and the command exits 75

#### Scenario: Allowlist does not match
- **WHEN** neither feed can be imported and at least one conflicts with the allowlist's stop IDs, parents, names, coordinates or routes
- **THEN** the previous index is kept and the command exits 78

#### Scenario: Index path is the state database
- **WHEN** the index path refers to the state database, including through a symlink or hard link
- **THEN** the command exits 78 before taking the job lock or downloading

### Requirement: Exact trip matching for delay
Delay SHALL be measured only for the first transit leg and only against exactly one real-time update for the same validated trip. Trip, route, service date, direction and boarding platform SHALL agree. Outside the NYCT rules, stop sequence SHALL also agree. Station names, headsigns and nearby departures SHALL NOT prove a match.

#### Scenario: Another train is closer
- **WHEN** a different trip departs nearer the planned time
- **THEN** it does not affect the measured delay

#### Scenario: Route is cached or estimated
- **WHEN** a route is cached or approximate, even if it contains provenance
- **THEN** the result is `unmatched` with zero minutes and no feed is fetched

#### Scenario: Boarding time is untrusted
- **WHEN** the provider did not supply a valid boarding departure
- **THEN** the result is `unmatched` with zero minutes and no feed is fetched

#### Scenario: Duplicate updates
- **WHEN** two updates match the same boarding
- **THEN** the result is `unmatched`

#### Scenario: Only the station and line match
- **WHEN** fresh departures match the station and line but the leg has no validated trip
- **THEN** they may be returned as information, but the result is `unmatched` with zero minutes

### Requirement: NYCT subway matching
For NYCT subway trips, the platform suffix, trip ID and validated direction SHALL agree, as SHALL the NYCT extension's direction when present. The feed's standard `direction_id` SHALL be ignored. Delay SHALL be predicted departure minus validated scheduled departure.

#### Scenario: Assigned train is late
- **WHEN** a matching assigned trip has a departure six minutes after schedule
- **THEN** the result is `observed` with six minutes, even if the feed omits delay and stop sequence

#### Scenario: Train is not confirmed as assigned
- **WHEN** the NYCT extension is missing, malformed or says the trip is unassigned
- **THEN** no delay is measured

#### Scenario: Supplied fields conflict
- **WHEN** the update supplies a stop sequence or delay that contradicts the validated boarding
- **THEN** the result is `unmatched`

#### Scenario: Only arrival is predicted
- **WHEN** the update has an arrival but no departure
- **THEN** the arrival is not used to measure delay

### Requirement: Generic feed delay
For other feeds, delay SHALL require both a predicted departure and an explicit delay, and departure minus delay SHALL equal the scheduled boarding instant.

#### Scenario: Delay is missing
- **WHEN** an exact match has a departure but no explicit delay
- **THEN** the result is `unmatched`, not on time

### Requirement: Delay result and buffer
Delay measurement SHALL be disabled by default. When enabled, it SHALL round positive delays to minutes, ignore those below `realtime.min_delay_minutes` (default 2) and cap the rest at `realtime.max_buffer_minutes` (default 15). Statuses SHALL distinguish measured service from unavailable, unmatched, not applicable, cancelled and skipped service.

#### Scenario: Train is on time or early
- **WHEN** a matched trip has zero or negative delay
- **THEN** the result is `observed` with zero minutes

#### Scenario: Trip is cancelled or skips the stop
- **WHEN** a fresh update for the matched trip reports cancellation or a skipped boarding stop
- **THEN** the result is `cancelled` or `skipped` with zero minutes, not on time

#### Scenario: Measurement raises an error
- **WHEN** an unexpected error occurs
- **THEN** the result is `unavailable` with zero minutes and reports a feed failure

### Requirement: Real-time freshness
Delay SHALL use only full-dataset feeds with a header timestamp. The header and any trip timestamp SHALL be no more than 300 seconds old or 60 seconds in the future, measured against the observation clock and checked again after fetching.

#### Scenario: Data becomes stale after parsing
- **WHEN** an update passes 300 seconds old before evaluation
- **THEN** it does not produce a delay

#### Scenario: Trip timestamp is missing
- **WHEN** the feed header is fresh and the trip has no timestamp
- **THEN** the header timestamp determines freshness

#### Scenario: Differential feed
- **WHEN** a feed is differential
- **THEN** it does not produce a delay

### Requirement: Bounded real-time fetching
Feeds SHALL be fetched independently. No new request SHALL start more than five seconds after a feed set begins, and each transient failure SHALL be retried at most once. Default fetch results SHALL be reused for up to 60 seconds per system and URL set.

#### Scenario: One feed fails
- **WHEN** one feed fails and another supplies a valid match
- **THEN** the match is used and the result also reports the feed failure

#### Scenario: Feed is partly malformed
- **WHEN** parsing fails partway through a feed
- **THEN** none of that feed's predictions are used

#### Scenario: Time budget runs out
- **WHEN** five seconds have elapsed before the remaining feeds start
- **THEN** those feeds are counted as failures and completed results are kept

### Requirement: Bundled stop tables
Bundled stop tables SHALL support only informational departure lookup, never GTFS identity. `scripts/build_stops.py` SHALL rebuild them from static feeds, keeping subway and LIRR parent stations or parentless stops, and merging the configured bus feeds by first stop ID.

#### Scenario: Distinct stations share a name
- **WHEN** a station name matches several stop IDs in the table
- **THEN** the lookup returns no station

#### Scenario: Bus feeds repeat a stop
- **WHEN** the same stop ID appears in several bus feeds
- **THEN** the generated table keeps its first row

### Requirement: Service alert retrieval
Subway, LIRR and bus alert feeds SHALL be fetched independently, using the canonical URL when a configured URL is empty. Failed systems SHALL be reported without discarding alerts from the others.

#### Scenario: Feed returns an error page
- **WHEN** a feed response is empty, XML or JSON
- **THEN** that feed fails with a diagnostic and the other feeds are still processed

#### Scenario: Protobuf severity
- **WHEN** an alert specifies `WARNING` or `SEVERE`
- **THEN** the parser preserves that level; `INFO`, missing and unknown levels are informational

#### Scenario: Alert period is invalid
- **WHEN** an alert contains an empty, unrepresentable or reversed active period
- **THEN** that period is discarded, and the alert is discarded if no valid period remains

#### Scenario: Alert has no period
- **WHEN** an alert lists no active periods
- **THEN** it is active from the time it is parsed, with no end

#### Scenario: Feed omits an alert ID
- **WHEN** two alerts without IDs share a route and start time but have different text
- **THEN** they receive different IDs

### Requirement: Alert matching
An alert SHALL affect a route only when its system, line and active period all match the same transit leg. An alert with no line or a wildcard line SHALL match every line in its system. GTFS identity SHALL NOT be required.

#### Scenario: Time matches a different leg
- **WHEN** an alert's line matches one leg but its period overlaps only another
- **THEN** the alert does not affect the route

#### Scenario: Line name is similar
- **WHEN** an alert affects line `1` and the leg uses `B41`
- **THEN** the line does not match

### Requirement: Actionable alert selection
Alerts affecting a route SHALL be filtered for commute relevance. Alert relevance SHALL NOT create or change a measured delay.

#### Scenario: Station amenity notice
- **WHEN** an alert concerns an elevator, escalator, parking or similar amenity and has no disruption wording
- **THEN** it is excluded

#### Scenario: Disruption is elsewhere on the line
- **WHEN** an alert that is neither severe nor a wildcard for all lines names a location with no word of four or more characters in common with the route's stops or headsigns
- **THEN** it is excluded

#### Scenario: Disruption on the route's line
- **WHEN** a remaining alert has disruption wording and names an affected line
- **THEN** it is included without asking the language model

#### Scenario: Relevance is unclear
- **WHEN** the rules cannot decide
- **THEN** the language model's decision is used if available; otherwise only `WARNING` and `SEVERE` alerts are included

## Evidence

This baseline comes from static inspection. No tests, refreshes or live feeds were run for it.

**Implementation**

- `src/commutecompass/gtfs_bridge.py`: `validate_leg`
- `src/commutecompass/routing.py`: `_attach_bridge_identity`
- `src/commutecompass/gtfs_index.py`: `import_feed`, `refresh`, `GtfsIndex`
- `src/commutecompass/gtfs_allowlist.py`, `src/commutecompass/data/gtfs_bridge_allowlist.toml`
- `src/commutecompass/realtime.py`, `src/commutecompass/gtfs_rt.py`, `src/commutecompass/retry.py`
- `src/commutecompass/mta.py`: `fetch_alerts`, `alerts_affecting_route`, `select_actionable_alerts`
- `src/commutecompass/models.py`: `GtfsProvenance`, `TransitLeg`, `Alert`
- `src/commutecompass/config.py`: `PathsConfig`, `RealtimeConfig`
- `src/commutecompass/cli.py`: `gtfs_refresh`
- `scripts/build_stops.py`

**Tests**

- Provenance: `tests/test_models.py` (`test_gtfs_provenance_round_trips_through_json`, `test_legacy_leg_json_without_provenance_loads_none`); `tests/test_realtime.py` (`test_full_identity_without_bridge_provenance_is_unmatched`)
- Bridge: `tests/test_gtfs_bridge.py` (`test_success_and_static_departure_anchor`, `test_rejection_reasons`, `test_departure_window_is_bounded`, `test_service_day_and_dst`, `test_actual_ambiguous_boarding`); `tests/test_routing_bridge.py` (`test_only_first_transit_leg_is_validated`, `test_bridge_fail_open`); `tests/test_gtfs_allowlist.py` (`test_no_express_variants_implicitly`)
- Index and refresh: `tests/test_gtfs_index.py` (`test_open_stale_future_and_out_of_coverage`, `test_open_rejects_old_incomplete_inventory_schema`, `test_incomplete_rival_inventory_rejects_import_atomically`, `test_short_rows_reject_import_atomically`, `test_refresh_prefers_supplemented`, `test_refresh_falls_back_to_regular`, `test_refresh_both_fail_is_transient`, `test_refresh_allowlist_failure_is_config_error`); `tests/test_cli.py` (`TestGtfsRefresh`)
- Delay matching, `tests/test_realtime.py`: `test_unrelated_nearer_ontime_train_is_never_measured_as_delay`, `test_cached_or_estimated_route_is_unmatched_even_with_provenance`, `test_duplicate_boarding_updates_are_ambiguous`, `test_directions_style_route_keeps_information_without_precision`, `test_missing_delay_distinct_from_explicit_zero`, `test_observed_delay_capped_and_thresholded`, `test_schedule_relationships`
- NYCT, `tests/test_realtime.py`: `test_nyct_same_trip_late_derives_delay_in_utc`, `test_nyct_unassigned_trip_is_unmatched`, `test_nyct_missing_extension_is_unmatched`, `test_nyct_contradicting_sequence_or_explicit_delay_rejects`, `test_nyct_missing_departure_time_never_uses_arrival`
- Freshness and fetching, `tests/test_realtime.py`: `test_postfetch_rechecks_predictions_parsed_before_clock_advances`, `test_missing_tu_timestamp_uses_fresh_header`, `test_deleted_and_differential_updates_not_applied`, `test_fetch_partial_success_and_failure_retained`, `test_partial_parse_failure_cannot_leave_eligible_predictions`, `test_fetch_budget_retains_partial_observation_and_skips_later_feeds`, `test_cache_insertion_after_fetch_system_key_and_expiry`
- Stop lookup, `tests/test_realtime.py`: `test_same_name_stations_are_not_pooled`
- Alerts, `tests/test_mta.py`: `TestFetchAlerts`, `test_real_protobuf_url_preserves_neighboring_alerts`, `test_out_of_range_period_preserves_valid_period_and_neighbor`, `test_protobuf_severity_without_llm`, `TestFetchFeedDiagnostics`, `test_invalid_alert_period_is_discarded`, `test_alert_without_periods_keeps_current_open_ended_fallback`, `test_system_line_and_time_must_match_one_leg`, `test_line_no_substring_overmatch`, `TestSelectActionableAlerts`, `TestIsLocationSpecificAlert`
- End to end with mocked services: `tests/test_poll_bridge.py` (`test_directions_morning_through_nyct_poll`)

**Known limits and mismatches**

- The bridge covers subway boardings only. The matcher accepts validated LIRR and bus identity, but nothing currently produces it, so those legs receive no delay buffer.
- The five-second budget limits when requests start. It is not a hard limit on slow responses or parsing.
- `docs/realtime-identity-bridge.md` is still marked "proposal, not implemented", while `docs/realtime-followups.md` and the code show stage 1 is implemented.
- `realtime.match_window_minutes` is defined in `src/commutecompass/config.py` but not used for matching.
- `alerts_affecting_route` accepts `at_time` but compares alert periods with leg times. `at_time` is used only when asking the language model.
- No tests were found for `scripts/build_stops.py`.
