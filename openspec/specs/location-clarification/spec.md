# Location Clarification Specification

## Purpose

Define how CommuteCompass asks about unresolved event locations, saves the user's answers, and applies them to plans, reminders and wake times.

## Requirements

### Requirement: Questions follow successful calendar reads

The system SHALL create a question for a future event whose plan has the error `location_unresolved`, unless a configured override or saved rule applies. Only a successful live planning window SHALL add or remove questions.

#### Scenario: Unresolved future event

- **WHEN** a live planning run cannot resolve an upcoming event's location
- **THEN** one question with a unique reply code is stored for that occurrence

#### Scenario: Event changes or disappears

- **WHEN** a newer successful read shows that the event was removed, or that its time, title, location or series changed
- **THEN** the old reply code no longer works

#### Scenario: Older read finishes late

- **WHEN** an older read finishes after a newer read of an overlapping window
- **THEN** it does not restore questions the newer read removed

#### Scenario: Dry run

- **WHEN** the alarm or tomorrow job runs with `--dry-run`
- **THEN** no question is added to live state

#### Scenario: Question storage fails

- **WHEN** questions cannot be updated because of a storage error
- **THEN** a warning is logged and the planning job continues

### Requirement: Poll delivers questions with limited retries

Each poll SHALL send at most one eligible question, after due reminders and alarm refresh. It SHALL claim the question for 60 seconds before sending and SHALL make at most three attempts. Quiet hours and event mutes SHALL delay delivery without using an attempt.

#### Scenario: Quiet hours

- **WHEN** a question is waiting during quiet hours
- **THEN** it is not claimed and remains eligible afterwards

#### Scenario: Polls overlap

- **WHEN** two polls try to claim the same question
- **THEN** only one receives it

#### Scenario: Send succeeds

- **WHEN** the notifier accepts the question before its claim expires
- **THEN** it is not sent again, but can still be answered until the event starts

#### Scenario: Send fails or the process stops

- **WHEN** delivery is not confirmed
- **THEN** another attempt can be made after the claim expires, up to three in total

#### Scenario: Attempts are used up

- **WHEN** all three attempts fail
- **THEN** the question is no longer sent but remains available from `commutecompass clarify list`

### Requirement: Prompts omit the raw location

A prompt SHALL include the event's display title, New York start time, calendar name when available, reply code and answer formats. It SHALL NOT include the raw location or conference URL.

#### Scenario: Unresolved venue link

- **WHEN** a future event has a non-meeting URL, no override or saved rule, and live planning returns `location_unresolved`
- **THEN** the event qualifies for a question without exposing the URL

#### Scenario: Location contains a private URL

- **WHEN** a question is sent for an event whose location contains a URL
- **THEN** the message identifies the event without showing the URL

### Requirement: Answers are checked against the current calendar

Before saving an answer, the CLI SHALL fetch the event again and confirm that it is unexpired, unchanged, unambiguous and not covered by a configured override.

#### Scenario: Answer no longer applies

- **WHEN** the code is unknown or expired, or the event changed, moved or became ambiguous
- **THEN** nothing is saved and the command exits with code 65

#### Scenario: Calendar cannot be checked

- **WHEN** the calendar request or authentication fails
- **THEN** nothing is saved, private error details are omitted, and the command exits with code 75

#### Scenario: Identical answer is repeated

- **WHEN** the same answer is submitted again while its rule is unchanged and the event is still upcoming
- **THEN** the existing rule is returned and no duplicate is created

### Requirement: Answer scope is explicit

`clarify answer` SHALL require exactly one of `--remote` or `--at ADDRESS`, and SHALL default to the current occurrence. `series` and `always` scopes SHALL require `--confirm` and a non-empty location label. `series` SHALL also require a recurring event.

#### Scenario: Default scope

- **WHEN** an answer is saved without `--scope`
- **THEN** it applies only to that calendar occurrence, start time and location label

#### Scenario: Series scope

- **WHEN** a confirmed `series` answer is saved
- **THEN** it applies to events in the same calendar and recurring series with the same normalized location label

#### Scenario: Always scope

- **WHEN** a confirmed `always` answer is saved
- **THEN** it applies to the same normalized location label in any calendar

#### Scenario: Options are invalid

- **WHEN** the destination options are missing or combined, or a broad scope lacks `--confirm`
- **THEN** nothing is saved and the command exits with code 64

### Requirement: The most specific rule wins

Rules SHALL be matched against the original calendar event in the order `once`, `series`, `always`. A configured location override SHALL take precedence over every rule.

#### Scenario: Several rules match

- **WHEN** an event matches both a `once` rule and a broader rule
- **THEN** the `once` rule is used

#### Scenario: Location label changes

- **WHEN** a later occurrence has a different location label
- **THEN** rules saved for the old label do not apply

### Requirement: Rule changes require the current revision

`clarify rules list` SHALL show each rule's ID, revision, scope and destination. Editing or forgetting a rule SHALL require its current revision. Editing a `series` or `always` rule SHALL also require `--confirm`.

#### Scenario: Stale revision

- **WHEN** an edit or removal names an old revision
- **THEN** the rule is unchanged and the command exits with code 65

#### Scenario: Rule is forgotten

