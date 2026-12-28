## Purpose

A second, later time can read like permission to wait. The planner can use route cutoffs to prioritize a recheck without making the user choose between clocks.

## ADDED Requirements

### Requirement: Bounded internal assessment
The planner SHALL compare current elapsed instants with the buffered recommendation and each verified itinerary's own reachable cutoff. It MUST NOT claim that a known itinerary is the last possible way to arrive.

#### Scenario: Boundary
- **WHEN** now reaches the recommended leave time but a verified itinerary remains reachable
- **THEN** the action is due, not deferred; at the route departure the unstarted option is no longer offered

#### Scenario: Unknown schedule
- **WHEN** only an estimate, stale evidence or ambiguous timing exists
- **THEN** mark reachability unknown without inferring spare time

### Requirement: One departure instruction
Derived cutoff times and residual slack MUST NOT appear in notifications, chat, diagnostics, logs, APIs, Today or alarms. The assessment SHALL NOT delay reminders, reduce buffers, add routine alerts or expand availability.

#### Scenario: Twenty-four minutes
- **WHEN** internal calculations find 24 minutes between the recommendation and an itinerary cutoff
- **THEN** retain only the recommended leave instruction without reassurance, later leave time or slack countdown

#### Scenario: Boarding detail
- **WHEN** existing directions include train boarding times
- **THEN** keep navigation details distinct from departure advice and never reinterpret them as extra time

### Requirement: Exceptional action only
Routine checks SHALL be silent. Direct advice MUST require verified serious risk or a confirmed disruption and a concrete action. It SHALL respect existing delivery safeguards and never expose the cutoff.

#### Scenario: Routine margin changes
- **WHEN** a private threshold passes without verified actionable risk
- **THEN** send no additional notification

#### Scenario: Immediate action
- **WHEN** a disruption makes the recommended route unusable and a verified alternative requires leaving now
- **THEN** give one direct action with the alternative, no second deadline or automatic switch
