"""Conservative, side-effect-free proximity checks for poll and Today."""

import math
from datetime import UTC, datetime, timedelta

from commutecompass.config import Config
from commutecompass.models import CurrentLocation, ResolvedLocation


def freshness(config: Config) -> timedelta:
    return timedelta(minutes=min(config.home_assistant.max_age_minutes, 5))


def distance_bounds(
    config: Config, location: CurrentLocation, now: datetime,
    lat: float | None, lon: float | None,
) -> tuple[float, float] | None:
    """Lower and upper distances in metres, or None for unreliable evidence."""
    ha = config.home_assistant
    if not ha.enabled or lat is None or lon is None:
        return None
    coordinates = (location.lat, location.lon, lat, lon)
    if any(value is None or not math.isfinite(value) for value in coordinates):
        return None
    if not (-90 <= location.lat <= 90 and -90 <= lat <= 90
            and -180 <= location.lon <= 180 and -180 <= lon <= 180):
        return None
    accuracy = location.accuracy_m
    if accuracy is None or not math.isfinite(accuracy) or accuracy < 0:
        return None
    if ha.min_gps_accuracy_meters > 0 and accuracy > ha.min_gps_accuracy_meters:
        return None
    if location.captured_at.utcoffset() is None or now.utcoffset() is None:
        return None
    age = now.astimezone(UTC) - location.captured_at.astimezone(UTC)
    if not timedelta() <= age <= freshness(config):
        return None
    dlat = math.radians(lat - location.lat)
    dlon = math.radians(lon - location.lon)
    a = (math.sin(dlat / 2) ** 2 + math.cos(math.radians(location.lat))
         * math.cos(math.radians(lat)) * math.sin(dlon / 2) ** 2)
    distance = 2 * 6_371_000 * math.asin(math.sqrt(min(1.0, a)))
    return distance - accuracy, distance + accuracy


def near_destination(
    config: Config, location: CurrentLocation, now: datetime, destination: ResolvedLocation,
) -> bool:
    bounds = distance_bounds(config, location, now, destination.lat, destination.lon)
    return bounds is not None and bounds[1] <= 100
