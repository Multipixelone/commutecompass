# Proposal: Precomputed disruption alternatives

## Why

A disruption can make the best alternative unusable before a fresh route search finishes.

## What Changes

- Offer, never automatically activate, a verified backup for important calendars only. Allow other travel modes as well as transit.
- Prepare diverse alternatives ahead of time for eligible trips and recheck them when disrupted.
- Do not replace the primary plan or send parallel departure advice just because an alternative exists.

## Capabilities

### New Capabilities

- `backup-routes`: Precomputed disruption alternatives.

### Modified Capabilities

None.

## Impact

Routing, planner.py, store.py and jobs/poll.py; depends on calendar priority for automatic eligibility. Uses existing replan safeguards and provider limits.
