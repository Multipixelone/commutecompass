# Notification Delivery Specification

## Purpose

Define how CommuteCompass formats messages, sends them through Telegram, standard output or Home Assistant, and handles failed sends. Deciding when a reminder is due is covered by the schedule-dispatch specification.

## Requirements

### Requirement: Primary notifier
The system SHALL send through Telegram when `notify.mode` is `telegram`, and through framed standard output otherwise.

#### Scenario: Telegram mode
- **WHEN** `notify.mode` is `telegram`
- **THEN** messages are sent directly to the configured chat with the Telegram Bot API

#### Scenario: Standard output mode
- **WHEN** `notify.mode` is `stdout`
- **THEN** messages are written as frames for a downstream relay

### Requirement: Telegram acknowledgement
The Telegram notifier SHALL report success only when every request returns HTTP 200 with a JSON object whose `ok` value is exactly `true`.

#### Scenario: Invalid acknowledgement
- **WHEN** a response is not HTTP 200, is not valid JSON, or has a missing, false or non-boolean `ok` value
- **THEN** the send is reported as failed

#### Scenario: Network error
- **WHEN** the HTTP client reports a request error
- **THEN** the send is reported as failed without raising the error to the job

### Requirement: Long Telegram messages
The Telegram notifier SHALL split messages longer than 3,900 characters into ordered chunks within that limit, without losing content.

#### Scenario: Supported MarkdownV2
- **WHEN** a long message contains escaped text, bold spans or simple links that each fit in a chunk
- **THEN** no span, link or escape pair is split
- **AND** each chunk is valid by itself

#### Scenario: Unsupported or oversized entity
- **WHEN** a long MarkdownV2 message contains unsupported markup or an entity larger than one chunk
- **THEN** the whole message is sent as escaped literal text, keeping its content but not its styling

#### Scenario: Chunk failure
- **WHEN** one chunk fails
- **THEN** no later chunk is sent and the whole message is reported as failed
- **AND** a later retry may repeat chunks that Telegram already accepted

### Requirement: Private transport logs
Telegram failure logs MUST NOT contain the bot token, chat ID, request URL, message text or response body.

#### Scenario: Telegram failure
- **WHEN** a Telegram request fails
- **THEN** the log contains only the status, the exception type or a fixed acknowledgement error

### Requirement: Standard output framing
The standard output notifier SHALL write each message between an exact `===COMMUTECOMPASS-MSG===` line and an exact `===COMMUTECOMPASS-END===` line, and SHALL flush the stream after each message.

#### Scenario: Marker inside a message
- **WHEN** a body line exactly matches either marker
- **THEN** that line is prefixed with a zero-width space so that it cannot end or start a frame

#### Scenario: Long message
- **WHEN** a message exceeds the Telegram chunk limit
- **THEN** it is written in one frame without splitting

#### Scenario: Broken output pipe
- **WHEN** writing or flushing fails with an operating system error
- **THEN** the send is reported as failed without raising the error

### Requirement: OpenClaw relay parsing
The `contrib/openclaw-send.sh` relay SHALL send each complete, nonempty frame as one OpenClaw message, and SHALL continue with later valid frames after a framing error.

#### Scenario: Valid frames
- **WHEN** the input contains several complete frames
- **THEN** the relay calls `openclaw message send` once per frame, in order, with the configured channel and target

#### Scenario: Invalid framing
- **WHEN** the input has text outside a frame, a nested start, an unmatched end, an empty body or an unfinished frame
- **THEN** the invalid content is not sent and is counted as a failure

#### Scenario: Missing target
- **WHEN** `OPENCLAW_TARGET` is unset or empty
- **THEN** the relay exits with an error before reading messages

### Requirement: OpenClaw relay results
The relay SHALL exit with a nonzero status after any framing or send failure, and MUST NOT write message text to its own diagnostics.

#### Scenario: OpenClaw send fails
- **WHEN** an OpenClaw call fails
- **THEN** the relay logs the message number and byte count, processes the remaining frames and exits with status 1

#### Scenario: Failure after framing succeeds
- **WHEN** CommuteCompass writes a frame successfully but OpenClaw later fails to deliver it
- **THEN** CommuteCompass still treats the send as successful and does not retry it

### Requirement: Additional Home Assistant alarm
When configured, poll SHALL call the Home Assistant alarm service for the selected reminder kinds, but only after the primary send succeeds.

#### Scenario: Primary send fails
- **WHEN** the primary notifier reports failure
- **THEN** the Home Assistant alarm is not called for that attempt

#### Scenario: Home Assistant alarm fails
- **WHEN** the primary send succeeds and the alarm call reports failure
- **THEN** the reminder stays consumed and neither message is retried

