"""Upstream outages must not look like successful empty CLI results."""

from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from click.testing import CliRunner
from test_cli import _seed_today_plan
from test_jobs_tomorrow import (
    _route,
    _tomorrow_events,
    tomorrow_config,  # noqa: F401 - pytest fixture
)

from commutecompass.cli import cli
from commutecompass.config import Config
from commutecompass.models import Alert, Plan


@pytest.mark.parametrize("partial", [False, True], ids=["total", "partial"])
def test_mta_alerts_feed_outage(tmp_path: Path, partial: bool) -> None:
    route = _route()
    alert = Alert(
        id="subway-c", header="C train delays", description="Signal problem",
        affected_routes={"C"}, affected_systems={"MTA Subway"},
        active_periods=[(route.depart_at, route.arrive_at)], severity="WARNING",
    )
    failure = OSError("feed unavailable")
    feeds = [[alert], failure, []] if partial else failure
    # Keep fetch_alerts real: it absorbs individual feed errors.
    with (
        patch("commutecompass.timeutil.now_nyc", return_value=route.depart_at.replace(hour=12)),
        patch("commutecompass.mta.fetch_alerts.last_failed_systems", [], create=True),
        patch("commutecompass.mta._fetch_feed", side_effect=feeds),
    ):
        cfg, store, plan = _seed_today_plan(tmp_path)
        store.upsert_plan(plan.model_copy(update={"route": route}))
        with patch("commutecompass.config.load_config", return_value=cfg):
            result = CliRunner().invoke(cli, ["mta-alerts"])

    assert result.exit_code == 75, result.output
    assert "no active alerts" not in result.output.lower()
    if partial:
        assert alert.header in result.output
        assert "LIRR" in result.output
        assert "incomplete" in result.output.lower()


@pytest.mark.parametrize("failed", [True, False], ids=["failure", "empty"])
def test_tomorrow_calendar_result(tomorrow_config: Config, failed: bool) -> None:  # noqa: F811
    with (
        patch("commutecompass.config.load_config", return_value=tomorrow_config),
        patch("commutecompass.jobs.tomorrow.CalendarClient") as calendar,
        patch("commutecompass.jobs.tomorrow.push_tomorrow_alarm") as push,
    ):
        fetch = calendar.return_value.fetch_events
        fetch.return_value = []
        if failed:
            fetch.side_effect = OSError("calendar unavailable")
        result = CliRunner().invoke(cli, ["tomorrow"])

    assert result.exit_code == (75 if failed else 0), result.output
    fetch.assert_called()
    push.assert_not_called()


@pytest.mark.parametrize("case,expected", [
    ("push-failure", 75), ("invalid-config", 78), ("incomplete", 66), ("dry-run", 0),
])
def test_tomorrow_ha_push(tomorrow_config: Config, case: str, expected: int) -> None:  # noqa: F811
    event = _tomorrow_events()[0]
    prep = event.start - timedelta(hours=1)
    plan = Plan(event=event, prep_at=prep, leave_at=prep + timedelta(minutes=20))
    if case == "incomplete":
        plan = Plan(event=event, error="unresolved location")
    if case == "invalid-config":
        tomorrow_config.home_assistant_token = ""
    dry_run = case == "dry-run"
    tomorrow_config.alarm.enabled = dry_run  # Preview must skip both HA writers.
    with (
        patch("commutecompass.config.load_config", return_value=tomorrow_config),
        patch("commutecompass.jobs.tomorrow.CalendarClient") as calendar,
        patch("commutecompass.ha_client.fetch_zones", return_value={}),
        patch("commutecompass.jobs.tomorrow.plan_event", return_value=plan),
        patch("commutecompass.jobs.tomorrow.push_tomorrow_alarm", return_value=False) as push,
        patch("commutecompass.alarm.publish_safe") as publish,
    ):
        calendar.return_value.fetch_events.return_value = [event]
        result = CliRunner().invoke(cli, ["tomorrow", "--dry-run"] if dry_run else ["tomorrow"])

    assert result.exit_code == expected, result.output
    if case == "push-failure":
        push.assert_called_once()
    else:
        push.assert_not_called()
    if dry_run:
        assert prep.isoformat() in result.output
        publish.assert_not_called()
        assert not Path(tomorrow_config.paths.db_path).exists()


def test_tomorrow_alarm_publication_failure(tomorrow_config: Config) -> None:  # noqa: F811
    # Even an empty calendar needs the wake publisher's fallback, not a legacy push.
    tomorrow_config.alarm.enabled = True
    with (
        patch("commutecompass.config.load_config", return_value=tomorrow_config),
        patch("commutecompass.jobs.tomorrow.CalendarClient") as calendar,
        patch("commutecompass.jobs.tomorrow.push_tomorrow_alarm") as push,
        patch("commutecompass.alarm.publish", side_effect=OSError("HA offline")) as publish,
    ):
        calendar.return_value.fetch_events.return_value = []
        result = CliRunner().invoke(cli, ["tomorrow"])

    publish.assert_called_once()
    push.assert_not_called()
    assert result.exit_code == 75, result.output
