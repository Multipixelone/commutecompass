"""All pydantic / dataclass models."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Annotated, Any, Literal

from pydantic import AwareDatetime, BaseModel, Field

# ─────────── Configuration models ───────────

class Origin(BaseModel):
    address: str
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    subway_station: str = ""
    lirr_station: str = ""


class CalendarSpec(BaseModel):
    id: str
    name: str
    enabled: bool = True
    display_title: str | None = None
    priority: Literal["flexible", "normal", "important"] = "normal"


class PrepConfig(BaseModel):
    prep_minutes: int = Field(default=20, ge=0, le=24 * 60)
    safety_buffer_minutes: int = Field(default=5, ge=0, le=24 * 60)


class SchedulingConfig(BaseModel):
    morning_run_time: time = time(6, 0)
    poll_interval_seconds: int = Field(default=60, ge=1, le=86_400)
    quiet_hours_start: time | None = None
    quiet_hours_end: time | None = None


class PathsConfig(BaseModel):
    venues_file: str
    db_path: str
    oauth_token_path: str


class OpencodeGoConfig(BaseModel):
    endpoint: str
    model: str = "deepseek-v4-flash"


class MtaConfig(BaseModel):
    subway_alerts_url: str
    lirr_alerts_url: str
    bus_alerts_url: str


class LocationOverride(BaseModel):
    calendar_id: str
    title_contains: str | None = None
    location: str


class ModeOverride(BaseModel):
    """Force a travel mode for events whose (effective) location matches.

    ``location_contains`` is matched case-insensitively as a substring against
    the event's effective location (after ``location_overrides`` are applied).
    First matching rule wins. Handy for "always bike to work".
    """

    location_contains: str
    mode: Literal["transit", "driving", "walking", "bicycling"]


class ZoneOrigin(BaseModel):
    """Per-zone origin override with subway/LIRR hints.

    When the tracker reports being in a zone matching `zone` (case-insensitive,
    matched against the HA zone's friendly_name), planning uses this Origin
    instead of the fallback `[origin]` block. Lets non-home zones like "Work"
    or "CAP21" carry their own station hints.
    """

    zone: str
    address: str
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    subway_station: str = ""
    lirr_station: str = ""


class HomeAssistantAlarmConfig(BaseModel):
    """Optional additive alarm channel — fires an HA service when prep/leave pings fire.

    The intent is to delegate the "wake the user up loudly" mechanism to HA
    itself (Pushcut, looping critical notification, a HomePod media_player,
    a script that chains them — anything callable as an HA service).  This
    keeps CommuteCompass out of the iOS-alarm-clock business.

    Reuses ``HomeAssistantConfig.base_url`` and ``HOME_ASSISTANT_TOKEN``.
    """

    enabled: bool = False
    service: str = ""  # "domain.service", e.g. "script.commute_alarm"
    kinds: list[Literal["prep", "leave"]] = Field(
        default_factory=lambda: ["prep", "leave"]  # type: ignore[arg-type]
    )
    extra_data: dict[str, Any] = Field(default_factory=dict)


class HomeAssistantTomorrowConfig(BaseModel):
    """Pull-model alarm: push tomorrow's earliest prep_at into an HA helper.

    Designed for an iOS Shortcuts automation that polls HA each evening,
    reads the resulting state, and creates a wake alarm on-device. No HA
    automation is required on the receiving side beyond the script this
    block points at.

    ``script`` is the HA service to call as ``"domain.service"`` (typically
    ``script.commute_set_tomorrow_alarm``). The service receives a single
    ``datetime`` variable in ISO-8601 form (NYC-local with offset). It is
    expected to write that value into an ``input_datetime`` helper that
    the Shortcut reads. ``extra_data`` is merged into the JSON body.
    """

    enabled: bool = False
    script: str = ""
    extra_data: dict[str, Any] = Field(default_factory=dict)


class HomeAssistantConfig(BaseModel):
    enabled: bool = False
    base_url: str = ""
    entity_id: str = ""
    home_zone: str = "home"
    max_age_minutes: int = Field(default=30, ge=0, le=24 * 60)
    replan_window_minutes: int = Field(default=30, ge=0, le=24 * 60)
    min_gps_accuracy_meters: int = Field(default=500, ge=0, le=1_000_000)
    zone_origins: list[ZoneOrigin] = Field(default_factory=list)
    alarm: HomeAssistantAlarmConfig = Field(default_factory=HomeAssistantAlarmConfig)
    tomorrow: HomeAssistantTomorrowConfig = Field(
        default_factory=HomeAssistantTomorrowConfig
    )


class NotifyConfig(BaseModel):
    mode: Literal["stdout", "telegram"] = "stdout"


class Config(BaseModel):
    origin: Origin
    calendars: list[CalendarSpec]
    prep: PrepConfig
    scheduling: SchedulingConfig
    paths: PathsConfig
    opencode_go: OpencodeGoConfig
    mta: MtaConfig
    location_overrides: list[LocationOverride] = []
    mode_overrides: list[ModeOverride] = []
    home_assistant: HomeAssistantConfig = HomeAssistantConfig()
    notify: NotifyConfig = NotifyConfig()
    google_maps_api_key: str = ""
    google_oauth_client_secret_json: str = ""
    telegram_bot_token: str = ""
    telegram_chat_id: int = 0
    opencode_go_token: str = ""
    home_assistant_token: str = ""


# ─────────── Domain models ───────────

_PlaceMinutes = Annotated[int, Field(strict=True, ge=0, le=240)]


@dataclass(frozen=True)
class PlaceTiming:
    entry_minutes: _PlaceMinutes = 0
    arrival_buffer_minutes: _PlaceMinutes = 0
    prep_minutes: _PlaceMinutes | None = None

    @property
    def arrival_lead_minutes(self) -> int:
        return self.entry_minutes + self.arrival_buffer_minutes


class ResolvedLocation(BaseModel):
    timing: PlaceTiming = PlaceTiming()
    kind: Literal["address", "station"]
    value: str
    lat: float | None = None
    lon: float | None = None
    source: Literal["known_venues", "geocode", "llm", "cache", "ha_zone"]


class Event(BaseModel):
    id: str
    calendar_id: str
    calendar_name: str
    title: str
    start: datetime
    end: datetime
    location_raw: str | None = None
    # Resolver input after overrides; None for legacy cached events.
    location_effective: str | None = None
    location_resolved: ResolvedLocation | None = None
    mode_override: Literal["transit", "driving", "walking", "bicycling"] | None = None
    # Video call (Meet/Zoom link, no physical location): nothing to commute to,
    # but still worth a get-ready ping and wake alarm.  On planned events this
    # is the *effective* classification (after overrides and clarifications).
    virtual: bool = False
    # Calendar-derived classification before any override or clarification
    # rule.  The planner records it on first planning and never rewrites it, so
    # stored replans (e.g. after a rule is forgotten) start from the original
    # calendar state.  None for freshly fetched and legacy events, meaning
    # ``virtual`` itself is the calendar classification.
    calendar_virtual: bool | None = None
    # True when a configured ``location_overrides`` rule supplied the
    # destination on the most recent planning pass (recomputed every time).
    location_overridden: bool = False
    # Google ``recurringEventId`` of the series this occurrence belongs to.
    recurring_event_id: str | None = None
    # Calendar-level presentation only; the provider title is used for matching.
    display_title_override: str | None = None

    @property
    def display_title(self) -> str:
        return self.display_title_override or self.title


class GtfsProvenance(BaseModel):
    """Proof that a leg's ``gtfs_*`` identity came from the static GTFS bridge.

    Only the bridge writes this.  Realtime matching treats ``gtfs_*`` fields
    without provenance as untrusted, so legacy rows (which deserialize with
    ``None``) and hand-built identities stay ineligible for padding.
    """

    source: Literal["gtfs_bridge"]
    feed_kind: Literal["supplemented", "regular"]
    feed_version: str  # feed_info.feed_version of the imported static feed
    feed_sha256: str  # hash of the downloaded zip
    validated_at: AwareDatetime


class TransitLeg(BaseModel):
    mode: Literal["WALKING", "TRANSIT", "DRIVING", "BICYCLING"]
    system: str | None = None
    line: str | None = None
    headsign: str | None = None
    depart_at: datetime
    arrive_at: datetime
    duration_seconds: int
    summary: str
    # Structured boarding/alighting stop names.  Kept separately from ``summary``
    # so consumers (e.g. MTA alert relevance) don't have to re-parse the
    # human-readable string, which breaks on stop names containing "to"/"and".
    departure_stop: str | None = None
    arrival_stop: str | None = None
    # Only explicit provider boarding timestamps may drive realtime padding.
    # Legacy persisted legs lack this field and must remain untrusted, while
    # their durations can still be used for fail-open planning.
    scheduled_departure_valid: bool = False
    # Independently validated GTFS boarding identity, not inferred from names or
    # headsigns. Directions does not currently provide this context. Defaults
    # keep both legacy cached routes and ordinary Directions routes ineligible.
    gtfs_trip_id: str | None = None
    gtfs_route_id: str | None = None
    gtfs_start_date: str | None = None
    gtfs_start_time: str | None = None
    gtfs_boarding_stop_id: str | None = None
    gtfs_boarding_stop_sequence: int | None = None
    gtfs_direction_id: int | None = None
    # Set together with every gtfs_* field by the bridge, never defaulted.
    gtfs_provenance: GtfsProvenance | None = None


class Route(BaseModel):
    legs: list[TransitLeg]
    depart_at: datetime
    arrive_at: datetime
    total_duration_seconds: int
    transfers: int = 0
    fare_estimate_cents: int | None = None
    raw_provider_payload: dict[str, Any] | None = None
    # Index of the selected alternative in raw_provider_payload. Older saved
    # routes omit this and must be matched by their duration and timestamps.
    provider_route_index: int | None = Field(default=None, ge=0)
    # True when the route did not come from a live Directions response — either
    # a previously-cached route reused during an API outage, or a coarse
    # distance/speed estimate.  Surfaced in the digest so the user knows the
    # timing is best-effort rather than schedule-accurate.
    approximate: bool = False
    # Distinguishes cache reuse from a freshly computed coarse estimate, even
    # when a custom routing backend supplies no raw provider payload.
    from_cache: bool = False
    # The requested instant, not the train's (possibly earlier) actual arrival.
    requested_arrival: AwareDatetime | None = None


class Plan(BaseModel):
    event: Event
    route: Route | None = None
    leave_at: datetime | None = None
    prep_at: datetime | None = None
    # Actual elapsed shift after clamping, positive for earlier prep.
    manual_prep_us: int = 0
    error: str | None = None
    # Real latest departure the leave/prep times were derived from (before
    # any buffer).  None for older plans and plans without a route.
    depart_at: datetime | None = None
    # Safety + weather + realtime buffer used when this plan was computed.
    # None for older plans; current config cannot recover their original buffer.
    leave_buffer_minutes: int | None = Field(default=None, ge=0)
    # Extra minutes folded into the buffer for expected precipitation, plus a
    # short reason ("rain"/"snow") for display.  Zero when weather is disabled
    # or the forecast is clear.
    weather_buffer_minutes: int = 0
    weather_reason: str | None = None
    # Extra minutes folded into the buffer because the boarding line is running
    # late (GTFS-RT), plus a short reason ("Q running ~6 min late").  Zero when
    # real-time is disabled, unmatched, or service is on time.
    realtime_buffer_minutes: int = 0
    realtime_reason: str | None = None
    # Advisory only. No alternative has a separate reminder or leave target.
    backups: list[Route] = Field(default_factory=list, max_length=2, repr=False)
    backup_generation: str | None = None
    backup_scope: str | None = None

    def same_occurrence(self, other: Plan) -> bool:
        return (
            self.event.id == other.event.id
            and self.event.calendar_id == other.event.calendar_id
            and self.event.start.astimezone(UTC) == other.event.start.astimezone(UTC)
        )

    def inherit_manual_prep(self, previous: Plan | None) -> None:
        """Apply the saved offset once, even to a plan already adjusted upstream."""
        offset = previous.manual_prep_us if previous and self.same_occurrence(previous) else 0
        if self.prep_at is not None and offset != self.manual_prep_us:
            delta = timedelta(microseconds=offset - self.manual_prep_us)
            self.prep_at = (self.prep_at.astimezone(UTC) - delta).astimezone(self.prep_at.tzinfo)
        self.manual_prep_us = offset


class Alert(BaseModel):
    id: str
    header: str
    description: str
    affected_routes: set[str] = Field(default_factory=set)
    affected_systems: set[str] = Field(default_factory=set)
    active_periods: list[tuple[datetime, datetime | None]] = Field(default_factory=list)
    severity: Literal["INFO", "WARNING", "SEVERE"] = "INFO"
    url: str | None = None


class PingEntry(BaseModel):
    id: str
    event_id: str
    kind: Literal["digest", "prep", "leave", "service_update"]
    fire_at: datetime
    fired: bool = False
    fired_at: datetime | None = None
    message: str
    # Number of send attempts that have already failed for this ping.  Used by
    # the poll loop to bound cross-tick re-fire of actionable pings whose send
    # failed transiently (see ``Store.release_ping``).
    send_attempts: int = 0


class CurrentLocation(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0, allow_inf_nan=False, strict=True)
    lon: float = Field(ge=-180.0, le=180.0, allow_inf_nan=False, strict=True)
    zone: str | None = None
    captured_at: datetime
    source: str = "home_assistant"
    accuracy_m: float | None = Field(default=None, ge=0, allow_inf_nan=False, strict=True)


class ZoneInfo(BaseModel):
    """Snapshot of an HA `zone.*` entity used for origin/destination matching."""

    name: str
    lat: float = Field(ge=-90.0, le=90.0, allow_inf_nan=False, strict=True)
    lon: float = Field(ge=-180.0, le=180.0, allow_inf_nan=False, strict=True)
    radius_m: float = Field(default=0.0, ge=0, allow_inf_nan=False, strict=True)
    entity_id: str = ""


class AdjustRow(BaseModel):
    """Adjustment history; prev_prep_at records the pre-shift snapshot."""

    key: str
    event_id: str
    applied_at: datetime
    add_prep_minutes: int
    prev_prep_at: datetime | None = None
    undone: bool = False
