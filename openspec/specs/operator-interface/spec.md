# Operator Interface Specification

## Purpose

Define the `commutecompass` command line, its exit codes, its configuration-editing safety rules, and the chat skill that wraps it. The readers are operators and agents that must tell outcomes apart without parsing logs.

## Requirements

### Requirement: Command surface
The CLI SHALL provide its commands under one `commutecompass` entry point, with a global `--config PATH` option that defaults to `/etc/commutecompass/config.toml`.

#### Scenario: Available commands
- **WHEN** an operator or agent invokes `commutecompass`
- **THEN** these commands are available:

| Area | Commands |
|------|----------|
| Setup | `oauth`, `init-db`, `blocks-calendar create`, `test-notify` |
| Jobs | `morning`, `refresh`, `poll`, `tomorrow`, `gtfs-refresh` |
| Plans and pings | `plan`, `adjust`, `undo`, `snooze`, `mute`, `unmute` |
| Diagnostics | `status`, `where`, `digest-preview`, `geocode-cache`, `mta-alerts`, `realtime` |
| Location questions | `clarify list`, `clarify answer`, `clarify rules list`, `clarify rules edit`, `clarify rules forget` |
| Travel mode | `travel set`, `travel status`, `travel clear` |
| Wake and nap | `alarm publish`, `alarm wake`, `alarm status`, `alarm nap`, `alarm skip`, `alarm on`, `alarm off`, `alarm daemon` |
| Configuration | `config show`, `config set`, `config unset`, `config reset` |
| Placeholder | `bot` |

#### Scenario: Help lists the default configuration
- **WHEN** an operator runs `commutecompass --help`
- **THEN** the output shows the top-level commands and the default configuration path

#### Scenario: Placeholder command
- **WHEN** an operator runs `bot`
- **THEN** the CLI reports that bot mode is not yet implemented and exits 0

### Requirement: Exit code contract
The CLI SHALL use 0 for success, 64 for usage errors, 65 for a missing subject, 66 for data that is ambiguous or cannot be resolved, 75 for transient failures, and 78 for configuration errors, on every failure path it handles explicitly. Errors raised by Click's own argument parser SHALL keep Click's exit code 2. Unexpected programming errors SHALL NOT be reported as configuration errors.

#### Scenario: Conflicting options
- **WHEN** `plan` receives both `--here` and `--from`
- **THEN** it exits 64 without planning

#### Scenario: External service unavailable
- **WHEN** Home Assistant rejects or does not answer an `alarm nap` call
- **THEN** the command exits 75

#### Scenario: Option value rejected by Click
- **WHEN** `alarm nap 0` falls outside the accepted range of 1 to 1440 minutes
- **THEN** Click rejects it with exit code 2

### Requirement: Configuration loading
The loader SHALL validate the whole TOML document and the required environment variables before a command that loads configuration does its work, and SHALL report all missing variables together. `GOOGLE_MAPS_API_KEY`, `GOOGLE_OAUTH_CLIENT_SECRET` and `OPENCODE_GO_TOKEN` are always required. `TELEGRAM_BOT_TOKEN` and `TELEGRAM_CHAT_ID` are required only when `notify.mode` is `telegram`, and `HOME_ASSISTANT_TOKEN` only when `home_assistant.enabled` is true. An empty variable counts as missing.

#### Scenario: Several variables missing
- **WHEN** more than one required variable is unset or empty
- **THEN** one error names all of them and the command exits 78

#### Scenario: Unreadable or malformed file
- **WHEN** the file is missing, unreadable, not valid UTF-8 or not valid TOML
- **THEN** the command exits 78 before it opens the database or the network

#### Scenario: State and GTFS databases collide
- **WHEN** `paths.gtfs_db_path` refers to the state database, including through a relative path, symlink or hard link
- **THEN** configuration is rejected, and `gtfs-refresh` checks again before it takes a lock or downloads anything

### Requirement: Diagnostics do not disclose configuration input
Configuration validation errors SHALL contain only schema field names and fixed problem categories, never the rejected value or validator text.

#### Scenario: Secret in an invalid field
- **WHEN** a field that contains a credential fails validation
- **THEN** the error names the field and a category such as `invalid value`, and the credential appears in neither the output nor the logs

