# Calendar Blocks Specification

## Purpose

Let a trusted local client set aside time for a chosen activity on one dedicated calendar, and show that time in Today. Flexible blocks are not commitments: nothing plans, reminds or sets alarms around them, and all other calendars stay read-only.

The surrounding snapshot and socket are specified in [Today Service](../today-service/spec.md).

## Requirements

### Requirement: Separate blocks calendar
Blocks SHALL be read from and written to only the calendar named by `today.blocks_calendar_id`. That ID SHALL NOT appear among the configured calendars, even as a disabled one, and SHALL NOT be added to the shared configuration used by planning and alarms.

#### Scenario: Not configured
- **WHEN** no blocks calendar is configured
- **THEN** Today omits `flexible_blocks`, and `POST /v1/blocks` returns 503

#### Scenario: Unusable setting
- **WHEN** the ID is blank, is not a string, has surrounding whitespace or matches a configured calendar regardless of case
- **THEN** Today refuses to start

### Requirement: Blocks never affect the schedule
A block SHALL only add an entry to `timeline.flexible_blocks`. It SHALL NOT change commitments, usable or trailing intervals, sleep, alarms, journeys, expiries, the plan or its revision, and SHALL NOT be available through event details.

#### Scenario: Block overlaps protected time
- **WHEN** blocks overlap free time, preparation, a commitment or the sleep window
- **THEN** the rest of Today and the whole plan are the same as without blocks

#### Scenario: Block changes
- **WHEN** a block is added between refreshes and the schedule is unchanged
- **THEN** Today shows it and the plan's revision does not advance

#### Scenario: Traveling
- **WHEN** travel mode is active
- **THEN** blocks are still shown, for the travel waking day, under the same rules

### Requirement: Block feed
Today SHALL list timed blocks that overlap the waking day, ordered by start and then ID, and keep the first 32. Each SHALL have only `id`, `label`, `start_at` and `end_at`. Times are not clipped to the day. Labels are one line of at most 80 characters, or null.

#### Scenario: Day edges
- **WHEN** a block ends exactly at day start or starts exactly at day end
- **THEN** it is left out

#### Scenario: Other calendar items
- **WHEN** an item is all-day or cancelled
- **THEN** it is left out without making the read incomplete

### Requirement: Unknown is not empty
`flexible_blocks` SHALL be an empty array only after a complete read found none. It SHALL be omitted when blocks are not configured, not fully read or not usable, or when the timeline is unavailable.

#### Scenario: Incomplete read
- **WHEN** a page fails, an item is malformed or duplicated, or a page token is invalid or repeats
- **THEN** the whole field is omitted rather than showing some blocks as if they were all

#### Scenario: Evidence expires before the timeline
- **WHEN** block evidence would expire before the timeline
- **THEN** the field is omitted and the timeline's expiry is unchanged

#### Scenario: No room in the document
- **WHEN** adding blocks would exceed the Today size limit or fail validation
- **THEN** blocks are omitted, and the timeline and any weather are kept

### Requirement: Block reads cannot cost the schedule
Blocks SHALL be read after the ordinary calendars, for at most four seconds and only within the time left for collection. Showing blocks SHALL NOT require write permission.

#### Scenario: Slow blocks calendar
- **WHEN** the read does not finish in time
- **THEN** it is abandoned and the schedule is published without blocks

#### Scenario: Schedule used the available time
- **WHEN** no time is left after reading the schedule
- **THEN** the blocks calendar is not contacted

### Requirement: Strict creation request
`POST /v1/blocks` SHALL accept only a UTF-8 JSON object of at most 4,096 bytes containing exactly `request_id`, `title`, `start_at`, `end_at` and `timezone`. An invalid request SHALL return 400 `invalid_request` without contacting Google.

#### Scenario: Field breaks its rule
- **WHEN** any field does not meet its rule in this table
- **THEN** the response is 400 `invalid_request` and Google is not contacted

| Field | Rule |
|---|---|
| `request_id` | 32 lowercase hexadecimal characters |
| `title` | One line of 1 to 200 characters, not blank |
| `start_at` | Whole UTC seconds ending in `Z`, within five minutes of the server clock |
| `end_at` | Whole UTC seconds ending in `Z`, 5 minutes to 4 hours after the start |
| `timezone` | Known IANA time zone |

