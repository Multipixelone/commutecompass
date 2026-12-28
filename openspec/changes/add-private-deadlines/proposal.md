# Proposal: Internal contingency deadlines and single-target advice

## Why

A second, later time can read like permission to wait. The planner can use route cutoffs to prioritize a recheck without making the user choose between clocks.

## What Changes

- Keep routine checks silent. Allow direct action messages for confirmed disruption or serious immediate risk only.
- Compute contingency cutoffs in the background from verified options.
- Keep the recommended departure as the only actionable time; never expose remaining slack or a latest possible departure.

## Capabilities

### New Capabilities

- `private-deadlines`: Internal contingency deadlines and single-target advice.

### Modified Capabilities

None.

## Impact

Private calculation for backup-routes and poll. No added user-facing deadline fields, client countdowns or independent reminder stream.
