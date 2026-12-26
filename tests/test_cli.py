"""Tests for cli.py — command invocation and help text."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from unittest import mock

import httpx
import pytest
from click.testing import CliRunner

from commutecompass.cli import cli
from commutecompass.config import Config
from commutecompass.models import Event, Plan
from commutecompass.store import Store
from commutecompass.timeutil import NYC_TZ

# ─────────── Fixtures ─────────────────────────────────────────────────────────


@pytest.fixture
def minimal_toml(tmp_path: Path) -> Path:
    """A minimal valid TOML file covering all sections."""
    content = """
[origin]
address = "123 Example Ave, Brooklyn, NY 11201"
lat = 40.6950
lon = -73.9890
subway_station = "Jay St-MetroTech"
lirr_station = "Atlantic Terminal"

[prep]
prep_minutes = 20
safety_buffer_minutes = 5

[scheduling]
morning_run_time = "06:00"
poll_interval_seconds = 60
quiet_hours_start = "22:00"
quiet_hours_end = "07:00"

[paths]
venues_file = "/etc/commutecompass/known_venues.yaml"
db_path = "/var/lib/commutecompass/state.db"
oauth_token_path = "/var/lib/commutecompass/google_token.json"

[opencode_go]
endpoint = "https://opencode-go.example/v1/chat/completions"
model = "deepseek-v4-flash"

[mta]
subway_alerts_url = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/camsys%2Fsubway-alerts.pb"
lirr_alerts_url   = "https://api-endpoint.mta.info/Dataservice/mtagtfsfeeds/camsys%2Flirr-alerts"
bus_alerts_url    = "https://gtfsrt.prod.obanyc.com/alerts"

[[calendars]]
id = "theatre-calendar@example.com"
name = "Theatre"

[[calendars]]
id = "school-calendar@example.com"
name = "School"
"""
    p = tmp_path / "config.toml"
    p.write_text(content)
    return p


@pytest.fixture
def required_env() -> dict[str, str]:
    return {
        "GOOGLE_MAPS_API_KEY": "AIza_SyStAr_Bq7DemoKey12345",
        "GOOGLE_OAUTH_CLIENT_SECRET": '{"installed":{"client_id":"demo","client_secret":"demo"}}',
        "TELEGRAM_BOT_TOKEN": "123456789:ABCdefGHIjklMNOpqrSTUvwxyz",
        "TELEGRAM_CHAT_ID": "-987654321",
        "OPENCODE_GO_TOKEN": "sk-opencode-go-demo-token",
    }


@pytest.fixture
def env_block(required_env: dict[str, str], monkeypatch: pytest.MonkeyPatch) -> None:
    for key, val in required_env.items():
        monkeypatch.setenv(key, val)


@pytest.fixture
def runner() -> CliRunner:
    return CliRunner()


@pytest.fixture
def synthetic_config(tmp_path: Path) -> Path:
    """Complete offline config; no real origin, credentials, or state paths."""
    path = tmp_path / "synthetic.toml"
    path.write_text('''calendars = []
[origin]
address = "Synthetic venue"
lat = 0.0
lon = 0.0
[prep]
prep_minutes = 20
[scheduling]
morning_run_time = "06:00"
[paths]
venues_file = "synthetic-venues.yaml"
db_path = "synthetic-state.db"
oauth_token_path = "synthetic-token.json"
[opencode_go]
endpoint = "https://example.invalid"
model = "synthetic"
[mta]
subway_alerts_url = "https://example.invalid/subway"
lirr_alerts_url = "https://example.invalid/lirr"
bus_alerts_url = "https://example.invalid/bus"
[notify]
mode = "stdout"
''')
    return path


@pytest.mark.parametrize("invalid_field", ["heartbeat", "fallback", "section", "scalar"])
def test_validation_diagnostics_never_disclose_input(
    runner: CliRunner, synthetic_config: Path, env_block: None,
    caplog: pytest.LogCaptureFixture, invalid_field: str,
) -> None:
    from commutecompass.config import load_config

    # Prove the complete fixture reaches schema validation, not missing-env handling.
    load_config(synthetic_config)
    sentinel = "SYNTHETIC_SECRET_DO_NOT_DISPLAY"
    content = synthetic_config.read_text()
    if invalid_field == "heartbeat":
        content += f'\n[monitoring]\nheartbeat_url = "ftp://example.invalid/{sentinel}"\n'
    elif invalid_field == "fallback":
        content += f'\n[alarm]\nfallback_time = "{sentinel}"\n'
    elif invalid_field == "section":
        content = f'alarm = "{sentinel}"\n' + content
    else:
        content = content.replace("prep_minutes = 20", f'prep_minutes = "{sentinel}"')
    synthetic_config.write_text(content)
    with (
        mock.patch("commutecompass.store.Store") as store,
        mock.patch("socket.socket.connect") as connect,
        mock.patch("httpx.Client.send") as send,
    ):
        result = runner.invoke(cli, ["--config", str(synthetic_config), "init-db"])
    assert result.exit_code == 78
    assert "Error:" in result.output
    assert sentinel not in result.output + caplog.text
    assert "input_value" not in result.output
    store.assert_not_called()
    connect.assert_not_called()
    send.assert_not_called()


@pytest.mark.parametrize("failure", [
    "missing", "directory", "permission", "toml", "utf8", "time", "chat_id",
    "notify", "home_assistant", "scheduling", "origin", "prep", "paths",
    "opencode_go", "mta", "monitoring", "alarm", "realtime", "weather",
])
def test_expected_config_failures_exit_78_without_side_effects(
    runner: CliRunner, synthetic_config: Path, env_block: None,
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str,
) -> None:
    sentinel = "SYNTHETIC_SECRET_DO_NOT_DISPLAY"
    content = synthetic_config.read_text()
    if failure == "missing":
        synthetic_config.unlink()
    elif failure == "directory":
        synthetic_config.unlink()
        synthetic_config.mkdir()
    elif failure == "permission":
        monkeypatch.setattr("builtins.open", mock.Mock(side_effect=PermissionError(sentinel)))
    elif failure == "utf8":
        synthetic_config.write_bytes(b"\xff" + sentinel.encode())
    elif failure == "toml":
        synthetic_config.write_text(f'bad = "{sentinel}')
    elif failure == "time":
        synthetic_config.write_text(content.replace('"06:00"', f'"99:99{sentinel}"'))
    elif failure == "chat_id":
        monkeypatch.setenv("TELEGRAM_CHAT_ID", sentinel)
        synthetic_config.write_text(content.replace('mode = "stdout"', 'mode = "telegram"'))
    else:
        # Replace the complete table with a malformed top-level section value.
        import re

        content = re.sub(rf"\n\[{failure}\]\n[^[]*", "\n", content)
        synthetic_config.write_text(f'{failure} = "{sentinel}"\n' + content)
    with (
        mock.patch("commutecompass.store.Store") as store,
        mock.patch("socket.socket.connect") as connect,
        mock.patch("httpx.Client.send") as send,
    ):
        result = runner.invoke(cli, ["--config", str(synthetic_config), "init-db"])
    assert result.exit_code == 78, result.output
    assert "Error:" in result.output
    assert sentinel not in result.output + caplog.text
    store.assert_not_called()
    connect.assert_not_called()
    send.assert_not_called()


def test_config_loader_does_not_swallow_programming_errors(
    runner: CliRunner, synthetic_config: Path,
) -> None:
    with mock.patch("commutecompass.config.tomllib.load", side_effect=RuntimeError("bug")):
        result = runner.invoke(cli, ["--config", str(synthetic_config), "init-db"])
    assert isinstance(result.exception, RuntimeError)
    assert result.exit_code != 78


# ─────────── Help text tests ──────────────────────────────────────────────────


class TestMainHelp:
    def test_global_help_lists_commands(self, runner: CliRunner) -> None:
        """--help shows all subcommands."""
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        for cmd in [
            "oauth",
            "init-db",
            "morning",
            "poll",
            "plan",
            "test-notify",
            "bot",
            "digest-preview",
            "adjust",
            "config",
            "realtime",
            "gtfs-refresh",
        ]:
            assert cmd in result.output

    def test_global_help_shows_config_option(self, runner: CliRunner) -> None:
        """--help documents --config PATH."""
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        assert "--config" in result.output

    def test_global_help_shows_default_config_path(self, runner: CliRunner) -> None:
        """--help shows the default config path."""
        result = runner.invoke(cli, ["--help"])
        assert result.exit_code == 0
        # The default is /etc/commutecompass/config.toml
        assert "/etc/commutecompass/config.toml" in result.output


# ─────────── Command help tests ───────────────────────────────────────────────


class TestCommandHelp:
    def test_oauth_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["oauth", "--help"])
        assert result.exit_code == 0
        assert "OAuth" in result.output or "oauth" in result.output.lower()

    def test_init_db_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["init-db", "--help"])
        assert result.exit_code == 0
        assert "init" in result.output.lower() or "database" in result.output.lower()

    def test_morning_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["morning", "--help"])
        assert result.exit_code == 0
        assert "morning" in result.output.lower()

    def test_poll_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["poll", "--help"])
        assert result.exit_code == 0
        assert "poll" in result.output.lower()

    def test_plan_help_requires_event_id(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["plan", "--help"])
        assert result.exit_code == 0
        # `plan` now takes a SELECTOR (next / today:N / id / fuzzy title).
        assert "SELECTOR" in result.output

    def test_test_notify_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["test-notify", "--help"])
        assert result.exit_code == 0
        assert "test" in result.output.lower() or "notify" in result.output.lower()

    def test_bot_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bot", "--help"])
        assert result.exit_code == 0
        assert "bot" in result.output.lower()

    def test_realtime_help(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["realtime", "--help"])
        assert result.exit_code == 0
        assert "real-time" in result.output.lower() or "delay" in result.output.lower()

    def test_realtime_disabled_reports_disabled(
        self, runner: CliRunner, minimal_toml: Path, env_block: None
    ) -> None:
        """With realtime disabled (default), the command says so and doesn't fetch."""
        result = runner.invoke(cli, ["--config", str(minimal_toml), "realtime"])
        assert result.exit_code == 0
        assert "disabled" in result.output.lower()


# ─────────── bot stub ──────────────────────────────────────────────────────────