#### Scenario: Values at the limits
- **WHEN** the start is exactly five minutes from the server clock, or the length is exactly 5 minutes or 4 hours
- **THEN** the request is accepted

#### Scenario: Unexpected content
- **WHEN** a field is missing, extra or repeated
- **THEN** the response is 400

#### Scenario: Bad framing
- **WHEN** `Content-Length` is missing, repeated or different from the body, or the request uses a transfer encoding or `Expect`
- **THEN** the response is 400 `invalid_request` and nothing is created

#### Scenario: Wrong method
- **WHEN** a request without a body uses another method on this route
- **THEN** the response is 405 and names POST in `Allow`

### Requirement: Private event with fixed content
The service SHALL insert one private, busy event with the requested title, times and time zone. It SHALL have no guests, location, description or reminders, and Google SHALL be asked to send no updates.

#### Scenario: Created
- **WHEN** Google confirms an event that matches the request
- **THEN** the response is 200 with `version`, `id`, the full title as `label`, `start_at`, `end_at` and `timezone`

#### Scenario: Matching the feed
- **WHEN** the block later appears in Today
- **THEN** it has the same `id`, although its label may be shorter

### Requirement: Idempotent creation
The `request_id` SHALL be the Google event ID, so repeating a request cannot create a second block. The service SHALL report success only after confirming that the stored event matches.

#### Scenario: Reply lost
- **WHEN** a request returned 503 after Google had created the event, and the same request is sent while its start is still accepted
- **THEN** the response is 200 for the existing block

#### Scenario: Retry too late
- **WHEN** the same request is sent after its start is more than five minutes in the past
- **THEN** the response is 400, whether or not the block exists

#### Scenario: ID already used
- **WHEN** the event with that ID has a different title, time or time zone, or was deleted
- **THEN** the response is 409 `conflict` and that event is unchanged

#### Scenario: Outcome unknown
- **WHEN** Google's reply is lost, invalid or does not match the request
- **THEN** the response is 503 `unavailable`, which does not mean that nothing was created

### Requirement: Bounded writes
Across all callers, the service SHALL allow two writes at once, 20 new blocks and 60 attempts in any hour. Counts are kept in memory and reset on restart. A request over a limit SHALL return 503.

#### Scenario: Two writes running
- **WHEN** a third valid request arrives
- **THEN** it is refused at once, and reads are still served

#### Scenario: Caller has gone
- **WHEN** a write outlasts its caller
- **THEN** it keeps its slot until it actually ends

#### Scenario: What uses the allowance
- **WHEN** a request is a confirmed replay, a conflict or a definite failure
- **THEN** it counts as an attempt but not as a new block

#### Scenario: Uncertain creation
- **WHEN** an insert may have succeeded but was not confirmed
- **THEN** it counts as a new block

### Requirement: Bounded reply time
The service SHALL stop waiting for a write 9 seconds after accepting the connection and SHALL limit sending the reply to 9.5 seconds. It SHALL NOT start an insert after the write deadline.

#### Scenario: Google stalls during sign-in
- **WHEN** the access token arrives after the deadline
- **THEN** the caller has received 503 and no event is inserted

#### Scenario: Google stalls during insertion
- **WHEN** the insert is still running at the deadline
- **THEN** the caller receives 503 and the outcome is unknown

### Requirement: Prompt display of new blocks
Each confirmed creation or replay SHALL request an early Today refresh, starting at least 10 seconds after the previous collection began. The reply SHALL NOT wait for it.

#### Scenario: Several blocks
- **WHEN** several blocks are confirmed close together
- **THEN** they share one early refresh

#### Scenario: Created during a refresh
- **WHEN** a block is confirmed while collection is running
- **THEN** another early refresh follows, because that collection may have missed it

### Requirement: Limited authority
Any process that can open the Today socket SHALL be able to create blocks, including every member of a configured reader group. The API SHALL NOT edit or delete events or write to another calendar. Titles, request IDs, calendar IDs and credentials SHALL NOT be logged by the write path.

#### Scenario: Missing permission
- **WHEN** the token is missing or refused, or lacks permission to write blocks
- **THEN** creation returns 503 and Today's read routes keep working

#### Scenario: Provider error
- **WHEN** Google returns an error containing private text
- **THEN** neither the response nor the logs contain it

