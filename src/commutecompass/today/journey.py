"""Private journey companion. Only the opt-in worker calls refresh; GET is local."""

import json
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Any

import httpx

from commutecompass.config import Config
from commutecompass.http_logging import sensitive_http_logging
from commutecompass.models import CurrentLocation, Plan, ZoneInfo
from commutecompass.presence import distance_bounds, freshness, near_destination

from .calendar import commitment_id
from .evidence import as_utc
from .planning import observe_planning
from .projection import _timestamp
from .snapshot import PublishedSnapshot, SnapshotContext
from .upstream import request_json


def _observations(config: Config) -> tuple[CurrentLocation, ZoneInfo | None]:
    """One bounded HA response, without logging tracker URLs or provider failures."""
    ha = config.home_assistant
    with sensitive_http_logging(), httpx.Client(
        timeout=3.0, trust_env=False, follow_redirects=False,
    ) as client:
        raw = request_json(client, "GET", ha.base_url.rstrip("/") + "/api/states",
                           headers={"Authorization": f"Bearer {config.home_assistant_token}"})
    if not isinstance(raw, list):
        raise TypeError("invalid states")
    trackers = [s for s in raw if isinstance(s, dict) and s.get("entity_id") == ha.entity_id]
    tracker, = trackers
    if tracker.get("state") in (None, "", "unknown", "unavailable"):
        raise ValueError("unavailable tracker")
    attrs = tracker["attributes"]
    location = CurrentLocation(
        lat=attrs["latitude"], lon=attrs["longitude"], accuracy_m=attrs["gps_accuracy"],
        captured_at=as_utc(datetime.fromisoformat(tracker["last_updated"])),
    )
    zones = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        entity = item.get("entity_id")
        if not isinstance(entity, str) or not entity.startswith("zone."):
            continue
        attrs = item.get("attributes", {})
        names = (entity, entity.removeprefix("zone."), attrs.get("friendly_name", ""))
        if ha.home_zone and any(ha.home_zone.casefold() == str(n).casefold() for n in names):
            zones.append(item)
    if len(zones) != 1 or zones[0].get("state") in ("unknown", "unavailable"):
        return location, None
    attrs = zones[0]["attributes"]
    return location, ZoneInfo(name=ha.home_zone, lat=attrs["latitude"],
                              lon=attrs["longitude"], radius_m=attrs["radius"])


def _destination(
    config: Config, plan: PublishedSnapshot, location: CurrentLocation, now: datetime,
) -> str | None:
    """Join saved physical destinations to verified, current outbound occurrences."""
    data = json.loads(plan.body)
    journeys = {j["commitment_id"]: j for j in data["journeys"]}
    candidates = {
        c["id"]: c for c in data["commitments"]
        if c["mode"] == "in_person" and c["id"] in journeys
        and datetime.fromisoformat(c["leave_at"]) <= location.captured_at
        and now < datetime.fromisoformat(c["end_at"])
    }
    if not candidates:
        return None
    matches = []
    with observe_planning(Path(config.paths.db_path), lambda: now) as read:
        if read is None:
            return None
        for (payload,) in read.connection.execute("SELECT plan_json FROM plans"):
            saved = Plan.model_validate_json(payload)
            event = saved.event
            key = commitment_id(event)
            if key not in candidates:
                continue
            item = candidates.pop(key)
            dest = event.location_resolved
            if (saved.error is not None or event.virtual or dest is None
                    or saved.prep_at is None or saved.leave_at is None or saved.route is None
                    or as_utc(event.start) != datetime.fromisoformat(item["start_at"])
                    or as_utc(event.end) != datetime.fromisoformat(item["end_at"])
                    or as_utc(saved.prep_at) != datetime.fromisoformat(item["prep_at"])
                    or as_utc(saved.leave_at) != datetime.fromisoformat(item["leave_at"])
                    or as_utc(saved.route.arrive_at) != datetime.fromisoformat(journeys[key]["end_at"])):
                return None
            if near_destination(config, location, now, dest):
                matches.append(key)
        if candidates or not read.still_current():
            return None
    return matches[0] if len(matches) == 1 else None


def _schedule(data: dict[str, Any], now: datetime) -> dict[str, object] | None:
    items = data["commitments"]
    prep = [c for c in items if c["timing"] == "known"
            and datetime.fromisoformat(c["prep_at"]) <= now
            < datetime.fromisoformat(c["leave_at"] or c["start_at"])]
    if len(prep) == 1:
        c = prep[0]
        return {"phase": "prep", "commitment_id": c["id"], "start_at": c["prep_at"],
                "end_at": c["leave_at"] or c["start_at"]}
    if data["coverage"] != "complete" or prep:
        return None
    previous = [datetime.fromisoformat(c["end_at"]) for c in items
                if datetime.fromisoformat(c["end_at"]) <= now]
    upcoming = [c for c in items if datetime.fromisoformat(c["prep_at"]) > now]
    if previous and upcoming and len(previous) + len(upcoming) == len(items):
        following = min(upcoming, key=lambda c: datetime.fromisoformat(c["prep_at"]))
        return {"phase": "between", "commitment_id": following["id"],
                "start_at": _timestamp(max(previous)), "end_at": following["prep_at"]}
    return None


