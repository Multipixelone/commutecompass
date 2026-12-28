"""Fresh departure-based Directions evidence. Never consult the route cache."""

from datetime import datetime
from math import ceil

import httpx

from commutecompass.http_logging import sensitive_http_logging
from commutecompass.routing import _provider_timing

from .evidence import as_utc
from .upstream import request_json


def departure_arrival(
    client: httpx.Client, origin: str, destination: str, depart_at: datetime,
    mode: str, api_key: str,
) -> datetime | None:
    """Return the UTC arrival including any wait after release, not just ride time.

    Only scheduled transit provides the explicit door-to-door timestamps we
    require. No processing-time placeholders, historical or duration fallback.
    """
    if not api_key or not origin.strip() or not destination.strip() or mode != "transit":
        return None
    start = as_utc(depart_at)
    try:
        with sensitive_http_logging():
            data = request_json(
                client, "GET", "https://maps.googleapis.com/maps/api/directions/json",
                params={"origin": origin, "destination": destination, "mode": mode,
                        "departure_time": str(ceil(start.timestamp())), "key": api_key,
                        "transit_mode": "subway|train|bus"},
            )
        if not isinstance(data, dict) or data.get("status") != "OK":
            return None
        routes = data.get("routes")
        if not isinstance(routes, list) or not routes or not isinstance(routes[0], dict):
            return None
        legs = routes[0].get("legs")
        if not isinstance(legs, list) or len(legs) != 1 or not isinstance(legs[0], dict):
            return None
        timing = _provider_timing(routes[0])
        if timing.depart_at is not None and timing.arrive_at is not None:
            departure, arrival = as_utc(timing.depart_at), as_utc(timing.arrive_at)
            if start <= departure < arrival:
                return arrival
    except (httpx.HTTPError, OSError, ValueError, TypeError, OverflowError):
        return None
    return None
