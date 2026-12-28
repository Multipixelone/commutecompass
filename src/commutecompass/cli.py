"""CLI entry point — commutecompass operational commands."""

from __future__ import annotations

import logging
import os
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path
from typing import TYPE_CHECKING, Never

import click
from pydantic import ValidationError

from commutecompass.alarm_contract import MANUAL_SNOOZE_SECONDS, MAX_MANUAL_SNOOZES
from commutecompass.config import ConfigError, format_validation_error
from commutecompass.joblock import (
    JobLock,
    LockHeld,
    clarification_lock,
    lock_path_for,
    planning_lock,
)
from commutecompass.travel import InvalidTravelZone, TravelError, read_travel

if TYPE_CHECKING:
    from commutecompass.clarify_cli import RefreshStatus
    from commutecompass.config import Config
    from commutecompass.models import Route
    from commutecompass.store import Store
    from commutecompass.travel import TravelState

# Default config path
_CONFIG_DEFAULT = "/etc/commutecompass/config.toml"

# Process exit codes (sysexits-inspired).  These let the OpenClaw skill — or
# any other agent caller — distinguish kinds of failure without parsing logs.
EXIT_OK = 0
EXIT_USAGE = 64       # bad CLI arguments
EXIT_NOT_FOUND = 65   # subject doesn't exist (event/plan)
EXIT_UNRESOLVED = 66  # data could not be resolved (location/route)
EXIT_TRANSIENT = 75   # transient failure (job lock held, external API down)
EXIT_CONFIG = 78      # config error

_logger = logging.getLogger(__name__)


# ─────────── Config helper ────────────────────────────────────────────────────


def _load_config(config_path: Path) -> Config:
    """Load and return the Config, exiting gracefully on error."""
    # Import module to allow patching at the right spot
    from commutecompass import config as config_mod

    try:
        return config_mod.load_config(config_path)
    except ValidationError as exc:
        click.echo(f"Error: {format_validation_error(exc)}", err=True)
        sys.exit(EXIT_CONFIG)
    except ConfigError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)


def _resolve_or_exit(selector: str, store: Store) -> str:
    """Resolve a selector via ``selector.resolve_event_selector`` or exit cleanly.

    Centralises the error → exit-code mapping so every event-scoped command
    (``adjust``, ``plan``, ``snooze``, ``mute``, ``undo``) reports selector
    failures the same way and an OpenClaw caller can pattern-match on it.
    """
    from commutecompass.selector import SelectorError, resolve_event_selector
    from commutecompass.timeutil import now_nyc

    try:
        return resolve_event_selector(selector, store, now=now_nyc())
    except SelectorError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(exc.exit_code)


def _run_with_job_lock(cfg: Config, job_name: str, fn: Callable[[], None]) -> None:
    """Prevent overlapping invocations of the same job without blocking."""
    lock = JobLock(lock_path_for(cfg.paths.db_path, job_name), job_name=job_name)
    with _locked(lock, job_name):
        fn()


@contextmanager
def _planning(cfg: Config, *, shared: bool = True, wait: bool = False) -> Iterator[None]:
    with _locked(planning_lock(cfg.paths.db_path, shared=shared, wait=wait), "planning"):
        yield