@pytest.mark.parametrize("scenario,status,exit_code", [
    ("failure", "unavailable", 75), ("unmatched", "unmatched", 0),
    ("walk", "not_applicable", 0), ("future", "unmatched", 0),
    ("no_coverage", "not_applicable", 0), ("observed", "observed", 0),
    ("mixed", "unavailable", 75),
])
def test_enabled_realtime_diagnostic_status(
    runner: CliRunner, minimal_toml: Path, env_block: None,
    scenario: str, status: str, exit_code: int,
) -> None:
    from test_realtime import NOW, SCHED, feed_with, make_route, result_for

    from commutecompass.realtime import FetchResult

    minimal_toml.write_text(minimal_toml.read_text() + "\n[realtime]\nenabled = true\n")
    route = make_route()
    if scenario == "walk":
        route = make_route(mode="WALKING")
    elif scenario == "unmatched":
        route = make_route(gtfs_trip_id=None)
    elif scenario == "future":
        route = make_route(depart_at=SCHED + timedelta(days=1))
    event = Event(id="e", calendar_id="c", calendar_name="Calendar", title="First",
                  start=SCHED + timedelta(minutes=30), end=SCHED + timedelta(hours=1))
    plans = [Plan(event=event, route=route, leave_at=SCHED)]
    if scenario == "mixed":
        plans.append(Plan(event=event.model_copy(update={"title": "Second"}),
                          route=make_route(system="LIRR"), leave_at=SCHED))
    good_result = result_for(feed_with())

    def fetch(urls: list[str], system: str) -> FetchResult:
        if scenario == "failure" or (scenario == "mixed" and system == "LIRR"):
            return FetchResult(failures=1)
        return good_result

    with mock.patch("commutecompass.store.Store.today_plans", return_value=plans), \
         mock.patch("commutecompass.realtime._cached_fetch", side_effect=lambda urls, system, f: fetch(urls, system)), \
         mock.patch("commutecompass.realtime.datetime") as clock:
        clock.now.return_value = NOW
        if scenario == "no_coverage":
            with mock.patch("commutecompass.realtime._feed_urls", return_value=[]):
                result = runner.invoke(cli, ["--config", str(minimal_toml), "realtime"])
        else:
            result = runner.invoke(cli, ["--config", str(minimal_toml), "realtime"])
    assert result.exit_code == exit_code, result.output
    assert status in result.output
    assert "All boarding legs on time" not in result.output
    if scenario == "mixed":
        assert "First" in result.output and "observed" in result.output
        assert "Second" in result.output and "unavailable" in result.output




class TestBotStub:
    def test_bot_prints_not_yet_implemented(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["bot"])
        assert result.exit_code == 0
        assert "not yet implemented" in result.output.lower()


# ─────────── --config override ───────────────────────────────────────────────


class TestConfigOption:
    def test_custom_config_path_accepted(self, runner: CliRunner, minimal_toml: Path, env_block: None) -> None:
        """A custom --config path is accepted without error."""
        result = runner.invoke(
            cli,
            ["--config", str(minimal_toml), "init-db", "--help"],
        )
        # Should not fail on config loading during --help
        assert result.exit_code == 0


# ─────────── init-db wires correctly ────────────────────────────────────────


class TestInitDb:
    def test_init_db_creates_schema(
        self,
        runner: CliRunner,
        minimal_toml: Path,
        env_block: None,
        tmp_path: Path,
    ) -> None:
        """init-db creates the database file and schema."""
        db_path = tmp_path / "test.db"

        with mock.patch("commutecompass.config.load_config") as mock_cfg:
            from commutecompass.config import (
                Config,
                MtaConfig,
                OpencodeGoConfig,
                Origin,
                PathsConfig,
                PrepConfig,
                SchedulingConfig,
            )

            cfg = Config(
                origin=Origin(
                    address="123 Example Ave",
                    lat=40.6950,
                    lon=-73.9890,
                    subway_station="Jay St-MetroTech",
                    lirr_station="Atlantic Terminal",
                ),
                calendars=[],
                prep=PrepConfig(prep_minutes=20, safety_buffer_minutes=5),
                scheduling=SchedulingConfig(),
                paths=PathsConfig(
                    venues_file=str(tmp_path / "venues.yaml"),
                    db_path=str(db_path),
                    oauth_token_path=str(tmp_path / "token.json"),
                ),
                opencode_go=OpencodeGoConfig(endpoint="https://example.com"),
                mta=MtaConfig(
                    subway_alerts_url="https://example.com/s",
                    lirr_alerts_url="https://example.com/l",
                    bus_alerts_url="https://example.com/b",
                ),
                google_maps_api_key="fake",
                google_oauth_client_secret_json="{}",
                telegram_bot_token="123:abc",
                telegram_chat_id=-987654321,
                opencode_go_token="fake",
            )
            mock_cfg.return_value = cfg

            result = runner.invoke(cli, ["init-db"])
            assert result.exit_code == 0, result.output
            assert db_path.exists()


# ─────────── plan command ──────────────────────────────────────────────────────


@pytest.fixture
def unsaved_plan_context(tmp_path: Path) -> Iterator[dict[str, Any]]:
    """Exercise the real selector and SQLite store, but no external services."""
    from commutecompass.config import CalendarSpec
    from commutecompass.geocode import GeocodeResult

    cfg = _fake_config(tmp_path)
    cfg.calendars = [CalendarSpec(id="primary", name="Primary")]
    store = Store(Path(cfg.paths.db_path))
    store.init_schema()
    now = datetime(2026, 5, 12, 9, tzinfo=NYC_TZ)
    event = Event(
        id="unsaved-event-id",
        calendar_id="primary",
        calendar_name="Primary",
        title="Requested event",
        start=now + timedelta(hours=2),
        end=now + timedelta(hours=3),
        location_raw="Lincoln Center",
    )
    with (
        mock.patch("commutecompass.config.load_config", return_value=cfg),
        mock.patch("commutecompass.store.Store", return_value=store),
        mock.patch("commutecompass.timeutil.now_nyc", return_value=now) as clock,
        mock.patch("commutecompass.calendar_client.CalendarClient") as calendar,
        mock.patch("commutecompass.venues.VenueRegistry.load"),
        mock.patch("commutecompass.llm.OpencodeGoClient"),
        mock.patch(
            "commutecompass.planner.plan_event",
            return_value=Plan(event=event, leave_at=now, prep_at=now - timedelta(minutes=20)),
        ) as plan,
        mock.patch(
            "commutecompass.geocode.geocode",
            return_value=GeocodeResult(formatted_address="Preview origin", lat=40.7, lon=-74.0),
        ),
        mock.patch.object(store, "upsert_plan", wraps=store.upsert_plan) as save,
    ):
        fetch = calendar.return_value.fetch_events
        fetch.return_value = [event]
        yield {
            "cfg": cfg, "store": store, "event": event, "clock": clock,
            "fetch": fetch, "plan": plan, "save": save,
        }


class TestPlanCommand:
    @pytest.mark.parametrize(
        ("reference", "start", "time_max"),
        [
            pytest.param("2026-05-12T09:00:00-04:00", "2026-05-12T04:00:00-04:00",
                         "2026-05-13T04:00:00-04:00", id="daytime"),
            pytest.param("2026-05-12T01:30:00-04:00", "2026-05-11T04:00:00-04:00",
                         "2026-05-12T04:00:00-04:00", id="overnight"),
            pytest.param("2026-11-01T01:30:00-05:00", "2026-10-31T04:00:00-04:00",
                         "2026-11-01T04:00:00-05:00", id="fall-second-fold"),
            pytest.param("2026-11-01T03:00:00-05:00", "2026-10-31T04:00:00-04:00",
                         "2026-11-01T04:00:00-05:00", id="fall-before-cutoff"),
        ],
    )
    def test_unsaved_plan_fetches_logical_day(
        self, runner: CliRunner, unsaved_plan_context: dict[str, Any],
        reference: str, start: str, time_max: str,
    ) -> None:
        """Pass Calendar the exclusive next 04:00, not the last inclusive microsecond."""
        ctx = unsaved_plan_context
        ctx["clock"].return_value = datetime.fromisoformat(reference).astimezone(NYC_TZ)
        result = runner.invoke(cli, ["plan", ctx["event"].id])
        assert result.exit_code == 0, result.output
        calendars, fetched_start, fetched_end = ctx["fetch"].call_args.args
        assert [calendar.model_dump() for calendar in calendars] == [
            calendar.model_dump() for calendar in ctx["cfg"].calendars
        ]
        assert fetched_start.isoformat() == start
        assert fetched_end.isoformat() == time_max
        assert fetched_start.astimezone(UTC) < fetched_end.astimezone(UTC)
        assert fetched_start.tzinfo == fetched_end.tzinfo == NYC_TZ

    def test_unsaved_plan_selects_exact_id_not_first_event(
        self, runner: CliRunner, unsaved_plan_context: dict[str, Any],
    ) -> None:
        ctx = unsaved_plan_context
        event = ctx["event"]
        other = event.model_copy(update={"id": event.id + "-other"})
        ctx["fetch"].return_value = [other, event]
        result = runner.invoke(cli, ["plan", event.id])
        assert result.exit_code == 0, result.output
        assert ctx["plan"].call_args.kwargs["event"] == event
        ctx["save"].assert_called_once()
        assert ctx["store"].get_plan(event.id) is not None
        assert ctx["store"].get_plan(other.id) is None

    def test_plan_uses_configured_place_notes(
        self, runner: CliRunner, unsaved_plan_context: dict[str, Any], tmp_path: Path,
    ) -> None:
        """Catches the CLI planning against the YAML venues only."""
        from commutecompass.venues import VenueRegistry

        ctx = unsaved_plan_context
        ctx["cfg"].paths.places_dir = str(tmp_path)
        result = runner.invoke(cli, ["plan", ctx["event"].id])
        assert result.exit_code == 0, result.output
        assert str(tmp_path) in cast(mock.Mock, VenueRegistry.load).call_args.args

    @pytest.mark.parametrize("has_other_event", [False, True])
    def test_unsaved_plan_missing_id_never_plans_unrelated_event(
        self, runner: CliRunner, unsaved_plan_context: dict[str, Any], has_other_event: bool,
    ) -> None:
        from commutecompass.cli import EXIT_NOT_FOUND

        ctx = unsaved_plan_context
        event = ctx["event"]
        other = event.model_copy(update={"id": event.id + "-other"})
        ctx["fetch"].return_value = [other] if has_other_event else []
        result = runner.invoke(cli, ["plan", event.id])
        assert result.exit_code == EXIT_NOT_FOUND, result.output
        assert event.id in result.output
        ctx["plan"].assert_not_called()
        ctx["save"].assert_not_called()

    def test_unsaved_plan_from_preview_does_not_persist(
        self, runner: CliRunner, unsaved_plan_context: dict[str, Any],
    ) -> None:
        ctx = unsaved_plan_context
        event = ctx["event"]
        result = runner.invoke(cli, ["plan", event.id, "--from", "Preview origin"])
        assert result.exit_code == 0, result.output
        assert "preview — not saved" in result.output
        ctx["fetch"].assert_called_once()
        assert ctx["plan"].call_args.kwargs["event"] == event
        assert ctx["plan"].call_args.kwargs["origin_override"].address == "Preview origin"
        ctx["save"].assert_not_called()
        assert ctx["store"].get_plan(event.id) is None

    def test_plan_requires_event_id(
        self, runner: CliRunner, minimal_toml: Path, env_block: None
    ) -> None:
        """plan without EVENT_ID argument shows usage error."""
        result = runner.invoke(cli, ["--config", str(minimal_toml), "plan"])
        assert result.exit_code != 0
        # Click should report missing argument
        assert "EVENT_ID" in result.output or "argument" in result.output.lower()


