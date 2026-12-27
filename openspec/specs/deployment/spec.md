# Deployment Specification

## Purpose

Define how CommuteCompass is packaged, scheduled, isolated, monitored and checked through its Nix flake, NixOS module, Zellij integration and GitHub workflows. This describes configured behavior, not the state of any particular host.

## Requirements

### Requirement: Installable package
The flake SHALL provide the application as `packages.default`, `packages.commutecompass` and an overlay, with the `commutecompass` and `commutecompass-today` executables, the bundled GTFS data files, and the message relay at `share/commutecompass/openclaw-send.sh`. The package version SHALL come from `pyproject.toml`.

#### Scenario: Today starts its worker
- **WHEN** the installed Today service starts a refresh worker outside a Python development environment
- **THEN** it uses the absolute path of the packaged `commutecompass-today` wrapper

### Requirement: NixOS module state and configuration
The NixOS module SHALL be disabled by default. When enabled, it SHALL install the configuration and venue files under `/etc/commutecompass` with mode 0640 and keep state in a systemd-managed directory with mode 0750. `dataDir` SHALL be exactly `/var/lib/<name>`, without nested directories, a trailing slash or `.` and `..` names.

#### Scenario: Unsafe data directory
- **WHEN** `dataDir` is `/var/lib/../etc` or `/var/lib/nested/state`
- **THEN** a module assertion fails

#### Scenario: Existing login user
- **WHEN** `createUser` and `createGroup` are false
- **THEN** the module uses the named user and group without declaring them

### Requirement: Credential delivery
Services SHALL receive credentials through `environmentFile`, not through module options or the TOML file. The OpenClaw target is rendered into the unit and is readable in the Nix store; a target that must stay secret requires the environment file instead.

#### Scenario: Job starts
- **WHEN** systemd starts a CommuteCompass service
- **THEN** it loads API keys and tokens from the configured environment file

### Requirement: Scheduled jobs
The module SHALL provide a timer for each scheduled job and SHALL treat its own options, not the TOML scheduling keys, as the source of truth for when jobs run. Calendar-based defaults SHALL name `America/New_York`; an override must include its own time zone.

#### Scenario: Default schedules
- **WHEN** the module is enabled without schedule or timeout overrides
- **THEN** the jobs use these timers and start timeouts:

| Job | Default schedule | Catches up after downtime | Start timeout |
|-----|------------------|---------------------------|---------------|
| `gtfs-refresh` | daily at 04:30 | yes | 30min |
| `morning` | daily at 06:00 | yes | 10min |
| `poll` | 1 minute after boot, then every minute | not applicable | 2min |
| `tomorrow` | daily at 20:45 | yes | 10min |
| `alarm publish` | every 15 minutes, only with `alarm.enable` | yes | 10min |

#### Scenario: Host was down at 06:00
- **WHEN** the host starts after a missed morning run
- **THEN** the persistent timer starts the job

#### Scenario: Job hangs
- **WHEN** a job exceeds its `jobTimeouts` value
- **THEN** systemd stops it so that a later timer activation can try again

### Requirement: Service isolation
Job services SHALL run as the configured unprivileged user with no capabilities, `NoNewPrivileges`, a strict read-only system, hidden home directories, private temporary files and devices, restricted system calls, and write access limited to `dataDir`. Each job SHALL run the idempotent `init-db` command first.

#### Scenario: Job writes outside its state directory
- **WHEN** a job tries to write to a system path outside `dataDir`
- **THEN** the service sandbox denies the write

### Requirement: Message relay
The `morning`, `poll` and `alarm publish` services SHALL pipe standard output to the OpenClaw relay and fail if either side of the pipe fails. `tomorrow` and `gtfs-refresh` SHALL NOT use the relay. The relay SHALL send only complete framed messages and SHALL keep message text out of its error output.

#### Scenario: One message cannot be delivered
- **WHEN** OpenClaw rejects a message
- **THEN** the relay tries any remaining messages, logs the failed message's number and size, and exits 1

#### Scenario: Unframed or incomplete output
- **WHEN** the input contains text outside the markers or ends inside a message
- **THEN** the relay discards that text, still sends valid messages and exits 1

#### Scenario: Marker inside an event title
- **WHEN** a message line exactly matches a framing marker
- **THEN** the notifier alters that line invisibly so it cannot split the message

### Requirement: Optional alarm daemon
When `alarm.enable` is true, the module SHALL run the alarm daemon continuously, restart it whenever it exits, and give it access to the PipeWire runtime directory in `alarm.runtimeDir`. The service user must own that session.

#### Scenario: Daemon exits
- **WHEN** the alarm daemon stops for any reason other than an operator stopping the unit
- **THEN** systemd starts it again after 5 seconds

#### Scenario: Alarm disabled
- **WHEN** `alarm.enable` is false
- **THEN** neither the daemon nor the publish timer is defined

