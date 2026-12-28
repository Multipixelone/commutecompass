## MODIFIED Requirements

### Requirement: Verified commute timing
The service SHALL take timing from a saved plan only if the occurrence, destination policy, effective place timing and active prep and leave reminders match. Active adjustments SHALL identify that same calendar, event and start instant, and their combined applied shift SHALL equal the saved offset. It SHALL read a private copy of the planning database and SHALL NOT write planner state. Timing describes the schedule, not live route health.

#### Scenario: Verified manual shift
- **WHEN** the saved plan and reminder agree on 11:35 after a verified ten-minute shift from 11:45
- **THEN** Today uses 11:35, not a new default calculation; unverifiable or inconsistent history yields unknown timing

#### Scenario: Remote label with Home Assistant enabled
- **WHEN** a fresh or saved automatic remote plan has a nonempty location and Home Assistant is enabled
- **THEN** remote timing requires a verified zone inventory with no matching name and no conflicting physical venue
- **AND** a saved explicit remote answer needs no zone check, subject to configured override precedence

#### Scenario: Saved plan no longer matches
- **WHEN** the event moved, its destination or calendar changed, or its reminders were retired or replaced
- **THEN** the commitment is kept with unknown timing and null `prep_at` and `leave_at`

#### Scenario: No saved plan or reminders
- **WHEN** an event has never been planned
- **THEN** remote preparation is computed, or a route is computed from the static origin to a configured venue if no live location, weather or realtime input is enabled

#### Scenario: Untrusted route
- **WHEN** the only route is cached or approximate
- **THEN** timing is unknown

#### Scenario: Planning changes during collection
- **WHEN** the planning database changes before all calendars are read
- **THEN** all calendar facts are kept without timing, and coverage is incomplete

#### Scenario: Timing-only edit
- **WHEN** entry time changes but the destination stays fixed
- **THEN** withhold saved timing until reconciliation; advisory-only edits do not invalidate timing
