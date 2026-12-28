"""Location resolution pipeline."""

from __future__ import annotations

import logging
import re
import unicodedata
from collections.abc import Callable
from typing import TYPE_CHECKING

from commutecompass.geocode import GeocodeResult
from commutecompass.models import PlaceTiming, ResolvedLocation, ZoneInfo
from commutecompass.venues import VenueRegistry

if TYPE_CHECKING:
    from commutecompass.llm import OpencodeGoClient
    from commutecompass.store import Store

log = logging.getLogger(__name__)

# Street-type keywords for address heuristic
_STREET_WORDS = frozenset([
    "st", "street", "ave", "avenue", "blvd", "boulevard", "rd", "road",
    "dr", "drive", "ln", "lane", "pl", "place", "way", "court", "ct",
    "circle", "cir", "park", "sq", "square", "broadway",
])


def looks_like_address(raw: str) -> bool:
    """Return True if `raw` looks like a street address.

    Heuristic: contains at least one digit AND at least one token that
    resembles a street type (e.g. "St", "Ave", "Broadway").
    """
    if not raw:
        return False
    has_digit = bool(re.search(r"\d", raw))
    tokens = re.findall(r"[A-Za-z]+", raw)
    has_street_word = any(t.lower() in _STREET_WORDS for t in tokens)
    return has_digit and has_street_word


_PLACEHOLDER_PATTERNS = (
    "location available once rsvp",
    "location revealed after rsvp",
    "rsvp to see location",
    "tba",
    "tbd",
    "tbd location",
)


def _is_placeholder(raw: str) -> bool:
    """Return True if `raw` is clearly a non-actionable placeholder string."""
    lowered = raw.lower()
    return any(re.search(r"\b" + re.escape(pat) + r"\b", lowered) for pat in _PLACEHOLDER_PATTERNS)


# ── Step 4b: placeholder check ────────────────────────────────────────────────


def resolve(
    raw: str | None,
    *,
    venues: VenueRegistry,
    store: Store,
    geocoder: Callable[[str], GeocodeResult | None],
    llm: OpencodeGoClient,
    ha_zones: dict[str, ZoneInfo] | None = None,
) -> ResolvedLocation | None:
    """Resolve a raw location string through the resolution pipeline.

    Pipeline (§6.10, with HA zones in front):
    1. Empty raw or non-actionable placeholder → None
    1b. HA zone friendly_name match → return (not cached, so HA edits propagate)
    1c. Place note match → return (not cached, so edits and removals propagate)
    2. Cache hit (store.get_geocode) → return cached
    3. Venue registry match → cache + return
    4. looks_like_address → geocode → cache + return
    5. LLM resolution → address: geocode + cache + return;
                        station: cache + return
    6. Unresolved → log + return None
    """
    # ── Step 1: empty check ────────────────────────────────────────────────────
    if not raw or not raw.strip():
        return None

    original_raw = raw
    raw = raw.strip()
    cache_key = " ".join(unicodedata.normalize("NFKC", raw).casefold().split())
    if _is_placeholder(raw):
        log.debug("resolver: non-actionable placeholder, skipping")
        return None

    # ── Step 1b: HA zone match ────────────────────────────────────────────────
    if ha_zones:
        zone = ha_zones.get(raw.lower())
        if zone is not None:
            log.debug("resolver: ha_zone match for %r -> %s", raw, zone.entity_id)
            return ResolvedLocation(
                kind="address",
                value=zone.name,
                lat=zone.lat,
                lon=zone.lon,
                source="ha_zone",
            )

    # ── Step 1c: place note match ─────────────────────────────────────────────
    # Poll replans without a registry when no notes are configured.
    place = venues.match_place(raw) if venues is not None else None
    if place is not None:
        log.debug("resolver: place note match")
        return place

    # ── Step 2: cache hit ───────────────────────────────────────────────────────
    cached = store.get_geocode(cache_key)
    if cached is None and original_raw != cache_key:
        cached = store.get_geocode(original_raw)
    if cached is None and raw not in (cache_key, original_raw):
        cached = store.get_geocode(raw)
    if cached is not None:
        log.debug("resolver: cache hit for %r", raw)
        if cached.timing != PlaceTiming():
            return cached.model_copy(update={"timing": PlaceTiming()})
        return cached

    # ── Step 3: venue match ─────────────────────────────────────────────────────
    venue_resolved = venues.match(raw)
    if venue_resolved is not None:
        log.debug("resolver: venue match for %r", raw)
        # Copy with updated source to indicate we went through cache
        result = ResolvedLocation(
            kind=venue_resolved.kind,
            value=venue_resolved.value,
            lat=venue_resolved.lat,
            lon=venue_resolved.lon,
            source="known_venues",
        )
        store.cache_geocode(cache_key, result)
        return result

    # ── Step 4: address heuristic → geocode ─────────────────────────────────────
    if looks_like_address(raw):
        geo_result = geocoder(raw)
        if geo_result is not None:
            log.debug("resolver: geocoded %r via heuristic", raw)
            result = ResolvedLocation(
                kind="address",
                value=geo_result.formatted_address,
                lat=geo_result.lat,
                lon=geo_result.lon,
                source="geocode",
            )
            store.cache_geocode(cache_key, result)
            return result

    # ── Step 5: LLM resolution ─────────────────────────────────────────────────
    llm_resolved = llm.resolve_location(raw, hints={})
    if llm_resolved is not None:
        if llm_resolved.kind == "station":
            # Stations don't need geocoding — cache as-is and return
            log.debug("resolver: LLM station match for %r", raw)
            store.cache_geocode(cache_key, llm_resolved)
            return llm_resolved

        if llm_resolved.kind == "address":
            # Geocode the address returned by LLM, then cache
            geo_result = geocoder(llm_resolved.value)
            if geo_result is not None:
                log.debug("resolver: LLM address geocoded for %r", raw)
                result = ResolvedLocation(
                    kind="address",
                    value=geo_result.formatted_address,
                    lat=geo_result.lat,
                    lon=geo_result.lon,
                    source="llm",
                )
                store.cache_geocode(cache_key, result)
                return result

    # ── Step 6: unresolved ───────────────────────────────────────────────────────
    log.warning("unresolved_location raw=%r", raw)
    return None
