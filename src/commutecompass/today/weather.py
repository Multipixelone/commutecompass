"""Deterministic optional weather enrichment, independent of planning."""

import logging
import re
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from .evidence import TTL, as_utc
from .projection import Commitment, SourceObservation

_HOUR = timedelta(hours=1)
_FORECAST_TTL = timedelta(minutes=30)
_MAX_HOURLY_VALUES = 96  # one past day and three forecast days, in UTC
_MAX_WINDOWS = 8
_MAX_RETURN_SPAN = timedelta(hours=6)
_logger = logging.getLogger(__name__)
_OFFSET_TIME = re.compile(
    r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])",
)
_RETURN_KEYS = {"commitment_id", "commitment_start_at", "commitment_end_at", "start_at", "end_at"}
_WEATHER_CODES = frozenset({
    0, 1, 2, 3, 45, 48, 51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77,
    80, 81, 82, 85, 86, 95, 96, 99,
})


def _plan_instant(value: object) -> datetime:
    if isinstance(value, str):
        if not _OFFSET_TIME.fullmatch(value) or value.endswith("-00:00"):
            raise ValueError("return plan needs explicit-offset instants")
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise TypeError("return plan needs explicit-offset instants")
    return as_utc(value)


@dataclass(frozen=True, slots=True)
class ReturnPlan:
    commitment_id: str
    commitment_start_at: datetime
    commitment_end_at: datetime
    start_at: datetime
    end_at: datetime

    def __post_init__(self) -> None:
        if not isinstance(self.commitment_id, str) or not self.commitment_id.strip():
            raise ValueError("invalid return plan identity")
        for field in ("commitment_start_at", "commitment_end_at", "start_at", "end_at"):
            object.__setattr__(self, field, _plan_instant(getattr(self, field)))
        if (
            self.commitment_start_at >= self.commitment_end_at
            or not timedelta() <= self.start_at - self.commitment_end_at <= _MAX_RETURN_SPAN
            or not timedelta() < self.end_at - self.start_at <= _MAX_RETURN_SPAN
        ):
            raise ValueError("invalid return plan bounds")


def _parse_returns(raw: object) -> tuple[ReturnPlan, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list):
        _logger.warning("Today return plans omitted: invalid settings")
        return ()
    # Count even malformed rows with an identifiable ID. Do not guess which
    # version is intended if one occurrence is configured more than once.
    counts = Counter(
        row["commitment_id"] for row in raw if isinstance(row, dict)
        and isinstance(row.get("commitment_id"), str)
    )
    plans = []
    for row in raw:
        if (
            not isinstance(row, dict) or row.keys() != _RETURN_KEYS
            or not isinstance(row["commitment_id"], str) or counts[row["commitment_id"]] != 1
        ):
            continue
        try:
            plans.append(ReturnPlan(
                row["commitment_id"], _plan_instant(row["commitment_start_at"]),
                _plan_instant(row["commitment_end_at"]), _plan_instant(row["start_at"]),
                _plan_instant(row["end_at"]),
            ))
        except (TypeError, ValueError, OverflowError):
            continue
    if len(plans) != len(raw):
        _logger.warning("Some Today return plans omitted: invalid or duplicate settings")
    return tuple(plans)


def _integer(value: object, low: int, high: int) -> int:
    if type(value) is not int or not low <= value <= high:
        raise ValueError("invalid weather integer")
    return value


@dataclass(frozen=True, slots=True)
class WeatherPolicy:
    raincoat_probability_pct: int = 50
    layers_below_f: int = 55
    returns: tuple[ReturnPlan, ...] = ()

    def __post_init__(self) -> None:
        _integer(self.raincoat_probability_pct, 0, 100)
        _integer(self.layers_below_f, -150, 180)


def parse_weather_policy(table: object) -> WeatherPolicy | None:
    """Parse only the optional weather table; the caller owns fail-local handling."""
    if table is None:
        return None
    if not isinstance(table, dict) or set(table) - {
        "enabled", "raincoat_probability_pct", "layers_below_f", "returns",
    }:
        raise ValueError("invalid Today weather advice table")
    enabled = table.get("enabled", False)
    if type(enabled) is not bool:
        raise ValueError("invalid Today weather advice opt-in")
    policy = WeatherPolicy(
        raincoat_probability_pct=table.get("raincoat_probability_pct", 50),
        layers_below_f=table.get("layers_below_f", 55),
        returns=_parse_returns(table.get("returns")) if enabled else (),
    )
    return policy if enabled else None


