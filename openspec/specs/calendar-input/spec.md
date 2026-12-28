# Calendar Input Specification

## Purpose

Define how CommuteCompass signs in to Google Calendar, reads events from the configured calendars, and decides whether a result is complete enough to act on. Creating and writing the flexible-blocks calendar is out of scope.

## Requirements

### Requirement: Sign-in keeps calendar read access

Interactive sign-in SHALL request the calendar read scope and the app-created-calendar scope. It SHALL save a token only when Google grants the read scope and a refresh token, and SHALL record the scopes actually granted.

#### Scenario: Only read access is granted

- **WHEN** the user grants read access but declines the app-created-calendar scope
- **THEN** the token is saved with the read scope only, and `commutecompass oauth` succeeds and reports that flexible blocks cannot be created

#### Scenario: Lasting read access is not granted

- **WHEN** the grant lacks the read scope or a refresh token
- **THEN** sign-in fails, any previously saved token is unchanged, and `commutecompass oauth` exits with code 78

### Requirement: Saved tokens refresh with their own scopes

An expired token SHALL be refreshed using the scopes saved with it, or no scopes if none were saved. The refresh SHALL NOT request scopes from the current sign-in list that the token does not record.

#### Scenario: Older read-only token

- **WHEN** an expired token records only the read scope
- **THEN** the refresh names only the read scope and the refreshed token is saved

#### Scenario: Token cannot be used

- **WHEN** the token file is missing, unreadable or invalid, or Google rejects the refresh
- **THEN** an authentication error tells the user to run `commutecompass oauth`, without quoting the token contents

### Requirement: Token replacement is private and atomic

Tokens SHALL be written to a synced temporary file with mode 0600 in the token's directory, which then atomically replaces the token file.

#### Scenario: Write fails

- **WHEN** writing, flushing, syncing or replacing the file fails
- **THEN** the previous token keeps its contents and mode, and the temporary file is removed

### Requirement: Every enabled calendar is read in full

The client SHALL query each enabled calendar for the requested window, with recurring events expanded into occurrences, and follow pagination to the last page. It SHALL skip disabled calendars.

#### Scenario: Multiple pages

- **WHEN** a response includes a next-page token
- **THEN** events from every page are returned

#### Scenario: A later page or calendar is invalid

- **WHEN** a later response is not a mapping, or its `items` value is not a list
- **THEN** the whole fetch fails and earlier results are not returned as if complete

### Requirement: Timed events are normalized

The client SHALL return timed events with start and end in `America/New_York`. It SHALL keep the original title and location, use `(No title)` when the title is missing, and apply a calendar's configured display title separately. Cancelled and all-day events SHALL be excluded.

#### Scenario: Event from another timezone

- **WHEN** an event time has an explicit offset, or in default mode is paired with a separate timezone field
- **THEN** the event represents the same instant in New York time

#### Scenario: All-day event

- **WHEN** an event has valid date-only bounds
- **THEN** it is not returned for planning

### Requirement: Remote events are recognized conservatively

An event SHALL be marked remote only when every separated part of its location is a recognized meeting provider’s join URL or a complete remote label, or when it has no location but has conference data. URL recognition SHALL check both the host and join path, not just the scheme or a provider name in the text.

#### Scenario: Venue or map link
- **WHEN** the location is a venue website, a map link or an unrelated host with a meeting-like path
- **THEN** the URL alone does not mark the event remote

#### Scenario: Remote label only

- **WHEN** the location is `Microsoft Teams Meeting`, a Zoom join link or a Google Meet meeting link
- **THEN** the event is marked remote

#### Scenario: Hybrid event or similar venue name

- **WHEN** the location also includes a street address, or is a name such as `Zoom Recording Studio`
- **THEN** the event is not marked remote

#### Scenario: No location or conference

- **WHEN** an event has neither a location nor conference data
- **THEN** it is not marked remote

### Requirement: Scheduling jobs require complete input

The morning, refresh, tomorrow and alarm-publishing paths SHALL use strict mode. Strict mode SHALL fail the fetch on missing `items`, a malformed event, an unknown status, a timed event without explicit offsets, a non-positive duration, or an invalid or repeated page token. Default mode SHALL treat missing `items` as empty, and SHALL skip malformed events with a warning that contains only their index.

#### Scenario: Strict fetch contains a malformed event