- **WHEN** the current revision is forgotten and the event is still unresolved
- **THEN** a later successful observation creates a question with a new code

### Requirement: Saved changes survive refresh failures

Each answer, edit or removal SHALL be saved with pending refresh work in one transaction. Pending work SHALL remain until plans and, when alarms are enabled, the wake schedule have been refreshed. Poll SHALL retry it after normal reminder work. A completed retry SHALL NOT clear changes made after that retry began.

#### Scenario: Calendar or Home Assistant is unavailable

- **WHEN** a decision is saved but its plan or wake refresh fails
- **THEN** the command reports the pending refresh and exits with code 75, and a later poll retries it

#### Scenario: Plan was replaced during refresh

- **WHEN** another process changes an affected plan after refresh began
- **THEN** the newer plan is not overwritten and the refresh remains pending

#### Scenario: Safety wake is accepted

- **WHEN** Home Assistant accepts a safety schedule because only locations outside the changed rules remain unresolved
- **THEN** pending work is cleared, but the command exits with code 75 and explains that the updated wake could not be computed

#### Scenario: Travel mode is active

- **WHEN** a decision is saved while travel mode is active
- **THEN** the command exits successfully, reports that refresh is paused, and keeps the work pending until travel mode is cleared

### Requirement: Refreshed plans replace obsolete reminders

For affected events in the current planning day, refresh SHALL replace the plan and reminders together. Newly overdue actions SHALL be made due without repeating actions already consumed under the refreshed plan. Later days SHALL affect only the wake schedule.

#### Scenario: Physical event becomes remote

- **WHEN** an event with a stored commute is answered with `--remote`
- **THEN** its leave reminder is retired and its preparation reminder uses the remote preparation time

#### Scenario: Refresh is retried

- **WHEN** a due action has already been sent and a later poll retries the pending refresh
- **THEN** the action is not sent again

#### Scenario: Tomorrow's event is answered

- **WHEN** the answered event belongs to the next planning day
- **THEN** the wake schedule can change, but no active reminder is created for that event

### Requirement: Clarification changes are serialized

Answers, edits, removals and refresh recovery SHALL use a clarification lock. Saving a change SHALL also take an exclusive planning lock. The planning lock SHALL NOT be held exclusively during calendar or refresh requests.

#### Scenario: Planning is active

- **WHEN** an answer is submitted while another process holds the planning lock
- **THEN** nothing is saved and the command exits with code 75

#### Scenario: Refresh is waiting on the calendar

- **WHEN** clarification refresh is waiting for a calendar response
- **THEN** morning and poll can run, but another clarification answer exits with code 75

## Evidence

Source:

- `src/commutecompass/clarification.py`
- `src/commutecompass/clarification_delivery.py`
- `src/commutecompass/clarify_cli.py`
- `src/commutecompass/cli.py`
- `src/commutecompass/planner.py`
- `src/commutecompass/joblock.py`
- `src/commutecompass/store.py`
- `src/commutecompass/alarm.py`
- `src/commutecompass/jobs/morning.py`
- `src/commutecompass/jobs/tomorrow.py`
- `src/commutecompass/jobs/poll.py`

Tests:

- `tests/test_clarification.py`: `test_rule_scopes_use_calendar_identity_and_original_location_fingerprint`, `test_broad_rule_requires_a_nonempty_label_and_series_identity_where_applicable`, `test_answer_rejects_changed_or_expired_occurrence`, `test_newer_empty_window_cancels_prompt_without_resurrecting_it_on_late_fetch`, `test_answer_retry_keeps_rule_and_pending_generation_unchanged`, `test_revision_cas_and_pending_generation_survive_edit_and_forget`, `test_overlapping_claims_have_one_winner_and_success_survives_restart`, `test_claim_skips_mutes_and_exhausts_failed_and_abandoned_delivery_retries`
- `tests/test_clarification_delivery.py`: `test_poll_defers_in_quiet_hours_and_delivers_observed_question_once`, `test_dry_run_does_not_register_a_location_question_in_live_state`
- `tests/test_clarify_cli.py`: `test_remote_answer_replaces_old_commute_with_prep_and_refreshes_wake`, `test_answer_requires_current_unambiguous_calendar_occurrence`, `test_broad_answer_needs_explicit_confirmation`, `test_edit_and_forget_use_current_revision_and_preserve_the_explicit_scope`, `test_saved_answer_stays_pending_until_poll_can_finish_refresh`, `test_answer_makes_overdue_action_due_once_across_recovery_retries`, `test_recovery_enqueues_missing_overdue_prep_after_morning_wins`, `test_recovery_calendar_fetch_allows_morning_and_poll_without_admitting_conflicting_answer`, `test_answer_for_tomorrow_updates_wake_without_installing_active_reminders`, `test_answer_does_not_write_while_planning_is_active`
- `tests/test_planner.py`: `test_forgetting_remote_rule_restores_calendar_commute_from_stored_event`
- `tests/test_travel.py`: `test_clarification_recovery_waits_while_traveling`

Coverage gap: the safety-wake exit status and the storage-failure behavior come from source; no direct test was found.

Delivery limit: in stdout mode, a successful send means the relay output was written. It does not confirm that the user received the message.
