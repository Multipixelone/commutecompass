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
`config show` SHALL print the effective configuration as TOML, or as JSON with `--json`, with non-empty credential fields replaced by `***REDACTED***`. Redaction covers the known credential fields and any key whose name contains `token`, `secret`, `key`, `oauth`, `password`, `credential` or `bearer`. It does not cover personal data, so the output SHALL be treated as private.

#### Scenario: Credential present
- **WHEN** `config show` runs with a bot token loaded
- **THEN** the token value is absent and the placeholder is shown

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
Configuration edits SHALL replace the file atomically, preserve its permission bits, and keep existing comments. `config set` SHALL validate the complete edited document before writing and SHALL exit 78 without writing if it is invalid.

#### Scenario: Unrelated part of the document is invalid
- **WHEN** `config set` supplies a valid value but another field in the file is invalid
- **THEN** it exits 78 and the file is byte-for-byte unchanged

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
`plan`, `adjust`, `snooze`, `mute`, `unmute` and `undo` SHALL accept `next`, a 1-based `today:N`, a hexadecimal event ID prefix of at least 8 characters, a full event ID, or a title fragment, resolved against today's stored plans. A title match requires a score of at least 72 and a lead of at least 10 over the runner-up.

#### Scenario: Ambiguous match
- **WHEN** an ID prefix or title fragment matches several events without a clear winner
- **THEN** the command exits 66 and changes nothing

#### Scenario: Index out of range
- **WHEN** `today:N` exceeds the number of today's plans
- **THEN** the command exits 65

### Requirement: Plan and preview
`plan` SHALL save the new plan unless `--from ADDRESS` is given, in which case it SHALL work on temporary copies of the state database and OAuth token and leave live state unchanged. `--here` uses the last stored location whatever its age.

#### Scenario: What-if origin
- **WHEN** `plan next --from ADDRESS` succeeds
- **THEN** the result is labelled as a preview and no plan is saved

#### Scenario: Event is not in today's calendars
- **WHEN** the event has no stored plan and the calendar does not return its exact ID
- **THEN** the command exits 65 and does not plan another event

#### Scenario: Origin cannot be determined
- **WHEN** `--here` has no stored location or `--from` cannot be geocoded
- **THEN** the command exits 66

### Requirement: Prep adjustments
`adjust` SHALL move only the prep time, never the leave time, and SHALL never place it in the past. It SHALL apply a given `--idempotency-key` at most once. `undo` SHALL restore the exact earlier prep time, limited to now, one adjustment per call.

#### Scenario: Retried adjustment
- **WHEN** `adjust` is repeated with the same idempotency key
- **THEN** it exits 0 and the prep time does not move again

#### Scenario: Nothing to undo
- **WHEN** `undo` finds no recorded adjustment
- **THEN** it exits 65

### Requirement: Snooze and mute
`snooze` SHALL act only on a pending prep ping and SHALL require exactly one of `--minutes` or `--skip`. `mute` SHALL cancel pending pings and suppress later ones, permanently for a selected event or until the end of the logical day with `--today`. `unmute` SHALL NOT restore cancelled pings.

#### Scenario: No prep ping is pending
- **WHEN** `snooze` targets an event without a pending prep ping
- **THEN** it exits 65

#### Scenario: Mute without a target
- **WHEN** `mute` receives neither a selector nor `--today`
- **THEN** it exits 64

### Requirement: Read-only status
`status` SHALL report today's plans, pings, latest location and geocode-cache summary from local state without network calls or notifications. `status --json` SHALL use null for unknown route times rather than infer them. The output can include precise coordinates and event titles and SHALL be treated as private.

#### Scenario: Cached route
- **WHEN** a stored route is marked approximate because it came from the cache
- **THEN** its duration is reported and its departure and arrival times are null

### Requirement: Concurrent command safety
Commands that change live plans, pings or the published wake SHALL take a cross-process planning lease. `morning`, `refresh` and `poll` wait for that lease; other commands fail at once if it is unavailable. `morning`, `poll`, `gtfs-refresh` and `blocks-calendar create` SHALL each also take a non-blocking job lock, and `refresh` shares the `morning` lock. `tomorrow` and `alarm publish` have no job lock of their own.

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
- **THEN** `alarm status` reports the switch as unknown rather than disabled

### Requirement: Chat skill dispatch
Each script in `skills/commutecompass/scripts/` SHALL call an existing CLI command through `commutecompass-skill`, and every script named in `SKILL.md` SHALL exist and be executable. `scripts/tomorrow.sh` SHALL always pass `--dry-run`. The documented allowlist SHALL match `CONFIG_SET_ALLOWLIST`.

#### Scenario: Allowlist drift
- **WHEN** a key is added to the code but not to `references/config-allowlist.md`
- **THEN** the skill dispatch tests fail

