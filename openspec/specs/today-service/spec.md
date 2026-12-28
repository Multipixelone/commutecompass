# Today Service Specification

## Purpose

Provide trusted local readers with a read-only view of the current waking day: commitments, usable time, alarm evidence, optional sleep and weather context, a revisioned plan and private event details. Missing or stale evidence is reported as such rather than presented as free time or a working alarm.

Creating flexible blocks is specified in [Calendar Blocks](../calendar-blocks/spec.md).

## Requirements

### Requirement: Private local access
The service SHALL listen only on a Unix socket in an existing directory owned by the serving user. Directory and socket modes SHALL be 0700 and 0600, or 0710 and 0660 when a reader group is configured. Access to the socket is the only authorization; callers are not otherwise authenticated.

#### Scenario: Unsafe directory
- **WHEN** the parent directory has the wrong owner, group or mode
- **THEN** startup fails without creating a socket

#### Scenario: Existing entry
- **WHEN** anything already exists at the socket path
- **THEN** startup fails and leaves that entry unchanged

#### Scenario: Shutdown
- **WHEN** the server closes
- **THEN** it removes its own socket entry and leaves the directory in place

### Requirement: Bounded read API
The service SHALL answer `GET /v1/today`, `GET /v1/plan` and `GET /v1/events/<id>` from memory, without contacting a provider, publishing or extending an expiry. It SHALL send one `no-store` JSON response per connection. Reads have two seconds from accept, and at most eight connections are handled at once.

#### Scenario: No current document
- **WHEN** nothing has been published, or the requested document has expired
- **THEN** the response is 503 with `{"version":1,"error":"unavailable"}`

#### Scenario: Unsupported request
- **WHEN** a request uses an unknown path, or a method other than GET on a read route
- **THEN** the response is 404 or 405 respectively, and a 405 names GET in `Allow`

#### Scenario: Malformed request
- **WHEN** a read request has a query string, a body, or no `Host` header under HTTP/1.1
- **THEN** the response is 400

#### Scenario: Too many connections
- **WHEN** eight connections are already being handled
- **THEN** another connection is closed without a response

### Requirement: Validated atomic publication
The service SHALL install a snapshot only after its serialized form passes the pinned Today v1 schema with date-time checking, fits in 65,536 bytes and is still current. Readers SHALL see either the previous complete document or the new one.

#### Scenario: Candidate rejected
- **WHEN** a replacement fails validation or its core document is too large
- **THEN** the previous bytes stay available until their original expiry

#### Scenario: Expired while validating
- **WHEN** the waking day ends while a candidate is being validated
- **THEN** the candidate is never published

#### Scenario: Schema does not match
- **WHEN** the packaged schema differs from its pinned SHA-256, or date-time checking is inactive
- **THEN** the service refuses to start

### Requirement: Independent freshness
Each branch SHALL carry the observation time and expiry of its own evidence. The Today root SHALL expire after 180 seconds or at the end of the waking day, whichever is first. Reassembling a document SHALL NOT renew old evidence.

#### Scenario: One branch expires first
- **WHEN** the timeline expires before the root
- **THEN** the same bytes are still served with the original timeline expiry for the reader to apply

#### Scenario: One calendar expires
- **WHEN** a new document is assembled after one of several calendar observations has expired
- **THEN** commitments from the current calendars remain, but coverage is partial

### Requirement: Local waking day
The service SHALL use the half-open interval from 04:00 to the next 04:00 in the active time zone, expressed as UTC instants.

#### Scenario: Daylight saving change
- **WHEN** the waking day crosses a clock change
- **THEN** its real length is 23 or 25 hours and all intervals use elapsed time

#### Scenario: Event in progress at 04:00
- **WHEN** a commitment runs past the boundary
- **THEN** it stays in the new day, but evidence covering the old day does not make the new day's coverage complete

### Requirement: Complete calendar coverage
Each enabled calendar SHALL count as complete only when every page was read, every item was usable, a maximum preparation lead is configured for it and no known preparation exceeds that lead. The query SHALL extend past the day by that lead. Travel mode uses a zero lead and needs no configured one. A calendar is limited to 32 pages and 256 items.