# ─────────── test-notify wires correctly ─────────────────────────────────────


class TestTestNotify:
    def test_test_notify_accepts_config(
        self, runner: CliRunner, minimal_toml: Path, env_block: None
    ) -> None:
        """test-notify --help works (verifies command wires config)."""
        result = runner.invoke(cli, ["--config", str(minimal_toml), "test-notify", "--help"])
        assert result.exit_code == 0


# ─────────── oauth wires correctly ─────────────────────────────────────────────


class TestOauthCommand:
    def test_oauth_accepts_config(
        self, runner: CliRunner, minimal_toml: Path, env_block: None
    ) -> None:
        """oauth --help works (verifies command wires config)."""
        result = runner.invoke(cli, ["--config", str(minimal_toml), "oauth", "--help"])
        assert result.exit_code == 0


    def test_declined_calendar_access_is_a_config_error(
        self, runner: CliRunner, minimal_toml: Path, env_block: None,
    ) -> None:
        from commutecompass.calendar_client import AuthError

        with mock.patch(
            "commutecompass.calendar_client.CalendarClient.authorize_interactive",
            side_effect=AuthError("synthetic refusal"),
        ):
            result = runner.invoke(cli, ["--config", str(minimal_toml), "oauth"])
        assert result.exit_code == 78
        assert "synthetic refusal" in result.output and "Token saved" not in result.output


class _CalendarAccount:
    """Synthetic Google account that pages its calendar list one calendar at a time."""

    def __init__(self) -> None:
        self.calendars: list[dict[str, Any]] = [{"id": "work@example.test", "summary": "Work"}]
        self.created: list[dict[str, Any]] = []
        self.create_reply = 200
        self.list_reply = 200

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://oauth2.googleapis.com/token":
            return httpx.Response(200, json={"access_token": "SENTINEL-access"})
        assert request.headers["Authorization"] == "Bearer SENTINEL-access"
        if request.method == "GET":
            assert request.url.path == "/calendar/v3/users/me/calendarList"
            index = int(request.url.params.get("pageToken", 0))
            page: dict[str, Any] = {"items": self.calendars[index:index + 1]}
            if index + 1 < len(self.calendars):
                page["nextPageToken"] = str(index + 1)
            return httpx.Response(self.list_reply, json=page)
        assert (request.method, request.url.path) == ("POST", "/calendar/v3/calendars")
        if self.create_reply not in (400, 403):
            self.created.append(json.loads(request.content))
            self.calendars.append({"id": "blocks@example.test", **self.created[-1]})
        return httpx.Response(self.create_reply, json=self.calendars[-1])


class TestBlocksCalendarCreate:
    @pytest.fixture
    def account(self, monkeypatch: pytest.MonkeyPatch) -> _CalendarAccount:
        account, client = _CalendarAccount(), httpx.Client
        monkeypatch.setattr(httpx, "Client", lambda **kwargs: client(
            transport=httpx.MockTransport(account), **kwargs,
        ))
        return account

    @pytest.fixture
    def config_path(self, synthetic_config: Path, env_block: None) -> Path:
        root = synthetic_config.parent
        (root / "token.json").write_text(json.dumps({
            "refresh_token": "SENTINEL-refresh", "client_id": "synthetic",
            "client_secret": "SENTINEL-secret",
            "scopes": ["https://www.googleapis.com/auth/calendar.readonly",
                       "https://www.googleapis.com/auth/calendar.app.created"],
        }))
        synthetic_config.write_text(
            synthetic_config.read_text()
            .replace("synthetic-state.db", str(root / "state.db"))
            .replace("synthetic-token.json", str(root / "token.json"))
        )
        return synthetic_config

    def _create(self, runner: CliRunner, path: Path) -> Any:
        return runner.invoke(cli, ["--config", str(path), "blocks-calendar", "create"])

    def test_creates_one_calendar_and_prints_its_id(
        self, runner: CliRunner, config_path: Path, account: _CalendarAccount,
        caplog: pytest.LogCaptureFixture,
    ) -> None:
        caplog.set_level(logging.DEBUG)
        before = config_path.read_bytes()
        result = self._create(runner, config_path)
        assert result.exit_code == 0, result.output
        assert 'blocks_calendar_id = "blocks@example.test"' in result.output
        (created,) = account.created
        assert (created["summary"], created["timeZone"]) == ("Flexible blocks", "America/New_York")
        assert config_path.read_bytes() == before
        assert "SENTINEL" not in result.output + caplog.text
        assert "example.test" not in caplog.text

    def test_refuses_when_already_configured(
        self, runner: CliRunner, config_path: Path, account: _CalendarAccount,
    ) -> None:
        with config_path.open("a") as stream:
            stream.write('[today]\nblocks_calendar_id = "other@example.test"\n')
        assert self._create(runner, config_path).exit_code == 78
        assert account.created == []

    # Catches: a second calendar after a lost reply, including once the first was renamed
    # and when it is not on the first page of the list.
    @pytest.mark.parametrize("renamed", [False, True])
    def test_run_again_after_a_lost_reply_finds_the_first_calendar(
        self, runner: CliRunner, config_path: Path, account: _CalendarAccount, renamed: bool,
    ) -> None:
        account.create_reply = 500
        assert self._create(runner, config_path).exit_code == 75
        account.create_reply = 200
        if renamed:
            account.calendars[-1]["summary"] = "Renamed"
        result = self._create(runner, config_path)
        assert result.exit_code == 78
        assert "blocks@example.test" in result.output  # The operator needs it to finish setup.
        assert len(account.created) == 1

    @pytest.mark.parametrize(("fault", "code"), [
        ("read-only-token", 78), ("no-token", 78), ("refused", 78), ("unreadable-list", 75),
    ])
    def test_creates_nothing_without_permission_or_a_full_check(
        self, runner: CliRunner, config_path: Path, account: _CalendarAccount, fault: str, code: int,
    ) -> None:
        token = config_path.parent / "token.json"
        if fault == "read-only-token":
            token.write_text(json.dumps({**json.loads(token.read_text()), "scopes": [
                "https://www.googleapis.com/auth/calendar.readonly",
            ]}))
        elif fault == "no-token":
            token.unlink()
        elif fault == "refused":
            account.create_reply = 403
        else:
            account.list_reply = 500
        result = self._create(runner, config_path)
        assert result.exit_code == code, result.output
        assert "SENTINEL" not in result.output
        assert account.created == []


@pytest.mark.parametrize("operation", ["pending_pings", "claim_ping_entry"])
def test_poll_database_failure_exits_transient_without_heartbeat(
    runner: CliRunner, tmp_path: Path, operation: str,
) -> None:
    import sqlite3

    from commutecompass.models import PingEntry

    cfg = _fake_config(tmp_path)
    cfg.monitoring.heartbeat_url = "https://example.com/heartbeat"
    store = Store(cfg.paths.db_path)
    store.init_schema()
    now = datetime.now(NYC_TZ)
    previous_success = now - timedelta(minutes=5)
    store.record_job_success("poll", previous_success)
    store.schedule_ping(PingEntry(
        id="due", event_id="event", kind="leave", fire_at=now - timedelta(seconds=1),
        message="Time to leave",
    ))
    notifier = mock.MagicMock()
    with mock.patch("commutecompass.config.load_config", return_value=cfg), \
         mock.patch.object(Store, operation, side_effect=sqlite3.OperationalError("database is locked")), \
         mock.patch("commutecompass.notify.build_notifier", return_value=notifier), \
         mock.patch("commutecompass.monitoring.ping_heartbeat") as heartbeat:
        result = runner.invoke(cli, ["poll"])

    assert result.exit_code == 75, result.output
    assert "database is locked" in result.output
    assert "Traceback" not in result.output
    assert store.get_job_heartbeat("poll") == previous_success
    heartbeat.assert_not_called()
    notifier.send.assert_not_called()
    assert store.get_pending_ping("event", "leave") is not None


# ─────────── refresh ─────────────────────────────────────────────────────────


_REFRESH_NOW = datetime(2026, 11, 4, 9, tzinfo=NYC_TZ)


class _FrozenRefreshClock(datetime):
    """Freeze ``timeutil.now_nyc`` for every caller, whatever name it imports."""

    @classmethod
    def now(cls, tz: Any = None) -> datetime:  # type: ignore[override]
        return _REFRESH_NOW if tz is None else _REFRESH_NOW.astimezone(tz)


def _refresh_event(event_id: str, start: datetime) -> Event:
    # Remote events plan offline (no geocode/routing), with prep only.
    return Event(id=event_id, calendar_id="primary", calendar_name="Primary",
                 title=f"Synthetic {event_id}", start=start,
                 end=start + timedelta(minutes=50), virtual=True)


def _refresh_rows(cfg: Config, event_id: str) -> dict[str, list[tuple[Any, ...]]]:
    import sqlite3

    with sqlite3.connect(cfg.paths.db_path) as conn:
        return {
            "plans": conn.execute("SELECT * FROM plans WHERE event_id = ?", (event_id,)).fetchall(),
            "pings": conn.execute(
                "SELECT * FROM pings WHERE event_id = ? ORDER BY id", (event_id,),
            ).fetchall(),
        }


