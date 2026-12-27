# Schedule Dispatch Specification

## Purpose

Define how the morning, refresh and poll jobs turn calendar events into stored commute plans, keep those plans current, and decide when each prep or leave reminder may be sent. Message content, transports and send retries are covered by the notification-delivery specification. Wake-alarm computation and travel mode are outside this specification.

## Requirements

### Requirement: Planning day and time comparison
The system SHALL use the half-open planning day from 04:00 to the next 04:00 in `America/New_York`, and SHALL compare deadlines as absolute instants rather than as wall-clock or ISO text.

#### Scenario: Event before 04:00
- **WHEN** an event starts between 00:00 and 03:59 New York time
- **THEN** it belongs to the planning day that began at 04:00 on the previous date

#### Scenario: Repeated hour in autumn
- **WHEN** reminders fall in both passes of the repeated 01:00 hour, or are stored with different UTC offsets
- **THEN** due checks and ordering follow elapsed time
- **AND** a later instant is not treated as past because its wall-clock time is earlier

### Requirement: Calendar coverage and lookahead
The morning job SHALL query the current planning day and then the following planning day, and SHALL store a following-day event only when its preparation or departure falls before the next 04:00 boundary.

#### Scenario: Preparation crosses the boundary
- **WHEN** an event starts after the next 04:00 but its prep time is before it
- **THEN** the current run stores its plan and schedules its reminders

#### Scenario: Ordinary following-day event
- **WHEN** a following-day event has no prep or leave time before the boundary
- **THEN** the run neither stores it nor lists it in the digest

#### Scenario: Event already under way
- **WHEN** an unchanged event that started before the current planning day still overlaps it
- **THEN** the digest lists it without planning a new trip or changing its reminders

### Requirement: Incomplete calendar data
The morning job MUST NOT remove or replace stored plans or reminders unless both calendar queries succeed.

#### Scenario: Current-day query fails
- **WHEN** the current-day query fails, including for expired authorization
- **THEN** all stored plans and reminders stay unchanged
- **AND** the digest says the calendar is unavailable instead of reporting an empty day

#### Scenario: Only the lookahead fails
- **WHEN** the current-day query succeeds and the lookahead query fails
- **THEN** only future current-day events with no stored plan and no existing reminder are planned
- **AND** the digest still reports the calendar as unavailable

#### Scenario: Silent refresh with incomplete data
- **WHEN** `refresh` cannot complete both queries
- **THEN** it exits with code 75 and leaves plans and reminders unchanged

### Requirement: Calendar reconciliation
With complete calendar data, the morning job SHALL remove plans for confirmed-absent events that it owns, and SHALL preserve existing state when event identity is ambiguous or planning fails temporarily.

#### Scenario: Event removed
- **WHEN** a stored current-day event is absent from complete results
- **THEN** its plan is deleted, its reminders are retired and its undelivered service updates are deleted
- **AND** reminder send history and other days' plans are kept

#### Scenario: Event ID shared across calendars
- **WHEN** the same event ID appears under more than one calendar
- **THEN** the stored plan and reminders for that ID are kept
- **AND** the digest notes the ambiguity

#### Scenario: Temporary planning failure
- **WHEN** replanning an upcoming stored event returns an error other than `too_imminent`
- **THEN** the last good plan and its reminders are kept

#### Scenario: Rerun with unchanged deadlines
- **WHEN** the job runs again and a deadline has not changed
- **THEN** a pending reminder keeps its ID and attempt count
- **AND** a consumed reminder is not recreated

#### Scenario: Deadline already past
- **WHEN** an ordinary morning run calculates a new or changed deadline that has already passed
- **THEN** it does not create a reminder for that deadline

### Requirement: Silent refresh
The `refresh` command SHALL perform the morning job's calendar reconciliation without fetching service alerts, sending a digest or recording a morning heartbeat.

#### Scenario: Successful refresh
- **WHEN** both calendar queries succeed
- **THEN** plans and reminders are updated and no notification is sent

