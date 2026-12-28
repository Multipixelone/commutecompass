# Location Resolution Specification

## Purpose

Define how an event's location becomes a routable destination, including which source wins, what is cached, and what happens when a lookup fails. Questions sent to the user are covered by [Location clarification](../location-clarification/spec.md).

## Requirements

### Requirement: Explicit decisions choose the destination

Planning SHALL choose an event's destination in this order: the first matching configured override, a saved clarification rule, then the calendar event. The calendar's original location SHALL be preserved.

#### Scenario: Configured override

- **WHEN** an override matches the event's calendar and optional title text
- **THEN** its location is resolved as a physical destination, even if it looks like a remote label

#### Scenario: Saved remote answer

- **WHEN** no override matches and the applicable rule says the event is remote
- **THEN** the plan has a preparation time but no route or leave time

#### Scenario: Non-meeting URL

- **WHEN** a calendar location is a URL that is not a recognized join link and there is no override or saved answer
- **THEN** the location follows ordinary physical resolution rather than automatically getting a prep-only plan

#### Scenario: Calendar label is also a known place

- **WHEN** the calendar marks an event remote but its location matches a venue, place note or Home Assistant zone
- **THEN** the event is planned as a physical commute

### Requirement: Sources have a fixed order

The resolver SHALL use the first match in this order: Home Assistant zone, place note, geocode cache, configured venue, direct geocoding of address-like text, then the LLM. An exact configured venue SHALL prevent a fuzzy place-note match from being used.

#### Scenario: Invalid zone geometry

- **WHEN** a zone has unusable coordinates but another has a valid match
- **THEN** the planner can use the valid zone; skipping malformed zones does not establish the complete inventory needed for [Today remote timing](../today-service/spec.md)

#### Scenario: Zone matches

- **WHEN** the trimmed location equals a zone's friendly name, ignoring case
- **THEN** the zone's name and coordinates are used without reading or writing the cache

#### Scenario: Exact note and exact venue both match

- **WHEN** an uncontested place note and a configured venue match the same text exactly
- **THEN** the place note is used

#### Scenario: Fuzzy note and exact venue both match

- **WHEN** the note match is only fuzzy and the venue match is exact
- **THEN** the note is not used, and resolution continues with the cache and then the venue

### Requirement: Placeholders stop resolution

Empty locations and recognized placeholders, such as `TBD` or `RSVP to see location`, SHALL be unresolved without checking the cache, geocoder or LLM.

#### Scenario: Placeholder contains an address

- **WHEN** the location is `TBD 123 Main St`
- **THEN** it is unresolved and no external lookup is made

### Requirement: Name matching avoids different rooms and ambiguous notes

Venue and place-note matching SHALL ignore case, punctuation and repeated whitespace. A fuzzy match SHALL require a score of at least 85 and the same sequence of numbers. Contested place-note names and fuzzy ties between notes SHALL NOT match, and a note's filename SHALL take precedence over another note's alias.

#### Scenario: Different room number

- **WHEN** `Example Studio 100` is known and the event says `Example Studio 200`
- **THEN** they do not match

#### Scenario: Two notes match equally well

- **WHEN** two different notes tie for the best fuzzy match
- **THEN** neither note is chosen

### Requirement: Place notes are read-only and isolated

When a place-note folder is configured, the system SHALL read its top-level Markdown notes without changing them. For each note it SHALL use the first usable value from `station`, `address` and `coordinates`. An unusable note SHALL NOT stop other notes from loading, and warnings SHALL NOT include note names or contents.

#### Scenario: Station and address are both present

- **WHEN** a note has a usable station, address and coordinates
- **THEN** the station is the destination and keeps the coordinates

#### Scenario: Unsafe or malformed note

- **WHEN** a note is malformed, oversized, not UTF-8, a symlink or not a regular file
- **THEN** it is skipped and the other notes remain available

#### Scenario: Folder is unavailable

- **WHEN** the configured folder cannot be read
- **THEN** planning continues with configured venues and logs a warning

### Requirement: Invalid venue configuration is reported

The system SHALL reject invalid venue YAML, invalid entries and normalized aliases shared by different entries. Validation errors SHALL identify an entry or line where possible, without quoting its contents.

#### Scenario: Venues fail to load during a poll replan

- **WHEN** a poll replan with place notes configured cannot load the venues file
- **THEN** that replan fails and due reminders and the poll heartbeat continue

### Requirement: Successful lookups are cached for 30 days

Venue, geocoder and LLM results SHALL be cached under a Unicode-normalized, case-folded and whitespace-collapsed key, and SHALL be reused for up to 30 days. Older raw-text keys SHALL still be read. Zone matches, place-note matches and failures SHALL NOT be cached.

#### Scenario: Same location with different formatting

- **WHEN** a cached location appears again with different case, spacing or compatible Unicode characters
- **THEN** the cached result is reused

#### Scenario: Place note changes

- **WHEN** a matching note is edited or removed
- **THEN** the next planning run uses the current notes, not a cached copy of the old note

#### Scenario: Venue changes

- **WHEN** a venue changes while its earlier result is still cached
- **THEN** the cached result continues to be used until it expires or is invalidated

#### Scenario: Operator invalidates an entry