#### Scenario: Calendar only partly read
- **WHEN** a later page fails, a page token repeats, an item is malformed or an occurrence is duplicated
- **THEN** the calendar's coverage is incomplete and unaffected commitments are kept

#### Scenario: Duplicated occurrence
- **WHEN** one occurrence ID appears more than once
- **THEN** that occurrence is omitted rather than one version being chosen

#### Scenario: Preparation crosses the boundary
- **WHEN** an event starts after 04:00 but its preparation or departure starts before
- **THEN** it is included in the current day

#### Scenario: All-day or cancelled item
- **WHEN** a valid item is all-day or cancelled
- **THEN** it is not a commitment and does not reduce coverage

### Requirement: Conservative timeline
The timeline SHALL be `available` only when every enabled calendar is current and complete and every commitment has known timing. Otherwise it SHALL be `partial`, or `unavailable` when no calendar evidence is current. Usable and trailing intervals SHALL appear only when it is available.

#### Scenario: Time before a commitment
- **WHEN** coverage is complete and there is a gap before a commitment
- **THEN** the usable interval ends at preparation, not at departure or event start

#### Scenario: Overlapping commitments
- **WHEN** commitments overlap or one contains another
- **THEN** the next interval starts only after the latest protected end

#### Scenario: Verified empty day
- **WHEN** every calendar is complete and has no commitments
- **THEN** the timeline is available, with no pre-event interval and a trailing interval

#### Scenario: Missing calendar
- **WHEN** one calendar is missing and another has commitments
- **THEN** the timeline is partial, keeps those commitments and offers no usable time

### Requirement: Trailing interval
For an available timeline, the trailing interval SHALL start at the latest commitment end, or at day start if there are none. It SHALL end at the ideal sleep time if that falls before the day boundary, and otherwise at the boundary.

#### Scenario: No positive interval
- **WHEN** the latest commitment ends at or after the interval's end
- **THEN** `trailing_interval` is omitted

#### Scenario: Interval already elapsed
- **WHEN** the ideal sleep time is earlier than the time of publication
- **THEN** the interval is still published with its true bounds

### Requirement: Verified commute timing
The service SHALL take timing from a saved plan only if the occurrence, destination policy and active prep and leave reminders match. Active adjustments SHALL identify that same calendar, event and start instant, and their combined applied shift SHALL equal the saved offset. It SHALL read a private copy of the planning database and SHALL NOT write planner state. Timing describes the schedule, not live route health.

#### Scenario: Verified manual shift
- **WHEN** the saved plan and reminder agree on 11:35 after a verified ten-minute shift from 11:45
- **THEN** Today uses 11:35, not a new default calculation; unverifiable or inconsistent history yields unknown timing

#### Scenario: Remote label with Home Assistant enabled
- **WHEN** a fresh or saved automatic remote plan has a nonempty location and Home Assistant is enabled
- **THEN** remote timing requires a verified zone inventory with no matching name and no conflicting physical venue
- **AND** a saved explicit remote answer needs no zone check, subject to configured override precedence

#### Scenario: Saved plan no longer matches
- **WHEN** the event moved, its destination or calendar changed, or its reminders were retired or replaced
- **THEN** the commitment is kept with unknown timing and null `prep_at` and `leave_at`

#### Scenario: No saved plan or reminders
- **WHEN** an event has never been planned
- **THEN** remote preparation is computed, or a route is computed from the static origin to a configured venue if no live location, weather or realtime input is enabled

#### Scenario: Untrusted route
- **WHEN** the only route is cached or approximate
- **THEN** timing is unknown

#### Scenario: Planning changes during collection
- **WHEN** the planning database changes before all calendars are read
- **THEN** all calendar facts are kept without timing, and coverage is incomplete

### Requirement: Private schedule output
Today and plan documents SHALL use opaque occurrence IDs that depend only on the calendar and provider event ID. Labels SHALL be one printable line of at most 80 characters, or null. These documents SHALL NOT include raw provider IDs, locations, descriptions, guests or credentials.