@pytest.mark.parametrize(
    "failing_fetch", [None, 0, 1], ids=["ok", "current-fails", "lookahead-fails"],
)
def test_refresh_replans_like_morning_without_digest_heartbeat_or_alerts(
    runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
    failing_fetch: int | None,
) -> None:
    """`refresh` reruns morning's calendar planning, but nothing else morning does.

    Catches: refresh omitting the 04:00 prep lookahead or using another window;
    persisting ordinary next-day events morning leaves to the next run; sending a
    digest, recording/pinging morning's heartbeat, or fetching MTA alerts;
    dropping existing reminders; and exiting 0 when a calendar fetch fails.
    """
    from commutecompass.calendar_client import CalendarClient
    from commutecompass.config import CalendarSpec
    from commutecompass.models import PingEntry
    from commutecompass.notify import STDOUT_MSG_START

    monkeypatch.setattr("commutecompass.timeutil.datetime", _FrozenRefreshClock)
    cfg = _fake_config(tmp_path)
    cfg.calendars = [CalendarSpec(id="primary", name="Primary")]
    cfg.monitoring.heartbeat_url = "https://example.com/heartbeat"
    Path(cfg.paths.venues_file).write_text("[]\n")
    store = Store(cfg.paths.db_path)
    store.init_schema()
    prep_lead = timedelta(minutes=cfg.prep.virtual_prep_minutes)

    kept = _refresh_event("kept", _REFRESH_NOW.replace(hour=13))
    assert kept.start - prep_lead > _REFRESH_NOW
    store.upsert_plan(Plan(event=kept, prep_at=kept.start - prep_lead))
    store.schedule_ping(PingEntry(id="kept-prep", event_id="kept", kind="prep",
                                  fire_at=kept.start - prep_lead, message="Synthetic prep",
                                  send_attempts=1))
    kept_before = _refresh_rows(cfg, "kept")
    added = _refresh_event("added", _REFRESH_NOW.replace(hour=15))
    # Starts after the next 04:00 edge, but its prep falls before it.
    early_next = _refresh_event("early-next", datetime(2026, 11, 5, 4, 10, tzinfo=NYC_TZ))
    ordinary_next = _refresh_event("ordinary-next", datetime(2026, 11, 5, 10, tzinfo=NYC_TZ))
    calendar = [kept, added, early_next, ordinary_next]
    windows: list[tuple[datetime, datetime]] = []

    def fetch_events(_self: object, calendars: object = None, start: Any = None,
                     end: Any = None) -> list[Event]:
        windows.append((start.astimezone(UTC), end.astimezone(UTC)))
        if len(windows) - 1 == failing_fetch:
            raise RuntimeError("synthetic calendar outage")
        return [e for e in calendar if e.start < end and start < e.end]

    with (
        mock.patch("commutecompass.config.load_config", return_value=cfg),
        mock.patch.object(CalendarClient, "fetch_events", autospec=True,
                          side_effect=fetch_events),
        mock.patch("commutecompass.mta.fetch_alerts") as alerts,
        mock.patch("commutecompass.jobs.morning.fetch_alerts") as morning_alerts,
        mock.patch("commutecompass.monitoring.ping_heartbeat") as heartbeat,
        mock.patch("httpx.Client.send") as send,
    ):
        result = runner.invoke(cli, ["refresh"])

    edge = datetime(2026, 11, 5, 9, tzinfo=UTC)
    expected_windows = [(datetime(2026, 11, 4, 9, tzinfo=UTC), edge),
                        (edge, datetime(2026, 11, 6, 9, tzinfo=UTC))]
    assert windows == expected_windows[:2 if failing_fetch is None else failing_fetch + 1]
    assert STDOUT_MSG_START not in result.output  # no digest
    alerts.assert_not_called()
    morning_alerts.assert_not_called()
    heartbeat.assert_not_called()
    send.assert_not_called()
    assert store.get_job_heartbeat("morning") is None
    assert store.get_plan("ordinary-next") is None  # owned by the next morning run

    if failing_fetch is not None:
        assert isinstance(result.exception, SystemExit), result.output
        assert result.exit_code != 0, result.output
        assert _refresh_rows(cfg, "kept") == kept_before
        assert store.get_plan("early-next") is None
        return

    assert result.exit_code == 0, result.output
    retained = store.get_pending_ping("kept", "prep")
    assert retained is not None
    assert (retained.id, retained.send_attempts) == ("kept-prep", 1)
    for event in (added, early_next):
        assert store.get_plan(event.id) is not None, event.id
        prep = store.get_pending_ping(event.id, "prep")
        assert prep is not None, event.id
        assert prep.fire_at.astimezone(UTC) == (event.start - prep_lead).astimezone(UTC)


# ─────────── digest-preview ──────────────────────────────────────────────────


def _fake_config(tmp_path: Path) -> Config:
    """Build a minimal Config object for cli tests that bypass load_config."""
    from commutecompass.config import (
        Config,
        MtaConfig,
        NotifyConfig,
        OpencodeGoConfig,
        Origin,
        PathsConfig,
        PrepConfig,
        SchedulingConfig,
    )

    return Config(
        origin=Origin(address="x", lat=0.0, lon=0.0),
        calendars=[],
        prep=PrepConfig(),
        scheduling=SchedulingConfig(),
        paths=PathsConfig(
            venues_file=str(tmp_path / "v.yaml"),
            db_path=str(tmp_path / "state.db"),
            oauth_token_path=str(tmp_path / "t.json"),
        ),
        opencode_go=OpencodeGoConfig(endpoint="https://example.com"),
        mta=MtaConfig(
            subway_alerts_url="https://example.com/s",
            lirr_alerts_url="https://example.com/l",
            bus_alerts_url="https://example.com/b",
        ),
        notify=NotifyConfig(mode="stdout"),
    )


class TestDigestPreview:
    def test_no_plans_prints_no_events_message(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """With an empty DB, digest-preview prints a digest with the 'no events' line."""
        cfg = _fake_config(tmp_path)
        from commutecompass.store import Store

        Store(cfg.paths.db_path).init_schema()

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["digest-preview"])

        assert result.exit_code == 0, result.output
        assert "No events" in result.output or "Today" in result.output


# ─────────── adjust ──────────────────────────────────────────────────────────


class TestAdjustCommand:
    def _seed_plan(self, tmp_path: Path, prep_offset_min: int = 90, leave_offset_min: int = 60) -> tuple[Config, Store, Plan]:
        """Seed a plan in the DB with prep/leave times offset_min minutes in the future."""
        from datetime import timedelta

        from commutecompass.models import Event, Plan
        from commutecompass.store import Store
        from commutecompass.timeutil import now_nyc

        cfg = _fake_config(tmp_path)
        store = Store(cfg.paths.db_path)
        store.init_schema()
        now = now_nyc()
        event = Event(
            id="evt-abc",
            calendar_id="cal-1",
            calendar_name="Job",
            title="Standup",
            start=now + timedelta(hours=2),
            end=now + timedelta(hours=3),
        )
        plan = Plan(
            event=event,
            leave_at=now + timedelta(minutes=leave_offset_min),
            prep_at=now + timedelta(minutes=prep_offset_min),
        )
        store.upsert_plan(plan)
        return cfg, store, plan

    def test_adjust_shifts_prep_earlier(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg, store, plan = self._seed_plan(tmp_path, prep_offset_min=90)
        original_prep = plan.prep_at

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["adjust", "evt-abc", "--add-prep", "45"])

        assert result.exit_code == 0, result.output
        saved = store.get_plan("evt-abc")
        assert saved is not None and saved.prep_at is not None and original_prep is not None
        # Prep should have moved 45 minutes earlier
        delta = (original_prep - saved.prep_at).total_seconds() / 60
        assert 44 < delta < 46

    def test_adjust_clamps_to_now(self, runner: CliRunner, tmp_path: Path) -> None:
        """Negative add-prep that pushes prep_at below now is clamped to now."""
        from commutecompass.timeutil import now_nyc

        cfg, store, _ = self._seed_plan(tmp_path, prep_offset_min=10)

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["adjust", "evt-abc", "--add-prep", "120"])

        assert result.exit_code == 0
        saved = store.get_plan("evt-abc")
        assert saved is not None and saved.prep_at is not None
        # Clamped to now ± a couple seconds; never in the past
        assert saved.prep_at >= now_nyc() - __import__("datetime").timedelta(seconds=2)

    def test_adjust_missing_event_exits_nonzero(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = _fake_config(tmp_path)
        from commutecompass.store import Store

        Store(cfg.paths.db_path).init_schema()

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["adjust", "nonexistent", "--add-prep", "10"])

        assert result.exit_code != 0
        assert "No plan found" in result.output

    def test_adjust_reschedules_prep_ping(self, runner: CliRunner, tmp_path: Path) -> None:
        """After adjust, a pending prep ping exists at the new fire_at."""
        from datetime import timedelta

        from commutecompass.timeutil import now_nyc

        cfg, store, _plan = self._seed_plan(tmp_path, prep_offset_min=90)

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["adjust", "evt-abc", "--add-prep", "30"])
        assert result.exit_code == 0

        # Query pending pings up to 2 hours from now
        pending = store.pending_pings(now_nyc() + timedelta(hours=2))
        prep_pings = [p for p in pending if p.kind == "prep" and p.event_id == "evt-abc"]
        assert len(prep_pings) == 1


# ─────────── config show / config set ────────────────────────────────────────


class TestConfigShow:
    def test_config_show_outputs_toml_by_default(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = _fake_config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["config", "show"])
        assert result.exit_code == 0
        # TOML-ish: contains "prep" header and an int assignment
        assert "[prep]" in result.output or "prep_minutes" in result.output

    def test_config_show_json_flag(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = _fake_config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["config", "show", "--json"])
        assert result.exit_code == 0
        import json as _json

        parsed = _json.loads(result.output)
        assert "prep" in parsed

    def test_config_show_redacts_secrets(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = _fake_config(tmp_path)
        cfg.telegram_bot_token = "supersecret"
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["config", "show"])
        assert result.exit_code == 0
        assert "supersecret" not in result.output
        assert "REDACTED" in result.output


