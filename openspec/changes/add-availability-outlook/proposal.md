# Proposal: Travel-aware availability across fourteen local days

## Why

A waking-day snapshot cannot answer which evenings next week have room for a two-hour activity. Commonplace needs windows that account for getting there and back.

## What Changes

- Reserve midnight to 09:00 local on ordinary nights and privately account for verified travel home before offering post-trip time.
- Build an independent fourteen-day forecast and search it by required duration.
- Separate unknown coverage from a fully booked day. Keep live Today and alarms untouched.

## Capabilities

### New Capabilities

- `availability-outlook`: Travel-aware availability across fourteen local days.

### Modified Capabilities

- `calendar-blocks`: permit filtering the independent forecast only.

## Impact

New private forecast reader and isolated collector alongside today/service.py; calendar, blocks and routing budgets; coordinated Commonplace client contract.
