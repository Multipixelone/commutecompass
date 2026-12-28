# Alarm Control Specification

## Purpose

Define manual alarm commands and the desktop daemon's ringing, snoozing, dismissal, recovery and Home Assistant (HA) boundaries. This includes the optional post-dismissal hook and bedroom-lighting relay. Wake selection and publication are specified in `wake-planning`.

## Requirements

### Requirement: Manual wake commands
`alarm wake` SHALL accept one future New York deadline, persist it before publishing, and replace any previous manual intent. It SHALL require enabled alarms and an enabled wake window. Invalid requests SHALL NOT change saved intent.

#### Scenario: Date omitted
- **WHEN** a deadline time is supplied without a date
- **THEN** its next future civil occurrence is used

#### Scenario: Time falls in a daylight-saving gap
- **WHEN** the requested local time does not exist
- **THEN** the command returns a usage error

#### Scenario: Time falls in a repeated hour
- **WHEN** the requested time occurs twice on the New York civil date
- **THEN** the earliest still-future instant is used, including the second occurrence if the first has passed
- **AND** an explicit date with no remaining occurrence is rejected rather than rolled forward

#### Scenario: Counted first ring is already past
- **WHEN** a counted request has a future final but an elapsed first ring
- **THEN** it is rejected unless `--allow-late` is supplied, even with `--force`
- **THEN** the original first-ring instant is preserved when accepted

#### Scenario: HA publication fails
- **WHEN** intent is saved but publication fails
- **THEN** the command reports a transient failure and the intent remains available for a later publication

#### Scenario: Manual wake is cleared
- **WHEN** `alarm wake --clear` is used without setting options
- **THEN** manual intent is removed and ordinary wake selection is republished

### Requirement: HA-owned controls and status
Nap, skip, on and off commands SHALL call their configured HA services and report failure if HA does not accept them. CLI skip and off SHALL clear manual intent only after HA success. Status SHALL distinguish pending manual intent from a schedule verified as selected in HA.

#### Scenario: Nap is requested
- **WHEN** the user supplies either a duration or a New York `--until` time
- **THEN** HA receives a duration in minutes and remains responsible for applying the nap cap

#### Scenario: Skip or off fails
- **WHEN** the HA call fails
- **THEN** manual intent is retained and the command reports a transient failure

#### Scenario: Counted policy is unverified
- **WHEN** HA shows the expected wake time without the matching deadline and snooze policy
- **THEN** status does not report the counted manual wake as selected

### Requirement: Durable manual completion
The daemon SHALL retire manual intent on desktop dismissal, matching skip, schedule clear or live master-off. Except for master-off, retirement SHALL match the completed wake to its current stored binding. HA outages and replacement schedules SHALL NOT retire manual intent.

#### Scenario: Intent changes before old wake completes
- **WHEN** a completion refers to a wake bound to an earlier intent
- **THEN** the replacement intent remains

#### Scenario: Master switch is turned off
- **WHEN** a live HA read reports the master switch off
- **THEN** current and future manual intent is cleared, including while traveling

### Requirement: Master switch during outages
The running daemon SHALL update its master-switch setting only on a successful HA read of `on` or `off`. An unavailable or unknown switch SHALL preserve the last known setting across polls and cache reloads. Without a known setting the daemon SHALL start with the switch enabled. This does not enable the alarm feature in configuration: `[alarm].enabled` defaults to false.

#### Scenario: No switch observation yet
- **WHEN** the daemon has no cached switch setting and HA supplies a valid wake but no usable switch value
- **THEN** the switch does not prevent an otherwise eligible wake from ringing
- **AND** `alarm status` reports the live switch as unknown, not as confirmed on

#### Scenario: Restart with a cached disable
- **WHEN** a live `off` stopped playback and cleared pending alarms, and the daemon restarts while HA is unavailable
- **THEN** alarms stay disabled until an explicit `on` is observed
- **AND** the cached disable alone does not clear a replacement manual intent

### Requirement: Authoritative daemon inputs
The daemon SHALL treat unavailable, malformed or mismatched schedule data as no new information, not cancellation. It SHALL use the selected contract without falling back from `v1` to legacy wake data. Nap, stop, snooze, skip and master-switch inputs SHALL remain independent of the wake snapshot.

