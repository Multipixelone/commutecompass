## Context

CalendarSpec already identifies each configured calendar. Calendar names and titles are mutable, and plan v1 has a strict field set.

## Goals / Non-Goals

Classify without ranking events, changing wake selection or extending client payloads.

## Decisions

Add optional priority to each [[calendars]] entry. Validate a closed three-value enum at load. Resolve by exact calendar ID against current configuration for both new and saved occurrences instead of persisting stale priority. Reject conflicting assignments. Never use title rules or inference.

Flexible remains a commitment; only the dedicated blocks calendar creates blocks. #8 separately consumes only the important tier.

## Risks / Trade-offs

[Misinterpreted as suppression] → document that no tier opts out of reminders. [Privacy] → examples use synthetic identifiers only.

## Migration Plan

Deploy the reader before configuring any priority. Omission restores normal; remove keys before downgrading.

## Policy decisions

Work shifts and auditions share the important tier when their calendars are configured that way. Examples are not title rules. Keep the classification internal, without badges or reminders about importance.