#### Scenario: Plain text payload
- **WHEN** a MarkdownV2 message is sent to Home Assistant
- **THEN** its escape characters are removed once
- **AND** configured extra data may override the default title and message

#### Scenario: Incomplete configuration
- **WHEN** Home Assistant or its alarm is disabled, its URL or token is missing, or its service is not in `domain.service` form
- **THEN** no additional alarm notifier is created

### Requirement: Reminder send retries
Poll SHALL release a failed prep or leave reminder for a later poll only while fewer than five sends have been attempted and no more than 15 minutes have passed since its scheduled time.

#### Scenario: Temporary failure
- **WHEN** a leave send returns failure or raises an exception within both limits
- **THEN** the reminder returns to pending with one more recorded attempt
- **AND** it is not attempted again in the same poll run

#### Scenario: Retry limit reached
- **WHEN** the fifth send fails, or a send fails more than 15 minutes after the scheduled time
- **THEN** the reminder stays consumed

#### Scenario: Late first attempt
- **WHEN** a reminder is first claimed more than 15 minutes late and its event has not started
- **THEN** one send is attempted, but a failure is not retried

#### Scenario: Other reminder kinds
- **WHEN** sending a stored reminder other than prep or leave fails
- **THEN** it stays consumed and is not retried

### Requirement: Durable service updates
The system SHALL store each service-update intent with its accepted replan and SHALL retry it without needing another route change.

#### Scenario: Delivery fails
- **WHEN** a service update fails to send
- **THEN** a later poll may retry the stored message, up to five attempts
- **AND** retries stop 15 minutes after creation, at event start or when the event is removed, whichever comes first

#### Scenario: Alert affects several events
- **WHEN** one alert changes several plans on the same planning day
- **THEN** a successful delivery for one event suppresses the other events' updates for that alert
- **AND** a failed or unchanged event does not suppress another event's update

#### Scenario: Overlapping senders
- **WHEN** one process holds the 60-second delivery lease for an alert
- **THEN** another process cannot send any update for that alert and planning day

#### Scenario: Lost acknowledgement
- **WHEN** a sender delivers the message but stops before recording success
- **THEN** a later sender may deliver it again after the lease expires

#### Scenario: Quiet hours outlast the update
- **WHEN** quiet hours continue until a service update expires
- **THEN** the replan remains stored but its update is not sent

### Requirement: Best-effort messages
The system SHALL attempt a morning digest or standalone location update once per run that produces it, and SHALL NOT store a failed attempt for retry.

#### Scenario: Digest failure
- **WHEN** the digest notifier returns failure
- **THEN** the morning job keeps its plans, records its heartbeat and finishes

#### Scenario: Location update failure
- **WHEN** the location update notifier returns failure
- **THEN** the replan remains stored and the update is not queued

### Requirement: Safe message text
Formatters SHALL sanitize event titles, calendar names, locations, alert text, route details and operation notes before escaping them for Telegram MarkdownV2.

#### Scenario: Provider line in a digest
- **WHEN** a transit provider supplies a long line name with embedded newlines, bidi controls and MarkdownV2 punctuation
- **THEN** the formatter sanitizes and bounds the name before normalizing the line identifier and escaping the summary, keeping it on one line

#### Scenario: Unsafe characters
- **WHEN** such a field contains control characters, bidirectional overrides or line breaks
- **THEN** control characters and overrides are removed and line breaks become spaces

#### Scenario: Long field
- **WHEN** a sanitized field is longer than 200 characters
- **THEN** it is shortened to at most 200 characters, ending with an ellipsis

#### Scenario: Reserved characters
- **WHEN** a field contains a backslash or MarkdownV2 punctuation
- **THEN** each such character is escaped so that it appears literally

### Requirement: Digest content
The morning digest SHALL distinguish an unavailable calendar from an empty day, and SHALL show affecting alerts and known operational problems.

#### Scenario: Empty day
- **WHEN** calendar data is complete and there are no plans
- **THEN** the digest says that no events are scheduled

#### Scenario: Unavailable calendar
- **WHEN** calendar data is incomplete
- **THEN** the digest says that the schedule could not be verified and does not list plans

#### Scenario: Remote event
- **WHEN** a virtual event has no departure time or planning error
- **THEN** its entry uses a remote or video-call label and shows its prep time when one exists

#### Scenario: Estimated route
- **WHEN** a route is approximate
- **THEN** its summary is marked as estimated

### Requirement: Reminder and update content
Reminders and updates SHALL identify the event and use 12-hour times without a leading zero, without relying on platform-specific time formats.

#### Scenario: Imminent departure
- **WHEN** a leave reminder is formatted for a `too_imminent` plan
- **THEN** it includes the event time, the destination and a warning that there is no prep window

