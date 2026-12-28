## Context

today/calendar.py IDs survive retiming. Tomorrow's ordinary commitments are absent from today's plan.

## Goals / Non-Goals

Provide anchor instants only. No checklist database, ping kinds or automatic extra prep.

## Decisions

Use a bounded private companion lookup keyed by opaque occurrence, bounds, source version and anchor kind. Use #1's underlying future evidence for previous-evening anchors rather than calling jobs/tomorrow.py or enlarging Today. Require current verified timing for prep and leave. Reissue on replacement, never carry across stale revisions.

Proposed consumer contract: merge stable item keys from event type, then place, then occurrence overrides. Keep completion scoped to the occurrence. Display unfinished items without suggesting extra time. Consumer implementation is separate.

## Risks / Trade-offs

[Repeated or moved event] → reject obsolete bounds and let Commonplace confirm completion. [Privacy] → never transmit item text.

## Migration Plan

Enable prep and leave lookups first, evening only with future coverage. Disable lookups without touching existing reminders.

## Policy decisions

Commonplace shows explicitly tagged evening items at 20:00 local the preceding evening. Carry unfinished items into morning. Event notes can override or hide inherited items. On a move ask before retaining completion; on a new recurrence start unchecked. No additional pings or wake adjustments.