### Requirement: Atomic plan and reminder changes
The store SHALL commit a plan and its reminders in one write transaction, and SHALL reject the change when the stored plan no longer matches the plan on which it was based.

#### Scenario: Concurrent replacement
- **WHEN** another process changes a plan while a job is waiting on a calendar or routing request
- **THEN** the older result is discarded and the newer plan and reminders remain

#### Scenario: Failure during reconciliation
- **WHEN** an error occurs before the transaction commits
- **THEN** both the previous plan and its previous reminders remain

### Requirement: Reminder generations and history
The store SHALL allow at most one unfired reminder per event and kind, and SHALL retain superseded and cancelled rows as retired history.

#### Scenario: Reminder replaced while it is being sent
- **WHEN** a claimed reminder is superseded or cancelled and its send then fails
- **THEN** the old reminder is not returned to the pending set

#### Scenario: Existing database upgraded
- **WHEN** schema initialization runs on an older database, once or repeatedly
- **THEN** send history and attempt counts are kept
- **AND** only the latest of any duplicate unfired reminders remains pending

### Requirement: Job exclusion and leases
The command-line jobs SHALL hold a per-job exclusive lock and a shared planning lease. Morning and refresh SHALL use the same job lock.

#### Scenario: Same job already running
- **WHEN** a second process starts a job whose lock is held
- **THEN** it exits with code 75 without running the job

#### Scenario: Morning and poll overlap
- **WHEN** morning and poll run at the same time
- **THEN** both may hold the shared planning lease
- **AND** store transactions prevent stale overwrites and duplicate claims

#### Scenario: Exclusive planning change in progress
- **WHEN** morning, refresh or poll starts while an exclusive planning lease is held
- **THEN** it waits for that lease to be released

### Requirement: Atomic reminder claim
Poll MUST claim a reminder before sending it, and SHALL send only the payload returned by that claim.

#### Scenario: Competing polls
- **WHEN** two processes claim the same due reminder
- **THEN** exactly one receives a payload and may send it

#### Scenario: Reminder changed after listing
- **WHEN** a listed reminder is reworded or postponed before it is claimed
- **THEN** a reworded reminder is sent with its current message
- **AND** a postponed reminder stays pending with its attempt count unchanged

#### Scenario: Process stops after claiming
- **WHEN** the process stops after the claim commits and before the send result is handled
- **THEN** the reminder remains consumed and is not sent again automatically

### Requirement: Quiet hours
During configured quiet hours, poll SHALL send due leave reminders and SHALL leave every other due reminder unclaimed.

#### Scenario: Prep due in quiet hours
- **WHEN** a prep reminder becomes due during quiet hours
- **THEN** it stays pending and is reconsidered after quiet hours end

#### Scenario: Other poll messages
- **WHEN** poll runs during quiet hours
- **THEN** it does not perform location-driven replans, send service updates or send location questions

### Requirement: Obsolete preparation
Poll SHALL consume an eligible prep reminder without sending it when the plan is `too_imminent`, or when the event's current leave reminder is due or already consumed.

#### Scenario: Prep and leave both due
- **WHEN** both reminders are due, in either order
- **THEN** only the leave reminder is sent

#### Scenario: Leave still in the future
- **WHEN** prep is due and leave is not
- **THEN** prep is sent and leave remains pending

#### Scenario: Leave from an earlier generation
- **WHEN** the only consumed leave reminder has been retired
- **THEN** it does not suppress prep for the current plan

### Requirement: Event start and mutes
Poll SHALL consume a due prep or leave reminder without sending it once its event has started, and SHALL consume a claimed reminder without sending it while its event is muted.

#### Scenario: Event has started
- **WHEN** a due prep or leave reminder is claimed at or after the event start
- **THEN** no message is sent and the reminder is not retried

#### Scenario: Muted event while present
- **WHEN** a muted event's reminder is due and the user is at the destination
- **THEN** the reminder is consumed rather than deferred

### Requirement: Presence at the destination
Poll SHALL defer due prep and leave reminders only while reliable Home Assistant evidence places the user at the resolved destination, and SHALL dispatch normally when that evidence is missing or invalid.

