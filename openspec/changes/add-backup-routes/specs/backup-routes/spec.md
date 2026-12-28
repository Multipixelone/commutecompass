## Purpose

A disruption can make the best alternative unusable before a fresh route search finishes.

## ADDED Requirements

### Requirement: Prepare alternatives without changing the winner
Only for important calendars the planner SHALL retain up to two distinct, trustworthy alternatives across eligible modes, reusing the primary live response where possible without changing primary scoring.

#### Scenario: Repeated itinerary
- **WHEN** a later copy of the same line sequence and a different first line are returned
- **THEN** skip the duplicate and prefer the different line, then lower remaining overlap, primary score and original index

#### Scenario: No viable backup
- **WHEN** all alternatives are malformed, approximate, late for the effective target or unreachable
- **THEN** keep the primary plan with no backup

### Requirement: Recheck before advising
On a confirmed disruption the planner SHALL offer at most one route in the existing update, only after verifying current occurrence, plan generation, endpoints, mode, timing, independent buffers and disruption coverage. It MUST NOT create a second leave target or automatically switch to a stored backup.

#### Scenario: Shared closure
- **WHEN** one backup shares an affected segment and another independently remains reachable
- **THEN** only the unaffected option may be named; never copy primary GTFS identity

#### Scenario: Race or stale evidence
- **WHEN** a replan wins, coverage expires or the candidate requires a departure already missed
- **THEN** omit stale advice and preserve normal replan and reminder handling

#### Scenario: Backup-only refresh
- **WHEN** only the alternatives change
- **THEN** do not send an update or move reminders

### Requirement: Mode diversity
A supported non-transit mode SHALL be eligible on the same timing and safety terms as transit. The planner MUST NOT assume a mode is available or book it.

#### Scenario: Viable walk
- **WHEN** an important trip has a disrupted train and a verified reachable walking alternative
- **THEN** offer the walk without changing the primary route or reminders

#### Scenario: Lower tiers
- **WHEN** a normal or flexible trip has alternatives
- **THEN** do not prepare contingency routes for it