### Requirement: Credential redaction on display
`config show` SHALL print the effective configuration as TOML, or as JSON with `--json`, with non-empty credential fields replaced by `***REDACTED***`. Redaction covers the known credential fields, including `monitoring.heartbeat_url`, and any key whose name contains `token`, `secret`, `key`, `oauth`, `password`, `credential` or `bearer`. It does not cover personal data, so the output SHALL be treated as private.

#### Scenario: Credential present
- **WHEN** `config show` runs with a bot token loaded
- **THEN** the token value is absent and the placeholder is shown

#### Scenario: Heartbeat URL contains a credential
- **WHEN** `monitoring.heartbeat_url` is configured
- **THEN** both display formats replace the whole URL with `***REDACTED***` without changing the value used by jobs

#### Scenario: Personal origin present
- **WHEN** `config show` runs with an origin configured
- **THEN** the origin address and coordinates are printed unredacted

### Requirement: Allowlisted configuration edits
`config set`, `config unset` and `config reset` SHALL change only keys in `CONFIG_SET_ALLOWLIST`, which covers prep and safety minutes, schedule and quiet-hour settings, notification mode, selected Home Assistant and realtime settings, and wake fallback, lead and advance settings. Origin, paths, calendars, endpoints and credentials SHALL NOT be editable through these commands.

#### Scenario: Key outside the allowlist
- **WHEN** `config set` or `config unset` names a key outside the allowlist
- **THEN** it exits 64, lists the allowed keys and leaves the file unchanged

#### Scenario: Value cannot be parsed
- **WHEN** `config set prep.prep_minutes abc` is run
- **THEN** it exits 64 and leaves the file unchanged

#### Scenario: Reset without confirmation
- **WHEN** `config reset` runs without `--yes` and overrides exist
- **THEN** it lists them, exits 64 and removes nothing

#### Scenario: Unset an absent key
- **WHEN** `config unset` names an allowlisted key that is not in the file
- **THEN** it reports that the default is in effect and exits 0

### Requirement: Safe configuration writes
`config set`, `config unset` and confirmed `config reset` SHALL validate the complete edited document before writing and SHALL exit 78 without writing when the file is malformed or the result would be invalid, including conflicting advance aliases. Edits SHALL replace the file atomically, preserve its permission bits and comments, and `config reset` SHALL publish at most one replacement.

#### Scenario: Unrelated part of the document is invalid
- **WHEN** any edit command is given a file that is malformed, or supplies a valid value while another field in the file is invalid
- **THEN** it exits 78 with a sanitized diagnostic and the file is byte-for-byte unchanged, including its inode and permissions

#### Scenario: Write fails partway
- **WHEN** the replacement file cannot be flushed to disk
- **THEN** the original file remains and the temporary file is removed

### Requirement: Wake advance alias
The CLI SHALL treat `alarm.window.calendar_advance_minutes` as a legacy alias of `alarm.window.prep_advance_minutes`, and edits SHALL store only the canonical key.

#### Scenario: Edit through the legacy name
- **WHEN** `config set` uses the legacy key
- **THEN** the canonical key holds the value and the legacy key is absent

#### Scenario: Conflicting values
- **WHEN** the file contains both keys with different values
- **THEN** loading, setting and unsetting are all refused and the file is unchanged

### Requirement: Schedule settings are advisory
`config set` SHALL warn that `scheduling.morning_run_time` and `scheduling.poll_interval_seconds` are not read at runtime, because an external timer controls when jobs run.

#### Scenario: Poll interval edited
- **WHEN** an operator sets `scheduling.poll_interval_seconds`
- **THEN** the value is saved, the command exits 0, and a warning says to update the systemd timer or cron entry

### Requirement: Event selectors
`plan`, `adjust`, `snooze`, `mute`, `unmute` and scoped `undo` SHALL accept `next`, a 1-based `today:N`, a hexadecimal event ID prefix of at least 8 characters, a full event ID, or a title fragment. The search SHALL use stored plans whose event starts fall in the current `America/New_York` planning day [04:00, next 04:00), ordered by start instant then event ID. A title match requires a score of at least 72 and a lead of at least 10 over any other qualifying match.

