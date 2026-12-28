# Proposal: Privacy-preserving context for Today journeys

## Why

A planned departure is not evidence of boarding. Commonplace needs to distinguish scheduled activities from observed progress before tailoring suggestions.

## What Changes

- Use passive Home Assistant proximity and departure evidence for Commonplace without requiring check-ins.
- Offer optional, short-lived journey evidence tied to one revision and occurrence.
- Separate scheduled phases from observations and exclude raw locations and traces.

## Capabilities

### New Capabilities

- `journey-context`: Privacy-preserving context for Today journeys.

### Modified Capabilities

None.

## Impact

Companion to today/plan.py and today/snapshot.py, with optional authorized presence evidence and a coordinated Commonplace reader; no change to existing v1 payloads.