#### Scenario: Reliable presence
- **WHEN** Home Assistant is enabled, distance plus reported accuracy is at most 100 metres, and the fix is no older than the smaller of the configured maximum age and five minutes
- **THEN** the reminder stays pending with its deadline and attempt count unchanged

#### Scenario: Unreliable evidence
- **WHEN** the fix is stale, dated in the future, without a time zone, invalid, missing accuracy, or less accurate than a configured nonzero limit
- **THEN** presence does not defer the reminder

#### Scenario: User leaves before the event
- **WHEN** a deferred reminder is still due and reliable presence ends before the event starts
- **THEN** the next poll applies the normal dispatch rules

### Requirement: Realtime buffer refresh
When realtime data is enabled, poll SHALL refresh eligible plans before dispatch and SHALL only increase an existing realtime buffer.

#### Scenario: Larger observed delay
- **WHEN** an upcoming plan with a pending reminder leaves within 60 minutes, or is at most 15 minutes overdue, and its matched delay exceeds the stored buffer
- **THEN** the plan and pending reminders move earlier by the added delay
- **AND** a reminder moved into the past becomes due now

#### Scenario: Missing or smaller observation
- **WHEN** realtime data is unavailable, unmatched or no larger than the stored buffer
- **THEN** the plan and its reminders are unchanged

### Requirement: Alert-driven replanning
Poll SHALL replan an upcoming event for each unseen alert that affects its route, and SHALL store the result when departure moves by at least five minutes or the set of transit systems and lines changes.

#### Scenario: Significant change
- **WHEN** a replan is significantly different and the stored plan is unchanged since it was read
- **THEN** the plan, its reminders and a service-update intent are committed together

#### Scenario: No significant change
- **WHEN** the replan is not significantly different
- **THEN** the alert is recorded as processed for that event and no service update is created

#### Scenario: Replan fails or becomes stale
- **WHEN** planning fails, returns an error other than `too_imminent`, or loses to a concurrent change
- **THEN** the alert is not recorded as processed for that event
- **AND** later polls may try again, up to five attempts within 15 minutes of the first

### Requirement: Location-driven replanning
When Home Assistant is enabled, poll SHALL replan upcoming departures inside the configured window outside quiet hours, unless the user is reliably at the destination, and SHALL accept only results that have a route and either move departure by at least five minutes or replace a plan that had no route.

#### Scenario: Only the route changes
- **WHEN** the lines change but departure moves by less than five minutes
- **THEN** the stored plan is unchanged and no location update is sent

#### Scenario: Arrival during planning
- **WHEN** reliable evidence shows the user at the destination after the routing request returns
- **THEN** the replan is discarded

#### Scenario: Action already due
- **WHEN** an accepted replan makes a reminder due, or its leave reminder was already consumed
- **THEN** poll runs normal reminder dispatch instead of sending a separate location update

### Requirement: Replan reminder safety
An accepted poll replan SHALL preserve consumed reminders, reminder IDs, attempt counts, user-set offsets and the existing prep interval.

#### Scenario: Reminder already due
- **WHEN** a replan moves departure later while a reminder is already due
- **THEN** that reminder's deadline does not move later

#### Scenario: Same journey replanned
- **WHEN** the new result describes the same journey with a smaller realtime buffer
- **THEN** the larger stored buffer is kept

#### Scenario: Event starts during planning
- **WHEN** the event has started by the time the replan is committed
- **THEN** the replan is rejected and no reminder is created

### Requirement: Job heartbeats
Poll SHALL record its heartbeat only after the run completes, and the morning digest SHALL warn when that heartbeat is missing or older than the configured limit.

#### Scenario: Database failure
- **WHEN** a SQLite operational error stops poll
- **THEN** the command exits with code 75 without recording or sending a heartbeat

#### Scenario: Notification failure
- **WHEN** a reminder send fails but the rest of the poll completes
- **THEN** the poll heartbeat is still recorded

## Evidence