#### Scenario: Version 1 schedule is invalid
- **WHEN** `v1` is configured but its selector or snapshot is invalid
- **THEN** cached and active wakes are preserved and legacy wake helpers are ignored

#### Scenario: Schedule is explicitly cleared
- **WHEN** `v1` contains a valid `none` snapshot, or the legacy UTC wake helper contains epoch zero
- **THEN** the corresponding pending or active wake is cancelled

#### Scenario: Legacy manual policy does not match
- **WHEN** a policy's wake, final, count or geometry does not match the UTC helpers
- **THEN** it grants no snooze budget

### Requirement: Active wake identity
A replacement publication SHALL update pending scheduling without ending an active wake. An active uncounted window SHALL accept only an earlier same-date final; a counted manual final SHALL remain locked. Explicit clear, matching skip, master-off, confirmed travel and applicable dismissal rules SHALL still end it.

#### Scenario: Tomorrow is published during today's wake
- **WHEN** HA replaces the schedule while a wake is ringing or snoozed
- **THEN** the active session keeps its identity and snooze state

#### Scenario: Replan moves the final
- **WHEN** a new same-date final is earlier than an active uncounted window's final
- **THEN** the active final moves earlier
- **THEN** a later final would not extend it

### Requirement: Uncounted window lifecycle
Before the final phase, an uncounted wake window SHALL allow unlimited snoozes. HA stop SHALL act as snooze, and a ring timeout SHALL snooze automatically. No snooze SHALL extend past the start of the final phase, which is the deadline minus the configured final lead (zero by default).

#### Scenario: User snoozes near the final
- **WHEN** the configured snooze would extend past the final
- **THEN** the next ring occurs at the final

#### Scenario: Window rings again
- **WHEN** a pre-final snooze ends
- **THEN** by default audio starts at 20%, holds for 30 seconds and ramps to 100% over 60 seconds

#### Scenario: Ring times out
- **WHEN** a pre-final ring reaches the maximum ring duration
- **THEN** it snoozes instead of completing

### Requirement: Counted manual lifecycle
A counted manual wake SHALL allow at most its selected number of accepted snooze or stop actions before the final. Each SHALL snooze for up to 600 seconds. Stale or duplicate button timestamps and ring timeouts SHALL NOT spend the budget.

#### Scenario: Budget is exhausted
- **WHEN** another stop or snooze arrives before the final
- **THEN** the alarm keeps ringing

#### Scenario: Zero snoozes
- **WHEN** the selected count is zero
- **THEN** the wake first rings at the exact final deadline and enters the final phase

#### Scenario: Restart or republish
- **WHEN** the daemon restarts or HA publishes a different policy during an active counted wake
- **THEN** the original limit, accepted count and final remain in effect

### Requirement: Final alarm dismissal
A final window alarm SHALL ignore HA stop and snooze and SHALL NOT time out. Desktop activity SHALL be its normal dismissal; master-off, matching skip and explicit clear SHALL remain available. A continuously ringing alarm SHALL enter the final phase without restarting audio.

#### Scenario: Button press coincides with the final
- **WHEN** stop or snooze and the final phase occur in the same poll
- **THEN** the final takes precedence and is not silenced

#### Scenario: Desktop activity dismisses a window
- **WHEN** activity occurs while the window is ringing or snoozed
- **THEN** the whole window ends
- **THEN** the completion instant remains pending until HA accepts it, including across restart

#### Scenario: Activity monitoring is unavailable
- **WHEN** the monitor cannot run
- **THEN** alarm playback continues and the limitation is logged

### Requirement: Nap and plain alarm lifecycle
Naps and wakes without a valid window SHALL use the plain alarm snooze settings. Defaults SHALL be 6 minutes 30 seconds per snooze, two snoozes and a 15-minute ring limit. HA stop or desktop activity SHALL dismiss them.

#### Scenario: Snooze would pass the nap cap
- **WHEN** a known effective nap cap falls before the normal snooze end
- **THEN** snooze ends at the cap without subtracting another wake lead
- **THEN** a new snooze at or after the cap does not silence the alarm

#### Scenario: Alarm reaches its ring limit
- **WHEN** a plain alarm is still ringing at the configured limit
- **THEN** it stops and is not replayed for that instant

