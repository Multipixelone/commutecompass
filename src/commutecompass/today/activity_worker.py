"""Prepare private activity evidence from the current schedule and fresh transit only."""

import sqlite3
from dataclasses import replace
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path

import httpx

from commutecompass.backups import _scope
from commutecompass.config import Config
from commutecompass.http_logging import sensitive_http_logging
from commutecompass.models import Origin, Plan
from commutecompass.planner import get_effective_mode
from commutecompass.venues import VenueRegistry

from .assessment import prepare_assessment
from .calendar import commitment_id
from .companion_evidence import CompanionEvidence, TravelPolicy, bind, reference
from .evidence import as_utc
from .outlook_routes import departure_arrival
from .planning import PlanningRead, observe_planning, observe_timing
from .projection import Commitment

ORIGIN_ID = sha256(b"configured-origin").hexdigest()


def venue_id(first_alias: str) -> str:
    return sha256(("venue:" + first_alias).encode()).hexdigest()


def _saved_plan(planning: PlanningRead, target: Commitment) -> Plan:
    # The primary key is private. Narrow by instant before comparing the opaque
    # occurrence; never use client data as a provider ID or as a route endpoint.
    rows = planning.connection.execute(
        "SELECT plan_json FROM plans WHERE julianday(event_start) = julianday(?) LIMIT 129",
        (target.start_at.isoformat(),),
    ).fetchall()
    if len(rows) > 128:
        raise ValueError("ambiguous schedule")
    candidates = (Plan.model_validate_json(row[0]) for row in rows)
    matches = [plan for plan in candidates if commitment_id(plan.event) == target.occurrence_id]
    if len(matches) != 1:
        raise ValueError("missing plan")
    return matches[0]


def _verified_policy(
    config: Config, target: Commitment, venues: VenueRegistry, planning: PlanningRead,
    *, round_trip: bool,
) -> tuple[TravelPolicy, str, datetime]:
    saved = _saved_plan(planning, target)
    # Only a round trip reuses the scheduled commute. An explicit --here
    # override can leave the schedule valid but its departure far from home.
    if round_trip:
        origin = Origin.model_validate(config.origin.model_dump())
        if not saved.backup_generation or saved.backup_scope != _scope(saved, origin):
            raise ValueError("unverified commute origin")
    event = saved.event
    location = event.location_resolved
    if (
        location is None or not location.value.strip() or location.source in ("llm", "ha_zone")
        or event.calendar_virtual is None or saved.leave_buffer_minutes is None
        or saved.leave_buffer_minutes < config.prep.safety_buffer_minutes
        or saved.depart_at is None or target.leave_at is None
        or as_utc(saved.depart_at) - target.leave_at != timedelta(minutes=saved.leave_buffer_minutes)
        or (event.mode_override or get_effective_mode(event.location_effective or "", config))
        not in (None, "transit")
    ):
        raise ValueError("unsupported plan")
    # Require independent live occurrence evidence AND the planning reader's
    # policy, manual adjustment and reminder-generation checks. A row alone
    # (even a recent one) is not an attestation of calendar state.
    original = event.model_copy(update={"virtual": event.calendar_virtual})
    timing = observe_timing(original, config, venues, lambda: planning.observed_at, planning=planning)
    if timing is None:
        raise ValueError("unverified plan")
    item = timing.commitment
    if (item.occurrence_id, item.start_at, item.end_at, item.mode, item.prep_at, item.leave_at) != (
        target.occurrence_id, target.start_at, target.end_at, target.mode,
        target.prep_at, target.leave_at,
    ):
        raise ValueError("changed schedule")
    entry = location.timing.entry_minutes
    early = location.timing.arrival_buffer_minutes
    policy = TravelPolicy(
        ORIGIN_ID, target.occurrence_id, (saved.leave_buffer_minutes + early) * 60, entry * 60,
    )
    return policy, location.value, timing.expires_at


def prepare(
    config: Config, request: dict[str, object], evidence: CompanionEvidence, now: datetime,
) -> CompanionEvidence:
    """Worker only; the handler must still recheck the source generation and clock."""
    empty = replace(evidence, policy=None, legs=())
    if (
        request.get("origin_id") != ORIGIN_ID or config.home_assistant.enabled
        or not config.google_maps_api_key
    ):
        return empty
    try:
        target = bind(request, evidence, now)
        place = reference(request.get("place_id"))
        venues = VenueRegistry.load(Path(config.paths.venues_file), config.paths.places_dir)
        activity, = (
            entry for entry in venues.entries
            if entry.aliases and venue_id(entry.aliases[0]) == place
        )
        alias = activity.aliases[0]
        if (
            not alias.strip() or not activity.resolves_to.value.strip()
            or venues.match(alias) != activity.resolves_to
            or get_effective_mode(alias, config) not in (None, "transit")
        ):
            return empty
        with observe_planning(Path(config.paths.db_path), lambda: now) as planning:
            if planning is None:
                return empty
            policy, destination, expires = _verified_policy(
                config, target, venues, planning, round_trip=request.get("mode") == "round_trip",
            )
            endpoints = {
                ORIGIN_ID: f"{config.origin.lat},{config.origin.lon}",
                place: activity.resolves_to.value, target.occurrence_id: destination,
            }
            with sensitive_http_logging(), httpx.Client(
                timeout=3.0, trust_env=False, follow_redirects=False,
            ) as client:
                def route(origin_id: str, destination_id: str, ready: datetime) -> datetime | None:
                    return departure_arrival(
                        client, endpoints[origin_id], endpoints[destination_id], ready,
                        "transit", config.google_maps_api_key,
                    )

                prepared = prepare_assessment(request, replace(
                    empty, policy=policy, expires_at=min(as_utc(expires), as_utc(empty.expires_at)),
                ), now, route)
            return prepared if planning.still_current() else empty
    except (ValueError, TypeError, OSError, OverflowError, sqlite3.Error, httpx.HTTPError):
        return empty