#### Scenario: Event edited
- **WHEN** an occurrence's title or times change
- **THEN** its ID stays the same

#### Scenario: Same event ID on two calendars
- **WHEN** two calendars use the same provider event ID
- **THEN** the occurrence IDs differ

#### Scenario: Unsafe or missing title
- **WHEN** a title contains control characters, is too long or is blank
- **THEN** the label is cleaned and shortened, or null if nothing remains

### Requirement: Revisioned waking-day plan
The plan SHALL contain coverage, commitments, outbound journeys and cancelled IDs, and SHALL expire at the end of the waking day. Its revision SHALL increase when those facts, the day or the travel context change. Today and the plan SHALL carry the same revision when published together.

#### Scenario: Nothing changed
- **WHEN** a refresh finds the same scheduling facts
- **THEN** the plan's bytes, revision and observation time stay the same while Today is refreshed

#### Scenario: Today expires first
- **WHEN** Today has expired but the waking day has not ended
- **THEN** `/v1/plan` still serves the original plan

#### Scenario: Cancelled event reappears
- **WHEN** an occurrence recorded as cancelled is supplied again on the same waking day
- **THEN** it stays in `cancelled_ids` and out of the commitments in both documents

#### Scenario: New waking day
- **WHEN** the day rolls over
- **THEN** the revision increases and earlier cancellations are cleared

#### Scenario: Journey without valid bounds
- **WHEN** a commitment is remote, or its planned arrival is not after departure and at or before event start
- **THEN** no journey is published for it

### Requirement: Optional revision persistence
The service SHALL persist its revision and same-day cancellations atomically when started with `--revision-state`. Without that option, both SHALL reset when the service restarts.

#### Scenario: Restart with a state file
- **WHEN** the service restarts on the same day with its state file
- **THEN** the next plan has a higher revision and keeps the cancellations

#### Scenario: Corrupt state
- **WHEN** the state file is invalid
- **THEN** startup fails instead of resetting the revision

#### Scenario: Failed Today validation
- **WHEN** a schedule change fails Today validation
- **THEN** neither the plan nor the stored revision changes

### Requirement: Attributable alarm evidence
Planned alarm, phone acknowledgement and playback SHALL be separate observations that default to `unknown`. A planned alarm requires one current, consistent Home Assistant selection. Running playback requires a recent successful check from the alarm daemon.

#### Scenario: Ambiguous selection
- **WHEN** helpers are duplicated, missing or malformed, disagree with the selection, or show a competing nap or a skip of the selected alarm
- **THEN** the planned state is unknown and valid playback evidence is unaffected

#### Scenario: Audio not confirmed
- **WHEN** a ring is active but its audio check is missing or stale
- **THEN** playback is unknown rather than running

#### Scenario: Acknowledgement for another alarm
- **WHEN** a phone acknowledgement refers to an earlier selection
- **THEN** the phone state is unknown

#### Scenario: Alarms switched off
- **WHEN** the legacy alarm switch is off and a live read finds a future wake helper that is not skipped
- **THEN** planned is `disabled`, and `wake_target` gives that time for information only

#### Scenario: Final ring cannot be confirmed
- **WHEN** the deadline and snooze policy do not match the selected wake exactly
- **THEN** the planned wake is kept and `final_alarm_at` is omitted

### Requirement: Scheduled day anchor
The service SHALL publish `day_anchor` only from current daemon evidence of an active wake session, or of one that ended after starting. Its time SHALL be the originally scheduled wake, and SHALL NOT be described as when the person woke.

#### Scenario: Wake cancelled or nap
- **WHEN** a wake was skipped, or the session is a nap
- **THEN** `day_anchor` is omitted

#### Scenario: Wake belongs to the previous day
- **WHEN** the scheduled wake was before the current waking day
- **THEN** `day_anchor` is omitted even if the session ended after 04:00

### Requirement: Display-only sleep opportunity
The service SHALL publish `sleep_opportunity` for a planned wake that is in the future and at most 26 elapsed hours away, when the timeline is available or partial. It SHALL start at the latest of now, the ideal time and the end of known conflicting commitments. The goal defaults to 480 minutes and must be an integer from 1 to 1440. Nothing in this branch changes an alarm.

