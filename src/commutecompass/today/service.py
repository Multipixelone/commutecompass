"""Opt-in Today service with separate calendar/alarm and public weather workers."""

import argparse
import grp
import os
import pickle
import signal
import subprocess
import sys
import tomllib
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryFile
from threading import Event
from time import monotonic
from typing import BinaryIO
from urllib.parse import quote

import httpx

from commutecompass.config import Config, load_config
from commutecompass.venues import VenueRegistry

from .calendar import observe_calendar
from .evidence import AlarmEvidence
from .ha import observe_alarm
from .http import TodayServer
from .planning import observe_planning, observe_timing
from .projection import SourceObservation, waking_day
from .schema import document_validator
from .sleep import DEFAULT_SLEEP_GOAL_MINUTES, validate_sleep_goal_minutes
from .snapshot import SnapshotStore
from .upstream import calendar_token, request_json
from .weather import WeatherPolicy, parse_weather_policy
from .weather_fetch import WeatherRefresh, write_weather_response

ZONE = "America/New_York"
COLLECT_TIMEOUT = 25.0
REFRESH_INTERVAL = 30.0
MAX_SOURCES = 32
_MAX_RESULT = 2_000_000


@dataclass(frozen=True, slots=True)
class Collection:
    sources: tuple[SourceObservation, ...]
    alarm: AlarmEvidence


def _clock() -> datetime:
    return datetime.now(UTC)


def _collect_alarm(client: httpx.Client, config: Config) -> AlarmEvidence:
    if not (config.alarm.enabled and config.home_assistant.enabled and config.home_assistant_token):
        return AlarmEvidence()
    observed = _clock()
    try:
        raw = request_json(client, "GET", config.home_assistant.base_url.rstrip("/") + "/api/states",
                           headers={"Authorization": f"Bearer {config.home_assistant_token}"})
        return observe_alarm(raw, config.alarm, _clock(), read_started_at=observed)
    except Exception:  # noqa: BLE001 - failure of this independent source is not timeline failure
        return AlarmEvidence()


def collect(config: Config, leads: dict[str, timedelta]) -> Collection:
    """Read current sources once, without initializing or mutating them."""
    calendars = [cal for cal in config.calendars if cal.enabled]
    ids = [cal.id for cal in calendars]
    if len(ids) > MAX_SOURCES or len(ids) != len(set(ids)) or not set(leads) <= set(ids):
        raise ValueError("invalid Today source configuration")
    day = waking_day(_clock(), ZONE)
    records: list[SourceObservation] = []
    with httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client:
        alarm = _collect_alarm(client, config)
        try:
            access = calendar_token(client, Path(config.paths.oauth_token_path)) if calendars else ""
        except Exception:  # noqa: BLE001 - failed authorization cannot attest an empty calendar
            access = ""
        try:
            venues = VenueRegistry.load(Path(config.paths.venues_file)) if access else None
        except Exception:  # noqa: BLE001 - calendar evidence can survive missing planning configuration
            venues = None
        if not access:
            records.extend(SourceObservation(cal.id, None, None) for cal in calendars)
        else:
            with observe_planning(Path(config.paths.db_path), _clock) as planning:
                for calendar in calendars:
                    calendar_id = quote(calendar.id, safe="")
                    url = f"https://www.googleapis.com/calendar/v3/calendars/{calendar_id}/events"

                    def page(
                        start: datetime, end: datetime, token: str | None, *, url: str = url,
                    ) -> object:
                        params: dict[str, str] = {
                            "timeMin": start.isoformat(), "timeMax": end.isoformat(),
                            "singleEvents": "true", "orderBy": "startTime", "showDeleted": "false",
                            "maxResults": "100",
                        }
                        if token is not None:
                            params["pageToken"] = token
                        return request_json(client, "GET", url, params=params,
                                            headers={"Authorization": f"Bearer {access}"})

                    records.append(observe_calendar(
                        calendar, day, leads.get(calendar.id), fetch_page=page, clock=_clock,
                        plan=lambda event: observe_timing(event, config, venues, _clock,
                                                          planning=planning)
                        if venues is not None and planning is not None else None,
                    ))
                if planning is not None and not planning.still_current():
                    # A later calendar fetch may have raced an update to an
                    # earlier occurrence. Keep calendar facts, not old timings.
                    records = [replace(
                        source, covered_day=None, commitments=tuple(
                            replace(
                                item, mode="unknown", prep_at=None, leave_at=None,
                                return_confirmed=False,
                            )
                            for item in source.commitments
                        ),
                    ) for source in records]
    if waking_day(_clock(), ZONE) != day:
        # A new day needs a different query window; don't relabel previous reads.
        return Collection(tuple(SourceObservation(cal.id, None, None) for cal in calendars), alarm)
    return Collection(tuple(records), alarm)


