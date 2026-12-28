# Proposal: Timing guidance from matched place notes

## Why

Reaching a building and being ready inside can be minutes apart. The matched place note can supply this difference without changing how destinations resolve.

## What Changes

- Target readiness inside the venue, counting entry separately from spare time. Place prep replaces rather than adds to normal prep.
- Accept optional entry, arrival and preparation minutes on a uniquely matched place.
- Keep entrance instructions, indoor waiting and packing information in Commonplace; make timing consistent across planning consumers.

## Capabilities

### New Capabilities

- `place-logistics`: Timing guidance from matched place notes.

### Modified Capabilities

- `commute-planning`: use effective arrival and preparation policy for place matches.
- `today-service`: require matching timing inputs.
- `location-resolution`: retain timing only on the winning note.

## Impact

Touches places.py, venues.py, planner.py, stored timing, Today, reminder and wake calculations. Opt-in metadata; no vault writes or new resolution precedence.
