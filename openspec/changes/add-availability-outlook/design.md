## Context

today/calendar.py collects one waking day; today/sleep.py cannot attest two weeks. The 32 displayed blocks are not complete evidence.

## Goals / Non-Goals

Find uninterrupted windows, not reservations or itinerary-specific verdicts. No extrapolation of current wake or presence.

## Decisions

Use a bounded worker separate from Today rather than running its collector fourteen times. Fetch expanded occurrences with overlap and attested maximum lead beyond the horizon. Track completeness by dependency range; a failed page without tighter bounds invalidates the full query. Merge half-open protections in UTC, including prep through end, verified connecting legs and required returns, explicit local sleep exclusions and the full enabled block feed. Split at waking boundaries.

Serve immutable no-store GET /v1/outlook and /v1/availability/<minutes> over a separate permission-restricted companion socket. Publish window bounds and coverage only, not names or provider IDs. Cap expiry at earliest supporting expiry or next rollover. Forecast identity is not a Today revision.

## Risks / Trade-offs

[Sparse results] → return unknown for unsupported estimates, missing sleep rules or unverified return. [Provider pressure] → cap work per refresh, isolate failures and never route on reads.

## Migration Plan

Agree synthetic fixtures with Commonplace before enabling the worker. Disable the companion capability and discard its cache to revert.

## Policy decisions

Protect 00:00–09:00 America/New_York on ordinary nights, including across 04:00 and DST. A closing shift or required wake needs its own verified protection; withhold affected windows if unknown. This forecast does not set alarms. For post-trip availability, compute a return-home route from the event endpoint at its end. Only supported current routing evidence qualifies, not a guessed duration. Expose resulting windows, not return details. Exclude flexible blocks by default.
