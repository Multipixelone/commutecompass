"""Synthetic Open-Meteo input through the Today v1 publication boundary."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import datetime, timedelta
from threading import Event
from typing import Any

import pytest

from commutecompass.today import (
    AlarmEvidence,
    Commitment,
    PlannedObservation,
    SnapshotStore,
    SourceObservation,
    waking_day,
    weather_fetch,
)
from commutecompass.today import snapshot as today_snapshot
from commutecompass.today.schema import document_validator
from commutecompass.today.weather import Forecast, ReturnPlan, WeatherPolicy, parse_forecast
from commutecompass.today.weather_fetch import WeatherRefresh

_at = datetime.fromisoformat
_ZONE = "America/New_York"
_NOW = _at("2026-12-21T16:42:00Z")


def _hourly(*rows: tuple[str, int | None, float | None]) -> dict[str, Any]:
    return {
        "utc_offset_seconds": 0,
        "hourly_units": {
            "time": "unixtime", "apparent_temperature": "°F", "precipitation_probability": "%",
        },
        "hourly": {
            "time": [int(_at(at).timestamp()) for at, _, _ in rows],
            "precipitation_probability": [probability for _, probability, _ in rows],
            "apparent_temperature": [temperature for _, _, temperature in rows],
        },
    }


def _trip(identity: str, leave: str, start: str) -> Commitment:
    departure, arrival = _at(leave), _at(start)
    return Commitment(
        identity, arrival, arrival + timedelta(hours=1), mode="in_person",
        prep_at=departure - timedelta(minutes=30), leave_at=departure,
    )


_TRIP = _trip("synthetic-shift", "2026-12-21T22:12:00Z", "2026-12-21T23:00:00Z")


def _source(*commitments: Commitment, now: datetime = _NOW) -> SourceObservation:
    return SourceObservation(
        "synthetic-calendar", now, now + timedelta(minutes=2),
        covered_day=waking_day(now, _ZONE), commitments=commitments,
    )


def test_outbound_advice_uses_both_hours_across_utc_midnight_not_adjacent_samples() -> None:
    trip = _trip("synthetic-late-shift", "2026-12-21T23:35:00Z", "2026-12-22T01:00:00Z")
    payload = _hourly(
        ("2026-12-21T23:00:00Z", 99, 62),  # Probability for the hour before the trip.
        ("2026-12-22T00:00:00Z", 70, 39.2),
        ("2026-12-22T01:00:00Z", 40, 12),   # Use the probability, not the temperature at arrival.
        ("2026-12-22T02:00:00Z", 95, 4),
    )
    forecast = parse_forecast(payload, _at("2026-12-21T16:41:30Z"))
    alarm = AlarmEvidence(planned=PlannedObservation(
        _NOW, _at("2026-12-21T16:44:00Z"), "scheduled", "wake", _at("2026-12-22T12:00:00Z"),
    ))
    sources = (_source(trip),)
    validate = document_validator()
    opted_in = SnapshotStore(
        lambda: _NOW, validate_document=validate, weather_policy=WeatherPolicy(),
    )
    opted_out = SnapshotStore(lambda: _NOW, validate_document=validate)

    published = opted_in.publish(_ZONE, sources, alarm=alarm, weather_forecast=forecast)
    document = json.loads(published.body)
    assert document.pop("weather_advice") == {
        "version": 1,
        "source": "open_meteo",
        "location_scope": "nyc",
        "observed_at": "2026-12-21T16:41:30Z",
        "expires_at": "2026-12-21T17:11:30Z",
        "windows": [{
            "commitment_id": "synthetic-late-shift",
            "kind": "outbound",
            "start_at": "2026-12-21T23:35:00Z",
            "end_at": "2026-12-22T01:00:00Z",
            "max_precipitation_probability_pct": 70,
            "min_apparent_temperature_f": 39,
            "advice": ["raincoat", "layers"],
        }],
    }
    assert document == json.loads(
        opted_out.publish(_ZONE, sources, alarm=alarm, weather_forecast=forecast).body,
    )


@pytest.mark.parametrize(("policy", "probability", "apparent", "rounded", "advice"), [
    pytest.param(WeatherPolicy(), 50, 54.6, 55, ["raincoat"], id="at-both-default-cutoffs"),
    pytest.param(WeatherPolicy(), 49, 54.4, 54, ["layers"], id="just-below-default-cutoffs"),
    pytest.param(WeatherPolicy(65, 40), 64, 52, 52, [], id="custom-thresholds-match-neither"),
])
def test_advice_compares_rounded_fahrenheit_and_uses_the_configured_cutoffs(
    policy: WeatherPolicy, probability: int, apparent: float, rounded: int, advice: list[str],
) -> None:
    forecast = parse_forecast(_hourly(
        ("2026-12-21T22:00:00Z", 0, apparent), ("2026-12-21T23:00:00Z", probability, 60),
    ), _NOW)
    store = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(), weather_policy=policy,
    )
    document = json.loads(store.publish(_ZONE, (_source(_TRIP),), weather_forecast=forecast).body)
    (window,) = document["weather_advice"]["windows"]
    assert window["min_apparent_temperature_f"] == rounded
    assert window["advice"] == advice


@pytest.mark.parametrize("missing_hour", ["skipped-timestamp", "null-probability"])
def test_partial_schedule_only_gets_advice_for_fully_covered_known_outbound_trips(
    missing_hour: str,
) -> None:
    early_departure = _trip("early-departure", "2026-12-21T19:40:00Z", "2026-12-21T21:00:00Z")
    later_departure = _trip("later-departure", "2026-12-21T20:15:00Z", "2026-12-21T20:55:00Z")
    gap_trip = _trip("forecast-gap", "2026-12-21T20:55:00Z", "2026-12-21T21:20:00Z")
    remote = replace(_TRIP, occurrence_id="remote", mode="remote", leave_at=None)
    unknown = replace(_TRIP, occurrence_id="unknown-timing", prep_at=None)
    no_commute = replace(_TRIP, occurrence_id="zero-duration", leave_at=_TRIP.start_at)
    rows: list[tuple[str, int | None, float | None]] = [
        ("2026-12-21T19:00:00Z", 10, 60),
        ("2026-12-21T20:00:00Z", 25, 45),
        ("2026-12-21T21:00:00Z", 75, 55),
    ]
    if missing_hour == "null-probability":
        rows.append(("2026-12-21T22:00:00Z", None, 52))
    rows.extend([("2026-12-21T23:00:00Z", 55, 43), ("2026-12-22T00:00:00Z", 80, 42)])
    forecast = parse_forecast(_hourly(*rows), _NOW)
    sources = (
        _source(gap_trip, later_departure, unknown, remote, early_departure, no_commute),
    )
    store = SnapshotStore(
        lambda: _NOW, validate_document=document_validator(), weather_policy=WeatherPolicy(),
    )
    document = json.loads(store.publish(_ZONE, sources, weather_forecast=forecast).body)

    assert document["timeline"]["availability"] == "partial"
    scheduled = {trip["id"]: trip for trip in document["timeline"]["commitments"]}
    assert set(scheduled) == {
        "early-departure", "later-departure", "forecast-gap",
        "remote", "unknown-timing", "zero-duration",
    }
    windows = document["weather_advice"]["windows"]
    assert [window["commitment_id"] for window in windows] == ["early-departure", "later-departure"]
    for window in windows:
        trip = scheduled[window["commitment_id"]]
        assert (window["kind"], window["start_at"], window["end_at"]) == (
            "outbound", trip["leave_at"], trip["start_at"],
        )


@pytest.mark.parametrize("fault", ["celsius", "boolean-probability"])
def test_invalid_provider_data_is_not_forecast_evidence(fault: str) -> None:
    payload = _hourly(("2026-12-21T22:00:00Z", 0, 53), ("2026-12-21T23:00:00Z", 80, 54))
    if fault == "celsius":
        payload["hourly_units"]["apparent_temperature"] = "°C"
    else:
        payload["hourly"]["precipitation_probability"][1] = True

    with pytest.raises(ValueError):
        parse_forecast(payload, _NOW)


def test_forecast_reuse_never_renews_its_own_expiry_or_extends_schedule_validity() -> None:
    now = _NOW
    forecast = parse_forecast(_hourly(
        ("2026-12-21T22:00:00Z", 0, 54), ("2026-12-21T23:00:00Z", 65, 55),
    ), _at("2026-12-21T16:22:00Z"))
    source = _source(_TRIP)
    store = SnapshotStore(
        lambda: now, validate_document=document_validator(), weather_policy=WeatherPolicy(),
    )
    first = store.publish(_ZONE, (source,), weather_forecast=forecast)
    now = _at("2026-12-21T16:43:00Z")
    second = store.publish(_ZONE, (source,), weather_forecast=forecast)
    before, after = json.loads(first.body), json.loads(second.body)
    assert before["observed_at"] != after["observed_at"]
    assert before["timeline"]["expires_at"] == after["timeline"]["expires_at"]
    assert after["timeline"]["expires_at"] == "2026-12-21T16:44:00Z"
    assert before["weather_advice"] == after["weather_advice"]
    assert after["weather_advice"]["expires_at"] == "2026-12-21T16:52:00Z"

    now = _at("2026-12-21T16:44:00Z")
    no_schedule = json.loads(store.publish(_ZONE, (source,), weather_forecast=forecast).body)
    assert no_schedule["timeline"]["availability"] == "unavailable"
    assert "weather_advice" not in no_schedule

    now = _at("2026-12-21T16:51:59Z")
    last = store.publish(_ZONE, (_source(_TRIP, now=now),), weather_forecast=forecast)
    assert "weather_advice" in json.loads(last.body)
    now = _at("2026-12-21T16:52:00Z")
    replacement = store.publish(_ZONE, (_source(_TRIP, now=now),), weather_forecast=forecast)
    expired = json.loads(replacement.body)
    assert expired["timeline"]["availability"] == "available"
    assert "weather_advice" not in expired


def test_oversized_weather_candidate_publishes_new_base_without_changing_old_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _NOW
    forecast = parse_forecast(_hourly(
        ("2026-12-21T22:00:00Z", 0, 54), ("2026-12-21T23:00:00Z", 65, 55),
    ), now)
    validate = document_validator()
    store = SnapshotStore(lambda: now, validate_document=validate, weather_policy=WeatherPolicy())
    first = store.publish(_ZONE, (_source(_TRIP),), weather_forecast=forecast)
    saved_bytes = first.body
    assert isinstance(saved_bytes, bytes) and "weather_advice" in json.loads(saved_bytes)

    now = _at("2026-12-21T16:43:00Z")
    source = _source(_TRIP, now=now)
    plain = SnapshotStore(lambda: now, validate_document=validate).publish(_ZONE, (source,))
    # Make the base fit exactly without constructing hundreds of irrelevant commitments.
    monkeypatch.setattr(today_snapshot, "MAX_BODY_BYTES", len(plain.body))
    replacement = store.publish(_ZONE, (source,), weather_forecast=forecast)

    assert replacement == plain == store.read()
    assert first.body == saved_bytes


def _current(*, time: str = "2026-12-21T16:30:00Z", weather_code: int = 3) -> dict[str, Any]:
    return {
        "current_units": {
            "time": "unixtime", "interval": "seconds", "temperature_2m": "°F",
            "apparent_temperature": "°F", "weather_code": "wmo code",
        },
        "current": {
            "time": int(_at(time).timestamp()), "interval": 900, "temperature_2m": 43.2,
            "apparent_temperature": 39.6, "weather_code": weather_code,
        },
    }


def _departure_payload() -> dict[str, Any]:
    payload = _hourly(
        ("2026-12-21T22:00:00Z", 95, 60),
        ("2026-12-21T23:00:00Z", 15, 39),
        ("2026-12-22T00:00:00Z", 85, 54),
        ("2026-12-22T01:00:00Z", 5, 53),
    )
    payload["hourly_units"]["temperature_2m"] = "°F"
    payload["hourly"]["temperature_2m"] = [63, 43, 55, 53]
    return payload


@pytest.mark.parametrize("hourly_fault", [False, True], ids=["good-hourly", "bad-hourly"])
def test_current_model_sample_is_available_without_calendar_until_its_own_expiry(
    hourly_fault: bool,
) -> None:
    now = _NOW
    payload = {**_departure_payload(), **_current()}
    if hourly_fault:
        payload["hourly_units"]["apparent_temperature"] = "°C"
    forecast = parse_forecast(payload, _at("2026-12-21T16:41:30Z"))
    store = SnapshotStore(
        lambda: now, validate_document=document_validator(), weather_policy=WeatherPolicy(),
    )
    before = store.publish(_ZONE, (), weather_forecast=forecast)
    document = json.loads(before.body)
    assert document["timeline"]["availability"] == "unavailable"
    assert "weather_advice" not in document
    assert "return_weather_advice" not in document
    conditions = document["weather_conditions"]
    assert conditions["observed_at"] == "2026-12-21T16:41:30Z"
    assert conditions["departures"] == []
    assert conditions["current"] == {
        "time": "2026-12-21T16:30:00Z", "temperature_f": 43,
        "apparent_temperature_f": 40, "weather_code": 3,
    }

    # A stale root cannot keep serving the forecast; a new root can reuse it.
    now = before.expires_at
    assert store.read() is None
    now = _at("2026-12-21T16:59:59Z")
    reused = json.loads(store.publish(_ZONE, (), weather_forecast=forecast).body)
    assert reused["weather_conditions"] == conditions
    now = _at("2026-12-21T17:00:00Z")
    expired = json.loads(store.publish(_ZONE, (), weather_forecast=forecast).body)
    assert "weather_conditions" not in expired


@pytest.mark.parametrize("fault", [
    "bad-current-code", "expired-current", "departure-air-temperature",
])
def test_departure_conditions_use_one_containing_hour_and_do_not_depend_on_current(
    fault: str,
) -> None:
    # Closer to 23:00 than 22:00, but in the 22:00 bucket. Weather for the
    # second hour of this trip is worse and belongs to advice, not this sample.
    nearest = _trip("nearest", "2026-12-21T22:50:00Z", "2026-12-22T00:00:00Z")
    later = _trip("later", "2026-12-22T00:15:00Z", "2026-12-22T01:00:00Z")
    weather_code = 4 if fault == "bad-current-code" else 3
    payload = {**_departure_payload(), **_current(weather_code=weather_code)}
    if fault == "departure-air-temperature":
        payload["hourly"]["temperature_2m"][0] = None
    forecast = parse_forecast(payload, _NOW)
    now = _at("2026-12-21T17:00:00Z") if fault == "expired-current" else _NOW
    store = SnapshotStore(
        lambda: now, validate_document=document_validator(), weather_policy=WeatherPolicy(),
    )
    document = json.loads(store.publish(
        _ZONE, (_source(later, nearest, now=now),), weather_forecast=forecast,
    ).body)
    conditions = document["weather_conditions"]
    advice, _ = document["weather_advice"]["windows"]
    assert advice["commitment_id"] == "nearest"
    assert (advice["max_precipitation_probability_pct"], advice["min_apparent_temperature_f"]) == (
        85, 39,
    )
    if fault != "departure-air-temperature":
        assert "current" not in conditions
        departure, _ = conditions["departures"]
        assert departure == {
            "commitment_id": "nearest", "leave_at": "2026-12-21T22:50:00Z",
            "time": "2026-12-21T22:00:00Z", "temperature_f": 63,
            "apparent_temperature_f": 60, "precipitation_probability_pct": 15,
        }
    else:
        assert conditions["current"]["weather_code"] == 3
        # A later row can still be published, but it must never masquerade as
        # the earlier departure; selection of the nearest trip is up to readers.
        assert [row["commitment_id"] for row in conditions["departures"]] == ["later"]


def _return_policy() -> WeatherPolicy:
    return WeatherPolicy(returns=(ReturnPlan(
        _TRIP.occurrence_id, _TRIP.start_at, _TRIP.end_at,
        _at("2026-12-22T00:15:00Z"), _at("2026-12-22T00:45:00Z"),
    ),))


def test_current_only_and_failed_refreshes_do_not_renew_last_good_advice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hourly = parse_forecast(_departure_payload(), _at("2026-12-21T16:22:00Z"))
    current = parse_forecast({"utc_offset_seconds": 0, **_current()}, _NOW)
    attempts = iter((hourly, current, None))

    def fetch(_deadline: float) -> Forecast:
        forecast = next(attempts)
        if forecast is None:
            raise OSError("synthetic outage")
        return forecast

    class AfterThreeRefreshes(Event):
        remaining = 3

        def wait(self, timeout: float | None = None) -> bool:
            self.remaining -= 1
            if self.remaining <= 0:
                self.set()
            return self.is_set()

    monkeypatch.setattr(weather_fetch, "Event", AfterThreeRefreshes)
    refresh = WeatherRefresh(("synthetic-weather-worker",))
    monkeypatch.setattr(refresh, "_fetch", fetch)
    # Exercise last-good update rules without any time-based wait, process or network.
    refresh._run()
    conditions_forecast, advice_forecast = refresh.forecasts()

    now = _at("2026-12-21T16:51:59Z")
    trip = replace(_TRIP, return_confirmed=True)
    store = SnapshotStore(
        lambda: now, validate_document=document_validator(), weather_policy=_return_policy(),
    )

    def publish() -> dict[str, Any]:
        document: object = json.loads(store.publish(
            _ZONE, (_source(trip, now=now),), weather_forecast=conditions_forecast,
            advice_forecast=advice_forecast,
        ).body)
        assert isinstance(document, dict)
        return document

    before = publish()
    for key in ("weather_advice", "return_weather_advice"):
        assert (before[key]["observed_at"], before[key]["expires_at"]) == (
            "2026-12-21T16:22:00Z", "2026-12-21T16:52:00Z",
        )
    assert before["weather_conditions"]["observed_at"] == "2026-12-21T16:42:00Z"
    assert before["weather_conditions"]["current"]["time"] == "2026-12-21T16:30:00Z"
    now = _at("2026-12-21T16:52:00Z")
    after = publish()
    assert after["timeline"]["availability"] == "available"
    for key in ("observed_at", "expires_at", "current"):
        assert after["weather_conditions"][key] == before["weather_conditions"][key]
    assert "weather_advice" not in after
    assert "return_weather_advice" not in after


def test_overlapping_explicit_returns_never_choose_one_for_the_user() -> None:
    trip = replace(_TRIP, return_confirmed=True)
    other = replace(
        _trip("another-appointment", "2026-12-21T21:15:00Z", "2026-12-21T22:00:00Z"),
        return_confirmed=True,
    )
    forecast = parse_forecast(_departure_payload(), _NOW)
    other_plan = ReturnPlan(
        other.occurrence_id, other.start_at, other.end_at,
        _at("2026-12-22T00:30:00Z"), _at("2026-12-22T01:00:00Z"),
    )
    (trip_plan,) = _return_policy().returns

    def publish(*plans: ReturnPlan) -> dict[str, Any]:
        store = SnapshotStore(
            lambda: _NOW, validate_document=document_validator(),
            weather_policy=WeatherPolicy(returns=plans),
        )
        document: object = json.loads(store.publish(
            _ZONE, (_source(trip, other),), weather_forecast=forecast,
        ).body)
        assert isinstance(document, dict)
        return document

    # Each plan otherwise qualifies; neither return overlaps protected time.
    for plan in (trip_plan, other_plan):
        (window,) = publish(plan)["return_weather_advice"]["windows"]
        assert window["commitment_id"] == plan.commitment_id
    conflict = publish(trip_plan, other_plan)
    assert "return_weather_advice" not in conflict
    assert "weather_advice" in conflict


def test_oversized_return_leaves_room_for_other_weather_siblings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = _NOW
    trip = replace(_TRIP, return_confirmed=True)
    hourly = parse_forecast(_departure_payload(), now)
    conditions = parse_forecast({"utc_offset_seconds": 0, **_current()}, now)
    validate = document_validator()
    with_returns = SnapshotStore(
        lambda: now, validate_document=validate, weather_policy=_return_policy(),
    )
    no_returns = SnapshotStore(
        lambda: now, validate_document=validate, weather_policy=WeatherPolicy(),
    )
    first = with_returns.publish(
        _ZONE, (_source(trip),), weather_forecast=conditions, advice_forecast=hourly,
    )
    saved_bytes = first.body
    assert "return_weather_advice" in json.loads(saved_bytes)

    now = _at("2026-12-21T16:43:00Z")
    sources = (_source(trip, now=now),)
    expected = no_returns.publish(
        _ZONE, sources, weather_forecast=conditions, advice_forecast=hourly,
    )
    expected_document = json.loads(expected.body)
    assert "weather_advice" in expected_document
    assert "weather_conditions" in expected_document
    # There is space for outbound advice and compact current-only conditions,
    # but not for the more detailed return sibling on top of outbound advice.
    monkeypatch.setattr(today_snapshot, "MAX_BODY_BYTES", len(expected.body))
    replacement = with_returns.publish(
        _ZONE, sources, weather_forecast=conditions, advice_forecast=hourly,
    )
    assert replacement == expected == with_returns.read()
    assert first.body == saved_bytes