#### Scenario: No confident title or ID match
- **WHEN** nonempty free text fails to match today's plans and is not ambiguous
- **THEN** the selector passes the text through as a raw ID for the command to handle; this is not proof of membership in today's plans

#### Scenario: Ambiguous match
- **WHEN** an ID prefix or title fragment matches several events without a clear winner
- **THEN** the command exits 66 and changes nothing

#### Scenario: Index out of range
- **WHEN** `today:N` exceeds the number of today's plans
- **THEN** the command exits 65

### Requirement: Plan and preview
A successful explicit `plan` SHALL save the plan and reconcile its reminders atomically. A failed or stale result SHALL return a nonzero status without replacing the previous schedule. With `--preview` or `--from ADDRESS`, the command SHALL work on temporary copies of the state database and OAuth token and leave live state unchanged. `--here` uses the last stored location whatever its age.

#### Scenario: Route question versus explicit replan
- **WHEN** the user asks OpenClaw for a route rather than requesting a schedule change
- **THEN** it uses `plan-event.sh SELECTOR --preview` and reserves the saving invocation for an explicit replan

#### Scenario: Preview from a chosen origin
- **WHEN** `plan next --preview`, `plan next --here --preview` or `plan next --from ADDRESS` succeeds
- **THEN** the result is labelled as a preview and reflects the same occurrence's saved prep shift
- **AND** providers may be contacted but planner cache, token, plan and reminder writes do not reach live state

#### Scenario: Explicit replan from the stored location
- **WHEN** `plan next --here` succeeds without `--preview`
- **THEN** the saved plan and actionable reminders change together, preserving the same upcoming occurrence's prep shift and any applicable snooze or skip

#### Scenario: Invalid planning result
- **WHEN** the planner returns an error, lacks prep, lacks leave for a nonvirtual event, returns a different ID or changes a stored occurrence's calendar or start instant
- **THEN** the command exits 66 and leaves the previous schedule intact

#### Scenario: Planner exception or stale write
- **WHEN** `plan_event` raises an exception or live reconciliation finds the stored plan changed during routing
- **THEN** the command exits 75 without replacing the schedule

#### Scenario: Event is not in today's calendars
- **WHEN** the event has no stored plan and the calendar does not return its exact ID
- **THEN** the command exits 65 and does not plan another event

#### Scenario: Origin cannot be determined
- **WHEN** `--here` has no stored location or `--from` cannot be geocoded
- **THEN** the command exits 66

### Requirement: Prep adjustments
`adjust` and `undo` SHALL update the plan, prep reminder and history atomically without moving leave. Positive `--add-prep` minutes move prep earlier; negative minutes move it later. Both commands SHALL clamp prep to now using elapsed UTC time. A given `--idempotency-key` SHALL apply at most once. The actual shift follows recalculation without stacking for the same calendar, event ID and start instant, as defined in [schedule dispatch](../schedule-dispatch/spec.md).

#### Scenario: Undo after recalculation
- **WHEN** `undo` is invoked after the route has changed for the same occurrence
- **THEN** it reverses the latest applied shift on the current schedule, not the requested minutes or a saved wall time
- **AND** a selector limits the history to one event; omission selects the latest eligible adjustment globally

#### Scenario: Adjustment cannot be applied
- **WHEN** a new shift targets an errored plan, missing prep or missing leave on a nonvirtual event, or the stored plan or selected undo row has changed since it was read
- **THEN** the command exits 66 without applying the change
- **AND** a healthy virtual event with prep does not require a leave time

#### Scenario: Retried adjustment
- **WHEN** `adjust` is repeated with the same idempotency key
- **THEN** it exits 0 and the prep time does not move again

#### Scenario: Nothing to undo
- **WHEN** `undo` finds no eligible adjustment or the adjusted plan no longer exists
- **THEN** it exits 65
- **AND** pre-v4 rows without occurrence and applied-shift evidence cannot be undone, but their keys still prevent duplicate adjustments

### Requirement: Snooze and mute
`snooze` SHALL act only on a pending prep ping and SHALL require exactly one of `--minutes` or `--skip`. `mute` SHALL cancel pending pings and suppress later ones, permanently for a selected event or until the end of the logical day with `--today`. `unmute` SHALL NOT restore cancelled pings.