### Requirement: Optional Today service
When `today.enable` is true, the module SHALL run Today on a Unix socket in its own `/run` directory, without write access to `dataDir`, limited to 512 MB of memory and 32 tasks. The socket SHALL be private to the service user unless `today.readerGroup` names an existing group.

#### Scenario: Reader group configured
- **WHEN** `today.readerGroup` is set
- **THEN** the socket has mode 0660 and its directory 0710, and group members can read schedule and event details

#### Scenario: Invalid socket path
- **WHEN** the socket is not directly inside one dedicated `/run` directory, or its path is 104 characters or longer
- **THEN** a module assertion fails

### Requirement: Read-only place notes
When `placesDir` is set, only the planning services (`morning`, `poll`, `tomorrow`, `alarm publish`) and Today SHALL see that folder, mounted read-only at `/run/commutecompass-places`, while other home content stays hidden. The option SHALL reject paths in the Nix store.

#### Scenario: Folder missing at startup
- **WHEN** the configured folder does not exist
- **THEN** the services still start

#### Scenario: Unrelated services
- **WHEN** place notes are configured
- **THEN** `gtfs-refresh` and the alarm daemon receive neither the mount nor its environment variable

### Requirement: Interactive skill access
When `skill.users` is not empty, the module SHALL install `commutecompass-skill` and add the listed users to the service group. The wrapper SHALL load the environment file as shell input and use the deployed configuration. Listed users can read every service credential, so each SHALL be trusted with all of them.

#### Scenario: Environment file is unreadable
- **WHEN** the calling user cannot read the environment file
- **THEN** the wrapper explains the group and mode requirement and exits 1 without running the CLI

### Requirement: Job liveness monitoring
`morning` and `poll` SHALL record a local heartbeat when they complete and then call `monitoring.heartbeat_url` if it is set. The morning digest SHALL warn when the last poll heartbeat is missing or older than `poll_staleness_minutes`, which defaults to 15. A heartbeat shows that a job completed, not that every message was delivered.

#### Scenario: Monitoring endpoint is down
- **WHEN** the heartbeat request fails
- **THEN** the job still succeeds

#### Scenario: Poll fails on the database
- **WHEN** `poll` ends early with a database error
- **THEN** neither the local nor the external heartbeat is updated

#### Scenario: Travel mode is active
- **WHEN** `morning` and `poll` are paused for travel
- **THEN** they send no heartbeat, so an external monitor can raise an alert for the pause

### Requirement: Bounded HTTP retries
The shared retry helper SHALL retry only timeouts, network errors, HTTP 429 and HTTP 5xx responses, with exponential backoff and jitter, and SHALL raise the last error when attempts run out. The default is 3 attempts in total; heartbeat requests use 2.

#### Scenario: Permanent client error
- **WHEN** a request returns HTTP 404
- **THEN** the helper raises the error after one attempt

### Requirement: Private transport logging
Requests wrapped in `sensitive_http_logging`, including heartbeat and Telegram requests, SHALL have the whole content of their `httpx` and `httpcore` log records replaced before any handler receives them. Unrelated threads, tasks and application loggers SHALL be unaffected.

#### Scenario: Heartbeat URL contains a token
- **WHEN** a heartbeat request succeeds, fails or is retried with debug logging enabled
- **THEN** the URL, token and response body do not appear in log text or retained log records

### Requirement: Zellij Today adapter
`lib.mkZellijToday` SHALL provide a `zellij-today` adapter that runs `today --compact` with no input, discards error output, stops it after 2 seconds, and kills it 1 second later if needed. The adapter SHALL return the command's exit status and SHALL NOT depend on the plugin build.

#### Scenario: Today command ignores termination
- **WHEN** the command keeps running after the termination signal
- **THEN** the adapter kills it, prints nothing and exits 137

### Requirement: Zellij Today badge
`lib.mkZellijToday` SHALL also provide a patched `zjstatus` plugin that shows Today output only when `{today}` is used in the bar format and `today_command` is an absolute path. It SHALL start a poll at most every 15 seconds, reject results after 4 seconds, and hide the whole styled badge when there is no valid output.

#### Scenario: Invalid result
- **WHEN** the command fails or returns invalid UTF-8, several lines or terminal escapes
- **THEN** the previous badge is removed

#### Scenario: Late result
- **WHEN** a result arrives after its deadline or belongs to an earlier poll
- **THEN** it is ignored and does not restore the badge

### Requirement: Continuous integration
CI SHALL run on pushes to `main`, on non-draft pull requests and on manual request. It SHALL run pytest with at least 80% coverage, Ruff, mypy, `nix flake check` and the x86_64 Linux package build. It SHALL push the build to the binary cache only for `main` pushes, pull requests from the same repository and manual runs.

#### Scenario: Pull request from a fork
- **WHEN** a fork opens a non-draft pull request
- **THEN** checks and the build run, and the cache push is skipped

