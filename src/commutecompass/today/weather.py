"""Deterministic optional Today v1 weather advice, independent of planning."""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

_HOUR = timedelta(hours=1)
_FORECAST_TTL = timedelta(minutes=30)
_MAX_HOURLY_VALUES = 96  # one past day and three forecast days, in UTC
_MAX_WINDOWS = 8


def _integer(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid weather integer")
    return value


@dataclass(frozen=True, slots=True)
class WeatherPolicy:
    raincoat_probability_pct: int = 50
    layers_below_f: int = 55

    def __post_init__(self) -> None:
        _integer(self.raincoat_probability_pct, 0, 100)
        _integer(self.layers_below_f, -150, 180)


def parse_weather_policy(table: object) -> WeatherPolicy | None:
    """Parse only the optional weather table; the caller owns fail-local handling."""
    if table is None:
        return None
    if not isinstance(table, dict) or set(table) - {
        "enabled", "raincoat_probability_pct", "layers_below_f",
    }:
        raise ValueError("invalid Today weather advice table")
    enabled = table.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("invalid Today weather advice opt-in")
    policy = WeatherPolicy(
        raincoat_probability_pct=table.get("raincoat_probability_pct", 50),
        layers_below_f=table.get("layers_below_f", 55),
    )
    return policy if enabled else None


@dataclass(frozen=True, slots=True)
class ForecastHour:
    start_at: datetime
    precipitation_probability_pct: int
    apparent_temperature_f: int

    def __post_init__(self) -> None:
        if self.start_at.utcoffset() != timedelta(0) or any((
            self.start_at.minute, self.start_at.second, self.start_at.microsecond,
        )):
            raise ValueError("invalid forecast hour start")
        _integer(self.precipitation_probability_pct, 0, 100)
        _integer(self.apparent_temperature_f, -150, 180)


@dataclass(frozen=True, slots=True)
class Forecast:
    observed_at: datetime
    hours: tuple[ForecastHour, ...]

    def __post_init__(self) -> None:
        if self.observed_at.utcoffset() != timedelta(0):
            raise ValueError("weather observation must be UTC")
        if type(self.hours) is not tuple or not 1 <= len(self.hours) < _MAX_HOURLY_VALUES or any(
            earlier.start_at >= later.start_at for earlier, later in zip(self.hours, self.hours[1:])
        ):
            raise ValueError("invalid forecast sequence")

    @property
    def expires_at(self) -> datetime:
        return self.observed_at + _FORECAST_TTL

    def summarize(self, start: datetime, end: datetime) -> tuple[int, int] | None:
        """Return max probability and min feels-like for a fully covered [start, end)."""
        if start >= end:
            return None
        cursor = start
        max_probability, min_temperature = 0, 180
        for hour in self.hours:
            hour_end = hour.start_at + _HOUR
            if hour_end <= cursor:
                continue
            if hour.start_at > cursor:
                break
            max_probability = max(max_probability, hour.precipitation_probability_pct)
            min_temperature = min(min_temperature, hour.apparent_temperature_f)
            if hour_end >= end:
                return max_probability, min_temperature
            cursor = hour_end
        return None


def _round_temperature(value: object) -> int | None:
    if value is None:
        return None
    if (type(value) is not int and type(value) is not float) or not -150 <= value <= 180:
        raise ValueError("invalid apparent temperature")
    # Use the same whole-degree value for advice and display; ties away from zero.
    return int(value + 0.5) if value >= 0 else int(value - 0.5)


def parse_forecast(payload: object, observed_at: datetime) -> Forecast:
    """Validate an Open-Meteo UTC/Fahrenheit response and form usable hourly buckets."""
    if observed_at.utcoffset() != timedelta(0):
        raise ValueError("weather observation must be UTC")
    if not isinstance(payload, dict) or (
        type(payload.get("utc_offset_seconds")) is not int or payload["utc_offset_seconds"] != 0
    ):
        raise ValueError("invalid forecast time zone")
    units = payload.get("hourly_units")
    if not isinstance(units, dict) or any(units.get(key) != unit for key, unit in (
        ("time", "unixtime"), ("apparent_temperature", "°F"), ("precipitation_probability", "%"),
    )):
        raise ValueError("invalid forecast units")
    hourly = payload.get("hourly")
    if not isinstance(hourly, dict):
        raise TypeError("invalid hourly forecast")
    times = hourly.get("time")
    probabilities = hourly.get("precipitation_probability")
    temperatures = hourly.get("apparent_temperature")
    if (
        not isinstance(times, list) or not isinstance(probabilities, list)
        or not isinstance(temperatures, list)
        or not 2 <= len(times) == len(probabilities) == len(temperatures) <= _MAX_HOURLY_VALUES
    ):
        raise ValueError("invalid hourly forecast series")
    hours: list[ForecastHour] = []
    previous_timestamp: int | None = None
    previous_temperature: int | None = None
    for timestamp, raw_probability, raw_temperature in zip(times, probabilities, temperatures):
        if (
            type(timestamp) is not int or timestamp % 3600 != 0
            or (previous_timestamp is not None and timestamp <= previous_timestamp)
        ):
            raise ValueError("invalid forecast hour")
        instant = datetime.fromtimestamp(timestamp, UTC)
        probability = None if raw_probability is None else _integer(raw_probability, 0, 100)
        temperature = _round_temperature(raw_temperature)
        # Open-Meteo reports precipitation for the PRECEDING hour. Its apparent
        # temperature is instantaneous; use the sample at the bucket's start
        # as the hourly proxy. Do not interpolate or bridge missing hours.
        if (
            previous_timestamp is not None and timestamp - previous_timestamp == 3600
            and probability is not None and previous_temperature is not None
        ):
            hours.append(ForecastHour(instant - _HOUR, probability, previous_temperature))
        previous_timestamp, previous_temperature = timestamp, temperature
    if not hours:
        raise ValueError("forecast has no complete hours")
    return Forecast(observed_at, tuple(hours))


def _utc_string(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def weather_document(
    now: datetime, timeline: object, policy: WeatherPolicy, forecast: Forecast,
) -> dict[str, object] | None:
    """Project advice from a validated base; consumers apply read-time freshness."""
    if not forecast.observed_at <= now < forecast.expires_at or not isinstance(timeline, dict):
        return None
    if timeline["availability"] not in ("available", "partial"):
        return None
    if now >= datetime.fromisoformat(timeline["expires_at"]):
        return None
    windows: list[tuple[datetime, str, dict[str, object]]] = []
    for commitment in timeline["commitments"]:
        if commitment["mode"] != "in_person" or commitment["timing"] != "known":
            continue
        start_at, end_at = commitment["leave_at"], commitment["start_at"]
        start, end = datetime.fromisoformat(start_at), datetime.fromisoformat(end_at)
        if end <= now:
            continue
        summary = forecast.summarize(start, end)
        if summary is None:
            continue
        probability, temperature = summary
        advice: list[str] = []
        if probability >= policy.raincoat_probability_pct:
            advice.append("raincoat")
        if temperature < policy.layers_below_f:
            advice.append("layers")
        commitment_id = commitment["id"]
        windows.append((start, commitment_id, {
            "commitment_id": commitment_id, "kind": "outbound", "start_at": start_at,
            "end_at": end_at, "max_precipitation_probability_pct": probability,
            "min_apparent_temperature_f": temperature, "advice": advice,
        }))
    if not windows:
        return None
    windows.sort(key=lambda window: (window[0], window[1]))
    return {
        "version": 1, "source": "open_meteo", "location_scope": "nyc",
        "observed_at": _utc_string(forecast.observed_at),
        "expires_at": _utc_string(forecast.expires_at),
        "windows": [window[2] for window in windows[:_MAX_WINDOWS]],
    }
