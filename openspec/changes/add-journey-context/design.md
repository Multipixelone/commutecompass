## Context

today/plan.py identifies outbound journeys but does not prove movement. jobs/poll.py has a conservative proximity check, not a trip history.

## Goals / Non-Goals

Offer coarse facts only to authorized readers. Do not change poll suppression or add tracking history.

## Decisions

Use an opt-in no-store companion read keyed to Today revision rather than expanding pinned v1 documents. Keep scheduled phase and observation separate so home and prep can coexist. Bind journey_evidence to current commitment, journey and time bounds. Reject invalid fixes using the same accuracy, freshness and distance limits as presence checks. Only an authorized fresh home-zone observation supports home.

Keep readiness unknown. Require attributable passive evidence for outbound or return progress. Use verified gaps ending at prep for between, ignoring flexible blocks.

## Risks / Trade-offs

[Coarse status still sensitive] → separate opt-in, no raw HA data, logs or history. [Stale fix] → preserve source timestamps across refresh; suppress on travel isolation or rearm.

## Migration Plan

Coordinate naming and omission fixtures with Commonplace; default off. Disabling clears ephemeral evidence without revising the plan.

## Policy decisions

Use authorized Home Assistant geolocation automatically. Detect departure from a reliable transition from inside to outside the origin zone, accounting for accuracy and freshness. Keep only ephemeral coarse state, not tracks. A zone exit proves departure from that zone, not boarding or intent. Attribute progress only when the active journey and direction are supported. No readiness, departure or return taps.
