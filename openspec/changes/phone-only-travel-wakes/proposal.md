# Proposal

## Why

Travel currently removes the wake plan the iPhone needs. The user wants the phone to ring at the destination without waking anyone at home.

## What Changes

- Calculate automatic calendar and fallback wakes in the explicitly selected destination zone. Deliver them only through the existing paired wake interface, not the home playback or lighting path.
- Preserve one global master switch. Keep Link and phone eligible at home after verified rearm. Keep independent naps and the Clock backup unchanged.
- Support phone snooze and confirmed final completion on a silent planner session. Never equate registration with audibility.

## Capabilities

### New Capabilities

None.

### Modified Capabilities

- `wake-planning`: separate destination calculation from home publication.
- `alarm-control`: maintain silent travel sessions and global cancellation.
- `operator-interface`: allow automatic travel planning without restarting NYC jobs.

## Impact

CommuteCompass owns timing, travel state, wake ledger and commands. Link must run a compatible revision with restricted gateway grants. Commonplace keeps the v1 wire format. A disconnected phone cannot receive changes immediately.
