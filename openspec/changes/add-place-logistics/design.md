## Context

PlaceNote and the venue registry currently reduce a match to a destination. A shared address does not identify a note.

## Goals / Non-Goals

Preserve resolution order, manual shifts and safety margins. No new vault writer, watcher or notification content.

## Decisions

Carry validated values from the actual winning match through venues.py and resolver.py rather than looking up the address again. Share an elapsed-time arrival target between planner.py and today/planning.py. Apply entry and spare time before route selection; use actual departure when available. Persist normalized timing inputs, not prose, alongside saved timing. Include the effective target in route reuse checks.

Treat old plans as default-policy only. Reject mismatches until normal morning or explicit refresh atomically reconciles reminders. Tomorrow computes independently. Commonplace alone reads entrance, indoor_waiting and packing_list.

## Risks / Trade-offs

[Mistyped optional value] → ignore per field with count-only diagnostics. [Unexpected wake shift] → validate maximum lookahead and cross-day coverage before enabling.

## Migration Plan

Ship backward-compatible readers first. Enable via optional note fields. Remove fields and refresh affected plans before rolling back readers.

## Policy decisions

Aim to be ready inside early. Include the walk from the routed endpoint in entry_minutes if not already routed. A winning note replaces normal prep before manual adjustments. Keep the three advisory fields in Commonplace only.