#### Scenario: Uncertain availability
- **WHEN** coverage is partial, the wake is after the covered day, or a conflicting commitment is not remote
- **THEN** `limited` is true and no return time is estimated

#### Scenario: No possible window
- **WHEN** a commitment or its preparation spans the wake
- **THEN** `sleep_opportunity` is omitted

#### Scenario: No planned wake
- **WHEN** the selected alarm is a nap, disabled, expired or unknown
- **THEN** `sleep_opportunity` is omitted

### Requirement: Optional weather
When enabled, the service SHALL request a forecast for a fixed public New York City point about every 15 minutes, sending no schedule, address or credentials. A forecast SHALL expire 30 minutes after it was observed. Weather SHALL NOT delay or change the timeline or alarms, and each branch is limited to eight trips.

#### Scenario: Outbound advice
- **WHEN** hourly data covers all of a known in-person trip from departure to event start
- **THEN** advice includes a raincoat at or above the precipitation threshold (default 50%) and layers below the rounded apparent-temperature threshold (default 55°F)

#### Scenario: Forecast gap
- **WHEN** any hour of a trip is missing
- **THEN** that trip has no advice, rather than a statement that no advice is needed

#### Scenario: Current conditions without a schedule
- **WHEN** the timeline is unavailable but the current sample is under 30 minutes old
- **THEN** `weather_conditions` can still be published

#### Scenario: Weather failure or invalid settings
- **WHEN** a fetch fails, settings are invalid or an addition does not fit in the document
- **THEN** only the affected weather output is omitted

### Requirement: Explicit return trips
Return advice SHALL require one configured plan that matches a confirmed, known in-person occurrence by ID and exact bounds. The trip SHALL start within six hours after the event ends and last at most six hours. A return SHALL NOT be inferred from an event ending.

#### Scenario: Occurrence not confirmed or changed
- **WHEN** the event is tentative, declined or rescheduled, or the plan is duplicated
- **THEN** no return advice is published for it

#### Scenario: Conflicting returns
- **WHEN** two otherwise valid returns overlap, or a return overlaps another commitment's protected time
- **THEN** no conflicting return is published

### Requirement: Private event details on request
`GET /v1/events/<id>` SHALL return only the fields in the packaged event schema, for a commitment in the current snapshot. Details SHALL come from pages already fetched, expire within three minutes and stay out of other documents, logs, errors and files.

#### Scenario: Event does not exist
- **WHEN** every calendar was fully read, is still current and has no such event
- **THEN** the response is 404

#### Scenario: Existence cannot be ruled out
- **WHEN** an ID is not found and a calendar was only partly read or has expired
- **THEN** the response is 503, while known events with current details are still served

#### Scenario: Calendar not read at all
- **WHEN** any enabled calendar has no usable page
- **THEN** all details return 503, because the user's own address may be unknown, and the schedule is still served

#### Scenario: Guest list
- **WHEN** an event has guests
- **THEN** the response lists at most 50 other people, leaving out rooms, calendars and addresses identified as the user's own

### Requirement: Best-effort removal of meeting access
The service SHALL remove recognized meeting links, IDs, passcodes and dial-in details from served descriptions and locations before shortening them to 2,000 and 1,000 characters. This is best effort, so both fields remain private. Planning SHALL keep using the original location.

#### Scenario: Generated invitation
- **WHEN** a recognized provider's invitation block sits between ordinary text
- **THEN** the block is removed and the surrounding text is kept

#### Scenario: Secret at the length limit
- **WHEN** a recognized secret crosses the output limit
- **THEN** no part of it remains

#### Scenario: Cleaning fails or exceeds its budget
- **WHEN** text cannot be cleaned within the collection's limits
- **THEN** that field is null and the event and schedule are kept

#### Scenario: Collected result too large
- **WHEN** the worker result exceeds its size limit
- **THEN** descriptions are shortened and then dropped, followed by all details, before the schedule is lost

