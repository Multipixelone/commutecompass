"""Independent bounded background refresh of a fixed, public NYC forecast."""

import subprocess
import sys
from collections.abc import Sequence
from datetime import UTC, datetime
from tempfile import TemporaryFile
from threading import Event, Lock, Thread
from time import monotonic
from typing import BinaryIO

import httpx

from .upstream import decode_json
from .weather import Forecast, parse_forecast

FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
REFRESH_SECONDS = 15 * 60
FETCH_TIMEOUT_SECONDS = 15.0
_MAX_PAYLOAD_BYTES = 32_768


def write_weather_response(output: BinaryIO) -> None:
    """Child entry point: send no configuration, private inputs or credentials."""
    params = {
        "latitude": "40.7128", "longitude": "-74.0060",  # public New York City point
        "hourly": "precipitation_probability,apparent_temperature,temperature_2m",
        "current": "temperature_2m,apparent_temperature,weather_code",
        "timezone": "GMT", "timeformat": "unixtime", "temperature_unit": "fahrenheit",
        "past_days": "1", "forecast_days": "3",
    }
    payload = bytearray()
    with (
        httpx.Client(timeout=3.0, trust_env=False, follow_redirects=False) as client,
        client.stream("GET", FORECAST_URL, params=params,
                      headers={"Accept-Encoding": "identity"}) as response,
    ):
        response.raise_for_status()
        if response.headers.get("content-encoding", "identity").lower() != "identity":
            raise ValueError("unexpected weather response encoding")
        for chunk in response.iter_bytes(chunk_size=4096):
            if len(payload) + len(chunk) > _MAX_PAYLOAD_BYTES:
                raise ValueError("weather response exceeds limit")
            payload.extend(chunk)
        observed_at = datetime.now(UTC)
    output.write(observed_at.isoformat().encode("ascii") + b"\n")
    output.write(payload)


def _read_weather_response(output: BinaryIO) -> Forecast:
    output.seek(0)
    timestamp = output.readline(64)
    if not timestamp.endswith(b"\n"):
        raise ValueError("invalid weather observation")
    observed_at = datetime.fromisoformat(timestamp[:-1].decode("ascii"))
    payload = output.read(_MAX_PAYLOAD_BYTES + 1)
    if len(payload) > _MAX_PAYLOAD_BYTES:
        raise ValueError("weather response exceeds limit")
    return parse_forecast(decode_json(payload), observed_at)


class WeatherRefresh:
    """Manage one killable fetch at a time; last-good access only copies a reference."""

    def __init__(self, command: Sequence[str]) -> None:
        self._command = tuple(command)
        self._stopping = Event()
        self._thread = Thread(target=self._run, name="today-weather", daemon=True)
        self._lock = Lock()
        self._latest: Forecast | None = None
        self._latest_hourly: Forecast | None = None

    def start(self) -> None:
        self._thread.start()

    def close(self) -> None:
        self._stopping.set()
        self._thread.join()

    def current(self) -> Forecast | None:
        with self._lock:
            return self._latest

    def forecasts(self) -> tuple[Forecast | None, Forecast | None]:
        """Read one acquisition for conditions and the newest good hourly series for advice."""
        with self._lock:
            return self._latest, self._latest_hourly

    def _run(self) -> None:
        while not self._stopping.is_set():
            started = monotonic()
            try:
                forecast = self._fetch(started + FETCH_TIMEOUT_SECONDS)
                if forecast is not None and not self._stopping.is_set():
                    with self._lock:
                        if self._latest is None or forecast.observed_at > self._latest.observed_at:
                            self._latest = forecast
                        if forecast.hours and (
                            self._latest_hourly is None
                            or forecast.observed_at > self._latest_hourly.observed_at
                        ):
                            self._latest_hourly = forecast
            except Exception:  # noqa: BLE001 - weather failures must never affect Today
                print("Today weather refresh unavailable", file=sys.stderr)
            self._stopping.wait(max(0, started + REFRESH_SECONDS - monotonic()))

    def _fetch(self, deadline: float) -> Forecast | None:
        # A child, unlike a thread making a blocking request, can be stopped even
        # during DNS resolution or a response that continuously trickles bytes.
        with TemporaryFile() as output, subprocess.Popen(
            self._command, stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.DEVNULL,
            start_new_session=True,
        ) as worker:
            try:
                while not self._stopping.is_set():
                    remaining = deadline - monotonic()
                    if remaining <= 0:
                        raise TimeoutError("weather refresh timed out")
                    try:
                        code = worker.wait(timeout=min(0.2, remaining))
                    except subprocess.TimeoutExpired:
                        continue
                    if code != 0 or monotonic() >= deadline:
                        raise ValueError("weather worker did not complete successfully")
                    return _read_weather_response(output)
            finally:
                if worker.poll() is None:
                    worker.kill()
        return None
