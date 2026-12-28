# Proposal: Calendar-only commitment priority

## Why

Commitments on different calendars can warrant different levels of contingency planning. Calendar membership is a predictable rule that requires no content analysis.

## What Changes

- Use flexible, normal and important. Work and audition calendars can share the top tier.
- Assign one of three priority levels by configured calendar alone, defaulting to normal.
- Classify only. Do not change alarm, reminder, buffer or event inclusion policy.

## Capabilities

### New Capabilities

- `calendar-priority`: Calendar-only commitment priority.

### Modified Capabilities

None.

## Impact

CalendarSpec and configuration validation in config.py, event-to-calendar lookup and synthetic configuration docs. Backup planning can consume the result separately.