### Requirement: Travel context isolation
While traveling, the service SHALL use the travel time zone and read only calendars. Commitments SHALL block only their event bounds. Evidence and snapshots from another travel state SHALL NOT be published or served.

#### Scenario: Traveling
- **WHEN** travel mode is active
- **THEN** commitments have `mode: "remote"`, `prep_at` equal to `start_at` and a null `leave_at`, whatever their location, and alarm evidence and New York weather are omitted

#### Scenario: State changes or cannot be read
- **WHEN** travel state changes or becomes invalid after publication
- **THEN** the next read discards the old snapshot, plan and details and returns 503

#### Scenario: Returned home before rearming
- **WHEN** travel has ended but the wake has not been republished
- **THEN** alarm evidence stays unknown

### Requirement: Isolated collection
The service SHALL collect evidence in a separate process that is stopped after 25 seconds, and SHALL accept only allowlisted evidence types from it. It SHALL wait 30 seconds between refreshes, except after a travel change or a confirmed block.

#### Scenario: Collection fails
- **WHEN** the collector times out or exits with an error
- **THEN** the service publishes nothing, infers no cancellations and issues no revision; in the same context the existing documents retain their own expiry times
- **AND** live availability cannot be inferred from a plan that remains readable until the waking day ends

#### Scenario: Collection completes with missing observations
- **WHEN** a worker returns a collection reporting lost coverage rather than failing to return a result
- **THEN** the service can publish that reduced coverage and advance the revision

#### Scenario: Alarm source fails alone
- **WHEN** Home Assistant cannot be read
- **THEN** alarm evidence is unknown and calendar facts remain available, but automatic remote timing that requires zone verification is unknown

## Evidence

The timing and collection regressions use synthetic evidence. Tests that use the real Unix listener are skipped outside Linux.

### Sources

- Service and API: `src/commutecompass/today/service.py`, `src/commutecompass/today/http.py`, `src/commutecompass/today/snapshot.py`
- Schemas: `src/commutecompass/today/schema.py`, `src/commutecompass/today/today.schema.json`, `src/commutecompass/today/event.schema.json`
- Collection and timing: `src/commutecompass/today/calendar.py`, `src/commutecompass/today/planning.py`, `src/commutecompass/today/upstream.py`
- Projection and plan: `src/commutecompass/today/projection.py`, `src/commutecompass/today/plan.py`, `src/commutecompass/today/sleep.py`
- Alarm: `src/commutecompass/today/evidence.py`, `src/commutecompass/today/ha.py`
- Weather: `src/commutecompass/today/weather.py`, `src/commutecompass/today/weather_fetch.py`
- Details: `src/commutecompass/today/details.py`, `src/commutecompass/today/invitation.py`, `src/commutecompass/today/htmltext.py`
- Deployment: `nix/module.nix`

### Tests