#### Scenario: Destination label
- **WHEN** a leave reminder is formatted
- **THEN** it uses the effective location, then the resolved destination, before any original calendar text
- **AND** original calendar text is used only for older plans that have no recorded effective location

#### Scenario: Changed departure
- **WHEN** a location update changes the displayed departure time
- **THEN** it shows both the new time and the previous time

## Evidence

This baseline was derived by static inspection. The tests were not run as part of this documentation work.

Source:

- `src/commutecompass/notify.py`
- `src/commutecompass/format.py`
- `src/commutecompass/jobs/morning.py`
- `src/commutecompass/jobs/poll.py`
- `src/commutecompass/store.py`
- `contrib/openclaw-send.sh`

Tests:

- `tests/test_notify.py`: `test_telegram_transport_log_privacy`, `test_telegram_requires_strict_acknowledgement`, `test_telegram_chunk_acknowledgements_stop_on_first_failure`, `test_long_markdown_delivery_is_independently_safe_and_lossless`, `test_non_markdown_large_messages_keep_raw_content`, `test_safe_markdown_chunks_stop_on_partial_failure_in_order`
- `tests/test_notify.py`, `TestStdoutNotifier`: `test_send_writes_delimited_block`, `test_long_markdown_is_relayed_unchanged_not_telegram_chunked`, `test_send_escapes_delimiter_lines_in_body`, `test_send_handles_broken_pipe_gracefully`
- `tests/test_notify.py`, `TestBuildNotifier`: `test_build_notifier_stdout`, `test_build_notifier_telegram`
- `tests/test_notify.py`, `TestStripMarkdownV2`: `test_literal_backslashes_survive_plaintext_conversion`
- `tests/test_notify.py`, `TestHomeAssistantAlarmNotifier`: `test_extra_data_is_merged_and_can_override_title`, `test_returns_false_on_ha_failure`
- `tests/test_notify.py`, `TestBuildHaAlarmNotifier`: `test_disabled_when_token_missing`, `test_disabled_when_service_malformed`
- `tests/test_openclaw_send.py`: `test_framing_errors_warn_and_preserve_valid_messages`, `test_stdout_notifier_end_to_end`, `test_send_failure_logs_metadata_not_message`
- `tests/test_jobs.py`: `test_poll_releases_leave_ping_for_retry_when_send_fails`, `test_poll_notifier_exception_releases_and_continues`, `test_poll_gives_up_after_attempt_cap`, `test_poll_does_not_retry_stale_leave_ping`, `test_poll_retry_grace_uses_elapsed_network_time`, `test_poll_ha_alarm_fires_for_prep_and_leave_only`, `test_poll_ha_alarm_failure_does_not_unfire_primary`
- `tests/test_jobs.py`: `test_poll_failed_service_update_retries_durably_without_new_route_delta`, `test_poll_first_affected_event_without_delivery_cannot_hide_second_change`, `test_overlapping_poll_cannot_duplicate_inflight_service_update`, `test_poll_dedups_same_alert_across_multiple_events`, `test_morning_run_telegram_failure_is_not_fatal`, `test_poll_location_replan_sends_update_when_route_shifts`
- `tests/test_store.py`: `test_alert_intent_attempt_cap_and_exact_expiry`, `test_alert_intent_lease_fences_old_ack_and_suppresses_siblings`, `test_alert_retry_stops_after_event_removal_or_start`
- `tests/test_poll_presence.py`: `test_released_leave_not_retried_by_second_dispatch`, `test_no_initial_send_grace_cutoff`
- `tests/test_format.py`: `test_sanitize_text_strips_control_chars_and_bidi`, `test_sanitize_text_truncates_long_input`, `test_sanitize_text_normalises_embedded_newlines`, `test_alert_routes_are_sanitized`, `test_leave_route_details_are_sanitized`, `test_digest_route_line_names_are_sanitized`, `test_format_helpers_use_no_gnu_strftime_extensions`, `test_format_digest_virtual_event_shows_label_and_prep`, `test_format_digest_appends_operations_footer_when_notes_present`, `test_destination_falls_back_to_resolved_before_stale_raw`, `test_imminent_leave_preserves_sanitized_destination_and_event_time`, `test_format_location_update_includes_old_and_new_leave_times`
- `tests/test_format.py`, `TestFormatDigest`: `test_format_digest_empty`, `test_format_digest_unavailable_calendar`
- `tests/test_format.py`, `TestSummarizeRouteMode`: `test_route_summary_marks_approximate_routes`

Based on source only, with no direct test identified: a service update that expires during quiet hours, a failed standalone location update, the morning heartbeat after a failed digest, and relay handling of a missing target, an empty frame or an unfinished frame.
