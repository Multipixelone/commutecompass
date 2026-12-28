## Purpose

Commitments on different calendars can warrant different levels of contingency planning. Calendar membership is a predictable rule that requires no content analysis.

## ADDED Requirements

### Requirement: Calendar is the only authority
Priority SHALL be flexible, normal or important by configured calendar ID only. Omitted settings default to normal. Invalid values and conflicting assignments to one ID MUST fail configuration validation.

#### Scenario: Same title
- **WHEN** identical events occur on different calendars
- **THEN** each occurrence inherits its own calendar priority regardless of title, attendees, recurrence or display name

#### Scenario: Reload
- **WHEN** a configured priority changes
- **THEN** new and stored occurrences use the new value on reload without rewriting event identity

#### Scenario: Bad configuration
- **WHEN** one calendar ID has conflicting priority entries
- **THEN** reject configuration rather than choosing the higher priority

### Requirement: Classification only
Priority alone MUST NOT change inclusion, ordering, collision handling, coverage, buffers, reminders, wake selection or existing v1 payloads.

#### Scenario: Flexible is not a block
- **WHEN** an earlier flexible commitment precedes an important one
- **THEN** both remain protected and the earlier eligible wake is retained

#### Scenario: Conflicting identities
- **WHEN** two calendars disagree on an occurrence
- **THEN** priority cannot resolve the conflict

### Requirement: Internal priority
The planner SHALL keep priority internal without badges or importance messages.

#### Scenario: Equal priority
- **WHEN** work and audition calendars are both configured important
- **THEN** both qualify equally for contingency planning without a higher tier or visible label