- `tests/test_today.py`: `test_overlap_keeps_remote_prep_and_furthest_protected_end`, `test_trailing_interval_requires_available_coverage_and_positive_length`, `test_nyc_day_boundaries_and_commitments_use_real_dst_instants`, `test_ongoing_shift_survives_rollover_but_old_coverage_does_not`, `test_freshness_is_bounded_by_evidence_and_not_renewed_on_assembly`, `test_failed_validation_or_oversize_preserves_immutable_publication`, `test_publication_that_expires_during_validation_is_not_readable`, `test_unix_http_statuses_permissions_and_no_upstream_actions`, `test_unix_listener_refuses_broad_parent_and_preserves_existing_entry`
- `tests/test_today_contract.py`: `test_pinned_producer_cases`
- `tests/test_today_collector.py`: `test_untrusted_calendar_coverage_cannot_produce_usable_windows`, `test_calendar_summary_is_safe_bounded_and_independent_of_timing`, `test_collector_to_snapshot_uses_fresh_planner_timing_or_downgrades`, `test_collector_uses_only_verified_scheduled_commute_timing`, `test_place_notes_decide_whether_saved_timing_is_current`, `test_return_weather_requires_a_confirmed_occurrence_and_its_exact_explicit_plan`, `test_occurrence_id_survives_title_and_time_changes_but_is_namespaced`, `test_worker_result_rejects_non_evidence_objects`, `test_weather_worker_is_opt_in_and_does_not_block_timeline_or_alarm_publication`
- `tests/test_today_plan.py`: `test_project_plan_complete_coverage_journeys_and_stable_journey_id`, `test_project_plan_cancelled_ids_terminal_sorted_disjoint_and_retained_on_loss`, `test_snapshot_store_shared_revision_live_refresh_and_schedule_changes`, `test_revision_store_and_snapshot_store_restart_persistence_and_expiry`, `test_unix_http_plan_endpoint_lifecycle_errors_expiry_and_no_side_effects`, `test_planning_timing_extracts_journey_end_at_for_in_person_and_remote_plans`
- `tests/test_today_alarm.py`: `test_legacy_selection_ignores_stale_or_ambiguous_ha_without_erasing_playback`, `test_v1_requires_fresh_selected_snapshot_with_no_ambiguous_nap_or_skip`, `test_live_legacy_off_exposes_planning_only_wake_target`, `test_advisory_daemon_state_is_not_enough_to_claim_running_playback`, `test_phone_ack_for_superseded_selection_is_not_attributable`
- `tests/test_today_sleep.py`: `test_sleep_requires_a_future_wake_within_26_elapsed_hours`, `test_sleep_opportunity_marks_uncertainty_without_inventing_return_time`, `test_sleep_cannot_span_a_commitment_protected_across_wake`, `test_mismatched_legacy_helpers_do_not_attest_a_final_alarm`, `test_day_anchor_uses_only_the_scheduled_origin_of_a_trusted_wake`, `test_day_anchor_uses_scheduled_wake_not_completion_for_waking_day`, `test_trailing_interval_ends_at_ideal_sleep_or_day_end`
- `tests/test_today_weather.py`: `test_advice_compares_rounded_fahrenheit_and_uses_the_configured_cutoffs`, `test_partial_schedule_only_gets_advice_for_fully_covered_known_outbound_trips`, `test_forecast_reuse_never_renews_its_own_expiry_or_extends_schedule_validity`, `test_current_model_sample_is_available_without_calendar_until_its_own_expiry`, `test_overlapping_explicit_returns_never_choose_one_for_the_user`, `test_oversized_return_leaves_room_for_other_weather_siblings`
- `tests/test_today_details.py`: `test_details_are_served_only_by_id_and_only_for_the_current_context`, `test_unknown_id_is_404_only_after_a_full_read`, `test_details_expire_with_their_own_calendar`, `test_guests_are_other_people_only`, `test_unread_calendar_withholds_all_details_but_not_the_schedule`, `test_a_secret_across_a_length_limit_leaves_nothing_behind`, `test_planning_receives_the_original_location`, `test_oversized_details_are_dropped_before_the_timeline`
- `tests/test_today_invitation.py`: `test_generated_invitations_are_removed_from_surrounding_text`, `test_disguised_links_and_labels_are_recognized`, `test_ordinary_text_and_layout_survive`
- `tests/test_today_travel.py`: `test_traveling_collects_calendar_only_portland_day_with_event_bounds`, `test_pending_rearm_skips_alarm_reads_until_the_wake_is_republished`, `test_service_never_publishes_evidence_from_a_previous_travel_generation`, `test_published_home_snapshot_is_unreadable_as_soon_as_travel_state_changes`

- `tests/test_today_remote_policy.py`: `test_remote_timing_with_ha_zones`; `tests/test_today_collection_failure.py`: `test_failed_collection_preserves_plan_without_renewing_live_evidence`; `tests/test_plan_reminder_consistency.py`: `test_today_observes_adjusted_remote_reminder`.

### Known limits

- The NixOS module does not pass `--revision-state`, so revisions and cancellations reset when that service restarts.
- Calendar requests set `showDeleted=false`. Cancellation handling is tested with supplied cancelled items; whether Google returns any under this setting has not been demonstrated.
- No test in `tests/test_today*` covers the eight-connection limit, the 25-second collector timeout or a planning database change during collection. Those statements rest on the source.