### Requirement: Outage and restart recovery
The daemon SHALL cache pending alarms, active sessions, completed instants and the last known master-switch state. It SHALL ring cached alarms during an HA outage. It SHALL recover a plain alarm that has not started ringing, or a final window, for up to 10 minutes after its due time, inclusive, and SHALL skip later recovery. A plain alarm that was already ringing SHALL resume only within its original ring limit.

#### Scenario: Plain alarm was ringing at restart
- **WHEN** the daemon restarts before that ring reaches its configured limit
- **THEN** playback resumes without extending the original limit

#### Scenario: HA is offline at wake time
- **WHEN** a previously observed wake becomes due and no cancellation was recorded
- **THEN** the cached wake rings

#### Scenario: Final was missed by restart
- **WHEN** the daemon restarts within 10 minutes of the final
- **THEN** it enters the final phase

#### Scenario: Recovery period expired
- **WHEN** the daemon restarts more than 10 minutes after the final
- **THEN** the cached window is consumed without playback and a warning is logged

#### Scenario: Final is already ringing
- **WHEN** the final has rung continuously for more than 10 minutes
- **THEN** it keeps ringing

### Requirement: Travel-aware ringing
The daemon SHALL ring wakes only when travel state is confirmed as home and not awaiting rearm. Naps SHALL remain available during travel without the home wake's nap cap. Unreadable state SHALL silence a wake without treating it as dismissed.

#### Scenario: Confirmed travel starts
- **WHEN** a wake is active and travel mode becomes active
- **THEN** its audio stops and it is not restored after return

#### Scenario: Travel state is temporarily unreadable
- **WHEN** a home wake is silenced by a read failure and the same home generation is later confirmed
- **THEN** its session and final can resume within normal recovery limits
- **THEN** controls used on an intervening nap are not replayed against it

### Requirement: Audio health and restoration
The daemon SHALL save sink volume and mute state before changing them and attempt to restore both on every stop path. Unrecovered playback failure SHALL suppress the health heartbeat and remain latched until a later playback start succeeds. Volume-control failure alone SHALL NOT stop playback.

#### Scenario: Playback process fails
- **WHEN** playback exits abnormally
- **THEN** recovery uses at most three retries across that ring
- **THEN** exhausting them reports an audio failure

#### Scenario: Volume control repeatedly fails
- **WHEN** three consecutive volume writes fail
- **THEN** one full-volume attempt is made and playback continues without further ramp writes

#### Scenario: Playback starts
- **WHEN** the local player starts successfully and HA is available
- **THEN** HA receives an acknowledgement for the original alarm instant
- **THEN** that acknowledgement is not treated as proof that a person heard it

### Requirement: Advisory HA callbacks
Daemon mode, health and optional status exports SHALL reflect local state without controlling it. Export failure SHALL NOT cancel a wake or reset playback. The structured status export SHALL be disabled until its entity is configured.

#### Scenario: Status export fails
- **WHEN** the optional status request fails after local controls are applied
- **THEN** local state remains in effect and a later poll exports the latest state

#### Scenario: Status includes travel
- **WHEN** structured status is exported
- **THEN** it reports the travel category without the destination or generation

### Requirement: Wake briefing hook
When `COMMUTECOMPASS_WAKE_DISMISSED_EXEC` names an absolute executable path, the daemon SHALL start it at most once for a desktop-dismissed wake window. It SHALL do so only after confirmed audio cleanup. Hook failure SHALL NOT block alarm completion, and no event or alarm details SHALL be passed.

#### Scenario: Desktop dismissal is clean
- **WHEN** desktop activity ends a window and playback and sink restoration succeed
- **THEN** the hook is dispatched once, even if the HA completion call must be retried

#### Scenario: Dismissal is ineligible
- **WHEN** a nap is dismissed, an HA button is pressed, or audio cleanup is not confirmed
- **THEN** the hook is not dispatched

#### Scenario: Hook times out
- **WHEN** the hook exceeds its two-second limit
- **THEN** the wake remains complete and the hook is not retried