@contextmanager
def _locked(lock: JobLock, label: str) -> Iterator[None]:
    try:
        with lock:
            yield
    except LockHeld as exc:
        click.echo(f"{label}: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)
    except sqlite3.OperationalError as exc:
        click.echo(f"{label}: database operation failed: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)


# ─────────── Click group ──────────────────────────────────────────────────────


@click.group()
@click.option(
    "--config",
    type=click.Path(exists=False, path_type=Path),
    default=_CONFIG_DEFAULT,
    help="Path to config.toml",
    show_default=True,
)
@click.pass_context
def cli(ctx: click.Context, config: Path) -> None:
    """commutecompass — NYC commute orchestrator."""
    # Surface our own job-level INFO lines (e.g. "tomorrow job: fetched 0
    # events for …") to stderr so systemd's journal captures them. Without
    # this the root logger stays at WARNING and silent-success branches
    # are impossible to distinguish from real failures after the fact.
    # Root stays at WARNING so chatty deps (httpx/googleapiclient) don't
    # spam the journal — and crucially don't leak the Google Maps API key
    # via httpx INFO lines that log full request URLs.
    # COMMUTECOMPASS_LOG_LEVEL=DEBUG widens both on demand.
    _level_name = os.environ.get("COMMUTECOMPASS_LOG_LEVEL", "INFO").upper()
    _app_level = getattr(logging, _level_name, logging.INFO)
    logging.basicConfig(
        level=logging.WARNING,
        format="%(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("commutecompass").setLevel(_app_level)

    ctx.ensure_object(dict)
    ctx.obj["config_path"] = config


# ─────────── clarify ──────────────────────────────────────────────────────────


@cli.group()
def clarify() -> None:
    """Review and answer calendar location questions."""


@clarify.command(name="list")
@click.pass_context
def clarify_list(ctx: click.Context) -> None:
    """List unanswered location questions and their reply codes."""
    from commutecompass import clarification
    from commutecompass.format import _sanitize_text
    from commutecompass.timeutil import now_nyc, to_nyc

    cfg = _load_config(ctx.obj["config_path"])
    with _planning(cfg):
        store = _clarification_store(cfg)
        pending = clarification.questions(store, now_nyc())
    if not pending:
        click.echo("No pending location questions.")
    for question in pending:
        event = question.event
        raw = _sanitize_text(event.location_raw) or "(no location)"
        click.echo(
            f"{question.code}  {to_nyc(event.start).isoformat()}  "
            f"{_sanitize_text(event.display_title)} [{_sanitize_text(event.calendar_name)}]  {raw}"
        )


@clarify.command(name="answer")
@click.argument("code")
@click.option("--remote", is_flag=True, help="Plan prep without a commute.")
@click.option("--at", metavar="ADDRESS", help="Plan a commute to this address or venue.")
@click.option("--scope", type=click.Choice(["once", "series", "always"]), default="once",
              show_default=True)
@click.option("--confirm", is_flag=True, help="Confirm series or always scope explicitly.")
@click.pass_context
def clarify_answer(
    ctx: click.Context, code: str, remote: bool, at: str | None, scope: str, confirm: bool,
) -> None:
    """Answer CODE for this occurrence unless a broader scope is confirmed."""
    from commutecompass import clarification
    from commutecompass.clarify_cli import CalendarUnavailable, recover_locked, revalidate
    from commutecompass.timeutil import now_nyc

    destination = _clarification_destination(remote, at)
    _confirm_clarification_scope(scope, confirm)
    cfg = _load_config(ctx.obj["config_path"])
    with _locked(clarification_lock(cfg.paths.db_path), "clarification"):
        try:
            # Fail fast if a planner already holds a lease, but never keep an
            # exclusive planner lease while fetching the current event.
            with _planning(cfg, shared=False):
                store = _clarification_store(cfg)
                now = now_nyc()
                question = clarification.question(store, code, now)
            event = revalidate(cfg, question.event, now)
            with _planning(cfg, shared=False):
                now = now_nyc()
                rule = clarification.answer(store, code, event, scope, destination, now)
        except CalendarUnavailable as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(EXIT_TRANSIENT)
        except ValueError:
            _clarification_stale("Answer no longer applies. Run clarify list for current choices.")
        click.echo(f"Answer saved: rule {rule.id} revision {rule.revision} ({rule.scope}).")
        _clarification_refresh_status(recover_locked(cfg, store, now, stdout_relay=False))


@clarify.group(name="rules")
def clarify_rules() -> None:
    """Inspect or change saved location rules."""


@clarify_rules.command(name="list")
@click.pass_context
def clarify_rules_list(ctx: click.Context) -> None:
    """List rule IDs, revisions, scope, and destinations."""
    from commutecompass import clarification
    from commutecompass.format import _sanitize_text
    from commutecompass.timeutil import to_nyc

    cfg = _load_config(ctx.obj["config_path"])
    with _planning(cfg):
        stored_rules = clarification.rules(_clarification_store(cfg))
    if not stored_rules:
        click.echo("No saved location rules.")
    for rule in stored_rules:
        event = rule.event
        destination = "remote" if rule.destination is None else f"at {_sanitize_text(rule.destination)}"
        raw = _sanitize_text(event.location_raw) or "(no location)"
        click.echo(
            f"{rule.id}  revision={rule.revision}  {rule.scope}  {destination}  "
            f"{to_nyc(event.start).isoformat()}  {_sanitize_text(event.display_title)} "
            f"[{_sanitize_text(event.calendar_name)}]  {raw}"
        )


@clarify_rules.command(name="edit")
@click.argument("rule_id", metavar="ID")
@click.option("--revision", type=click.IntRange(min=1), required=True, help="Current rule revision.")
@click.option("--remote", is_flag=True, help="Plan prep without a commute.")
@click.option("--at", metavar="ADDRESS", help="Plan a commute to this address or venue.")
@click.option("--confirm", is_flag=True, help="Confirm a change to a series or always rule.")
@click.pass_context
def clarify_rules_edit(
    ctx: click.Context, rule_id: str, revision: int, remote: bool, at: str | None, confirm: bool,
) -> None:
    """Change the destination of a rule without changing its scope."""
    from commutecompass import clarification
    from commutecompass.clarify_cli import recover_locked
    from commutecompass.timeutil import now_nyc

    destination = _clarification_destination(remote, at)
    cfg = _load_config(ctx.obj["config_path"])
    with _locked(clarification_lock(cfg.paths.db_path), "clarification"):
        with _planning(cfg, shared=False):
            store = _clarification_store(cfg)
            current = next((rule for rule in clarification.rules(store) if rule.id == rule_id), None)
            if current is None or current.revision != revision:
                _clarification_stale("Rule not found or changed. Run clarify rules list.")
            _confirm_clarification_scope(current.scope, confirm)
            now = now_nyc()
            try:
                rule = clarification.edit_rule(store, rule_id, revision, destination, now)
            except ValueError:
                _clarification_stale("Could not update this revision. Run clarify rules list.")
        click.echo(f"Rule {rule.id} updated to revision {rule.revision}.")
        _clarification_refresh_status(recover_locked(cfg, store, now, stdout_relay=False))


@clarify_rules.command(name="forget")
@click.argument("rule_id", metavar="ID")
@click.option("--revision", type=click.IntRange(min=1), required=True, help="Current rule revision.")
@click.pass_context
def clarify_rules_forget(ctx: click.Context, rule_id: str, revision: int) -> None:
    """Forget the specified revision of a rule."""
    from commutecompass import clarification
    from commutecompass.clarify_cli import recover_locked
    from commutecompass.timeutil import now_nyc

    cfg = _load_config(ctx.obj["config_path"])
    with _locked(clarification_lock(cfg.paths.db_path), "clarification"):
        with _planning(cfg, shared=False):
            store = _clarification_store(cfg)
            now = now_nyc()
            try:
                clarification.forget_rule(store, rule_id, revision, now)
            except ValueError:
                _clarification_stale("Rule not found or changed. Run clarify rules list.")
        click.echo("Rule forgotten.")
        _clarification_refresh_status(recover_locked(cfg, store, now, stdout_relay=False))


def _clarification_store(cfg: Config) -> Store:
    from commutecompass.store import Store

    store = Store(cfg.paths.db_path)
    store.init_schema()
    return store


def _clarification_destination(remote: bool, at: str | None) -> str | None:
    if remote == (at is not None) or (at is not None and not at.strip()):
        click.echo("Error: use exactly one of --remote or --at ADDRESS.", err=True)
        sys.exit(EXIT_USAGE)
    return at.strip() if at is not None else None


def _confirm_clarification_scope(scope: str, confirm: bool) -> None:
    if scope != "once" and not confirm:
        click.echo(f"Error: {scope} scope requires explicit --confirm.", err=True)
        sys.exit(EXIT_USAGE)


def _clarification_stale(message: str) -> Never:
    click.echo(f"Error: {message}", err=True)
    sys.exit(EXIT_NOT_FOUND)


def _clarification_refresh_status(status: RefreshStatus) -> None:
    from commutecompass.clarify_cli import RefreshStatus

    if status is RefreshStatus.COMPLETE:
        return
    if status is RefreshStatus.TRAVEL_PAUSED:
        click.echo("Plan refresh paused while traveling. Run `travel clear` when back home.")
        return
    if status is RefreshStatus.SAFETY_WAKE:
        message = (
            "Plans refreshed. Home Assistant accepted a safety schedule, but other unresolved "
            "locations prevented computing the updated wake."
        )
    elif status is RefreshStatus.WAKE_PENDING:
        message = "Plans refreshed, but the updated wake was not confirmed. Wake refresh is pending."
    else:
        message = "Decision saved, but the plan refresh is still pending."
    click.echo(message, err=True)
    sys.exit(EXIT_TRANSIENT)


# ─────────── oauth ────────────────────────────────────────────────────────────


@cli.command()
@click.pass_context
def oauth(ctx: click.Context) -> None:
    """Interactive Google Calendar OAuth setup."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.calendar_client import AuthError, CalendarClient

    token_path = Path(cfg.paths.oauth_token_path)
    click.echo(f"Starting OAuth flow... Token will be saved to {token_path}")
    click.echo("A browser window should open automatically.")

    client = CalendarClient(
        client_secret_json=cfg.google_oauth_client_secret_json,
        token_path=token_path,
    )
    try:
        can_create_blocks = client.authorize_interactive()
    except AuthError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    click.echo("OAuth authorization complete. Token saved.")
    if not can_create_blocks:
        click.echo(
            "Flexible blocks cannot be created: that permission was not granted. "
            "Everything else works. Run this command again to add it."
        )


# ─────────── blocks-calendar ──────────────────────────────────────────────────


@cli.group(name="blocks-calendar")
def blocks_calendar() -> None:
    """Set up the separate calendar for flexible blocks."""


@blocks_calendar.command(name="create")
@click.option(
    "--timezone", default="America/New_York", show_default=True,
    help="IANA time zone of the new calendar.",
)
@click.pass_context
def blocks_calendar_create(ctx: click.Context, timezone: str) -> None:
    """Create the "Flexible blocks" calendar once and print its ID."""
    import tomllib

    from commutecompass.today.blocks_calendar import (
        BlocksCalendarError,
        create_blocks_calendar,
    )
    from commutecompass.today.service import _read_blocks_calendar_id

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)
    try:
        configured = _read_blocks_calendar_id(config_path)
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        click.echo("Error: the [today] settings are invalid.", err=True)
        sys.exit(EXIT_CONFIG)
    if configured is not None:
        click.echo("Error: today.blocks_calendar_id is already set. Nothing created.", err=True)
        sys.exit(EXIT_CONFIG)

    def create() -> None:
        try:
            calendar_id = create_blocks_calendar(Path(cfg.paths.oauth_token_path), timezone)
        except BlocksCalendarError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(EXIT_TRANSIENT if exc.retry else EXIT_CONFIG)
        click.echo("Calendar created. Add this to the private config, then restart Today:")
        click.echo("[today]")
        click.echo(f'blocks_calendar_id = "{calendar_id}"')

    _run_with_job_lock(cfg, "blocks-calendar", create)


# ─────────── init-db ──────────────────────────────────────────────────────────


@cli.command(name="init-db")
@click.pass_context
def init_db(ctx: click.Context) -> None:
    """Initialize SQLite database schema."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    db_path = Path(cfg.paths.db_path)
    db_path.parent.mkdir(parents=True, exist_ok=True)

    from commutecompass.store import Store

    store = Store(db_path)
    store.init_schema()
    click.echo(f"Database schema initialized at {db_path}")


# ─────────── travel ───────────────────────────────────────────────────────────


@contextmanager
def _travel_errors() -> Iterator[None]:
    try:
        yield
    except InvalidTravelZone as exc:
        click.echo(f"Error: {exc}.", err=True)
        sys.exit(EXIT_USAGE)
    except (LockHeld, OSError, sqlite3.Error, TravelError) as exc:
        click.echo(f"Travel: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)


def _travel_state(cfg: Config) -> TravelState:
    with _travel_errors():
        return read_travel(cfg)
    raise AssertionError("travel error handler must exit")


def _refresh_destination(cfg: Config, state: TravelState) -> None:
    from commutecompass.alarm import AlarmError
    from commutecompass.timeutil import now_nyc
    from commutecompass.travel_wake import publish_destination

    if not cfg.alarm.enabled:
        return
    try:
        result = publish_destination(cfg, state, now_nyc())
    except AlarmError as exc:
        click.echo(f"Destination planning failed: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)
    if result.warning:
        click.echo(f"Warning: {result.warning}", err=True)


def _travel_paused(cfg: Config, *, manual: bool = False, refresh_wake: bool = False) -> bool:
    state = _travel_state(cfg)
    if state.zone is None:
        return False
    # Skill scripts explicitly opt in; systemd and cron must stay silent.
    if manual or sys.stderr.isatty() or os.environ.get("COMMUTECOMPASS_INTERACTIVE") == "1":
        click.echo(f"Paused while traveling ({state.zone}). Run `travel clear` when back home.")
    elif refresh_wake:
        _refresh_destination(cfg, state)
    return True


@cli.group()
def travel() -> None:
    """Manually pause NYC commute and wake jobs while away."""


@travel.command(name="set")
@click.argument("zone", metavar="IANA_ZONE")
@click.pass_context
def travel_set(ctx: click.Context, zone: str) -> None:
    """Stay in travel mode until explicitly cleared."""
    from commutecompass.travel import set_travel

    cfg = _load_config(ctx.obj["config_path"])
    with _travel_errors():
        state = set_travel(cfg, zone)
    click.echo(f"Travel mode: away ({state.zone}). NYC commute jobs and home wakes are paused.")
    click.echo("Already-armed phone or Home Assistant alarms are not canceled; check them separately.")
    _refresh_destination(cfg, state)


@travel.command(name="status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.pass_context
def travel_status(ctx: click.Context, as_json: bool) -> None:
    """Show the currently selected travel mode."""
    import json

    cfg = _load_config(ctx.obj["config_path"])
    state = _travel_state(cfg)
    if as_json:
        click.echo(json.dumps({
            "zone": state.zone,
            "generation": state.generation,
            "rearm_pending": state.rearm_pending,
            "changed_at": state.changed_at.isoformat() if state.changed_at else None,
        }))
    else:
        click.echo(f"Travel mode: away ({state.zone})." if state.zone else "Travel mode: home.")
        if state.rearm_pending:
            click.echo("Home wake is waiting for a fresh successful publish.")


@travel.command(name="clear")
@click.pass_context
def travel_clear(ctx: click.Context) -> None:
    """Resume NYC jobs without replaying overdue pings."""
    from commutecompass.travel import clear_travel

    cfg = _load_config(ctx.obj["config_path"])
    with _travel_errors():
        state = clear_travel(cfg)
    click.echo("Travel mode: home. NYC commute jobs are no longer paused.")
    if state.rearm_pending:
        click.echo("Home wake is waiting for a fresh successful `alarm publish`.")
    click.echo("Already-armed phone or Home Assistant alarms are not canceled; check them separately.")


# ─────────── morning ──────────────────────────────────────────────────────────


@cli.command()
@click.pass_context
def morning(ctx: click.Context) -> None:
    """Run morning digest job."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.jobs.morning import run as morning_run

    with _planning(cfg, wait=True):
        if _travel_paused(cfg):
            return
        _run_with_job_lock(cfg, "morning", lambda: morning_run(cfg))


# ─────────── refresh ──────────────────────────────────────────────────────────


@cli.command()
@click.pass_context
def refresh(ctx: click.Context) -> None:
    """Refresh calendar-based plans and reminders without sending notifications."""
    from commutecompass.jobs.morning import RefreshCalendarError
    from commutecompass.jobs.morning import run as morning_run

    cfg = _load_config(ctx.obj["config_path"])
    try:
        with _planning(cfg, wait=True):
            if _travel_paused(cfg, manual=True):
                return
            _run_with_job_lock(cfg, "morning", lambda: morning_run(cfg, silent=True))
    except RefreshCalendarError as exc:
        click.echo(f"refresh: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)
    click.echo("Commute plans and reminders refreshed.")


# ─────────── poll ─────────────────────────────────────────────────────────────


@cli.command()
@click.pass_context
def poll(ctx: click.Context) -> None:
    """Run poll loop job."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.jobs.poll import run as poll_run

    with _planning(cfg, wait=True):
        if _travel_paused(cfg):
            return
        _run_with_job_lock(cfg, "poll", lambda: poll_run(cfg))

    # Release the job lock and planner lease before attempting recovery. Normal
    # dispatch runs first; if another process is recovering, skip its work.
    from commutecompass.clarify_cli import recover
    from commutecompass.store import Store
    from commutecompass.timeutil import now_nyc

    recover(cfg, Store(cfg.paths.db_path), now_nyc())


# ─────────── tomorrow ────────────────────────────────────────────────────────


@cli.command()
@click.option(
    "--dry-run",
    is_flag=True,
    help="Plan tomorrow and print the earliest prep time, but skip the HA push.",
)
@click.pass_context
def tomorrow(ctx: click.Context, dry_run: bool) -> None:
    """Push tomorrow's earliest prep time to the configured HA script.

    Designed to run from a systemd timer in the evening (e.g. 21:00 NYC).
    Includes the upcoming civil morning even if an early event starts before
    the next planning day. POSTs the earliest prep_at to
    ``[home_assistant.tomorrow].script`` for the iOS Shortcut. Existing commute
    plans and pings are left alone.
    """
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.jobs.tomorrow import run_report

    with nullcontext() if dry_run else _planning(cfg):
        if _travel_paused(cfg, manual=dry_run, refresh_wake=True):
            return
        report = run_report(cfg, dry_run=dry_run)
    if report.failure is not None:
        code, message = {
            "calendar": (EXIT_TRANSIENT, "Calendar data unavailable or conflicting."),
            "incomplete": (EXIT_UNRESOLVED, "Tomorrow's commute planning is incomplete."),
            "config": (EXIT_CONFIG, "Missing or invalid Home Assistant configuration."),
            "push": (EXIT_TRANSIENT, "Tomorrow's Home Assistant script push failed."),
            "publish": (EXIT_TRANSIENT, "Wake alarm publication failed."),
        }[report.failure]
        click.echo(f"Error: {message}", err=True)
        sys.exit(code)
    chosen = report.chosen
    if chosen is None:
        click.echo("No plan-able commutes tomorrow — nothing pushed.")
        return

    assert chosen.prep_at is not None
    suffix = " (dry-run — HA push skipped)" if dry_run else ""
    click.echo(
        f"Tomorrow earliest prep: {chosen.prep_at.isoformat()} "
        f"event={chosen.event.id} ({chosen.event.display_title}){suffix}"
    )


# ─────────── alarm (wake & nap) ──────────────────────────────────────────────


def _alarm_ha_or_exit(cfg: Config) -> tuple[str, str]:
    """Return (base_url, token) or exit EXIT_CONFIG when HA isn't configured."""
    from commutecompass.alarm import AlarmConfigError, require_ha

    try:
        return require_ha(cfg)
    except AlarmConfigError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)


def _alarm_call(cfg: Config, service: str, data: dict[str, object]) -> None:
    """Call ``domain.service`` on HA; exit EXIT_CONFIG/EXIT_TRANSIENT on failure."""
    from commutecompass.alarm import AlarmConfigError, split_service
    from commutecompass.ha_client import call_service

    base_url, token = _alarm_ha_or_exit(cfg)
    try:
        domain, name = split_service(service)
    except AlarmConfigError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    if not call_service(base_url, token, domain, name, data):
        click.echo(f"Error: Home Assistant call {service} failed", err=True)
        sys.exit(EXIT_TRANSIENT)


@cli.group()
@click.pass_context
def alarm(ctx: click.Context) -> None:
    """Wake & nap alarm (publishes to Home Assistant; daemon rings link)."""
    cfg = _load_config(ctx.obj["config_path"])
    if not cfg.alarm.enabled:
        click.echo("Error: [alarm].enabled is false", err=True)
        sys.exit(EXIT_CONFIG)


@alarm.command(name="publish")
@click.option("--dry-run", is_flag=True, help="Compute and print the wake time; skip the HA push.")
@click.pass_context
def alarm_publish(ctx: click.Context, dry_run: bool) -> None:
    """Compute the next morning wake and publish it to HA."""
    cfg = _load_config(ctx.obj["config_path"])
    with nullcontext() if dry_run else _planning(cfg):
        if _travel_paused(cfg, manual=dry_run, refresh_wake=True):
            return
        _alarm_publish_result(cfg, dry_run=dry_run, summary_to_stderr=True)


def _alarm_publish_result(
    cfg: Config, *, dry_run: bool = False, summary_to_stderr: bool = False,
) -> None:
    from commutecompass.alarm import AlarmConfigError, AlarmError, publish

    try:
        result, ok = publish(cfg, dry_run=dry_run)
    except AlarmConfigError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    except AlarmError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)
    nxt = result.next_prep_at.isoformat() if result.next_prep_at else "-"
    suffix = " (dry-run — HA push skipped)" if dry_run else ""
    click.echo(
        f"Wake: {result.wake_at.isoformat()} ({result.source}) next_prep_at={nxt}{suffix}",
        err=summary_to_stderr,
    )
    if result.manual_snoozes is not None:
        click.echo(
            f"Selected manual: first ring {result.wake_at.isoformat()}, "
            f"final {result.deadline_at.isoformat() if result.deadline_at else '-'}, "
            f"{result.manual_snoozes} accepted snoozes at {MANUAL_SNOOZE_SECONDS}-second intervals",
            err=summary_to_stderr,
        )
    if result.warning:
        click.echo(f"Warning: {result.warning}", err=True)
    if not dry_run and not ok:
        click.echo("Error: Home Assistant publish failed", err=True)
        sys.exit(EXIT_TRANSIENT)


@alarm.command(name="wake")
@click.option("--leave", help="Deadline in destination time or NYC at home (HH:MM, 9am or 9:30am).")
@click.option("--date", "date_value", help="Local deadline date (YYYY-MM-DD).")
@click.option("--force", is_flag=True, help="Select this deadline even over an earlier calendar wake.")
@click.option(
    "--snoozes", type=click.IntRange(0, MAX_MANUAL_SNOOZES),
    help=f"Accepted {MANUAL_SNOOZE_SECONDS}-second snoozes before the exact final (0..12).",
)
@click.option(
    "--allow-late", is_flag=True,
    help="Allow an explicit snooze window whose first ring is past.",
)
@click.option("--clear", is_flag=True, help="Clear the manual deadline and republish the normal wake.")
@click.pass_context
def alarm_wake(
    ctx: click.Context, leave: str | None, date_value: str | None, force: bool, clear: bool,
    snoozes: int | None = None, allow_late: bool = False,
) -> None:
    """Set a single-use leave deadline, or clear it, and publish immediately."""
    cfg = _load_config(ctx.obj["config_path"])
    if not cfg.alarm.window.enabled:
        click.echo("Error: alarm wake requires [alarm.window].enabled", err=True)
        sys.exit(EXIT_USAGE)
    if ((clear and (leave is not None or date_value is not None or force
                    or snoozes is not None or allow_late))
            or (not clear and not leave) or (allow_late and snoozes is None)):
        click.echo("Error: use --leave TIME [--date YYYY-MM-DD] [--force] "
                   "[--snoozes 0..12 [--allow-late]] OR --clear", err=True)
        sys.exit(EXIT_USAGE)
    with _planning(cfg):
        if os.environ.get("COMMUTECOMPASS_INTERACTIVE") == "1" and _travel_paused(cfg):
            return
        _alarm_wake_apply(cfg, leave, date_value, force, clear, snoozes, allow_late)


def _alarm_wake_apply(
    cfg: Config, leave: str | None, date_value: str | None, force: bool, clear: bool,
    snoozes: int | None, allow_late: bool,
) -> None:
    from datetime import UTC, date
    from zoneinfo import ZoneInfo

    from commutecompass.alarm import AlarmError, manual_first_alarm, publish
    from commutecompass.alarm_state import (
        ManualWake,
        clear_manual,
        parse_manual_deadline,
        save_manual,
    )
    from commutecompass.timeutil import NYC_TZ, now_nyc

    travel = _travel_state(cfg)
    zone = ZoneInfo(travel.zone) if travel.zone else NYC_TZ
    now = now_nyc()
    intent = None
    if not clear:
        try:
            day = date.fromisoformat(date_value) if date_value is not None else None
            if day is not None and day.isoformat() != date_value:
                raise ValueError("date must be YYYY-MM-DD")
            assert leave is not None
            deadline = (parse_manual_deadline(leave, day, now, zone=zone) if travel.zone
                        else parse_manual_deadline(leave, day, now))
            intent = ManualWake(deadline_at=deadline, force=force, manual_snoozes=snoozes)
            first = manual_first_alarm(intent, cfg).astimezone(zone)
            if (snoozes is not None and first.astimezone(UTC) < now.astimezone(UTC)
                    and not allow_late):
                raise ValueError("calculated first ring is in the past; use --allow-late explicitly")
        except ValueError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(EXIT_USAGE)
    if travel.zone is not None:
        try:
            result, _ = publish(cfg, now=now, destination_state=travel, destination_manual=intent)
        except AlarmError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(EXIT_TRANSIENT)
        click.echo(f"Phone-only wake ({zone.key}): {result.wake_at.astimezone(zone).isoformat()} "
                   f"({result.source}); delivery not verified.")
        if intent is not None:
            click.echo(f"Manual deadline: {intent.deadline_at.isoformat()}; "
                       f"snoozes: {snoozes if snoozes is not None else 'configured'}")
        if result.warning:
            click.echo(f"Warning: {result.warning}", err=True)
        return
    if intent is None:
        clear_manual(cfg)
    else:
        save_manual(cfg, intent)
        if snoozes is not None:
            click.echo(f"Pending manual: first ring {first.isoformat()}, final {deadline.isoformat()}, "
                       f"{snoozes} accepted snoozes at {MANUAL_SNOOZE_SECONDS}-second intervals; "
                       f"force={'yes' if force else 'no'} (selection/conflicts follow)")
    # Persistence precedes HA: a failed push remains pending for the next publish.
    _alarm_publish_result(cfg)


@alarm.command(name="status")
@click.option("--json", "as_json", is_flag=True, help="Emit machine-readable JSON.")
@click.pass_context
def alarm_status(ctx: click.Context, as_json: bool) -> None:
    """Show HA's next alarm, master switch and daemon state/heartbeat."""
    import json as _json

    cfg = _load_config(ctx.obj["config_path"])
    base_url, token = _alarm_ha_or_exit(cfg)
    from commutecompass.alarm_daemon import HAUnavailable, fetch_states, parse_ha_datetime

    try:
        states = fetch_states(base_url, token)
    except HAUnavailable as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_TRANSIENT)
    a = cfg.alarm

    def st(entity: str) -> str | None:
        raw = states.get(entity, {}).get("state")
        return raw if isinstance(raw, str) else None

    nxt = parse_ha_datetime(st(a.next_alarm_entity))
    attrs = states.get(a.next_alarm_entity, {}).get("attributes")
    attrs = attrs if isinstance(attrs, dict) else {}
    hb = parse_ha_datetime(st(a.heartbeat_entity))
    from datetime import UTC

    from commutecompass.alarm_state import load_manual
    from commutecompass.timeutil import now_nyc, to_nyc

    manual = load_manual(cfg, now_nyc(), dry_run=True) if a.window.enabled else None
    manual_info: dict[str, object] | None = None
    selected_manual = False
    if manual is not None:
        from commutecompass.alarm import manual_first_alarm

        manual_wake = manual_first_alarm(manual, cfg).astimezone(UTC)
        selected_manual = (
            st(a.enabled_entity) == "on" and nxt is not None
            and nxt.astimezone(UTC) == manual_wake and str(attrs.get("kind", "")) != "nap"
        )
        conflict = (
            nxt is not None and nxt.astimezone(UTC) < manual_wake
            and str(attrs.get("kind", "")) != "nap"
        )
        if manual.manual_snoozes is not None:
            from commutecompass.alarm_daemon import inputs_from_states

            selected = inputs_from_states(states, a)
            selected_manual = (
                st(a.enabled_entity) == "on" and selected.wake_at is not None
                and selected.wake_at.astimezone(UTC) == manual_wake
                and selected.manual_snoozes == manual.manual_snoozes
                and selected.deadline_at is not None
                and selected.deadline_at.astimezone(UTC) == manual.deadline_at.astimezone(UTC)
            )
            conflict = (selected.deadline_at is not None
                        and selected.deadline_at.astimezone(UTC) < manual.deadline_at.astimezone(UTC)
                        and selected.manual_snoozes is None)
        manual_info = {
            "deadline_at": manual.deadline_at.isoformat(),
            "wake_at": to_nyc(manual_wake).isoformat(),
            "manual_snoozes": manual.manual_snoozes,
            "snooze_seconds": MANUAL_SNOOZE_SECONDS if manual.manual_snoozes is not None else None,
            "force": manual.force, "selected": selected_manual, "conflict": conflict,
        }
    enabled_state = st(a.enabled_entity)
    enabled = True if enabled_state == "on" else False if enabled_state == "off" else None
    payload = {
        "manual": manual_info,
        "enabled": enabled,
        "next_alarm": nxt.isoformat() if nxt else None,
        "kind": attrs.get("kind"),
        "event": attrs.get("event"),
        "daemon_state": st(a.state_entity),
        "heartbeat": hb.isoformat() if hb else None,
    }
    if as_json:
        click.echo(_json.dumps(payload, indent=2))
        return
    enabled_label = "yes" if enabled is True else "no" if enabled is False else "unknown"
    click.echo(f"Alarm enabled: {enabled_label}")
    when = to_nyc(nxt).isoformat() if nxt else "none"
    kind = f" ({payload['kind']})" if payload["kind"] else ""
    if selected_manual and manual is not None:
        kind = f" (manual, leave {to_nyc(manual.deadline_at).strftime('%H:%M')})"
    effective = " (disabled)" if enabled is False else " (switch unknown)" if enabled is None else ""
    click.echo(f"Next alarm: {when}{kind}{effective}")
    if manual is not None and manual_info is not None:
        flags = (
            f"force={'yes' if manual.force else 'no'}, "
            f"conflict={'yes' if manual_info['conflict'] else 'no'}"
        )
        policy = (f", {manual.manual_snoozes} accepted snoozes at {MANUAL_SNOOZE_SECONDS}-second intervals"
                  if manual.manual_snoozes is not None else "")
        if manual.manual_snoozes is None:
            click.echo(f"Pending manual: leave {to_nyc(manual.deadline_at).isoformat()} ({flags})")
        else:
            click.echo(f"Pending manual: first ring {manual_info['wake_at']}, "
                       f"final {manual.deadline_at.isoformat()}{policy} "
                       f"(selected={'yes' if selected_manual else 'no'}, {flags})")
    if payload["event"]:
        click.echo(f"Event: {payload['event']}")
    click.echo(f"Daemon: {payload['daemon_state'] or 'unknown'} heartbeat={payload['heartbeat'] or 'never'}")


@alarm.command(name="nap")
@click.argument("minutes", type=click.IntRange(1, 24 * 60), required=False)
@click.option("--until", "until", help="Wake at this NYC time (HH:MM) instead of after MINUTES.")
@click.pass_context
def alarm_nap(ctx: click.Context, minutes: int | None, until: str | None) -> None:
    """Start a nap: ring after MINUTES (or at --until HH:MM). HA caps it at the next prep."""
    if (minutes is None) == (until is None):
        click.echo("Error: give exactly one of MINUTES or --until HH:MM", err=True)
        sys.exit(EXIT_USAGE)
    if until is not None:
        from datetime import datetime as _dt
        from datetime import timedelta as _td

        from commutecompass.timeutil import NYC_TZ, now_nyc

        try:
            clock = _dt.strptime(until, "%H:%M").time()
        except ValueError:
            click.echo(f"Error: --until expects HH:MM, got {until!r}", err=True)
            sys.exit(EXIT_USAGE)
        now = now_nyc()
        target = _dt.combine(now.date(), clock, tzinfo=NYC_TZ)
        if target <= now:
            target = _dt.combine(now.date() + _td(days=1), clock, tzinfo=NYC_TZ)
        minutes = max(1, int((target.timestamp() - now.timestamp() + 59) // 60))
    cfg = _load_config(ctx.obj["config_path"])
    _alarm_call(cfg, cfg.alarm.nap_script, {"minutes": minutes})
    click.echo(f"Nap set: {minutes} min (HA caps at the next prep time).")


@alarm.command(name="skip")
@click.pass_context
def alarm_skip(ctx: click.Context) -> None:
    """Skip the next alarm (auto-resets after it passes)."""
    cfg = _load_config(ctx.obj["config_path"])
    _alarm_call(cfg, cfg.alarm.skip_script, {})
    # Explicit CLI skip/off retire pending manual intent only after HA accepts.
    from commutecompass.alarm_state import clear_manual

    clear_manual(cfg)
    click.echo("Next alarm skipped.")


@alarm.command(name="on")
@click.pass_context
def alarm_on(ctx: click.Context) -> None:
    """Turn the alarm master switch on."""
    cfg = _load_config(ctx.obj["config_path"])
    _alarm_call(cfg, "input_boolean.turn_on", {"entity_id": cfg.alarm.enabled_entity})
    click.echo("Alarm enabled.")


@alarm.command(name="off")
@click.pass_context
def alarm_off(ctx: click.Context) -> None:
    """Turn the alarm master switch off."""
    cfg = _load_config(ctx.obj["config_path"])
    _alarm_call(cfg, "input_boolean.turn_off", {"entity_id": cfg.alarm.enabled_entity})
    from commutecompass.alarm_state import clear_manual

    clear_manual(cfg)
    click.echo("Alarm disabled.")


@alarm.command(name="daemon")
@click.pass_context
def alarm_daemon_cmd(ctx: click.Context) -> None:
    """Run the long-lived ringer (polls HA, plays via PipeWire)."""
    cfg = _load_config(ctx.obj["config_path"])
    _alarm_ha_or_exit(cfg)
    from commutecompass.alarm_daemon import run_daemon

    run_daemon(cfg)

# ─────────── plan EVENT_ID ───────────────────────────────────────────────────


@cli.command()
@click.argument("selector")
@click.option(
    "--here",
    is_flag=True,
    help="Use the latest stored current location as origin (regardless of staleness).",
)
@click.option(
    "--from",
    "from_address",
    type=str,
    default=None,
    help="Geocode this address and use it as the origin for a what-if preview. "
    "Does NOT save the resulting plan (preview only).",
)
@click.option("--preview", is_flag=True, help="Show the plan without saving any changes.")
@click.pass_context
def plan(ctx: click.Context, selector: str, here: bool, from_address: str | None,
         preview: bool) -> None:
    """Replan a single event by selector (next / today:N / [id] / title).

    Saves the new plan and reminders (including ``--here``) unless previewing.
    With ``--from <address>``, runs a preview from a custom origin and does
    not modify stored plans — useful for "what if I were leaving from
    Brooklyn?" questions in chat.
    """
    if here and from_address is not None:
        click.echo("Error: --here and --from are mutually exclusive.", err=True)
        sys.exit(EXIT_USAGE)

    cfg = _load_config(ctx.obj["config_path"])
    if from_address is None and not preview:
        with _planning(cfg):
            _plan_event_cli(cfg, selector, here, from_address)
    else:
        from tempfile import TemporaryDirectory

        from commutecompass.jobs.tomorrow import preview_config

        with TemporaryDirectory(prefix="plan-preview-") as root:
            _plan_event_cli(preview_config(cfg, Path(root)), selector, here, from_address,
                            is_preview=True)


def _plan_event_cli(cfg: Config, selector: str, here: bool, from_address: str | None,
                    *, is_preview: bool = False) -> None:
    from commutecompass.calendar_client import CalendarClient
    from commutecompass.geocode import geocode as _geocode
    from commutecompass.llm import OpencodeGoClient
    from commutecompass.models import Origin
    from commutecompass.planner import plan_event
    from commutecompass.store import Store
    from commutecompass.timeutil import logical_day_window, now_nyc
    from commutecompass.venues import VenueRegistry

    store = Store(Path(cfg.paths.db_path))

    # Resolve the user-facing selector ("next" / "today:1" / "a1b2c3d4" / fuzzy
    # title) into a Google Calendar event id before reaching out to anything
    # heavier (calendar API, geocoder, routing).
    event_id = _resolve_or_exit(selector, store)

    token_path = Path(cfg.paths.oauth_token_path)
    cal_client = CalendarClient(
        client_secret_json=cfg.google_oauth_client_secret_json,
        token_path=token_path,
    )
    venues = VenueRegistry.load(Path(cfg.paths.venues_file), cfg.paths.places_dir)
    llm = OpencodeGoClient(
        endpoint=cfg.opencode_go.endpoint,
        token=cfg.opencode_go_token,
        model=cfg.opencode_go.model,
    )

    origin_override: Origin | None = None
    if here:
        cl = store.get_current_location(max_age_minutes=None)
        if cl is None:
            click.echo("No stored current location. Run `poll` first or check Home Assistant.", err=True)
            sys.exit(EXIT_UNRESOLVED)
        origin_override = Origin(
            address=f"{cl.lat:.6f},{cl.lon:.6f}",
            lat=cl.lat,
            lon=cl.lon,
        )
    elif from_address is not None:
        geo = _geocode(from_address, cfg.google_maps_api_key)
        if geo is None:
            click.echo(
                f"Error: could not geocode {from_address!r} (no result).", err=True
            )
            sys.exit(EXIT_UNRESOLVED)
        origin_override = Origin(
            address=geo.formatted_address or from_address,
            lat=geo.lat,
            lon=geo.lon,
        )

    # Fetch the event from the store first (today's planned event)
    existing = store.get_plan(event_id)
    if existing is None:
        click.echo(f"No plan found for event {event_id}. Trying to fetch from calendar...")
        day_start, day_end = logical_day_window(now_nyc())
        events = cal_client.fetch_events(
            cfg.calendars,
            day_start,
            day_end,
        )
        matched_event = next((event for event in events if event.id == event_id), None)
        if matched_event is None:
            click.echo(f"Event {event_id} not found in today's calendars.")
            sys.exit(EXIT_NOT_FOUND)
        event = matched_event
    else:
        event = existing.event

    from commutecompass.models import ZoneInfo

    ha_zones: dict[str, ZoneInfo] = {}
    if cfg.home_assistant.enabled:
        from commutecompass.ha_client import fetch_zones

        ha_zones = fetch_zones(
            cfg.home_assistant.base_url,
            cfg.home_assistant_token,
        )

    try:
        new_plan = plan_event(
            event=event,
            config=cfg,
            venues=venues,
            store=store,
            llm=llm,
            origin_override=origin_override,
            ha_zones=ha_zones,
        )
    except Exception as exc:  # noqa: BLE001 - map planner/provider failures to a safe CLI exit
        click.echo(f"Planning failed ({type(exc).__name__}); no plan saved.", err=True)
        sys.exit(EXIT_TRANSIENT)

    if (new_plan.error is not None or new_plan.prep_at is None
            or (new_plan.leave_at is None and not new_plan.event.virtual)):
        click.echo(f"Plan error: {new_plan.error or 'incomplete timing'}", err=True)
        sys.exit(EXIT_UNRESOLVED)
    if new_plan.event.id != event_id or (existing and not new_plan.same_occurrence(existing)):
        click.echo("Plan returned for a different event occurrence.", err=True)
        sys.exit(EXIT_UNRESOLVED)
    if is_preview:
        new_plan.inherit_manual_prep(existing)
    elif not store.reconcile_morning_plan(new_plan, now_nyc(), expected=existing, explicit=True):
        click.echo("Plan changed while recalculating; retry.", err=True)
        sys.exit(EXIT_TRANSIENT)

    suffix = " (preview — not saved)" if is_preview else ""
    click.echo(f"Plan for {event_id}:{suffix}")
    if new_plan.leave_at is not None:
        click.echo(f"  Leave at:   {new_plan.leave_at.strftime('%H:%M:%S')}")
    else:
        click.echo("  Video call — no commute")
    click.echo(f"  Start prep: {new_plan.prep_at.strftime('%H:%M:%S')}")
    if new_plan.route:
        click.echo(f"  Duration:   {new_plan.route.total_duration_seconds // 60} min")


# ─────────── test-notify ─────────────────────────────────────────────────────


@cli.command(name="test-notify")
@click.pass_context
def test_notify(ctx: click.Context) -> None:
    """Send a test message via the configured notifier (telegram or stdout)."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.notify import build_notifier

    notifier = build_notifier(cfg)

    ok = notifier.send("🟢 commutecompass is alive — test notification OK")
    if ok:
        click.echo(f"Test message emitted via {cfg.notify.mode} notifier.", err=True)
    else:
        click.echo("Failed to send test message (see stderr for logs).", err=True)
        sys.exit(EXIT_TRANSIENT)


# ─────────── where ───────────────────────────────────────────────────────────


@cli.command()
@click.pass_context
def where(ctx: click.Context) -> None:
    """Print the latest stored current location and its age."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.store import Store
    from commutecompass.timeutil import now_nyc

    store = Store(Path(cfg.paths.db_path))
    cl = store.get_current_location(max_age_minutes=None)
    if cl is None:
        click.echo("No current location stored.")
        return

    age_seconds = int((now_nyc() - cl.captured_at).total_seconds())
    click.echo(f"lat={cl.lat:.6f} lon={cl.lon:.6f} zone={cl.zone or '-'} age={age_seconds}s source={cl.source}")


# ─────────── status ──────────────────────────────────────────────────────────


def _route_travel_fields(route: Route | None) -> dict[str, float | str | None]:
    """Export the same persisted route timing used by the planner."""
    from commutecompass.routing import route_timing

    timing = route_timing(route)
    return {
        "travel_minutes": (
            timing.duration_seconds / 60.0 if timing.duration_seconds is not None else None
        ),
        "depart_at": timing.depart_at.isoformat() if timing.depart_at is not None else None,
        "arrive_at": timing.arrive_at.isoformat() if timing.arrive_at is not None else None,
    }


@cli.command()
@click.option("--json", "as_json", is_flag=True, help="Emit JSON instead of human-readable text.")
@click.pass_context
def status(ctx: click.Context, as_json: bool) -> None:
    """Snapshot of today's plans, pings, location, and cache state.

    Designed as a diagnostic command for "why didn't I get my 8am ping today?"
    and as a skill the agent can call when the user asks operational
    questions.  Pure read — no API calls, no notifications.
    """
    import json as _json

    from commutecompass.store import Store
    from commutecompass.timeutil import now_nyc

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    store = Store(Path(cfg.paths.db_path))
    now = now_nyc()
    plans = store.today_plans(now)
    pings = store.all_pings_today(now)
    location = store.get_current_location(max_age_minutes=None)
    cache_stats = store.geocode_cache_stats()

    payload: dict[str, object] = {
        "now": now.isoformat(),
        "plans": [
            {
                "event_id": p.event.id,
                "title": p.event.title,
                "start": p.event.start.isoformat(),
                "leave_at": p.leave_at.isoformat() if p.leave_at else None,
                "prep_at": p.prep_at.isoformat() if p.prep_at else None,
                **_route_travel_fields(p.route),
                "leave_buffer_minutes": p.leave_buffer_minutes,
                "error": p.error,
                "resolved_source": (
                    p.event.location_resolved.source
                    if p.event.location_resolved
                    else None
                ),
            }
            for p in plans
        ],
        "pings": [
            {
                "id": p.id,
                "event_id": p.event_id,
                "kind": p.kind,
                "fire_at": p.fire_at.isoformat(),
                "fired": p.fired,
                "fired_at": p.fired_at.isoformat() if p.fired_at else None,
            }
            for p in pings
        ],
        "current_location": (
            {
                "lat": location.lat,
                "lon": location.lon,
                "zone": location.zone,
                "captured_at": location.captured_at.isoformat(),
                "age_seconds": int((now - location.captured_at).total_seconds()),
                "source": location.source,
                "accuracy_m": location.accuracy_m,
            }
            if location
            else None
        ),
        "geocode_cache": cache_stats,
    }

    if as_json:
        click.echo(_json.dumps(payload, indent=2, default=str))
        return

    # Human-readable text mode
    click.echo(f"now: {now.isoformat()}")
    click.echo(f"plans today: {len(plans)}")
    for plan in plans:
        marker = "✗" if plan.error else "·"
        leave = plan.leave_at.strftime("%I:%M %p").lstrip("0") if plan.leave_at else "—"
        prep = plan.prep_at.strftime("%I:%M %p").lstrip("0") if plan.prep_at else "—"
        err = f" error={plan.error}" if plan.error else ""
        click.echo(
            f"  {marker} {plan.event.id[:12]} {plan.event.display_title!r} "
            f"prep={prep} leave={leave}{err}"
        )
    click.echo(f"pings today: {len(pings)} ({sum(1 for x in pings if x.fired)} fired)")
    for ping in pings:
        state = "fired" if ping.fired else "pending"
        fa = ping.fire_at.strftime("%I:%M %p").lstrip("0")
        click.echo(f"  {state} {ping.kind} {ping.event_id[:12]} at {fa}")
    if location:
        age = int((now - location.captured_at).total_seconds())
        click.echo(
            f"location: lat={location.lat:.5f} lon={location.lon:.5f} "
            f"zone={location.zone or '-'} age={age}s source={location.source}"
        )
    else:
        click.echo("location: (none)")
    cnt = cache_stats["count"]
    oldest = cache_stats["oldest_cached_at"] or "—"
    newest = cache_stats["newest_cached_at"] or "—"
    click.echo(f"geocode_cache: {cnt} entries, oldest={oldest} newest={newest}")


# ─────────── geocode-cache ───────────────────────────────────────────────────


@cli.command(name="geocode-cache")
@click.option("--list", "as_list", is_flag=True, help="List all cached entries.")
@click.option("--invalidate", type=str, default=None, help="Delete the cache entry for this raw query string.")
@click.pass_context
def geocode_cache(ctx: click.Context, as_list: bool, invalidate: str | None) -> None:
    """Inspect or invalidate cached geocode lookups.

    The cache is keyed on the raw query string the resolver passed to Google
    Geocoding.  Use ``--list`` to see what's cached and ``--invalidate <raw>``
    to drop a stale entry (e.g. after a venue moves).
    """
    from commutecompass.store import Store

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)
    store = Store(Path(cfg.paths.db_path))

    if invalidate is not None:
        removed = store.geocode_cache_invalidate(invalidate)
        if removed:
            click.echo(f"removed cache entry for {invalidate!r}")
        else:
            click.echo(f"no cache entry for {invalidate!r}")
            sys.exit(EXIT_NOT_FOUND)
        return

    if as_list:
        entries = store.geocode_cache_list()
        if not entries:
            click.echo("geocode cache is empty")
            return
        for e in entries:
            click.echo(f"{e['cached_at']}  {e['raw']}")
        return

    # Default: just print summary.
    stats = store.geocode_cache_stats()
    click.echo(
        f"{stats['count']} entries (oldest={stats['oldest_cached_at']}, "
        f"newest={stats['newest_cached_at']})"
    )


# ─────────── digest-preview ──────────────────────────────────────────────────


@cli.command(name="digest-preview")
@click.pass_context
def digest_preview(ctx: click.Context) -> None:
    """Print today's digest from cached plans without sending anything.

    Reads the plans already stored by the latest ``morning`` run and renders
    them via the same formatter the digest uses. No Telegram traffic, no
    re-planning, no API calls. Useful for chat queries ("what's on today?").
    """
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.format import format_digest
    from commutecompass.store import Store

    store = Store(Path(cfg.paths.db_path))
    plans = store.today_plans()
    click.echo(format_digest(plans, alerts=[]))


# ─────────── adjust EVENT_ID ─────────────────────────────────────────────────


@cli.command()
@click.argument("selector")
@click.option(
    "--add-prep",
    type=int,
    required=True,
    help="Minutes to add to the prep buffer (negative shrinks it). "
    "Shifts prep_at earlier by this many minutes.",
)
@click.option(
    "--idempotency-key",
    type=str,
    default=None,
    help="Opaque key.  If supplied and previously seen, this invocation is a "
    "no-op (exit 0).  Use a stable upstream correlation id so a retried "
    "skill invocation does not stack adjustments.",
)
@click.pass_context
def adjust(
    ctx: click.Context,
    selector: str,
    add_prep: int,
    idempotency_key: str | None,
) -> None:
    """Shift today's prep time for SELECTOR by --add-prep minutes.

    SELECTOR accepts ``next``, ``today:N``, an 8-char id prefix, a full
    event_id, or a fuzzy title fragment.

    Use case: "I need to shower before this event, add 45 min" →
    ``adjust next --add-prep 45``.  The existing poll cycle re-fires the
    rescheduled prep ping at its new time.
    """
    from commutecompass.store import Store

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    with _planning(cfg):
        store = Store(Path(cfg.paths.db_path))
        store.init_schema()
        event_id = _resolve_or_exit(selector, store)
        _apply_adjust(
            store, event_id, add_prep=add_prep, idempotency_key=idempotency_key
        )


def _apply_adjust(
    store: Store,
    event_id: str,
    *,
    add_prep: int,
    idempotency_key: str | None = None,
) -> None:
    """Shift the selected plan and its prep reminder together."""
    from commutecompass.timeutil import now_nyc

    plan = store.get_plan(event_id)
    if plan is None:
        click.echo(f"No plan found for event {event_id}.", err=True)
        sys.exit(EXIT_NOT_FOUND)
    if plan.prep_at is None or (plan.leave_at is None and not plan.event.virtual):
        click.echo(
            f"Event {event_id} has no scheduled prep/leave time — cannot adjust.",
            err=True,
        )
        sys.exit(EXIT_UNRESOLVED)

    try:
        updated = store.shift_prep(plan, now_nyc(), minutes=add_prep, key=idempotency_key)
    except ValueError as exc:
        click.echo(str(exc), err=True)
        sys.exit(EXIT_UNRESOLVED)
    if updated is None:
        click.echo(f"adjust {event_id}: idempotency key already applied — no-op.")
        return
    new_prep_at = updated.prep_at
    assert new_prep_at is not None
    direction = "earlier" if add_prep > 0 else "later"
    leave_note = (
        f"leave_at {plan.leave_at.strftime('%I:%M %p').lstrip('0')} unchanged."
        if plan.leave_at is not None
        else "video call, no leave time."
    )
    click.echo(
        f"Adjusted prep for {event_id}: prep_at {new_prep_at.strftime('%I:%M %p').lstrip('0')} "
        f"({abs(add_prep)} min {direction}); {leave_note}"
    )


# ─────────── config (group) ──────────────────────────────────────────────────


@cli.group()
def config() -> None:
    """View or edit allowlisted config fields."""


@config.command(name="show")
@click.option("--json", "as_json", is_flag=True, help="Emit pretty JSON instead of TOML.")
@click.pass_context
def config_show(ctx: click.Context, as_json: bool) -> None:
    """Print the effective config with secrets redacted."""
    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    from commutecompass.config import render_config_json, render_config_toml

    if as_json:
        click.echo(render_config_json(cfg))
    else:
        click.echo(render_config_toml(cfg))


@config.command(name="set")
@click.argument("key")
@click.argument("value")
@click.pass_context
def config_set(ctx: click.Context, key: str, value: str) -> None:
    """Set an allowlisted config field. KEY uses dotted form (e.g. prep.prep_minutes)."""
    from commutecompass.config import (
        EXTERNALLY_SCHEDULED_KEYS,
        ConfigSetError,
        ConfigSetValidationError,
        update_config_field,
    )

    config_path: Path = ctx.obj["config_path"]
    try:
        coerced = update_config_field(config_path, key, value)
    except ConfigSetValidationError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    except ConfigSetError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_USAGE)
    except OSError:
        click.echo("Error: cannot read or replace config file", err=True)
        sys.exit(EXIT_CONFIG)
    click.echo(f"{key} = {coerced!r}")
    if key in EXTERNALLY_SCHEDULED_KEYS:
        click.echo(
            f"Note: {key} is not read at runtime — the schedule is set by your "
            "systemd timer or cron entry. Update that to change when the job runs.",
            err=True,
        )


@config.command(name="unset")
@click.argument("key")
@click.pass_context
def config_unset(ctx: click.Context, key: str) -> None:
    """Remove an allowlisted KEY from config.toml so the schema default applies.

    Lets chat clear settings cleanly — e.g. unsetting
    ``scheduling.quiet_hours_start`` and ``...end`` turns off quiet hours
    without the "set a 1-minute window" hack.
    """
    from commutecompass.config import ConfigSetError, ConfigSetValidationError, delete_config_field

    config_path: Path = ctx.obj["config_path"]
    try:
        removed = delete_config_field(config_path, key)
    except ConfigSetValidationError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    except ConfigSetError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_USAGE)
    except OSError:
        click.echo("Error: cannot read or replace config file", err=True)
        sys.exit(EXIT_CONFIG)
    if removed:
        click.echo(f"unset {key} (now using schema default)")
    else:
        click.echo(f"{key} was already unset (schema default in effect)")


@config.command(name="reset")
@click.option(
    "--yes",
    is_flag=True,
    help="Actually remove every allowlisted override. Without this, prints a preview only.",
)
@click.pass_context
def config_reset(ctx: click.Context, yes: bool) -> None:
    """Drop every allowlisted override so chat-tweakable fields revert to defaults.

    Without ``--yes``, prints the would-remove list and exits ``EXIT_USAGE``.
    The non-allowlisted blocks (``[origin]``, ``[paths]``, ``[[calendars]]``,
    MTA URLs, secrets) are NEVER touched.
    """
    from commutecompass.config import ConfigSetValidationError, reset_config_fields

    config_path: Path = ctx.obj["config_path"]
    try:
        present = reset_config_fields(config_path, preview=not yes)
    except ConfigSetValidationError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    except OSError:
        click.echo("Error: cannot read or replace config file", err=True)
        sys.exit(EXIT_CONFIG)

    if not present:
        click.echo("No allowlisted overrides set — nothing to reset.")
        return

    if not yes:
        click.echo("Would remove the following overrides (re-run with --yes):")
        for k in present:
            click.echo(f"  {k}")
        sys.exit(EXIT_USAGE)

    click.echo(f"Removed {len(present)} override(s); defaults now in effect.")


# ─────────── snooze / mute / unmute / undo / mta-alerts ──────────────────────


@cli.command()
@click.argument("selector")
@click.option(
    "--minutes",
    type=int,
    default=None,
    help="Shift the pending prep ping forward by N minutes (negative pulls it earlier).",
)
@click.option(
    "--skip",
    is_flag=True,
    help="Mark the pending prep ping fired without sending it.",
)
@click.pass_context
def snooze(
    ctx: click.Context, selector: str, minutes: int | None, skip: bool
) -> None:
    """Snooze or skip the unfired *prep* ping for SELECTOR.

    Only operates on prep pings: leave pings are operationally critical and
    intentionally not snoozable via chat.  Exactly one of ``--minutes`` or
    ``--skip`` must be supplied.
    """
    if (minutes is None) == (not skip):
        click.echo(
            "Error: pass exactly one of --minutes N or --skip.", err=True
        )
        sys.exit(EXIT_USAGE)

    cfg = _load_config(ctx.obj["config_path"])
    with _planning(cfg):
        _snooze(cfg, selector, minutes, skip)


def _snooze(cfg: Config, selector: str, minutes: int | None, skip: bool) -> None:
    from commutecompass.store import Store
    from commutecompass.timeutil import now_nyc

    store = Store(Path(cfg.paths.db_path))
    event_id = _resolve_or_exit(selector, store)
    ping = store.get_pending_ping(event_id, kind="prep")
    if ping is None:
        click.echo(
            f"No pending prep ping for {event_id} (already fired, cancelled, or never scheduled).",
            err=True,
        )
        sys.exit(EXIT_NOT_FOUND)

    if skip:
        store.mark_fired(ping.id, now_nyc())
        click.echo(f"Skipped prep ping for {event_id} ({ping.id[:8]}).")
        return

    import uuid
    from datetime import timedelta

    from commutecompass.models import PingEntry

    new_fire = ping.fire_at + timedelta(minutes=minutes or 0)
    # Snoozing supersedes the old generation without reusing its identity or retries.
    store.schedule_ping(
        PingEntry(
            id=str(uuid.uuid4()),
            event_id=ping.event_id,
            kind=ping.kind,
            fire_at=new_fire,
            message=ping.message,
        )
    )
    direction = "later" if (minutes or 0) >= 0 else "earlier"
    click.echo(
        f"Snoozed prep for {event_id} by {abs(minutes or 0)} min {direction} → "
        f"{new_fire.strftime('%I:%M %p').lstrip('0')}."
    )


@cli.command()
@click.argument("selector", required=False)
@click.option(
    "--today",
    "today",
    is_flag=True,
    help="Mute every event in today's plans until end-of-day.",
)
@click.pass_context
def mute(ctx: click.Context, selector: str | None, today: bool) -> None:
    """Suppress notifications for an event (forever) or all of today's events.

    Enforced inside the poll loop right before notifying on a claimed ping —
    mid-day replans that schedule fresh pings are covered automatically.
    A ping that has already fired stays fired; muting is forward-looking.
    """
    if today and selector:
        click.echo("Error: --today and a selector are mutually exclusive.", err=True)
        sys.exit(EXIT_USAGE)
    if not today and not selector:
        click.echo(
            "Error: pass a selector or --today. See `commutecompass mute --help`.",
            err=True,
        )
        sys.exit(EXIT_USAGE)

    cfg = _load_config(ctx.obj["config_path"])
    with _planning(cfg):
        _mute(cfg, selector, today)


def _mute(cfg: Config, selector: str | None, today: bool) -> None:
    from commutecompass.store import Store
    from commutecompass.timeutil import logical_day_window

    store = Store(Path(cfg.paths.db_path))
    if today:
        day_start, day_end = logical_day_window()
        plans = store.plans_in_window(day_start, day_end)
        if not plans:
            click.echo("No plans today to mute.")
            return
        muted = 0
        for plan in plans:
            store.mute_event(plan.event.id, expires_at=day_end)
            store.cancel_pings(plan.event.id)
            muted += 1
        click.echo(
            f"Muted {muted} event(s) for today; pings cancelled. "
            f"Mutes expire at {day_end.strftime('%I:%M %p').lstrip('0')}."
        )
        return

    assert selector is not None
    event_id = _resolve_or_exit(selector, store)
    store.mute_event(event_id)
    cancelled = store.cancel_pings(event_id)
    click.echo(
        f"Muted event {event_id} (forever). Cancelled {cancelled} pending ping(s)."
    )


@cli.command()
@click.argument("selector")
@click.pass_context
def unmute(ctx: click.Context, selector: str) -> None:
    """Lift a mute on SELECTOR. Already-cancelled pings stay cancelled —
    a fresh ``poll`` or location-driven replan will schedule new ones."""
    from commutecompass.store import Store

    cfg = _load_config(ctx.obj["config_path"])
    with _planning(cfg):
        store = Store(Path(cfg.paths.db_path))
        event_id = _resolve_or_exit(selector, store)
        removed = store.unmute_event(event_id)
        if removed:
            click.echo(f"Unmuted event {event_id}.")
        else:
            click.echo(f"Event {event_id} was not muted.")


@cli.command()
@click.argument("selector", required=False)
@click.pass_context
def undo(ctx: click.Context, selector: str | None) -> None:
    """Revert the most recent adjust (globally or scoped to SELECTOR).

    Reverses the actual shift relative to the latest route, marks
    the row ``undone=1``, and reschedules the prep ping accordingly.  Running
    ``undo`` again walks one more step back through the adjust history.
    """
    cfg = _load_config(ctx.obj["config_path"])
    with _planning(cfg):
        _undo(cfg, selector)


def _undo(cfg: Config, selector: str | None) -> None:
    from commutecompass.store import Store
    from commutecompass.timeutil import now_nyc

    store = Store(Path(cfg.paths.db_path))
    store.init_schema()
    event_id_filter: str | None = None
    if selector is not None:
        event_id_filter = _resolve_or_exit(selector, store)

    row = store.last_adjust(event_id_filter)
    if row is None:
        scope = f"for {event_id_filter}" if event_id_filter else ""
        click.echo(f"No adjust to undo{(' ' + scope) if scope else ''}.", err=True)
        sys.exit(EXIT_NOT_FOUND)

    plan = store.get_plan(row.event_id)
    if plan is None:
        click.echo("The adjusted plan is no longer available.", err=True)
        sys.exit(EXIT_NOT_FOUND)
    try:
        updated = store.shift_prep(plan, now_nyc(), undo=row, global_undo=selector is None)
    except ValueError as exc:
        click.echo(str(exc), err=True)
        sys.exit(EXIT_UNRESOLVED)
    assert updated is not None and updated.prep_at is not None
    restored = updated.prep_at
    click.echo(
        f"Reverted adjust on {row.event_id} ({row.add_prep_minutes:+d} min). "
        f"prep_at now {restored.strftime('%I:%M %p').lstrip('0')}."
    )


@cli.command(name="gtfs-refresh")
@click.pass_context
def gtfs_refresh(ctx: click.Context) -> None:
    """Download the static subway GTFS and rebuild the identity-bridge index.

    Tries the supplemented feed first and falls back to the regular subway
    feed.  The index (``paths.gtfs_db_path``) is swapped atomically; on any
    failure the previous index is kept.  Exits 75 when neither feed could be
    fetched/imported, 78 when the vendored allowlist does not match the feed.
    """
    from commutecompass.gtfs_allowlist import AllowlistError, load_allowlist
    from commutecompass.gtfs_index import GtfsRefreshError, refresh

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)
    # Recheck mutable config/filesystem aliases before even acquiring the lock
    # (which can create state directories), downloading, or building the index.
    try:
        cfg.paths.ensure_distinct_db_paths()
    except ValueError as exc:
        click.echo(f"Error: {exc}", err=True)
        sys.exit(EXIT_CONFIG)
    gtfs_db = Path(cfg.paths.gtfs_db_path)

    try:
        allowlist = load_allowlist()
    except AllowlistError as exc:
        click.echo(f"Error: invalid GTFS bridge allowlist: {exc}", err=True)
        sys.exit(EXIT_CONFIG)

    def _run() -> None:
        try:
            stats = refresh(gtfs_db, allowlist=allowlist)
        except GtfsRefreshError as exc:
            click.echo(f"Error: {exc}", err=True)
            sys.exit(EXIT_CONFIG if exc.config_error else EXIT_TRANSIENT)
        click.echo(
            f"GTFS index refreshed from {stats.feed_kind} feed {stats.feed_version} "
            f"(covers {stats.coverage_start.isoformat()}..{stats.coverage_end.isoformat()}): "
            f"{stats.trips} trips, {stats.stop_times} stop times, "
            f"{stats.rejected_trips} rejected → {gtfs_db}"
        )

    _run_with_job_lock(cfg, "gtfs-refresh", _run)


@cli.command(name="mta-alerts")
@click.pass_context
def mta_alerts(ctx: click.Context) -> None:
    """Show MTA alerts that touch any leg of today's planned routes.

    Reuses the digest's alert-block renderer so the chat surface matches the
    morning digest format.  Fetches fresh — no in-process cache survives
    between CLI calls (acceptable cost: three HTTP requests).
    """
    from commutecompass.format import format_alerts_block
    from commutecompass.mta import alerts_affecting_route, fetch_alerts
    from commutecompass.store import Store

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)
    store = Store(Path(cfg.paths.db_path))

    plans = store.today_plans()
    plans_with_routes = [p for p in plans if p.route is not None and p.leave_at is not None]
    if not plans_with_routes:
        click.echo("No planned routes today — nothing to filter alerts against.")
        return

    try:
        alerts = fetch_alerts(
            subway_url=cfg.mta.subway_alerts_url,
            lirr_url=cfg.mta.lirr_alerts_url,
            bus_url=cfg.mta.bus_alerts_url,
        )
    except Exception:  # noqa: BLE001 - any fetch failure maps to EXIT_TRANSIENT
        click.echo("Error: failed to fetch MTA alerts.", err=True)
        sys.exit(EXIT_TRANSIENT)

    seen_ids: set[str] = set()
    matched = []
    for plan in plans_with_routes:
        assert plan.route is not None and plan.leave_at is not None
        for alert in alerts_affecting_route(alerts, plan.route, plan.leave_at):
            if alert.id in seen_ids:
                continue
            seen_ids.add(alert.id)
            matched.append(alert)

    if matched:
        click.echo(format_alerts_block(matched))
    failed = list(getattr(fetch_alerts, "last_failed_systems", ()))
    if failed:
        click.echo(f"Alert coverage incomplete — unavailable feeds: {', '.join(failed)}.", err=True)
        sys.exit(EXIT_TRANSIENT)
    if not matched:
        click.echo("No active alerts affect today's commute.")