@dataclass(frozen=True, slots=True)
class ForecastHour:
    start_at: datetime
    precipitation_probability_pct: int
    apparent_temperature_f: int
    temperature_f: int | None = None

    def __post_init__(self) -> None:
        if self.start_at.utcoffset() != timedelta(0) or any((
            self.start_at.minute, self.start_at.second, self.start_at.microsecond,
        )):
            raise ValueError("invalid forecast hour start")
        _integer(self.precipitation_probability_pct, 0, 100)
        _integer(self.apparent_temperature_f, -150, 180)
        if self.temperature_f is not None:
            _integer(self.temperature_f, -150, 180)


@dataclass(frozen=True, slots=True)
class CurrentConditions:
    time: datetime
    temperature_f: int
    apparent_temperature_f: int
    weather_code: int

    def __post_init__(self) -> None:
        if self.time.utcoffset() != timedelta(0) or (
            self.time.minute % 15 or self.time.second or self.time.microsecond
        ):
            raise ValueError("invalid current weather time")
        _integer(self.temperature_f, -150, 180)
        _integer(self.apparent_temperature_f, -150, 180)
        if type(self.weather_code) is not int or self.weather_code not in _WEATHER_CODES:
            raise ValueError("invalid weather code")


@dataclass(frozen=True, slots=True)
class Forecast:
    observed_at: datetime
    hours: tuple[ForecastHour, ...]
    current: CurrentConditions | None = None

    def __post_init__(self) -> None:
        if self.observed_at.utcoffset() != timedelta(0):
            raise ValueError("weather observation must be UTC")
        if (
            type(self.hours) is not tuple or len(self.hours) >= _MAX_HOURLY_VALUES
            or (not self.hours and self.current is None)
            or any(
                earlier.start_at >= later.start_at
                for earlier, later in zip(self.hours, self.hours[1:])
            )
            or (
                self.current is not None
                and not timedelta() <= self.observed_at - self.current.time < _FORECAST_TTL
            )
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


def _temperature_samples(value: object, length: int) -> list[int | None]:
    if not isinstance(value, list) or len(value) != length:
        return [None] * length
    result: list[int | None] = []
    for sample in value:
        try:
            result.append(_round_temperature(sample))
        except ValueError:
            result.append(None)
    return result


def _parse_hours(payload: dict[str, object]) -> tuple[ForecastHour, ...]:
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
    actual_temperatures = _temperature_samples(
        hourly.get("temperature_2m") if units.get("temperature_2m") == "°F" else None,
        len(times),
    )
    hours: list[ForecastHour] = []
    previous_timestamp: int | None = None
    previous_temperature: int | None = None
    previous_actual: int | None = None
    for timestamp, raw_probability, raw_temperature, actual in zip(
        times, probabilities, temperatures, actual_temperatures,
    ):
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
            hours.append(ForecastHour(
                instant - _HOUR, probability, previous_temperature, previous_actual,
            ))
        previous_timestamp, previous_temperature, previous_actual = timestamp, temperature, actual
    return tuple(hours)


def _parse_current(payload: dict[str, object], observed_at: datetime) -> CurrentConditions | None:
    units, current = payload.get("current_units"), payload.get("current")
    if not isinstance(units, dict) or not isinstance(current, dict) or any(
        units.get(key) != unit for key, unit in (
            ("time", "unixtime"), ("interval", "seconds"), ("temperature_2m", "°F"),
            ("apparent_temperature", "°F"), ("weather_code", "wmo code"),
        )
    ):
        return None
    timestamp, interval = current.get("time"), current.get("interval")
    if type(timestamp) is not int or type(interval) is not int or interval != 900:
        return None
    at = datetime.fromtimestamp(timestamp, UTC)
    if not timedelta() <= observed_at - at < _FORECAST_TTL:
        return None
    actual = _round_temperature(current.get("temperature_2m"))
    apparent = _round_temperature(current.get("apparent_temperature"))
    if actual is None or apparent is None:
        return None
    return CurrentConditions(at, actual, apparent, _integer(current.get("weather_code"), 0, 99))


def parse_forecast(payload: object, observed_at: datetime) -> Forecast:
    """Decode one UTC/Fahrenheit response, isolating hourly and current errors."""
    if observed_at.utcoffset() != timedelta(0):
        raise ValueError("weather observation must be UTC")
    if not isinstance(payload, dict) or (
        type(payload.get("utc_offset_seconds")) is not int or payload["utc_offset_seconds"] != 0
    ):
        raise ValueError("invalid forecast time zone")
    try:
        current = _parse_current(payload, observed_at)
    except (ValueError, OverflowError, OSError):
        current = None
    try:
        hours = _parse_hours(payload)
    except (ValueError, TypeError, OverflowError, OSError):
        if current is None:
            raise
        hours = ()
    if not hours and current is None:
        raise ValueError("forecast has no complete hours")
    return Forecast(observed_at, hours, current)


def _utc_string(instant: datetime) -> str:
    return instant.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _fresh_commitments(now: datetime, timeline: object) -> list[dict[str, str | None]]:
    if not isinstance(timeline, dict) or timeline["availability"] not in ("available", "partial"):
        return []
    if now >= datetime.fromisoformat(timeline["expires_at"]):
        return []
    rows: list[dict[str, str | None]] = timeline["commitments"]
    return rows


def _envelope(forecast: Forecast) -> dict[str, object]:
    return {
        "version": 1, "source": "open_meteo", "location_scope": "nyc",
        "observed_at": _utc_string(forecast.observed_at),
        "expires_at": _utc_string(forecast.expires_at),
    }


def _recommendation(
    forecast: Forecast, policy: WeatherPolicy, start: datetime, end: datetime,
) -> dict[str, object] | None:
    summary = forecast.summarize(start, end)
    if summary is None:
        return None
    probability, temperature = summary
    advice: list[str] = []
    if probability >= policy.raincoat_probability_pct:
        advice.append("raincoat")
    if temperature < policy.layers_below_f:
        advice.append("layers")
    return {
        "max_precipitation_probability_pct": probability,
        "min_apparent_temperature_f": temperature, "advice": advice,
    }


def _known_outbound(
    now: datetime, timeline: object,
) -> list[tuple[datetime, datetime, str, str, str]]:
    trips = []
    for commitment in _fresh_commitments(now, timeline):
        if commitment["mode"] != "in_person" or commitment["timing"] != "known":
            continue
        start_at, end_at, key = commitment["leave_at"], commitment["start_at"], commitment["id"]
        assert start_at is not None and end_at is not None and key is not None
        start, end = datetime.fromisoformat(start_at), datetime.fromisoformat(end_at)
        if now < end and start < end:
            trips.append((start, end, key, start_at, end_at))
    return sorted(trips, key=lambda trip: (trip[0], trip[2]))


def weather_document(
    now: datetime, timeline: object, policy: WeatherPolicy, forecast: Forecast,
) -> dict[str, object] | None:
    """Project v1 outbound advice from a validated base."""
    if not forecast.observed_at <= now < forecast.expires_at:
        return None
    windows = []
    for start, end, key, start_at, end_at in _known_outbound(now, timeline):
        recommendation = _recommendation(forecast, policy, start, end)
        if recommendation is not None:
            windows.append({
                "commitment_id": key, "kind": "outbound", "start_at": start_at,
                "end_at": end_at, **recommendation,
            })
        if len(windows) == _MAX_WINDOWS:
            break
    return {**_envelope(forecast), "windows": windows} if windows else None


def _fresh_occurrences(
    now: datetime, sources: Sequence[SourceObservation],
) -> dict[str, list[Commitment]]:
    occurrences: dict[str, list[Commitment]] = {}
    for source in sources:
        seen, expires = source.observed_at, source.expires_at
        if seen is None or expires is None:
            continue
        seen, expires = as_utc(seen), as_utc(expires)
        if seen <= now < min(expires, seen + TTL):
            for row in source.commitments:
                occurrences.setdefault(row.occurrence_id, []).append(row)
    return occurrences


def return_weather_document(
    now: datetime, timeline: object, sources: Sequence[SourceObservation],
    policy: WeatherPolicy, forecast: Forecast,
) -> dict[str, object] | None:
    """Project explicitly planned returns, not trips inferred from calendar ends."""
    if not policy.returns or not forecast.observed_at <= now < forecast.expires_at:
        return None
    trips = {
        row["id"]: row for row in _fresh_commitments(now, timeline)
        if row["mode"] == "in_person" and row["timing"] == "known"
    }
    if not trips:
        return None
    occurrences = _fresh_occurrences(now, sources)
    plan_counts = Counter(plan.commitment_id for plan in policy.returns)
    candidates: list[ReturnPlan] = []
    for plan in policy.returns:
        key = plan.commitment_id
        trip = trips.get(key)
        matches = occurrences.get(key, [])
        if (
            plan_counts[key] != 1 or trip is None or len(matches) != 1
            or matches[0].return_confirmed is not True
            or trip["start_at"] != _utc_string(plan.commitment_start_at)
            or trip["end_at"] != _utc_string(plan.commitment_end_at)
            or plan.end_at <= now
        ):
            continue
        if any(
            as_utc(row.prep_at or row.leave_at or row.start_at) < plan.end_at
            and plan.start_at < as_utc(row.end_at)
            for other, rows in occurrences.items() if other != key for row in rows
        ):
            continue
        candidates.append(plan)

    # Reject both of two overlapping plausible return plans; never pick one on
    # the person's behalf. This check is independent of forecast availability.
    windows = []
    for plan in sorted(candidates, key=lambda row: (row.start_at, row.commitment_id)):
        if any(
            plan is not other and other.start_at < plan.end_at and plan.start_at < other.end_at
            for other in candidates
        ):
            continue
        recommendation = _recommendation(forecast, policy, plan.start_at, plan.end_at)
        if recommendation is None:
            continue
        windows.append({
            "commitment_id": plan.commitment_id, "kind": "return", "evidence": "explicit_plan",
            "commitment_start_at": _utc_string(plan.commitment_start_at),
            "commitment_end_at": _utc_string(plan.commitment_end_at),
            "start_at": _utc_string(plan.start_at), "end_at": _utc_string(plan.end_at),
            **recommendation,
        })
        if len(windows) == _MAX_WINDOWS:
            break
    return {**_envelope(forecast), "windows": windows} if windows else None


def weather_conditions_document(
    now: datetime, timeline: object, forecast: Forecast,
) -> dict[str, object] | None:
    """Expose available model samples without making clothing recommendations."""
    if not forecast.observed_at <= now < forecast.expires_at:
        return None
    departures: list[dict[str, object]] = []
    document = {**_envelope(forecast), "departures": departures}
    current = forecast.current
    if current is not None and timedelta() <= now - current.time < _FORECAST_TTL:
        document["current"] = {
            "time": _utc_string(current.time), "temperature_f": current.temperature_f,
            "apparent_temperature_f": current.apparent_temperature_f,
            "weather_code": current.weather_code,
        }
    hours = {hour.start_at: hour for hour in forecast.hours}
    for start, _, key, leave_at, _ in _known_outbound(now, timeline):
        if start < now:
            continue
        hour = hours.get(start.replace(minute=0, second=0, microsecond=0))
        if hour is None or hour.temperature_f is None:
            continue
        departures.append({
            "commitment_id": key, "leave_at": leave_at, "time": _utc_string(hour.start_at),
            "temperature_f": hour.temperature_f, "apparent_temperature_f": hour.apparent_temperature_f,
            "precipitation_probability_pct": hour.precipitation_probability_pct,
        })
        if len(departures) == _MAX_WINDOWS:
            break
    if not departures and "current" in document and current is not None:
        document["expires_at"] = _utc_string(min(forecast.expires_at, current.time + _FORECAST_TTL))
    return document if departures or "current" in document else None