#### Scenario: Operator-only setup
- **WHEN** a chat user asks for OAuth setup or blocks-calendar creation
- **THEN** no skill script performs it, and `SKILL.md` directs it to the operator

## Evidence

Baseline from static inspection. No tests were run for this specification.

- Commands and exits: `src/commutecompass/cli.py`; `tests/test_cli.py` (`TestMainHelp`, `TestBotStub`, `TestPlanCommand`, `TestPlanFromOption`, `TestAlarmCLI`, `test_config_loader_does_not_swallow_programming_errors`).
- Loading and diagnostics: `src/commutecompass/config.py`; `tests/test_config.py` (`TestLoadFromEnv`, `TestLoadConfig`, `TestGtfsDbPath`); `tests/test_cli.py` (`test_validation_diagnostics_never_disclose_input`, `test_expected_config_failures_exit_78_without_side_effects`, `TestGtfsRefresh`).
- Display and edits: `tests/test_config.py` (`TestRedactForDisplay`, `TestRenderConfig`, `TestUpdateConfigField`, `test_update_validates_entire_document`, `test_conflicting_advance_aliases_rejected_without_rewriting_file`, `test_advance_alias_edits_and_unsets_never_leave_a_shadow`); `tests/test_config_atomic.py` (`test_atomic_edit`, `test_rejected_edit_preserves_bytes_and_permissions`); `tests/test_cli.py` (`TestConfigSet`, `TestConfigUnset`, `TestConfigReset`).
- Selectors, plans and pings: `src/commutecompass/selector.py`; `tests/test_selector.py` (`test_hex_prefix_ambiguous`, `test_fuzzy_title_ambiguous`, `test_today_n_out_of_range`); `tests/test_cli.py` (`TestAdjustCommand`, `TestAdjustIdempotency`, `TestUndoCommand`, `TestSnoozeCommand`, `TestMuteCommand`, `TestUnmuteCommand`, `TestStatusCommand`).
- Locks and refresh: `src/commutecompass/joblock.py`; `tests/test_joblock.py` (`test_lock_held_raises_on_concurrent_acquire`); `tests/test_cli.py` (`test_poll_database_failure_exits_transient_without_heartbeat`, `test_refresh_replans_like_morning_without_digest_heartbeat_or_alerts`).
- Location answers: `src/commutecompass/clarify_cli.py`; `tests/test_clarify_cli.py` (`test_answer_requires_current_unambiguous_calendar_occurrence`, `test_broad_answer_needs_explicit_confirmation`, `test_edit_and_forget_use_current_revision_and_preserve_the_explicit_scope`, `test_saved_answer_stays_pending_until_poll_can_finish_refresh`, `test_answer_does_not_write_while_planning_is_active`).
- Travel: `src/commutecompass/travel.py`; `tests/test_travel.py` (`test_invalid_zone_is_usage_error_and_keeps_current_state`, `test_corrupted_state_fails_closed_everywhere`, `test_scheduled_jobs_are_silently_paused_while_traveling`, `test_manual_commands_explain_pause_and_do_not_run`, `test_clear_consumes_due_pings_but_keeps_future_ones`).
- Alarm controls: `tests/test_alarm_manual_controls.py` (`test_wake_persists_then_publishes`, `test_invalid_wake_usage`, `test_cli_controls_only_clear_after_ha_success`, `test_status_reports_pending_without_claiming_selection`).
- Skill: `skills/commutecompass/SKILL.md`, `skills/commutecompass/scripts/`, `skills/commutecompass/references/config-allowlist.md`; `tests/test_skill_dispatch.py` (`test_documented_scripts_exist_and_are_executable`, `test_config_allowlist_documentation_matches_code`, `test_wrapper_subcommands_exist`).

Known gaps and conflicts, recorded rather than required:

- `SKILL.md` lists `plan-event` without `--from` as a pure read, but `plan` saves the result.
- `SKILL.md` associates exit 66 with a missing route, but `plan` prints `Plan error` and exits 0 when planning returns an error, and saves that plan unless it is a preview.
- `mta-alerts` maps an exception to exit 75, but `src/commutecompass/mta.py` absorbs individual feed failures. With every feed down it can report no active alerts and exit 0.
- `tomorrow` exits 0 when the calendar query or the Home Assistant push fails; only the logs show the failure.
- `config set`, `config unset` and `config reset` do not catch TOML syntax errors, although `SKILL.md` lists malformed TOML under exit 78.
- `config unset` and `config reset` do not validate the resulting document. Conflicting advance aliases exit 64 from `unset` but 78 from `set`. `reset` writes one key at a time, so a failure can leave earlier removals in place.
- `config show` does not redact `monitoring.heartbeat_url`, which can contain a private token.