#### Scenario: Change just one reminder
- **WHEN** `snooze` receives a minute offset
- **THEN** it replaces the pending prep ping with a new ID and fresh retry count relative to the old fire time, without changing plan timing
- **AND** `--skip` instead consumes that ping without scheduling a replacement

#### Scenario: Mute the current planning day
- **WHEN** `mute --today` runs before 04:00 New York time
- **THEN** it mutes the event IDs in the current start-owned plan list until 04:00 that morning, not every event later on that civil date

#### Scenario: No prep ping is pending
- **WHEN** `snooze` targets an event without a pending prep ping
- **THEN** it exits 65

#### Scenario: Mute without a target
- **WHEN** `mute` receives neither a selector nor `--today`
- **THEN** it exits 64

### Requirement: Failure reporting for reads and pushes
`mta-alerts` SHALL show matching alerts, name failed feeds and exit 75 without an all-clear if any feed fails. `tomorrow` SHALL exit 75 for calendar failure, conflicting observations, failed legacy push or failed wake publication, 78 for missing or invalid required Home Assistant configuration, and 66 for incomplete planning. Neither command SHALL echo raw provider exception text.

#### Scenario: No legacy push needed
- **WHEN** the day is empty, the earliest prep has elapsed or the legacy push is disabled, and no other operation fails
- **THEN** `tomorrow` exits 0 without sending a legacy push

#### Scenario: Every alert feed is down
- **WHEN** all three MTA feeds fail while a route is planned today
- **THEN** the command exits 75 without an all-clear message

#### Scenario: Calendar unavailable to `tomorrow`
- **WHEN** the calendar query fails or returns conflicting occurrences
- **THEN** the command exits 75 without touching the stored Shortcut target

#### Scenario: Wake publication fails
- **WHEN** the safety wake publication fails after a successful legacy push or an empty day
- **THEN** the command exits 75 and the failure is visible outside the logs

### Requirement: Read-only status
`status` SHALL report today's plans, pings, latest location and geocode-cache summary from local state without network calls or notifications. `status --json` SHALL use null for unknown route times rather than infer them. The output can include precise coordinates and event titles and SHALL be treated as private.

#### Scenario: Prep and event fall on different planning days
- **WHEN** `status` reads the current planning day using a single reference time
- **THEN** plans are selected by event start and ping history by fire time, each ordered by instant then ID
- **AND** a prep ping can appear before its event enters the plan list; a fired flag alone does not prove delivery

#### Scenario: Cached route
- **WHEN** a stored route is marked approximate because it came from the cache
- **THEN** its duration is reported and its departure and arrival times are null

### Requirement: Concurrent command safety
`morning`, `refresh` and `poll` SHALL wait for a shared planning lease. Live `plan`, `adjust`, `undo`, `snooze`, `mute`, `unmute`, `tomorrow`, `alarm publish` and `alarm wake` SHALL request it without waiting. Travel transitions and location decision writes SHALL request a non-blocking exclusive lease.

#### Scenario: Job locks versus planning leases
- **WHEN** a command starts a job
- **THEN** `morning`, `poll`, `gtfs-refresh` and `blocks-calendar create` each take a non-blocking job lock, and `refresh` shares the `morning` lock
- **AND** `tomorrow` and `alarm publish` have no separate job lock

#### Scenario: Interactive change versus preview
- **WHEN** another process holds an exclusive planning lease
- **THEN** live `plan`, `adjust` and `undo` exit 75 rather than waiting
- **AND** `plan --preview`, `plan --from ADDRESS`, `tomorrow --dry-run` and `alarm publish --dry-run` do not request that lease

#### Scenario: Shared work overlaps
- **WHEN** a live replan and poll both obtain shared leases
- **THEN** neither excludes the other; the store checks the expected plan before committing the replan

#### Scenario: Same job already running
- **WHEN** a second `poll` starts while one is running
- **THEN** the second exits 75 without running the job

#### Scenario: Lease unavailable
- **WHEN** `clarify answer` runs while another process is planning
- **THEN** it exits 75 and saves nothing

#### Scenario: Database locked during poll
- **WHEN** SQLite reports an operational error during `poll`
- **THEN** the command exits 75 and does not advance the poll heartbeat, and a ping that could not be claimed is not sent

### Requirement: Silent refresh
`refresh` SHALL update plans and reminders like `morning` without sending a digest, fetching MTA alerts or recording a heartbeat.