### Requirement: Dedicated calendar setup
`commutecompass blocks-calendar create` SHALL create a "Flexible blocks" calendar only if none is configured, the saved token has the app-created calendar permission and the whole calendar list was checked. It SHALL print the new ID and SHALL NOT edit the configuration.

#### Scenario: Calendar already exists
- **WHEN** a listed calendar has the expected name or description
- **THEN** the command prints its ID, creates nothing and exits 78

#### Scenario: Check or creation is inconclusive
- **WHEN** the calendar list cannot be read, or the creation reply is lost
- **THEN** the command exits 75, and a later run checks the list again before creating anything

#### Scenario: Permission missing
- **WHEN** the token is missing or read-only, or Google refuses creation
- **THEN** the command exits 78 and creates nothing

#### Scenario: Existing calendar not visible
- **WHEN** a calendar was removed from the list, had both its name and description changed, belongs to another account or is not listed yet
- **THEN** the check cannot detect it, and the command may create another

## Evidence

Based on reading the source and tests; no tests were run for this baseline. Google is synthetic in the cited tests, and tests that use the real Unix listener are skipped outside Linux.

### Sources

- Feed: `src/commutecompass/today/blocks.py`, `src/commutecompass/today/projection.py`, `src/commutecompass/today/snapshot.py`
- Requests and writes: `src/commutecompass/today/block_request.py`, `src/commutecompass/today/block_writer.py`, `src/commutecompass/today/http.py`
- Configuration, collection and refresh: `src/commutecompass/today/service.py`
- Setup: `src/commutecompass/today/blocks_calendar.py`, `src/commutecompass/cli.py`, `src/commutecompass/calendar_client.py`
- Schema and access: `src/commutecompass/today/today.schema.json`, `nix/module.nix`

### Tests

- `tests/test_today_blocks.py`: `test_blocks_only_ever_add_their_own_field`, `test_a_changed_block_does_not_advance_the_schedule_revision`, `test_unusable_blocks_evidence_is_omitted_alone`, `test_no_blocks_differs_from_unknown_and_needs_a_timeline`, `test_feed_keeps_ordered_timed_blocks_that_overlap_the_day`, `test_feed_keeps_the_first_32_blocks`, `test_an_incomplete_read_is_unknown`, `test_collection_differs_only_in_blocks`, `test_a_stalled_blocks_read_is_abandoned`, `test_blocks_are_skipped_when_the_schedule_used_the_time`, `test_blocks_calendar_is_not_in_the_shared_config`, `test_unusable_blocks_calendar_stops_today`
- `tests/test_today_block_writer.py`: `test_creates_exactly_the_specified_event`, `test_the_reply_has_the_whole_title_and_the_feed_a_short_one`, `test_the_same_request_again_returns_the_same_block`, `test_reused_id_with_different_values_is_a_conflict`, `test_a_deleted_block_is_a_conflict_not_a_success`, `test_missing_permission_only_makes_creation_unavailable`, `test_invalid_requests_never_reach_google`, `test_limits_themselves_are_allowed`, `test_hourly_limit_counts_blocks_not_replays`, `test_hourly_limit_also_bounds_replays`, `test_a_third_write_is_refused_until_a_running_one_ends`, `test_the_reply_does_not_outlast_its_deadline`, `test_nothing_private_is_logged`, `test_http_without_a_blocks_calendar_is_unavailable`, `test_http_rejects_bad_framing_with_the_routes_own_error`, `test_http_other_routes_keep_their_rules`, `test_http_reply_is_sent_after_a_write_uses_all_its_time`, `test_reads_and_refusals_are_served_while_writes_are_at_capacity`, `test_new_blocks_bring_one_spaced_refresh`
- `tests/test_cli.py`, `TestBlocksCalendarCreate`: `test_creates_one_calendar_and_prints_its_id`, `test_refuses_when_already_configured`, `test_run_again_after_a_lost_reply_finds_the_first_calendar`, `test_creates_nothing_without_permission_or_a_full_check`
- `tests/test_calendar_client.py`: `test_saved_token_refreshes_with_only_its_own_scopes`, `test_sign_in_records_granted_scopes_and_never_loses_read_access`

### Known limits

- The cited tests do not send a retry after the five-minute start window, or publish blocks that exceed the document size limit. Those scenarios rest on the source.
- The restriction to app-created calendars is Google's. The service requests that permission but cannot demonstrate its enforcement with synthetic tests.