class TestConfigSet:
    def test_set_allowed_key(self, runner: CliRunner, minimal_toml: Path) -> None:
        p = minimal_toml
        result = runner.invoke(cli, ["--config", str(p), "config", "set", "prep.prep_minutes", "33"])
        assert result.exit_code == 0, result.output
        assert "prep_minutes = 33" in p.read_text()

    def test_set_disallowed_key_exits_nonzero(
        self, runner: CliRunner, minimal_toml: Path
    ) -> None:
        p = minimal_toml
        result = runner.invoke(
            cli, ["--config", str(p), "config", "set", "telegram_bot_token", "x"]
        )
        assert result.exit_code == 64
        # Error message should name the allowlist
        assert "prep.prep_minutes" in result.output

    @pytest.mark.parametrize("invalid_document", [False, True])
    def test_invalid_config_edit_exits_config_without_writing(
        self, runner: CliRunner, minimal_toml: Path, invalid_document: bool,
    ) -> None:
        if invalid_document:
            minimal_toml.write_text(minimal_toml.read_text().replace("lat = 40.6950", "lat = 999"))
        before = minimal_toml.read_bytes()
        value = "30" if invalid_document else "-1"
        result = runner.invoke(
            cli, ["--config", str(minimal_toml), "config", "set", "--", "prep.prep_minutes", value]
        )
        assert result.exit_code == 78, result.output
        assert "Invalid config" in result.output
        assert minimal_toml.read_bytes() == before

    def test_uncoercible_value_exits_usage(self, runner: CliRunner, minimal_toml: Path) -> None:
        before = minimal_toml.read_bytes()
        result = runner.invoke(
            cli, ["--config", str(minimal_toml), "config", "set", "prep.prep_minutes", "abc"]
        )
        assert result.exit_code == 64, result.output
        assert minimal_toml.read_bytes() == before

    def test_set_externally_scheduled_key_warns(
        self, runner: CliRunner, minimal_toml: Path
    ) -> None:
        """Setting an inert scheduling key still writes it but warns it does nothing."""
        p = minimal_toml
        result = runner.invoke(
            cli, ["--config", str(p), "config", "set", "scheduling.poll_interval_seconds", "30"]
        )
        assert result.exit_code == 0, result.output
        assert "poll_interval_seconds = 30" in p.read_text()
        assert "not read at runtime" in result.output


# ─────────── adjust idempotency ────────────────────────────────────────────────