#### Scenario: Calendar query fails
- **WHEN** either the current-day query or the preparation lookahead fails
- **THEN** `refresh` exits 75 and existing plans and reminders are unchanged

### Requirement: Location answers
`clarify answer` SHALL require exactly one of `--remote` or `--at`, default to the single occurrence, and require `--confirm` for `series` or `always` scope. It SHALL check the event against the current calendar before saving. Rule edits and removals SHALL require the current revision.

#### Scenario: Question changed or expired
- **WHEN** the event moved, changed or started, or the rule revision is stale
- **THEN** the command exits 65 and saves nothing

#### Scenario: Saved but not fully refreshed
- **WHEN** the decision is saved but plans or the updated wake cannot be confirmed
- **THEN** the command states that the decision was saved and exits 75, so callers must not treat that exit as a rejected answer

### Requirement: Travel mode controls
`travel set` SHALL accept `UTC` or an area-qualified IANA zone and keep NYC commute and wake jobs paused until `travel clear`. `travel clear` SHALL retire overdue pings instead of replaying them and SHALL require a new wake publish before home wakes resume. Neither command cancels alarms already armed on a phone or in Home Assistant.

#### Scenario: Invalid zone
- **WHEN** `travel set PST` is run
- **THEN** it exits 64 and the current travel state is unchanged

#### Scenario: Scheduled job while away
- **WHEN** a timer runs `morning`, `poll`, `tomorrow` or `alarm publish` during travel
- **THEN** the job does no work, prints no travel message and exits 0

#### Scenario: Manual command while away
- **WHEN** an operator runs `refresh` or `alarm wake`, or a skill script sets `COMMUTECOMPASS_INTERACTIVE=1`
- **THEN** the command explains the pause and exits 0 without running

#### Scenario: Damaged travel state
- **WHEN** the travel state file is invalid
- **THEN** travel commands and `poll` exit 75 and the file is not repaired or treated as home

### Requirement: Alarm controls
All `alarm` commands SHALL exit 78 when `alarm.enabled` is false. `alarm wake` SHALL save a valid manual deadline before publishing it. `alarm skip` and `alarm off` SHALL clear the manual deadline only after Home Assistant accepts the call.

#### Scenario: Publish fails after saving
- **WHEN** `alarm wake` saves a deadline but Home Assistant does not accept it
- **THEN** the command exits 75 and the deadline stays pending for a later publish

#### Scenario: First ring already past
- **WHEN** an explicit `--snoozes` count puts the first ring in the past and `--allow-late` is absent
- **THEN** the command exits 64 and saves nothing

#### Scenario: Unknown master switch
- **WHEN** Home Assistant reports neither `on` nor `off` for the master switch
- **THEN** `alarm status` reports `unknown` (`enabled: null` in JSON), not the daemon's last known switch setting or its initial enabled default

### Requirement: Chat skill dispatch
Each script in `skills/commutecompass/scripts/` SHALL call an existing CLI command through `commutecompass-skill`, and every script named in `SKILL.md` SHALL exist and be executable. `scripts/tomorrow.sh` SHALL always pass `--dry-run`. The documented allowlist SHALL match `CONFIG_SET_ALLOWLIST`.

#### Scenario: Allowlist drift
- **WHEN** a key is added to the code but not to `references/config-allowlist.md`
- **THEN** the skill dispatch tests fail

#### Scenario: Operator-only setup
- **WHEN** a chat user asks for OAuth setup or blocks-calendar creation
- **THEN** no skill script performs it, and `SKILL.md` directs it to the operator

## Evidence

Static source and test references, not execution results:

- Failure reporting: `tests/test_cli_job_failures.py`; configuration transactions: `tests/test_cli_config_edits.py`; heartbeat redaction: `tests/test_config.py` (`test_rendered_config_never_discloses_heartbeat_token`).
- Preview isolation and explicit replans: `src/commutecompass/cli.py` (`_plan_event_cli`), `src/commutecompass/jobs/tomorrow.py` (`preview_config`); `tests/test_plan_reminder_consistency.py` (`test_plan_preview_isolates_planner_writes`, `test_plan_replaces_both_pending_deadlines`, `test_plan_preserves_prep_choice`, `test_failed_plan_keeps_last_good_schedule`).
- Adjustment history and time: `src/commutecompass/store.py` (`init_schema`, `shift_prep`, `last_adjust`, `all_pings_today`), `src/commutecompass/models.py` (`Plan.inherit_manual_prep`); `tests/test_plan_reminder_consistency.py` (`test_shift_formatter_failure_rolls_back_adjustment`, `test_refresh_preserves_one_prep_offset_until_reset`, `test_undo_clamps_pending_prep_to_now`, `test_v3_adjustments_keep_keys_without_blocking_undo`); `tests/test_cli.py` (`TestUndoCommand.test_undo_two_steps_walks_back_history`); `tests/test_store.py` (`test_day_views_compare_instants_include_both_folds_and_break_ties`).
- Commands and exits: `src/commutecompass/cli.py`; `tests/test_cli.py` (`TestMainHelp`, `TestBotStub`, `TestPlanCommand`, `TestPlanFromOption`, `TestAlarmCLI`, `test_config_loader_does_not_swallow_programming_errors`).
- Loading and diagnostics: `src/commutecompass/config.py`; `tests/test_config.py` (`TestLoadFromEnv`, `TestLoadConfig`, `TestGtfsDbPath`); `tests/test_cli.py` (`test_validation_diagnostics_never_disclose_input`, `test_expected_config_failures_exit_78_without_side_effects`, `TestGtfsRefresh`).
- Display and edits: `tests/test_config.py` (`TestRedactForDisplay`, `TestRenderConfig`, `TestUpdateConfigField`, `test_update_validates_entire_document`, `test_conflicting_advance_aliases_rejected_without_rewriting_file`, `test_advance_alias_edits_and_unsets_never_leave_a_shadow`); `tests/test_config_atomic.py` (`test_atomic_edit`, `test_rejected_edit_preserves_bytes_and_permissions`); `tests/test_cli.py` (`TestConfigSet`, `TestConfigUnset`, `TestConfigReset`).
- Selectors, plans and pings: `src/commutecompass/selector.py`; `tests/test_selector.py` (`test_hex_prefix_ambiguous`, `test_fuzzy_title_ambiguous`, `test_today_n_out_of_range`); `tests/test_cli.py` (`TestAdjustCommand`, `TestAdjustIdempotency`, `TestUndoCommand`, `TestSnoozeCommand`, `TestMuteCommand`, `TestUnmuteCommand`, `TestStatusCommand`).
- Locks and refresh: `src/commutecompass/joblock.py`; `tests/test_joblock.py` (`test_lock_held_raises_on_concurrent_acquire`); `tests/test_cli.py` (`test_poll_database_failure_exits_transient_without_heartbeat`, `test_refresh_replans_like_morning_without_digest_heartbeat_or_alerts`).
- Location answers: `src/commutecompass/clarify_cli.py`; `tests/test_clarify_cli.py` (`test_answer_requires_current_unambiguous_calendar_occurrence`, `test_broad_answer_needs_explicit_confirmation`, `test_edit_and_forget_use_current_revision_and_preserve_the_explicit_scope`, `test_saved_answer_stays_pending_until_poll_can_finish_refresh`, `test_answer_does_not_write_while_planning_is_active`).
- Travel: `src/commutecompass/travel.py`; `tests/test_travel.py` (`test_invalid_zone_is_usage_error_and_keeps_current_state`, `test_corrupted_state_fails_closed_everywhere`, `test_scheduled_jobs_are_silently_paused_while_traveling`, `test_manual_commands_explain_pause_and_do_not_run`, `test_clear_consumes_due_pings_but_keeps_future_ones`).
- Alarm controls: `tests/test_alarm_manual_controls.py` (`test_wake_persists_then_publishes`, `test_invalid_wake_usage`, `test_cli_controls_only_clear_after_ha_success`, `test_status_reports_pending_without_claiming_selection`).
- Skill: `skills/commutecompass/SKILL.md`, `skills/commutecompass/scripts/`, `skills/commutecompass/references/config-allowlist.md`; `tests/test_skill_dispatch.py` (`test_documented_scripts_exist_and_are_executable`, `test_config_allowlist_documentation_matches_code`, `test_wrapper_subcommands_exist`).