@cli.command(name="realtime")
@click.pass_context
def realtime_cmd(ctx: click.Context) -> None:
    """Show real-time departure delays for today's planned boarding legs.

    Reads the MTA GTFS-RT trip-update feeds and reports how late (if at all) the
    line each plan boards is running.  Honors ``realtime.enabled`` — when
    disabled it says so rather than fetching.
    """
    from commutecompass.realtime import realtime_delay
    from commutecompass.store import Store

    config_path: Path = ctx.obj["config_path"]
    cfg = _load_config(config_path)

    if not cfg.realtime.enabled:
        click.echo("Real-time departures are disabled (set realtime.enabled = true).")
        return

    store = Store(Path(cfg.paths.db_path))
    plans = store.today_plans()
    plans_with_routes = [p for p in plans if p.route is not None and p.leave_at is not None]
    if not plans_with_routes:
        click.echo("No planned routes today — nothing to check.")
        return

    any_failure = False
    for plan in plans_with_routes:
        assert plan.route is not None
        delay = realtime_delay(plan.route, plan.event.start, cfg.realtime)
        boarding = next((leg for leg in plan.route.legs if leg.mode == "TRANSIT"), None)
        if boarding and boarding.line and boarding.departure_stop:
            board_desc = f"{boarding.line} from {boarding.departure_stop}"
        else:
            board_desc = "(no transit leg)"
        description = delay.reason or delay.detail or delay.status.replace("_", " ")
        click.echo(f"{plan.event.display_title}: {board_desc} → {delay.status}: {description}")
        if delay.departures:
            times = ", ".join(d.strftime("%I:%M %p").lstrip("0") for d in delay.departures)
            click.echo(f"  Feed departures (not a measured delay): {times}")
        if delay.feed_failed:
            any_failure = True
            click.echo("  One or more realtime feeds failed; results may be partial.")
    if any_failure:
        sys.exit(EXIT_TRANSIENT)


# ─────────── bot (stub) ──────────────────────────────────────────────────────


@cli.command()
def bot() -> None:
    """Telegram bot mode (stub)."""
    click.echo("Telegram bot mode is not yet implemented.")


# ─────────── entrypoint ──────────────────────────────────────────────────────


def main() -> None:
    """CLI entry point registered as the `commutecompass` console script."""
    cli()