def _boundary(data: dict[str, Any], now: datetime, expiry: datetime) -> datetime:
    for item in data["commitments"] + data["journeys"]:
        for field in ("prep_at", "leave_at", "start_at", "end_at"):
            if item.get(field):
                instant = datetime.fromisoformat(item[field])
                if now < instant < expiry:
                    expiry = instant
    return expiry


@dataclass(frozen=True, slots=True)
class _Evidence:
    fingerprint: bytes
    context: SnapshotContext | None
    observed: datetime
    expiry: datetime
    state: str
    destination: str | None = None
    zone_key: int | None = None

    def current(self, plan: PublishedSnapshot, now: datetime) -> bool:
        return (self.context == plan.context and self.fingerprint == sha256(plan.body).digest()
                and self.observed <= now < self.expiry)


def _active(plan: PublishedSnapshot, now: datetime) -> bool:
    context = plan.context
    return (plan.observed_at <= now < plan.expires_at
            and not (context and (context.traveling or context.rearm_pending)))


def _collect(
    config: Config, plan: PublishedSnapshot, now: datetime, prior: _Evidence | None,
) -> _Evidence | None:
    ha = config.home_assistant
    if not (ha.enabled and ha.base_url and ha.entity_id and config.home_assistant_token):
        return None
    location, zone = _observations(config)
    captured = as_utc(location.captured_at)
    expiry = _boundary(json.loads(plan.body), captured,
                       min(plan.expires_at, captured + freshness(config)))
    if not captured <= now < expiry:
        return None
    fingerprint = sha256(plan.body).digest()
    if zone is not None and zone.radius_m > 0:
        bounds = distance_bounds(config, location, now, zone.lat, zone.lon)
        if bounds is None:
            return None
        # Do not compare observations across a changed tracker or zone geometry.
        key = hash((ha.base_url, ha.entity_id, ha.home_zone, zone.lat, zone.lon, zone.radius_m))
        if bounds[1] < zone.radius_m:
            return _Evidence(fingerprint, plan.context, captured, expiry, "home", zone_key=key)
        if bounds[0] > zone.radius_m and prior and prior.zone_key == key and prior.current(plan, now):
            if prior.state == "home" and prior.observed < captured:
                return _Evidence(fingerprint, plan.context, captured, min(expiry, prior.expiry),
                                 "departed_home", zone_key=key)
            if prior.state == "departed_home":
                return prior
    destination = _destination(config, plan, location, now)
    if destination is None:
        return None
    return _Evidence(fingerprint, plan.context, captured, expiry, "near_destination", destination)


class JourneyContext:
    """Keep only the latest coarse result; never hold the lock across provider IO."""

    def __init__(self) -> None:
        self._lock = Lock()
        self._generation = 0
        self._evidence: _Evidence | None = None

    def clear(self) -> None:
        with self._lock:
            self._generation += 1
            self._evidence = None

    def refresh(self, config: Config, plan: PublishedSnapshot, now: datetime) -> None:
        now = as_utc(now)
        if not _active(plan, now):
            self.clear()
            return
        with self._lock:
            self._generation += 1
            generation = self._generation
            prior = self._evidence
        try:
            evidence = _collect(config, plan, now, prior)
        except Exception:  # noqa: BLE001 - isolate provider failures without logging sensitive inputs
            evidence = None
        with self._lock:
            if generation == self._generation:
                self._evidence = evidence

    def document(self, plan: PublishedSnapshot, now: datetime) -> dict[str, object]:
        now = as_utc(now)
        if not _active(plan, now):
            return {}
        data = json.loads(plan.body)
        result: dict[str, object] = {"version": 1, "revision": data["revision"]}
        expiry = _boundary(data, now, plan.expires_at)
        scheduled = _schedule(data, now)
        if scheduled is not None:
            result["scheduled"] = scheduled
        with self._lock:
            evidence = self._evidence
        if evidence and evidence.current(plan, now):
            expiry = min(expiry, evidence.expiry)
            observed = {"state": evidence.state, "observed_at": _timestamp(evidence.observed)}
            if evidence.destination is not None:
                key = evidence.destination
                item = next(c for c in data["commitments"] if c["id"] == key)
                journey = next(j for j in data["journeys"] if j["commitment_id"] == key)
                observed.update(commitment_id=key, journey_id=journey["id"],
                                start_at=item["start_at"], end_at=item["end_at"])
            result["observed"] = observed
        result["expires_at"] = _timestamp(expiry)
        return result
