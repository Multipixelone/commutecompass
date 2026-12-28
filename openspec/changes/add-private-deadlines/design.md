## Context

planner.py retains a buffered leave target and unbuffered departure. Existing status diagnostics and boarding details are not new leave instructions.

## Goals / Non-Goals

Determine option viability internally, not the latest possible departure across all routes. No independent daemon or additional alert cadence.

## Decisions

Use a pure check during planning and poll. Compare UTC instants against recommended leave, option-specific buffered switch cutoff and verified departure. Mark an option unsafe to recommend once its buffered cutoff passes, even if physical departure has not occurred. Preserve the due action. Use verified backup evidence when available; missing #8 is not a reason to guess.

Return internal states rather than serializable margin fields. Keep existing navigation and status details but prohibit chat or formatters converting them into permission to delay.

## Risks / Trade-offs

[Later times compete for attention] → one recommended departure across surfaces, no private cutoff logging or alternate countdowns. [Uncertainty] → no assertion of inevitable lateness.

## Migration Plan

Exercise in isolated fixtures, then enable silent checks before exceptional advice. Remove the private predicate without changing persisted plans.

## Policy decisions

Start silently. A verified disruption or a serious risk requiring immediate action can justify a direct instruction, not a countdown. Treat a newly verified loss of the recommended itinerary requiring action now as serious; ordinary declining margin is not. Reuse existing dispatch safeguards, coalesce with any due update and never switch automatically. Retain boarding details and existing diagnostics for now.