- **WHEN** `commutecompass geocode-cache --invalidate KEY` is run
- **THEN** only the entry with that exact stored key is removed, and a missing key exits with code 65

### Requirement: Direct geocoding is validated

Text containing a number and a recognized street word SHALL be sent to Google Geocoding with a New York area bias. Results SHALL have finite, in-range coordinates. Transient HTTP failures SHALL be attempted up to three times.

#### Scenario: No usable result

- **WHEN** Google returns no results or a malformed payload
- **THEN** resolution continues to the LLM

#### Scenario: Geocoder request fails

- **WHEN** retries are exhausted, or Google returns another error status
- **THEN** an error is raised without trying the LLM, and scheduled planning records an internal error for that event instead of an unresolved location

### Requirement: LLM output is optional and constrained

The LLM SHALL receive the location as JSON-encoded, untrusted data. Only a non-empty `address` or `station` value of at most 200 characters, without control characters, SHALL be accepted. An address SHALL also be geocoded successfully; a station SHALL be used without geocoding.

#### Scenario: LLM returns an address

- **WHEN** the returned address geocodes successfully
- **THEN** the geocoded address and coordinates are used and cached

#### Scenario: LLM cannot help

- **WHEN** the request fails, times out, or returns an unknown or invalid answer
- **THEN** the location remains unresolved

### Requirement: Poll replans do not use the LLM

Poll replans SHALL run without an LLM client. They SHALL load place notes and configured venues only when a place-note folder is configured; otherwise they rely on zones and cached results. If those sources cannot resolve the location, the replan SHALL fail without replacing the existing plan.

#### Scenario: Cached destination is no longer available

- **WHEN** a poll replan has no zone, place note, cache entry or other available match
- **THEN** the failure is logged, the existing plan is kept and polling continues

### Requirement: Unresolved locations produce no commute times

When resolution finds no destination, the plan SHALL have the error `location_unresolved` and no route, preparation time or leave time.

#### Scenario: Every source misses

- **WHEN** no source returns a destination
- **THEN** the plan reports `location_unresolved` and the failure is not cached

## Evidence

Source:

- `src/commutecompass/planner.py`
- `src/commutecompass/resolver.py`
- `src/commutecompass/places.py`
- `src/commutecompass/venues.py`
- `src/commutecompass/geocode.py`
- `src/commutecompass/llm.py`
- `src/commutecompass/retry.py`
- `src/commutecompass/store.py`
- `src/commutecompass/jobs/morning.py`
- `src/commutecompass/jobs/tomorrow.py`
- `src/commutecompass/jobs/poll.py`
- `src/commutecompass/cli.py`

Tests:

- `tests/test_planner.py`: `test_physical_override_routes_even_when_alias_looks_remote`, `test_named_place_keeps_commute_for_calendar_remote_label`, `test_virtual_event_gets_prep_without_commute`, `test_get_effective_location_first_matching_override_wins`, `test_plan_event_location_unresolved`
- `tests/test_resolver.py`: `test_placeholder_precedes_all_resolution`, `test_canonical_cache_key`, `test_legacy_raw_cache_key_fallback`, `TestHaZoneMatch.test_zone_match_short_circuits_before_cache`, `TestResolve.test_address_heuristic_geocode_returns_none_does_not_cache`, `TestResolve.test_llm_station_caches_and_returns`, `TestResolve.test_llm_address_geocodes_and_caches`, `TestResolve.test_total_miss_returns_none`
- `tests/test_places.py`: `test_destination_is_station_then_address_then_coordinates`, `test_resolution_precedence`, `test_contested_names_are_dropped_but_filename_beats_alias`, `test_fuzzy_ties_between_notes_are_not_guessed`, `test_differing_digits_never_fuzzy_match`, `test_unusable_note_is_skipped_without_affecting_others_or_leaking`, `test_missing_folder_falls_back_to_venues`, `test_notes_bypass_the_geocode_cache`
- `tests/test_venues.py`: `test_duplicate_normalized_alias_names_both_entries_only`, `test_fuzzy_compares_digit_runs_in_order_with_repeats`
- `tests/test_geocode.py`: `TestGeocode.test_malformed_payload_returns_none`, `TestGeocode.test_zero_results_returns_none`, `TestGeocode.test_timeout_error_raises`, `TestGeocode.test_non_ok_non_zero_status_raises`
- `tests/test_llm.py`: `TestResolveLocation.test_untrusted_location_is_json_encoded_in_fixed_template`, `TestResolveLocation.test_unsafe_output_is_unresolved`, `TestResolveLocation.test_timeout_returns_none`
- `tests/test_store.py`: `test_cache_geocode_insert_and_retrieve`, `test_get_geocode_expired`
- `tests/test_cli.py`: `TestGeocodeCacheCommand.test_invalidate_existing_entry`, `TestGeocodeCacheCommand.test_invalidate_missing_entry_exits_not_found`
- `tests/test_poll_presence.py`: `test_replan_routes_to_the_current_place_note`, `test_venue_load_failure_during_replan_does_not_stop_reminders`

Coverage gap: the poll cache-miss scenario comes from `resolver.py` and `poll.py`; no direct test was identified.

Current limitation: cache keys are normalized when saved, but `--invalidate` matches the supplied text exactly. Use `geocode-cache --list` to find the stored key.