### Requirement: Bedroom lighting relay
The daemon SHALL enable the bedroom-lighting relay only when `COMMUTECOMPASS_BEDROOM_LIGHTING=1`. The relay SHALL transfer requests and acknowledgements between HA and an external controller's files. It SHALL NOT schedule lights, control hardware, or delay or cancel an alarm.

#### Scenario: Valid lighting request is observed
- **WHEN** the existing HA poll returns a valid request
- **THEN** a worker atomically replaces the request file and records the observation time

#### Scenario: Request is invalid or stale
- **WHEN** a poll fails, the request is malformed, or its observation is more than 90 seconds old
- **THEN** the existing request file is not refreshed

#### Scenario: Controller acknowledges a request
- **WHEN** the acknowledgement matches the current ID and mode, is no more than 15 seconds old, and is no earlier than both the request start and first publication
- **THEN** it is posted to HA, with failed posts retried only while it remains eligible

#### Scenario: Relay worker is blocked
- **WHEN** acknowledgement delivery stalls
- **THEN** request handling, alarm polling and shutdown do not wait for it

### Requirement: Event selection for plan controls
Plan, adjust, snooze, mute, unmute and scoped undo selectors SHALL search plans by event start in the current New York planning day [04:00, next 04:00). Ambiguous selectors SHALL fail rather than choose an event. These event controls SHALL remain separate from alarm-daemon snooze and skip. Unscoped `undo` SHALL use adjustment history, not the next event.

#### Scenario: Preparation crosses the day boundary
- **WHEN** an event starts at 04:15 and has a stored reminder for 03:45
- **THEN** that reminder alone does not place the event in the preceding day's `today:N` list

#### Scenario: Selector matches multiple events
- **WHEN** an ID prefix or fuzzy title has no unambiguous match
- **THEN** resolution fails with the unresolved exit code

#### Scenario: Next event is requested
- **WHEN** the selector is `next`
- **THEN** the earliest event that has not started is selected, or not-found is returned

#### Scenario: Text does not match
- **WHEN** nonempty text has no confident match
- **THEN** it is passed through as a raw event ID for the calling command to validate

## Evidence

Test names below were inspected, not executed for this baseline. Fakes cover HA, the clock and audio; they do not establish deployment, phone behavior, lighting hardware or audible playback.