class TestAdjustIdempotency:
    """The --idempotency-key flag prevents stacked offsets on retried calls."""

    def _config_for_tmp(self, tmp_path: Path) -> Config:
        from commutecompass.config import (
            Config,
            MtaConfig,
            OpencodeGoConfig,
            Origin,
            PathsConfig,
            PrepConfig,
            SchedulingConfig,
        )

        return Config(
            origin=Origin(address="x", lat=40.7, lon=-74.0),
            calendars=[],
            prep=PrepConfig(),
            scheduling=SchedulingConfig(),
            paths=PathsConfig(
                venues_file=str(tmp_path / "venues.yaml"),
                db_path=str(tmp_path / "state.db"),
                oauth_token_path=str(tmp_path / "token.json"),
            ),
            opencode_go=OpencodeGoConfig(endpoint="https://example.com"),
            mta=MtaConfig(
                subway_alerts_url="https://example.com/s",
                lirr_alerts_url="https://example.com/l",
                bus_alerts_url="https://example.com/b",
            ),
            google_maps_api_key="x",
            google_oauth_client_secret_json="{}",
            telegram_bot_token="123:abc",
            telegram_chat_id=-1,
            opencode_go_token="x",
        )

    def _seed_plan(self, cfg: Config) -> str:
        """Create a today plan and return its event id."""
        from datetime import timedelta

        from commutecompass.models import Event, Plan
        from commutecompass.store import Store
        from commutecompass.timeutil import now_nyc

        store = Store(cfg.paths.db_path)
        store.init_schema()

        now = now_nyc()
        start = now + timedelta(hours=4)
        event = Event(
            id="evt-adjust-idem",
            calendar_id="c", calendar_name="C",
            title="Adjustable", start=start, end=start + timedelta(hours=1),
        )
        plan = Plan(
            event=event,
            leave_at=start - timedelta(minutes=45),
            prep_at=start - timedelta(minutes=65),
        )
        store.upsert_plan(plan)
        return event.id

    def test_idempotency_key_makes_second_call_a_noop(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = self._config_for_tmp(tmp_path)
        event_id = self._seed_plan(cfg)

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            r1 = runner.invoke(
                cli,
                ["adjust", event_id, "--add-prep", "30", "--idempotency-key", "k1"],
            )
            assert r1.exit_code == 0, r1.output

            from commutecompass.store import Store
            store = Store(cfg.paths.db_path)
            after_first = store.get_plan(event_id)
            assert after_first is not None
            first_prep = after_first.prep_at

            r2 = runner.invoke(
                cli,
                ["adjust", event_id, "--add-prep", "30", "--idempotency-key", "k1"],
            )
            assert r2.exit_code == 0, r2.output
            assert "already applied" in r2.output.lower()

            after_second = store.get_plan(event_id)
            assert after_second is not None
            # prep_at must not have shifted on the retry.
            assert after_second.prep_at == first_prep

    def test_adjust_missing_event_returns_not_found_exit(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = self._config_for_tmp(tmp_path)
        from commutecompass.store import Store
        store = Store(cfg.paths.db_path)
        store.init_schema()

        from commutecompass.cli import EXIT_NOT_FOUND

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(
                cli, ["adjust", "does-not-exist", "--add-prep", "10"]
            )
        assert result.exit_code == EXIT_NOT_FOUND


# ─────────── status command ───────────────────────────────────────────────────


class TestStatusCommand:
    """`commutecompass status` returns a snapshot of today's state."""

    def _config(self, tmp_path: Path) -> Config:
        from commutecompass.config import (
            Config,
            MtaConfig,
            OpencodeGoConfig,
            Origin,
            PathsConfig,
            PrepConfig,
            SchedulingConfig,
        )

        return Config(
            origin=Origin(address="x", lat=40.7, lon=-74.0),
            calendars=[],
            prep=PrepConfig(),
            scheduling=SchedulingConfig(),
            paths=PathsConfig(
                venues_file=str(tmp_path / "venues.yaml"),
                db_path=str(tmp_path / "state.db"),
                oauth_token_path=str(tmp_path / "token.json"),
            ),
            opencode_go=OpencodeGoConfig(endpoint="https://example.com"),
            mta=MtaConfig(
                subway_alerts_url="https://example.com/s",
                lirr_alerts_url="https://example.com/l",
                bus_alerts_url="https://example.com/b",
            ),
            google_maps_api_key="x",
            google_oauth_client_secret_json="{}",
            telegram_bot_token="123:abc",
            telegram_chat_id=-1,
            opencode_go_token="x",
        )

    def test_status_text_on_empty_db(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        from commutecompass.store import Store
        Store(cfg.paths.db_path).init_schema()

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["status"])
        assert result.exit_code == 0, result.output
        assert "plans today: 0" in result.output
        assert "pings today: 0" in result.output
        assert "location: (none)" in result.output

    def test_status_json_shape(self, runner: CliRunner, tmp_path: Path) -> None:
        import json as _json

        cfg = self._config(tmp_path)
        from commutecompass.store import Store
        Store(cfg.paths.db_path).init_schema()

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        payload = _json.loads(result.output)
        assert set(payload.keys()) >= {
            "now", "plans", "pings", "current_location", "geocode_cache",
        }
        assert payload["plans"] == []
        assert payload["pings"] == []

    @pytest.fixture
    def routed_plan(self, directions_sample_path: Path) -> Plan:
        from commutecompass.routing import _parse_route

        start = datetime(2026, 10, 3, 10, tzinfo=NYC_TZ)
        provider = json.loads(directions_sample_path.read_text())
        leg = provider["routes"][0]["legs"][0]
        # The overall leg duration includes 150 seconds of waiting beyond the
        # walking/transit steps. Export this total, rather than summing steps.
        leg["duration"]["value"] = 1830
        leg["arrival_time"]["value"] = int((start - timedelta(minutes=10)).timestamp())
        leg["departure_time"]["value"] = leg["arrival_time"]["value"] - 1830
        route = _parse_route(provider)
        assert route is not None
        event = Event(
            id="travel-event", calendar_id="cal", calendar_name="Work",
            title="Meeting", start=start, end=start + timedelta(hours=1),
        )
        leave = start - timedelta(seconds=1830, minutes=15)
        return Plan(
            event=event, route=route, leave_at=leave,
            prep_at=leave - timedelta(minutes=20), weather_buffer_minutes=10,
        )

    def _status_payload(
        self, runner: CliRunner, tmp_path: Path, plan: Plan,
    ) -> dict[str, Any]:
        cfg = self._config(tmp_path)
        store = Store(cfg.paths.db_path)
        store.init_schema()
        store.upsert_plan(plan)
        # Open the DB afresh in the CLI to exercise persisted route data. Any
        # routing request would violate status's offline/read-only contract.
        with (
            mock.patch("commutecompass.config.load_config", return_value=cfg),
            mock.patch("commutecompass.timeutil.now_nyc", return_value=plan.event.start),
            mock.patch("httpx.Client", side_effect=AssertionError("status must not call APIs")),
        ):
            result = runner.invoke(cli, ["status", "--json"])
        assert result.exit_code == 0, result.output
        payload: dict[str, Any] = json.loads(result.output)
        return payload

    @pytest.mark.parametrize("error", [None, "too_imminent"])
    def test_status_json_persisted_trip(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan, error: str | None,
    ) -> None:
        routed_plan.error = error
        payload = self._status_payload(runner, tmp_path, routed_plan)
        assert routed_plan.route is not None
        assert routed_plan.leave_at is not None
        assert routed_plan.prep_at is not None
        assert routed_plan.route.total_duration_seconds > sum(
            leg.duration_seconds for leg in routed_plan.route.legs
        )
        assert payload["plans"] == [{
            "event_id": "travel-event", "title": "Meeting",
            "start": routed_plan.event.start.isoformat(),
            "leave_at": routed_plan.leave_at.isoformat(),
            "prep_at": routed_plan.prep_at.isoformat(),
            "error": error, "resolved_source": None,
            "travel_minutes": 30.5,
            "depart_at": routed_plan.route.depart_at.isoformat(),
            "arrive_at": routed_plan.route.arrive_at.isoformat(),
            "leave_buffer_minutes": None,
        }]
        assert payload["plans"][0]["arrive_at"].endswith("-04:00")
        assert payload["pings"] == []
        assert payload["current_location"] is None
        assert set(payload) == {"now", "plans", "pings", "current_location", "geocode_cache"}

    @pytest.mark.parametrize("error", ["no_route", "location_unresolved"])
    def test_status_json_no_route(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan, error: str,
    ) -> None:
        routed_plan.route = None
        routed_plan.error = error
        entry = self._status_payload(runner, tmp_path, routed_plan)["plans"][0]
        assert entry["travel_minutes"] is None
        assert entry["arrive_at"] is None
        assert entry["depart_at"] is None
        assert entry["error"] == error
        # Even populated timing fields cannot supply a missing route duration.
        assert routed_plan.leave_at is not None
        assert entry["leave_at"] == routed_plan.leave_at.isoformat()

    @pytest.mark.parametrize("missing", ["arrival_time", "duration", "both"])
    def test_status_json_unknown_provider_timing(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan, missing: str,
    ) -> None:
        from commutecompass.routing import _parse_route

        assert routed_plan.route is not None
        expected_arrival = routed_plan.route.arrive_at.isoformat()
        provider = routed_plan.route.raw_provider_payload
        assert provider is not None
        leg = provider["routes"][0]["legs"][0]
        if missing in ("arrival_time", "both"):
            del leg["arrival_time"]
        if missing in ("duration", "both"):
            del leg["duration"]
        routed_plan.route = _parse_route(provider)
        entry = self._status_payload(runner, tmp_path, routed_plan)["plans"][0]
        # True endpoint timestamps provide duration even if duration.value is
        # absent; neither schedule buffers nor placeholder timestamps do.
        assert entry["travel_minutes"] == (None if missing == "both" else 30.5)
        assert entry["arrive_at"] == (
            None if missing in ("arrival_time", "both") else expected_arrival
        )

    def test_status_json_cached_route(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan,
    ) -> None:
        assert routed_plan.route is not None
        routed_plan.route.approximate = True
        entry = self._status_payload(runner, tmp_path, routed_plan)["plans"][0]
        assert entry["travel_minutes"] == 30.5
        assert entry["arrive_at"] is None
        assert entry["depart_at"] is None

    def test_status_json_estimated_route(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan,
    ) -> None:
        from commutecompass.models import Origin, ResolvedLocation
        from commutecompass.routing import estimate_route

        route = estimate_route(
            Origin(address="Home", lat=40.7, lon=-74.0),
            ResolvedLocation(kind="address", value="Work", lat=40.75, lon=-73.98,
                             source="geocode"),
            routed_plan.event.start,
        )
        assert route is not None
        routed_plan.route = route
        entry = self._status_payload(runner, tmp_path, routed_plan)["plans"][0]
        assert entry["travel_minutes"] == route.total_duration_seconds / 60.0
        assert entry["depart_at"] == route.depart_at.isoformat()
        assert entry["arrive_at"] == route.arrive_at.isoformat()

    @pytest.mark.parametrize("buffers", [(0, 0), (13, 4)])
    def test_status_json_buffered_planner_relationships(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan,
        scheduled_directions: dict[str, Any], buffers: tuple[int, int],
    ) -> None:
        from commutecompass.models import ResolvedLocation
        from commutecompass.planner import plan_event
        from commutecompass.routing import _parse_route
        from commutecompass.weather import WeatherBuffer

        route = _parse_route(scheduled_directions)
        assert route is not None
        cfg = self._config(tmp_path)
        cfg.prep.safety_buffer_minutes = buffers[0]
        event = routed_plan.event.model_copy(update={
            "start": datetime(2026, 10, 3, 15, tzinfo=NYC_TZ),
            "end": datetime(2026, 10, 3, 16, tzinfo=NYC_TZ),
        })
        with (
            mock.patch("commutecompass.resolver.resolve", return_value=ResolvedLocation(
                kind="address", value="Work", source="geocode",
            )),
            mock.patch("commutecompass.routing.plan_route", return_value=route),
            mock.patch("commutecompass.planner.now_nyc", return_value=event.start.replace(hour=9)),
            mock.patch("commutecompass.weather.weather_buffer",
                       return_value=WeatherBuffer(buffers[1], None)),
        ):
            store = Store(cfg.paths.db_path)
            store.init_schema()
            plan = plan_event(event, cfg, mock.MagicMock(), store, mock.MagicMock())
        entry = self._status_payload(runner, tmp_path, plan)["plans"][0]
        depart = datetime.fromisoformat(entry["depart_at"])
        arrive = datetime.fromisoformat(entry["arrive_at"])
        leave = datetime.fromisoformat(entry["leave_at"])
        assert entry["travel_minutes"] == 3095 / 60.0
        assert arrive.timestamp() - depart.timestamp() == entry["travel_minutes"] * 60
        assert depart.timestamp() - leave.timestamp() == sum(buffers) * 60
        assert entry["leave_buffer_minutes"] == sum(buffers)

    def test_status_preserves_legacy_leave_time(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan,
        scheduled_directions: dict[str, Any],
    ) -> None:
        from commutecompass.routing import _parse_route

        routed_plan.route = _parse_route(scheduled_directions)
        assert routed_plan.route is not None
        routed_plan.route.provider_route_index = None
        routed_plan.leave_at = datetime(2026, 10, 3, 13, 55, 25, tzinfo=NYC_TZ)
        routed_plan.event.start = datetime(2026, 10, 3, 15, tzinfo=NYC_TZ)
        entry = self._status_payload(runner, tmp_path, routed_plan)["plans"][0]
        assert entry["leave_at"] == "2026-10-03T13:55:25-04:00"
        assert entry["depart_at"] == "2026-10-03T13:49:08-04:00"
        assert entry["arrive_at"] == "2026-10-03T14:40:43-04:00"
        assert entry["travel_minutes"] == 3095 / 60.0
        assert entry["leave_buffer_minutes"] is None

    def test_status_untimed_bicycling_duration(
        self, runner: CliRunner, tmp_path: Path, routed_plan: Plan,
        scheduled_directions: dict[str, Any],
    ) -> None:
        from commutecompass.routing import _parse_route

        candidate = scheduled_directions["routes"][0]
        leg = candidate["legs"][0]
        del leg["departure_time"]
        del leg["arrival_time"]
        leg["duration"]["value"] = 2620
        leg["steps"] = [{"travel_mode": "BICYCLING", "duration": {"value": 2620}}]
        routed_plan.route = _parse_route({"status": "OK", "routes": [candidate]})
        entry = self._status_payload(runner, tmp_path, routed_plan)["plans"][0]
        assert entry["travel_minutes"] == 2620 / 60.0
        assert entry["depart_at"] is None and entry["arrive_at"] is None


# ─────────── geocode-cache command ─────────────────────────────────────────────


class TestGeocodeCacheCommand:
    def _config(self, tmp_path: Path) -> Config:
        from commutecompass.config import (
            Config,
            MtaConfig,
            OpencodeGoConfig,
            Origin,
            PathsConfig,
            PrepConfig,
            SchedulingConfig,
        )

        return Config(
            origin=Origin(address="x", lat=40.7, lon=-74.0),
            calendars=[],
            prep=PrepConfig(),
            scheduling=SchedulingConfig(),
            paths=PathsConfig(
                venues_file=str(tmp_path / "venues.yaml"),
                db_path=str(tmp_path / "state.db"),
                oauth_token_path=str(tmp_path / "token.json"),
            ),
            opencode_go=OpencodeGoConfig(endpoint="https://example.com"),
            mta=MtaConfig(
                subway_alerts_url="https://example.com/s",
                lirr_alerts_url="https://example.com/l",
                bus_alerts_url="https://example.com/b",
            ),
            google_maps_api_key="x",
            google_oauth_client_secret_json="{}",
            telegram_bot_token="123:abc",
            telegram_chat_id=-1,
            opencode_go_token="x",
        )

    def test_invalidate_existing_entry(self, runner: CliRunner, tmp_path: Path) -> None:
        from commutecompass.models import ResolvedLocation
        from commutecompass.store import Store

        cfg = self._config(tmp_path)
        store = Store(cfg.paths.db_path)
        store.init_schema()
        store.cache_geocode(
            "Old Workplace",
            ResolvedLocation(kind="address", value="x", lat=1.0, lon=2.0, source="geocode"),
        )

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            r = runner.invoke(
                cli, ["geocode-cache", "--invalidate", "Old Workplace"]
            )
        assert r.exit_code == 0, r.output
        assert "removed" in r.output.lower()
        # Entry is gone.
        assert store.get_geocode("Old Workplace") is None

    def test_invalidate_missing_entry_exits_not_found(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = self._config(tmp_path)
        from commutecompass.cli import EXIT_NOT_FOUND
        from commutecompass.store import Store

        Store(cfg.paths.db_path).init_schema()
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            r = runner.invoke(cli, ["geocode-cache", "--invalidate", "Nothing"])
        assert r.exit_code == EXIT_NOT_FOUND


# ─────────── snooze / mute / unmute / undo / mta-alerts ──────────────────────


def _seed_today_plan(
    tmp_path: Path,
    *,
    event_id: str = "evt-abc",
    title: str = "Standup",
) -> tuple[Config, Store, Plan]:
    """Seed a single today-plan with prep/leave that survive the 2am NYC boundary.

    The seeded ``event.start`` is anchored inside ``logical_day_bounds_nyc()``
    so ``today_plans()`` always returns it.  ``prep_at`` and ``leave_at`` are
    derived from ``event.start`` (clamped to be a few minutes after ``now``)
    so commands that operate on pending pings still find something pending.
    """
    from datetime import timedelta

    from commutecompass.models import Event
    from commutecompass.models import Plan as _Plan
    from commutecompass.timeutil import logical_day_bounds_nyc, now_nyc

    cfg = _fake_config(tmp_path)
    store = Store(cfg.paths.db_path)
    store.init_schema()

    now = now_nyc()
    day_start, day_end = logical_day_bounds_nyc()

    # Pick an event.start safely inside (now, day_end) — preferring mid-day
    # but clamping to day_end - 5min so the row stays in today's window.
    event_start = max(day_start + timedelta(hours=12), now + timedelta(minutes=90))
    event_start = min(event_start, day_end - timedelta(minutes=5))
    if event_start <= now + timedelta(minutes=15):
        pytest.skip("Test runs across the NYC logical-day boundary; rerun.")

    prep_at = max(event_start - timedelta(minutes=60), now + timedelta(minutes=5))
    leave_at = max(event_start - timedelta(minutes=30), now + timedelta(minutes=10))

    event = Event(
        id=event_id,
        calendar_id="cal-1",
        calendar_name="Job",
        title=title,
        start=event_start,
        end=event_start + timedelta(hours=1),
    )
    plan = _Plan(event=event, leave_at=leave_at, prep_at=prep_at)
    store.upsert_plan(plan)
    return cfg, store, plan


class TestSnoozeCommand:
    """`commutecompass snooze SELECTOR --minutes N | --skip` operates on prep pings."""

    def test_snooze_shifts_prep_ping_forward(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from datetime import timedelta

        from commutecompass.models import PingEntry
        from commutecompass.timeutil import now_nyc

        cfg, store, plan = _seed_today_plan(tmp_path)
        # Schedule a real pending prep ping at plan.prep_at.
        assert plan.prep_at is not None
        store.schedule_ping(
            PingEntry(
                id="ping-1",
                event_id="evt-abc",
                kind="prep",
                fire_at=plan.prep_at,
                fired=False,
                message="prep!",
                send_attempts=2,
            )
        )

        original_fire = plan.prep_at

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["snooze", "evt-abc", "--minutes", "20"])

        assert result.exit_code == 0, result.output
        pending = store.pending_pings(now_nyc() + timedelta(hours=24))
        prep = [p for p in pending if p.event_id == "evt-abc" and p.kind == "prep"]
        assert len(prep) == 1
        # The new fire_at is ~20 minutes after the original (allowing ms drift).
        delta = (prep[0].fire_at - original_fire).total_seconds() / 60
        assert 19.5 < delta < 20.5
        assert prep[0].id != "ping-1"
        assert prep[0].send_attempts == 0  # Snooze starts a new scheduled generation.
        assert not store.release_ping("ping-1")
        with store._connect() as conn:
            history = conn.execute(
                "SELECT fired, fire_at, fired_at, send_attempts, message FROM pings WHERE id = ?",
                ("ping-1",),
            ).fetchone()
        assert history == (1, original_fire.isoformat(), None, 2, "prep!")

    def test_snooze_skip_marks_ping_fired(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from datetime import timedelta

        from commutecompass.models import PingEntry
        from commutecompass.timeutil import now_nyc

        cfg, store, plan = _seed_today_plan(tmp_path)
        assert plan.prep_at is not None
        store.schedule_ping(
            PingEntry(
                id="ping-skip",
                event_id="evt-abc",
                kind="prep",
                fire_at=plan.prep_at,
                fired=False,
                message="prep!",
            )
        )

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["snooze", "evt-abc", "--skip"])

        assert result.exit_code == 0, result.output
        pending = store.pending_pings(now_nyc() + timedelta(hours=24))
        assert not any(p.event_id == "evt-abc" and p.kind == "prep" for p in pending)

    def test_snooze_requires_one_of_minutes_or_skip(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_USAGE

        cfg, _, _ = _seed_today_plan(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["snooze", "evt-abc"])
        assert result.exit_code == EXIT_USAGE

    def test_snooze_with_no_pending_ping_exits_not_found(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_NOT_FOUND

        # Seed a plan but no ping at all.
        cfg, _, _ = _seed_today_plan(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["snooze", "evt-abc", "--minutes", "10"])
        assert result.exit_code == EXIT_NOT_FOUND


class TestMuteCommand:
    """`mute SELECTOR` and `mute --today` suppress upcoming pings."""

    def test_mute_event_sets_mute_and_cancels_pings(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.models import PingEntry

        cfg, store, plan = _seed_today_plan(tmp_path)
        assert plan.prep_at is not None
        store.schedule_ping(
            PingEntry(
                id="p-1", event_id="evt-abc", kind="prep",
                fire_at=plan.prep_at, fired=False, message="prep",
            )
        )

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["mute", "evt-abc"])

        assert result.exit_code == 0, result.output
        assert store.is_muted("evt-abc") is True
        from datetime import timedelta

        from commutecompass.timeutil import now_nyc
        pending = store.pending_pings(now_nyc() + timedelta(hours=24))
        assert not any(p.event_id == "evt-abc" for p in pending)

    def test_mute_today_mutes_all_plans(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg, store, _ = _seed_today_plan(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["mute", "--today"])
        assert result.exit_code == 0, result.output
        assert store.is_muted("evt-abc") is True

    def test_mute_requires_selector_or_today_flag(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_USAGE

        cfg, _, _ = _seed_today_plan(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["mute"])
        assert result.exit_code == EXIT_USAGE


class TestUnmuteCommand:
    def test_unmute_lifts_mute(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg, store, _ = _seed_today_plan(tmp_path)
        store.mute_event("evt-abc")

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["unmute", "evt-abc"])

        assert result.exit_code == 0, result.output
        assert store.is_muted("evt-abc") is False


class TestUndoCommand:
    """`undo` restores prev_prep_at recorded in the adjust_log."""

    def test_undo_reverts_last_adjust(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg, store, plan = _seed_today_plan(tmp_path)
        assert plan.prep_at is not None
        original_prep = plan.prep_at

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            r1 = runner.invoke(cli, ["adjust", "evt-abc", "--add-prep", "30"])
            assert r1.exit_code == 0, r1.output

            after_adjust = store.get_plan("evt-abc")
            assert after_adjust is not None and after_adjust.prep_at is not None
            assert after_adjust.prep_at != original_prep

            r2 = runner.invoke(cli, ["undo", "evt-abc"])
            assert r2.exit_code == 0, r2.output

        restored = store.get_plan("evt-abc")
        assert restored is not None and restored.prep_at is not None
        # ISO round-trip preserves the value exactly (modulo microseconds).
        assert abs((restored.prep_at - original_prep).total_seconds()) < 1

    def test_undo_with_no_history_exits_not_found(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_NOT_FOUND

        cfg, _, _ = _seed_today_plan(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["undo", "evt-abc"])
        assert result.exit_code == EXIT_NOT_FOUND

    def test_undo_two_steps_walks_back_history(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        """Single-step undo + repeat: each call removes one row from history."""
        cfg, store, plan = _seed_today_plan(tmp_path)
        assert plan.prep_at is not None
        original_prep = plan.prep_at

        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            runner.invoke(cli, ["adjust", "evt-abc", "--add-prep", "10"])
            after_first = store.get_plan("evt-abc")
            assert after_first is not None and after_first.prep_at is not None
            first_prep = after_first.prep_at

            runner.invoke(cli, ["adjust", "evt-abc", "--add-prep", "20"])

            # First undo should restore to first_prep, not to original.
            runner.invoke(cli, ["undo"])
            after_undo1 = store.get_plan("evt-abc")
            assert after_undo1 is not None and after_undo1.prep_at is not None
            assert abs((after_undo1.prep_at - first_prep).total_seconds()) < 1

            # Second undo should restore to original.
            runner.invoke(cli, ["undo"])
            after_undo2 = store.get_plan("evt-abc")
            assert after_undo2 is not None and after_undo2.prep_at is not None
            assert abs((after_undo2.prep_at - original_prep).total_seconds()) < 1


class TestMtaAlertsCommand:
    """`mta-alerts` filters fresh alerts against today's planned routes."""

    def test_mta_alerts_no_plans_message(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = _fake_config(tmp_path)
        Store(cfg.paths.db_path).init_schema()
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["mta-alerts"])
        assert result.exit_code == 0
        assert "nothing to filter" in result.output.lower() or "no planned" in result.output.lower()

    def test_mta_alerts_renders_affecting_alerts(
        self, runner: CliRunner, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from datetime import timedelta

        from commutecompass.models import Alert, Event, Route, TransitLeg
        from commutecompass.models import Plan as _Plan

        now = datetime(2026, 5, 12, 12, tzinfo=NYC_TZ)
        monkeypatch.setattr("commutecompass.timeutil.now_nyc", lambda: now)
        cfg = _fake_config(tmp_path)
        store = Store(cfg.paths.db_path)
        store.init_schema()
        depart = now + timedelta(minutes=30)
        arrive = depart + timedelta(minutes=20)
        leg = TransitLeg(
            mode="TRANSIT", system="MTA Subway", line="A",
            depart_at=depart, arrive_at=arrive, duration_seconds=1200,
            summary="A from X to Y",
        )
        route = Route(
            legs=[leg], depart_at=depart, arrive_at=arrive,
            total_duration_seconds=1200, transfers=0,
        )
        event = Event(
            id="evt-mta",
            calendar_id="cal", calendar_name="Cal", title="Show",
            start=arrive + timedelta(minutes=10), end=arrive + timedelta(hours=2),
        )
        store.upsert_plan(
            _Plan(event=event, route=route, leave_at=depart, prep_at=depart - timedelta(minutes=20))
        )

        alert = Alert(
            id="alert-A-1",
            header="A train delays",
            description="Signal problem on the A.",
            affected_routes={"A"},
            affected_systems={"MTA Subway"},
            active_periods=[(depart - timedelta(hours=1), depart + timedelta(hours=2))],
            severity="WARNING",
        )

        with mock.patch("commutecompass.config.load_config", return_value=cfg), \
            mock.patch("commutecompass.mta.fetch_alerts", return_value=[alert]):
            result = runner.invoke(cli, ["mta-alerts"])

        assert result.exit_code == 0, result.output
        assert "A train delays" in result.output
        assert "Active service alerts" in result.output


# ─────────── config unset / reset ─────────────────────────────────────────────


class TestConfigUnset:
    def _toml_with_quiet_hours(self, tmp_path: Path) -> Path:
        p = tmp_path / "config.toml"
        p.write_text(
            """\
[scheduling]
quiet_hours_start = "22:00"
quiet_hours_end = "07:00"
"""
        )
        return p

    def test_unset_removes_key_from_toml(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        p = self._toml_with_quiet_hours(tmp_path)
        result = runner.invoke(
            cli, ["--config", str(p), "config", "unset", "scheduling.quiet_hours_start"]
        )
        assert result.exit_code == 0, result.output
        body = p.read_text()
        assert "quiet_hours_start" not in body
        assert "quiet_hours_end" in body  # other key untouched

    def test_unset_unknown_key_rejected(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_USAGE

        p = self._toml_with_quiet_hours(tmp_path)
        result = runner.invoke(
            cli, ["--config", str(p), "config", "unset", "secret.thing"]
        )
        assert result.exit_code == EXIT_USAGE

    def test_unset_idempotent_when_already_absent(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        p = tmp_path / "config.toml"
        p.write_text("[scheduling]\n")  # no key present
        result = runner.invoke(
            cli, ["--config", str(p), "config", "unset", "scheduling.quiet_hours_start"]
        )
        assert result.exit_code == 0
        assert "already unset" in result.output.lower() or "default" in result.output.lower()


class TestConfigReset:
    def _toml_with_overrides(self, tmp_path: Path) -> Path:
        p = tmp_path / "config.toml"
        p.write_text(
            """\
[prep]
prep_minutes = 30

[scheduling]
quiet_hours_start = "22:00"
quiet_hours_end = "07:00"
"""
        )
        return p

    def test_reset_without_yes_lists_overrides_and_refuses(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_USAGE

        p = self._toml_with_overrides(tmp_path)
        result = runner.invoke(cli, ["--config", str(p), "config", "reset"])
        assert result.exit_code == EXIT_USAGE
        assert "prep.prep_minutes" in result.output
        # File unchanged.
        body = p.read_text()
        assert "prep_minutes = 30" in body

    def test_reset_with_yes_removes_all_allowlisted_overrides(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        p = self._toml_with_overrides(tmp_path)
        result = runner.invoke(
            cli, ["--config", str(p), "config", "reset", "--yes"]
        )
        assert result.exit_code == 0, result.output
        body = p.read_text()
        # All three allowlisted overrides should be gone.
        assert "prep_minutes" not in body
        assert "quiet_hours_start" not in body
        assert "quiet_hours_end" not in body


# ─────────── plan --from ──────────────────────────────────────────────────────


class TestPlanFromOption:
    """`plan SELECTOR --from <address>` is a preview that never saves."""

    def test_plan_help_lists_from_option(self, runner: CliRunner) -> None:
        result = runner.invoke(cli, ["plan", "--help"])
        assert result.exit_code == 0
        assert "--from" in result.output
        assert "preview" in result.output.lower()

    def test_plan_here_and_from_are_mutually_exclusive(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.cli import EXIT_USAGE

        cfg, _, _ = _seed_today_plan(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(
                cli, ["plan", "evt-abc", "--here", "--from", "X"]
            )
        assert result.exit_code == EXIT_USAGE
        assert "mutually exclusive" in result.output.lower()


class TestAlarmCLI:
    def _config(self, tmp_path: Path) -> Config:
        cfg = _fake_config(tmp_path)
        cfg.alarm.enabled = True
        cfg.home_assistant.enabled = True
        cfg.home_assistant.base_url = "http://ha.local"
        cfg.home_assistant_token = "ha-tok"
        return cfg

    def test_nap_minutes(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.ha_client.call_service", return_value=True
        ) as cs:
            result = runner.invoke(cli, ["alarm", "nap", "30"])
        assert result.exit_code == 0, result.output
        assert cs.call_args.args == ("http://ha.local", "ha-tok", "script", "commute_nap", {"minutes": 30})
        assert "caps" in result.output

    def test_nap_until(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        now = datetime(2026, 10, 15, 14, 0, tzinfo=NYC_TZ)
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.timeutil.now_nyc", return_value=now
        ), mock.patch("commutecompass.ha_client.call_service", return_value=True) as cs:
            result = runner.invoke(cli, ["alarm", "nap", "--until", "14:45"])
        assert result.exit_code == 0, result.output
        assert cs.call_args.args[-1] == {"minutes": 45}

    @pytest.mark.parametrize("args", [[], ["0"], ["--until", "bad"], ["20", "--until", "15:00"]])
    def test_nap_bad_arguments(self, runner: CliRunner, args: list[str], tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            result = runner.invoke(cli, ["alarm", "nap", *args])
        assert result.exit_code in (2, 64)

    def test_skip(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.ha_client.call_service", return_value=True
        ) as cs:
            result = runner.invoke(cli, ["alarm", "skip"])
        assert result.exit_code == 0
        assert cs.call_args.args[-3:] == ("script", "commute_alarm_skip", {})

    @pytest.mark.parametrize("cmd,service", [("on", "turn_on"), ("off", "turn_off")])
    def test_master_switch(self, runner: CliRunner, tmp_path: Path, cmd: str, service: str) -> None:
        cfg = self._config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.ha_client.call_service", return_value=True
        ) as cs:
            result = runner.invoke(cli, ["alarm", cmd])
        assert result.exit_code == 0
        assert cs.call_args.args[-3:] == ("input_boolean", service, {"entity_id": cfg.alarm.enabled_entity})

    def test_status_json(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        states = {
            cfg.alarm.enabled_entity: {"state": "on"},
            cfg.alarm.next_alarm_entity: {
                "state": "2026-10-15T15:00:00-04:00", "attributes": {"kind": "nap", "event": "Class"}
            },
            cfg.alarm.state_entity: {"state": "idle"},
            cfg.alarm.heartbeat_entity: {"state": "2026-10-15 14:00:00"},
        }
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.alarm_daemon.fetch_states", return_value=states
        ):
            result = runner.invoke(cli, ["alarm", "status", "--json"])
        assert result.exit_code == 0, result.output
        data = json.loads(result.output)
        assert data["enabled"] and data["kind"] == "nap"
        assert data["daemon_state"] == "idle"
        assert data["next_alarm"] == "2026-10-15T15:00:00-04:00"

    def test_ha_failure_is_transient(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = self._config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.ha_client.call_service", return_value=False
        ):
            assert runner.invoke(cli, ["alarm", "nap", "30"]).exit_code == 75
        from commutecompass.alarm_daemon import HAUnavailable
        with mock.patch("commutecompass.config.load_config", return_value=cfg), mock.patch(
            "commutecompass.alarm_daemon.fetch_states", side_effect=HAUnavailable("down")
        ):
            assert runner.invoke(cli, ["alarm", "status"]).exit_code == 75

    def test_missing_ha_is_config_error(self, runner: CliRunner, tmp_path: Path) -> None:
        cfg = _fake_config(tmp_path)
        with mock.patch("commutecompass.config.load_config", return_value=cfg):
            assert runner.invoke(cli, ["alarm", "skip"]).exit_code == 78


# ─────────── gtfs-refresh ─────────────────────────────────────────────────────


class TestGtfsRefresh:
    @pytest.mark.parametrize("explicit", [False, True])
    def test_config_collision_preserves_state_db(
        self, runner: CliRunner, minimal_toml: Path, required_env: dict[str, str],
        tmp_path: Path, explicit: bool,
    ) -> None:
        from commutecompass.cli import EXIT_CONFIG

        state_db = tmp_path / "gtfs.db"
        state_db.write_bytes(b"original plans database")
        text = minimal_toml.read_text().replace(
            'db_path = "/var/lib/commutecompass/state.db"', f'db_path = "{state_db}"'
        )
        if explicit:
            text = text.replace("[paths]\n", f'[paths]\ngtfs_db_path = "{state_db}"\n')
        minimal_toml.write_text(text)
        before = set(tmp_path.iterdir())
        with (
            mock.patch.dict("os.environ", required_env),
            mock.patch("commutecompass.gtfs_index.refresh") as refresh,
            mock.patch("commutecompass.cli._run_with_job_lock") as lock,
        ):
            result = runner.invoke(cli, ["--config", str(minimal_toml), "gtfs-refresh"])
        assert result.exit_code == EXIT_CONFIG, result.output
        assert "paths: invalid value" in result.output
        refresh.assert_not_called()
        lock.assert_not_called()
        assert state_db.read_bytes() == b"original plans database"
        assert set(tmp_path.iterdir()) == before

    @pytest.mark.parametrize("mutation", ["config", "symlink", "hardlink"])
    def test_entry_guard_rechecks_mutated_paths(
        self, runner: CliRunner, tmp_path: Path, mutation: str
    ) -> None:
        from commutecompass.cli import EXIT_CONFIG

        cfg = _fake_config(tmp_path)
        state_db = Path(cfg.paths.db_path)
        state_db.write_bytes(b"original plans database")
        gtfs_db = Path(cfg.paths.gtfs_db_path)
        if mutation == "config":
            cfg.paths.gtfs_db_path = str(state_db)
        elif mutation == "symlink":
            gtfs_db.symlink_to(state_db)
        else:
            gtfs_db.hardlink_to(state_db)
        before = set(tmp_path.iterdir())
        with (
            mock.patch("commutecompass.config.load_config", return_value=cfg),
            mock.patch("commutecompass.gtfs_index.refresh") as refresh,
            mock.patch("commutecompass.gtfs_allowlist.load_allowlist") as allowlist,
            mock.patch("commutecompass.cli._run_with_job_lock") as lock,
        ):
            result = runner.invoke(cli, ["gtfs-refresh"])
        assert result.exit_code == EXIT_CONFIG, result.output
        assert "gtfs_db_path must be separate" in result.output
        refresh.assert_not_called()
        allowlist.assert_not_called()
        lock.assert_not_called()
        assert state_db.read_bytes() == b"original plans database"
        assert set(tmp_path.iterdir()) == before

    def _stats(self) -> Any:
        from datetime import date as date_cls

        from commutecompass.gtfs_index import ImportStats

        return ImportStats(
            feed_kind="regular",
            feed_version="v1",
            feed_sha256="0" * 64,
            coverage_start=date_cls(2026, 11, 1),
            coverage_end=date_cls(2027, 5, 15),
            imported_at=datetime(2026, 11, 1, 8, 30, tzinfo=UTC),
            trips=10,
            stop_times=200,
            rejected_trips=0,
        )

    def test_success_writes_default_gtfs_db_next_to_state_db(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        cfg = _fake_config(tmp_path)
        with (
            mock.patch("commutecompass.config.load_config", return_value=cfg),
            mock.patch("commutecompass.gtfs_index.refresh", return_value=self._stats()) as m,
        ):
            result = runner.invoke(cli, ["gtfs-refresh"])
        assert result.exit_code == 0, result.output
        assert m.call_args.args[0] == tmp_path / "gtfs.db"
        assert "regular feed v1" in result.output
        assert "2026-11-01..2027-05-15" in result.output

    @pytest.mark.parametrize(("config_error", "code"), [(False, 75), (True, 78)])
    def test_failure_exit_codes(
        self, runner: CliRunner, tmp_path: Path, config_error: bool, code: int
    ) -> None:
        from commutecompass.gtfs_index import GtfsRefreshError

        cfg = _fake_config(tmp_path)
        err = GtfsRefreshError("both feeds failed", config_error=config_error)
        with (
            mock.patch("commutecompass.config.load_config", return_value=cfg),
            mock.patch("commutecompass.gtfs_index.refresh", side_effect=err),
        ):
            result = runner.invoke(cli, ["gtfs-refresh"])
        assert result.exit_code == code
        assert "both feeds failed" in result.output

    def test_invalid_vendored_allowlist_is_config_error(
        self, runner: CliRunner, tmp_path: Path
    ) -> None:
        from commutecompass.gtfs_allowlist import AllowlistError

        cfg = _fake_config(tmp_path)
        with (
            mock.patch("commutecompass.config.load_config", return_value=cfg),
            mock.patch(
                "commutecompass.gtfs_allowlist.load_allowlist",
                side_effect=AllowlistError("bad"),
            ),
            mock.patch("commutecompass.gtfs_index.refresh") as m,
        ):
            result = runner.invoke(cli, ["gtfs-refresh"])
        assert result.exit_code == 78
        m.assert_not_called()

    def test_skill_script_exists(self) -> None:
        root = Path(__file__).resolve().parents[1] / "skills" / "commutecompass"
        script = root / "scripts" / "gtfs-refresh.sh"
        assert script.is_file()
        assert "commutecompass-skill gtfs-refresh" in script.read_text()
        assert "scripts/gtfs-refresh.sh" in (root / "SKILL.md").read_text()