This baseline was derived by static inspection. The tests were not run as part of this documentation work.

Source:

- `src/commutecompass/jobs/morning.py`
- `src/commutecompass/jobs/poll.py`
- `src/commutecompass/store.py`
- `src/commutecompass/joblock.py`
- `src/commutecompass/timeutil.py`
- `src/commutecompass/cli.py`

Tests:

- `tests/test_jobs.py`: `test_morning_calendar_failure_preserves_all_reminder_state`, `test_morning_successful_empty_calendar_cancels_only_today_pings`, `test_morning_stale_fetch_cannot_remove_or_replace_concurrently_committed_plan`, `test_morning_and_poll_reconcile_shift_across_0400`, `test_morning_reconciles_confirmed_changes_but_retains_transient_failure`, `test_morning_run_skips_past_pings`, `test_morning_schedules_pings_in_fall_back_hour`, `test_morning_flags_dead_poll_timer`
- `tests/test_jobs.py`: `test_poll_refresh_advances_in_place_before_dispatch`, `test_poll_refresh_keeps_safety_padding_on_non_actionable_observations`, `test_poll_discards_replan_when_refresh_commits_during_network`, `test_poll_replan_does_not_create_alarms_for_non_upcoming_event`, `test_poll_reconciliation_preserves_fired_retry_offsets_and_new_due`, `test_replan_safety_keeps_only_same_journey_padding_and_manual_interval`
- `tests/test_jobs.py`: `test_poll_new_alert_triggers_replan_and_service_update`, `test_poll_location_replan_outside_window_is_noop`, `test_poll_location_replan_skips_leg_only_change`, `test_poll_dispatch_claims_current_payload_after_concurrent_update`, `test_poll_does_not_claim_same_id_postponed_after_due_snapshot`, `test_poll_quiet_hours_suppresses_prep_not_leave`, `test_poll_quiet_hours_leaves_unclaimed_for_later`, `test_poll_notifier_exception_releases_and_continues`
- `tests/test_scheduling_coverage.py`: `test_morning_preserves_id_only_plan_and_reminder_on_cross_calendar_collision`, `test_morning_incomplete_page_cannot_retire_a_reminder`, `test_morning_schedules_new_primary_appointment_when_lookahead_fails`
- `tests/test_store.py`: `test_init_schema_migrates_only_unfired_duplicates`, `test_migration_and_repeat_init_preserve_send_history_not_infer_delivery`, `test_morning_compare_and_swap_cannot_overwrite_or_remove_concurrent_poll_change`, `test_morning_reconciliation_failure_rolls_back_plan_and_reminders`, `test_unchanged_morning_preserves_due_retry_and_consumed_leave`, `test_release_cannot_revive_superseded_generation`, `test_retired_leave_does_not_suppress_new_journey_prep`, `test_claim_ping_concurrent_threads_only_one_wins`, `test_day_views_compare_instants_include_both_folds_and_break_ties`
- `tests/test_poll_presence.py`: `test_radius_accuracy_and_age_boundaries`, `test_unreliable_fix_fails_open`, `test_same_venue_shifts_defer_without_mutating_then_depart_once`, `test_event_start_consumes_stale_alarms_without_sending`, `test_muted_present_rows_still_consumed`, `test_replan_rechecks_live_presence_after_blocking`, `test_due_actions_coalesce_independent_of_order`, `test_consumed_leave_suppresses_imminent_location_update`
- `tests/test_joblock.py`: `test_lock_held_raises_on_concurrent_acquire`, `test_lock_context_manager_releases_on_exception`
- `tests/test_cli.py`: `test_refresh_replans_like_morning_without_digest_heartbeat_or_alerts`, `test_poll_database_failure_exits_transient_without_heartbeat`
- `tests/test_clarification_delivery.py`: `test_poll_defers_in_quiet_hours_and_delivers_observed_question_once`

Based on source only, with no direct test identified: waiting for an exclusive planning lease, the exit code for a held morning or poll job lock, process loss after a reminder claim, and the limits on failed alert replans.