- Sources: `src/commutecompass/alarm_daemon.py`, `src/commutecompass/alarm_contract.py`, `src/commutecompass/alarm_state.py`, `src/commutecompass/bedroom_lighting.py`, `src/commutecompass/ha_client.py`, `src/commutecompass/travel.py`, `src/commutecompass/selector.py`, `src/commutecompass/store.py`, `src/commutecompass/config.py`, `src/commutecompass/cli.py`
- Commands and completion: `tests/test_alarm_manual_controls.py` (`test_wake_persists_then_publishes`, `test_cli_controls_only_clear_after_ha_success`, `test_status_reports_pending_without_claiming_selection`, `test_daemon_consumes_manual_before_deadline_without_resurrection`, `test_stale_completion_compares_original_wake`, `test_unknown_and_replacement_preserve_manual`); `tests/test_alarm_state.py` (`test_dst_gap_is_rejected`, `test_dst_fold_selects_earliest_future_absolute_occurrence`, `test_calendar_deadline_across_0400_consumes_only_observed_manual`); `tests/test_cli.py` (`TestAlarmCLI.test_nap_until`, `TestAlarmCLI.test_ha_failure_is_transient`)
- Counted manual wakes: `tests/test_manual_snooze_count.py` (`test_late_first_ring_requires_allow_late_even_with_force`, `test_status_matching_sensor_without_verified_policy_does_not_claim_manual_selected`, `test_exhausted_budget_cannot_silence_pre_final_ring`, `test_only_accepted_new_actions_count_not_stale_duplicate_or_auto_timeout`, `test_zero_goes_straight_to_exact_final_ignoring_prep_and_deadline_lead`, `test_restart_keeps_pending_and_consumed_budget_and_does_not_accept_republished_policy`)
- Inputs and status: `tests/test_alarm_status.py` (`test_untrusted_v1_preserves_cached_and_active_lock`, `test_missing_snapshot_and_valid_none_are_distinct`, `test_failed_status_never_gates_window_controls`, `test_audio_failure_is_not_terminal_or_running`); `tests/test_alarm_daemon.py` (`test_explicit_zero_schedule_cancels_despite_stale_sensor`)
- Window lifecycle and recovery: `tests/test_alarm_window.py` (`test_window_timeline_unlimited_six_and_half_minute_snoozes_then_final`, `test_window_ring_timeout_repeats_six_and_half_minute_snoozes_then_final`, `test_ringing_through_deadline_becomes_final_without_restarting`, `test_final_ignores_snooze_stop_and_never_times_out`, `test_replan_never_cancels_window_and_only_pulls_deadline_earlier`, `test_restart_missed_final_recovers_through_inclusive_bound`, `test_restart_past_recovery_bound_skips_cached_window`, `test_window_completion_survives_offline_restart_and_failed_publish`)
- Naps, outages and audio: `tests/test_alarm_daemon.py` (`test_snooze_up_to_max_then_ignored`, `test_snooze_capped_at_prep_threshold`, `test_max_ring_timeout`, `test_cache_fallback_when_ha_down`, `test_stale_on_startup_skipped`, `test_restart_resumes_claimed_audio_without_extending_bound`, `test_cached_active_wake_survives_replacement_publication`, `test_failure_latch_published_once_success_clears`, `test_handled_ack_only_successful_start_and_snooze_restart`, `test_missing_activity_monitor_does_not_disable_audio`); `tests/test_alarm_ramp.py` (`test_repeated_volume_failure_attempts_full_once_and_keeps_playing`, `test_repeated_player_deaths_share_one_retry_budget`, `test_stop_cleanup_failures_restore_and_retain_retryable_state`)
- Travel: `tests/test_alarm_travel.py` (`test_daemon_suppresses_new_and_cached_wakes`, `test_nap_rings_while_away_without_stale_prep_cap`, `test_travel_read_error_silences_then_recovers_only_at_home`, `test_nap_stop_during_uncertainty_does_not_control_restored_wake`, `test_master_off_while_away_clears_manual_intent`, `test_status_export_reports_travel_mode_without_details`)
- Briefing: `tests/test_wake_briefing.py` (`test_final_desktop_dismissal_dispatches_after_restore_once_even_on_ha_retry`, `test_dismissal_completes_without_briefing_when_audio_cleanup_fails`, `test_ha_buttons_do_not_dispatch_briefing_during_wake_window`, `test_desktop_dismissal_of_nap_does_not_dispatch_briefing`, `test_hook_timeout_does_not_block_wake_completion_or_retry_speech`)
- Lighting: `tests/test_bedroom_lighting.py` (`test_gate_reuses_alarm_poll_and_credentials`, `test_atomic_snapshot_and_round_trip`, `test_bad_or_stale_samples_never_refresh_snapshot`, `test_only_current_fresh_ack_can_publish`, `test_failed_ack_retries_until_success_without_replaying`, `test_blocked_ack_does_not_delay_writer_or_shutdown`)
- Selectors: `tests/test_selector.py` (`test_next_picks_earliest_upcoming`, `test_hex_prefix_ambiguous`, `test_fuzzy_title_ambiguous`, `test_no_match_returns_input_as_raw_id`)
- Day membership and undo scope: `tests/test_store.py` (`test_today_plans_rolls_at_0400_not_0200`, `test_last_adjust_filters_by_event_id`); `src/commutecompass/cli.py` (`_undo`); `tests/test_plan_reminder_consistency.py` (`test_v3_adjustments_keep_keys_without_blocking_undo`).
- Master switch: `DaemonState`, `AlarmCache._decode`, `inputs_from_states` and `_step` in `src/commutecompass/alarm_daemon.py`; `tests/test_alarm_daemon.py` (`test_rings_at_alarm_time` supplies no switch value, `test_disabled_stops_ringing_and_clears_pending`, `test_skip_or_disable_then_outage_never_rings`); `tests/test_alarm_manual_controls.py` (`test_master_off_retires_unbound_future_manual`, `test_latched_off_during_ha_outage_does_not_clear_replacement`). The CLI's unknown label comes from `alarm_status`, not the daemon cache.
- Contract documentation: `docs/alarm-design.md`, `docs/alarm-ha-contract.md`, `README.md`.