- **WHEN** a scheduling job receives an event with no usable identity or time
- **THEN** the fetch fails instead of omitting the event

#### Scenario: Default fetch contains a malformed event

- **WHEN** a default-mode caller, such as clarification answer verification, receives a mix of valid and malformed events
- **THEN** valid events are returned and the log omits event contents

### Requirement: Failed reads do not prove events were removed

Scheduling jobs SHALL treat a failed fetch as unknown, not as an empty calendar. They SHALL retire existing plans and reminders as absent only after complete reads.

#### Scenario: Morning query is incomplete

- **WHEN** the current-day or lookahead query fails
- **THEN** existing plans and reminders are kept

#### Scenario: Lookahead alone fails

- **WHEN** the current-day query succeeds but the lookahead query fails during a normal morning run
- **THEN** new, upcoming current-day events can still be scheduled without replacing existing plans

#### Scenario: Silent refresh is incomplete

- **WHEN** either query fails during `commutecompass refresh`
- **THEN** the command exits with code 75 and leaves plans and reminders unchanged

#### Scenario: Complete empty result

- **WHEN** a complete read confirms that a stored event no longer exists
- **THEN** its plan and reminders can be retired

### Requirement: Conflicting event identities fail safely

Occurrences SHALL be identified by calendar ID and event ID. Identical observations SHALL be merged, and conflicting versions of one occurrence SHALL fail the result. If different calendars share an event ID, the morning job SHALL preserve the existing plan and reminder for that ID.

#### Scenario: Two calendars share an event ID

- **WHEN** morning planning finds the same event ID in two calendars
- **THEN** it does not choose one to overwrite the stored plan or reminder

#### Scenario: Conflicting versions across windows

- **WHEN** the tomorrow job's windows contain different versions of the same occurrence
- **THEN** it does not publish a wake time from that result

## Evidence

Source:

- `src/commutecompass/calendar_client.py`
- `src/commutecompass/jobs/morning.py`
- `src/commutecompass/jobs/tomorrow.py`
- `src/commutecompass/clarify_cli.py`
- `src/commutecompass/cli.py`

Tests:

- `tests/test_calendar_client.py`
  - Sign-in and tokens: `test_sign_in_records_granted_scopes_and_never_loses_read_access`, `test_saved_token_refreshes_with_only_its_own_scopes`, `test_corrupt_token_raises_safe_auth_error`, `test_refresh_error_raises_auth_error`, `test_save_credentials_atomic_private_file`, `test_save_credentials_failure_preserves_old_file`
  - Fetching: `test_fetch_events_handles_pagination`, `test_fetch_events_rejects_partial_results`, `test_fetch_events_skips_disabled_calendars`, `test_fetch_events_skips_malformed_items_in_mixed_batch`
  - Normalization: `test_fetch_events_skips_cancelled`, `test_fetch_events_skips_all_day`, `test_fetch_events_flags_virtual_only`, `test_fetch_events_uses_display_title_only_for_configured_calendar`, `test_fetch_events_converts_explicit_offset_to_nyc`, `test_fetch_events_converts_naive_datetime_with_timezone_field_to_nyc`
- `tests/test_cli.py`: `TestOauthCommand.test_declined_calendar_access_is_a_config_error`, `test_refresh_replans_like_morning_without_digest_heartbeat_or_alerts`
- `tests/test_scheduling_coverage.py`: `test_morning_preserves_id_only_plan_and_reminder_on_cross_calendar_collision`, `test_morning_incomplete_page_cannot_retire_a_reminder`, `test_morning_schedules_new_primary_appointment_when_lookahead_fails`, `test_shortcut_incomplete_page_cannot_authorize_later_replacement`
- `tests/test_jobs.py`: `test_morning_calendar_failure_preserves_all_reminder_state`, `test_morning_successful_empty_calendar_cancels_only_today_pings`
- `tests/test_jobs_tomorrow.py`: `test_calendar_fetch_failure_returns_none`, `test_conflicting_occurrence_across_windows_does_not_publish`

Coverage gap: strict-mode tests cover missing `items` and an unidentifiable event. The rules for unknown status, explicit offsets, non-positive duration and page tokens come from source; no direct `CalendarClient` test for them was found. The refresh test checks for a non-zero exit; the specific code 75 comes from `cli.py`.