class _EvidenceReader(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> object:
        # The anonymous file is child-only; also refuse arbitrary references.
        if module in {"__main__", "commutecompass.today.service"} and name == "Collection":
            return Collection
        if (
            module == "datetime" and name in {"datetime", "timedelta", "timezone"}
            or module == "commutecompass.today.evidence" and name in {
                "AlarmEvidence", "DayAnchorObservation", "PlannedObservation", "PlaybackObservation",
                "WakeTargetObservation",
            }
            or module == "commutecompass.today.projection" and name in {
                "Commitment", "SourceObservation", "WakingDay",
            }
        ):
            return super().find_class(module, name)
        raise ValueError("invalid Today collector type")


def _read_worker_result(output: BinaryIO) -> Collection:
    if output.seek(0, 2) > _MAX_RESULT:
        raise ValueError("Today collector result exceeds limit")
    output.seek(0)
    result = _EvidenceReader(output).load()
    if not isinstance(result, Collection):
        raise TypeError("invalid Today collector result")
    return result


def _worker_command(*arguments: str) -> list[str]:
    launcher = os.environ.get("COMMUTECOMPASS_TODAY_EXECUTABLE")
    if launcher is not None:
        if not Path(launcher).is_absolute():
            raise ValueError("Today worker launcher must be absolute")
        return [launcher, *arguments]
    return [sys.executable, "-m", "commutecompass.today.service", *arguments]


def _refresh(args: argparse.Namespace, stopping: Event) -> Collection | None:
    deadline = monotonic() + COLLECT_TIMEOUT
    command = _worker_command("--worker", "--config", args.config)
    with TemporaryFile() as output, subprocess.Popen(
        command, stdout=output, stderr=subprocess.DEVNULL, start_new_session=True,
    ) as worker:
        try:
            while not stopping.is_set():
                remaining = deadline - monotonic()
                if remaining <= 0:
                    print("Today collector timed out", file=sys.stderr)
                    break
                try:
                    code = worker.wait(timeout=min(0.2, remaining))
                except subprocess.TimeoutExpired:
                    continue
                if code != 0:
                    if not stopping.is_set():
                        print("Today collector exited unsuccessfully", file=sys.stderr)
                    return None
                return _read_worker_result(output)
        finally:
            if worker.poll() is None:
                worker.kill()
    return None


def _parse_leads(path: Path) -> tuple[dict[str, timedelta], int]:
    leads, goal, _ = _read_today_settings(path, include_weather=False)
    return leads, goal


def _read_today_settings(
    path: Path, *, include_weather: bool = True,
) -> tuple[dict[str, timedelta], int, WeatherPolicy | None]:
    with path.open("rb") as stream:
        raw = tomllib.load(stream).get("today", {})
    if not isinstance(raw, dict) or set(raw) - {
        "max_prep_lead_seconds", "sleep_goal_minutes", "weather_advice",
    }:
        raise ValueError("invalid Today configuration")
    goal = validate_sleep_goal_minutes(raw.get("sleep_goal_minutes", DEFAULT_SLEEP_GOAL_MINUTES))
    settings = raw.get("max_prep_lead_seconds", {})
    if not isinstance(settings, dict):
        raise TypeError("invalid Today prep-lead table")
    result: dict[str, timedelta] = {}
    for calendar, seconds in settings.items():
        if not calendar or type(seconds) is not int or seconds < 0:
            raise ValueError("invalid Today prep-lead attestation")
        result[calendar] = timedelta(seconds=seconds)
    policy = None
    if include_weather:
        try:
            policy = parse_weather_policy(raw.get("weather_advice"))
        except ValueError:
            print("Today weather advice disabled: invalid settings", file=sys.stderr)
    return result, goal, policy


def _run(
    args: argparse.Namespace, config: Config, *, sleep_goal_minutes: int,
    weather_policy: WeatherPolicy | None = None,
) -> None:
    store = SnapshotStore(
        _clock, validate_document=document_validator(), sleep_goal_minutes=sleep_goal_minutes,
        weather_policy=weather_policy,
    )
    stopping = Event()

    def stop(signum: int, _frame: object) -> None:
        stopping.set()

    signal.signal(signal.SIGINT, stop)
    signal.signal(signal.SIGTERM, stop)
    reader_gid = grp.getgrnam(args.reader_group).gr_gid if args.reader_group else None
    missing = tuple(SourceObservation(cal.id, None, None) for cal in config.calendars if cal.enabled)
    weather = None
    with ExitStack() as resources:
        resources.enter_context(TodayServer(Path(args.socket_path), store, reader_gid=reader_gid))
        if weather_policy is not None and not stopping.is_set():
            try:
                weather = WeatherRefresh(_worker_command("--weather-worker"))
                weather.start()
            except Exception:  # noqa: BLE001 - independent optional worker startup
                print("Today weather refresh unavailable", file=sys.stderr)
                weather = None
            else:
                resources.callback(weather.close)
        while not stopping.is_set():
            try:
                result = _refresh(args, stopping)
                if stopping.is_set():
                    break
                if result is None:
                    # Reports coverage lost; never gives a fresh timestamp to prior evidence.
                    result = Collection(missing, AlarmEvidence())
                forecast, hourly = weather.forecasts() if weather is not None else (None, None)
                store.publish(
                    ZONE, result.sources, alarm=result.alarm,
                    weather_forecast=forecast, advice_forecast=hourly,
                )
            except Exception:  # noqa: BLE001 - preserve old expiry if a publication fails
                print("Today refresh unavailable", file=sys.stderr)
            stopping.wait(REFRESH_INTERVAL)


def main() -> int:
    parser = argparse.ArgumentParser(description="Serve read-only CommuteCompass Today v1")
    parser.add_argument("--config", default="/etc/commutecompass/config.toml")
    parser.add_argument("--socket-path", default="/run/commutecompass/today.sock")
    parser.add_argument("--reader-group")
    workers = parser.add_mutually_exclusive_group()
    workers.add_argument("--worker", action="store_true", help=argparse.SUPPRESS)
    workers.add_argument("--weather-worker", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args()
    try:
        if args.weather_worker:
            write_weather_response(sys.stdout.buffer)
            return 0
        path = Path(args.config)
        if args.worker:
            leads, sleep_goal_minutes = _parse_leads(path)
            weather_policy = None
        else:
            leads, sleep_goal_minutes, weather_policy = _read_today_settings(path)
        config = load_config(path)
        ids = [cal.id for cal in config.calendars if cal.enabled]
        if len(ids) > MAX_SOURCES or len(ids) != len(set(ids)) or not set(leads) <= set(ids):
            raise ValueError("invalid Today source configuration")
        if args.worker:
            payload = pickle.dumps(collect(config, leads))
            if len(payload) > _MAX_RESULT:
                raise ValueError("Today collector result exceeds limit")
            sys.stdout.buffer.write(payload)
        else:
            _run(args, config, sleep_goal_minutes=sleep_goal_minutes, weather_policy=weather_policy)
    except Exception:  # noqa: BLE001 - never log provider payloads, config values or secret paths
        print("Today service unavailable", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