#### Scenario: Newer commit
- **WHEN** another commit arrives on the same ref
- **THEN** the older CI run is cancelled

### Requirement: Flake checks
The flake SHALL check pre-commit hooks, NixOS module evaluation and the Renovate policy, and on Linux SHALL also check the installed Today service with synthetic data.

#### Scenario: Pipeline failure is hidden
- **WHEN** a change stops a service wrapper from returning the application or relay exit status
- **THEN** the module evaluation check fails

### Requirement: Dependency updates
Renovate SHALL automatically merge only patch and minor updates to the listed development tools; its workflow, flake, HTTP, Google authentication and major updates SHALL need manual review. A separate workflow SHALL propose `flake.lock` updates every 3 days and enable automatic squash merging for them.

#### Scenario: Major development-tool update
- **WHEN** Renovate proposes a major pytest update
- **THEN** it is not merged automatically

## Evidence

Baseline from static inspection. No build, check, workflow or deployment was run for this specification.

- Package: `flake.nix`, `nix/package.nix`, `pyproject.toml`, `src/commutecompass/today/service.py` (`_worker_command`); `tests/check_today_installed.py`, run by the `today-installed` flake check.
- Module: `nix/module.nix`; `nix/module-eval.nix` asserts data directory validation, timeouts, time zones, service types, wrapper status propagation, skill access and place-note isolation. Its assertions are unnamed.
- Relay: `contrib/openclaw-send.sh`, `src/commutecompass/notify.py`; `tests/test_openclaw_send.py` (`test_framing_errors_warn_and_preserve_valid_messages`, `test_stdout_notifier_end_to_end`, `test_send_failure_logs_metadata_not_message`); `tests/test_notify.py` (`TestStdoutNotifier`).
- Today socket: `src/commutecompass/today/http.py`; `tests/test_today.py` (`test_unix_listener_reader_group_matching_egid_starts_when_chown_denied`).
- Monitoring: `src/commutecompass/monitoring.py`, `src/commutecompass/jobs/morning.py`, `src/commutecompass/jobs/poll.py`; `tests/test_monitoring.py` (`test_ping_heartbeat_swallows_failure`, `test_heartbeat_transport_log_privacy`); `tests/test_jobs.py` (`test_morning_flags_dead_poll_timer`, `test_morning_silent_when_poll_heartbeat_fresh`, `test_poll_records_heartbeat`); `tests/test_cli.py` (`test_poll_database_failure_exits_transient_without_heartbeat`); `tests/test_travel.py` (`test_scheduled_jobs_are_silently_paused_while_traveling`).
- Retry: `src/commutecompass/retry.py`; `tests/test_retry.py` (`test_retry_does_not_retry_4xx`, `test_retry_retries_429`, `test_retry_gives_up_after_attempts`, `test_is_transient_http_error_classification`).
- Transport logging: `src/commutecompass/http_logging.py`; `tests/test_http_logging.py` (`test_httpcore_child_retained_exception_is_safe`, `test_context_thread_isolation_and_restoration`, `test_context_task_isolation_and_exception_cleanup`, `test_factory_chains_once_and_clears_preformatted_content`); `tests/test_notify.py` (`test_telegram_transport_log_privacy`).
- Zellij: `nix/zellij-today/default.nix`, `nix/zellij-today/today-widget.patch`; `nix/zellij-today/tests/adapter.nix`; `nix/zellij-today/tests/today_widget.rs` (`empty_success_removes_the_entire_styled_badge`, `failed_or_invalid_result_hides_previous_plain_badge`, `timer_removes_a_visible_badge_when_the_next_result_never_arrives`, `late_or_replayed_result_cannot_take_the_current_generations_slot`, `absent_or_relative_command_is_inert_and_a_command_alone_does_not_opt_in`).
- Workflows: `.github/workflows/ci.yml`, `.github/workflows/flake-update.yml`, `.github/actions/setup-nix-attic/action.yml`, `renovate.json`, `nix/renovate-policy.nix`.

Known gaps and conflicts, recorded rather than required:

- The Zellij adapter and plugin tests are manual. Neither the flake checks nor CI runs them, and the native tests do not cover WASM loading or Zellij's real command events.
- Module evaluation does not start systemd units, so sandbox enforcement, timer catch-up and PipeWire access lack runtime evidence here. It also has no assertions for the socket path, reader group or most hardening options.
- Renovate leaves flake updates to manual review, while the flake update workflow enables automatic merging. These are separate paths with different policies.
- Private transport logging does not wrap every HTTP client. Geocoding relies on the CLI keeping `httpx` loggers at WARNING. A comment in `src/commutecompass/cli.py` says `COMMUTECOMPASS_LOG_LEVEL=DEBUG` widens the root logger too, but the code changes only the application logger.
- The `MonitoringConfig` docstring mentions only `poll` calling the external heartbeat; `morning` calls it too, so a morning run can briefly mask a stopped poll timer externally.
