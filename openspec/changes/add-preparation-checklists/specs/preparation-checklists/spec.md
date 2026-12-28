## Purpose

A reminder to start getting ready cannot help with printing material the previous evening. Commonplace needs reliable timing for its own checklist items.

## ADDED Requirements

### Requirement: Verified checklist anchors
The planner SHALL supply private timing for explicit evening-before, prep and leave anchors using the preceding New York civil date at configured evening time (default 20:00), effective prep and physical leave respectively.

#### Scenario: Tomorrow morning
- **WHEN** tomorrow's verified event has a previous-evening item
- **THEN** return tonight's anchor from future evidence without extending today's commitments or blocking availability

#### Scenario: Early morning
- **WHEN** an event starts at 03:00 after a clock change
- **THEN** use the previous civil evening, not 24 elapsed hours earlier

#### Scenario: Replanned remote event
- **WHEN** a verified prep adjustment applies and the trip becomes remote
- **THEN** return updated prep once and no leave anchor

### Requirement: Occurrence privacy
Timing SHALL bind to exact bounds, opaque occurrence, evidence revision and expiry. Commonplace owns templates, item text and completion. Lookup MUST NOT write, notify or change wake or prep.

#### Scenario: Moved or unavailable
- **WHEN** the event moves under the same ID, is canceled or lacks fresh evidence
- **THEN** withhold stale anchors without treating missing coverage as completion or cancellation

#### Scenario: Repeated class
- **WHEN** the same template applies next week
- **THEN** serve only that occurrence's timing with no inherited completion or checklist content

### Requirement: Checklist handoff
The Commonplace integration contract SHALL allow occurrence notes to override or hide inherited items, carry unfinished items into morning and require confirmation before carrying completion across a move. Completion MUST NOT transfer to another recurrence or create planner notifications.

#### Scenario: Unfinished evening item
- **WHEN** a tagged item shown at 20:00 remains open in the morning
- **THEN** keep it visible without another ping or additional prep time

#### Scenario: Rescheduled occurrence
- **WHEN** a completed item belongs to an event whose bounds change
- **THEN** Commonplace asks before preserving completion and the planner supplies only current anchors
